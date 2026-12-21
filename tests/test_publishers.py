from __future__ import annotations

import base64
import json
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from jobbot.listing.build import Listing, ListingRow, SourceStatus
from jobbot.publishers.github_readme import GitHubReadmePublisher
from jobbot.publishers.markdown import (
    SECTION_BEGIN,
    SECTION_END,
    content_hash,
    escape_cell,
    extract_content_hash,
    merge_section,
    render_json,
    render_readme,
    render_section,
    safe_url,
)

NOW = datetime(2026, 12, 21, 17, 5, tzinfo=UTC)
EM_DASH = "\u2014"

ROW = ListingRow(
    company="Acme",
    title="Software Engineer Intern",
    locations=("Seattle, WA",),
    employer_locations=("Seattle",),
    term="Summer 2027",
    url="https://jobs.ashbyhq.com/acme/1",
    ats="ashby",
    job_id="1",
    verified=True,
    unverified_reason=None,
    employer_posted_at=NOW - timedelta(days=3),
    feed_posted_at=NOW,
    canada=False,
)
CANADA_ROW = replace(ROW, company="Maple", locations=("Toronto, ON, Canada",), canada=True)
OK_SOURCE = SourceStatus("feed", ok=True, last_success_at=NOW)


def _listing(*rows: ListingRow, sources=(OK_SOURCE,), errors=()) -> Listing:
    return Listing(
        rows=list(rows),
        dropped=Counter(duplicate=2),
        sources=list(sources),
        verification_errors=list(errors),
    )


# --- cell escaping (published publicly; input is third-party) ------------- #
def test_pipes_are_escaped_so_rows_cannot_split():
    assert "\\|" in escape_cell("Backend | Frontend")


def test_newlines_are_collapsed():
    assert "\n" not in escape_cell("Software\nEngineer\r\nIntern")


def test_markdown_and_html_specials_are_escaped():
    out = escape_cell("<img src=x onerror=alert(1)> [link](evil) **bold**")
    assert "<" not in out and ">" not in out
    assert "&lt;img" in out
    assert "[link]" not in out
    assert "**bold**" not in out


def test_control_characters_removed():
    assert "\x00" not in escape_cell("Bad\x00Title\x07")


def test_empty_values_say_unknown():
    assert escape_cell(None) == "Unknown"
    assert escape_cell("   ") == "Unknown"


def test_long_values_are_not_cut():
    cities = "; ".join(f"City {n}, ON, Canada" for n in range(40))
    assert escape_cell(cities) == cities


@pytest.mark.parametrize(
    "url",
    ["javascript:alert(1)", "data:text/html,x", "ftp://x/y", None, "", "http://a b", "http://a|b"],
)
def test_unsafe_urls_are_rejected(url):
    assert safe_url(url) is None


def test_http_urls_pass():
    assert safe_url("https://jobs.lever.co/a/1") == "https://jobs.lever.co/a/1"


# --- rendering ------------------------------------------------------------ #
def test_header_line_keeps_the_format_the_daily_sweep_reads():
    md = render_section(_listing(ROW, CANADA_ROW), now=NOW)
    assert "_2 open roles · last updated 2026-12-21 17:05 UTC_" in md.splitlines()
    assert "_1 open role · " in render_section(_listing(ROW), now=NOW)
    assert "_0 open roles · " in render_section(_listing(), now=NOW)


def test_canada_section_comes_first():
    md = render_section(_listing(ROW, CANADA_ROW), now=NOW)
    canada, elsewhere = md.index("### Canada (1)"), md.index("### Everywhere else (1)")
    assert canada < md.index("Maple") < elsewhere < md.index("| Acme")
    assert md.count("| Company | Role | Location | Term | Application | Age |") == 2


def test_age_is_the_employers_and_unknown_without_one():
    assert "| 3d |" in render_section(_listing(ROW), now=NOW)
    assert "| today |" in render_section(_listing(replace(ROW, employer_posted_at=NOW)), now=NOW)
    # feed_posted_at is set, and must not be passed off as the employer's date.
    unverified = replace(ROW, employer_posted_at=None, verified=False)
    assert "| Unknown |" in render_section(_listing(unverified), now=NOW)


def test_unverified_rows_are_marked():
    md = render_section(_listing(replace(ROW, verified=False)), now=NOW)
    assert "[Apply](<https://jobs.ashbyhq.com/acme/1>) UNVERIFIED |" in md
    assert "UNVERIFIED |" not in render_section(_listing(ROW), now=NOW)


def test_failure_summary_sits_above_the_header_line():
    broken = SourceStatus("search", ok=False, error="HTTP 403", last_success_at=None)
    md = render_section(_listing(ROW, sources=(OK_SOURCE, broken), errors=["ashby down"]), now=NOW)
    assert "> - search: HTTP 403 (last success: never)" in md
    assert "> - ashby down" in md
    assert md.index("Source failures") < md.index("open role")
    assert "_Source failures: none (1 sources checked)_" in render_section(_listing(ROW), now=NOW)


