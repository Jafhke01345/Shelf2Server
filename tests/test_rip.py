"""Ripping tests. makemkvcon and HandBrakeCLI are replaced by small scripts that print what the real
programs print (per MakeMKV's usage.txt) and write tiny files, so the whole pipeline runs for real."""
import os
import stat
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

from tests.helpers import AppCase
from tests.test_web import ApiCase
from shelf2server import rip
from shelf2server.rip import RipError

MAKEMKV = r'''#!%(py)s
import os, sys, time
cmd = [a for a in sys.argv[1:] if not a.startswith("-")]
if cmd[0] == "info" and cmd[1] == "disc:9999":
    print('MSG:1005,0,1,"MakeMKV v1.17.7 linux(x64-release) started","%%1 started","MakeMKV"')
    print('DRV:0,2,999,12,"BD-RE Fake Drive 1.0","BEETLEJUICE_DISC","/dev/sr0"')
    print('DRV:1,0,999,0,"Empty Drive","",""')
    print('DRV:2,256,999,0,"","",""')
elif cmd[0] == "info":
    if os.environ.get("FAKE_NODISC"):
        print('MSG:2010,0,0,"Failed to open disc","x"'); sys.exit(1)
    print('CINFO:1,6206,"DVD disc"')
    print('CINFO:2,0,"Beetlejuice"')
    print('CINFO:32,0,"BEETLEJUICE_DISC"')
    print('TCOUT:3')
    for n, name, ch, dur, gb, size in ((0, "Trailer", 1, "0:03:00", "0.2 GB", 200000),
                                       (1, "Beetlejuice", 28, "1:32:05", "4.1 GB", 4400000),
                                       (2, "Making of", 6, "0:10:00", "0.5 GB", 500000)):
        print('TINFO:%%d,2,0,"%%s"' %% (n, name)); print('TINFO:%%d,8,0,"%%d"' %% (n, ch))
        print('TINFO:%%d,9,0,"%%s"' %% (n, dur)); print('TINFO:%%d,10,0,"%%s"' %% (n, gb))
        print('TINFO:%%d,11,0,"%%d"' %% (n, size)); print('TINFO:%%d,27,0,"title_t%%02d.mkv"' %% (n, n))
elif cmd[0] == "mkv":
    open(os.environ.get("FAKE_LOG", os.devnull), "a").write(" ".join(sys.argv[1:]) + "\n")
    out = cmd[3]
    print('PRGT:5018,0,"Saving to MKV file"')
    print('PRGC:5017,0,"Saving title %%s"' %% cmd[2])
    for v in (0, 16384, 32768):
        print("PRGV:%%d,%%d,65536" %% (v, v)); sys.stdout.flush()
    if os.environ.get("FAKE_SLEEP"):
        time.sleep(float(os.environ["FAKE_SLEEP"]))
    if os.environ.get("FAKE_FAIL"):
        print('MSG:5003,0,1,"Failed to save title 1 to file","x"'); sys.exit(1)
    open(os.path.join(out, "title_t%%02d.mkv" %% int(cmd[2])), "wb").write(b"M" * 2000)
    print("PRGV:65536,65536,65536")
    print('MSG:5005,0,1,"1 titles saved","x"')
'''

HANDBRAKE = r'''#!%(py)s
import sys
a = sys.argv[1:]
if "--preset-list" in a:
    sys.stderr.write("General/\n    Very Fast 1080p30\n        Fast, small, 1080p.\n    Fast 1080p30\n        Balanced.\nWeb/\n    Gmail Large 3 Minutes 720p30\n")
    sys.exit(0)
import os, time
open(os.environ.get("FAKE_LOG", os.devnull), "a").write("HB " + " ".join(a) + "\n")
src, out = a[a.index("-i") + 1], a[a.index("-o") + 1]
preset = a[a.index("--preset") + 1] if "--preset" in a else "custom"
sys.stdout.write("Encoding: task 1 of 1, 10.00 %% (50 fps)\rEncoding: task 1 of 1, 60.00 %% (50 fps)\r")
sys.stdout.flush()
if os.environ.get("FAKE_HB_SLEEP"):
    time.sleep(float(os.environ["FAKE_HB_SLEEP"]))
if preset == "Broken":
    sys.stderr.write("libhb: encoder failed\n"); sys.exit(3)
open(out, "wb").write(b"E" * 500)
'''


