import json
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from pathlib import Path

from tests.helpers import AppCase
from shelf2server.restoration import (RestorationError, RestorationService, _is_nvenc_error, _nvidia_gpu_index,
                                       _video2x_devices, _is_telecine_candidate, _run, probe_media)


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
        with patch("shelf2server.restoration._run", return_value=json.dumps(payload)) as run:
            result = probe_media("sample.mkv", "ffprobe")
            run.assert_called_once()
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


    def test_nvidia_gpu_selection_avoids_integrated_device_zero(self):
        listing = "0. AMD Radeon Graphics\n1. NVIDIA GeForce RTX 5090\n2. Intel Graphics"
        self.assertEqual(_nvidia_gpu_index(listing), "1")
        self.assertIsNone(_nvidia_gpu_index("0. AMD Radeon Graphics"))

    def test_video2x_device_listing_preserves_indices_and_vendors(self):
        devices = _video2x_devices(
            "0. AMD Radeon Graphics\\n1. NVIDIA GeForce RTX 5090\\n2. Intel Graphics"
        )
        self.assertEqual([d["index"] for d in devices], ["0", "1", "2"])
        self.assertEqual(devices[0]["vendor"], "AMD")
        self.assertEqual(devices[1]["name"], "NVIDIA GeForce RTX 5090")
        self.assertEqual(devices[1]["vendor"], "NVIDIA")
        self.assertEqual(devices[2]["vendor"], "Intel")

    def test_nvenc_fallback_detects_driver_and_encoder_errors(self):
        self.assertTrue(_is_nvenc_error("Cannot load libnvidia-encode.so.1"))
        self.assertTrue(_is_nvenc_error("Unknown encoder 'h264_nvenc'"))
        self.assertFalse(_is_nvenc_error("Invalid subtitle stream"))

    def test_status_reports_live_elapsed_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            service = RestorationService(SimpleNamespace(data_dir=tmp))
            service.job = {"status": "upscaling", "started_at": time.time() - 4}
            status = service.status()
        self.assertGreaterEqual(status["job"]["elapsed_seconds"], 3)
        self.assertLess(status["job"]["elapsed_seconds"], 10)

    def test_worker_setup_failure_marks_job_failed(self):
        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "not-a-directory"
            blocker.write_text("block", encoding="utf-8")
            service = RestorationService(SimpleNamespace(data_dir=tmp, stopping=threading.Event()))
            service.work_root = blocker / "restoration"
            job = {"id": "setup-failure", "source": str(Path(tmp) / "input.mkv"),
                   "output": str(Path(tmp) / "output.mkv"), "status": "starting",
                   "started_at": time.time()}
            service.job = dict(job)
            service._work(job, {"model": "", "source": "any"}, "off")
            self.assertEqual(service.job["status"], "failed")
            self.assertIn("error", service.job)
            self.assertEqual(len(service.history), 1)


class RestorationLiveState(AppCase):
    def test_live_state_includes_restoration_status_and_elapsed_time(self):
        self.app.restoration.job = {
            "id": "live-test", "status": "upscaling", "stage": "video2x",
            "percent": 0, "message": "Running Video2X",
            "started_at": time.time() - 4,
        }
        state = self.app.live_state()
        self.assertEqual(state["restoration"]["id"], "live-test")
        self.assertEqual(state["restoration"]["status"], "upscaling")
        self.assertGreaterEqual(state["restoration"]["elapsed_seconds"], 3)



if __name__ == "__main__":
    unittest.main()
