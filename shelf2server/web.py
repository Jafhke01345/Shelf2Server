"""HTTP layer: JSON API + static web app, on the standard library only."""
import json
import logging
import mimetypes
import os
import re
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from . import __version__
from .auth import hash_password, verify_password
from .backup import BackupError
from .branding import DONATIONS
from .config import SECRETS
from .db import DISC_FIELDS, DuplicateError
from .jellyfin import ExportError
from .matcher import brief, search_candidates
from .portability import export_csv, import_csv
from .prices import FRESH_DAYS, default_query
from .rip import RipError
from . import setup
from .audio import AudioError
from .tidy import TidyError
from .subs import SubsError
from .sources import SourceError

log = logging.getLogger("shelf2server.web")
STATIC = Path(__file__).parent / "static"
MAX_BODY = 10 * 1024 * 1024
ROUTES = []


class HttpError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status, self.message = status, message


def route(method, pattern, public=False):
    rx = re.compile("^" + re.sub(r"<(\w+)>", r"(?P<\1>[^/]+)", pattern) + "$")

    def deco(fn):
        ROUTES.append((method, rx, fn, public))
        return fn
    return deco


# ---------------------------------------------------------------- public routes
@route("GET", "/api/health", public=True)
def health(h):
    h.send_json({"ok": True, "version": __version__})


@route("GET", "/api/state", public=True)
def state(h):
    app = h.app
    ok = h.authenticated()
    out = {"version": __version__, "auth_required": app.auth.enabled, "authenticated": ok, "donate": DONATIONS}
    if ok:
        out.update(config=app.config.public(), stats=app.db.stats(), scans=app.db.scan_counts(),
                   rip=dict(app.rip.tools_public(), **app.subs.tools_public(), **app.audio.tools_public()),
                   prices=app.prices.status()["sources"])
    h.send_json(out)


@route("POST", "/api/login", public=True)
def login(h):
    body = h.json()
    token = h.app.auth.login(h.client_address[0], str(body.get("password", "")))
    if token is None:
        raise HttpError(429, "Too many attempts. Wait a few minutes and try again.")
    if not token:
        time.sleep(0.5)
        raise HttpError(401, "Wrong password")
    h.send_json({"ok": True}, cookie=h.session_cookie(token))


@route("POST", "/api/logout", public=True)
def logout(h):
    h.send_json({"ok": True}, cookie=h.session_cookie("", expire=True))


# ---------------------------------------------------------------- settings
@route("GET", "/api/config")
def get_config(h):
    h.send_json(h.app.config.public())


@route("PUT", "/api/config")
def put_config(h):
    body = h.json()
    changes = {k: v for k, v in body.items() if k not in ("clear", "password_hash")}
    # Secret fields are only replaced when a new value is typed; blank means "keep".
    for secret in SECRETS:
        if not str(changes.get(secret, "")).strip():
            changes.pop(secret, None)
    for key in body.get("clear") or []:
        if key in SECRETS:
            changes[key] = ""
    if changes.get("ui_mode") not in (None, "simple", "advanced"):
        changes.pop("ui_mode")
    h.app.config.update(changes)
    h.send_json(h.app.config.public())


@route("POST", "/api/config/test")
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
        else:
            raise HttpError(400, "Unknown test")
        h.send_json({"ok": True, "message": msg})
    except (SourceError, ExportError) as exc:
        h.send_json({"ok": False, "message": str(exc)})


# ---------------------------------------------------------------- ripping (MakeMKV + HandBrake)
def _rip(fn, *args, **kw):
    try:
        return fn(*args, **kw)
    except RipError as exc:
        raise HttpError(400, str(exc))


@route("GET", "/api/rip")
def rip_status(h):
    h.send_json(h.app.rip.status())


@route("GET", "/api/rip/drives")
def rip_drives(h):
    h.send_json({"drives": _rip(h.app.rip.drives)})


@route("POST", "/api/rip/titles")
def rip_titles(h):
    h.send_json(_rip(h.app.rip.titles, h.json().get("drive", h.app.config.get("rip_drive"))))


@route("GET", "/api/rip/presets")
def rip_presets(h):
    names = h.app.rip.presets()
    h.send_json({"presets": names, "popular": h.app.rip.popular_presets(names)})


