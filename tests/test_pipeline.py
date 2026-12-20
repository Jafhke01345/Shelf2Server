import unittest

from tests.helpers import AppCase

BEETLE_UPC, ET_UPC, JOB_UPC, MISSING_UPC = "883929003556", "025192225628", "012345678905", "036000291452"


class Pipeline(AppCase):
    def test_sure_match_saves_itself(self):
        s = self.scan(BEETLE_UPC)
        self.assertEqual(s["status"], "saved", s["message"])
        disc = self.app.db.find_disc_by_upc(BEETLE_UPC)
        self.assertEqual((disc["title"], disc["year"], disc["tmdb_id"]), ("Beetlejuice", "1988", 605))
        self.assertEqual(disc["genres"], "Fantasy, Comedy")
        self.assertEqual(disc["rating"], "PG")
        self.assertEqual(disc["director"], "Tim Burton")
        self.assertEqual(disc["runtime"], "92 min")
        self.assertEqual(disc["folder"], "Beetlejuice (1988) [tmdbid-605]")

    def test_punctuated_title_matches(self):
        self.assertEqual(self.scan(ET_UPC)["status"], "saved")

    def test_ambiguous_remake_goes_to_review(self):
        s = self.scan(JOB_UPC)
        self.assertEqual(s["status"], "review")
        self.assertEqual(len(s["candidates"]), 2)
        disc = self.app.scanner.confirm(s["id"], tmdb_id=2)
        self.assertEqual(disc["year"], "2003")
        self.assertEqual(self.app.db.get_scan(s["id"])["status"], "saved")

    def test_unknown_barcode_fails_then_manual_entry(self):
        s = self.scan(MISSING_UPC)
        self.assertEqual(s["status"], "failed")
        self.assertIn("No entry", s["message"])
        disc = self.app.scanner.confirm(s["id"], manual={"title": "Home Video", "year": "1999"})
        self.assertEqual(disc["title"], "Home Video")
        self.assertIsNone(disc["tmdb_id"])
        with self.assertRaises(ValueError):
            self.app.scanner.confirm(s["id"], manual={"title": "again"})  # already saved

    def test_manual_requires_title(self):
        s = self.scan(MISSING_UPC)
        with self.assertRaises(ValueError):
            self.app.scanner.confirm(s["id"], manual={"title": " "})

    def test_duplicate_scan_is_flagged_not_added(self):
        self.scan(BEETLE_UPC)
        s = self.app.scanner.submit("0" + BEETLE_UPC)  # same disc, 13-digit form
        self.assertEqual(s["status"], "duplicate")
        self.assertEqual(self.app.db.stats()["total"], 1)

    def test_bad_barcodes_rejected_immediately(self):
        for bad in ("123", "883929003557", "abc"):
            with self.assertRaises(ValueError):
                self.app.scanner.submit(bad)

    def test_same_open_scan_not_queued_twice(self):
        a = self.app.scanner.submit(BEETLE_UPC)
        b = self.app.scanner.submit(BEETLE_UPC)
        self.assertEqual(a["id"], b["id"])

    def test_rate_limit_requeues_with_wait(self):
        self.web.rate_limit_next = 1
        s = self.app.scanner.submit(BEETLE_UPC)
        r = self.app.scanner.run_once(s["id"])
        self.assertEqual(r["status"], "queued")
        self.assertEqual(self.sleeps, [2])
        r = self.app.scanner.run_once(s["id"])
        self.assertEqual(r["status"], "saved")

    def test_rate_limit_gives_up(self):
        self.web.rate_limit_next = 99
        s = self.app.scanner.submit(BEETLE_UPC)
        for _ in range(7):
            r = self.app.scanner.run_once(s["id"])
        self.assertEqual(r["status"], "failed")

    def test_lookup_is_cached(self):
        self.scan(JOB_UPC)
        before = [c for c in self.web.calls if "upcitemdb" in c]
        s = self.app.db.add_scan(JOB_UPC, "movie", "queued")
        self.app.scanner.run_once(s["id"])
        self.assertEqual([c for c in self.web.calls if "upcitemdb" in c], before)

    def test_no_tmdb_key_sends_to_review(self):
        self.app.config.update({"clear": [], "tmdb_api_key": ""})
        s = self.scan(BEETLE_UPC)
        self.assertEqual(s["status"], "review")
        self.assertEqual(s["raw_title"].split(" (")[0], "Beetlejuice")

    def test_bad_tmdb_key_fails_with_clear_message(self):
        self.web.tmdb_status = 401
        s = self.scan(BEETLE_UPC)
        self.assertEqual(s["status"], "failed")
        self.assertIn("API key", s["message"])

    def test_auto_save_off_asks_for_confirmation(self):
        self.app.config.update({"auto_save": False})
        s = self.scan(BEETLE_UPC)
        self.assertEqual((s["status"], s["candidates"][0]["id"]), ("review", 605))
        self.assertEqual(self.app.db.stats()["total"], 0)

    def test_retry_requeues(self):
        s = self.scan(MISSING_UPC)
        r = self.app.scanner.retry(s["id"])
        self.assertEqual(r["status"], "queued")

    def test_paid_key_uses_paid_endpoint_and_pacing(self):
        self.assertEqual(self.app.upc_source().limiter.interval, 0)  # test config
        self.app.config.update({"upc_min_interval": 10})
        self.assertEqual(self.app.upc_source().limiter.interval, 10)
        self.app.config.update({"upcitemdb_key": "paidkey"})
        self.assertEqual(self.app.upc_source().limiter.interval, 2.0)
        self.scan(BEETLE_UPC)
        self.assertTrue(any("/prod/v1/lookup" in c for c in self.web.calls))

    def test_restart_requeues_pending(self):
        s = self.app.scanner.submit(BEETLE_UPC)
        self.assertEqual(self.app.db.pending_scan_ids(), [s["id"]])


if __name__ == "__main__":
    unittest.main()
