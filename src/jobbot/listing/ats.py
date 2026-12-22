"""Check a posting against the employer's own ATS API.

Three outcomes, and the difference matters:

  LIVE        the employer's API returned this job as open
  DELISTED    the API answered for that board and the job is not on it
  UNVERIFIED  nobody could say: no public API (Workday), an unknown board,
              or an API that errored. Never treated as open or closed.

Only fixed API hosts are contacted. The board name and job id come from
third-party URLs, so both are percent-encoded into a single path segment.
"""

from __future__ import annotations

import asyncio
import re
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any
from urllib.parse import quote, urlsplit

import httpx
from dateutil import parser as dateparser

from jobbot.logging import get_logger
from jobbot.parsing.identity import EmployerIdentity, employer_identity
from jobbot.parsing.sanitize import html_to_text

log = get_logger(__name__)

VERIFIABLE_ATS = ("greenhouse", "ashby", "lever", "workable")
_RETRY_STATUS = frozenset({500, 502, 503, 504})
_MAX_FAILURES = 3
_MAX_LIMITED = 5  # HTTP 429 answers per request before giving up
_MAX_PAUSE_SECONDS = 120.0


class Liveness(StrEnum):
    live = "live"
    delisted = "delisted"
    unverified = "unverified"


@dataclass(frozen=True)
class Verification:
    liveness: Liveness
    reason: str | None = None
    ats: str | None = None
    job_id: str | None = None
    title: str | None = None
    description: str | None = None
    posted_at: datetime | None = None
    locations: tuple[str, ...] = ()


class ATSError(Exception):
    """The API could not answer. Carries a message that is safe to publish."""


@dataclass
class VerifierStats:
    checked: Counter[str] = field(default_factory=Counter)
    errors: dict[str, Counter[str]] = field(default_factory=dict)

    def record_error(self, ats: str, message: str) -> None:
        self.errors.setdefault(ats, Counter())[message] += 1


def parse_date(value: Any) -> datetime | None:
    try:
        if isinstance(value, int | float) and value > 0:
            return datetime.fromtimestamp(value / 1000, UTC)
        if isinstance(value, str) and value:
            parsed = dateparser.parse(value)
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    except (ValueError, OverflowError, OSError):
        pass
    return None


def strings(*values: Any) -> tuple[str, ...]:
    clean = (v.strip() for v in values if isinstance(v, str) and v.strip())
    return tuple(dict.fromkeys(clean))


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def hidden_board_guesses(url: str, company: str | None) -> list[str]:
    """Likely names of a board embedded in a careers site, best first."""
    labels = (urlsplit(url).hostname or "").removeprefix("www.").split(".")
    domain = labels[-2] if len(labels) >= 2 else ""
    return list(dict.fromkeys(filter(None, (_slug(company or ""), _slug(domain)))))


def _retry_after(resp: httpx.Response) -> float:
    """Seconds the server asked for, or 0. Date values are ignored."""
    value = resp.headers.get("Retry-After", "")
    return float(value) if value.isdigit() else 0.0


class _HostGate:
    """Spaces out requests to one host, and holds them all when it says stop."""

    def __init__(self, concurrency: int, per_second: float) -> None:
        self.slots = asyncio.Semaphore(concurrency)
        self._interval = 1 / per_second
        self._next = 0.0

    async def wait_turn(self) -> None:
        now = asyncio.get_running_loop().time()
        turn = max(now, self._next)
        self._next = turn + self._interval
        if turn > now:
            await asyncio.sleep(turn - now)

    def pause(self, seconds: float) -> None:
        self._next = max(self._next, asyncio.get_running_loop().time() + seconds)


