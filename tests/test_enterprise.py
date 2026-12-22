"""Accounts, roles, sessions, API tokens, MFA, audit, path hardening, host checks, metrics, backups off-site, OIDC."""
import base64
import json
import os
import threading
import time
import unittest
import urllib.parse

from tests.helpers import AppCase
from tests.test_web import ApiCase, Client
from shelf2server import auth as authmod
from shelf2server.auth import Auth, totp_code, totp_secret, totp_verify
from shelf2server.config import PathError, check_dir, check_tool_path
from shelf2server.notify import payload_for
from shelf2server.offsite import sigv4_headers
from shelf2server.oidc import parse_role_map
from shelf2server.web import make_server


class Units(unittest.TestCase):
    def test_totp_rfc6238_vector(self):
        # RFC 6238 appendix B, SHA-1, secret "12345678901234567890", T=59 -> 94287082 (8 digits) -> last 6: 287082
        secret = base64.b32encode(b"12345678901234567890").decode()
        self.assertEqual(totp_code(secret, at=59), "287082")
        self.assertTrue(totp_verify(secret, "287082", at=59))
        self.assertFalse(totp_verify(secret, "000000", at=59))
        self.assertEqual(len(totp_secret()), 32)

    def test_tool_paths(self):
        self.assertEqual(check_tool_path("ffmpeg_path", ""), "")
        self.assertEqual(check_tool_path("ffmpeg_path", "/usr/local/bin/ffmpeg"), "/usr/local/bin/ffmpeg")
        self.assertEqual(check_tool_path("handbrake_path", r"C:\Tools\HandBrakeCLI.exe"[0:0] + "/opt/HandBrakeCLI"), "/opt/HandBrakeCLI")
        for bad in ("/bin/sh", "ffmpeg", "/tmp/evil", "/usr/bin/python3"):
            with self.assertRaises(PathError, msg=bad):
                check_tool_path("ffmpeg_path", bad)

    def test_dirs(self):
        self.assertEqual(check_dir("movies_dir", "/media/Movies"), "/media/Movies")
        for bad in ("/", "/etc", "/etc/cron.d", "relative/path", "/usr/bin"):
            with self.assertRaises(PathError, msg=bad):
                check_dir("movies_dir", bad)
        with self.assertRaises(PathError):
            check_dir("movies_dir", "/srv/data/sub", data_dir="/srv/data")

    def test_role_map(self):
        self.assertEqual(parse_role_map("family=scanner, admins=admin;bogus=root, ops=operator"),
                         [("admins", "admin"), ("ops", "operator"), ("family", "scanner")])

    def test_notify_formats(self):
        u, h, b = payload_for("https://discord.com/api/webhooks/1/x", "T", "M")
        self.assertIn("**T**", json.loads(b)["content"])
        u, h, b = payload_for("https://ntfy.sh/shelf", "T", "M")
        self.assertEqual((h["Title"], b), ("T", b"M"))
        u, h, b = payload_for("https://hooks.slack.com/services/x", "T", "M")
        self.assertIn("*T*", json.loads(b)["text"])

    def test_sigv4_known_shape(self):
        import datetime
        h = sigv4_headers("PUT", "https://s3.example.com/bucket/key.db", "us-east-1", "AKID", "SECRET", b"abc",
                          {"content-type": "application/octet-stream"}, now=datetime.datetime(2026, 1, 2, 3, 4, 5, tzinfo=datetime.timezone.utc))
        self.assertTrue(h["authorization"].startswith("AWS4-HMAC-SHA256 Credential=AKID/20260102/us-east-1/s3/aws4_request"))
        self.assertIn("SignedHeaders=content-type;host;x-amz-content-sha256;x-amz-date", h["authorization"])
        self.assertEqual(h["x-amz-date"], "20260102T030405Z")


