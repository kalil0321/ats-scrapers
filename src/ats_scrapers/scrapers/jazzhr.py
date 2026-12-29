"""JazzHR scraper.

JazzHR ("applytojob.com") has no public JSON API — every tenant serves a
single HTML listing page at:

    GET https://{slug}.applytojob.com/apply/jobs

All open jobs are rendered in one server-side table, no pagination. Each
row looks like:

    <tr id="row_job_..." class="resumator_even_row">
      <td>
        <a class="job_title_link" href="/apply/jobs/details/{id}?&">{Title}</a>
        <br /><span class="resumator_department">{Department}</span>
      </td>
      <td>{Location}</td>
    </tr>

Detail enrichment: each job's detail page ships a clean schema.org
``JobPosting`` JSON-LD block with ``description``, ``employmentType``,
``datePosted``, structured ``jobLocation``, and ``baseSalary``
(min/max + currency + per-hour|year unit). We pull from JSON-LD to
fill description, salary range, and posted date.

Some JazzHR tenants sit behind Cloudflare and 403 plain httpx. ``client_kind``
follows the same pattern as the Eightfold scraper:

- ``"auto"`` (default): try httpx first, fall back to httpcloak on 403.
- ``"httpx"``: pinned httpx, surface 403 as an error.
- ``"httpcloak"``: skip the probe, go straight to httpcloak.
"""

from __future__ import annotations

import asyncio
import contextlib
import html
import json
import math
import re
import threading
import weakref
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, ClassVar, Literal
from urllib.parse import urlsplit

import httpx
from pydantic import HttpUrl

from ats_scrapers.exceptions import (
    CompanyNotFoundError,
    DetailFetchError,
    PostingClosedError,
    ScraperError,
)
from ats_scrapers.fetch import client_options, cloak_options, cloak_request
from ats_scrapers.models import ATSType, Job, primary_country
from ats_scrapers.scrapers._bs4 import text_lines
from ats_scrapers.scrapers._company_website import (
    jsonld_organization_url,
    with_company_website,
)
from ats_scrapers.scrapers._details import (
    detail_request,
    httpcloak_response,
    response_error,
    stated_pay,
    transport_error,
    with_known,
)
from ats_scrapers.scrapers._htmltree import visible_html
from ats_scrapers.scrapers._job_places import country_from_name, distinct_places, job_location
from ats_scrapers.scrapers._job_text import job_text
from ats_scrapers.scrapers._posting_detail import closure_conflict, fill_pay_units
from ats_scrapers.scrapers._slug import require_host_label
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from collections.abc import Iterator

    from ats_scrapers.models import EmploymentType, JobLocation, SalaryPeriod

LISTING_TEMPLATE = "https://{slug}.applytojob.com/apply/jobs"
JOB_URL_TEMPLATE = "https://{slug}.applytojob.com/apply/jobs/details/{id}"
_POSTING_PATH = re.compile(r"/apply/jobs/details/([A-Za-z0-9]{10})/?")

# The listing link redirects to /apply/jobs for both closed and paused jobs.
# The career page names the job and distinguishes the two.
CAREER_URL_TEMPLATE = "https://{host}/apply/{id}"
_BOARD_CODE = re.compile(r"\bvar DV_JOB_BOARD_CODE\s*=\s*'([^']*)'")
_UNAVAILABLE = "This position is no longer available."

DETAIL_CONCURRENCY = 8

ClientKind = Literal["auto", "httpx", "httpcloak"]

_EMPLOYMENT_TYPE_MAP: dict[str, EmploymentType] = {
    "FULL_TIME": "FULL_TIME",
    "PART_TIME": "PART_TIME",
    "CONTRACT": "CONTRACT",
    "CONTRACTOR": "CONTRACT",
    "TEMPORARY": "TEMPORARY",
    "INTERN": "INTERN",
    "INTERNSHIP": "INTERN",
}

# JSON-LD ``baseSalary.value.unitText`` → our ``salary_period`` enum.
_SALARY_PERIOD_MAP: dict[str, SalaryPeriod] = {
    "HOUR": "HOUR",
    "HOURLY": "HOUR",
    "DAY": "DAY",
    "DAILY": "DAY",
    "WEEK": "WEEK",
    "WEEKLY": "WEEK",
    "MONTH": "MONTH",
    "MONTHLY": "MONTH",
    "YEAR": "YEAR",
    "YEARLY": "YEAR",
    "ANNUAL": "YEAR",
    "ANNUALLY": "YEAR",
}

