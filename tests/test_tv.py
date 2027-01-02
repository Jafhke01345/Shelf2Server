"""TV discs: which titles are episodes, which episode each is, and filing only what was confirmed."""
import json
import os
import sys
import time
import unittest
from pathlib import Path

from shelf2server.rip import RipError
from shelf2server.tvrip import by_order, episode_titles, name_match, season_from_label
from tests.helpers import AppCase
from tests.test_rip import write_exec

TV_MAKEMKV = r'''#!%(py)s
import os, sys
cmd = [a for a in sys.argv[1:] if not a.startswith("-")]
if cmd[0] == "info" and cmd[1] == "disc:9999":
    print('DRV:0,2,999,12,"Fake","JEANNIE_S2_D1","/dev/sr0"')
elif cmd[0] == "info":
    print('CINFO:2,0,"JEANNIE_S2_D1"')
    for n, dur in ((0, "0:25:10"), (1, "0:25:30"), (2, "0:25:00"), (3, "1:15:40"), (4, "0:02:00")):
        print('TINFO:%%d,9,0,"%%s"' %% (n, dur)); print('TINFO:%%d,11,0,"1000"' %% n)
else:
    open(os.path.join(cmd[3], "t%%s.mkv" %% cmd[2]), "wb").write(b"E" + cmd[2].encode())
'''

EPISODES = [{"episode_number": n, "name": name, "runtime": 25} for n, name in
            ((1, "Happy Anniversary"), (2, "Always on Sunday"), (3, "My Incredible Shrinking Master"), (4, "My Wild-Eyed Master"))]


def eps():
    return [{"number": e["episode_number"], "name": e["name"], "runtime": e["runtime"]} for e in EPISODES]


def title(n, minutes):
    return {"id": n, "seconds": minutes * 60}


class Pure(unittest.TestCase):
    def test_labels_and_names(self):
        self.assertEqual([season_from_label(x) for x in ("JEANNIE_S2_D1", "SHOW SEASON 12", "DISC1", "US4X3")], [2, 12, 0, 0])
        self.assertEqual(name_match("ALWAYS ON SUNDAY", eps()), 2)
        self.assertEqual(name_match("I Dream of Jeannie", eps()), 0)

    def test_play_all_and_extras_are_left_out(self):
        rows = episode_titles([title(0, 25), title(1, 26), title(2, 25), title(3, 76), title(4, 2)], [25])
        self.assertEqual([t["id"] for t in rows], [0, 1, 2])

    def test_order_with_a_double_episode(self):
        items = by_order([{"seconds": 3000}, {"seconds": 1500}], eps(), 1)
        self.assertEqual([(i["episode"], i["last"]) for i in items], [(1, 2), (3, 0)])


