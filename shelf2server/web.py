"""HTTP layer: JSON API + static web app, on the standard library only."""
import csv
import io
import ipaddress
import json
import logging
import mimetypes
import os
import re
import secrets
import socket
import socketserver
import threading
import time
import uuid
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from . import encoders
from . import filedialog
from . import __version__
from .auth import LOCAL_USER, REAUTH_WINDOW, ROLES, AuthError, role_at_least, totp_secret, totp_uri
from .backup import BackupError
from .branding import DONATIONS
from .compare import compare, videos
from .config import DIR_KEYS, SECRETS, SENSITIVE, TOOL_KEYS, PathError, check_dir, check_tool_path
from .db import DISC_FIELDS, DuplicateError
from .jellyfin import ExportError
from .matcher import brief, search_candidates
from .notify import EVENTS
from .offsite import OffsiteError
from .oidc import OidcError
from .portability import export_csv, import_csv
from .prices import FRESH_DAYS, default_query
from .rip import RipError
from .restoration import RestorationError, VIDEO_TYPES
from . import setup
from .audio import AudioError
from .tidy import TidyError
from .ai import AIError
from .subs import SubsError
from .sources import SourceError

log = logging.getLogger("shelf2server.web")
access_log = logging.getLogger("shelf2server.access")
STATIC = Path(__file__).parent / "static"
MAX_BODY = 10 * 1024 * 1024
ROUTES = []
LOOPBACK_NAMES = {"localhost", "127.0.0.1", "[::1]", "::1"}
SSE_SLOTS = threading.BoundedSemaphore(int(os.environ.get("UPC_MAX_EVENT_STREAMS", "16")))
_mfa_pending = {}


class HttpError(Exception):
    def __init__(self, status, message, **extra):
        super().__init__(message)
        self.status, self.message, self.extra = status, message, extra


def route(method, pattern, public=False, role=None, audit=True):
    """Register a handler. Path parameters whose name ends in 'id' only match digits.
    role: the least role that may call it (default: viewer for GET, operator for anything that changes things)."""
    def conv(m):
        name = m.group(1)
        return r"(?P<%s>\d+)" % name if name.endswith("id") else r"(?P<%s>[^/]+)" % name
    rx = re.compile("^" + re.sub(r"<(\w+)>", conv, pattern) + "$")
    need = role or ("viewer" if method == "GET" else "operator")

    def deco(fn):
        ROUTES.append((method, rx, fn, public, need, audit and method != "GET", pattern))
        return fn
    return deco


def _int(value, label="number"):
    try:
        return int(value)
    except (TypeError, ValueError):
        raise HttpError(400, "Invalid %s" % label)


def _intlist(values, label="ids"):
    if not isinstance(values, list):
        raise HttpError(400, "Invalid %s" % label)
    return [_int(v, label) for v in values]


# ---------------------------------------------------------------- public routes
@route("GET", "/api/health", public=True)
def health(h):
    h.send_json({"ok": True, "version": __version__})


@route("GET", "/api/ready", public=True)
def ready(h):
    problems = h.app.ready()
    h.send_json({"ready": not problems, "problems": problems}, 200 if not problems else 503)


@route("GET", "/api/state", public=True)
def state(h):
    app = h.app
    ok = h.user is not None
    out = {"version": __version__, "auth_required": app.auth.enabled, "authenticated": ok, "donate": DONATIONS,
           "oidc": app.oidc.public(), "setup_token_required": bool(app.setup_token) and not app.auth.enabled}
    if ok:
        out.update(config=_public_config(app), stats=app.db.stats(), scans=app.db.scan_counts(),
                   rip=dict(app.rip.tools_public(), **app.subs.tools_public(), **app.audio.tools_public()),
                   prices=app.prices.status()["sources"], user=h.public_me(), roles=list(ROLES))
    h.send_json(out)


@route("POST", "/api/login", public=True, audit=False)
def login(h):
    body = h.json()
    username = str(body.get("username") or "admin")[:64]
    status, token, user = h.app.auth.login(h.client_ip(), str(body.get("password", ""))[:1024], username,
                                           str(body.get("code", ""))[:12], h.headers.get("User-Agent", ""))
    if status == "throttled":
        h.app.auth.audit({"username": username}, h.client_ip(), "login.throttled", username, 429)
        raise HttpError(429, "Too many attempts. Wait a few minutes and try again.")
    if status == "mfa":
        raise HttpError(401, "Enter the 6-digit code from your authenticator app", mfa_required=True)
    if status != "ok":
        h.app.metrics.inc("shelf2server_login_failures_total")
        h.app.auth.audit({"username": username}, h.client_ip(), "login.failed", username, 401)
        time.sleep(0.5)
        raise HttpError(401, "Wrong username or password" if body.get("username") else "Wrong password")
    h.app.auth.audit(user, h.client_ip(), "login", username, 200)
    h.send_json({"ok": True, "user": h.app.auth.public_user(user)}, cookie=h.session_cookie(token))


@route("POST", "/api/logout", public=True, audit=False)
def logout(h):
    if h.session_token:
        h.app.auth.end_session(h.session_token)
        h.app.auth.audit(h.user, h.client_ip(), "logout", "", 200)
    h.send_json({"ok": True}, cookie=h.session_cookie("", expire=True))


# ---------------------------------------------------------------- single sign-on (OpenID Connect)
@route("GET", "/api/oidc/login", public=True)
def oidc_login(h):
    if not h.app.oidc.enabled:
        raise HttpError(404, "Single sign-on is not set up")
    try:
        url, st = h.app.oidc.begin(h.base_url())
    except OidcError as exc:
        raise HttpError(502, str(exc))
    h.redirect(url, cookies=["oidc_state=%s; HttpOnly; SameSite=Lax; Path=/api/oidc; Max-Age=600%s" % (st, h.secure_attr())])


@route("GET", "/api/oidc/callback", public=True)
def oidc_callback(h):
    clear = "oidc_state=; HttpOnly; SameSite=Lax; Path=/api/oidc; Max-Age=0%s" % h.secure_attr()
    if h.query.get("error"):
        return h.send_html_redirect("/", [clear], status=401, message="Single sign-on was cancelled or refused.")
    try:
        claims = h.app.oidc.finish(h.query.get("state", ""), h.query.get("code", ""), h.cookie("oidc_state"))
        user = h.app.oidc.user_for(claims)
    except (OidcError, AuthError) as exc:
        h.app.auth.audit({"username": "sso"}, h.client_ip(), "login.sso_failed", "", 401, str(exc))
        return h.send_html_redirect("/", [clear], status=401, message=str(exc))
    token = h.app.auth.start_session(user["id"], h.client_ip(), h.headers.get("User-Agent", ""))
    h.app.auth.audit(user, h.client_ip(), "login.sso", user["username"], 200)
    # A same-site page that refreshes to the app, so the SameSite=Strict session cookie is sent on the next request.
    h.send_html_redirect("/", [clear, h.session_cookie(token)])


# ---------------------------------------------------------------- my account
@route("GET", "/api/me")
def me(h):
    h.send_json(h.public_me())


@route("GET", "/api/me/sessions")
def me_sessions(h):
    h.need_account()
    h.send_json({"sessions": h.app.auth.list_sessions(h.user["id"], h.session_token)})


@route("POST", "/api/me/sessions/revoke", role="viewer")
def me_sessions_revoke(h):
    b = h.json()
    h.need_account()
    if b.get("all"):
        n = h.app.auth.revoke_sessions(h.user["id"], keep_token=h.session_token)
    else:
        n = h.app.auth.revoke_session_prefix(h.user["id"], str(b.get("id", "")))
    h.send_json({"revoked": n})


