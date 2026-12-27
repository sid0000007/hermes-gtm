"""Search-URL builders and job-link patterns per platform.

Scraping is a fixed Browser Harness script (no LLM). The page text and the job links are
then handed to the cheap model once per page to pull out structured postings.

The URL formats below are best guesses at each site's public search pages: check them once
in the logged-in Chrome on the hosting Mac and adjust if a site changed its URLs.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable
from urllib.parse import quote, quote_plus, urlsplit, urlunsplit


@dataclass(frozen=True)
class Platform:
    name: str
    build_url: Callable[[dict], str]
    job_link: re.Pattern
    scrolls: int = 3


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


PLATFORMS: dict[str, Platform] = {
    "linkedin": Platform(
        "linkedin",
        # f_TPR=r86400 = posted in the last 24 hours
        lambda s: "https://www.linkedin.com/jobs/search/?keywords="
        + quote_plus(s["query"])
        + (f"&location={quote_plus(s['location'])}" if s.get("location") else "")
        + "&f_TPR=r86400",
        re.compile(r"linkedin\.com/jobs/(?:view/(?:[^/?#]*-)?\d+|search/?\?.*currentJobId=\d+)"),
        scrolls=4,
    ),
    "wellfound": Platform(
        "wellfound",
        lambda s: f"https://wellfound.com/role/{quote(_slug(s['query']))}"
        + (f"/l/{quote(_slug(s['location']))}" if s.get("location") else ""),
        re.compile(r"wellfound\.com/(?:jobs/\d+|company/[^/]+/jobs/\d+)"),
    ),
    "cutshort": Platform(
        "cutshort",
        lambda s: f"https://cutshort.io/jobs/{quote(_slug(s['query']))}-jobs",
        re.compile(r"cutshort\.io/job/[^/?#]+"),
    ),
    # Any other site: give a full search URL in settings.yaml as `url:` and a regex as `job_link:`.
}


def build(search: dict) -> tuple[str, re.Pattern, int]:
    """Return (url, job_link_pattern, scrolls) for one entry of `searches` in settings.yaml."""
    name = search.get("platform", "").lower()
    if search.get("url"):
        pattern = re.compile(search.get("job_link") or r".")
        base = PLATFORMS.get(name)
        return search["url"], (base.job_link if base and not search.get("job_link") else pattern), 3
    if name not in PLATFORMS:
        raise ValueError(f"unknown platform {name!r}; give a full `url` and `job_link` for it")
    p = PLATFORMS[name]
    return p.build_url(search), p.job_link, p.scrolls


def canonical_url(url: str) -> str:
    """Strip tracking: keep scheme/host/path, drop query and fragment, except LinkedIn job ids."""
    m = re.search(r"linkedin\.com/jobs/view/(?:[^/]*-)?(\d+)", url)
    if m:
        return f"https://www.linkedin.com/jobs/view/{m.group(1)}"
    m = re.search(r"currentJobId=(\d+)", url)
    if m and "linkedin.com" in url:
        return f"https://www.linkedin.com/jobs/view/{m.group(1)}"
    parts = urlsplit(url.strip())
    return urlunsplit((parts.scheme or "https", parts.netloc.lower().removeprefix("www."), parts.path.rstrip("/"), "", ""))
