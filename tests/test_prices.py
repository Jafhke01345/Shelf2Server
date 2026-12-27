import base64
import json
import threading
import unittest

from tests.helpers import AppCase
from shelf2server import prices
from shelf2server.prices import QuotaExceeded
from shelf2server.sources import SourceError


def sold(*amounts, cond="Pre-Owned"):
    return [{"soldPrice": a, "soldCurrency": "USD", "endedAt": "2026-12-%02dT10:00:00Z" % (i + 1), "condition": cond,
             "title": "Beetlejuice DVD", "url": "https://www.ebay.com/itm/%d" % (1000 + i)} for i, a in enumerate(amounts)]


def listing(*amounts):
    return [{"title": "Beetlejuice DVD", "price": {"value": str(a), "currency": "USD"}, "condition": "Used",
             "itemWebUrl": "https://www.ebay.com/itm/%d" % (2000 + i)} for i, a in enumerate(amounts)]


class Maths(unittest.TestCase):
    def test_money(self):
        self.assertEqual(prices.money("$1,234.5"), 1234.5)
        self.assertIsNone(prices.money("free")); self.assertIsNone(prices.money(0)); self.assertIsNone(prices.money(None))

    def test_summary(self):
        s = prices.summarize([5, 7, 9])
        self.assertEqual((s["median"], s["low"], s["high"], s["count"]), (7, 5, 9, 3))
        self.assertEqual(s["mean"], 7.0)
        self.assertIsNone(prices.summarize([]))

    def test_outliers_removed_only_with_enough_samples(self):
        many = [6, 7, 7, 8, 8, 9, 9, 10, 400]
        s = prices.summarize(many)
        self.assertEqual(s["high"], 10); self.assertEqual(s["count"], 8)
        few = prices.summarize([6, 400])
        self.assertEqual(few["high"], 400)

    def test_default_query_and_upc12(self):
        self.assertEqual(prices.default_query({"title": "Beetlejuice", "year": "1988"}), "Beetlejuice 1988 DVD")
        self.assertEqual(prices.default_query({"title": "Alien", "year": ""}), "Alien DVD")
        self.assertEqual(prices.EbayBrowse.upc12("0883929003556"), "883929003556")
        self.assertEqual(prices.EbayBrowse.upc12("883929003556"), "883929003556")
        with self.assertRaises(SourceError):
            prices.EbayBrowse.upc12("")


class PriceCase(AppCase):
    def setUp(self):
        super().setUp()
        self.app.config.update({"compsniper_key": "cs_live_abc", "ebay_app_id": "APP", "ebay_cert_id": "CERT"})
        self.d = self.app.db.add_disc({"title": "Beetlejuice", "year": "1988", "upc": "883929003556", "tmdb_id": 605})

    def disc(self, i=None):
        return self.app.db.get_disc(i or self.d["id"])


class CompSniperPath(PriceCase):
    def test_sold_price_stored_with_breakdown(self):
        self.web.cs_items["Beetlejuice 1988 DVD"] = sold(6, 8, 10, 12)
        out = self.app.prices.refresh(self.d["id"])
        self.assertEqual((out["price_median"], out["price_low"], out["price_high"], out["price_count"]), (9.0, 6.0, 12.0, 4))
        self.assertEqual((out["price_source"], out["price_kind"]), ("compsniper", "sold"))
        self.assertTrue(out["price_at"])
        comps = json.loads(out["price_data"])
        self.assertEqual(len(comps), 4)
        self.assertTrue(comps[0]["url"].startswith("https://"))
        path, q, headers = self.web.cs_calls[-1]
        self.assertEqual(path, "/v1/scrape")
        self.assertEqual((q["sold"], q["ebaySite"]), ("true", "ebay.com"))
        self.assertEqual(headers["Authorization"], "Bearer cs_live_abc")
        self.assertEqual(self.web.ebay_calls, [])                       # no fallback needed


    def test_personal_and_archive_items_are_never_sent_to_upc_pricing(self):
        for category, upc in (("personal", "123456789012"), ("archive", "123456789029")):
            item = self.app.db.add_disc({"title": category, "upc": upc, "library_type": category})
            with self.assertRaises(SourceError):
                self.app.prices.refresh(item["id"])
        self.assertEqual(self.web.cs_calls, [])
        self.assertEqual(self.web.ebay_calls, [])

    def test_bad_rows_are_ignored(self):
        items = sold(10) + [{"soldPrice": "n/a"}, {"soldPrice": 5, "soldCurrency": "GBP"}, {"soldPrice": 0}]
        items[0]["url"] = "javascript:alert(1)"
        self.web.cs_items["Beetlejuice 1988 DVD"] = items
        out = self.app.prices.refresh(self.d["id"])
        self.assertEqual(out["price_count"], 1)
        self.assertEqual(json.loads(out["price_data"])[0]["url"], "")   # only https links survive

    def test_custom_query_is_used_and_remembered(self):
        self.web.cs_items["Beetlejuice Special Edition DVD"] = sold(20, 22)
        out = self.app.prices.refresh(self.d["id"], "Beetlejuice Special Edition DVD")
        self.assertEqual(out["price_median"], 21.0)
        self.assertEqual(out["price_query"], "Beetlejuice Special Edition DVD")
        self.web.cs_items["Beetlejuice Special Edition DVD"] = sold(30)
        self.assertEqual(self.app.prices.refresh(self.d["id"])["price_median"], 30.0)   # reused without retyping