_JSON_LD_RE = re.compile(
    r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>([\s\S]+?)</script>',
    re.IGNORECASE,
)


# Each table row that wraps a single job. Captures everything between the
# opening <tr> and its closing </tr>.
_ROW_RE = re.compile(
    r'<tr\s+id="row_job_[^"]+"[^>]*>(?P<body>.*?)</tr>',
    re.DOTALL | re.IGNORECASE,
)
_TITLE_RE = re.compile(
    # Keep the whole path segment, including escapes, so a prefix cannot
    # become another posting's id.
    r'<a[^>]+class="[^"]*job_title_link[^"]*"[^>]+'
    r'href="/apply/jobs/details/(?P<id>(?:[A-Za-z0-9_-]|%[a-f0-9]{2})+)/?(?:[?#][^"]*)?"[^>]*>'
    r'(?P<title>.*?)</a>',
    re.DOTALL | re.IGNORECASE,
)
_DEPT_RE = re.compile(
    r'<span[^>]*class="[^"]*resumator_department[^"]*"[^>]*>'
    r'(?P<dept>.*?)</span>',
    re.DOTALL | re.IGNORECASE,
)
# Location lives in the SECOND <td> of the row — naive: take the last <td>.
_LAST_TD_RE = re.compile(r'<td[^>]*>(?P<body>(?:(?!<td).)*?)</td>\s*$', re.DOTALL | re.IGNORECASE)
_TAG_RE = re.compile(r"<[^>]+>")


