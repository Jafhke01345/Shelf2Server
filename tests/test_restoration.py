import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from pathlib import Path

from tests.helpers import AppCase
from shelf2server.portability import export_csv, import_csv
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
            "0. AMD Radeon Graphics\n\tType: Integrated GPU\n1. NVIDIA GeForce RTX 5090\n2. Intel Graphics"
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


# Accepts only options that Video2X 6.4 really has, then enlarges the picture with FFmpeg.
VIDEO2X = r'''#!%(py)s
import subprocess, sys
a = sys.argv[1:]
NO_COPY = %(no_copy)r
if a == ["--help"]:
    print("\\n".join("  %%s  Do not copy" %% o for o in NO_COPY))
    sys.exit(0)
if "--no-progress" not in a and "-i" in a:
    for n in (1, 2):
        print("\\r\\033[Kframe=%%d/2 (%%d.00%%%%); fps=1.00; elapsed=00:00:01; remaining=00:00:0%%d" %% (n, n * 50, 2 - n), end="", flush=True)
if a == ["--list-devices"]:
    print("0. Fake GPU\\n\\tType: Discrete GPU")
    sys.exit(0)
opts = {}
while a:
    k = a.pop(0)
    if k in NO_COPY + ("--no-progress",):
        opts[k] = True
    elif k in ("-i", "-o", "-p", "-s", "-d", "--realesrgan-model"):
        opts[k] = a.pop(0)
    else:
        sys.exit("unrecognised option " + k)
sys.exit(subprocess.call(["ffmpeg", "-v", "error", "-y", "-i", opts["-i"], "-an", "-sn",
                          "-vf", "scale=iw*%%s:ih*%%s" %% (opts["-s"], opts["-s"]), "-c:v", "libx264", "-preset", "ultrafast", opts["-o"]]))
'''

FFMPEG_HERE = shutil.which("ffmpeg") and shutil.which("ffprobe") and sys.platform != "win32"


