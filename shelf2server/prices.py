"""Collection value: a price for each disc from CompSniper (eBay sold prices, searched by title and year) with eBay's
Browse API (current asking prices, searched by exact UPC) as the fallback.

Each person uses their own keys; nothing is bundled. The figure shown everywhere is the median, with the low, mean and
high kept for the movie page. Prices are US dollars. A price from CompSniper is what copies sold for ("sold"); a
price from eBay Browse is what sellers are asking ("asking"), and the app always says which.
"""
import base64
import json
import logging
import queue
import statistics
import threading
import time
import urllib.parse
from datetime import datetime, timezone

from .sources import LookupMiss, RateLimited, SourceError, parse_json

log = logging.getLogger("shelf2server.prices")

COMPSNIPER_SEARCH = "https://api.compsniper.com/v1/scrape"
COMPSNIPER_USAGE = "https://api.compsniper.com/v1/account/usage"
EBAY_TOKEN = "https://api.ebay.com/identity/v1/oauth2/token"
EBAY_SEARCH = "https://api.ebay.com/buy/browse/v1/item_summary/search"
EBAY_SCOPE = "https://api.ebay.com/oauth/api_scope"
MAX_COMPS = 40          # listings kept for the movie page
FRESH_DAYS = 30         # "Update prices" skips anything priced more recently than this


class QuotaExceeded(SourceError):
    """The CompSniper monthly quota is used up: stop a batch instead of failing every movie."""


def money(v):
    try:
        x = round(float(str(v).replace("$", "").replace(",", "").strip()), 2)
    except (TypeError, ValueError):
        return None
    return x if x > 0 else None


def trim(prices):
    """Drop wild outliers (a sealed box set, a $0.99 'case only' listing) once there are enough samples."""
    if len(prices) < 8:
        return list(prices)
    q1, _, q3 = statistics.quantiles(prices, n=4)
    iqr = q3 - q1
    lo, hi = q1 - 1.5 * iqr, q3 + 1.5 * iqr
    kept = [p for p in prices if lo <= p <= hi]
    return kept or list(prices)


def summarize(prices):
    p = trim(sorted(prices))
    if not p:
        return None
    return {"median": round(statistics.median(p), 2), "mean": round(statistics.fmean(p), 2), "low": round(min(p), 2),
            "high": round(max(p), 2), "count": len(p)}


def _https(url):
    return url if isinstance(url, str) and url.startswith("https://") and len(url) < 500 else ""


def default_query(disc):
    return " ".join(x for x in (disc.get("title") or "", str(disc.get("year") or ""), "DVD") if x).strip()


class CompSniper:
    def __init__(self, fetch, key):
        self.fetch, self.key = fetch, (key or "").strip()

    def _get(self, url):
        status, headers, body = self.fetch(url, {"Authorization": "Bearer " + self.key})
        data = parse_json(body)
        if status == 401:
            raise SourceError("CompSniper did not accept the API key. Check it in Settings.")
        if status == 429:
            if data.get("code") == "quota_exceeded":
                raise QuotaExceeded("Your CompSniper quota is used up for now.")
            raise RateLimited("CompSniper is asking us to slow down", int(headers.get("retry-after", "10") or 10))
        if status == 400:
            raise SourceError("CompSniper rejected the search: %s" % (data.get("error") or "bad request"))
        if status >= 500:
            raise SourceError("CompSniper could not get eBay results right now. Try again in a minute.")
        if status != 200:
            raise SourceError("CompSniper answered with an unexpected status (%s)" % status)
        return data

    def test(self):
        self._get(COMPSNIPER_USAGE)

    def comps(self, query):
        qs = urllib.parse.urlencode({"keyword": query, "sold": "true", "ebaySite": "ebay.com", "count": 60})
        out = []
        for it in self._get(COMPSNIPER_SEARCH + "?" + qs).get("items") or []:
            price = money(it.get("soldPrice"))
            if price is None or str(it.get("soldCurrency") or "USD").upper() != "USD":
                continue
            out.append({"price": price, "date": str(it.get("endedAt") or "")[:10], "condition": str(it.get("condition") or "")[:40],
                        "title": str(it.get("title") or "")[:120], "url": _https(it.get("url"))})
        return out


