"""The upscaling queue: waits its turn, survives a restart, and does not loop forever on a job that keeps dying."""
import json
import threading
import unittest
from pathlib import Path

from shelf2server.restoration import RestorationError, RestorationService
from tests.helpers import AppCase


class Queue(AppCase):
    def setUp(self):
        super().setUp()
        self.movies = Path(self.tmp) / "Movies"
        self.movies.mkdir()
        self.app.config.update({"movies_dir": str(self.movies)})
        for name in ("a.mkv", "b.mkv", "c.mkv"):
            (self.movies / name).write_bytes(b"v")
        self.go, self.ran = threading.Event(), []
        self.addCleanup(self.go.set)
        self.patch(self.app.restoration)

    def patch(self, service):
        """Stand in for the encoder: wait to be released, then finish the way the real worker does."""
        service.tools = lambda: {"ffmpeg": "ffmpeg", "ffprobe": "ffprobe", "video2x": "video2x"}

        def work(job, spec, deinterlace):
            self.ran.append(Path(job["source"]).name)
            self.go.wait(20)
            service._update(status="done")
            with service.lock:
                service._running = None
                service._save_queue()
            service.pump()
        service._work = work

    def add(self, name):
        return self.app.restoration.add(str(self.movies / name), "conservative")

    def saved(self):
        return json.loads(self.app.restoration.queue_file.read_text())

    def names(self, service):
        return [q["name"] for q in service.status()["queue"]]

    def test_waits_in_line_and_is_saved(self):
        self.assertIsNotNone(self.add("a.mkv"))
        self.assertIsNone(self.add("b.mkv"))
        self.assertIsNone(self.add("c.mkv"))
        with self.assertRaises(RestorationError):
            self.add("b.mkv")
        self.assertEqual(self.names(self.app.restoration), ["b.mkv", "c.mkv"])
        self.assertTrue(self.saved()["running"]["source"].endswith("a.mkv"))
        self.app.restoration.remove(self.app.restoration.status()["queue"][1]["id"])
        self.go.set()
        for _ in range(200):
            if self.ran == ["a.mkv", "b.mkv"] and self.saved() == {"running": None, "queue": []}:
                break
            threading.Event().wait(0.02)
        self.assertEqual(self.ran, ["a.mkv", "b.mkv"])

    def test_an_interrupted_job_comes_back_first_but_not_forever(self):
        self.add("a.mkv")
        self.add("b.mkv")
        part = self.movies / "a - Restored.mkv.part"
        part.write_bytes(b"half")
        after = RestorationService(self.app)            # as if the app had been closed part way
        self.assertEqual(self.names(after), ["a.mkv", "b.mkv"])
        self.assertFalse(part.exists())
        data = self.saved()
        data["running"]["attempts"] = 2
        after.queue_file.write_text(json.dumps(data))
        third = RestorationService(self.app)
        self.assertEqual(self.names(third), ["b.mkv"])
        self.assertIn("interrupted", third.status()["queue_note"])

    def test_a_movie_that_has_gone_is_skipped(self):
        self.add("a.mkv")
        self.add("b.mkv")
        self.add("c.mkv")
        (self.movies / "b.mkv").unlink()
        self.go.set()
        for _ in range(200):
            if "c.mkv" in self.ran:
                break
            threading.Event().wait(0.02)
        self.assertEqual(self.ran, ["a.mkv", "c.mkv"])
        self.assertIn("Skipped b.mkv", self.app.restoration.status()["queue_note"])


if __name__ == "__main__":
    unittest.main()
