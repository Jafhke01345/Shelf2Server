"""Optional, supervised AI video restoration for DVD, Blu-ray and UHD sources.

The service is deliberately separate from optical ripping and HandBrake. It never
modifies its source, uses per-job scratch space, validates tools and output, and
publishes via an atomic rename only after ffprobe succeeds.
"""
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path

from . import encoders
from . import autoprofile
from .rip import find_tool

log = logging.getLogger("shelf2server.restoration")
ACTIVE = ("starting", "probing", "preparing", "upscaling", "encoding", "validating", "cancelling")
VIDEO_TYPES = (".mkv", ".mp4", ".m4v", ".mov", ".ts", ".m2ts")
PROFILES = {
    "auto": {"label": "Auto · pick for me", "source": "any", "model": "", "scale": 1},
    "dvd_live_action": {"label": "DVD · Live action", "source": "dvd", "model": "realesrgan-plus", "scale": 4, "native": True},
    # Much lighter network than realesrgan-plus. Needs a Video2X newer than 6.4.0.
    "dvd_live_action_fast": {"label": "DVD · Live action (fast)", "source": "dvd", "model": "realesr-generalv3", "scale": 4, "native": True},
    "dvd_animation": {"label": "DVD · Animation", "source": "dvd", "model": "realesr-animevideov3", "scale": 2, "native": True},
    "bluray_live_action": {"label": "Blu-ray · Live action", "source": "bluray", "model": "realesrgan-plus", "scale": 4},
    "bluray_animation": {"label": "Blu-ray · Animation", "source": "bluray", "model": "realesr-animevideov3", "scale": 2},
    "uhd_live_action": {"label": "UHD Blu-ray · Live action", "source": "uhd", "model": "", "scale": 1},
    "uhd_animation": {"label": "UHD Blu-ray · Animation", "source": "uhd", "model": "", "scale": 1},
    "conservative": {"label": "Conservative · No AI upscale", "source": "any", "model": "", "scale": 1},
}


class RestorationError(Exception):
    pass


def _inside(path, root):
    try:
        Path(path).resolve().relative_to(root)
        return True
    except (OSError, ValueError, RuntimeError):
        return False


def _video2x_progress(text):
    """(percent, time left) from Video2X's last "frame=12/300 (4.00%); ...; remaining=00:01:05" line."""
    found = re.findall(r"frame=\d+/\d+ \((\d+(?:\.\d+)?)%\)[^\r\n]*?remaining=(\d+:\d\d:\d\d)", text)
    return (min(100.0, float(found[-1][0])), found[-1][1]) if found else None


def _without_gpu_dump(text):
    """Video2X prints a block of "[0 GPU name] ..." capability lines that bury the real error."""
    kept = "\n".join(line for line in text.splitlines() if not re.match(r"\[\d+ [^\]]+\]", line))
    return kept.strip() or "it stopped without an error message"


def _drain(pipe, tail, on_output):
    """Read a pipe as it fills, keeping only the end: a days-long job prints a progress line 10 times a second."""
    for chunk in iter(lambda: pipe.buffer.read1(4096), b""):
        tail[:] = (tail + chunk)[-4000:]
        if on_output:
            on_output(tail.decode("utf-8", "replace"))
    pipe.close()


def _run(args, timeout=30, cancel_event=None, process_callback=None, on_output=None, report=False):
    """Run an argv command with bounded polling so long GPU/FFmpeg stages can be cancelled."""
    try:
        p = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, errors="replace", stdin=subprocess.DEVNULL)
    except OSError as exc:
        raise RestorationError("Could not run %s: %s" % (args[0], exc))
    if process_callback:
        process_callback(p)
    readers, tails = [], (bytearray(), bytearray())
    if on_output:
        for pipe, tail, callback in ((p.stdout, tails[0], on_output), (p.stderr, tails[1], None)):
            readers.append(threading.Thread(target=_drain, args=(pipe, tail, callback), daemon=True))
            readers[-1].start()
        p.stdout = p.stderr = None                  # communicate() below now only waits for the exit
    deadline = time.monotonic() + timeout
    try:
        while True:
            if cancel_event and cancel_event.is_set():
                try:
                    p.terminate()
                except ProcessLookupError:
                    pass
                try:
                    out, err = p.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    p.kill()
                    out, err = p.communicate()
                raise RestorationError("Restoration cancelled")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                p.kill()
                p.communicate()
                raise RestorationError("%s timed out after %d seconds" % (Path(args[0]).name, timeout))
            try:
                out, err = p.communicate(timeout=min(1, remaining))
                break
            except subprocess.TimeoutExpired:
                continue
        if readers:
            for reader in readers:
                reader.join(5)
            out, err = (bytes(t).decode("utf-8", "replace") for t in tails)
        if p.returncode:
            raise RestorationError("%s failed: %s" % (Path(args[0]).name, _without_gpu_dump(err or out)[-1200:]))
        return err if report else out           # some FFmpeg filters report on stderr
    finally:
        if process_callback:
            process_callback(None)


