"""Auto upscaling: the settings follow from what the video is."""
import unittest
from pathlib import Path

from shelf2server import autoprofile
from tests.helpers import AppCase
from tests.test_restoration import FFMPEG_HERE, RestorationEndToEnd

FILM = "Repeated Fields: Neither: 900 Top: 300 Bottom: 300\nMulti frame detection: TFF: 500 BFF: 0 Progressive: 900\n"
VIDEO = "Repeated Fields: Neither: 1500 Top: 0 Bottom: 0\nMulti frame detection: TFF: 1400 BFF: 0 Progressive: 100\n"


class Choose(AppCase):
    def pick(self, width, height, report="", name="Film (2001).mkv", **disc):
        if disc:
            self.app.db.add_disc(dict({"title": "Film", "year": "2001", "kind": "movie"}, **disc))
        info = {"width": width, "height": height, "frame_rate": 29.97, "duration": 600}
        return autoprofile.choose(self.app, lambda *a, **k: report, "ffmpeg", Path(self.tmp, name), info, self.tmp, True)[:2]

    def test_by_size_and_field_pattern(self):
        self.assertEqual(self.pick(720, 480, FILM), ("dvd_live_action_fast", "film"))
        self.assertEqual(self.pick(720, 480, VIDEO), ("dvd_live_action_fast", "force"))
        self.assertEqual(self.pick(1920, 1080), ("conservative", "auto"))
        self.assertEqual(self.pick(3840, 2160), ("uhd_live_action", "auto"))

    def test_library_genre_and_footage(self):
        self.assertEqual(self.pick(720, 480, genres="Animation, Family")[0], "dvd_animation")

    def test_archive_footage_is_not_invented(self):
        self.assertEqual(self.pick(720, 480, library_type="archive")[0], "conservative")


@unittest.skipUnless(FFMPEG_HERE, "needs real ffmpeg and ffprobe")
class AutoEndToEnd(RestorationEndToEnd):
    def test_auto_is_the_default_and_says_why(self):
        self.app.restoration.start(str(self.make("Home (2001).mkv")))
        self.app.restoration._thread.join(90)
        job = self.app.restoration.job
        self.assertEqual(job["status"], "done", job)
        self.assertIn("Auto chose DVD", job["why"])


del RestorationEndToEnd      # imported for its setup; its own tests already run in test_restoration

if __name__ == "__main__":
    unittest.main()
