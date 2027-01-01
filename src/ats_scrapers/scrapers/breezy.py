"""BreezyHR careers scraper.

BreezyHR exposes a single public JSON endpoint per tenant:

    GET https://{slug}.breezy.hr/json

Returns ``[{"id":..., "name":..., "location":..., ...}]`` — every position
in one response, no pagination. Each position carries title, location
(structured city/state/country with remote flag), department, salary
range, full-time/part-time type, and the canonical job URL.

The list endpoint does NOT include the job description. Each detail
page (``/p/{id}-{slug}``) is server-rendered HTML with the body in a
``<div class="description">`` block — we fetch it concurrently per job.
Its header's website button links the employer's site
(``company_website``).

Tenants without an active Breezy careers site return a 302 redirect to
``https://breezy.hr/`` (the marketing site) — we treat that as
``CompanyNotFoundError``. Tenants with an active site but zero open
positions return a 200 with ``[]`` (handled cleanly).

Note: BreezyHR's older v3 API (``api.breezy.hr/v3/...``) is OAuth-gated.
This scraper uses only the public unauthenticated endpoint.
"""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, ClassVar
from urllib.parse import urlsplit

from ats_scrapers import fetch as fetch_layer
from ats_scrapers.exceptions import (
    CompanyNotFoundError,
    DetailFetchError,
    PostingClosedError,
    ScraperError,
)
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers._company_website import company_website
from ats_scrapers.scrapers._conditional import conditional_get, response_validators
from ats_scrapers.scrapers._details import (
    detail_request,
    response_error,
    stated_pay,
    transport_error,
    with_known,
)
from ats_scrapers.scrapers._htmltree import parse_html, visible_html
from ats_scrapers.scrapers._job_places import (
    distinct_places,
    job_location,
    places_text,
    workplace_type,
)
from ats_scrapers.scrapers._posting_detail import (
    body_text,
    closure_conflict,
    fill_pay_units,
    job_posting,
)
from ats_scrapers.scrapers._sitemap_postings import fill_posting
from ats_scrapers.scrapers._slug import require_host_label
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from typing import Any

    import httpx

    from ats_scrapers.fetch import Fetcher
    from ats_scrapers.models import EmploymentType, JobLocation, WorkplaceType
    from ats_scrapers.scrapers._htmltree import Node

API_TEMPLATE = "https://{slug}.breezy.hr/json"
_POSTING_PATH = re.compile(r"/p/([a-f0-9]{12}(?:[a-f0-9]{2})?)(?:-[^/]+)?/?")
_POSITION_ID = re.compile(r'\bvar positionId\s*=\s*"([^"]*)"')
_CLOSED_NOTICE = "Position Closed Sorry, this position is no longer accepting candidates."
_WEBSITE_LABEL = "%HEADER_COMPANY_WEBSITE%"
# Per-tenant concurrent detail-page fetches. Tenants are usually
# small (<50 jobs). Keep this low — Breezy fronts every tenant on a
# shared CF/Akamai-style edge which 403-blocks bursty traffic. Empirically
# we got blocked at ~14 req/s during a 685-tenant pass with cross-tenant
# concurrency 8 + per-tenant 6; 4 keeps us under the threshold.
DETAIL_CONCURRENCY = 4

# The listing fetcher runs with ``follow_redirects=False`` so the
# 302→marketing-site bounce is visible; redirect statuses come back
# unmapped for the scraper to turn into ``CompanyNotFoundError``.
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
# 403 on the listing is edge-rate-limit (CF/Akamai-style) rather than a
# real auth failure — the Fetcher would treat it as a hard block, so the
# scraper takes it back unmapped and retries it itself: at once through the
# next of ``retry_routes``, else after a backoff.
_LISTING_HANDLED = _REDIRECT_STATUSES | {403}
# Detail-page fetches are best-effort: any error status just keeps the
# listing-derived row.
_DETAIL_HANDLED = frozenset(range(400, 600))

_TYPE_MAP: dict[str, EmploymentType] = {
    "fullTime": "FULL_TIME",
    "partTime": "PART_TIME",
    "contract": "CONTRACT",
    "intern": "INTERN",
    "internship": "INTERN",
    "temporary": "TEMPORARY",
}


