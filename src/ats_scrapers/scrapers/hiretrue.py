"""HireTrue (Kiosite) public job boards.

A board uuid identifies the board at /job-board. Its numeric key lists
openings at /job-board/requisitions, where each requisition key gives its
text and pay. On school system boards the subdivision is the employer.
A location starting with "*" is a placeholder the board shows instead of a
place ("** County School System").
"""

from __future__ import annotations

import math
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, ClassVar
from urllib.parse import urlparse

from pydantic import HttpUrl

from ats_scrapers.enrichment.derived import parse_salary_range
from ats_scrapers.exceptions import (
    CompanyNotFoundError,
    DetailFetchError,
    PostingClosedError,
    ScraperError,
)
from ats_scrapers.models import ATSType, EmploymentType, Job, SalaryPeriod
from ats_scrapers.resolve import _UUID_RE, _hiretrue_page
from ats_scrapers.scrapers._details import detail_request, response_error, transport_error
from ats_scrapers.scrapers._posting_detail import body_text, fill_missing
from ats_scrapers.scrapers._posting_fields import finite_number
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from ats_scrapers.fetch import Fetcher

BOARD_API = "https://hiretrue-prod.com/hiretrue/api/ce3/job-board"
REQUISITIONS_API = f"{BOARD_API}/requisitions"
BOARD_URL = "https://hiretrue-prod.com/hiretrue/ce3/job-board"
DETAIL_CONCURRENCY = 4

_DATA_IMAGE = re.compile(
    r"""<img\b(?:[^"'<>]|"[^"]*"|'[^']*')*?\ssrc\s*=\s*["']?\s*data:[^>]*>""",
    re.IGNORECASE,
)
_BARE_PAY = re.compile(r"(?:[\d.,\s~–-]|to|[km]|thousand|million)+", re.IGNORECASE)
_SHORT_RATE = re.compile(r"\$?\s*(\d{1,2})(?:\s*/\s*(?:hr|hour))?", re.IGNORECASE)
_PERIODS: dict[str, SalaryPeriod] = {
    "perHour": "HOUR", "perDay": "DAY", "perWeek": "WEEK", "perMonth": "MONTH", "perYear": "YEAR",
}
_EMPLOYMENT_TYPES: tuple[tuple[str, EmploymentType], ...] = (
    ("intern", "INTERN"),
    ("part", "PART_TIME"),
    ("full", "FULL_TIME"),
    ("temporary", "TEMPORARY"),
    ("seasonal", "TEMPORARY"),
    ("contract", "CONTRACT"),
)


