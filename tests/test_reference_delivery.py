from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from fractions import Fraction
import struct
import wave

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))

from media_evidence import first_stream, probe_media
from reference_delivery import audio_clock, frame_grid, full_rate_audio_rmse, full_raster_ssim, read_video


@unittest.skipUnless(shutil.which("ffprobe") and shutil.which("ffmpeg"), "FFmpeg tools are required")
class DeliveryEvidenceTests(unittest.TestCase):
    def test_decoded_grid_and_full_raster_comparison(self):
        ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
        with TemporaryDirectory() as temp:
            work = Path(temp)
            master, short, wrong = (work / f"{name}.mkv" for name in ("master", "short", "wrong"))
            for path, frames, source in (
                (master, 8, "testsrc2=s=64x48:r=25"), (short, 7, "testsrc2=s=64x48:r=25"),
                (wrong, 8, "color=white:s=64x48:r=25"),
            ):
                subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i", source, "-frames:v", str(frames),
                                "-c:v", "ffv1", "-threads", "1", str(path)], check=True, capture_output=True)
            video, _ = read_video(ffprobe, master)
            short_video, _ = read_video(ffprobe, short)
            wrong_video, _ = read_video(ffprobe, wrong)
            self.assertTrue(frame_grid(ffprobe, master, video, Fraction(25), 8, 30)["ok"])
            self.assertFalse(frame_grid(ffprobe, short, short_video, Fraction(25), 8, 30)["ok"])
            self.assertEqual(full_raster_ssim(ffmpeg, master, master, (video, video), 8, work, 30)["minFrameSsim"], 1)
            self.assertLess(full_raster_ssim(ffmpeg, master, wrong, (video, wrong_video), 8, work, 30)["minFrameSsim"], 0.8)

    def test_full_rate_audio_measures_cancellation_on_each_channel(self):
        ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
        with TemporaryDirectory() as temp:
            original, inverted = (Path(temp) / f"{name}.wav" for name in ("original", "inverted"))
            for path, right in ((original, 4096), (inverted, -4096)):
                with wave.open(str(path), "wb") as output:
                    output.setparams((2, 2, 48000, 0, "NONE", ""))
                    output.writeframes(struct.pack("<hh", 8192, right) * 2400)
            stream, other = (first_stream(probe_media(ffprobe, path)["data"], "audio")
                             for path in (original, inverted))
            self.assertEqual(audio_clock(ffprobe, original, stream, 30)["samplesPerChannel"], 2400)
            self.assertEqual(full_rate_audio_rmse(ffmpeg, original, original, stream, stream, 2, 30), [0, 0])
            result = full_rate_audio_rmse(ffmpeg, original, inverted, stream, other, 2, 30)
            self.assertEqual(result[0], 0)
            self.assertAlmostEqual(result[1], 0.25, places=6)