@ScraperRegistry.register(ATSType.BREEZY)
class BreezyScraper(BaseScraper):
    """BreezyHR scraper. ``company_slug`` is the tenant subdomain
    (e.g. ``"fathom"`` → ``https://fathom.breezy.hr/json``)."""

    ats = ATSType.BREEZY
    conditional_reads = True

    default_headers: ClassVar[dict[str, str] | None] = {"User-Agent": "Mozilla/5.0"}

    def __init__(
        self,
        company_slug: str,
        *,
        timeout: float = 30.0,
        include_descriptions: bool = True,
        proxy: str | None = None,
        validators: dict[str, str] | None = None,
    ) -> None:
        super().__init__(
            company_slug,
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=proxy,
            validators=validators,
        )
        self.company_slug = require_host_label(company_slug, provider="BreezyScraper")

    def get_details(self, job: Job) -> Job:
        """Read one position page and return a filled copy of ``job``.

        Raise PostingClosedError for a 404 naming this position with Breezy's
        "Position Closed" notice. Other failed reads raise DetailFetchError.
        One request, no retry.
        """
        url = str(job.url)
        response = None
        try:
            parts = urlsplit(url)
            match = _POSTING_PATH.fullmatch(parts.path)
            if (
                parts.scheme != "https"
                or parts.netloc != f"{self.company_slug.lower()}.breezy.hr"
                or not match
                or match[1] != job.ats_id
            ):
                raise DetailFetchError(
                    f"Breezy job URL does not identify this position: {url}", status_code=None, url=url,
                )
            response = detail_request(self, url, follow_redirects=False, preserve_status=True)
            return _read_position(job, url, match.group(1), response)
        except (DetailFetchError, PostingClosedError):
            raise
        except Exception as exc:
            if response is None:
                raise transport_error("Breezy", url, exc) from exc
            raise response_error("Breezy", url, response, reason="a malformed position") from exc

    def get_description(self, job: Job) -> str | None:
        if job.description:
            return job.description
        copy = job.model_copy()

        async def run() -> str | None:
            async with self.make_fetcher() as fetch:
                sem = asyncio.Semaphore(1)
                await self._enrich_description(fetch, sem, copy)
            self._adopt_detail(job, copy)
            return copy.description

        return self._run_sync(run())

    async def afetch(self) -> list[Job]:
        # ``follow_redirects=False`` on the listing fetcher — the JSON
        # listing endpoint must NOT follow redirects so we can detect
        # the 302→marketing-site bounce as ``CompanyNotFoundError``.
        async with self.make_fetcher(follow_redirects=False) as fetch:
            payload, validators = await self._fetch_listing(fetch)
        if not isinstance(payload, list):
            raise ScraperError(
                f"BreezyHR returned non-list JSON for {self.company_slug}"
            )
        seen: set[str] = set()
        jobs: list[Job] = []
        for item in payload:
            if not isinstance(item, dict):
                continue
            job = self._parse_position(item)
            if job is None or not job.ats_id or job.ats_id in seen:
                continue
            seen.add(job.ats_id)
            jobs.append(job)

        # Detail-page enrichment is best-effort. Breezy's edge blocks
        # bursty traffic with 403s, so per-job failures keep the
        # listing-derived row instead of failing the tenant. Detail
        # pages redirect legitimately, so this fetcher follows them.
        if self.include_descriptions and jobs:
            async with self.make_fetcher() as fetch:
                sem = asyncio.Semaphore(DETAIL_CONCURRENCY)
                await asyncio.gather(*(
                    self._enrich_description(fetch, sem, j) for j in jobs
                ))
        self.validators = validators
        return jobs

    async def _enrich_description(
        self,
        fetch: Fetcher,
        sem: asyncio.Semaphore,
        job: Job,
    ) -> None:
        async with sem:
            try:
                response = await fetch.request(
                    "GET", str(job.url), handled=_DETAIL_HANDLED,
                )
            except ScraperError:
                return
        if response.status_code != 200:
            return
        _apply_detail(job, response.text)

    async def _fetch_listing(self, fetch: Fetcher) -> tuple[object, dict[str, str] | None]:
        """The listing and its validators."""
        url = API_TEMPLATE.format(slug=self.company_slug)
        # The Fetcher covers 404/429/5xx and network retries; redirects
        # and the 403-means-rate-limited quirk are handled here. The 403
        # retry loop reads the shared fetch-layer defaults at call time
        # (same knobs the suite-wide conftest fixture zeroes).
        retries = fetch_layer.DEFAULT_RETRIES
        for attempt in range(1, retries + 1):
            response = await conditional_get(
                fetch,
                url,
                self.validators,
                headers={"Accept": "application/json"},
                handled=_LISTING_HANDLED,
            )
            if response.status_code in _REDIRECT_STATUSES:
                # The slug doesn't have an active Breezy careers site —
                # Breezy redirects to its marketing site.
                raise CompanyNotFoundError(
                    f"BreezyHR tenant has no active careers site: {self.company_slug}"
                )
            if response.status_code == 403:
                # Edge-rate-limit (CF/Akamai-style) rather than a real
                # auth failure — Breezy's public JSON endpoint is
                # unauthenticated. Treat it as transient.
                if attempt == retries:
                    raise ScraperError(
                        f"BreezyHR returned 403 for {self.company_slug} "
                        f"after {retries} retries"
                    )
                if fetch.rotate(url, "returned 403", response.route):
                    continue
                await asyncio.sleep(fetch_layer.retry_after_wait(
                    response.headers,
                    min(
                        fetch_layer.DEFAULT_RETRY_BASE_DELAY * 2 ** (attempt - 1),
                        fetch_layer.DEFAULT_MAX_RETRY_DELAY,
                    ),
                    f"BreezyHR returned 403 for {self.company_slug}",
                ))
                continue
            try:
                return response.json(), response_validators(response)
            except ValueError as exc:
                raise ScraperError(
                    f"BreezyHR returned malformed JSON for {self.company_slug}: {exc}"
                ) from exc
        raise ScraperError(f"BreezyHR exhausted retries for {self.company_slug}")

    def _parse_position(self, item: dict[str, Any]) -> Job | None:
        ats_id = str(item.get("id") or "").strip()
        title = (item.get("name") or "").strip()
        url = item.get("url")
        if not ats_id or not title or not url:
            return None

        type_info = item.get("type")
        type_id = type_info.get("id") if isinstance(type_info, dict) else None
        employment_type = _TYPE_MAP.get(str(type_id)) if type_id else None

        company_info = item.get("company") or {}
        company_name = company_info.get("name") if isinstance(company_info, dict) else None

        raw: dict[str, Any] = {}
        for k in ("category", "experience", "education", "tags"):
            v = item.get(k)
            if v:
                raw[k] = v

        places, mode = _breezy_places(item)
        return Job(
            url=url,
            title=title,
            company=company_name or self.company_slug,
            ats_type=ATSType.BREEZY,
            ats_id=ats_id,
            location=places_text(_format_location(item.get("location")), places),
            locations=places,
            workplace_type=mode,
            is_remote=_extract_is_remote(item.get("location")),
            department=item.get("department") or None,
            salary_summary=item.get("salary") or None,
            employment_type=employment_type,
            posted_at=_parse_iso(item.get("published_date")),
            fetched_at=datetime.now(UTC),
            raw=raw or None,
        )


