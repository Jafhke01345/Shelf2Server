from pathlib import Path

from shelf2server.existing import find_movie
from tests.helpers import AppCase


class ExportFindsTheMovie(AppCase):
    def setUp(self):
        super().setUp()
        self.movies = Path(self.tmp) / "Movies"
        self.movies.mkdir()
        self.app.config.update({"movies_dir": str(self.movies)})

    def put(self, rel):
        path = self.movies / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
        return path

    def test_matching(self):
        def found(title, year, tmdb_id=None):
            hit = find_movie(self.movies, {"title": title, "year": year, "tmdb_id": tmdb_id})
            return hit and hit.relative_to(self.movies.resolve()).as_posix()
        self.put("Atlantis The Lost Empire/title_t00.mkv")
        self.put("Shrek.2.2004.1080p.mkv")
        self.put("Jumanji (2017).mkv")
        self.put("Blade Runner 2049.mkv")
        self.put("Other [tmdbid-8844]/film.mkv")
        self.assertEqual(found("Atlantis: The Lost Empire", "2001"), "Atlantis The Lost Empire/title_t00.mkv")
        self.assertEqual(found("Shrek 2", "2004"), "Shrek.2.2004.1080p.mkv")
        self.assertEqual(found("Blade Runner 2049", "2017"), "Blade Runner 2049.mkv")
        self.assertIsNone(found("Jumanji", "1995"))                 # a different year is a different film
        self.assertIsNone(found("Shrek", "2001"))
        self.assertEqual(found("Anything", "1995", 8844), "Other [tmdbid-8844]/film.mkv")

    def test_export_writes_beside_the_movie_and_marks_it_ready(self):
        self.scan("883929003556")
        disc = self.app.db.find_disc_by_upc("883929003556")
        video = self.put("Mine/%s.mkv" % disc["title"].replace(":", ""))
        res = self.app.export_one(disc, find_existing=True)
        self.assertEqual(res["found"], str(video.resolve()))
        self.assertTrue((video.parent / "movie.nfo").exists())
        self.assertEqual([p.name for p in self.movies.iterdir()], ["Mine"])          # no second folder
        self.assertEqual(self.app.db.stats()["not_ripped"], 0)

    def test_loose_movie_gets_files_named_after_it(self):
        self.scan("883929003556")
        disc = self.app.db.find_disc_by_upc("883929003556")
        video = self.put("%s (%s).mkv" % (disc["title"].replace(":", ""), disc["year"]))
        self.app.export_one(disc, find_existing=True)
        self.assertTrue(video.with_suffix(".nfo").exists())
        self.assertFalse((self.movies / "movie.nfo").exists())
