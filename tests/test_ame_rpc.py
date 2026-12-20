"""Execute AME callback code against a deterministic host contract fixture."""
import json
from fractions import Fraction
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
from ame_rpc import SCRIPT, SERIALIZER, _media_duration, _verify_output, _work_area_ticks
from operation_contracts import is_read_only, validate_action


@unittest.skipUnless(shutil.which("node"), "Node is required")
class AMEScriptTests(unittest.TestCase):
    def test_plan_contract_requires_queue_ownership_and_artifact_verification(self):
        inspect = {"engine": "media_encoder", "args": {"operation": "inspect"}}
        self.assertTrue(is_read_only(inspect))
        validate_action(inspect, "test", strict=True)
        encode = {"engine": "media_encoder", "args": {"operation": "encode", "source": "source.mp4",
                  "preset": "preset.epr", "output": "out.mp4", "exclusiveSession": True}}
        self.assertFalse(is_read_only(encode))
        with self.assertRaises(SystemExit):
            validate_action(encode, "test", strict=True)
        encode["verify"] = {"engine": "artifact", "path": "out.mp4",
                            "assertions": [{"path": "/exists", "op": "eq", "value": True}]}
        validate_action(encode, "test", strict=True)

    def test_cancellation_waits_for_native_stopped_state(self):
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            plan = {"executionId": "cancel-fixture", "operation": "encode", "source": "source.mp4",
                    "preset": "preset.epr", "output": "output.mp4", "cancelFile": "cancel-after-start",
                    "timeoutMs": 1000}
            source = SCRIPT.replace("__SERIALIZER__", SERIALIZER)
            for placeholder, value in (("__PLAN__", plan), ("__RESULT__", str(work / "result.json")),
                                       ("__EVENTS__", str(work / "events.json"))):
                source = source.replace(placeholder, json.dumps(value))
            fixture = r'''
const fs=require('node:fs');let running=false,stopping=false,waits=0;
class File {
 constructor(path){this.path=path;}
 get exists(){return this.path==='cancel-after-start'&&waits>0;}
 open(){return true;}write(value){fs.writeFileSync(this.path,value);}close(){}
}
const wrapper={outputFiles:[],getLogOutput(){return '';},addEventListener(){}};
const host={isBatchRunning(){return running&&!stopping;},
 getBatchEncoderStatus(){return !running?'stopped':stopping?'stopping':'running';},runBatch(){running=true;},
 stopBatch(){stopping=true;}};
const app={buildNumber:'fixture',getEncoderHost(){return host;},
 getFrontend(){return {addFileToBatch(){return wrapper;}};},
 wait(){waits++;if(stopping&&waits>2)running=false;}};
'''
            script = work / "test.js"
            script.write_text(fixture + source + "\nif(waits<3)throw Error('Stop was not awaited');", encoding="utf-8")
            subprocess.run(["node", str(script)], check=True, capture_output=True, timeout=10)
            result = json.loads((work / "result.json").read_text())
            self.assertFalse(result["ok"])
            self.assertEqual(result["state"], "CANCELLED")
            self.assertTrue(result["batchStopped"])

    def test_native_string_completion_and_error_results(self):
        for status in ("Done!", "Failed!", "Stopped!"):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as directory:
                work = Path(directory)
                plan = {"executionId": "fixture", "operation": "encode", "source": "source.mp4",
                        "preset": "preset.epr", "output": "output.mp4", "cancelFile": "cancel",
                        "timeoutMs": 1000}
                source = SCRIPT.replace("__SERIALIZER__", SERIALIZER)
                for placeholder, value in (("__PLAN__", plan), ("__RESULT__", str(work / "result.json")),
                                           ("__EVENTS__", str(work / "events.json"))):
                    source = source.replace(placeholder, json.dumps(value))
                fixture = r'''
const fs=require('node:fs');let complete,done=false;
class File {
  constructor(path){this.path=path;}
  get exists(){return this.path==='output.mp4'?done:fs.existsSync(this.path);}
  get length(){return 100;}
  open(){return true;}write(value){fs.writeFileSync(this.path,value);}close(){}
}
const wrapper={outputFiles:['output.mp4'],getLogOutput(){return '';},
 addEventListener(name,callback){if(name==='onEncodeFinished')complete=callback;}};
const host={isBatchRunning(){return false;},runBatch(){},stopBatch(){}};
const app={buildNumber:'fixture',getEncoderHost(){return host;},
 getFrontend(){return {addFileToBatch(){return wrapper;}};},
 wait(){done=true;complete({result:STATUS});}};
'''.replace("STATUS", json.dumps(status))
                script = work / "test.js"
                script.write_text(fixture + source, encoding="utf-8")
                subprocess.run(["node", str(script)], check=True, capture_output=True, timeout=10)
                result = json.loads((work / "result.json").read_text())
                self.assertEqual(result["ok"], status == "Done!")
                self.assertEqual(result["events"][-1]["result"], status)

    def test_custom_ticks_entire_mode_and_legacy_fallback(self):
        for entire, ticks, accepted in ((False, True, True), (True, True, True),
                                        (False, False, True), (False, True, False)):
            with self.subTest(entire=entire, ticks=ticks, accepted=accepted), tempfile.TemporaryDirectory() as directory:
                work = Path(directory)
                plan = {"executionId": "range-fixture", "operation": "encode", "source": "source.mp4",
                        "preset": "preset.epr", "output": "output.mp4", "cancelFile": "cancel",
                        "timeoutMs": 1000, "workArea": {"start": 0, "end": 1},
                        "workAreaTicks": {"start": "0", "end": "254016000000"}, "entireSource": entire}
                source = SCRIPT.replace("__SERIALIZER__", SERIALIZER)
                for placeholder, value in (("__PLAN__", plan), ("__RESULT__", str(work / "result.json")),
                                           ("__EVENTS__", str(work / "events.json"))):
                    source = source.replace(placeholder, json.dumps(value))
                fixture = r'''
const fs=require('node:fs');let complete,started=false,nativeRange;
class File {
 constructor(path){this.path=path;}
 get exists(){return this.path==='output.mp4'?started:fs.existsSync(this.path);}
 get length(){return 100;}
 open(){return true;}write(value){fs.writeFileSync(this.path,value);}close(){}
}
const wrapper={outputFiles:['output.mp4'],getLogOutput(){return '';},
 addEventListener(name,callback){if(name==='onEncodeFinished')complete=callback;}};
wrapper[METHOD]=function(...args){nativeRange=args;return ACCEPTED;};
const host={isBatchRunning(){return false;},getBatchEncoderStatus(){return 'stopped';},
 getSourceInfo(source){if(source!=='source.mp4')throw Error('Unexpected source');
  return {durationInTicks:'243432000000',duration:'00:00:00:23',frameRate:'24',importer:'test'};},
 runBatch(){started=true;}};
const app={buildNumber:'fixture',getEncoderHost(){return host;},
 getFrontend(){return {addFileToBatch(){return wrapper;}};},
 wait(){complete({result:'Done!'});}};
'''
                method = "setWorkAreaInTicks" if ticks else "setWorkArea"
                fixture = fixture.replace("METHOD", json.dumps(method)).replace("ACCEPTED", json.dumps(accepted))
                start, end = ("0", "254016000000") if ticks else (0, 1)
                area_type = 3
                expected = json.dumps([area_type, start, end])
                script = work / "test.js"
                expected_range = "undefined" if entire else expected
                script.write_text(fixture + source + f"\nif(JSON.stringify(nativeRange)!==JSON.stringify({expected_range})"
                                  f"||started!=={json.dumps(accepted)})throw Error('Unexpected dispatch');",
                                  encoding="utf-8")
                subprocess.run(["node", str(script)], check=True, capture_output=True, timeout=10)
                result = json.loads((work / "result.json").read_text())
                self.assertEqual(result["sourceMediaInfo"]["durationInTicks"], "243432000000")
                if entire:
                    self.assertEqual(result["nativeWorkArea"], {"method": "AME default source range",
                                                                 "type": "implicit_entire", "accepted": True})
                else:
                    self.assertEqual(result["nativeWorkArea"], {"method": method, "type": area_type,
                                                                 "start": start, "end": end, "accepted": accepted})
                self.assertEqual(result["ok"], accepted)


