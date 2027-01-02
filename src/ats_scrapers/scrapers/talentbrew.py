"""Radancy TalentBrew career sites.

TalentBrew is the career-site product large employers put in front of
their ATS, on their own domain (``jobs.citi.com``,
``careers.unitedhealthgroup.com``, ``jobs.aus.com``). Every site exposes
the same two public resources:

1. A search endpoint that returns the result list as an HTML fragment
   wrapped in JSON::

       GET https://{host}/search-jobs/results?CurrentPage=N&RecordsPerPage=500&...

   The fragment carries ``data-total-results`` / ``data-total-pages``
   and one ``<a href="/job/{city}/{title}/{org}/{id}" data-job-id>``
   per posting. The endpoint only answers with the full parameter set
   the site's own search form sends, so the scraper sends it too.

2. A detail page per posting with a schema.org ``JobPosting`` JSON-LD
   block: description, posting date, employer, structured address,
   employment type and the ATS requisition id. Some sites leave the
   block out; their pages still show the description in an
   ``ats-description`` element.

A search stops returning rows after 10,000 postings in whatever order
it is sorted, so a site above that size is read twice, newest postings
first and then oldest first, until the two walks meet: up to 20,000
postings. Above that a warning is logged with the announced total.
Coverage is measured on distinct postings: the scraper fails closed
when a page repeats postings its walk already read without adding a
new one, or when the walks collect far fewer distinct postings than
the site announced (the announced total counts a posting once per
location, so a complete walk can be somewhat short).

The result list only carries title, location and link. Everything else
(description, posting date, country, employment type, requisition id)
comes from the detail page, so the pipeline reads the detail page of
every posting on every run rather than deferring descriptions to the
cache, which would keep the description and lose the other fields.

Most sites disallow ``/search-jobs/`` to every agent in robots.txt, which
is read at the start of each read. Such a site is listed from its sitemap
instead: one ``urlset`` naming every posting page, and the site's location
pages. The sitemap names no titles, so every posting page is read, with or
without ``include_descriptions``; its JobPosting block gives the title and
place, else the ``job-tbcn-job-title`` and ``gtm_tbcn_location`` meta tags
every TalentBrew page carries. With ``read_postings=False`` no posting page is
read: a title then comes from the posting's link, until ``get_details`` reads
the page. Some sites cut their sitemap at a round number
of postings (500, 10,000), and a sitemap can be hours old. When the page 1 of a
country location page announces more postings than the sitemap names, the
country pages are walked, 15 postings a page (a country past the 10,000 cap
through its regions), and their postings join the sitemap's. A walk costs a
page per 15 postings, and on a large site each page carries a filter list of
megabytes, so a site whose sitemap is complete is not walked. A path
robots.txt keeps closed is never asked for, and its ``Crawl-delay`` spaces
every request, each try through any address included.

A removed posting's page answers 404 with the site's "job not found" page,
whose ``career-site-page-type`` meta says ``JobNotFound``.

``company_slug`` is the career-site host or URL.
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import math
import re
from collections import defaultdict
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, ClassVar
from urllib.parse import unquote, urlparse, urlsplit

import httpx

from ats_scrapers.exceptions import DetailFetchError, PostingClosedError, ScraperError
from ats_scrapers.fetch import HostPacer
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers._details import detail_request, response_error, transport_error
from ats_scrapers.scrapers._htmltree import Node, parse_html
from ats_scrapers.scrapers._robots import SiteRobots, read_site
from ats_scrapers.scrapers._sitemap_postings import sitemap_children, sitemap_entries
from ats_scrapers.scrapers._slug import require_http_url
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from bs4 import BeautifulSoup, Tag

    from ats_scrapers.fetch import Fetcher, FetchResponse

logger = logging.getLogger(__name__)

PAGE_SIZE = 500
RESULT_CAP = 10_000  # a search returns no rows past this many postings
# The two ends of the posting-date order, for sites above RESULT_CAP.
_NEWEST_FIRST = {"SortCriteria": "1", "SortDirection": "1"}
_OLDEST_FIRST = {"SortCriteria": "1", "SortDirection": "0"}
# The announced total counts a posting once per location while the list
# shows it once, so a complete walk can hold fewer rows than announced.
MIN_COVERAGE = 0.6
DETAIL_CONCURRENCY = 4
MAX_DESCRIPTION_LEN = 25_000
# Share of the sitemap's posting pages that may fail to read before the read fails.
MAX_UNREAD_SHARE = 0.02
# Sitemaps an index may point to.
MAX_SITEMAPS = 50

# The parameter set the site's own search form sends. The endpoint
# answers with an empty shell when the module names are missing.
_SEARCH_PARAMS = {
    "ActiveFacetID": "0",
    "RecordsPerPage": str(PAGE_SIZE),
    "Distance": "50",
    "RadiusUnitType": "0",
    "Keywords": "",
    "Location": "",
    "ShowRadius": "False",
    "IsPagination": "False",
    "CustomFacetName": "",
    "FacetTerm": "",
    "FacetType": "0",
    "SearchResultsModuleName": "Search Results",
    "SearchFiltersModuleName": "Search Filters",
    "SortCriteria": "0",
    "SortDirection": "0",
    "SearchType": "5",
    "PostalCode": "",
    "ResultsType": "0",
}

_HOST_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+$")
# Some sites prefix the path with a locale: /en/job/..., /fr-fr/job/...
# A site in another language names the segment in that language
# (/emploi/..., /fr/emploi/...); the link's data-job-id says it is a posting.
_JOB_PATH_RE = re.compile(
    r"^(?:/[a-z]{2}(?:-[a-z]{2})?)?/[^/?#]+/[^?#]+/\d+/(\d+)/?$", re.IGNORECASE
)
# A posting page in a sitemap: /{job}/{city}/{title}/{org}/{id}. Location,
# category and business pages end in a one-digit facet type instead of an id.
_SITEMAP_POSTING_RE = re.compile(
    r"^(?:/[a-z]{2}(?:-[a-z]{2})?)?/[^/?#]+/[^/?#]+/[^/?#]+/\d+/(\d{5,})/?$", re.IGNORECASE
)
# Location pages: /location/{name}-jobs/{org}/{geonames path}/{facet type},
# type 2 a country, type 3 a region under it.
_COUNTRY_PAGE_RE = re.compile(r"^(?:/[a-z]{2}(?:-[a-z]{2})?)?/location/[^/]+/\d+/(\d+)/2/?$", re.IGNORECASE)
_REGION_PAGE_RE = re.compile(r"^(?:/[a-z]{2}(?:-[a-z]{2})?)?/location/[^/]+/\d+/(\d+)-\d+/3/?$", re.IGNORECASE)
# The part of a result card that holds its title, on sites whose cards have no
# heading, and the requisition number some of them print inside it.
_CARD_TITLE_RE = re.compile(r"(?:^|[-_])(?:job-?)?title$", re.IGNORECASE)
_CARD_ID_RE = re.compile(r"^job-?id$", re.IGNORECASE)
_META_RE = re.compile(r"<meta\b[^>]*>", re.IGNORECASE)
_SECTION_TAG_RE = re.compile(r"<(/?)section\b[^>]*>", re.IGNORECASE)
_NOT_FOUND_RE = re.compile(
    r"<meta[^>]+name=[\"']career-site-page-type[\"'][^>]+content=[\"']JobNotFound[\"']",
    re.IGNORECASE,
)
_TAG_OPEN_RE = re.compile(r"<(meta|section)\b([^>]*)>", re.IGNORECASE)
_JOB_ID_META_RE = re.compile(
    r"name=[\"'](?:search-analytics-currentJobId|gtm_jobid)[\"']", re.IGNORECASE
)
_JOB_SECTION_RE = re.compile(r"class=[\"'][^\"']*\bjob-description\b", re.IGNORECASE)
_LD_JSON_RE = re.compile(
    r"<script[^>]+type=[\"']application/ld\+json[\"'][^>]*>(.*?)</script>",
    re.IGNORECASE | re.DOTALL,
)
_BLOCK_TAG_RE = re.compile(
    r"<\s*(?:br|/p|/div|/h[1-6]|/tr|/ul|/ol)\s*/?\s*>", re.IGNORECASE,
)
_LI_OPEN_RE = re.compile(r"<\s*li[^>]*>", re.IGNORECASE)
_TAG_RE = re.compile(r"<[^>]+>")
_CONTROL_TAGS = frozenset({"button", "form", "input", "select", "svg", "textarea"})
_INLINE_WS_RE = re.compile(r"[ \t\r\f\v\xa0]+")
_BLANK_LINES_RE = re.compile(r"\n\s*\n\s*\n+")

# What reading a posting page in the sitemap can give besides the posting.
_GONE = "gone"
_UNREAD = "unread"

_EMPLOYMENT_TYPES = {
    "full time": "FULL_TIME", "full-time": "FULL_TIME", "full_time": "FULL_TIME",
    "part time": "PART_TIME", "part-time": "PART_TIME", "part_time": "PART_TIME",
    "contractor": "CONTRACT", "contract": "CONTRACT",
    "temporary": "TEMPORARY", "seasonal": "TEMPORARY",
    "intern": "INTERN", "internship": "INTERN",
}


@ScraperRegistry.register(ATSType.TALENTBREW)
class TalentBrewScraper(BaseScraper):
    """All public postings of one Radancy TalentBrew career site."""

    ats = ATSType.TALENTBREW
    default_headers: ClassVar[dict[str, str]] = {
        "User-Agent": "Mozilla/5.0 (compatible; ats-scrapers/1.0)",
        "Accept": "application/json, text/html;q=0.9",
        "X-Requested-With": "XMLHttpRequest",
    }

    def __init__(
        self,
        company_slug: str,
        *,
        company_name: str | None = None,
        timeout: float = 30.0,
        include_descriptions: bool = True,
        proxy: str | None = None,
        read_postings: bool = True,
    ) -> None:
        """``read_postings=False``: a site listed from its sitemap gives its
        postings without reading their pages, for a caller that reads each
        with :meth:`get_details`."""
        super().__init__(
            company_slug,
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=proxy,
        )
        self.host = _normalize_host(company_slug)
        self.base_url = f"https://{self.host}"
        self.read_postings = read_postings
        self.company_name = (
            company_name.strip()
            if isinstance(company_name, str) and company_name.strip()
            else None
        )
        self._robots = SiteRobots([])
        # Requests of the last read, robots.txt included.
        self.requests = 0

    async def afetch(self) -> list[Job]:
        async with self.make_fetcher() as fetch:
            self.requests = 1
            self._robots = await read_site(fetch, self.base_url)
            if self._robots.delay:
                fetch.pacer = HostPacer(1 / self._robots.delay)
                # The robots.txt request was the first of the read.
                fetch.pacer.hold(self.base_url, self._robots.delay)
            first = str(httpx.URL(f"{self.base_url}/search-jobs/results", params=_search_params(1)))
            if self._robots.allows(first):
                jobs = await self._search(fetch)
            else:
                jobs = await self._from_sitemap(fetch)
        logger.info("TalentBrew (%s) read %d postings in %d requests", self.host, len(jobs), self.requests)
        return jobs

    async def _search(self, fetch: Fetcher) -> list[Job]:
        """Every posting through the site's search, details from each page."""
        jobs: dict[str, Job] = {}
        sort_works = True
        fragment = await self._page(fetch, 1)
        total, pages = _totals(fragment)
        if total == 0:
            return []
        if total <= RESULT_CAP:
            walked: set[str] = set()
            self._absorb(fragment, jobs, walked)
            await self._walk(fetch, jobs, pages, walked=walked, start=2)
            expected = total
        else:
            await self._walk(fetch, jobs, pages, sort=_NEWEST_FIRST)
            newest = len(jobs)
            await self._walk(fetch, jobs, pages, sort=_OLDEST_FIRST)
            # A site that ignores the sort lists the same window twice.
            sort_works = len(jobs) > newest
            expected = min(total, (2 if sort_works else 1) * RESULT_CAP)

        # Distinct postings, not rows: a repeated page must not count.
        if len(jobs) < math.ceil(expected * MIN_COVERAGE):
            raise ScraperError(
                f"TalentBrew ({self.host}) returned {len(jobs)} of "
                f"{expected} expected postings"
            )
        if total > RESULT_CAP and (total > 2 * RESULT_CAP or not sort_works):
            logger.warning(
                "TalentBrew (%s) announces %d postings; a search stops "
                "at %d %s, so %d were read",
                self.host, total, RESULT_CAP,
                "in each sort order" if sort_works else "and the site ignores the sort",
                len(jobs),
            )
        if not self.include_descriptions:
            return list(jobs.values())

        semaphore = asyncio.Semaphore(DETAIL_CONCURRENCY)
        await asyncio.gather(
            *(self._enrich(fetch, semaphore, job) for job in jobs.values())
        )
        return list(jobs.values())

    async def _from_sitemap(self, fetch: Fetcher) -> list[Job]:
        """Every posting the sitemap names, joined by the country pages' when
        the sitemap falls short, each read from its own page."""
        postings, countries, regions = await self._sitemap(fetch)
        rows = await self._locations(fetch, set(postings), countries, regions)
        for ats_id, row in rows.items():
            postings.setdefault(ats_id, str(row.url))
        if not self.read_postings:
            # Each from its link alone: a posting comes from the country pages
            # on some reads only, and its listed title must not change then.
            return [self._job(url, ats_id, _link_name(url)) for ats_id, url in postings.items() if self._robots.allows(url)]
        semaphore = asyncio.Semaphore(DETAIL_CONCURRENCY)
        read = await asyncio.gather(
            *(self._posting(fetch, semaphore, url, ats_id, rows.get(ats_id)) for ats_id, url in postings.items())
        )
        unread = read.count(_UNREAD)
        if unread > len(postings) * MAX_UNREAD_SHARE:
            raise ScraperError(
                f"TalentBrew ({self.host}) could not read {unread} of {len(postings)} posting pages"
            )
        if unread:
            logger.warning("TalentBrew (%s) left out %d posting pages it could not read", self.host, unread)
        return [job for job in read if isinstance(job, Job)]

    async def _sitemap(
        self, fetch: Fetcher,
    ) -> tuple[dict[str, str], dict[str, str], dict[str, list[str]]]:
        """The postings the sitemap names (ats_id to page), its country pages
        (geonames id to page) and the region pages under each country."""
        queue = [url for url in self._robots.sitemaps if urlsplit(url).hostname == self.host]
        queue = queue or [f"{self.base_url}/sitemap.xml"]
        read: set[str] = set()
        postings: dict[str, str] = {}
        countries: dict[str, str] = {}
        regions: dict[str, list[str]] = defaultdict(list)
        while queue:
            url = queue.pop(0)
            if url in read:
                continue
            if len(read) == MAX_SITEMAPS:
                raise ScraperError(f"TalentBrew ({self.host}) names more than {MAX_SITEMAPS} sitemaps")
            read.add(url)
            response = await self._send(fetch, url, handled=frozenset({404, 410}))
            text = response.text
            if response.status_code != 200 or not re.search(r"<(?:urlset|sitemapindex)\b", text):
                raise ScraperError(f"TalentBrew ({self.host}) has no sitemap at {url}")
            if re.search(r"<sitemapindex\b", text):
                queue += [child for child in sitemap_children(text) if urlsplit(child).hostname == self.host]
                continue
            for loc, _ in sitemap_entries(text):
                parts = urlsplit(loc)
                if parts.hostname != self.host:
                    continue
                page = f"{self.base_url}{parts.path}"
                if match := _SITEMAP_POSTING_RE.match(parts.path):
                    postings.setdefault(f"{self.host}:{match[1]}", page)
                elif match := _COUNTRY_PAGE_RE.match(parts.path):
                    countries.setdefault(match[1], page)
                elif match := _REGION_PAGE_RE.match(parts.path):
                    regions[match[1]].append(page)
        return postings, countries, regions

    async def _locations(
        self, fetch: Fetcher, named: set[str], countries: dict[str, str], regions: dict[str, list[str]],
    ) -> dict[str, Job]:
        """The postings of the country pages when one announces more than the
        ``named`` postings of the sitemap, a country past the cap through its
        regions. With the sitemap's they must reach the share of the largest
        country total."""
        countries = {geo: page for geo, page in countries.items() if self._robots.allows(page)}
        semaphore = asyncio.Semaphore(DETAIL_CONCURRENCY)
        read = await asyncio.gather(*(self._first(fetch, semaphore, page) for page in countries.values()))
        firsts = {geo: first for geo, first in zip(countries, read, strict=True) if first is not None}
        totals = {geo: _totals(first)[0] for geo, first in firsts.items()}
        if not totals or max(totals.values()) <= len(named):
            return {}
        walks = []
        for geo, page in countries.items():
            if geo not in firsts:
                continue
            under = [region for region in regions.get(geo, []) if self._robots.allows(region)]
            if totals[geo] > RESULT_CAP and under:
                walks += [(region, None) for region in under]
            else:
                walks.append((page, firsts[geo]))
        rows: dict[str, Job] = {}
        for found in await asyncio.gather(*(self._facet(fetch, semaphore, page, first) for page, first in walks)):
            for ats_id, job in found.items():
                rows.setdefault(ats_id, job)
        expected = max(totals.values())
        if len(named | rows.keys()) < math.ceil(expected * MIN_COVERAGE):
            raise ScraperError(
                f"TalentBrew ({self.host}) sitemap and location pages gave "
                f"{len(named | rows.keys())} of {expected} expected postings"
            )
        return rows

    async def _first(self, fetch: Fetcher, semaphore: asyncio.Semaphore, page: str) -> BeautifulSoup | None:
        """Page 1 of a country page, None when it lists no postings as the
        others do: the sitemap may name a page that is gone."""
        try:
            async with semaphore:
                first = await self._page(fetch, 1, facet=page)
            _totals(first)
        except ScraperError as exc:
            logger.warning("TalentBrew (%s) location page %s left out: %s", self.host, page, exc)
            return None
        return first

    async def _facet(
        self, fetch: Fetcher, semaphore: asyncio.Semaphore, page: str, first: BeautifulSoup | None,
    ) -> dict[str, Job]:
        """Every posting of one location page, up to the cap."""
        async with semaphore:
            first = first if first is not None else await self._page(fetch, 1, facet=page)
            total, pages = _totals(first)
            if total > RESULT_CAP:
                logger.warning("TalentBrew (%s) %s lists %d postings, read up to %d", self.host, page, total, RESULT_CAP)
            rows: dict[str, Job] = {}
            walked: set[str] = set()
            self._absorb(first, rows, walked)
            await self._walk(fetch, rows, pages, walked=walked, start=2, facet=page)
        return rows

    async def _posting(
        self, fetch: Fetcher, semaphore: asyncio.Semaphore, url: str, ats_id: str, row: Job | None,
    ) -> Job | str:
        """The posting read from its page: its title and place from the
        JobPosting block, else from the page's meta tags, else from ``row``."""
        if not self._robots.allows(url):
            return _GONE
        async with semaphore:
            try:
                response = await self._send(fetch, url, handled=frozenset({404, 410}))
            except ScraperError as exc:
                logger.info("TalentBrew (%s) posting %s could not be read: %s", self.host, url, exc)
                return _UNREAD
        page = response.text
        if response.status_code != 200 or not _names_posting(page, ats_id.split(":", 1)[1]):
            return _GONE
        title = _page_title(page) or (row.title if row else None)
        if not title:
            return _GONE
        job = self._job(url, ats_id, title)
        self._apply_page(job, page)
        job.location = job.location or _page_place(page) or (row.location if row else None)
        if not self.include_descriptions:
            job.description = None
        return job

    def _job(self, url: str, ats_id: str, title: str) -> Job:
        return Job(
            url=url,
            title=title,
            company=self.company_name or self.host,
            ats_type=ATSType.TALENTBREW,
            ats_id=ats_id,
            fetched_at=datetime.now(UTC),
        )

    def _read_into(self, job: Job, page: str) -> None:
        """Fill a listed ``job`` from its page, with the page's title when only
        the link gave one."""
        if job.title == _link_name(str(job.url)):
            job.title = _page_title(page) or job.title
        self._apply_page(job, page)
        job.location = job.location or _page_place(page)

    def get_description(self, job: Job) -> str | None:
        """Read the posting's detail page.

        Fills ``job`` in place (description, posting date, location,
        country, employment type, requisition id) and returns the
        description, so a caller that listed without descriptions does
        not lose the other detail fields.
        """
        if job.description:
            return job.description
        try:
            self._posting_id(job)
            response = self._read_page(str(job.url))
        except (DetailFetchError, PostingClosedError):
            return None
        self._read_into(job, response.text)
        return job.description

    def get_details(self, job: Job) -> Job:
        """Read ``job``'s page and return a filled copy, as a full read
        fills it; never mutates ``job``.

        Raises :class:`PostingClosedError` when the site answers 404 with
        its "job not found" page, and :class:`DetailFetchError` on any other
        answer that is not the posting. One page, no retry.
        """
        job_id = self._posting_id(job)
        url = str(job.url)
        response = self._read_page(url)
        if not _names_posting(response.text, job_id):
            moved = f" at {response.url}" if str(response.url) != url else ""
            raise response_error(
                "TalentBrew", url, response, reason=f"a page without the posting{moved}"
            )
        read = job.model_copy(deep=True)
        try:
            self._read_into(read, response.text)
        except (AttributeError, TypeError, ValueError) as exc:  # ValidationError included
            raise response_error("TalentBrew", url, response, reason="a malformed posting") from exc
        return read

    def _posting_id(self, job: Job) -> str:
        """The posting id in ``job``'s link, a page of this site."""
        url = str(job.url)
        parsed = urlparse(url)
        match = _JOB_PATH_RE.match(parsed.path)
        if (
            parsed.hostname != self.host
            or match is None
            or job.ats_id not in (None, f"{self.host}:{match[1]}")
        ):
            raise DetailFetchError(
                f"TalentBrew job URL is not a posting of {self.host}: {url}",
                status_code=None,
                url=url,
            )
        return match[1]

    def _read_page(self, url: str) -> httpx.Response:
        """GET one posting page of this site: a 200 answer."""
        try:
            response = detail_request(self, url)
        except httpx.HTTPError as exc:
            raise transport_error("TalentBrew", url, exc) from exc
        landed = str(response.url)
        if (
            response.status_code == 404
            and urlparse(landed).hostname == self.host
            and _NOT_FOUND_RE.search(response.text)
        ):
            raise PostingClosedError(f"TalentBrew posting {url} is not found")
        if response.status_code != 200:
            moved = f" at {landed}" if landed != url else ""
            raise response_error(
                "TalentBrew", url, response, reason=f"{response.status_code}{moved}" if moved else None
            )
        return response

    async def _send(
        self,
        fetch: Fetcher,
        url: str,
        params: dict[str, str] | None = None,
        handled: frozenset[int] = frozenset(),
    ) -> FetchResponse:
        """GET ``url``, once robots.txt allows it."""
        asked = str(httpx.URL(url, params=params))
        if not self._robots.allows(asked):
            raise ScraperError(f"TalentBrew ({self.host}): robots.txt keeps {asked} closed")
        self.requests += 1
        return await fetch.request("GET", url, params=params, handled=handled)

    async def _page(
        self,
        fetch: Fetcher,
        page: int,
        sort: dict[str, str] | None = None,
        facet: str | None = None,
    ) -> BeautifulSoup:
        """A page of the search, or of the location page ``facet``."""
        if facet is not None:
            url = facet if page == 1 else f"{facet.rstrip('/')}/{page}"
            return _parse_html(_results_section((await self._send(fetch, url)).text))
        response = await self._send(fetch, f"{self.base_url}/search-jobs/results", _search_params(page, sort))
        payload = response.json()
        results = payload.get("results") if isinstance(payload, dict) else None
        if not isinstance(results, str):
            raise ScraperError(
                f"TalentBrew ({self.host}) returned an unexpected payload on page {page}"
            )
        return _parse_html(results)

    async def _walk(
        self,
        fetch: Fetcher,
        jobs: dict[str, Job],
        pages: int,
        *,
        walked: set[str] | None = None,
        start: int = 1,
        sort: dict[str, str] | None = None,
        facet: str | None = None,
    ) -> None:
        """Read pages ``start`` to ``pages`` of one sort order into ``jobs``.

        ``walked`` holds the postings this walk already read. The walk ends
        at an empty page, after RESULT_CAP postings, or at a page whose
        postings an earlier walk in another order read (the walks met).
        """
        walked = set() if walked is None else walked
        # Some sites ignore RecordsPerPage and keep their own page size,
        # so follow the page count the site reports, not ours.
        for page in range(start, pages + 1):
            if len(walked) >= RESULT_CAP:
                break
            rows, added, fresh = self._absorb(
                await self._page(fetch, page, sort, facet), jobs, walked,
            )
            if rows == 0:
                # The page count comes from the announced total, which
                # counts a posting once per location, so the list can
                # run out early. The coverage floor decides whether what
                # was collected is enough.
                break
            if facet is not None:
                # A location page lists a posting once per place it names, so
                # a page may hold only postings of earlier pages.
                continue
            if fresh == 0:
                # Postings, but none new to this walk: the site is serving
                # the same page again.
                raise ScraperError(
                    f"TalentBrew ({self.host}) page {page} of {pages} "
                    "repeated postings without adding a new one"
                )
            if added == 0:
                break

    def _absorb(
        self, fragment: BeautifulSoup, jobs: dict[str, Job], walked: set[str],
    ) -> tuple[int, int, int]:
        """Add a page's postings to ``jobs`` and their ids to ``walked``.

        Returns ``(rows, added, fresh)``: how many rows of the page parsed
        into a posting (rows that lost their id or title do not count), how
        many of those were not in ``jobs`` yet, and how many were not in
        ``walked`` yet.
        """
        rows = 0
        added = 0
        fresh = 0
        seen_on_page: set[str] = set()
        links = fragment.select("a[data-job-id][href]")
        if not links:
            # Some sites put the id on a button beside the link, not on it.
            links = fragment.select("a[href]")
        for link in links:
            href = str(link.get("href") or "")
            match = _JOB_PATH_RE.match(href)
            if not match:
                continue
            job_id = str(link.get("data-job-id") or match.group(1)).strip()
            if match.group(1) != job_id:
                continue
            if job_id in seen_on_page:
                continue
            seen_on_page.add(job_id)
            title = _link_title(link)
            if not title:
                continue
            rows += 1
            ats_id = f"{self.host}:{job_id}"
            if ats_id not in walked:
                walked.add(ats_id)
                fresh += 1
            if ats_id in jobs:
                continue
            added += 1
            jobs[ats_id] = Job(
                url=f"{self.base_url}{href}",
                title=title,
                company=self.company_name or self.host,
                ats_type=ATSType.TALENTBREW,
                ats_id=ats_id,
                location=_link_location(link),
                fetched_at=datetime.now(UTC),
            )
        return rows, added, fresh

    async def _enrich(
        self, fetch: Fetcher, semaphore: asyncio.Semaphore, job: Job,
    ) -> None:
        """Fill ``job`` from its detail page. A page that cannot be read
        leaves the listing row as it is."""
        async with semaphore:
            try:
                page = (await self._send(fetch, str(job.url))).text
            except ScraperError:
                return
        self._apply_page(job, page)

    def _apply_page(self, job: Job, page: str) -> None:
        """Fill ``job`` from its page's JobPosting block and description."""
        posting = _job_posting(page)
        description = _html_to_text(posting.get("description")) if posting else None
        if description := description or _page_description(page):
            job.description = description[:MAX_DESCRIPTION_LEN]
        if posting is None:
            return
        if posted := _parse_date(posting.get("datePosted")):
            job.posted_at = posted
        if not self.company_name:
            organization = posting.get("hiringOrganization")
            if isinstance(organization, dict) and (name := _text(organization.get("name"))):
                job.company = name
        location, country_iso = _posting_location(posting)
        if location:
            job.location = location
        if country_iso:
            job.country_iso = country_iso
        commitment = _text(posting.get("employmentType"))
        if commitment:
            job.commitment = commitment
            job.employment_type = _EMPLOYMENT_TYPES.get(commitment.lower())
        if requisition := _identifier(posting.get("identifier")):
            job.requisition_id = requisition


