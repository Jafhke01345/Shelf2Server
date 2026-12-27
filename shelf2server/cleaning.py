"""Pure helpers: barcode validation and retail-title cleanup."""
import re
import unicodedata

# Words that only ever describe the disc: dropped wherever they appear.
FORMAT_NOISE = (
    r"dvd|blu-?ray|4k|uhd|widescreen|full[ -]?(?:screen|frame)|ntsc|region\s*\d|subtitled|bilingual|"
    r"\d+-?disc(?: set)?|digital copy|ultraviolet|\d+(?:st|nd|rd|th) anniversary"
)
# Words that are also real titles ("Uncut Gems"): dropped only from the end of the title or inside brackets.
EDITION_NOISE = (
    r"special|deluxe|collector'?s|limited|ultimate|platinum|signature|anniversary|edition|version|extended|"
    r"unrated|uncut|theatrical|director'?s cut|remastered|restored|combo"
)
_NOISE_G = re.compile(r"\b(?:%s)\b" % FORMAT_NOISE, re.I)
_NOISE_T = re.compile(r"\b(?:%s|%s|ws|fs)\b" % (FORMAT_NOISE, EDITION_NOISE), re.I)
_NOISE_END = re.compile(r"(?<![\w'])(?:%s)[\s\-\u2013:,&/+]*$" % EDITION_NOISE, re.I)
_YEAR = re.compile(r"[\(\[]\s*((?:19|20)\d{2})\s*[\)\]]")
_BRACKET = re.compile(r"[\(\[][^\)\]]*[\)\]]")
_EMPTY = re.compile(r"[\(\[]\s*[\)\]]")
_TRAIL = re.compile(r"[\s\-\u2013:,&/+]+$")
_LEAD = re.compile(r"^[\s\-\u2013:,&/+]+")


def digits_only(value):
    return re.sub(r"\D", "", value or "")


def canonical_upc(value):
    """Digits only; a 13-digit code with a leading zero is the same as its 12-digit UPC-A."""
    d = digits_only(value)
    if len(d) == 13 and d.startswith("0"):
        d = d[1:]
    return d


def upc_variants(upc):
    """Forms of the same code a database might use."""
    out = [upc]
    if len(upc) == 12:
        out.append("0" + upc)
    return out


def check_digit_ok(code):
    """GS1 check digit for EAN-8, UPC-A and EAN-13. Other lengths pass."""
    if len(code) not in (8, 12, 13) or not code.isdigit():
        return True
    if len(code) == 8 and _upce_ok(code):
        return True
    return _gs1_ok(code)


def _upce_ok(code):
    """UPC-E is a zero-suppressed UPC-A: its check digit belongs to the expanded form."""
    system, d, check = code[0], code[1:7], code[7]
    if system not in "01":
        return False
    last = d[5]
    if last in "012":
        body = d[:2] + last + "0000" + d[2:5]
    elif last == "3":
        body = d[:3] + "00000" + d[3:5]
    elif last == "4":
        body = d[:4] + "00000" + d[4]
    else:
        body = d[:5] + "0000" + last
    return _gs1_ok(system + body + check)


def _gs1_ok(code):
    digits = [int(c) for c in code]
    check = digits.pop()
    total, weight = 0, 3
    for d in reversed(digits):
        total += d * weight
        weight = 4 - weight
    return (10 - total % 10) % 10 == check


def clean_title(raw):
    """Strip retail noise ("(Widescreen)", "20th Anniversary Deluxe Edition"...).

    Returns (title, year_hint). The year is only taken from "(1988)" or "[1988]"
    so titles such as "2001: A Space Odyssey" are left alone.
    """
    t = raw or ""
    year = ""

    def grab_year(m):
        nonlocal year
        year = m.group(1)
        return " "

    t = _YEAR.sub(grab_year, t)
    t = _BRACKET.sub(lambda m: " " if _NOISE_T.search(m.group(0)) else m.group(0), t)
    t = _NOISE_G.sub(" ", t)
    t = _EMPTY.sub(" ", t)
    t = re.sub(r"\s{2,}", " ", t)
    t = _LEAD.sub("", _TRAIL.sub("", t.strip())).strip()
    while True:
        cut = _TRAIL.sub("", _NOISE_END.sub("", t)).strip()
        if cut == t or not cut or cut.lower() in ("the", "a", "an"):
            break
        t = cut
    return t, year


def normalize(value):
    """Loose form for comparing titles: no accents, case, punctuation or leading 'the'."""
    s = unicodedata.normalize("NFKD", value or "")
    s = "".join(c for c in s if not unicodedata.combining(c)).lower().replace("&", " and ")
    s = re.sub(r"[^a-z0-9]+", " ", s).strip()
    return re.sub(r"^the ", "", s)


_BAD_FS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def safe_name(value, limit=150):
    s = _BAD_FS.sub("", value or "")
    s = re.sub(r"\s+", " ", s).strip().rstrip(". ")
    return s[:limit].rstrip(". ")


def folder_name(title, year="", tmdb_id=None):
    name = safe_name(title)
    if not name:
        return ""
    if year:
        name += " (%s)" % safe_name(str(year), 4)
    if tmdb_id:
        name += " [tmdbid-%s]" % int(tmdb_id)
    return name
