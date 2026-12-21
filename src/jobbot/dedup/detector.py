"""Duplicate detection.

A posting is identified by the employer, never by how it is worded:
  1. employer job id              (same requisition across URLs)
  2. normalized link              (same link, tracking and /apply stripped)
  3. company + title similarity   (only when a posting has no usable link)

Company and title used to be enough on their own. Titles are cut at the first
" - " before comparing, so "Software Engineer Intern - Vehicle UI" and
"Software Engineer Intern - Linux Update Systems" counted as one job, and every
team after the first was thrown away.

All functions here are pure; the DB lookup of candidates lives in the service.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

from jobbot.parsing.identity import identity_key, normalized_link
from jobbot.parsing.models import ExtractedJob
from jobbot.parsing.url import canonicalize_url_dropping_embed_ids, registrable_host

# These issue ids that are unique across all employers. Every other ATS numbers
# requisitions per tenant, so there an id only means something on the same host.
_GLOBAL_ID_PLATFORMS = frozenset({"greenhouse", "ashby", "lever"})

_COMPANY_SUFFIXES = re.compile(
    r"\b(inc|inc\.|llc|ltd|ltd\.|corp|corporation|co|gmbh|technologies|technology|labs|"
    r"software|systems|solutions|group|holdings)\b",
    re.IGNORECASE,
)
_NON_ALNUM = re.compile(r"[^a-z0-9 ]+")
_WS = re.compile(r"\s+")
# Noise tokens stripped from titles before comparison.
_TITLE_NOISE = re.compile(
    r"\b(intern|internship|co-?op|20\d\d|summer|winter|fall|spring|"
    r"remote|hybrid|onsite|full[- ]?time|part[- ]?time)\b",
    re.IGNORECASE,
)


def normalize_company(name: str | None) -> str:
    if not name:
        return ""
    text = name.lower()
    text = _COMPANY_SUFFIXES.sub(" ", text)
    text = _NON_ALNUM.sub(" ", text)
    return _WS.sub(" ", text).strip()


def normalize_title(title: str | None) -> str:
    if not title:
        return ""
    text = title.lower()
    # Drop trailing "at Company" / "- Company" segments.
    text = re.split(r"\s+(?:-|–|\u2014|\||at)\s+", text)[0]
    text = _NON_ALNUM.sub(" ", text)
    return _WS.sub(" ", text).strip()


def title_key(title: str | None) -> str:
    """Aggressively normalized title for equality-style matching."""
    text = _TITLE_NOISE.sub(" ", normalize_title(title))
    return _WS.sub(" ", text).strip()


def content_hash(job: ExtractedJob) -> str:
    basis = "|".join(
        [
            normalize_company(job.company),
            title_key(job.title),
            (job.location or "").lower().strip(),
            (job.description or "").lower().strip()[:2000],
        ]
    )
    return hashlib.sha256(basis.encode()).hexdigest()[:32]


def dedup_key(job: ExtractedJob) -> str:
    """Stable identity key for a job."""
    basis = identity_key(job.canonical_url)
    if basis is None and job.platform_slug and job.external_job_id:
        basis = f"{job.platform_slug}:{job.external_job_id}"
    if basis is None:
        basis = f"{normalize_company(job.company)}|{title_key(job.title)}"
    return hashlib.sha256(basis.encode()).hexdigest()[:32]


def _tokens(text: str) -> set[str]:
    return set(t for t in text.split() if t)


def token_set_ratio(a: str, b: str) -> float:
    """Jaccard similarity over token sets (0..1)."""
    ta, tb = _tokens(a), _tokens(b)
    if not ta or not tb:
        return 0.0
    inter = ta & tb
    union = ta | tb
    return len(inter) / len(union)


@dataclass
class DuplicateMatch:
    is_duplicate: bool
    reason: str | None = None
    existing_key: str | None = None


@dataclass
class ExistingJobLike:
    """Minimal view of a stored job used for comparison."""

    dedup_key: str
    canonical_url: str | None
    platform_slug: str | None
    external_job_id: str | None
    content_hash: str | None
    normalized_company: str | None
    title: str | None
    description: str | None


def _same_requisition(job: ExtractedJob, other: ExistingJobLike) -> bool:
    if not job.external_job_id or not job.platform_slug:
        return False
    if (other.platform_slug, other.external_job_id) != (job.platform_slug, job.external_job_id):
        return False
    return job.platform_slug in _GLOBAL_ID_PLATFORMS or registrable_host(
        job.canonical_url or ""
    ) == registrable_host(other.canonical_url or "")


def find_duplicate(
    job: ExtractedJob,
    candidates: list[ExistingJobLike],
    *,
    title_threshold: float = 0.85,
) -> DuplicateMatch:
    new_key = dedup_key(job)
    new_identity = identity_key(job.canonical_url)
    old_style_url = (
        canonicalize_url_dropping_embed_ids(job.canonical_url) if job.canonical_url else None
    )

    for c in candidates:
        if c.dedup_key == new_key:
            return DuplicateMatch(True, "dedup_key", c.dedup_key)
        if _same_requisition(job, c):
            return DuplicateMatch(True, "platform_job_id", c.dedup_key)
        if new_identity and new_identity == identity_key(c.canonical_url):
            return DuplicateMatch(True, "canonical_url", c.dedup_key)
        # Rows stored before gh_jid was kept. The caller repairs the row's URL,
        # so it can only absorb one of the jobs that used to share it.
        if old_style_url != job.canonical_url and old_style_url == c.canonical_url:
            return DuplicateMatch(True, "url_without_job_id", c.dedup_key)

    if normalized_link(job.canonical_url):
        return DuplicateMatch(False)

    # No link and no id: wording is all there is to go on.
    new_company = normalize_company(job.company)
    new_title = title_key(job.title)
    for c in candidates:
        if new_company and new_title and c.normalized_company == new_company:
            other_title = title_key(c.title)
            if other_title == new_title:
                return DuplicateMatch(True, "company_title", c.dedup_key)
            if token_set_ratio(new_title, other_title) >= title_threshold:
                return DuplicateMatch(True, "fuzzy_title", c.dedup_key)
    return DuplicateMatch(False)
