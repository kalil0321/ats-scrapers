"""ApplicantStack job boards.

A board is named by the first part of its address, as in
``https://kckcc.applicantstack.com/x/openings``. The openings table lists
up to 100 jobs per page. Each employer chooses the columns beside the
title, among them the location, department, type of work, pay and date.

Each job's page gives its description, employer, posting time and postal
address. On some boards it carries no schema.org data and gives only the
description. The board's robots.txt is read first. Its crawl delay, usually
five seconds, spaces the requests for both the list and the job pages.

``known`` holds jobs read before, by job page address, as the scraper read
them. A job whose listing row, board name included, is the one stored with
it is taken from it without reading its page. A changed row, or a stored job
without its description, is read again and stored. Give a store that forgets
entries after a while, so every page is still read again now and then.
"""

from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, ClassVar
from urllib.parse import urlsplit

from pydantic import HttpUrl

from ats_scrapers.exceptions import CompanyNotFoundError, ScraperError
from ats_scrapers.fetch import HostPacer
from ats_scrapers.models import ATSType, EmploymentType, Job
from ats_scrapers.scrapers._htmltree import collapse, parse_html
from ats_scrapers.scrapers._posting_detail import fill_missing, job_posting
from ats_scrapers.scrapers._public_page import REDIRECTS
from ats_scrapers.scrapers._robots import read_site
from ats_scrapers.scrapers._sitemap_postings import clean, fill_posting
from ats_scrapers.scrapers._slug import require_host_label, require_http_url
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from collections.abc import MutableMapping

    from ats_scrapers.fetch import Fetcher
    from ats_scrapers.scrapers._htmltree import Node

DETAIL_CONCURRENCY = 2
MAX_PAGES = 60

_SUFFIX = ".applicantstack.com"
_JOB_PATH = re.compile(r"/x/detail/([a-z0-9]+)")
_TOTAL = re.compile(r"Showing\s+[\d,]+\s*-\s*[\d,]+\s+of\s+([\d,]+)", re.IGNORECASE)
_TYPES = ("type", "job type", "full-time/part-time", "job status", "status")