def write_exec(path, text):
    if sys.platform == "win32":      # these stand-in programs are #! scripts; Windows cannot run them directly
        raise unittest.SkipTest("needs POSIX stand-in programs")
    Path(path).write_text(text % {"py": sys.executable})
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)


class Parsing(unittest.TestCase):
    def test_parse_line_handles_quotes_and_escapes(self):
        tag, f = rip.parse_line('MSG:5003,0,1,"Failed \\"title\\" 1, sorry","fmt","1"\n')
        self.assertEqual(tag, "MSG")
        self.assertEqual(f[3], 'Failed "title" 1, sorry')
        self.assertEqual(rip.parse_line("garbage")[0], None)

    def test_duration(self):
        self.assertEqual(rip.parse_duration("1:32:05"), 5525)
        self.assertEqual(rip.parse_duration("0:03:00"), 180)
        self.assertEqual(rip.parse_duration(""), 0)
        self.assertEqual(rip.parse_duration("abc"), 0)

    def test_drives_skip_empty_slots_and_flag_discs(self):
        d = rip.parse_drives(['DRV:0,2,999,12,"BD-RE X","MY_DISC","/dev/sr0"', 'DRV:1,0,999,0,"Empty","",""',
                              'DRV:2,256,999,0,"","",""', "MSG:1,2,3"])
        self.assertEqual([(x["index"], x["present"], x["device"]) for x in d], [(0, True, "/dev/sr0"), (1, False, "")])

    def test_titles_pick_the_longest_not_the_first_or_biggest_id(self):
        lines = ['CINFO:2,0,"Disc"', 'TINFO:0,9,0,"0:03:00"', 'TINFO:1,9,0,"1:32:05"', 'TINFO:1,11,0,"4400000"',
                 'TINFO:2,9,0,"1:32:05"', 'TINFO:2,11,0,"9000000"', 'TINFO:3,9,0,"0:00:00"', "TINFO:bad,x"]
        info = rip.parse_titles(lines)
        self.assertEqual(info["main"], 2)  # tie on length -> the larger one
        self.assertEqual(info["disc_name"], "Disc")
        self.assertEqual([t["id"] for t in info["titles"]], [0, 1, 2])  # zero-length title dropped

    def test_titles_empty(self):
        self.assertIsNone(rip.parse_titles(["MSG:1,2,3"])["main"])

    def test_presets(self):
        text = "General/\n    Very Fast 1080p30\n        Fast, small.\n    Fast 1080p30\n        Balanced.\nWeb/\n    Gmail Large 3 Minutes 720p30\n"
        self.assertEqual(rip.parse_presets(text), ["Very Fast 1080p30", "Fast 1080p30", "Gmail Large 3 Minutes 720p30"])


class RipCase(AppCase):
    def setUp(self):
        super().setUp()
        self.bin = Path(self.tmp) / "bin"
        self.bin.mkdir()
        write_exec(self.bin / "makemkvcon", MAKEMKV)
        write_exec(self.bin / "HandBrakeCLI", HANDBRAKE)
        self.movies = Path(self.tmp) / "Movies"
        self.movies.mkdir()
        self.app.config.update({"makemkvcon_path": str(self.bin / "makemkvcon"),
                                "handbrake_path": str(self.bin / "HandBrakeCLI"),
                                "movies_dir": str(self.movies), "rip_staging_dir": str(Path(self.tmp) / "stage")})
        self.log = Path(self.tmp) / "calls.log"
        env = mock.patch.dict(os.environ, {"FAKE_LOG": str(self.log)})
        env.start()
        self.addCleanup(env.stop)
        self.disc = self.scan("883929003556")["disc_id"]
        self.folder = "Beetlejuice (1988) [tmdbid-605]"

    def run_job(self, **kw):
        self.app.rip.start(self.disc, **kw)
        return self.app.rip.wait()

    def staged(self):
        """Leftover per-job working folders (there should be none once a job is over)."""
        stage = Path(self.tmp) / "stage"
        return list(stage.glob("job-*")) if stage.exists() else []

    def pending(self):
        d = Path(self.tmp) / "stage" / "pending"
        return list(d.glob("*.mkv")) if d.exists() else []