def _link_name(url: str) -> str:
    """The title a posting's link spells: /{job}/{city}/{title}/{org}/{id}."""
    parts = urlsplit(url).path.strip("/").split("/")
    name = " ".join(unquote(parts[-3]).replace("-", " ").split()) if len(parts) > 3 else ""
    return name[:1].upper() + name[1:] or parts[-1]


def _page_title(page: str) -> str | None:
    return _text((_job_posting(page) or {}).get("title")) or _page_meta(page).get("job-tbcn-job-title")


def _page_place(page: str) -> str | None:
    place = _page_meta(page).get("gtm_tbcn_location") or ""
    return ", ".join(part.strip() for part in place.split("~") if part.strip()) or None


def _names_posting(page: str, job_id: str) -> bool:
    """Whether ``page`` is posting ``job_id``'s own page: its analytics meta or
    its job section names it. A search page names a posting only on its result
    links, which do not count."""
    for tag in _TAG_OPEN_RE.finditer(page):
        kind, attrs = tag.group(1).lower(), tag.group(2)
        if kind == "meta":
            names, key = _JOB_ID_META_RE.search(attrs), "content"
        else:
            names, key = _JOB_SECTION_RE.search(attrs), "data-job-id"
        if names and re.search(rf"\b{key}=[\"']{re.escape(job_id)}[\"']", attrs):
            return True
    return False


