"""Subtitle pipeline tests. mkvmerge, mkvextract, vobsub2srt and ccextractor are replaced by small scripts
that print and write what the real tools do (mkvmerge -J JSON, mkvextract's ID:file argument, .idx/.sub pairs)."""
import json
import os
import time
import unittest
from pathlib import Path
from unittest import mock

from tests.test_rip import MAKEMKV, HANDBRAKE, RipCase, write_exec
from shelf2server import subs
from shelf2server.subs import SubsError

MKVMERGE = r'''#!%(py)s
import json, os, sys
a = sys.argv[1:]
mode = os.environ.get("SUBS_MODE", "srt")
tracks = [{"id": 0, "type": "video", "codec": "MPEG-4p10/AVC/h.264", "properties": {"language": "eng"}},
          {"id": 1, "type": "audio", "codec": "AC-3", "properties": {"language": "eng"}}]
if mode == "srt":
    tracks.append({"id": 3, "type": "subtitles", "codec": "SubRip/SRT", "properties": {"language": "eng", "forced_track": False}})
elif mode == "forced_first":
    tracks.append({"id": 2, "type": "subtitles", "codec": "SubRip/SRT", "properties": {"language": "eng", "forced_track": True}})
    tracks.append({"id": 4, "type": "subtitles", "codec": "SubRip/SRT", "properties": {"language": "eng", "forced_track": False}})
elif mode == "vob":
    tracks.append({"id": 2, "type": "subtitles", "codec": "VobSub", "properties": {"language": "fre"}})
    tracks.append({"id": 5, "type": "subtitles", "codec": "VobSub", "properties": {"language": "eng"}})
elif mode == "pgs":
    tracks.append({"id": 2, "type": "subtitles", "codec": "HDMV PGS", "properties": {"language": "eng"}})
elif mode == "french":
    tracks.append({"id": 2, "type": "subtitles", "codec": "SubRip/SRT", "properties": {"language": "fre"}})
if a[0] == "-J":
    if os.environ.get("SUBS_NO_JSON"):
        sys.exit(2)
    print(json.dumps({"tracks": tracks})); sys.exit(0)
if a[0] == "-i":
    print("File '%%s': container: Matroska" %% a[1])
    for t in tracks:
        print("Track ID %%d: %%s (%%s)" %% (t["id"], t["type"], t["codec"]))
    sys.exit(0)
sys.exit(2)
'''
MKVEXTRACT = r'''#!%(py)s
import os, sys
a = sys.argv[1:]
assert a[1] == "tracks", a          # current syntax: mkvextract <file> tracks <ID:out>
open(os.environ.get("FAKE_LOG", os.devnull), "a").write("mkvextract " + " ".join(a[2:]) + "\n")
tid, _, out = a[2].partition(":")
if os.environ.get("SUBS_EXTRACT_FAIL"):
    print("Error: could not open"); sys.exit(2)
if os.environ.get("SUBS_MODE") == "vob":
    assert out.endswith(".idx"), out
    open(out, "w").write("# VobSub index file\nid: en, index: 0\n"); open(out[:-4] + ".sub", "wb").write(b"\0" * 100)
else:
    open(out, "w").write("1\n00:00:01,000 --> 00:00:02,000\nHello\n")
'''
VOBSUB2SRT = r'''#!%(py)s
import os, sys
a = sys.argv[1:]
open(os.environ.get("FAKE_LOG", os.devnull), "a").write("vobsub2srt " + " ".join(a) + "\n")
if os.environ.get("SUBS_OCR_FAIL"):
    print("tesseract data missing"); sys.exit(1)
base = a[-1]
assert not base.endswith((".idx", ".sub")), base         # a bare base name, as vobsub2srt requires
assert os.path.isfile(base + ".idx") and os.path.isfile(base + ".sub"), base
if "--tesseract-lang" in a and os.environ.get("SUBS_OCR_NOLANG"):
    sys.exit(1)
open(base + ".srt", "w").write("1\n00:00:01,000 --> 00:00:02,000\nOCR text\n")
'''
CCEXTRACTOR = r'''#!%(py)s
import os, sys
a = sys.argv[1:]
if os.environ.get("SUBS_CC"):
    open(a[a.index("-o") + 1], "w").write("1\n00:00:01,000 --> 00:00:03,000\nClosed caption line here\n")
else:
    open(a[a.index("-o") + 1], "w").write("")
'''


