"""Folder cleanup: every movie in its own folder, safely."""
import json
import os
import threading
import unittest
from pathlib import Path

from tests.helpers import AppCase
from shelf2server import tidy
from shelf2server.tidy import TidyError


class Pure(unittest.TestCase):
    def test_guess(self):
        g = tidy.guess
        self.assertEqual(g("Beetlejuice (1988)"), ("Beetlejuice", "1988", None))
        self.assertEqual(g("Beetlejuice (1988) [tmdbid-605]"), ("Beetlejuice", "1988", 605))
        self.assertEqual(g("The.Matrix.1999.1080p.BluRay.x264-GRP"), ("The Matrix", "1999", None))
        self.assertEqual(g("Some_Movie_2010_720p_WEBRip"), ("Some Movie", "2010", None))
        self.assertEqual(g("2001 A Space Odyssey (1968)"), ("2001 A Space Odyssey", "1968", None))
        self.assertEqual(g("2001 A Space Odyssey"), ("2001 A Space Odyssey", "", None))
        self.assertEqual(g("E.T. the Extra-Terrestrial"), ("E.T. the Extra-Terrestrial", "", None))
        self.assertEqual(g("Movie {tmdb-12}"), ("Movie", "", 12))
        self.assertEqual(g("Movie [2007] Extended 1080p"), ("Movie", "2007", None))

    def test_sidecars_go_to_the_longest_matching_video(self):
        d = Path("/m")
        files = [d / n for n in ("Alien.mkv", "Alien.en.srt", "Alien.Resurrection.mkv", "Alien.Resurrection.en.srt", "Alien-poster.jpg", "Alien.nfo",
                                 "Alien.txt", "Aliens.srt", "poster.jpg")]
        self.assertEqual([p.name for p in tidy.sidecars_for(d / "Alien.mkv", files)], ["Alien-poster.jpg", "Alien.en.srt", "Alien.nfo"])
        self.assertEqual([p.name for p in tidy.sidecars_for(d / "Alien.Resurrection.mkv", files)], ["Alien.Resurrection.en.srt"])


class TidyCase(AppCase):
    def setUp(self):
        super().setUp()
        self.root = Path(self.tmp) / "Movies"
        self.root.mkdir()
        self.app.config.update({"movies_dir": str(self.root), "tmdb_api_key": "k" * 32, "tidy_rename": False})

    def touch(self, rel, data=b"x"):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return p

    def run_tidy(self, apply=True):
        self.app.tidy.start(apply=apply)
        self.app.tidy.wait()
        return self.app.tidy.status()

    def tree(self):
        return sorted(str(p.relative_to(self.root)).replace(os.sep, "/") for p in self.root.rglob("*") if p.is_file())


