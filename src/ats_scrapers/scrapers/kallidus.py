"""Kallidus Recruit career portals (``https://{tenant}.kallidusrecruit.com``).

Each employer portal lists open vacancies linking to
``VacancyInformation.aspx?VId={id}``. Vacancy pages embed a schema.org
``JobPosting`` JSON-LD block (with ``hiringOrganization.sameAs``, structured
``PostalAddress``, ``datePosted``, ``employmentType``, and HTML description) on
modern portals, and standardized ``<h1>`` + ``#vacancy-information`` HTML on
legacy themes.
"""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, ClassVar
from urllib.parse import parse_qs, urlsplit

import httpx
from pydantic import HttpUrl

from ats_scrapers.exceptions import (
    CompanyNotFoundError,
    DetailFetchError,
    PostingClosedError,
    ScraperError,
)
from ats_scrapers.models import ATSType, EmploymentType, Job
from ats_scrapers.scrapers._company_website import company_website
from ats_scrapers.scrapers._details import (
    detail_request,
    response_error,
    transport_error,
    with_known,
)
from ats_scrapers.scrapers._htmltree import collapse, parse_html
from ats_scrapers.scrapers._job_places import label_country
from ats_scrapers.scrapers._posting_detail import job_posting
from ats_scrapers.scrapers._slug import require_host_label
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from ats_scrapers.fetch import Fetcher, FetchResponse

_CHALLENGE_BODY_RE = re.compile(
    r"(?:<title>\s*Just a moment\.\.\.\s*</title>|cf-browser-verification|_cf_chl_opt|Attention Required!\s*\|\s*Cloudflare)",
    re.IGNORECASE,
)


def _is_challenge_fetch(response: FetchResponse | httpx.Response) -> bool:
    if (
        response.headers.get("cf-mitigated", "").strip().lower() == "challenge"
        or response.headers.get("x-amzn-waf-action", "").strip().lower() in {"challenge", "captcha"}
    ):
        return True
    return bool(_CHALLENGE_BODY_RE.search(response.text[:4096]))

_RESERVED = frozenset({
    "www", "api", "app", "cdn", "demo", "dev", "help", "indeed-feed",
    "mail", "qa", "sandbox", "staging", "status", "support", "test", "uat",
})
_VID_RE = re.compile(r"VacancyInformation\.aspx\?VId=(\d+)", re.IGNORECASE)
_ERROR_REDIRECT_RE = re.compile(r"/error\.aspx", re.IGNORECASE)
_REMOTE_RE = re.compile(r"\b(?:remote|home[\s-]*based|work\s+from\s+home)\b", re.IGNORECASE)
_DETAIL_CONCURRENCY = 4

_EMP_MAP: dict[str, EmploymentType] = {
    "FULL_TIME": "FULL_TIME",
    "PART_TIME": "PART_TIME",
    "CONTRACTOR": "CONTRACT",
    "CONTRACT": "CONTRACT",
    "TEMPORARY": "TEMPORARY",
    "INTERN": "INTERN",
}


def parse_kallidus_tenant(value: str) -> str:
    """Extract and validate a Kallidus Recruit subdomain tenant from a slug or URL."""
    raw = value.strip()
    if "://" in raw:
        parsed = urlsplit(raw)
        host = (parsed.hostname or "").lower().rstrip(".")
        if parsed.scheme not in ("http", "https") or not host.endswith(".kallidusrecruit.com"):
            raise ScraperError(f"Invalid Kallidus Recruit URL: {value!r}")
        raw = host[: -len(".kallidusrecruit.com")]
    tenant = require_host_label(raw, provider="KallidusScraper").lower()
    if tenant in _RESERVED:
        raise ScraperError(f"Kallidus Recruit requires an employer-specific tenant: {value!r}")
    return tenant


