"""Jellyfin side: write folders + .nfo + poster for each disc, and ask Jellyfin what it already has."""
import json
import re
import urllib.parse
from pathlib import Path
from xml.sax.saxutils import escape

from . import __version__
from .sources import SourceError


class ExportError(Exception):
    pass


def _tags(name, values):
    return "".join("  <%s>%s</%s>\n" % (name, escape(v), name) for v in values if v)


def nfo_xml(disc):
    """Kodi/Jellyfin-style NFO. Jellyfin reads this and uses the TMDB id to fetch images and credits."""
    root = "movie" if disc["kind"] == "movie" else "tvshow"
    runtime = re.sub(r"\D", "", disc.get("runtime") or "")
    split = lambda s: [x.strip() for x in (s or "").split(",") if x.strip()]
    out = ['<?xml version="1.0" encoding="utf-8" standalone="yes"?>\n<%s>\n' % root]
    out.append(_tags("title", [disc["title"]]))
    out.append(_tags("year", [disc.get("year")]))
    out.append(_tags("plot", [disc.get("plot")]))
    out.append(_tags("runtime", [runtime]))
    out.append(_tags("mpaa", [disc.get("rating")]))
    out.append(_tags("genre", split(disc.get("genres"))))
    if disc["kind"] == "movie":
        out.append(_tags("director", split(disc.get("director"))))
    for actor in split(disc.get("cast_names")):
        out.append("  <actor>\n    <name>%s</name>\n  </actor>\n" % escape(actor))
    if disc.get("tmdb_id"):
        out.append('  <uniqueid type="tmdb" default="true">%d</uniqueid>\n' % disc["tmdb_id"])
        out.append(_tags("tmdbid", [str(disc["tmdb_id"])]))
    out.append("</%s>\n" % root)
    return "".join(out)


def root_for(config, kind):
    key = "movies_dir" if kind == "movie" else "tv_dir"
    path = config.get(key)
    if not path:
        raise ExportError("Set your %s folder in Settings first" % ("Movies" if kind == "movie" else "TV"))
    root = Path(path)
    if not root.is_dir():
        raise ExportError("That folder does not exist: %s" % path)
    return root


def export_disc(disc, root, get_poster=None, overwrite=False):
    """Create <root>/<folder>/ with the NFO and poster. Never overwrites existing media."""
    folder = disc.get("folder")
    if not folder:
        raise ExportError("This disc has no title to build a folder name from")
    root = root.resolve()
    target = (root / folder).resolve()
    if target.parent != root:
        raise ExportError("Refusing to write outside the library folder")
    result = {"path": str(target), "created": not target.exists(), "files": [], "warnings": []}
    try:
        target.mkdir(exist_ok=True)
        nfo = target / ("movie.nfo" if disc["kind"] == "movie" else "tvshow.nfo")
        if overwrite or not nfo.exists():
            nfo.write_text(nfo_xml(disc), encoding="utf-8")
            result["files"].append(nfo.name)
        poster = target / "poster.jpg"
        if get_poster and disc.get("poster_path") and (overwrite or not poster.exists()):
            try:
                poster.write_bytes(get_poster(disc["poster_path"]))
                result["files"].append(poster.name)
            except SourceError as exc:
                result["warnings"].append(str(exc))
    except OSError as exc:
        raise ExportError("Could not write to %s (%s)" % (target, exc.strerror or exc))
    return result


VIDEO_EXT = (".mkv", ".mp4", ".m4v", ".avi", ".mov", ".wmv", ".ts", ".m2ts", ".iso")
POSTER_NAMES = ("poster", "folder", "cover")
IMAGE_EXT = (".jpg", ".jpeg", ".png", ".webp")


def write_into(target, disc, get_poster=None):
    """Add movie.nfo and poster.jpg to an existing movie folder. Existing files are never touched.
    A folder that already has any .nfo (Kodi style 'Name.nfo' too) or any poster/folder/cover image is left alone for that file."""
    target = Path(target)
    result = {"files": [], "skipped": [], "warnings": []}
    try:
        names = {p.name.lower() for p in target.iterdir() if p.is_file()}
        if any(n.endswith(".nfo") for n in names):
            result["skipped"].append("nfo")
        else:
            (target / "movie.nfo").write_text(nfo_xml(disc), encoding="utf-8")
            result["files"].append("movie.nfo")
        if any(n == base + ext for n in names for base in POSTER_NAMES for ext in IMAGE_EXT):
            result["skipped"].append("poster")
        elif get_poster and disc.get("poster_path"):
            try:
                (target / "poster.jpg").write_bytes(get_poster(disc["poster_path"]))
                result["files"].append("poster.jpg")
            except SourceError as exc:
                result["warnings"].append(str(exc))
    except OSError as exc:
        raise ExportError("Could not write to %s (%s)" % (target, exc.strerror or exc))
    return result


def normalize_url(raw):
    """'192.168.1.10:8096', 'http://host:8096/', 'https://host/web/index.html#/home' -> a clean base address."""
    u = (raw or "").strip()
    if not u:
        raise SourceError("Set the Jellyfin address in Settings first")
    if "://" not in u:
        u = "http://" + u
    p = urllib.parse.urlparse(u)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise SourceError("The Jellyfin address looks wrong. Example: http://192.168.1.10:8096")
    path = re.sub(r"/web(/index\.html)?/?$", "", p.path.rstrip("/"))
    return urllib.parse.urlunparse((p.scheme, p.netloc, path, "", "", ""))