class EbayBrowse:
    def __init__(self, fetch, app_id, cert_id):
        self.fetch, self.app_id, self.cert_id = fetch, (app_id or "").strip(), (cert_id or "").strip()
        self._token, self._exp = "", 0.0

    def token(self):
        if self._token and time.time() < self._exp - 60:
            return self._token
        basic = base64.b64encode(("%s:%s" % (self.app_id, self.cert_id)).encode()).decode()
        body = urllib.parse.urlencode({"grant_type": "client_credentials", "scope": EBAY_SCOPE}).encode()
        status, _, raw = self.fetch(EBAY_TOKEN, {"Authorization": "Basic " + basic, "Content-Type": "application/x-www-form-urlencoded"}, "POST", body)
        data = parse_json(raw)
        if status in (400, 401) or not data.get("access_token"):
            raise SourceError("eBay did not accept the App ID and Cert ID. Use the production keys from developer.ebay.com.")
        self._token, self._exp = data["access_token"], time.time() + int(data.get("expires_in", 7200))
        return self._token

    @staticmethod
    def upc12(upc):
        d = "".join(c for c in str(upc or "") if c.isdigit())
        if len(d) == 13 and d.startswith("0"):
            d = d[1:]
        if len(d) != 12:
            raise LookupMiss("eBay can only search by a 12 digit UPC, and this movie has none.")
        return d

    def comps(self, upc):
        gtin = self.upc12(upc)
        for attempt in (1, 2):
            status, headers, raw = self.fetch(EBAY_SEARCH + "?" + urllib.parse.urlencode({"gtin": gtin, "limit": 50}),
                                              {"Authorization": "Bearer " + self.token(), "X-EBAY-C-MARKETPLACE-ID": "EBAY_US"})
            if status == 401 and attempt == 1:
                self._token = ""
                continue
            break
        if status == 429:
            raise RateLimited("eBay is asking us to slow down", int(headers.get("retry-after", "10") or 10))
        if status != 200:
            raise SourceError("eBay answered with status %s for that UPC" % status)
        out = []
        for it in parse_json(raw).get("itemSummaries") or []:
            pr = it.get("price") or {}
            price = money(pr.get("value"))
            if price is None or str(pr.get("currency") or "USD").upper() != "USD":
                continue
            out.append({"price": price, "date": "", "condition": str(it.get("condition") or "")[:40],
                        "title": str(it.get("title") or "")[:120], "url": _https(it.get("itemWebUrl"))})
        return out

    def test(self):
        self.token()


