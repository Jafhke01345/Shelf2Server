"""Disc ripping: a thin, careful wrapper around MakeMKV (makemkvcon) and HandBrakeCLI.

Nothing here is bundled or linked; the two programs are found on the PATH (or at a path from
Settings) and run as separate processes with argument lists (never through a shell).
Flow for one movie: read titles -> rip the main feature to a staging folder -> optionally
encode it with a HandBrake preset -> write the .nfo/poster and move the video into the
Jellyfin movies folder, under the folder name the catalog already uses.
"""
import csv
import glob
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path

from . import encoders
from .jellyfin import ExportError, root_for

log = logging.getLogger("shelf2server.rip")

# Used when HandBrakeCLI cannot list its presets; these ship with HandBrake 1.x.
FALLBACK_PRESETS = ["Fast 1080p30", "Fast 720p30", "Fast 480p30", "HQ 1080p30 Surround",
                    "Super HQ 1080p30 Surround", "Very Fast 1080p30", "H.265 MKV 1080p30"]
# The presets most people want, in the order shown. (HandBrake name, short label, one-line hint.)
POPULAR = [
    ("Fast 1080p30", "Fast", "Good quality, quick, small files. The best everyday choice."),
    ("HQ 1080p30 Surround", "High quality", "Better quality and keeps surround sound."),
    ("Super HQ 1080p30 Surround", "Best quality", "Highest quality, slowest, largest files."),
    ("H.265 MKV 1080p30", "Smallest (HEVC)", "Smaller files, slower. Needs a player that handles HEVC."),
    ("Fast 720p30", "Smaller", "Lower resolution, smaller files."),
    ("Fast 480p30", "DVD size", "Tiny files, standard definition."),
    ("Very Fast 1080p30", "Fastest", "Quickest encode, larger files."),
]
PRESET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 .+&'()_,/\-]{0,79}$")
PCT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*%")
PROBLEM_RE = re.compile(r"fail|error|cannot|can't|unable|no disc|insufficient|expired|denied", re.I)
VIDEO_EXT = (".mkv", ".mp4", ".m4v")
ACTIVE = ("starting", "scanning", "ripping", "encoding", "moving", "subtitles")


class RipError(Exception):
    pass


class _Cancelled(Exception):
    pass


