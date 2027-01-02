"""The automatic tasks: what they may do by themselves, and what they must leave alone."""
import os
import time
import unittest
from pathlib import Path

from tests.helpers import AppCase
from tests.test_ai_health import model
from tests.test_compare import add, put


def old(path):
    t = time.time() - 3600
    os.utime(path, (t, t))
    return path


class Assistant(AppCase):
    def setUp(self):
        super().setUp()
        self.root = Path(self.tmp, "Movies")
        self.root.mkdir()
        self.app.config.update({"movies_dir": str(self.root)})

    def run_tasks(self, *answers):
        seen = model(self.app, self.web, *answers)
        self.assertTrue(self.app.assistant.run_once())
        return seen

    def stage(self, disc):
        return bool(self.app.db.get_disc(disc["id"])["converted_at"])

    def test_does_nothing_without_ai(self):
        self.assertFalse(self.app.assistant.run_once())

    def test_marks_what_is_on_the_drive_once(self):
        old(put(self.root, "Rango (2011).mkv"))
        put(self.root, "Buddy (1997).mkv")                      # still being copied
        rango, buddy = add(self.app, "Rango", "2011", 2), add(self.app, "Buddy", "1997", 3)
        self.run_tasks()
        self.assertEqual((self.stage(rango), self.stage(buddy)), (True, False))
        self.app.db.set_stage([rango["id"]], "needs_rip")       # the person wants it ripped again
        self.app.assistant.run_once()
        self.assertFalse(self.stage(rango))

    def test_auto_tidy_moves_only_what_the_running_time_confirms(self):
        self.app.config.update({"auto_tidy": True, "tmdb_api_key": "k"})
        self.app.tidy.probe = lambda video: (0, "")
        f = old(put(self.root, "Beetlejuice (1988).mkv"))
        self.run_tasks('{"title": ""}')
        self.assertTrue(f.exists())
        self.assertTrue(self.app.assistant.status()["left"])

        self.app.tidy.probe = lambda video: (92, "")            # TMDB says 92 minutes
        self.app.assistant.run_once()
        self.assertFalse(f.exists())
        self.assertEqual(len(list(self.root.glob("*/Beetlejuice (1988).mkv"))), 1)

    def test_auto_tidy_leaves_sub_collections(self):
        self.app.config.update({"auto_tidy": True, "tmdb_api_key": "k"})
        a = old(put(self.root, "Grandpa/Beetlejuice (1988).mkv"))
        b = old(put(self.root, "Grandpa/christmas.mp4"))
        self.run_tasks('{"title": ""}')
        self.assertTrue(a.exists() and b.exists())

    def test_skill_file_is_sent_and_can_be_replaced(self):
        seen = model(self.app, self.web, '{"title": ""}', '{"title": ""}')
        self.app.ai.guess_title("a.mkv")
        self.assertIn("helper skill", seen[-1][1]["messages"][0]["content"])
        Path(self.app.data_dir, "skill.md").write_text("MY RULES", encoding="utf-8")
        self.app.ai.guess_title("a.mkv")
        self.assertTrue(seen[-1][1]["messages"][0]["content"].startswith("MY RULES"))


if __name__ == "__main__":
    unittest.main()