@ScraperRegistry.register(ATSType.JAZZHR)
class JazzHRScraper(BaseScraper):
    """JazzHR scraper — `company_slug` is the tenant subdomain."""

    ats = ATSType.JAZZHR

    default_headers: ClassVar[dict[str, str] | None] = {"User-Agent": "Mozilla/5.0"}

    def __init__(
        self,
        company_slug: str,
        *,
        timeout: float = 30.0,
        include_descriptions: bool = True,
        proxy: str | None = None,
        client_kind: ClientKind = "auto",
    ) -> None:
        super().__init__(
            company_slug,
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=proxy,
        )
        self.company_slug = require_host_label(company_slug, provider="JazzHRScraper")
        self.client_kind: ClientKind = client_kind
        self._board_host = f"{self.company_slug.lower()}.applytojob.com"
        self._listing_host = self._board_host
        self._client: httpx.Client | None = None
        self._client_finalizer: weakref.finalize[[], JazzHRScraper] | None = None
        self._client_lock = threading.Lock()

    def get_details(self, job: Job) -> Job:
        """Read one career page and return a filled copy of ``job``.

        Raise PostingClosedError for a 410 that names this posting and says
        it is no longer available. A hold or any other failed read raises
        DetailFetchError. One request, no retry.
        """
        url = str(job.url)
        response = None
        try:
            parts = urlsplit(url)
            match = _POSTING_PATH.fullmatch(parts.path)
            if (
                parts.scheme != "https"
                or parts.netloc != self._board_host
                or self._listing_host != self._board_host
                or not match
                or match[1] != job.ats_id
            ):
                raise DetailFetchError(
                    f"JazzHR job URL does not identify this posting: {url}", status_code=None, url=url,
                )
            url = CAREER_URL_TEMPLATE.format(host=parts.netloc, id=match[1])
            response = detail_request(
                self, url, follow_redirects=False, preserve_status=True,
                send=self._cloak_detail if self.client_kind == "httpcloak" else None,
            )
            return _read_posting(job, url, response)
        except (DetailFetchError, PostingClosedError):
            raise
        except Exception as exc:
            if response is None:
                raise transport_error("JazzHR", url, exc) from exc
            raise response_error("JazzHR", url, response, reason="a malformed posting") from exc

    def get_description(self, job: Job) -> str | None:
        if job.description:
            return job.description
        copy = job.model_copy()
        try:
            response = self._detail_client().get(
                str(job.url), headers={"User-Agent": "Mozilla/5.0"},
            )
        except httpx.HTTPError:
            return None
        if response.status_code == 200:
            _apply_jsonld_to_job(copy, response.text)
        self._adopt_detail(job, copy)
        return copy.description

    def close(self) -> None:
        """Release the connections ``get_description`` keeps open."""
        with self._client_lock:
            finalizer, self._client_finalizer, self._client = self._client_finalizer, None, None
        if finalizer is not None:
            finalizer()

    def _detail_client(self) -> httpx.Client:
        """The client of the jobs described on their own, kept open between reads."""
        with self._client_lock:
            if self._client is None:
                self._client = httpx.Client(
                    timeout=self.timeout, follow_redirects=True, **client_options(self.proxy, sync=True),
                )
                self._client_finalizer = weakref.finalize(self, self._client.close)
            return self._client

    async def afetch(self) -> list[Job]:
        if self.client_kind == "httpcloak":
            html_text, listing_url = await asyncio.to_thread(self._fetch_via_httpcloak_sync)
            return self._parse_listing(html_text, listing_url)

        # httpx or auto: try httpx first
        try:
            html_text, listing_url = await self._fetch_via_httpx()
        except _WAFBlocked as exc:
            if self.client_kind == "httpx":
                raise ScraperError(
                    f"JazzHR ({self.company_slug}) blocked by WAF (403); "
                    f"set client_kind='httpcloak' to bypass"
                ) from exc
            # auto: fell back to httpcloak — skip detail enrichment too,
            # since per-job pages on a WAF-blocked tenant would 403 the
            # same way and we don't want a hidden httpx call on the
            # httpcloak path.
            html_text, listing_url = await asyncio.to_thread(self._fetch_via_httpcloak_sync)
            return self._parse_listing(html_text, listing_url)
        jobs = self._parse_listing(html_text, listing_url)

        # Detail enrichment via JSON-LD on each job's detail page.
        # Best-effort: errors fall through silently.
        if self.include_descriptions and jobs:
            async with httpx.AsyncClient(
                timeout=self.timeout, follow_redirects=True, **client_options(self.proxy),
            ) as client:
                sem = asyncio.Semaphore(DETAIL_CONCURRENCY)
                await asyncio.gather(*(
                    self._enrich_detail(client, sem, j) for j in jobs
                ))
        return jobs

    async def _enrich_detail(
        self,
        client: httpx.AsyncClient,
        sem: asyncio.Semaphore,
        job: Job,
    ) -> None:
        async with sem:
            try:
                response = await client.get(
                    str(job.url),
                    headers={"User-Agent": "Mozilla/5.0"},
                )
            except httpx.HTTPError:
                return
        if response.status_code != 200:
            return
        _apply_jsonld_to_job(job, response.text)

    # --- httpx path -----------------------------------------------------

    async def _fetch_via_httpx(self) -> tuple[str, str | None]:
        url = LISTING_TEMPLATE.format(slug=self.company_slug)
        async with self.make_fetcher() as fetch:
            # 403 is a WAF signal, not an error — the caller decides
            # whether to fall back to httpcloak (auto) or surface it.
            response = await fetch.request("GET", url, handled={403})
        if response.status_code == 403:
            raise _WAFBlocked()
        return response.text, response.url

    # --- httpcloak path -------------------------------------------------

    def _fetch_via_httpcloak_sync(self) -> tuple[str, str | None]:
        try:
            import httpcloak  # type: ignore[import-untyped]  # noqa: F401
        except ImportError as exc:
            raise ScraperError(
                "httpcloak required for this tenant; install with "
                "`pip install httpcloak`"
            ) from exc
        return self._fetch_page_httpcloak()

    def _fetch_page_httpcloak(self) -> tuple[str, str | None]:
        url = LISTING_TEMPLATE.format(slug=self.company_slug)
        try:
            response = cloak_request(
                "GET", url, self.proxy,
                headers={"User-Agent": "Mozilla/5.0"},
                timeout=self.timeout,
            )
        except Exception as exc:
            raise ScraperError(
                f"JazzHR ({self.company_slug}) httpcloak failed: {exc}"
            ) from exc
        if response.status_code == 404:
            raise CompanyNotFoundError(
                f"JazzHR tenant not found: {self.company_slug}"
            )
        if response.status_code != 200:
            raise ScraperError(
                f"JazzHR ({self.company_slug}) httpcloak returned "
                f"{response.status_code}"
            )
        return str(response.text), getattr(response, "url", None)

    def _cloak_detail(
        self, request: httpx.Request, proxy: str | None, follow_redirects: bool,
    ) -> httpx.Response:
        import httpcloak

        route = cloak_options(proxy)
        route.update(allow_redirects=follow_redirects, retry=0)
        url, headers = str(request.url), dict(request.headers)
        if "local_address" in route:
            with contextlib.closing(httpcloak.Session(**route)) as session:
                response = session.request(request.method, url, headers=headers, timeout=self.timeout)
        else:
            response = httpcloak.request(request.method, url, headers=headers, timeout=self.timeout, **route)
        return httpcloak_response("JazzHR", request, response)

    # --- parsing --------------------------------------------------------

    def _parse_listing(self, html_text: str, listing_url: str | None = None) -> list[Job]:
        # A different board makes closure ambiguous for get_details. The
        # listing and description reads always use the configured board.
        self._listing_host = urlsplit(listing_url).netloc.lower() if listing_url else self._board_host
        jobs: list[Job] = []
        seen: set[str] = set()
        for row_match in _ROW_RE.finditer(html_text):
            body = row_match.group("body")
            title_match = _TITLE_RE.search(body)
            if not title_match:
                continue
            ats_id = title_match.group("id")
            if ats_id in seen:
                continue
            seen.add(ats_id)
            title = _strip_tags(title_match.group("title"))
            if not title:
                continue
            dept_match = _DEPT_RE.search(body)
            department = (
                _strip_tags(dept_match.group("dept")) if dept_match else None
            ) or None
            location = self._extract_location(body)
            jobs.append(
                Job(
                    url=HttpUrl(JOB_URL_TEMPLATE.format(slug=self.company_slug, id=ats_id)),
                    title=title,
                    company=self.company_slug,
                    ats_type=ATSType.JAZZHR,
                    ats_id=ats_id,
                    location=location,
                    department=department,
                    posted_at=None,
                    fetched_at=datetime.now(UTC),
                )
            )
        # The listing page's JSON-LD names the employer with its website.
        with_company_website(jobs, jsonld_organization_url(html_text))
        return jobs

    def _extract_location(self, row_body: str) -> str | None:
        """The location is the text content of the row's last `<td>`. We
        skip the first <td> (which contains the title link) by stripping
        anchors and department spans, then take the trailing whitespace-
        normalized text."""
        # Drop the title <td> by removing everything up through the first <br>
        # OR <span class="resumator_department">. Whichever last marker we find,
        # the remaining tail is the location <td> body.
        # Simpler: stripped text from each <td> in order; last is location.
        tds = re.findall(r"<td[^>]*>(.*?)</td>", row_body, re.DOTALL | re.IGNORECASE)
        if len(tds) < 2:
            return None
        location = _strip_tags(tds[-1])
        return location or None


