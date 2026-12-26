import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from shelf2server.restoration import RestorationError, _is_telecine_candidate, _run, probe_media


class RestorationHelpers(unittest.TestCase):
    def test_telecine_detection_is_only_a_candidate(self):
        self.assertTrue(_is_telecine_candidate({
            "height": 480, "frame_rate": 29.97, "field_order": "tt"
        }))
        self.assertFalse(_is_telecine_candidate({
            "height": 480, "frame_rate": 29.97, "field_order": "progressive"
        }))
        self.assertFalse(_is_telecine_candidate({
            "height": 1080, "frame_rate": 29.97, "field_order": "tt"
        }))

    def test_probe_media_reads_video_metadata(self):
        payload = {
            "streams": [{
                "codec_type": "video", "width": 720, "height": 480,
                "avg_frame_rate": "30000/1001", "field_order": "tt",
                "codec_name": "mpeg2video"
            }, {"codec_type": "audio"}],
            "format": {"duration": "120.5"}
        }
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "fake-ffprobe"
            exe.write_text(
                "#!%s\nimport json\nprint(json.dumps(%r))\n" %
                (sys.executable, payload), encoding="utf-8"
            )
            exe.chmod(0o755)
            result = probe_media("sample.mkv", str(exe))
        self.assertEqual(result["width"], 720)
        self.assertEqual(result["height"], 480)
        self.assertAlmostEqual(result["frame_rate"], 30000 / 1001, places=4)
        self.assertEqual(result["field_order"], "tt")
        self.assertEqual(result["streams"], 2)

    def test_long_running_command_can_be_cancelled(self):
        cancel = threading.Event()
        observed = []
        errors = []

        def run():
            try:
                _run([sys.executable, "-c", "import time; time.sleep(30)"],
                     timeout=60, cancel_event=cancel,
                     process_callback=lambda proc: observed.append(proc))
            except RestorationError as exc:
                errors.append(str(exc))

        worker = threading.Thread(target=run)
        worker.start()
        deadline = time.time() + 3
        while not observed and time.time() < deadline:
            time.sleep(0.02)
        self.assertTrue(observed, "subprocess did not start")
        cancel.set()
        worker.join(timeout=8)
        self.assertFalse(worker.is_alive(), "cancel did not stop the subprocess")
        self.assertTrue(any("cancelled" in message.lower() for message in errors))
        self.assertIsNone(observed[-1])


if __name__ == "__main__":
    unittest.main()
