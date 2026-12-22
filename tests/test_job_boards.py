"""Company job boards read straight from Greenhouse, Lever and Ashby."""

from __future__ import annotations

import httpx
import pytest

from jobbot.listing import ats as ats_module
from jobbot.parsing.models import NEW_GRAD
from jobbot.sources.job_boards import (
    Board,
    JobBoardsSource,
    boards_from_links,
    employment_type_from_title,
)

UUID_A = "6741d7db-47e5-4ccf-835c-0abb2d03d774"
UUID_B = "0e8e9262-0597-4068-ac9d-42d06664fff9"

GREENHOUSE = {
    "jobs": [
        {
            "id": 111,
            "title": "Software Engineer Intern",
            "absolute_url": "https://acme.com/careers?gh_jid=111&gh_src=x",
            "location": {"name": "Toronto, ON, Canada"},
            "first_published": "2026-12-01T09:00:00-05:00",
            "company_name": "Acme Inc",
        },
        {
            "id": 112,
            "title": "Senior Software Engineer",
            "absolute_url": "https://acme.com/careers?gh_jid=112",
        },
        {"id": 113, "title": "Marketing Intern", "absolute_url": "https://acme.com/?gh_jid=113"},
        {"id": 114, "title": "Backend Intern", "absolute_url": "https://acme.com/careers"},
        {"id": 115, "title": "Backend Intern", "absolute_url": "javascript:alert(1)"},
    ]
}
LEVER = [
    {
        "id": UUID_A,
        "text": "Software Engineer, New Grad",
        "hostedUrl": f"https://jobs.lever.co/beta/{UUID_A}",
        "categories": {"location": "Seattle", "allLocations": ["Seattle", "New York; NY"]},
        "createdAt": 1797811200000,
    }
]
ASHBY = {
    "jobs": [
        {
            "id": UUID_B,
            "title": "Mobile Engineer Intern",
            "jobUrl": f"https://jobs.ashbyhq.com/gamma/{UUID_B}",
            "location": "Vancouver",
            "secondaryLocations": [{"location": "Remote Canada"}],
            "publishedAt": "2026-12-02T00:00:00+00:00",
            "isListed": True,
        },
        {
            "id": UUID_A,
            "title": "Software Engineer Intern",
            "jobUrl": f"https://jobs.ashbyhq.com/gamma/{UUID_A}",
            "isListed": False,
        },
    ]
}
BOARDS = {
    Board("greenhouse", "acme"): None,
    Board("lever", "beta"): "Beta",
    Board("ashby", "gamma"): "Gamma",
}


@pytest.fixture(autouse=True)
def _no_retry_delay(monkeypatch):
    async def instant(_seconds):
        return None

    monkeypatch.setattr(ats_module.asyncio, "sleep", instant)


def _respond(request: httpx.Request) -> httpx.Response:
    body = {
        "/v1/boards/acme/jobs": GREENHOUSE,
        "/v0/postings/beta": LEVER,
        "/posting-api/job-board/gamma": ASHBY,
    }.get(request.url.path)
    return httpx.Response(404) if body is None else httpx.Response(200, json=body)


async def _fetch(boards, handler=_respond, **kwargs):
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        source = JobBoardsSource(client)
        return source, {job.external_job_id: job for job in await source.fetch(boards, **kwargs)}


async def test_reads_all_three_apis_and_keeps_only_wanted_roles():
    source, jobs = await _fetch(BOARDS)
    assert set(jobs) == {"111", "114", UUID_A, UUID_B}
    assert source.last_error is None

    intern = jobs["111"]
    assert (intern.company, intern.platform_slug) == ("Acme Inc", "greenhouse")
    assert intern.employment_type == "INTERN"
    assert intern.canonical_url == "https://acme.com/careers?gh_jid=111"
    assert intern.posting_date.date().isoformat() == "2026-12-01"
    assert intern.source_meta is None

    grad = jobs[UUID_A]
    assert (grad.company, grad.employment_type) == ("Beta", NEW_GRAD)
    assert grad.location == "Seattle; New York; NY"

    assert jobs[UUID_B].location == "Vancouver; Remote Canada"
    assert jobs[UUID_B].remote_status == "Remote"