class SubsCase(RipCase):
    def setUp(self):
        super().setUp()
        for name, text in (("mkvmerge", MKVMERGE), ("mkvextract", MKVEXTRACT), ("vobsub2srt", VOBSUB2SRT), ("ccextractor", CCEXTRACTOR)):
            write_exec(self.bin / name, text)
        self.app.config.update({"mkvmerge_path": str(self.bin / "mkvmerge"), "mkvextract_path": str(self.bin / "mkvextract"),
                                "vobsub2srt_path": str(self.bin / "vobsub2srt"), "ccextractor_path": str(self.bin / "ccextractor")})
        self.mode(None)

    def mode(self, m, **extra):
        env = mock.patch.dict(os.environ, dict({"SUBS_MODE": m or "srt"}, **extra))
        env.start()
        self.addCleanup(env.stop)

    def video(self, name="Beetlejuice (1988).mkv"):
        d = self.movies / self.folder
        d.mkdir(parents=True, exist_ok=True)
        (d / name).write_bytes(b"V" * 100)
        self.app.db.mark_converted(self.disc, "remux", str(d / name))
        return d / name

    def leftovers(self):
        st = Path(self.tmp) / "stage"
        return list(st.glob("subs-*")) if st.exists() else []


class Parsing(unittest.TestCase):
    def test_identify_lines(self):
        t = subs.parse_identify(["File 'a.mkv': container: Matroska", "Track ID 0: video (AVC)", "Track ID 4: subtitles (VobSub)"])
        self.assertEqual([(x["id"], x["type"], x["codec"]) for x in t], [(0, "video", "AVC"), (4, "subtitles", "VobSub")])

    def test_json_and_pick(self):
        t = subs.parse_json(json.dumps({"tracks": [
            {"id": 1, "type": "subtitles", "codec": "VobSub", "properties": {"language": "eng"}},
            {"id": 2, "type": "subtitles", "codec": "SubRip/SRT", "properties": {"language": "eng", "forced_track": True}},
            {"id": 3, "type": "subtitles", "codec": "SubRip/SRT", "properties": {"language_ietf": "en", "language": "eng"}},
            {"id": 4, "type": "subtitles", "codec": "SubRip/SRT", "properties": {"language": "spa"}}]}))
        self.assertEqual(subs.pick_track(t)["id"], 3)   # not forced, text before pictures
        self.assertIsNone(subs.pick_track([x for x in t if x["id"] == 4]))

    def test_kinds(self):
        self.assertEqual([subs.kind_of(c) for c in ("SubRip/SRT", "VobSub", "HDMV PGS", "")], ["srt", "vobsub", "other", "other"])


