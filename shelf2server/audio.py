"""Audio normalization: adds a second, level-matched audio track to a finished movie with FFmpeg.

The filter chain, in this order, applied to a copy of the movie's main audio track:
  aformat      mix down to stereo first, so the loudness is measured on what a TV or phone actually plays
  dynaudnorm   Dynamic Audio Normalizer: lifts quiet dialogue and tames sudden loud scenes inside the movie
  loudnorm     EBU R128 loudness normalization to -16 LUFS, so every movie starts at the same volume
  aresample    back to 48 kHz (loudnorm works at a higher internal rate)
The result is AAC stereo at 192 kbps, which iPhones, iPads, Apple TV and the common smart-TV apps play directly,
so Jellyfin does not have to transcode it. The video, the original audio, subtitles, chapters and attachments are
copied untouched; the new track is added last, labelled "Normalized (-16 LUFS)", and is NOT the default track, so
nothing changes until you pick it in the player. The file is rewritten beside itself as `<name>.part` and swapped in
only after ffprobe confirms the new track is there. FFmpeg and ffprobe are run with argument lists, never a shell.
"""
import json
import logging
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

from .rip import find_tool
from .subs import SubsService

log = logging.getLogger("shelf2server.audio")
TRACK_TITLE = "Normalized (-16 LUFS)"
CHAIN = "aformat=channel_layouts=stereo,dynaudnorm,loudnorm=I=-16:TP=-1.5:LRA=11,aresample=48000"
BITRATE = "192k"


class AudioError(Exception):
    pass


def parse_probe(text):
    """`ffprobe -of json` output -> [{index, codec, channels, language, title, default}] for the audio streams."""
    data = json.loads(text)
    out = []
    for s in data.get("streams", []):
        tags = s.get("tags") or {}
        out.append({"index": s.get("index"), "codec": s.get("codec_name") or "", "channels": s.get("channels") or 0,
                    "language": tags.get("language") or tags.get("LANGUAGE") or "", "title": tags.get("title") or tags.get("TITLE") or "",
                    "default": bool((s.get("disposition") or {}).get("default"))})
    return out


def is_normalized(streams):
    return any(s["title"].startswith("Normalized") for s in streams)


def pick_source(streams):
    """Position (among the audio streams) of the track to copy: the default one, else the first."""
    for n, s in enumerate(streams):
        if s["default"]:
            return n
    return 0


def build_command(ffmpeg, video, out, streams):
    """The ffmpeg argument list. The new track is output audio stream number len(streams)."""
    src = pick_source(streams)
    n = len(streams)
    cmd = [ffmpeg, "-nostdin", "-hide_banner", "-y", "-i", str(video), "-map", "0", "-map", "0:a:%d" % src, "-c", "copy",
           "-c:a:%d" % n, "aac", "-b:a:%d" % n, BITRATE, "-filter:a:%d" % n, CHAIN,
           "-metadata:s:a:%d" % n, "title=" + TRACK_TITLE, "-disposition:a:%d" % n, "0"]
    if streams[src]["language"]:
        cmd += ["-metadata:s:a:%d" % n, "language=" + streams[src]["language"]]
    return cmd + ["-f", "matroska", str(out)]