@route("POST", "/api/rip/start")
def rip_start(h):
    b = h.json()
    if "disc_id" not in b:
        raise HttpError(400, "Choose a disc from your library first")
    h.send_json(_rip(h.app.rip.start, b["disc_id"], b.get("drive"), b.get("title"), b.get("remux"), b.get("preset"),
                     bool(b.get("keep_original")), b.get("custom_args")))


@route("POST", "/api/process")
def process_disc(h):
    b = h.json()
    try:
        did = int(b.get("disc_id"))
    except (TypeError, ValueError):
        raise HttpError(400, "Choose a movie first")
    h.send_json(_rip(h.app.rip.process, did))


@route("GET", "/api/setup")
def setup_checks(h):
    h.send_json(setup.checks(h.app))


@route("POST", "/api/rip/convert")
def rip_convert(h):
    b = h.json()
    if "disc_id" not in b:
        raise HttpError(400, "Choose a movie first")
    h.send_json(_rip(h.app.rip.convert, b["disc_id"], b.get("preset"), bool(b.get("keep_original")), b.get("custom_args")))


@route("POST", "/api/rip/cancel")
def rip_cancel(h):
    h.send_json({"cancelled": h.app.rip.cancel()})


# ---------------------------------------------------------------- subtitles (mkvmerge / mkvextract)
@route("GET", "/api/subs")
def subs_status(h):
    h.send_json(h.app.subs.status())


@route("POST", "/api/subs/start")
def subs_start(h):
    b = h.json()
    ids = None
    if b.get("disc_id") not in (None, ""):
        try:
            ids = [int(b["disc_id"])]
        except (TypeError, ValueError):
            raise HttpError(400, "Choose a movie first")
        if not h.app.db.get_disc(ids[0]):
            raise HttpError(404, "Movie not found")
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
    b = h.json()
    ids = None
    if b.get("disc_id") not in (None, ""):
        try:
            ids = [int(b["disc_id"])]
        except (TypeError, ValueError):
            raise HttpError(400, "Choose a movie first")
        if not h.app.db.get_disc(ids[0]):
            raise HttpError(404, "Movie not found")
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


@route("POST", "/api/password")
def set_password(h):
    body, app = h.json(), h.app
    if os.environ.get("UPC_PASSWORD"):
        raise HttpError(409, "The password is set by the UPC_PASSWORD environment variable.")
    if app.auth.enabled and not verify_password(str(body.get("current", "")), app.password_hash()):
        raise HttpError(403, "Current password is wrong")
    new = str(body.get("new", ""))
    if new and len(new) < 8:
        raise HttpError(400, "Use at least 8 characters")
    app.config._data["password_hash"] = hash_password(new) if new else ""
    app.config.update({})
    cookie = h.session_cookie(app.auth.make_token()) if new else h.session_cookie("", expire=True)
    h.send_json({"ok": True, "password_set": bool(new)}, cookie=cookie)


# ---------------------------------------------------------------- scanning
@route("POST", "/api/scan")
def scan(h):
    body = h.json()
    try:
        s = h.app.scanner.submit(str(body.get("upc", "")), body.get("kind", "movie"))
    except ValueError as exc:
        raise HttpError(400, str(exc))
    h.send_json(h.app.public_scan(s), 201)


@route("GET", "/api/scans")
def scans(h):
    statuses = [s for s in h.query.get("status", "").split(",") if s]
    rows = h.app.db.list_scans(statuses or None, int(h.query.get("limit", 40)))
    h.send_json({"scans": [h.app.public_scan(r) for r in rows], "counts": h.app.db.scan_counts(),
                 "stats": h.app.db.stats()})


@route("POST", "/api/scans/<id>/confirm")
def scan_confirm(h, id):
    body = h.json()
    try:
        disc = h.app.scanner.confirm(int(id), body.get("tmdb_id"), body.get("manual"), body.get("kind"))
    except ValueError as exc:
        raise HttpError(400, str(exc))
    except SourceError as exc:
        raise HttpError(502, str(exc))
    h.send_json(h.app.public_disc(disc))


