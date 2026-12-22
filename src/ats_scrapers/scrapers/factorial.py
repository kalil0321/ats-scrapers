"""Factorial HR career portals (``https://{slug}.factorial.com`` / ``*.factorialhr.com``).

Every Factorial career portal exposes an XML sitemap at ``/sitemap.xml``
listing all live postings under ``/job_posting/{slug}-{id}``. Each posting page
renders the job title in ``<h1>``, structured metadata pills (workplace type,
employment type, location/office) in sidebar ``<li>`` items, and the formatted
body inside ``<div class="styledText">``.
"""

from __future__ import annotations

import asyncio
import re
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, ClassVar
from urllib.parse import urljoin, urlsplit

import httpx
from pydantic import HttpUrl

from ats_scrapers.exceptions import (
    CompanyNotFoundError,
    DetailFetchError,
    PostingClosedError,
    ScraperError,
)
from ats_scrapers.models import ATSType, EmploymentType, Job, WorkplaceType
from ats_scrapers.scrapers._details import (
    detail_request,
    is_challenge,
    response_error,
    transport_error,
    with_known,
)
from ats_scrapers.scrapers._htmltree import collapse, parse_html
from ats_scrapers.scrapers._job_places import label_country
from ats_scrapers.scrapers._slug import require_host_label
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from ats_scrapers.fetch import Fetcher

_FACTORIAL_SUFFIXES = (
    ".factorial.com",
    ".factorial.co",
    ".factorialhr.com",
    ".factorialhr.es",
    ".factorialhr.de",
    ".factorialhr.fr",
    ".factorialhr.it",
    ".factorialhr.pt",
)
_RESERVED = frozenset({
    "www", "api", "app", "assets", "auth", "blog", "cdn", "demo", "dev",
    "docs", "help", "login", "mail", "sandbox", "staging", "status",
    "support", "test", "trust",
})
_POSTING_PATH_RE = re.compile(r"^/job_posting/[^/?#]*?-(\d+)/?$", re.IGNORECASE)
_DETAIL_CONCURRENCY = 2

_WORKPLACE_PATTERNS: list[tuple[re.Pattern[str], WorkplaceType, bool | None]] = [
    (re.compile(r"^(?:remote|remoto|t[eé]l[eé]travail|home[\s-]*office|100%\s*remoto)$", re.I), "remote", True),
    (re.compile(r"^(?:hybrid|h[ií]brido|hybride)$", re.I), "hybrid", None),
    (re.compile(r"^(?:on[\s-]*site|onsite|presencial|vor\s+ort|sur\s+site|in\s+office)$", re.I), "onsite", None),
]

_EMPLOYMENT_PATTERNS: list[tuple[re.Pattern[str], EmploymentType]] = [
    (re.compile(r"\b(?:intern(?:ship)?|pr[aá]cticas|praktikum|est[aá]gio|stage|beca)\b", re.I), "INTERN"),
    (re.compile(r"\b(?:temp(?:orary)?|temporal|befristet|saisonal|cdd)\b", re.I), "TEMPORARY"),
    (re.compile(r"\b(?:contract(?:or)?|freelance|aut[oô]nomo|pj)\b", re.I), "CONTRACT"),
    (re.compile(r"\b(?:part[\s-]*time|media\s+jornada|teilzeit|tempo\s+parcial|temps\s+partiel)\b", re.I), "PART_TIME"),
    (re.compile(r"\b(?:full[\s-]*time|tiempo\s+completo|jornada\s+completa|vollzeit|tempo\s+integral|temps\s+plein|permanent|indefinido|unbefristet|cdi)\b", re.I), "FULL_TIME"),
]

_GENERIC_PILLS = frozenset({
    "permanent", "indefinido", "unbefristet", "cdi", "fixed-term", "fixed term",
    "full-time", "full time", "part-time", "part time", "remote", "remoto",
    "hybrid", "híbrido", "hibrido", "on-site", "onsite", "presencial",
    "temporary", "temporal", "internship", "intern", "contract", "freelance",
})


def parse_factorial_slug(value: str) -> str:
    """Extract and validate a Factorial career-portal slug from a bare slug or URL."""
    raw = value.strip()
    if "://" in raw:
        parsed = urlsplit(raw)
        host = (parsed.hostname or "").lower().rstrip(".")
        if parsed.scheme not in ("http", "https"):
            raise ScraperError(f"Invalid Factorial URL: {value!r}")
        matched = False
        for suffix in _FACTORIAL_SUFFIXES:
            if host.endswith(suffix):
                prefix = host[: -len(suffix)]
                # Regional hosts like ``aebgroup.eu4.factorialhr.com`` carry the slug first.
                raw = prefix.split(".")[0]
                matched = True
                break
        if not matched:
            raise ScraperError(f"Invalid Factorial URL: {value!r}")
    slug = require_host_label(raw, provider="FactorialScraper").lower()
    if slug in _RESERVED:
        raise ScraperError(f"Factorial requires an employer-specific slug: {value!r}")
    return slug


