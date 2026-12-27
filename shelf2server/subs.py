"""English subtitle extraction for finished movies, producing `<video name>.en.srt` next to the video.

Pipeline (each program is run as a separate process with an argument list, never through a shell, so spaces,
brackets and parentheses in folder names such as `Beetlejuice (1988) [tmdbid-605]` need no quoting. The work files
use fixed names (sub.srt, sub.idx, sub.sub) inside a private temp folder, so the movie's name never reaches
vobsub2srt, which wants a bare base name without an extension):
  1. mkvmerge -J (or -i) lists the tracks, so we know the subtitle track ID and codec
  2. mkvextract tracks pulls that track out
  3. text subtitles (SubRip) are renamed to .en.srt; DVD pictures (VobSub .idx/.sub) are turned into text with
     vobsub2srt; when the file has no subtitle track at all, ccextractor tries the closed captions in the video
  4. temporary files are removed and the .en.srt is placed beside the video, which Jellyfin finds on its next scan
Nothing is ever overwritten: an existing .en.srt (for example one you made with Whisper) counts as done.
"""
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from .jellyfin import VIDEO_EXT, root_for
from .rip import find_tool

log = logging.getLogger("shelf2server.subs")
ENGLISH = {"eng", "en"}
TRACK_RE = re.compile(r"^Track ID (\d+): (\w+) \((.*)\)\s*$")
LANGS = (".en.srt", ".eng.srt")


class SubsError(Exception):
    pass


def parse_identify(lines):
    """`mkvmerge -i` lines -> [{id, type, codec, language, forced}]. This listing carries no language."""
    out = []
    for line in lines:
        m = TRACK_RE.match(line.strip())
        if m:
            out.append({"id": int(m.group(1)), "type": m.group(2), "codec": m.group(3), "language": "", "forced": False})
    return out


def parse_json(text):
    """`mkvmerge -J` output -> the same shape as parse_identify, with languages."""
    data = json.loads(text)
    out = []
    for t in data.get("tracks", []):
        p = t.get("properties", {})
        lang = (p.get("language_ietf") or p.get("language") or "").lower()
        out.append({"id": int(t["id"]), "type": t.get("type", ""), "codec": t.get("codec", ""),
                    "language": lang, "forced": bool(p.get("forced_track"))})
    return out


def kind_of(codec):
    c = (codec or "").lower()
    if "subrip" in c or "srt" in c or "utf-8" in c or "utf8" in c:
        return "srt"
    if "vobsub" in c:
        return "vobsub"
    return "other"


def pick_track(tracks):
    """Best English subtitle track: not forced, text before pictures. None when there is none."""
    subs = [t for t in tracks if t["type"] == "subtitles" and (t["language"] in ENGLISH or t["language"].startswith("en-"))]
    rank = {"srt": 0, "vobsub": 1, "other": 2}
    subs.sort(key=lambda t: (t["forced"], rank[kind_of(t["codec"])], t["id"]))
    return subs[0] if subs else None


def subs_path(video):
    return video.with_name(video.stem + ".en.srt")


def has_subs(video):
    return any(video.with_name(video.stem + s).is_file() for s in LANGS)


