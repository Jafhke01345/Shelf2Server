"""TheDiscDB: recognising a disc by its title sizes and times, and never depending on the site."""
import json
import os
import unittest

from shelf2server.discdb import match, parse_discs
from shelf2server.sources import SourceError
from tests.test_tv import TvDisc


def answer(*discs, release="Season 2 DVD"):
    return {"data": {"mediaItems": {"nodes": [{"releases": [{"title": release, "discs": list(discs)}]}]}}}


def disc(*rows):
    return {"name": "Disc One", "titles": [{"duration": d, "size": s, "item": {"type": kind, "season": "2", "episode": e, "title": n} if kind else None}
                                           for d, s, kind, e, n in rows]}


def mine(n, seconds, size):
    return {"id": n, "seconds": seconds, "size": size}


class Matching(unittest.TestCase):
    ROWS = (("0:25:10", 1000, "Episode", "3", "C"), ("0:25:30", 1001, "Episode", "1", "A"), ("0:01:00", 50, None, "", ""))

    def test_matches_on_size_and_time(self):
        found, which = match(parse_discs(answer(disc(*self.ROWS))), [mine(0, 1510, 1000), mine(1, 1531, 1001)])
        self.assertEqual({k: v["episode"] for k, v in found.items()}, {0: 3, 1: 1})
        self.assertEqual(which, "Season 2 DVD, Disc One")

    def test_one_title_in_common_is_not_a_match(self):
        self.assertEqual(match(parse_discs(answer(disc(*self.ROWS))), [mine(0, 1510, 1000), mine(1, 900, 7)]), ({}, ""))

    def test_editions_that_disagree_claim_nothing(self):
        other = disc(("0:25:10", 1000, "Episode", "4", "D"), ("0:25:30", 1001, "Episode", "1", "A"))
        found, _ = match(parse_discs(answer(disc(*self.ROWS), other)), [mine(0, 1510, 1000), mine(1, 1530, 1001)])
        self.assertEqual(list(found), [1])

    def test_nonsense_is_ignored(self):
        for data in ({}, {"data": None}, {"errors": []}, {"data": {"mediaItems": {"nodes": [None]}}}):
            self.assertEqual(parse_discs(data), [])


@unittest.skipIf(os.name == "nt", "fake tools are POSIX scripts")
class Ripping(TvDisc):
    def catalogue(self, reply):
        inner = self.app.fetch

        def fetch(url, headers=None, method="GET", data=None, timeout=20):
            if "thediscdb.com" in url:
                self.asked = json.loads(data)["variables"]
                return reply()
            return inner(url, headers, method, data, timeout)
        self.app.fetch = fetch

    def test_episodes_and_extras_come_from_the_catalogue(self):
        listing = disc(("0:25:10", 1000, "Episode", "3", "C"), ("0:25:30", 1001, "Episode", "1", "A"),
                       ("0:25:00", 1002, "Episode", "2", "B"), ("0:02:00", 1000, "Extra", "", "Blooper Reel"))
        self.catalogue(lambda: (200, {}, json.dumps(answer(listing)).encode()))
        self.app.tv.start_rip(self.disc["id"])
        self.finish()
        self.assertEqual(self.asked, {"tmdb": "77", "type": "Series"})
        items = self.app.tv.manifest(self.disc["id"])["items"]
        self.assertEqual([(i["title"], i["episode"], i.get("use", "episode")) for i in items],
                         [(0, 3, "episode"), (1, 1, "episode"), (2, 2, "episode"), (4, 0, "extra")])
        self.app.tv.start_file(self.disc["id"], [{"title": i["title"], "episode": i["episode"], "use": i.get("use", "episode")} for i in items])
        self.finish()
        self.assertEqual([p.name for p in next(self.tv.glob("*/extras")).iterdir()], ["Blooper Reel.mkv"])

    def test_site_being_down_changes_nothing(self):
        def down():
            raise SourceError("no network")
        self.catalogue(down)
        self.app.tv.start_rip(self.disc["id"])
        self.finish()
        self.assertEqual([i["episode"] for i in self.app.tv.manifest(self.disc["id"])["items"]], [1, 2, 3])


del TvDisc          # its own tests run from test_tv

if __name__ == "__main__":
    unittest.main()
