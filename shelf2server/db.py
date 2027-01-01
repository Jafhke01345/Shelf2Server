"""SQLite storage: discs, scan queue and lookup cache. Schema changes go through MIGRATIONS."""
import json
import os
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .cleaning import folder_name

MIGRATIONS = [
    """
    CREATE TABLE discs(
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      upc TEXT UNIQUE,
      kind TEXT NOT NULL DEFAULT 'movie',
      title TEXT NOT NULL,
      year TEXT NOT NULL DEFAULT '',
      tmdb_id INTEGER,
      runtime TEXT NOT NULL DEFAULT '',
      genres TEXT NOT NULL DEFAULT '',
      rating TEXT NOT NULL DEFAULT '',
      director TEXT NOT NULL DEFAULT '',
      cast_names TEXT NOT NULL DEFAULT '',
      plot TEXT NOT NULL DEFAULT '',
      poster_path TEXT NOT NULL DEFAULT '',
      folder TEXT NOT NULL DEFAULT '',
      notes TEXT NOT NULL DEFAULT '',
      exported_at TEXT,
      in_jellyfin INTEGER NOT NULL DEFAULT 0,
      created_at TEXT NOT NULL,
      updated_at TEXT NOT NULL
    );
    CREATE INDEX idx_discs_tmdb ON discs(kind, tmdb_id);
    CREATE TABLE scans(
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      upc TEXT NOT NULL,
      kind TEXT NOT NULL DEFAULT 'movie',
      status TEXT NOT NULL,
      raw_title TEXT NOT NULL DEFAULT '',
      message TEXT NOT NULL DEFAULT '',
      candidates TEXT NOT NULL DEFAULT '[]',
      disc_id INTEGER,
      attempts INTEGER NOT NULL DEFAULT 0,
      created_at TEXT NOT NULL,
      updated_at TEXT NOT NULL
    );
    CREATE INDEX idx_scans_status ON scans(status);
    CREATE TABLE upc_cache(
      upc TEXT PRIMARY KEY,
      payload TEXT NOT NULL,
      created_at TEXT NOT NULL
    );
    """,
    "ALTER TABLE discs ADD COLUMN ripped_at TEXT;",
    # Pipeline: ripped_at = MakeMKV finished; converted_at = final file is in the library folder.
    # pending_mkv = the ripped file kept on disk while it waits for HandBrake.
    """
    ALTER TABLE discs ADD COLUMN converted_at TEXT;
    ALTER TABLE discs ADD COLUMN pending_mkv TEXT NOT NULL DEFAULT '';
    ALTER TABLE discs ADD COLUMN convert_preset TEXT NOT NULL DEFAULT '';
    ALTER TABLE discs ADD COLUMN origin TEXT NOT NULL DEFAULT 'scan';
    UPDATE discs SET converted_at=ripped_at WHERE ripped_at IS NOT NULL;
    """,
    # Subtitles: subs_at = an English .en.srt sits next to the video; subs_note = what happened last time.
    """
    ALTER TABLE discs ADD COLUMN subs_at TEXT;
    ALTER TABLE discs ADD COLUMN subs_note TEXT NOT NULL DEFAULT '';
    ALTER TABLE discs ADD COLUMN video_path TEXT NOT NULL DEFAULT '';
    """,
    # Audio: norm_at = the movie carries a normalized (-16 LUFS) second audio track.
    """
    ALTER TABLE discs ADD COLUMN norm_at TEXT;
    ALTER TABLE discs ADD COLUMN norm_note TEXT NOT NULL DEFAULT '';
    """,
    # Prices: median/mean/low/high in US dollars, where they came from, and the listings behind them (JSON).
    """
    ALTER TABLE discs ADD COLUMN price_median REAL;
    ALTER TABLE discs ADD COLUMN price_mean REAL;
    ALTER TABLE discs ADD COLUMN price_low REAL;
    ALTER TABLE discs ADD COLUMN price_high REAL;
    ALTER TABLE discs ADD COLUMN price_count INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE discs ADD COLUMN price_source TEXT NOT NULL DEFAULT '';
    ALTER TABLE discs ADD COLUMN price_kind TEXT NOT NULL DEFAULT '';
    ALTER TABLE discs ADD COLUMN price_at TEXT;
    ALTER TABLE discs ADD COLUMN price_note TEXT NOT NULL DEFAULT '';
    ALTER TABLE discs ADD COLUMN price_query TEXT NOT NULL DEFAULT '';
    ALTER TABLE discs ADD COLUMN price_data TEXT NOT NULL DEFAULT '';
    """,
    # Accounts: users with roles, server-side sessions, API tokens, an append-only audit trail and job history.
    """
    CREATE TABLE users(
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      username TEXT NOT NULL UNIQUE COLLATE NOCASE,
      display_name TEXT NOT NULL DEFAULT '',
      password_hash TEXT NOT NULL DEFAULT '',
      role TEXT NOT NULL DEFAULT 'viewer',
      totp_secret TEXT NOT NULL DEFAULT '',
      disabled INTEGER NOT NULL DEFAULT 0,
      source TEXT NOT NULL DEFAULT 'local',
      subject TEXT NOT NULL DEFAULT '',
      created_at TEXT NOT NULL,
      updated_at TEXT NOT NULL,
      last_login_at TEXT
    );
    CREATE TABLE sessions(
      id TEXT PRIMARY KEY,
      user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      created_at REAL NOT NULL,
      expires_at REAL NOT NULL,
      last_seen_at REAL NOT NULL,
      auth_at REAL NOT NULL,
      ip TEXT NOT NULL DEFAULT '',
      user_agent TEXT NOT NULL DEFAULT ''
    );
    CREATE INDEX idx_sessions_user ON sessions(user_id);
    CREATE TABLE api_tokens(
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      name TEXT NOT NULL DEFAULT '',
      token_hash TEXT NOT NULL UNIQUE,
      prefix TEXT NOT NULL DEFAULT '',
      role TEXT NOT NULL DEFAULT '',
      created_at TEXT NOT NULL,
      last_used_at TEXT,
      expires_at REAL
    );
    CREATE TABLE audit(
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      ts TEXT NOT NULL,
      user_id INTEGER,
      username TEXT NOT NULL DEFAULT '',
      ip TEXT NOT NULL DEFAULT '',
      action TEXT NOT NULL,
      target TEXT NOT NULL DEFAULT '',
      status INTEGER NOT NULL DEFAULT 0,
      detail TEXT NOT NULL DEFAULT ''
    );
    CREATE INDEX idx_audit_ts ON audit(ts);
    CREATE TABLE jobs(
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      kind TEXT NOT NULL,
      status TEXT NOT NULL,
      disc_id INTEGER,
      title TEXT NOT NULL DEFAULT '',
      started_by TEXT NOT NULL DEFAULT '',
      started_at TEXT,
      finished_at TEXT,
      message TEXT NOT NULL DEFAULT '',
      detail TEXT NOT NULL DEFAULT ''
    );
    CREATE INDEX idx_jobs_kind ON jobs(kind, id);
    """,
    # Distinguish retail releases from personal/archive media and explicitly control collection valuation.
    "ALTER TABLE discs ADD COLUMN library_type TEXT NOT NULL DEFAULT 'commercial';",
    "ALTER TABLE discs ADD COLUMN include_in_value INTEGER NOT NULL DEFAULT 1;",
    "ALTER TABLE discs ADD COLUMN custom_category TEXT NOT NULL DEFAULT '';",
]
# Tables that belong to the running server rather than the library: a restore must never roll them back
# (restoring an old backup must not delete accounts and leave the server open, or resurrect revoked tokens).
AUTH_TABLES = ("users", "sessions", "api_tokens", "audit")