@route("POST", "/api/scans/<id>/retry")
def scan_retry(h, id):
    try:
        h.send_json(h.app.public_scan(h.app.scanner.retry(int(id))))
    except ValueError as exc:
        raise HttpError(400, str(exc))


@route("POST", "/api/scans/<id>/dismiss")
def scan_dismiss(h, id):
    h.app.scanner.dismiss(int(id))
    h.send_json({"ok": True})


@route("GET", "/api/search")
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
    d = h.app.db.get_disc(int(disc_id))
    if not d:
        raise HttpError(404, "No such disc")
    return d


@route("GET", "/api/discs")
def list_discs(h):
    q = h.query
    per = max(1, min(int(q.get("per", 50)), 200))
    page = max(1, int(q.get("page", 1)))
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


@route("POST", "/api/prices/refresh")
def prices_refresh(h):
    body = h.json()
    try:
        if body.get("disc_id") is not None:
            _disc(h, body["disc_id"])
            h.app.prices.refresh(int(body["disc_id"]), (str(body.get("query") or "")[:120]) or None)
            return get_disc(h, body["disc_id"])
        h.send_json(h.app.prices.start(bool(body.get("force"))))
    except (SourceError, ValueError) as exc:
        raise HttpError(400, str(exc))


@route("POST", "/api/prices/cancel")
def prices_cancel(h):
    h.send_json({"ok": True, "running": h.app.prices.cancel()})


@route("POST", "/api/discs")
def add_disc(h):
    try:
        d = h.app.db.add_disc(h.json())
    except (ValueError, DuplicateError) as exc:
        raise HttpError(400, str(exc))
    h.send_json(h.app.public_disc(d), 201)


@route("PUT", "/api/discs/<id>")
def update_disc(h, id):
    _disc(h, id)
    try:
        d = h.app.db.update_disc(int(id), {k: v for k, v in h.json().items() if k in DISC_FIELDS})
    except (ValueError, DuplicateError) as exc:
        raise HttpError(400, str(exc))
    h.send_json(h.app.public_disc(d))


@route("POST", "/api/discs/<id>/rematch")
def rematch(h, id):
    disc = _disc(h, id)
    tmdb_id = h.json().get("tmdb_id")
    if not tmdb_id:
        raise HttpError(400, "Pick a title to match")
    try:
        meta = h.app.tmdb().details(tmdb_id, disc["kind"])
        d = h.app.db.update_disc(disc["id"], meta)
    except SourceError as exc:
        raise HttpError(502, str(exc))
    h.send_json(h.app.public_disc(d))


@route("DELETE", "/api/discs/<id>")
def delete_disc(h, id):
    _disc(h, id)
    h.app.db.delete_discs([id])
    h.send_json({"ok": True})


@route("POST", "/api/discs/<id>/export")
def export_one(h, id):
    disc = _disc(h, id)
    try:
        h.send_json(h.app.export_one(disc, bool(h.json().get("overwrite"))))
    except ExportError as exc:
        raise HttpError(400, str(exc))


@route("POST", "/api/discs/bulk")
def bulk(h):
    body = h.json()
    ids = [int(i) for i in body.get("ids", [])]
    if body.get("action") == "delete":
        h.send_json({"deleted": h.app.db.delete_discs(ids)})
    elif body.get("action") == "export":
        h.send_json(_export_many(h, [h.app.db.get_disc(i) for i in ids if h.app.db.get_disc(i)], bool(body.get("overwrite"))))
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
            h.app.export_one(d, overwrite)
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
                     {"Cache-Control": "public, max-age=31536000, immutable"})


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
        h.send_json(import_csv(h.app.db, text))
    except (ValueError, UnicodeDecodeError) as exc:
        raise HttpError(400, str(exc))


@route("GET", "/api/backups")
def backups(h):
    h.send_json({"backups": h.app.backups.list()})


@route("POST", "/api/backups")
def backup_now(h):
    h.send_json(h.app.backups.create("manual"), 201)


@route("POST", "/api/backups/restore")
def backup_restore(h):
    try:
        h.app.backups.restore(str(h.json().get("name", "")))
    except BackupError as exc:
        raise HttpError(400, str(exc))
    h.send_json({"ok": True, "stats": h.app.db.stats()})