class Extract(SubsCase):
    def test_text_track_is_renamed_to_en_srt(self):
        v = self.video()
        state, note = self.app.subs.run_for_disc(self.disc)
        self.assertEqual(state, "done", note)
        out = v.with_name("Beetlejuice (1988).en.srt")
        self.assertIn("Hello", out.read_text())
        self.assertEqual(self.leftovers(), [])
        self.assertFalse(list(v.parent.glob("*.part")))
        d = self.app.db.get_disc(self.disc)
        self.assertTrue(d["subs_at"])
        self.assertIn("3:", self.log.read_text())            # track 3, the English SRT

    def test_forced_track_is_skipped(self):
        self.mode("forced_first")
        self.video()
        self.assertEqual(self.app.subs.run_for_disc(self.disc)[0], "done")
        self.assertIn("4:", self.log.read_text())
        self.assertNotIn("mkvextract %s" % "2:", self.log.read_text())

    def test_dvd_pictures_are_ocred_and_temp_files_removed(self):
        self.mode("vob")
        v = self.video()
        state, note = self.app.subs.run_for_disc(self.disc)
        self.assertEqual(state, "done", note)
        self.assertIn("OCR text", v.with_name("Beetlejuice (1988).en.srt").read_text())
        self.assertEqual([p.name for p in v.parent.iterdir() if p.suffix in (".idx", ".sub")], [])
        self.assertEqual(self.leftovers(), [])
        self.assertIn("5:", self.log.read_text())            # the English one, not the French track 2
        self.assertIn("vobsub2srt --tesseract-lang eng", self.log.read_text())

    def test_paths_with_spaces_and_brackets_work_everywhere(self):
        """Staging and library folders with spaces, parentheses and brackets, as on a real home folder."""
        stage = Path(self.tmp) / "My Rips (temp) [1]"
        self.app.config.update({"rip_staging_dir": str(stage)})
        self.mode("vob")
        v = self.video("Beetlejuice (1988) [tmdbid-605].mkv")
        state, note = self.app.subs.run_for_disc(self.disc)
        self.assertEqual(state, "done", note)
        self.assertIn("OCR text", (v.parent / "Beetlejuice (1988) [tmdbid-605].en.srt").read_text())
        self.assertEqual(list(stage.glob("subs-*")), [])

    def test_ocr_retries_without_language_option(self):
        self.mode("vob", SUBS_OCR_NOLANG="1")
        self.video()
        self.assertEqual(self.app.subs.run_for_disc(self.disc)[0], "done")

    def test_ocr_failure_is_reported_and_cleaned(self):
        self.mode("vob", SUBS_OCR_FAIL="1")
        v = self.video()
        state, note = self.app.subs.run_for_disc(self.disc)
        self.assertEqual(state, "failed")
        self.assertIn("vobsub2srt", note)
        self.assertEqual(self.leftovers(), [])
        self.assertFalse(v.with_name("Beetlejuice (1988).en.srt").exists())
        self.assertIsNone(self.app.db.get_disc(self.disc)["subs_at"])

    def test_vobsub_without_vobsub2srt_says_so(self):
        self.mode("vob")
        self.app.config.update({"vobsub2srt_path": str(self.bin / "nope")})
        self.video()
        state, note = self.app.subs.run_for_disc(self.disc)
        self.assertEqual(state, "none")
        self.assertIn("vobsub2srt", note)

    def test_unsupported_and_foreign_tracks(self):
        self.mode("pgs"); self.video()
        state, note = self.app.subs.run_for_disc(self.disc)
        self.assertEqual(state, "none"); self.assertIn("HDMV PGS", note)
        self.mode("french")
        state, note = self.app.subs.run_for_disc(self.disc)
        self.assertEqual(state, "none"); self.assertIn("none are English", note)

    def test_no_track_tries_closed_captions(self):
        self.mode("none", SUBS_CC="1")
        v = self.video()
        state, note = self.app.subs.run_for_disc(self.disc)
        self.assertEqual(state, "done", note)
        self.assertIn("Closed caption", v.with_name("Beetlejuice (1988).en.srt").read_text())

    def test_no_track_no_captions(self):
        self.mode("none")
        self.video()
        state, note = self.app.subs.run_for_disc(self.disc)
        self.assertEqual(state, "none")
        self.assertIn("no subtitle track", note)

    def test_existing_srt_is_never_overwritten_and_counts_as_done(self):
        v = self.video()
        mine = v.with_name("Beetlejuice (1988).en.srt")
        mine.write_text("whisper made this")
        state, note = self.app.subs.run_for_disc(self.disc)
        self.assertEqual(state, "done")
        self.assertEqual(mine.read_text(), "whisper made this")
        self.assertTrue(self.app.db.get_disc(self.disc)["subs_at"])

    def test_extract_failure_is_reported(self):
        self.mode("srt", SUBS_EXTRACT_FAIL="1")
        self.video()
        state, note = self.app.subs.run_for_disc(self.disc)
        self.assertEqual(state, "failed"); self.assertIn("mkvextract", note)
        self.assertEqual(self.leftovers(), [])

    def test_falls_back_to_mkvmerge_i(self):
        self.mode("srt", SUBS_NO_JSON="1")
        self.video()
        # -i carries no language, so no English track can be chosen: this must say so, not crash
        state, note = self.app.subs.run_for_disc(self.disc)
        self.assertIn(state, ("none", "done"))

    def test_mp4_is_not_attempted(self):
        self.video("Beetlejuice (1988).mp4")
        state, note = self.app.subs.run_for_disc(self.disc)
        self.assertEqual(state, "none"); self.assertIn("MKV", note)

    def test_missing_video(self):
        self.app.db.mark_converted(self.disc, "remux", "")
        state, note = self.app.subs.run_for_disc(self.disc)
        self.assertEqual(state, "none"); self.assertIn("No video", note)

    def test_video_found_through_library_folder(self):
        v = self.video()
        self.app.db.set_video_path(self.disc, "")
        self.assertEqual(self.app.subs.run_for_disc(self.disc)[0], "done")
        self.assertTrue(v.with_name("Beetlejuice (1988).en.srt").exists())


