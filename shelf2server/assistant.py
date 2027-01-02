"""Background tasks the AI helpers run on their own: tidy names, check Jellyfin and update the pipeline tiles.

The model never chooses what runs. It only answers "which movie is this?", and the app checks that answer
against TMDB and the video's running time before acting on it.
"""
import json
import logging
import os
import threading
import time
from pathlib import Path

from .compare import compare, videos
from .tidy import TidyError

log = logging.getLogger("shelf2server.assistant")
SETTLE = 600            # seconds a file must be unchanged: it may still be copying
PER_RUN = 10            # unrecognised files asked about in one run
KEEP_RUNS = 20


def settled(path):
    try:
        return time.time() - os.path.getmtime(path) >= SETTLE
    except OSError:
        return False


def signature(path):
    try:
        st = os.stat(path)
    except OSError:
        return ""
    return "%d-%d" % (st.st_size, int(st.st_mtime))


class AssistantService:
    def __init__(self, app):
        self.app = app
        self.lock = threading.Lock()
        self.running = False
        self._thread = None
        self.path = Path(app.data_dir) / "assistant.json"
        self.state = {"last_run": None, "runs": [], "marked": [], "misses": {}, "left": []}
        try:
            self.state.update(json.loads(self.path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            pass

    def enabled(self):
        return self.app.ai.enabled() and bool(self.app.config.get("auto_tasks"))

    def status(self):
        with self.lock:
            return {"enabled": self.enabled(), "running": self.running, "tidy": bool(self.app.config.get("auto_tidy")),
                    "minutes": self.minutes(), "last_run": self.state["last_run"], "runs": self.state["runs"][:5],
                    "left": self.state["left"][:50]}

    def minutes(self):
        return max(5, int(self.app.config.get("auto_minutes") or 30))

    def _save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state), encoding="utf-8")
        os.replace(tmp, self.path)

    def start(self):
        """Run now, in the background."""
        with self.lock:
            if self.running or not self.enabled():
                return False
            self.running = True         # the caller's next status() must already say so
            self._thread = threading.Thread(target=self._run, name="assistant-run", daemon=True)
            self._thread.start()
        return True

    def wait(self, timeout=60):
        if self._thread:
            self._thread.join(timeout)

    def loop(self):
        wait = 60
        while not self.app.stopping.wait(wait):
            wait = 60
            last = self.state["last_run"] or 0
            if self.enabled() and time.time() - last >= self.minutes() * 60:
                self.run_once()

    def run_once(self):
        with self.lock:
            if self.running or not self.enabled():
                return False
            self.running = True
        self._run()
        return True

    def _run(self):
        lines = []
        try:
            for step in (self._tidy, self._jellyfin, self._statuses):
                if self.app.stopping.is_set():
                    break
                try:
                    step(lines)
                except TidyError as exc:
                    lines.append("Folder cleanup skipped: %s" % exc)
                except Exception as exc:           # one task failing must not stop the others
                    log.warning("automatic task failed: %s", exc, exc_info=True)
                    lines.append("%s failed: %s" % (step.__name__.strip("_").capitalize(), str(exc)[:200]))
        finally:
            with self.lock:
                self.running = False
                self.state["last_run"] = time.time()
                if lines:
                    self.state["runs"] = ([{"when": time.time(), "lines": lines[:30]}] + self.state["runs"])[:KEEP_RUNS]
                try:
                    self._save()
                except OSError as exc:
                    log.warning("could not save the assistant's notes: %s", exc)

    # -- tasks -------------------------------------------------------------------
    def _movies_dir(self):
        d = self.app.config.get("movies_dir")
        return d if d and os.path.isdir(d) else ""

    def _tidy(self, lines):
        if not (self.app.config.get("auto_tidy") and self._movies_dir() and self.app.config.get("tmdb_api_key")):
            return
        tidy = self.app.tidy
        job = tidy.status()["job"]
        if job and job["status"] == "ready":
            return              # a person is looking at a preview: do not replace it
        tidy.start(apply=True, auto=True)
        tidy.wait(3600)
        job = tidy.status(limit=100000)
        done = job.get("job") or {}
        if done.get("status") == "failed":
            lines.append("Folder cleanup failed: %s" % done.get("error"))
        elif done.get("files"):
            lines.append("Tidied %d movies (%d files). Undo is under Library, Tidy folders." % (done.get("moved", 0), done["files"]))
            self.app.after_import()
        self.state["left"] = [{"file": g["title"], "reason": g["reason"]} for g in job.get("plan", []) if g["status"] == "skip"]

    def _jellyfin(self, lines):
        c = self.app.config
        if c.get("jellyfin_url") and c.get("jellyfin_api_key"):
            r = self.app.sync_jellyfin()
            if r["moved"]:
                lines.append("%d movies turned up in Jellyfin and were marked ready." % r["moved"])

    def _statuses(self, lines):
        """Mark movies that are plainly already in the Movies folder as done. Each one only once, so a stage
        you set back by hand stays where you put it."""
        root = self._movies_dir()
        if not root:
            return
        discs = self.app.db.all_discs()
        entries = videos([root])
        result = compare(discs, [e for e in entries if settled(e["path"])])
        already = set(self.state["marked"])
        ids = [d["id"] for d in result["update"] if d["sure"] and d["id"] not in already]
        ids += [i for i in self._ask_about(result, discs) if i not in already and i not in ids]
        if not ids:
            return
        self.app.db.set_stage(ids, "done")
        self.state["marked"] = sorted(already | set(ids))
        names = [d["title"] for d in discs if d["id"] in set(ids)]
        lines.append("Found on the drive and marked done: %s" % ", ".join(names[:15]) + (" and more" if len(names) > 15 else ""))

    def _ask_about(self, result, discs):
        """Files the names alone could not place: identify them from their metadata with the model."""
        paths = [u["path"] for u in result["unknown"] + result["maybe"] if settled(u["path"])]
        if not paths or not self.app.config.get("tmdb_api_key"):
            return []
        waiting = {d["tmdb_id"]: d["id"] for d in discs
                   if d["tmdb_id"] and d["kind"] == "movie" and d["origin"] != "jellyfin" and not d["converted_at"] and not d["pending_mkv"]}
        if not waiting:
            return []
        misses, tmdb, found, asked = self.state["misses"], self.app.tmdb(), [], 0
        for p in paths:
            sig = signature(p)
            if misses.get(p) == sig or asked >= PER_RUN or self.app.stopping.is_set():
                continue
            asked += 1
            hit = self.app.tidy.identify(Path(p), tmdb)
            if len(hit) == 4 and hit[0] in waiting:
                found.append(waiting[hit[0]])
            else:
                misses[p] = sig
        while len(misses) > 2000:
            misses.pop(next(iter(misses)))
        return found