def _read_posting(job: Job, url: str, response: httpx.Response) -> Job:
    if response.status_code not in (200, 410) or "cf-mitigated" in response.headers:
        raise response_error("JazzHR", url, response)
    page = response.text
    root, scripts = visible_html(page)
    # DV_ID echoes even a different tenant's id. Only a known job has a board code.
    if _BOARD_CODE.findall(scripts) != [job.ats_id]:
        raise response_error("JazzHR", url, response, reason="a page without this posting")
    headers = [node for node in root.walk() if "job-header" in node.classes]
    if len(headers) != 1:
        raise response_error("JazzHR", url, response, reason="a page without one job header")
    header = headers[0]
    posting = _find_job_posting(page)
    heading = header.find("h2")
    if response.status_code == 410:
        notice = header.find("p")
        if (
            notice and notice.text() == _UNAVAILABLE
            and not heading and not posting and not closure_conflict(root)
        ):
            raise PostingClosedError(f"JazzHR posting {url} is no longer available")
        raise response_error("JazzHR", url, response)
    body = next((node for node in root.walk() if node.attrs.get("id") == "job-description"), None)
    if not heading or not heading.text() or not body:
        raise response_error("JazzHR", url, response, reason="a page without the posting")
    read = Job(
        url=job.url, ats_id=job.ats_id, ats_type=job.ats_type,
        title=heading.text(), company=job.company, fetched_at=datetime.now(UTC),
    )
    if posting:
        link = posting.get("url")
        if not isinstance(link, str) or not link.startswith(f"{url}/"):
            raise response_error("JazzHR", url, response, reason="a different JobPosting")
        _apply_posting(read, posting, listing=job)
        fill_pay_units(read, posting)
        if any(n is not None and not math.isfinite(n) for n in (read.salary_min, read.salary_max)):
            raise response_error("JazzHR", url, response, reason="an invalid salary")
    if not read.description:
        read.description = body.lines()[:25_000]
    if not read.description:
        raise response_error("JazzHR", url, response, reason="an empty posting")
    return with_known(read, job, stated=stated_pay(read))


