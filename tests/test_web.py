import json
import threading
import unittest
import urllib.error
import urllib.request

from tests.helpers import AppCase
from shelf2server.web import make_server


class Client:
    def __init__(self, port):
        self.base = "http://127.0.0.1:%d" % port
        self.cookie = ""

    def call(self, method, path, body=None, headers=None, raw=None, ctype="application/json"):
        h = dict(headers or {})
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else (b"" if method != "GET" else None))
        if method != "GET" and ctype:
            h.setdefault("Content-Type", ctype)
        if self.cookie:
            h["Cookie"] = self.cookie
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=h)
        try:
            r = urllib.request.urlopen(req)
        except urllib.error.HTTPError as e:
            r = e
        raw_body = r.read()
        sc = r.headers.get("Set-Cookie")
        if sc:
            self.cookie = sc.split(";")[0] if not sc.split(";")[0].endswith("=") else ""
        try:
            return r.status, json.loads(raw_body), r
        except ValueError:
            return r.status, raw_body, r


class ApiCase(AppCase):
    def setUp(self):
        super().setUp()
        self.srv = make_server(self.app, "127.0.0.1", 0)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.c = Client(self.srv.server_address[1])


class Api(ApiCase):
    def test_static_app_and_headers(self):
        st, body, r = self.c.call("GET", "/")
        self.assertEqual(st, 200)
        self.assertIn(b"Shelf2Server", body)
        self.assertIn("default-src 'self'", r.headers["Content-Security-Policy"])
        self.assertEqual(r.headers["X-Content-Type-Options"], "nosniff")
        for p in ("/app.js", "/theme.js", "/style.css", "/manifest.webmanifest", "/icon.svg", "/sw.js"):
            self.assertEqual(self.c.call("GET", p)[0], 200, p)

    def test_no_inline_script_or_style_in_html(self):
        html = self.c.call("GET", "/")[1].decode()
        self.assertNotIn("<style", html)
        self.assertNotIn("style=", html)
        self.assertNotRegex(html, r"<script(?![^>]*src=)")
        self.assertNotRegex(html, r"\son\w+=")

    def test_path_traversal_blocked(self):
        for p in ("/../config.py", "/%2e%2e/config.py", "/..%2fapp.py", "/static/../../__init__.py"):
            self.assertEqual(self.c.call("GET", p)[0], 404, p)

    def test_scan_flow_end_to_end(self):
        st, scan, _ = self.c.call("POST", "/api/scan", {"upc": "883929003556", "kind": "movie"})
        self.assertEqual((st, scan["status"]), (201, "queued"))
        self.app.scanner.run_once(scan["id"])
        st, d, _ = self.c.call("GET", "/api/scans")
        self.assertEqual(d["scans"][0]["status"], "saved")
        st, d, _ = self.c.call("GET", "/api/discs?q=beetle")
        self.assertEqual((d["total"], d["discs"][0]["poster_url"]), (1, "/posters/bj605.jpg"))
        st, body, r = self.c.call("GET", "/posters/bj605.jpg")
        self.assertEqual((st, r.headers["Content-Type"]), (200, "image/jpeg"))
        self.assertEqual(self.c.call("GET", "/posters/..%2f..%2fconfig.json")[0], 404)
        self.assertEqual(self.c.call("GET", "/posters/x.exe")[0], 404)

    def test_bad_scan_is_400_with_message(self):
        st, d, _ = self.c.call("POST", "/api/scan", {"upc": "883929003557"})
        self.assertEqual(st, 400)
        self.assertIn("check", d["error"])

    def test_disc_crud_and_rematch(self):
        st, d, _ = self.c.call("POST", "/api/discs", {"title": "By hand", "year": "1999"})
        self.assertEqual(st, 201)
        i = d["id"]
        st, d, _ = self.c.call("PUT", "/api/discs/%d" % i, {"title": "Edited", "bogus": "ignored"})
        self.assertEqual((st, d["title"]), (200, "Edited"))
        st, d, _ = self.c.call("POST", "/api/discs/%d/rematch" % i, {"tmdb_id": 601})
        self.assertEqual((d["title"], d["tmdb_id"]), ("E.T. the Extra-Terrestrial", 601))
        self.assertEqual(self.c.call("DELETE", "/api/discs/%d" % i)[0], 200)
        self.assertEqual(self.c.call("GET", "/api/discs/%d" % i)[0], 404)
        self.assertEqual(self.c.call("PUT", "/api/discs/9999", {"title": "x"})[0], 404)

    def test_search_endpoint(self):
        st, d, _ = self.c.call("GET", "/api/search?query=Beetlejuice+(DVD)&kind=movie")
        self.assertEqual([r["id"] for r in d["results"]], [605, 917496])
        self.assertEqual(self.c.call("GET", "/api/search?query=")[0], 400)

    def test_csrf_and_content_type_rules(self):
        st, d, _ = self.c.call("POST", "/api/scan", raw=b'{"upc":"883929003556"}', ctype="text/plain")
        self.assertEqual(st, 415)
        st, d, _ = self.c.call("POST", "/api/scan", raw=b"{not json")
        self.assertEqual(st, 400)

    def test_dns_rebinding_host_check(self):
        st, d, _ = self.c.call("GET", "/api/health", headers={"Host": "evil.example:8000"})
        self.assertEqual(st, 403)
        self.assertEqual(self.c.call("GET", "/api/health", headers={"Host": "localhost:8000"})[0], 200)

    def test_secrets_never_returned(self):
        self.c.call("PUT", "/api/config", {"tmdb_api_key": "SUPERSECRETKEY123456", "movies_dir": "/m"})
        st, raw, _ = self.c.call("GET", "/api/config")
        self.assertNotIn(b"SUPERSECRETKEY", json.dumps(raw).encode())
        self.assertTrue(raw["tmdb_api_key_set"])
        self.assertEqual(raw["tmdb_api_key_hint"][-4:], "3456")
        # blank leaves it alone; explicit clear removes it
        self.c.call("PUT", "/api/config", {"tmdb_api_key": ""})
        self.assertTrue(self.c.call("GET", "/api/config")[1]["tmdb_api_key_set"])
        self.c.call("PUT", "/api/config", {"clear": ["tmdb_api_key"]})
        self.assertFalse(self.c.call("GET", "/api/config")[1]["tmdb_api_key_set"])

    def test_config_tests(self):
        st, d, _ = self.c.call("POST", "/api/config/test", {"target": "tmdb"})
        self.assertTrue(d["ok"])
        st, d, _ = self.c.call("POST", "/api/config/test", {"target": "jellyfin"})
        self.assertFalse(d["ok"])
        st, d, _ = self.c.call("POST", "/api/config/test", {"target": "folders"})
        self.assertFalse(d["ok"])

    def test_export_import_and_backups_api(self):
        self.c.call("POST", "/api/discs", {"title": "One", "upc": "111"})
        st, csv_bytes, r = self.c.call("GET", "/api/export.csv")
        self.assertIn("attachment", r.headers["Content-Disposition"])
        self.assertIn(b"One", csv_bytes)
        self.c.call("POST", "/api/discs/bulk", {"action": "delete", "ids": [1]})
        st, d, _ = self.c.call("POST", "/api/import", raw=csv_bytes, ctype="text/csv")
        self.assertEqual((st, d["added"]), (200, 1))
        st, d, _ = self.c.call("POST", "/api/backups")
        self.assertEqual(st, 201)
        name = d["name"]
        self.assertEqual(self.c.call("GET", "/api/backups")[1]["backups"][0]["name"], name)
        self.assertEqual(self.c.call("GET", "/api/backups/" + name)[0], 200)
        self.assertEqual(self.c.call("GET", "/api/backups/..%2fconfig.json")[0], 404)
        self.assertEqual(self.c.call("POST", "/api/backups/restore", {"name": "nope.db"})[0], 400)
        self.assertEqual(self.c.call("POST", "/api/backups/restore", {"name": name})[0], 200)

    def test_export_all_reports_failures(self):
        self.c.call("POST", "/api/discs", {"title": "One", "upc": "111"})
        st, d, _ = self.c.call("POST", "/api/export-all")
        self.assertEqual((d["exported"], d["failed_count"]), (0, 1))
        self.assertIn("Movies folder", d["failed"][0]["error"])


