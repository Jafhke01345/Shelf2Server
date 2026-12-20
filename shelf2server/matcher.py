"""Turns a messy retail title into TMDB candidates, and decides when a match is safe to auto-accept."""
from dataclasses import dataclass, field

from .cleaning import clean_title, normalize
from .sources import result_title, result_year


@dataclass
class SearchResult:
    results: list = field(default_factory=list)
    query: str = ""        # the query that finally produced results
    title: str = ""        # fully cleaned title
    year: str = ""         # year hint from the retail title, if any
    shortened: bool = False  # True when we had to drop words to get a hit


def brief(r):
    return {"id": r.get("id"), "title": result_title(r), "year": result_year(r),
            "poster": r.get("poster_path") or "", "overview": (r.get("overview") or "")[:300]}


def search_candidates(tmdb, raw_title, kind):
    """Try the cleaned title first, then progressively shorter forms."""
    title, year = clean_title(raw_title)
    if not title:
        return SearchResult(title=title, year=year)
    queries = []

    def add(q):
        q = q.strip()
        if q and q not in queries:
            queries.append(q)

    add(title)
    import re
    add(re.split(r"\s*[:\-\u2013]\s+", title)[0])
    words = title.split()
    for n in range(len(words) - 1, 0, -1):
        if len(queries) >= 7:
            break
        add(" ".join(words[:n]))
    for q in queries:
        res = tmdb.search(q, kind, year) if year else []
        if not res:
            res = tmdb.search(q, kind)
        if res:
            if year:
                hit = [r for r in res if result_year(r) == year]
                res = hit + [r for r in res if r not in hit]
            return SearchResult(res, q, title, year, q != title)
    return SearchResult([], title, title, year, False)


def confident_match(sr):
    """Return the one result we are sure about, else None (the disc goes to the review queue)."""
    if not sr.results or sr.shortened:
        return None
    want = normalize(sr.title)
    exact = [r for r in sr.results
             if normalize(result_title(r)) == want or normalize(r.get("original_title") or r.get("original_name") or "") == want]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1 and sr.year:
        same_year = [r for r in exact if result_year(r) == sr.year]
        if len(same_year) == 1:
            return same_year[0]
    return None
