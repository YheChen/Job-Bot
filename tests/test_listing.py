"""The published listing: roles, terms, Canada, ATS checks and the pipeline."""

from __future__ import annotations

from datetime import UTC, date, datetime
from types import SimpleNamespace

import httpx
import pytest

from jobbot.listing import ats as ats_module
from jobbot.listing.ats import ATSVerifier, Liveness
from jobbot.listing.build import build_listing
from jobbot.listing.canada import is_canadian, is_target_canada
from jobbot.listing.roles import classify
from jobbot.listing.terms import find_terms, infer_term, term_is_over
from jobbot.parsing.identity import employer_identity, identity_key
from jobbot.parsing.models import NEW_GRAD

NOW = datetime(2026, 12, 21, 17, 0, tzinfo=UTC)
TODAY = NOW.date()
UUID_A = "6741d7db-47e5-4ccf-835c-0abb2d03d774"
UUID_B = "0e8e9262-0597-4068-ac9d-42d06664fff9"


# --- roles ---------------------------------------------------------------- #
@pytest.mark.parametrize(
    "title",
    [
        "Software Engineer Intern",
        "Backend Intern",
        "Fullstack Software Engineer Intern - 2027 Summer",
        "Mobile Applications Intern - Automated Diagnostics",
        "AI Infrastructure Engineer Intern",
        "GPU Compiler Intern",
        "Repair and Reuse Database Intern",
        "MLOps Software Engineer Intern",
        "Engineer Intern - RL Post-Training for LLMs",
        "Machine Learning Engineer Project Intern - Monetization",
        "Software Engineer - Hardware Test Tools",
        "Software Engineer Intern - Rising Senior Undergraduate",
        "System Software / Embedded Intern",
    ],
)
def test_software_roles_stay(title):
    assert classify(title, category="AI/ML/Data") is None


@pytest.mark.parametrize(
    "title,reason",
    [
        ("Wireless Hardware Engineer Intern", "hardware"),
        ("Firmware Engineer Intern", "hardware"),
        ("R&D Intern - AI-Driven FPGA", "hardware"),
        ("Mechanical Engineer Intern", "hardware"),
        ("Machine Learning PhD Intern - LLMs", "phd_or_research_scientist"),
        ("Research Scientist Intern - Personalization", "phd_or_research_scientist"),
        ("Technical Product Manager Intern", "product_or_program_management"),
        ("Front End Developer & UI/UX Designer Intern", "design"),
        ("Data Science Intern", "data_science"),
        ("AI GTM Engineer Intern", "sales"),
        ("Senior Software Engineer", "senior"),
        ("Lead Data Engineer", "senior"),
        ("HR Operations & AI Intern", "not_software"),
        ("Legal AI Enablement Intern", "not_software"),
    ],
)
def test_other_roles_are_dropped(title, reason):
    assert classify(title, category="AI/ML/Data") == reason


def test_phd_only_degree_is_dropped_and_mixed_is_not():
    assert classify("Software Engineer Intern", degrees=["PhD"]) == "phd_or_research_scientist"
    assert classify("Software Engineer Intern", degrees=["Bachelor's", "PhD"]) is None


def test_generic_engineering_title_needs_the_feed_to_call_it_software():
    assert classify("Engineering Intern", category="Software") is None
    assert classify("Engineering Intern", category="AI/ML/Data") == "not_software"


# --- terms ---------------------------------------------------------------- #
@pytest.mark.parametrize(
    "text,expected",
    [
        ("Software Engineer Intern - Summer 2027", ["Summer 2027"]),
        ("2027 Summer Intern", ["Summer 2027"]),
        ("SWE Intern (Summer '27)", ["Summer 2027"]),
        ("Winter/Spring 2027 Co-op", ["Winter 2027", "Spring 2027"]),
        ("Summer Internship 2027", ["Summer 2027"]),
        ("Autumn 2027", ["Fall 2027"]),
        ("Co-op, January 2027 start", ["Winter 2027"]),
        ("Software Engineer Intern", []),
    ],
)
def test_find_terms(text, expected):
    assert find_terms(text) == expected


def _term(title="SWE Intern", *, description=None, stored=None, new_grad=False, posted=None):
    return infer_term(
        titles=(title,),
        description=description,
        stored=stored,
        new_grad=new_grad,
        posted=posted,
        today=TODAY,
    )