class Basics(TidyCase):
    def test_loose_movies_get_folders_with_their_files_and_original_names(self):
        self.touch("Beetlejuice (1988).mkv", b"B")
        self.touch("Beetlejuice (1988).en.srt")
        self.touch("Beetlejuice (1988).nfo")
        self.touch("The.Matrix.1999.1080p.BluRay.x264.mkv", b"M")
        self.touch("The.Matrix.1999.1080p.BluRay.x264.eng.srt")
        self.touch("E.T. the Extra-Terrestrial.mkv")
        self.touch("notes.txt")                                                    # not a movie file: untouched
        st = self.run_tidy()
        self.assertEqual(st["job"]["status"], "done", st["job"])
        self.assertEqual(self.tree(), [
            "Beetlejuice (1988) [tmdbid-605]/Beetlejuice (1988).en.srt", "Beetlejuice (1988) [tmdbid-605]/Beetlejuice (1988).mkv",
            "Beetlejuice (1988) [tmdbid-605]/Beetlejuice (1988).nfo",
            "E.T. the Extra-Terrestrial (1982) [tmdbid-601]/E.T. the Extra-Terrestrial.mkv",
            "The Matrix (1999) [tmdbid-603]/The.Matrix.1999.1080p.BluRay.x264.eng.srt", "The Matrix (1999) [tmdbid-603]/The.Matrix.1999.1080p.BluRay.x264.mkv",
            "notes.txt"])
        self.assertEqual((self.root / "Beetlejuice (1988) [tmdbid-605]" / "Beetlejuice (1988).mkv").read_bytes(), b"B")
        self.assertEqual((st["job"]["moved"], st["job"]["files"]), (3, 6))

    def test_preview_changes_nothing_until_apply(self):
        self.touch("Beetlejuice (1988).mkv"); self.touch("Beetlejuice (1988).en.srt")
        before = self.tree()
        st = self.run_tidy(apply=False)
        self.assertEqual(st["job"]["status"], "ready")
        self.assertEqual(self.tree(), before)
        g = st["plan"][0]
        self.assertEqual((g["status"], g["folder"], g["source"]), ("move", "Beetlejuice (1988) [tmdbid-605]", "file name"))
        self.assertEqual([m["kind"] for m in g["moves"]], ["video", "subtitle"])
        self.app.tidy.apply(); self.app.tidy.wait()
        self.assertEqual(self.app.tidy.status()["job"]["status"], "done")
        self.assertIn("Beetlejuice (1988) [tmdbid-605]/Beetlejuice (1988).mkv", self.tree())

    def test_second_run_has_nothing_to_do(self):
        self.touch("Beetlejuice (1988).mkv")
        self.run_tidy()
        st = self.run_tidy()
        self.assertEqual(st["job"]["status"], "done"); self.assertIn("already tidy", st["job"]["message"])
        self.assertEqual(st["job"]["organized"], 1)
        with self.assertRaises(TidyError):
            self.app.tidy.apply()

    def test_unsure_matches_are_skipped_with_a_reason_and_left_in_place(self):
        self.touch("Mystery Movie (2001).mkv")
        self.touch("Beetlejuice (1999).mkv")                                         # TMDB says 1988
        self.touch("Beetlejuice (1999).en.srt")
        st = self.run_tidy()
        reasons = {g["title"]: g["reason"] for g in st["plan"]}
        self.assertIn("did not give one sure match", reasons["Mystery Movie (2001).mkv"])
        self.assertIn("does not match", reasons["Beetlejuice (1999).mkv"])
        self.assertEqual(self.tree(), ["Beetlejuice (1999).en.srt", "Beetlejuice (1999).mkv", "Mystery Movie (2001).mkv"])
        self.assertEqual(st["job"]["skipped"], 2)

    def test_id_in_the_file_name_is_trusted(self):
        self.touch("whatever it is called [tmdbid-605].mkv")
        self.run_tidy()
        self.assertEqual(self.tree(), ["Beetlejuice (1988) [tmdbid-605]/whatever it is called [tmdbid-605].mkv"])

    def test_jellyfin_knowledge_is_used_first(self):
        self.touch("odd name.mkv")
        self.app.config.update({"jellyfin_url": "http://jf.local:8096", "jellyfin_api_key": "jfkey"})
        self.web.jellyfin_items["Movie"] = [{"Name": "Beetlejuice", "ProductionYear": 1988, "ProviderIds": {"Tmdb": "605"}, "Path": "/media/movies/odd name.mkv"}]
        st = self.run_tidy()
        self.assertEqual(st["plan"][0]["source"], "Jellyfin")
        self.assertEqual(self.tree(), ["Beetlejuice (1988) [tmdbid-605]/odd name.mkv"])


