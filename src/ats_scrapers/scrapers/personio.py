"""Personio scraper.

Each Personio tenant is hosted at `{slug}.jobs.personio.com` (or `.com`/`.de`).
Two listing endpoints work in practice:

    GET https://{slug}.jobs.personio.com/search.json
    GET https://{slug}.jobs.personio.com/api/careers/jobs/list/

The listing returns title/department/office/schedule plus an
``employment_type`` label, but no creation date, and the ``description``
field is always empty on the public board. The site's XML feed (``/xml``)
carries every position's creation date and description sections in one
request; a job missing from it falls back to its HTML detail page
(``<div class="page_jobDescription...">``), read with a small concurrent pool.

The `slug` argument can be either the bare slug or the full base URL.
"""

from __future__ import annotations

import asyncio
import html as html_mod
import json
import re
import xml.etree.ElementTree as ElementTree
from datetime import UTC, datetime
from typing import TYPE_CHECKING, NamedTuple
from urllib.parse import urlparse

from ats_scrapers.exceptions import CompanyNotFoundError, ScraperError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers._engagement import engagement_from_label
from ats_scrapers.scrapers._slug import require_host_label, require_http_url
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from typing import Any

    from ats_scrapers.fetch import Fetcher

ENDPOINTS = ("/search.json", "/api/careers/jobs/list/")
FEED_PATH = "/xml"
_LIST_KEYS = ("data", "jobs", "results", "items")
DETAIL_CONCURRENCY = 8

# Endpoint fallback (listing) and per-job detail fetches are both
# scraper-driven: a 404 means "try the next endpoint" / "skip this
# job", never CompanyNotFoundError, so it comes back unmapped for the
# scraper to branch on. Everything else goes through the Fetcher's
# normal mapping — transient 429/5xx get retried before this scraper
# falls back to the next endpoint (or skips the description).
_HANDLED_STATUSES = frozenset({404})

_TAG_RE = re.compile(r"<[^>]+>")
_DESC_CLASS_RE = re.compile(r"page_jobDescription", re.IGNORECASE)

# Personio's ``employment_type`` is freeform — typical values include
# "Permanent employee", "Working student", "Internship", "Trainee",
# "Freelancer", "Fixed term contract".
_EMPLOYMENT_TYPE_PATTERNS = {
    "intern": "INTERN",
    "trainee": "INTERN",
    "working student": "INTERN",
    "apprentice": "INTERN",
    "freelance": "CONTRACT",
    "freelancer": "CONTRACT",
    "contract": "CONTRACT",
    "fixed term": "CONTRACT",
    "fixed-term": "CONTRACT",
    "temp": "TEMPORARY",
    "temporary": "TEMPORARY",
    "seasonal": "TEMPORARY",
    "permanent": "FULL_TIME",
    "regular": "FULL_TIME",
    "full-time": "FULL_TIME",
    "fulltime": "FULL_TIME",
    "part-time": "PART_TIME",
    "parttime": "PART_TIME",
}