def _breezy_places(item: dict[str, Any]) -> tuple[list[JobLocation] | None, WorkplaceType | None]:
    places = item.get("locations")
    records = [p for p in places if isinstance(p, dict)] if isinstance(places, list) else []
    primary = item.get("location")
    if not records and isinstance(primary, dict):
        records = [primary]
    locations = []
    modes = set()
    for place in records:
        state = place.get("state")
        country = place.get("country")
        locations.append(job_location(
            place.get("name"), city=place.get("city"),
            region=(state.get("name") or state.get("id")) if isinstance(state, dict) else None,
            country=country.get("name") if isinstance(country, dict) else None,
            country_code=country.get("id") if isinstance(country, dict) else None,
            primary=place.get("primary"),
        ))
        details = place.get("remote_details")
        if details is None and place.get("primary") is True and isinstance(primary, dict):
            details = primary.get("remote_details")
        value = details.get("value") if isinstance(details, dict) else None
        modes.add(workplace_type("remote" if value == "remote-location" else value))
    return distinct_places(locations), modes.pop() if len(modes) == 1 else None


def _read_position(job: Job, url: str, reference: str, response: httpx.Response) -> Job:
    if response.status_code not in (200, 404) or "cf-mitigated" in response.headers:
        raise response_error("Breezy", url, response)
    root, scripts = visible_html(response.text)
    posting = job_posting(response.text)
    if not _names_position(root, scripts, reference, url):
        raise response_error("Breezy", url, response, reason="a page without this position")
    if response.status_code == 404:
        if not posting and not closure_conflict(root) and any(
            "application-confirmed" in node.classes and node.text() == _CLOSED_NOTICE
            for node in root.walk()
        ):
            raise PostingClosedError(f"Breezy position {url} is closed")
        raise response_error("Breezy", url, response)
    read = Job(
        url=job.url, ats_id=reference, ats_type=job.ats_type,
        title=job.title, company=job.company, fetched_at=datetime.now(UTC),
    )
    if posting:
        identifier = posting.get("identifier")
        if not isinstance(identifier, dict) or identifier.get("value") != reference:
            raise response_error("Breezy", url, response, reason="a different position")
        fill_posting(read, posting, job.company)
        fill_pay_units(read, posting)
    _apply_detail(read, response.text, root)
    if not read.description:
        raise response_error("Breezy", url, response, reason="a position without a description")
    return with_known(read, job, stated=stated_pay(read))


