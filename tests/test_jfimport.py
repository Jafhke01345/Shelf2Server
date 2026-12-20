import os
import threading
import unittest
from pathlib import Path
from xml.etree import ElementTree as ET

from tests.helpers import AppCase
from tests.test_web import ApiCase
from shelf2server.jellyfin import write_into
from shelf2server.jfimport import movie_folder
from shelf2server.sources import SourceError


class ImportCase(AppCase):
    def setUp(self):
        super().setUp()
        self.movies = Path(self.tmp) / "Movies"
        self.movies.mkdir()
        self.app.config.update({"jellyfin_url": "http://jf.local:8096", "jellyfin_api_key": "jfkey", "movies_dir": str(self.movies)})

        def folder(name, files):
            d = self.movies / name
            d.mkdir()
            for f, data in files.items():
                (d / f).write_bytes(data)
            return d
        self.bj = folder("Beetlejuice (1988)", {"Beetlejuice (1988).mkv": b"VIDEO-BJ"})
        self.et = folder("E.T. (1982)", {"ET.mkv": b"VIDEO-ET", "movie.nfo": b"mine", "folder.png": b"my art"})
        self.job = folder("Italian Job", {"job.mp4": b"VIDEO-JOB"})
        self.shared = folder("Mixed", {"A.mkv": b"1", "B.mkv": b"2"})
        self.local = folder("Matrix (1999)", {"m.mkv": b"VIDEO-MX"})
        (self.movies / "loose.mkv").write_bytes(b"loose")
        mv = lambda name, year, tid, path: {"Name": name, "ProductionYear": year, "Path": str(path),
                                              "ProviderIds": {"Tmdb": str(tid)} if tid else {}}
        self.web.jellyfin_items["Movie"] = [
            mv("Beetlejuice", 1988, 605, self.bj / "Beetlejuice (1988).mkv"),
            mv("E.T. the Extra-Terrestrial", 1982, 601, self.et / "ET.mkv"),
            mv("The Italian Job", 2003, None, self.job / "job.mp4"),
            mv("Unknown Film", 2001, None, self.movies / "Unknown" / "u.mkv"),
            mv("Gone", 1990, 601, "/not/here/Gone/g.mkv"),
            mv("Loose", 2000, 601, self.movies / "loose.mkv"),
            mv("Mixed A", 2000, 2, self.shared / "A.mkv"),
            # Jellyfin's path (inside its container) does not exist here; the folder name matches one in Movies
            mv("The Matrix", 1999, 603, "/data/movies/Matrix (1999)/m.mkv"),
        ]

    def run_import(self):
        self.app.jfimport.start()
        return self.app.jfimport.wait()


class Import(ImportCase):
    def test_full_run(self):
        job = self.run_import()
        self.assertEqual(job["status"], "done", job)
        self.assertEqual(job["total"], 8)
        reasons = {p["title"]: p["reason"] for p in job["problems"]}
        self.assertIn("did not give one sure match", reasons["Unknown Film (2001)"])
        self.assertIn("not found", reasons["Gone (1990)"])
        self.assertIn("loose", reasons["Loose (2000)"])
        self.assertIn("several different movies", reasons["Mixed A (2000)"])
        # written: Beetlejuice, Italian Job (id from TMDB), Matrix (found by folder name). E.T. already complete.
        self.assertEqual((job["written"], job["already_complete"]), (3, 1))
        nfo = ET.parse(self.bj / "movie.nfo").getroot()
        self.assertEqual(nfo.findtext("title"), "Beetlejuice")
        self.assertEqual(nfo.find("uniqueid").text, "605")
        self.assertTrue((self.bj / "poster.jpg").exists())
        self.assertEqual(ET.parse(self.job / "movie.nfo").getroot().find("uniqueid").text, "2")
        self.assertEqual(ET.parse(self.local / "movie.nfo").getroot().findtext("title"), "The Matrix")
        # nothing existing was changed, and no video was touched
        self.assertEqual((self.et / "movie.nfo").read_bytes(), b"mine")
        self.assertEqual(sorted(os.listdir(self.et)), ["ET.mkv", "folder.png", "movie.nfo"])
        self.assertEqual((self.bj / "Beetlejuice (1988).mkv").read_bytes(), b"VIDEO-BJ")
        self.assertEqual((self.job / "job.mp4").read_bytes(), b"VIDEO-JOB")
        self.assertEqual(sorted(os.listdir(self.shared)), ["A.mkv", "B.mkv"])
        self.assertEqual(sorted(os.listdir(self.movies))[-1], "loose.mkv")
        self.assertFalse((self.movies / "Unknown").exists())

    def test_added_to_library_as_imports_not_scans(self):
        self.run_import()
        discs = {d["tmdb_id"]: d for d in self.app.db.all_discs()}
        self.assertTrue({605, 601, 2, 603} <= set(discs))
        self.assertTrue(all(d["origin"] == "jellyfin" and d["upc"] is None for d in discs.values()))
        st = self.app.db.stats()
        self.assertEqual((st["scanned"], st["not_ripped"], st["ready"]), (0, 0, 0))   # imports are not part of the scan pipeline
        self.assertTrue(discs[605]["in_jellyfin"])
        self.assertTrue(discs[605]["exported_at"])

    def test_second_run_changes_nothing(self):
        self.run_import()
        before = len(self.app.db.all_discs())
        job = self.run_import()
        self.assertEqual((job["written"], job["added"]), (0, 0))
        self.assertEqual(len(self.app.db.all_discs()), before)

    def test_existing_scanned_disc_is_reused_not_duplicated(self):
        self.scan("883929003556")
        self.run_import()
        self.assertEqual(len([d for d in self.app.db.all_discs() if d["tmdb_id"] == 605]), 1)
        d = self.app.db.find_disc_by_upc("883929003556")
        self.assertEqual(d["origin"], "scan")
        self.assertEqual(self.app.db.stats()["scanned"], 1)

    def test_needs_keys(self):
        self.app.config.update({"tmdb_api_key": ""})
        with self.assertRaisesRegex(SourceError, "TMDB"):
            self.app.jfimport.start()
        self.app.config.update({"tmdb_api_key": "k" * 32, "jellyfin_api_key": ""})
        with self.assertRaisesRegex(SourceError, "API key"):
            self.app.jfimport.start()

    def test_jellyfin_rejecting_the_key_fails_the_job_clearly(self):
        self.app.config.update({"jellyfin_api_key": "wrong"})
        job = self.run_import()
        self.assertEqual(job["status"], "failed")
        self.assertIn("did not accept the API key", job["error"])

    def test_unwritable_folder_is_reported_not_fatal(self):
        os.chmod(self.bj, 0o555)
        try:
            if os.access(self.bj, os.W_OK):
                self.skipTest("running as a user that ignores permissions")
            job = self.run_import()
        finally:
            os.chmod(self.bj, 0o755)
        self.assertEqual(job["status"], "done")
        self.assertTrue(any("Could not write" in p["reason"] for p in job["problems"]))


