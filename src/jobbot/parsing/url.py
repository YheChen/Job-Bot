"""URL canonicalization.

Removes tracking parameters and normalizes equivalent URLs so the same job is
never treated as two. Redirect-following is handled by the fetcher; this module
is pure and fully unit-testable.
"""

from __future__ import annotations

from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

TRACKING_PARAMS: frozenset[str] = frozenset(
    {
        "utm_source",
        "utm_medium",
        "utm_campaign",
        "utm_term",
        "utm_content",
        "gh_src",
        "lever-source",
        "lever-origin",
        "source",
        "src",
        "ref",
        "referrer",
        "recruiter",
        "trk",
        "fbclid",
        "gclid",
        "mc_cid",
        "mc_eid",
    }
)

# gh_jid and ashby_jid are NOT tracking. On a careers site that embeds a
# Greenhouse or Ashby board they are the only thing that says which job the URL
# is for. Stripping gh_jid once turned 40 Waymo roles into one dead search page.


def strip_tracking_params(query: str) -> str:
    pairs = parse_qsl(query, keep_blank_values=False)
    kept: list[tuple[str, str]] = []
    for key, value in pairs:
        if key.lower() in TRACKING_PARAMS:
            continue
        kept.append((key, value))
    kept.sort()
    return urlencode(kept)


def canonicalize_url(url: str) -> str:
    """Return a normalized, tracking-free URL.

    - lowercases scheme + host
    - drops default ports and fragments
    - removes a trailing slash on non-root paths
    - strips known tracking params and sorts the remainder
    """
    if not url:
        return url
    split = urlsplit(url.strip())
    scheme = (split.scheme or "https").lower()
    host = split.hostname.lower() if split.hostname else ""

    netloc = host
    if split.port and not (
        (scheme == "http" and split.port == 80) or (scheme == "https" and split.port == 443)
    ):
        netloc = f"{host}:{split.port}"

    path = split.path or "/"
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")

    query = strip_tracking_params(split.query)

    return urlunsplit((scheme, netloc, path, query, ""))


def canonicalize_url_dropping_embed_ids(url: str) -> str:
    """The canonical form used before gh_jid was kept, to find rows stored then."""
    split = urlsplit(canonicalize_url(url))
    if (split.hostname or "").endswith("greenhouse.io"):
        return urlunsplit(split)
    kept = [(k, v) for k, v in parse_qsl(split.query) if k.lower() != "gh_jid"]
    return urlunsplit(split._replace(query=urlencode(kept)))


def registrable_host(url: str) -> str:
    split = urlsplit(url)
    return (split.hostname or "").lower()