def _names_position(root: Node, scripts: str, reference: str, url: str) -> bool:
    """The title in a position URL can change. Match the board and id."""
    if _POSITION_ID.findall(scripts) != [reference]:
        return False
    links = [
        node.attrs.get("href") for node in root.walk()
        if node.tag == "link" and node.attrs.get("rel") == "canonical"
    ]
    if len(links) != 1 or not links[0]:
        return False
    parts = urlsplit(links[0])
    match = _POSTING_PATH.fullmatch(parts.path)
    return (
        parts.scheme == "https" and parts.netloc == urlsplit(url).netloc
        and match is not None and match[1] == reference
    )


def _apply_detail(job: Job, page: str, root: Node | None = None) -> None:
    root = root or parse_html(page)
    if description := _extract_description(page, root):
        job.description = description[:25_000]
    if website := company_website(_website_link(root)):
        job.company_website = website


def _extract_description(html: str, root: Node | None = None) -> str | None:
    for node in (root or parse_html(html)).walk():
        if "description" in node.classes and (text := node.lines()):
            return text
    return body_text(job_posting(html).get("description")) or None


def _website_link(root: Node) -> str | None:
    """The header's company website button. Its label is a placeholder the
    page translates in the browser."""
    for node in root.walk():
        if node.tag == "a" and _WEBSITE_LABEL in node.text():
            return node.attrs.get("href")
    return None


def _format_location(value: object) -> str | None:
    """Breezy's location is structured: ``{"city": ..., "state": {"name": ...},
    "country": {"name": ...}}`` plus a pre-built ``name`` field. Prefer the
    pre-built name when present."""
    if not isinstance(value, dict):
        return None
    name = value.get("name")
    if isinstance(name, str) and name.strip():
        return name.strip()
    parts: list[str] = []
    city = value.get("city")
    if isinstance(city, str) and city.strip():
        parts.append(city.strip())
    state = value.get("state")
    if isinstance(state, dict):
        sn = state.get("name") or state.get("id")
        if isinstance(sn, str) and sn.strip():
            parts.append(sn.strip())
    country = value.get("country")
    if isinstance(country, dict):
        cn = country.get("name")
        if isinstance(cn, str) and cn.strip():
            parts.append(cn.strip())
    return ", ".join(parts) or None


def _extract_is_remote(value: object) -> bool | None:
    """``remote_details.value`` ("remote" / "hybrid") outranks the older
    ``is_remote`` flag when set; the two can disagree. Hybrid
    stays None — neither purely remote nor on-site."""
    if not isinstance(value, dict):
        return None
    details = value.get("remote_details")
    label = details.get("value") if isinstance(details, dict) else None
    if isinstance(label, str):
        label = label.strip().lower()
        if label == "hybrid":
            return None
        if label == "remote":
            return True
    flag = value.get("is_remote")
    if isinstance(flag, bool):
        return flag
    return None


def _parse_iso(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