@route("POST", "/api/me/mfa/setup", role="viewer")
def me_mfa_setup(h):
    h.json()
    h.need_account(local=True)
    h.no_token()
    h.require_recent_auth()
    secret = totp_secret()
    _mfa_pending[h.user["id"]] = (secret, time.time())
    h.send_json({"secret": secret, "uri": totp_uri(secret, h.user["username"])})


@route("POST", "/api/me/mfa/enable", role="viewer")
def me_mfa_enable(h):
    b = h.json()
    h.need_account(local=True)
    h.no_token()
    h.require_recent_auth()
    secret, at = _mfa_pending.get(h.user["id"], (None, 0))
    if not secret or time.time() - at > 900:
        raise HttpError(400, "Start the setup again")
    try:
        h.app.auth.mfa_enable(h.user["id"], secret, b.get("code"))
    except AuthError as exc:
        raise HttpError(exc.status, str(exc))
    _mfa_pending.pop(h.user["id"], None)
    h.send_json({"ok": True})


@route("POST", "/api/me/mfa/disable", role="viewer")
def me_mfa_disable(h):
    b = h.json()
    h.need_account(local=True)
    h.no_token()
    if h.user.get("password_hash"):
        h.verify_password_limited(str(b.get("password", "")))
    try:
        h.app.auth.mfa_disable(h.user["id"], str(b.get("password", "")))
    except AuthError as exc:
        raise HttpError(exc.status, str(exc))
    h.send_json({"ok": True})


@route("GET", "/api/me/export")
def me_export(h):
    """Everything stored about the signed-in person: profile, sessions, tokens and their audit entries."""
    h.need_account()
    rows, _ = h.app.auth.audit_list(1000, 0, username=h.user["username"])
    data = {"user": h.public_me(), "sessions": h.app.auth.list_sessions(h.user["id"]),
            "tokens": h.app.auth.list_tokens(h.user["id"]), "audit": rows}
    h.send_bytes(json.dumps(data, indent=1).encode(), "application/json",
                 {"Content-Disposition": 'attachment; filename="shelf2server-my-data.json"', "Cache-Control": "no-store"})


# ---------------------------------------------------------------- API tokens
@route("GET", "/api/tokens")
def tokens(h):
    h.need_account()
    everyone = h.query.get("all") == "1" and role_at_least(h.user["role"], "admin")
    h.send_json({"tokens": h.app.auth.list_tokens(None if everyone else h.user["id"])})


@route("POST", "/api/tokens", role="viewer")
def token_create(h):
    b = h.json()
    h.need_account()
    if h.via_token:
        raise HttpError(403, "API tokens cannot create more tokens")
    h.require_recent_auth()
    try:
        token, tid = h.app.auth.create_token(h.user["id"], str(b.get("name") or "token"), b.get("role") or None, b.get("days") or None)
    except AuthError as exc:
        raise HttpError(exc.status, str(exc))
    h.audit_detail = "token %d" % tid
    h.send_json({"id": tid, "token": token, "note": "Copy this now: it is shown only once."}, 201)


@route("DELETE", "/api/tokens/<token_id>", role="viewer")
def token_delete(h, token_id):
    h.need_account()
    owner = None if role_at_least(h.user["role"], "admin") else h.user["id"]
    if not h.app.auth.revoke_token(int(token_id), owner):
        raise HttpError(404, "No such token")
    h.send_json({"ok": True})


# ---------------------------------------------------------------- users (admin)
def _first_account_allowed(h, body):
    """With no accounts yet, the first one may be made by anyone who can reach the app: on this computer, or with the
    setup code printed in the server's console when it listens on the network."""
    if h.app.setup_token and not secrets.compare_digest(str(body.get("setup_token", "")), h.app.setup_token):
        raise HttpError(403, "Enter the setup code shown in the server's console or log", setup_token_required=True)


@route("GET", "/api/users", role="admin")
def users(h):
    h.send_json({"users": h.app.auth.list_users(), "roles": list(ROLES)})


@route("POST", "/api/users", role="admin")
def user_create(h):
    b = h.json()
    if not h.app.auth.enabled:
        _first_account_allowed(h, b)
        b = dict(b, role="admin")   # the first account must be able to manage the others
    h.require_recent_auth()
    try:
        u = h.app.auth.create_user(str(b.get("username", "")), str(b.get("password", "")), str(b.get("role") or "viewer"),
                                   str(b.get("display_name") or ""))
    except AuthError as exc:
        raise HttpError(exc.status, str(exc))
    h.audit_target, h.audit_detail = u["username"], "role=%s" % u["role"]
    h.send_json(h.app.auth.public_user(u), 201)


@route("PUT", "/api/users/<user_id>", role="admin")
def user_update(h, user_id):
    b = h.json()
    h.require_recent_auth()
    try:
        u = h.app.auth.update_user(int(user_id), h.user["id"], role=b.get("role"), disabled=b.get("disabled"),
                                   display_name=b.get("display_name"), password=b.get("password") or None,
                                   reset_mfa=bool(b.get("reset_mfa")))
    except AuthError as exc:
        raise HttpError(exc.status, str(exc))
    h.audit_target = u["username"]
    h.audit_detail = "changed " + ", ".join(k for k in ("role", "disabled", "display_name", "password", "reset_mfa") if b.get(k) not in (None, ""))
    h.send_json(h.app.auth.public_user(u))


@route("DELETE", "/api/users/<user_id>", role="admin")
def user_delete(h, user_id):
    h.require_recent_auth()
    try:
        u = h.app.auth.delete_user(int(user_id), h.user["id"])
    except AuthError as exc:
        raise HttpError(exc.status, str(exc))
    h.audit_target = u["username"]
    h.send_json({"ok": True})


@route("POST", "/api/users/<user_id>/revoke-sessions", role="admin")
def user_revoke(h, user_id):
    h.json()
    h.send_json({"revoked": h.app.auth.revoke_sessions(int(user_id))})


# ---------------------------------------------------------------- audit log and job history
@route("GET", "/api/audit", role="admin")
def audit(h):
    q = h.query
    rows, total = h.app.auth.audit_list(_int(q.get("limit", 100), "limit"), _int(q.get("offset", 0), "offset"),
                                        q.get("q", "")[:100], q.get("user", "")[:64])
    h.send_json({"entries": rows, "total": total})


def _csv_safe(v):
    s = "" if v is None else str(v)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s


@route("GET", "/api/audit.csv", role="admin")
def audit_csv(h):
    rows, _ = h.app.auth.audit_list(1000, 0, h.query.get("q", "")[:100], h.query.get("user", "")[:64])
    buf = io.StringIO()
    w = csv.writer(buf)
    cols = ("id", "ts", "username", "ip", "action", "target", "status", "detail")
    w.writerow(cols)
    for r in rows:
        w.writerow([_csv_safe(r[k]) for k in cols])
    h.send_bytes(buf.getvalue().encode("utf-8"), "text/csv; charset=utf-8",
                 {"Content-Disposition": 'attachment; filename="shelf2server-audit-%s.csv"' % time.strftime("%Y%m%d")})


@route("GET", "/api/jobs")
def jobs(h):
    rows = h.app.db.list_jobs(h.query.get("kind") or None, _int(h.query.get("limit", 50), "limit"))
    for r in rows:
        try:
            r["detail"] = json.loads(r["detail"] or "{}")
        except ValueError:
            r["detail"] = {}
    h.send_json({"jobs": rows})


# ---------------------------------------------------------------- monitoring
@route("GET", "/api/restoration")
def restoration_status(h):
    h.app.restoration.devices()      # refreshes the cached list at most once a minute
    h.send_json(h.app.restoration.status())


@route("GET", "/api/restoration/devices", role="operator")
def restoration_devices(h):
    h.send_json(h.app.restoration.devices(refresh=True))


