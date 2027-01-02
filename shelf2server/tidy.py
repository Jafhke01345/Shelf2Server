"""Folder cleanup: give every movie in the Movies folder its own `Title (Year) [tmdbid-N]` folder.

What it does, in order: it finds every video under the Movies folder; works out which movie each one is (from Jellyfin
when it is connected, else from the file name checked against TMDB, and only when TMDB gives one sure answer); then moves
the video and its subtitles, .nfo and artwork into a folder named the way Jellyfin likes. With `tidy_rename` on (the default)
the files are renamed `Title (Year)` as a disc rip would be; off, names are kept exactly as they are.

Safety rules, all enforced here and covered by tests:
  * nothing is ever overwritten; a move whose destination exists is skipped
  * only files inside the configured Movies folder are touched, and symlinks are skipped
  * several versions of one movie keep their own names; with renaming off, a folder that holds one movie is left alone
  * the plan can be previewed before anything moves, and every run writes an undo file
  * an emptied source folder is removed only if it is really empty
"""
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

from .ai import AIError
from .cleaning import folder_name, normalize
from .jellyfin import VIDEO_EXT
from .matcher import confident_match, search_candidates
from .sources import RateLimited, SourceError, result_title, result_year

log = logging.getLogger("shelf2server.tidy")
SUB_EXT = (".srt", ".ass", ".ssa", ".sub", ".idx", ".vtt", ".sup", ".smi")
ART_EXT = (".nfo", ".jpg", ".jpeg", ".png", ".tbn", ".webp")
ART_WORDS = ("poster", "fanart", "landscape", "banner", "clearlogo", "logo", "thumb", "disc", "folder", "cover")
SKIP_DIRS = {"trailers", "extras", "featurettes", "behind the scenes", "deleted scenes", "interviews", "scenes", "shorts", "other",
             "sample", "samples", "bdmv", "video_ts", "@eadir", "#recycle", "lost+found", "metadata"}
SKIP_STEM = re.compile(r"([-._ ](trailer|sample))$", re.I)
NOISE = re.compile(r"\b(2160p|1080p|1080i|720p|480p|576p|4k|uhd|hdr10?|dv|bluray|blu-ray|bdrip|brrip|bdremux|remux|webrip|web-dl|webdl|dvdrip|dvd|hdtv|"
                   r"x264|x265|h264|h265|hevc|avc|xvid|divx|aac|ac3|dts|dd5|atmos|truehd|10bit|extended|unrated|remastered|proper|repack|multi)\b.*$", re.I)
ID_TAG = re.compile(r"[\[{(]\s*tmdb(?:id)?\s*[-=: ]\s*(\d+)\s*[\]})]", re.I)
YEAR = re.compile(r"(?<!\d)((?:19|20)\d\d)(?!\d)")
UNDO_KEEP = 20
LANG_TAGS = re.compile(r"((?:(?:^|[._ -])(?:en|eng|english|es|spa|spanish|fr|fre|fra|french|de|ger|deu|german|it|ita|italian|pt|por|portuguese|nl|dut|nld|sv|swe|no|nor|da|dan|fi|fin|"
                       r"pl|pol|ru|rus|ja|jpn|ko|kor|zh|chi|zho|ar|ara|forced|sdh|cc|hi|default))+)$", re.I)


class TidyError(Exception):
    pass


# ---------------------------------------------------------------- pure helpers
def guess(stem):
    """File name (no extension) -> (title, year, tmdb_id). Handles `Title (1988) [tmdbid-605]` and scene-style `Title.Name.1988.1080p.BluRay`."""
    tid = None
    m = ID_TAG.search(stem)
    if m:
        tid = int(m.group(1))
        stem = ID_TAG.sub(" ", stem)
    s = stem
    if " " not in s.strip() and (s.count(".") >= 2 or "_" in s):
        s = s.replace(".", " ").replace("_", " ")
    s = re.sub(r"\s+", " ", s).strip()
    year = ""
    years = list(YEAR.finditer(s))
    paren = [y for y in years if y.start() > 0 and s[y.start() - 1] in "([" ]
    pick = paren[-1] if paren else next((y for y in reversed(years) if y.start() > 0), None)
    if pick:
        year = pick.group(1)
        s = s[:pick.start()]
    s = NOISE.sub("", s)
    s = re.sub(r"[\[\(\{]\s*$", "", s.strip())
    title = re.sub(r"\s+", " ", re.sub(r"[\[\](){}]", " ", s)).strip(" -._")
    return title, year, tid