def _normalize_host(value: str) -> str:
    raw = (value or "").strip()
    if not raw:
        raise ValueError("TalentBrew needs a career-site host or URL")
    if "://" in raw:
        parsed = urlparse(raw)
        if parsed.scheme != "https" or parsed.username or parsed.port:
            raise ValueError(f"TalentBrew URL must be a plain https:// URL, got {value!r}")
        host = parsed.hostname or ""
    else:
        host = raw.split("/", 1)[0]
    host = host.lower().rstrip(".")
    if not _HOST_RE.match(host):
        raise ValueError(f"TalentBrew host is not a valid domain name: {value!r}")
    try:
        # Refuse loopback, private and other internal targets (10.0.0.1,
        # jobs.internal, printer.local): only public hosts are scraped.
        require_http_url(f"https://{host}", provider="TalentBrew")
    except ScraperError as exc:
        raise ValueError(str(exc)) from exc
    return host


def _page_meta(page: str) -> dict[str, str]:
    """The page's ``<meta name=.. content=..>`` values, unescaped."""
    found: dict[str, str] = {}
    for tag in _META_RE.findall(page):
        name = re.search(r"(?<![\w-])name=[\"']([^\"']+)[\"']", tag)
        content = re.search(r"(?<![\w-])content=[\"']([^\"']*)[\"']", tag)
        if name and content and (value := _text(html.unescape(content[1]))):
            found.setdefault(name[1], value)
    return found