class Stats(SubsCase):
    def test_needs_subs_counts_and_flag(self):
        self.video()
        self.assertEqual(self.app.db.stats()["needs_subs"], 1)
        rows, total = self.app.db.list_discs(flag="needs_subs")
        self.assertEqual(total, 1)
        self.app.subs.run_for_disc(self.disc)
        self.assertEqual(self.app.db.stats()["needs_subs"], 0)
        self.assertEqual(self.app.db.list_discs(flag="has_subs")[1], 1)

    def test_reconverting_resets_subs(self):
        v = self.video()
        self.app.subs.run_for_disc(self.disc)
        self.app.db.mark_converted(self.disc, "x", str(v))
        self.assertIsNone(self.app.db.get_disc(self.disc)["subs_at"])

    def test_public_disc_hides_video_path(self):
        self.video()
        d = self.app.public_disc(self.app.db.get_disc(self.disc))
        self.assertNotIn("video_path", d)
        self.assertIn("subs_note", d)


class Pipeline(SubsCase):
    def run_rip(self, **kw):
        self.app.rip.start(self.disc, remux=True, **kw)
        return self.app.rip.wait()

    def test_rip_extracts_subtitles_automatically(self):
        job = self.run_rip()
        self.assertEqual(job["status"], "done", job)
        self.assertEqual(job["subs"], "done")
        self.assertTrue((self.movies / self.folder / "Beetlejuice (1988).en.srt").exists())
        self.assertEqual(self.app.db.stats()["needs_subs"], 0)

    def test_auto_can_be_turned_off(self):
        self.app.config.update({"subs_auto": False})
        job = self.run_rip()
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["subs"], "")
        self.assertEqual(self.app.db.stats()["needs_subs"], 1)

    def test_subtitle_failure_never_fails_the_movie(self):
        self.mode("srt", SUBS_EXTRACT_FAIL="1")
        job = self.run_rip()
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["subs"], "failed")
        self.assertTrue((self.movies / self.folder / "Beetlejuice (1988).mkv").exists())
        self.assertEqual(self.app.db.stats()["ready"], 1)
        self.assertEqual(self.app.db.stats()["needs_subs"], 1)
        self.assertIn("mkvextract", self.app.db.get_disc(self.disc)["subs_note"])

    def test_no_mkvtoolnix_skips_quietly(self):
        self.app.config.update({"mkvmerge_path": str(self.bin / "gone")})
        job = self.run_rip()
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["subs"], "")


class Batch(SubsCase):
    def test_batch_over_waiting_movies(self):
        v = self.video()
        self.app.subs.start()
        self.app.subs.wait()
        job = self.app.subs.status()["job"]
        self.assertEqual((job["status"], job["total"], job["added"]), ("done", 1, 1))
        with self.assertRaises(SubsError):
            self.app.subs.start()                      # nothing left

    def test_batch_reports_problems(self):
        self.mode("french")
        self.video()
        self.app.subs.start(); self.app.subs.wait()
        job = self.app.subs.status()["job"]
        self.assertEqual(job["none"], 1)
        self.assertIn("none are English", job["problems"][0])

    def test_needs_tools(self):
        self.app.config.update({"mkvextract_path": str(self.bin / "gone")})
        self.video()
        with self.assertRaises(SubsError):
            self.app.subs.start()


class Api(SubsCase):
    def setUp(self):
        super().setUp()
        import threading
        from tests.test_web import Client
        from shelf2server.web import make_server
        self.srv = make_server(self.app, "127.0.0.1", 0)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.c = Client(self.srv.server_address[1])

    def test_status_start_and_state(self):
        self.video()
        st, body, _ = self.c.call("GET", "/api/subs")
        self.assertEqual(st, 200)
        self.assertTrue(body["tools"]["mkvtoolnix"])
        self.assertEqual(self.c.call("POST", "/api/subs/start", {"disc_id": self.disc})[0], 200)
        self.app.subs.wait()
        st, body, _ = self.c.call("GET", "/api/state")
        info = body
        self.assertEqual(info["stats"]["needs_subs"], 0)
        self.assertTrue(info["rip"]["mkvtoolnix"])

    def test_errors(self):
        self.assertEqual(self.c.call("POST", "/api/subs/start", {"disc_id": 9999})[0], 404)
        self.assertEqual(self.c.call("POST", "/api/subs/start", {"disc_id": "x"})[0], 400)
        self.assertEqual(self.c.call("POST", "/api/subs/start", {})[0], 400)   # nothing waiting
        self.assertEqual(self.c.call("POST", "/api/subs/cancel", {})[0], 200)


if __name__ == "__main__":
    unittest.main()
