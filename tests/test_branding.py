import re
import unittest
from pathlib import Path

from shelf2server import branding
from shelf2server.web import make_server
from tests.test_web import ApiCase

README = (Path(__file__).resolve().parent.parent / "README.md").read_text(encoding="utf-8")


class Donations(unittest.TestCase):
    def test_entries_are_well_formed(self):
        for d in branding.DONATIONS:
            self.assertTrue(d["coin"] and d["symbol"], d)
            self.assertRegex(d["address"], r"^\S{20,}$", "address must be a single token with no spaces")

    def test_addresses_match_readme(self):
        """The README is the cross-check for users, so it must list exactly what the app shows."""
        for d in branding.DONATIONS:
            self.assertIn(d["address"], README, "%s address missing from README.md" % d["symbol"])
        self.assertEqual(len({d["address"] for d in branding.DONATIONS}), len(branding.DONATIONS), "duplicate address")


class DonateApi(ApiCase):
    def test_state_exposes_donations(self):
        saved = list(branding.DONATIONS)
        branding.DONATIONS[:] = [{"coin": "Test", "symbol": "TST", "address": "x" * 30}]
        try:
            self.assertEqual(self.c.call("GET", "/api/state")[1]["donate"][0]["symbol"], "TST")
        finally:
            branding.DONATIONS[:] = saved


if __name__ == "__main__":
    unittest.main()