# ---------------------------------------------------------------- pure helpers
def known_dirs(platform=None, environ=None):
    """Where the programs usually install themselves on Mac and Windows, where they are often not on the PATH.
    Used only after the PATH search comes up empty."""
    platform = platform or sys.platform
    env = os.environ if environ is None else environ
    out = []
    if platform == "win32":
        roots = [env.get(k) for k in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432")] + ["C:\\Program Files", "C:\\Program Files (x86)"]
        for root in dict.fromkeys(r for r in roots if r):
            out += [os.path.join(root, d) for d in ("MakeMKV", "HandBrake", "HandBrake CLI", "MKVToolNix", "ffmpeg\\bin", "CCExtractor")]
    elif platform == "darwin":
        out += ["/opt/homebrew/bin", "/usr/local/bin", "/Applications/MakeMKV.app/Contents/MacOS"]
        out += sorted(glob.glob("/Applications/MKVToolNix*.app/Contents/MacOS"))
    else:
        out += ["/usr/local/bin", "/opt/makemkv/bin", "/snap/bin"]
    return out


def _in_dirs(name, dirs, platform=None):
    exts = [""]
    if (platform or sys.platform) == "win32" and not name.lower().endswith(".exe"):
        exts = [".exe", ""]
    for d in dirs:
        for e in exts:
            p = os.path.join(d, name + e)
            if os.path.isfile(p) and os.access(p, os.X_OK):
                return p
    return None


def find_tool(configured, *names, first_dirs=()):
    """Path of an executable: the configured one if given, else the first name on PATH (or in first_dirs),
    else the first name in the folders programs normally install to on this system."""
    if configured:
        path = os.path.expanduser(configured)
        return path if os.path.isfile(path) and os.access(path, os.X_OK) else None
    for name in names:
        found = _in_dirs(name, first_dirs) if first_dirs else None
        found = found or shutil.which(name)
        if found:
            return found
    for name in names:
        found = _in_dirs(name, known_dirs())
        if found:
            return found
    return None


def parse_line(line):
    """Split one makemkvcon --robot line into (TAG, [fields]). Fields are quoted, backslash-escaped CSV."""
    tag, sep, rest = line.rstrip("\r\n").partition(":")
    if not sep:
        return None, []
    try:
        row = next(csv.reader([rest], quotechar='"', escapechar="\\"), [])
    except csv.Error:
        row = rest.split(",")
    return tag, row


def parse_duration(text):
    parts = (text or "").strip().split(":")
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return 0
    secs = 0
    for n in nums:
        secs = secs * 60 + n
    return secs


def parse_drives(lines):
    """DRV:index,visible,enabled,flags,"drive name","disc name","device" -> drives that exist."""
    out = []
    for line in lines:
        tag, f = parse_line(line)
        if tag != "DRV" or len(f) < 6:
            continue
        try:
            index, visible = int(f[0]), int(f[1])
        except ValueError:
            continue
        name, disc = f[4].strip(), f[5].strip()
        if not name:
            continue  # unused slot
        out.append({"index": index, "name": name, "disc": disc,
                    "device": f[6].strip() if len(f) > 6 else "", "present": visible == 2 or bool(disc)})
    return out


def parse_titles(lines):
    """CINFO/TINFO lines -> {"disc_name", "titles": [...], "main": longest title or None}."""
    disc_name, titles = "", {}
    for line in lines:
        tag, f = parse_line(line)
        try:
            if tag == "CINFO" and len(f) >= 3 and int(f[0]) in (2, 32) and f[2]:
                if int(f[0]) == 2 or not disc_name:
                    disc_name = f[2]
            elif tag == "TINFO" and len(f) >= 4:
                t = titles.setdefault(int(f[0]), {"id": int(f[0]), "name": "", "chapters": 0, "duration": "",
                                                  "seconds": 0, "size": 0, "size_text": "", "file": ""})
                aid, val = int(f[1]), f[3]
                if aid == 2:
                    t["name"] = val
                elif aid == 8 and val.isdigit():
                    t["chapters"] = int(val)
                elif aid == 9:
                    t["duration"], t["seconds"] = val, parse_duration(val)
                elif aid == 10:
                    t["size_text"] = val
                elif aid == 11 and val.isdigit():
                    t["size"] = int(val)
                elif aid == 27:
                    t["file"] = val
        except ValueError:
            continue
    rows = sorted((t for t in titles.values() if t["seconds"] > 0), key=lambda t: t["id"])
    main = max(rows, key=lambda t: (t["seconds"], t["size"]), default=None)
    return {"disc_name": disc_name, "titles": rows, "main": main["id"] if main else None}


def eject_command(device, platform=None):
    """The command that opens the tray of `device` (e.g. /dev/sr0, D:), or None."""
    platform = platform or sys.platform
    if platform.startswith("linux") and shutil.which("eject"):
        return ["eject", device] if device else ["eject"]
    if platform == "darwin" and shutil.which("drutil"):
        return ["drutil", "tray", "eject"]
    if platform.startswith("win") and device and re.match(r"^[A-Za-z]:\\?$", device):
        ps = shutil.which("powershell") or shutil.which("pwsh")
        if ps:
            return [ps, "-NoProfile", "-Command",
                    "(New-Object -ComObject Shell.Application).Namespace(17).ParseName('%s').InvokeVerb('Eject')" % device[:2]]
    return None


def eject(device):
    cmd = eject_command(device)
    if not cmd:
        return False
    try:
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30, check=False)
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def pick_main(titles, runtime_minutes=0):
    """Choose the main feature and say how sure we are: (title id or None, reason, sure).

    Longest-title-wins goes wrong on discs with decoy playlists (dozens of near-identical "main" titles) and on
    discs that carry several language versions of the film. With the TMDB runtime known, prefer titles within a
    few minutes of it; among those (or among near-duplicates), prefer more chapters, then the bigger file, then
    the lower title number (decoys are usually appended after the real one)."""
    rows = [t for t in titles if t.get("seconds", 0) > 0]
    if not rows:
        return None, "No titles on the disc", False
    longest = max(t["seconds"] for t in rows)

    def key(t):
        return (t.get("chapters", 0), t.get("size", 0), -t["id"])
    target = int(runtime_minutes or 0) * 60
    if target:
        tol = max(240, target * 0.06)
        near = [t for t in rows if abs(t["seconds"] - target) <= tol]
        if near:
            best = max(near, key=key)
            similar = [t for t in near if abs(t["seconds"] - best["seconds"]) <= 60]
            if len(similar) > 3:
                return best["id"], "%d titles look like the movie (copy-protection playlists); picked title %d" % (len(similar), best["id"]), False
            return best["id"], "Title %d matches the %d-minute runtime from TMDB" % (best["id"], target // 60), True
    cands = [t for t in rows if t["seconds"] >= longest - 120]
    best = max(cands, key=key)
    if len(cands) > 3:
        return best["id"], "%d long titles look alike; picked title %d" % (len(cands), best["id"]), False
    if longest < 45 * 60:
        return best["id"], "The longest title is only %d minutes" % (longest // 60), False
    return best["id"], "Longest title", True


def parse_presets(text):
    """HandBrakeCLI --preset-list: categories end in '/', preset names are indented 4 spaces."""
    names = []
    for line in (text or "").splitlines():
        m = re.match(r"^ {4}(\S.*?)\s*$", line.replace("\t", "    "))
        if m and not line.startswith(" " * 5) and not m.group(1).endswith("/"):
            names.append(m.group(1))
    return names


def parse_custom_args(text):
    """The user's own HandBrakeCLI options (everything except input and output, which the app supplies).
    Returns (argument list, output extension). Run without a shell, so quoting is the only syntax."""
    text = (text or "").strip()
    if not text:
        raise RipError("Type your HandBrake options first, or pick a preset")
    if len(text) > 1500:
        raise RipError("That command is too long")
    try:
        args = shlex.split(text)
    except ValueError:
        raise RipError("Could not read the command: check for a missing quote")
    if args and os.path.basename(args[0]).lower().startswith("handbrakecli"):
        args = args[1:]
    if not args or len(args) > 80:
        raise RipError("Type your HandBrake options first, or pick a preset")
    for a in args:
        name = a[2:].split("=", 1)[0] if a.startswith("--") else ""
        # HandBrake accepts shortened long options (--outp) and bundled short ones (-Oo/path).
        if (len(name) >= 2 and ("input".startswith(name) or "output".startswith(name))) or re.match(r"^-[OI2TUvm58gMP]*[io]", a):
            raise RipError("Leave out -i and -o: the app adds the input and output files itself")
        if "\x00" in a:
            raise RipError("That command contains an invalid character")
    fmt = None
    for n, a in enumerate(args):
        if a in ("-f", "--format") and n + 1 < len(args):
            fmt = args[n + 1]
        elif a.startswith("--format="):
            fmt = a.split("=", 1)[1]
    ext = ".mp4" if fmt and "mp4" in fmt.lower() else ".mkv"
    if fmt is None:
        args = args + ["-f", "av_mkv"]
    return args, ext


def _records(stream):
    """Yield text records split on \\r or \\n (HandBrake redraws its progress line with \\r)."""
    fd, buf = stream.fileno(), b""
    while True:
        chunk = os.read(fd, 4096)
        if not chunk:
            break
        buf += chunk
        while True:
            m = re.search(rb"[\r\n]", buf)
            if not m:
                break
            line, buf = buf[:m.start()], buf[m.end():]
            if line.strip():
                yield line.decode("utf-8", "replace")
    if buf.strip():
        yield buf.decode("utf-8", "replace")


def _capture(cmd, timeout):
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                             timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RipError("%s did not answer in %d seconds" % (os.path.basename(cmd[0]), timeout))
    except OSError as exc:
        raise RipError("Could not run %s (%s)" % (cmd[0], exc.strerror or exc))
    return res.stdout.decode("utf-8", "replace").splitlines()


def _holds_drive(job):
    return job["mode"] in ("rip", "tvrip") and not job.get("ripped")


# ---------------------------------------------------------------- the service
class RipService:
    """Rip a disc with MakeMKV, convert with HandBrake, file it into the library. One job at a time unless
    `rip_stations` allows one per drive; conversions still take turns. Conversions can be queued.
    The ripped MKV is always kept on disk (in <staging>/pending) until the final file is in place, so a
    failed or cancelled conversion never costs you the rip."""

    def __init__(self, app):
        self.app = app
        self.lock = threading.Lock()
        self.job = None
        self.history = []
        self._jobs = {}                 # running jobs by id (self.job is the newest one)
        self._procs, self._stages = {}, {}
        self._cancelled = set()         # job ids, so a late Cancel can never stop another job
        self._counter = 0
        self._encode = threading.Lock()
        self._finishing = 0             # jobs between ending and handing their station to the queue
        self._queue = self._load_queue()
        self.queue_note = ""

    def clean_leftovers(self):
        """Leftovers from a crash or restart, in our own default staging folder only (never pending/originals).
        Only the server calls this: a command-line tool must not delete the folder of a running rip."""
        default = Path(self.app.data_dir) / "rips"
        if default.is_dir():
            for d in default.glob("job-*"):
                shutil.rmtree(d, ignore_errors=True)

    # -- tools -----------------------------------------------------------------
    def tools(self):
        cfg = self.app.config
        return {"makemkv": find_tool(cfg.get("makemkvcon_path"), "makemkvcon", "makemkvcon64"),
                "handbrake": find_tool(cfg.get("handbrake_path"), "HandBrakeCLI")}

    def tools_public(self):
        t = self.tools()
        return {"makemkv": bool(t["makemkv"]), "handbrake": bool(t["handbrake"]),
                "makemkv_path": t["makemkv"] or "", "handbrake_path": t["handbrake"] or ""}

    def drive_device(self, index):
        """Best-effort OS device for a MakeMKV drive index (for eject)."""
        try:
            for d in self.drives():
                if d["index"] == index:
                    return d.get("device") or ""
        except RipError:
            pass
        return ""

    def _need_makemkv(self):
        path = self.tools()["makemkv"]
        if not path:
            raise RipError("MakeMKV (makemkvcon) was not found. Install it, or set its path in Settings.")
        return path

    def hardware_encoders(self):
        """The hardware encoders HandBrake can use here (asked once per HandBrake install)."""
        hb = self.tools()["handbrake"]
        if not hb:
            return []
        if getattr(self, "_hw", (None, None))[0] != hb:
            try:
                self._hw = (hb, encoders.parse_handbrake("\n".join(_capture([hb, "--help"], 30))))
            except RipError:
                return []          # ask again next time
        return self._hw[1]

    # -- queries ---------------------------------------------------------------------
    def drives(self):
        mk = self._need_makemkv()
        return parse_drives(_capture([mk, "-r", "--cache=1", "info", "disc:9999"], 90))

    def titles(self, drive):
        mk = self._need_makemkv()
        lines = _capture([mk, "-r", "--cache=1", "info", "disc:%d" % _int(drive, 0, 99, "drive")], 300)
        info = parse_titles(lines)
        if not info["titles"]:
            hint = next((p for p in reversed(lines) if p.startswith("MSG:") and PROBLEM_RE.search(p)), "")
            msg = parse_line(hint)[1][3] if hint and len(parse_line(hint)[1]) > 3 else ""
            raise RipError("No titles found on that drive. Is a disc inserted?" + (" MakeMKV said: " + msg if msg else ""))
        return info

    def presets(self):
        hb = self.tools()["handbrake"]
        if not hb:
            return []
        try:
            names = parse_presets("\n".join(_capture([hb, "--preset-list"], 20)))
        except RipError:
            names = []
        return names or list(FALLBACK_PRESETS)

    def popular_presets(self, names=None):
        names = self.presets() if names is None else names
        return [{"name": n, "label": label, "hint": hint} for n, label, hint in POPULAR if n in names]

    def waiting(self):
        out = []
        for d in self.app.db.waiting_for_convert():
            out.append({"id": d["id"], "title": d["title"], "year": d["year"], "ripped_at": d["ripped_at"],
                        "file_exists": bool(d["pending_mkv"]) and os.path.isfile(d["pending_mkv"])})
        return out

    # -- paths ---------------------------------------------------------------------------
    def _staging_root(self):
        configured = self.app.config.get("rip_staging_dir")
        return Path(configured) if configured else Path(self.app.data_dir) / "rips"

    def _originals_dir(self):
        configured = self.app.config.get("rip_originals_dir")
        return Path(configured) if configured else self._staging_root() / "originals"

    # -- job control ---------------------------------------------------------------------
    def active_jobs(self):
        with self.lock:
            return [dict(j) for j in self._jobs.values() if j["status"] in ACTIVE]

    def reading_jobs(self):
        """Jobs that still need their drive."""
        return [j for j in self.active_jobs() if _holds_drive(j)]

    def _converting(self):
        return any(j["mode"] == "convert" for j in self.active_jobs())

    def stations(self):
        try:
            return max(1, min(int(self.app.config.get("rip_stations") or 1), 8))
        except (TypeError, ValueError):
            return 1

    def status(self):
        jobs = self.active_jobs()
        with self.lock:
            job = jobs[-1] if jobs else (dict(self.job) if self.job else None)
            history = [{k: v for k, v in j.items() if k != "log_tail"} for j in self.history[-8:]][::-1]
            queue = [dict(q) for q in self._queue]
        for q in queue:
            d = self.app.db.get_disc(q["disc_id"])
            q["title"] = d["title"] if d else "Removed movie"
        return {"tools": self.tools_public(), "job": job, "jobs": jobs, "stations": self.stations(), "queue": queue,
                "reading": len([j for j in jobs if _holds_drive(j)]),
                "queue_note": self.queue_note, "history": history, "waiting": self.waiting(),
                "defaults": {"remux_only": self.app.config.get("rip_remux_only"),
                             "preset": self.app.config.get("rip_preset"),
                             "drive": self.app.config.get("rip_drive"),
                             "custom_args": self.app.config.get("rip_custom_args")}}

    def _common_checks(self, disc, remux, preset, custom=None):
        cfg = self.app.config
        if not disc:
            raise RipError("That disc is not in your library")
        if disc["kind"] != "movie":
            raise RipError("Only movies can be ripped in this version")
        if not disc.get("folder"):
            raise RipError("This disc has no title to build a folder name from")
        preset = (preset or cfg.get("rip_preset") or "").strip()
        if not remux:
            if not self.tools()["handbrake"]:
                raise RipError("HandBrakeCLI was not found. Install it, or choose to keep the MKV as ripped.")
            if custom is not None:
                parse_custom_args(custom)
            elif not PRESET_RE.match(preset):
                raise RipError("Choose a HandBrake preset first")
        try:
            root = root_for(cfg, "movie")
        except ExportError as exc:
            raise RipError(str(exc))
        base = re.sub(r"\s*\[tmdbid-\d+\]$", "", disc["folder"])
        dest_dir = (root / disc["folder"]).resolve()
        if dest_dir.parent != root.resolve():
            raise RipError("Refusing to write outside the library folder")
        for ext in VIDEO_EXT:
            if (dest_dir / (base + ext)).exists():
                raise RipError("%s already has a video file in your library" % disc["title"])
        return preset, root, base

    def _remember_custom(self, custom):
        if custom is not None:
            self.app.config.update({"rip_custom_args": custom.strip()})

    def _new_job(self, mode, disc, **kw):
        with self.lock:
            active = [j for j in self._jobs.values() if j["status"] in ACTIVE]
            # Only a job still reading a disc holds a station. Converting and filing carry on behind it.
            reading = [j for j in active if _holds_drive(j)]
            if mode in ("rip", "tvrip") and any(j["drive"] == kw.get("drive") for j in reading):
                raise RipError("A job is already running on that drive")
            if mode in ("rip", "tvrip") and len(reading) >= self.stations():
                raise RipError("A job is already running. Cancel it or wait for it to finish.")
            if mode == "convert" and any(j["mode"] == "convert" for j in active):
                raise RipError("A conversion is already running. Queue this one, or wait for it to finish.")
            # The next disc of a box set may be ripped while the last one is still being filed.
            tv = ("tvrip", "tvfile")
            if any(j["disc_id"] == disc["id"] and not (mode in tv and j["mode"] in tv and (mode, j["mode"]) != ("tvrip", "tvrip"))
                   for j in active):
                raise RipError("%s is already being worked on" % disc["title"])
            self._counter += 1
            self.job = dict({"id": self._counter, "mode": mode, "status": "starting", "stage": "Starting", "percent": 0.0,
                             "message": "", "disc_id": disc["id"], "disc_title": disc["title"], "drive": 0,
                             "title_id": None, "remux": False, "preset": "", "custom_args": "", "keep_original": False, "ripped": False,
                             "started_at": time.time(), "finished_at": None, "output": "", "error": "", "log_tail": "", "subs": "", "subs_note": "",
                             "started_by": self.app.current_username()}, **kw)
            self._jobs[self._counter] = self.job
            return self.job

    # -- the conversion queue -----------------------------------------------------
    def _queue_file(self):
        return Path(self.app.data_dir) / "convert-queue.json"

    def _load_queue(self):
        try:
            data = json.loads(self._queue_file().read_text(encoding="utf-8"))
            return [q for q in data if isinstance(q, dict) and isinstance(q.get("disc_id"), int)]
        except (OSError, ValueError, TypeError):
            return []

    def _save_queue(self):
        """Call with self.lock held."""
        try:
            tmp = self._queue_file().with_suffix(".tmp")
            tmp.write_text(json.dumps(self._queue), encoding="utf-8")
            os.replace(str(tmp), str(self._queue_file()))
        except OSError as exc:
            log.warning("could not save the conversion queue: %s", exc)

    def enqueue(self, disc_ids=None, preset=None, keep_original=False, custom_args=None, remux=False):
        """Queue conversions (all waiting movies when no ids are given) and start as many as there is room for."""
        ready = [d["id"] for d in self.waiting() if d["file_exists"]]
        ids = ready if disc_ids is None else [i for i in disc_ids if i in ready]
        if not ids:
            raise RipError("There is nothing waiting to convert")
        custom = None if remux else (custom_args or None)
        for i in ids:       # bad settings are reported now, not hours later
            self._common_checks(self.app.db.get_disc(i), bool(remux), preset, custom)
        running = {j["disc_id"] for j in self.active_jobs()}
        with self.lock:
            have = {q["disc_id"] for q in self._queue} | running
            self._queue += [{"disc_id": i, "preset": preset, "keep_original": bool(keep_original), "custom_args": custom, "remux": bool(remux)}
                            for i in ids if i not in have]
            self.queue_note = ""
            self._save_queue()
        self.pump()
        return self.status()

    def dequeue(self, disc_id=None):
        with self.lock:
            self._queue = [] if disc_id is None else [q for q in self._queue if q["disc_id"] != disc_id]
            self._save_queue()
        return self.status()

    def pump(self):
        """Start queued conversions while a station is free."""
        while not self.app.stopping.is_set():
            tidy = getattr(self.app, "tidy", None)
            if self._converting() or (tidy and tidy.active()):
                return
            with self.lock:
                if not self._queue:
                    return
                item = self._queue.pop(0)
                self._save_queue()
            try:
                self.convert(item["disc_id"], item.get("preset"), item.get("keep_original"), item.get("custom_args"), item.get("remux"))
            except (RipError, ExportError) as exc:
                if self._converting():      # someone else started a conversion first: keep it queued
                    with self.lock:
                        self._queue.insert(0, item)
                        self._save_queue()
                    return
                d = self.app.db.get_disc(item["disc_id"])
                self.queue_note = "Skipped %s: %s" % (d["title"] if d else "a movie", exc)
                log.warning(self.queue_note)

    def start(self, disc_id, drive=None, title=None, remux=None, preset=None, keep_original=False, custom_args=None):
        cfg = self.app.config
        mk = self._need_makemkv()
        disc = self.app.db.get_disc(int(disc_id))
        remux = cfg.get("rip_remux_only") if remux is None else bool(remux)
        custom = custom_args if (custom_args and not remux) else None
        preset, root, base = self._common_checks(disc, remux, preset, custom)
        if disc["ripped_at"] and not disc["converted_at"]:
            if disc["pending_mkv"] and os.path.isfile(disc["pending_mkv"]):
                raise RipError("%s is already ripped and waiting for conversion. Use Convert now instead of ripping again." % disc["title"])
            self.app.db.clear_pending(disc["id"])     # the kept file is gone; start over
            disc = self.app.db.get_disc(disc["id"])
        drive = _int(cfg.get("rip_drive") if drive in (None, "") else drive, 0, 99, "drive")
        title = None if title in (None, "") else _int(title, 0, 999, "title")
        job = self._new_job("rip", disc, drive=drive, title_id=title, remux=remux,
                            preset="" if (remux or custom) else preset, custom_args=custom or "",
                            keep_original=bool(keep_original) and not remux)
        self._remember_custom(custom)
        threading.Thread(target=self._run, args=(job, disc, mk, base), daemon=True, name="rip").start()
        return dict(job)

    def process(self, disc_id):
        """The one-button path: rip the main movie from the first drive that has a disc and convert it with the saved
        defaults (a ripped file that is waiting just goes straight to conversion). Subtitles and the Jellyfin folder
        follow, as in a normal rip. Nothing here is a new choice: it uses the same settings as the Rip tab."""
        disc = self.app.db.get_disc(int(disc_id))
        if not disc:
            raise RipError("Movie not found")
        if disc["converted_at"]:
            raise RipError("%s is already in your library folder." % disc["title"])
        if disc["ripped_at"] and disc["pending_mkv"] and os.path.isfile(disc["pending_mkv"]):
            return self.convert(disc["id"], remux=bool(self.app.config.get("rip_remux_only")))
        self._need_makemkv()
        present = [d for d in self.drives() if d["present"]]
        if not present:
            raise RipError("Put the disc in the drive first. MakeMKV does not see a disc right now.")
        return self.start(disc["id"], drive=present[0]["index"])

    def convert(self, disc_id, preset=None, keep_original=False, custom_args=None, remux=False):
        """Run HandBrake on a ripped MKV that is waiting in the pending folder."""
        disc = self.app.db.get_disc(int(disc_id))
        if not disc or not disc["ripped_at"] or disc["converted_at"]:
            raise RipError("That movie is not waiting for conversion")
        if not disc["pending_mkv"] or not os.path.isfile(disc["pending_mkv"]):
            raise RipError("The ripped file is no longer on disk (%s). Rip the disc again." % (disc["pending_mkv"] or "unknown location"))
        custom = None if remux else (custom_args or None)
        preset, root, base = self._common_checks(disc, remux, preset, custom)
        job = self._new_job("convert", disc, remux=remux, preset="" if (custom or remux) else preset, custom_args=custom or "",
                            keep_original=bool(keep_original) and not remux)
        self._remember_custom(custom)
        threading.Thread(target=self._run, args=(job, disc, None, base), daemon=True, name="convert").start()
        return dict(job)

    def cancel(self, job_id=None):
        """Stop one job, or all of them when no id is given."""
        with self.lock:
            targets = [j for j in self._jobs.values() if j["status"] in ACTIVE and job_id in (None, j["id"])]
            for job in targets:
                self._cancelled.add(job["id"])
                if job["status"] == "subtitles":
                    self.app.subs.cancel(job["disc_id"])       # only this movie, never an unrelated batch
                proc = self._procs.get(job["id"])
                if proc:
                    try:
                        proc.terminate()
                    except OSError:
                        pass
        return bool(targets)

    def wait(self, timeout=60):
        """Block until every job is over (used by tests)."""
        end = time.time() + timeout
        while time.time() < end:
            with self.lock:
                if not self.job or (not self._jobs and not self._queue and not self._finishing):
                    return dict(self.job) if self.job else None
            time.sleep(0.02)
        raise RipError("timed out waiting for the job")

    # -- the worker --------------------------------------------------------------------------
    def _set(self, job, **kw):
        with self.lock:
            job.update(kw)

    def _check_cancel(self, job):
        if job["id"] in self._cancelled:
            raise _Cancelled()

    def spawn(self, job, disc, mk):
        """Run a TV job on the same footing as a movie job: same stations, progress and cancel."""
        threading.Thread(target=self._run, args=(job, disc, mk, None), daemon=True, name=job["mode"]).start()

    def _run(self, job, disc, mk, base):
        try:
            message = self._work(job, disc, mk, base)
            self._set(job, status="done", stage="Done", percent=100.0, message=message or "Ready in your Jellyfin folder")
            if job["mode"] != "tvrip":
                self.app.after_import()
        except _Cancelled:
            self._set(job, status="cancelled", stage="Cancelled", message=self._kept_note(job, "Cancelled."))
        except (RipError, ExportError) as exc:
            msg = self._kept_note(job, str(exc))
            self._set(job, status="failed", stage="Failed", error=msg, message=msg)
        except OSError as exc:
            msg = self._kept_note(job, "%s" % (exc.strerror or exc))
            self._set(job, status="failed", stage="Failed", error=msg, message=msg)
        except Exception:
            log.exception("rip job crashed")
            msg = self._kept_note(job, "Unexpected error (see the log).")
            self._set(job, status="failed", stage="Failed", error=msg, message=msg)
        finally:
            self._cleanup(job)
            with self.lock:     # one step, so wait() never sees a finished job that is missing from history
                job["finished_at"] = time.time()
                self.history.append(dict(job))
                self.history = self.history[-20:]
            self.app.record_job("rip", dict(job))
            with self.lock:
                self._finishing += 1
                self._jobs.pop(job["id"], None)
                self._cancelled.discard(job["id"])
            try:
                self.pump()
            except Exception:
                if not self.app.stopping.is_set():
                    log.exception("could not start the next queued conversion")
            finally:
                with self.lock:
                    self._finishing -= 1

    @staticmethod
    def _kept_note(job, msg):
        if job.get("ripped") and not job.get("output"):
            return msg + " The ripped movie is kept safe and is waiting for conversion; use Convert now when ready."
        return msg

    def _cleanup(self, job):
        d = self._stages.pop(job["id"], None)
        if d:
            shutil.rmtree(d, ignore_errors=True)

    def _stage(self, job):
        stage = self._staging_root() / ("job-%d" % job["id"])
        stage.mkdir(parents=True, exist_ok=True)
        self._stages[job["id"]] = stage
        return stage

    def _work(self, job, disc, mk, base):
        if job["mode"] in ("tvrip", "tvfile"):
            return self.app.tv.work(job, disc, mk)
        if job["mode"] == "rip":
            video = self._rip(job, disc, mk, base)
            weight = 100.0 if job["remux"] else 45.0
        else:
            video, weight = Path(disc["pending_mkv"]), 0.0
            self._stage(job)
        self._finish(job, disc, base, video, weight)

    def _rip(self, job, disc, mk, base):
        self._set(job, status="scanning", stage="Reading disc", message="Reading titles from the disc")
        info = self.titles(job["drive"])
        if job["title_id"] is not None:
            wanted = job["title_id"]
        else:
            try:
                runtime = int(disc.get("runtime") or 0)
            except (TypeError, ValueError):
                runtime = 0
            wanted, why, sure = pick_main(info["titles"], runtime)
            known, release = self.app.discdb.identify(disc.get("tmdb_id"), "movie", info["titles"])
            listed = [n for n, what in known.items() if what["type"].lower() == "mainmovie"]
            if len(listed) == 1:
                wanted, why, sure = listed[0], "TheDiscDB lists it as the movie (%s)" % release, True
            self._set(job, title_reason=why, title_sure=sure)
            if not sure and self.app.config.get("rip_strict_title"):
                raise RipError("Not sure which title is the movie (%s). Open Rip, pick the title, and start again." % why)
        chosen = next((t for t in info["titles"] if t["id"] == wanted), None)
        if not chosen:
            raise RipError("Title %s is not on this disc" % wanted)
        self._set(job, title_id=chosen["id"], message="Title %d, %s (%s)" % (
            chosen["id"], chosen["duration"], chosen["size_text"] or "size unknown"))
        self._check_cancel(job)

        stage = self._stage(job)
        need = int(chosen["size"] * (1.1 if job["remux"] else 2.0))
        free = shutil.disk_usage(stage).free
        if chosen["size"] and free < need:
            raise RipError("Not enough free space in %s: need about %.1f GB, have %.1f GB. "
                           "Change the staging folder in Settings." % (stage.parent, need / 1e9, free / 1e9))

        weight = 100.0 if job["remux"] else 45.0
        self._set(job, status="ripping", stage="Ripping with MakeMKV", percent=0.0)
        problems = deque(maxlen=3)

        def on_mk(line):
            tag, f = parse_line(line)
            if tag == "PRGV" and len(f) >= 3:
                try:
                    total, mx = int(f[1]), int(f[2])
                    if mx > 0:
                        self._set(job, percent=round(min(100.0, total * 100.0 / mx) * weight / 100.0, 1))
                except ValueError:
                    pass
            elif tag in ("PRGC", "PRGT") and len(f) >= 3 and f[2]:
                self._set(job, message=f[2][:120])
            elif tag == "MSG" and len(f) >= 4 and PROBLEM_RE.search(f[3]):
                problems.append(f[3])

        rc, tail = self._exec(job, [mk, "-r", "--cache=256", "--progress=-same", "mkv",
                                    "disc:%d" % job["drive"], str(chosen["id"]), str(stage)], on_mk)
        ripped = sorted((p for p in stage.glob("*.mkv")), key=lambda p: p.stat().st_size, reverse=True)
        if rc != 0 or not ripped:
            why = "; ".join(problems) or (tail[-1] if tail else "no output")
            raise RipError("MakeMKV did not produce a file (%s)" % why[:300])
        # The rip is the expensive part: park it in the pending folder right away and record it.
        pending_dir = self._staging_root() / "pending"
        pending_dir.mkdir(parents=True, exist_ok=True)
        pend = pending_dir / ("%d - %s.mkv" % (disc["id"], base))
        shutil.move(str(ripped[0]), str(pend))
        self.app.db.mark_ripped(disc["id"], str(pend))
        self._set(job, ripped=True)
        if self.app.config.get("rip_auto_eject"):   # the drive is free now; encoding can take hours
            eject(self.drive_device(job["drive"]))
        return pend

    def _finish(self, job, disc, base, pend, weight):
        out_src, ext = pend, ".mkv"
        if not job["remux"]:
            if not self._encode.acquire(blocking=False):      # one HandBrake at a time, however many drives are ripping
                self._set(job, status="encoding", stage="Waiting for the other conversion", percent=weight)
                while not self._encode.acquire(timeout=0.2):
                    self._check_cancel(job)
        try:
            if not job["remux"]:
                out_src, ext = self._encode_file(job, pend, weight)
        finally:
            if not job["remux"]:
                self._encode.release()
        self._add_to_library(job, disc, base, pend, out_src, ext)

    def _encode_file(self, job, pend, weight, top=100.0):
            self._check_cancel(job)
            hb = self.tools()["handbrake"]
            stage = self._stages[job["id"]]
            if job["custom_args"]:
                extra, ext = parse_custom_args(job["custom_args"])
            else:
                extra, ext = ["--preset", job["preset"], "-f", "av_mkv"], ".mkv"
            out = stage / ("encoded" + ext)
            if out.exists():
                out.unlink()
            free = shutil.disk_usage(stage).free
            size = pend.stat().st_size
            if size and free < int(size * 0.8):
                raise RipError("Not enough free space in %s to convert (need about %.1f GB)." % (stage.parent, size * 0.8 / 1e9))
            hw = "" if job["custom_args"] else encoders.choose(self.app.config.get("video_encoder"), self.hardware_encoders(),
                                                               job["preset"])
            name = encoders.NAMES[hw.split("_")[0]] if hw else ""
            self._set(job, status="encoding", stage="Converting with HandBrake" + (" · " + name if name else ""),
                      percent=weight, message="Starting", encoder=hw or "software")

            def on_hb(line):
                if line.startswith("Encoding:"):
                    m = PCT_RE.search(line)
                    if m:
                        self._set(job, percent=round(weight + float(m.group(1)) * (top - weight) / 100.0, 1), message=line[:120])

            cmd = [hb, "-i", str(pend), "-o", str(out)] + extra
            rc, tail = self._exec(job, cmd + (encoders.handbrake_args(hw) if hw else []), on_hb)
            if hw and (rc != 0 or not out.exists() or out.stat().st_size == 0):
                self._check_cancel(job)
                if out.exists():
                    out.unlink()
                self._set(job, stage="Converting with HandBrake · processor", percent=weight, encoder="software",
                          message=name + " did not work, so this one is being converted on the processor")
                rc, tail = self._exec(job, cmd, on_hb)
            if rc != 0 or not out.exists() or out.stat().st_size == 0:
                raise RipError("HandBrake failed: %s." % ((tail[-1] if tail else "no output")[:300]))
            return out, ext

    def _add_to_library(self, job, disc, base, pend, out_src, ext):
        self._check_cancel(job)
        self._set(job, status="moving", stage="Adding to Jellyfin folder", message="Copying into place")
        res = self.app.export_one(disc)          # folder + movie.nfo + poster.jpg, never overwrites
        dest_dir = Path(res["path"])
        final = dest_dir / (base + ext)
        if any((dest_dir / (base + e)).exists() for e in VIDEO_EXT):
            raise RipError("A video file for this movie appeared in the library meanwhile; left it alone")
        part = dest_dir / (base + ext + ".part")
        shutil.move(str(out_src), str(part))
        os.replace(part, final)
        self._set(job, output=str(final))
        self.app.db.mark_converted(disc["id"], "remux" if job["remux"] else (job["preset"] or "custom"), str(final))
        if not job["remux"] and pend.exists():
            if job["keep_original"]:
                keep = self._originals_dir()
                keep.mkdir(parents=True, exist_ok=True)
                target = keep / (base + ".mkv")
                n = 1
                while target.exists():
                    n += 1
                    target = keep / ("%s (%d).mkv" % (base, n))
                shutil.move(str(pend), str(target))
                self._set(job, original=str(target))
            else:
                pend.unlink()
        if job["id"] not in self._cancelled and self.app.config.get("subs_auto") and self.app.subs.available():
            self._set(job, status="subtitles", stage="Extracting English subtitles", message="Looking for an English subtitle track", percent=100.0)
            state, note = self.app.subs.run_for_disc(disc["id"], str(final), stop=lambda: job["id"] in self._cancelled)
            self._set(job, subs=state, subs_note=note)

    def _exec(self, job, cmd, on_line):
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        except OSError as exc:
            raise RipError("Could not run %s (%s)" % (os.path.basename(cmd[0]), exc.strerror or exc))
        with self.lock:
            self._procs[job["id"]] = proc
        if job["id"] in self._cancelled:
            proc.terminate()
        tail = deque(maxlen=12)
        try:
            for line in _records(proc.stdout):
                on_line(line)
                tail.append(line)
        finally:
            proc.stdout.close()
            try:
                rc = proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                rc = proc.wait()
            with self.lock:
                self._procs.pop(job["id"], None)
                job["log_tail"] = "\n".join(tail)[-3000:]
        self._check_cancel(job)
        return rc, list(tail)


def _int(value, lo, hi, label):
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise RipError("Invalid %s" % label)
    if not lo <= n <= hi:
        raise RipError("Invalid %s" % label)
    return n