def test_title_beats_description_beats_feed():
    assert _term("SWE Intern Fall 2027", description="Summer 2027", stored="Winter 2027") == (
        "Fall 2027"
    )
    assert _term(description="Join us for Summer 2027.", stored="Winter 2027") == "Summer 2027"
    assert _term(stored="Winter 2027") == "Winter 2027"
    assert _term() == "Unknown"


def test_graduation_dates_are_not_terms():
    text = "You are graduating between Fall 2027 and Spring 2028. Based in NYC."
    assert _term(description=text) == "Unknown"
    assert _term(description=f"{text} This Summer 2027 program is paid.") == "Summer 2027"


def test_the_earliest_open_term_wins():
    """The feed lists several, and the old code took the first even if past."""
    assert _term(stored="Summer 2026; Summer 2027; Fall 2027") == "Summer 2027"


def test_full_time_terms():
    assert _term("Software Engineer New Grad - 2027", new_grad=True) == "Full-time 2027"
    assert _term("Software Engineer, 2027 Start", new_grad=True) == "Full-time 2027"
    assert _term("Software Engineer", new_grad=True) == "Full-time"


@pytest.mark.parametrize(
    "term,over",
    [
        ("Summer 2026", True),
        ("Fall 2026", True),
        ("Winter 2027", False),
        ("Full-time 2026", False),
        ("Full-time 2025", True),
        ("2025", True),
        ("Unknown", False),
        ("Full-time", False),
    ],
)
def test_past_terms(term, over):
    assert term_is_over(term, TODAY) is over


def test_winter_named_after_the_year_it_is_advertised_in():
    assert _term(stored="Winter 2026", posted=date(2026, 11, 30)) == "Winter 2027"
    assert _term(stored="Winter 2026", posted=date(2025, 11, 30)) == "Winter 2026"


# --- Canada --------------------------------------------------------------- #
@pytest.mark.parametrize(
    "location",
    [
        "Toronto, ON, Canada",
        "Waterloo, ON",
        "Vancouver, British Columbia",
        "Montréal, Québec",
        "Vancouver",
        "Toronto, CA",
        "Remote in Canada",
        "Canada",
    ],
)
def test_canadian_locations(location):
    assert is_canadian(location)
    assert is_target_canada(f"NYC; {location}")


@pytest.mark.parametrize(
    "location",
    ["Vancouver, WA", "Waterloo, IA", "Ontario, CA", "Waterloo, Belgium", "Remote in USA", "SF"],
)
def test_places_that_only_sound_canadian(location):
    assert not is_canadian(location)


def test_other_canadian_cities_do_not_bypass_the_location_filter():
    assert is_canadian("Halifax, NS, Canada")
    assert not is_target_canada("Halifax, NS, Canada")


# --- identity ------------------------------------------------------------- #
@pytest.mark.parametrize(
    "url,key",
    [
        ("https://job-boards.greenhouse.io/acme/jobs/123456", "greenhouse:123456"),
        ("https://boards.greenhouse.io/embed/job_app?for=acme&token=123456", "greenhouse:123456"),
        ("https://careers.acme.com/jobs?gh_jid=123456", "greenhouse:123456"),
        (f"https://jobs.ashbyhq.com/acme/{UUID_A}/application?embed=true", f"ashby:{UUID_A}"),
        (f"https://jobs.lever.co/acme/{UUID_B}/apply", f"lever:{UUID_B}"),
        ("https://apply.workable.com/acme/j/abc123def4/", "workable:acme:abc123def4"),
        (
            "https://x.wd1.myworkdayjobs.com/en-US/Site/job/NYC/SWE_JR-165052-1",
            "workday:x:jr-165052",
        ),
    ],
)
def test_identity_key(url, key):
    assert identity_key(url) == key


def test_workday_ids_are_only_unique_within_a_tenant():
    one = identity_key("https://a.wd1.myworkdayjobs.com/S/job/NYC/SWE_R1234")
    two = identity_key("https://b.wd1.myworkdayjobs.com/S/job/NYC/SWE_R1234")
    assert one != two


def test_links_without_an_id_are_normalized():
    assert identity_key("https://www.acme.com/jobs/swe/apply?utm_source=x") == identity_key(
        "https://acme.com/jobs/swe/"
    )
    assert employer_identity("not a url") is None