class ATSClient:
    """GETs JSON from the ATS APIs at a polite pace.

    The limits are per host. The first scan on the home server read 2,293 boards
    as fast as it could and got HTTP 429 for 229 of them.
    """

    def __init__(
        self, client: httpx.AsyncClient, *, concurrency: int = 4, per_second: float = 5
    ) -> None:
        self._client = client
        self._concurrency = concurrency
        self._per_second = per_second
        self._gates: dict[str, _HostGate] = {}

    async def get_json(self, url: str) -> Any | None:
        """JSON body, or None for 404. Raises ATSError for anything else."""
        host = urlsplit(url).hostname or ""
        gate = self._gates.setdefault(host, _HostGate(self._concurrency, self._per_second))
        error = "no response"
        failures = limited = 0
        while failures < _MAX_FAILURES and limited < _MAX_LIMITED:
            if failures:
                await asyncio.sleep(failures)
            async with gate.slots:
                await gate.wait_turn()
                try:
                    resp = await self._client.get(url, headers={"Accept": "application/json"})
                except httpx.HTTPError as exc:
                    error = type(exc).__name__
                    failures += 1
                    continue
                if resp.status_code == 429:
                    # Everyone waits: more requests would only extend the block.
                    error = "HTTP 429"
                    delay = max(_retry_after(resp), 5 * 2**limited)
                    gate.pause(min(delay, _MAX_PAUSE_SECONDS))
                    limited += 1
                    continue
            if resp.status_code == 404:
                return None
            if resp.status_code == 200:
                try:
                    return resp.json()
                except ValueError as exc:
                    raise ATSError("invalid JSON") from exc
            error = f"HTTP {resp.status_code}"
            if resp.status_code not in _RETRY_STATUS:
                break
            failures += 1
        raise ATSError(error)


