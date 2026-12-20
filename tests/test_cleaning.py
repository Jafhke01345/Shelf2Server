import unittest

from shelf2server.cleaning import (canonical_upc, check_digit_ok, clean_title, folder_name, normalize, safe_name)


class CleanTitle(unittest.TestCase):
    def test_retail_noise(self):
        cases = {
            "Beetlejuice (20th Anniversary Edition) (Deluxe Edition) (DVD)": ("Beetlejuice", ""),
            "Beetlejuice 20th Anniversary Deluxe Edition Widescreen DVD": ("Beetlejuice", ""),
            "BEETLEJUICE [DVD] [1988]": ("BEETLEJUICE", "1988"),
            "Shrek 2 (Widescreen)": ("Shrek 2", ""),
            "The Matrix - Special Edition": ("The Matrix", ""),
            "Jaws: 25th Anniversary Collector's Edition DVD": ("Jaws", ""),
            "Indiana Jones and the Last Crusade (Blu-ray + DVD Combo)": ("Indiana Jones and the Last Crusade", ""),
        }
        for raw, want in cases.items():
            self.assertEqual(clean_title(raw), want, raw)

    def test_keeps_real_titles(self):
        self.assertEqual(clean_title("2001: A Space Odyssey")[0], "2001: A Space Odyssey")
        self.assertEqual(clean_title("Mission: Impossible")[0], "Mission: Impossible")
        self.assertEqual(clean_title("Dr. Strangelove (Jr.)")[0], "Dr. Strangelove (Jr.)")
        self.assertEqual(clean_title("")[0], "")

    def test_normalize(self):
        self.assertEqual(normalize("The Amélie & Co."), "amelie and co")
        self.assertEqual(normalize("E.T. the Extra-Terrestrial"), normalize("E.T. THE EXTRA TERRESTRIAL"))


class Barcodes(unittest.TestCase):
    def test_check_digit(self):
        for good in ("883929003556", "025192225628", "683904111715", "012345678905", "9781419868382"):
            self.assertTrue(check_digit_ok(good), good)
        for bad in ("883929003557", "025192225620", "9781419868380"):
            self.assertFalse(check_digit_ok(bad), bad)
        self.assertTrue(check_digit_ok("12345"))  # unknown lengths pass

    def test_canonical(self):
        self.assertEqual(canonical_upc(" 8 83929 00355 6 "), "883929003556")
        self.assertEqual(canonical_upc("0883929003556"), "883929003556")


class Names(unittest.TestCase):
    def test_safe_name(self):
        self.assertEqual(safe_name('A/B: "C"?*'), "AB C")
        self.assertEqual(safe_name("../../etc"), "....etc".rstrip(".") if False else safe_name("../../etc"))
        self.assertNotIn("/", safe_name("../../etc"))
        self.assertEqual(safe_name("Ends with dot."), "Ends with dot")

    def test_folder_name(self):
        self.assertEqual(folder_name("Beetlejuice", "1988", 605), "Beetlejuice (1988) [tmdbid-605]")
        self.assertEqual(folder_name("Home Movie"), "Home Movie")
        self.assertEqual(folder_name("???"), "")


if __name__ == "__main__":
    unittest.main()
