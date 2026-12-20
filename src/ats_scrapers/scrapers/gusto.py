"""Gusto hiring boards at https://jobs.gusto.com/boards/{slug}.

A board lists its open postings, 25 a page, with their places, pay and
employment type. Each posting's page adds the text and, with a schema.org
JobPosting, dates and full places. Postings that lead to an account setup
page are left out.

The site's bot wall requires httpcloak. Its robots.txt is read first and
its crawl delay spaces requests one second apart.
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from pydantic import HttpUrl

from ats_scrapers.exceptions import (
    CompanyNotFoundError,
    DetailFetchError,
    PostingClosedError,
    ScraperError,
)
from ats_scrapers.fetch import HostPacer, cloak_request
from ats_scrapers.models import ATSType, Job, normalize_compensation_period, primary_country
from ats_scrapers.scrapers._details import (
    detail_request,
    httpcloak_response,
    response_error,
    transport_error,
)
from ats_scrapers.scrapers._htmltree import parse_html
from ats_scrapers.scrapers._job_places import US_STATE_CODES, distinct_places, job_location
from ats_scrapers.scrapers._posting_detail import fill_missing, job_posting
from ats_scrapers.scrapers._public_page import REDIRECTS
from ats_scrapers.scrapers._robots import SiteRobots, read_site
from ats_scrapers.scrapers._sitemap_postings import MAX_DESCRIPTION_LEN, fill_posting
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    import httpx

    from ats_scrapers.fetch import FetchResponse
    from ats_scrapers.models import EmploymentType, JobLocation
    from ats_scrapers.scrapers._htmltree import Node

logger = logging.getLogger(__name__)

ORIGIN = "https://jobs.gusto.com"
DETAIL_CONCURRENCY = 1
MAX_PAGES = 40
_SLUG = r"[a-z0-9]+(?:-[a-z0-9]+)*-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_POSTING = re.compile(rf"/postings/{_SLUG}")
_AMOUNT = r"\$(\d+(?:,\d{3})*(?:\.\d+)?)"
_SALARY = re.compile(rf"{_AMOUNT} - {_AMOUNT} per (hour|day|week|month|year)", re.IGNORECASE)
_EMPLOYMENT: dict[str, EmploymentType] = {
    "full time": "FULL_TIME", "part time": "PART_TIME", "contractor": "CONTRACT",
    "temporary": "TEMPORARY", "seasonal": "TEMPORARY", "intern": "INTERN", "internship": "INTERN",
}


def board_slug(value: str) -> str:
    """The lower-case slug of a Gusto board given by name or address."""
    slug = value.strip().lower() if isinstance(value, str) and value.isascii() else ""
    if slug.startswith(f"{ORIGIN}/boards/"):
        slug = slug.removeprefix(f"{ORIGIN}/boards/").removesuffix("/")
    if not re.fullmatch(_SLUG, slug):
        raise ScraperError(f"GustoScraper needs a board slug or address, got {value!r}")
    return slug


@ScraperRegistry.register(ATSType.GUSTO)
class GustoScraper(BaseScraper):
    """Scrape one public Gusto hiring board."""

    ats = ATSType.GUSTO
    fetch_engine = "cloak"

    def __init__(
        self,
        company_slug: str,
        *,
        company_name: str | None = None,
        timeout: float = 30.0,
        include_descriptions: bool = True,
        proxy: str | None = None,
        pacer: HostPacer | None = None,
    ) -> None:
        super().__init__(
            board_slug(company_slug), timeout=timeout, include_descriptions=include_descriptions, proxy=proxy,
        )
        self.company_name = " ".join((company_name or "").split()) or None
        self.pacer = pacer
        self._robots: SiteRobots | None = None

    async def _read_robots(self) -> SiteRobots:
        # httpcloak's shared session revalidates a URL it has read and gets an empty 304;
        # a fetcher without redirects sends through a fresh session.
        async with self.make_fetcher(follow_redirects=False, pacer=self.pacer) as fetch:
            robots = await read_site(fetch, ORIGIN, leading_delay=True)
        if robots.delay:
            self.pacer = self.pacer or HostPacer(1 / robots.delay)
            self.pacer.space(ORIGIN, robots.delay)
            self.pacer.hold(ORIGIN, robots.delay)
        self._robots = robots
        return robots

    async def afetch(self) -> list[Job]:
        robots = await self._read_robots()
        board = f"{ORIGIN}/boards/{self.company_slug}"
        async with self.make_fetcher(follow_redirects=False, pacer=self.pacer) as fetch:
            listed: dict[str, Job] = {}
            # A board shows 25 postings a page and links the next page while there is one.
            for number in range(1, MAX_PAGES + 1):
                url = board if number == 1 else f"{board}?page={number}"
                if not robots.allows(url):
                    raise ScraperError(f"robots.txt keeps {url} closed")
                response = await fetch.request("GET", url, handled=REDIRECTS | {404})
                if response.status_code in REDIRECTS or response.status_code == 404:
                    if number == 1:
                        raise CompanyNotFoundError(f"Gusto ({self.company_slug}) has no board")
                    raise ScraperError(f"Gusto ({self.company_slug}) page {number} answered {response.status_code}")
                for job in self._parse_board(response.text):
                    listed.setdefault(job.ats_id or "", job)
                if f'href="/boards/{self.company_slug}?page={number + 1}"' not in response.text:
                    break
            else:
                raise ScraperError(f"Gusto ({self.company_slug}) lists more than {MAX_PAGES} pages")
            jobs = list(listed.values())
            if not self.include_descriptions:
                return jobs
            closed: set[str] = set()

            async def enrich(job: Job) -> None:
                url = str(job.url)
                if not robots.allows(url):
                    raise ScraperError(f"robots.txt keeps {url} closed")
                page = await fetch.request("GET", url, handled=REDIRECTS | {404, 410})
                try:
                    _fill_detail(job, page)
                except PostingClosedError:
                    closed.add(job.global_id)

            await fill_missing(jobs, enrich, DETAIL_CONCURRENCY)
        if closed:
            logger.info("Gusto (%s) left out %d closed postings", self.company_slug, len(closed))
        return [job for job in jobs if job.global_id not in closed]

    def _parse_board(self, page: str) -> list[Job]:
        # Gusto separates places with closing br tags.
        unrecognized = ScraperError(f"Gusto ({self.company_slug}) returned an unrecognized page")
        if "/postings/" not in page and "There are no open positions currently" in page:
            return []
        # One pass over the page: the list is the first ul after the "Open Positions" heading.
        nodes = parse_html(page.replace("</br>", "<br>")).walk()
        company = self.company_name
        for heading in (node.text() for node in nodes if node.tag == "h1"):
            if heading == "Open Positions":
                break
            company = company or heading
        else:
            raise unrecognized
        listing = next((node for node in nodes if node.tag == "ul"), None)
        jobs: dict[str, Job] = {}
        for item in listing.walk() if listing is not None else ():
            if item.tag != "li" or (link := item.find("a")) is None:
                continue
            path = link.attrs.get("href", "")
            title = link.find("h3")
            if not _POSTING.fullmatch(path) or title is None or not (name := title.text()):
                continue
            job_id = path[-36:]
            url = HttpUrl(f"{ORIGIN}{path}")
            job = Job(
                url=url, apply_url=url, title=name, company=company or self.company_slug,
                ats_type=self.ats, ats_id=job_id, fetched_at=datetime.now(UTC),
            )
            paragraphs = [node for node in link.walk() if node.tag == "p"]
            if paragraphs:
                _fill_places(job, paragraphs[0].lines().splitlines())
            if len(paragraphs) > 1:
                salary, _, kind = paragraphs[1].text().rpartition("·")
                job.employment_type = _EMPLOYMENT.get(kind.strip().lower())
                _fill_salary(job, salary.strip())
            jobs.setdefault(job_id, job)
        if not jobs and "/postings/" in page:
            raise unrecognized
        return list(jobs.values())

    def get_description(self, job: Job) -> str | None:
        if not job.description:
            try:
                read = self.get_details(job)
            except (DetailFetchError, PostingClosedError):
                return None
            self._adopt_detail(job, read)
            job.description = read.description
        return job.description

    def get_details(self, job: Job) -> Job:
        """Read one posting into a copy of the listed job."""
        url = str(job.url)
        if not _POSTING.fullmatch(url.removeprefix(ORIGIN)) or job.ats_id not in (None, url[-36:]):
            raise DetailFetchError(f"Invalid Gusto posting URL: {url}", status_code=None, url=url)
        try:
            robots = self._robots or self._run_sync(self._read_robots())
            if not robots.allows(url):
                raise DetailFetchError(f"robots.txt keeps {url} closed", status_code=None, url=url)
            if self.pacer:
                self.pacer.wait_sync(url)
            response = detail_request(
                self, url, follow_redirects=False, preserve_status=True,
                send=self._cloak_detail if self.transport is None and self.fetch_engine == "cloak" else None,
            )
        except DetailFetchError:
            raise
        except Exception as exc:
            raise transport_error("Gusto", url, exc) from exc
        read = job.model_copy(deep=True)
        _fill_detail(read, response)
        read.fetched_at = datetime.now(UTC)
        return read

    def _cloak_detail(
        self, request: httpx.Request, proxy: str | None, follow_redirects: bool,
    ) -> httpx.Response:
        answer = cloak_request(
            "GET", str(request.url), proxy, headers=dict(request.headers), timeout=self.timeout,
            follow_redirects=follow_redirects, retry=0,
        )
        return httpcloak_response("Gusto", request, answer)


def _fill_salary(job: Job, text: str) -> None:
    job.salary_summary = text or None
    if match := _SALARY.fullmatch(text):
        job.salary_min = float(match[1].replace(",", ""))
        job.salary_max = float(match[2].replace(",", ""))
        job.salary_currency = "USD"
        job.salary_period = normalize_compensation_period(match[3])


def _place(label: str) -> JobLocation | None:
    city, _, region = label.rpartition(", ")
    if not city:
        return job_location(label)
    country = "US" if region in US_STATE_CODES else None
    return job_location(label, city=city, region=region, country_code=country)


def _fill_places(job: Job, labels: list[str]) -> None:
    if any(label.lower() == "remote" for label in labels):
        job.is_remote = True
    if not job.locations and (places := distinct_places(_place(label) for label in labels)):
        job.locations = places
        job.country_iso = primary_country(places)
        job.location = "; ".join(place.label for place in places)


def _fill_detail(job: Job, response: FetchResponse | httpx.Response) -> None:
    url = str(job.url)
    if response.status_code in (404, 410):
        raise PostingClosedError(f"Gusto posting {url} is gone ({response.status_code})")
    if response.status_code != 200:
        raise response_error("Gusto", url, response)
    tree = parse_html(response.text)
    if any(node.tag == "div" and "finishSetup" in node.classes for node in tree.walk()):
        raise PostingClosedError(f"Gusto posting {url} is still being set up")
    if posting := job_posting(response.text):
        try:
            _fill_schema(job, posting)
        except (AttributeError, TypeError, ValueError) as exc:
            raise response_error("Gusto", url, response, reason="a malformed posting") from exc
    elif not _fill_html(job, tree):
        raise response_error("Gusto", url, response, reason="a page without the posting")


def _fill_schema(job: Job, posting: dict[str, Any]) -> None:
    read = job.model_copy()
    fill_posting(read, posting, job.company)
    for field in (
        "description", "posted_at", "application_deadline", "location", "locations", "country_iso",
        "is_remote", "employment_type",
    ):
        if (value := getattr(read, field)) is not None:
            setattr(job, field, value)
    if read.salary_min is not None or read.salary_max is not None:
        job.salary_min, job.salary_max = read.salary_min, read.salary_max
        job.salary_currency = read.salary_currency
        job.salary_period = read.salary_period
        job.salary_summary = None
        job.compensation_components = None


def _fill_html(job: Job, tree: Node) -> bool:
    heading = tree.find("h1")
    if heading is None:
        return False
    spans = [node.text() for node in heading.walk() if node.tag == "span"]
    if len(spans) >= 3:
        *places, kind = [part.strip() for part in spans[2].split("·")]
        _fill_places(job, places)
        job.employment_type = job.employment_type or _EMPLOYMENT.get(kind.lower())
    summary = description = ""
    in_description = False
    for node in tree.walk():
        if node.tag == "h3":
            in_description = node.text() == "Description"
        elif node.tag == "div" and "text-gray-800" in node.classes and "text-xl" in node.classes:
            summary = node.lines()
        elif in_description and (node.attrs.get("data-controller") == "rich-text" or "rich-text-container" in node.classes):
            description = node.lines()
            break
    job.description = (description or summary)[:MAX_DESCRIPTION_LEN] or None
    return job.description is not None