class AuthModel(AppCase):
    def test_users_sessions_tokens(self):
        a = self.app.auth
        self.assertFalse(a.enabled)
        admin = a.create_user("alice", "password1", "admin")
        bob = a.create_user("bob", "password2", "scanner")
        self.assertTrue(a.enabled)
        st, tok, u = a.login("1.1.1.1", "password2", "bob")
        self.assertEqual((st, u["username"]), ("ok", "bob"))
        self.assertEqual(a.resolve_session(tok)[0]["id"], bob["id"])
        # The database never holds the raw session token
        self.assertFalse(a.db._one("SELECT 1 AS x FROM sessions WHERE id=?", (tok,)))
        a.end_session(tok)
        self.assertEqual(a.resolve_session(tok), (None, None))
        # Role change revokes sessions
        st, tok, _ = a.login("1.1.1.1", "password2", "bob")
        a.update_user(bob["id"], admin["id"], role="viewer")
        self.assertEqual(a.resolve_session(tok), (None, None))
        # Tokens cannot exceed the owner's role, and follow role downgrades
        with self.assertRaises(authmod.AuthError):
            a.create_token(bob["id"], "t", "admin")
        t, _ = a.create_token(admin["id"], "ci", "operator")
        self.assertEqual(a.resolve_token(t)[0]["role"], "operator")
        a.create_user("carol", "password3", "admin")
        a.update_user(admin["id"], None, role="scanner")
        self.assertEqual(a.resolve_token(t)[0]["role"], "scanner")

    def test_last_admin_and_self_protection(self):
        a = self.app.auth
        admin = a.create_user("alice", "password1", "admin")
        with self.assertRaises(authmod.AuthError):
            a.update_user(admin["id"], None, role="viewer")
        with self.assertRaises(authmod.AuthError):
            a.delete_user(admin["id"], admin["id"])

    def test_throttle_per_user_and_ip(self):
        a = self.app.auth
        a.create_user("alice", "password1", "admin")
        for _ in range(5):
            self.assertEqual(a.login("9.9.9.9", "nope", "alice")[0], "wrong")
        self.assertEqual(a.login("9.9.9.9", "password1", "alice")[0], "throttled")
        # Another person on the same IP (e.g. behind a proxy) is not locked out by alice's mistakes
        a.create_user("bob", "password2", "viewer")
        self.assertEqual(a.login("9.9.9.9", "password2", "bob")[0], "ok")

    def test_mfa_login(self):
        a = self.app.auth
        u = a.create_user("alice", "password1", "admin")
        s = totp_secret()
        a.mfa_enable(u["id"], s, totp_code(s))
        self.assertEqual(a.login("1.2.3.4", "password1", "alice")[0], "mfa")
        self.assertEqual(a.login("1.2.3.4", "password1", "alice", "123")[0], "wrong")
        self.assertEqual(a.login("1.2.3.5", "password1", "alice", totp_code(s))[0], "ok")

    def test_env_password_stable_across_restarts(self):
        os.environ["UPC_PASSWORD"] = "envpassword"
        self.addCleanup(os.environ.pop, "UPC_PASSWORD", None)
        a1 = Auth(self.app.db, "envpassword")
        st, tok, _ = a1.login("1.1.1.1", "envpassword", "admin")
        a2 = Auth(self.app.db, "envpassword")      # a restart
        self.assertIsNotNone(a2.resolve_session(tok)[0])

    def test_legacy_password_migrates(self):
        h = authmod.hash_password("oldpassword")
        a = Auth(self.app.db, None, h)
        self.assertEqual(a.login("1.1.1.1", "oldpassword", "admin")[0], "ok")

    def test_restore_keeps_accounts(self):
        b = self.app.backups.create("before-users")
        self.app.auth.create_user("alice", "password1", "admin")
        self.app.backups.restore(b["name"])
        self.assertIsNotNone(self.app.auth.get_user_by_name("alice"))
        self.assertTrue(self.app.backups.verify(b["name"])["ok"])

    def test_retention(self):
        self.app.auth.audit({"username": "x"}, "", "old")
        self.app.db._run("UPDATE audit SET ts='2000-01-01T00:00:00Z'")
        self.app.auth.audit({"username": "x"}, "", "new")
        self.app.config.update({"audit_keep_days": 30})
        self.assertEqual(self.app.housekeeping()["audit"], 1)