@ScraperRegistry.register(ATSType.APPLICANTSTACK)
class ApplicantStackScraper(BaseScraper):
    """Scrape one public ApplicantStack job board."""

    ats = ATSType.APPLICANTSTACK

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
        known: MutableMapping[str, Job] | None = None,
    ) -> None:
        super().__init__(
            company_slug,
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=proxy,
        )
        slug = company_slug.strip()
        if "://" in slug:
            address = urlsplit(require_http_url(slug, provider="ApplicantStackScraper"))
            host = address.hostname or ""
            if address.scheme != "https" or not host.endswith(_SUFFIX):
                raise ScraperError(f"Invalid ApplicantStack board address {slug!r}")
            slug = host.removesuffix(_SUFFIX)
        label = require_host_label(slug, provider="ApplicantStackScraper").lower()
        if label in {"www", "www2", "public"}:
            raise ScraperError("ApplicantStack requires a board's own address")
        self.company_slug = label
        self.host = f"{label}{_SUFFIX}"
        self.origin = f"https://{self.host}"
        self.list_url = f"{self.origin}/x/openings"
        self.company_name = (company_name or "").strip() or None
        self.known = known
        # Each listed job's row, by job page address, as stored with the job.
        self._rows: dict[str, str] = {}

    async def afetch(self) -> list[Job]:
        async with self.make_fetcher(follow_redirects=False) as fetch:
            await self._read_robots(fetch)
            jobs = await self._openings(fetch)
            if self.include_descriptions:
                jobs = [self._stored(job) for job in jobs]
                await fill_missing(jobs, lambda job: self._detail(fetch, job), DETAIL_CONCURRENCY)
        return jobs

    def _stored(self, job: Job) -> Job:
        url = str(job.url)
        stored = self.known.get(url) if self.known is not None else None
        if stored is None or not stored.description or str(stored.url) != url:
            return job
        raw = dict(stored.raw or {})
        if raw.pop("listed", None) != self._rows.get(url):
            return job
        reused = stored.model_copy(deep=True)
        reused.raw = raw or None
        reused.fetched_at = datetime.now(UTC)
        return reused

    def get_description(self, job: Job) -> str | None:
        if job.description:
            return job.description

        async def run() -> str | None:
            async with self.make_fetcher(follow_redirects=False) as fetch:
                await self._read_robots(fetch)
                await self._detail(fetch, job)
            return job.description

        return self._run_sync(run())

    async def _read_robots(self, fetch: Fetcher) -> None:
        self._robots = await read_site(fetch, self.origin, raise_unanswered=True)
        if not self._robots.allows(self.list_url):
            raise ScraperError(f"ApplicantStack ({self.host}): robots.txt keeps {self.list_url} closed")
        if delay := self._robots.delay:
            fetch.pacer = HostPacer(1 / delay)
            fetch.pacer.hold(self.origin, delay)

    async def _openings(self, fetch: Fetcher) -> list[Job]:
        jobs: dict[str, Job] = {}
        tree = await self._page(fetch, self.list_url)
        company = self.company_name or _company(tree) or self.host
        total = _total(tree)
        for page in range(1, MAX_PAGES + 1):
            if page > 1:
                tree = await self._page(fetch, f"{self.list_url}?pge={page}")
            before = len(jobs)
            self._add_rows(tree, company, jobs)
            if total is None or len(jobs) >= total or len(jobs) == before:
                break
        if total is not None and len(jobs) < total:
            raise ScraperError(f"ApplicantStack ({self.host}) returned {len(jobs)} of {total} announced rows")
        return list(jobs.values())

    async def _page(self, fetch: Fetcher, url: str) -> Node:
        if not self._robots.allows(url):
            raise ScraperError(f"ApplicantStack ({self.host}): robots.txt keeps {url} closed")
        response = await fetch.request("GET", url, handled=REDIRECTS)
        if response.status_code in REDIRECTS:
            raise CompanyNotFoundError(f"ApplicantStack ({self.host}) has no openings page")
        return parse_html(response.text)

    def _add_rows(self, tree: Node, company: str, jobs: dict[str, Job]) -> None:
        table = next(
            (n for n in tree.walk() if n.tag == "table" and n.attrs.get("id") == "data-table"),
            None,
        )
        if table is None:
            raise ScraperError(f"ApplicantStack ({self.host}) returned an unrecognized page")
        headers = [n.text().strip(" ▴▾").casefold() for n in table.walk() if n.tag == "th"]
        for row in table.walk():
            if row.tag != "tr":
                continue
            cells = [n for n in row.walk() if n.tag == "td"]
            if not cells:
                continue
            link = cells[0].find("a")
            if link is None:
                continue
            # Links name the host in the employer's own case (ClearTalk) and
            # carry the page number (?pge=2) past the first page.
            href = urlsplit(link.attrs.get("href", ""))
            match = _JOB_PATH.fullmatch(href.path)
            title = link.text()
            if (href.hostname or "") != self.host or not match or not title or match[1] in jobs:
                continue
            fields = {
                key: value for key, cell in zip(headers[1:], cells[1:], strict=False)
                if (value := cell.text())
            }
            job_id = match[1]
            url = HttpUrl(f"{self.origin}{href.path}")
            self._rows[str(url)] = hashlib.sha1(
                "\x1f".join([company, title, *(f"{k}\x1e{v}" for k, v in fields.items())]).encode(),
            ).hexdigest()
            location = _first(fields, "location", "locations", "job location", "address")
            if not location:
                location = ", ".join(fields[k] for k in ("city", "state", "country") if k in fields)
            jobs[job_id] = Job(
                url=url,
                apply_url=url,
                title=title,
                company=company,
                ats_type=self.ats,
                ats_id=job_id,
                location=location or None,
                department=_first(
                    fields, "department", "division", "division/section", "job function", "group",
                ),
                employment_type=_employment_type(fields),
                salary_summary=next((v for k, v in fields.items() if "salary" in k or "pay" in k), None),
                posted_at=_date(_first(fields, "posting", "job posting start date", "date posted")),
                fetched_at=datetime.now(UTC),
            )

    async def _detail(self, fetch: Fetcher, job: Job) -> None:
        url = str(job.url)
        if not url.startswith(f"{self.origin}/x/detail/") or not self._robots.allows(url):
            return
        response = await fetch.request("GET", url, handled=REDIRECTS | {404, 410})
        if response.status_code != 200:
            return
        posting = job_posting(response.text)
        if posting:
            self._fill(job, posting)
        else:
            job.description = _page_text(response.text) or job.description
        if self.known is not None and job.description and (row := self._rows.get(url)):
            stored = job.model_copy(deep=True)
            stored.raw = {**(stored.raw or {}), "listed": row}
            self.known[url] = stored

    def _fill(self, job: Job, posting: dict[str, Any]) -> None:
        # A job page can give the full description with a null title.
        title = posting.get("title")
        if not isinstance(title, str) or not clean(title):
            posting["title"] = job.title
        listed = job.model_copy()
        organization = posting.get("hiringOrganization")
        name = organization.get("name") if isinstance(organization, dict) else None
        detail_company = clean(name) if isinstance(name, str) else None
        fill_posting(job, posting, self.company_name or detail_company or listed.company)
        job.employment_type = job.employment_type or listed.employment_type
        job.department = job.department or listed.department
        job.salary_summary = job.salary_summary or listed.salary_summary
        job.posted_at = job.posted_at or listed.posted_at
        job.location = job.location or listed.location
        place = posting.get("jobLocation")
        address = place.get("address") if isinstance(place, dict) else None
        postal = address.get("postalCode") if isinstance(address, dict) else None
        if isinstance(postal, str) and postal.strip():
            job.raw = {**(job.raw or {}), "postal_code": postal.strip()}


def _page_text(page: str) -> str | None:
    """The description a job page shows."""
    shown = next((n for n in parse_html(page).walk() if "listing_description" in n.classes), None)
    return shown.lines()[:25_000] or None if shown is not None else None


def _company(tree: Node) -> str | None:
    for node in tree.walk():
        if node.tag == "meta" and node.attrs.get("property") == "og:title":
            name = collapse(node.attrs.get("content", "")).rpartition(" - ")[0]
            if name:
                return name
    title = tree.find("title")
    if title is None:
        return None
    return title.text().partition(" - ")[2] or None


def _total(tree: Node) -> int | None:
    for node in tree.walk():
        if "tablepager" in node.classes and (match := _TOTAL.search(node.text())):
            return int(match[1].replace(",", ""))
    return None


def _first(fields: dict[str, str], *keys: str) -> str | None:
    return next((fields[key] for key in keys if key in fields), None)


def _employment_type(fields: dict[str, str]) -> EmploymentType | None:
    for key in _TYPES:
        text = fields.get(key, "").casefold()
        if "full" in text and "time" in text:
            return "FULL_TIME"
        if "part" in text and "time" in text:
            return "PART_TIME"
        if "temporary" in text or "seasonal" in text:
            return "TEMPORARY"
        if "contract" in text:
            return "CONTRACT"
        if "intern" in text:
            return "INTERN"
    return None


def _date(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.strptime(value, "%m/%d/%Y").replace(tzinfo=UTC)
    except ValueError:
        return None