@ScraperRegistry.register(ATSType.PERSONIO)
class PersonioScraper(BaseScraper):
    ats = ATSType.PERSONIO

    def __init__(
        self,
        company_slug: str,
        *,
        timeout: float = 30.0,
        include_descriptions: bool = True,
        proxy: str | None = None,
    ) -> None:
        super().__init__(
            company_slug,
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=proxy,
        )
        slug = company_slug.strip()
        if slug.startswith(("http://", "https://")):
            self.company_slug = require_http_url(slug, provider="PersonioScraper")
        else:
            self.company_slug = require_host_label(slug, provider="PersonioScraper")

    async def afetch(self) -> list[Job]:
        base = self._resolve_base_url()
        error: ScraperError | None = None
        answered = False
        jobs: list[Job] = []
        async with self.make_fetcher() as fetch:
            for path in ENDPOINTS:
                try:
                    response = await fetch.request(
                        "GET", f"{base}{path}", handled=_HANDLED_STATUSES,
                    )
                except ScraperError as exc:
                    error = error or exc
                    continue
                if response.status_code == 404:
                    continue
                if response.status_code != 200:
                    error = error or ScraperError(
                        f"Personio tenant {self.company_slug}: {path} returned "
                        f"{response.status_code}"
                    )
                    continue
                try:
                    payload = response.json()
                except ValueError:
                    error = error or ScraperError(
                        f"Personio tenant {self.company_slug}: {path} is not JSON"
                    )
                    continue
                items = _job_items(payload)
                if items is None:
                    error = error or ScraperError(
                        f"Personio tenant {self.company_slug}: {path} returned "
                        f"no job list: {json.dumps(payload)[:200]}"
                    )
                    continue
                answered = True
                if items:
                    jobs = [self._parse_job(item, base) for item in items]
                    break
            if jobs:
                feed = await self._read_feed(fetch, base)
                for job in jobs:
                    entry = feed.get(job.ats_id or "")
                    if entry:
                        job.posted_at = job.posted_at or entry.created
                        job.description = job.description or entry.description
                if self.include_descriptions:
                    sem = asyncio.Semaphore(DETAIL_CONCURRENCY)
                    await asyncio.gather(*(
                        self._enrich_description(fetch, sem, j) for j in jobs
                    ))
                return jobs
        # A path that failed may hold openings the paths that answered do not list.
        if error:
            raise error
        if answered:
            return []
        # Personio answers 404 on every path of a careers site that does not exist.
        raise CompanyNotFoundError(
            f"Personio tenant {self.company_slug} has no careers site (404)"
        )

    def get_description(self, job: Job) -> str | None:
        if job.description:
            return job.description

        async def run() -> str | None:
            async with self.make_fetcher() as fetch:
                return await self._fetch_description(fetch, job)

        return self._run_sync(run())

    async def _read_feed(self, fetch: Fetcher, base: str) -> dict[str, _FeedEntry]:
        """Best-effort: a site without the feed keeps listing rows without a
        date and reads detail pages for descriptions."""
        try:
            response = await fetch.request(
                "GET", f"{base}{FEED_PATH}", handled=_HANDLED_STATUSES,
            )
        except ScraperError:
            return {}
        if response.status_code != 200:
            return {}
        return _parse_feed(response.text, descriptions=self.include_descriptions)

    async def _fetch_description(self, fetch: Fetcher, job: Job) -> str | None:
        """Pull the description body out of the detail page's
        ``page_jobDescription`` block. Best-effort — any error keeps
        the listing-derived row."""
        try:
            response = await fetch.request(
                "GET",
                str(job.url),
                headers={"User-Agent": "Mozilla/5.0"},
                handled=_HANDLED_STATUSES,
            )
        except ScraperError:
            return None
        if response.status_code != 200:
            return None
        description = _extract_description(response.text)
        return description[:25_000] if description else None

    async def _enrich_description(
        self,
        fetch: Fetcher,
        sem: asyncio.Semaphore,
        job: Job,
    ) -> None:
        if job.description:
            return
        async with sem:
            description = await self._fetch_description(fetch, job)
        if description:
            job.description = description

    def _resolve_base_url(self) -> str:
        slug = self.company_slug
        if slug.startswith(("http://", "https://")):
            return slug.rstrip("/")
        return f"https://{slug}.jobs.personio.com"

    def _parse_job(self, item: dict[str, Any], base: str) -> Job:
        ats_id = str(item.get("id") or item.get("jobId") or item.get("uuid") or "")
        commitment = item.get("schedule") or item.get("employmentType")

        # Map Personio's freeform ``employment_type`` (and the
        # ``schedule`` fallback) to the canonical enum.
        employment_type: str | None = None
        for label in (
            item.get("employment_type"),
            item.get("employmentType"),
            item.get("schedule"),
        ):
            if isinstance(label, str) and label.strip():
                norm = label.strip().lower()
                for needle, mapped in _EMPLOYMENT_TYPE_PATTERNS.items():
                    if needle in norm:
                        employment_type = mapped
                        break
                if employment_type:
                    break

        raw: dict[str, Any] = {}
        for k in ("subcompany", "department", "office", "occupation",
                  "occupationCategory", "yearsOfExperience",
                  "employment_type", "employmentType", "schedule", "category"):
            v = item.get(k)
            if v:
                raw[k] = v

        department = item.get("department")
        if isinstance(department, dict):
            department = department.get("name")

        return Job(
            url=item.get("url") or f"{base}/job/{ats_id}",
            title=item.get("name") or item.get("title") or item.get("subcompany"),
            company=urlparse(base).hostname or self.company_slug,
            ats_type=ATSType.PERSONIO,
            ats_id=ats_id,
            location=_extract_location(item),
            department=department if isinstance(department, str) else None,
            employment_type=employment_type,
            engagement_type=engagement_from_label(item.get("employment_type") or item.get("employmentType")),
            commitment=commitment if isinstance(commitment, str) else None,
            posted_at=_parse_iso(item.get("createdAt") or item.get("created_at")),
            fetched_at=datetime.now(UTC),
            raw=raw or None,
        )


