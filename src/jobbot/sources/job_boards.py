"""Company job boards, read straight from the ATS that hosts them.

Greenhouse, Lever and Ashby publish every open role of a company on a free JSON
endpoint. The bot already knows a couple of thousand companies, because each
posting it has ever seen names its board in the URL, so it can ask all of them
for new roles without a search engine in between.

A board lists every kind of job, so the title decides: it has to say intern,
co-op, new grad or similar, and it has to be a software role under the same
rules as the published listing.

A company the bot has never seen cannot be found this way. The GitHub feeds
bring those in, and from then on their boards are read too.
"""

from __future__ import annotations

import asyncio
import re
from collections import Counter
from collections.abc import Collection, Iterable, Iterator
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from jobbot.listing.ats import (
    ATSError,
    get_json,
    hidden_board_guesses,
    parse_date,
    strings,
)
from jobbot.listing.roles import classify
from jobbot.logging import get_logger
from jobbot.parsing.identity import EmployerIdentity, employer_identity
from jobbot.parsing.models import NEW_GRAD, ExtractedJob
from jobbot.parsing.url import canonicalize_url

log = get_logger(__name__)

SOURCE_NAME = "job_boards"

_BOARD_URLS = {
    "greenhouse": "https://boards-api.greenhouse.io/v1/boards/{}/jobs",
    "lever": "https://api.lever.co/v0/postings/{}?mode=json",
    "ashby": "https://api.ashbyhq.com/posting-api/job-board/{}",
}
BOARD_ATS = tuple(_BOARD_URLS)

_INTERN_TITLE = re.compile(r"\bintern(?:ship)?\b|\bco[\s-]?op\b", re.I)
_NEW_GRAD_TITLE = re.compile(
    r"\bnew[\s-]?grad(?:uate)?s?\b|\b(?:university|college|campus|recent) grad(?:uate)?s?\b"
    r"|\bgraduate\b|\bearly[\s-]careers?\b|\bentry[\s-]level\b",
    re.I,
)


@dataclass(frozen=True)
class Board:
    ats: str
    org: str


def boards_from_links(links: Iterable[tuple[str | None, str | None]]) -> dict[Board, str | None]:
    """Boards named by (posting URL, company) pairs, with the company's name.

    A board embedded in a careers site is guessed from the company and domain.
    Its name stays None, so a wrong guess is labelled with what the API says.
    """
    boards: dict[Board, str | None] = {}
    for url, company in links:
        identity = employer_identity(url)
        if identity is None or identity.ats not in _BOARD_URLS:
            continue
        if identity.org is None:
            for guess in hidden_board_guesses(url or "", company):
                boards.setdefault(Board(identity.ats, guess), None)
            continue
        board = Board(identity.ats, identity.org)
        boards[board] = boards.get(board) or company
    return boards


def employment_type_from_title(title: str) -> str | None:
    """INTERN, NEW_GRAD, or None for a role that is neither."""
    if _INTERN_TITLE.search(title):
        return "INTERN"
    return NEW_GRAD if _NEW_GRAD_TITLE.search(title) else None


@dataclass(frozen=True)
class _Posting:
    """The fields the three APIs share, under one set of names."""

    job_id: str
    title: str
    url: str
    locations: tuple[str, ...]
    posted: Any
    company: str | None = None
    remote: bool = False


def _postings(ats: str, data: Any) -> Iterator[_Posting]:
    if ats == "greenhouse":
        for job in data["jobs"]:
            yield _Posting(
                job_id=str(job["id"]),
                title=job["title"],
                url=job["absolute_url"],
                locations=strings((job.get("location") or {}).get("name")),
                posted=job.get("first_published") or job.get("updated_at"),
                company=job.get("company_name"),
            )
    elif ats == "ashby":
        for job in data["jobs"]:
            if job.get("isListed") is not True:
                continue
            secondary = [loc.get("location") for loc in job.get("secondaryLocations") or []]
            yield _Posting(
                job_id=job["id"],
                title=job["title"],
                url=job["jobUrl"],
                locations=strings(job.get("location"), *secondary),
                posted=job.get("publishedAt"),
                remote=job.get("isRemote") is True,
            )
    else:
        for job in data:
            categories = job.get("categories") or {}
            yield _Posting(
                job_id=job["id"],
                title=job["text"],
                url=job["hostedUrl"],
                locations=strings(
                    categories.get("location"), *(categories.get("allLocations") or [])
                ),
                posted=job.get("createdAt"),
                remote=job.get("workplaceType") == "remote",
            )


