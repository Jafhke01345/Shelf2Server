"""Clients for the outside world: UPCitemdb (barcode -> retail title) and TMDB (title -> metadata)."""
import json
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

USER_AGENT = "Shelf2Server/1.9.0 (+self-hosted)"


class SourceError(Exception):
    """A lookup failed for a reason worth showing to the user."""


class LookupMiss(SourceError):
    """The source answered, but has nothing for this query."""


class RateLimited(SourceError):
    def __init__(self, message, retry_after=30):
        super().__init__(message)
        self.retry_after = retry_after


def default_fetch(url, headers=None, method="GET", data=None, timeout=20):
    """Returns (status, lower-cased headers, body bytes). Only network failures raise."""
    h = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    h.update(headers or {})
    try:
        req = urllib.request.Request(url, data=data, headers=h, method=method)
    except ValueError:
        raise SourceError("That web address looks wrong: %s" % url.split("?")[0])
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read()
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in e.headers.items()}, e.read() or b""
    except (urllib.error.URLError, OSError, TimeoutError) as e:
        host = urllib.parse.urlparse(url).netloc
        reason = getattr(e, "reason", e)
        if isinstance(reason, ssl.SSLCertVerificationError):
            raise SourceError("The HTTPS certificate of %s is not trusted (self-signed?). On a home network, use an http:// address instead." % host)
        raise SourceError("Network problem reaching %s (%s)" % (host, reason))


def parse_json(body):
    try:
        return json.loads(body.decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        return {}


class RateLimiter:
    """Keeps requests at least `interval` seconds apart (shared across threads)."""

    def __init__(self, interval=0.0, clock=time.monotonic, sleep=time.sleep):
        self.interval = interval
        self._clock, self._sleep = clock, sleep
        self._next = 0.0
        self._lock = threading.Lock()

    def wait(self):
        with self._lock:
            now = self._clock()
            delay = max(0.0, self._next - now)
            self._next = max(now, self._next) + self.interval
        if delay:
            self._sleep(delay)


def _retry_after(headers, default=30):
    try:
        return max(1, min(int(float(headers.get("retry-after", default))), 300))
    except (TypeError, ValueError):
        return default


class UpcItemDb:
    TRIAL = "https://api.upcitemdb.com/prod/trial/lookup"
    PAID = "https://api.upcitemdb.com/prod/v1/lookup"

    def __init__(self, fetch, key="", limiter=None):
        self.fetch, self.key = fetch, key
        self.limiter = limiter or RateLimiter(0)

    def lookup(self, upc):
        """Returns {title, brand, desc, img}. Raises LookupMiss / RateLimited / SourceError."""
        tries = [upc] + (["0" + upc] if len(upc) == 12 else [])
        last = ""
        for code in tries:
            self.limiter.wait()
            headers = {"user_key": self.key, "key_type": "3scale"} if self.key else {}
            status, hdrs, body = self.fetch((self.PAID if self.key else self.TRIAL) + "?upc=" + urllib.parse.quote(code), headers)
            data = parse_json(body)
            if status == 429:
                raise RateLimited("The barcode database is rate limiting requests", _retry_after(hdrs))
            if status in (401, 403):
                raise SourceError("The barcode database rejected the request (HTTP %d). Check your UPCitemdb key." % status)
            items = data.get("items") or []
            if status == 200 and items:
                it = items[0]
                return {"title": it.get("title") or "", "brand": it.get("brand") or "",
                        "desc": it.get("description") or "", "img": (it.get("images") or [""])[0]}
            if status >= 500:
                raise SourceError("The barcode database is having problems (HTTP %d)" % status)
            last = data.get("message") or ""
        raise LookupMiss("No entry for that UPC in the barcode database" + (" (%s)" % last if last else ""))


def result_title(r):
    return r.get("title") or r.get("name") or ""


def result_year(r):
    return (r.get("release_date") or r.get("first_air_date") or "")[:4]


def normalize_details(d, kind):
    """Flatten a TMDB details response (with credits and certifications appended)."""
    credits = d.get("credits") or {}
    if kind == "movie":
        runtime = d.get("runtime")
        us = next((x for x in (d.get("release_dates") or {}).get("results", []) if x.get("iso_3166_1") == "US"), None)
        rating = next((c["certification"] for c in (us or {}).get("release_dates", []) if c.get("certification")), "")
        director = ", ".join(c["name"] for c in credits.get("crew", []) if c.get("job") == "Director")
        date = d.get("release_date") or ""
    else:
        runtime = (d.get("episode_run_time") or [None])[0]
        us = next((x for x in (d.get("content_ratings") or {}).get("results", []) if x.get("iso_3166_1") == "US"), None)
        rating = (us or {}).get("rating", "")
        director = ", ".join(c["name"] for c in d.get("created_by", []))
        date = d.get("first_air_date") or ""
    return {
        "title": d.get("title") or d.get("name") or "",
        "year": date[:4],
        "tmdb_id": d.get("id"),
        "runtime": "%s min" % runtime if runtime else "",
        "genres": ", ".join(g["name"] for g in d.get("genres", [])),
        "rating": rating,
        "director": director,
        "cast_names": ", ".join(c["name"] for c in credits.get("cast", [])[:8]),
        "plot": d.get("overview") or "",
        "poster_path": d.get("poster_path") or "",
    }


class Tmdb:
    API = "https://api.themoviedb.org/3"
    IMG = "https://image.tmdb.org/t/p/"

    def __init__(self, fetch, key, language="en-US"):
        self.fetch, self.key, self.language = fetch, (key or "").strip(), language

    @property
    def configured(self):
        return bool(self.key)

    def _get(self, path, params=None):
        if not self.key:
            raise SourceError("Add your TMDB API key in Settings first")
        q = dict(params or {}, language=self.language)
        headers = {}
        if len(self.key) > 40:  # v4 read-access token
            headers["Authorization"] = "Bearer " + self.key
        else:
            q["api_key"] = self.key
        status, hdrs, body = self.fetch(self.API + path + "?" + urllib.parse.urlencode(q), headers)
        if status == 401:
            raise SourceError("TMDB rejected the API key. Check it in Settings.")
        if status == 429:
            raise RateLimited("TMDB is rate limiting requests", _retry_after(hdrs, 5))
        if status == 404:
            raise LookupMiss("TMDB has no such title")
        if status >= 400:
            raise SourceError("TMDB error (HTTP %d)" % status)
        return parse_json(body)

    def search(self, query, kind, year=""):
        p = {"query": query, "include_adult": "false"}
        if year:
            p["year" if kind == "movie" else "first_air_date_year"] = year
        return self._get("/search/" + kind, p).get("results") or []

    def details(self, tmdb_id, kind):
        append = "credits,release_dates" if kind == "movie" else "credits,content_ratings"
        return normalize_details(self._get("/%s/%d" % (kind, int(tmdb_id)), {"append_to_response": append}), kind)

    def season(self, tv_id, number):
        """[{number, name, runtime, overview}] for one season."""
        rows = self._get("/tv/%d/season/%d" % (int(tv_id), int(number))).get("episodes") or []
        return [{"number": int(e["episode_number"]), "name": str(e.get("name") or ""), "runtime": int(e.get("runtime") or 0),
                 "overview": str(e.get("overview") or "")[:160]} for e in rows if e.get("episode_number")]

    def download_image(self, path, size="w342"):
        status, _, body = self.fetch(self.IMG + size + "/" + path.lstrip("/"), {"Accept": "image/*"})
        if status != 200 or not body:
            raise SourceError("Could not download the poster (HTTP %d)" % status)
        return body