def _is_factorial_host(host: str) -> bool:
    h = host.lower().rstrip(".")
    return any(h.endswith(suffix) for suffix in _FACTORIAL_SUFFIXES)


def _parse_sitemap(xml_text: str) -> list[tuple[str, str, str | None]]:
    text = xml_text.lstrip("\ufeff").strip()
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", text, re.IGNORECASE):
        raise ScraperError("Factorial sitemap contains an unsupported XML declaration")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise ScraperError("Factorial returned malformed sitemap XML") from exc
    if root.tag.split("}", 1)[-1] != "urlset":
        raise ScraperError(f"Factorial returned unexpected sitemap root: {root.tag}")

    entries: list[tuple[str, str, str | None]] = []
    seen: set[str] = set()
    for url_el in root:
        if url_el.tag.split("}", 1)[-1] != "url":
            continue
        loc = ""
        lastmod: str | None = None
        for child in url_el:
            tag = child.tag.split("}", 1)[-1]
            if tag == "loc":
                loc = (child.text or "").strip()
            elif tag == "lastmod":
                lastmod = (child.text or "").strip() or None
        if not loc:
            continue
        parts = urlsplit(loc)
        if parts.scheme not in ("http", "https") or not _is_factorial_host(parts.hostname or ""):
            continue
        match = _POSTING_PATH_RE.match(parts.path)
        if not match:
            continue
        ats_id = match.group(1)
        if ats_id in seen:
            continue
        seen.add(ats_id)
        entries.append((ats_id, f"https://{parts.hostname}{parts.path}", lastmod))
    return entries


def _is_closed_redirect(location: str) -> bool:
    if not location:
        return False
    parts = urlsplit(location.strip())
    path = parts.path.rstrip("/")
    return path == "" or parts.fragment == "jobs"


