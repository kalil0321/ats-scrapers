"""JobScore career portals (``https://careers.jobscore.com/careers/{slug}``).

Every JobScore employer exposes a single-request public JSON feed at
``https://careers.jobscore.com/jobs/{slug}/feed.json`` containing all open
postings with full HTML descriptions, structured locations, workplace policy,
job types, timestamps, employer website, and structured compensation in minor
currency units (cents).
"""

from __future__ import annotations

import math
import re
from datetime import UTC, datetime
from typing import Any, ClassVar
from urllib.parse import urlsplit

import httpx
from pydantic import HttpUrl

from ats_scrapers.exceptions import (
    CompanyNotFoundError,
    DetailFetchError,
    PostingClosedError,
    ScraperError,
)
from ats_scrapers.models import (
    ATSType,
    EmploymentType,
    Job,
    SalaryPeriod,
    WorkplaceType,
)
from ats_scrapers.scrapers._company_website import company_website
from ats_scrapers.scrapers._conditional import conditional_get, response_validators
from ats_scrapers.scrapers._details import (
    detail_request,
    is_challenge,
    response_error,
    transport_error,
    with_known,
)
from ats_scrapers.scrapers._htmltree import collapse, parse_html
from ats_scrapers.scrapers._job_places import label_country
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_RESERVED = frozenset({
    "api", "apply", "apply_flow", "assets", "careers", "embed",
    "feed", "jobs", "login", "sitemaps", "static", "widget", "www",
})

_JOB_TYPE_MAP: dict[str, EmploymentType] = {
    "full time": "FULL_TIME",
    "full-time": "FULL_TIME",
    "part time": "PART_TIME",
    "part-time": "PART_TIME",
    "contract": "CONTRACT",
    "contractor": "CONTRACT",
    "temporary": "TEMPORARY",
    "temp": "TEMPORARY",
    "temp to full time": "TEMPORARY",
    "temp-to-hire": "TEMPORARY",
    "internship": "INTERN",
    "intern": "INTERN",
}

_INTERVAL_MAP: dict[str, SalaryPeriod] = {
    "per hour": "HOUR",
    "hourly": "HOUR",
    "hour": "HOUR",
    "per day": "DAY",
    "daily": "DAY",
    "day": "DAY",
    "per week": "WEEK",
    "weekly": "WEEK",
    "week": "WEEK",
    "per month": "MONTH",
    "monthly": "MONTH",
    "month": "MONTH",
    "per year": "YEAR",
    "yearly": "YEAR",
    "annual": "YEAR",
    "annually": "YEAR",
    "year": "YEAR",
}


def parse_jobscore_slug(value: str) -> str:
    """Extract and validate a JobScore company code from a bare slug or URL."""
    raw = value.strip()
    if "://" in raw:
        parsed = urlsplit(raw)
        host = (parsed.hostname or "").lower().rstrip(".")
        if parsed.scheme not in ("http", "https") or host not in (
            "careers.jobscore.com",
            "www.jobscore.com",
            "jobscore.com",
        ):
            raise ScraperError(f"Invalid JobScore URL: {value!r}")
        segments = [seg for seg in parsed.path.split("/") if seg]
        if len(segments) >= 2 and segments[0].lower() in ("careers", "jobs"):
            raw = segments[1]
        else:
            raise ScraperError(f"JobScore URL does not name a company board: {value!r}")
    slug = raw.strip().strip("/")
    if not slug or not _SLUG_RE.fullmatch(slug) or slug.lower() in _RESERVED:
        raise ScraperError(f"Invalid JobScore company slug: {value!r}")
    return slug


def _extract_job_tail_from_url(url: str) -> str | None:
    parts = urlsplit(url)
    segments = [seg for seg in parts.path.split("/") if seg]
    if len(segments) >= 4 and segments[0].lower() == "careers" and segments[2].lower() == "jobs":
        return segments[3] or None
    return None