async def test_link_that_names_no_job_falls_back_to_the_hosted_page():
    _, jobs = await _fetch(BOARDS)
    assert jobs["114"].url == "https://job-boards.greenhouse.io/acme/jobs/114"


async def test_open_jobs_cover_every_listed_role():
    source, _ = await _fetch(BOARDS)
    assert source.open_jobs["greenhouse:112"] == "acme"
    assert f"ashby:{UUID_A}" not in source.open_jobs, "unlisted is not open"


async def test_a_missing_board_is_not_a_failure_but_an_error_is():
    source, jobs = await _fetch({Board("lever", "gone"): None, **BOARDS})
    assert source.last_error is None and len(jobs) == 4

    def lever_down(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503) if "lever" in request.url.host else _respond(request)

    source, jobs = await _fetch(BOARDS, lever_down)
    assert source.last_error == "1 of 3 boards failed (HTTP 503 x1)"
    assert set(jobs) == {"111", "114", UUID_B}, "the other boards still count"


async def test_unexpected_body_is_an_error():
    source, jobs = await _fetch(BOARDS, lambda request: httpx.Response(200, json={"jobs": [1]}))
    assert jobs == {}
    assert source.last_error == "3 of 3 boards failed (unexpected response x3)"


async def test_ats_filter_and_no_boards():
    source, jobs = await _fetch(BOARDS, ats={"ashby"})
    assert set(jobs) == {UUID_B}
    source, jobs = await _fetch({})
    assert jobs == {} and source.last_error


def test_boards_from_links():
    boards = boards_from_links(
        [
            ("https://boards.greenhouse.io/acme/jobs/1", None),
            ("https://boards.greenhouse.io/acme/jobs/2", "Acme"),
            (f"https://jobs.lever.co/beta/{UUID_A}/apply", "Beta"),
            ("https://www.stripe.com/jobs/search?gh_jid=9", "Stripe Payments"),
            ("https://x.wd1.myworkdayjobs.com/S/job/V/SWE_R1", "Workday Co"),
            (None, "No link"),
        ]
    )
    assert boards == {
        Board("greenhouse", "acme"): "Acme",
        Board("lever", "beta"): "Beta",
        Board("greenhouse", "stripepayments"): None,
        Board("greenhouse", "stripe"): None,
    }


@pytest.mark.parametrize(
    "title,expected",
    [
        ("Software Engineer Intern", "INTERN"),
        ("Software Engineering Internship, New Grad track", "INTERN"),
        ("Backend Developer Co-op", "INTERN"),
        ("Software Engineer, New Grad", NEW_GRAD),
        ("2027 Early Career Software Engineer", NEW_GRAD),
        ("Graduate Software Engineer", NEW_GRAD),
        ("Software Engineer, Internal Tools", None),
        ("Software Engineer, Student Experience", None),
        ("Database Administrator - Graduates - AI Training", None),
    ],
)
def test_employment_type_from_title(title, expected):
    assert employment_type_from_title(title) == expected


async def test_rate_limited_boards_are_retried_after_the_wait_the_api_asks_for(monkeypatch):
    waits: list[float] = []

    async def record(seconds):
        waits.append(seconds)

    monkeypatch.setattr(ats_module.asyncio, "sleep", record)
    refusals = 4

    def limited(request: httpx.Request) -> httpx.Response:
        nonlocal refusals
        if "lever" in request.url.host and refusals:
            refusals -= 1
            return httpx.Response(429, headers={"Retry-After": "30"})
        return _respond(request)

    source, jobs = await _fetch(BOARDS, limited)
    assert source.last_error is None and UUID_A in jobs
    assert sum(wait > 29 for wait in waits) == 4


async def test_a_board_that_stays_rate_limited_is_reported():
    source, _ = await _fetch(BOARDS, lambda request: httpx.Response(429))
    assert source.last_error == "3 of 3 boards failed (HTTP 429 x3)"


async def test_requests_to_one_host_are_spaced_out(monkeypatch):
    waits: list[float] = []

    async def record(seconds):
        waits.append(seconds)

    monkeypatch.setattr(ats_module.asyncio, "sleep", record)
    boards = {Board("lever", f"org{n}"): None for n in range(10)}
    await _fetch(boards)
    assert len(waits) == 9 and max(waits) > 1.5, "the tenth request waits about 1.8 s"
