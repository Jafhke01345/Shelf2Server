"""Find the file of a movie that is already in the library, and put its .nfo and poster beside it."""
import os
import re
from pathlib import Path

from .jellyfin import IMAGE_EXT, POSTER_NAMES, VIDEO_EXT, ExportError, nfo_xml
from .jfimport import VERSION_SUFFIX
from .sources import SourceError


def _plain(text):
    return "".join(c for c in str(text).lower() if c.isalnum())


def _score(name, title, year, tmdb_id):
    """3: the name carries this TMDB id. 2: title and year. 1: title, and no year to compare. 0: not this movie."""
    tag = re.search(r"tmdb(?:id)?[-=](\d+)", name, re.I)
    if tag:
        return 3 if tmdb_id and int(tag.group(1)) == int(tmdb_id) else 0
    bare = VERSION_SUFFIX.sub("", re.sub(r"\s*[\[{][^\]}]*[\]}]", "", name).strip())
    if _plain(bare) == title:
        return 1
    found = (re.match(r"(.+?)\s*\(((?:19|20)\d\d)\)", bare) or re.match(r"(.+)[ ._]((?:19|20)\d\d)(?=[ ._]|$)", bare))
    if not found or _plain(found.group(1)) != title:
        return 0
    return 2 if not year or found.group(2) == year else 0


def find_movie(root, disc):
    """The video under `root` that is this movie, or None when there is none or it cannot be told apart."""
    root = Path(root).resolve()
    title, year = _plain(disc.get("title")), str(disc.get("year") or "")
    if not title:
        return None
    best, hits = 0, []
    for folder, dirs, names in os.walk(str(root)):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for name in sorted(names):
            path = Path(folder) / name
            if name.startswith(".") or path.suffix.lower() not in VIDEO_EXT:
                continue
            labels = [path.stem] + ([path.parent.name] if path.parent != root else [])
            score = max(_score(label, title, year, disc.get("tmdb_id")) for label in labels)
            if score > best:
                best, hits = score, [path]
            elif score and score == best:
                hits.append(path)
    if not hits or (best == 1 and len({p.parent if p.parent != root else p for p in hits}) > 1):
        return None
    return min(hits, key=lambda p: (" - " in p.stem, len(str(p)), str(p)))


def write_beside(video, disc, root, get_poster=None, overwrite=False):
    """A movie in its own folder gets movie.nfo and poster.jpg; a loose one gets files named after the video."""
    video, folder = Path(video), Path(video).parent
    try:
        files = [p for p in folder.iterdir() if p.is_file()]
        movies = {VERSION_SUFFIX.sub("", p.stem.lower()) for p in files if p.suffix.lower() in VIDEO_EXT}
        shared = folder.resolve() == Path(root).resolve() or len(movies) > 1
        names = {p.name.lower() for p in files}
        nfo = folder / (video.stem + ".nfo" if shared else "movie.nfo")
        poster = folder / (video.stem + "-poster.jpg" if shared else "poster.jpg")
        result = {"path": str(folder), "found": str(video), "created": False, "files": [], "warnings": []}
        has_nfo = nfo.name.lower() in names or (not shared and any(n.endswith(".nfo") for n in names))
        if overwrite or not has_nfo:
            nfo.write_text(nfo_xml(disc), encoding="utf-8")
            result["files"].append(nfo.name)
        bases = [video.stem.lower() + "-poster"] if shared else list(POSTER_NAMES)
        has_poster = any(b + e in names for b in bases for e in IMAGE_EXT)
        if get_poster and disc.get("poster_path") and (overwrite or not has_poster):
            try:
                poster.write_bytes(get_poster(disc["poster_path"]))
                result["files"].append(poster.name)
            except SourceError as exc:
                result["warnings"].append(str(exc))
    except OSError as exc:
        raise ExportError("Could not write to %s (%s)" % (folder, exc.strerror or exc))
    return result
