"""Render the listing as a Markdown section and as jobs.json.

Everything here is pure so it can be unit-tested without network or database.

Cell contents come from third-party feeds and scraped pages, and the result is
published to a public repository, so every value is escaped. Pipes would break
the table, newlines would split rows, and raw brackets/HTML could inject markup
into someone else's README.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from datetime import UTC, datetime

from jobbot.listing.build import Listing, ListingRow

# When these markers are present in the target file, only the region between
# them is replaced. That lets the listing live inside a hand-written README
# (GitHub only renders a file named README, so the table has to go there) while
# leaving every other line under human control.
SECTION_BEGIN = "<!-- jobbot:begin -->"
SECTION_END = "<!-- jobbot:end -->"

# Digest of what was published, so an identical listing makes no commit.
_HASH_MARKER = "<!-- jobbot:content-hash="
_HASH_RE = re.compile(re.escape(_HASH_MARKER) + r"([0-9a-f]{8,64})\s*-->")

_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_MD_SPECIALS = re.compile(r"([\\`*_\[\]])")

EMPTY_CELL = "Unknown"
UNVERIFIED = "UNVERIFIED"
_TABLE_HEAD = (
    "| Company | Role | Location | Term | Application | Age |",
    "| --- | --- | --- | --- | --- | --- |",
)


def clean_text(value: str | None) -> str:
    """Collapse whitespace and control characters; plain hyphens for em dashes."""
    text = _CONTROL_CHARS.sub(" ", value or "").replace("\u2014", "-")
    return re.sub(r"\s+", " ", text).strip()


def escape_cell(value: str | None) -> str:
    """Make an arbitrary string safe inside a Markdown table cell. Never cuts it."""
    text = clean_text(value)
    if not text:
        return EMPTY_CELL
    # Angle brackets become entities so no raw HTML can reach the rendered
    # page; the remaining Markdown specials are backslash-escaped; pipes last
    # because an unescaped one would split the table row.
    text = _MD_SPECIALS.sub(r"\\\1", text)
    text = text.replace("<", "&lt;").replace(">", "&gt;")
    return text.replace("|", "\\|")


def safe_url(url: str | None) -> str | None:
    """Only http(s) URLs are emitted as links."""
    if not url:
        return None
    url = url.strip()
    if not url.lower().startswith(("http://", "https://")):
        return None
    if any(ch in url for ch in " \n\r\t<>|"):
        return None
    return url


def _utc(stamp: datetime) -> datetime:
    # SQLite hands back naive datetimes; everything stored is UTC.
    return stamp.astimezone(UTC) if stamp.tzinfo else stamp.replace(tzinfo=UTC)


def format_stamp(stamp: datetime | None) -> str:
    return f"{_utc(stamp):%Y-%m-%d %H:%M} UTC" if stamp else "never"


def _age(row: ListingRow, now: datetime) -> str:
    days = row.age_days(now)
    if days is None:
        return EMPTY_CELL
    return "today" if days == 0 else f"{days}d"


def _table_row(row: ListingRow, now: datetime) -> str:
    url = safe_url(row.url)
    apply_cell = f"[Apply](<{url}>)" if url else "No link"
    if not row.verified:
        apply_cell += f" {UNVERIFIED}"
    return (
        f"| {escape_cell(row.company)} | {escape_cell(row.title)} "
        f"| {escape_cell('; '.join(row.locations))} | {escape_cell(row.term)} "
        f"| {apply_cell} | {_age(row, now)} |"
    )


def _count(rows: Sequence[ListingRow]) -> str:
    return f"{len(rows)} open role{'' if len(rows) == 1 else 's'}"


def header_line(listing: Listing) -> str:
    return f"_{_count(listing.rows)} · last updated {format_stamp(listing.last_updated)}_"


def _failure_lines(listing: Listing) -> list[str]:
    if not listing.failures:
        return [f"_Source failures: none ({len(listing.sources)} sources checked)_"]
    lines = ["> **Source failures in the last run.** Some roles may be missing or out of date."]
    for source in listing.sources:
        if not source.ok:
            lines.append(
                f"> - {escape_cell(source.name)}: {escape_cell(source.error or 'failed')} "
                f"(last success: {format_stamp(source.last_success_at)})"
            )
    lines += [f"> - {escape_cell(error)}" for error in listing.verification_errors]
    return lines


def _section_table(heading: str, rows: Sequence[ListingRow], now: datetime) -> list[str]:
    lines = [f"### {heading} ({len(rows)})", ""]
    if not rows:
        return [*lines, "_No open roles right now._"]
    return [*lines, *_TABLE_HEAD, *(_table_row(row, now) for row in rows)]


def content_hash(listing: Listing) -> str:
    """Digest of everything published except ages, which move on their own.

    The fetch date is included: a successful fetch that changed no rows still
    has to move "last updated", or a healthy listing would look stale.
    """
    epoch = datetime.min.replace(tzinfo=UTC)
    basis = [header_line(listing), *_failure_lines(listing)]
    basis += [f"{row.canada}{_table_row(row, epoch)}" for row in listing.rows]
    return hashlib.sha256("\n".join(basis).encode()).hexdigest()[:16]


def extract_content_hash(markdown: str | None) -> str | None:
    """Read the marker back out of a previously published document."""
    match = _HASH_RE.search(markdown or "")
    return match.group(1) if match else None


def render_body(listing: Listing, *, now: datetime | None = None) -> str:
    now = now or datetime.now(UTC)
    unverified = sum(not row.verified for row in listing.rows)
    lines = [
        f"{_HASH_MARKER}{content_hash(listing)} -->",
        *_failure_lines(listing),
        "",
        header_line(listing),
        "",
        f"_{len(listing.rows) - unverified} confirmed open with the employer's job board, "
        f"{unverified} marked {UNVERIFIED}. Age counts from the employer's own posting date._",
        "",
        *_section_table("Canada", listing.canada, now),
        "",
        *_section_table("Everywhere else", listing.elsewhere, now),
    ]
    return "\n".join(lines)


def render_section(listing: Listing, *, now: datetime | None = None) -> str:
    """The managed block, wrapped in the section markers."""
    return f"{SECTION_BEGIN}\n{render_body(listing, now=now)}\n{SECTION_END}"


def render_readme(
    listing: Listing,
    *,
    title: str = "Software Engineering Internships",
    now: datetime | None = None,
) -> str:
    """A standalone document, for a target file that has no section markers."""
    footer = "_Generated automatically by [jobbot](https://github.com/YheChen/Job-Bot)._"
    return f"# {title}\n\n{render_section(listing, now=now)}\n\n{footer}\n"


def merge_section(existing: str | None, section: str) -> str:
    """Splice `section` into `existing` between the markers.

    With no markers at all the section stands alone, which is the dedicated
    LISTINGS.md case. Damaged markers leave the file untouched.
    """
    if not existing or (SECTION_BEGIN not in existing and SECTION_END not in existing):
        return section
    start = existing.find(SECTION_BEGIN)
    end = existing.find(SECTION_END)
    if start == -1 or end < start:
        return existing
    return existing[:start] + section + existing[end + len(SECTION_END) :]


def _iso(stamp: datetime | None) -> str | None:
    return f"{_utc(stamp):%Y-%m-%dT%H:%M:%SZ}" if stamp else None


def _json_row(row: ListingRow, now: datetime) -> dict:
    return {
        "section": "canada" if row.canada else "elsewhere",
        "company": clean_text(row.company) or None,
        "title": clean_text(row.title),
        "locations": [clean_text(loc) for loc in row.locations],
        "employer_locations": [clean_text(loc) for loc in row.employer_locations],
        "term": row.term,
        "url": safe_url(row.url),
        "ats": row.ats,
        "job_id": row.job_id,
        "verified": row.verified,
        "unverified_reason": row.unverified_reason,
        "employer_posted_at": _iso(row.employer_posted_at),
        "age_days": row.age_days(now),
        "feed_posted_at": _iso(row.feed_posted_at),
    }


def render_json(listing: Listing, *, now: datetime | None = None) -> str:
    """The same rows as the README, in the same order, for machines."""
    now = now or datetime.now(UTC)
    document = {
        "generated_at": _iso(now),
        "last_updated": _iso(listing.last_updated),
        "count": len(listing.rows),
        "canada_count": len(listing.canada),
        "verified_count": sum(row.verified for row in listing.rows),
        "failures": listing.failures,
        "sources": [
            {
                "name": source.name,
                "ok": source.ok,
                "last_success_at": _iso(source.last_success_at),
                "error": source.error,
            }
            for source in listing.sources
        ],
        "dropped": dict(listing.dropped.most_common()),
        "jobs": [_json_row(row, now) for row in (*listing.canada, *listing.elsewhere)],
    }
    return json.dumps(document, indent=2, ensure_ascii=False) + "\n"
