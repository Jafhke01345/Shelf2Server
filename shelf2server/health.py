"""Health alerts: notice the things that quietly stop the pipeline, show them on the Dashboard and notify once."""
import logging
import os
import shutil
import threading
import time
from pathlib import Path

log = logging.getLogger("shelf2server.health")
EVERY = 300


class HealthService:
    def __init__(self, app):
        self.app = app
        self.lock = threading.Lock()
        self.problems = []
        self.checked_at = None
        self._seen = set()

    def _folder(self, out, key, label, path, need_gb):
        if not os.path.isdir(path):
            out.append({"id": key + "-missing", "level": "bad", "message": "The %s folder is missing or not mounted: %s" % (label, path)})
            return
        if not os.access(path, os.W_OK):
            out.append({"id": key + "-readonly", "level": "bad", "message": "The %s folder is not writable: %s" % (label, path)})
        try:
            free = shutil.disk_usage(path).free / 1e9
        except OSError:
            return
        if need_gb and free < need_gb:
            out.append({"id": key + "-space", "level": "warn", "message": "Only %.1f GB free in the %s folder (%s)" % (free, label, path)})

    def _find(self):
        c, out = self.app.config, []
        need = float(c.get("health_min_free_gb") or 0)
        for key, label in (("movies_dir", "Movies"), ("tv_dir", "TV")):
            if c.get(key):
                self._folder(out, key, label, c.get(key), need)
        tools = self.app.rip.tools()
        if tools["makemkv"]:
            staging = self.app.rip._staging_root()
            self._folder(out, "staging", "staging", str(staging if staging.is_dir() else Path(self.app.data_dir)), need)
        elif c.get("autorip") or c.get("makemkvcon_path"):
            out.append({"id": "makemkv", "level": "bad", "message": "MakeMKV was not found, so discs cannot be ripped"})
        if c.get("jellyfin_url") and c.get("jellyfin_api_key"):
            try:
                st = self.app.jellyfin().status()
                if st["state"] != "ok":
                    out.append({"id": "jellyfin", "level": "warn", "message": "Jellyfin: %s" % st["message"]})
            except Exception as exc:
                out.append({"id": "jellyfin", "level": "warn", "message": "Jellyfin could not be checked: %s" % exc})
        return out

    def check(self, notify=True):
        found = self._find()
        with self.lock:
            new = [p for p in found if p["id"] not in self._seen]
            self._seen = {p["id"] for p in found}      # a problem that went away and comes back is reported again
            self.problems, self.checked_at = found, time.time()
        if notify and new:
            self.app.notifier.send("health", "Shelf2Server needs attention", "\n".join(p["message"] for p in new))
        return self.status()

    def status(self):
        with self.lock:
            return {"problems": list(self.problems), "checked_at": self.checked_at}

    def loop(self):
        wait = 20
        while not self.app.stopping.wait(wait):
            wait = EVERY
            try:
                self.check()
                self.app.rip.pump()         # a queued conversion that had to wait gets another chance
                self.app.restoration.pump()
            except Exception:
                if not self.app.stopping.is_set():
                    log.exception("health check failed")