def _at_this_computer(h):
    """True only for a browser on the server's own screen: a file window anywhere else would help nobody."""
    host = (h.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]").lower()
    return (h.client_address[0] in ("127.0.0.1", "::1", "::ffff:127.0.0.1") and host in ("localhost", "127.0.0.1", "::1")
            and not h.headers.get("X-Forwarded-For"))


@route("POST", "/api/restoration/pick")
def restoration_pick(h):
    body = h.json()
    folder = bool(body.get("folder"))
    if not _at_this_computer(h):
        return h.send_json({"available": False, "reason": ""})
    start = h.app.config.get("movies_dir") or ""
    if not os.path.isdir(start):
        start = os.path.expanduser("~")
    try:
        path = filedialog.choose(folder, start, VIDEO_TYPES)
    except filedialog.DialogUnavailable as exc:
        return h.send_json({"available": False, "reason": str(exc)})
    if path:
        path = os.path.realpath(path)
        h.app.restoration.picked.add(path)
        h.audit_target = path
    h.send_json({"available": True, "path": path})


@route("GET", "/api/restoration/library", role="operator")
def restoration_library(h):
    try:
        h.send_json(h.app.restoration.library())
    except RestorationError as exc:
        raise HttpError(400, str(exc))


@route("GET", "/api/restoration/browse", role="operator")
def restoration_browse(h):
    try:
        h.send_json(h.app.restoration.browse(h.query.get("dir", "")))
    except RestorationError as exc:
        raise HttpError(400, str(exc))


@route("POST", "/api/restoration/start")
def restoration_start(h):
    body = h.json()
    try:
        job = h.app.restoration.add(str(body.get("source") or ""),
                                      str(body.get("profile") or "auto"),
                                      str(body.get("deinterlace") or "auto"),
                                      body.get("output") or None)
    except RestorationError as exc:
        raise HttpError(400, str(exc))
    h.audit_target = str(body.get("source") or "")
    h.audit_detail = "profile=%s%s" % (body.get("profile") or "auto", "" if job else " queued")
    h.send_json({"job": job, "queued": not job}, 202)


@route("POST", "/api/restoration/folder")
def restoration_folder(h):
    body = h.json()
    try:
        result = h.app.restoration.add_folder(str(body.get("folder") or ""), str(body.get("profile") or "auto"),
                                              str(body.get("deinterlace") or "auto"))
    except RestorationError as exc:
        raise HttpError(400, str(exc))
    h.audit_target = str(body.get("folder") or "")
    h.audit_detail = "queued=%d" % result["added"]
    h.send_json(result, 202)


@route("POST", "/api/restoration/queue/remove")
def restoration_queue_remove(h):
    entry = h.json().get("id")
    h.app.restoration.remove(None if entry is None else str(entry))
    h.send_json(h.app.restoration.status())


@route("POST", "/api/restoration/cancel")
def restoration_cancel(h):
    h.json()
    h.app.restoration.cancel()
    h.send_json({"ok": True})


@route("GET", "/api/hardware")
def hardware(h):
    """Authenticated, best-effort host telemetry; unavailable sensors remain null/empty."""
    h.send_json(h.app.hardware.snapshot())


@route("GET", "/metrics", public=True)
def metrics(h):
    if os.environ.get("UPC_METRICS_PUBLIC") != "1":
        if h.user is None:
            raise HttpError(401, "Sign in required")
        if not role_at_least(h.user["role"], "admin"):
            raise HttpError(403, "Only admins can read metrics")
    h.send_bytes(h.app.metrics.render(h.app).encode("utf-8"), "text/plain; version=0.0.4; charset=utf-8", {"Cache-Control": "no-store"})


@route("GET", "/api/events")
def events(h):
    """Server-sent events: a 'state' event whenever job progress, queues or counts change, and a ping every 15 s."""
    if not SSE_SLOTS.acquire(blocking=False):
        raise HttpError(503, "Too many live connections")
    try:
        h.close_connection = True
        h.status_sent = 200
        h.send_response(200)
        h.send_header("Content-Type", "text/event-stream")
        h.send_header("Cache-Control", "no-store")
        h.send_header("X-Accel-Buffering", "no")
        h._headers()
        h.end_headers()
        if h.command == "HEAD":
            return
        h.wfile.write(b"retry: 3000\n\n")
        h.wfile.flush()
        last, last_send, end = None, time.time(), time.time() + float(os.environ.get("UPC_EVENT_STREAM_SECONDS", "1800"))
        while time.time() < end and not h.app.stopping.is_set():
            snap = json.dumps(h.app.live_state(), sort_keys=True)
            if snap != last:
                h.wfile.write(("event: state\ndata: %s\n\n" % snap).encode("utf-8"))
                h.wfile.flush()
                last, last_send = snap, time.time()
            elif time.time() - last_send > 15:
                h.wfile.write(b": ping\n\n")
                h.wfile.flush()
                last_send = time.time()
            h.app.stopping.wait(1.0)
    except (BrokenPipeError, ConnectionResetError, socket.timeout, OSError):
        pass
    finally:
        SSE_SLOTS.release()


# ---------------------------------------------------------------- settings
def paths_locked():
    return os.environ.get("UPC_LOCK_PATHS") == "1"


def _public_config(app):
    out = app.config.public()
    out["password_set"] = app.auth.enabled
    out["paths_locked"] = paths_locked()
    out["offsite"] = app.offsite.status()
    return out


@route("GET", "/api/config")
def get_config(h):
    h.send_json(_public_config(h.app))


@route("PUT", "/api/config", role="admin")
def put_config(h):
    body = h.json()
    app = h.app
    changes = {k: v for k, v in body.items() if k not in ("clear", "password_hash", "setup_token")}
    # Secret fields are only replaced when a new value is typed; blank means "keep".
    for secret in SECRETS:
        if not str(changes.get(secret, "")).strip():
            changes.pop(secret, None)
    for key in body.get("clear") or []:
        if key in SECRETS:
            changes[key] = ""
    if changes.get("ui_mode") not in (None, "simple", "advanced"):
        changes.pop("ui_mode")
    if changes.get("restoration_gpu") is not None:
        gpu = str(changes["restoration_gpu"])
        if gpu != "auto" and not gpu.isdigit():
            raise HttpError(400, "Choose Auto-detect or a listed GPU")
    if changes.get("video_encoder") not in (None,) + encoders.SETTINGS:
        raise HttpError(400, "Unknown video encoder")
    if changes.get("restoration_encoder") not in (None, "auto", "cpu", "gpu"):
        raise HttpError(400, "Choose Auto, CPU or GPU encoding")
    if changes.get("oidc_default_role") not in (None, "") + ROLES:
        raise HttpError(400, "Unknown role for SSO users")
    # Programs the server runs, folders it writes into, sign-in and backup targets: validated, admin only,
    # recent sign-in, and (programs and folders) lockable with UPC_LOCK_PATHS=1.
    touched = sorted(k for k in changes if k in SENSITIVE and str("" if changes[k] is None else changes[k]).strip() != str(app.config.get(k) or ""))
    if touched:
        if paths_locked() and any(k in TOOL_KEYS or k in DIR_KEYS for k in touched):
            raise HttpError(403, "Program paths and folders are locked on this server (UPC_LOCK_PATHS). Set them with environment variables.")
        try:
            for k in touched:
                if k in TOOL_KEYS:
                    changes[k] = check_tool_path(k, changes[k])
                elif k in DIR_KEYS:
                    changes[k] = check_dir(k, changes[k], app.data_dir)
        except PathError as exc:
            raise HttpError(400, str(exc))
        h.require_recent_auth()
    shown = sorted(k for k in changes if k not in SECRETS)
    hidden = sorted(k for k in changes if k in SECRETS)
    h.audit_detail = ("changed " + ", ".join(shown))[:800] + (("; secrets: " + ", ".join(hidden)) if hidden else "")
    app.config.update(changes)
    h.send_json(_public_config(app))