class SubsService:
    def __init__(self, app):
        self.app = app
        self.lock = threading.Lock()      # guards job / _proc / _cancel
        self.work = threading.Lock()      # one extraction at a time
        self.job = None
        self._proc = None
        self._cancel = False              # stops the extraction running now
        self._batch_cancel = False        # stops the batch, even between two movies
        self._current = None
        self._thread = None

    # -- tools -------------------------------------------------------------------
    def tools(self):
        c = self.app.config
        return {"mkvmerge": find_tool(c.get("mkvmerge_path"), "mkvmerge"),
                "mkvextract": find_tool(c.get("mkvextract_path"), "mkvextract"),
                "vobsub2srt": find_tool(c.get("vobsub2srt_path"), "vobsub2srt"),
                "ccextractor": find_tool(c.get("ccextractor_path"), "ccextractor")}

    def tools_public(self):
        t = self.tools()
        return {"mkvtoolnix": bool(t["mkvmerge"] and t["mkvextract"]), "vobsub2srt": bool(t["vobsub2srt"]),
                "ccextractor": bool(t["ccextractor"])}

    def available(self):
        t = self.tools()
        return bool(t["mkvmerge"] and t["mkvextract"])

    def status(self):
        with self.lock:
            job = dict(self.job) if self.job else None
        if job:
            job["problems"] = list(job["problems"])
        return {"tools": self.tools_public(), "auto": bool(self.app.config.get("subs_auto")), "job": job}

    # -- process control ----------------------------------------------------------------
    def cancel(self, disc_id=None):
        """Stop everything, or only the given movie's extraction."""
        with self.lock:
            if disc_id is not None and self._current != disc_id:
                return False
            self._cancel = True
            if disc_id is None:
                self._batch_cancel = True
            if self._proc:
                try:
                    self._proc.terminate()
                except OSError:
                    pass
            return bool(self.job and self.job["status"] == "running")

    def _check_cancel(self):
        if self._cancel:
            raise SubsError("Cancelled")

    def _exec(self, cmd, timeout):
        self._check_cancel()
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, text=True, errors="replace")
        except OSError as exc:
            raise SubsError("Could not run %s (%s)" % (os.path.basename(cmd[0]), exc.strerror or exc))
        with self.lock:
            self._proc = proc
        try:
            out, _ = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            raise SubsError("%s took too long and was stopped" % os.path.basename(cmd[0]))
        finally:
            with self.lock:
                self._proc = None
        self._check_cancel()
        return proc.returncode, out or ""

    # -- one movie -------------------------------------------------------------------------
    def video_for(self, disc):
        """The movie's video file: the recorded path, else the one video in its library folder."""
        rec = disc.get("video_path") or ""
        if rec and os.path.isfile(rec):
            return Path(rec)
        root = root_for(self.app.config, disc["kind"])
        if root and disc.get("folder"):
            d = Path(root) / disc["folder"]
            try:
                vids = [p for p in d.iterdir() if p.is_file() and p.suffix.lower() in VIDEO_EXT]
            except OSError:
                vids = []
            if len(vids) == 1:
                return vids[0]
        return None

    def _tracks(self, mkvmerge, video):
        rc, out = self._exec([mkvmerge, "-J", str(video)], 120)
        if rc in (0, 1) and out.lstrip().startswith("{"):
            try:
                return parse_json(out)
            except (ValueError, KeyError):
                pass
        rc, out = self._exec([mkvmerge, "-i", str(video)], 120)
        if rc not in (0, 1):
            raise SubsError("mkvmerge could not read the video: %s" % (out.strip().splitlines() or ["no output"])[-1][:200])
        return parse_identify(out.splitlines())

    def extract(self, video):
        """Make <video>.en.srt. Returns ('done'|'none'|'failed', note, path). Never overwrites."""
        t = self.tools()
        dest = subs_path(video)
        if has_subs(video):
            return "done", "An English .srt was already next to the video.", str(dest)
        if not (t["mkvmerge"] and t["mkvextract"]):
            return "failed", "MKVToolNix (mkvmerge and mkvextract) was not found. Install it or set its path in Settings.", ""
        if video.suffix.lower() != ".mkv":
            return "none", "Subtitles can only be pulled out of MKV files, and this video is %s." % video.suffix.lower(), ""
        staging = self.app.rip._staging_root()
        staging.mkdir(parents=True, exist_ok=True)
        tmp = Path(tempfile.mkdtemp(prefix="subs-", dir=str(staging)))
        try:
            return self._extract(t, video, dest, tmp)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def _extract(self, t, video, dest, tmp):
        tracks = self._tracks(t["mkvmerge"], video)
        track = pick_track(tracks)
        got = None
        if track is None:
            any_sub = any(x["type"] == "subtitles" for x in tracks)
            got = self._captions(t, video, tmp)
            if not got:
                return "none", ("The video has subtitle tracks, but none are English." if any_sub
                                else "The video has no subtitle track" + ("" if t["ccextractor"] else " (install ccextractor to try closed captions)") + "."), ""
        elif track["forced"]:
            return "none", "The only English subtitle track is a forced one (foreign-language lines), so it was not used.", ""
        else:
            kind = kind_of(track["codec"])
            if kind == "srt":
                out = tmp / "sub.srt"
                rc, text = self._exec([t["mkvextract"], str(video), "tracks", "%d:%s" % (track["id"], out)], 600)
                if rc not in (0, 1) or not out.is_file() or not out.stat().st_size:
                    raise SubsError("mkvextract could not extract the subtitle track: %s" % (text.strip().splitlines() or ["no output"])[-1][:200])
                got = out
            elif kind == "vobsub":
                if not t["vobsub2srt"]:
                    return "none", "The English subtitles are DVD pictures. Install vobsub2srt to turn them into text.", ""
                base = tmp / "sub"        # vobsub2srt takes this base name; mkvextract writes sub.idx and sub.sub
                rc, text = self._exec([t["mkvextract"], str(video), "tracks", "%d:%s" % (track["id"], base.with_suffix(".idx"))], 900)
                if rc not in (0, 1) or not (tmp / "sub.idx").is_file() or not (tmp / "sub.sub").is_file():
                    raise SubsError("mkvextract could not extract the DVD subtitles: %s" % (text.strip().splitlines() or ["no output"])[-1][:200])
                # One track was extracted, so there is a single language and no --lang is needed; tell tesseract it is English.
                rc, text = self._exec([t["vobsub2srt"], "--tesseract-lang", "eng", str(base)], 7200)
                if rc != 0 or not (tmp / "sub.srt").is_file():
                    rc, text = self._exec([t["vobsub2srt"], str(base)], 7200)
                if rc != 0 or not (tmp / "sub.srt").is_file() or not (tmp / "sub.srt").stat().st_size:
                    raise SubsError("vobsub2srt could not read the subtitle pictures: %s" % (text.strip().splitlines() or ["no output"])[-1][:200])
                got = tmp / "sub.srt"
            else:
                return "none", "The English subtitles are in a format this app cannot convert (%s)." % (track["codec"] or "unknown"), ""
        self._check_cancel()
        part = dest.with_name(dest.name + ".part")
        shutil.move(str(got), str(part))
        os.replace(part, dest)
        return "done", "Added " + dest.name + ".", str(dest)

    def _captions(self, t, video, tmp):
        if not t["ccextractor"]:
            return None
        out = tmp / "cc.srt"
        try:
            self._exec([t["ccextractor"], str(video), "-out=srt", "-o", str(out)], 1800)
        except SubsError as exc:
            if str(exc) == "Cancelled":
                raise
            return None
        return out if out.is_file() and out.stat().st_size > 20 else None

    # -- one disc / batches ----------------------------------------------------------------------
    def run_for_disc(self, disc_id, video=None, batch=False, stop=None):
        """Extract for one disc and record the result. Never raises; returns (state, note)."""
        disc = self.app.db.get_disc(disc_id)
        if not disc:
            return "failed", "Movie not found"
        with self.work:
            with self.lock:
                self._cancel = bool((batch and self._batch_cancel) or (stop and stop()))
                self._current = disc_id
            try:
                path = Path(video) if video else self.video_for(disc)
                if not path:
                    state, note = "none", "No video file was found for this movie in your library folder."
                else:
                    state, note, _ = self.extract(path)
                    if path and str(path) != (disc.get("video_path") or ""):
                        self.app.db.set_video_path(disc_id, str(path))
            except SubsError as exc:
                state, note = "failed", str(exc)
            except Exception as exc:                      # a bad file must never stop the pipeline
                log.exception("subtitle extraction failed")
                state, note = "failed", "Unexpected error: %s" % exc
        with self.lock:
            self._current = None
        self.app.db.mark_subs(disc_id, state == "done", note)
        return state, note

    def start(self, disc_ids=None):
        """Run in the background for the given discs, or for every movie still waiting for subtitles."""
        if not self.available():
            raise SubsError("MKVToolNix (mkvmerge and mkvextract) was not found. Install it or set its path in Settings.")
        if self.app.tidy.active():
            raise SubsError("Wait for the folder cleanup to finish first.")
        with self.lock:
            if self.job and self.job["status"] == "running":
                raise SubsError("Subtitle extraction is already running")
            ids = list(disc_ids) if disc_ids else [d["id"] for d in self.app.db.waiting_for_subs()]
            if not ids:
                raise SubsError("No movies are waiting for subtitles")
            self.job = {"status": "running", "total": len(ids), "index": 0, "current": "", "added": 0, "none": 0,
                        "failed": 0, "problems": [], "started_at": time.time(), "finished_at": None,
                        "started_by": self.app.current_username()}
            self._batch_cancel = False
            self._thread = threading.Thread(target=self._run, args=(ids,), name="subs", daemon=True)
            self._thread.start()
        return self.status()

    def _run(self, ids):
        try:
            for n, i in enumerate(ids, 1):
                disc = self.app.db.get_disc(i)
                if not disc:
                    continue
                with self.lock:
                    if self._batch_cancel:
                        self.job["status"] = "cancelled"
                        break
                    self.job.update(index=n, current=disc["title"])
                state, note = self.run_for_disc(i, batch=True)
                with self.lock:
                    if self._batch_cancel and state == "failed" and note == "Cancelled":
                        self.job["status"] = "cancelled"
                        break
                    if state == "done":
                        self.job["added"] += 1
                    else:
                        self.job["none" if state == "none" else "failed"] += 1
                        if len(self.job["problems"]) < 60:
                            self.job["problems"].append("%s: %s" % (disc["title"], note))
        finally:
            with self.lock:
                if self.job["status"] == "running":
                    self.job["status"] = "done"
                self.job["finished_at"] = time.time()
                self.job["current"] = ""
                done = dict(self.job)
            done["message"] = "%d added, %d without, %d failed" % (done["added"], done["none"], done["failed"])
            self.app.record_job("subs", done)

    def wait(self, timeout=60):
        t = self._thread
        if t:
            t.join(timeout)