class Auth(ApiCase):
    def test_login_flow(self):
        self.assertFalse(self.c.call("GET", "/api/state")[1]["auth_required"])
        st, d, _ = self.c.call("POST", "/api/password", {"new": "short"})
        self.assertEqual(st, 400)
        st, d, _ = self.c.call("POST", "/api/password", {"new": "correct horse battery"})
        self.assertEqual(st, 200)
        # the browser that set it stays signed in
        self.assertTrue(self.c.call("GET", "/api/state")[1]["authenticated"])
        anon = type(self.c)(self.srv.server_address[1])
        st, d, _ = anon.call("GET", "/api/discs")
        self.assertEqual(st, 401)
        self.assertEqual(anon.call("GET", "/posters/a.jpg")[0], 401)
        self.assertEqual(anon.call("GET", "/")[0], 200)  # login screen must load
        self.assertEqual(anon.call("GET", "/api/health")[0], 200)
        st, s, _ = anon.call("GET", "/api/state")
        self.assertEqual((s["auth_required"], s["authenticated"], "config" in s), (True, False, False))
        self.assertEqual(anon.call("POST", "/api/login", {"password": "wrong"})[0], 401)
        self.assertEqual(anon.call("POST", "/api/login", {"password": "correct horse battery"})[0], 200)
        self.assertEqual(anon.call("GET", "/api/discs")[0], 200)

    def test_forged_and_expired_tokens_rejected(self):
        self.c.call("POST", "/api/password", {"new": "correct horse battery"})
        for tok in ("session=1.abc", "session=9999999999.deadbeef", "session=", "session=notatoken"):
            anon = type(self.c)(self.srv.server_address[1])
            anon.cookie = tok
            self.assertEqual(anon.call("GET", "/api/discs")[0], 401, tok)

    def test_changing_password_signs_out_other_sessions(self):
        self.c.call("POST", "/api/password", {"new": "first password"})
        other = type(self.c)(self.srv.server_address[1])
        other.call("POST", "/api/login", {"password": "first password"})
        self.assertEqual(other.call("GET", "/api/discs")[0], 200)
        self.assertEqual(self.c.call("POST", "/api/password", {"current": "wrong", "new": "second password"})[0], 403)
        self.c.call("POST", "/api/password", {"current": "first password", "new": "second password"})
        self.assertEqual(other.call("GET", "/api/discs")[0], 401)

    def test_login_throttle(self):
        self.c.call("POST", "/api/password", {"new": "correct horse battery"})
        anon = type(self.c)(self.srv.server_address[1])
        import time
        orig = time.sleep
        time.sleep = lambda s: None
        try:
            codes = [anon.call("POST", "/api/login", {"password": "x"})[0] for _ in range(7)]
        finally:
            time.sleep = orig
        self.assertEqual(codes[:5], [401] * 5)
        self.assertEqual(codes[5], 429)
        self.assertEqual(anon.call("POST", "/api/login", {"password": "correct horse battery"})[0], 429)


if __name__ == "__main__":
    unittest.main()