def _parse_iso_datetime(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _parse_job_type(raw: Any) -> tuple[EmploymentType | None, bool]:
    if not isinstance(raw, str) or not raw.strip():
        return None, False
    tokens = [collapse(part).lower() for part in raw.split(",") if part.strip()]
    if not tokens:
        return None, False
    mapped: set[EmploymentType] = set()
    for tok in tokens:
        emp = _JOB_TYPE_MAP.get(tok)
        if emp is None:
            return None, True
        mapped.add(emp)
    if len(mapped) == 1:
        return next(iter(mapped)), True
    return None, True


def _parse_workplace(raw: Any) -> tuple[WorkplaceType | None, bool | None, bool]:
    if not isinstance(raw, str) or not raw.strip():
        return None, None, False
    head = raw.split("|", 1)[0].strip().lower()
    if head == "yes" or "remote" in head:
        return "remote", True, True
    if head == "hybrid":
        return "hybrid", None, True
    if head == "no" or "onsite" in head or "on-site" in head:
        return "onsite", False, True
    return None, None, False


def _minor_to_major(raw: Any) -> float | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    if not math.isfinite(raw) or raw <= 0:
        return None
    return round(float(raw) / 100.0, 2)


def _http_url_or_none(raw: Any) -> HttpUrl | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip().rstrip("?")
    if not cleaned:
        return None
    parts = urlsplit(cleaned)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    try:
        return HttpUrl(cleaned)
    except ValueError:
        return None


@ScraperRegistry.register(ATSType.JOBSCORE)
class JobScoreScraper(BaseScraper):
    """Fetch open job postings for one JobScore employer via ``feed.json``."""

    ats = ATSType.JOBSCORE
    conditional_reads = True
    default_headers: ClassVar[dict[str, str]] = {
        "User-Agent": "Mozilla/5.0",
        "Accept": "application/json",
    }

    def __init__(
        self,
        company_slug: str,
        *,
        company_name: str | None = None,
        timeout: float = 30.0,
        include_descriptions: bool = True,
        proxy: str | None = None,
        validators: dict[str, str] | None = None,
    ) -> None:
        slug = parse_jobscore_slug(company_slug)
        super().__init__(
            slug,
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=proxy,
            validators=validators,
        )
        self.slug = slug
        self.company_name = " ".join((company_name or "").split()) or None
        self.feed_url = f"https://careers.jobscore.com/jobs/{slug}/feed.json"

    async def afetch(self) -> list[Job]:
        async with self.make_fetcher(follow_redirects=True) as fetch:
            response = await conditional_get(
                fetch, self.feed_url, self.validators, handled=frozenset({404, 410})
            )
            if response.status_code in (404, 410):
                raise CompanyNotFoundError(f"JobScore board {self.slug!r} was not found")
            try:
                payload = response.json()
            except ValueError as exc:
                raise ScraperError(f"JobScore ({self.slug}) returned invalid JSON") from exc

        if not isinstance(payload, dict) or not isinstance(payload.get("jobs"), list):
            raise ScraperError(f"JobScore ({self.slug}) returned an unexpected feed payload")

        feed_company = collapse(str(payload.get("company_name") or "")) or None
        feed_website = company_website(payload.get("company_url"))
        jobs: list[Job] = []
        seen: set[str] = set()
        for item in payload["jobs"]:
            if not isinstance(item, dict):
                continue
            job, _ = self._parse_job(
                item,
                feed_company=feed_company,
                feed_website=feed_website,
                include_description=self.include_descriptions,
            )
            if job is None or not job.ats_id or job.ats_id in seen:
                continue
            seen.add(job.ats_id)
            jobs.append(job)
        self.validators = response_validators(response)
        return jobs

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
        """Read the employer's JobScore ``feed.json`` once and return the matching job.

        Raises PostingClosedError when the board is gone (404/410) or the job id
        is no longer in the feed, and DetailFetchError on any other failure.
        One request, no retries.
        """
        url = str(job.url)
        try:
            slug = parse_jobscore_slug(url)
        except ScraperError as exc:
            raise DetailFetchError(
                f"JobScore job URL is not a valid JobScore board URL: {url}",
                status_code=None,
                url=url,
            ) from exc
        ats_id = (job.ats_id or "").strip() or None
        url_tail = _extract_job_tail_from_url(url)
        if not ats_id and not url_tail:
            raise DetailFetchError(
                f"JobScore job URL carries no job id: {url}",
                status_code=None,
                url=url,
            )

        feed_url = f"https://careers.jobscore.com/jobs/{slug}/feed.json"
        try:
            response = detail_request(self, feed_url, follow_redirects=True, preserve_status=True)
        except DetailFetchError:
            raise
        except (httpx.HTTPError, OSError) as exc:
            raise transport_error("JobScore", feed_url, exc) from exc

        if response.status_code in (404, 410):
            raise PostingClosedError(f"JobScore board {slug!r} is closed")
        if response.status_code != 200 or is_challenge(response):
            raise response_error("JobScore", feed_url, response)

        try:
            payload = response.json()
            if not isinstance(payload, dict) or not isinstance(payload.get("jobs"), list):
                raise ValueError("Feed payload missing jobs list")
            feed_company = collapse(str(payload.get("company_name") or "")) or None
            feed_website = company_website(payload.get("company_url"))
            matched: dict[str, Any] | None = None
            for item in payload["jobs"]:
                if not isinstance(item, dict):
                    continue
                item_id = str(item.get("id") or "").strip()
                item_slug = str(item.get("url_slug") or "").strip()
                if ats_id and item_id == ats_id:
                    matched = item
                    break
                if url_tail and (
                    (item_slug and item_slug == url_tail)
                    or (item_id and (url_tail == item_id or url_tail.endswith(f"-{item_id}")))
                ):
                    matched = item
                    break
            if matched is None:
                raise PostingClosedError(
                    f"JobScore posting {ats_id or url_tail} is no longer open on {slug}"
                )
            parsed, stated = self._parse_job(
                matched,
                feed_company=feed_company,
                feed_website=feed_website,
                include_description=True,
                slug_override=slug,
            )
        except PostingClosedError:
            raise
        except (ScraperError, AttributeError, TypeError, ValueError) as exc:
            raise response_error("JobScore", feed_url, response, reason="a malformed feed") from exc

        if parsed is None:
            raise response_error("JobScore", feed_url, response, reason="an empty posting")
        if job.company:
            parsed.company = job.company
        return with_known(parsed, job, stated=stated)

    def _parse_job(
        self,
        item: dict[str, Any],
        *,
        feed_company: str | None,
        feed_website: HttpUrl | None,
        include_description: bool,
        slug_override: str | None = None,
    ) -> tuple[Job | None, frozenset[str]]:
        ats_id = str(item.get("id") or "").strip()
        title = collapse(str(item.get("title") or ""))
        if not ats_id or not title:
            return None, frozenset()

        slug = slug_override or self.slug
        item_company = collapse(str(item.get("company_name") or "")) or None
        company = self.company_name or item_company or feed_company or slug

        url = _http_url_or_none(item.get("detail_url")) or HttpUrl(
            f"https://careers.jobscore.com/careers/{slug}/jobs/{ats_id}"
        )
        apply_url = _http_url_or_none(item.get("apply_url"))

        location = collapse(str(item.get("location") or "")) or None
        if not location:
            parts = [collapse(str(item.get(k) or "")) for k in ("city", "state", "country")]
            parts = [p for p in parts if p]
            location = ", ".join(parts) or None

        country_raw = collapse(str(item.get("country") or "")).upper()
        country_iso = (
            country_raw
            if len(country_raw) == 2 and country_raw.isalpha()
            else label_country(country_raw or location)
        )

        department = collapse(str(item.get("department") or "")) or None

        employment_type, emp_stated = _parse_job_type(item.get("job_type"))
        workplace_type, is_remote, wp_stated = _parse_workplace(item.get("remote"))

        salary_min = _minor_to_major(item.get("public_salary_minimum"))
        salary_max = _minor_to_major(item.get("public_salary_maximum"))
        salary_currency: str | None = None
        salary_period: SalaryPeriod | None = None
        salary_summary = collapse(str(item.get("formatted_public_compensation") or "")) or None
        if salary_min is not None or salary_max is not None:
            curr = collapse(str(item.get("currency_code") or "")).upper()
            if len(curr) == 3 and curr.isalpha():
                salary_currency = curr
            interval = collapse(str(item.get("public_compensation_interval") or "")).lower()
            salary_period = _INTERVAL_MAP.get(interval)

        posted_at = _parse_iso_datetime(item.get("opened_date")) or _parse_iso_datetime(
            item.get("created_on")
        )
        source_updated_at = _parse_iso_datetime(item.get("last_updated_date"))

        description: str | None = None
        if include_description:
            desc_raw = item.get("description")
            if isinstance(desc_raw, str) and desc_raw.strip():
                description = parse_html(desc_raw).lines()[:25_000] or None

        stated: set[str] = {
            "salary_min",
            "salary_max",
            "salary_currency",
            "salary_period",
            "salary_summary",
        }
        if emp_stated:
            stated.add("employment_type")
        if wp_stated:
            stated.add("workplace_type")
            stated.add("is_remote")

        raw: dict[str, Any] = {}
        for key in (
            "experience_level",
            "formatted_public_compensation",
            "postal_code",
            "atom_id",
            "job_type",
            "remote",
        ):
            val = item.get(key)
            if isinstance(val, str) and val.strip():
                raw[key] = val.strip()

        return (
            Job(
                url=url,
                apply_url=apply_url,
                title=title,
                company=company,
                company_website=feed_website,
                ats_type=ATSType.JOBSCORE,
                ats_id=ats_id,
                location=location,
                country_iso=country_iso,
                department=department,
                employment_type=employment_type,
                workplace_type=workplace_type,
                is_remote=is_remote,
                salary_min=salary_min,
                salary_max=salary_max,
                salary_currency=salary_currency,
                salary_period=salary_period,
                salary_summary=salary_summary,
                posted_at=posted_at,
                source_updated_at=source_updated_at,
                description=description,
                fetched_at=datetime.now(UTC),
                raw=raw or None,
            ),
            frozenset(stated),
        )