def _extract_description(html: str) -> str | None:
    """Pull the description body from a Personio detail page.

    Personio renders the body inside a ``<div class="page_jobDescription...">``
    block (the suffix is a build-hashed CSS-modules class so we match
    on the prefix). Returns plain text with whitespace collapsed.
    """
    try:
        from bs4 import BeautifulSoup
    except ImportError:  # pragma: no cover
        return None
    soup = BeautifulSoup(html, "html.parser")
    block = soup.find(class_=_DESC_CLASS_RE)
    if block is None:
        return None
    text = block.get_text(separator="\n", strip=True)
    text = html_mod.unescape(text)
    return re.sub(r"\n{3,}", "\n\n", text).strip() or None


class _FeedEntry(NamedTuple):
    created: datetime | None
    description: str | None


def _parse_feed(feed: str, *, descriptions: bool = True) -> dict[str, _FeedEntry]:
    """Each position of a Personio XML feed by id. The description is each
    section's name, then its text, as the detail page shows them."""
    try:
        # expat refuses entity expansion attacks since 2.4.1 (Python 3.11+).
        root = ElementTree.fromstring(feed)
    except ElementTree.ParseError:
        return {}
    entries: dict[str, _FeedEntry] = {}
    for position in root.iter("position"):
        position_id = (position.findtext("id") or "").strip()
        if not position_id:
            continue
        parts = []
        for section in position.iter("jobDescription") if descriptions else ():
            name = (section.findtext("name") or "").strip()
            body = _html_text(section.findtext("value") or "")
            if body:
                parts.append(f"{name}\n{body}" if name else body)
        entries[position_id] = _FeedEntry(
            created=_parse_iso((position.findtext("createdAt") or "").strip()),
            description="\n\n".join(parts)[:25_000] if parts else None,
        )
    return entries


def _html_text(fragment: str) -> str:
    try:
        from bs4 import BeautifulSoup
    except ImportError:  # pragma: no cover
        return _TAG_RE.sub(" ", fragment).strip()
    text = BeautifulSoup(fragment, "html.parser").get_text(separator="\n", strip=True)
    return re.sub(r"\n{3,}", "\n\n", html_mod.unescape(text)).strip()


def _job_items(payload: Any) -> list[dict[str, Any]] | None:
    """The job entries of a listing payload, or None when it holds no job list."""
    if isinstance(payload, dict):
        if payload.get("success") is False:
            return None
        payload = next(
            (payload[key] for key in _LIST_KEYS if isinstance(payload.get(key), list)),
            None,
        )
    if not isinstance(payload, list):
        return None
    items = [p for p in payload if isinstance(p, dict)]
    if payload and not items:
        return None
    return items


def _extract_location(item: dict[str, Any]) -> str | None:
    if isinstance(item.get("office"), str):
        return item["office"]
    loc = item.get("location") or item.get("office") or {}
    if isinstance(loc, str):
        return loc
    if isinstance(loc, dict):
        return loc.get("name") or loc.get("city")
    return None


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo else parsed
