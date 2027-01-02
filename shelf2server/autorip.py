"""Hands-free ripping: notice a disc going into the drive, rip it for the movie you just scanned, eject, repeat.

The flow for a shelf of discs is: scan the box's barcode, put the disc in, wait for the tray to open, next.
Either order works: a disc that goes in before its barcode is scanned waits in the drive until the scan arrives.

Detection is cheap on Linux (an ioctl on /dev/sr*, no disc spin-up); elsewhere MakeMKV is asked for its drive list.
"""
import glob
import logging
import os
import sys
import threading
import time
from datetime import datetime, timedelta, timezone

from .rip import RipError

log = logging.getLogger("shelf2server.autorip")
CDROM_DRIVE_STATUS, CDSL_CURRENT, CDS_DISC_OK = 0x5326, 0x7FFFFFFF, 4


def linux_disc_states():
    """{'/dev/sr0': True/False} for every optical drive, or {} when it cannot be read this way."""
    if not sys.platform.startswith("linux"):
        return {}
    try:
        import fcntl
    except ImportError:
        return {}
    out = {}
    for dev in sorted(glob.glob("/dev/sr[0-9]*")):
        try:
            fd = os.open(dev, os.O_RDONLY | os.O_NONBLOCK)
        except OSError:
            continue
        try:
            out[dev] = fcntl.ioctl(fd, CDROM_DRIVE_STATUS, CDSL_CURRENT) == CDS_DISC_OK
        except OSError:
            pass
        finally:
            os.close(fd)
    return out