def test_a_failed_source_holds_back_last_updated():
    earlier = NOW - timedelta(days=2)
    stale = SourceStatus("search", ok=False, error="HTTP 500", last_success_at=earlier)
    listing = _listing(ROW, sources=(OK_SOURCE, stale))
    assert listing.last_updated == earlier
    assert "last updated 2026-12-19 17:05 UTC_" in render_section(listing, now=NOW)
    never = _listing(ROW, sources=(OK_SOURCE, replace(stale, last_success_at=None)))
    assert "last updated never_" in render_section(never, now=NOW)


def test_no_em_dash_is_ever_published():
    listing = _listing(replace(ROW, title=f"SWE {EM_DASH} Infra", company=None, locations=()))
    assert EM_DASH not in render_readme(listing, now=NOW)
    assert EM_DASH not in render_json(listing, now=NOW)


def test_json_has_the_same_rows_in_the_same_order():
    listing = _listing(ROW, CANADA_ROW)
    data = json.loads(render_json(listing, now=NOW))
    assert data["count"] == 2 and data["canada_count"] == 1
    assert [job["company"] for job in data["jobs"]] == ["Maple", "Acme"]
    job = data["jobs"][1]
    assert (job["ats"], job["job_id"], job["verified"]) == ("ashby", "1", True)
    assert job["locations"] == ["Seattle, WA"]
    assert job["age_days"] == 3
    assert data["last_updated"] == "2026-12-21T17:05:00Z"
    assert data["dropped"] == {"duplicate": 2}


# --- content hash (change detection) -------------------------------------- #
def test_hash_marker_roundtrips():
    listing = _listing(ROW)
    assert extract_content_hash(render_readme(listing)) == content_hash(listing)


def test_hash_ignores_ages_but_not_a_new_fetch():
    """Half of the first 493 listing commits changed nothing but the Age column."""
    listing = _listing(ROW)
    later = render_readme(listing, now=NOW + timedelta(days=5))
    assert "| 8d |" in later
    assert extract_content_hash(later) == content_hash(listing)
    refetched = replace(OK_SOURCE, last_success_at=NOW + timedelta(hours=6))
    assert content_hash(_listing(ROW, sources=(refetched,))) != content_hash(listing)


def test_hash_changes_when_rows_or_failures_change():
    base = content_hash(_listing(ROW))
    assert base != content_hash(_listing(replace(ROW, title="Backend Intern")))
    assert base != content_hash(_listing(replace(ROW, verified=False)))
    assert base != content_hash(_listing(ROW, errors=["ashby down"]))


def test_extract_hash_missing_marker():
    assert extract_content_hash("# plain readme") is None
    assert extract_content_hash(None) is None


# --- section markers: listing inside a hand-written README ---------------- #
def _doc(inner: str = "placeholder") -> str:
    return (
        "# My Project\n\nIntro paragraph.\n\n## Openings\n\n"
        f"{SECTION_BEGIN}\n{inner}\n{SECTION_END}\n\n---\n\n## Architecture\n\nDocs.\n"
    )


def test_merge_keeps_content_before_and_after_exactly():
    out = merge_section(_doc(), render_section(_listing(ROW)))
    before, after = out.split(SECTION_BEGIN)[0], out.split(SECTION_END)[1]
    assert before == "# My Project\n\nIntro paragraph.\n\n## Openings\n\n"
    assert after == "\n\n---\n\n## Architecture\n\nDocs.\n"
    assert "placeholder" not in out and "Acme" in out


def test_merge_is_idempotent():
    section = render_section(_listing(ROW), now=NOW)
    once = merge_section(_doc(), section)
    assert merge_section(once, section) == once


def test_merge_without_markers_returns_the_standalone_document():
    assert "old file" not in merge_section("# old file", render_section(_listing(ROW)))


@pytest.mark.parametrize(
    "broken",
    [
        f"top\n{SECTION_END}\nmiddle\n{SECTION_BEGIN}\nbottom",
        f"top\n{SECTION_BEGIN}\nbottom",
        f"top\n{SECTION_END}\nbottom",
    ],
)
def test_merge_refuses_to_mangle_damaged_markers(broken):
    assert merge_section(broken, render_section(_listing(ROW))) == broken


# --- publisher validation ------------------------------------------------- #
@pytest.mark.parametrize("repo", ["", "noslash", "a/b/c", "../evil", "owner/name;rm"])
def test_invalid_repo_rejected(repo):
    with pytest.raises(ValueError, match="owner/name"):
        GitHubReadmePublisher(httpx.AsyncClient(), token="t", repo=repo)