class AMEMediaTests(unittest.TestCase):
    def test_work_area_uses_exact_stream_timebase_and_decimal_tick_strings(self):
        video = {"duration_ts": 1001, "time_base": "1/30000", "duration": "0.033367"}
        duration = _media_duration({"format": {"duration": "1"}}, video)
        self.assertEqual(duration, Fraction(1001, 30000))
        self.assertEqual(_work_area_ticks(duration, 2 * duration), {"start": "8475667200", "end": "16951334400"})
        self.assertEqual(_media_duration({"format": {"duration": "1"}}, {"duration": "N/A"}), 1)
        with self.assertRaises(ValueError):
            _work_area_ticks(Fraction(0), Fraction(1, 10**15))

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg and FFprobe are required")
    def test_decodable_one_frame_short_output_fails_duration_gate(self):
        plan = {"workArea": {"start": 0, "end": 1}, "workAreaTicks": {"start": "0", "end": "254016000000"},
                "sourceVideoTiming": {"frameRate": "24", "frames": 24}}
        with tempfile.TemporaryDirectory() as directory:
            for frames in (23, 24):
                with self.subTest(frames=frames):
                    output = Path(directory) / f"{frames}.mp4"
                    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                                    "color=red:s=64x64:r=24", "-frames:v", str(frames), "-c:v", "mpeg4", str(output)],
                                   check=True, capture_output=True, timeout=15)
                    receipt = {"ok": True}
                    _verify_output(receipt, output, plan)
                    self.assertTrue(receipt["decoded"])
                    self.assertEqual(receipt["decodedVideoFrames"], frames)
                    self.assertEqual(receipt["ok"], frames == 24)
                    self.assertEqual(receipt["durationMatches"], frames == 24)
                    self.assertEqual(receipt["frameCountMatches"], frames == 24)