@ScraperRegistry.register(ATSType.HIRETRUE)
class HireTrueScraper(BaseScraper):
    """Scrape one public HireTrue board."""

    ats = ATSType.HIRETRUE

    # The API answers 403 to a bare "Mozilla/5.0".
    default_headers: ClassVar[dict[str, str]] = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/143.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json",
    }

    def __init__(
        self,
        company_slug: str,
        *,
        timeout: float = 30.0,
        include_descriptions: bool = True,
        proxy: str | None = None,
        company_name: str | None = None,
    ) -> None:
        slug = company_slug.strip() if isinstance(company_slug, str) else ""
        if not _UUID_RE.fullmatch(slug):
            page = _board_page(slug)
            if page is None:
                raise ScraperError("HireTrue requires a board uuid or a board or job address")
            slug = page[0]
        super().__init__(
            slug.lower(),
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=proxy,
        )
        self.company_name = (company_name or "").strip() or None

    async def afetch(self) -> list[Job]:
        async with self.make_fetcher(follow_redirects=False) as fetch:
            response = await fetch.request("GET", BOARD_API, params={"externalId": self.company_slug})
            board = response.json() if response.text.strip() else None
            if not isinstance(board, dict) or not board.get("primaryKey"):
                raise CompanyNotFoundError(f"HireTrue ({self.company_slug}) has no board")
            if any(board.get(flag) for flag in ("internal", "permissioned", "requiresInvitation")):
                raise CompanyNotFoundError(f"HireTrue ({self.company_slug}) is not a public board")

            jobs = self._parse_jobs(
                board,
                await fetch.get_json(
                    REQUISITIONS_API, params={"jobBoardPrimaryKey": board["primaryKey"]},
                ),
            )
            if self.include_descriptions:
                await fill_missing(jobs, lambda job: self._detail(fetch, job), DETAIL_CONCURRENCY)
        return jobs

    def _parse_jobs(self, board: dict[str, Any], items: object) -> list[Job]:
        if not isinstance(items, list):
            raise ScraperError(f"HireTrue ({self.company_slug}) returned no requisition list")
        name = _text(board.get("name"))
        company = _text(board.get("companyName")) or self.company_name or name
        schools = _text(board.get("subdivisionLabel")).casefold() == "school system"
        country = _text(board.get("country")).upper()
        now = datetime.now(UTC)
        jobs: dict[str, Job] = {}
        for item in items:
            if not isinstance(item, dict):
                raise ScraperError(f"HireTrue ({self.company_slug}) returned a malformed requisition")
            job_id = _text(item.get("externalId"))
            title = " ".join(_text(item.get("title")).split())
            if not job_id or job_id in jobs or not title:
                continue
            deadline = _timestamp(item.get("closeTimestamp"))
            if deadline is not None and deadline < now:
                continue
            key = item.get("primaryKey")
            if type(key) is not int or key <= 0:
                raise ScraperError(f"HireTrue requisition {job_id} has no primary key")
            url = HttpUrl(f"{BOARD_URL}/{self.company_slug}/{job_id}")
            location = _text(item.get("location"))
            commitment = _text(item.get("positionType"))
            fields = {
                field: value
                for field in ("division", "subdivision", "thirddivision", "facility")
                if (value := _text(item.get(field)))
            }
            employer = fields.get("subdivision") if schools else None
            remote = True if "remote" in location.casefold() else None
            if location.startswith("*"):
                # A school system names the county it serves.
                location = employer or ""
            jobs[job_id] = Job(
                url=url,
                apply_url=url,
                ats_type=self.ats,
                ats_id=job_id,
                requisition_id=_text(item.get("requisitionNumber")) or None,
                title=title,
                company=employer or company,
                location=location or None,
                is_remote=remote,
                country_iso=country or None,
                posted_at=_timestamp(item.get("openTimestamp")),
                source_updated_at=_timestamp(item.get("lastPostedTimestamp")),
                application_deadline=deadline,
                commitment=commitment or None,
                employment_type=_employment_type(commitment),
                department=_text(item.get("department")) or None,
                raw={"primary_key": key, "board": name or company, **fields},
                fetched_at=now,
            )
        return list(jobs.values())

    async def _detail(self, fetch: Fetcher, job: Job) -> None:
        key = (job.raw or {}).get("primary_key")
        try:
            data = await fetch.get_json(f"{REQUISITIONS_API}/{key}")
            if isinstance(data, dict):
                self._apply_detail(job, data)
        except (ScraperError, ValueError, AssertionError):
            return

    def get_details(self, job: Job) -> Job:
        url = str(job.url)
        key = (job.raw or {}).get("primary_key")
        page = _board_page(url)
        if (
            type(key) is not int
            or key <= 0
            or not page
            or page[0] != self.company_slug
            or not _UUID_RE.fullmatch(page[1])
            or job.ats_id not in (None, page[1])
        ):
            raise DetailFetchError(
                f"HireTrue job does not identify a requisition on this board: {url}",
                status_code=None, url=url,
            )
        url = f"{REQUISITIONS_API}/{key}"
        try:
            response = detail_request(self, url, follow_redirects=False, preserve_status=True)
        except DetailFetchError:
            raise
        except Exception as exc:
            raise transport_error("HireTrue", url, exc) from exc
        if response.status_code == 400 and "expected 1, actual 0" in response.text:
            raise PostingClosedError(f"HireTrue requisition {key} is closed")
        if response.status_code != 200:
            try:
                error = response.json()
            except ValueError:
                error = None
            code = error.get("statusCode") if isinstance(error, dict) else None
            raise response_error("HireTrue", url, response, error_code=_text(code) or None)
        try:
            data = response.json()
            if not isinstance(data, dict):
                raise ValueError("Missing requisition")
            read = job.model_copy(deep=True)
            self._apply_detail(read, data)
            read.fetched_at = datetime.now(UTC)
            return read
        except Exception as exc:
            raise response_error("HireTrue", url, response) from exc

    def get_description(self, job: Job) -> str | None:
        if job.description:
            return job.description
        try:
            read = self.get_details(job)
        except (DetailFetchError, PostingClosedError):
            return None
        self._adopt_detail(job, read)
        return read.description

    def _apply_detail(self, job: Job, data: dict[str, Any]) -> None:
        lines: list[str] = []
        for i in range(1, 6):
            section = data.get(f"descriptionSection{i}")
            if not isinstance(section, str):
                continue
            # Inline images can carry several megabytes of base64.
            if text := body_text(_DATA_IMAGE.sub("", section)):
                lines.append(text)
        if lines:
            job.description = "\n".join(lines)[:25_000]

        salary = _text(data.get("salary"))
        if not salary or re.fullmatch(r"\$?0+(?:\.0+)?", salary):
            return
        job.salary_summary = salary
        job.salary_min, job.salary_max = _salary_bounds(salary)
        if job.salary_min is not None:
            job.salary_period = _PERIODS.get(_text(data.get("salaryType")))
            job.salary_currency = "USD" if "$" in salary or job.country_iso == "US" else None
        else:
            job.salary_period = job.salary_currency = None


def _salary_bounds(salary: str) -> tuple[float | None, float | None]:
    pay = salary.partition("(")[0].strip()
    # The shared parser skips short single amounts like $22/hr.
    if rate := _SHORT_RATE.fullmatch(pay):
        amount = float(rate[1]) or None
        return amount, amount
    # Grades and contract lengths can contain numbers without stating pay.
    if not re.search(r"[$£€¥]", pay) and not _BARE_PAY.fullmatch(pay):
        return None, None
    low, high = parse_salary_range(pay)
    if low is None or high is None or not math.isfinite(high) or high <= 0:
        return None, None
    return low or high, high


def _board_page(url: str) -> tuple[str, str] | None:
    try:
        page = urlparse(url)
    except ValueError:
        return None
    return _hiretrue_page(page) if page.scheme in ("http", "https") else None


def _text(value: object) -> str:
    return str(value).strip() if value is not None else ""


def _timestamp(value: object) -> datetime | None:
    ms = finite_number(value)
    if ms is None or ms <= 0:
        return None
    try:
        return datetime.fromtimestamp(ms / 1000, UTC)
    except (OSError, OverflowError, ValueError):
        return None


def _employment_type(commitment: str) -> EmploymentType | None:
    text = commitment.casefold()
    return next((kind for marker, kind in _EMPLOYMENT_TYPES if marker in text), None)

