"""AI helpers (against a fake model server), health alerts, the conversion queue and ripping stations."""
import json
import os
import threading
import unittest
from pathlib import Path
from unittest import mock

from tests.helpers import AppCase
from tests.test_rip import HANDBRAKE, MAKEMKV, write_exec
from tests.test_web import ApiCase
from shelf2server import ai
from shelf2server.ai import AIError
from shelf2server.rip import RipError


def model(app, web, *answers):
    """Put a fake OpenAI-compatible server in front of the fake internet; returns the requests it saw."""
    seen, replies = [], list(answers)

    def fetch(url, headers=None, method="GET", data=None, timeout=20):
        if "ai.local" not in url:
            return web(url, headers, method, data, timeout)
        body = json.loads(data) if data else {}
        seen.append((url, body, headers))
        if url.endswith("/models"):
            return 200, {}, json.dumps({"data": [{"id": "qwen3.5:4b"}]}).encode()
        if url.endswith("/api/generate"):
            return 200, {}, b"{}"
        return 200, {}, json.dumps({"choices": [{"message": {"content": replies.pop(0)}}]}).encode()
    app.fetch = fetch
    app.config.update({"ai_enabled": True, "ai_url": "http://ai.local:11434/v1"})
    return seen


class Helpers(AppCase):
    def test_off_by_default(self):
        with self.assertRaises(AIError):
            self.app.ai.guess_title("x.mkv")

    def test_answers_are_parsed_and_limited(self):
        model(self.app, self.web, '<think>{"title": "no"}</think> Sure: ```{"title": "Beetlejuice", "year": "1988"}```',
              '{"text": "", "genre": "Horror", "year_from": "1980", "year_to": "soon", "status": "drop table"}', "no json here")
        self.assertEqual(self.app.ai.guess_title("bj.mkv"), ("Beetlejuice", "1988"))
        f = self.app.ai.search_filters("80s horror")
        self.assertEqual((f["genre"], f["year_from"], f["year_to"], f["status"]), ("Horror", "1980", "", ""))
        with self.assertRaises(AIError):
            self.app.ai.guess_title("x.mkv")

    def test_photo_must_be_an_image_and_model_is_checked(self):
        seen = model(self.app, self.web)
        with self.assertRaises(AIError):
            self.app.ai.read_box("http://evil/x.jpg")
        self.assertIn("available", self.app.ai.test())
        self.assertTrue(self.app.ai.unload())
        self.assertEqual(seen[-1][1]["keep_alive"], 0)
        self.assertEqual(ai.extract_json('a {"b": 1} c'), {"b": 1})


class TidyWithAI(AppCase):
    def setUp(self):
        super().setUp()
        self.root = Path(self.tmp) / "Movies"
        self.root.mkdir()
        self.app.config.update({"movies_dir": str(self.root)})
        (self.root / "bjuice_dvdrip_final.mkv").write_bytes(b"x")

    def run_tidy(self, apply):
        self.app.tidy.start(apply=apply)
        self.app.tidy.wait()
        return self.app.tidy.status()

    def test_ai_suggestion_shows_in_the_preview_and_waits_for_approval(self):
        model(self.app, self.web, '{"title": "Beetlejuice", "year": "1988"}')
        st = self.run_tidy(False)
        self.assertEqual(st["plan"][0]["source"], "AI suggestion, check it")
        self.assertTrue((self.root / "bjuice_dvdrip_final.mkv").exists())

    def test_without_a_preview_the_ai_is_never_asked(self):
        seen = model(self.app, self.web)
        self.run_tidy(True)
        self.assertEqual(seen, [])
        self.assertTrue((self.root / "bjuice_dvdrip_final.mkv").exists())


class Api(ApiCase):
    def test_search_and_box(self):
        self.app.scanner.run_once(self.app.scanner.submit("883929003556", "movie")["id"])
        model(self.app, self.app.fetch, '{"genre": "Comedy", "year_from": "1980", "year_to": "1989"}', '{"title": "Beetlejuice", "year": ""}')
        status, body = self.c.call("POST", "/api/ai/search", {"query": "80s comedies"})[:2]
        self.assertEqual((status, body["total"]), (200, 1), body)
        status, body = self.c.call("POST", "/api/ai/box", {"image": "data:image/jpeg;base64,AAAA"})[:2]
        self.assertEqual((status, body["title"]), (200, "Beetlejuice"), body)
        self.assertEqual(self.c.call("POST", "/api/ai/explain", {"kind": "rip", "job_id": 99})[0], 404)
        self.assertEqual(self.c.call("GET", "/api/alerts?now=1")[0], 200)


