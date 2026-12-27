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
    def __init__(self, db, directory, keep_getter, every_getter, after_create=None, daily=None):
        self.db = db
        self.dir = directory
        self.keep_getter = keep_getter
        self.every_getter = every_getter
        self.after_create = after_create      # called with the new file's path (off-site copy)
        self.daily = daily                    # extra daily housekeeping (retention)
        self._changes = 0
        self._lock = threading.Lock()
        self._create_lock = threading.Lock()
        self._stop = threading.Event()
        self._due = threading.Event()
        self._running = False
        os.makedirs(self.dir, exist_ok=True)

    def create(self, reason="", protect=None):
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        suffix = "-" + re.sub(r"[^a-z0-9]+", "-", reason.lower()).strip("-") if reason else ""
        name, n = "library-%s%s.db" % (stamp, suffix), 1
        while os.path.exists(os.path.join(self.dir, name)):
            name = "library-%s%s-%d.db" % (stamp, suffix, n)
            n += 1
        path = os.path.join(self.dir, name)
        tmp = path + ".part"
        with self._create_lock:
            self.db.backup_to(tmp)
            problem = verify_file(tmp)
            if problem:
                os.unlink(tmp)
                raise BackupError("The new backup failed its integrity check (%s)" % problem)
            os.replace(tmp, path)
            self._rotate(keep_name=name, protect=protect)
        if self.after_create:
            try:
                self.after_create(path)
            except Exception:   # an off-site problem must never lose the local backup
                pass
        return self._info(name)

    def verify(self, name):
        """Re-check a stored backup: SQLite integrity check plus the library table."""
        problem = verify_file(self.path_for(name))
        return {"name": name, "ok": not problem, "problem": problem or ""}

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

    def _rotate(self, keep_name=None, protect=None):
        keep = max(1, int(self.keep_getter()))
        for old in self.list()[keep:]:
            if old["name"] in (keep_name, protect):
                continue  # never delete the backup we just made, or the one being restored
            try:
                os.unlink(os.path.join(self.dir, old["name"]))
            except OSError:
                pass

    def restore(self, name):
        path = self.path_for(name)
        self.create("pre-restore", protect=name)  # always keep a way back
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
            if self._running:
                self._due.set()   # made by the backup thread, so the request that caused it never waits
            else:
                self.create("auto")

    def maybe_daily(self):
        items = self.list()
        if not items or time.time() - os.stat(os.path.join(self.dir, items[0]["name"])).st_mtime > 86400:
            if self.db.stats()["total"]:
                self.create("auto")

    def run_daily(self):
        self.maybe_daily()
        if self.daily:
            self.daily()

    def start(self):
        def loop():
            last_daily = time.time()
            while not self._stop.is_set():
                self._due.wait(60)
                if self._stop.is_set():
                    return
                try:
                    if self._due.is_set():
                        self._due.clear()
                        self.create("auto")
                    if time.time() - last_daily > 3600:
                        last_daily = time.time()
                        self.run_daily()
                except Exception:
                    pass
        try:
            self.run_daily()
        except Exception:
            pass
        self._running = True
        threading.Thread(target=loop, name="backup", daemon=True).start()

    def stop(self):
        self._stop.set()
        self._due.set()


def verify_file(path):
    """'' when the file is a healthy library database, else what is wrong with it."""
    import sqlite3
    from pathlib import Path
    try:
        conn = sqlite3.connect(Path(os.path.abspath(path)).as_uri() + "?mode=ro", uri=True)
        try:
            res = conn.execute("PRAGMA integrity_check").fetchone()[0]
            if res != "ok":
                return res
            conn.execute("SELECT COUNT(*) FROM discs").fetchone()
        finally:
            conn.close()
    except Exception as exc:
        return str(exc)
    return ""