def _to_job(board: Board, company: str | None, posting: _Posting) -> ExtractedJob | None:
    title = posting.title.strip()
    employment_type = employment_type_from_title(title)
    if employment_type is None or classify(title) is not None:
        return None
    url = posting.url.strip()
    if urlsplit(url).scheme.lower() not in ("http", "https"):
        return None
    if employer_identity(url) is None and board.ats == "greenhouse":
        # A careers site link that does not say which job it is for.
        url = f"https://job-boards.greenhouse.io/{quote(board.org, safe='')}/jobs/{posting.job_id}"
    location = "; ".join(posting.locations) or None
    remote = posting.remote or "remote" in (location or "").lower()
    return ExtractedJob(
        url=url,
        canonical_url=canonicalize_url(url),
        title=title,
        company=company or posting.company or board.org,
        location=location,
        remote_status="Remote" if remote else None,
        employment_type=employment_type,
        posting_date=parse_date(posting.posted),
        external_job_id=posting.job_id,
        platform_slug=board.ats,
        source=SOURCE_NAME,
    )


class JobBoardsSource:
    """Reads every known board once per fetch().

    Not a `ListingSource`: what it reads depends on the companies seen so far,
    so the caller passes the boards in.
    """

    name = SOURCE_NAME

    def __init__(self, client: httpx.AsyncClient, *, concurrency: int = 12) -> None:
        self._client = client
        self._semaphore = asyncio.Semaphore(concurrency)
        self._open: dict[str, dict[str, str]] = {}
        # Set when any board could not be read: its new roles are missing, so
        # the listing must not claim to be fully up to date.
        self.last_error: str | None = None

    @property
    def open_jobs(self) -> dict[str, str]:
        """Identity key of every role open at the last read, with its board name."""
        return {key: org for jobs in self._open.values() for key, org in jobs.items()}

    async def fetch(
        self, boards: dict[Board, str | None], *, ats: Collection[str] = BOARD_ATS
    ) -> list[ExtractedJob]:
        """Intern and new-grad software roles open on `boards` right now."""
        self.last_error = None
        wanted = {board: name for board, name in boards.items() if board.ats in ats}
        for name in {board.ats for board in wanted}:
            self._open[name] = {}
        if not wanted:
            self.last_error = "no company job boards known yet"
            return []

        results = await asyncio.gather(*(self._read(board, wanted[board]) for board in wanted))
        jobs: dict[str, ExtractedJob] = {}
        errors: Counter[str] = Counter()
        missing = 0
        for board, result in zip(wanted, results, strict=True):
            if isinstance(result, str):
                errors[result] += 1
                log.warning("job_board_failed", ats=board.ats, board=board.org, error=result)
            elif result is None:
                missing += 1
            else:
                # Two spellings of one board list the same jobs.
                jobs.update(result)
        if errors:
            detail = ", ".join(f"{message} x{count}" for message, count in errors.most_common(3))
            self.last_error = f"{errors.total()} of {len(wanted)} boards failed ({detail})"
        log.info(
            "job_boards_read",
            boards=len(wanted),
            missing=missing,
            failed=errors.total(),
            open_jobs=sum(map(len, self._open.values())),
            candidates=len(jobs),
        )
        return list(jobs.values())

    async def _read(
        self, board: Board, company: str | None
    ) -> dict[str, ExtractedJob] | str | None:
        """Matching jobs by identity key, None for no such board, or an error."""
        url = _BOARD_URLS[board.ats].format(quote(board.org, safe=""))
        try:
            data = await get_json(self._client, url, self._semaphore)
            if data is None:
                return None
            jobs: dict[str, ExtractedJob] = {}
            for posting in _postings(board.ats, data):
                key = EmployerIdentity(board.ats, board.org, posting.job_id).key
                self._open[board.ats][key] = board.org
                job = _to_job(board, company, posting)
                if job is not None:
                    jobs[key] = job
            return jobs
        except ATSError as exc:
            return str(exc)
        except (AttributeError, KeyError, TypeError, ValueError):
            return "unexpected response"
