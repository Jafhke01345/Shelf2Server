"""Pick upscaling settings from what the video is: its size, how it is interlaced and what kind of footage it shows."""
import base64
import logging
import re
from pathlib import Path

from .cleaning import normalize
from .tidy import ID_TAG, guess

log = logging.getLogger("shelf2server.restoration")


def library_disc(db, source):
    """The Library entry for this file, by its stored path, the id in its name, or title and year."""
    source = Path(source)
    discs = db.all_discs()
    for d in discs:
        if d.get("video_path") == str(source):
            return d
    for name in (source.stem, source.parent.name):
        tag = ID_TAG.search(name)
        title, year, _ = guess(name)
        for d in discs:
            if tag and d["tmdb_id"] == int(tag.group(1)) and d["kind"] == "movie":
                return d
            if not tag and year and str(d["year"]) == year and normalize(d["title"]) == normalize(title):
                return d
    return None


def interlacing(report):
    """`ffmpeg -vf idet` output -> "film" (3:2 pulldown), "interlaced" or "progressive" ("" if unreadable)."""
    repeated = re.findall(r"Repeated Fields: Neither:\s*(\d+)\s*Top:\s*(\d+)\s*Bottom:\s*(\d+)", report)
    frames = re.findall(r"Multi frame detection: TFF:\s*(\d+)\s*BFF:\s*(\d+)\s*Progressive:\s*(\d+)", report)
    if not repeated or not frames:
        return ""
    neither, top, bottom = map(int, repeated[-1])
    tff, bff, progressive = map(int, frames[-1])
    if (top + bottom) >= 0.25 * max(1, neither + top + bottom):
        return "film"
    return "interlaced" if tff + bff > progressive else "progressive"


def frames(run, ffmpeg, source, duration, scratch):
    """Three small stills from across the video, as data URLs."""
    out = []
    for n, at in enumerate((0.25, 0.5, 0.75)):
        path = Path(scratch) / ("frame%d.jpg" % n)
        run([ffmpeg, "-v", "error", "-y", "-ss", "%.2f" % (duration * at), "-i", str(source), "-frames:v", "1",
             "-vf", "scale=512:-2", str(path)], 120)
        if path.is_file():
            out.append("data:image/jpeg;base64," + base64.b64encode(path.read_bytes()).decode("ascii"))
    return out


def choose(app, run, ffmpeg, source, info, scratch, has_fast_model):
    """(profile key, deinterlace mode, reason in words)."""
    why = []
    sd = info["height"] <= 576 and info["width"] <= 1024
    uhd = info["width"] > 1920 or info["height"] > 1088

    mode = "auto"
    if sd:
        try:
            report = run([ffmpeg, "-hide_banner", "-nostats", "-ss", "%.2f" % (info["duration"] * 0.3), "-i", str(source),
                          "-t", "60", "-map", "0:v:0", "-vf", "idet", "-an", "-f", "null", "-"], 600, report=True)
        except Exception as exc:
            log.info("auto profile: interlace check failed: %s", exc)
            report = ""
        found = interlacing(report)
        if found == "film" and 28 <= info["frame_rate"] <= 31:
            mode = "film"
            why.append("film with 3:2 pulldown")
        elif found == "interlaced":
            mode = "force"
            why.append("interlaced")

    disc = library_disc(app.db, source)
    kind = ""
    if disc and disc.get("library_type") in ("archive", "personal"):
        kind = "footage"
        why.append("your Library lists it as %s" % ("archive footage" if disc["library_type"] == "archive" else "a personal video"))
    elif disc and disc.get("genres"):
        kind = "animation" if "animation" in disc["genres"].lower() else "live_action"
        why.append("%s according to your Library" % kind.replace("_", " "))
    elif app.ai.enabled():
        try:
            kind = app.ai.footage_kind(frames(run, ffmpeg, source, info["duration"], scratch))
        except Exception as exc:
            log.info("auto profile: AI could not look at the frames: %s", exc)
        if kind:
            why.append("%s judging by its frames (AI)" % {"animation": "animation", "live_action": "live action",
                                                            "footage": "home or historical footage"}[kind])
    if not kind:
        kind = "live_action"
        why.append("treated as live action")

    size = "%dx%d" % (info["width"], info["height"])
    if kind == "footage" and not (sd and disc and disc.get("library_type") == "personal"):
        why.append("cleaned up without AI, so no detail is invented")
        return "conservative", mode, "%s: %s" % (size, ", ".join(why))
    if uhd:
        profile = "uhd_animation" if kind == "animation" else "uhd_live_action"
        why.append("already UHD")
    elif not sd:
        if kind == "animation":
            profile = "bluray_animation"
        else:
            profile = "conservative"
            why.append("already HD, where AI would take many hours for little gain")
    elif kind == "animation":
        profile = "dvd_animation"
    else:
        profile = "dvd_live_action_fast" if has_fast_model else "dvd_live_action"
    return profile, mode, "%s: %s" % (size, ", ".join(why))
