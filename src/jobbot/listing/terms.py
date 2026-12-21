"""Work term inference: "Summer 2027", "Winter 2027", "Full-time 2027"."""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import date

UNKNOWN_TERM = "Unknown"
FULL_TIME = "Full-time"

_SEASONS = {
    "summer": "Summer",
    "winter": "Winter",
    "fall": "Fall",
    "autumn": "Fall",
    "spring": "Spring",
}
# Co-op postings give start months: January is the winter term, and so on.
_MONTH_SEASONS = {
    "january": "Winter",
    "jan": "Winter",
    "may": "Summer",
    "june": "Summer",
    "september": "Fall",
    "sept": "Fall",
    "sep": "Fall",
}
_SEASON = r"(?:summer|winter|fall|autumn|spring)"
_YEAR = r"(?:20\d{2}|['’]\d{2})"
_SEP = r"[\s\-_/,:()]*"
_FILLER = rf"(?:{_SEP}(?:term|intern(?:ship)?s?|co-?op|program|semester|start|of)){{0,3}}"

_SEASON_YEAR = re.compile(
    rf"\b(?P<seasons>{_SEASON}(?:{_SEP}(?:or|and|&)?{_SEP}{_SEASON})*){_FILLER}{_SEP}(?P<year>{_YEAR})\b",
    re.I,
)
_YEAR_SEASON = re.compile(rf"\b(?P<year>20\d{{2}}){_SEP}(?P<seasons>{_SEASON})\b", re.I)
_MONTH_YEAR = re.compile(
    rf"\b(?P<month>{'|'.join(_MONTH_SEASONS)})\.?{_SEP}(?P<year>20\d{{2}})\b", re.I
)
_ANY_YEAR = re.compile(r"\b(20[2-3]\d)\b")
_FULL_TIME_YEAR = re.compile(
    r"\b(?P<a>20[2-3]\d)\b[^.\n]{0,30}\b(?:new grad|graduate|university grad|full[\s-]?time|start)"
    r"|\b(?:new grad\w*|graduate|university grad\w*|full[\s-]?time|start)\b[^.\n]{0,30}\b(?P<b>20[2-3]\d)\b",
    re.I,
)
# "graduating between Fall 2027 and Spring 2028" is about the candidate.
_GRADUATION = re.compile(r"graduat|degree|class of|expected|enrolled|returning|complet", re.I)

# (month, day) on which a term is over.
_TERM_END = {
    "Winter": (4, 30),
    "Spring": (6, 15),
    "Summer": (8, 31),
    "Fall": (12, 15),
    FULL_TIME: (12, 31),
}
_ORDER = {"Winter": 0, "Spring": 1, "Summer": 2, "Fall": 3, FULL_TIME: 4}
_TERM = re.compile(rf"^({'|'.join(_TERM_END)}) (20\d{{2}})$")


def _year(raw: str) -> str:
    return raw if len(raw) == 4 else f"20{raw[-2:]}"


def find_terms(text: str | None, *, employer_prose: bool = False) -> list[str]:
    """Every "<Season> <Year>" in the text, in order of appearance.

    `employer_prose` skips mentions that sit next to graduation wording, which
    descriptions are full of and titles are not.
    """
    if not text:
        return []
    hits: list[tuple[int, str]] = []

    def add(match: re.Match[str], season: str, year: str) -> None:
        if employer_prose:
            before = text[max(0, match.start() - 90) : match.start()]
            if _GRADUATION.search(before.rsplit(". ", 1)[-1]):
                return
        hits.append((match.start(), f"{season} {_year(year)}"))

    for pattern in (_SEASON_YEAR, _YEAR_SEASON):
        for match in pattern.finditer(text):
            for season in re.findall(_SEASON, match["seasons"], re.I):
                add(match, _SEASONS[season.lower()], match["year"])
    if not hits:
        for match in _MONTH_YEAR.finditer(text):
            add(match, _MONTH_SEASONS[match["month"].lower()], match["year"])
    return list(dict.fromkeys(term for _, term in sorted(hits, key=lambda hit: hit[0])))


def is_past(term: str, today: date) -> bool:
    match = _TERM.match(term)
    if not match:
        return False
    month, day = _TERM_END[match[1]]
    return today > date(int(match[2]), month, day)


def _roll_winter(term: str, posted: date | None) -> str:
    """A "Winter 2026" role posted in November 2026 starts in January 2027.

    Some employers name the winter term after the year it is advertised in.
    Terms here are named after the year they run in, so shift those by one.
    """
    match = _TERM.match(term)
    if match and match[1] == "Winter" and posted and posted > date(int(match[2]), 7, 1):
        return f"Winter {int(match[2]) + 1}"
    return term


def _pick(terms: Iterable[str], today: date, posted: date | None) -> str | None:
    """Earliest term that is not over yet; the latest past one if all are."""
    rolled = [_roll_winter(term, posted) for term in terms]
    ranked = sorted(rolled, key=lambda t: (int(t[-4:]), _ORDER[t.rsplit(" ", 1)[0]]))
    upcoming = [term for term in ranked if not is_past(term, today)]
    if upcoming:
        return upcoming[0]
    return ranked[-1] if ranked else None


def infer_term(
    *,
    titles: Iterable[str | None],
    description: str | None,
    stored: str | None,
    new_grad: bool,
    posted: date | None,
    today: date,
) -> str:
    """Best term for a role: title first, then the employer's text, then the feed."""
    titles = [t for t in titles if t]
    if new_grad:
        for text in (*titles, description):
            for match in _FULL_TIME_YEAR.finditer(text or ""):
                window = (text or "")[max(0, match.start() - 60) : match.end()]
                if text is description and _GRADUATION.search(window):
                    continue
                return f"{FULL_TIME} {match['a'] or match['b']}"
        years = [year[1] for title in titles if (year := _ANY_YEAR.search(title))]
        return f"{FULL_TIME} {years[0]}" if years else FULL_TIME

    for title in titles:
        term = _pick(find_terms(title), today, posted)
        if term:
            return term
    feed_terms = [t for t in (part.strip() for part in (stored or "").split(";")) if _TERM.match(t)]
    prose = find_terms(description, employer_prose=True)
    # Descriptions mention several dates. Agreeing with the feed settles it.
    agreed = [t for t in prose if t in feed_terms]
    for terms in (agreed, prose[:1], feed_terms):
        term = _pick(terms, today, posted)
        if term:
            return term
    for title in titles:
        year = _ANY_YEAR.search(title)
        if year:
            return year[1]
    return UNKNOWN_TERM


def term_is_over(term: str, today: date) -> bool:
    """is_past, plus bare years such as "2025"."""
    if re.fullmatch(r"20\d{2}", term):
        return int(term) < today.year
    return is_past(term, today)