@route("POST", "/api/config/test", role="admin")
def test_config(h):
    target, app = h.json().get("target"), h.app
    try:
        if target == "tmdb":
            app.tmdb().search("Beetlejuice", "movie")
            msg = "Connected to TMDB."
        elif target == "jellyfin":
            st = app.jellyfin().status()
            if st["state"] != "ok":
                raise SourceError(st["message"])
            msg = st["message"] + "."
        elif target in ("compsniper", "ebay"):
            app.prices.test(target)
            msg = "CompSniper accepted the key." if target == "compsniper" else "eBay accepted the keys."
        elif target == "folders":
            bits = []
            for key, label in (("movies_dir", "Movies"), ("tv_dir", "TV")):
                p = app.config.get(key)
                if not p:
                    continue
                if not os.path.isdir(p):
                    raise ExportError("%s folder does not exist: %s" % (label, p))
                if not os.access(p, os.W_OK):
                    raise ExportError("%s folder is not writable: %s" % (label, p))
                bits.append(label)
            if not bits:
                raise ExportError("No folders are set yet")
            msg = "%s folder%s OK." % (" and ".join(bits), "s" if len(bits) > 1 else "")
        elif target == "offsite":
            app.offsite.test()
            msg = "Uploaded a test file to the backup store."
        elif target == "ai":
            msg = app.ai.test()
        elif target == "notify":
            app.notifier.test()
            msg = "Sent a test notification."
        elif target == "oidc":
            doc = app.oidc.discovery()
            msg = "Found the SSO provider %s." % doc["issuer"]
        else:
            raise HttpError(400, "Unknown test")
        h.send_json({"ok": True, "message": msg})
    except (SourceError, ExportError, OffsiteError, OidcError, AIError, ValueError) as exc:
        h.send_json({"ok": False, "message": str(exc)})


@route("GET", "/api/notify/events")
def notify_events(h):
    h.send_json({"events": [{"key": k, "label": v} for k, v in EVENTS.items()]})


# ---------------------------------------------------------------- ripping (MakeMKV + HandBrake)
def _rip(fn, *args, **kw):
    try:
        return fn(*args, **kw)
    except RipError as exc:
        raise HttpError(400, str(exc))


@route("GET", "/api/rip")
def rip_status(h):
    h.send_json(h.app.rip.status())


@route("GET", "/api/rip/drives", role="operator")
def rip_drives(h):
    h.send_json({"drives": _rip(h.app.rip.drives)})


@route("POST", "/api/rip/titles", audit=False)
def rip_titles(h):
    h.send_json(_rip(h.app.rip.titles, h.json().get("drive", h.app.config.get("rip_drive"))))


@route("GET", "/api/rip/presets", role="operator")
def rip_presets(h):
    names = h.app.rip.presets()
    h.send_json({"presets": names, "popular": h.app.rip.popular_presets(names)})


@route("GET", "/api/rip/encoders", role="operator")
def rip_encoders(h):
    h.send_json({"found": [{"id": k, "name": encoders.NAMES[k]} for k in encoders.families(h.app.rip.hardware_encoders())]})


@route("POST", "/api/rip/start")
def rip_start(h):
    b = h.json()
    if "disc_id" not in b:
        raise HttpError(400, "Choose a disc from your library first")
    h.audit_target = "disc %s" % b["disc_id"]
    h.send_json(_rip(h.app.rip.start, _int(b["disc_id"], "disc"), b.get("drive"), b.get("title"), b.get("remux"), b.get("preset"),
                     bool(b.get("keep_original")), b.get("custom_args")))


@route("POST", "/api/process")
def process_disc(h):
    b = h.json()
    try:
        did = int(b.get("disc_id"))
    except (TypeError, ValueError):
        raise HttpError(400, "Choose a movie first")
    h.audit_target = "disc %d" % did
    h.send_json(_rip(h.app.rip.process, did))


@route("GET", "/api/setup", role="operator")
def setup_checks(h):
    h.send_json(setup.checks(h.app))


@route("POST", "/api/rip/convert")
def rip_convert(h):
    b = h.json()
    if "disc_id" not in b:
        raise HttpError(400, "Choose a movie first")
    h.audit_target = "disc %s" % b["disc_id"]
    h.send_json(_rip(h.app.rip.convert, _int(b["disc_id"], "disc"), b.get("preset"), bool(b.get("keep_original")), b.get("custom_args"), bool(b.get("remux"))))


@route("GET", "/api/autorip")
def autorip_status(h):
    h.send_json(h.app.autorip.status())


@route("POST", "/api/autorip/queue", role="scanner")
def autorip_queue(h):
    b = h.json()
    if b.get("remove") is not None:
        return h.send_json(h.app.autorip.dequeue(_int(b["remove"], "disc")))
    ids = _intlist(b.get("add") or [])
    for i in ids:
        if not h.app.db.get_disc(i):
            raise HttpError(404, "Movie %d not found" % i)
    h.send_json(h.app.autorip.enqueue(ids))


@route("POST", "/api/jellyfin/refresh")
def jf_refresh(h):
    h.json()
    try:
        h.app.jellyfin().refresh_library()
    except SourceError as exc:
        raise HttpError(502, str(exc))
    h.send_json({"ok": True, "message": "Jellyfin is scanning its library."})


@route("POST", "/api/rip/cancel")
def rip_cancel(h):
    job = h.json().get("job_id")
    h.send_json({"cancelled": h.app.rip.cancel(None if job is None else _int(job, "job"))})


@route("POST", "/api/rip/queue")
def rip_queue(h):
    b = h.json()
    if b.get("clear"):
        return h.send_json(h.app.rip.dequeue())
    if b.get("remove") is not None:
        return h.send_json(h.app.rip.dequeue(_int(b["remove"], "disc")))
    ids = None if b.get("add") in (None, "all") else _intlist(b["add"])
    h.send_json(_rip(h.app.rip.enqueue, ids, b.get("preset"), bool(b.get("keep_original")), b.get("custom_args"), bool(b.get("remux"))))


# ---------------------------------------------------------------- TV discs
@route("GET", "/api/tv/<id>", role="operator")
def tv_status(h, id):
    season = h.query.get("season")
    h.send_json(_rip(h.app.tv.status, _int(id, "disc"), _int(season, "season") if season not in (None, "") else None))


@route("POST", "/api/tv/<id>/rip")
def tv_rip(h, id):
    b = h.json()
    h.audit_target = "disc %s" % id
    h.send_json(_rip(h.app.tv.start_rip, _int(id, "disc"), b.get("season"), b.get("drive")))


@route("POST", "/api/tv/<id>/file")
def tv_file(h, id):
    b = h.json()
    h.audit_target = "disc %s" % id
    h.send_json(_rip(h.app.tv.start_file, _int(id, "disc"), b.get("items"), b.get("remux")))


@route("POST", "/api/tv/<id>/discard")
def tv_discard(h, id):
    h.json()
    h.audit_target = "disc %s" % id
    _rip(h.app.tv.discard, _int(id, "disc"))
    h.send_json({"ok": True})


# ---------------------------------------------------------------- health alerts and AI helpers
@route("GET", "/api/alerts", role="operator")
def alerts(h):
    st = h.app.health.status()
    h.send_json(h.app.health.check(notify=False) if st["checked_at"] is None or h.query.get("now") else st)


def _ai(fn, *args):
    try:
        return fn(*args)
    except AIError as exc:
        raise HttpError(400, str(exc))
    except SourceError as exc:
        raise HttpError(502, str(exc))


