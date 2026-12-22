"""Shared test doubles: a fake internet (UPCitemdb, TMDB, Jellyfin) and an App wired to it."""
import json
import shutil
import tempfile
import unittest
from urllib.parse import parse_qs, urlparse

from shelf2server.app import App

BEETLE = {"id": 605, "title": "Beetlejuice", "original_title": "Beetlejuice", "release_date": "1988-03-30",
          "poster_path": "/bj605.jpg", "overview": "A couple of recently deceased ghosts."}
SEQUEL = {"id": 917496, "title": "Beetlejuice Beetlejuice", "original_title": "Beetlejuice Beetlejuice",
          "release_date": "2024-09-04", "poster_path": "/bj2.jpg", "overview": "Sequel."}
ET = {"id": 601, "title": "E.T. the Extra-Terrestrial", "original_title": "E.T. the Extra-Terrestrial",
      "release_date": "1982-06-11", "poster_path": "/et.jpg", "overview": "A boy and an alien."}
JOB69 = {"id": 1, "title": "The Italian Job", "original_title": "The Italian Job", "release_date": "1969-06-02", "poster_path": "/a.jpg"}
JOB03 = {"id": 2, "title": "The Italian Job", "original_title": "The Italian Job", "release_date": "2003-05-30", "poster_path": "/b.jpg"}

DETAILS = {
    605: {"id": 605, "title": "Beetlejuice", "release_date": "1988-03-30", "runtime": 92, "overview": "Ghosts & <bio-exorcists>.",
          "poster_path": "/bj605.jpg", "genres": [{"name": "Fantasy"}, {"name": "Comedy"}],
          "credits": {"cast": [{"name": "Michael Keaton"}, {"name": "Geena Davis"}], "crew": [{"job": "Director", "name": "Tim Burton"}, {"job": "Editor", "name": "X"}]},
          "release_dates": {"results": [{"iso_3166_1": "US", "release_dates": [{"certification": ""}, {"certification": "PG"}]}]}},
    601: {"id": 601, "title": "E.T. the Extra-Terrestrial", "release_date": "1982-06-11", "runtime": 115, "overview": "Phone home.",
          "poster_path": "/et.jpg", "genres": [{"name": "Science Fiction"}], "credits": {"cast": [], "crew": []},
          "release_dates": {"results": []}},
    603: {"id": 603, "title": "The Matrix", "release_date": "1999-03-31", "runtime": 136, "overview": "Red pill.", "poster_path": "/mx.jpg",
          "genres": [{"name": "Action"}], "credits": {"cast": [], "crew": []}, "release_dates": {"results": []}},
    2: {"id": 2, "title": "The Italian Job", "release_date": "2003-05-30", "runtime": 111, "overview": "Heist.", "poster_path": "/b.jpg",
        "genres": [], "credits": {"cast": [], "crew": []}, "release_dates": {"results": []}},
}
UPC_ITEMS = {
    "883929003556": "Beetlejuice (20th Anniversary Edition) (Deluxe Edition) (DVD)",
    "025192225628": "E.T. the Extra-Terrestrial (Widescreen Collector's Edition) [DVD]",
    "012345678905": "The Italian Job (DVD)",
}
MATRIX = {"id": 603, "title": "The Matrix", "original_title": "The Matrix", "release_date": "1999-03-31", "poster_path": "/mx.jpg", "overview": "Red pill."}
SEARCH = {"the matrix": [MATRIX], "beetlejuice": [BEETLE, SEQUEL], "e.t. the extra-terrestrial": [ET], "the italian job": [JOB69, JOB03]}