class ATSVerifier:
    """One instance per listing build: board responses are cached inside it.

    `known_boards` maps an identity key to the board it was just read from, for
    links that do not name their board.
    """

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        known_boards: Mapping[str, str] | None = None,
    ) -> None:
        self._api = ATSClient(client)
        self._known_boards = known_boards or {}
        self._cache: dict[str, asyncio.Future[Any]] = {}
        self.stats = VerifierStats()

    async def verify(self, url: str, *, company: str | None = None) -> Verification:
        identity = employer_identity(url)
        if identity is None:
            return Verification(Liveness.unverified, "no job id in the link")
        checker = self._checkers.get(identity.ats)
        if checker is None:
            return self._unverified(identity, f"{identity.ats} has no public job API")
        self.stats.checked[identity.ats] += 1
        try:
            if identity.org is None:
                return await self._verify_hidden_board(checker, identity, url, company)
            return await checker(self, identity)
        except ATSError as exc:
            self.stats.record_error(identity.ats, str(exc))
            return self._unverified(identity, f"{identity.ats} API: {exc}")
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            log.warning("ats_unexpected_shape", ats=identity.ats, error=type(exc).__name__)
            self.stats.record_error(identity.ats, "unexpected response")
            return self._unverified(identity, f"{identity.ats} API: unexpected response")

    # --- outcomes --------------------------------------------------------- #
    @staticmethod
    def _unverified(identity: EmployerIdentity, reason: str) -> Verification:
        return Verification(Liveness.unverified, reason, identity.ats, identity.job_id)

    @staticmethod
    def _delisted(identity: EmployerIdentity, reason: str) -> Verification:
        return Verification(Liveness.delisted, reason, identity.ats, identity.job_id)

    # --- transport -------------------------------------------------------- #
    async def _get(self, url: str) -> Any | None:
        """JSON body, or None for 404. Raises ATSError for anything else.

        Concurrent callers for the same URL share one request.
        """
        if url not in self._cache:
            self._cache[url] = asyncio.ensure_future(self._api.get_json(url))
        return await self._cache[url]

    # --- per ATS ---------------------------------------------------------- #
    async def _greenhouse(self, identity: EmployerIdentity) -> Verification:
        board = f"https://boards-api.greenhouse.io/v1/boards/{quote(identity.org or '', safe='')}"
        data = await self._get(f"{board}/jobs/{quote(identity.job_id, safe='')}")
        if data is None:
            # 404 also means "no such board", which says nothing about the job.
            if await self._get(board) is None:
                return self._unverified(identity, "greenhouse board not found")
            return self._delisted(identity, "not on the greenhouse board")
        return Verification(
            Liveness.live,
            ats="greenhouse",
            job_id=str(data.get("id") or identity.job_id),
            title=data.get("title"),
            description=html_to_text(html_to_text(data.get("content"))),
            posted_at=parse_date(data.get("first_published") or data.get("updated_at")),
            locations=strings((data.get("location") or {}).get("name")),
        )

    async def _ashby(self, identity: EmployerIdentity) -> Verification:
        org = quote(identity.org or "", safe="")
        data = await self._get(f"https://api.ashbyhq.com/posting-api/job-board/{org}")
        if data is None:
            return self._unverified(identity, "ashby board not found")
        job = next(
            (j for j in data["jobs"] if str(j.get("id", "")).lower() == identity.job_id), None
        )
        if job is None:
            return self._delisted(identity, "not on the ashby board")
        if job.get("isListed") is not True:
            return self._delisted(identity, "ashby isListed is not true")
        secondary = [loc.get("location") for loc in job.get("secondaryLocations") or []]
        return Verification(
            Liveness.live,
            ats="ashby",
            job_id=identity.job_id,
            title=job.get("title"),
            description=job.get("descriptionPlain") or html_to_text(job.get("descriptionHtml")),
            posted_at=parse_date(job.get("publishedAt") or job.get("updatedAt")),
            locations=strings(job.get("location"), *secondary),
        )

    async def _lever(self, identity: EmployerIdentity) -> Verification:
        site = f"https://api.lever.co/v0/postings/{quote(identity.org or '', safe='')}"
        data = await self._get(f"{site}/{quote(identity.job_id, safe='')}")
        if data is None:
            if not await self._get(f"{site}?mode=json&limit=1"):
                return self._unverified(identity, "lever site not found or empty")
            return self._delisted(identity, "not on the lever site")
        categories = data.get("categories") or {}
        body = [data.get("descriptionPlain"), data.get("additionalPlain")]
        body += [html_to_text(part.get("content")) for part in data.get("lists") or []]
        return Verification(
            Liveness.live,
            ats="lever",
            job_id=str(data.get("id") or identity.job_id),
            title=data.get("text"),
            description=" ".join(strings(*body)),
            posted_at=parse_date(data.get("createdAt")),
            locations=strings(categories.get("location"), *(categories.get("allLocations") or [])),
        )

    async def _workable(self, identity: EmployerIdentity) -> Verification:
        if identity.org is None:
            return self._unverified(identity, "workable account not in the link")
        account = quote(identity.org, safe="")
        data = await self._get(
            f"https://apply.workable.com/api/v1/widget/accounts/{account}?details=true"
        )
        if data is None:
            return self._unverified(identity, "workable account not found")
        job = next(
            (j for j in data["jobs"] if str(j.get("shortcode", "")).upper() == identity.job_id),
            None,
        )
        if job is None:
            return self._delisted(identity, "not on the workable board")
        places = job.get("locations") or [job]
        named = [
            ", ".join(strings(p.get("city"), p.get("region") or p.get("state"), p.get("country")))
            for p in places
        ]
        return Verification(
            Liveness.live,
            ats="workable",
            job_id=identity.job_id,
            title=job.get("title"),
            description=html_to_text(job.get("description")),
            posted_at=parse_date(job.get("published_on") or job.get("created_at")),
            locations=strings(*named),
        )

    async def _verify_hidden_board(
        self, checker: _Checker, identity: EmployerIdentity, url: str, company: str | None
    ) -> Verification:
        """A board embedded in a careers site: guess its name, trust only a hit.

        Job ids are unique across the whole ATS, so finding this id on a guessed
        board proves the guess. A miss proves nothing and stays UNVERIFIED.
        """
        guesses = hidden_board_guesses(url, company)
        if known := self._known_boards.get(identity.key):
            guesses = [known]
        for guess in guesses:
            found = await checker(self, EmployerIdentity(identity.ats, guess, identity.job_id))
            if found.liveness is Liveness.live:
                return found
        return self._unverified(identity, f"{identity.ats} board name not in the link")

    _checkers: dict[str, _Checker] = {}


_Checker = Callable[[ATSVerifier, EmployerIdentity], Awaitable[Verification]]
ATSVerifier._checkers = {
    "greenhouse": ATSVerifier._greenhouse,
    "ashby": ATSVerifier._ashby,
    "lever": ATSVerifier._lever,
    "workable": ATSVerifier._workable,
}