class Pipeline(RipCase):
    def test_remux_end_to_end(self):
        job = self.run_job(remux=True)
        self.assertEqual(job["status"], "done", job)
        final = self.movies / self.folder / "Beetlejuice (1988).mkv"
        self.assertEqual(final.read_bytes(), b"M" * 2000)
        self.assertEqual(os.path.realpath(job["output"]), os.path.realpath(str(final)))     # macOS temp dirs are symlinks
        self.assertTrue((self.movies / self.folder / "movie.nfo").exists())
        self.assertTrue((self.movies / self.folder / "poster.jpg").exists())
        self.assertFalse(list((self.movies / self.folder).glob("*.part")))
        self.assertEqual(self.staged(), [])
        self.assertTrue(self.app.db.get_disc(self.disc)["ripped_at"])
        self.assertEqual(self.app.db.stats()["ripped"], 1)
        # it ripped title 1, the 1h32 feature, not the trailer, and used the first drive
        self.assertIn("disc:0 1 ", self.log.read_text())
        self.assertEqual(job["percent"], 100.0)
        self.assertEqual(self.pending(), [])
        self.assertEqual(self.app.db.get_disc(self.disc)["convert_preset"], "remux")
        st = self.app.db.stats()
        self.assertEqual((st["not_ripped"], st["not_converted"], st["ready"]), (0, 0, 1))

    def test_encode_end_to_end(self):
        job = self.run_job(remux=False, preset="Fast 1080p30")
        self.assertEqual(job["status"], "done", job)
        final = self.movies / self.folder / "Beetlejuice (1988).mkv"
        self.assertEqual(final.read_bytes(), b"E" * 500)
        self.assertEqual(self.staged(), [])

    def test_uses_config_defaults(self):
        self.app.config.update({"rip_remux_only": False, "rip_preset": "Fast 1080p30"})
        job = self.run_job()
        self.assertFalse(job["remux"])
        self.assertEqual(job["preset"], "Fast 1080p30")
        self.assertEqual(job["status"], "done")

    def test_explicit_title_and_drive(self):
        job = self.run_job(remux=True, title=2, drive=0)
        self.assertEqual(job["status"], "done")
        self.assertIn("disc:0 2 ", self.log.read_text())

    def test_title_not_on_disc(self):
        job = self.run_job(remux=True, title=9)
        self.assertEqual(job["status"], "failed")
        self.assertIn("not on this disc", job["error"])

    def test_makemkv_failure_is_reported_and_cleaned(self):
        with mock.patch.dict(os.environ, {"FAKE_FAIL": "1"}):
            job = self.run_job(remux=True)
        self.assertEqual(job["status"], "failed")
        self.assertIn("Failed to save title", job["error"])
        self.assertEqual(self.staged(), [])
        self.assertFalse((self.movies / self.folder / "Beetlejuice (1988).mkv").exists())
        self.assertIsNone(self.app.db.get_disc(self.disc)["ripped_at"])

    def test_no_disc(self):
        with mock.patch.dict(os.environ, {"FAKE_NODISC": "1"}):
            job = self.run_job(remux=True)
        self.assertEqual(job["status"], "failed")
        self.assertIn("No titles found", job["error"])

    def test_handbrake_failure_keeps_the_rip_and_convert_retries(self):
        job = self.run_job(remux=False, preset="Broken")
        self.assertEqual(job["status"], "failed")
        self.assertIn("HandBrake failed", job["error"])
        self.assertIn("waiting for conversion", job["error"])
        self.assertEqual(self.staged(), [])
        self.assertEqual([p.read_bytes() for p in self.pending()], [b"M" * 2000])
        d = self.app.db.get_disc(self.disc)
        self.assertTrue(d["ripped_at"])
        self.assertIsNone(d["converted_at"])
        self.assertEqual([w["id"] for w in self.app.rip.status()["waiting"]], [self.disc])
        st = self.app.db.stats()
        self.assertEqual((st["not_ripped"], st["not_converted"], st["ready"]), (0, 1, 0))
        self.assertFalse((self.movies / self.folder / "Beetlejuice (1988).mkv").exists())
        # ripping again is refused; convert picks the kept file up
        with self.assertRaisesRegex(RipError, "Convert now"):
            self.app.rip.start(self.disc, remux=True)
        self.app.rip.convert(self.disc, preset="Fast 1080p30")
        job = self.app.rip.wait()
        self.assertEqual(job["status"], "done", job)
        self.assertEqual((self.movies / self.folder / "Beetlejuice (1988).mkv").read_bytes(), b"E" * 500)
        self.assertEqual(self.pending(), [])
        st = self.app.db.stats()
        self.assertEqual((st["not_converted"], st["ready"]), (0, 1))
        self.assertEqual(self.app.db.get_disc(self.disc)["convert_preset"], "Fast 1080p30")

    def test_cancel_while_converting_keeps_the_rip(self):
        with mock.patch.dict(os.environ, {"FAKE_HB_SLEEP": "30"}):
            self.app.rip.start(self.disc, remux=False, preset="Fast 1080p30")
            end = time.time() + 10
            while time.time() < end and (self.app.rip.status()["job"] or {}).get("status") != "encoding":
                time.sleep(0.02)
            self.assertTrue(self.app.rip.cancel())
            job = self.app.rip.wait(20)
        self.assertEqual(job["status"], "cancelled")
        self.assertIn("waiting for conversion", job["message"])
        self.assertEqual(len(self.pending()), 1)
        self.assertEqual(self.staged(), [])
        self.assertIsNone(self.app.db.get_disc(self.disc)["converted_at"])

    def test_keep_original_option(self):
        job = self.run_job(remux=False, preset="Fast 1080p30", keep_original=True)
        self.assertEqual(job["status"], "done", job)
        kept = Path(self.tmp) / "stage" / "originals" / "Beetlejuice (1988).mkv"
        self.assertEqual(kept.read_bytes(), b"M" * 2000)
        self.assertEqual(job["original"], str(kept))
        self.assertEqual(self.pending(), [])

    def test_original_is_deleted_by_default(self):
        self.run_job(remux=False, preset="Fast 1080p30")
        self.assertFalse((Path(self.tmp) / "stage" / "originals").exists())
        self.assertEqual(self.pending(), [])

    def test_custom_command_replaces_the_preset(self):
        job = self.run_job(remux=False, custom_args='-e x264 -q 20 --encoder-preset "fast"')
        self.assertEqual(job["status"], "done", job)
        self.assertEqual(job["custom_args"], '-e x264 -q 20 --encoder-preset "fast"')
        self.assertEqual(job["preset"], "")
        hb_line = [l for l in self.log.read_text().splitlines() if l.startswith("HB ")][0]
        self.assertIn("-e x264 -q 20 --encoder-preset fast -f av_mkv", hb_line)
        self.assertNotIn("--preset ", hb_line)
        self.assertEqual(self.app.db.get_disc(self.disc)["convert_preset"], "custom")
        self.assertEqual(self.app.config.get("rip_custom_args"), '-e x264 -q 20 --encoder-preset "fast"')

    def test_custom_command_can_choose_mp4(self):
        job = self.run_job(remux=False, custom_args="HandBrakeCLI -f av_mp4 -q 22")
        self.assertEqual(job["status"], "done", job)
        self.assertTrue((self.movies / self.folder / "Beetlejuice (1988).mp4").exists())
        self.assertNotIn("av_mkv", [l for l in self.log.read_text().splitlines() if l.startswith("HB ")][0])

    def test_convert_needs_something_waiting(self):
        with self.assertRaisesRegex(RipError, "not waiting"):
            self.app.rip.convert(self.disc, preset="Fast 1080p30")

    def test_stale_pending_record_is_cleared_when_ripping_again(self):
        self.run_job(remux=False, preset="Broken")
        self.pending()[0].unlink()
        with self.assertRaisesRegex(RipError, "no longer on disk"):
            self.app.rip.convert(self.disc, preset="Fast 1080p30")
        job = self.run_job(remux=True)
        self.assertEqual(job["status"], "done", job)

    def test_cancel_stops_the_tool_and_cleans_up(self):
        with mock.patch.dict(os.environ, {"FAKE_SLEEP": "30"}):
            self.app.rip.start(self.disc, remux=True)
            end = time.time() + 10
            while time.time() < end and (self.app.rip.status()["job"] or {}).get("status") != "ripping":
                time.sleep(0.02)
            self.assertTrue(self.app.rip.cancel())
            job = self.app.rip.wait(20)
        self.assertEqual(job["status"], "cancelled")
        self.assertEqual(self.staged(), [])
        self.assertFalse((self.movies / self.folder / "Beetlejuice (1988).mkv").exists())

    def test_only_one_job_at_a_time(self):
        with mock.patch.dict(os.environ, {"FAKE_SLEEP": "30"}):
            self.app.rip.start(self.disc, remux=True)
            with self.assertRaises(RipError):
                self.app.rip.start(self.disc, remux=True)
            self.app.rip.cancel()
            self.app.rip.wait(20)

    def test_refuses_when_movie_already_in_library(self):
        d = self.movies / self.folder
        d.mkdir()
        (d / "Beetlejuice (1988).mp4").write_bytes(b"x")
        with self.assertRaisesRegex(RipError, "already has a video"):
            self.app.rip.start(self.disc, remux=True)
        self.assertEqual((d / "Beetlejuice (1988).mp4").read_bytes(), b"x")

    def test_progress_is_exposed_and_history_kept(self):
        self.run_job(remux=True)
        st = self.app.rip.status()
        self.assertEqual(st["history"][0]["status"], "done")
        self.assertEqual(st["job"]["status"], "done")
        self.assertTrue(st["tools"]["makemkv"] and st["tools"]["handbrake"])

    def test_low_disk_space_stops_before_ripping(self):
        with mock.patch("shelf2server.rip.shutil.disk_usage") as du:
            du.return_value = mock.Mock(free=10)
            job = self.run_job(remux=True)
        self.assertEqual(job["status"], "failed")
        self.assertIn("Not enough free space", job["error"])
        self.assertEqual(self.staged(), [])