def probe_media(path, ffprobe="ffprobe"):
    raw = _run([ffprobe, "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)])
    try:
        data = json.loads(raw)
    except ValueError:
        raise RestorationError("ffprobe returned invalid media information")
    video = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), None)
    if not video:
        raise RestorationError("The selected file has no video stream")
    def ratio(value):
        try:
            a, b = value.split("/", 1)
            return float(a) / float(b) if float(b) else 0
        except (ValueError, AttributeError, ZeroDivisionError):
            return 0
    rate = ratio(video.get("avg_frame_rate") or video.get("r_frame_rate"))
    return {"width": int(video.get("width") or 0), "height": int(video.get("height") or 0),
            "frame_rate": rate, "field_order": video.get("field_order") or "unknown",
            "codec": video.get("codec_name") or "", "duration": float((data.get("format") or {}).get("duration") or 0),
            "streams": len(data.get("streams", []))}


def _is_interlaced(info):
    return info.get("field_order") in ("tt", "bb", "tb", "bt")


def _is_telecine_candidate(info):
    # A candidate only: field order and nominal fps cannot prove 3:2 cadence.
    return info["height"] <= 576 and 28 <= info["frame_rate"] <= 31 and info["field_order"] not in ("progressive", "unknown")


def _nvidia_gpu_index(output):
    """Return the first enumerated NVIDIA Vulkan device index, if one is listed."""
    for line in str(output or "").splitlines():
        match = re.match(r"^\s*(\d+)\.\s*(.+)$", line)
        if match and "nvidia" in match.group(2).lower():
            return match.group(1)
    return None


def _video2x_devices(output):
    """Parse Video2X's numbered Vulkan device listing without assuming a GPU vendor."""
    devices = []
    for line in str(output or "").splitlines():
        match = re.match(r"^\s*(\d+)\.\s*(.+?)\s*$", line)
        if match:
            name = match.group(2)
            lower = name.lower()
            vendor = "NVIDIA" if "nvidia" in lower else "AMD" if any(x in lower for x in ("amd", "radeon")) else "Intel" if "intel" in lower else "Other"
            devices.append({"index": match.group(1), "name": name, "vendor": vendor})
    return devices


def _is_nvenc_error(message):
    """Recognize common FFmpeg hardware encoder start-up failures (NVENC, Quick Sync, AMF, VideoToolbox)."""
    value = str(message or "").lower()
    return any(token in value for token in (
        "nvenc", "libnvidia-encode", "no capable devices found",
        "cannot load libnvidia-encode", "nvidia encode",
        "_qsv", "mfx session", "_amf", "amfrt", "_videotoolbox",
    ))


