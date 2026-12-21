"""Employer-side identity of a posting, read from its URL.

The aggregator feed gives every record its own UUID, which says nothing about
the employer's requisition. Dedup and ATS verification both need the id the
employer uses, so it is parsed from the application URL here, once.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import parse_qs, unquote, urlsplit

from jobbot.parsing.url import canonicalize_url

_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_UUID_RE = re.compile(_UUID, re.I)
_LOCALE_RE = re.compile(r"^[a-z]{2}-[A-Z]{2}$")
# ".../Software-Engineer_JR-165052-1": the requisition is the last underscore
# segment, and a one or two digit suffix is only a copy of the same requisition.
_WORKDAY_COPY_RE = re.compile(r"-\d{1,2}$")


@dataclass(frozen=True)
class EmployerIdentity:
    ats: str
    org: str | None  # board token, account or tenant; None when the URL hides it
    job_id: str

    @property
    def key(self) -> str:
        # Workday, Oracle and similar number requisitions per tenant, so two
        # employers can share an id. The others issue globally unique ids.
        if self.ats in ("greenhouse", "ashby", "lever"):
            return f"{self.ats}:{self.job_id.lower()}"
        return f"{self.ats}:{(self.org or '').lower()}:{self.job_id.lower()}"


def _last(parts: list[str], marker: str) -> str | None:
    if marker in parts:
        index = parts.index(marker)
        if index + 1 < len(parts):
            return parts[index + 1]
    return None


def employer_identity(url: str | None) -> EmployerIdentity | None:
    """Return the employer's (ats, org, job id), or None when it is not in the URL."""
    if not url:
        return None
    try:
        split = urlsplit(url)
        host = (split.hostname or "").lower()
    except ValueError:
        return None
    parts = [unquote(p) for p in split.path.split("/") if p]
    query = {k.lower(): v[0] for k, v in parse_qs(split.query).items() if v}

    if host.endswith("greenhouse.io"):
        if "embed" in parts and query.get("token", "").isdigit():
            return EmployerIdentity("greenhouse", query.get("for"), query["token"])
        job_id = _last(parts, "jobs") or query.get("gh_jid") or ""
        match = re.match(r"\d+", job_id)
        if match and parts:
            return EmployerIdentity("greenhouse", parts[0], match.group())
        return None
    if host == "jobs.ashbyhq.com" and len(parts) >= 2:
        match = _UUID_RE.match(parts[1])
        return EmployerIdentity("ashby", parts[0], match.group().lower()) if match else None
    if host in ("jobs.lever.co", "jobs.eu.lever.co") and len(parts) >= 2:
        match = _UUID_RE.match(parts[1])
        return EmployerIdentity("lever", parts[0], match.group().lower()) if match else None
    if host == "apply.workable.com":
        code = _last(parts, "j")
        org = parts[0] if parts and parts[0] != "j" else None
        return EmployerIdentity("workable", org, code.upper()) if code else None
    if host.endswith(("myworkdayjobs.com", "myworkdaysite.com", "workdayjobs.com")):
        tail = next((p for p in reversed(parts) if "_" in p and p != "apply"), None)
        if tail is None:
            return None
        job_id = _WORKDAY_COPY_RE.sub("", tail.rsplit("_", 1)[1])
        org = host.split(".")[0]
        if host.endswith("myworkdaysite.com"):
            org = _last(parts, "recruiting") or org
        return EmployerIdentity("workday", org, job_id.upper()) if job_id else None
    if host.endswith("smartrecruiters.com") and len(parts) >= 2:
        match = re.match(r"\d{6,}", parts[1])
        return EmployerIdentity("smartrecruiters", parts[0], match.group()) if match else None
    if host.endswith("oraclecloud.com"):
        job_id = _last(parts, "job")
        return EmployerIdentity("oracle", host.split(".")[0], job_id) if job_id else None

    # Boards embedded in the employer's own careers site. The id is real, but
    # the board token is not in the URL.
    if query.get("gh_jid", "").isdigit():
        return EmployerIdentity("greenhouse", None, query["gh_jid"])
    if _UUID_RE.fullmatch(query.get("ashby_jid", "")):
        return EmployerIdentity("ashby", None, query["ashby_jid"].lower())
    return None


def normalized_link(url: str | None) -> str | None:
    """URL reduced to what identifies the posting, for equality checks only."""
    if not url:
        return None
    split = urlsplit(canonicalize_url(url))
    host = (split.hostname or "").removeprefix("www.")
    parts = [p for p in split.path.split("/") if p and not _LOCALE_RE.match(p)]
    while parts and parts[-1].lower() in ("apply", "application"):
        parts.pop()
    query = "&".join(
        pair for pair in split.query.split("&") if pair and not pair.lower().startswith("embed=")
    )
    return f"{host}/{'/'.join(parts)}" + (f"?{query}" if query else "")


def identity_key(url: str | None) -> str | None:
    """Employer job id when the URL has one, otherwise the normalized link."""
    identity = employer_identity(url)
    if identity is not None:
        return identity.key
    link = normalized_link(url)
    return f"link:{link}" if link else None


_NUMERIC_ID_RE = re.compile(r"/(\d{5,})(?=[/?#-]|$)")


def job_id_from_url(url: str | None) -> str | None:
    """Employer job id for display: the ATS id, else a long number in the path."""
    identity = employer_identity(url)
    if identity is not None:
        return identity.job_id
    match = _NUMERIC_ID_RE.search(url or "")
    return match.group(1) if match else None
