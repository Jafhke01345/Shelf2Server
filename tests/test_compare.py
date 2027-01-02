"""Comparing a folder on disk with the Library."""
import unittest
from pathlib import Path

from shelf2server.compare import compare, folder_in, videos
from tests.helpers import AppCase
from tests.test_web import ApiCase


def put(root, rel):
    p = Path(root, rel)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"x")
    return p


def add(app, title, year, tid):
    return app.db.add_disc({"title": title, "year": year, "tmdb_id": tid, "kind": "movie"})


class Compare(AppCase):
    def test_groups(self):
        root = Path(self.tmp, "My Films")
        put(root, "Family/Buddy (1997) [tmdbid-15170]/Buddy (1997).mkv")
        put(root, "Family/SHREK_THE_THIRD/title_t00.mkv")
        put(root, "Family/Agust Rush/movie.mkv")
        put(root, "Grandpa/christmas.mp4")
        put(root, "Shows/Jeannie/Jeannie S01E01.mkv")
        put(root, ".Trash-1000/Gone (2000).mkv")
        for a in (("Buddy", "1997", 15170), ("Shrek the Third", "2007", 810), ("August Rush", "2007", 1), ("Rango", "2011", 2)):
            add(self.app, *a)
        done = add(self.app, "Eragon", "2006", 3)
        self.app.db.set_stage([done["id"]], "done")
        entries = videos([str(root)])
        r = compare(self.app.db.all_discs(), entries)
        names = lambda k: [d.get("title", d.get("file")) for d in r[k]]
        self.assertEqual(names("update"), ["Buddy", "Shrek the Third"])
        self.assertEqual(names("maybe"), ["August Rush"])
        self.assertEqual(names("to_rip"), ["Rango"])
        self.assertEqual(names("missing"), ["Eragon"])
        self.assertEqual(names("unknown"), ["Grandpa"])

    def test_folder_in_a_sentence(self):
        root = Path(self.tmp, "My Films")
        root.mkdir()
        self.assertEqual(folder_in("check %s and compare to library" % root), str(root))
        self.assertEqual(folder_in("80s horror and/or comedy"), "")


class CompareApi(ApiCase):
    def test_endpoint(self):
        root = Path(self.tmp, "films")
        put(root, "Rango (2011).mkv")
        status, data = self.c.call("POST", "/api/compare", {"query": "check %s please" % root})[:2]
        self.assertEqual((status, data["videos"]), (200, 1))
        self.assertEqual(self.c.call("POST", "/api/compare", {"folder": "/"})[0], 400)
        self.assertEqual(self.c.call("POST", "/api/compare", {})[0], 400)


if __name__ == "__main__":
    unittest.main()