class RestorationService:
    """One supervised restoration at a time. Others wait in a queue kept on disk, together with the one running,
    so closing the app or losing power does not lose them: they start again, from the beginning, next time."""
    def __init__(self, app):
        self.app = app
        self.lock = threading.RLock()
        self.job = None
        self.history = []
        self.picked = set()          # chosen in the desktop's file window, so allowed outside the Movies folder
        self._thread = None
        self._proc = None
        self._cancel = threading.Event()
        self._device_cache = {"checked_at": 0, "devices": [], "error": ""}
        self.work_root = Path(app.data_dir) / "restoration"
        self.work_root.mkdir(parents=True, exist_ok=True)
        self.queue_file = Path(app.data_dir) / "restore-queue.json"
        self.queue_note = ""
        self._closing = False
        self._running = None            # the queue entry being worked on, saved until it is over
        self._queue = self._load_queue()

    def tools(self):
        config = getattr(self.app, "config", None)
        ffmpeg = find_tool(config.get("ffmpeg_path") if config else "", "ffmpeg")
        probe = find_tool("", "ffprobe", first_dirs=[os.path.dirname(ffmpeg)]) if ffmpeg else None
        return {"ffmpeg": ffmpeg, "ffprobe": probe, "video2x": find_tool("", "video2x")}

    def devices(self, refresh=False):
        """Return cached Video2X Vulkan devices; discovery is explicit or at most once per minute."""
        now = time.time()
        if refresh or now - self._device_cache["checked_at"] > 60:
            devices, error = [], ""
            video2x = self.tools()["video2x"]
            if video2x:
                try:
                    devices = _video2x_devices(_run([video2x, "--list-devices"], timeout=30))
                except RestorationError as exc:
                    error = str(exc)
            else:
                error = "Video2X is not installed"
            self._device_cache = {"checked_at": now, "devices": devices, "error": error}
        return {"gpus": list(self._device_cache["devices"]), "error": self._device_cache["error"],
                "checked_at": self._device_cache["checked_at"]}

    def status(self):
        # Never start a program while holding the lock or from a status poll: the last known device list is enough.
        cache = self._device_cache
        devices = {"gpus": list(cache["devices"]), "error": cache["error"], "checked_at": cache["checked_at"]}
        with self.lock:
            job = dict(self.job) if self.job else None
            if job and job.get("started_at"):
                # Expose live elapsed time even when Video2X cannot report a reliable percentage.
                ended = job.get("finished_at") or time.time()
                job["elapsed_seconds"] = max(0, int(ended - job["started_at"]))
            config = getattr(self.app, "config", None)
            hardware = {"gpu": config.get("restoration_gpu") if config else "auto",
                        "encoder": config.get("restoration_encoder") if config else "auto"}
            queue = [{"id": q["id"], "name": Path(q["source"]).name, "profile": q["profile"]} for q in self._queue]
            return {"tools": self.tools(), "profiles": PROFILES, "devices": devices, "queue": queue,
                    "queue_note": self.queue_note,
                    "hardware": hardware, "job": job,
                    "history": [dict(x) for x in self.history[-10:]][::-1]}

    def _library_root(self):
        from .jellyfin import root_for
        try:
            return root_for(self.app.config, "movie").resolve()
        except Exception as exc:
            raise RestorationError(str(exc))

    def _roots(self):
        """The Movies folder, then the TV folder when there is one."""
        from .jellyfin import ExportError, root_for
        roots = []
        for kind, label in (("movie", ""), ("tv", "TV: ")):
            try:
                roots.append((root_for(self.app.config, kind).resolve(), label))
            except ExportError:
                continue
        return roots

    def library(self, limit=5000):
        """Every video Jellyfin reads, for the picker, and the folders that hold them."""
        self._library_root()            # say so when there is no Movies folder
        found, folders, truncated = [], {}, False
        for root, label in self._roots():
            for path in self._videos(root):
                if len(found) >= limit:
                    truncated = True
                    break
                name = label + path.relative_to(root).as_posix()
                found.append({"path": str(path), "label": name})
                parent = path.parent
                while parent != root:
                    folders[str(parent)] = label + parent.relative_to(root).as_posix()
                    parent = parent.parent
        found.sort(key=lambda f: f["label"].lower())
        return {"files": found, "truncated": truncated,
                "folders": sorted(({"path": p, "label": n} for p, n in folders.items()), key=lambda f: f["label"].lower())}

    def _videos(self, root):
        for folder, dirs, names in os.walk(str(root)):
            dirs[:] = sorted(d for d in dirs if not d.startswith("."))
            for name in sorted(names):
                path = Path(folder) / name
                if name.startswith(".") or path.suffix.lower() not in VIDEO_TYPES or not _inside(path, root):
                    continue
                yield path

    def add_folder(self, folder, profile="auto", deinterlace="auto"):
        """Queue every video in a folder (a season, or a whole series) that has no restored copy yet."""
        try:
            folder = Path(str(folder)).resolve()
        except (OSError, ValueError, RuntimeError):
            raise RestorationError("That folder path is not valid")
        if not folder.is_dir() or not any(_inside(folder, root) and folder != root for root, _ in self._roots()):
            raise RestorationError("Choose a folder inside your Movies or TV folder")
        added, skipped = 0, []
        videos = [p for p in self._videos(folder)
                  if not p.stem.endswith(" - Restored") and not p.with_name(p.stem + " - Restored.mkv").exists()]
        if len(videos) > 200:
            raise RestorationError("That folder has %d videos. Choose one season at a time." % len(videos))
        for path in videos:
            try:
                self.add(str(path), profile, deinterlace)
                added += 1
            except RestorationError as exc:
                skipped.append("%s: %s" % (path.name, exc))
        if not added:
            raise RestorationError(skipped[0] if skipped else "Nothing there needs upscaling")
        return {"added": added, "skipped": skipped[:20]}

    def browse(self, rel=""):
        """One folder of the Movies library. Nothing outside it can be listed."""
        root = self._library_root()
        here = root / str(rel or "")
        if not _inside(here, root) or not here.is_dir():
            raise RestorationError("That folder is not inside the Movies library")
        here = here.resolve()
        folders, files = [], []
        try:
            entries = sorted(here.iterdir(), key=lambda p: p.name.lower())
        except OSError as exc:
            raise RestorationError("Could not open that folder: %s" % (exc.strerror or exc))
        for p in entries:
            if p.name.startswith(".") or not _inside(p, root):
                continue
            if p.is_dir():
                folders.append({"name": p.name, "dir": p.resolve().relative_to(root).as_posix()})
            elif p.suffix.lower() in VIDEO_TYPES:
                files.append({"name": p.name, "path": str(p)})
        name = "" if here == root else here.relative_to(root).as_posix()
        return {"dir": name, "path": str(here), "parent": None if not name else "/".join(name.split("/")[:-1]),
                "folders": folders, "files": files}

    def _check(self, source, profile, deinterlace, output):
        """Everything that can be refused before any work starts. Returns (source, destination)."""
        if profile not in PROFILES:
            raise RestorationError("Choose a supported restoration profile")
        if deinterlace not in ("auto", "off", "force", "film"):
            raise RestorationError("Choose a supported interlacing option")
        tidy = getattr(self.app, "tidy", None)
        if tidy and tidy.active():
            raise RestorationError("Wait for the folder cleanup to finish first")
        tools = self.tools()
        if not tools["ffmpeg"] or not tools["ffprobe"]:
            raise RestorationError("FFmpeg and ffprobe are required for restoration")
        spec = PROFILES[profile]
        if spec["model"] and not tools["video2x"]:
            raise RestorationError("Video2X is not installed; install it or choose Conservative")
        try:
            source = Path(source).expanduser().resolve()
            output = Path(output).expanduser().resolve() if output else None
        except (OSError, ValueError, RuntimeError):
            raise RestorationError("That file path is not valid")
        if not source.is_file() or source.suffix.lower() not in VIDEO_TYPES:
            raise RestorationError("Choose an existing supported video file")
        # Keep arbitrary paths out of this API: a file must be in the movie library, or have been picked by
        # someone at this computer in its own file window.
        roots = [root for root, _ in self._roots()]

        def in_library(path):
            return any(_inside(path, root) for root in roots)
        if str(source) not in self.picked and not in_library(source):
            raise RestorationError("Choose a movie from your Movies folder, or use Browse")
        # "Name - Label" is how Jellyfin recognises another version of the same movie.
        dest = output or source.with_name(source.stem + " - Restored.mkv")
        if dest.suffix.lower() != ".mkv":
            raise RestorationError("The output file name must end in .mkv")
        if not dest.parent.is_dir():
            raise RestorationError("The output folder does not exist")
        if dest == source or dest.exists():
            raise RestorationError("Output already exists; choose a new output name")
        beside = str(source) in self.picked and dest.parent == source.parent
        if not (beside or str(dest.parent) in self.picked or in_library(dest)):
            raise RestorationError("Save inside your Movies folder, or use Choose folder")
        return source, dest

    def _busy(self):
        """Call with self.lock held. The finishing worker itself does not count: it starts the next one."""
        thread = self._thread
        return bool((thread and thread.is_alive() and thread is not threading.current_thread())
                    or (self.job and self.job.get("status") in ACTIVE))

    def _launch(self, entry):
        """Call with self.lock held, after _check."""
        spec = PROFILES[entry["profile"]]
        if spec["model"] and getattr(self.app, "ai", None):
            self.app.ai.unload()                    # give the upscale the whole graphics card
        self._cancel.clear()
        # Keep the scratch files of the latest failure only; older ones can fill the disk.
        for old in sorted(self.work_root.glob("job-*"), key=lambda p: p.stat().st_mtime)[:-1]:
            shutil.rmtree(old, ignore_errors=True)
        job_id = uuid.uuid4().hex
        self._running = dict(entry, job=job_id)
        self._save_queue()
        self.job = {"id": job_id, "status": "starting", "stage": "queued", "percent": 0,
                    "source": entry["source"], "output": entry["output"], "profile": entry["profile"],
                    "message": "Preparing restoration", "started_at": time.time()}
        self._thread = threading.Thread(target=self._work, args=(dict(self.job), spec, entry["deinterlace"]),
                                        name="restoration-" + job_id[:8], daemon=True)
        self._thread.start()
        return dict(self.job)

    def _entry(self, source, dest, profile, deinterlace):
        return {"id": uuid.uuid4().hex, "source": str(source), "output": str(dest), "profile": profile,
                "deinterlace": deinterlace, "attempts": 0,
                "picked": [p for p in (str(source), str(dest.parent)) if p in self.picked]}

    def start(self, source, profile="auto", deinterlace="auto", output=None):
        """Start now, or refuse if something is already running."""
        source, dest = self._check(source, profile, deinterlace, output)
        with self.lock:
            if self._busy():
                raise RestorationError("A restoration job is already running or stopping")
            return self._launch(self._entry(source, dest, profile, deinterlace))

    def add(self, source, profile="auto", deinterlace="auto", output=None):
        """Start now, or wait in line behind what is running. Returns the job, or None when it was queued."""
        source, dest = self._check(source, profile, deinterlace, output)
        with self.lock:
            if any(e and e["output"] == str(dest) for e in self._queue + [self._running if self._busy() else None]):
                raise RestorationError("That is already in the queue; choose a new output name")
            entry = self._entry(source, dest, profile, deinterlace)
            if not self._busy() and not self._queue:
                return self._launch(entry)
            self._queue.append(entry)
            self._save_queue()
        self.pump()
        return None

    def remove(self, entry_id=None):
        """Take one waiting movie out of the queue, or all of them. The running one is cancelled separately."""
        with self.lock:
            self._queue = [q for q in self._queue if entry_id is not None and q["id"] != entry_id]
            self._save_queue()

    def pump(self):
        """Start the next queued movie if nothing is running."""
        while not (self._closing or self.app.stopping.is_set()):
            tidy = getattr(self.app, "tidy", None)
            with self.lock:
                if not self._queue or self._busy() or (tidy and tidy.active()):
                    return
                tools = self.tools()
                if not (tools["ffmpeg"] and tools["ffprobe"]):
                    self.queue_note = "The queue is waiting: FFmpeg and ffprobe were not found"
                    return
                entry = self._queue.pop(0)
                self.picked.update(entry.get("picked") or [])
                try:
                    self._check(entry["source"], entry["profile"], entry["deinterlace"], entry["output"])
                    self._launch(entry)
                    return
                except RestorationError as exc:
                    self.queue_note = "Skipped %s: %s" % (Path(entry["source"]).name, exc)
                    log.warning(self.queue_note)
                    self._save_queue()

    def _load_queue(self):
        """The saved queue, with whatever was interrupted back at the front."""
        try:
            data = json.loads(self.queue_file.read_text(encoding="utf-8"))
            running, waiting = data.get("running"), data.get("queue") or []
        except (OSError, ValueError, AttributeError):
            return []

        def valid(q):
            return (isinstance(q, dict) and q.get("profile") in PROFILES
                    and all(isinstance(q.get(k), str) for k in ("id", "source", "output", "deinterlace")))
        queue = [q for q in waiting if valid(q)]
        if valid(running):
            name = Path(running["source"]).name
            # What the interrupted run left behind is of no use: it starts over.
            shutil.rmtree(self.work_root / ("job-%s" % running.pop("job", "")), ignore_errors=True)
            try:
                Path(running["output"] + ".part").unlink()
            except OSError:
                pass
            running["attempts"] = int(running.get("attempts") or 0) + 1
            if os.path.exists(running["output"]):
                pass                      # it had finished; only the note of it was not cleared
            elif running["attempts"] > 2:  # something about it keeps taking the machine down
                self.queue_note = "%s was interrupted three times, so it was taken out of the queue" % name
            else:
                queue.insert(0, running)
        return queue

    def _save_queue(self):
        """Call with self.lock held."""
        try:
            tmp = self.queue_file.with_suffix(".tmp")
            tmp.write_text(json.dumps({"running": self._running, "queue": self._queue}), encoding="utf-8")
            os.replace(str(tmp), str(self.queue_file))
        except OSError as exc:
            log.warning("could not save the restoration queue: %s", exc)

    def _update(self, **values):
        with self.lock:
            if self.job:
                self.job.update(values)

    def _set_process(self, process):
        with self.lock:
            self._proc = process

    def _run_step(self, args, timeout=86400, on_output=None, report=False):
        return _run(args, timeout, cancel_event=self._cancel, process_callback=self._set_process, on_output=on_output, report=report)

    def _encode_on_hardware(self, head, target, software, partial, setting):
        """Try each hardware encoder FFmpeg has. "auto" ends on the processor; "gpu" reports the failure instead."""
        try:
            listing = _run([self.tools()["ffmpeg"], "-hide_banner", "-encoders"], 30)
        except RestorationError:
            listing = ""
        candidates = encoders.ffmpeg_available(listing)
        for n, (_, name, args) in enumerate(candidates):
            self._check_cancel()
            self._update(message="Encoding on %s" % name)
            try:
                self._run_step(head + args + target, 7 * 86400)
                return
            except RestorationError as exc:
                if self._cancel.is_set() or not _is_nvenc_error(str(exc)) or (setting == "gpu" and n == len(candidates) - 1):
                    raise
                try:
                    partial.unlink()
                except OSError:
                    pass
        self._update(message="No working hardware encoder; encoding on the processor with x264")
        self._run_step(software, 7 * 86400)

    def _fast_model(self):
        """The light live-action model only ships with Video2X builds newer than 6.4.0."""
        video2x = self.tools()["video2x"]
        try:
            return bool(video2x) and "generalv3" in _run([video2x, "--help"], 30)
        except RestorationError:
            return False

    def _check_cancel(self):
        if self._cancel.is_set() or self.app.stopping.is_set():
            raise RestorationError("Restoration cancelled")

    def _work(self, job, spec, deinterlace):
        scratch = self.work_root / ("job-" + job["id"])
        source, output = Path(job["source"]), Path(job["output"])
        partial = output.with_name(output.name + ".part")      # not a video name: Jellyfin and cleanup ignore it
        try:
            # Directory creation belongs inside the guarded worker path. A permission/disk error
            # must transition the job to failed instead of leaving it stuck at "starting".
            scratch.mkdir(parents=True, exist_ok=False)
            self._update(status="probing", stage="probe", message="Inspecting source media")
            info = probe_media(source, self.tools()["ffprobe"])
            self._check_cancel()
            if job["profile"] == "auto":
                self._update(message="Working out the best settings")
                key, deinterlace, why = autoprofile.choose(self.app, self._run_step, self.tools()["ffmpeg"], source, info,
                                                           scratch, self._fast_model())
                self._check_cancel()
                spec = PROFILES[key]
                if spec["model"] and not self.tools()["video2x"]:
                    raise RestorationError("Video2X is not installed; install it or choose Conservative")
                job["profile"] = key
                self._update(profile=key, why="Auto chose %s (%s)" % (spec["label"], why))
                if spec["model"]:
                    self.app.ai.unload()
            intermediate = source
            # Only "film" drops frames. Auto keeps every frame: camcorder video is truly interlaced.
            interlaced = _is_interlaced(info)
            if deinterlace == "force" or (deinterlace == "film" and interlaced) or (deinterlace == "auto" and interlaced):
                if deinterlace == "film":
                    stage, message = "ivtc", "Removing 3:2 pulldown"
                    vf = "fieldmatch=order=auto:combmatch=full,yadif=deint=interlaced,decimate"
                else:
                    stage, message = "deinterlace", "Deinterlacing source"
                    vf = "yadif=mode=send_frame:parity=auto:deint=" + ("all" if deinterlace == "force" else "interlaced")
                self._update(status="preparing", stage=stage, message=message)
                intermediate = scratch / "progressive.mkv"
                self._run_step([self.tools()["ffmpeg"], "-v", "error", "-y", "-i", str(source), "-map", "0:v:0", "-vf", vf,
                                "-an", "-sn", "-c:v", "libx264", "-preset", "fast", "-crf", "14", "-pix_fmt", "yuv420p",
                                str(intermediate)], 7 * 86400)
            self._check_cancel()
            upscaled = intermediate
            if spec["model"]:
                upscaled = scratch / "upscaled.mkv"
                self._update(status="upscaling", stage="video2x", message="Detecting available Vulkan GPU")
                # Video2X defaults to Vulkan device 0, which may be an integrated GPU.
                # Prefer an NVIDIA device when present; otherwise retain Video2X's default selection.
                gpu_args = []
                selected_gpu = str(self.app.config.get("restoration_gpu") or "auto")
                try:
                    listing = self._run_step([self.tools()["video2x"], "--list-devices"], 30)
                    available = _video2x_devices(listing)
                    if selected_gpu == "auto":
                        preferred = _nvidia_gpu_index(listing)
                        gpu_index = preferred if preferred is not None else (available[0]["index"] if available else None)
                    else:
                        gpu_index = selected_gpu if any(d["index"] == selected_gpu for d in available) else None
                        if gpu_index is None:
                            raise RestorationError("Selected Vulkan GPU %s is no longer available. Open Settings and detect hardware again." % selected_gpu)
                    if gpu_index is not None:
                        gpu_args = ["-d", gpu_index]
                    elif selected_gpu != "auto":
                        raise RestorationError("No Vulkan GPU was detected for the selected device")
                except RestorationError as exc:
                    if selected_gpu != "auto":
                        raise
                    log.warning("Could not enumerate Video2X GPUs; using its default device: %s", exc)
                self._check_cancel()
                # Builds newer than 6.4.0 split --no-copy-streams in two, so ask which one this copy takes.
                if "--no-copy-audio-streams" in self._run_step([self.tools()["video2x"], "--help"], 30):
                    no_copy = ["--no-copy-audio-streams", "--no-copy-subtitle-streams"]
                else:
                    no_copy = ["--no-copy-streams"]
                running = "Running Video2X · %s" % spec["model"]
                self._update(message=running)

                def progress(text):
                    found = _video2x_progress(text)
                    if found:
                        self._update(percent=found[0], message="%s · %s left" % (running, found[1]))
                # Video2X CLI is intentionally invoked as argv, never via a shell.
                # AI upscaling a whole film can take days on a slow GPU. Audio and subtitles come from the source later.
                self._run_step([self.tools()["video2x"], "-i", str(intermediate), "-o", str(upscaled),
                                "-p", "realesrgan", "--realesrgan-model", spec["model"], "-s", str(spec["scale"]),
                                ] + no_copy + gpu_args, 7 * 86400, on_output=progress)
            self._check_cancel()
            self._update(status="encoding", stage="finalize", percent=0, message="Encoding final MKV")
            # Preserve source audio, subtitle streams, metadata and chapters; retain aspect ratio.
            width = "min(1920,iw*2)" if spec["source"] == "dvd" else "min(3840,iw)"
            # MP4 text subtitles cannot be copied into MKV, so those are converted.
            subtitle_codec = "srt" if source.suffix.lower() in (".mp4", ".m4v", ".mov") else "copy"
            encode_args = [self.tools()["ffmpeg"], "-v", "error", "-y", "-i", str(upscaled), "-i", str(source),
                           "-map", "0:v:0", "-map", "1:a?", "-map", "1:s?", "-map", "1:t?", "-map_metadata", "1",
                           "-map_chapters", "1", "-c:a", "copy", "-c:s", subtitle_codec,
                           "-max_muxing_queue_size", "4096"]
            target = ["-f", "matroska", str(partial)]
            scale = ["-vf", "scale='trunc(%s/2)*2':-2:flags=lanczos" % width, "-pix_fmt", "yuv420p"]
            x264 = encode_args + scale + ["-c:v", "libx264", "-preset", "fast", "-crf", "18"] + target
            encoder = str(self.app.config.get("restoration_encoder") or "auto")
            if not spec["model"] and intermediate == source:
                # Nothing changes the picture, so copy it: no quality loss, and UHD keeps 10-bit HDR.
                self._update(message="Copying the video without re-encoding")
                self._run_step(encode_args + ["-c:v", "copy"] + target, 86400)
            elif encoder == "cpu":
                self._update(message="Encoding on CPU · x264")
                self._run_step(x264, 7 * 86400)
            else:
                self._encode_on_hardware(encode_args + scale, target, x264, partial, encoder)
            self._check_cancel()
            self._update(status="validating", stage="verify", message="Verifying completed file")
            result = probe_media(partial, self.tools()["ffprobe"])
            if result["width"] <= 0 or result["duration"] <= 0 or (info["duration"] and result["duration"] < info["duration"] * 0.95):
                raise RestorationError("Output validation failed; original file was left untouched")
            try:
                # Same-directory hard-link publication is atomic and cannot overwrite an existing file.
                os.link(str(partial), str(output))
                partial.unlink()
            except FileExistsError:
                raise RestorationError("Output appeared while restoration was running; refusing to overwrite it")
            except OSError:
                # exFAT, SMB and many NAS shares have no hard links: rename instead, still without overwriting.
                if output.exists():
                    raise RestorationError("Output appeared while restoration was running; refusing to overwrite it")
                os.rename(str(partial), str(output))
            self._update(status="done", stage="complete", percent=100, message="Restoration complete",
                         finished_at=time.time(), output=str(output), media=result)
        except Exception as exc:
            # Cancel kills the running tool, which then looks like a failure. It isn't one.
            if self._cancel.is_set() or "cancelled" in str(exc).lower():
                self._update(status="cancelled", message="Restoration cancelled", error="", percent=0, finished_at=time.time())
                log.info("restoration job %s cancelled", job["id"])
            else:
                self._update(status="failed", message=str(exc), error=str(exc), finished_at=time.time())
                log.exception("restoration job %s failed", job["id"])
            try:
                partial.unlink()
            except OSError:
                pass
        finally:
            # Keep failed scratch for diagnosis; successful/cancelled work is safe to remove.
            with self.lock:
                snapshot = dict(self.job or {})
                self.history.append(snapshot)
                self.history = self.history[-20:]
            record = getattr(self.app, "record_job", None)
            if record:
                record("restoration", dict(snapshot, disc_title=Path(job["source"]).name))
            if snapshot.get("status") == "done" and hasattr(self.app, "after_import"):
                self.app.after_import()
            if snapshot.get("status") in ("done", "cancelled"):
                shutil.rmtree(scratch, ignore_errors=True)
            # Stopped because the app is closing: leave it saved, to start again next time. Ctrl+C reaches the
            # encoder at the same moment as the app, so give a "failure" a moment to turn out to be that.
            if snapshot.get("status") == "failed":
                self.app.stopping.wait(2)
            if not (self._closing or self.app.stopping.is_set()):
                with self.lock:
                    self._running = None
                    self._save_queue()
                self.pump()

    def cancel(self):
        self._cancel.set()
        proc = self._proc
        if proc and proc.poll() is None:
            try:
                proc.terminate()
            except ProcessLookupError:
                pass
        with self.lock:
            if self.job and self.job.get("status") in ACTIVE:
                self.job.update(status="cancelling", message="Stopping restoration")
        return True

    def close(self):
        self._closing = True
        self.cancel()
        thread = self._thread
        if thread and thread.is_alive():
            thread.join(timeout=5)