class Helpers(unittest.TestCase):
    def test_write_into_skips_kodi_style_nfo_and_any_poster(self):
        import tempfile
        d = Path(tempfile.mkdtemp())
        (d / "Movie.NFO").write_text("x")
        (d / "Poster.JPG").write_bytes(b"x")
        res = write_into(d, {"kind": "movie", "title": "T", "poster_path": "/p.jpg"}, lambda p: b"img")
        self.assertEqual((res["files"], res["skipped"]), ([], ["nfo", "poster"]))
        self.assertEqual(sorted(os.listdir(d)), ["Movie.NFO", "Poster.JPG"])

    def test_movie_folder_rejects_the_library_root_and_empty_folders(self):
        import tempfile
        root = Path(tempfile.mkdtemp())
        (root / "empty").mkdir()
        (root / "a.mkv").write_bytes(b"x")
        self.assertIn("loose", movie_folder(str(root / "a.mkv"), str(root))[1])
        self.assertEqual(movie_folder(str(root / "empty" / "x.mkv"), str(root))[0], None)
        self.assertEqual(movie_folder("", str(root))[0], None)

    def test_bluray_folder_structure_counts_as_a_movie(self):
        import tempfile
        root = Path(tempfile.mkdtemp())
        (root / "Film" / "BDMV").mkdir(parents=True)
        self.assertEqual(movie_folder(str(root / "Film"), str(root))[0], root / "Film")


class ImportApi(ApiCase, ImportCase):
    def setUp(self):
        ImportCase.setUp(self)
        from tests.test_web import Client
        from shelf2server.web import make_server
        self.srv = make_server(self.app, "127.0.0.1", 0)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.c = Client(self.srv.server_address[1])

    def test_status_endpoint_and_import_endpoint(self):
        st, body, _ = self.c.call("GET", "/api/jellyfin/status")
        self.assertEqual((st, body["state"], body["movies"]), (200, "ok", 8))
        self.assertEqual(self.c.call("GET", "/api/jellyfin/import")[1], {"job": None})
        st, body, _ = self.c.call("POST", "/api/jellyfin/import", {})
        self.assertEqual(st, 200)
        self.app.jfimport.wait()
        job = self.c.call("GET", "/api/jellyfin/import")[1]["job"]
        self.assertEqual((job["status"], job["written"]), ("done", 3))

    def test_test_button_message(self):
        st, body, _ = self.c.call("POST", "/api/config/test", {"target": "jellyfin"})
        self.assertTrue(body["ok"])
        self.assertIn("TestJF", body["message"])
        self.app.config.update({"jellyfin_api_key": "nope"})
        body = self.c.call("POST", "/api/config/test", {"target": "jellyfin"})[1]
        self.assertFalse(body["ok"])
        self.assertIn("did not accept the API key", body["message"])

    def test_library_filters_for_pipeline_numbers(self):
        self.scan("883929003556")
        d = self.app.db.find_disc_by_upc("883929003556")
        q = lambda flag: self.c.call("GET", "/api/discs?flag=" + flag)[1]["total"]
        self.assertEqual((q("scanned"), q("not_ripped"), q("not_converted"), q("ready")), (1, 1, 0, 0))
        self.app.db.mark_ripped(d["id"], "/x/y.mkv")
        self.assertEqual((q("not_ripped"), q("not_converted"), q("ready")), (0, 1, 0))
        public = self.c.call("GET", "/api/discs/%d" % d["id"])[1] if False else self.c.call("GET", "/api/discs?flag=not_converted")[1]["discs"][0]
        self.assertTrue(public["needs_convert"])
        self.assertNotIn("pending_mkv", public)
        self.app.db.mark_converted(d["id"], "Fast 1080p30")
        self.assertEqual((q("not_converted"), q("ready")), (0, 1))


if __name__ == "__main__":
    unittest.main()
