import os
import unittest
from pathlib import Path
from xml.etree import ElementTree as ET

from tests.helpers import AppCase
from shelf2server.jellyfin import ExportError, export_disc, nfo_xml
from shelf2server.sources import SourceError


class Exporter(AppCase):
    def setUp(self):
        super().setUp()
        self.movies = Path(self.tmp) / "Movies"
        self.movies.mkdir()
        self.app.config.update({"movies_dir": str(self.movies)})
        self.scan("883929003556")
        self.disc = self.app.db.find_disc_by_upc("883929003556")

    def test_writes_folder_nfo_poster(self):
        res = self.app.export_one(self.disc)
        folder = self.movies / "Beetlejuice (1988) [tmdbid-605]"
        self.assertTrue(res["created"])
        self.assertEqual(sorted(os.listdir(folder)), ["movie.nfo", "poster.jpg"])
        root = ET.parse(folder / "movie.nfo").getroot()  # must be well-formed XML
        self.assertEqual(root.findtext("title"), "Beetlejuice")
        self.assertEqual(root.findtext("year"), "1988")
        self.assertEqual(root.findtext("runtime"), "92")
        self.assertEqual(root.find("uniqueid").attrib["type"], "tmdb")
        self.assertEqual(root.find("uniqueid").text, "605")
        self.assertEqual([a.findtext("name") for a in root.findall("actor")], ["Michael Keaton", "Geena Davis"])
        self.assertIn("<bio-exorcists>", root.findtext("plot"))  # escaped on disk, restored on parse
        self.assertIsNotNone(self.app.db.get_disc(self.disc["id"])["exported_at"])

    def test_never_overwrites_without_asking(self):
        self.app.export_one(self.disc)
        nfo = self.movies / "Beetlejuice (1988) [tmdbid-605]" / "movie.nfo"
        nfo.write_text("my edits")
        res = self.app.export_one(self.disc)
        self.assertFalse(res["created"])
        self.assertEqual(nfo.read_text(), "my edits")
        self.app.export_one(self.disc, overwrite=True)
        self.assertIn("<movie>", nfo.read_text())

    def test_poster_failure_is_a_warning_not_a_failure(self):
        def boom(_):
            raise SourceError("no poster")
        res = export_disc(self.disc, self.movies, boom, overwrite=True)
        self.assertEqual(res["warnings"], ["no poster"])
        self.assertIn("movie.nfo", res["files"])

    def test_missing_or_unset_folder(self):
        self.app.config.update({"movies_dir": str(self.movies / "nope")})
        with self.assertRaises(ExportError):
            self.app.export_one(self.disc)
        self.app.config.update({"movies_dir": ""})
        with self.assertRaises(ExportError):
            self.app.export_one(self.disc)

    def test_cannot_escape_library_folder(self):
        evil = dict(self.disc, folder="../escaped")
        with self.assertRaises(ExportError):
            export_disc(evil, self.movies)
        self.assertFalse((Path(self.tmp) / "escaped").exists())
        # titles with slashes are sanitized at save time anyway
        d = self.app.db.add_disc({"title": "../../etc/passwd", "upc": "5"})
        self.assertNotIn("/", d["folder"])

    def test_tv_uses_tvshow_nfo(self):
        tv = Path(self.tmp) / "TV"
        tv.mkdir()
        self.app.config.update({"tv_dir": str(tv)})
        d = self.app.db.add_disc({"title": "Show", "kind": "tv", "year": "2001", "tmdb_id": 9})
        self.app.export_one(d)
        self.assertTrue((tv / "Show (2001) [tmdbid-9]" / "tvshow.nfo").exists())

    def test_nfo_escapes_xml(self):
        xml = nfo_xml({"kind": "movie", "title": "A & B <C>", "plot": "x ]]> y", "genres": "", "tmdb_id": None})
        self.assertEqual(ET.fromstring(xml).findtext("title"), "A & B <C>")