class _WAFBlocked(Exception):  # noqa: N818
    """Internal signal: httpx hit a 403; caller decides whether to fall
    back to httpcloak or surface the error."""


def _apply_jsonld_to_job(job: Job, html_text: str) -> None:
    """Hydrate ``job`` from the schema.org JobPosting JSON-LD block on
    a JazzHR detail page.

    JazzHR ships a clean, standards-compliant JobPosting LD block with:
    ``description`` (HTML), ``employmentType``, ``datePosted``,
    ``jobLocation`` (Place + PostalAddress), ``baseSalary``
    (MonetaryAmount with min/max + ``unitText`` of HOUR/YEAR/etc),
    and ``uniqueJobCode`` for the canonical requisition id.

    For the ~27% of tenants on older themes that don't ship the LD
    block, we fall back to the always-present
    ``<div class="job_description">`` body for the description.
    """
    posting = _find_job_posting(html_text)
    if posting:
        _apply_posting(job, posting)
    elif not job.description and (fallback := _description_from_html(html_text)):
        job.description = fallback[:25_000]


def _apply_posting(job: Job, posting: dict[str, Any], *, listing: Job | None = None) -> None:
    if not job.description:
        desc_html = posting.get("description")
        if isinstance(desc_html, str) and desc_html.strip():
            job.description = job_text(desc_html)[:25_000] or None

    emp_raw = posting.get("employmentType")
    if isinstance(emp_raw, str):
        norm = emp_raw.strip().upper().replace("-", "_").replace(" ", "_")
        mapped = _EMPLOYMENT_TYPE_MAP.get(norm)
        if mapped and not job.employment_type:
            job.employment_type = mapped

    if not job.posted_at:
        date_raw = posting.get("datePosted")
        if isinstance(date_raw, str) and date_raw:
            # JazzHR uses bare dates (``2026-04-18``); fromisoformat
            # accepts both bare and full timestamps.
            with contextlib.suppress(ValueError):
                job.posted_at = datetime.fromisoformat(
                    date_raw.replace("Z", "+00:00")
                )

    if not job.requisition_id:
        code = posting.get("uniqueJobCode")
        if isinstance(code, str) and code.strip():
            job.requisition_id = code.strip()

    if _is_telecommute(posting.get("jobLocationType")):
        # The address on a remote posting belongs to the employer's office.
        known = listing or job
        job.location = known.location or "Remote"
        job.is_remote = True if known.is_remote is None else known.is_remote
        job.workplace_type = known.workplace_type or "remote"
        job.country_iso = known.country_iso
        if job.locations is None and known.locations is not None:
            job.locations = known.locations.copy()
        if job.country_iso is None:
            places = _applicant_places(posting.get("applicantLocationRequirements"))
            job.country_iso = primary_country(places)
            if job.locations is None:
                job.locations = places
    elif not job.location:
        loc = _location_from_jsonld(posting.get("jobLocation"))
        if loc:
            job.location = loc

    salary = _salary_from_jsonld(posting.get("baseSalary"))
    if salary:
        sal_min, sal_max, currency, period, summary = salary
        if sal_min is not None and job.salary_min is None:
            job.salary_min = sal_min
        if sal_max is not None and job.salary_max is None:
            job.salary_max = sal_max
        if currency and not job.salary_currency:
            job.salary_currency = currency
        if period and not job.salary_period:
            job.salary_period = period
        if summary and not job.salary_summary:
            job.salary_summary = summary