class PriceService:
    def __init__(self, app):
        self.app = app
        self.lock = threading.Lock()
        self.job = None
        self._cancel = False
        self._thread = None
        self._q = queue.Queue()
        self._worker = None
        self._ebay = None

    # -- clients ---------------------------------------------------------------------
    def compsniper(self):
        key = self.app.config.get("compsniper_key")
        return CompSniper(self.app.fetch, key) if key else None

    def ebay(self):
        a, c = self.app.config.get("ebay_app_id"), self.app.config.get("ebay_cert_id")
        if not (a and c):
            return None
        if not self._ebay or (self._ebay.app_id, self._ebay.cert_id) != (a.strip(), c.strip()):
            self._ebay = EbayBrowse(self.app.fetch, a, c)
        self._ebay.fetch = self.app.fetch
        return self._ebay

    def configured(self):
        return bool(self.compsniper() or self.ebay())

    def status(self):
        with self.lock:
            job = dict(self.job) if self.job else None
        if job:
            job["problems"] = list(job["problems"])
        return {"sources": {"compsniper": bool(self.compsniper()), "ebay": bool(self.ebay())},
                "auto": bool(self.app.config.get("price_auto")), "job": job}

    # -- one movie ------------------------------------------------------------------------
    def lookup(self, disc, query=None):
        """Comps for one disc: CompSniper sold prices first, then eBay asking prices by UPC."""
        notes, cs, eb = [], self.compsniper(), self.ebay()
        q = (query or disc.get("price_query") or "").strip() or default_query(disc)
        if cs:
            try:
                comps = cs.comps(q)
                if comps:
                    return "compsniper", "sold", comps, q
                notes.append("CompSniper found no sold copies for \"%s\"." % q)
            except QuotaExceeded as exc:
                notes.append(str(exc))
                if not eb:
                    raise
            except RateLimited:
                raise
            except SourceError as exc:
                notes.append(str(exc))
        if eb:
            try:
                comps = eb.comps(disc.get("upc"))
                if comps:
                    return "ebay", "asking", comps, q
                notes.append("eBay has no current listings for that UPC.")
            except LookupMiss as exc:
                notes.append(str(exc))
            except RateLimited:
                raise
            except SourceError as exc:
                notes.append(str(exc))
        if not (cs or eb):
            raise SourceError("Add a CompSniper key or eBay keys in Settings to look up prices.")
        raise SourceError(" ".join(notes) or "No prices were found.")

    def refresh(self, disc_id, query=None):
        """Look up and store the price. Returns the stored disc. A failure keeps the old price and records why."""
        db = self.app.db
        disc = db.get_disc(disc_id)
        if not disc:
            raise SourceError("Movie not found")
        if disc.get("library_type") != "commercial" or not disc.get("include_in_value", 1):
            raise SourceError("UPC-based pricing is disabled for this personal/archive item. Enable collection valuation in Edit only for a commercial release.")
        try:
            source, kind, comps, q = self.lookup(disc, query)
        except RateLimited as exc:
            self.app.sleep(min(exc.retry_after, 30))
            try:
                source, kind, comps, q = self.lookup(disc, query)
            except SourceError as exc2:
                db.set_price_note(disc_id, str(exc2))
                raise
        except SourceError as exc:
            if not isinstance(exc, QuotaExceeded):
                db.set_price_note(disc_id, str(exc))
            raise
        stats = summarize([c["price"] for c in comps])
        if not stats:
            db.set_price_note(disc_id, "Results had no usable prices.")
            raise SourceError("Results had no usable prices.")
        comps.sort(key=lambda c: (c["date"] or "", c["price"]), reverse=True)
        db.set_price(disc_id, stats, source, kind, comps[:MAX_COMPS], q if query or disc.get("price_query") else "",
                     "")                                    # a good price clears any earlier failure note
        return db.get_disc(disc_id)

    # -- on scan: one at a time in the background, so scanning stays fast ------------------------
    def queue(self, disc_id):
        if not (self.app.config.get("price_auto") and self.configured()):
            return
        self._q.put(disc_id)
        with self.lock:
            if not (self._worker and self._worker.is_alive()):
                self._worker = threading.Thread(target=self._drain, name="prices-scan", daemon=True)
                self._worker.start()

    def _drain(self):
        while True:
            try:
                i = self._q.get(timeout=2)
            except queue.Empty:
                return
            try:
                self.refresh(i)
            except SourceError:
                pass                      # the reason is stored on the movie; scanning must never be disturbed
            except Exception:
                log.exception("price lookup failed")
            finally:
                self._q.task_done()
            self.app.sleep(1.0)

    def wait_queue(self, timeout=20):
        end = time.time() + timeout
        while time.time() < end and (self._q.unfinished_tasks):
            time.sleep(0.02)

    # -- all movies --------------------------------------------------------------------------------
    def stale_ids(self, force=False):
        out = []
        cutoff = time.time() - FRESH_DAYS * 86400
        for d in self.app.db.priceable():
            if not force and d["price_at"]:
                try:
                    if datetime.strptime(d["price_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp() > cutoff:
                        continue
                except ValueError:
                    pass
            out.append(d["id"])
        return out

    def start(self, force=False):
        if not self.configured():
            raise SourceError("Add a CompSniper key or eBay keys in Settings to look up prices.")
        with self.lock:
            if self.job and self.job["status"] == "running":
                raise SourceError("Prices are already updating")
            ids = self.stale_ids(force)
            total_all = len(self.app.db.priceable())
            if not ids:
                raise SourceError("Every price is under %d days old. Open a movie and press Update price to refresh one." % FRESH_DAYS)
            self.job = {"status": "running", "total": len(ids), "index": 0, "current": "", "priced": 0, "failed": 0,
                        "skipped_fresh": total_all - len(ids), "problems": [], "stopped": "", "started_at": time.time(), "finished_at": None}
            self._cancel = False
            self._thread = threading.Thread(target=self._run, args=(ids,), name="prices", daemon=True)
            self._thread.start()
        return self.status()

    def cancel(self):
        with self.lock:
            self._cancel = True
            return bool(self.job and self.job["status"] == "running")

    def _run(self, ids):
        try:
            for n, i in enumerate(ids, 1):
                disc = self.app.db.get_disc(i)
                with self.lock:
                    if self._cancel:
                        self.job["status"] = "cancelled"
                        break
                    if disc:
                        self.job.update(index=n, current=disc["title"])
                if not disc:
                    continue
                try:
                    self.refresh(i)
                    with self.lock:
                        self.job["priced"] += 1
                except QuotaExceeded as exc:
                    with self.lock:
                        self.job["stopped"] = str(exc)
                    break
                except SourceError as exc:
                    with self.lock:
                        self.job["failed"] += 1
                        if len(self.job["problems"]) < 60:
                            self.job["problems"].append("%s: %s" % (disc["title"], exc))
                except Exception as exc:
                    log.exception("price lookup failed")
                    with self.lock:
                        self.job["failed"] += 1
                        self.job["problems"].append("%s: unexpected error" % disc["title"])
                self.app.sleep(1.0)
        finally:
            with self.lock:
                if self.job["status"] == "running":
                    self.job["status"] = "done"
                self.job["finished_at"] = time.time()
                self.job["current"] = ""

    def wait(self, timeout=60):
        t = self._thread
        if t:
            t.join(timeout)

    # -- tests for Settings ------------------------------------------------------------------------------
    def test(self, target):
        client = self.compsniper() if target == "compsniper" else self.ebay()
        if not client:
            raise SourceError("Enter the key first, then save it.")
        client.test()
