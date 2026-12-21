#!/usr/bin/env python3
"""Build the published listing locally: fetch, verify, render. No commit.

Runs the same feeds, job boards, scorer, ATS checks and renderer as the bot, but needs no
database, no Discord token and no GitHub token. Search is not run, because it
spends API quota. Output goes to a directory you choose:

    README.section.md   what the bot would put between the README markers
    jobs.json           the same rows for machines

    python scripts/build_listing.py --out /tmp/listing
    python scripts/build_listing.py --locations "" --lookback-days 30
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import httpx

from jobbot.config import Settings
from jobbot.listing.ats import ATSVerifier
from jobbot.listing.build import SourceStatus, build_listing
from jobbot.listing.canada import is_target_canada
from jobbot.logging import configure_logging
from jobbot.parsing.identity import identity_key
from jobbot.parsing.models import NEW_GRAD, ExtractedJob
from jobbot.publishers.markdown import header_line, render_json, render_section
from jobbot.scoring.relevance import ScoringPrefs, score_job
from jobbot.services.scan_service import NEW_GRAD_SOURCE
from jobbot.sources.github_listings import GitHubListingsSource
from jobbot.sources.job_boards import Board, JobBoardsSource


def _stored(job: ExtractedJob) -> SimpleNamespace:
    """An ExtractedJob under the attribute names a database row has."""
    return SimpleNamespace(
        title=job.title,
        company=job.company,
        location=job.location,
        canonical_url=job.canonical_url,
        platform_slug=job.platform_slug,
        external_job_id=job.external_job_id,
        employment_type=job.employment_type,
        internship_term=job.internship_term,
        description=job.description,
        posted_at=job.posting_date,
        first_seen_at=None,
        source_meta=job.source_meta,
    )


def _gate(job: ExtractedJob, prefs: ScoringPrefs) -> str | None:
    """Why the scan itself would not have stored or selected this job."""
    result = score_job(job, prefs=prefs)
    if not (result.is_internship and result.is_software) or result.negatives:
        return "not relevant (scorer)"
    if not (result.location_ok or is_target_canada(job.location)):
        return "outside the location filter"
    if result.score < prefs.min_score:
        return "below min score"
    return None


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, required=True, help="output directory")
    parser.add_argument(
        "--locations",
        default="Bay Area,Toronto,Seattle,NYC,Redmond",
        help="comma-separated location filter; empty means everywhere",
    )
    parser.add_argument("--lookback-days", type=int, default=0, help="0 = every open role")
    parser.add_argument("--min-score", type=float, default=0.55)
    args = parser.parse_args()
    configure_logging("WARNING")

    locations = [part.strip() for part in args.locations.split(",") if part.strip()]
    prefs = ScoringPrefs(
        min_score=args.min_score, locations=locations, require_location=bool(locations)
    )
    defaults = {name: field.default for name, field in Settings.model_fields.items()}

    async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
        feeds = [
            GitHubListingsSource(
                client, url=defaults["github_listings_url"], lookback_days=args.lookback_days
            ),
            GitHubListingsSource(
                client,
                url=defaults["github_new_grad_listings_url"],
                lookback_days=args.lookback_days,
                name=NEW_GRAD_SOURCE,
                employment_type=NEW_GRAD,
            ),
        ]
        fetched = await asyncio.gather(*(feed.fetch() for feed in feeds))
        boards: dict[Board, str | None] = {}
        for feed in feeds:
            boards |= feed.boards
        job_boards = JobBoardsSource(client)
        from_feeds = {identity_key(job.canonical_url) for jobs in fetched for job in jobs}
        fetched.append(
            [
                job
                for job in await job_boards.fetch(boards)
                if identity_key(job.canonical_url) not in from_feeds
            ]
        )
        now = datetime.now(UTC)
        sources = [
            SourceStatus(
                feed.name,
                ok=feed.last_error is None,
                last_success_at=None if feed.last_error else now,
                error=feed.last_error,
            )
            for feed in (*feeds, job_boards)
        ]

        gated: Counter[str] = Counter()
        selected = []
        for job in (job for jobs in fetched for job in jobs):
            reason = _gate(job, prefs)
            if reason:
                gated[reason] += 1
            else:
                selected.append(_stored(job))

        open_jobs = job_boards.open_jobs
        verifier = ATSVerifier(client, known_boards=open_jobs)
        listing = await build_listing(
            selected,
            verifier=verifier,
            sources=sources,
            closed_links=frozenset().union(*(feed.closed_keys for feed in feeds))
            - open_jobs.keys(),
            now=now,
        )

    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "README.section.md").write_text(render_section(listing, now=now) + "\n")
    (args.out / "jobs.json").write_text(render_json(listing, now=now))

    print(f"company job boards read      {len(boards):6d}")
    print(f"open roles found             {sum(map(len, fetched)):6d}")
    print(f"  only on a job board        {len(fetched[-1]):6d}")
    for reason, count in gated.most_common():
        print(f"  - {reason:<33}{count:6d}")
    print(f"candidates for the listing   {len(selected):6d}")
    for reason, count in listing.dropped.most_common():
        print(f"  - {reason:<33}{count:6d}")
    print(f"rows                         {len(listing.rows):6d}")
    print(f"  Canada                     {len(listing.canada):6d}")
    print(f"  verified                   {sum(r.verified for r in listing.rows):6d}")
    print(f"  UNVERIFIED                 {sum(not r.verified for r in listing.rows):6d}")
    print(f"  term unknown               {sum(r.term == 'Unknown' for r in listing.rows):6d}")
    print(f"ATS checks                   {dict(verifier.stats.checked)}")
    for failure in listing.failures:
        print(f"FAILED  {failure}")
    print(f"\n{header_line(listing)}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