class JellyfinSync(AppCase):
    def test_ping_and_flags(self):
        self.app.config.update({"jellyfin_url": "http://jf.local:8096/", "jellyfin_api_key": "jfkey"})
        self.assertEqual(self.app.jellyfin().ping()["name"], "TestJF")
        self.scan("883929003556")
        self.scan("025192225628")
        res = self.app.sync_jellyfin()
        self.assertEqual(res["matched"], 1)
        self.assertTrue(self.app.db.find_disc_by_upc("883929003556")["in_jellyfin"])
        self.assertFalse(self.app.db.find_disc_by_upc("025192225628")["in_jellyfin"])
        # removed from Jellyfin later -> flag clears on next sync
        self.web.jellyfin_items["Movie"] = []
        self.app.sync_jellyfin()
        self.assertFalse(self.app.db.find_disc_by_upc("883929003556")["in_jellyfin"])

    def test_a_movie_found_in_jellyfin_becomes_ready_once(self):
        self.app.config.update({"jellyfin_url": "http://jf.local:8096/", "jellyfin_api_key": "jfkey"})
        self.scan("883929003556")
        db = self.app.db
        disc_id = db.find_disc_by_upc("883929003556")["id"]
        self.assertEqual(self.app.sync_jellyfin()["moved"], 1)
        stats = db.stats()
        self.assertEqual((stats["not_ripped"], stats["ready"], stats["needs_subs"]), (0, 1, 0))
        db.set_stage([disc_id], "needs_rip")
        self.assertEqual(self.app.sync_jellyfin()["moved"], 0)          # the hand-picked stage stays
        self.assertEqual(db.stats()["not_ripped"], 1)
        for stage, key in (("needs_convert", "not_converted"), ("needs_subs", "needs_subs"), ("done", "ready")):
            db.set_stage([disc_id], stage)
            self.assertEqual(db.stats()[key], 1, stage)
        self.assertEqual(db.stats()["needs_subs"], 0)
        with self.assertRaises(ValueError):
            db.set_stage([disc_id], "nonsense")

    def test_wrong_key_and_unconfigured(self):
        with self.assertRaises(SourceError):
            self.app.jellyfin().ping()
        self.app.config.update({"jellyfin_url": "http://jf.local", "jellyfin_api_key": "wrong"})
        with self.assertRaises(SourceError) as cm:
            self.app.jellyfin().ping()
        self.assertIn("did not accept the API key", str(cm.exception))

    def cfg(self, url="http://jf.local:8096", key="jfkey"):
        self.app.config.update({"jellyfin_url": url, "jellyfin_api_key": key})

    def test_sends_the_standard_authorization_header_only(self):
        self.cfg()
        self.assertEqual(self.app.jellyfin().ping()["movies"], 1)
        authed = [h for path, h in self.web.jf_calls if path != "/System/Info/Public"]
        self.assertTrue(authed and all("Authorization" in h and "X-Emby-Token" not in h for h in authed))
        self.assertIn('Token="jfkey"', authed[0]["Authorization"])
        # the open endpoint never gets the key
        self.assertTrue(all("Authorization" not in h for p, h in self.web.jf_calls if p == "/System/Info/Public"))

    def test_falls_back_to_legacy_header_for_old_servers(self):
        self.cfg()
        self.web.jf_modern = False
        self.assertEqual(self.app.jellyfin().ping()["name"], "TestJF")

    def test_modern_only_server_with_legacy_disabled(self):
        self.cfg()
        self.web.jf_legacy = False
        self.assertEqual(self.app.jellyfin().status()["state"], "ok")

    def test_address_forms_are_accepted(self):
        for url in ("jf.local:8096", "http://jf.local:8096/", "  http://jf.local:8096/web/index.html  ", "http://jf.local:8096/web/"):
            with self.subTest(url=url):
                self.cfg(url)
                self.assertEqual(self.app.jellyfin().status()["state"], "ok")

    def test_key_with_stray_spaces_or_quotes(self):
        self.cfg(key=' "jfkey"\n')
        self.assertEqual(self.app.jellyfin().status()["state"], "ok")

    def test_status_states(self):
        self.assertEqual(self.app.jellyfin().status()["state"], "unset")
        self.cfg(key="wrong")
        st = self.app.jellyfin().status()
        self.assertEqual(st["state"], "rejected")
        self.assertIn("API key", st["message"])
        self.cfg(url="ftp://x")
        self.assertEqual(self.app.jellyfin().status()["state"], "error")
        self.cfg(key="")
        self.assertEqual(self.app.jellyfin().status()["state"], "error")
        self.cfg()
        st = self.app.jellyfin().status()
        self.assertEqual((st["state"], st["movies"], st["version"]), ("ok", 1, "10.9"))
        self.assertIn("TestJF", st["message"])

    def test_html_instead_of_json_is_explained(self):
        self.cfg()
        orig = self.web.__call__
        self.app.fetch = lambda url, headers=None, **kw: (200, {}, b"<html>login</html>")
        st = self.app.jellyfin().status()
        self.assertEqual(st["state"], "error")
        self.assertIn("not like Jellyfin", st["message"])

    def test_unreachable_is_reported(self):
        self.cfg()
        def down(url, headers=None, **kw):
            raise SourceError("Network problem reaching jf.local:8096 (refused)")
        self.app.fetch = down
        self.assertEqual(self.app.jellyfin().status()["state"], "unreachable")

    def test_movies_listing_has_paths_and_ids(self):
        self.cfg()
        self.web.jellyfin_items["Movie"] = [{"Name": "A", "ProductionYear": 1999, "Path": "/m/A (1999)/A.mkv", "ProviderIds": {"Tmdb": "5"}},
                                            {"Name": "B", "Path": "/m/B/B.mkv", "ProviderIds": {}}]
        self.assertEqual(self.app.jellyfin().movies(),
                         [{"name": "A", "year": "1999", "tmdb_id": 5, "path": "/m/A (1999)/A.mkv"},
                          {"name": "B", "year": "", "tmdb_id": None, "path": "/m/B/B.mkv"}])


if __name__ == "__main__":
    unittest.main()
