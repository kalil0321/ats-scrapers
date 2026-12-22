"""Harri hospitality & retail ATS marketplace (``https://harri.com``).

Harri hosts hiring boards for thousands of hospitality, restaurant, and retail
employers and publishes every live posting through a public search API:

    POST https://gateway.harri.com/core/api/v1/harri_search/search_jobs

Each listing item includes the employer brand (``brand.name``, ``brand.slug``,
``brand.external_business_name``), title (``position.name`` / ``aliasPosition``),
structured location with coordinates (``city``, ``state``, ``country``,
``country_code``, ``latitude``, ``longitude``), structured compensation range
and rate (``compensation_from``, ``compensation_to``, ``rate.code``), and
publication timestamps.

Each posting's page at ``https://harri.com/{brand_slug}/job/{id}`` carries a
schema.org ``JobPosting`` JSON-LD block with the full HTML description,
employment type, and currency, and answers HTTP 410 when closed.

Single-source scraper by default (``company_slug`` is ignored unless a numeric
``brand_id`` is passed via ``brand_id=`` or as a numeric ``company_slug``).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, ClassVar

import httpx
from pydantic import HttpUrl

from ats_scrapers.exceptions import (
    DetailFetchError,
    PostingClosedError,
    ScraperError,
)
from ats_scrapers.models import ATSType, EmploymentType, Job, SalaryPeriod
from ats_scrapers.scrapers._details import (
    detail_request,
    is_challenge,
    response_error,
    stated_pay,
    transport_error,
    with_known,
)
from ats_scrapers.scrapers._htmltree import collapse, parse_html
from ats_scrapers.scrapers._job_places import label_country
from ats_scrapers.scrapers._posting_detail import fill_missing, job_posting
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from ats_scrapers.fetch import Fetcher

SEARCH_URL = "https://gateway.harri.com/core/api/v1/harri_search/search_jobs"
# CloudSearch caps start + size at 10,000 per sort/filter window.
MAX_WINDOW = 10_000
DEFAULT_PAGE_SIZE = 500
DEFAULT_MAX_PAGES = 20
DETAIL_CONCURRENCY = 4

_RATE_MAP: dict[str, SalaryPeriod] = {
    "PER_HOUR": "HOUR",
    "HOUR": "HOUR",
    "PER_DAY": "DAY",
    "DAY": "DAY",
    "PER_WEEK": "WEEK",
    "WEEK": "WEEK",
    "PER_MONTH": "MONTH",
    "MONTH": "MONTH",
    "PER_YEAR": "YEAR",
    "YEAR": "YEAR",
}

_COUNTRY_CURRENCY: dict[str, str] = {
    "US": "USD",
    "GB": "GBP",
    "UK": "GBP",
    "CA": "CAD",
    "AU": "AUD",
    "IE": "EUR",
    "DE": "EUR",
    "FR": "EUR",
    "ES": "EUR",
    "IT": "EUR",
    "NL": "EUR",
    "AE": "AED",
}

_EMP_MAP: dict[str, EmploymentType] = {
    "FULL_TIME": "FULL_TIME",
    "PART_TIME": "PART_TIME",
    "CONTRACTOR": "CONTRACT",
    "CONTRACT": "CONTRACT",
    "TEMPORARY": "TEMPORARY",
    "INTERN": "INTERN",
}


def _parse_iso_utc(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _parse_positive_float(raw: object) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(str(raw).strip())
    except ValueError:
        return None
    return val if val > 0 else None


def _parse_employment_type(raw: object) -> EmploymentType | None:
    items = raw if isinstance(raw, list) else [raw]
    for entry in items:
        if not isinstance(entry, str):
            continue
        key = entry.strip().upper().replace("-", "_").replace(" ", "_")
        if key in _EMP_MAP:
            return _EMP_MAP[key]
    return None


@ScraperRegistry.register(ATSType.HARRI)
class HarriScraper(BaseScraper):
    """Fetch live postings from Harri's public job search API.

    Single-source scraper by default: pass ``company_slug="any"`` (or omit it)
    to walk the global feed, or pass ``brand_id=`` / ``postal_code=`` to scope
    to a specific brand or postal-code radius.
    """

    ats = ATSType.HARRI
    default_headers: ClassVar[dict[str, str]] = {
        "User-Agent": "Mozilla/5.0",
        "Accept": "application/json, text/html;q=0.9,*/*;q=0.8",
    }

    def __init__(
        self,
        company_slug: str = "any",
        *,
        brand_id: int | None = None,
        postal_code: str | None = None,
        radius: int | None = None,
        page_size: int = DEFAULT_PAGE_SIZE,
        max_pages: int = DEFAULT_MAX_PAGES,
        timeout: float = 30.0,
        include_descriptions: bool = True,
        proxy: str | None = None,
    ) -> None:
        super().__init__(
            company_slug or "any",
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=proxy,
        )
        if brand_id is None and company_slug.strip().isdigit():
            brand_id = int(company_slug.strip())
        self.brand_id = brand_id
        self.postal_code = (postal_code or "").strip() or None
        self.radius = radius
        self.page_size = max(1, min(page_size, DEFAULT_PAGE_SIZE))
        self.max_pages = max(1, max_pages)

    async def afetch(self) -> list[Job]:
        jobs: list[Job] = []
        seen: set[str] = set()
        async with self.make_fetcher(follow_redirects=True) as fetch:
            start = 0
            for _ in range(self.max_pages):
                size = min(self.page_size, MAX_WINDOW - start)
                if size <= 0:
                    break
                body: dict[str, Any] = {"size": size, "start": start}
                if self.brand_id is not None:
                    body["brand_id"] = self.brand_id
                if self.postal_code:
                    body["postal_code"] = self.postal_code
                    if self.radius is not None:
                        body["radius"] = self.radius
                response = await fetch.request("POST", SEARCH_URL, json=body)
                try:
                    payload = response.json()
                except ValueError as exc:
                    raise ScraperError("Harri search API returned invalid JSON") from exc
                data = payload.get("data") if isinstance(payload, dict) else None
                results = data.get("results") if isinstance(data, dict) else None
                if not isinstance(results, list) or not results:
                    break
                for item in results:
                    if not isinstance(item, dict):
                        continue
                    job = self._parse_result(item)
                    if job is not None and job.ats_id and job.ats_id not in seen:
                        seen.add(job.ats_id)
                        jobs.append(job)
                hits = int(data.get("hits") or 0) if isinstance(data, dict) else 0
                start += len(results)
                if start >= hits or len(results) < size:
                    break

            if self.include_descriptions and jobs:
                closed: set[str] = set()
                await fill_missing(
                    jobs,
                    lambda job: self._fill_description(fetch, job, closed),
                    DETAIL_CONCURRENCY,
                )
                if closed:
                    jobs = [job for job in jobs if job.ats_id not in closed]
        return jobs

    async def _fill_description(self, fetch: Fetcher, job: Job, closed: set[str]) -> None:
        resp = await fetch.request("GET", str(job.url), handled=frozenset({404, 410}))
        if resp.status_code in (404, 410):
            if job.ats_id:
                closed.add(job.ats_id)
            return
        if resp.status_code != 200:
            return
        self._apply_jsonld(job, resp.text)

    def get_description(self, job: Job) -> str | None:
        if job.description:
            return job.description
        try:
            detail = self.get_details(job)
        except (DetailFetchError, PostingClosedError):
            return None
        self._adopt_detail(job, detail)
        return detail.description

    def get_details(self, job: Job) -> Job:
        """Read the posting's Harri page once and return an enriched copy.

        Raises PostingClosedError on 404/410 and DetailFetchError on any other
        failure. One request, no retries.
        """
        url = str(job.url)
        response = None
        try:
            response = detail_request(self, url, follow_redirects=False, preserve_status=True)
        except DetailFetchError:
            raise
        except (httpx.HTTPError, OSError) as exc:
            raise transport_error("Harri", url, exc) from exc

        if response.status_code in (404, 410):
            raise PostingClosedError(f"Harri posting {url} is closed")
        if response.status_code != 200 or is_challenge(response):
            raise response_error("Harri", url, response)

        posting = job_posting(response.text)
        if not posting:
            raise response_error("Harri", url, response, reason="a page without a JobPosting")

        copy = job.model_copy(deep=True)
        self._apply_jsonld(copy, response.text, posting=posting)
        copy.fetched_at = datetime.now(UTC)
        return with_known(copy, job, stated=stated_pay(copy))

    def _parse_result(self, item: dict[str, Any]) -> Job | None:
        raw_id = item.get("id")
        if raw_id is None:
            return None
        ats_id = str(raw_id).strip()
        raw_brand = item.get("brand")
        brand: dict[str, Any] = raw_brand if isinstance(raw_brand, dict) else {}
        brand_slug = str(brand.get("slug") or "").strip()
        company = collapse(
            str(brand.get("external_business_name") or brand.get("name") or "")
        )
        raw_pos = item.get("position")
        pos: dict[str, Any] = raw_pos if isinstance(raw_pos, dict) else {}
        title = collapse(str(pos.get("name") or item.get("aliasPosition") or ""))
        if not ats_id or not title or not company:
            return None

        url_str = (
            f"https://harri.com/{brand_slug}/job/{ats_id}"
            if brand_slug
            else f"https://harri.com/jobs/{ats_id}"
        )
        canonical_url = HttpUrl(url_str)

        location: str | None = None
        country_iso: str | None = None
        lat_val: float | None = None
        lon_val: float | None = None
        locs = item.get("locations")
        if isinstance(locs, list) and locs and isinstance(locs[0], dict):
            loc0 = locs[0]
            city = collapse(str(loc0.get("city") or ""))
            state = collapse(str(loc0.get("state") or ""))
            country = collapse(str(loc0.get("country") or ""))
            parts: list[str] = []
            for p in (city, state, country):
                if p and p not in parts:
                    parts.append(p)
            location = ", ".join(parts) or collapse(str(loc0.get("formatted_address") or "")) or None
            cc = str(loc0.get("country_code") or "").strip().upper()
            if cc == "UK":
                cc = "GB"
            if len(cc) == 2 and cc.isalpha():
                country_iso = cc
            else:
                country_iso = label_country(country) or label_country(location)
            if loc0.get("latitude") is not None and loc0.get("longitude") is not None:
                try:
                    la = float(loc0["latitude"])
                    lo = float(loc0["longitude"])
                    if -90.0 <= la <= 90.0 and -180.0 <= lo <= 180.0 and (la != 0.0 or lo != 0.0):
                        lat_val, lon_val = la, lo
                except (TypeError, ValueError):
                    pass

        raw_comp = item.get("compensation")
        comp: dict[str, Any] = raw_comp if isinstance(raw_comp, dict) else {}
        sal_min = _parse_positive_float(comp.get("compensation_from"))
        sal_max = _parse_positive_float(comp.get("compensation_to"))
        if sal_min is not None and sal_max is not None and sal_min > sal_max:
            sal_min, sal_max = sal_max, sal_min
        sal_period: SalaryPeriod | None = None
        sal_currency: str | None = None
        if sal_min is not None or sal_max is not None:
            raw_rate = comp.get("rate")
            rate_code = str(raw_rate.get("code") or "").strip().upper() if isinstance(raw_rate, dict) else ""
            sal_period = _RATE_MAP.get(rate_code)
            if country_iso:
                sal_currency = _COUNTRY_CURRENCY.get(country_iso)

        posted_at = _parse_iso_utc(item.get("publishTime")) or _parse_iso_utc(item.get("createdTime"))
        created_at = _parse_iso_utc(item.get("createdTime"))

        raw: dict[str, Any] = {}
        if brand.get("id") is not None:
            raw["brand_id"] = brand["id"]
        if brand_slug:
            raw["brand_slug"] = brand_slug
        if item.get("hecs"):
            raw["categories"] = item["hecs"]
        if item.get("cuisines"):
            raw["cuisines"] = item["cuisines"]
        if comp.get("plus_tips"):
            raw["plus_tips"] = True

        return Job(
            url=canonical_url,
            title=title,
            company=company,
            ats_type=ATSType.HARRI,
            ats_id=ats_id,
            location=location,
            country_iso=country_iso,
            lat=lat_val,
            lon=lon_val,
            salary_currency=sal_currency,
            salary_period=sal_period,
            salary_min=sal_min,
            salary_max=sal_max,
            posted_at=posted_at,
            source_created_at=created_at,
            fetched_at=datetime.now(UTC),
            raw=raw or None,
        )

    @staticmethod
    def _apply_jsonld(
        job: Job,
        page_html: str,
        *,
        posting: dict[str, Any] | None = None,
    ) -> None:
        if posting is None:
            posting = job_posting(page_html)
        if not posting:
            return
        raw_desc = posting.get("description")
        if isinstance(raw_desc, str) and raw_desc.strip():
            job.description = parse_html(raw_desc).text().strip()[:25_000] or None
        emp = _parse_employment_type(posting.get("employmentType"))
        if emp is not None:
            job.employment_type = emp
        base_sal = posting.get("baseSalary")
        if isinstance(base_sal, dict):
            cur = str(base_sal.get("currency") or "").strip().upper()
            if len(cur) == 3 and cur.isalpha():
                job.salary_currency = cur
            val = base_sal.get("value")
            if isinstance(val, dict):
                mn = _parse_positive_float(val.get("minValue"))
                mx = _parse_positive_float(val.get("maxValue"))
                if mn is not None:
                    job.salary_min = mn
                if mx is not None:
                    job.salary_max = mx
                unit = str(val.get("unitText") or "").strip().upper()
                if unit in _RATE_MAP:
                    job.salary_period = _RATE_MAP[unit]
        industry = collapse(str(posting.get("industry") or ""))
        if industry and not job.department:
            job.department = industry
