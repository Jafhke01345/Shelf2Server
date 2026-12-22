"""Hands-free flow: main-title choice, auto-rip on disc insert, eject, Jellyfin library refresh, notifications."""
import json
import unittest
from unittest import mock

from tests.test_rip import RipCase
from tests.helpers import AppCase
from shelf2server import rip


def t(i, minutes, chapters=10, size=1000):
    return {"id": i, "seconds": int(minutes * 60), "chapters": chapters, "size": size}


class PickMain(unittest.TestCase):
    def test_runtime_beats_longest(self):
        # A 3-hour "play all" bonus title would win on length; the TMDB runtime picks the film.
        tid, why, sure = rip.pick_main([t(0, 180), t(1, 92, 28), t(2, 5)], 92)
        self.assertEqual((tid, sure), (1, True))
        self.assertIn("92-minute", why)

    def test_decoy_playlists_flagged_uncertain(self):
        titles = [t(i, 118, chapters=20 if i == 7 else 12) for i in range(3, 12)]
        tid, why, sure = rip.pick_main(titles, 118)
        self.assertEqual((tid, sure), (7, False))
        self.assertIn("copy-protection", why)

    def test_no_runtime_falls_back_to_longest(self):
        self.assertEqual(rip.pick_main([t(0, 3), t(1, 100)], 0)[:3:2], (1, True))
        self.assertFalse(rip.pick_main([t(0, 20)], 0)[2])
        self.assertEqual(rip.pick_main([], 90)[0], None)

    def test_eject_commands(self):
        with mock.patch("shutil.which", lambda n: "/usr/bin/" + n):
            self.assertEqual(rip.eject_command("/dev/sr0", "linux"), ["eject", "/dev/sr0"])
            self.assertEqual(rip.eject_command("", "darwin"), ["drutil", "tray", "eject"])
            self.assertIn("Eject", rip.eject_command("D:", "win32")[-1])
            self.assertIsNone(rip.eject_command("D:; rm -rf /", "win32"))
        with mock.patch("shutil.which", lambda n: None):
            self.assertIsNone(rip.eject_command("/dev/sr0", "linux"))


class AutoRipFlow(RipCase):
    def setUp(self):
        super().setUp()
        self.app.config.update({"autorip": True, "rip_remux_only": True})
        self.states = {"/dev/sr0": False}
        self.app.autorip.states = lambda: dict(self.states)

    def test_scan_then_insert_rips_the_scanned_movie(self):
        self.assertEqual(self.app.autorip.poll_once(), "empty")
        self.states["/dev/sr0"] = True
        self.assertEqual(self.app.autorip.poll_once(), "started")
        job = self.app.rip.wait()
        self.assertEqual(job["status"], "done", job)
        self.assertEqual(job["disc_id"], self.disc)
        self.assertTrue(job["title_sure"])
        # Same disc still in the drive: not ripped twice
        self.assertIn(self.app.autorip.poll_once(), ("unchanged", "nothing"))

    def test_insert_then_scan(self):
        self.app.db._run("UPDATE discs SET created_at='2000-01-01T00:00:00Z'")     # old scan: not "the one in your hand"
        self.states["/dev/sr0"] = True
        self.assertEqual(self.app.autorip.poll_once(), "waiting")
        self.assertIn("scan its barcode", self.app.autorip.status()["last"])
        d = self.scan("025192225628")       # E.T.
        job = self.app.rip.wait()
        self.assertEqual((job["status"], job["disc_id"]), ("done", d["disc_id"]), job)

    def test_queue_takes_priority(self):
        other = self.scan("025192225628")["disc_id"]
        self.app.autorip.enqueue([self.disc])
        self.states["/dev/sr0"] = True
        self.app.autorip.poll_once()
        self.assertEqual(self.app.rip.wait()["disc_id"], self.disc)
        self.assertNotEqual(other, self.disc)

    def test_off_by_default(self):
        self.app.config.update({"autorip": False})
        self.states["/dev/sr0"] = True
        self.assertEqual(self.app.autorip.poll_once(), "idle")


class Refresh(AppCase):
    def test_debounced_library_refresh(self):
        calls = []
        orig = self.app.fetch

        def fetch(url, headers=None, method="GET", data=None, timeout=20):
            if url.endswith("/Library/Refresh"):
                calls.append(method)
                return 204, {}, b""
            return orig(url, headers, method, data, timeout)
        self.app.fetch = fetch
        self.app.config.update({"jellyfin_url": "http://jf.local:8096", "jellyfin_api_key": "jfkey"})
        self.assertTrue(self.app.after_import(delay=0.05))
        self.assertTrue(self.app.after_import(delay=0.05))      # merged into the first
        self.app._refresh_timer.join(2)
        self.assertEqual(calls, ["POST"])
        self.app.config.update({"jellyfin_auto_refresh": False})
        self.assertFalse(self.app.after_import())

    def test_notification_sent_for_review(self):
        sent = []
        orig = self.app.fetch

        def fetch(url, headers=None, method="GET", data=None, timeout=20):
            if "ntfy" in url:
                sent.append(data)
                return 200, {}, b""
            return orig(url, headers, method, data, timeout)
        self.app.fetch = fetch
        self.app.config.update({"notify_url": "https://ntfy.sh/shelf"})
        self.app.notifier.send("review", "Disc needs review", "hello", wait=True)
        self.assertEqual(sent, [b"hello"])
        self.app.notifier.send("insert", "x", "not subscribed", wait=True)
        self.assertEqual(len(sent), 1)
        self.assertIn("insert", json.dumps(sorted(__import__("shelf2server.notify", fromlist=["x"]).EVENTS)))


if __name__ == "__main__":
    unittest.main()
