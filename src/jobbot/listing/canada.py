"""Recognize Canadian locations without catching Vancouver, WA or Ontario, CA."""

from __future__ import annotations

import re
import unicodedata

from jobbot.scoring.locations import LOCATION_ALIASES

# The places the Canada section is for. These get past a guild's location
# filter even when it does not name them.
_TARGET_CITIES = (
    *(a for a in LOCATION_ALIASES["toronto"]),
    "waterloo",
    "kitchener",
    "vancouver",
    "burnaby",
    "montreal",
)
_PROVINCE_NAMES = (
    "ontario|british columbia|quebec|alberta|manitoba|saskatchewan|nova scotia|new brunswick"
)
_PROVINCE_CODES = "on|bc|qc|ab|mb|sk|ns|nb|nl|pe"

_CANADA = re.compile(r"\bcanada\b|\bcanadian\b")
_PROVINCE = re.compile(rf",\s*(?:{_PROVINCE_CODES})\b|\b(?:{_PROVINCE_NAMES})\b")
_CITY = re.compile(rf"\b(?:{'|'.join(map(re.escape, _TARGET_CITIES))})\b")
_ONTARIO_CALIFORNIA = re.compile(r"\bontario,\s*ca(?:lifornia)?\b(?!nada)")
# A state code or country after the city means some other Vancouver or Waterloo.
_ELSEWHERE = re.compile(
    r",\s*(?!(?:on|bc|qc|ab|mb|sk|ns|nb|nl|pe|ca)\b)[a-z]{2}\b"
    r"|\bwashington\b|\biowa\b|\bbelgium\b|\bunited states\b|\busa?\b|\bunited kingdom\b|\baustralia\b"
)


def _fold(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch)).lower()


def split_locations(location: str | None) -> list[str]:
    return [part.strip() for part in (location or "").split(";") if part.strip()]


def is_canadian(location: str) -> bool:
    """True when a single location string is in Canada."""
    text = _fold(location)
    if _CANADA.search(text):
        return True
    if _ONTARIO_CALIFORNIA.search(text):
        return False
    if _PROVINCE.search(text):
        return True
    return bool(_CITY.search(text)) and not _ELSEWHERE.search(text)


def is_target_canada(location: str | None) -> bool:
    """Toronto, Waterloo, Vancouver, Montreal, or open to all of Canada."""
    for part in split_locations(location):
        if not is_canadian(part):
            continue
        text = _fold(part)
        if _CITY.search(text) or text == "canada" or re.search(r"\bremote\b", text):
            return True
    return False
