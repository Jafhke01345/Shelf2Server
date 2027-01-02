"""Application object: wires config, database, services and outside clients together."""
import logging
import os
import re
import threading
import time
import uuid

from .discdb import DiscDb
from .assistant import AssistantService
from . import __version__
from .auth import Auth
from .backup import BackupManager
from .metrics import Metrics
from .hardware import HardwareMonitor
from .notify import Notifier
from .offsite import Offsite
from .oidc import Oidc
from .config import Config
from .db import Database
from .existing import find_movie, write_beside
from .jellyfin import JellyfinClient, export_disc, root_for
from .jfimport import JellyfinImport
from .rip import RipService
from .tvrip import TvService
from .restoration import RestorationService
from .scanner import ScanService
from .audio import AudioService
from .autorip import AutoRip
from .subs import SubsService
from .tidy import TidyService
from .ai import AIService
from .health import HealthService
from .prices import PriceService
from .sources import RateLimiter, SourceError, Tmdb, UpcItemDb, default_fetch

log = logging.getLogger("shelf2server")
POSTER_RE = re.compile(r"^[A-Za-z0-9_\-]+\.(?:jpg|png)$")


def _plain(title):
    return "".join(c for c in str(title).lower() if c.isalnum())


class App:
    def __init__(self, data_dir, fetch=None, sleep=time.sleep, start_workers=True):
        self.data_dir = os.path.abspath(data_dir)
        for sub in ("", "backups", "posters", "logs"):
            os.makedirs(os.path.join(self.data_dir, sub), exist_ok=True)
        self.fetch = fetch or default_fetch
        self.sleep = sleep
        self.config = Config(os.path.join(self.data_dir, "config.json"))
        self.ctx = threading.local()          # the signed-in user of the request being handled (for job history)
        self.metrics = Metrics()
        self.hardware = HardwareMonitor(lambda: list(dict.fromkeys(
            p for p in (self.data_dir, self.config.get("movies_dir"), self.config.get("tv_dir")) if p and os.path.isdir(p))))
        self.notifier = Notifier(self)
        self.offsite = Offsite(self)
        self.oidc = Oidc(self)
        self.setup_token = ""                 # set by the server when it listens on the network without any account
        self.network_bound = False            # set by make_server
        self.stopping = threading.Event()
        self.backups = None
        self.db = Database(os.path.join(self.data_dir, "library.db"), on_change=self._on_change)
        legacy = self.config.get("password_hash")
        self.auth = Auth(self.db, os.environ.get("UPC_PASSWORD") or None, legacy)
        if legacy:
            self.config.update({"password_hash": ""})   # now the 'admin' account
        old_key = os.path.join(self.data_dir, "secret.key")
        if os.path.exists(old_key):
            try:
                os.unlink(old_key)                      # signed cookies are gone; sessions are stored server-side
            except OSError:
                pass
        self.backups = BackupManager(self.db, os.path.join(self.data_dir, "backups"),
                                    lambda: self.config.get("backup_keep"),
                                    lambda: self.config.get("backup_every_changes"),
                                    after_create=self.offsite.upload_async, daily=self.housekeeping)
        self.limiter = RateLimiter(self.config.get("upc_min_interval"))
        self.scanner = ScanService(self)
        self.rip = RipService(self)
        self.restoration = RestorationService(self)
        self.jfimport = JellyfinImport(self)
        self.subs = SubsService(self)
        self.audio = AudioService(self)
        self.tidy = TidyService(self)
        self.prices = PriceService(self)
        self.autorip = AutoRip(self)
        self.ai = AIService(self)
        self.health = HealthService(self)
        self.assistant = AssistantService(self)
        self.tv = TvService(self)
        self.discdb = DiscDb(self)
        self._refresh_timer = None
        self._refresh_lock = threading.Lock()
        if self.config.get("ui_mode") not in ("simple", "advanced"):
            # New installs start simple; an existing library keeps the full interface it already has.
            has = bool(self.db.stats().get("total"))
            self.config.update({"ui_mode": "advanced" if has else "simple", "setup_done": bool(self.config.get("setup_done")) or has})
        if start_workers:
            self.rip.clean_leftovers()
            self.restoration.pump()          # carry on with upscales that were waiting or interrupted
            self.scanner.start()
            self.backups.start()
            self.autorip.start()
            threading.Thread(target=self._watch_jellyfin, name="jellyfin-watch", daemon=True).start()
            threading.Thread(target=self.health.loop, name="health", daemon=True).start()
            threading.Thread(target=self.assistant.loop, name="assistant", daemon=True).start()

    def current_username(self):
        u = getattr(self.ctx, "user", None)
        return (u or {}).get("username", "") if u else "system"

    def housekeeping(self):
        """Daily: apply the retention settings."""
        c = self.config
        return self.db.prune(c.get("scan_keep_days"), c.get("audit_keep_days"), c.get("job_keep_days"))

    def record_job(self, kind, job, started_by=""):
        """Keep a finished job in the history table (survives restarts) and send the matching notification."""
        if self.stopping.is_set():
            return
        try:
            self.db.add_job(kind, job.get("status", ""), job.get("disc_id"), job.get("disc_title") or job.get("title") or "",
                            started_by or job.get("started_by", ""), job.get("started_at"), job.get("finished_at"),
                            job.get("error") or job.get("message") or "", {k: job.get(k) for k in ("mode", "preset", "output", "subs") if job.get(k)})
        except Exception:
            log.exception("could not record job history")
        title = job.get("disc_title") or job.get("title") or "A disc"
        if kind == "rip" and job.get("status") == "done" and job.get("mode") == "tvrip":
            self.notifier.send("rip_done", "Episodes ripped", "%s: check the episode list, then file them." % title)
        elif kind == "rip" and job.get("status") == "done":
            self.notifier.send("rip_done", "Ready in Jellyfin", "%s is in your library." % title)
        elif kind == "rip" and job.get("status") == "failed":
            self.notifier.send("rip_failed", "Rip failed", "%s: %s" % (title, job.get("error") or job.get("message") or "unknown error"))

    def jobs_running(self):
        out = {}
        for kind in ("rip", "subs", "audio", "tidy", "prices", "jfimport", "restoration"):
            svc = getattr(self, kind, None)
            try:
                st = svc.status() if svc else None
            except Exception:
                st = None
            job = (st or {}).get("job") if isinstance(st, dict) and "job" in (st or {}) else st
            out[kind] = bool(isinstance(job, dict) and job.get("status") in ("starting", "scanning", "ripping", "encoding", "moving",
                                                                              "subtitles", "running", "working", "matching", "applying", "listing",
                                                                              "probing", "preparing", "upscaling", "validating", "cancelling"))
        return out

    def live_state(self):
        """Small snapshot for the live event stream: job progress, queue sizes and library counts."""
        def job_of(svc, keys, job=None):
            lock, job = getattr(svc, "lock", None), job or getattr(svc, "job", None)
            if not job:
                return None
            if lock:
                with lock:
                    job = dict(job)
            return {k: job.get(k) for k in keys if k in job}
        restoration = job_of(self.restoration, ("id", "status", "stage", "percent", "message", "profile", "why",
                                                     "started_at", "finished_at", "output", "error"))
        if restoration and restoration.get("started_at"):
            restoration["elapsed_seconds"] = max(0, int((restoration.get("finished_at") or time.time()) - restoration["started_at"]))
        running = self.rip.active_jobs()
        return {"rip": job_of(self.rip, ("id", "status", "stage", "percent", "message", "disc_id", "disc_title", "mode"), running[-1] if running else None),
                "restoration": restoration,
                "subs": job_of(self.subs, ("status", "index", "total", "current")),
                "audio": job_of(self.audio, ("status", "index", "total", "current")),
                "prices": job_of(self.prices, ("status", "done", "total")),
                "tidy": job_of(self.tidy, ("status", "done", "total")),
                "autorip": {"waiting": bool(self.autorip.waiting), "last": self.autorip.last},
                "scans": self.db.scan_counts(), "stats": self.db.stats()}

    def ready(self):
        """Readiness: the database answers and the data folder is writable."""
        problems = []
        try:
            self.db.ping()
        except Exception as exc:
            problems.append("database: %s" % exc)
        probe = os.path.join(self.data_dir, ".ready-%s" % uuid.uuid4().hex[:8])
        try:
            with open(probe, "w") as fh:
                fh.write("ok")
            os.unlink(probe)
        except OSError as exc:
            problems.append("data folder: %s" % (exc.strerror or exc))
        return problems

    def close(self):
        self.stopping.set()
        self.rip.cancel()
        self.restoration.close()
        self.subs.cancel()
        self.audio.cancel()
        self.tidy.cancel()
        self.prices.cancel()
        self.autorip.stop()
        with self._refresh_lock:
            if self._refresh_timer:
                self._refresh_timer.cancel()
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
            tmp = "%s.%s.part" % (path, uuid.uuid4().hex[:8])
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
    def export_one(self, disc, overwrite=False, find_existing=False):
        root = root_for(self.config, disc["kind"])
        video = find_movie(root, disc) if find_existing and disc["kind"] == "movie" and root.is_dir() else None
        if video:
            res = write_beside(video, disc, root, self.poster_bytes, overwrite)
            self.db.set_video_path(disc["id"], str(video))
            if not disc.get("converted_at") and not disc.get("ripped_at"):
                self.db.set_stage([disc["id"]], "done")     # the movie is here, so there is nothing left to rip
        else:
            res = export_disc(disc, root, self.poster_bytes, overwrite)
        self.db.mark_exported(disc["id"])
        self.after_import()
        return res

    def after_import(self, delay=20.0):
        """A movie or its metadata just landed in the library folder: ask Jellyfin to scan, at most once per `delay`
        seconds however many land (so a batch export triggers one scan, not hundreds)."""
        c = self.config
        if not (c.get("jellyfin_auto_refresh") and c.get("jellyfin_url") and c.get("jellyfin_api_key")):
            return False

        def fire():
            with self._refresh_lock:
                self._refresh_timer = None
            try:
                self.jellyfin().refresh_library()
                self.metrics.inc("shelf2server_jellyfin_refresh_total")
            except SourceError as exc:
                log.warning("Jellyfin library refresh failed: %s", exc)
        with self._refresh_lock:
            if self._refresh_timer:
                return True
            self._refresh_timer = threading.Timer(delay, fire)
            self._refresh_timer.daemon = True
            self._refresh_timer.start()
        return True

    def sync_jellyfin(self):
        client = self.jellyfin()
        movies = client.movies()
        present = {("movie", m["tmdb_id"]) for m in movies if m["tmdb_id"]} | {("tv", i) for i in client.tmdb_ids("tv")}
        # Jellyfin does not give every movie a TMDB id: match those on exact name and year instead.
        unnamed = {(_plain(m["name"]), m["year"]) for m in movies if not m["tmdb_id"] and m["year"]}
        if unnamed:
            present |= {("movie", d["tmdb_id"]) for d in self.db.all_discs()
                        if d["kind"] == "movie" and d["tmdb_id"] and (_plain(d["title"]), str(d["year"])) in unnamed}
        moved = self.db.set_jellyfin_flags(present)
        return {"movies_in_jellyfin": sum(1 for k, _ in present if k == "movie"),
                "shows_in_jellyfin": sum(1 for k, _ in present if k == "tv"),
                "matched": self.db.stats()["in_jellyfin"], "moved": moved}

    def _watch_jellyfin(self):
        """Keep the "In Jellyfin" marks current without anyone pressing Check Jellyfin."""
        wait = 15
        while not self.stopping.wait(wait):
            wait = 600
            if not (self.config.get("jellyfin_url") and self.config.get("jellyfin_api_key")):
                continue
            try:
                self.sync_jellyfin()
            except Exception as exc:
                if not self.stopping.is_set():
                    log.warning("Jellyfin check failed: %s", exc)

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