class Http(ApiCase):
    def login(self, user, pw, client=None):
        c = client or self.c
        st, body, _ = c.call("POST", "/api/login", {"username": user, "password": pw})
        self.assertEqual(st, 200, body)
        return c

    def test_open_until_first_account_then_roles(self):
        self.assertEqual(self.c.call("GET", "/api/config")[0], 200)
        st, body, _ = self.c.call("POST", "/api/password", {"new": "password1"})
        self.assertEqual(st, 200, body)
        self.assertTrue(self.c.call("GET", "/api/state")[1]["auth_required"])
        # admin creates a scanner
        st, body, _ = self.c.call("POST", "/api/users", {"username": "kid", "password": "password2", "role": "scanner"})
        self.assertEqual(st, 201, body)
        kid = self.login("kid", "password2", Client(self.srv.server_address[1]))
        self.assertEqual(kid.call("POST", "/api/scan", {"upc": "883929003556"})[0], 201)
        st, body, _ = kid.call("PUT", "/api/config", {"language": "de-DE"})
        self.assertEqual(st, 403)
        self.assertIn("scanner", body["error"])
        self.assertEqual(kid.call("POST", "/api/rip/cancel", {})[0], 403)
        self.assertEqual(kid.call("GET", "/api/users")[0], 403)
        # Audit trail recorded the scan and the account creation
        st, body, _ = self.c.call("GET", "/api/audit")
        actions = [e["action"] for e in body["entries"]]
        self.assertIn("POST /api/scan", actions)
        self.assertIn("POST /api/users", actions)
        self.assertTrue(any(e["username"] == "kid" for e in body["entries"]))

    def test_logout_revokes_server_side(self):
        self.app.auth.create_user("alice", "password1", "admin")
        self.login("alice", "password1")
        stolen = self.c.cookie
        self.c.call("POST", "/api/logout", {})
        thief = Client(self.srv.server_address[1])
        thief.cookie = stolen
        self.assertEqual(thief.call("GET", "/api/discs")[0], 401)

    def test_tool_path_change_needs_admin_reauth_and_validation(self):
        self.app.auth.create_user("alice", "password1", "admin")
        self.login("alice", "password1")
        st, body, _ = self.c.call("PUT", "/api/config", {"ffmpeg_path": "/bin/sh"})
        self.assertEqual(st, 400)
        # Pretend the sign-in is old: now a password confirmation is required
        self.app.db._run("UPDATE sessions SET auth_at=0")
        st, body, _ = self.c.call("PUT", "/api/config", {"ffmpeg_path": "/usr/bin/ffmpeg"})
        self.assertEqual((st, body.get("reauth")), (403, True))
        st, body, _ = self.c.call("PUT", "/api/config", {"ffmpeg_path": "/usr/bin/ffmpeg"}, headers={"X-Reauth-Password": "password1"})
        self.assertEqual(st, 200, body)
        self.assertEqual(body["ffmpeg_path"], "/usr/bin/ffmpeg")

    def test_locked_paths(self):
        os.environ["UPC_LOCK_PATHS"] = "1"
        self.addCleanup(os.environ.pop, "UPC_LOCK_PATHS", None)
        st, body, _ = self.c.call("PUT", "/api/config", {"makemkvcon_path": "/usr/bin/makemkvcon"})
        self.assertEqual(st, 403)
        self.assertEqual(self.c.call("PUT", "/api/config", {"language": "de-DE"})[0], 200)

    def test_api_token_bearer(self):
        u = self.app.auth.create_user("alice", "password1", "admin")
        tok, _ = self.app.auth.create_token(u["id"], "ci", "scanner")
        anon = Client(self.srv.server_address[1])
        self.assertEqual(anon.call("GET", "/api/discs")[0], 401)
        st, _, _ = anon.call("GET", "/api/discs", headers={"Authorization": "Bearer " + tok})
        self.assertEqual(st, 200)
        self.assertEqual(anon.call("POST", "/api/rip/cancel", {}, headers={"Authorization": "Bearer " + tok})[0], 403)
        self.assertEqual(anon.call("GET", "/api/discs", headers={"Authorization": "Bearer s2s_wrong"})[0], 401)

    def test_bad_numbers_are_400_not_500(self):
        for p in ("/api/discs?page=x", "/api/discs?per=abc", "/api/scans?limit=zz", "/api/audit?limit=q"):
            self.assertEqual(self.c.call("GET", p)[0], 400, p)
        self.assertEqual(self.c.call("POST", "/api/discs/bulk", {"action": "delete", "ids": ["a"]})[0], 400)

    def test_ready_metrics_request_id(self):
        st, body, r = self.c.call("GET", "/api/ready")
        self.assertEqual((st, body["ready"]), (200, True))
        self.assertTrue(r.headers["X-Request-ID"])
        st, body, r = self.c.call("GET", "/metrics")
        self.assertEqual(st, 200)
        text = body.decode() if isinstance(body, bytes) else str(body)
        self.assertIn("shelf2server_http_requests_total", text)
        self.assertIn('shelf2server_discs{state="total"}', text)
        st, _, r = self.c.call("GET", "/api/health", headers={"X-Request-ID": "abc-123"})
        self.assertEqual(r.headers["X-Request-ID"], "abc-123")

    def test_jobs_history_endpoint(self):
        self.app.db.add_job("rip", "done", None, "Beetlejuice", "alice", time.time(), time.time(), "ok")
        st, body, _ = self.c.call("GET", "/api/jobs?kind=rip")
        self.assertEqual(body["jobs"][0]["title"], "Beetlejuice")


