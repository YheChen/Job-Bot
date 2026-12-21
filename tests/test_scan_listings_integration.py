"""End-to-end: listings feed → ingest → dedup → score → post callback.

Runs the real ScanService against an in-memory SQLite database and a mocked
HTTP transport, with search disabled (max_queries_per_scan=0) so only the
listing-source path contributes.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from sqlalchemy import func, select

from jobbot.config import Settings
from jobbot.db.base import Base
from jobbot.db.models import Job, JobSource
from jobbot.db.session import dispose_engine, get_sessionmaker, init_engine
from jobbot.services.scan_service import ScanService

FIXTURES = Path(__file__).parent / "fixtures"
LISTINGS = json.loads((FIXTURES / "github_listings.json").read_text())

_JOB_PAGE = b"<html><head><title>Job</title></head><body><a href='/apply'>Apply</a></body></html>"


def _handler(request: httpx.Request) -> httpx.Response:
    if "listings.json" in str(request.url):
        return httpx.Response(200, content=json.dumps(LISTINGS).encode())
    # Any job page fetched during the pre-post expiration check.
    return httpx.Response(200, content=_JOB_PAGE, headers={"content-type": "text/html"})


@pytest.fixture
async def db():
    engine = init_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    await dispose_engine()


@pytest.fixture
def settings() -> Settings:
    return Settings(
        discord_token="x" * 20,
        database_url="sqlite+aiosqlite:///:memory:",
        search_providers=["mock"],
        max_queries_per_scan=0,  # isolate the listing path
        enable_github_listings=True,
        github_new_grad_listings_url="",
        github_listings_lookback_days=0,  # fixture dates are fixed
        allow_private_networks=True,  # skip DNS in the SSRF guard under test
    )


async def test_listings_flow_into_db_and_get_posted(db, settings):
    posted: list[int] = []

    async def poster(guild_id: int, job_ids: list[int]) -> dict[int, int]:
        posted.extend(job_ids)
        return {jid: 1000 + jid for jid in job_ids}

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        service = ScanService(settings, client, poster=poster)
        report = await service.run_scan(guild_id=1, triggered_by="test")

    assert report.started
    assert report.queries_run == 0  # search disabled
    assert report.listing_candidates == 3  # inactive + hardware filtered upstream
    assert report.jobs_new >= 1

    maker = get_sessionmaker()
    async with maker() as session:
        jobs = list((await session.execute(select(Job))).scalars())

    titles = {j.title for j in jobs}
    assert "Software Intern - Autonomous Lab" in titles
    assert "Full-Stack Engineer Intern" in titles
    # Hardware/inactive records never reach the DB.
    assert not any("Firmware" in t for t in titles)

    ginkgo = next(j for j in jobs if j.company == "Ginkgo Bioworks")
    assert ginkgo.platform_slug == "greenhouse"
    assert ginkgo.internship_term == "Winter 2026"  # non-2027 term preserved
    assert ginkgo.relevance_score > 0
    assert ginkgo.location == "Oakland, CA"

    # Provenance is recorded against the source, not a search query.
    async with maker() as session:
        sources = list((await session.execute(select(JobSource))).scalars())
    assert sources and all(s.provider == "github_listings" for s in sources)
    assert all(s.query_id is None for s in sources)

    assert posted, "high-scoring jobs should reach the poster"
    assert len(posted) == len([j for j in jobs if j.posted_to_discord])


async def test_undelivered_jobs_are_retried_next_scan(db, settings):
    """A poster that fails to deliver must not leave jobs marked as posted."""
    attempts: list[list[int]] = []
    fail_first = True

    async def poster(guild_id: int, job_ids: list[int]) -> dict[int, int]:
        nonlocal fail_first
        attempts.append(list(job_ids))
        if fail_first:
            fail_first = False
            return {}  # e.g. channel unset or Discord rejected every send
        return {jid: 1000 + jid for jid in job_ids}

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        service = ScanService(settings, client, poster=poster)
        first = await service.run_scan(guild_id=1, triggered_by="test")
        second = await service.run_scan(guild_id=1, triggered_by="test")

    assert first.jobs_posted == 0, "nothing delivered → nothing counted as posted"
    assert len(attempts) == 2
    assert attempts[0] == attempts[1], "the same jobs are retried"
    assert second.jobs_posted == len(attempts[1])

    maker = get_sessionmaker()
    async with maker() as session:
        jobs = list((await session.execute(select(Job))).scalars())
    assert all(j.posted_to_discord for j in jobs if j.id in attempts[1])
    assert all(j.discord_message_id == 1000 + j.id for j in jobs if j.id in attempts[1])


async def test_second_scan_does_not_duplicate_or_repost(db, settings):
    posted: list[int] = []

    async def poster(guild_id: int, job_ids: list[int]) -> dict[int, int]:
        posted.extend(job_ids)
        return {jid: 1000 + jid for jid in job_ids}

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        service = ScanService(settings, client, poster=poster)
        first = await service.run_scan(guild_id=1, triggered_by="test")
        posted_after_first = list(posted)
        second = await service.run_scan(guild_id=1, triggered_by="test")

    maker = get_sessionmaker()
    async with maker() as session:
        count = (await session.execute(select(func.count()).select_from(Job))).scalar()

    assert first.jobs_new >= 1
    assert second.jobs_new == 0, "re-seeing the same feed must not create jobs"
    assert count == first.jobs_new, "no duplicate rows"
    assert posted == posted_after_first, "already-posted jobs must not repost"


async def test_guild_settings_reach_the_scorer(db, settings):
    """Regression: ScanService passed preferred_locations/terms=None to score_job,
    so /jobs set-locations and /jobs set-terms had no effect on ranking and no
    score could exceed 0.82. This asserts the plumbing, not the scorer."""
    from jobbot.services import settings_service

    # Matches the Ginkgo fixture: Oakland, CA / Winter 2026.
    await settings_service.set_locations(1, "Oakland")
    await settings_service.set_terms(1, "Winter 2026")
    await settings_service.set_min_score(1, 0.1)

    async def poster(guild_id: int, job_ids: list[int]) -> dict[int, int]:
        return {jid: 1000 + jid for jid in job_ids}

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        await ScanService(settings, client, poster=poster).run_scan(guild_id=1, triggered_by="test")

    maker = get_sessionmaker()
    async with maker() as session:
        ginkgo = (
            await session.execute(select(Job).where(Job.company == "Ginkgo Bioworks"))
        ).scalar_one()

    assert "location" in ginkgo.score_breakdown, "preferred locations never reached the scorer"
    assert "term" in ginkgo.score_breakdown, "preferred terms never reached the scorer"
    assert ginkgo.relevance_score > 0.82, "score still capped at the no-prefs ceiling"


async def test_guild_negative_keywords_reach_the_scorer(db, settings):
    """Regression: /jobs set-negative-keywords was persisted but never applied."""
    from jobbot.services import settings_service

    await settings_service.set_negative_keywords(1, "autonomous lab")

    async def poster(guild_id: int, job_ids: list[int]) -> dict[int, int]:
        return {jid: 1000 + jid for jid in job_ids}

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        await ScanService(settings, client, poster=poster).run_scan(guild_id=1, triggered_by="test")

    maker = get_sessionmaker()
    async with maker() as session:
        titles = {j.title for j in (await session.execute(select(Job))).scalars()}

    assert "Software Intern - Autonomous Lab" not in titles, "negative keyword not applied"
    assert "Full-Stack Engineer Intern" in titles, "unrelated jobs must still pass"


async def test_require_location_filters_at_ingest(db, settings):
    """A filtered-out job must never reach the database, not just skip posting."""
    from jobbot.services import settings_service

    # Fixture locations: Oakland CA (bay area), SF (bay area), Seattle WA.
    await settings_service.set_locations(1, "Toronto", required=True)

    async def poster(guild_id: int, job_ids: list[int]) -> dict[int, int]:
        return {jid: 1000 + jid for jid in job_ids}

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        report = await ScanService(settings, client, poster=poster).run_scan(
            guild_id=1, triggered_by="test"
        )

    maker = get_sessionmaker()
    async with maker() as session:
        jobs = list((await session.execute(select(Job))).scalars())

    assert report.listing_candidates == 3, "candidates are still fetched"
    assert jobs == [], "none of the fixture jobs are in Toronto"
    assert report.jobs_new == 0


async def test_require_location_keeps_matching_jobs(db, settings):
    from jobbot.services import settings_service

    await settings_service.set_locations(1, "Bay Area", required=True)

    async def poster(guild_id: int, job_ids: list[int]) -> dict[int, int]:
        return {jid: 1000 + jid for jid in job_ids}

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        await ScanService(settings, client, poster=poster).run_scan(guild_id=1, triggered_by="test")

    maker = get_sessionmaker()
    async with maker() as session:
        locations = {j.location for j in (await session.execute(select(Job))).scalars()}

    # Ginkgo is Oakland, CA and Dryft is SF — both Bay Area aliases.
    assert locations == {"Oakland, CA", "SF"}


# --- source health, refresh and publication -------------------------------- #
async def _no_post(guild_id: int, job_ids: list[int]) -> dict[int, int]:
    return {jid: 1000 + jid for jid in job_ids}


OPEN_LISTINGS = [record | {"terms": ["Summer 2039"]} for record in LISTINGS]


def _open_handler(request: httpx.Request) -> httpx.Response:
    """Like _handler, with a term that is not over and ATS APIs that know no board."""
    if "listings.json" in str(request.url):
        return httpx.Response(200, content=json.dumps(OPEN_LISTINGS).encode())
    if request.url.host in ("boards-api.greenhouse.io", "api.ashbyhq.com"):
        return httpx.Response(404, json={})
    return _handler(request)


class CapturingPublisher:
    name = "capture"

    def __init__(self) -> None:
        self.listings: list = []

    async def publish(self, listing) -> bool:
        self.listings.append(listing)
        return True


async def _scan(settings, handler, service_holder: dict | None = None):
    """One scan with a capturing publisher. Reuses the service when given one."""
    holder = service_holder if service_holder is not None else {}
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        service = holder.get("service") or ScanService(settings, client, poster=_no_post)
        holder["service"] = service
        service._client = client
        for source in (*(service._listing_sources or []), service._job_boards):
            source._client = client
        capture = CapturingPublisher()
        service._publishers = [capture]
        await service.run_scan(guild_id=1, triggered_by="test")
    return capture.listings[-1]


@pytest.fixture
def publishing(settings) -> Settings:
    settings.enable_github_publish = True
    return settings


async def test_a_failed_feed_freezes_last_updated_and_is_named(db, publishing):
    """Regression: a failed fetch returned [] and the README said "just updated"."""

    def broken(request: httpx.Request) -> httpx.Response:
        return (
            httpx.Response(503) if "listings.json" in str(request.url) else _open_handler(request)
        )

    holder: dict = {}
    good = await _scan(publishing, _open_handler, holder)
    assert good.failures == [] and good.last_updated is not None

    bad = await _scan(publishing, broken, holder)
    assert bad.last_updated == good.last_updated
    assert bad.failures == ["github_listings: HTTP 503"]
    assert bad.rows == good.rows, "known roles stay listed while the feed is down"


async def test_failing_search_is_reported_without_leaking_the_request(db, publishing):
    publishing.max_queries_per_scan = 2
    publishing.search_providers = ["google_pse"]
    publishing.google_pse_api_key = "SECRETKEY"
    publishing.google_pse_cx = "cx"

    def handler(request: httpx.Request) -> httpx.Response:
        if "googleapis" in str(request.url):
            return httpx.Response(403, text=f"denied for {request.url}")
        return _open_handler(request)

    listing = await _scan(publishing, handler)
    assert listing.last_updated is None, "search has never succeeded"
    assert listing.failures == ["search: 2 of 2 queries failed (HTTP 403)"]
    assert "SECRETKEY" not in str(listing)


async def test_role_closed_in_the_feed_leaves_the_listing(db, publishing):
    holder: dict = {}
    before = await _scan(publishing, _open_handler, holder)
    target = before.rows[0]
    target_url = next(r["url"] for r in LISTINGS if r["company_name"] == target.company)

    def closed(request: httpx.Request) -> httpx.Response:
        if "listings.json" not in str(request.url):
            return _open_handler(request)
        records = [r | {"active": r["active"] and r["url"] != target_url} for r in OPEN_LISTINGS]
        return httpx.Response(200, content=json.dumps(records).encode())

    after = await _scan(publishing, closed, holder)
    assert target.url in {row.url for row in before.rows}
    assert target.url not in {row.url for row in after.rows}
    assert after.dropped["closed_in_feed"] == 1


async def test_stored_rows_are_refreshed_even_outside_the_lookback_window(db, publishing):
    """Rows stored with a cut location used to keep it for as long as they were open."""
    holder: dict = {}
    await _scan(publishing, _open_handler, holder)
    maker = get_sessionmaker()
    async with maker() as session:
        job = (await session.execute(select(Job).where(Job.platform_slug == "ashby"))).scalar_one()
        job.location, job.source_meta = "A; B; C (+2 more)", None
        await session.commit()

    publishing.github_listings_lookback_days = 1  # every fixture is older than this
    await _scan(publishing, _open_handler)
    async with maker() as session:
        job = await session.get(Job, job.id)
        assert job.location == "SF"
        assert job.source_meta["terms"]


async def test_new_grad_and_canadian_roles_are_listed_but_not_posted(db, publishing):
    from jobbot.services import settings_service

    publishing.github_new_grad_listings_url = "https://example.com/new_grad.json"
    await settings_service.set_locations(1, "Seattle", required=True)
    base = {"active": True, "is_visible": True, "category": "Software", "date_posted": 1797811200}
    intern = base | {
        "url": "https://x.wd1.myworkdayjobs.com/S/job/V/SWE_R1",
        "title": "Software Engineer Intern",
        "company_name": "Maple",
        "terms": ["Summer 2039"],
        "locations": ["Vancouver, BC, Canada"],
    }
    grad = base | {
        "url": "https://x.wd1.myworkdayjobs.com/S/job/S/SWE_R2",
        "title": "Software Engineer, New Grad 2039",
        "company_name": "Grad",
        "locations": ["Seattle, WA"],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if "new_grad.json" in str(request.url):
            return httpx.Response(200, content=json.dumps([grad]).encode())
        if "listings.json" in str(request.url):
            return httpx.Response(200, content=json.dumps([intern]).encode())
        return _open_handler(request)

    listing = await _scan(publishing, handler)
    assert {(row.company, row.canada, row.term) for row in listing.rows} == {
        ("Maple", True, "Summer 2039"),
        ("Grad", False, "Full-time 2039"),
    }
    async with get_sessionmaker()() as session:
        jobs = list((await session.execute(select(Job))).scalars())
    assert len(jobs) == 2 and not any(job.posted_to_discord for job in jobs)


# --- company job boards ------------------------------------------------------ #
def _board_record(job_id: int, **overrides) -> dict:
    return {
        "url": f"https://job-boards.greenhouse.io/acme/jobs/{job_id}",
        "title": "Software Engineer Intern",
        "company_name": "Acme",
        "active": True,
        "is_visible": True,
        "category": "Software",
        "date_posted": 1797811200,
        "locations": ["SF"],
        "terms": ["Summer 2039"],
    } | overrides


def _acme(records: list[dict]):
    """A feed with `records`, and a board where jobs 1 and 2 are open."""
    jobs = [
        {
            "id": job_id,
            "title": f"Software Engineer Intern, Team {job_id} (Summer 2039)",
            "absolute_url": f"https://job-boards.greenhouse.io/acme/jobs/{job_id}",
            "location": {"name": "San Francisco, California"},
            "first_published": "2026-12-01T00:00:00Z",
            "company_name": "Acme",
        }
        for job_id in (1, 2)
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if "listings.json" in str(request.url):
            return httpx.Response(200, json=records)
        if request.url.host == "boards-api.greenhouse.io":
            if request.url.path.endswith("/acme/jobs"):
                return httpx.Response(200, json={"jobs": jobs})
            job_id = int(request.url.path.rsplit("/", 1)[1])
            return httpx.Response(200, json=jobs[job_id - 1])
        return _handler(request)

    return handler


async def _jobs_by_id() -> dict[str | None, Job]:
    async with get_sessionmaker()() as session:
        return {j.external_job_id: j for j in (await session.execute(select(Job))).scalars()}


async def test_board_of_a_known_company_adds_roles_the_feed_lacks(db, publishing):
    holder: dict = {}
    handler = _acme([_board_record(1)])
    listing = await _scan(publishing, handler, holder)
    assert {row.job_id for row in listing.rows} == {"1", "2"}
    assert all(row.verified for row in listing.rows)
    assert listing.failures == [] and listing.last_updated is not None

    jobs = await _jobs_by_id()
    assert jobs["1"].title == "Software Engineer Intern" and jobs["1"].location == "SF", (
        "the feed's wording stays"
    )

    await _scan(publishing, handler, holder)
    from jobbot.db.models import JobVersion

    async with get_sessionmaker()() as session:
        versions = (await session.execute(select(func.count()).select_from(JobVersion))).scalar()
    assert versions == 0, "feed and board must not overwrite each other every scan"


async def test_employer_board_outranks_a_feed_that_says_closed(db, publishing):
    holder: dict = {}
    await _scan(publishing, _acme([_board_record(1)]), holder)
    listing = await _scan(publishing, _acme([_board_record(1, active=False)]), holder)
    assert "1" in {row.job_id for row in listing.rows}


async def test_role_open_on_the_board_again_is_listed_again(db, publishing):
    from jobbot.db.models import JobStatus

    holder: dict = {}
    await _scan(publishing, _acme([_board_record(1)]), holder)
    async with get_sessionmaker()() as session:
        job = (await session.execute(select(Job).where(Job.external_job_id == "2"))).scalar_one()
        job.status = JobStatus.expired
        await session.commit()
    listing = await _scan(publishing, _acme([_board_record(1)]), holder)
    assert "2" in {row.job_id for row in listing.rows}


async def test_boards_are_remembered_from_stored_jobs_when_the_feed_is_down(db, publishing):
    await _scan(publishing, _acme([_board_record(1)]))
    up = _acme([])

    def feed_down(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503) if "listings.json" in str(request.url) else up(request)

    listing = await _scan(publishing, feed_down)  # a new service, as after a restart
    assert listing.failures == ["github_listings: HTTP 503"], "the boards were still read"


async def test_platform_scan_reads_only_that_ats(db, publishing):
    await _scan(publishing, _acme([_board_record(1)]))
    hosts: list[str] = []
    up = _acme([])

    def record(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        return up(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(record)) as client:
        publishing.enable_github_publish = False
        service = ScanService(publishing, client, poster=_no_post)
        await service.run_scan(guild_id=1, platform_filter="lever")
        assert hosts == [], "Acme is not on Lever"
        await service.run_scan(guild_id=1, platform_filter="greenhouse")
        assert "boards-api.greenhouse.io" in hosts


async def test_without_a_search_provider_search_is_off_and_not_a_failure(db, publishing):
    publishing.search_providers = []
    publishing.max_queries_per_scan = 40
    listing = await _scan(publishing, _acme([_board_record(1)]))
    assert [source.name for source in listing.sources] == ["github_listings", "job_boards"]
    assert listing.failures == []


def test_no_search_provider_is_a_valid_configuration(monkeypatch):
    monkeypatch.setenv("SEARCH_PROVIDERS", "")
    assert Settings(discord_token="x" * 20, _env_file=None).search_providers == []