SUBS_SKIPPED = "Not needed"                 # subs_note of a finished movie nobody wants subtitles extracted for
STAGES = ("needs_rip", "needs_convert", "needs_subs", "done")
DISC_FIELDS = [
    "upc", "kind", "title", "year", "tmdb_id", "runtime", "genres", "rating",
    "director", "cast_names", "plot", "poster_path", "notes", "library_type", "custom_category", "include_in_value",
]
SORTS = {"price": "price_median", "title": "title COLLATE NOCASE", "year": "year", "created_at": "created_at",
         "runtime": "CAST(runtime AS INTEGER)", "upc": "upc"}


class DuplicateError(Exception):
    pass


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _like(text):
    return "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


class Database:
    def __init__(self, path, on_change=None):
        self.path = path
        self.on_change = on_change
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self._migrate()

    # -- plumbing -----------------------------------------------------------
    def _migrate(self):
        with self._lock:
            version = self.conn.execute("PRAGMA user_version").fetchone()[0]
            for i in range(version, len(MIGRATIONS)):
                self.conn.executescript("BEGIN;" + MIGRATIONS[i] + "PRAGMA user_version=%d;COMMIT;" % (i + 1))

    def _run(self, sql, params=()):
        with self._lock:
            return self.conn.execute(sql, params)

    def _all(self, sql, params=()):
        with self._lock:
            return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    def _one(self, sql, params=()):
        rows = self._all(sql, params)
        return rows[0] if rows else None

    def _changed(self):
        if self.on_change:
            try:
                self.on_change()
            except Exception:  # never let a backup hook break a write
                pass

    def close(self):
        with self._lock:
            self.conn.close()

    # -- discs --------------------------------------------------------------
    @staticmethod
    def _clean_disc(data):
        d = {}
        for f in DISC_FIELDS:
            v = data.get(f)
            if f == "tmdb_id":
                try:
                    v = int(v) if v not in (None, "") else None
                except (TypeError, ValueError):
                    v = None
            elif f == "upc":
                v = (str(v).strip() or None) if v else None
            elif f == "kind":
                v = "tv" if v == "tv" else "movie"
            elif f == "library_type":
                v = v if v in ("commercial", "personal", "archive", "custom") else "commercial"
            elif f == "custom_category":
                v = "" if v is None else str(v).strip()[:80]
            elif f == "include_in_value":
                if "include_in_value" not in data:
                    v = 0 if data.get("library_type") in ("personal", "archive", "custom") else 1
                else:
                    v = 1 if str(v).lower() in ("1", "true", "yes", "on") else 0
            else:
                v = "" if v is None else str(v).strip()
            d[f] = v
        d["folder"] = folder_name(d["title"], d["year"], d["tmdb_id"])
        return d

    def add_disc(self, data, origin="scan"):
        d = self._clean_disc(data)
        if not d["title"]:
            raise ValueError("A title is required")
        d["origin"] = "jellyfin" if origin == "jellyfin" else "scan"
        ts = now()
        cols = list(d) + ["created_at", "updated_at"]
        vals = list(d.values()) + [ts, ts]
        try:
            cur = self._run("INSERT INTO discs(%s) VALUES(%s)" % (",".join(cols), ",".join("?" * len(cols))), vals)
        except sqlite3.IntegrityError:
            raise DuplicateError("That UPC is already in your library")
        self._changed()
        return self.get_disc(cur.lastrowid)

    def upsert_disc(self, data):
        """Insert, or update the disc with the same UPC. Returns (disc, created)."""
        existing = self.find_disc_by_upc(data.get("upc")) if data.get("upc") else None
        if existing:
            return self.update_disc(existing["id"], data), False
        return self.add_disc(data), True

    def get_disc(self, disc_id):
        return self._one("SELECT * FROM discs WHERE id=?", (disc_id,))

    def find_disc_by_upc(self, upc):
        return self._one("SELECT * FROM discs WHERE upc=?", (upc,)) if upc else None

    def find_disc_by_tmdb(self, kind, tmdb_id):
        return self._one("SELECT * FROM discs WHERE kind=? AND tmdb_id=?", (kind, tmdb_id))

    def find_disc_without_upc(self, data):
        """The barcode-less disc an imported row refers to: same kind and TMDB id, else same title and year."""
        d = self._clean_disc(data)
        if d["tmdb_id"]:
            return self._one("SELECT * FROM discs WHERE upc IS NULL AND kind=? AND tmdb_id=?", (d["kind"], d["tmdb_id"]))
        return self._one("SELECT * FROM discs WHERE upc IS NULL AND tmdb_id IS NULL AND kind=? AND title=? AND year=?",
                         (d["kind"], d["title"], d["year"]))

    def update_disc(self, disc_id, data):
        cur = self.get_disc(disc_id)
        if not cur:
            return None
        merged = dict(cur)
        merged.update({k: v for k, v in data.items() if k in DISC_FIELDS})
        d = self._clean_disc(merged)
        if not d["title"]:
            raise ValueError("A title is required")
        sets = ",".join("%s=?" % c for c in d) + ",updated_at=?"
        try:
            self._run("UPDATE discs SET %s WHERE id=?" % sets, list(d.values()) + [now(), disc_id])
        except sqlite3.IntegrityError:
            raise DuplicateError("Another disc already uses that UPC")
        self._changed()
        return self.get_disc(disc_id)

    def delete_discs(self, ids):
        ids = [int(i) for i in ids]
        if not ids:
            return 0
        with self._lock:
            cur = self.conn.execute("DELETE FROM discs WHERE id IN (%s)" % ",".join("?" * len(ids)), ids)
        self._changed()
        return cur.rowcount

    def mark_exported(self, disc_id):
        self._run("UPDATE discs SET exported_at=?,updated_at=? WHERE id=?", (now(), now(), disc_id))
        self._changed()

    def mark_ripped(self, disc_id, pending=""):
        """MakeMKV finished. `pending` is the kept file that still has to go through HandBrake."""
        self._run("UPDATE discs SET ripped_at=?,converted_at=NULL,pending_mkv=?,updated_at=? WHERE id=?",
                  (now(), pending or "", now(), disc_id))
        self._changed()

    def mark_converted(self, disc_id, preset="", video=""):
        self._run("UPDATE discs SET converted_at=?,pending_mkv='',convert_preset=?,video_path=?,subs_at=NULL,subs_note='',norm_at=NULL,norm_note='',updated_at=? WHERE id=?",
                  (now(), preset, video or "", now(), disc_id))
        self._changed()

    def mark_subs(self, disc_id, done, note=""):
        self._run("UPDATE discs SET subs_at=?,subs_note=?,updated_at=? WHERE id=?",
                  (now() if done else None, note or "", now(), disc_id))
        self._changed()

    def mark_norm(self, disc_id, done, note=""):
        self._run("UPDATE discs SET norm_at=?,norm_note=?,updated_at=? WHERE id=?", (now() if done else None, note or "", now(), disc_id))
        self._changed()

    def waiting_for_norm(self):
        return self._all("SELECT id,title,year FROM discs WHERE converted_at IS NOT NULL AND norm_at IS NULL AND kind='movie' ORDER BY converted_at")

    def repoint_video(self, old, new):
        """A movie file moved: keep the recorded video path in step."""
        self._run("UPDATE discs SET video_path=? WHERE video_path=?", (new, old))

    def set_video_path(self, disc_id, path):
        self._run("UPDATE discs SET video_path=? WHERE id=?", (path or "", disc_id))

    def waiting_for_subs(self):
        return self._all("SELECT id,title,year FROM discs WHERE converted_at IS NOT NULL AND subs_at IS NULL AND kind='movie' "
                         "AND subs_note!=? ORDER BY converted_at", (SUBS_SKIPPED,))

    def clear_pending(self, disc_id):
        self._run("UPDATE discs SET ripped_at=NULL,pending_mkv='',updated_at=? WHERE id=?", (now(), disc_id))
        self._changed()

    def waiting_for_convert(self):
        return self._all("SELECT id,title,year,pending_mkv,ripped_at FROM discs "
                         "WHERE ripped_at IS NOT NULL AND converted_at IS NULL ORDER BY ripped_at")

    def set_jellyfin_flags(self, present, kinds=("movie", "tv")):
        """present: set of (kind, tmdb_id) that Jellyfin already has."""
        with self._lock:
            rows = self.conn.execute("SELECT id,kind,tmdb_id,in_jellyfin,origin,converted_at,pending_mkv FROM discs").fetchall()
            moved = 0
            for r in rows:
                if r["kind"] not in kinds:
                    continue        # this caller did not ask Jellyfin about that kind
                flag = 1 if (r["kind"], r["tmdb_id"]) in present else 0
                if flag != r["in_jellyfin"]:
                    self.conn.execute("UPDATE discs SET in_jellyfin=? WHERE id=?", (flag, r["id"]))
                # A scanned movie that has just turned up in Jellyfin is finished, however it got there. Only on
                # first sight, so that a stage picked by hand afterwards stays put.
                if (flag and not r["in_jellyfin"] and r["kind"] == "movie" and r["origin"] != "jellyfin"
                        and not r["converted_at"] and not r["pending_mkv"]):
                    self.conn.execute("UPDATE discs SET ripped_at=COALESCE(ripped_at,?),converted_at=?,subs_note=?,updated_at=? WHERE id=?",
                                      (now(), now(), SUBS_SKIPPED, now(), r["id"]))
                    moved += 1
        if moved:
            self._changed()
        return moved

    def set_stage(self, ids, stage):
        """Move discs through the pipeline by hand. pending_mkv is kept, so a move can be undone."""
        if stage not in STAGES:
            raise ValueError("Unknown stage")
        ripped = stage != "needs_rip"
        converted = stage in ("needs_subs", "done")
        stamp, count = now(), 0
        with self._lock:
            for disc_id in ids:
                cur = self.conn.execute(
                    "UPDATE discs SET ripped_at=CASE WHEN ? THEN COALESCE(ripped_at,?) END,"
                    "converted_at=CASE WHEN ? THEN COALESCE(converted_at,?) END,"
                    "subs_at=CASE WHEN ? THEN subs_at END,"
                    "subs_note=CASE WHEN ? AND subs_at IS NOT NULL THEN subs_note WHEN ? THEN ? ELSE '' END,"
                    "updated_at=? WHERE id=? AND origin!='jellyfin'",
                    (ripped, stamp, converted, stamp, stage == "done", stage == "done", stage == "done", SUBS_SKIPPED,
                     stamp, int(disc_id)))
                count += cur.rowcount
        self._changed()
        return count

    @staticmethod
    def _where(q, kind, flag):
        where, params = [], []
        if q:
            like = _like(q)
            where.append("(" + " OR ".join(
                "%s LIKE ? ESCAPE '\\'" % c for c in ("title", "upc", "genres", "director", "cast_names", "plot", "year", "notes")) + ")")
            params += [like] * 8
        if kind in ("movie", "tv"):
            where.append("kind=?")
            params.append(kind)
        if flag == "not_exported":
            where.append("exported_at IS NULL")
        elif flag == "exported":
            where.append("exported_at IS NOT NULL")
        elif flag == "not_in_jellyfin":
            where.append("in_jellyfin=0")
        elif flag == "in_jellyfin":
            where.append("in_jellyfin=1")
        elif flag == "no_match":
            where.append("tmdb_id IS NULL")
        elif flag == "scanned":
            where.append("origin!='jellyfin'")
        elif flag == "not_ripped":
            where.append("origin!='jellyfin' AND kind='movie' AND ripped_at IS NULL")
        elif flag == "not_converted":
            where.append("ripped_at IS NOT NULL AND converted_at IS NULL")
        elif flag == "ready":
            where.append("converted_at IS NOT NULL")
        elif flag == "needs_subs":
            where.append("converted_at IS NOT NULL AND subs_at IS NULL AND kind='movie' AND subs_note!='%s'" % SUBS_SKIPPED)
        elif flag == "has_subs":
            where.append("subs_at IS NOT NULL")
        elif flag == "personal":
            where.append("library_type='personal'")
        elif flag == "archive":
            where.append("library_type='archive'")
        elif flag == "commercial":
            where.append("library_type='commercial'")
        elif flag == "custom":
            where.append("library_type='custom'")
        return ((" WHERE " + " AND ".join(where)) if where else ""), params

    def value_summary(self, q="", kind="", flag=""):
        clause, params = self._where(q, kind, flag)
        clause += (" AND " if clause else " WHERE ") + "include_in_value=1"
        r = self._one("SELECT COUNT(*) AS n, SUM(price_median IS NOT NULL) AS priced, ROUND(SUM(price_median),2) AS total, "
                      "ROUND(SUM(price_low),2) AS low, ROUND(SUM(price_high),2) AS high, "
                      "SUM(price_median IS NOT NULL AND price_kind='asking') AS asking, MAX(price_at) AS updated FROM discs" + clause, params)
        return {"discs": int(r["n"] or 0), "priced": int(r["priced"] or 0), "total": r["total"] or 0.0, "low": r["low"] or 0.0,
                "high": r["high"] or 0.0, "asking": int(r["asking"] or 0), "updated": r["updated"]}

    def priceable(self):
        return self._all("SELECT id, title, price_at FROM discs WHERE include_in_value=1 ORDER BY id")

    def set_price(self, disc_id, stats, source, kind, comps, query, note):
        self._run("UPDATE discs SET price_median=?,price_mean=?,price_low=?,price_high=?,price_count=?,price_source=?,price_kind=?,"
                  "price_at=?,price_note=?,price_query=?,price_data=? WHERE id=?",
                  (stats["median"], stats["mean"], stats["low"], stats["high"], stats["count"], source, kind, now(), note, query,
                   json.dumps(comps), disc_id))
        self._changed()

    def set_price_note(self, disc_id, note):
        self._run("UPDATE discs SET price_note=? WHERE id=?", (note, disc_id))

    def list_discs(self, q="", kind="", flag="", sort="created_at", order="desc", limit=50, offset=0):
        clause, params = self._where(q, kind, flag)
        col = SORTS.get(sort, SORTS["created_at"])
        direction = "ASC" if str(order).lower() == "asc" else "DESC"
        total = self._one("SELECT COUNT(*) AS n FROM discs" + clause, params)["n"]
        rows = self._all(
            "SELECT * FROM discs%s ORDER BY %s %s, id DESC LIMIT ? OFFSET ?" % (clause, col, direction),
            params + [max(1, min(int(limit), 500)), max(0, int(offset))])
        return rows, total

    def filter_discs(self, q="", flag=""):
        """Every disc matching a text search and a status flag, by title."""
        clause, params = self._where(q, "", flag)
        return self._all("SELECT * FROM discs" + clause + " ORDER BY title COLLATE NOCASE", params)

    def all_discs(self):
        return self._all("SELECT * FROM discs ORDER BY title COLLATE NOCASE, id")

    def stats(self):
        r = self._one(
            "SELECT COUNT(*) AS total, "
            "SUM(exported_at IS NOT NULL) AS exported, "
            "SUM(in_jellyfin=1) AS in_jellyfin, SUM(ripped_at IS NOT NULL) AS ripped, "
            "SUM(tmdb_id IS NULL) AS no_match, "
            "SUM(origin!='jellyfin') AS scanned, "
            "SUM(origin!='jellyfin' AND kind='movie' AND ripped_at IS NULL) AS not_ripped, "
            "SUM(ripped_at IS NOT NULL AND converted_at IS NULL) AS not_converted, "
            "SUM(converted_at IS NOT NULL) AS ready, "
            "SUM(converted_at IS NOT NULL AND subs_at IS NULL AND kind='movie' AND subs_note!='Not needed') AS needs_subs, "
            "SUM(converted_at IS NOT NULL AND in_jellyfin=1) AS ready_confirmed FROM discs")
        return {k: int(v or 0) for k, v in r.items()}

    # -- scans --------------------------------------------------------------
    @staticmethod
    def _scan(row):
        if row:
            try:
                row["candidates"] = json.loads(row["candidates"] or "[]")
            except ValueError:
                row["candidates"] = []
        return row

    def add_scan(self, upc, kind, status="queued", message="", disc_id=None):
        ts = now()
        cur = self._run(
            "INSERT INTO scans(upc,kind,status,message,disc_id,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
            (upc, "tv" if kind == "tv" else "movie", status, message, disc_id, ts, ts))
        return self.get_scan(cur.lastrowid)

    def get_scan(self, scan_id):
        return self._scan(self._one("SELECT * FROM scans WHERE id=?", (scan_id,)))

    def update_scan(self, scan_id, **fields):
        allowed = {"status", "raw_title", "message", "candidates", "disc_id", "attempts", "kind"}
        sets, params = [], []
        for k, v in fields.items():
            if k not in allowed:
                continue
            if k == "candidates":
                v = json.dumps(v)
            sets.append("%s=?" % k)
            params.append(v)
        if sets:
            self._run("UPDATE scans SET %s,updated_at=? WHERE id=?" % ",".join(sets), params + [now(), scan_id])
        return self.get_scan(scan_id)

    def list_scans(self, statuses=None, limit=100):
        limit = max(1, min(int(limit), 500))
        if statuses:
            rows = self._all(
                "SELECT * FROM scans WHERE status IN (%s) ORDER BY id DESC LIMIT ?" % ",".join("?" * len(statuses)),
                list(statuses) + [limit])
        else:
            rows = self._all("SELECT * FROM scans WHERE status!='dismissed' ORDER BY id DESC LIMIT ?", (limit,))
        return [self._scan(r) for r in rows]

    def scan_counts(self):
        rows = self._all("SELECT status, COUNT(*) AS n FROM scans GROUP BY status")
        return {r["status"]: r["n"] for r in rows}

    def find_open_scan(self, upc):
        return self._scan(self._one(
            "SELECT * FROM scans WHERE upc=? AND status IN ('queued','working','review','failed') ORDER BY id DESC LIMIT 1", (upc,)))

    def pending_scan_ids(self):
        return [r["id"] for r in self._all("SELECT id FROM scans WHERE status IN ('queued','working') ORDER BY id")]

    # -- upc cache ------------------------------------------------------------
    def cache_get(self, upc):
        row = self._one("SELECT payload FROM upc_cache WHERE upc=?", (upc,))
        return json.loads(row["payload"]) if row else None

    def cache_put(self, upc, payload):
        self._run("INSERT OR REPLACE INTO upc_cache(upc,payload,created_at) VALUES(?,?,?)",
                  (upc, json.dumps(payload), now()))

    # -- backup / restore -----------------------------------------------------
    def backup_to(self, path):
        dst = sqlite3.connect(path)
        try:
            with self._lock:
                self.conn.backup(dst)
        finally:
            dst.close()

    def restore_from(self, path):
        src = sqlite3.connect(Path(os.path.abspath(path)).as_uri() + "?mode=ro", uri=True)
        try:
            src.execute("SELECT COUNT(*) FROM discs").fetchone()
            with self._lock:
                keep = {t: self._table_rows(t) for t in AUTH_TABLES}
                src.backup(self.conn)
                self._migrate()
                # Accounts, sessions, tokens and the audit trail stay as they are now (see AUTH_TABLES).
                self.conn.execute("BEGIN")
                try:
                    self.conn.execute("PRAGMA defer_foreign_keys=ON")
                    for t in AUTH_TABLES:
                        self.conn.execute("DELETE FROM %s" % t)
                    for t in AUTH_TABLES:
                        cols, rows = keep[t]
                        if rows:
                            self.conn.executemany("INSERT INTO %s(%s) VALUES(%s)" % (t, ",".join(cols), ",".join("?" * len(cols))), rows)
                    self.conn.execute("COMMIT")
                except Exception:
                    self.conn.execute("ROLLBACK")
                    raise
        finally:
            src.close()
        self._changed()

    def _table_rows(self, table):
        cur = self.conn.execute("SELECT * FROM %s" % table)
        return [d[0] for d in cur.description], [tuple(r) for r in cur.fetchall()]

    # -- job history ----------------------------------------------------------
    def add_job(self, kind, status, disc_id=None, title="", started_by="", started_at=None, finished_at=None, message="", detail=None):
        self._run("INSERT INTO jobs(kind,status,disc_id,title,started_by,started_at,finished_at,message,detail) VALUES(?,?,?,?,?,?,?,?,?)",
                  (kind, status, disc_id, title or "", started_by or "", _iso(started_at), _iso(finished_at), (message or "")[:500],
                   json.dumps(detail or {})))

    def list_jobs(self, kind=None, limit=50):
        limit = max(1, min(int(limit), 500))
        if kind:
            return self._all("SELECT * FROM jobs WHERE kind=? ORDER BY id DESC LIMIT ?", (kind, limit))
        return self._all("SELECT * FROM jobs ORDER BY id DESC LIMIT ?", (limit,))

    # -- retention --------------------------------------------------------------
    def prune(self, scan_days=0, audit_days=0, job_days=0):
        """Delete finished scans, audit entries and job history older than the given number of days (0 keeps all)."""
        out = {}
        with self._lock:
            for key, days, sql in (("scans", scan_days, "DELETE FROM scans WHERE status IN ('saved','dismissed','duplicate') AND updated_at < ?"),
                                   ("audit", audit_days, "DELETE FROM audit WHERE ts < ?"),
                                   ("jobs", job_days, "DELETE FROM jobs WHERE COALESCE(finished_at, started_at) < ?")):
                if days and int(days) > 0:
                    cutoff = (datetime.now(timezone.utc) - timedelta(days=int(days))).strftime("%Y-%m-%dT%H:%M:%SZ")
                    out[key] = self.conn.execute(sql, (cutoff,)).rowcount
        return out

    def ping(self):
        with self._lock:
            return self.conn.execute("SELECT 1").fetchone()[0] == 1


def _iso(ts):
    if ts is None or isinstance(ts, str):
        return ts
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
