import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "runtime"))
import desktop_driver as desktop


class DesktopSafetyTests(unittest.TestCase):
    def windows(self, window):
        api = (Mock(), Mock(), Mock(), Mock())
        return (
            patch.object(desktop.platform, "system", return_value="Windows"),
            patch.object(desktop, "_imports", return_value=api),
            patch.object(desktop, "find_window", return_value=window),
            api,
        )

    def test_does_not_emit_keys_without_selected_window(self):
        platform, imports, find, api = self.windows(Mock())
        with platform, imports, find:
            result = desktop.run_steps([{"op": "typewrite", "text": "한글"}])
        self.assertFalse(result[0]["ok"])
        api[2].assert_not_called()
        api[3].write.assert_not_called()

    def test_focus_mismatch_blocks_keyboard_input(self):
        window = Mock(handle=100)
        platform, imports, find, api = self.windows(window)
        with platform, imports, find, patch.object(desktop.ctypes, "windll", create=True) as dll:
            dll.user32.GetForegroundWindow.return_value = 200
            result = desktop.run_steps([
                {"op": "wait_window", "title_re": "Adobe"},
                {"op": "hotkey", "keys": ["ctrl", "s"]},
            ])
        self.assertFalse(result[-1]["ok"])
        api[3].hotkey.assert_not_called()

    def test_literal_unicode_is_sent_using_windows_packet_input(self):
        window = Mock(handle=100)
        platform, imports, find, api = self.windows(window)
        with platform, imports, find, patch.object(desktop.ctypes, "windll", create=True) as dll:
            dll.user32.GetForegroundWindow.return_value = 100
            result = desktop.run_steps([
                {"op": "wait_window", "title_re": "Adobe"},
                {"op": "typewrite", "text": "한글 +"},
            ])
        self.assertTrue(result[-1]["ok"])
        api[2].assert_called_once_with("한글 {+}", pause=0.01, with_spaces=True, vk_packet=True)

    def test_ambiguous_window_selector_is_rejected(self):
        factory = Mock()
        factory.return_value.windows.return_value = [Mock(), Mock()]
        with patch.object(desktop, "_imports", return_value=(factory, None, None, None)):
            with self.assertRaisesRegex(RuntimeError, "Ambiguous"):
                desktop.find_window("Adobe")

    def test_png_header_without_pixel_data_is_not_screenshot_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "truncated.png"
            target.write_bytes(bytes.fromhex("89504e470d0a1a0a0000000d494844520000000100000001"))
            with self.assertRaises(RuntimeError):
                desktop._verify_screenshot(target)

    def test_macos_coordinates_require_target_window_and_external_screen_capture_is_opt_in(self):
        with patch.object(desktop, "_mac_mouse") as mouse, patch.object(desktop.subprocess, "run") as capture:
            result = desktop._run_steps_macos([{"op": "click", "x": 1, "y": 1}])
            screenshot = desktop._run_steps_macos([{"op": "screenshot", "path": "/missing/image.png"}])
        self.assertFalse(result[0]["ok"])
        self.assertFalse(screenshot[0]["ok"])
        mouse.assert_not_called()
        capture.assert_not_called()


if __name__ == "__main__":
    unittest.main()