@unittest.skipIf(os.name == "nt", "fake tools are POSIX scripts")
class TvDisc(AppCase):
    def setUp(self):
        super().setUp()
        tool = Path(self.tmp) / "bin" / "makemkvcon"
        tool.parent.mkdir()
        write_exec(tool, TV_MAKEMKV)
        self.tv = Path(self.tmp) / "TV"
        self.tv.mkdir()
        self.app.config.update({"makemkvcon_path": str(tool), "tv_dir": str(self.tv), "tmdb_api_key": "k",
                                "rip_remux_only": True, "subs_auto": False})
        web = self.app.fetch

        def fetch(url, headers=None, method="GET", data=None, timeout=20):
            if "/tv/77/season/2" in url:
                return 200, {}, json.dumps({"episodes": EPISODES}).encode()
            return web(url, headers, method, data, timeout)
        self.app.fetch = fetch
        self.disc = self.app.db.add_disc({"title": "I Dream of Jeannie", "year": "1965", "tmdb_id": 77, "kind": "tv"})

    def finish(self):
        job = self.app.rip.wait(60)
        self.assertEqual(job["status"], "done", job)

    def test_rip_confirm_file_and_carry_on(self):
        self.app.tv.start_rip(self.disc["id"])
        self.finish()
        items = self.app.tv.manifest(self.disc["id"])["items"]
        self.assertEqual([(i["title"], i["episode"]) for i in items], [(0, 1), (1, 2), (2, 3)])
        self.assertEqual(list(self.tv.rglob("*.mkv")), [])          # nothing is filed before it is confirmed
        same = [{"title": 0, "episode": 1}, {"title": 1, "episode": 1}]
        with self.assertRaises(RipError):
            self.app.tv.start_file(self.disc["id"], same)
        self.app.tv.start_file(self.disc["id"], [{"title": 0, "episode": 2}, {"title": 1, "episode": 1},
                                                 {"title": 2, "use": "extra"}])
        self.finish()
        season = next(self.tv.glob("*/Season 02"))
        self.assertEqual(sorted(p.name for p in season.iterdir()),
                         ["I Dream of Jeannie (1965) S02E01.mkv", "I Dream of Jeannie (1965) S02E02.mkv"])
        self.assertEqual((season / "I Dream of Jeannie (1965) S02E02.mkv").read_bytes(), b"E0")
        self.assertEqual(len(list((season.parent / "extras").iterdir())), 1)
        self.assertIsNone(self.app.tv.manifest(self.disc["id"]))
        self.app.tv.start_rip(self.disc["id"])                      # the next disc starts after what is there
        self.finish()
        self.assertEqual(self.app.tv.manifest(self.disc["id"])["items"][0]["episode"], 3)

    def test_next_disc_while_the_last_waits_to_be_checked(self):
        tv = self.app.tv
        for _ in range(2):
            tv.start_rip(self.disc["id"])
            self.finish()
        first, second = tv.batches(self.disc["id"])
        self.assertEqual(([i["episode"] for i in first["items"]], [i["episode"] for i in second["items"]][:1]), ([1, 2, 3], [4]))
        self.assertTrue(all(Path(i["file"]).is_file() for b in (first, second) for i in b["items"]))
        self.assertEqual((tv.status(self.disc["id"])["pending"]["id"], tv.status(self.disc["id"])["waiting"]), (first["id"], 2))
        tv.start_file(self.disc["id"], [{"title": i["title"], "episode": i["episode"]} for i in first["items"]])
        self.finish()
        self.assertEqual([b["id"] for b in tv.batches(self.disc["id"])], [second["id"]])
        self.assertTrue(all(Path(i["file"]).is_file() for i in second["items"]))
        tv.discard(self.disc["id"])
        self.assertEqual(tv.batches(self.disc["id"]), [])

    def test_a_conversion_does_not_hold_the_drive(self):
        movie = self.app.db.add_disc({"title": "Alien", "year": "1979", "tmdb_id": 348})
        job = self.app.rip._new_job("convert", movie)          # converting, nothing in the drive
        self.addCleanup(self.app.rip._jobs.pop, job["id"], None)
        self.assertEqual(self.app.rip.reading_jobs(), [])
        self.app.tv.start_rip(self.disc["id"])
        deadline = time.time() + 30
        while time.time() < deadline and not self.app.tv.batches(self.disc["id"]):
            time.sleep(0.05)
        self.assertTrue(self.app.tv.batches(self.disc["id"]))
        while time.time() < deadline and len(self.app.rip.active_jobs()) > 1:
            time.sleep(0.05)

    def test_ai_title_card_beats_disc_order(self):
        cards = ["Always on Sunday", "Happy Anniversary", "My Incredible Shrinking Master"]
        self.app.ai.enabled = lambda: True
        self.app.tv._still = lambda video, at, path, width: "data:image/jpeg;base64,AAAA"
        self.app.tidy.probe = lambda video: (25, "")
        self.app.ai.title_card = lambda images: cards.pop(0)
        self.app.tv.start_rip(self.disc["id"])
        self.finish()
        items = self.app.tv.manifest(self.disc["id"])["items"]
        self.assertEqual([i["episode"] for i in items], [2, 1, 3])
        self.assertTrue(all(i["sure"] and "title card" in i["how"] for i in items))


if __name__ == "__main__":
    unittest.main()