def sidecars_for(video, siblings):
    """The files that belong to `video` among `siblings` (all files of its folder): same name plus `.something`
    for a subtitle or artwork extension. A file that fits several videos goes to the one with the longest name."""
    vids = [p for p in siblings if p.suffix.lower() in VIDEO_EXT]
    out = []
    for p in siblings:
        if p == video or p.suffix.lower() in VIDEO_EXT:
            continue
        ext = p.suffix.lower()
        if ext not in SUB_EXT and ext not in ART_EXT:
            continue
        low = p.name.lower()
        owners = []
        for v in vids:
            stem = v.stem.lower()
            if not low.startswith(stem):
                continue
            rest = low[len(stem):]
            if rest.startswith(".") or (rest.startswith("-") and ext in ART_EXT and any(rest[1:].startswith(w) for w in ART_WORDS)):
                owners.append(v)
        if owners and max(owners, key=lambda v: len(v.stem)) == video:
            out.append(p)
    return sorted(out)


def loose_subtitle(sub, title, year):
    """A subtitle named differently from its video (`Movie.Name.1999.eng.srt` beside `Movie Name (1999).mkv`): it belongs to the movie
    only when its name gives the same title and year. Returns the language/forced tags to keep, or None."""
    t, y, _ = guess(LANG_TAGS.sub("", sub.stem))
    if not year or y != str(year) or normalize(t) != normalize(title):
        return None
    m = LANG_TAGS.search(sub.stem)
    return "".join("." + w for w in re.split(r"[._ -]+", m.group(1)) if w) if m else ""


def _is_video(p):
    return p.suffix.lower() in VIDEO_EXT and not SKIP_STEM.search(p.stem)


def scan(root):
    """{directory: [files]} for every folder under root that has at least one video. Symlinks and special folders are skipped."""
    found = {}
    for cur, dirs, files in os.walk(str(root), followlinks=False):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d.lower() not in SKIP_DIRS and not os.path.islink(os.path.join(cur, d)))
        paths = [Path(cur, f) for f in sorted(files) if not f.startswith(".") and not os.path.islink(os.path.join(cur, f))]
        if any(_is_video(p) for p in paths):
            found[Path(cur)] = paths
    return found


def _inside(root, p):
    try:
        return os.path.commonpath([str(root.resolve()), str(p.resolve())]) == str(root.resolve())
    except (ValueError, OSError):
        return False