class Layouts(TidyCase):
    def test_folders_that_already_hold_one_movie_are_left_alone(self):
        self.touch("Some Folder/Beetlejuice (1988).mkv"); self.touch("Some Folder/Beetlejuice (1988).en.srt")
        before = self.tree()
        st = self.run_tidy()
        self.assertEqual(self.tree(), before)
        self.assertEqual(st["job"]["organized"], 1)

    def test_versions_of_one_movie_stay_together(self):
        self.touch("Beetlejuice/Beetlejuice (1988) - 1080p.mkv"); self.touch("Beetlejuice/Beetlejuice (1988) - 4K.mkv")
        before = self.tree()
        self.run_tidy()
        self.assertEqual(self.tree(), before)

    def test_a_folder_with_several_movies_is_split_and_the_empty_folder_removed(self):
        self.touch("Action/The Matrix (1999).mkv"); self.touch("Action/The Matrix (1999).srt")
        self.touch("Action/Beetlejuice (1988).mkv")
        self.run_tidy()
        self.assertEqual(self.tree(), ["Beetlejuice (1988) [tmdbid-605]/Beetlejuice (1988).mkv", "The Matrix (1999) [tmdbid-603]/The Matrix (1999).mkv",
                                       "The Matrix (1999) [tmdbid-603]/The Matrix (1999).srt"])
        self.assertFalse((self.root / "Action").exists())

    def test_a_source_folder_with_other_files_is_kept(self):
        self.touch("Action/The Matrix (1999).mkv"); self.touch("Action/Beetlejuice (1988).mkv"); self.touch("Action/keep.txt")
        self.run_tidy()
        self.assertEqual(self.tree()[-1], "The Matrix (1999) [tmdbid-603]/The Matrix (1999).mkv")
        self.assertTrue((self.root / "Action" / "keep.txt").exists())

    def test_special_folders_trailers_and_symlinks_are_ignored(self):
        self.touch("Extras/Beetlejuice (1988).mkv"); self.touch("Beetlejuice (1988)-trailer.mkv"); self.touch("Beetlejuice (1988) sample.mkv")
        target = self.touch("elsewhere.mkv")
        os.symlink(str(target), str(self.root / "link (1988).mkv"))
        before = [p for p in self.tree() if p != "elsewhere.mkv"]
        st = self.run_tidy()
        self.assertEqual([p for p in self.tree() if p != "elsewhere.mkv"], before)
        self.assertTrue(os.path.islink(self.root / "link (1988).mkv"))

    def test_nested_folders_are_searched(self):
        self.touch("Collections/Sci-Fi/The Matrix (1999).mkv"); self.touch("Collections/Sci-Fi/Beetlejuice (1988).mkv")
        self.run_tidy()
        self.assertIn("The Matrix (1999) [tmdbid-603]/The Matrix (1999).mkv", self.tree())
        self.assertFalse((self.root / "Collections").exists())                       # emptied parents are removed up to the Movies folder
        self.assertTrue(self.root.exists())


class Renaming(TidyCase):
    def setUp(self):
        super().setUp()
        self.app.config.update({"tidy_rename": True})

    def test_loose_movies_match_the_disc_rip_layout_and_undo_restores_names(self):
        self.touch("The.Matrix.1999.1080p.BluRay.x264.mkv"); self.touch("The.Matrix.1999.1080p.BluRay.x264.eng.forced.srt")
        self.touch("The Matrix (1999).en.srt"); self.touch("Unrelated (2005).srt")
        before = self.tree()
        self.run_tidy()
        d = "The Matrix (1999) [tmdbid-603]/The Matrix (1999)"
        self.assertEqual(self.tree(), [d + ".en.srt", d + ".eng.forced.srt", d + ".mkv", "Unrelated (2005).srt"])
        self.app.tidy.undo()
        self.assertEqual(self.tree(), before)

    def test_a_messy_folder_is_renamed_with_everything_in_it(self):
        self.touch("The.Matrix.1999.720p/The.Matrix.1999.720p.mkv"); self.touch("The.Matrix.1999.720p/Subs/english.srt")
        self.touch("The.Matrix.1999.720p/poster.jpg"); self.touch("The.Matrix.1999.720p/English.srt")
        before = self.tree()
        self.run_tidy()
        d = "The Matrix (1999) [tmdbid-603]/"
        self.assertEqual(self.tree(), [d + "Subs/english.srt", d + "The Matrix (1999).English.srt", d + "The Matrix (1999).mkv", d + "poster.jpg"])
        self.assertFalse((self.root / "The.Matrix.1999.720p").exists())
        self.app.tidy.undo()
        self.assertEqual(self.tree(), before)

    def test_messy_file_in_a_correct_folder_is_renamed_and_a_second_run_does_nothing(self):
        self.touch("The Matrix (1999) [tmdbid-603]/the.matrix.1999.mkv")
        self.run_tidy()
        self.assertEqual(self.tree(), ["The Matrix (1999) [tmdbid-603]/The Matrix (1999).mkv"])
        st = self.run_tidy()
        self.assertIn("already tidy", st["job"]["message"])
        self.assertEqual(st["job"]["organized"], 1)


