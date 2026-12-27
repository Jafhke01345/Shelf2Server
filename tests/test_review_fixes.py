"""Regression tests for problems found in a code review."""
import http.client
import unittest
from unittest import mock

from tests.helpers import AppCase
from tests.test_web import ApiCase
from shelf2server import rip
from shelf2server.cleaning import check_digit_ok, clean_title
from shelf2server.portability import export_csv, import_csv
from shelf2server.rip import RipError


class Web(ApiCase):
    def test_unread_body_is_never_parsed_as_the_next_request(self):
        port = self.srv.server_address[1]
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        self.addCleanup(conn.close)
        smuggled = b"GET /api/state HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n"
        conn.request("POST", "/api/nope", body=smuggled, headers={"Host": "127.0.0.1:%d" % port})
        r = conn.getresponse()
        r.read()
        self.assertEqual(r.getheader("Connection"), "close")

    def test_api_token_cannot_change_how_the_account_signs_in(self):
        user = self.app.auth.create_user("admin", "password1", "admin")
        token, _ = self.app.auth.create_token(user["id"], "script", "viewer", None)
        auth = {"Authorization": "Bearer " + token}
        for path, body in (("/api/password", {"current": "password1", "new": "password2"}),
                           ("/api/me/mfa/setup", {}), ("/api/me/mfa/enable", {"code": "000000"}),
                           ("/api/me/mfa/disable", {"password": "password1"})):
            st, _, _ = self.c.call("POST", path, body, headers=auth)
            self.assertEqual(st, 403, path)
        self.assertEqual(self.app.auth.get_user_by_name("admin")["id"], user["id"])


    def test_metrics_scrape_by_ip_works_when_host_names_are_restricted(self):
        import threading
        from shelf2server.web import make_server
        from tests.test_web import Client
        with mock.patch.dict("os.environ", {"UPC_ALLOWED_HOSTS": "media.example.com", "UPC_METRICS_PUBLIC": "1"}):
            srv = make_server(self.app, "127.0.0.1", 0)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            self.addCleanup(srv.server_close)
            self.addCleanup(srv.shutdown)
            c = Client(srv.server_address[1])
            port = srv.server_address[1]
            self.assertEqual(c.call("GET", "/metrics", headers={"Host": "10.1.2.3:%d" % port})[0], 200)
            self.assertEqual(c.call("GET", "/metrics", headers={"Host": "evil.example"})[0], 403)


    def test_local_server_starts_without_a_name_lookup(self):
        from shelf2server.web import make_server
        with mock.patch("socket.getfqdn", side_effect=AssertionError("slow lookup")):
            make_server(self.app, "127.0.0.1", 0).server_close()


class Library(AppCase):
    def test_real_titles_survive_cleaning(self):
        self.assertEqual(clean_title("Uncut Gems")[0], "Uncut Gems")
        self.assertEqual(clean_title("The 6th Day")[0], "The 6th Day")
        self.assertEqual(clean_title("Jaws (Uncut)")[0], "Jaws")

    def test_upc_e_check_digit(self):
        self.assertTrue(check_digit_ok("04252614"))
        self.assertFalse(check_digit_ok("04252615"))

    def test_restoring_the_oldest_backup_does_not_rotate_it_away(self):
        self.app.config.update({"backup_keep": 3})
        self.app.db.add_disc({"title": "First", "upc": "1"})
        oldest = self.app.backups.create("manual")["name"]
        for i in range(2):
            self.app.db.add_disc({"title": "Later %d" % i, "upc": str(i + 2)})
            self.app.backups.create()
        self.app.backups.restore(oldest)
        self.assertEqual(self.app.db.stats()["total"], 1)

    def test_movie_only_import_keeps_tv_jellyfin_flags(self):
        d = self.app.db.add_disc({"title": "Show", "kind": "tv", "tmdb_id": 9})
        self.app.db.set_jellyfin_flags({("tv", 9)})
        self.app.db.set_jellyfin_flags(set(), kinds=("movie",))
        self.assertTrue(self.app.db.get_disc(d["id"])["in_jellyfin"])

    def test_csv_reimport_of_a_barcodeless_movie_updates_it(self):
        self.app.db.add_disc({"title": "No Code", "year": "2000"}, origin="jellyfin")
        r = import_csv(self.app.db, export_csv(self.app.db.all_discs()))
        self.assertEqual((r["added"], self.app.db.stats()["total"]), (0, 1))


class CustomArgs(unittest.TestCase):
    def test_abbreviated_and_bundled_input_output_are_refused(self):
        for bad in ("--inp /x", "--outp=/tmp/x", "-Oo /tmp/x", "-2i /etc/passwd"):
            with self.subTest(bad=bad), self.assertRaises(RipError):
                rip.parse_custom_args(bad)


class Tidy(AppCase):
    def test_undo_record_exists_even_if_the_run_dies_part_way(self):
        import os
        from pathlib import Path
        root = Path(self.tmp) / "Movies"
        root.mkdir()
        self.app.config.update({"movies_dir": str(root)})
        for name in ("Beetlejuice (1988).mkv", "The Matrix (1999).mkv"):
            (root / name).write_bytes(b"x")
        self.app.tidy.start(apply=False)
        self.app.tidy.wait()
        real, calls = os.rename, []

        def die_on_second(src, dst, *a, **k):
            if str(src).endswith(".mkv"):
                calls.append(src)
                if len(calls) == 2:
                    raise KeyboardInterrupt
            return real(src, dst, *a, **k)
        with mock.patch("os.rename", die_on_second), mock.patch("threading.excepthook"):
            self.app.tidy.apply()
            self.app.tidy.wait()
        self.assertEqual(len(calls), 2)
        self.assertTrue(list(self.app.tidy.undo_dir().glob("undo-*.json")))


if __name__ == "__main__":
    unittest.main()
