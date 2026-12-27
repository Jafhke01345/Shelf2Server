import os
import unittest

from shelf2server.backup import BackupError
from shelf2server.db import DuplicateError
from tests.helpers import AppCase


class DbTests(AppCase):
    def add(self, title, upc=None, **kw):
        return self.app.db.add_disc(dict(title=title, upc=upc, **kw))

    def test_add_get_duplicate_and_folder(self):
        d = self.add("Beetlejuice", "883929003556", year="1988", tmdb_id=605)
        self.assertEqual(d["folder"], "Beetlejuice (1988) [tmdbid-605]")
        with self.assertRaises(DuplicateError):
            self.add("Other", "883929003556")
        self.add("No upc one")
        self.add("No upc two")  # several NULL upcs are fine

    def test_title_required(self):
        with self.assertRaises(ValueError):
            self.add("  ")

    def test_update_recomputes_folder(self):
        d = self.add("Old", "1", year="2000")
        n = self.app.db.update_disc(d["id"], {"title": "New", "year": "2001"})
        self.assertEqual(n["folder"], "New (2001)")

    def test_search_filter_sort_page(self):
        for i in range(7):
            self.add("Movie %d" % i, str(1000 + i), genres="Comedy" if i % 2 else "Drama")
        self.add("100% Wolf", "9")
        rows, total = self.app.db.list_discs(q="comedy")
        self.assertEqual(total, 3)
        rows, total = self.app.db.list_discs(q="100%")  # % must be literal
        self.assertEqual(total, 1)
        rows, total = self.app.db.list_discs(sort="title", order="asc", limit=3, offset=0)
        self.assertEqual((len(rows), total), (3, 8))
        self.assertEqual(rows[0]["title"], "100% Wolf")
        _, total = self.app.db.list_discs(flag="not_exported")
        self.assertEqual(total, 8)

    def test_stats_and_flags(self):
        a = self.add("A", "1", tmdb_id=1)
        self.add("B", "2")
        self.app.db.mark_exported(a["id"])
        self.app.db.set_jellyfin_flags({("movie", 1)})
        s = self.app.db.stats()
        self.assertEqual((s["total"], s["exported"], s["in_jellyfin"], s["no_match"]), (2, 1, 1, 1))


    def test_personal_and_archive_categories_are_separate_and_unpriced(self):
        home = self.add("Family reunion", "123456789012", library_type="personal")
        archive = self.add("Newsreel footage", "123456789029", library_type="archive")
        retail = self.add("Commercial DVD", "123456789036")
        self.assertEqual(home["include_in_value"], 0)
        self.assertEqual(archive["include_in_value"], 0)
        self.assertEqual(retail["include_in_value"], 1)
        self.assertEqual(self.app.db.priceable(), [{"id": retail["id"], "title": "Commercial DVD", "price_at": None}])
        self.assertEqual(self.app.db.list_discs(flag="personal")[1], 1)
        self.assertEqual(self.app.db.list_discs(flag="archive")[1], 1)
        self.assertEqual(self.app.db.value_summary()["discs"], 1)

    def test_collection_value_checkbox_can_be_enabled_or_disabled(self):
        home = self.add("Home movie", library_type="personal")
        enabled = self.app.db.update_disc(home["id"], {"include_in_value": True})
        self.assertEqual(enabled["include_in_value"], 1)
        self.assertEqual(len(self.app.db.priceable()), 1)
        disabled = self.app.db.update_disc(home["id"], {"include_in_value": False})
        self.assertEqual(disabled["include_in_value"], 0)
        self.assertEqual(self.app.db.priceable(), [])

    def test_bad_sort_is_ignored(self):
        self.add("A", "1")
        rows, _ = self.app.db.list_discs(sort="1; DROP TABLE discs", order="sideways")
        self.assertEqual(len(rows), 1)


class BackupTests(AppCase):
    def test_backup_restore_and_rotation(self):
        db, bk = self.app.db, self.app.backups
        db.add_disc({"title": "Keep me", "upc": "1"})
        first = bk.create("manual")
        db.add_disc({"title": "Added later", "upc": "2"})
        self.assertEqual(db.stats()["total"], 2)
        bk.restore(first["name"])
        self.assertEqual(db.stats()["total"], 1)
        self.assertTrue(any("pre-restore" in b["name"] for b in bk.list()))
        self.app.config.update({"backup_keep": 3})
        for _ in range(6):
            bk.create()
        self.assertEqual(len(bk.list()), 3)

    def test_rejects_bad_names_and_files(self):
        for bad in ("../x.db", "library-1.db", "", "library-20260101-000000.db"):
            with self.assertRaises(BackupError):
                self.app.backups.path_for(bad)
        junk = os.path.join(self.app.data_dir, "backups", "library-20260101-000000-junk.db")
        with open(junk, "wb") as fh:
            fh.write(b"not sqlite")
        with self.assertRaises(BackupError):
            self.app.backups.restore("library-20260101-000000-junk.db")
        self.app.db.stats()  # database still usable

    def test_auto_backup_after_n_changes(self):
        self.app.config.update({"backup_every_changes": 3})
        for i in range(3):
            self.app.db.add_disc({"title": "T%d" % i, "upc": str(i + 1)})
        self.assertTrue(any("auto" in b["name"] for b in self.app.backups.list()))


if __name__ == "__main__":
    unittest.main()
