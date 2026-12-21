"""Publish the listing to a GitHub repository as a README section and jobs.json.

Uses the Git Data API rather than cloning, so no git binary, no working copy,
and no credentials on disk. Both files go into one commit, so a reader can never
see a README and a jobs.json from different runs.

Safety notes:
  * Writing to a repository is an outward-facing, public action, so this is
    OFF unless ENABLE_GITHUB_PUBLISH is set and a repo + token are configured.
  * The repo slug is validated against owner/name before being interpolated
    into the API path.
  * The branch is only ever fast-forwarded, never forced.
  * A commit is made only when something other than an age changed, compared
    via a content-hash marker embedded in the file.
  * Failures are logged and swallowed: publishing must never abort a scan.
"""

from __future__ import annotations

import base64
import re
from typing import Any

import httpx

from jobbot.listing.build import Listing
from jobbot.logging import get_logger
from jobbot.publishers.markdown import (
    SECTION_BEGIN,
    SECTION_END,
    content_hash,
    extract_content_hash,
    merge_section,
    render_json,
    render_readme,
    render_section,
)

log = get_logger(__name__)

_API = "https://api.github.com"
# Each segment must contain an alphanumeric, so "." and ".." cannot slip
# through and walk up the API path.
_REPO_SEGMENT = r"[A-Za-z0-9_.-]*[A-Za-z0-9][A-Za-z0-9_.-]*"
_REPO_RE = re.compile(rf"^{_REPO_SEGMENT}/{_REPO_SEGMENT}$")
# Repo-relative only: no leading slash, no traversal, no spaces.
_PATH_RE = re.compile(rf"^{_REPO_SEGMENT}(?:/{_REPO_SEGMENT})*$")
_JSON_NAME = "jobs.json"


class _Rejected(Exception):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(f"HTTP {status}: {detail}")
        self.status = status


class GitHubReadmePublisher:
    name = "github_readme"

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        token: str,
        repo: str,
        path: str = "README.md",
        branch: str = "main",
        title: str = "Software Engineering Internships",
        commit_message: str = "chore: update internship listings",
    ) -> None:
        if not _REPO_RE.match(repo or ""):
            raise ValueError("github publish repo must look like 'owner/name'")
        if not _PATH_RE.match(path or "") or ".." in path:
            raise ValueError("github publish path must be a simple repo-relative path")
        if not token:
            raise ValueError("github publish token is required")
        self._client = client
        self._token = token
        self._repo = repo
        self._path = path
        self._json_path = "/".join([*path.split("/")[:-1], _JSON_NAME])
        self._branch = branch
        self._title = title
        self._commit_message = commit_message

    async def _call(
        self, method: str, path: str, *, body: dict | None = None, **params: str
    ) -> Any:
        """One API call. Returns None for 404, raises _Rejected for other errors."""
        resp = await self._client.request(
            method,
            f"{_API}/repos/{self._repo}/{path}",
            headers={
                "Authorization": f"Bearer {self._token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            json=body,
            params=params or None,
        )
        if resp.status_code == 404 and method == "GET":
            return None
        if resp.status_code >= 400:
            raise _Rejected(resp.status_code, resp.text[:200])
        return resp.json()

    async def _read_existing(self, commit: str) -> str | None:
        """The published file at `commit`, or None when it does not exist."""
        payload = await self._call("GET", f"contents/{self._path}", ref=commit)
        if payload is None:
            return None
        if payload.get("encoding") != "base64":
            # Above 1 MB the contents API leaves the body out. Treating that as
            # an empty file would wipe the hand-written part of the README.
            payload = await self._call("GET", f"git/blobs/{payload['sha']}")
        return base64.b64decode(payload["content"]).decode("utf-8", errors="replace")

    def _render(self, existing: str | None, listing: Listing) -> str:
        if existing and (SECTION_BEGIN in existing or SECTION_END in existing):
            return merge_section(existing, render_section(listing))
        return render_readme(listing, title=self._title)

    async def _publish_once(self, listing: Listing) -> bool:
        ref = await self._call("GET", f"git/ref/heads/{self._branch}")
        if ref is None:
            raise _Rejected(404, f"branch {self._branch} not found")
        parent = ref["object"]["sha"]
        existing = await self._read_existing(parent)
        if extract_content_hash(existing) == content_hash(listing):
            log.info("publish_unchanged", publisher=self.name, jobs=len(listing.rows))
            return False

        readme = self._render(existing, listing)
        if readme == existing:
            log.error("publish_markers_damaged", publisher=self.name, path=self._path)
            return False
        files = {self._path: readme, self._json_path: render_json(listing)}
        base = await self._call("GET", f"git/commits/{parent}")
        tree = await self._call(
            "POST",
            "git/trees",
            body={
                "base_tree": base["tree"]["sha"],
                "tree": [
                    {"path": path, "mode": "100644", "type": "blob", "content": content}
                    for path, content in files.items()
                ],
            },
        )
        commit = await self._call(
            "POST",
            "git/commits",
            body={
                "message": f"{self._commit_message} ({len(listing.rows)} roles)",
                "tree": tree["sha"],
                "parents": [parent],
            },
        )
        await self._call(
            "PATCH",
            f"git/refs/heads/{self._branch}",
            body={"sha": commit["sha"], "force": False},
        )
        return True

    async def publish(self, listing: Listing) -> bool:
        for attempt in (1, 2):
            try:
                written = await self._publish_once(listing)
            except _Rejected as exc:
                # 422 on the last step means someone pushed in between. Start
                # over from the new head once.
                if exc.status in (409, 422) and attempt == 1:
                    log.info("publish_retry", publisher=self.name, status=exc.status)
                    continue
                log.error("publish_rejected", publisher=self.name, error=str(exc))
                return False
            except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
                log.error("publish_failed", publisher=self.name, error=type(exc).__name__)
                return False
            if written:
                log.info("published", publisher=self.name, repo=self._repo, jobs=len(listing.rows))
            return written
        return False