def clean_key(raw):
    return re.sub(r"\s+", "", raw or "").strip("\"'")


class JellyfinClient:
    """Talks to Jellyfin with an API key. Sends the standard Authorization header, and only if a
    (pre-10.x) server rejects that, the legacy X-Emby-Token header."""

    def __init__(self, fetch, url, key):
        self.fetch = fetch
        self.raw_url = url or ""
        self.key = clean_key(key)
        self._variant = None

    def _headers(self, variant):
        if variant == "modern":
            auth = 'MediaBrowser Client="Shelf2Server", Device="Shelf2Server", DeviceId="shelf2server", Version="%s", Token="%s"' % (
                __version__, self.key)
            return {"Authorization": auth, "Accept": "application/json"}
        return {"X-Emby-Token": self.key, "Accept": "application/json"}

    @staticmethod
    def _json(body):
        try:
            return json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise SourceError("That address answered, but not like Jellyfin. Check the address and port (usually 8096), "
                              "and that no proxy login page is in the way.")

    def _url(self, path, params=None):
        return normalize_url(self.raw_url) + path + (("?" + urllib.parse.urlencode(params)) if params else "")

    def _get(self, path, params=None, auth=True):
        url = self._url(path, params)
        if not auth:
            status, _, body = self.fetch(url, {"Accept": "application/json"})
        else:
            if not self.key:
                raise SourceError("Set the Jellyfin API key in Settings first")
            status = 401
            for variant in ([self._variant] if self._variant else ["modern", "legacy"]):
                status, _, body = self.fetch(url, self._headers(variant))
                if status not in (401, 403):
                    self._variant = variant
                    break
        if status == 401:
            raise SourceError("Jellyfin did not accept the API key. Create a new one in Jellyfin (Dashboard, API Keys) and paste it again.")
        if status == 403:
            raise SourceError("Jellyfin accepted the key but is not allowing this request.")
        if status == 404:
            raise SourceError("Jellyfin answered 404 for %s. If Jellyfin runs under a sub-path, include it in the address." % path)
        if status >= 400:
            raise SourceError("Jellyfin error (HTTP %d)" % status)
        return self._json(body)

    def refresh_library(self):
        """Ask Jellyfin to scan its libraries now (POST /Library/Refresh), so a new movie shows up at once."""
        if not self.key:
            raise SourceError("Set the Jellyfin API key in Settings first")
        status = 401
        for variant in ([self._variant] if self._variant else ["modern", "legacy"]):
            status, _, _ = self.fetch(self._url("/Library/Refresh"), self._headers(variant), method="POST", data=b"")
            if status not in (401, 403):
                self._variant = variant
                break
        if status >= 400:
            raise SourceError("Jellyfin did not start a library scan (HTTP %d)" % status)
        return True

    def ping(self):
        """Raises SourceError with a specific reason; otherwise returns name, version and movie count."""
        info = self._get("/System/Info/Public", auth=False)
        if not isinstance(info, dict) or not (info.get("Version") or info.get("ServerName")):
            raise SourceError("That address answered, but it does not look like a Jellyfin server.")
        self._get("/System/Info")  # needs a valid key
        movies = self._get("/Items", {"Recursive": "true", "IncludeItemTypes": "Movie", "Limit": 0})
        return {"name": info.get("ServerName", "Jellyfin"), "version": info.get("Version", ""),
                "movies": int(movies.get("TotalRecordCount", 0))}

    def status(self):
        """Never raises: a state for the UI. unset | unreachable | rejected | error | ok."""
        if not (self.raw_url or "").strip() and not self.key:
            return {"state": "unset", "message": "Not set up yet"}
        try:
            normalize_url(self.raw_url)
        except SourceError as exc:
            return {"state": "error", "message": str(exc)}
        try:
            info = self.ping()
        except SourceError as exc:
            msg = str(exc)
            state = "rejected" if "did not accept" in msg or "not allowing" in msg else (
                "unreachable" if msg.startswith(("Network problem", "The HTTPS")) else "error")
            return {"state": state, "message": msg}
        return dict(info, state="ok", message="Connected to %s %s with %d movies" % (info["name"], info["version"], info["movies"]))

    def _paged(self, params):
        start = 0
        while True:
            page = self._get("/Items", dict(params, StartIndex=start, Limit=500, Recursive="true"))
            items = page.get("Items") or []
            yield from items
            start += len(items)
            if not items or start >= int(page.get("TotalRecordCount", 0)):
                return

    def tmdb_ids(self, kind):
        """TMDB ids of everything of this kind already in the Jellyfin library."""
        types = "Movie" if kind == "movie" else "Series"
        ids = set()
        for it in self._paged({"IncludeItemTypes": types, "Fields": "ProviderIds"}):
            tid = (it.get("ProviderIds") or {}).get("Tmdb")
            if tid and str(tid).isdigit():
                ids.add(int(tid))
        return ids

    def movies(self):
        """Every movie Jellyfin has: name, year, TMDB id (or None) and the path of its file."""
        out = []
        for it in self._paged({"IncludeItemTypes": "Movie", "Fields": "ProviderIds,Path,ProductionYear"}):
            tid = (it.get("ProviderIds") or {}).get("Tmdb")
            out.append({"name": it.get("Name") or "", "year": str(it.get("ProductionYear") or ""),
                        "tmdb_id": int(tid) if tid and str(tid).isdigit() else None, "path": it.get("Path") or ""})
        return out