@route("POST", "/api/ai/box", role="scanner", audit=False)
def ai_box(h):
    title, year = _ai(h.app.ai.read_box, h.json().get("image"))
    if not title:
        raise HttpError(400, "Could not read a title in that photo. Try a sharper, straight-on shot.")
    h.send_json({"title": title, "year": year})


@route("POST", "/api/ai/explain", role="operator", audit=False)
def ai_explain(h):
    b = h.json()
    if b.get("kind") == "restoration":
        job = h.app.restoration.status().get("job")
        text = job.get("error") if job else ""
        what = "AI upscaling"
    else:
        want = _int(b.get("job_id"), "job")
        job = next((dict(j) for j in list(h.app.rip.history) if j["id"] == want), None)
        text = "%s\n%s" % (job.get("log_tail", ""), job.get("error", "")) if job and job.get("error") else ""
        what = "%s, %s" % (job["mode"], job["stage"]) if job else ""
    if not text:
        raise HttpError(404, "There is no failed job to explain")
    h.send_json({"explanation": _ai(h.app.ai.explain, what, text)})


@route("POST", "/api/compare", role="operator", audit=False)
def compare_folders(h):
    root = h.app.config.get("movies_dir")
    if not root or not os.path.isdir(root):
        raise HttpError(400, "Set your Movies folder in Settings first")
    entries = videos([root])
    h.send_json(dict(compare(h.app.db.all_discs(), entries), folders=[root], videos=len(entries)))


@route("GET", "/api/assistant", role="operator")
def assistant_status(h):
    h.send_json(h.app.assistant.status())


@route("POST", "/api/assistant/run", role="operator")
def assistant_run(h):
    if not h.app.assistant.enabled():
        raise HttpError(400, "Turn on AI helpers and automatic tasks in Settings first")
    h.app.assistant.start()
    h.send_json(h.app.assistant.status())


# ---------------------------------------------------------------- subtitles (mkvmerge / mkvextract)
@route("GET", "/api/subs")
def subs_status(h):
    h.send_json(h.app.subs.status())


def _one_disc_ids(h, b):
    if b.get("disc_id") in (None, ""):
        return None
    try:
        ids = [int(b["disc_id"])]
    except (TypeError, ValueError):
        raise HttpError(400, "Choose a movie first")
    if not h.app.db.get_disc(ids[0]):
        raise HttpError(404, "Movie not found")
    h.audit_target = "disc %d" % ids[0]
    return ids


@route("POST", "/api/subs/start")
def subs_start(h):
    ids = _one_disc_ids(h, h.json())
    try:
        h.send_json(h.app.subs.start(ids))
    except SubsError as exc:
        raise HttpError(400, str(exc))


@route("POST", "/api/subs/cancel")
def subs_cancel(h):
    h.send_json({"cancelled": h.app.subs.cancel()})


# ---------------------------------------------------------------- audio normalization (FFmpeg)
@route("GET", "/api/audio")
def audio_status(h):
    h.send_json(h.app.audio.status())


@route("POST", "/api/audio/start")
def audio_start(h):
    ids = _one_disc_ids(h, h.json())
    try:
        h.send_json(h.app.audio.start(ids))
    except AudioError as exc:
        raise HttpError(400, str(exc))


@route("POST", "/api/audio/cancel")
def audio_cancel(h):
    h.send_json({"cancelled": h.app.audio.cancel()})


# ---------------------------------------------------------------- folder cleanup
@route("GET", "/api/tidy")
def tidy_status(h):
    h.send_json(h.app.tidy.status())


@route("POST", "/api/tidy/start")
def tidy_start(h):
    b = h.json()
    try:
        h.send_json(h.app.tidy.start(apply=bool(b.get("apply"))))
    except TidyError as exc:
        raise HttpError(400, str(exc))


@route("POST", "/api/tidy/apply")
def tidy_apply(h):
    h.json()
    try:
        h.send_json(h.app.tidy.apply())
    except TidyError as exc:
        raise HttpError(400, str(exc))


@route("POST", "/api/tidy/cancel")
def tidy_cancel(h):
    h.json()
    h.send_json({"cancelled": h.app.tidy.cancel()})


@route("POST", "/api/tidy/undo")
def tidy_undo(h):
    h.json()
    try:
        h.send_json(h.app.tidy.undo())
    except TidyError as exc:
        raise HttpError(400, str(exc))


@route("POST", "/api/password", public=True, audit=False)
def set_password(h):
    """Set the first password (creates the 'admin' account), or change the signed-in person's own password.
    An empty new password removes the last remaining account on a server that only listens on this computer."""
    body, app = h.json(), h.app
    if os.environ.get("UPC_PASSWORD"):
        raise HttpError(409, "The password is set by the UPC_PASSWORD environment variable.")
    new = str(body.get("new", ""))
    if not app.auth.enabled:
        _first_account_allowed(h, body)
        if not new:
            raise HttpError(400, "Type a password")
        try:
            existing = app.auth.get_user_by_name("admin")
            if existing:
                app.auth.check_password(new)
                app.auth.db._run("DELETE FROM users WHERE id=?", (existing["id"],))
            user = app.auth.create_user("admin", new, "admin")
        except AuthError as exc:
            raise HttpError(exc.status, str(exc))
        token = app.auth.start_session(user["id"], h.client_ip(), h.headers.get("User-Agent", ""))
        app.auth.audit(user, h.client_ip(), "password.first", "admin", 200)
        return h.send_json({"ok": True, "password_set": True}, cookie=h.session_cookie(token))
    if h.user is None:
        raise HttpError(401, "Sign in required")
    h.no_token()
    h.need_account(local=True)
    current = str(body.get("current", ""))
    if h.user.get("password_hash"):
        h.verify_password_limited(current, "Current password is wrong")
    if not new:
        # Removing the password: only for a lone admin on a server that only this computer can reach.
        if app.auth.count_users() != 1 or not role_at_least(h.user["role"], "admin") or app.network_bound:
            raise HttpError(409, "The password can only be removed when it is the only account and the server only listens on this computer")
        app.auth.db._run("DELETE FROM users WHERE id=?", (h.user["id"],))
        app.auth.audit(h.user, h.client_ip(), "password.removed", h.user["username"], 200)
        return h.send_json({"ok": True, "password_set": False}, cookie=h.session_cookie("", expire=True))
    try:
        app.auth.set_own_password(h.user["id"], str(body.get("current", "")), new, keep_token=h.session_token)
    except AuthError as exc:
        raise HttpError(exc.status, str(exc))
    app.auth.audit(h.user, h.client_ip(), "password.changed", h.user["username"], 200)
    h.send_json({"ok": True, "password_set": True})


# ---------------------------------------------------------------- scanning
@route("POST", "/api/scan", role="scanner")
def scan(h):
    body = h.json()
    try:
        s = h.app.scanner.submit(str(body.get("upc", "")), body.get("kind", "movie"))
    except ValueError as exc:
        raise HttpError(400, str(exc))
    h.audit_target = "upc %s" % s.get("upc", "")
    h.send_json(h.app.public_scan(s), 201)


@route("GET", "/api/scans")
def scans(h):
    statuses = [s for s in h.query.get("status", "").split(",") if s]
    rows = h.app.db.list_scans(statuses or None, _int(h.query.get("limit", 40), "limit"))
    h.send_json({"scans": [h.app.public_scan(r) for r in rows], "counts": h.app.db.scan_counts(),
                 "stats": h.app.db.stats()})


@route("POST", "/api/scans/<id>/confirm", role="scanner")
def scan_confirm(h, id):
    body = h.json()
    try:
        disc = h.app.scanner.confirm(int(id), body.get("tmdb_id"), body.get("manual"), body.get("kind"))
    except ValueError as exc:
        raise HttpError(400, str(exc))
    except SourceError as exc:
        raise HttpError(502, str(exc))
    h.send_json(h.app.public_disc(disc))


