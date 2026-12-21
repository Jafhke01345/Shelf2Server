"""Application object: wires config, database, services and outside clients together."""
import logging
import os
import re
import time

from . import __version__
from .auth import Auth, hash_password
from .backup import BackupManager
from .config import Config
from .db import Database
from .jellyfin import JellyfinClient, export_disc, root_for
from .jfimport import JellyfinImport
from .rip import RipService
from .scanner import ScanService
from .audio import AudioService
from .subs import SubsService
from .tidy import TidyService
from .prices import PriceService
from .sources import RateLimiter, SourceError, Tmdb, UpcItemDb, default_fetch

log = logging.getLogger("shelf2server")
POSTER_RE = re.compile(r"^[A-Za-z0-9_\-]+\.(?:jpg|png)$")


class App:
    def __init__(self, data_dir, fetch=None, sleep=time.sleep, start_workers=True):
        self.data_dir = os.path.abspath(data_dir)
        for sub in ("", "backups", "posters", "logs"):
            os.makedirs(os.path.join(self.data_dir, sub), exist_ok=True)
        self.fetch = fetch or default_fetch
        self.sleep = sleep
        self.config = Config(os.path.join(self.data_dir, "config.json"))
        pw = os.environ.get("UPC_PASSWORD")
        self._env_password_hash = hash_password(pw) if pw else ""
        self.auth = Auth(self.data_dir, self.password_hash)
        self.backups = None
        self.db = Database(os.path.join(self.data_dir, "library.db"), on_change=self._on_change)
        self.backups = BackupManager(self.db, os.path.join(self.data_dir, "backups"),
                                    lambda: self.config.get("backup_keep"),
                                    lambda: self.config.get("backup_every_changes"))
        self.limiter = RateLimiter(self.config.get("upc_min_interval"))
        self.scanner = ScanService(self)
        self.rip = RipService(self)
        self.jfimport = JellyfinImport(self)
        self.subs = SubsService(self)
        self.audio = AudioService(self)
        self.tidy = TidyService(self)
        self.prices = PriceService(self)
        if self.config.get("ui_mode") not in ("simple", "advanced"):
            # New installs start simple; an existing library keeps the full interface it already has.
            has = bool(self.db.stats().get("total"))
            self.config.update({"ui_mode": "advanced" if has else "simple", "setup_done": bool(self.config.get("setup_done")) or has})
        if start_workers:
            self.scanner.start()
            self.backups.start()

    def password_hash(self):
        return self._env_password_hash or self.config.get("password_hash")

    def close(self):
        self.rip.cancel()
        self.subs.cancel()
        self.audio.cancel()
        self.tidy.cancel()
        self.prices.cancel()
        self.scanner.stop()
        if self.backups:
            self.backups.stop()
        self.db.close()

    def _on_change(self):
        if self.backups:
            self.backups.note_change()

    # -- clients (rebuilt per call so Settings changes apply immediately) --------
    def tmdb(self):
        return Tmdb(self.fetch, self.config.get("tmdb_api_key"), self.config.get("language"))

    def upc_source(self):
        key = self.config.get("upcitemdb_key")
        self.limiter.interval = self.config.get("upc_paid_interval") if key else self.config.get("upc_min_interval")
        return UpcItemDb(self.fetch, key, self.limiter)

    def jellyfin(self):
        return JellyfinClient(self.fetch, self.config.get("jellyfin_url"), self.config.get("jellyfin_api_key"))

    # -- posters ---------------------------------------------------------------
    def poster_file(self, name):
        """Local path for a TMDB poster, downloading it on first use."""
        if not POSTER_RE.match(name or ""):
            return None
        path = os.path.join(self.data_dir, "posters", name)
        if not os.path.exists(path):
            try:
                data = self.tmdb().download_image("/" + name)
            except SourceError:
                return None
            tmp = path + ".part"
            with open(tmp, "wb") as fh:
                fh.write(data)
            os.replace(tmp, path)
        return path

    def poster_bytes(self, tmdb_path):
        path = self.poster_file(tmdb_path.lstrip("/"))
        if not path:
            raise SourceError("Poster unavailable")
        with open(path, "rb") as fh:
            return fh.read()

    # -- Jellyfin actions ---------------------------------------------------------
    def export_one(self, disc, overwrite=False):
        root = root_for(self.config, disc["kind"])
        res = export_disc(disc, root, self.poster_bytes, overwrite)
        self.db.mark_exported(disc["id"])
        return res

    def sync_jellyfin(self):
        client = self.jellyfin()
        present = {("movie", i) for i in client.tmdb_ids("movie")} | {("tv", i) for i in client.tmdb_ids("tv")}
        self.db.set_jellyfin_flags(present)
        return {"movies_in_jellyfin": sum(1 for k, _ in present if k == "movie"),
                "shows_in_jellyfin": sum(1 for k, _ in present if k == "tv"),
                "matched": self.db.stats()["in_jellyfin"]}

    def public_disc(self, d):
        d = dict(d)
        d.pop("pending_mkv", None)
        d.pop("video_path", None)
        d.pop("price_data", None)
        d["needs_convert"] = bool(d.get("ripped_at") and not d.get("converted_at"))
        pp = (d.get("poster_path") or "").lstrip("/")
        d["poster_url"] = "/posters/" + pp if POSTER_RE.match(pp) else ""
        return d

    def public_scan(self, s):
        s = dict(s)
        for c in s.get("candidates", []):
            pp = (c.get("poster") or "").lstrip("/")
            c["poster_url"] = "/posters/" + pp if POSTER_RE.match(pp) else ""
        return s

    def version(self):
        return __version__