class EbayFallback(PriceCase):
    def test_falls_back_to_asking_prices_by_upc(self):
        self.web.ebay_items["883929003556"] = listing(8, 10, 15)
        out = self.app.prices.refresh(self.d["id"])
        self.assertEqual((out["price_source"], out["price_kind"], out["price_median"]), ("ebay", "asking", 10.0))
        tok = [c for c in self.web.ebay_calls if c[0].endswith("/token")][0]
        want = "Basic " + base64.b64encode(b"APP:CERT").decode()
        self.assertEqual(tok[2]["Authorization"], want)
        self.assertIn(b"grant_type=client_credentials", tok[3])
        self.assertIn(b"api_scope", tok[3])
        search = [c for c in self.web.ebay_calls if "item_summary" in c[0]][0]
        self.assertEqual(search[1]["gtin"], "883929003556")
        self.assertEqual(search[2]["X-EBAY-C-MARKETPLACE-ID"], "EBAY_US")
        self.assertTrue(search[2]["Authorization"].startswith("Bearer tok-"))

    def test_token_is_reused(self):
        self.web.ebay_items["883929003556"] = listing(8)
        self.app.prices.refresh(self.d["id"]); self.app.prices.refresh(self.d["id"])
        self.assertEqual(len([c for c in self.web.ebay_calls if c[0].endswith("/token")]), 1)

    def test_ebay_only_setup(self):
        self.app.config.update({"compsniper_key": ""})
        self.web.ebay_items["883929003556"] = listing(5, 7)
        self.assertEqual(self.app.prices.refresh(self.d["id"])["price_kind"], "asking")
        self.assertEqual(self.web.cs_calls, [])

    def test_movie_without_upc_cannot_use_ebay(self):
        self.app.config.update({"compsniper_key": ""})
        x = self.app.db.add_disc({"title": "No Code", "year": "2000"}, origin="jellyfin")
        with self.assertRaises(SourceError) as cm:
            self.app.prices.refresh(x["id"])
        self.assertIn("UPC", str(cm.exception))
        self.assertIn("UPC", self.disc(x["id"])["price_note"])


class Failures(PriceCase):
    def test_nothing_configured(self):
        self.app.config.update({"compsniper_key": "", "ebay_app_id": "", "ebay_cert_id": ""})
        with self.assertRaises(SourceError):
            self.app.prices.refresh(self.d["id"])
        self.assertFalse(self.app.prices.configured())

    def test_rejected_keys_are_explained_and_old_price_kept(self):
        self.web.cs_items["Beetlejuice 1988 DVD"] = sold(10)
        self.app.prices.refresh(self.d["id"])
        self.web.cs_status = 401
        self.app.config.update({"ebay_app_id": ""})
        with self.assertRaises(SourceError) as cm:
            self.app.prices.refresh(self.d["id"])
        self.assertIn("did not accept", str(cm.exception))
        d = self.disc()
        self.assertEqual(d["price_median"], 10.0)                         # the earlier price survives
        self.assertIn("did not accept", d["price_note"])

    def test_no_sold_results_then_ebay_has_none_either(self):
        with self.assertRaises(SourceError) as cm:
            self.app.prices.refresh(self.d["id"])
        self.assertIn("no sold copies", str(cm.exception))
        self.assertIn("no current listings", str(cm.exception))
        self.assertIsNone(self.disc()["price_median"])

    def test_quota_exhausted_falls_back_when_ebay_is_set(self):
        self.web.cs_status, self.web.cs_body = 429, {"code": "quota_exceeded"}
        self.web.ebay_items["883929003556"] = listing(9)
        self.assertEqual(self.app.prices.refresh(self.d["id"])["price_source"], "ebay")

    def test_quota_exhausted_alone_raises_quota(self):
        self.app.config.update({"ebay_app_id": ""})
        self.web.cs_status, self.web.cs_body = 429, {"code": "quota_exceeded"}
        with self.assertRaises(QuotaExceeded):
            self.app.prices.refresh(self.d["id"])

    def test_rate_limit_waits_and_retries_once(self):
        calls = []
        real = self.web.__call__

        def flaky(url, *a, **k):
            if "compsniper" in url and "scrape" in url and not calls:
                calls.append(1)
                return 429, {"retry-after": "3"}, json.dumps({"code": "rate_limited"}).encode()
            return real(url, *a, **k)
        self.app.fetch = flaky
        self.web.cs_items["Beetlejuice 1988 DVD"] = sold(11)
        self.assertEqual(self.app.prices.refresh(self.d["id"])["price_median"], 11.0)
        self.assertIn(3, self.sleeps)

    def test_ebay_keys_rejected(self):
        self.app.config.update({"compsniper_key": ""})
        self.web.ebay_token_status = 401
        with self.assertRaises(SourceError) as cm:
            self.app.prices.refresh(self.d["id"])
        self.assertIn("App ID", str(cm.exception))