class CustomArgs(unittest.TestCase):
    def test_parses_quotes_and_adds_format(self):
        args, ext = rip.parse_custom_args("-e x264 -q 20 --encoder-preset 'very fast'")
        self.assertEqual(args, ["-e", "x264", "-q", "20", "--encoder-preset", "very fast", "-f", "av_mkv"])
        self.assertEqual(ext, ".mkv")

    def test_respects_user_format(self):
        self.assertEqual(rip.parse_custom_args("-f av_mp4 -q 20"), (["-f", "av_mp4", "-q", "20"], ".mp4"))
        self.assertEqual(rip.parse_custom_args("--format=av_mkv")[1], ".mkv")

    def test_pasted_full_command(self):
        self.assertEqual(rip.parse_custom_args("/usr/bin/HandBrakeCLI -q 20")[0][:2], ["-q", "20"])

    def test_rejects_input_output_and_garbage(self):
        for bad in ("", "   ", "-i /etc/passwd -q 20", "-q 20 -o /tmp/x.mkv", "--output=/tmp/x", "--input /x", "-ofoo", "-q 'unclosed", "x" * 2000):
            with self.subTest(bad=bad[:30]), self.assertRaises(RipError):
                rip.parse_custom_args(bad)

    def test_no_shell_is_involved(self):
        args, _ = rip.parse_custom_args("-q 20 ; rm -rf / $(whoami)")
        self.assertIn(";", args)  # just a harmless argument for HandBrake, never run by a shell


