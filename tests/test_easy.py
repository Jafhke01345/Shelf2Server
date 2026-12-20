"""One-button Process disc, the setup check list, and the Simple/Advanced default."""
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from tests.helpers import AppCase
from tests.test_rip import HANDBRAKE, MAKEMKV, RipCase, write_exec
from shelf2server import setup
from shelf2server.app import App
from shelf2server.rip import RipError


class Process(RipCase):
    def test_rips_from_the_drive_with_a_disc_using_saved_defaults(self):
        self.app.config.update({"rip_remux_only": True})
        self.app.rip.process(self.disc)
        job = self.app.rip.wait()
        self.assertEqual(job["status"], "done", job.get("error"))
        self.assertEqual(job["drive"], 0)                                   # drive 0 has the disc; drive 1 is empty
        self.assertTrue(self.app.db.get_disc(self.disc)["converted_at"])
        self.assertTrue(any(p.suffix == ".mkv" for p in (self.movies / self.folder).iterdir()))

    def test_converts_with_the_default_preset_when_remux_is_off(self):
        self.app.config.update({"rip_remux_only": False, "rip_preset": "Fast 1080p30"})
        self.app.rip.process(self.disc)
        job = self.app.rip.wait()
        self.assertEqual(job["status"], "done", job.get("error"))
        self.assertEqual(self.app.db.get_disc(self.disc)["convert_preset"], "Fast 1080p30")

    def test_ripped_and_waiting_goes_straight_to_conversion(self):
        job = self.run_job(remux=False, preset="Broken")                     # HandBrake fails; the rip is kept
        self.assertEqual(job["status"], "failed")
        self.assertTrue(self.app.db.get_disc(self.disc)["pending_mkv"])
        self.app.config.update({"rip_remux_only": False, "rip_preset": "Fast 1080p30"})
        calls = self.log.read_text().count("disc:")
        self.app.rip.process(self.disc)
        job = self.app.rip.wait()
        self.assertEqual(job["status"], "done", job.get("error"))
        self.assertEqual(job["mode"], "convert")
        self.assertEqual(self.log.read_text().count("disc:"), calls)         # the disc was not read a second time

    def test_no_disc_in_any_drive(self):
        write_exec(self.bin / "makemkvcon", MAKEMKV.replace('"BEETLEJUICE_DISC"', '""').replace(",2,999,12,", ",0,999,12,"))
        with self.assertRaises(RipError) as cm:
            self.app.rip.process(self.disc)
        self.assertIn("Put the disc in the drive", str(cm.exception))

    def test_already_done_and_unknown(self):
        self.app.db.mark_converted(self.disc, "remux", "/x.mkv")
        with self.assertRaises(RipError) as cm:
            self.app.rip.process(self.disc)
        self.assertIn("already", str(cm.exception))
        with self.assertRaises(RipError):
            self.app.rip.process(9999)

    def test_missing_makemkv(self):
        self.app.config.update({"makemkvcon_path": "/nowhere/makemkvcon"})
        with self.assertRaises(RipError) as cm:
            self.app.rip.process(self.disc)
        self.assertIn("MakeMKV", str(cm.exception))


class Api(RipCase):
    def setUp(self):
        super().setUp()
        from tests.test_web import Client
        from shelf2server.web import make_server
        self.srv = make_server(self.app, "127.0.0.1", 0)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.c = Client(self.srv.server_address[1])

    def test_process_endpoint(self):
        self.app.config.update({"rip_remux_only": True})
        st, body, _ = self.c.call("POST", "/api/process", {"disc_id": self.disc})
        self.assertEqual(st, 200, body)
        self.app.rip.wait()
        self.assertTrue(self.app.db.get_disc(self.disc)["converted_at"])
        self.assertEqual(self.c.call("POST", "/api/process", {"disc_id": self.disc})[0], 400)    # already done
        self.assertEqual(self.c.call("POST", "/api/process", {})[0], 400)
        self.assertEqual(self.c.call("POST", "/api/process", {"disc_id": "x"})[0], 400)

    def test_setup_endpoint_and_mode_validation(self):
        st, body, _ = self.c.call("GET", "/api/setup")
        self.assertEqual(st, 200)
        ids = [c["id"] for c in body["checks"]]
        self.assertEqual(ids[:2], ["tmdb", "movies"])
        self.assertTrue(body["ready"]); self.assertTrue(body["can_process"])
        self.c.call("PUT", "/api/config", {"ui_mode": "advanced"})
        self.assertEqual(self.app.config.get("ui_mode"), "advanced")
        self.c.call("PUT", "/api/config", {"ui_mode": "<script>"})
        self.assertEqual(self.app.config.get("ui_mode"), "advanced")                         # junk is ignored
        self.c.call("PUT", "/api/config", {"setup_done": True})
        self.assertTrue(self.app.config.get("setup_done"))