@unittest.skipUnless(FFMPEG_HERE, "needs real ffmpeg and ffprobe")
class RestorationEndToEnd(AppCase):
    no_copy = ("--no-copy-streams",)          # Video2X 6.4.0

    def setUp(self):
        super().setUp()
        self.movies = Path(self.tmp) / "Movies" / "Home (2001)"
        self.movies.mkdir(parents=True)
        fake = Path(self.tmp) / "bin" / "video2x"
        fake.parent.mkdir()
        fake.write_text(VIDEO2X % {"py": sys.executable, "no_copy": self.no_copy})
        fake.chmod(0o755)
        env = patch.dict(os.environ, {"PATH": str(fake.parent) + os.pathsep + os.environ["PATH"]})
        env.start()
        self.addCleanup(env.stop)
        self.app.config.update({"movies_dir": str(self.movies.parent), "restoration_encoder": "cpu"})

    def make(self, name, interlaced=False):
        srt = Path(self.tmp) / "s.srt"
        srt.write_text("1\n00:00:00,100 --> 00:00:00,900\nHello\n")
        path = self.movies / name
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=352x240:rate=30000/1001:duration=1",
                        "-f", "lavfi", "-i", "sine=duration=1", "-i", str(srt), "-map", "0", "-map", "1", "-map", "2",
                        "-c:v", "libx264", "-preset", "ultrafast"] + (["-flags", "+ilme+ildct", "-x264opts", "tff=1"] if interlaced else []) +
                       ["-c:a", "aac", "-c:s", "mov_text" if name.endswith(".mp4") else "srt", str(path)], check=True)
        return path

    def restore(self, source, profile="dvd_live_action", **kw):
        self.app.restoration.start(str(source), profile, **kw)
        self.app.restoration._thread.join(60)
        job = self.app.restoration.job
        self.assertEqual(job["status"], "done", job)
        return Path(job["output"])

    def streams(self, path):
        out = subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(path)], capture_output=True, text=True).stdout
        return {s["codec_type"]: s for s in json.loads(out)["streams"]}

    def test_upscale_keeps_audio_and_mp4_subtitles(self):
        out = self.restore(self.make("Home (2001).mp4"))
        self.assertEqual(out.name, "Home (2001) - Restored.mkv")
        got = self.streams(out)
        self.assertEqual((got["video"]["width"], got["subtitle"]["codec_name"]), (1920, "subrip"))      # DVD profiles target 1920 wide
        self.assertIn("audio", got)

    def test_video2x_progress_reaches_the_job(self):
        seen, update = [], self.app.restoration._update

        def record(**values):
            seen.append(values.get("percent"))
            update(**values)

        with patch.object(self.app.restoration, "_update", record):
            self.restore(self.make("Home (2001).mp4"))
        self.assertIn(100.0, seen)

    def test_queued_movies_run_one_after_another(self):
        first, second = self.make("One.mkv"), self.make("Two.mkv")
        queue = self.app.restoration
        self.assertIsNotNone(queue.add(str(first), "conservative"))
        queue.add(str(second), "conservative")
        outputs = [first.with_name("One - Restored.mkv"), second.with_name("Two - Restored.mkv")]
        deadline = time.time() + 60
        while time.time() < deadline and not (all(o.exists() for o in outputs) and queue._running is None):
            time.sleep(0.05)
        self.assertTrue(all(o.exists() for o in outputs), queue.status())
        self.assertEqual(json.loads(queue.queue_file.read_text()), {"running": None, "queue": []})

    def test_queue_a_whole_season_from_the_tv_folder(self):
        season = Path(self.tmp) / "TV" / "Show" / "Season 01"
        season.mkdir(parents=True)
        self.app.config.update({"tv_dir": str(Path(self.tmp) / "TV")})
        movie = self.make("a.mkv")
        for name in ("E01", "E02", "E03"):
            (season / (name + ".mkv")).write_bytes(movie.read_bytes())
        (season / "E03 - Restored.mkv").write_bytes(b"done before")
        queue = self.app.restoration
        self.assertIn("TV: Show/Season 01", [f["label"] for f in queue.library()["folders"]])
        self.assertEqual(queue.add_folder(str(season), "conservative")["added"], 2)
        with self.assertRaises(RestorationError):
            queue.add_folder(str(season.parents[1].parent), "conservative")
        deadline = time.time() + 60
        while time.time() < deadline and not (queue._running is None and not queue._queue and (season / "E02 - Restored.mkv").exists()):
            time.sleep(0.05)
        self.assertTrue((season / "E01 - Restored.mkv").exists() and (season / "E02 - Restored.mkv").exists(), queue.status())
        self.assertEqual((season / "E03 - Restored.mkv").read_bytes(), b"done before")

    def test_picker_lists_only_the_movies_folder(self):
        movie = self.make("Home (2001).mkv")
        (self.movies / "notes.txt").write_text("x")
        outside = Path(self.tmp) / "secret.mkv"
        outside.write_bytes(b"x")
        try:
            (self.movies / "link.mkv").symlink_to(outside)
        except OSError:
            pass                                    # no symlinks on this system
        r = self.app.restoration
        self.assertEqual([f["label"] for f in r.library()["files"]], ["Home (2001)/Home (2001).mkv"])
        top = r.browse("")
        self.assertEqual((top["parent"], [f["name"] for f in top["folders"]]), (None, ["Home (2001)"]))
        inner = r.browse("Home (2001)")
        self.assertEqual((inner["parent"], [f["path"] for f in inner["files"]]), ("", [str(movie.resolve())]))
        for bad in ("..", "/", "Home (2001)/../..", "nope"):
            with self.assertRaises(RestorationError):
                r.browse(bad)

    def test_cancel_is_not_reported_as_a_failure(self):
        def killed(args, timeout=86400, on_output=None):
            if "-i" not in args:
                return ""
            self.app.restoration.cancel()
            raise RestorationError("video2x failed: [0 Some GPU] fp16-p/s/u/a=1/1/1/1")

        with patch.object(self.app.restoration, "_run_step", killed):
            self.app.restoration.start(str(self.make("Home (2001).mp4")), "dvd_live_action")
            self.app.restoration._thread.join(60)
        job = self.app.restoration.job
        self.assertEqual((job["status"], job["message"], job["error"]), ("cancelled", "Restoration cancelled", ""))

    def test_fast_live_action_profile(self):
        out = self.restore(self.make("Home (2001).mp4"), "dvd_live_action_fast")
        self.assertEqual(self.streams(out)["video"]["width"], 1920)

    def test_newer_video2x_split_copy_options(self):
        fake = Path(self.tmp) / "bin" / "video2x"
        fake.write_text(VIDEO2X % {"py": sys.executable, "no_copy": ("--no-copy-audio-streams", "--no-copy-subtitle-streams")})
        self.assertIn("audio", self.streams(self.restore(self.make("Home (2001).mp4"))))

    def test_conservative_copies_the_picture(self):
        out = self.restore(self.make("Home (2001).mkv"), "conservative")
        self.assertEqual(self.streams(out)["video"]["width"], 352)

    def test_interlaced_home_video_keeps_every_frame(self):
        source = self.make("Home (2001).mkv", interlaced=True)
        def frames(path):
            return int(subprocess.run(["ffprobe", "-v", "error", "-count_frames", "-select_streams", "v", "-show_entries",
                                       "stream=nb_read_frames", "-of", "csv=p=0", str(path)], capture_output=True, text=True).stdout.strip().strip(","))
        self.assertEqual(frames(self.restore(source, "conservative")), frames(source))

    def test_publishes_on_a_disk_without_hard_links(self):
        with patch("os.link", side_effect=OSError(95, "not supported")):
            out = self.restore(self.make("Home (2001).mkv"), "conservative")
        self.assertTrue(out.is_file())
        self.assertEqual(list(self.movies.glob("*.part")), [])

    def test_bad_output_is_refused_before_any_work(self):
        source = self.make("Home (2001).mkv")
        for bad in (str(self.movies / "x.nfo"), str(self.movies / "missing" / "x.mkv"), str(source)):
            with self.assertRaises(RestorationError):
                self.app.restoration.start(str(source), output=bad)


class LibraryFieldsInCsv(AppCase):
    def test_categories_survive_export_and_import(self):
        self.app.db.add_disc({"title": "Reel", "library_type": "custom", "custom_category": "War footage"})
        text = export_csv(self.app.db.all_discs())
        self.app.db.delete_discs([d["id"] for d in self.app.db.all_discs()])
        import_csv(self.app.db, text)
        d = self.app.db.all_discs()[0]
        self.assertEqual((d["library_type"], d["custom_category"], d["include_in_value"]), ("custom", "War footage", 0))


if __name__ == "__main__":
    unittest.main()