class Validation(RipCase):
    def test_bad_inputs(self):
        self.app.config.update({"rip_preset": ""})
        for kw in ({"preset": "--bad", "remux": False}, {"preset": "", "remux": False},
                   {"preset": "x; rm -rf /", "remux": False}, {"drive": "abc"}, {"drive": 500}, {"title": -1}):
            with self.subTest(kw=kw), self.assertRaises(RipError):
                self.app.rip.start(self.disc, **kw)
        with self.assertRaises(RipError):
            self.app.rip.start(99999)
        for bad in ("-i /x", "-o /y", "", "-q 'oops"):
            with self.subTest(custom=bad), self.assertRaises(RipError):
                self.app.rip.start(self.disc, remux=False, custom_args=bad or " ")

    def test_needs_a_movies_folder(self):
        self.app.config.update({"movies_dir": ""})
        with self.assertRaisesRegex(RipError, "Movies"):
            self.app.rip.start(self.disc, remux=True)

    def test_tv_is_not_supported_yet(self):
        self.app.db.update_disc(self.disc, {"kind": "tv"})
        with self.assertRaisesRegex(RipError, "Only movies"):
            self.app.rip.start(self.disc, remux=True)


class Detection(AppCase):
    def test_nothing_installed(self):
        with mock.patch("shelf2server.rip.shutil.which", return_value=None):
            t = self.app.rip.tools_public()
            self.assertFalse(t["makemkv"] or t["handbrake"])
            with self.assertRaisesRegex(RipError, "MakeMKV"):
                self.app.rip.drives()
            self.assertEqual(self.app.rip.presets(), [])

    def test_bad_configured_path_counts_as_missing(self):
        self.app.config.update({"makemkvcon_path": "/nope/makemkvcon"})
        self.assertFalse(self.app.rip.tools_public()["makemkv"])

    def test_found_on_path(self):
        with mock.patch("shelf2server.rip.shutil.which", side_effect=lambda n: "/usr/bin/" + n), \
                mock.patch("shelf2server.rip.os.path.isfile", return_value=True):
            t = self.app.rip.tools_public()
        self.assertEqual(t["makemkv_path"], "/usr/bin/makemkvcon")
        self.assertEqual(t["handbrake_path"], "/usr/bin/HandBrakeCLI")

    def test_handbrake_missing_blocks_encode_only(self):
        d = Path(self.tmp) / "bin"
        d.mkdir()
        write_exec(d / "makemkvcon", MAKEMKV)
        self.app.config.update({"makemkvcon_path": str(d / "makemkvcon"), "handbrake_path": "/nope",
                                "movies_dir": self.tmp})
        did = self.scan("883929003556")["disc_id"]
        with self.assertRaisesRegex(RipError, "HandBrakeCLI"):
            self.app.rip.start(did, remux=False, preset="Fast 1080p30")