class Checks(AppCase):
    def by_id(self):
        return {c["id"]: c for c in setup.checks(self.app)["checks"]}

    def test_fresh_install_needs_tmdb_and_a_movies_folder(self):
        self.app.config.update({"tmdb_api_key": "", "movies_dir": ""})
        r = setup.checks(self.app)
        self.assertFalse(r["ready"]); self.assertEqual(r["missing_required"], ["tmdb", "movies"])
        c = {x["id"]: x for x in r["checks"]}
        self.assertEqual(c["tmdb"]["need"], "required"); self.assertEqual(c["makemkv"]["need"], "optional")
        self.assertIn("themoviedb.org", c["tmdb"]["fix"]["hint"])

    def test_folder_states(self):
        self.app.config.update({"tmdb_api_key": "k" * 32, "movies_dir": "/definitely/not/here"})
        self.assertIn("does not exist", self.by_id()["movies"]["detail"])
        self.app.config.update({"movies_dir": self.tmp})
        r = setup.checks(self.app)
        self.assertTrue(r["ready"])

    def test_tools_found_and_missing(self):
        b = Path(self.tmp) / "bin"; b.mkdir()
        write_exec(b / "makemkvcon", MAKEMKV)
        self.app.config.update({"makemkvcon_path": str(b / "makemkvcon"), "handbrake_path": "/nowhere"})
        c = self.by_id()
        self.assertTrue(c["makemkv"]["ok"]); self.assertFalse(c["handbrake"]["ok"])
        self.assertEqual(c["handbrake"]["detail"], "Not found")

    def test_install_commands_follow_the_distro(self):
        for ident, like, expect in (("endeavouros", "arch", "sudo pacman -S handbrake-cli"), ("ubuntu", "debian", "sudo apt install handbrake-cli")):
            f = Path(self.tmp) / ("os-" + ident)
            f.write_text('NAME="X"\nID=%s\nID_LIKE="%s"\n' % (ident, like))
            fam = setup.distro_family(str(f))
            self.assertEqual(setup.INSTALL[fam]["handbrake"], expect)
        self.assertEqual(setup.distro_family("/no/such/file"), "")
        with mock.patch("shelf2server.setup.distro_family", return_value="arch"):
            self.app.config.update({"handbrake_path": "/nowhere"})
            self.assertEqual(self.by_id()["handbrake"]["fix"]["command"], "sudo pacman -S handbrake-cli")
        with mock.patch("shelf2server.setup.distro_family", return_value=""):
            f = self.by_id()["handbrake"]["fix"]
            self.assertEqual(f["command"], ""); self.assertTrue(f["hint"])

    def test_checks_never_leak_secrets(self):
        self.app.config.update({"tmdb_api_key": "SECRETSECRETSECRET1234", "compsniper_key": "cs_live_zzzz"})
        self.assertNotIn("SECRETSECRET", json.dumps(setup.checks(self.app)))
        self.assertNotIn("cs_live_zzzz", json.dumps(setup.checks(self.app)))


class Mode(unittest.TestCase):
    def test_new_install_is_simple(self):
        a = App(tempfile.mkdtemp(), fetch=lambda *x, **k: (404, {}, b"{}"), start_workers=False)
        self.assertEqual((a.config.get("ui_mode"), a.config.get("setup_done")), ("simple", False))
        a.close()

    def test_reopening_with_discs_picks_advanced_and_a_choice_is_kept(self):
        d = tempfile.mkdtemp()
        a = App(d, fetch=lambda *x, **k: (404, {}, b"{}"), start_workers=False)
        a.db.add_disc({"title": "Alien", "year": "1979", "upc": "012345678905"})
        a.config.update({"ui_mode": ""})
        a.close()
        b = App(d, fetch=lambda *x, **k: (404, {}, b"{}"), start_workers=False)
        self.assertEqual((b.config.get("ui_mode"), b.config.get("setup_done")), ("advanced", True))
        b.config.update({"ui_mode": "simple"})
        b.close()
        c = App(d, fetch=lambda *x, **k: (404, {}, b"{}"), start_workers=False)
        self.assertEqual(c.config.get("ui_mode"), "simple")
        c.close()


if __name__ == "__main__":
    unittest.main()