# --- ATS verification ----------------------------------------------------- #
@pytest.fixture(autouse=True)
def _no_retry_delay(monkeypatch):
    async def instant(_seconds):
        return None

    monkeypatch.setattr(ats_module.asyncio, "sleep", instant)


GREENHOUSE_JOB = {
    "id": 111111,
    "title": "Software Engineer Intern",
    "first_published": "2026-12-01T09:00:00-05:00",
    "updated_at": "2026-12-20T09:00:00-05:00",
    "location": {"name": "Toronto"},
    "content": "&lt;p&gt;Our Summer 2027 program&lt;/p&gt;",
}
ROUTES: dict[str, tuple[int, object]] = {
    "boards-api.greenhouse.io/v1/boards/acme": (200, {"name": "Acme"}),
    "boards-api.greenhouse.io/v1/boards/acme/jobs/111111": (200, GREENHOUSE_JOB),
    "api.ashbyhq.com/posting-api/job-board/acme": (
        200,
        {
            "jobs": [
                {
                    "id": UUID_A,
                    "title": "SWE Intern",
                    "isListed": True,
                    "publishedAt": "2026-12-10T00:00:00Z",
                    "location": "NYC",
                    "secondaryLocations": [{"location": "Toronto"}],
                },
                {"id": UUID_B, "title": "Hidden", "isListed": False},
            ]
        },
    ),
    "api.lever.co/v0/postings/acme": (200, [{"id": "other"}]),
    f"api.lever.co/v0/postings/acme/{UUID_B}": (
        200,
        {
            "id": UUID_B,
            "text": "SWE Intern",
            "createdAt": 1797638400000,
            "categories": {"location": "NYC", "allLocations": ["NYC", "Vancouver"]},
        },
    ),
    "apply.workable.com/api/v1/widget/accounts/acme": (
        200,
        {
            "jobs": [
                {
                    "shortcode": "ABC123DEF4",
                    "title": "SWE Intern",
                    "published_on": "2026-12-11",
                    "city": "Montreal",
                    "country": "Canada",
                }
            ]
        },
    ),
    "api.ashbyhq.com/posting-api/job-board/broken": (500, {}),
    "api.ashbyhq.com/posting-api/job-board/odd": (200, ["surprise"]),
}


def _route(request: httpx.Request) -> httpx.Response:
    status, body = ROUTES.get(f"{request.url.host}{request.url.path}", (404, {}))
    return httpx.Response(status, json=body)


async def _verify(url: str, company: str | None = None):
    async with httpx.AsyncClient(transport=httpx.MockTransport(_route)) as client:
        verifier = ATSVerifier(client)
        return await verifier.verify(url, company=company), verifier


@pytest.mark.parametrize(
    "url,posted,locations",
    [
        ("https://job-boards.greenhouse.io/acme/jobs/111111", date(2026, 12, 1), ("Toronto",)),
        (f"https://jobs.ashbyhq.com/acme/{UUID_A}", date(2026, 12, 10), ("NYC", "Toronto")),
        (f"https://jobs.lever.co/acme/{UUID_B}", date(2026, 12, 19), ("NYC", "Vancouver")),
        ("https://apply.workable.com/acme/j/ABC123DEF4", date(2026, 12, 11), ("Montreal, Canada",)),
    ],
)
async def test_live_jobs_carry_the_employers_date_and_locations(url, posted, locations):
    result, _ = await _verify(url)
    assert result.liveness is Liveness.live
    assert result.posted_at.date() == posted
    assert result.locations == locations


@pytest.mark.parametrize(
    "url",
    [
        "https://job-boards.greenhouse.io/acme/jobs/999999",
        f"https://jobs.ashbyhq.com/acme/{UUID_B}",  # isListed false
        f"https://jobs.ashbyhq.com/acme/{UUID_A.replace('6', '7')}",
        f"https://jobs.lever.co/acme/{UUID_A}",
        "https://apply.workable.com/acme/j/FFFFFF0000",
    ],
)
async def test_jobs_missing_from_a_known_board_are_delisted(url):
    result, _ = await _verify(url)
    assert result.liveness is Liveness.delisted


@pytest.mark.parametrize(
    "url",
    [
        "https://x.wd1.myworkdayjobs.com/S/job/NYC/SWE_R1234",
        "https://job-boards.greenhouse.io/nosuchboard/jobs/111111",
        "https://jobs.ashbyhq.com/nosuchboard/" + UUID_A,
        "https://jobs.lever.co/nosuchsite/" + UUID_A,
        "https://www.tesla.com/careers/search/job/292512",
    ],
)
async def test_unknown_is_never_reported_as_open_or_closed(url):
    result, verifier = await _verify(url)
    assert result.liveness is Liveness.unverified
    assert not verifier.stats.errors, "having no API is not a failure"