class FakeWeb:
    """Callable with the same signature as sources.default_fetch."""

    def __init__(self):
        self.calls = []
        self.rate_limit_next = 0
        self.jellyfin_items = {"Movie": [{"Name": "Beetlejuice", "ProviderIds": {"Tmdb": "605"}}], "Series": []}
        self.tmdb_status = 200
        self.jf_modern, self.jf_legacy, self.jf_calls = True, True, []
        # Prices: CompSniper answers by keyword, eBay by UPC. Set cs_status/ebay_status to simulate failures.
        self.cs_items, self.cs_status, self.cs_body, self.cs_calls = {}, 200, None, []
        self.ebay_items, self.ebay_token_status, self.ebay_search_status, self.ebay_calls = {}, 200, 200, []

    def __call__(self, url, headers=None, method="GET", data=None, timeout=20):
        self.calls.append(url)
        u = urlparse(url)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        if u.netloc == "api.upcitemdb.com":
            if self.rate_limit_next:
                self.rate_limit_next -= 1
                return 429, {"retry-after": "2"}, b"{}"
            title = UPC_ITEMS.get(q.get("upc", ""))
            if title:
                return 200, {}, json.dumps({"code": "OK", "items": [{"title": title, "brand": "WB", "images": []}]}).encode()
            return 404, {}, json.dumps({"code": "NOT_FOUND", "message": "not found", "items": []}).encode()
        if u.netloc == "api.themoviedb.org":
            if self.tmdb_status != 200:
                return self.tmdb_status, {}, b"{}"
            parts = u.path.split("/")
            if parts[2] == "search":
                return 200, {}, json.dumps({"results": SEARCH.get(q["query"].lower(), [])}).encode()
            d = DETAILS.get(int(parts[3]))
            return (200, {}, json.dumps(d).encode()) if d else (404, {}, b"{}")
        if u.netloc == "image.tmdb.org":
            return 200, {}, b"\xff\xd8\xff fake jpeg"
        if u.netloc == "api.compsniper.com":
            self.cs_calls.append((u.path, q, dict(headers or {})))
            if self.cs_status != 200:
                return self.cs_status, ({"retry-after": "1"} if self.cs_status == 429 else {}), json.dumps(self.cs_body or {"error": "x"}).encode()
            if u.path == "/v1/account/usage":
                return 200, {}, json.dumps({"used": 3, "quota": 1000}).encode()
            return 200, {}, json.dumps({"keyword": q.get("keyword"), "items": self.cs_items.get(q.get("keyword"), []), "summary": {}}).encode()
        if u.netloc == "api.ebay.com":
            self.ebay_calls.append((u.path, q, dict(headers or {}), data))
            if u.path == "/identity/v1/oauth2/token":
                if self.ebay_token_status != 200:
                    return self.ebay_token_status, {}, json.dumps({"error": "invalid_client"}).encode()
                return 200, {}, json.dumps({"access_token": "tok-%d" % len(self.ebay_calls), "expires_in": 7200}).encode()
            if self.ebay_search_status != 200:
                return self.ebay_search_status, {}, b"{}"
            return 200, {}, json.dumps({"total": 1, "itemSummaries": self.ebay_items.get(q.get("gtin"), [])}).encode()
        if u.hostname == "jf.local":
            self.jf_calls.append((u.path, dict(headers or {})))
            if u.path == "/System/Info/Public":
                return 200, {}, json.dumps({"ServerName": "TestJF", "Version": "10.9", "ProductName": "Jellyfin Server"}).encode()
            hd = headers or {}
            modern = self.jf_modern and 'Token="jfkey"' in hd.get("Authorization", "")
            legacy = self.jf_legacy and hd.get("X-Emby-Token") == "jfkey"
            if not (modern or legacy):
                return 401, {}, b"{}"
            if u.path == "/System/Info":
                return 200, {}, json.dumps({"ServerName": "TestJF", "Version": "10.9"}).encode()
            if u.path == "/Items":
                items = self.jellyfin_items[q["IncludeItemTypes"]]
                lim = int(q.get("Limit", 500))
                start = int(q.get("StartIndex", 0))
                return 200, {}, json.dumps({"Items": items[start:start + lim], "TotalRecordCount": len(items)}).encode()
        return 404, {}, b"{}"


class AppCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.web = FakeWeb()
        self.sleeps = []
        self.app = App(self.tmp + "/data", fetch=self.web, sleep=self.sleeps.append, start_workers=False)
        # Never open a real tray on the machine running the tests
        self.app.config.update({"tmdb_api_key": "k" * 32, "upc_min_interval": 0, "rip_auto_eject": False})
        self.app.limiter.interval = 0
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.addCleanup(self.app.close)

    def scan(self, upc, kind="movie"):
        s = self.app.scanner.submit(upc, kind)
        return self.app.scanner.run_once(s["id"]) if s["status"] == "queued" else s