@route("POST", "/api/scans/<id>/retry", role="scanner")
def scan_retry(h, id):
    try:
        h.send_json(h.app.public_scan(h.app.scanner.retry(int(id))))
    except ValueError as exc:
        raise HttpError(400, str(exc))


@route("POST", "/api/scans/<id>/dismiss", role="scanner")
def scan_dismiss(h, id):
    h.app.scanner.dismiss(int(id))
    h.send_json({"ok": True})


@route("GET", "/api/search", role="scanner")
def search(h):
    q, kind = h.query.get("query", "").strip(), "tv" if h.query.get("kind") == "tv" else "movie"
    if not q:
        raise HttpError(400, "Type a title to search for")
    try:
        sr = search_candidates(h.app.tmdb(), q, kind)
    except SourceError as exc:
        raise HttpError(502, str(exc))
    items = [brief(r) for r in sr.results[:12]]
    for c in items:
        pp = (c["poster"] or "").lstrip("/")
        c["poster_url"] = "/posters/" + pp if pp else ""
    h.send_json({"results": items, "query": sr.query})


# ---------------------------------------------------------------- library
def _disc(h, disc_id):
    d = h.app.db.get_disc(_int(disc_id, "disc"))
    if not d:
        raise HttpError(404, "No such disc")
    return d


@route("GET", "/api/discs")
def list_discs(h):
    q = h.query
    per = max(1, min(_int(q.get("per", 50), "page size"), 200))
    page = max(1, _int(q.get("page", 1), "page"))
    rows, total = h.app.db.list_discs(q.get("q", ""), q.get("kind", ""), q.get("flag", ""), q.get("sort", "created_at"),
                                      q.get("order", "desc"), per, (page - 1) * per)
    h.send_json({"discs": [h.app.public_disc(r) for r in rows], "total": total, "page": page, "per": per,
                 "stats": h.app.db.stats(), "value": h.app.db.value_summary(q.get("q", ""), q.get("kind", ""), q.get("flag", ""))})


@route("GET", "/api/discs/<id>")
def get_disc(h, id):
    d = _disc(h, id)
    out = h.app.public_disc(d)
    try:
        out["comps"] = json.loads(d.get("price_data") or "[]")
    except ValueError:
        out["comps"] = []
    out["price_query_default"] = default_query(d)
    out["price_fresh_days"] = FRESH_DAYS
    h.send_json(out)


@route("GET", "/api/prices")
def prices_status(h):
    h.send_json(h.app.prices.status())


@route("POST", "/api/prices/refresh", role="scanner")
def prices_refresh(h):
    body = h.json()
    try:
        if body.get("disc_id") is not None:
            d = _disc(h, body["disc_id"])
            h.app.prices.refresh(d["id"], (str(body.get("query") or "")[:120]) or None)
            return get_disc(h, d["id"])
        if not role_at_least(h.user["role"], "operator"):
            raise HttpError(403, "Looking up every price needs the operator role")
        h.send_json(h.app.prices.start(bool(body.get("force"))))
    except (SourceError, ValueError) as exc:
        raise HttpError(400, str(exc))


@route("POST", "/api/prices/cancel", role="scanner")
def prices_cancel(h):
    h.send_json({"ok": True, "running": h.app.prices.cancel()})


@route("POST", "/api/discs", role="scanner")
def add_disc(h):
    try:
        d = h.app.db.add_disc(h.json())
    except (ValueError, DuplicateError) as exc:
        raise HttpError(400, str(exc))
    h.audit_target = "disc %d" % d["id"]
    h.send_json(h.app.public_disc(d), 201)


@route("PUT", "/api/discs/<id>", role="scanner")
def update_disc(h, id):
    _disc(h, id)
    try:
        d = h.app.db.update_disc(int(id), {k: v for k, v in h.json().items() if k in DISC_FIELDS})
    except (ValueError, DuplicateError) as exc:
        raise HttpError(400, str(exc))
    h.send_json(h.app.public_disc(d))


@route("POST", "/api/discs/<id>/rematch", role="scanner")
def rematch(h, id):
    disc = _disc(h, id)
    tmdb_id = h.json().get("tmdb_id")
    if not tmdb_id:
        raise HttpError(400, "Pick a title to match")
    try:
        meta = h.app.tmdb().details(_int(tmdb_id, "TMDB id"), disc["kind"])
        d = h.app.db.update_disc(disc["id"], meta)
    except SourceError as exc:
        raise HttpError(502, str(exc))
    h.send_json(h.app.public_disc(d))


@route("DELETE", "/api/discs/<id>")
def delete_disc(h, id):
    d = _disc(h, id)
    h.audit_detail = d["title"]
    h.app.db.delete_discs([d["id"]])
    h.send_json({"ok": True})


@route("POST", "/api/discs/<id>/export")
def export_one(h, id):
    disc = _disc(h, id)
    try:
        h.send_json(h.app.export_one(disc, bool(h.json().get("overwrite")), find_existing=True))
    except ExportError as exc:
        raise HttpError(400, str(exc))


@route("POST", "/api/discs/bulk")
def bulk(h):
    body = h.json()
    ids = _intlist(body.get("ids", []))
    h.audit_detail = "%s %d discs" % (body.get("action"), len(ids))
    if body.get("action") == "delete":
        h.send_json({"deleted": h.app.db.delete_discs(ids)})
    elif body.get("action") == "stage":
        try:
            h.send_json({"moved": h.app.db.set_stage(ids, str(body.get("stage")))})
        except ValueError as exc:
            raise HttpError(400, str(exc))
    elif body.get("action") == "export":
        discs = [d for d in (h.app.db.get_disc(i) for i in ids) if d]
        h.send_json(_export_many(h, discs, bool(body.get("overwrite"))))
    else:
        raise HttpError(400, "Unknown action")


@route("POST", "/api/export-all")
def export_all(h):
    discs = [d for d in h.app.db.all_discs() if not d["exported_at"]]
    h.send_json(_export_many(h, discs, False))


def _export_many(h, discs, overwrite):
    done, failed = 0, []
    for d in discs:
        try:
            h.app.export_one(d, overwrite, find_existing=True)
            done += 1
        except ExportError as exc:
            failed.append({"title": d["title"], "error": str(exc)})
    return {"exported": done, "failed": failed[:20], "failed_count": len(failed)}


@route("GET", "/api/jellyfin/status")
def jf_status(h):
    h.send_json(h.app.jellyfin().status())


@route("GET", "/api/jellyfin/import")
def jf_import_status(h):
    h.send_json({"job": h.app.jfimport.status()})


@route("POST", "/api/jellyfin/import")
def jf_import_start(h):
    try:
        h.send_json({"job": h.app.jfimport.start()})
    except SourceError as exc:
        raise HttpError(400, str(exc))


@route("POST", "/api/jellyfin/sync")
def jf_sync(h):
    try:
        h.send_json(h.app.sync_jellyfin())
    except SourceError as exc:
        raise HttpError(502, str(exc))


@route("GET", "/posters/<name>")
def poster(h, name):
    path = h.app.poster_file(name)
    if not path:
        raise HttpError(404, "No poster")
    with open(path, "rb") as fh:
        h.send_bytes(fh.read(), mimetypes.guess_type(path)[0] or "image/jpeg",
                     {"Cache-Control": "private, max-age=31536000, immutable"})


# ---------------------------------------------------------------- import / export / backups
@route("GET", "/api/export.csv")
def csv_export(h):
    name = "shelf2server-%s.csv" % time.strftime("%Y%m%d")
    h.send_bytes(export_csv(h.app.db.all_discs()).encode("utf-8"), "text/csv; charset=utf-8",
                 {"Content-Disposition": 'attachment; filename="%s"' % name})