class Safety(TidyCase):
    def test_nothing_is_overwritten(self):
        self.touch("Beetlejuice (1988).mkv", b"loose")
        self.touch("Beetlejuice (1988) [tmdbid-605]/Beetlejuice (1988).en.srt", b"old")     # folder exists, no video yet
        self.touch("Beetlejuice (1988).en.srt", b"new")
        st = self.run_tidy()
        self.assertEqual((self.root / "Beetlejuice (1988) [tmdbid-605]" / "Beetlejuice (1988).en.srt").read_bytes(), b"old")
        self.assertEqual((self.root / "Beetlejuice (1988) [tmdbid-605]" / "Beetlejuice (1988).mkv").read_bytes(), b"loose")
        self.assertEqual((self.root / "Beetlejuice (1988).en.srt").read_bytes(), b"new")        # the clashing subtitle stays where it was

    def test_a_movie_that_already_has_a_folder_with_a_video_is_skipped(self):
        self.touch("Beetlejuice (1988) [tmdbid-605]/Beetlejuice (1988).mkv", b"A")
        self.touch("Beetlejuice (1988).mkv", b"B")
        st = self.run_tidy()
        self.assertIn("already has a folder", st["plan"][0]["reason"])
        self.assertEqual((self.root / "Beetlejuice (1988).mkv").read_bytes(), b"B")

    def test_files_that_changed_after_the_preview_are_not_moved(self):
        v = self.touch("Beetlejuice (1988).mkv")
        self.run_tidy(apply=False)
        v.unlink()
        self.app.tidy.apply(); self.app.tidy.wait()
        job = self.app.tidy.status()["job"]
        self.assertEqual(job["status"], "done"); self.assertEqual(job["files"], 0)
        self.assertIn("changed since the preview", job["problems"][0])
        self.assertFalse((self.root / "Beetlejuice (1988) [tmdbid-605]").exists())           # no empty folder left behind

    def test_a_tampered_plan_cannot_reach_outside_the_movies_folder(self):
        v = self.touch("Beetlejuice (1988).mkv")
        outside = Path(self.tmp) / "outside.mkv"; outside.write_bytes(b"o")
        self.run_tidy(apply=False)
        with self.app.tidy.lock:
            self.app.tidy.plan[0]["moves"].append({"from": str(outside), "to": str(self.root / "Beetlejuice (1988) [tmdbid-605]" / "x.mkv"), "kind": "other"})
            self.app.tidy.plan[0]["moves"].append({"from": str(v), "to": str(Path(self.tmp) / "escaped.mkv"), "kind": "other"})
        self.app.tidy.apply(); self.app.tidy.wait()
        self.assertTrue(outside.exists()); self.assertFalse((Path(self.tmp) / "escaped.mkv").exists())

    def test_requirements(self):
        self.app.config.update({"movies_dir": ""})
        with self.assertRaises(TidyError):
            self.app.tidy.start()
        self.app.config.update({"movies_dir": str(self.root), "tmdb_api_key": ""})
        with self.assertRaises(TidyError) as cm:
            self.app.tidy.start()
        self.assertIn("TMDB", str(cm.exception))
        self.app.config.update({"movies_dir": str(self.root / "nope"), "tmdb_api_key": "k" * 32})
        with self.assertRaises(TidyError):
            self.app.tidy.start()
        with self.assertRaises(TidyError):
            self.app.tidy.apply()


class Undo(TidyCase):
    def test_undo_puts_everything_back(self):
        a = self.touch("Action/The Matrix (1999).mkv"); self.touch("Action/The Matrix (1999).srt"); self.touch("Action/Beetlejuice (1988).mkv")
        self.touch("Loose (2000).txt")
        before = self.tree()
        self.run_tidy()
        self.assertNotEqual(self.tree(), before)
        r = self.app.tidy.undo()
        self.assertEqual(r["restored"], 3)
        self.assertEqual(self.tree(), before)
        self.assertFalse((self.root / "The Matrix (1999) [tmdbid-603]").exists())
        self.assertIsNone(self.app.tidy.last_undo())
        with self.assertRaises(TidyError):
            self.app.tidy.undo()

    def test_undo_does_not_overwrite_or_lose_anything_that_changed(self):
        self.touch("Beetlejuice (1988).mkv")
        self.run_tidy()
        (self.root / "Beetlejuice (1988).mkv").write_bytes(b"new file in the old place")
        r = self.app.tidy.undo()
        self.assertEqual(r["restored"], 0); self.assertIn("original place is taken", r["problems"][0])
        self.assertTrue((self.root / "Beetlejuice (1988) [tmdbid-605]" / "Beetlejuice (1988).mkv").exists())

    def test_recorded_video_paths_follow_the_file(self):
        v = self.touch("Beetlejuice (1988).mkv")
        d = self.app.db.add_disc({"title": "Beetlejuice", "year": "1988", "upc": "883929003556", "tmdb_id": 605})
        self.app.db.set_video_path(d["id"], str(v))
        self.run_tidy()
        new = str(self.root / "Beetlejuice (1988) [tmdbid-605]" / "Beetlejuice (1988).mkv")
        self.assertEqual(self.app.db.get_disc(d["id"])["video_path"], new)
        self.app.tidy.undo()
        self.assertEqual(self.app.db.get_disc(d["id"])["video_path"], str(v))

    def test_only_the_newest_twenty_undo_files_are_kept(self):
        d = self.app.tidy.undo_dir(); d.mkdir(parents=True)
        for i in range(25):
            (d / ("undo-20200101-0000%02d.json" % i)).write_text("{}")
        self.app.tidy._write_undo(self.root, [{"from": "a", "to": "b"}], [], [])
        self.assertEqual(len(list(d.glob("undo-*.json"))), tidy.UNDO_KEEP)