class NetworkHost(AppCase):
    def setUp(self):
        super().setUp()
        self.srv = make_server(self.app, "0.0.0.0", 0)  # noqa: S104 - testing the network-bound host checks
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.c = Client(self.srv.server_address[1])

    def test_dns_rebinding_blocked_without_accounts(self):
        st, _, _ = self.c.call("GET", "/api/state", headers={"Host": "evil.example.com"})
        self.assertEqual(st, 403)
        self.assertEqual(self.c.call("GET", "/api/state", headers={"Host": "192.168.1.20:8000"})[0], 200)

    def test_setup_token_required_on_network(self):
        self.app.setup_token = "abcd1234"
        h = {"Host": "192.168.1.20"}
        st, body, _ = self.c.call("POST", "/api/password", {"new": "password1"}, headers=h)
        self.assertEqual((st, body.get("setup_token_required")), (403, True))
        st, body, _ = self.c.call("POST", "/api/password", {"new": "password1", "setup_token": "abcd1234"}, headers=h)
        self.assertEqual(st, 200, body)


class Oidc(ApiCase):
    def test_full_code_flow(self):
        issuer = "https://idp.example.com"
        self.app.config.update({"oidc_issuer": issuer, "oidc_client_id": "s2s", "oidc_client_secret": "sek",
                                "oidc_role_map": "media-admins=admin, family=scanner", "oidc_default_role": ""})
        state = {}

        def b64(d):
            return base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")

        orig = self.app.fetch

        def fetch(url, headers=None, method="GET", data=None, timeout=20):
            if url == issuer + "/.well-known/openid-configuration":
                return 200, {}, json.dumps({"issuer": issuer, "authorization_endpoint": issuer + "/auth",
                                            "token_endpoint": issuer + "/token"}).encode()
            if url == issuer + "/token":
                form = dict(urllib.parse.parse_qsl(data.decode()))
                assert form["code"] == "thecode" and form["code_verifier"] and form["client_secret"] == "sek"
                claims = {"iss": issuer, "aud": "s2s", "exp": time.time() + 300, "sub": "u-1", "nonce": state["nonce"],
                          "preferred_username": "dana", "name": "Dana", "groups": state.get("groups", ["family"])}
                return 200, {}, json.dumps({"id_token": "x.%s.sig" % b64(claims)}).encode()
            return orig(url, headers, method, data, timeout)
        self.app.fetch = fetch
        url, st_token = self.app.oidc.begin("http://127.0.0.1")
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        self.assertEqual((q["code_challenge_method"], q["client_id"]), ("S256", "s2s"))
        state["nonce"] = q["nonce"]
        self.c.cookie = "oidc_state=" + q["state"]
        st, body, r = self.c.call("GET", "/api/oidc/callback?state=%s&code=thecode" % q["state"])
        self.assertEqual(st, 200, body)
        self.c.cookie = [c.split(";")[0] for c in r.headers.get_all("Set-Cookie") if c.startswith("session=")][0]
        self.assertEqual(self.c.call("GET", "/api/me")[1]["role"], "scanner")
        self.assertEqual(self.app.auth.get_user_by_name("dana")["source"], "oidc")
        # Someone in no mapped group is refused when there is no default role
        url, _ = self.app.oidc.begin("http://127.0.0.1")
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        state.update(nonce=q["nonce"], groups=["strangers"])
        c2 = Client(self.srv.server_address[1])
        c2.cookie = "oidc_state=" + q["state"]
        self.assertEqual(c2.call("GET", "/api/oidc/callback?state=%s&code=thecode" % q["state"])[0], 401)

    def test_state_mismatch_rejected(self):
        self.app.config.update({"oidc_issuer": "https://idp.example.com", "oidc_client_id": "s2s"})
        self.c.cookie = "oidc_state=aaa"
        self.assertEqual(self.c.call("GET", "/api/oidc/callback?state=bbb&code=x")[0], 401)


if __name__ == "__main__":
    unittest.main()