@pytest.mark.parametrize("path", ["../../etc/passwd", "/abs/path", "a b.md", ""])
def test_invalid_path_rejected(path):
    with pytest.raises(ValueError, match="path"):
        GitHubReadmePublisher(httpx.AsyncClient(), token="t", repo="o/n", path=path)


def test_missing_token_rejected():
    with pytest.raises(ValueError, match="token"):
        GitHubReadmePublisher(httpx.AsyncClient(), token="", repo="o/n")


# --- publisher behaviour -------------------------------------------------- #
class FakeGitHub:
    """Just enough of the Git Data API to publish to."""

    def __init__(self, readme: str | None = None, *, large: bool = False) -> None:
        self.readme = readme
        self.large = large
        self.reject_ref_updates = 0
        self.requests: list[httpx.Request] = []
        self.files: dict[str, str] = {}
        self.commit: dict = {}

    def _get(self, path: str) -> httpx.Response:
        blob = base64.b64encode((self.readme or "").encode()).decode()
        if "/contents/" in path:
            if self.readme is None:
                return httpx.Response(404, json={})
            if self.large:
                return httpx.Response(200, json={"encoding": "none", "content": "", "sha": "b1"})
            return httpx.Response(200, json={"encoding": "base64", "content": blob, "sha": "b1"})
        if path.endswith("/git/blobs/b1"):
            return httpx.Response(200, json={"encoding": "base64", "content": blob})
        if "/git/ref/heads/" in path:
            return httpx.Response(200, json={"object": {"sha": "head"}})
        return httpx.Response(200, json={"tree": {"sha": "basetree"}})

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.method == "GET":
            return self._get(request.url.path)
        body = json.loads(request.content)
        if request.url.path.endswith("/git/trees"):
            self.files = {entry["path"]: entry["content"] for entry in body["tree"]}
            return httpx.Response(201, json={"sha": "tree"})
        if request.url.path.endswith("/git/commits"):
            self.commit = body
            return httpx.Response(201, json={"sha": "commit"})
        assert body == {"sha": "commit", "force": False}
        if self.reject_ref_updates:
            self.reject_ref_updates -= 1
            return httpx.Response(422, json={"message": "not a fast forward"})
        return httpx.Response(200, json={})

    @property
    def methods(self) -> list[str]:
        return [request.method for request in self.requests]


async def _publish(handler, listing: Listing, **kwargs) -> bool:
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        publisher = GitHubReadmePublisher(client, token="secret-token", repo="o/n", **kwargs)
        return await publisher.publish(listing)


async def test_readme_and_json_go_into_one_commit():
    github = FakeGitHub(_doc())
    assert await _publish(github, _listing(ROW, CANADA_ROW)) is True
    assert set(github.files) == {"README.md", "jobs.json"}
    assert "## Architecture" in github.files["README.md"], "must not destroy the README"
    assert json.loads(github.files["jobs.json"])["count"] == 2
    assert github.commit["message"] == "chore: update internship listings (2 roles)"
    assert github.commit["parents"] == ["head"]


async def test_creates_files_when_absent_next_to_the_configured_path():
    github = FakeGitHub(None)
    assert await _publish(github, _listing(ROW), path="docs/LISTINGS.md") is True
    assert set(github.files) == {"docs/LISTINGS.md", "docs/jobs.json"}


async def test_readme_over_one_megabyte_is_not_mistaken_for_empty():
    github = FakeGitHub(_doc(), large=True)
    assert await _publish(github, _listing(ROW)) is True
    assert "## Architecture" in github.files["README.md"]


async def test_skips_commit_when_nothing_changed():
    listing = _listing(ROW)
    github = FakeGitHub(merge_section(_doc(), render_section(listing)))
    assert await _publish(github, listing) is False
    assert set(github.methods) == {"GET"}


async def test_damaged_markers_make_no_commit():
    github = FakeGitHub(f"top\n{SECTION_BEGIN}\nbottom")
    assert await _publish(github, _listing(ROW)) is False
    assert set(github.methods) == {"GET"}


async def test_a_push_in_between_is_retried_once():
    github = FakeGitHub(_doc())
    github.reject_ref_updates = 1
    assert await _publish(github, _listing(ROW)) is True
    github.reject_ref_updates = 2
    assert await _publish(github, _listing(ROW)) is False


@pytest.mark.parametrize("status", [401, 403, 404, 500])
async def test_api_errors_are_swallowed(status):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"message": "no"})

    assert await _publish(handler, _listing(ROW)) is False


async def test_network_error_is_swallowed():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route")

    assert await _publish(handler, _listing(ROW)) is False


async def test_token_is_sent_as_bearer_and_not_in_the_url():
    github = FakeGitHub(_doc())
    await _publish(github, _listing(ROW))
    for request in github.requests:
        assert request.headers["authorization"] == "Bearer secret-token"
        assert "secret-token" not in str(request.url)