class Api(TidyCase):
    def setUp(self):
        super().setUp()
        from tests.test_web import Client
        from shelf2server.web import make_server
        self.srv = make_server(self.app, "127.0.0.1", 0)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.c = Client(self.srv.server_address[1])

    def test_preview_apply_undo_over_http(self):
        self.touch("Beetlejuice (1988).mkv")
        self.assertTrue(self.c.call("GET", "/api/tidy")[1]["preview"])                      # preview is on by default
        self.assertEqual(self.c.call("POST", "/api/tidy/start", {})[0], 200)
        self.app.tidy.wait()
        st = self.c.call("GET", "/api/tidy")[1]
        self.assertEqual((st["job"]["status"], st["plan"][0]["folder"]), ("ready", "Beetlejuice (1988) [tmdbid-605]"))
        self.assertIn("Beetlejuice (1988).mkv", self.tree())
        self.assertEqual(self.c.call("POST", "/api/tidy/apply", {})[0], 200)
        self.app.tidy.wait()
        self.assertEqual(self.c.call("GET", "/api/tidy")[1]["undo"]["moved"], 1)
        self.assertEqual(self.c.call("POST", "/api/tidy/undo", {})[0], 200)
        self.assertEqual(self.tree(), ["Beetlejuice (1988).mkv"])
        self.assertEqual(self.c.call("POST", "/api/tidy/cancel", {})[0], 200)

    def test_preview_off_runs_straight_through(self):
        self.touch("Beetlejuice (1988).mkv")
        self.c.call("PUT", "/api/config", {"tidy_preview": False})
        self.assertFalse(self.c.call("GET", "/api/tidy")[1]["preview"])
        self.c.call("POST", "/api/tidy/start", {"apply": True}); self.app.tidy.wait()
        self.assertEqual(self.c.call("GET", "/api/tidy")[1]["job"]["status"], "done")
        self.assertEqual(self.tree(), ["Beetlejuice (1988) [tmdbid-605]/Beetlejuice (1988).mkv"])

    def test_errors(self):
        self.assertEqual(self.c.call("POST", "/api/tidy/apply", {})[0], 400)
        self.assertEqual(self.c.call("POST", "/api/tidy/undo", {})[0], 400)
        self.app.config.update({"movies_dir": ""})
        st, body, _ = self.c.call("POST", "/api/tidy/start", {})
        self.assertEqual(st, 400); self.assertIn("Movies folder", body["error"])

    def test_post_bodies_are_consumed_on_a_kept_alive_connection(self):
        import http.client
        self.touch("Beetlejuice (1988).mkv")
        conn = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1])
        hdr = {"Content-Type": "application/json", "Host": "127.0.0.1:%d" % self.srv.server_address[1]}
        for path in ("/api/tidy/cancel", "/api/tidy/apply", "/api/tidy/undo"):
            conn.request("POST", path, body="{}", headers=hdr)
            conn.getresponse().read()
            conn.request("GET", "/api/tidy", headers=hdr)               # would be 501 if the body was left unread
            r = conn.getresponse(); r.read()
            self.assertEqual(r.status, 200, path)
        conn.close()


if __name__ == "__main__":
    unittest.main()
