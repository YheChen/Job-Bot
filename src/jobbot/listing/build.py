"""Build the published listing from stored jobs.

    closed upstream > role filter > dedupe > ATS check > term > row

Every job that goes in either becomes a row or is counted under a drop reason,
so `len(rows) + sum(dropped.values())` always equals the number of inputs.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Protocol

from jobbot.listing.ats import ATSVerifier, Liveness, Verification
from jobbot.listing.canada import is_canadian, split_locations
from jobbot.listing.roles import classify, drop_reason
from jobbot.listing.terms import infer_term, term_is_over
from jobbot.parsing.identity import identity_key, job_id_from_url
from jobbot.parsing.models import NEW_GRAD


class ListableJob(Protocol):
    """The part of a stored Job that the listing needs."""

    title: str
    company: str | None
    location: str | None
    canonical_url: str
    platform_slug: str | None
    external_job_id: str | None
    employment_type: str | None
    internship_term: str | None
    description: str | None
    posted_at: datetime | None
    first_seen_at: datetime | None
    source_meta: dict | None


@dataclass(frozen=True)
class SourceStatus:
    """Health of one upstream source, as shown at the top of the README."""

    name: str
    ok: bool
    last_success_at: datetime | None = None
    error: str | None = None


@dataclass(frozen=True)
class ListingRow:
    company: str | None
    title: str
    locations: tuple[str, ...]
    employer_locations: tuple[str, ...]
    term: str
    url: str
    ats: str
    job_id: str | None
    verified: bool
    unverified_reason: str | None
    employer_posted_at: datetime | None
    feed_posted_at: datetime | None
    canada: bool

    def age_days(self, now: datetime) -> int | None:
        """Days since the employer's own date. None when only the feed has one."""
        if self.employer_posted_at is None:
            return None
        return max(0, (now - self.employer_posted_at).days)


@dataclass
class Listing:
    rows: list[ListingRow] = field(default_factory=list)
    dropped: Counter[str] = field(default_factory=Counter)
    sources: list[SourceStatus] = field(default_factory=list)
    verification_errors: list[str] = field(default_factory=list)

    @property
    def canada(self) -> list[ListingRow]:
        return [row for row in self.rows if row.canada]

    @property
    def elsewhere(self) -> list[ListingRow]:
        return [row for row in self.rows if not row.canada]

    @property
    def last_updated(self) -> datetime | None:
        """When every source had last been fetched successfully.

        The oldest success wins, so one broken source holds the date back. None
        means at least one source has never succeeded.
        """
        stamps = [source.last_success_at for source in self.sources]
        if not stamps or any(stamp is None for stamp in stamps):
            return None
        return min(_utc(stamp) for stamp in stamps if stamp)

    @property
    def failures(self) -> list[str]:
        failed = [f"{s.name}: {s.error or 'failed'}" for s in self.sources if not s.ok]
        return failed + self.verification_errors


def _utc(stamp: datetime) -> datetime:
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)


def _date(stamp: datetime | None) -> date | None:
    return _utc(stamp).date() if stamp else None


def _seen_at(job: ListableJob) -> datetime:
    stamp = job.posted_at or job.first_seen_at
    return _utc(stamp) if stamp else datetime.min.replace(tzinfo=UTC)


def _row(job: ListableJob, check: Verification, term: str) -> ListingRow:
    locations = tuple(split_locations(job.location)) or check.locations
    return ListingRow(
        company=job.company,
        title=job.title,
        locations=locations,
        employer_locations=check.locations,
        term=term,
        url=job.canonical_url,
        ats=check.ats or job.platform_slug or "other",
        # Rows read before the employer id was parsed hold the feed's own UUID
        # in external_job_id, so only an id found in the URL is reported.
        job_id=check.job_id or job_id_from_url(job.canonical_url),
        verified=check.liveness is Liveness.live,
        unverified_reason=check.reason if check.liveness is Liveness.unverified else None,
        employer_posted_at=check.posted_at,
        feed_posted_at=_utc(job.posted_at) if job.posted_at else None,
        canada=any(is_canadian(loc) for loc in (*locations, *check.locations)),
    )


async def build_listing(
    jobs: Iterable[ListableJob],
    *,
    verifier: ATSVerifier,
    sources: Sequence[SourceStatus] = (),
    closed_links: Collection[str] = frozenset(),
    now: datetime | None = None,
) -> Listing:
    """`closed_links` holds identity keys that the feed reports as closed."""
    now = now or datetime.now(UTC)
    listing = Listing(sources=list(sources))

    kept: list[ListableJob] = []
    seen: set[str] = set()
    for job in sorted(jobs, key=_seen_at, reverse=True):
        key = identity_key(job.canonical_url) or f"row:{id(job)}"
        meta = job.source_meta or {}
        reason = classify(job.title, category=meta.get("category"), degrees=meta.get("degrees"))
        if key in closed_links:
            reason = "closed_in_feed"
        elif reason is None and key in seen:
            reason = "duplicate"
        if reason:
            listing.dropped[reason] += 1
            continue
        seen.add(key)
        kept.append(job)

    checks = await asyncio.gather(
        *(verifier.verify(job.canonical_url, company=job.company) for job in kept)
    )
    for job, check in zip(kept, checks, strict=True):
        if check.liveness is Liveness.delisted:
            listing.dropped["delisted_by_employer"] += 1
            continue
        # Feeds shorten titles, so the employer's own may be the one that says
        # "PhD" or "Hardware".
        reason = drop_reason(check.title)
        if reason:
            listing.dropped[reason] += 1
            continue
        meta = job.source_meta or {}
        term = infer_term(
            titles=(check.title, job.title),
            description=check.description or job.description,
            stored="; ".join(meta.get("terms") or [job.internship_term or ""]),
            new_grad=job.employment_type == NEW_GRAD,
            posted=_date(check.posted_at or job.posted_at),
            today=now.date(),
        )
        if term_is_over(term, now.date()):
            listing.dropped["term_already_past"] += 1
            continue
        listing.rows.append(_row(job, check, term))

    oldest = datetime.min.replace(tzinfo=UTC)
    listing.rows.sort(
        key=lambda row: row.employer_posted_at or row.feed_posted_at or oldest, reverse=True
    )
    for ats, errors in sorted(verifier.stats.errors.items()):
        total = sum(errors.values())
        detail = ", ".join(f"{message} x{count}" for message, count in errors.most_common(3))
        listing.verification_errors.append(
            f"{ats} job API: {total} of {verifier.stats.checked[ats]} checks failed ({detail})"
        )
    return listing