def _results_section(page: str) -> str:
    """The ``section#search-results`` of a location page, else the page. The
    filter list beside it names every place of the site: megabytes to parse
    on a large site."""
    start = page.find('id="search-results"')
    start = page.rfind("<section", 0, start) if start >= 0 else -1
    if start < 0:
        return page
    depth = 0
    for tag in _SECTION_TAG_RE.finditer(page, start):
        depth += -1 if tag[1] else 1
        if depth == 0:
            return page[start:tag.end()]
    return page


def _search_params(page: int, sort: dict[str, str] | None = None) -> dict[str, str]:
    return {**_SEARCH_PARAMS, **(sort or {}), "CurrentPage": str(page)}


def _parse_html(markup: str) -> BeautifulSoup:
    from bs4 import BeautifulSoup

    return BeautifulSoup(markup, "html.parser")


def _totals(fragment: BeautifulSoup) -> tuple[int, int]:
    holder = fragment.select_one("[data-total-results]")
    if holder is None:
        raise ScraperError("TalentBrew result list has no data-total-results")
    try:
        # data-total-results also counts the site's other pages when the
        # search covers them; data-total-job-results counts postings only.
        total = int(
            str(holder.get("data-total-job-results") or holder.get("data-total-results"))
        )
        pages = int(str(holder.get("data-total-pages") or 0))
    except ValueError as exc:
        raise ScraperError("TalentBrew result totals are not numeric") from exc
    if total < 0 or pages < 0:
        raise ScraperError("TalentBrew result totals are negative")
    return total, max(pages, 1 if total else 0)


