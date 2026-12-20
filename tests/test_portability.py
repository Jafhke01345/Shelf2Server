import unittest

from tests.helpers import AppCase
from shelf2server.portability import export_csv, import_csv

LEGACY = ("upc,title,year,tmdb,runtime,genres,rating,director,cast,plot,folder\n"
          '683904111715,I Still Dream of Jeannie,1991,191435,96 min,Comedy,,,,"Plot with, comma\nand newline",x\n'
          "025192225628,E.T. the Extra-Terrestrial,1982,601,115 min,Adventure,,,,,\n")


class Csv(AppCase):
    def test_roundtrip(self):
        self.app.db.add_disc({"title": "Beetlejuice", "upc": "883929003556", "year": "1988", "tmdb_id": 605,
                              "plot": 'He said "hi", twice\nnew line', "cast_names": "A, B"})
        text = export_csv(self.app.db.all_discs())
        self.app.db.delete_discs([d["id"] for d in self.app.db.all_discs()])
        r = import_csv(self.app.db, text)
        self.assertEqual((r["added"], r["updated"], r["errors"]), (1, 0, []))
        d = self.app.db.find_disc_by_upc("883929003556")
        self.assertEqual((d["plot"], d["cast_names"], d["tmdb_id"]), ('He said "hi", twice\nnew line', "A, B", 605))

    def test_imports_legacy_browser_export(self):
        r = import_csv(self.app.db, "\ufeff" + LEGACY)
        self.assertEqual((r["added"], r["errors"]), (2, []))
        d = self.app.db.find_disc_by_upc("683904111715")
        self.assertEqual((d["tmdb_id"], d["plot"]), (191435, "Plot with, comma\nand newline"))
        self.assertEqual(d["folder"], "I Still Dream of Jeannie (1991) [tmdbid-191435]")

    def test_reimport_updates_instead_of_duplicating(self):
        import_csv(self.app.db, LEGACY)
        r = import_csv(self.app.db, LEGACY)
        self.assertEqual((r["added"], r["updated"]), (0, 2))
        self.assertEqual(self.app.db.stats()["total"], 2)

    def test_formula_cells_are_neutralised_and_restored(self):
        self.app.db.add_disc({"title": "=HYPERLINK(\"http://x\")", "upc": "1"})
        text = export_csv(self.app.db.all_discs())
        self.assertIn("'=HYPERLINK", text)
        self.app.db.delete_discs([self.app.db.find_disc_by_upc("1")["id"]])
        import_csv(self.app.db, text)
        self.assertEqual(self.app.db.find_disc_by_upc("1")["title"], '=HYPERLINK("http://x")')

    def test_rejects_non_csv(self):
        for bad in ("", "a,b\n1,2\n"):
            with self.assertRaises(ValueError):
                import_csv(self.app.db, bad)

    def test_bad_rows_are_reported_not_fatal(self):
        r = import_csv(self.app.db, "upc,title\n1,Good\n2,\n3,Also good\n")
        self.assertEqual((r["added"], len(r["errors"])), (2, 1))


if __name__ == "__main__":
    unittest.main()