@pytest.mark.parametrize("board", ["broken", "odd"])
async def test_api_errors_leave_the_job_unverified_and_are_counted(board):
    result, verifier = await _verify(f"https://jobs.ashbyhq.com/{board}/{UUID_A}")
    assert result.liveness is Liveness.unverified
    assert sum(verifier.stats.errors["ashby"].values()) == 1


async def test_hidden_board_is_confirmed_only_by_a_hit():
    hit, _ = await _verify("https://careers.acme.com/jobs?gh_jid=111111", "Acme, Inc.")
    assert hit.liveness is Liveness.live
    miss, _ = await _verify("https://careers.acme.com/jobs?gh_jid=999999", "Acme")
    assert miss.liveness is Liveness.unverified


# --- pipeline ------------------------------------------------------------- #
def _job(url: str, title="Software Engineer Intern", **overrides):
    job = dict(
        title=title,
        company="Acme",
        location="NYC",
        canonical_url=url,
        platform_slug=None,
        external_job_id="feed-uuid",
        employment_type="INTERN",
        internship_term="Summer 2027",
        description=None,
        posted_at=datetime(2026, 12, 15, tzinfo=UTC),
        first_seen_at=None,
        source_meta=None,
    )
    return SimpleNamespace(**(job | overrides))


async def _build(*jobs, closed=frozenset()):
    async with httpx.AsyncClient(transport=httpx.MockTransport(_route)) as client:
        return await build_listing(jobs, verifier=ATSVerifier(client), closed_links=closed, now=NOW)


async def test_every_input_is_a_row_or_a_counted_drop():
    workday = "https://x.wd1.myworkdayjobs.com/S/job/NYC/SWE_"
    jobs = [
        _job("https://job-boards.greenhouse.io/acme/jobs/111111"),
        _job("https://acme.com/careers?gh_jid=111111"),  # same requisition
        _job("https://job-boards.greenhouse.io/acme/jobs/999999"),  # delisted
        _job(f"{workday}R1", title="Data Scientist Intern"),
        _job(f"{workday}R2", internship_term="Summer 2026"),
        _job(f"{workday}R3"),  # closed upstream
        _job(f"{workday}R4"),
        _job(f"{workday}R5", employment_type=NEW_GRAD, title="Software Engineer, New Grad 2027"),
    ]
    listing = await _build(*jobs, closed={identity_key(f"{workday}R3")})
    assert len(listing.rows) + sum(listing.dropped.values()) == len(jobs)
    assert dict(listing.dropped) == {
        "duplicate": 1,
        "delisted_by_employer": 1,
        "data_science": 1,
        "term_already_past": 1,
        "closed_in_feed": 1,
    }
    by_id = {row.job_id: row for row in listing.rows}
    assert set(by_id) == {"111111", "R4", "R5"}
    assert by_id["111111"].verified and by_id["111111"].age_days(NOW) == 20
    assert not by_id["R4"].verified and by_id["R4"].age_days(NOW) is None
    assert by_id["R5"].term == "Full-time 2027"


async def test_same_company_and_title_with_different_ids_are_both_kept():
    listing = await _build(
        _job("https://x.wd1.myworkdayjobs.com/S/job/NYC/SWE_R1"),
        _job("https://x.wd1.myworkdayjobs.com/S/job/NYC/SWE_R2"),
    )
    assert len(listing.rows) == 2


async def test_no_cap_and_newest_first():
    jobs = [
        _job(
            f"https://x.wd1.myworkdayjobs.com/S/job/NYC/SWE_R{n}",
            posted_at=datetime(2026, 1 + n % 12, 1 + n % 28, tzinfo=UTC),
        )
        for n in range(450)
    ]
    listing = await _build(*jobs)
    assert len(listing.rows) == 450
    dates = [row.feed_posted_at for row in listing.rows]
    assert dates == sorted(dates, reverse=True)


async def test_canada_found_only_in_the_employers_locations():
    listing = await _build(_job(f"https://jobs.ashbyhq.com/acme/{UUID_A}", location="NYC"))
    assert [row.canada for row in listing.rows] == [True]