class TidyService:
    def __init__(self, app):
        self.app = app
        self.lock = threading.Lock()
        self.job = None
        self.plan = []
        self._thread = None
        self._cancel = False

    # -- state -----------------------------------------------------------------------
    def undo_dir(self):
        return Path(self.app.data_dir) / "tidy"

    def last_undo(self):
        d = self.undo_dir()
        files = sorted(d.glob("undo-*.json")) if d.is_dir() else []
        if not files:
            return None
        try:
            data = json.loads(files[-1].read_text(encoding="utf-8"))
            return {"file": files[-1].name, "when": data.get("when"), "moved": len(data.get("moves", []))}
        except (OSError, ValueError):
            return None

    def status(self, limit=400):
        with self.lock:
            job = dict(self.job) if self.job else None
            plan = list(self.plan)
        out = {"job": job, "undo": self.last_undo(), "preview": bool(self.app.config.get("tidy_preview")),
               "rename": bool(self.app.config.get("tidy_rename"))}
        if job:
            out["plan"] = plan[:limit]
            out["plan_truncated"] = max(0, len(plan) - limit)
        return out

    def _set(self, **kw):
        with self.lock:
            if self.job:
                self.job.update(kw)

    def cancel(self):
        with self.lock:
            self._cancel = True
            return bool(self.job and self.job["status"] in ("scanning", "matching", "applying"))

    # -- start ---------------------------------------------------------------------------------
    def _root(self):
        d = self.app.config.get("movies_dir")
        if not d or not os.path.isdir(d):
            raise TidyError("Set your Movies folder in Settings first.")
        if not os.access(d, os.W_OK):
            raise TidyError("The Movies folder is not writable.")
        return Path(d)

    def active(self):
        with self.lock:
            return bool(self.job and self.job["status"] in ("scanning", "matching", "applying"))

    def _need_quiet(self):
        """Moving a file that another job is reading or rewriting can leave two copies or lose track of it."""
        running = self.app.jobs_running()
        busy = [name for name in ("rip", "subs", "audio", "jfimport", "restoration") if running.get(name)]
        if busy:
            raise TidyError("Wait for the %s job to finish first." % busy[0])

    def start(self, apply=False, auto=False):
        root = self._root()
        if apply:
            self._need_quiet()
        if not self.app.config.get("tmdb_api_key"):
            raise TidyError("Add your TMDB key in Settings first. It is used to name the folders.")
        with self.lock:
            if self.job and self.job["status"] in ("scanning", "matching", "applying"):
                raise TidyError("A folder cleanup is already running.")
            self.job = {"status": "scanning", "message": "Looking through the Movies folder", "total": 0, "done": 0, "movies": 0, "to_move": 0, "skipped": 0,
                        "organized": 0, "moved": 0, "files": 0, "auto_apply": bool(apply), "started_at": time.time(), "finished_at": None, "error": ""}
            self.plan = []
            self._cancel = False
            self._thread = threading.Thread(target=self._run, args=(root, apply, auto), name="tidy", daemon=True)
            self._thread.start()
        return self.status()

    def apply(self):
        root = self._root()
        self._need_quiet()
        with self.lock:
            if not self.job or self.job["status"] != "ready":
                raise TidyError("Preview the cleanup first.")
            if not any(g["status"] == "move" for g in self.plan):
                raise TidyError("There is nothing to move.")
            self.job["status"] = "applying"
            self._cancel = False
            self._thread = threading.Thread(target=self._apply_thread, args=(root,), name="tidy-apply", daemon=True)
            self._thread.start()
        return self.status()

    def wait(self, timeout=60):
        t = self._thread
        if t:
            t.join(timeout)

    def _run(self, root, apply, auto=False):
        try:
            plan, organized = self._make_plan(root, allow_ai=auto or not apply, auto=auto)
            with self.lock:
                self.plan = plan
                self.job.update(status="ready", message="Preview ready", organized=organized, done=self.job["total"],
                                to_move=sum(1 for g in plan if g["status"] == "move"), skipped=sum(1 for g in plan if g["status"] == "skip"),
                                movies=sum(1 for g in plan if g["status"] == "move"))
            if apply and any(g["status"] == "move" for g in plan):
                self._apply(root)
            elif apply:
                self._set(status="done", message="Everything is already tidy", finished_at=time.time())
        except TidyError as exc:
            self._set(status="failed", error=str(exc), message=str(exc), finished_at=time.time())
        except Exception:
            log.exception("folder cleanup crashed")
            self._set(status="failed", error="Unexpected error (see the log)", message="Unexpected error (see the log)", finished_at=time.time())

    def _apply_thread(self, root):
        try:
            self._apply(root)
        except Exception:
            log.exception("folder cleanup crashed while moving")
            self._set(status="failed", error="Unexpected error (see the log)", message="Unexpected error (see the log)", finished_at=time.time())

    # -- planning ------------------------------------------------------------------------------
    def _retry(self, fn, *a):
        try:
            return fn(*a)
        except RateLimited as exc:
            self.app.sleep(min(exc.retry_after, 30))
            return fn(*a)

    def _jellyfin_ids(self):
        """basename -> tmdb id for the movies Jellyfin lists (a name Jellyfin reports twice is dropped as unreliable)."""
        cfg = self.app.config
        if not (cfg.get("jellyfin_url") and cfg.get("jellyfin_api_key")):
            return {}
        try:
            movies = self.app.jellyfin().movies()
        except Exception as exc:
            log.info("tidy: Jellyfin list unavailable (%s); matching by file name", exc)
            return {}
        seen, out = {}, {}
        for m in movies:
            base = os.path.basename((m.get("path") or "").replace("\\", "/")).lower()
            if not base or not m.get("tmdb_id"):
                continue
            if base in seen and seen[base] != m["tmdb_id"]:
                out.pop(base, None)
                continue
            seen[base] = m["tmdb_id"]
            out[base] = m["tmdb_id"]
        return out

    def probe(self, video):
        """(minutes, title tag) read from the video itself; (0, "") without ffprobe."""
        ffprobe = self.app.audio.tools().get("ffprobe")
        if not ffprobe:
            return 0, ""
        try:
            out = subprocess.run([ffprobe, "-v", "error", "-show_entries", "format=duration:format_tags=title", "-of", "json", str(video)],
                                 capture_output=True, timeout=60, check=True).stdout
            fmt = json.loads(out).get("format") or {}
            return round(float(fmt.get("duration") or 0) / 60), str((fmt.get("tags") or {}).get("title") or "")
        except (OSError, ValueError, subprocess.SubprocessError):
            return 0, ""

    def _runtime_fits(self, tmdb, tmdb_id, minutes):
        if not minutes:
            return False
        meta = self._retry(tmdb.details, tmdb_id, "movie")
        want = int((str(meta.get("runtime") or "").split() or ["0"])[0])
        return bool(want) and abs(want - minutes) <= max(5, want * 0.05)

    def identify(self, video, tmdb):
        """For the automatic tasks: a match that the running time confirms, or (None, reason)."""
        try:
            return self._identify(video, tmdb, self._jellyfin_ids(), allow_ai=True, verify=True)
        except SourceError as exc:
            return None, str(exc)

    def _identify(self, video, tmdb, jf, allow_ai=False, verify=False):
        """As _match, with the AI helper as a last resort. Its suggestion must still be one sure TMDB match. When
        nobody will see a preview (`verify`), the video's running time must agree too, unless the name carries the id."""
        found = self._match(video, tmdb, jf)
        minutes, tag = self.probe(video) if verify or (len(found) != 4 and allow_ai and self.app.ai.enabled()) else (0, "")
        if len(found) == 4:
            if not verify or found[3] == "id in the file name" or self._runtime_fits(tmdb, found[0], minutes):
                return found
            found = (None, "Could not confirm \"%s\" by its running time" % found[1])
        if not allow_ai or not self.app.ai.enabled():
            return found
        try:
            folder = video.parent.name if len([p for p in video.parent.iterdir() if _is_video(p)]) == 1 else ""
            title, year = self.app.ai.guess_title(video.name, folder, tag, minutes)
            if not title:
                return found
            hit = confident_match(self._retry(search_candidates, tmdb, title + (" (%s)" % year if year else ""), "movie"))
        except (AIError, SourceError, OSError) as exc:
            log.info("tidy: AI helper: %s", exc)
            return found
        file_year = guess(video.stem)[1]
        if not hit or (file_year and result_year(hit) and result_year(hit) != file_year):
            return found
        fits = self._runtime_fits(tmdb, hit["id"], minutes)
        if verify and not fits:
            return found
        return hit["id"], result_title(hit), str(result_year(hit) or ""), "AI suggestion, " + ("running time matches" if fits else "check it")

    def _match(self, video, tmdb, jf):
        """(tmdb_id, title, year, source) or (None, reason)."""
        title, year, tid = guess(video.stem)
        source = "file name"
        if tid:
            source = "id in the file name"
        elif jf.get(video.name.lower()):
            tid, source = jf[video.name.lower()], "Jellyfin"
        if tid:
            disc = self.app.db.find_disc_by_tmdb("movie", tid)
            if disc:
                return tid, disc["title"], str(disc.get("year") or ""), source
            meta = self._retry(tmdb.details, tid, "movie")
            return tid, meta["title"], str(meta.get("year") or ""), source
        if not title:
            return None, "Could not read a movie name from the file name"
        sr = self._retry(search_candidates, tmdb, title + (" (%s)" % year if year else ""), "movie")
        hit = confident_match(sr)
        if not hit:
            return None, "TMDB did not give one sure match for \"%s\"" % title
        if year and result_year(hit) and result_year(hit) != year:
            return None, "The year in the file name (%s) does not match TMDB (%s)" % (year, result_year(hit))
        return hit["id"], result_title(hit), str(result_year(hit) or ""), source

    def _make_plan(self, root, allow_ai=False, auto=False):
        folders = scan(root)
        rootp = root.resolve()
        rename = bool(self.app.config.get("tidy_rename"))
        units, organized = [], 0
        for d, files in folders.items():
            vids = [p for p in files if _is_video(p)]
            if d.resolve() == rootp:
                units += [(v, files, True) for v in vids]
            elif len(vids) == 1 and (not rename or any(o != d and d in o.parents for o in folders)):
                organized += 1
            else:
                units += [(v, files, False) for v in vids]
        if auto:
            units, organized = self._safe_units(rootp, units, organized)
        self._set(status="matching", total=len(units), message="Matching %d videos" % len(units))
        tmdb, jf = self.app.tmdb(), self._jellyfin_ids()
        ident, plan, per_dir = {}, [], {}
        for n, (video, files, loose) in enumerate(units, 1):
            with self.lock:
                if self._cancel:
                    raise TidyError("Cancelled")
                self.job.update(done=n - 1, message=video.name)
            try:
                ident[video] = self._identify(video, tmdb, jf, allow_ai, verify=auto)
            except RateLimited:
                ident[video] = (None, "TMDB is rate limiting; run the preview again")
            except SourceError as exc:
                ident[video] = (None, str(exc))
            if len(ident[video]) == 2:
                plan.append({"title": video.name, "year": "", "tmdb_id": None, "source": "", "folder": "", "status": "skip", "reason": ident[video][1],
                             "moves": [], "from_dir": str(video.parent)})
        # folders with several videos that are all the same movie are versions of it: leave them alone
        for d in {v.parent for v, _, loose in units if not loose}:
            ids = {ident[v][0] for v, _, loose in units if v.parent == d and len(ident[v]) == 4}
            vcount = len([1 for v, _, loose in units if v.parent == d])
            if len(ids) == 1 and vcount > 1 and vcount == len([1 for v, _, _ in units if v.parent == d and len(ident[v]) == 4]):
                organized += 1
                units = [u for u in units if u[0].parent != d]
        groups = {}
        for video, files, loose in units:
            if len(ident[video]) != 4:
                continue
            tid, title, year, source = ident[video]
            g = groups.setdefault(tid, {"tmdb_id": tid, "title": title, "year": year, "source": source, "units": []})
            g["units"].append((video, files))
        for tid, g in sorted(groups.items(), key=lambda kv: (kv[1]["title"], kv[0])):
            item = self._group_plan(root, g, rename)
            if item["status"] == "tidy":
                organized += 1
            else:
                plan.append(item)
        plan.sort(key=lambda g: (g["status"] != "move", g["title"].lower()))
        return plan, organized

    def _safe_units(self, rootp, units, organized):
        """What may be moved with nobody watching: nothing still being copied, nothing already filed, and nothing
        pulled out of a sub-collection such as `Kids/` into the top folder."""
        keep = []
        for video, files, loose in units:
            parent = video.parent.resolve()
            alone = len([p for p in files if _is_video(p)]) == 1
            filed = alone and ID_TAG.search(parent.name) and video.stem.lower() == ID_TAG.sub("", parent.name).strip().lower()
            if filed:
                organized += 1
            elif any(time.time() - p.stat().st_mtime < 600 for p in files if p.is_file()):
                continue
            elif parent == rootp or (alone and parent.parent == rootp):
                keep.append((video, files, loose))
        return keep, organized

    def _group_plan(self, root, g, rename):
        name = folder_name(g["title"], g["year"], g["tmdb_id"])
        out = {"title": g["title"], "year": g["year"], "tmdb_id": g["tmdb_id"], "source": g["source"], "folder": name, "status": "move", "reason": "",
               "moves": [], "from_dir": str(g["units"][0][0].parent)}
        if not name:
            out.update(status="skip", reason="Could not make a folder name")
            return out
        target = root / name
        mine = {v for v, _ in g["units"]}
        if target.is_dir() and any(_is_video(p) and p not in mine for p in target.iterdir() if p.is_file()):
            out.update(status="skip", reason="That movie already has a folder with a video in it (maybe a duplicate copy)")
            return out
        # One video gets the movie's own name, like a disc rip. Several versions keep theirs, which is what tells them apart.
        base = folder_name(g["title"], g["year"]) if rename and len(g["units"]) == 1 else ""
        taken, ok = set(), False
        for video, files in g["units"]:
            moves = [(video, "video", base + video.suffix.lower() if base else video.name)]
            for p in sidecars_for(video, files):
                kind = "subtitle" if p.suffix.lower() in SUB_EXT else "other"
                moves.append((p, kind, base + p.name[len(video.stem):] if base else p.name))
            used = {m[0] for m in moves}
            own_folder = rename and base and video.parent.resolve() != root.resolve() and len([p for p in files if _is_video(p)]) == 1
            if rename and base:
                others = [p for p in files if p not in used and p.suffix.lower() in SUB_EXT]
                videos = [p for p in files if _is_video(p)]
                for p in others:
                    tags = loose_subtitle(p, g["title"], g["year"])
                    if tags is None and own_folder:                 # the only movie in that folder, so its subtitles are this movie's
                        m = LANG_TAGS.search(p.stem)
                        tags = "".join("." + w for w in re.split(r"[._ -]+", m.group(1)) if w) if m else ""
                    elif tags is not None and len([v for v in videos if loose_subtitle(v, g["title"], g["year"]) is not None]) > 1:
                        tags = None                                 # two copies of the movie here: no telling whose it is
                    if tags is not None:
                        moves.append((p, "subtitle", base + tags + p.suffix.lower()))
                        used.add(p)
            if own_folder:                                          # bring everything else along, subfolders such as Subs/ too
                for cur, dirs, names in os.walk(str(video.parent), followlinks=False):
                    dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(cur, d))]
                    for f in sorted(names):
                        p = Path(cur, f)
                        if p not in used and not os.path.islink(str(p)):
                            moves.append((p, "other", str(p.relative_to(video.parent))))
            for src, kind, new_name in moves:
                dest = target / new_name
                if dest == src:
                    ok = ok or kind == "video"
                    continue
                key = str(dest).lower()
                if dest.exists() or key in taken:
                    out["reason"] = "Skipped a file because one with that name is already in the destination: " + src.name
                    if kind == "video":
                        break
                    continue
                taken.add(key)
                out["moves"].append({"from": str(src), "to": str(dest), "kind": kind})
                ok = ok or kind == "video"
        if not out["moves"] and ok and not out["reason"]:
            out["status"] = "tidy"                                  # already exactly as it should be
        elif not ok:
            out.update(status="skip", moves=[], reason=out["reason"] or "Nothing to move")
        return out

    # -- applying ----------------------------------------------------------------------------------
    def _apply(self, root):
        with self.lock:
            plan = [g for g in self.plan if g["status"] == "move"]
            self.job.update(status="applying", message="Moving files", total=sum(len(g["moves"]) for g in plan), done=0)
        log_moves, created, touched, problems, moved_files, moved_movies = [], [], set(), [], 0, 0
        undo_path = self._new_undo_path()
        for g in plan:
            with self.lock:
                if self._cancel:
                    break
            target = root / g["folder"]
            if not _inside(root, target):
                continue
            new_dir = not target.exists()
            try:
                target.mkdir(exist_ok=True)
            except OSError as exc:
                problems.append("%s: could not create the folder (%s)" % (g["title"], exc))
                g["reason"] = "Could not create the folder"
                continue
            if new_dir:
                created.append(str(target))
            did = 0
            for m in g["moves"]:
                src, dest = Path(m["from"]), Path(m["to"])
                if not src.is_file() or dest.exists() or not _inside(root, src) or not _inside(root, dest):
                    problems.append("%s: skipped %s (it changed since the preview)" % (g["title"], src.name))
                    continue
                try:
                    if dest.parent != target and not dest.parent.is_dir():
                        dest.parent.mkdir(parents=True)
                        created.append(str(dest.parent))
                    os.rename(str(src), str(dest))
                except OSError:
                    try:
                        shutil.move(str(src), str(dest))
                    except OSError as exc:
                        problems.append("%s: could not move %s (%s)" % (g["title"], src.name, exc.strerror or exc))
                        continue
                log_moves.append({"from": str(src), "to": str(dest)})
                self._write_undo(root, log_moves, created, [], undo_path)    # after every move: a crash stays undoable
                touched.add(src.parent)
                did += 1
                moved_files += 1
                if m["kind"] == "video":
                    self.app.db.repoint_video(str(src), str(dest))
                self._set(done=self.job["done"] + 1)
            if did:
                moved_movies += 1
            elif new_dir:
                try:
                    target.rmdir()
                    created.remove(str(target))
                except OSError:
                    pass
        removed = self._remove_empty(root, touched)
        if log_moves:
            self._write_undo(root, log_moves, created, removed, undo_path)
        with self.lock:
            self.job.update(status="done", moved=moved_movies, files=moved_files, finished_at=time.time(), problems=problems[:60],
                            message="Moved %d files into %d movie folders" % (moved_files, moved_movies))

    def _remove_empty(self, root, dirs):
        removed = []
        rootp = root.resolve()
        for d in sorted(dirs, key=lambda p: -len(p.parts)):
            cur = d
            while cur.resolve() != rootp and _inside(root, cur):
                try:
                    if any(cur.iterdir()):
                        break
                    cur.rmdir()
                    removed.append(str(cur))
                except OSError:
                    break
                cur = cur.parent
        return removed

    def _new_undo_path(self):
        d = self.undo_dir()
        stamp, n = time.strftime("%Y%m%d-%H%M%S"), 1
        path = d / ("undo-%s.json" % stamp)
        while path.exists() or path.with_suffix(".undone").exists():
            n += 1
            path = d / ("undo-%s-%d.json" % (stamp, n))
        return path

    def _write_undo(self, root, moves, created, removed, path=None):
        path = path or self._new_undo_path()
        d = self.undo_dir()
        d.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"when": time.strftime("%Y-%m-%d %H:%M:%S"), "movies_dir": str(root), "moves": moves,
                                   "created": created, "removed": removed}, indent=1), encoding="utf-8")
        os.replace(str(tmp), str(path))
        for old in sorted(d.glob("undo-*.json"))[:-UNDO_KEEP]:
            try:
                old.unlink()
            except OSError:
                pass

    def undo(self):
        """Reverse the most recent cleanup: put every file back and recreate the folders that were emptied."""
        with self.lock:
            if self.job and self.job["status"] in ("scanning", "matching", "applying"):
                raise TidyError("A folder cleanup is running.")
        d = self.undo_dir()
        files = sorted(d.glob("undo-*.json")) if d.is_dir() else []
        if not files:
            raise TidyError("There is nothing to undo.")
        self._need_quiet()
        data = json.loads(files[-1].read_text(encoding="utf-8"))
        root = Path(data.get("movies_dir") or self._root())     # where that cleanup ran, even if Settings changed
        if not root.is_dir():
            raise TidyError("The folder that was tidied is not available: %s" % root)
        for p in data.get("removed", []):
            if _inside(root, Path(p)):
                Path(p).mkdir(parents=True, exist_ok=True)
        restored, left, retry = 0, [], []
        for m in reversed(data["moves"]):
            src, dest = Path(m["to"]), Path(m["from"])
            if not (_inside(root, src) and _inside(root, dest)):
                continue
            if not src.is_file():
                left.append("%s is no longer there" % src.name)
                continue
            if dest.exists():
                left.append("%s: the original place is taken" % dest.name)
                retry.append(m)
                continue
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                try:
                    os.rename(str(src), str(dest))
                except OSError:
                    shutil.move(str(src), str(dest))
            except OSError as exc:
                left.append("%s: could not be moved back (%s)" % (src.name, exc.strerror or exc))
                retry.append(m)
                continue
            if dest.suffix.lower() in VIDEO_EXT:
                self.app.db.repoint_video(str(src), str(dest))
            restored += 1
        for c in sorted(data.get("created", []), key=len, reverse=True):
            try:
                if _inside(root, Path(c)):
                    Path(c).rmdir()
            except OSError:
                pass
        if retry:       # keep what can still be put back, so Undo can be tried again
            self._write_undo(root, list(reversed(retry)), data.get("created", []), [], files[-1])
        else:
            files[-1].rename(files[-1].with_suffix(".undone"))
        with self.lock:
            self.job = {"status": "undone", "message": "Put back %d files" % restored, "problems": left[:60], "files": restored, "finished_at": time.time(),
                        "total": 0, "done": 0, "movies": 0, "to_move": 0, "skipped": 0, "organized": 0, "moved": 0, "auto_apply": False, "error": "", "started_at": time.time()}
            self.plan = []
        return {"restored": restored, "problems": left}
