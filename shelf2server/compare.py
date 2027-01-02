"""Compare what is on disk with the Library. Read-only: it never touches a file or changes a status."""
import difflib
import os
import re
from pathlib import Path

from .tidy import _is_video, guess, normalize, scan

EPISODE = re.compile(r"(?<![a-z0-9])s\d{1,2}[ ._-]?e\d{1,3}(?!\d)", re.I)
SHOW_DIRS = {"shows", "tv", "tv shows", "series"}
SEASON = re.compile(r"^(season|series)[ ._-]?\d+$", re.I)
PATH_START = re.compile(r"(?:(?<=\s)|^|(?<=[\"']))(?:/|[A-Za-z]:[\\/])")


def folder_in(text):
    """The longest existing folder written in a sentence ("check /mnt/My Films and compare"), or ""."""
    for m in PATH_START.finditer(text or ""):
        words = text[m.start():].split(" ")
        for n in range(len(words), 0, -1):
            p = " ".join(words[:n]).rstrip(" \"'.,;:?!")
            if os.path.isdir(p):
                return p
    return ""


def videos(roots):
    """One entry per movie video under the roots. TV folders and episodes are left out."""
    out, seen = [], set()
    for root in roots:
        rootp = Path(root).resolve()
        for d, files in scan(rootp).items():
            inner = [part.lower() for part in d.relative_to(rootp).parts]
            if any(p in SHOW_DIRS or SEASON.match(p) for p in inner):
                continue
            vids = [p for p in files if _is_video(p) and not EPISODE.search(p.stem)]
            for v in vids:
                if str(v) in seen:
                    continue
                seen.add(str(v))
                names = [v.stem] + ([d.name] if len(vids) == 1 and d != rootp else [])
                shown = d.name if len(names) > 1 else v.name
                out.append({"name": shown, "path": str(v), "guesses": [guess(n) for n in names]})
    return out


def _match(entry, by_id, by_title):
    for _, _, tid in entry["guesses"]:
        if tid and tid in by_id:
            return by_id[tid]
    for title, year, tid in entry["guesses"]:
        if tid:
            continue        # it names a particular film that is not in the Library
        hits = [d for d in by_title.get(normalize(title), []) if not year or not d["year"] or str(d["year"]) == year]
        if len(hits) == 1:
            return hits[0]
    return None


def _similar(entry, discs):
    """A disc this is probably about (typo, short or disc-label name). Only ever shown for a person to check."""
    best, score = None, 0.0
    for title, year, tid in entry["guesses"]:
        a = normalize(title)
        if tid or not a:
            continue
        for d in discs:
            b = normalize(d["title"])
            if year and d["year"] and str(d["year"]) != year:
                continue
            r = difflib.SequenceMatcher(None, a, b).ratio()
            short, long = sorted((a, b), key=len)
            if len(short) >= 5 and long.startswith(short + " "):
                r = max(r, 0.8 + len(short) / (len(long) * 10))
            if r > score:
                best, score = d, r
    return best if score >= 0.8 else None


def compare(discs, entries):
    """Movie discs against video entries, sorted into what a person would do next."""
    movies = [d for d in discs if d["kind"] == "movie"]
    by_id, by_title = {}, {}
    for d in movies:
        if d["tmdb_id"]:
            by_id[d["tmdb_id"]] = d
        by_title.setdefault(normalize(d["title"]), []).append(d)
    found, unmatched = {}, []
    for e in entries:
        d = _match(e, by_id, by_title)
        if d:
            found.setdefault(d["id"], []).append(e)
        else:
            unmatched.append(e)
    open_discs = [d for d in movies if d["id"] not in found]
    maybe, unknown = [], []
    for e in unmatched:
        d = _similar(e, open_discs)
        if d:
            maybe.append({"file": e["name"], "id": d["id"], "title": d["title"], "year": d["year"]})
        else:
            unknown.append({"file": e["name"], "path": e["path"]})
    guessed = {m["id"] for m in maybe}
    out = {"update": [], "ok": [], "waiting": [], "to_rip": [], "missing": [], "maybe": maybe, "unknown": unknown}
    for d in sorted(movies, key=lambda d: d["title"].lower()):
        item = {"id": d["id"], "title": d["title"], "year": d["year"]}
        if d["origin"] == "jellyfin":
            if d["id"] not in found:
                out["missing"].append(item)
        elif d["id"] in found:
            if d["pending_mkv"]:
                out["waiting"].append(item)
            elif d["converted_at"]:
                out["ok"].append(item)
            else:
                out["update"].append(dict(item, file=found[d["id"]][0]["name"]))
        elif d["id"] in guessed:
            continue
        elif d["pending_mkv"]:
            out["waiting"].append(item)
        elif d["ripped_at"]:
            out["missing"].append(item)
        else:
            out["to_rip"].append(item)
    return out