def _text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = " ".join(value.split())
    return cleaned or None


def _link_title(link: Tag) -> str | None:
    """The title on a result card: its heading, else the part classed as the
    title, else its first paragraph with text, else the whole link. A heading
    or title part left empty is a card without a title."""
    part = link.find(["h2", "h3", "h4"]) or link.find(class_=_CARD_TITLE_RE)
    if part is None:
        part = next((p for p in link.find_all("p") if p.get_text(strip=True)), link)
    number = part.find(class_=_CARD_ID_RE)
    skip = set(map(id, number.strings)) if number is not None else set()
    return _text(" ".join(s for s in part.strings if id(s) not in skip))


def _link_location(link: Tag) -> str | None:
    """Location shown with a result row, inside the link or next to it."""
    scopes = [link]
    row = link.find_parent("li")
    if row is not None:
        scopes.append(row)
    for scope in scopes:
        node = scope.find(class_=re.compile(r"job-location"))
        if node is not None and (text := _text(node.get_text(" ", strip=True))):
            return text
    return None


def _identifier(value: object) -> str | None:
    """A JSON-LD ``identifier``: plain text, a number or a PropertyValue."""
    if isinstance(value, dict):
        value = value.get("value")
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value)
    return _text(value)


def _is_job_posting(entry: object) -> bool:
    if not isinstance(entry, dict):
        return False
    kind = entry.get("@type")
    kinds = kind if isinstance(kind, list) else [kind]
    return "JobPosting" in kinds