@route("GET", "/api/backups/<name>")
def backup_download(h, name):
    try:
        path = h.app.backups.path_for(name)
    except BackupError as exc:
        raise HttpError(404, str(exc))
    with open(path, "rb") as fh:
        h.send_bytes(fh.read(), "application/octet-stream", {"Content-Disposition": 'attachment; filename="%s"' % name})


# ---------------------------------------------------------------- server plumbing
def make_handler(app, allowed_hosts=None):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "UPCtoMeta/" + __version__

        def log_message(self, fmt, *args):
            log.info("%s %s", self.address_string(), fmt % args)

        @property
        def app(self):
            return app

        # request helpers
        def cookie(self, name):
            c = SimpleCookie(self.headers.get("Cookie", ""))
            return c[name].value if name in c else ""

        def authenticated(self):
            return app.auth.valid(self.cookie("session"))

        def session_cookie(self, token, expire=False):
            return "session=%s; HttpOnly; SameSite=Strict; Path=/; Max-Age=%d" % (token, 0 if expire else 14 * 86400)

        def body(self):
            n = int(self.headers.get("Content-Length") or 0)
            if n > MAX_BODY:
                raise HttpError(413, "That file is too large")
            return self.rfile.read(n) if n else b""

        def json(self):
            raw = self.body()
            if not raw:
                return {}
            try:
                data = json.loads(raw.decode("utf-8"))
            except ValueError:
                raise HttpError(400, "Malformed JSON")
            if not isinstance(data, dict):
                raise HttpError(400, "Expected a JSON object")
            return data

        # response helpers
        def _headers(self, extra=None):
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
                             "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
            for k, v in (extra or {}).items():
                self.send_header(k, v)

        def send_bytes(self, data, ctype, extra=None, status=200):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self._headers(extra)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def send_json(self, obj, status=200, cookie=None):
            extra = {"Cache-Control": "no-store"}
            if cookie:
                extra["Set-Cookie"] = cookie
            self.send_bytes(json.dumps(obj).encode("utf-8"), "application/json", extra, status)

        def send_static(self, path):
            rel = "index.html" if path in ("/", "") else path.lstrip("/")
            target = (STATIC / rel).resolve()
            if STATIC.resolve() not in target.parents or not target.is_file():
                raise HttpError(404, "Not found")
            ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
            if target.suffix == ".webmanifest":
                ctype = "application/manifest+json"
            self.send_bytes(target.read_bytes(), ctype, {"Cache-Control": "no-cache"})

        # dispatch
        def _dispatch(self, method):
            try:
                if allowed_hosts is not None:
                    host = (self.headers.get("Host") or "").rsplit(":", 1)[0] if not (self.headers.get("Host") or "").endswith("]") else (self.headers.get("Host") or "")
                    if host.lower() not in allowed_hosts:
                        raise HttpError(403, "Unexpected Host header")
                parsed = urlparse(self.path)
                path = unquote(parsed.path)
                self.query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
                if method in ("POST", "PUT", "DELETE"):
                    ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                    if ctype not in ("application/json", "text/csv"):
                        raise HttpError(415, "Send application/json")
                for m, rx, fn, public in ROUTES:
                    hit = rx.match(path)
                    if hit and (m == method or (method == "HEAD" and m == "GET")):
                        if not public and not self.authenticated():
                            raise HttpError(401, "Sign in required")
                        return fn(self, **hit.groupdict())
                if method in ("GET", "HEAD") and not path.startswith("/api/"):
                    return self.send_static(path)
                raise HttpError(404, "Not found")
            except HttpError as exc:
                self.send_json({"error": exc.message}, exc.status)
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception:
                log.exception("Unhandled error for %s %s", method, self.path)
                self.send_json({"error": "Something went wrong on the server. Details are in the log."}, 500)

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


def make_server(app, host="127.0.0.1", port=8000):
    loopback = host in ("127.0.0.1", "localhost", "::1")
    allowed = {"localhost", "127.0.0.1", "[::1]", "::1"} if loopback else None
    srv = ThreadingHTTPServer((host, port), make_handler(app, allowed))
    srv.daemon_threads = True
    return srv
