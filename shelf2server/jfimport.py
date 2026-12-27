"""Bring movies that are already in Jellyfin into the catalog and give each one a movie.nfo and poster.jpg.

Rules: only the folder the movie already lives in is touched; video files are never opened for writing;
existing .nfo files and poster/folder/cover images are left exactly as they are."""
import logging
import os
import re
import threading
import time
from pathlib import Path

from .jellyfin import VIDEO_EXT, ExportError, write_into
from .matcher import confident_match, search_candidates
from .sources import RateLimited, SourceError

log = logging.getLogger("shelf2server.jfimport")
ACTIVE = ("starting", "listing", "working")
MAX_PROBLEMS = 60


def _videos(folder):
    try:
        return [p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in VIDEO_EXT]
    except OSError:
        return []


VERSION_SUFFIX = re.compile(r" - (?:[^-]*(?:\d{3,4}p|\b4k\b|\bcut\b|edition|extended|theatrical|unrated|remaster)[^-]*|(?:cd|dvd|disc|part) ?\d+|\[[^\]]*\])$", re.I)


def _movie_of(stem, folder_name):
    """Which movie a video file is: versions and parts of one movie give the same answer."""
    stem, folder = stem.strip().lower(), folder_name.strip().lower()
    if stem == folder or stem.startswith(folder + " - "):
        return folder
    return VERSION_SUFFIX.sub("", stem)


def movie_folder(path, movies_dir):
    """The folder that belongs to one movie, or (None, reason).

    Tries the folder Jellyfin reports, then a folder of the same name inside the Movies folder from Settings.
    A folder qualifies only if it holds that movie's video and nothing that looks like other movies."""
    if not path:
        return None, "Jellyfin gave no file path"
    p = Path(path)
    root = Path(movies_dir).resolve() if movies_dir and Path(movies_dir).is_dir() else None
    first = p if p.is_dir() else p.parent
    candidates = [first]
    if root:
        # Only write inside the Movies folder from Settings, whatever path Jellyfin reports.
        try:
            inside = os.path.commonpath([str(root), str(first.resolve())]) == str(root)
        except (ValueError, OSError):
            inside = False
        candidates = ([first] if inside else []) + [root / first.name]
    seen_any = False
    for d in candidates:
        try:
            if not d.is_dir():
                continue
            seen_any = True
            if root and d.resolve() == root:
                return None, "The video sits loose in the Movies folder, not in its own movie folder"
            vids = _videos(d)
            stems = {_movie_of(v.stem, d.name) for v in vids}
            if not vids and not (d / "BDMV").is_dir() and not (d / "VIDEO_TS").is_dir():
                continue
            if len(stems) > 1:
                return None, "The folder holds several different movies"
            return d, ""
        except OSError:
            continue
    return None, ("Folder not found on this computer" if not seen_any else "No video found in the folder")


class JellyfinImport:
    def __init__(self, app):
        self.app = app
        self.lock = threading.Lock()
        self.job = None

    def status(self):
        with self.lock:
            return dict(self.job) if self.job else None

    def start(self):
        app = self.app
        jf = app.jellyfin()
        jf._url("/")          # validates the address before a thread is started
        if not jf.key:
            raise SourceError("Set the Jellyfin API key in Settings first")
        if not app.tmdb().configured:
            raise SourceError("Add your TMDB API key in Settings first")
        with self.lock:
            if self.job and self.job["status"] in ACTIVE:
                raise SourceError("An import is already running")
            self.job = {"status": "starting", "total": 0, "done": 0, "message": "Asking Jellyfin for its movies",
                        "written": 0, "already_complete": 0, "added": 0, "skipped": 0, "problems": [],
                        "started_at": time.time(), "finished_at": None, "error": ""}
            job = self.job
        threading.Thread(target=self._run, args=(job,), daemon=True, name="jfimport").start()
        return dict(job)

    def wait(self, timeout=60):
        end = time.time() + timeout
        while time.time() < end:
            with self.lock:
                if not self.job or self.job["status"] not in ACTIVE:
                    return dict(self.job) if self.job else None
            time.sleep(0.02)
        raise SourceError("timed out")

    def _set(self, job, **kw):
        with self.lock:
            job.update(kw)

    def _problem(self, job, title, reason, skipped=True):
        with self.lock:
            job["skipped"] += 1 if skipped else 0
            if len(job["problems"]) < MAX_PROBLEMS:
                job["problems"].append({"title": title, "reason": reason})

    def _run(self, job):
        try:
            self._work(job)
            self._set(job, status="done", message="Finished")
        except (SourceError, ExportError) as exc:
            self._set(job, status="failed", error=str(exc), message=str(exc))
        except Exception:
            log.exception("jellyfin import crashed")
            self._set(job, status="failed", error="Unexpected error (see the log)", message="Unexpected error (see the log)")
        finally:
            self._set(job, finished_at=time.time())

    def _tmdb_retry(self, fn, *a):
        try:
            return fn(*a)
        except RateLimited as exc:
            self.app.sleep(min(exc.retry_after, 30))
            return fn(*a)

    def _work(self, job):
        app = self.app
        self._set(job, status="listing")
        movies = app.jellyfin().movies()
        self._set(job, status="working", total=len(movies), message="Adding %d movies" % len(movies))
        tmdb, movies_dir, present = app.tmdb(), app.config.get("movies_dir"), set()
        for n, m in enumerate(movies, 1):
            label = m["name"] + (" (%s)" % m["year"] if m["year"] else "")
            self._set(job, done=n - 1, message=label)
            try:
                self._one(job, tmdb, movies_dir, m, label, present)
            except RateLimited:
                self._problem(job, label, "TMDB is rate limiting; run the import again to finish")
            except SourceError as exc:
                self._problem(job, label, str(exc))
            except ExportError as exc:
                self._problem(job, label, str(exc))
        app.db.set_jellyfin_flags(present, kinds=("movie",))
        self._set(job, done=len(movies))

    def _one(self, job, tmdb, movies_dir, m, label, present):
        app = self.app
        tid = m["tmdb_id"]
        if not tid:
            sr = self._tmdb_retry(search_candidates, tmdb, m["name"] + (" (%s)" % m["year"] if m["year"] else ""), "movie")
            hit = confident_match(sr)
            if not hit:
                return self._problem(job, label, "Jellyfin has no TMDB id for it and TMDB did not give one sure match")
            tid = hit["id"]
        present.add(("movie", tid))
        folder, why = movie_folder(m["path"], movies_dir)
        disc = app.db.find_disc_by_tmdb("movie", tid)
        if not folder:
            if not disc:
                # still worth cataloguing even though its folder cannot be reached
                meta = self._tmdb_retry(tmdb.details, tid, "movie")
                app.db.add_disc(dict(meta, upc=None), origin="jellyfin")
                self._set(job, added=job["added"] + 1)
            return self._problem(job, label, why)
        if not disc:
            meta = self._tmdb_retry(tmdb.details, tid, "movie")
            disc = app.db.add_disc(dict(meta, upc=None), origin="jellyfin")
            self._set(job, added=job["added"] + 1)
        vids = _videos(folder)
        if len(vids) == 1 and not disc.get("video_path"):
            app.db.set_video_path(disc["id"], str(vids[0]))
        res = write_into(folder, disc, app.poster_bytes)
        if res["files"]:
            app.db.mark_exported(disc["id"])
            self._set(job, written=job["written"] + 1)
        else:
            self._set(job, already_complete=job["already_complete"] + 1)
        for w in res["warnings"]:
            self._problem(job, label, w, skipped=False)
