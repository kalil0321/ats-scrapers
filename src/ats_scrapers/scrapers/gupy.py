"""Gupy careers scraper.

Gupy is a large Brazilian ATS. Public tenant boards live at
``https://{slug}.gupy.io`` and embed their complete active-job list in the
Next.js ``__NEXT_DATA__`` payload. Job detail pages carry descriptions and
publication timestamps.

A job's own page stays up once it leaves the board, with its status: a
``published`` job whose applications have ended (``registerEndDate`` before
today) is off the board, as are ``closed``, ``canceled`` and ``frozen`` ones.
"""

from __future__ import annotations

import asyncio
import html as html_mod
import json
import re
from datetime import UTC, date, datetime, timedelta, timezone
from typing import TYPE_CHECKING, ClassVar

import httpx

from ats_scrapers.exceptions import DetailFetchError, PostingClosedError, ScraperError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers._conditional import conditional_get, response_validators
from ats_scrapers.scrapers._details import (
    detail_request,
    response_error,
    transport_error,
    with_known,
)
from ats_scrapers.scrapers._engagement import engagement_from_label
from ats_scrapers.scrapers._job_places import workplace_type as workplace_mode
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from typing import Any

    from ats_scrapers.fetch import Fetcher

LISTING_TEMPLATE = "https://{slug}.gupy.io/"
DETAIL_TEMPLATE = "https://{slug}.gupy.io/jobs/{job_id}"
DETAIL_CONCURRENCY = 6

_NEXT_DATA_RE = re.compile(
    r"<script\b(?=[^>]*\bid=['\"]__NEXT_DATA__['\"])[^>]*>(.*?)</script>",
    re.IGNORECASE | re.DOTALL,
)
_TAG_RE = re.compile(r"<[^>]+>")
_JOB_PATH_RE = re.compile(r"/jobs/(\d+)")
# Statuses of a job page that say candidates can no longer apply.
_CLOSED_STATUSES = frozenset({"closed", "canceled", "frozen"})
# The dates of a job page are Brasília days, an offset kept since 2019.
_SITE_TIME = timezone(timedelta(hours=-3))

_EMPLOYMENT_TYPE_MAP = {
    "vacancy_type_effective": "FULL_TIME",
    "vacancy_type_associate": "FULL_TIME",
    "vacancy_type_legal_entity": "CONTRACT",
    "vacancy_legal_entity": "CONTRACT",
    "vacancy_type_outsource": "CONTRACT",
    "vacancy_type_internship": "INTERN",
    "vacancy_type_apprentice": "INTERN",
    "vacancy_type_temporary": "TEMPORARY",
}