class AudioService:
    def __init__(self, app):
        self.app = app
        self.lock = threading.Lock()
        self.work = threading.Lock()      # one movie at a time: it is CPU and disk heavy
        self.job = None
        self._proc = None
        self._cancel = False
        self._batch_cancel = False
        self._thread = None

    # -- tools -------------------------------------------------------------------
    def enabled(self):
        return bool(self.app.config.get("audio_norm_enabled"))

    def tools(self):
        ff = find_tool(self.app.config.get("ffmpeg_path"), "ffmpeg")
        probe = find_tool("", "ffprobe", first_dirs=[os.path.dirname(ff)]) if ff else None     # ffprobe sits beside ffmpeg
        return {"ffmpeg": ff, "ffprobe": probe}

    def available(self):
        t = self.tools()
        return bool(t["ffmpeg"] and t["ffprobe"])

    def tools_public(self):
        return {"ffmpeg": self.available(), "audio_norm": self.enabled()}

    def status(self):
        with self.lock:
            job = dict(self.job) if self.job else None
        if job:
            job["problems"] = list(job["problems"])
        return {"tools": self.tools_public(), "job": job}

    def _need(self):
        if not self.enabled():
            raise AudioError("Audio normalization is turned off in Settings.")
        if not self.available():
            raise AudioError("FFmpeg (ffmpeg and ffprobe) was not found. Install it or set its path in Settings.")

    # -- process control -------------------------------------------------------------
    def cancel(self):
        with self.lock:
            self._cancel = True
            self._batch_cancel = True
            if self._proc:
                try:
                    self._proc.terminate()
                except OSError:
                    pass
            return bool(self.job and self.job["status"] == "running")

    def _exec(self, cmd, timeout):
        if self._cancel:
            raise AudioError("Cancelled")
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, text=True, errors="replace")
        except OSError as exc:
            raise AudioError("Could not run %s (%s)" % (os.path.basename(cmd[0]), exc.strerror or exc))
        with self.lock:
            self._proc = proc
        try:
            out, _ = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            raise AudioError("%s took too long and was stopped" % os.path.basename(cmd[0]))
        finally:
            with self.lock:
                self._proc = None
        if self._cancel:
            raise AudioError("Cancelled")
        return proc.returncode, out or ""

    # -- one movie -------------------------------------------------------------------------
    def video_for(self, disc):
        return SubsService.video_for(self, disc)       # same rule: recorded path, else the one video in its folder

    def _probe(self, ffprobe, video):
        rc, out = self._exec([ffprobe, "-v", "error", "-select_streams", "a", "-show_entries",
                              "stream=index,codec_name,channels:stream_tags=title,language:stream_disposition=default",
                              "-of", "json", str(video)], 120)
        if rc != 0:
            raise AudioError("ffprobe could not read the video: %s" % (out.strip().splitlines() or ["no output"])[-1][:200])
        try:
            return parse_probe(out)
        except (ValueError, AttributeError):
            raise AudioError("ffprobe gave an answer that could not be read")

    def normalize(self, video):
        """Returns ('done'|'none'|'failed', note). Replaces the file only when the new track checks out."""
        t = self.tools()
        if not (t["ffmpeg"] and t["ffprobe"]):
            return "failed", "FFmpeg (ffmpeg and ffprobe) was not found. Install it or set its path in Settings."
        if video.suffix.lower() != ".mkv":
            return "none", "Only MKV files are supported, and this video is %s." % video.suffix.lower()
        streams = self._probe(t["ffprobe"], video)
        if not streams:
            return "none", "This video has no audio track."
        if is_normalized(streams):
            return "done", "This file already has a normalized track."
        before = video.stat()
        size = before.st_size
        free = shutil.disk_usage(str(video.parent)).free
        if free < size * 1.1 + 50_000_000:
            return "failed", "Not enough free space beside the movie: it needs about %d MB." % ((size * 1.1) // 1_000_000)
        part = video.with_name(video.name + ".part")
        try:
            rc, out = self._exec(build_command(t["ffmpeg"], video, part, streams), 6 * 3600)
            if rc != 0 or not part.is_file() or part.stat().st_size == 0:
                raise AudioError("FFmpeg failed: %s" % (out.strip().splitlines() or ["no output"])[-1][:300])
            after = self._probe(t["ffprobe"], part)
            if len(after) != len(streams) + 1 or not is_normalized(after):
                raise AudioError("The new file did not contain the normalized track, so your original was left alone.")
            now = video.stat() if video.is_file() else None
            if not now or (now.st_size, now.st_mtime_ns) != (before.st_size, before.st_mtime_ns):
                raise AudioError("The movie was moved or changed while this ran, so it was left alone.")
            os.replace(str(part), str(video))
        finally:
            try:
                part.unlink()
            except OSError:
                pass
        return "done", "Added a stereo AAC track normalized to -16 LUFS. Pick it in the player's audio menu."

    def run_for_disc(self, disc_id, batch=False):
        """Never raises; returns (state, note) and records it."""
        disc = self.app.db.get_disc(disc_id)
        if not disc:
            return "failed", "Movie not found"
        with self.work:
            with self.lock:
                self._cancel = batch and self._batch_cancel
            try:
                self._need()
                path = self.video_for(disc)
                if not path:
                    state, note = "none", "No video file was found for this movie in your library folder."
                else:
                    state, note = self.normalize(path)
                    if str(path) != (disc.get("video_path") or ""):
                        self.app.db.set_video_path(disc_id, str(path))
            except AudioError as exc:
                state, note = "failed", str(exc)
            except Exception as exc:
                log.exception("audio normalization failed")
                state, note = "failed", "Unexpected error: %s" % exc
        if not (state == "failed" and note == "Cancelled"):
            self.app.db.mark_norm(disc_id, state == "done", note)
        return state, note

    def start(self, disc_ids=None):
        self._need()
        if self.app.tidy.active():
            raise AudioError("Wait for the folder cleanup to finish first.")
        with self.lock:
            if self.job and self.job["status"] == "running":
                raise AudioError("Audio normalization is already running")
            ids = list(disc_ids) if disc_ids else [d["id"] for d in self.app.db.waiting_for_norm()]
            if not ids:
                raise AudioError("No converted movies are waiting for audio normalization")
            self.job = {"status": "running", "total": len(ids), "index": 0, "current": "", "added": 0, "none": 0, "failed": 0,
                        "problems": [], "started_at": time.time(), "finished_at": None, "started_by": self.app.current_username()}
            self._batch_cancel = False
            self._thread = threading.Thread(target=self._run, args=(ids,), name="audio", daemon=True)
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
            self.app.record_job("audio", done)

    def wait(self, timeout=60):
        t = self._thread
        if t:
            t.join(timeout)
