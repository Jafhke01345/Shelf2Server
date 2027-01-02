"""TheDiscDB (thediscdb.com): a community catalogue that says what every title on a disc is.

The app asks for the discs of one movie or series by its TMDB number, and picks the disc whose title sizes and
running times are the ones MakeMKV reports here. Only the TMDB number is sent. No key is needed. When the site is
unreachable, or does not know this disc, everything carries on as it would without it."""
import json
import logging
import re

from .sources import SourceError

log = logging.getLogger("shelf2server.discdb")
URL = "https://thediscdb.com/graphql"
MAX_ANSWER = 20 * 1024 * 1024
QUERY = """query Discs($tmdb: String!, $type: String!) {
  mediaItems(where: { externalids: { tmdb: { eq: $tmdb } }, type: { eq: $type } }) {
    nodes {
      releases {
        title
        discs {
          name
          titles { duration size item { title type season episode } }
        }
      }
    }
  }
}"""


def _seconds(text):
    try:
        parts = [int(p) for p in str(text).split(":")]
    except ValueError:
        return 0
    return sum(p * 60 ** n for n, p in enumerate(reversed(parts)))


def _number(value):
    m = re.match(r"\s*(\d+)(?:\s*-\s*E?(\d+))?", str(value or ""), re.I)
    return (int(m.group(1)), int(m.group(2) or m.group(1))) if m else (0, 0)


def parse_discs(data):
    """The GraphQL answer as a list of discs: {"release", "name", "titles": [...]}. Bad rows are left out."""
    discs = []
    try:
        for node in data["data"]["mediaItems"]["nodes"]:
            for release in node.get("releases") or []:
                for disc in release.get("discs") or []:
                    titles = []
                    for t in disc.get("titles") or []:
                        item = t.get("item") or {}
                        episode, last = _number(item.get("episode"))
                        titles.append({"seconds": _seconds(t.get("duration")), "size": int(t.get("size") or 0),
                                       "type": str(item.get("type") or ""), "name": str(item.get("title") or "")[:150],
                                       "season": _number(item.get("season"))[0], "episode": episode, "last": last})
                    discs.append({"release": str(release.get("title") or ""), "name": str(disc.get("name") or ""), "titles": titles})
    except (KeyError, TypeError, ValueError, AttributeError):
        return []
    return discs


def _same(mine, theirs):
    return (theirs["size"] > 0 and abs(mine["size"] - theirs["size"]) <= theirs["size"] * 0.002
            and abs(mine["seconds"] - theirs["seconds"]) <= 2)


def match(discs, titles):
    """Which catalogued disc is this? Returns ({MakeMKV title id: what it is}, "release, disc") or ({}, "")."""
    found = []
    for disc in discs:
        pairs, unused = {}, [t for t in disc["titles"] if t["type"]]
        for mine in titles:
            for theirs in unused:
                if _same(mine, theirs):
                    pairs[mine["id"]] = theirs
                    unused.remove(theirs)
                    break
        known = len(pairs) + len(unused)
        # One matching title is enough only for a disc that has just the one; otherwise chance could decide.
        if pairs and (len(pairs) >= 2 or known == 1) and len(pairs) >= known * 0.6:
            found.append((len(pairs), len(pairs) / known, pairs, ", ".join(x for x in (disc["release"], disc["name"]) if x)))
    if not found:
        return {}, ""
    found.sort(key=lambda f: (f[0], f[1]), reverse=True)
    best = found[0]
    rivals = [f[2] for f in found[1:] if f[:2] == best[:2]]
    # Editions that are equally close must agree about a title, or nothing is claimed about it.
    keys = ("type", "season", "episode", "last")
    agreed = {k: v for k, v in best[2].items()
              if all(k not in r or all(r[k][x] == v[x] for x in keys) for r in rivals)}
    return agreed, best[3] if agreed else ""


class DiscDb:
    def __init__(self, app):
        self.app = app

    def identify(self, tmdb_id, kind, titles):
        """({MakeMKV title id: {"type", "name", "season", "episode", "last"}}, which disc). Never raises."""
        if not self.app.config.get("discdb_enabled") or not tmdb_id or not titles:
            return {}, ""
        body = json.dumps({"query": QUERY, "variables": {"tmdb": str(tmdb_id), "type": "Series" if kind == "tv" else "Movie"}})
        try:
            status, _, answer = self.app.fetch(URL, {"Content-Type": "application/json"}, "POST", body.encode(), 15)
            if status != 200 or len(answer) > MAX_ANSWER:
                log.info("TheDiscDB answered %s (%d bytes); carrying on without it", status, len(answer))
                return {}, ""
            return match(parse_discs(json.loads(answer.decode("utf-8"))), titles)
        except (SourceError, ValueError, UnicodeDecodeError, OSError) as exc:
            log.info("TheDiscDB not used: %s", exc)
            return {}, ""
