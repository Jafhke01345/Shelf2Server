"""Timestamped database backups with rotation, plus restore."""
import os
import re
import threading
import time
from datetime import datetime, timezone

NAME_RE = re.compile(r"^library-\d{8}-\d{6}[a-z0-9-]*\.db$")


class BackupError(Exception):
    pass


class BackupManager:
    def __init__(self, db, directory, keep_getter, every_getter):
        self.db = db
        self.dir = directory
        self.keep_getter = keep_getter
        self.every_getter = every_getter
        self._changes = 0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        os.makedirs(self.dir, exist_ok=True)

    def create(self, reason=""):
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        suffix = "-" + re.sub(r"[^a-z0-9]+", "-", reason.lower()).strip("-") if reason else ""
        name, n = "library-%s%s.db" % (stamp, suffix), 1
        while os.path.exists(os.path.join(self.dir, name)):
            name = "library-%s%s-%d.db" % (stamp, suffix, n)
            n += 1
        path = os.path.join(self.dir, name)
        tmp = path + ".part"
        self.db.backup_to(tmp)
        os.replace(tmp, path)
        self._rotate(keep_name=name)
        return self._info(name)

    def _info(self, name):
        st = os.stat(os.path.join(self.dir, name))
        return {"name": name, "size": st.st_size,
                "created": datetime.fromtimestamp(st.st_mtime, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}

    @staticmethod
    def _order(name):
        """Chronological key: timestamp, then the -N counter used for same-second backups."""
        m = re.match(r"library-(\d{8}-\d{6})(.*)\.db$", name)
        tail = re.search(r"-(\d+)$", m.group(2))
        return (m.group(1), int(tail.group(1)) if tail else 0)

    def list(self):
        names = sorted((n for n in os.listdir(self.dir) if NAME_RE.match(n)), key=lambda n: self._order(n) + (os.stat(os.path.join(self.dir, n)).st_mtime_ns,), reverse=True)
        return [self._info(n) for n in names]

    def path_for(self, name):
        if not NAME_RE.match(name or ""):
            raise BackupError("Unknown backup")
        path = os.path.join(self.dir, name)
        if not os.path.isfile(path):
            raise BackupError("Unknown backup")
        return path

    def _rotate(self, keep_name=None):
        keep = max(1, int(self.keep_getter()))
        for old in self.list()[keep:]:
            if old["name"] == keep_name:
                continue  # never delete the backup we just made
            try:
                os.unlink(os.path.join(self.dir, old["name"]))
            except OSError:
                pass

    def restore(self, name):
        path = self.path_for(name)
        self.create("pre-restore")  # always keep a way back
        try:
            self.db.restore_from(path)
        except Exception as exc:
            raise BackupError("That file is not a valid library backup (%s)" % exc)

    # -- automatic ------------------------------------------------------------
    def note_change(self):
        every = int(self.every_getter())
        if every <= 0:
            return
        with self._lock:
            self._changes += 1
            due = self._changes >= every
            if due:
                self._changes = 0
        if due:
            self.create("auto")

    def maybe_daily(self):
        items = self.list()
        if not items or time.time() - os.stat(os.path.join(self.dir, items[0]["name"])).st_mtime > 86400:
            if self.db.stats()["total"]:
                self.create("auto")

    def start(self):
        def loop():
            while not self._stop.wait(3600):
                try:
                    self.maybe_daily()
                except Exception:
                    pass
        try:
            self.maybe_daily()
        except Exception:
            pass
        threading.Thread(target=loop, name="backup", daemon=True).start()

    def stop(self):
        self._stop.set()