def _description_from_html(html_text: str) -> str | None:
    """Pull the description body out of ``<div class="job_description">``.

    Used when JSON-LD is absent. JazzHR's older theme nests the
    description text inside ``job_description_padder`` → ``job_description``;
    the inner div is what we want.
    """
    try:
        from bs4 import BeautifulSoup
    except ImportError:  # pragma: no cover
        return None
    soup = BeautifulSoup(html_text, "html.parser")
    div = soup.find("div", class_="job_description")
    if div is None:
        return None
    text = text_lines(div)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text or None


def _find_job_posting(html_text: str) -> dict[str, Any] | None:
    for match in _JSON_LD_RE.finditer(html_text):
        body = match.group(1).strip()
        try:
            data = json.loads(body)
        except json.JSONDecodeError:
            continue
        for candidate in _iter_ld_dicts(data):
            if candidate.get("@type") == "JobPosting":
                return candidate
    return None


def _iter_ld_dicts(node: object) -> Iterator[dict[str, Any]]:
    if isinstance(node, dict):
        yield node
        graph = node.get("@graph")
        if isinstance(graph, list):
            yield from (g for g in graph if isinstance(g, dict))
    elif isinstance(node, list):
        for item in node:
            yield from _iter_ld_dicts(item)


def _is_telecommute(value: object) -> bool:
    kinds = value if isinstance(value, list) else [value]
    return any(isinstance(kind, str) and kind.strip().upper() == "TELECOMMUTE" for kind in kinds)


def _applicant_places(value: object) -> list[JobLocation] | None:
    areas = value if isinstance(value, list) else [value]
    names = (
        area.get("name") for area in areas
        if isinstance(area, dict) and area.get("@type") == "Country"
    )
    return distinct_places(job_location(country_code=country_from_name(name) or name) for name in names)


def _location_from_jsonld(value: object) -> str | None:
    candidates = value if isinstance(value, list) else [value]
    for c in candidates:
        if not isinstance(c, dict):
            continue
        addr = c.get("address")
        if not isinstance(addr, dict):
            continue
        parts = [
            str(addr.get(k) or "").strip()
            for k in ("addressLocality", "addressRegion", "addressCountry")
            if addr.get(k)
        ]
        joined = ", ".join(p for p in parts if p)
        if joined:
            return joined
    return None


def _salary_from_jsonld(
    value: object,
) -> tuple[float | None, float | None, str | None, SalaryPeriod | None, str | None] | None:
    """Parse ``baseSalary`` MonetaryAmount block.

    Shape: ``{"currency": "USD", "value": {"unitText": "HOUR",
    "minValue": 16, "maxValue": 20}}``. Some tenants use ``value`` as
    a flat number instead of a QuantitativeValue.
    """
    if not isinstance(value, dict):
        return None
    currency = value.get("currency")
    if isinstance(currency, str):
        currency = currency.strip().upper()
    if not isinstance(currency, str) or len(currency) > 6:
        currency = None

    inner = value.get("value")
    sal_min: float | None = None
    sal_max: float | None = None
    period: SalaryPeriod | None = None
    if isinstance(inner, dict):
        unit = inner.get("unitText")
        if isinstance(unit, str):
            period = _SALARY_PERIOD_MAP.get(unit.strip().upper())
        for key in ("minValue", "value"):
            v = inner.get(key)
            if isinstance(v, (int, float)) and sal_min is None:
                sal_min = float(v)
        v = inner.get("maxValue")
        if isinstance(v, (int, float)):
            sal_max = float(v)
    elif isinstance(inner, (int, float)):
        sal_min = float(inner)

    if sal_max is None and sal_min is not None:
        sal_max = sal_min  # single-point salary; mirror to max for downstream consumers.

    summary = None
    if sal_min is not None or sal_max is not None:
        if sal_min == sal_max and sal_min is not None:
            summary = (
                f"{currency} {sal_min:,.0f}" if currency else f"{sal_min:,.0f}"
            )
        else:
            base = (
                f"{currency} {sal_min:,.0f}–{sal_max:,.0f}"
                if currency
                else f"{sal_min:,.0f}–{sal_max:,.0f}"
            )
            summary = f"{base} / {period.lower()}" if period else base

    if sal_min is None and currency is None:
        return None
    return sal_min, sal_max, currency, period, summary


def _strip_tags(text: str) -> str:
    text = _TAG_RE.sub(" ", text)
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()
