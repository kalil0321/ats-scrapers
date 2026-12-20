"""Recruiterflow careers pages at ``https://recruiterflow.com/{slug}/jobs``.

The board embeds every open job in ``window.jobsList`` and names the company
in a meta tag. Each job page carries a schema.org JobPosting in JSON-LD.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, ClassVar

from pydantic import HttpUrl

from ats_scrapers.exceptions import (
    CompanyNotFoundError,
    DetailFetchError,
    PostingClosedError,
    ScraperError,
)
from ats_scrapers.models import ATSType, EmploymentType, Job
from ats_scrapers.scrapers._details import detail_request, response_error, transport_error
from ats_scrapers.scrapers._htmltree import collapse, parse_html
from ats_scrapers.scrapers._job_places import label_country, workplace_type
from ats_scrapers.scrapers._posting_detail import fill_missing, job_posting
from ats_scrapers.scrapers._public_page import REDIRECTS
from ats_scrapers.scrapers._sitemap_postings import fill_posting, moment
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from collections.abc import Iterator

    import httpx

    from ats_scrapers.fetch import Fetcher, FetchResponse

DETAIL_CONCURRENCY = 4

# Some accounts are named after a domain ("apttalent.co.uk").
_SLUG = r"[A-Za-z0-9_-][A-Za-z0-9_.-]*"
_PAGE = re.compile(
    rf"(?i:https://(?:www\.)?recruiterflow\.com)/(?P<slug>{_SLUG})/jobs"
    r"(?P<path>/[^?#]*)?(?:[?#].*)?"
)
_JOBS_LIST = re.compile(r"\bwindow\.jobsList\s*=\s*(?=\{)")
_DETAIL_HANDLED = frozenset(range(300, 600))
_EMPLOYMENT: dict[str, EmploymentType] = {
    "full": "FULL_TIME", "part": "PART_TIME", "contract": "CONTRACT",
    "freelance": "CONTRACT", "intern": "INTERN", "temp": "TEMPORARY",
}


@ScraperRegistry.register(ATSType.RECRUITERFLOW)
class RecruiterflowScraper(BaseScraper):
    """Scrape one public Recruiterflow job board."""

    ats = ATSType.RECRUITERFLOW

    default_headers: ClassVar[dict[str, str]] = {
        "User-Agent": "Mozilla/5.0",
        "Accept": "text/html,application/xhtml+xml",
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
        slug = company_slug.strip()
        if page := _PAGE.fullmatch(slug):
            slug = page["slug"]
        elif not re.fullmatch(_SLUG, slug):
            raise ScraperError(f"Invalid Recruiterflow board: {company_slug!r}")
        super().__init__(
            slug.lower(),
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=proxy,
        )
        self.company_name = (company_name or "").strip() or None
        self.board_url = f"https://recruiterflow.com/{self.company_slug}/jobs"

    async def afetch(self) -> list[Job]:
        async with self.make_fetcher(follow_redirects=False) as fetch:
            response = await fetch.request("GET", self.board_url, handled=REDIRECTS)
            if response.status_code in REDIRECTS:
                raise CompanyNotFoundError(f"Recruiterflow ({self.company_slug}) has no board")
            jobs = self._parse_board(response.text)
            if self.include_descriptions:
                await fill_missing(jobs, lambda job: self._detail(fetch, job), DETAIL_CONCURRENCY)
        return jobs

    def _parse_board(self, page: str) -> list[Job]:
        match = _JOBS_LIST.search(page)
        if not match:
            raise ScraperError(f"Recruiterflow ({self.company_slug}) returned an unrecognized page")
        try:
            groups, _ = json.JSONDecoder().raw_decode(page, match.end())
        except (ValueError, RecursionError) as exc:
            raise ScraperError(f"Recruiterflow ({self.company_slug}) returned an invalid jobsList") from exc
        company = _company(page) or self.company_name or self.company_slug
        jobs: dict[str, Job] = {}
        for item, department in _entries(groups):
            job_id = str(item.get("job_id", "")).strip()
            if not re.fullmatch(r"[0-9]+", job_id):
                continue
            if job_id not in jobs:
                title = collapse(_text(item.get("job_name")))
                if not title:
                    continue
                jobs[job_id] = self._job(item, job_id, title, company)
            if department:
                jobs[job_id].department = department
        return list(jobs.values())

    def _job(self, item: dict[str, Any], job_id: str, title: str, company: str) -> Job:
        url = HttpUrl(f"{self.board_url}/{job_id}")
        location = collapse(_text(item.get("details")))
        remote = location.casefold() == "remote"
        mode = workplace_type(item.get("remote_type"))
        commitment = _text(item.get("employment_type"))
        kind = commitment.casefold()
        return Job(
            url=url,
            apply_url=url,
            ats_type=self.ats,
            ats_id=job_id,
            title=title,
            company=company,
            location=None if remote else location or None,
            country_iso=label_country(location),
            is_remote=True if remote or mode == "remote" else None,
            workplace_type=mode,
            commitment=commitment or None,
            employment_type=next((value for key, value in _EMPLOYMENT.items() if key in kind), None),
            posted_at=moment(item.get("last_opened")),
            fetched_at=datetime.now(UTC),
        )

    async def _detail(self, fetch: Fetcher, job: Job) -> None:
        url = str(job.url)
        try:
            response = await fetch.request("GET", url, handled=_DETAIL_HANDLED)
            _apply_detail(job, url, response)
        except ScraperError:
            return

    def get_details(self, job: Job) -> Job:
        """Read one job page once and return a filled copy of its listing."""
        url = str(job.url)
        page = _PAGE.fullmatch(url)
        path = re.fullmatch(r"/([0-9]+)/?", page["path"] or "") if page else None
        if (
            not page or page["slug"].lower() != self.company_slug
            or not path or job.ats_id not in (None, path[1])
        ):
            raise DetailFetchError(
                f"Recruiterflow URL does not name this job on {self.board_url}: {url}",
                status_code=None, url=url,
            )
        url = f"{self.board_url}/{path[1]}"
        try:
            response = detail_request(self, url, follow_redirects=False, preserve_status=True)
        except DetailFetchError:
            raise
        except Exception as exc:
            raise transport_error("Recruiterflow", url, exc) from exc
        read = job.model_copy(deep=True)
        _apply_detail(read, url, response)
        return read

    def get_description(self, job: Job) -> str | None:
        if job.description:
            return job.description
        try:
            read = self.get_details(job)
        except (DetailFetchError, PostingClosedError):
            return None
        self._adopt_detail(job, read)
        return read.description


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _company(page: str) -> str | None:
    fallback = None
    for node in parse_html(page).walk():
        if node.tag != "meta":
            continue
        key = node.attrs.get("name") or node.attrs.get("property")
        content = node.attrs.get("content", "").strip()
        if key == "twitter:data2" and content:
            return content
        if key == "og:description" and (match := re.match(r"(.+?)\s+is hiring\b", content, re.IGNORECASE)):
            fallback = match[1].strip()
    return fallback


def _entries(groups: dict[str, Any]) -> Iterator[tuple[dict[str, Any], str | None]]:
    for name, buckets in groups.items():
        if not isinstance(buckets, list):
            continue
        for bucket in buckets:
            if not isinstance(bucket, list) or len(bucket) != 2 or not isinstance(bucket[1], list):
                continue
            label, items = bucket
            department = _text(label) if name == "department" else None
            for item in items:
                if isinstance(item, dict):
                    yield item, department


def _apply_detail(job: Job, url: str, response: FetchResponse | httpx.Response) -> None:
    if response.status_code == 404:
        raise PostingClosedError(f"Recruiterflow posting {url} is closed")
    if response.status_code != 200:
        raise response_error("Recruiterflow", url, response)
    try:
        posting = job_posting(response.text)
        if not posting:
            raise response_error("Recruiterflow", url, response, reason="a page without a JobPosting")
        # The page can name a different brand and gives only the day the job opened.
        detail = job.model_copy()
        fill_posting(detail, posting, job.company)
    except (TypeError, ValueError, OverflowError, RecursionError) as exc:
        raise response_error("Recruiterflow", url, response, reason="a malformed JobPosting") from exc
    job.description = detail.description
    job.salary_min = detail.salary_min
    job.salary_max = detail.salary_max
    job.salary_currency = detail.salary_currency
    job.salary_period = detail.salary_period
    if detail.locations:
        job.locations = detail.locations
        job.country_iso = detail.country_iso or job.country_iso
    if job.employment_type is None:
        job.employment_type = detail.employment_type
