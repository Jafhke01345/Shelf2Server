"""Background scan pipeline: barcode -> retail title -> TMDB match -> saved disc (or review queue)."""
import logging
import queue
import threading

from .cleaning import canonical_upc, check_digit_ok, upc_variants
from .db import DuplicateError
from .matcher import brief, confident_match, search_candidates
from .sources import LookupMiss, RateLimited, SourceError

log = logging.getLogger("shelf2server.scanner")
MAX_ATTEMPTS = 5


class ScanService:
    def __init__(self, app):
        self.app = app
        self.q = queue.Queue()
        self._stop = threading.Event()
        self._thread = None

    # -- lifecycle ------------------------------------------------------------
    def start(self):
        for sid in self.app.db.pending_scan_ids():  # survive restarts
            self.q.put(sid)
        self._thread = threading.Thread(target=self._loop, name="scanner", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        self.q.put(None)

    def _loop(self):
        while not self._stop.is_set():
            sid = self.q.get()
            if sid is None:
                break
            try:
                self.run_once(sid)
            except Exception:
                log.exception("scan %s crashed", sid)
                self.app.db.update_scan(sid, status="failed", message="Unexpected error. See the log, then retry.")

    # -- API ------------------------------------------------------------------
    def submit(self, raw_upc, kind="movie"):
        db = self.app.db
        upc = canonical_upc(raw_upc)
        if not 8 <= len(upc) <= 14:
            raise ValueError("A UPC has 12 digits (some discs use 13). Check the number.")
        if not check_digit_ok(upc):
            raise ValueError("That barcode's last digit does not check out. It was probably mistyped or misread.")
        for variant in upc_variants(upc):
            disc = db.find_disc_by_upc(variant)
            if disc:
                label = disc["title"] + (" (%s)" % disc["year"] if disc["year"] else "")
                return db.add_scan(upc, kind, "duplicate", "Already in your library: " + label, disc["id"])
        open_scan = db.find_open_scan(upc)
        if open_scan:
            return open_scan
        scan = db.add_scan(upc, kind, "queued", "Waiting…")
        self.q.put(scan["id"])
        return scan

    def retry(self, scan_id):
        scan = self.app.db.get_scan(scan_id)
        if not scan or scan["status"] not in ("failed", "review"):
            raise ValueError("Only failed or review scans can be retried")
        scan = self.app.db.update_scan(scan_id, status="queued", message="Waiting…", attempts=0)
        self.q.put(scan_id)
        return scan

    def dismiss(self, scan_id):
        return self.app.db.update_scan(scan_id, status="dismissed")

    def confirm(self, scan_id, tmdb_id=None, manual=None, kind=None):
        db = self.app.db
        scan = db.get_scan(scan_id)
        if not scan or scan["status"] not in ("review", "failed"):
            raise ValueError("That scan is not waiting for review")
        kind = "tv" if (kind or scan["kind"]) == "tv" else "movie"
        if tmdb_id:
            meta = self.app.tmdb().details(tmdb_id, kind)
        else:
            m = manual or {}
            if not str(m.get("title", "")).strip():
                raise ValueError("Enter a title or pick one of the matches")
            meta = {k: m.get(k, "") for k in ("title", "year", "runtime", "genres", "rating", "director", "cast_names", "plot")}
        disc = self._save(meta, scan["upc"], kind)
        db.update_scan(scan_id, status="saved", disc_id=disc["id"], kind=kind, message="Saved: " + _label(disc))
        return disc

    # -- pipeline ---------------------------------------------------------------
    def _save(self, meta, upc, kind):
        data = dict(meta, upc=upc, kind=kind)
        try:
            disc = self.app.db.add_disc(data)
            self.app.prices.queue(disc["id"])
            autorip = getattr(self.app, "autorip", None)
            if autorip:
                autorip.on_saved(disc)
            return disc
        except DuplicateError:
            return self.app.db.find_disc_by_upc(upc)

    def _barcode(self, upc):
        cached = self.app.db.cache_get(upc)
        if cached:
            return cached
        info = self.app.upc_source().lookup(upc)
        self.app.db.cache_put(upc, info)
        return info

    def _requeue(self, scan, exc):
        db = self.app.db
        if scan["attempts"] >= MAX_ATTEMPTS:
            return db.update_scan(scan["id"], status="failed", message=str(exc) + ". Gave up after several tries. Retry later.")
        wait = min(exc.retry_after, 60)
        queued = db.update_scan(scan["id"], status="queued", message="%s. Retrying in %ds…" % (exc, wait))
        self.app.sleep(wait)
        self.q.put(scan["id"])
        return queued

    def run_once(self, scan_id):
        db = self.app.db
        scan = db.get_scan(scan_id)
        if not scan or scan["status"] not in ("queued", "working"):
            return scan
        scan = db.update_scan(scan_id, status="working", attempts=scan["attempts"] + 1, message="Looking up barcode…")
        kind = scan["kind"]
        try:
            info = self._barcode(scan["upc"])
        except RateLimited as exc:
            return self._requeue(scan, exc)
        except LookupMiss as exc:
            return db.update_scan(scan_id, status="failed", message=str(exc) + ". Type the title yourself in Review.")
        except SourceError as exc:
            return db.update_scan(scan_id, status="failed", message=str(exc))
        raw = info.get("title") or ""
        db.update_scan(scan_id, raw_title=raw, message="Matching on TMDB…")
        tmdb = self.app.tmdb()
        if not tmdb.configured:
            return db.update_scan(scan_id, status="review", message="Add a TMDB key in Settings to match titles automatically.")
        try:
            sr = search_candidates(tmdb, raw, kind)
            best = confident_match(sr)
            cands = [brief(r) for r in sr.results[:8]]
            if best and self.app.config.get("auto_save"):
                disc = self._save(tmdb.details(best["id"], kind), scan["upc"], kind)
                return db.update_scan(scan_id, status="saved", disc_id=disc["id"], candidates=cands,
                                      message="Saved: " + _label(disc))
        except RateLimited as exc:
            return self._requeue(scan, exc)
        except SourceError as exc:
            return db.update_scan(scan_id, status="failed", message=str(exc))
        if best:
            cands.sort(key=lambda c: c["id"] != best["id"])
            msg = "Ready to confirm."
        elif cands:
            msg = "Not sure which title this is. Pick the right one."
        else:
            msg = "No TMDB match for \u201c%s\u201d. Search again or type the title." % (sr.title or raw)
        notifier = getattr(self.app, "notifier", None)
        if notifier:
            notifier.send("review", "Disc needs review", "%s (UPC %s): %s" % (sr.title or raw or "A disc", scan["upc"], msg))
        return db.update_scan(scan_id, status="review", candidates=cands, message=msg)


def _label(disc):
    return disc["title"] + (" (%s)" % disc["year"] if disc["year"] else "")