def _parse_date_utc(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
        return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    except ValueError:
        pass
    for fmt in ("%d/%m/%Y %H:%M:%S", "%d/%m/%Y", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=UTC)
        except ValueError:
            continue
    return None


def _parse_employment_type(raw: object) -> EmploymentType | None:
    items = raw if isinstance(raw, list) else [raw]
    for entry in items:
        if not isinstance(entry, str):
            continue
        key = entry.strip().upper().replace("-", "_").replace(" ", "_")
        if key in _EMP_MAP:
            return _EMP_MAP[key]
    return None


def _extract_location(raw_loc: object) -> tuple[str | None, str | None]:
    places = raw_loc if isinstance(raw_loc, list) else [raw_loc]
    for place in places:
        if not isinstance(place, dict):
            continue
        addr = place.get("address")
        if isinstance(addr, dict):
            city = collapse(str(addr.get("addressLocality") or ""))
            region = collapse(str(addr.get("addressRegion") or ""))
            country = collapse(str(addr.get("addressCountry") or ""))
            parts: list[str] = []
            for p in (city, region, country):
                if p and p not in parts:
                    parts.append(p)
            loc = ", ".join(parts) or collapse(str(place.get("name") or "")) or None
            iso = label_country(country) or label_country(loc)
            if loc:
                return loc, iso
        name = collapse(str(place.get("name") or ""))
        if name:
            return name, label_country(name)
    return None, None


@ScraperRegistry.register(ATSType.KALLIDUS)
class KallidusScraper(BaseScraper):
    """Fetch open vacancies for one Kallidus Recruit employer portal."""

    ats = ATSType.KALLIDUS
    default_headers: ClassVar[dict[str, str]] = {
        "User-Agent": "Mozilla/5.0",
        "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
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
        tenant = parse_kallidus_tenant(company_slug)
        super().__init__(
            tenant,
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=proxy,
        )
        self.tenant = tenant
        self.host = f"{tenant}.kallidusrecruit.com"
        self.company_name = " ".join((company_name or "").split()) or None
        self.base_url = f"https://{self.host}/"

    async def afetch(self) -> list[Job]:
        async with self.make_fetcher(follow_redirects=False, missing_host_not_found=True) as fetch:
            response = await fetch.request("GET", self.base_url, handled=frozenset({301, 302, 303, 307, 308, 404}))
            if response.status_code == 404:
                raise CompanyNotFoundError(f"Kallidus Recruit portal {self.host!r} was not found")
            if 300 <= response.status_code < 400:
                loc = response.headers.get("location", "")
                if _ERROR_REDIRECT_RE.search(loc):
                    raise CompanyNotFoundError(f"Kallidus Recruit portal {self.host!r} was not found")
                target = loc if loc.startswith("http") else f"https://{self.host}/{loc.lstrip('/')}"
                response = await fetch.request("GET", target, handled=frozenset({404}))
                if response.status_code == 404:
                    raise CompanyNotFoundError(f"Kallidus Recruit portal {self.host!r} was not found")

            if _is_challenge_fetch(response):
                raise ScraperError(f"Kallidus ({self.host}) returned a challenge page on listing")

            vids = list(dict.fromkeys(_VID_RE.findall(response.text)))
            if not vids:
                return []

            results: list[Job | None] = [None] * len(vids)
            pending = iter(enumerate(vids))

            async def _worker() -> None:
                for idx, vid in pending:
                    results[idx] = await self._fetch_vacancy(fetch, vid)

            workers = [
                asyncio.ensure_future(_worker())
                for _ in range(min(_DETAIL_CONCURRENCY, len(vids)))
            ]
            try:
                await asyncio.gather(*workers)
            finally:
                for task in workers:
                    task.cancel()
                await asyncio.gather(*workers, return_exceptions=True)
        return [job for job in results if job is not None]

    async def _fetch_vacancy(self, fetch: Fetcher, vid: str) -> Job | None:
        url = f"https://{self.host}/VacancyInformation.aspx?VId={vid}"
        response = await fetch.request("GET", url, handled=frozenset({301, 302, 303, 307, 308, 404, 410}))
        if response.status_code in (404, 410) or 300 <= response.status_code < 400:
            return None
        if _is_challenge_fetch(response):
            raise ScraperError(f"Kallidus ({self.host}) returned a challenge page for vacancy {vid}")
        return self._parse_vacancy_html(
            response.text,
            vid=vid,
            url=url,
            include_description=self.include_descriptions,
        )

    def get_description(self, job: Job) -> str | None:
        if job.description:
            return job.description
        try:
            return self.get_details(job).description
        except (DetailFetchError, PostingClosedError):
            return None

    def get_details(self, job: Job) -> Job:
        """Read one vacancy page once and return an enriched copy.

        Raises PostingClosedError on 404/410 or redirect to ``/Error.aspx``,
        and DetailFetchError on any other failure. One request, no retries.
        """
        vid = job.ats_id or self._vid_from_url(str(job.url))
        if not vid or not vid.isdigit():
            raise DetailFetchError(
                f"Kallidus job has no numeric VId: {job.url}",
                status_code=None,
                url=str(job.url),
            )
        url = f"https://{self.host}/VacancyInformation.aspx?VId={vid}"
        response = None
        try:
            response = detail_request(self, url, follow_redirects=False, preserve_status=True)
        except DetailFetchError:
            raise
        except (httpx.HTTPError, OSError) as exc:
            raise transport_error("Kallidus", url, exc) from exc

        if response.status_code in (404, 410):
            raise PostingClosedError(f"Kallidus vacancy {vid} is closed")
        if 300 <= response.status_code < 400:
            loc = response.headers.get("location", "")
            if _ERROR_REDIRECT_RE.search(loc):
                raise PostingClosedError(f"Kallidus vacancy {vid} is closed")
            raise response_error("Kallidus", url, response)
        if response.status_code != 200 or _is_challenge_fetch(response):
            raise response_error("Kallidus", url, response)

        parsed = self._parse_vacancy_html(
            response.text,
            vid=vid,
            url=url,
            include_description=True,
        )
        if parsed is None:
            raise response_error("Kallidus", url, response, reason="a page without a vacancy")
        if job.company:
            parsed.company = job.company
        return with_known(parsed, job)

    @staticmethod
    def _vid_from_url(raw_url: str) -> str | None:
        qs = parse_qs(urlsplit(raw_url).query)
        val = (qs.get("VId") or qs.get("vid") or [""])[0].strip()
        return val if val.isdigit() else None

    def _parse_vacancy_html(
        self,
        page_html: str,
        *,
        vid: str,
        url: str,
        include_description: bool,
    ) -> Job | None:
        posting = job_posting(page_html)
        if posting:
            title = collapse(str(posting.get("title") or ""))
            if not title:
                return None
            ho = posting.get("hiringOrganization")
            org_name = collapse(str(ho.get("name") or "")) if isinstance(ho, dict) else ""
            org_site: HttpUrl | None = None
            if isinstance(ho, dict):
                org_site = company_website(ho.get("sameAs")) or company_website(ho.get("url"))
            company = self.company_name or org_name or self.tenant

            location, country_iso = _extract_location(posting.get("jobLocation"))
            is_remote = True if (
                str(posting.get("jobLocationType") or "").upper() == "TELECOMMUTE"
                or (location and _REMOTE_RE.search(location))
            ) else None
            employment_type = _parse_employment_type(posting.get("employmentType"))
            department = collapse(str(posting.get("occupationalCategory") or "")) or None
            posted_at = _parse_date_utc(posting.get("datePosted"))
            deadline = _parse_date_utc(posting.get("validThrough"))

            description: str | None = None
            if include_description:
                raw_desc = posting.get("description")
                if isinstance(raw_desc, str) and raw_desc.strip():
                    description = parse_html(raw_desc).text().strip()[:25_000] or None

            return Job(
                url=HttpUrl(url),
                title=title,
                company=company,
                ats_type=ATSType.KALLIDUS,
                ats_id=vid,
                location=location,
                country_iso=country_iso,
                is_remote=is_remote,
                employment_type=employment_type,
                department=department,
                company_website=org_site,
                description=description,
                posted_at=posted_at,
                application_deadline=deadline,
                fetched_at=datetime.now(UTC),
            )

        # Fallback for legacy Kallidus Recruit themes without JSON-LD.
        tree = parse_html(page_html)
        title = ""
        description_text: str | None = None
        for node in tree.walk():
            if not title and node.tag == "h1":
                cand = collapse(node.text())
                if cand:
                    title = cand
            elif include_description and node.attrs.get("id") == "vacancy-information":
                description_text = node.text().strip()[:25_000] or None
        if not title:
            return None
        return Job(
            url=HttpUrl(url),
            title=title,
            company=self.company_name or self.tenant,
            ats_type=ATSType.KALLIDUS,
            ats_id=vid,
            description=description_text if include_description else None,
            fetched_at=datetime.now(UTC),
        )