def _job_posting(page: str) -> dict[str, Any] | None:
    for block in _LD_JSON_RE.findall(page):
        try:
            data = json.loads(block, strict=False)
        except ValueError:
            continue
        entries = data if isinstance(data, list) else [data]
        for entry in list(entries):
            graph = entry.get("@graph") if isinstance(entry, dict) else None
            if isinstance(graph, list):
                entries.extend(graph)
        for entry in entries:
            if _is_job_posting(entry):
                return entry
    return None


def _page_description(page: str) -> str | None:
    """The text the page shows in its ``ats-description`` block.

    Some sites publish no JobPosting block, or one without a description.
    """
    root = parse_html(page)
    block = next((node for node in root.walk() if "ats-description" in node.classes), None)
    if block is None:
        return None
    # Text pasted into the block often leaves elements open, so the apply
    # and save buttons that follow it end up inside.
    for node in (block, *block.walk()):
        node.children = [child for child in node.children if not _is_control(child)]
    return block.lines() or None


def _is_control(child: Node | str) -> bool:
    return isinstance(child, Node) and (
        child.tag in _CONTROL_TAGS or "job-apply" in child.classes
    )


def _posting_location(posting: dict[str, Any]) -> tuple[str | None, str | None]:
    places = posting.get("jobLocation")
    if isinstance(places, dict):
        places = [places]
    if not isinstance(places, list):
        return None, None
    labels: list[str] = []
    countries: set[str] = set()
    for place in places:
        address = place.get("address") if isinstance(place, dict) else None
        if not isinstance(address, dict):
            continue
        country = address.get("addressCountry")
        if isinstance(country, dict):
            country = country.get("name")
        city = _text(address.get("addressLocality"))
        # Some employers put a store or postal code in place of the city.
        if city and not any(map(str.isalpha, city)):
            city = None
        parts = [
            city,
            _text(address.get("addressRegion")),
            _text(country),
        ]
        label = ", ".join(part for part in parts if part)
        if label and label not in labels:
            labels.append(label)
        code = _text(country)
        if code and len(code) == 2 and code.isalpha():
            countries.add(code.upper())
    location = " | ".join(labels[:5]) or None
    return location, next(iter(countries)) if len(countries) == 1 else None


def _parse_date(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _html_to_text(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    # JSON-LD descriptions are HTML that was escaped once more.
    text = html.unescape(value)
    text = _LI_OPEN_RE.sub("\n- ", text)
    text = _BLOCK_TAG_RE.sub("\n", text)
    text = html.unescape(_TAG_RE.sub("", text))
    lines = [_INLINE_WS_RE.sub(" ", line).strip() for line in text.split("\n")]
    text = _BLANK_LINES_RE.sub("\n\n", "\n".join(lines)).strip()
    return text or None