@route("POST", "/api/import")
def csv_import(h):
    try:
        text = h.body().decode("utf-8-sig")
        res = import_csv(h.app.db, text)
    except (ValueError, UnicodeDecodeError) as exc:
        raise HttpError(400, str(exc))
    h.audit_detail = json.dumps(res)[:300] if isinstance(res, dict) else ""
    h.send_json(res)


@route("GET", "/api/backups", role="operator")
def backups(h):
    h.send_json({"backups": h.app.backups.list(), "offsite": h.app.offsite.status()})


@route("POST", "/api/backups")
def backup_now(h):
    try:
        h.send_json(h.app.backups.create("manual"), 201)
    except BackupError as exc:
        raise HttpError(500, str(exc))


@route("POST", "/api/backups/verify")
def backup_verify(h):
    try:
        h.send_json(h.app.backups.verify(str(h.json().get("name", ""))))
    except BackupError as exc:
        raise HttpError(404, str(exc))


@route("POST", "/api/backups/restore", role="admin")
def backup_restore(h):
    name = str(h.json().get("name", ""))
    h.require_recent_auth()
    h.audit_target = name
    try:
        h.app.backups.restore(name)
    except BackupError as exc:
        raise HttpError(400, str(exc))
    h.send_json({"ok": True, "stats": h.app.db.stats()})


@route("GET", "/api/backups/<name>", role="admin")
def backup_download(h, name):
    try:
        path = h.app.backups.path_for(name)
    except BackupError as exc:
        raise HttpError(404, str(exc))
    h.app.auth.audit(h.user, h.client_ip(), "backup.download", name, 200)
    with open(path, "rb") as fh:
        h.send_bytes(fh.read(), "application/octet-stream", {"Content-Disposition": 'attachment; filename="%s"' % name})


# ---------------------------------------------------------------- server plumbing
def _networks(text):
    nets = []
    for item in (text or "").split(","):
        item = item.strip()
        if item:
            try:
                nets.append(ipaddress.ip_network(item, strict=False))
            except ValueError:
                log.warning("ignoring invalid UPC_TRUSTED_PROXIES entry %r", item)
    return nets


def _in(nets, ip):
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(a in n for n in nets)


def _is_ip(host):
    try:
        ipaddress.ip_address(host.strip("[]"))
        return True
    except ValueError:
        return False