class AutoRip:
    def __init__(self, app, states=linux_disc_states):
        self.app = app
        self.states = states
        self.lock = threading.Lock()
        self.queue = []              # disc ids to rip next, in order (before the "just scanned" fallback)
        self.waiting = None          # a disc sitting in a drive with nothing to rip it for: {"drive", "disc_name", "at"}
        self.handled = {}            # drive index -> disc name already dealt with (until it is taken out)
        self.last = ""
        self._stop = threading.Event()
        self._thread = None
        self._prev_os = {}

    # -- public ---------------------------------------------------------------
    def status(self):
        with self.lock:
            q = [self._brief(i) for i in self.queue]
            return {"enabled": bool(self.app.config.get("autorip")), "running": bool(self._thread and self._thread.is_alive()),
                    "queue": [x for x in q if x], "waiting": dict(self.waiting) if self.waiting else None, "last": self.last,
                    "next": self._brief(self._next_id(peek=True))}

    def _brief(self, disc_id):
        d = self.app.db.get_disc(disc_id) if disc_id else None
        return {"id": d["id"], "title": d["title"], "year": d["year"]} if d else None

    def enqueue(self, ids):
        with self.lock:
            for i in ids:
                if i not in self.queue:
                    self.queue.append(i)
        self._kick()
        return self.status()

    def dequeue(self, disc_id):
        with self.lock:
            self.queue = [i for i in self.queue if i != disc_id]
        return self.status()

    def on_saved(self, disc):
        """A scan just saved a disc: if a disc is already sitting in a drive, rip it for this movie."""
        if not self.app.config.get("autorip") or disc.get("kind") != "movie" or self._busy():
            return      # a waiting disc is picked up by the next poll once the current job ends
        with self.lock:
            w = self.waiting
        if w and time.time() - w["at"] < self.app.config.get("autorip_window_minutes") * 60:
            self._start(disc["id"], w["drive"], w.get("disc_name", ""))

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="autorip", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()

    # -- choosing the movie -------------------------------------------------------
    def _ready(self, d):
        busy = {j["disc_id"] for j in self.app.rip.active_jobs()}     # never give one movie to two drives
        return d and d["kind"] == "movie" and not d["ripped_at"] and not d["converted_at"] and d["id"] not in busy

    def _next_id(self, peek=False):
        """The queue head; otherwise the most recently scanned movie (within the window) that is not ripped yet."""
        db = self.app.db
        for i in list(self.queue):
            if self._ready(db.get_disc(i)):
                return i
            if not peek:
                self.queue.remove(i)
        cutoff = (datetime.now(timezone.utc) - timedelta(minutes=self.app.config.get("autorip_window_minutes"))).strftime("%Y-%m-%dT%H:%M:%SZ")
        row = db._one("SELECT id FROM discs WHERE kind='movie' AND origin!='jellyfin' AND ripped_at IS NULL AND converted_at IS NULL AND created_at >= ? "
                      "ORDER BY created_at DESC, id DESC", (cutoff,))
        return row["id"] if row and self._ready(db.get_disc(row["id"])) else None

    # -- the loop -------------------------------------------------------------------
    def _kick(self):
        with self.lock:
            w = self.waiting
        if w and self.app.config.get("autorip") and not self._busy():
            with self.lock:
                nxt = self._next_id()
            if nxt:
                self._start(nxt, w["drive"], w.get("disc_name", ""))

    def _busy(self):
        """No station free."""
        return len(self.app.rip.active_jobs()) >= self.app.rip.stations()

    def poll_once(self):
        """One look at the drives. Returns what happened (for tests and the log)."""
        cfg = self.app.config
        if not cfg.get("autorip"):
            return "idle"
        if self._busy():
            self._prev_os = {}      # a disc may be swapped while we are not looking
            return "idle"
        os_states = self.states()
        if os_states:
            changed = os_states != self._prev_os
            self._prev_os = os_states
            if not any(os_states.values()):
                with self.lock:
                    self.handled.clear()
                    self.waiting = None
                return "empty"
            if not changed and not self.waiting:
                return "unchanged"
        try:
            drives = self.app.rip.drives()
        except RipError as exc:
            self._prev_os = {}      # try again next time
            return "error: %s" % exc
        present = {d["index"]: d for d in drives if d["present"]}
        if not present:
            self._prev_os = {}      # MakeMKV has not caught up with the drive yet
        with self.lock:
            for idx in list(self.handled):
                if idx not in present:
                    self.handled.pop(idx)
            if self.waiting and self.waiting["drive"] not in present:
                self.waiting = None
        ripping = {j["drive"] for j in self.app.rip.active_jobs() if j["mode"] in ("rip", "tvrip")}
        for idx, d in sorted(present.items()):
            if idx in ripping:
                continue
            name = d.get("disc") or "disc"
            with self.lock:
                if self.handled.get(idx) == name:
                    continue
                nxt = self._next_id()
            if nxt:
                return self._start(nxt, idx, name)
            with self.lock:
                if not self.waiting or self.waiting["drive"] != idx:
                    self.waiting = {"drive": idx, "disc_name": name, "at": time.time()}
                    self.last = "%s is in drive %d: scan its barcode to start." % (name, idx)
                    self.app.notifier.send("insert", "Disc inserted", self.last)
            return "waiting"
        return "nothing"

    def _start(self, disc_id, drive, disc_name):
        disc = self.app.db.get_disc(disc_id)
        try:
            self.app.rip.start(disc_id, drive=drive)
        except RipError as exc:
            with self.lock:
                self.handled[drive] = disc_name
                self.last = "Could not start %s: %s" % (disc["title"] if disc else disc_id, exc)
            log.warning(self.last)
            self.app.notifier.send("rip_failed", "Auto-rip could not start", self.last)
            return "failed"
        with self.lock:
            self.handled[drive] = disc_name
            self.waiting = None
            self.queue = [i for i in self.queue if i != disc_id]
            self.last = "Ripping %s from drive %d." % (disc["title"], drive)
        log.info(self.last)
        return "started"

    def _loop(self):
        while not self._stop.wait(max(2, int(self.app.config.get("autorip_poll_seconds") or 5))):
            try:
                self.poll_once()
            except Exception:
                log.exception("auto-rip poll failed")