@ScraperRegistry.register(ATSType.GUPY)
class GupyScraper(BaseScraper):
    """Scrape one Gupy tenant by subdomain slug."""

    ats = ATSType.GUPY
    conditional_reads = True
    default_headers: ClassVar[dict[str, str]] = {
        "User-Agent": "Mozilla/5.0",
        "Accept": "text/html,application/xhtml+xml",
    }

    async def afetch(self) -> list[Job]:
        async with self.make_fetcher() as fetch:
            response = await conditional_get(
                fetch, LISTING_TEMPLATE.format(slug=self.company_slug), self.validators,
            )
            page_props = self._extract_page_props(response.text)
            jobs_payload = page_props.get("jobs")
            if not isinstance(jobs_payload, list):
                raise ScraperError(
                    f"Gupy ({self.company_slug}) listing missing jobs array"
                )

            company = _extract_tenant_name(page_props) or self.company_slug
            jobs: list[Job] = []
            seen: set[str] = set()
            for item in jobs_payload:
                if not isinstance(item, dict):
                    continue
                job = self._parse_job(item, company)
                if job is None or job.ats_id in seen:
                    continue
                seen.add(job.ats_id)
                jobs.append(job)

            if self.include_descriptions and jobs:
                semaphore = asyncio.Semaphore(DETAIL_CONCURRENCY)
                await asyncio.gather(
                    *(
                        self._enrich_description(fetch, semaphore, job)
                        for job in jobs
                    )
                )
            self.validators = response_validators(response)
            return jobs

    def get_description(self, job: Job) -> str | None:
        if job.description:
            return job.description
        try:
            _, detail = self._detail_page(job)
        except (DetailFetchError, PostingClosedError):
            return None
        job.posted_at = job.posted_at or _parse_iso(detail.get("publishedAt"))
        return _compose_description(detail)

    def get_details(self, job: Job) -> Job:
        """Read the job's own page once and return a copy of ``job`` with its
        title, place, attendance, employment type, publication time and
        description. Never mutates ``job`` and never retries.

        Raises :class:`PostingClosedError` when the page says candidates can
        no longer apply (see the module docstring), and
        :class:`DetailFetchError` when it is not the posting: an id Gupy
        does not know redirects to its sign-in page, a tenant that does not
        list the job answers 404.
        """
        url, detail = self._detail_page(job)
        status = detail.get("status")
        if status in _CLOSED_STATUSES:
            raise PostingClosedError(f"Gupy job {url} is {status}")
        if status != "published":
            raise DetailFetchError(
                f"Gupy detail returned a job with status {status!r} for {url}",
                status_code=200, url=url, body=json.dumps(detail)[:2048],
                error_code=status if isinstance(status, str) else None,
            )
        ended = _day(detail.get("registerEndDate"))
        if ended is not None and ended < datetime.now(_SITE_TIME).date():
            raise PostingClosedError(f"Gupy job {url}: applications ended on {ended}")
        try:
            read = self._parse_job(_listing_item(detail, str(job.url)), _extract_tenant_name(detail) or job.company)
        except (AttributeError, TypeError, ValueError) as exc:  # ValidationError included
            raise DetailFetchError(
                f"Gupy detail returned a malformed job for {url}: {exc}",
                status_code=200, url=url, body=json.dumps(detail)[:2048],
            ) from exc
        if read is None:
            raise DetailFetchError(
                f"Gupy detail returned a job without a title for {url}",
                status_code=200, url=url, body=json.dumps(detail)[:2048],
            )
        read.description = _compose_description(detail)
        return with_known(read, job)

    def _detail_page(self, job: Job) -> tuple[str, dict[str, Any]]:
        """The url of ``job``'s own page and the job it describes. One GET,
        redirects not followed."""
        found = _JOB_PATH_RE.search(str(job.url))
        job_id = job.ats_id or (found.group(1) if found else None)
        if not job_id or not job_id.isdigit():
            raise DetailFetchError(f"Gupy job has no job id: {job.url}", status_code=None, url=str(job.url))
        url = DETAIL_TEMPLATE.format(slug=self.company_slug, job_id=job_id)
        try:
            response = detail_request(self, url, follow_redirects=False)
        except httpx.HTTPError as exc:
            raise transport_error("Gupy", url, exc) from exc
        if response.status_code != 200:
            moved = response.headers.get("location")
            reason = f"{response.status_code} to {moved}" if moved else None
            raise response_error("Gupy", url, response, reason=reason)
        page_props = _safe_extract_page_props(response.text)
        detail = page_props.get("job") if page_props else None
        if not isinstance(detail, dict) or str(detail.get("id")) != job_id:
            raise response_error("Gupy", url, response, reason="a page without the job")
        return url, detail

    async def _enrich_description(
        self,
        fetch: Fetcher,
        semaphore: asyncio.Semaphore,
        job: Job,
    ) -> None:
        async with semaphore:
            detail = await self._fetch_detail(fetch, str(job.url))
        if detail is None or str(detail.get("id") or job.ats_id) != job.ats_id:
            return
        job.description = _compose_description(detail) or job.description
        job.posted_at = job.posted_at or _parse_iso(detail.get("publishedAt"))

    async def _fetch_detail(self, fetch: Fetcher, url: str) -> dict[str, Any] | None:
        try:
            html = await fetch.get_text(url)
        except ScraperError:
            return None
        page_props = _safe_extract_page_props(html)
        detail = page_props.get("job") if page_props else None
        return detail if isinstance(detail, dict) else None

    def _extract_page_props(self, html: str) -> dict[str, Any]:
        page_props = _safe_extract_page_props(html)
        if page_props is None:
            raise ScraperError(
                f"Gupy ({self.company_slug}) returned HTML without "
                "a parseable __NEXT_DATA__ block"
            )
        return page_props

    def _parse_job(self, item: dict[str, Any], company: str) -> Job | None:
        raw_id = item.get("id")
        ats_id = str(raw_id).strip() if raw_id is not None else ""
        title = str(item.get("title") or item.get("name") or "").strip()
        if not ats_id or not title:
            return None

        workplace = (
            item.get("workplace")
            if isinstance(item.get("workplace"), dict)
            else {}
        )
        address = (
            workplace.get("address")
            if isinstance(workplace.get("address"), dict)
            else {}
        )
        workplace_type = workplace.get("workplaceType")
        vacancy_type = item.get("type")
        employment_type = (
            _EMPLOYMENT_TYPE_MAP.get(vacancy_type)
            if isinstance(vacancy_type, str)
            else None
        )

        raw: dict[str, Any] = {}
        for key in ("quickApply", "careerPageId", "careerPageUrl", "badges"):
            value = item.get(key)
            if value is not None:
                raw[key] = value
        if isinstance(workplace_type, str) and workplace_type:
            raw["workplace_type"] = workplace_type
        if isinstance(vacancy_type, str) and vacancy_type:
            raw["vacancy_type"] = vacancy_type

        department = item.get("department")
        department = department.strip() if isinstance(department, str) else None
        url = item.get("jobUrl")
        if not isinstance(url, str) or not url.strip():
            url = DETAIL_TEMPLATE.format(slug=self.company_slug, job_id=ats_id)
        elif url.startswith("/"):
            url = f"https://{self.company_slug}.gupy.io{url}"

        posted_at = _parse_iso(item.get("publishedAt"))
        country_iso = _extract_country_iso(address)
        return Job(
            url=url,
            title=title,
            company=company,
            ats_type=ATSType.GUPY,
            ats_id=ats_id,
            location=_format_location(address),
            country_iso=country_iso,
            region="South America" if country_iso == "BR" else None,
            is_remote=_extract_is_remote(workplace_type),
            workplace_type=workplace_mode(workplace_type),
            department=department,
            employment_type=employment_type,
            engagement_type=engagement_from_label(vacancy_type.removeprefix("vacancy_type_"))
            if isinstance(vacancy_type, str) else None,
            commitment=vacancy_type if isinstance(vacancy_type, str) else None,
            language="pt",
            posted_at=posted_at,
            fetched_at=datetime.now(UTC),
            raw=raw or None,
        )