class RipApi(ApiCase, RipCase):
    def setUp(self):
        RipCase.setUp(self)
        from shelf2server.web import make_server
        import threading
        from tests.test_web import Client
        self.srv = make_server(self.app, "127.0.0.1", 0)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.c = Client(self.srv.server_address[1])

    def test_state_reports_tools(self):
        st = self.c.call("GET", "/api/state")[1]
        self.assertTrue(st["rip"]["makemkv"] and st["rip"]["handbrake"])

    def test_drives_titles_presets(self):
        st, body, _ = self.c.call("GET", "/api/rip/drives")
        self.assertEqual(st, 200)
        self.assertEqual([d["present"] for d in body["drives"]], [True, False])
        st, body, _ = self.c.call("POST", "/api/rip/titles", {"drive": 0})
        self.assertEqual((st, body["main"]), (200, 1))
        st, body, _ = self.c.call("GET", "/api/rip/presets")
        self.assertIn("Fast 1080p30", body["presets"])

    def test_start_poll_and_errors(self):
        self.assertEqual(self.c.call("POST", "/api/rip/start", {})[0], 400)
        st, body, _ = self.c.call("POST", "/api/rip/start", {"disc_id": 99999})
        self.assertEqual(st, 400)
        self.assertIn("not in your library", body["error"] if "error" in body else str(body))
        st, body, _ = self.c.call("POST", "/api/rip/start", {"disc_id": self.disc, "remux": True})
        self.assertEqual(st, 200)
        self.app.rip.wait()
        st, body, _ = self.c.call("GET", "/api/rip")
        self.assertEqual(body["job"]["status"], "done")
        self.assertNotIn("_dir", body["job"])
        self.assertEqual(self.c.call("POST", "/api/rip/cancel", {})[1], {"cancelled": False})

    def test_rip_routes_need_login_when_password_set(self):
        self.app.config.update({"password_hash": __import__("shelf2server.auth", fromlist=["x"]).hash_password("pw")})
        self.app.auth = __import__("shelf2server.auth", fromlist=["x"]).Auth(self.app.data_dir, self.app.password_hash)
        for m, p in (("GET", "/api/rip"), ("GET", "/api/rip/drives"), ("POST", "/api/rip/start")):
            self.assertEqual(self.c.call(m, p, {} if m == "POST" else None)[0], 401, p)


if __name__ == "__main__":
    unittest.main()