def make_handler(app, loopback=True, allowed_hosts=None, trusted=None):
    trusted = trusted or []
    hn = socket.gethostname().lower()
    # Only a network-facing server compares host names. A name lookup can take 30 seconds or more (macOS).
    fqdn = "" if loopback else socket.getfqdn().lower()
    own_names = {n for n in (hn, hn + ".local", hn + ".lan", fqdn) if n}

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "Shelf2Server/" + __version__
        timeout = int(os.environ.get("UPC_SOCKET_TIMEOUT", "30"))
        request_id, status_sent, user, via_token, session_token, session = "-", 0, None, False, "", None

        def log_message(self, fmt, *args):
            log.debug("%s %s", self.address_string(), fmt % args)

        def log_request(self, code="-", size="-"):
            pass   # one structured access line per request is written in _dispatch

        @property
        def app(self):
            return app

        # -- who is asking ----------------------------------------------------
        def client_ip(self):
            peer = self.client_address[0]
            if trusted and _in(trusted, peer):
                header = ",".join(self.headers.get_all("X-Forwarded-For") or [])
                hops = [x.strip() for x in header.split(",") if x.strip()]
                for ip in reversed(hops):
                    if not _in(trusted, ip):
                        return ip
            return peer

        def is_https(self):
            if os.environ.get("UPC_COOKIE_SECURE") == "1":
                return True
            return bool(trusted and _in(trusted, self.client_address[0]) and
                        (self.headers.get("X-Forwarded-Proto") or "").lower() == "https")

        def secure_attr(self):
            return "; Secure" if self.is_https() else ""

        def base_url(self):
            return "%s://%s" % ("https" if self.is_https() else "http", self.headers.get("Host") or "localhost")

        def cookie(self, name):
            try:
                c = SimpleCookie(self.headers.get("Cookie", ""))
            except Exception:
                return ""
            return c[name].value if name in c else ""

        def _identify(self):
            authz = self.headers.get("Authorization") or ""
            if authz.lower().startswith("bearer "):
                u, _ = app.auth.resolve_token(authz[7:].strip())
                if u:
                    self.user, self.via_token = u, True
                    return
                raise HttpError(401, "That API token is not valid")
            if not app.auth.enabled:
                self.user = dict(LOCAL_USER)
                return
            token = self.cookie("session")
            u, s = app.auth.resolve_session(token, app.config.get("session_idle_hours"))
            if u:
                self.user, self.session, self.session_token = u, s, token

        def authenticated(self):
            return self.user is not None

        def public_me(self):
            if not self.user:
                return None
            if self.user.get("id"):
                me = app.auth.public_user(self.user)
                me["role"] = self.user["role"]
            else:
                me = {"id": 0, "username": "local", "display_name": "This computer", "role": "admin", "source": "local", "mfa": False}
            me["via_token"] = self.via_token
            return me

        def need_account(self, local=False):
            if not self.user or not self.user.get("id"):
                raise HttpError(409, "Set a password first: this server has no accounts yet")
            if local and self.user.get("source") != "local":
                raise HttpError(409, "Your sign-in is managed by your SSO provider")

        def no_token(self):
            """Changing how an account signs in needs the person, not one of their API tokens."""
            if self.via_token:
                raise HttpError(403, "API tokens cannot change passwords or two-step sign-in")

        def verify_password_limited(self, password, message="Password is wrong", **extra):
            """Check the signed-in person's password, with the same attempt limit as signing in."""
            ok = app.auth.check_user_password_limited(self.user["id"], password, self.client_ip())
            if ok is None:
                raise HttpError(429, "Too many attempts. Wait a few minutes and try again.")
            if not ok:
                time.sleep(0.5)
                raise HttpError(403, message, **extra)

        def require_recent_auth(self):
            """Changing which programs run, folders, accounts, or restoring a backup needs a fresh sign-in."""
            if not app.auth.enabled or not self.user or not self.user.get("id") or self.via_token:
                return
            if self.session and time.time() - self.session["auth_at"] < REAUTH_WINDOW:
                return
            if self.user.get("source") != "local":
                raise HttpError(403, "Sign out, sign in with SSO again, then repeat this change")
            pw = self.headers.get("X-Reauth-Password") or ""
            if pw:
                self.verify_password_limited(pw, reauth=True)
                app.auth.mark_reauth(self.session_token)
                return
            raise HttpError(403, "Confirm your password to make this change", reauth=True)

        def session_cookie(self, token, expire=False):
            return "session=%s; HttpOnly; SameSite=Strict; Path=/; Max-Age=%d%s" % (token, 0 if expire else 14 * 86400, self.secure_attr())

        def body(self):
            if getattr(self, "_body", None) is not None:
                return self._body
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                raise HttpError(400, "Bad Content-Length")
            if n < 0:
                raise HttpError(400, "Bad Content-Length")
            if n > MAX_BODY:
                self.close_connection = True
                raise HttpError(413, "That file is too large")
            self._body = self.rfile.read(n) if n else b""
            return self._body

        def _close_if_unread(self):
            """A body left on a kept-alive connection would be parsed as the next request (request smuggling)."""
            if self._body is not None:
                return
            te = self.headers.get("Transfer-Encoding")
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = -1
            if te or n:
                if not te and 0 < n <= 1024 * 1024:
                    try:
                        self._body = self.rfile.read(n)     # drain, so the client still receives the answer
                    except OSError:
                        pass
                self.send_header("Connection", "close")

        def json(self):
            raw = self.body()
            if not raw:
                return {}
            try:
                data = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                raise HttpError(400, "Malformed JSON")
            if not isinstance(data, dict):
                raise HttpError(400, "Expected a JSON object")
            return data

        # -- responses --------------------------------------------------------
        def _headers(self, extra=None):
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Request-ID", self.request_id)
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
                             "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
            if self.is_https():
                self.send_header("Strict-Transport-Security", "max-age=31536000")
            self._close_if_unread()
            items = extra.items() if isinstance(extra, dict) else (extra or [])
            for k, v in items:
                self.send_header(k, v)

        def send_bytes(self, data, ctype, extra=None, status=200):
            self.status_sent = status
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self._headers(extra)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def send_json(self, obj, status=200, cookie=None):
            extra = [("Cache-Control", "no-store")]
            for c in ([cookie] if isinstance(cookie, str) else (cookie or [])):
                extra.append(("Set-Cookie", c))
            self.send_bytes(json.dumps(obj).encode("utf-8"), "application/json", extra, status)

        def redirect(self, url, cookies=()):
            self.status_sent = 302
            self.send_response(302)
            self.send_header("Location", url)
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            self._headers([("Set-Cookie", c) for c in cookies])
            self.end_headers()

        def send_html_redirect(self, to, cookies=(), status=200, message=""):
            def esc(s):
                return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")
            html = ('<!DOCTYPE html><meta charset="utf-8"><meta http-equiv="refresh" content="%d;url=%s"><title>Shelf2Server</title>'
                    '<p>%s</p><p><a href="%s">Continue</a></p>') % (5 if message else 0, esc(to), esc(message or "Signing you in\u2026"), esc(to))
            self.send_bytes(html.encode("utf-8"), "text/html; charset=utf-8",
                            [("Cache-Control", "no-store")] + [("Set-Cookie", c) for c in cookies], status)

        def send_static(self, path):
            rel = "index.html" if path in ("/", "") else path.lstrip("/")
            target = (STATIC / rel).resolve()
            if STATIC.resolve() not in target.parents or not target.is_file():
                raise HttpError(404, "Not found")
            ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
            if target.suffix == ".webmanifest":
                ctype = "application/manifest+json"
            self.send_bytes(target.read_bytes(), ctype, {"Cache-Control": "no-cache"})

        # -- dispatch ----------------------------------------------------------
        def _host_ok(self):
            raw = (self.headers.get("Host") or "").strip().lower()
            if raw.startswith("["):
                host = raw[:raw.find("]") + 1]
            else:
                host = raw if raw.count(":") > 1 else raw.rsplit(":", 1)[0]
            # Container probes and Prometheus address the pod by IP. A DNS rebinding attack needs a domain name, so this is safe.
            if self.path.split("?")[0] in ("/api/health", "/api/ready", "/metrics") and _is_ip(host):
                return True
            if host in LOOPBACK_NAMES:
                return True
            if allowed_hosts:
                return host in allowed_hosts
            if loopback:
                return False
            # On the network: IP addresses and this machine's own names are fine (DNS rebinding needs a domain name).
            # Other names are refused while there are no accounts, because then nothing else protects the app.
            return _is_ip(host) or host in own_names or app.auth.enabled

        def _dispatch(self, method):
            rid = (self.headers.get("X-Request-ID") or "")[:64]
            self.request_id = rid if re.match(r"^[\w.-]+$", rid) else uuid.uuid4().hex[:16]
            self.status_sent, self.audit_target, self.audit_detail = 0, "", ""
            self.user, self.via_token, self.session_token, self.session = None, False, "", None
            self._body = None
            started, route_name, audited, path = time.time(), "static", False, ""
            try:
                if self.headers.get("Transfer-Encoding"):
                    raise HttpError(400, "Chunked requests are not supported")
                if len(set(self.headers.get_all("Content-Length") or [])) > 1:
                    self.close_connection = True
                    raise HttpError(400, "Bad Content-Length")
                if not self._host_ok():
                    raise HttpError(403, "Unexpected Host header. Add this name to UPC_ALLOWED_HOSTS.")
                parsed = urlparse(self.path)
                path = unquote(parsed.path)
                self.query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
                if method in ("POST", "PUT", "DELETE"):
                    ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                    if ctype not in ("application/json", "text/csv"):
                        raise HttpError(415, "Send application/json")
                self._identify()
                app.ctx.user = self.user
                for m, rx, fn, public, need, audit_it, pattern in ROUTES:
                    hit = rx.match(path)
                    if hit and (m == method or (method == "HEAD" and m == "GET")):
                        route_name, audited = pattern, audit_it
                        if not public:
                            if self.user is None:
                                raise HttpError(401, "Sign in required")
                            if not role_at_least(self.user["role"], need):
                                raise HttpError(403, "Your role (%s) cannot do this; it needs %s" % (self.user["role"], need))
                        if hit.groupdict():
                            self.audit_target = ",".join("%s=%s" % kv for kv in hit.groupdict().items())
                        return fn(self, **hit.groupdict())
                if method in ("GET", "HEAD") and not path.startswith("/api/"):
                    return self.send_static(path)
                route_name = "unmatched"
                raise HttpError(404, "Not found")
            except HttpError as exc:
                self.send_json(dict({"error": exc.message}, **exc.extra), exc.status)
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True
            except Exception:
                log.exception("Unhandled error for %s %s (request %s)", method, self.path, self.request_id)
                self.send_json({"error": "Something went wrong on the server. Details are in the log (request %s)." % self.request_id}, 500)
            finally:
                app.ctx.user = None
                elapsed = time.time() - started
                status = self.status_sent or 0
                app.metrics.observe_request(method, route_name, status, elapsed)
                if audited and self.user is not None:
                    try:
                        app.auth.audit(self.user, self.client_ip(), "%s %s" % (method, route_name), self.audit_target, status, self.audit_detail)
                    except Exception:
                        log.exception("audit write failed")
                ip, who = self.client_ip(), (self.user or {}).get("username", "-")
                access_log.info("%s %s %s %d %.1fms user=%s rid=%s", ip, method, path or self.path, status, elapsed * 1000, who, self.request_id,
                                extra={"http": {"ip": ip, "method": method, "path": path or self.path, "status": status,
                                                "ms": round(elapsed * 1000, 1), "user": who, "request_id": self.request_id, "route": route_name}})

        def do_GET(self):
            self._dispatch("GET")

        def do_HEAD(self):
            self._dispatch("HEAD")

        def do_POST(self):
            self._dispatch("POST")

        def do_PUT(self):
            self._dispatch("PUT")

        def do_DELETE(self):
            self._dispatch("DELETE")

    return Handler


class Server(ThreadingHTTPServer):
    """A threading server with a ceiling: past `max_threads` busy connections, new ones get a quick 503."""
    daemon_threads = True
    request_queue_size = 64

    def __init__(self, addr, handler, max_threads=64):
        self._slots = threading.BoundedSemaphore(max_threads)
        if ":" in addr[0]:
            self.address_family = socket.AF_INET6
        super().__init__(addr, handler)

    def server_bind(self):
        """Skip HTTPServer's reverse name lookup: it can stall start-up for 30 seconds or more, and nothing uses it."""
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            try:
                request.sendall(b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\nRetry-After: 2\r\nConnection: close\r\n\r\n")
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


def make_server(app, host="127.0.0.1", port=8000):
    loopback = host in ("127.0.0.1", "localhost", "::1")
    app.network_bound = not loopback
    allowed = {h.strip().lower() for h in (os.environ.get("UPC_ALLOWED_HOSTS") or "").split(",") if h.strip()} or None
    trusted = _networks(os.environ.get("UPC_TRUSTED_PROXIES", ""))
    return Server((host, port), make_handler(app, loopback, allowed, trusted), int(os.environ.get("UPC_MAX_THREADS", "64")))