def _safe_extract_page_props(html: str) -> dict[str, Any] | None:
    match = _NEXT_DATA_RE.search(html)
    if not match:
        return None
    try:
        data = json.loads(match.group(1))
    except (TypeError, ValueError):
        return None
    props = data.get("props") if isinstance(data, dict) else None
    if not isinstance(props, dict):
        return None
    page_props = props.get("pageProps")
    return page_props if isinstance(page_props, dict) else None


def _extract_tenant_name(page_props: dict[str, Any]) -> str | None:
    career_page = page_props.get("careerPage")
    if not isinstance(career_page, dict):
        return None
    for key in ("publicationName", "name"):
        value = career_page.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:120]
    return None


def _format_location(address: dict[str, Any]) -> str | None:
    parts = [
        value.strip()
        for key in ("city", "state", "country")
        if isinstance((value := address.get(key)), str) and value.strip()
    ]
    return ", ".join(parts) or None


def _extract_country_iso(address: dict[str, Any]) -> str | None:
    country = address.get("country")
    if not isinstance(country, str) or not country.strip():
        return "BR"
    if country.strip().casefold() in {"brasil", "brazil"}:
        return "BR"
    return None


def _extract_is_remote(workplace_type: object) -> bool | None:
    if not isinstance(workplace_type, str):
        return None
    value = workplace_type.strip().casefold()
    if value == "remote":
        return True
    if value == "on-site":
        return False
    return None


def _compose_description(detail: dict[str, Any]) -> str | None:
    chunks = [
        text
        for key in (
            "description",
            "responsibilities",
            "prerequisites",
            "relevantExperiences",
        )
        if isinstance((value := detail.get(key)), str)
        and (text := _strip_html(value))
    ]
    return "\n\n".join(chunks)[:25_000] or None


def _strip_html(value: str) -> str:
    text = html_mod.unescape(value)
    text = _TAG_RE.sub(" ", text)
    return re.sub(r"\s+", " ", text).strip()


def _listing_item(detail: dict[str, Any], url: str) -> dict[str, Any]:
    """A job page's job in the shape of a board listing entry."""
    address = {
        key: detail.get(field)
        for key, field in (
            ("city", "addressCity"), ("state", "addressState"),
            ("stateShortName", "addressStateShortName"), ("country", "addressCountry"),
        )
    }
    return {
        "id": detail.get("id"),
        "title": detail.get("name"),
        "type": detail.get("jobType"),
        "workplace": {"address": address, "workplaceType": detail.get("workplaceType")},
        "quickApply": detail.get("quickApply"),
        "publishedAt": detail.get("publishedAt"),
        "jobUrl": url,
    }


def _day(value: object) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value.strip()[:10])
    except ValueError:
        return None


def _parse_iso(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