class Health(AppCase):
    def test_missing_folder_is_reported_once_and_again_after_recovering(self):
        sent = []
        self.app.notifier.send = lambda *a, **k: sent.append(a)
        folder = Path(self.tmp) / "Movies"
        self.app.config.update({"movies_dir": str(folder), "health_min_free_gb": 0})
        self.assertEqual(self.app.health.check()["problems"][0]["id"], "movies_dir-missing")
        self.app.health.check()
        self.assertEqual(len(sent), 1)
        folder.mkdir()
        self.assertEqual(self.app.health.check()["problems"], [])
        folder.rmdir()
        self.app.health.check()
        self.assertEqual(len(sent), 2)

    def test_low_space(self):
        self.app.config.update({"movies_dir": self.tmp, "health_min_free_gb": 10 ** 9})
        self.assertIn("movies_dir-space", [p["id"] for p in self.app.health.check()["problems"]])


@unittest.skipIf(os.name == "nt", "fake tools are POSIX scripts")
class QueueAndStations(AppCase):
    def setUp(self):
        super().setUp()
        tools = Path(self.tmp) / "bin"
        tools.mkdir()
        write_exec(tools / "makemkvcon", MAKEMKV)
        write_exec(tools / "HandBrakeCLI", HANDBRAKE)
        movies = Path(self.tmp) / "Movies"
        movies.mkdir()
        self.app.config.update({"makemkvcon_path": str(tools / "makemkvcon"), "handbrake_path": str(tools / "HandBrakeCLI"),
                                "movies_dir": str(movies), "subs_auto": False})
        self.a = self.scan("883929003556")["disc_id"]
        self.b = self.scan("025192225628")["disc_id"]

    def pend(self, disc_id):
        p = Path(self.tmp) / ("%d.mkv" % disc_id)
        p.write_bytes(b"M" * 100)
        self.app.db.mark_ripped(disc_id, str(p))

    def test_queue_converts_everything_waiting_and_survives_a_restart_file(self):
        self.pend(self.a)
        self.pend(self.b)
        st = self.app.rip.enqueue(remux=True)
        self.assertLessEqual(len(st["jobs"]), 1)
        self.app.rip.wait()
        for i in (self.a, self.b):
            self.assertTrue(self.app.db.get_disc(i)["converted_at"])
        self.assertEqual(json.loads(self.app.rip._queue_file().read_text()), [])
        with self.assertRaises(RipError):
            self.app.rip.enqueue(remux=True)

    def test_two_stations_rip_two_drives_but_not_one_drive_or_one_movie_twice(self):
        with mock.patch.dict(os.environ, {"FAKE_SLEEP": "1"}):
            self.app.rip.start(self.a, drive=0, remux=True)
            with self.assertRaises(RipError):
                self.app.rip.start(self.b, drive=1, remux=True)          # one station by default
            self.app.config.update({"rip_stations": 2})
            with self.assertRaises(RipError):
                self.app.rip.start(self.b, drive=0, remux=True)
            with self.assertRaises(RipError):
                self.app.rip.start(self.a, drive=1, remux=True)
            self.app.rip.start(self.b, drive=1, remux=True)
            self.assertEqual(len(self.app.rip.status()["jobs"]), 2)
            self.app.rip.wait()
        self.assertEqual([j["status"] for j in self.app.rip.status()["history"]], ["done", "done"])

    def test_cancel_one_job_leaves_the_other(self):
        self.app.config.update({"rip_stations": 2})
        with mock.patch.dict(os.environ, {"FAKE_SLEEP": "1"}):
            first = self.app.rip.start(self.a, drive=0, remux=True)
            self.app.rip.start(self.b, drive=1, remux=True)
            self.assertTrue(self.app.rip.cancel(first["id"]))
            self.app.rip.wait()
        by = {j["disc_id"]: j["status"] for j in self.app.rip.status()["history"]}
        self.assertEqual(by, {self.a: "cancelled", self.b: "done"})


if __name__ == "__main__":
    unittest.main()