class OnScan(PriceCase):
    def setUp(self):
        super().setUp()
        self.app.db.delete_discs([self.d["id"]])      # the scan below should be the one adding Beetlejuice

    def test_scan_queues_a_price_lookup(self):
        self.web.cs_items["Beetlejuice 1988 DVD"] = sold(7, 9)
        r = self.scan("883929003556")
        self.assertEqual(r["status"], "saved", r)
        self.app.prices.wait_queue()
        disc = self.app.db.find_disc_by_upc("883929003556")
        self.assertEqual(disc["price_median"], 8.0)

    def test_auto_can_be_off_or_unconfigured(self):
        self.app.config.update({"price_auto": False})
        self.web.cs_items["Beetlejuice 1988 DVD"] = sold(7)
        self.scan("883929003556"); self.app.prices.wait_queue()
        self.assertIsNone(self.app.db.find_disc_by_upc("883929003556")["price_median"])
        self.assertEqual(self.web.cs_calls, [])

    def test_a_price_failure_never_breaks_scanning(self):
        self.web.cs_status = 500
        self.app.config.update({"ebay_app_id": ""})
        r = self.scan("883929003556")
        self.assertEqual(r["status"], "saved")
        self.app.prices.wait_queue()
        self.assertTrue(self.app.db.find_disc_by_upc("883929003556")["price_note"])


class Batch(PriceCase):
    def setUp(self):
        super().setUp()
        self.e = self.app.db.add_disc({"title": "Alien", "year": "1979", "upc": "012345678905"})
        self.f = self.app.db.add_disc({"title": "Dune", "year": "2021", "upc": "111111111116"})
        for t, y, v in (("Beetlejuice", 1988, (10, 12)), ("Alien", 1979, (20, 22)), ("Dune", 2021, (5, 7))):
            self.web.cs_items["%s %d DVD" % (t, y)] = sold(*v)

    def test_prices_everything_and_skips_fresh_ones(self):
        self.app.prices.start(); self.app.prices.wait()
        job = self.app.prices.status()["job"]
        self.assertEqual((job["status"], job["total"], job["priced"], job["failed"]), ("done", 3, 3, 0))
        with self.assertRaises(SourceError) as cm:                          # all under 30 days old now
            self.app.prices.start()
        self.assertIn("30 days", str(cm.exception))
        self.app.prices.start(force=True); self.app.prices.wait()
        self.assertEqual(self.app.prices.status()["job"]["total"], 3)

    def test_old_prices_are_refreshed(self):
        self.app.prices.start(); self.app.prices.wait()
        self.app.db._run("UPDATE discs SET price_at='2020-01-01T00:00:00Z' WHERE id=?", (self.e["id"],))
        self.app.prices.start(); self.app.prices.wait()
        job = self.app.prices.status()["job"]
        self.assertEqual((job["total"], job["skipped_fresh"]), (1, 2))

    def test_quota_stops_the_batch(self):
        self.app.config.update({"ebay_app_id": ""})
        real = self.web.__call__
        n = []

        def quota(url, *a, **k):
            if "scrape" in url:
                n.append(1)
                if len(n) > 1:
                    return 429, {}, json.dumps({"code": "quota_exceeded"}).encode()
            return real(url, *a, **k)
        self.app.fetch = quota
        self.app.prices.start(); self.app.prices.wait()
        job = self.app.prices.status()["job"]
        self.assertEqual(job["priced"], 1)
        self.assertIn("quota", job["stopped"])
        self.assertEqual(len(n), 2)                                          # it stopped instead of failing every movie

    def test_collection_value_matches_the_prices(self):
        self.app.prices.start(); self.app.prices.wait()
        v = self.app.db.value_summary()
        self.assertEqual((v["discs"], v["priced"], v["total"], v["asking"]), (3, 3, 11.0 + 21.0 + 6.0, 0))
        self.assertEqual((v["low"], v["high"]), (10 + 20 + 5, 12 + 22 + 7))
        self.assertTrue(v["updated"])
        self.assertEqual(self.app.db.value_summary(q="Alien")["total"], 21.0)    # follows the library's search and filters

    def test_value_counts_asking_prices_separately(self):
        self.web.cs_items.clear()
        self.web.ebay_items["883929003556"] = listing(10)
        self.app.prices.refresh(self.d["id"])
        v = self.app.db.value_summary()
        self.assertEqual((v["priced"], v["asking"], v["total"]), (1, 1, 10.0))

    def test_sorting_by_price(self):
        self.app.prices.start(); self.app.prices.wait()
        rows, _ = self.app.db.list_discs(sort="price", order="desc")
        self.assertEqual([r["title"] for r in rows], ["Alien", "Beetlejuice", "Dune"])


