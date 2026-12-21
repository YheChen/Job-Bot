"""SimplifyJobs internship-listings source.

Reads the structured `listings.json` published by the SimplifyJobs internship
repos (e.g. github.com/SimplifyJobs/Summer2027-Internships). The feed carries
title/company/locations/terms/date_posted/active per posting plus a direct
application URL, which is richer than anything we could scrape back off the
page — so records map straight to `ExtractedJob` with no page fetch.

Cost control: the feed is ~11 MB, so every request is conditional on the
previously seen ETag. An unchanged feed costs a 304 and yields no work.

Trust boundary: the feed is third-party data, not instructions. Only http(s)
URLs are accepted (a `javascript:` or `data:` URL would otherwise reach a
Discord link button), and the deterministic relevance scorer remains the
authority on what is actually a software internship — `category` is only a
cheap pre-filter.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

import httpx

from jobbot.logging import get_logger
from jobbot.parsing.identity import identity_key, job_id_from_url
from jobbot.parsing.models import ExtractedJob
from jobbot.parsing.term import parse_internship_term
from jobbot.parsing.url import canonicalize_url
from jobbot.platforms.registry import PlatformRegistry
from jobbot.sources.job_boards import Board, boards_from_links

log = get_logger(__name__)

DEFAULT_LISTINGS_URL = (
    "https://raw.githubusercontent.com/SimplifyJobs/Summer2027-Internships/"
    "dev/.github/scripts/listings.json"
)

# Feed categories worth ingesting. Hardware/Product/Quant are dropped up front;
# anything that slips through is still gated by the relevance scorer.
DEFAULT_CATEGORIES: tuple[str, ...] = (
    "Software",
    "Software Engineering",
    "AI/ML/Data",
    "Data Science, AI & Machine Learning",
)

SOURCE_NAME = "github_listings"


def _location(record: dict) -> str | None:
    locations = record.get("locations")
    if not isinstance(locations, list):
        return None
    # ";" separates locations downstream, so it cannot appear inside one.
    clean = [loc.replace(";", ",").strip() for loc in locations if isinstance(loc, str)]
    return "; ".join(dict.fromkeys(loc for loc in clean if loc)) or None


def _remote_status(record: dict) -> str | None:
    locations = record.get("locations")
    if isinstance(locations, list) and any(
        isinstance(loc, str) and "remote" in loc.lower() for loc in locations
    ):
        return "Remote"
    return None


def _term(record: dict) -> str | None:
    """First parseable "<Season> <Year>" among the feed's terms.

    Feed records often carry several terms (e.g. Summer/Spring/Fall 2026); we
    keep the first real one and let scoring decide whether it is wanted.
    """
    terms = record.get("terms")
    if isinstance(terms, list):
        for raw in terms:
            term = parse_internship_term(raw if isinstance(raw, str) else None)
            if term:
                return term
    return parse_internship_term(record.get("title"))


def _posted_at(record: dict) -> datetime | None:
    ts = record.get("date_posted") or record.get("date_updated")
    if not isinstance(ts, int | float) or ts <= 0:
        return None
    try:
        return datetime.fromtimestamp(ts, UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _http_url(record: dict) -> str | None:
    url = record.get("url")
    if not isinstance(url, str) or not url.strip():
        return None
    url = url.strip()
    if urlsplit(url).scheme.lower() not in ("http", "https"):
        return None
    return url


def _meta(record: dict) -> dict:
    """Feed facts the published listing filters on."""

    def strings(key: str) -> list[str]:
        value = record.get(key)
        return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []

    category = record.get("category")
    return {
        "category": category if isinstance(category, str) else None,
        "degrees": strings("degrees"),
        "terms": strings("terms"),
    }


def listing_to_job(
    record: dict,
    registry: PlatformRegistry | None = None,
    *,
    employment_type: str = "INTERN",
) -> ExtractedJob | None:
    """Map one feed record to an ExtractedJob. Returns None if unusable."""
    url = _http_url(record)
    title = record.get("title")
    if not url or not isinstance(title, str) or not title.strip():
        return None

    canonical = canonicalize_url(url)
    # Resolve the ATS when we recognize the host; unknown hosts stay unlabelled
    # rather than being mislabelled, and lose the direct-ATS scoring bonus.
    platform_slug = registry.platform_slug_for(canonical) if registry else None
    company = record.get("company_name")

    return ExtractedJob(
        url=url,
        canonical_url=canonical,
        title=title.strip(),
        company=company.strip() if isinstance(company, str) and company.strip() else None,
        location=_location(record),
        remote_status=_remote_status(record),
        internship_term=_term(record),
        employment_type=employment_type,
        posting_date=_posted_at(record),
        # The feed's own "id" is a UUID it made up. The employer's id is in the
        # URL, and it is the one that search results and the ATS APIs share.
        external_job_id=job_id_from_url(url),
        platform_slug=platform_slug,
        is_expired=not record.get("active", True),
        source=SOURCE_NAME,
        raw=record,
        source_meta=_meta(record),
    )


def is_candidate(
    record: dict,
    *,
    categories: tuple[str, ...] | list[str],
    cutoff: datetime | None,
) -> bool:
    """Cheap pre-filter applied before mapping/scoring."""
    if not record.get("active") or not record.get("is_visible"):
        return False
    if categories and record.get("category") not in categories:
        return False
    if cutoff is not None:
        posted = _posted_at(record)
        if posted is None or posted < cutoff:
            return False
    return True


class GitHubListingsSource:
    """Fetches and filters a SimplifyJobs-style listings.json feed."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        url: str = DEFAULT_LISTINGS_URL,
        categories: tuple[str, ...] | list[str] = DEFAULT_CATEGORIES,
        lookback_days: int = 30,
        registry: PlatformRegistry | None = None,
        name: str = SOURCE_NAME,
        employment_type: str = "INTERN",
    ) -> None:
        if urlsplit(url).scheme.lower() != "https":
            raise ValueError("listings URL must be https")
        self._client = client
        self._url = url
        self._categories = tuple(categories)
        self._lookback_days = lookback_days
        self._registry = registry or PlatformRegistry.default()
        self._employment_type = employment_type
        self._etag: str | None = None
        self.name = name
        # Outcome of the latest fetch(). A failure still returns [] so one bad
        # feed cannot stop a scan, but it has to be told apart from "no news".
        self.last_error: str | None = None
        # Open postings older than the lookback window: too old to be news, but
        # already stored ones are refreshed from them.
        self.older_jobs: list[ExtractedJob] = []
        # Identity keys the feed lists as closed, and lists nowhere as open.
        # Kept over a 304, because an unchanged feed closes the same roles.
        self.closed_keys: frozenset[str] = frozenset()
        # Job boards of every company in the feed, closed roles included. Kept
        # over a 304 for the same reason.
        self.boards: dict[Board, str | None] = {}

    def _failed(self, event: str, error: str) -> list[ExtractedJob]:
        self.last_error = error
        log.warning(event, source=self.name, error=error)
        return []

    async def fetch(self) -> list[ExtractedJob]:
        self.last_error = None
        self.older_jobs = []
        headers = {"Accept": "application/json"}
        if self._etag:
            headers["If-None-Match"] = self._etag
        try:
            resp = await self._client.get(self._url, headers=headers)
        except httpx.HTTPError as exc:
            return self._failed("listings_fetch_failed", type(exc).__name__)

        if resp.status_code == 304:
            log.info("listings_unchanged", source=self.name)
            return []
        if resp.status_code >= 400:
            return self._failed("listings_http_error", f"HTTP {resp.status_code}")

        try:
            records = json.loads(resp.content)
        except ValueError:
            return self._failed("listings_parse_failed", "invalid JSON")
        if not isinstance(records, list) or not any(isinstance(r, dict) for r in records):
            return self._failed("listings_unexpected_shape", "unexpected response shape")

        # Remember the ETag only for a body that parsed. Storing it earlier would
        # turn a broken download into a 304 "unchanged" on every later scan.
        self._etag = resp.headers.get("ETag")

        cutoff = None
        if self._lookback_days > 0:
            cutoff = datetime.now(UTC) - timedelta(days=self._lookback_days)

        jobs: list[ExtractedJob] = []
        open_keys: set[str | None] = set()
        closed_keys: set[str] = set()
        for record in records:
            if not isinstance(record, dict):
                continue
            key = identity_key(_http_url(record))
            if not record.get("active") or not record.get("is_visible"):
                if key:
                    closed_keys.add(key)
                continue
            open_keys.add(key)
            if not is_candidate(record, categories=self._categories, cutoff=None):
                continue
            job = listing_to_job(record, self._registry, employment_type=self._employment_type)
            if job is None:
                continue
            recent = is_candidate(record, categories=self._categories, cutoff=cutoff)
            (jobs if recent else self.older_jobs).append(job)
        self.closed_keys = frozenset(closed_keys - open_keys)
        self.boards = boards_from_links(
            (
                _http_url(record),
                name if isinstance(name := record.get("company_name"), str) else None,
            )
            for record in records
            if isinstance(record, dict)
        )

        log.info(
            "listings_fetched",
            source=self.name,
            total=len(records),
            candidates=len(jobs),
            older=len(self.older_jobs),
            closed=len(self.closed_keys),
            lookback_days=self._lookback_days,
        )
        return jobs
