"""CSV export/import. Import also understands the CSV from the original single-page tool."""
import csv
import io
import re

from .cleaning import canonical_upc
from .db import DuplicateError

COLUMNS = ["upc", "kind", "title", "year", "tmdb_id", "runtime", "genres", "rating", "director",
           "cast", "plot", "notes", "folder", "library_type", "custom_category", "include_in_value"]
ALIASES = {"tmdb": "tmdb_id", "tmdbid": "tmdb_id", "cast": "cast_names"}


def _safe_cell(v):
    """Stop spreadsheet apps treating a cell as a formula."""
    s = "" if v is None else str(v)
    risky = s[:1] in ("=", "+", "@", "\t", "\r") or (s[:1] == "-" and not re.fullmatch(r"-\d+(\.\d+)?", s))
    return "'" + s if risky else s


def export_csv(discs):
    out = io.StringIO()
    w = csv.writer(out, lineterminator="\r\n")
    w.writerow(COLUMNS)
    for d in discs:
        row = []
        for c in COLUMNS:
            v = d.get("cast_names" if c == "cast" else c)
            row.append(_safe_cell(v))
        w.writerow(row)
    return out.getvalue()


def import_csv(db, text):
    text = text.lstrip("\ufeff")
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise ValueError("That file is empty")
    names = {(f or "").strip().lower(): f for f in reader.fieldnames}
    if "title" not in names:
        raise ValueError("That does not look like a Shelf2Server CSV (no title column)")
    added = updated = 0
    errors = []
    for n, row in enumerate(reader, start=2):
        rec = {}
        for lower, orig in names.items():
            key = ALIASES.get(lower, lower)
            val = (row.get(orig) or "").strip()
            if val.startswith("'") and val[1:2] in ("=", "+", "@", "-"):
                val = val[1:]
            rec[key] = val
        rec["upc"] = canonical_upc(rec.get("upc", "")) or None
        try:
            same = None if rec["upc"] else db.find_disc_without_upc(rec)
            if same:
                db.update_disc(same["id"], dict(rec, upc=None))
                created = False
            else:
                _, created = db.upsert_disc(rec)
            added, updated = (added + 1, updated) if created else (added, updated + 1)
        except (ValueError, DuplicateError) as exc:
            errors.append("Row %d: %s" % (n, exc))
    return {"added": added, "updated": updated, "errors": errors[:20]}