@ScraperRegistry.register(ATSType.FACTORIAL)
class FactorialScraper(BaseScraper):
    """Fetch open job postings for one Factorial HR employer portal."""

    ats = ATSType.FACTORIAL
    default_headers: ClassVar[dict[str, str]] = {
        "User-Agent": "Mozilla/5.0",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }

    def __init__(
        self,
        company_slug: str,
        *,
        company_name: str | None = None,
        timeout: float = 30.0,
        include_descriptions: bool = True,
        proxy: str | None = None,
    ) -> None:
        slug = parse_factorial_slug(company_slug)
        super().__init__(
            slug,
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=proxy,
        )
        self.slug = slug
        self.company_name = " ".join((company_name or "").split()) or None
        self.sitemap_url = f"https://{slug}.factorial.com/sitemap.xml"

    async def afetch(self) -> list[Job]:
        async with self.make_fetcher(follow_redirects=True, missing_host_not_found=True) as fetch:
            response = await fetch.request("GET", self.sitemap_url, handled=frozenset({404, 410}))
            if response.status_code in (404, 410):
                raise CompanyNotFoundError(f"Factorial portal {self.slug!r} was not found")
            entries = _parse_sitemap(response.text)
            if not entries:
                return []

        results: list[Job | None] = [None] * len(entries)
        pending = iter(enumerate(entries))
        async with self.make_fetcher(follow_redirects=False) as fetch:

            async def _worker() -> None:
                for idx, entry in pending:
                    ats_id, url, lastmod = entry
                    results[idx] = await self._fetch_posting(fetch, ats_id, url, lastmod)

            workers = [
                asyncio.ensure_future(_worker())
                for _ in range(min(_DETAIL_CONCURRENCY, len(entries)))
            ]
            try:
                await asyncio.gather(*workers)
            finally:
                for task in workers:
                    task.cancel()
                await asyncio.gather(*workers, return_exceptions=True)

        return [job for job in results if job is not None]

    async def _fetch_posting(
        self,
        fetch: Fetcher,
        ats_id: str,
        url: str,
        lastmod: str | None,
    ) -> Job | None:
        response = await fetch.request("GET", url, handled=frozenset({301, 302, 303, 307, 308, 404, 410}))
        if response.status_code in (404, 410):
            return None
        if 300 <= response.status_code < 400:
            raw_loc = response.headers.get("location", "").strip()
            if not raw_loc:
                raise ScraperError(f"Factorial ({self.slug}) redirected {url} without a Location header")
            loc = urljoin(url, raw_loc)
            if _is_closed_redirect(loc):
                return None
            # Follow one same-platform canonical redirect (e.g. .factorialhr.com -> .factorial.com).
            target_parts = urlsplit(loc)
            if _is_factorial_host(target_parts.hostname or "") and _POSTING_PATH_RE.match(target_parts.path):
                response = await fetch.request("GET", loc, handled=frozenset({301, 302, 303, 307, 308, 404, 410}))
                if response.status_code in (404, 410):
                    return None
                if 300 <= response.status_code < 400:
                    inner_loc = response.headers.get("location", "").strip()
                    if inner_loc and _is_closed_redirect(urljoin(loc, inner_loc)):
                        return None
                    raise ScraperError(f"Factorial ({self.slug}) redirected {url} unexpectedly")
                url = loc
            else:
                raise ScraperError(f"Factorial ({self.slug}) redirected {url} unexpectedly to {loc!r}")

        return self._parse_posting_html(
            response.text,
            ats_id=ats_id,
            url=url,
            lastmod=lastmod,
            include_description=self.include_descriptions,
        )

    def get_description(self, job: Job) -> str | None:
        if job.description:
            return job.description
        try:
            detail = self.get_details(job)
        except (DetailFetchError, PostingClosedError, ScraperError):
            return None
        self._adopt_detail(job, detail)
        return detail.description

    def get_details(self, job: Job) -> Job:
        """Read one Factorial posting page once and return an enriched copy.

        Raises PostingClosedError on 404/410 or redirect to ``/#jobs``, and
        DetailFetchError on any other failure. One request, no retries.
        """
        url = str(job.url)
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not _is_factorial_host(parts.hostname or ""):
            raise DetailFetchError(
                f"Factorial job URL is not a Factorial host: {url}",
                status_code=None,
                url=url,
            )
        match = _POSTING_PATH_RE.match(parts.path)
        ats_id = job.ats_id or (match.group(1) if match else None)
        if not ats_id:
            raise DetailFetchError(
                f"Factorial job URL carries no posting id: {url}",
                status_code=None,
                url=url,
            )

        response = None
        try:
            response = detail_request(self, url, follow_redirects=False, preserve_status=True)
        except DetailFetchError:
            raise
        except (httpx.HTTPError, OSError) as exc:
            raise transport_error("Factorial", url, exc) from exc

        if response.status_code in (404, 410):
            raise PostingClosedError(f"Factorial posting {url} is closed")
        if 300 <= response.status_code < 400:
            loc = response.headers.get("location", "")
            if _is_closed_redirect(loc):
                raise PostingClosedError(f"Factorial posting {url} is closed")
            raise response_error("Factorial", url, response)
        if response.status_code != 200 or is_challenge(response):
            raise response_error("Factorial", url, response)

        try:
            parsed = self._parse_posting_html(
                response.text,
                ats_id=ats_id,
                url=url,
                lastmod=None,
                include_description=True,
            )
        except (AttributeError, TypeError, ValueError) as exc:
            raise response_error("Factorial", url, response, reason="a malformed posting") from exc
        if parsed is None:
            raise response_error("Factorial", url, response, reason="a page without a posting")
        if job.company:
            parsed.company = job.company
        return with_known(parsed, job)

    def _parse_posting_html(
        self,
        page_html: str,
        *,
        ats_id: str,
        url: str,
        lastmod: str | None,
        include_description: bool,
    ) -> Job | None:
        tree = parse_html(page_html)

        title = ""
        description_text: str | None = None
        has_posting_marker = False
        pills: list[str] = []

        for node in tree.walk():
            if not title and node.tag == "h1":
                cand = collapse(node.text())
                if cand:
                    title = cand
            elif node.tag == "div" and "styledText" in node.classes:
                has_posting_marker = True
                if include_description and description_text is None:
                    description_text = node.lines()[:25_000] or None
            elif node.tag == "li" and "border-b" in node.classes and "py-4" in node.classes:
                has_posting_marker = True
                val = collapse(node.text())
                if val and val not in pills:
                    pills.append(val)

        if not title or not has_posting_marker:
            return None

        workplace_type: WorkplaceType | None = None
        is_remote: bool | None = None
        employment_type: EmploymentType | None = None
        location_candidates: list[str] = []

        for pill in pills:
            matched_special = False
            for pat, wp, rem in _WORKPLACE_PATTERNS:
                if pat.match(pill):
                    workplace_type = workplace_type or wp
                    if rem is True:
                        is_remote = True
                    matched_special = True
                    break
            if matched_special:
                continue
            for pat, emp in _EMPLOYMENT_PATTERNS:
                if pat.search(pill):
                    employment_type = employment_type or emp
                    matched_special = True
                    break
            if matched_special or pill.lower() in _GENERIC_PILLS:
                continue
            location_candidates.append(pill)

        location = location_candidates[0] if location_candidates else None
        country_iso = label_country(location)
        department = location_candidates[1] if len(location_candidates) > 1 else None

        raw: dict[str, Any] = {}
        if pills:
            raw["pills"] = pills
        if lastmod:
            raw["sitemap_lastmod"] = lastmod

        return Job(
            url=HttpUrl(url),
            title=title,
            company=self.company_name or self.slug,
            ats_type=ATSType.FACTORIAL,
            ats_id=ats_id,
            location=location,
            country_iso=country_iso,
            is_remote=is_remote,
            workplace_type=workplace_type,
            employment_type=employment_type,
            department=department,
            description=description_text if include_description else None,
            fetched_at=datetime.now(UTC),
            raw=raw or None,
        )