class Api(PriceCase):
    def setUp(self):
        super().setUp()
        from tests.test_web import Client
        from shelf2server.web import make_server
        self.srv = make_server(self.app, "127.0.0.1", 0)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.c = Client(self.srv.server_address[1])
        self.web.cs_items["Beetlejuice 1988 DVD"] = sold(6, 8, 10)

    def test_refresh_one_and_detail(self):
        st, body, _ = self.c.call("POST", "/api/prices/refresh", {"disc_id": self.d["id"]})
        self.assertEqual(st, 200, body)
        self.assertEqual(body["price_median"], 8.0)
        self.assertEqual(len(body["comps"]), 3)
        self.assertEqual(body["price_query_default"], "Beetlejuice 1988 DVD")
        st, detail, _ = self.c.call("GET", "/api/discs/%d" % self.d["id"])
        self.assertEqual(detail["comps"][0]["price"], 10.0)                  # newest sale first
        self.assertNotIn("price_data", detail)

    def test_list_has_value_and_no_comps(self):
        self.c.call("POST", "/api/prices/refresh", {"disc_id": self.d["id"]})
        st, body, _ = self.c.call("GET", "/api/discs?sort=price")
        self.assertEqual(body["value"]["total"], 8.0)
        self.assertNotIn("price_data", body["discs"][0])
        self.assertEqual(body["discs"][0]["price_median"], 8.0)

    def test_errors(self):
        self.assertEqual(self.c.call("POST", "/api/prices/refresh", {"disc_id": 999})[0], 404)
        self.app.config.update({"compsniper_key": "", "ebay_app_id": ""})
        st, body, _ = self.c.call("POST", "/api/prices/refresh", {})
        self.assertEqual(st, 400); self.assertIn("Settings", body["error"])

    def test_batch_endpoint_and_status(self):
        st, body, _ = self.c.call("POST", "/api/prices/refresh", {})
        self.assertEqual(st, 200)
        self.app.prices.wait()
        st, body, _ = self.c.call("GET", "/api/prices")
        self.assertEqual(body["job"]["priced"], 1)
        self.assertEqual(body["sources"], {"compsniper": True, "ebay": True})
        self.assertEqual(self.c.call("POST", "/api/prices/cancel", {})[0], 200)

    def test_keys_are_never_returned_and_can_be_tested(self):
        st, cfg, _ = self.c.call("GET", "/api/config")
        for k in ("compsniper_key", "ebay_app_id", "ebay_cert_id"):
            self.assertNotIn(k, cfg)
            self.assertTrue(cfg[k + "_set"])
        self.assertNotIn("cs_live_abc", json.dumps(cfg))
        st, r, _ = self.c.call("POST", "/api/config/test", {"target": "compsniper"})
        self.assertTrue(r["ok"], r)
        st, r, _ = self.c.call("POST", "/api/config/test", {"target": "ebay"})
        self.assertTrue(r["ok"], r)
        self.web.cs_status = 401
        st, r, _ = self.c.call("POST", "/api/config/test", {"target": "compsniper"})
        self.assertFalse(r["ok"])
        st, state, _ = self.c.call("GET", "/api/state")
        self.assertEqual(state["prices"], {"compsniper": True, "ebay": True})

    def test_keys_save_and_clear_like_other_secrets(self):
        self.c.call("PUT", "/api/config", {"compsniper_key": "", "price_auto": False})
        self.assertEqual(self.app.config.get("compsniper_key"), "cs_live_abc")     # blank means keep
        self.c.call("PUT", "/api/config", {"clear": ["compsniper_key"]})
        self.assertEqual(self.app.config.get("compsniper_key"), "")
        self.assertFalse(self.app.config.get("price_auto"))


if __name__ == "__main__":
    unittest.main()
