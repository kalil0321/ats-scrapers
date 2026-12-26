"""Avature scraper.

Avature powers career sites for many enterprises (Bloomberg, IBM, Astellas,
etc.). There is no public JSON API — every tenant serves a server-rendered
search page at:

    GET https://{slug}.avature.net/careers/SearchJobs/
        ?jobOffset={N}&jobRecordsPerPage=12

Some tenants (notably IBM) host on a custom domain like
``careers.ibm.com/en_US/careers/SearchJobs/`` — for those, pass the full
base URL as ``company_slug`` and the path/locale prefix is preserved.

The HTML markup varies between tenants — Bloomberg uses ``article.job``,
IBM uses ``div.job-item``, Astellas uses table rows. We try a chain of
known selectors with a final fallback to plain ``<a href=".../JobDetail/...">``
anchors.

Avature is selective about clients — many tenants 406-block any HTTP/2
client (httpx, curl) at the load-balancer layer. The block is
post-handshake (header order / h2 settings frame). Two fallbacks, in
order of cost:

1. ``httpcloak`` (free, ~1-10s/page): a TLS+h2-impersonation client
   that gets through 80%+ of 406-blocked tenants in our sample.
2. The ``cloud_browser`` passed to the scraper (see
   :mod:`ats_scrapers.cloud_browser`), for the few tenants ``httpcloak``
   still can't pass. Without one, such a tenant raises.

A tenant behind an AWS WAF challenge, or whose certificate cannot be verified
(a custom domain that leaves out its intermediate certificate, which browsers
fetch themselves), goes to the cloud browser directly.

Some tenants refuse any ``jobOffset`` past 2,000 and state only "999+
results": with 406 (Koch), or with a 500 error page (DHL, NVA, Booz Allen).
A board that reaches that offset is read again in slices, one per value of a
search form filter (``?731[]=6040``), split again while a slice still reaches
the offset. A slice no filter splits is read sorted by posting date, oldest
first and then newest first, which reaches every job of a slice under twice
the cap.

``proxies`` spreads a board's requests over several routes, each paced by its
own pacer: a request goes out through the route that can send it first.
"""

from __future__ import annotations

import asyncio
import contextlib
import html
import itertools
import json
import logging
import math
import re
import socket
import threading
import time
import weakref
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs, parse_qsl, urlencode, urljoin, urlparse, urlunparse

import httpx

from ats_scrapers.cloud_browser import CloudBrowser, PageStatusError, RenderedPage
from ats_scrapers.exceptions import CompanyNotFoundError, ScraperError
from ats_scrapers.fetch import (
    MAX_RETRY_AFTER,
    HostPacer,
    RetryExhaustedError,
    certificate_error,
    client_options,
    cloak_options,
    cloak_request,
    local_address,
    retry_after_seconds,
    route_proxy,
    uses_proxy,
)
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers._job_places import US_STATE_CODES, country_from_name, label_country
from ats_scrapers.scrapers._posting_detail import body_text, job_posting
from ats_scrapers.scrapers._slug import require_host_label, require_http_url
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

PAGE_SIZE = 12  # Avature's default page size.
MAP_PAGE_SIZE = 30  # SearchJobsMaps pages use a different offset scheme.
MAX_PAGES = 1_000  # Runaway guard; a walk also stops on a page with no new jobs.
# Job pages of a board read in the cloud browser load one at a time in each
# session, at the turns of the pace of the session's address (see
# BROWSER_PAGE_INTERVAL and ``CloudBrowser.proxy``). ``detail_browsers`` add
# sessions, so a page loads while the next one waits for its turn. At most
# this many per scraper: a guard against a runaway board, not a budget.
BROWSER_DETAIL_PAGES = 20_000
# Sessions a job page is tried in before it is left without text. A session
# can fail every page for minutes (its proxy address stops connecting, or the
# challenge comes back), faster than the others load theirs.
DETAIL_PAGE_SESSIONS = 3
# Pages a walk asks for ahead of the one it reads, once two pages showed how
# the search pages: a board of thousands of jobs is otherwise read one page at
# a time, a page every few seconds. Pages past the end are not read.
PAGES_AHEAD = 3
MAX_RETRIES = 3
RETRY_BASE_DELAY = 1.5
# Seconds before each new try of a request refused with 406 once the board
# has answered, when no other route is free. A wait past MAX_RETRY_AFTER is
# not waited: the request fails at once, for the caller to read the board
# again through another address.
RATE_LIMIT_WAITS = (60.0, 240.0)
# Seconds before each new render of a listing page under the cap that a cloud
# browser failed to load. Most failures are timeouts gone at the next render.
# As above, a wait past MAX_RETRY_AFTER fails the page at once, and its board
# with it.
_QUICK_RETRY_WAITS = (RETRY_BASE_DELAY, 2 * RETRY_BASE_DELAY)
BROWSER_RETRY_WAITS = (*_QUICK_RETRY_WAITS, RATE_LIMIT_WAITS[0], *_QUICK_RETRY_WAITS)
# Seconds a route is passed over while others are free, once refused with 406
# or failed. Avature refuses an address that sent too many requests for about
# 5 minutes, but no rest outlasts MAX_RETRY_AFTER: a route still refused is
# refused again then, and rests again.
ROUTE_REST_SECONDS = MAX_RETRY_AFTER
# Answers that refuse a browser's address: Avature's 406, and 405 from the AWS
# WAF in front of some boards, which shows a CAPTCHA instead of the page.
_REFUSED_STATUSES = frozenset({405, 406})
# How many JobDetail pages to fetch concurrently per tenant. Avature
# tenants are mid-sized (most under 200 jobs), so 6 keeps load light
# without prolonging the per-tenant runtime.
DETAIL_CONCURRENCY = 6
# Listing pages a cloud browser renders at once.
BROWSER_DETAIL_CONCURRENCY = 4
# Seconds between the starts of page loads from one browser provider's
# addresses, all boards together. Avature refused an address after a minute
# of some 80 pages, and took 55 a minute for half an hour.
BROWSER_PAGE_INTERVAL = 1.5
# Listing pages requested at once; slices of a large board are read in parallel.
LISTING_CONCURRENCY = 4
# Tenants that cap the listing answer 406 to an offset at or past this, or
# Avature's own 500 error page on every try.
OFFSET_CAP = 2_000
_CAP_STATUSES = frozenset({406, 500})
# The image of that error page ("Oops… Something went wrong"). A proxy, a load
# balancer or a gateway that fails shows a page of its own.
_ERROR_PAGE_IMAGE = "/jscore/images/http/fatal.png"
# A filter with more values is not used to split a search: each value costs
# at least one request.
MAX_SPLIT_VALUES = 500
# Share of a capped walk's jobs that may be in no slice of a filter that
# still counts as splitting the search.
COVERAGE_SLACK = 0.01
# A search no filter splits is read in this order both ways. The listing form
# names the order's parameter ``jobSort`` or ``pipelineSort``.
_SORT_KEY = "postedDate"
_SORT_PARAM_RE = re.compile(r'\bname="((?:job|pipeline|project|folder)Sort)"')
# Every portal page names itself in ``<meta name="avature.portal.id">`` and the like.
_PORTAL_META_RE = re.compile(r"""name=["']avature\.portal\.""", re.IGNORECASE)
# The AWS WAF challenge page, which reloads itself as the page asked for once
# its script has run.
_WAF_CHALLENGE_RE = re.compile(r"\b(?:gokuProps|awsWafCookieDomainList)\b")
# Serves the values of a search filter that the form loads as you type.
_OPTIONS_API = "_wizardPortalDatasetSingleColumnOptionsSearchApi"

logger = logging.getLogger(__name__)

# Avature label vocabulary — multiple tenants reword the same concept.
# These map to our standardized columns. All comparisons are
# case-insensitive after stripping punctuation.
_DEPARTMENT_LABELS = {
    "career area", "function/business area", "function", "business unit",
    "department", "category", "occupational area", "job category",
    "team", "discipline",
}
_EMPLOYMENT_TYPE_LABELS = {
    "employment class", "employment type", "work type", "working time",
    "employment status", "type of employment", "contract type", "schedule",
}
_LOCATION_LABELS = {
    "location", "work location(s)", "work location", "office",
    "primary location", "job location", "site / location",
    "location(s)", "locations", "office location", "office location(s)", "勤務地",
}
# Parts of a place given in fields of their own, joined in this order.
_PLACE_PART_LABELS = (
    {"city", "city / region", "city/town", "suburb", "town", "ciudad"},
    {"state", "state/province", "province/city", "province", "county"},
    {"country", "country/region"},
)
_REMOTE_LABELS = {"remote?", "remote", "work mode", "workplace type"}
_REQ_ID_LABELS = {"ref #", "ref. #", "ref no.", "reference number",
                  "requisition id", "req id", "job id", "job ref", "requisition number"}
_POSTED_LABELS = {"date published", "posted date", "publication date",
                  "post date", "date posted", "posting date", "opening date", "posted"}
_DEADLINE_LABELS = {"posting close date", "closing date", "close date", "application deadline"}
_POSTED_FORMATS = (
    "%A, %B %d, %Y",   # Monday, May 4, 2026
    "%B %d, %Y",       # May 4, 2026
    "%d %B %Y",        # 4 May 2026
    "%d-%b-%Y",        # 04-May-2026
    "%Y-%m-%d",
    "%m-%d-%y",        # 05-05-26 (Ally)
    "%d/%m/%Y",
)

# A field whose value has this markup, or at least BODY_VALUE_CHARS
# characters, is a passage of the job body rather than a label/value fact.
_BODY_MARKUP = (
    "p", "ul", "ol", "li", "br", "table", "blockquote", "h1", "h2", "h3", "h4", "h5", "h6",
)
BODY_VALUE_CHARS = 150
_BLOCK = "article--details"
_FIELD = "article__content__view__field"
# Some portals load the job body into the page from this address.
_DETAIL_WIDGET_RE = re.compile(r'"jobDetailWidget"\s*:\s*\{[^{}]*?"url"\s*:\s*"([^"]+)"')

_EMPLOYMENT_TYPE_NORMALIZED = {
    "permanent": "FULL_TIME",
    "regular": "FULL_TIME",
    "full time": "FULL_TIME",
    "fulltime": "FULL_TIME",
    "full-time": "FULL_TIME",
    "part time": "PART_TIME",
    "parttime": "PART_TIME",
    "part-time": "PART_TIME",
    "internship": "INTERN",
    "intern": "INTERN",
    "contract": "CONTRACT",
    "fixed term": "CONTRACT",
    "fixed-term": "CONTRACT",
    "temporary": "TEMPORARY",
    "temp": "TEMPORARY",
}

# Locale path prefixes that some tenants insert (`careers.ibm.com/en_US/...`).
_LOCALE_PREFIXES = {
    "en_US", "en_GB", "en_CA", "en_AU", "en_IN", "en_SG",
    "fr_FR", "fr_CA", "es_ES", "es_MX", "de_DE", "it_IT",
    "pt_BR", "pt_PT", "zh_CN", "zh_TW", "ja_JP", "ko_KR", "nl_NL",
}

# A link to another listing page and its offset. Portals name the offset
# ``jobOffset``, ``projectOffset``, ``pipelineOffset`` or ``folderOffset``.
_PAGE_LINK_RE = re.compile(
    r'href="([^"]*?[?&;](?:job|project|pipeline|folder)Offset=(\d+)[^"]*)"'
)

# The result total a listing page states: ``aria-label="432 results"`` on the
# results legend, or ``1-20 of 169 results`` in the pagination legend.
_RESULT_COUNT_RES = (
    re.compile(r'<[^>]*\blist-controls__text__legend\b[^>]*>'),
    re.compile(r'jobPaginationLegend[^>]*>[^<]*?(\d[\d.,]*)\s*[^\d<]*<'),
)
_ARIA_COUNT_RE = re.compile(r'\baria-label="\s*(\d[\d.,]*)')

# Listing pages a board URL may end with. A portal can list every job on a
# page of its own, such as ``AllJobs``, ``JobOpenings`` (Enel) or ``Jobs`` in
# a portal named ``jobs`` (Omterra); a URL ending in the portal alone gets
# ``/SearchJobs/``.
_LISTING_PAGES = ("/searchjobs", "/searchjobsmaps", "/alljobs", "/openroles", "/jobopenings", "/jobs/jobs")

# Names of the job page in detail links. Portals can rename it: Maximus calls
# it ``Job-Description``.
_DETAIL_PAGES = (
    "JobDetail", "ProjectDetail", "PipelineDetail", "FolderDetail", "Job-Description",
)

# Pseudo-anchor texts that aren't real jobs (action buttons rendered as <a>).
_PSEUDO_TITLES = {
    "apply", "apply now", "apply online", "learn more", "view job",
    "view all", "see job", "more info", "details",
}

class _BlockedTenantError(Exception):
    """The tenant refused the listing with 406: try the next client."""


class _ChallengedTenantError(Exception):
    """The tenant answered with an AWS WAF JavaScript challenge, which only a
    browser passes."""


class _UntrustedTenantError(Exception):
    """The tenant's certificate could not be verified."""


class _BrowserPace:
    """Spaces page loads in cloud browsers, and holds them all while Avature
    refuses the browsers' address: pages retried one by one through the
    refusal keep the address refused."""

    def __init__(self) -> None:
        self._next = 0.0
        self._rest_until = 0.0
        # Job pages take their turns from get_description threads, each on a
        # loop of its own.
        self._lock = threading.Lock()

    def rest(self) -> None:
        self._rest_until = time.monotonic() + ROUTE_REST_SECONDS

    def next_turn(self) -> tuple[bool, float]:
        """Whether the pace rests, and the seconds to its next free turn."""
        now = time.monotonic()
        return self._rest_until > now, max(0.0, self._rest_until - now, self._next - now)

    async def turn(self) -> None:
        while True:
            with self._lock:
                now = time.monotonic()
                resting = self._rest_until - now
                if resting <= 0:
                    start = max(now, self._next)
                    self._next = start + BROWSER_PAGE_INTERVAL
            if resting > 0:
                await asyncio.sleep(resting)
                continue
            await asyncio.sleep(start - now)
            # A refusal while this page waited for its turn holds it too.
            if self._rest_until <= time.monotonic():
                return


# Sessions of a hosted provider leave through shared addresses, picked by
# destination: boards read in separate sessions still load their pages from
# one address, which Avature counts and refuses for all of them. A browser on
# this machine leaves through its proxy.
_BROWSER_PACES: dict[str, _BrowserPace] = {}
_BROWSER_PACES_LOCK = threading.Lock()


def _browser_pace(browser: CloudBrowser) -> _BrowserPace:
    """The pace of every page loaded from ``browser``'s addresses: those of
    its proxy, or of its provider."""
    key = route_proxy(browser.proxy) or type(browser).__name__
    with _BROWSER_PACES_LOCK:
        pace = _BROWSER_PACES.get(key)
        if pace is None:
            pace = _BROWSER_PACES[key] = _BrowserPace()
    return pace


class _RoutePace:
    """The pace of a browser whose pages leave through one of the board's
    routes: they take turns with every request sent through its address, on
    the route's pacer, and a refusal rests the route for all of them."""

    def __init__(self, scraper: AvatureScraper, route: _Route, url: str) -> None:
        self._scraper = scraper
        self._route = route
        self._url = url

    async def turn(self) -> None:
        await self._scraper._pace(self._url, self._route)

    def rest(self) -> None:
        self._scraper._rest(self._route, self._url)

    def next_turn(self) -> tuple[bool, float]:
        """Whether the route rests, and the seconds to its next free turn."""
        route = self._route
        return route.rested_until > time.monotonic(), route.expected_wait(self._url)


def _first_turn(
    paces: Sequence[_BrowserPace | _RoutePace], avoid: set[int], turn: int,
) -> int:
    """The place in ``paces`` of the one that would start a page first, past
    the places in ``avoid`` unless it holds them all; ties take turns from
    ``turn``."""
    order = [(turn + step) % len(paces) for step in range(len(paces))]
    fresh = [place for place in order if place not in avoid] or order
    return min(fresh, key=lambda place: paces[place].next_turn())


class _OffsetCapError(Exception):
    """The listing refused an offset at or past ``OFFSET_CAP``."""


class _ListingStoppedError(Exception):
    """A page after the first could not be loaded: the board fails, since the
    rows read so far would pass for all of its jobs."""


# ``(url, offset) -> (html, final URL)`` of one listing page.
_PageFetch = Callable[[str, int], Awaitable[tuple[str, str]]]
# ``(endpoint, body) -> JSON`` of the filter values API.
_OptionsFetch = Callable[[str, dict[str, Any]], Awaitable[Any]]


@dataclass
class _Listing:
    """What one walk of a search read."""

    jobs: list[Job] = field(default_factory=list)
    first_html: str = ""
    first_url: str = ""
    # Ids on the first two pages.
    head: list[str] = field(default_factory=list)
    # Offset and ids of the last page under OFFSET_CAP that listed jobs. A
    # page at the cap that the site's own link reached can be refused to
    # another address of it.
    tail: tuple[int, list[str]] | None = None
    # The walk stopped at OFFSET_CAP with more jobs to come.
    capped: bool = False
    # The search lists the parent search's jobs at its start and at its last
    # page: the site ignored the filter value, so the slice splits nothing.
    repeats_parent: bool = False
    # The walk came back past where another walk of the search stopped.
    met: bool = False


@dataclass
class _Board:
    """A board being read: how to load a page, and what was read so far."""

    fetch: _PageFetch
    base: str
    company: str
    jobs: dict[str, Job] = field(default_factory=dict)
    # ``(param, values)`` that can split a capped search, in the order tried.
    filters: list[tuple[str, list[str]]] = field(default_factory=list)
    # Pages a walk asks for ahead: only where a page given up can be stopped
    # (httpx), not where it runs on in a thread or a browser.
    pages_ahead: int = 0


@dataclass(eq=False)
class _Route:
    """A route to the site and the pacer that spaces its requests."""

    proxy: str | None
    pacer: Any
    # A ``None`` listed in ``proxies``: the environment's proxy does not apply.
    direct: bool = False
    # ``time.monotonic()`` until which a route refused with 406, or failed, is
    # passed over.
    rested_until: float = 0.0
    # One of ``retry_routes``: taken only while every route of the board's own
    # rests.
    spare: bool = False
    # Kept open for job pages.
    http: httpx.Client | None = None
    cloak: Any = None

    def expected_wait(self, url: str) -> float:
        estimate = getattr(self.pacer, "expected_wait", None)
        return estimate(url) if estimate is not None else 0.0

    @property
    def address(self) -> str | None:
        return "" if self.direct else self.proxy

    @property
    def proxied(self) -> bool:
        return uses_proxy(self.address)


_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/143.0.0.0 Safari/537.36"
    ),
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "image/avif,image/webp,image/apng,*/*;q=0.8"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "same-origin",
}

_OPTIONS_HEADERS = {
    "User-Agent": _BROWSER_HEADERS["User-Agent"],
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "Accept-Language": _BROWSER_HEADERS["Accept-Language"],
    "X-Requested-With": "XMLHttpRequest",
}


@ScraperRegistry.register(ATSType.AVATURE)
class AvatureScraper(BaseScraper):
    """Avature scraper. ``company_slug`` is either a bare slug
    (``"bloomberg"`` → ``https://bloomberg.avature.net``) or a full base URL
    for tenants on custom domains (``"https://careers.ibm.com/en_US"``).

    ``cloud_browser`` loads the boards that refuse both httpx and httpcloak.
    ``detail_browsers`` are more sessions for the job pages of a board read in
    it: each loads one page at a time, at the turns of the browser pace.
    ``pacer`` spaces the requests sent through httpx and httpcloak, shared with
    any other scraper given the same pacer: Avature refuses an address that
    sends too many, on every tenant.

    ``proxies`` lists routes (``None`` is a direct connection) to spread the
    board's httpx and httpcloak requests over, each spaced by the pacer at
    the same place in ``pacers``, or by ``pacer``. A request goes through the
    route whose pacer would start it first.

    A board with one route takes ``retry_routes`` (``""`` is a direct
    connection) as spares, paced by its pacer: while its route rests after a
    refusal or a failure, requests go out through them.
    """

    ats = ATSType.AVATURE

    def __init__(
        self,
        company_slug: str,
        *,
        company_name: str | None = None,
        timeout: float = 30.0,
        include_descriptions: bool = True,
        proxy: str | None = None,
        cloud_browser: CloudBrowser | None = None,
        pacer: HostPacer | None = None,
        proxies: Sequence[str | None] | None = None,
        pacers: Sequence[HostPacer | None] | None = None,
        detail_browsers: Sequence[CloudBrowser] = (),
    ) -> None:
        routes = list(proxies) if proxies else [proxy]
        if pacers is not None and len(pacers) != len(routes):
            raise ValueError("pacers needs one pacer for each route in proxies")
        super().__init__(
            company_slug,
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=routes[0],
        )
        if cloud_browser is not None and not isinstance(cloud_browser, CloudBrowser):
            raise TypeError(
                "cloud_browser must be an instance of a CloudBrowser subclass, "
                f"not {type(cloud_browser).__name__}"
            )
        self.cloud_browser = cloud_browser
        for browser in detail_browsers:
            if not isinstance(browser, CloudBrowser):
                raise TypeError(
                    "detail_browsers must hold CloudBrowser instances, "
                    f"not {type(browser).__name__}"
                )
        self.detail_browsers = tuple(
            browser for browser in detail_browsers if local_address(browser.proxy) is None
        )
        # The portal names no employer: without this, jobs take the tenant's
        # address ("Dpdhlgroup").
        self.company_name = (company_name or "").strip() or None
        self.pacer = pacer
        self._routes = [
            _Route(
                route, pacer if pacers is None else pacers[place],
                direct=bool(proxies) and not route,
            )
            for place, route in enumerate(routes)
        ]
        self._retry_routes: Sequence[str] | None = None
        self._turns = itertools.count()
        # The client that read the board: "httpx", "httpcloak" or "browser".
        self._reader: str | None = None
        self._detail_lock = threading.Lock()
        self._detail_finalizers: list[weakref.finalize] = []
        self._browser_detail_lock = threading.Lock()
        self._browser_details = 0
        # Sessions free to load a job page: get_description runs in threads.
        self._detail_pool = threading.Condition()
        self._idle_browsers: list[CloudBrowser] | None = None
        # Detail sessions that could not load the board.
        self._left_pool: set[int] = set()
        # Sessions past the challenge: the board's own read the board.
        self._warm_browsers: set[int] = {id(cloud_browser)} if cloud_browser is not None else set()
        # The board's first search page, which a new detail session loads first.
        self._board_url: str | None = None
        slug = company_slug.strip()
        if slug.startswith(("http://", "https://")):
            self.company_slug = require_http_url(slug, provider="AvatureScraper")
        else:
            self.company_slug = require_host_label(slug, provider="AvatureScraper")

    @property
    def retry_routes(self) -> Sequence[str] | None:
        return self._retry_routes

    @retry_routes.setter
    def retry_routes(self, addresses: Sequence[str] | None) -> None:
        self._retry_routes = addresses
        own = [route for route in self._routes if not route.spare]
        spares: list[_Route] = []
        if len(own) == 1:
            # An unset proxy is the environment's: ``""`` stays beside it.
            taken = {own[0].address}
            for address in addresses or ():
                if address not in taken:
                    taken.add(address)
                    spares.append(_Route(
                        address or None, own[0].pacer, direct=not address, spare=True,
                    ))
        self._routes = own + spares

    @property
    def _width(self) -> int:
        """Routes the board's requests are spread over: a spare only stands in
        for one that rests."""
        return sum(not route.spare for route in self._routes)

    def get_description(self, job: Job) -> str | None:
        """Read ``job``'s page into it: the body, and the dates, place and
        type the page gives.

        After :meth:`fetch`, the page is read the way the board was read: a
        board that refused httpx is not asked through httpx again, and only a
        board read in the browser sends its job pages there.
        """
        if job.description:
            return job.description
        reader = self._reader
        if reader in (None, "httpx"):
            self._read_detail_sync(job, self._get_page_sync)
        if not job.description and reader in (None, "httpx", "httpcloak"):
            self._read_detail_sync(job, self._get_page_via_httpcloak_sync)
        browser = self.cloud_browser
        if not job.description and browser is not None and reader in (None, "browser"):
            self._read_detail_in_pool(browser, job)
        return job.description

    def _read_detail_in_pool(self, main: CloudBrowser, job: Job) -> None:
        """Read ``job``'s page in a session no other job page is loading in. A
        detail session that cannot load the board leaves the pool; ``main``
        never does. A page that does not load is tried in another session, up
        to DETAIL_PAGE_SESSIONS of them, and the one it failed in is taken last."""
        sessions = (main, *self.detail_browsers)
        # Sessions the page did not load in.
        failed: set[int] = set()
        while True:
            with self._detail_pool:
                if self._idle_browsers is None:
                    # The last is taken first: detail sessions in their order,
                    # then the main session. Its provider's pace serves the
                    # listings of boards still being read.
                    self._idle_browsers = [main, *reversed(self.detail_browsers)]
                while (browser := self._take_idle(failed)) is None:
                    if all(id(each) in failed or id(each) in self._left_pool for each in sessions):
                        return
                    self._detail_pool.wait()
            outcome: bool | None = False
            try:
                with self._browser_detail_lock:
                    capped = self._browser_details >= BROWSER_DETAIL_PAGES
                if capped:
                    outcome = True
                    # A failed read: the caller keeps a cached text.
                    raise ScraperError(
                        f"Avature ({self.company_slug}): {BROWSER_DETAIL_PAGES} job pages "
                        "already read in the cloud browser"
                    )
                outcome = self._run_sync(self._read_in_session(browser, job))
                if outcome:
                    return
                if outcome is None or browser is main:
                    failed.add(id(browser))
                    if len(failed) >= DETAIL_PAGE_SESSIONS:
                        return
            finally:
                with self._detail_pool:
                    if outcome:
                        self._idle_browsers.append(browser)
                    elif outcome is None or browser is main:
                        self._idle_browsers.insert(0, browser)
                    else:
                        self._left_pool.add(id(browser))
                    # A reader waits for a session its page has not failed in.
                    self._detail_pool.notify_all()

    def _take_idle(self, failed: set[int]) -> CloudBrowser | None:
        """The idle session taken next that is not in ``failed``, out of the pool."""
        idle = self._idle_browsers or []
        for place in range(len(idle) - 1, -1, -1):
            if id(idle[place]) not in failed:
                return idle.pop(place)
        return None

    async def _read_in_session(self, browser: CloudBrowser, job: Job) -> bool | None:
        """Read ``job``'s page in ``browser``: False when it cannot load the
        board, None when the page did not load."""
        if not await self._warm_up(browser, self._board_url or str(job.url)):
            return False
        if not await self._read_detail(
            job, lambda url: self._get_detail_via_browser(browser, url),
        ):
            return None
        return True

    async def _warm_up(self, browser: CloudBrowser, url: str) -> bool:
        """Whether ``browser`` can load the board's job pages. A new session's
        first page can come back as the AWS WAF challenge, so a session not
        past it loads ``url`` first, once more if the challenge had not
        passed; False when it fails or the challenge stays."""
        if id(browser) in self._warm_browsers:
            return True
        try:
            for _ in range(2):
                if not _is_waf_challenge((await self._render_paced(browser, url)).html):
                    break
            else:
                raise ScraperError(f"Avature ({self.company_slug}): the AWS WAF challenge did not pass")
        except Exception as exc:
            logger.warning(
                "Avature (%s): a session could not load the board: %s: %s",
                self.company_slug, type(exc).__name__, exc,
            )
            return False
        self._warm_browsers.add(id(browser))
        return True

    def close(self) -> None:
        """Release the connections ``get_description`` keeps open."""
        with self._detail_lock:
            finalizers, self._detail_finalizers = self._detail_finalizers, []
            for route in self._routes:
                route.http = route.cloak = None
        for finalizer in finalizers:
            finalizer()

    def _route_for(self, url: str) -> _Route:
        """The route whose pacer would start a request for ``url`` first, one
        refused lately only when all are, a spare only while every route of the
        board's own rests; ties take turns."""
        routes = self._routes
        if len(routes) == 1:
            return routes[0]
        start = next(self._turns) % len(routes)
        now = time.monotonic()
        return min(
            routes[start:] + routes[:start],
            key=lambda route: (
                route.rested_until > now, route.spare, route.expected_wait(url),
            ),
        )

    def _rest(
        self, route: _Route, url: str | None = None, seconds: float | None = None,
    ) -> bool:
        """Pass over ``route`` for ``seconds``, by default ``ROUTE_REST_SECONDS``;
        whether another route is free.

        ``url`` was refused for the address's rate limit: the route's pacer,
        shared with other boards, holds their requests through it too, unless
        another route of this board shares it and would be held as well.
        """
        if seconds is None:
            seconds = ROUTE_REST_SECONDS
        now = time.monotonic()
        route.rested_until = now + seconds
        hold = getattr(route.pacer, "hold", None)
        shared = any(other is not route and other.pacer is route.pacer for other in self._routes)
        if url is not None and hold is not None and not shared:
            hold(url, seconds)
        return any(other.rested_until <= now for other in self._routes)

    def _refused(
        self, route: _Route, url: str | None, switches: int, seconds: float | None = None,
    ) -> bool:
        """Rest ``route`` for ``seconds`` after a listing request refused for
        the rate limit at ``url``, or failed (``url`` None); whether to send the
        request again at once through another route.

        A single route does not rest: the backoff waits pace it.
        """
        if len(self._routes) < 2:
            return False
        free = self._rest(route, url, seconds)
        return free and switches < len(self._routes) - 1

    async def afetch(self) -> list[Job]:
        base = self._resolve_base_url()
        company = self.company_name or _company_from_base(base) or self.company_slug

        try:
            return await self._fetch_direct(base, company)
        except _BlockedTenantError:
            pass  # 406 — try the cheaper fallback first.
        except _ChallengedTenantError:
            # httpcloak cannot run the challenge's JavaScript either.
            return await self._fetch_refused_board(
                base, company,
                f"Avature ({base}) answered with an AWS WAF JavaScript challenge",
            )
        except _UntrustedTenantError:
            # A browser fetches a missing intermediate certificate itself.
            return await self._fetch_refused_board(
                base, company,
                f"Avature ({base}) sent a certificate that could not be verified",
            )

        # Cheap fallback: httpcloak's TLS+h2 fingerprint passes the LB on
        # ~80% of the previously 406-blocked tenants we sampled. No paid
        # service involved.
        try:
            return await self._fetch_via_httpcloak(base, company)
        except _BlockedTenantError:
            pass  # rare: even httpcloak couldn't get through.

        return await self._fetch_refused_board(
            base, company,
            f"Avature ({base}) refused the listing (406) to httpx and httpcloak",
        )

    async def _fetch_refused_board(
        self, base: str, company: str, refused: str,
    ) -> list[Job]:
        """Load a board that plain HTTP cannot read in the cloud browser.

        Without one, or when it fails, the board raises: it was refused, which
        says nothing about whether it has jobs.
        """
        if self.cloud_browser is None:
            raise ScraperError(
                f"{refused}; pass a `cloud_browser` to load it in a browser, "
                "or try another network through `proxy`"
            )
        try:
            return await self._fetch_via_browser(self.cloud_browser, base, company)
        except CompanyNotFoundError:
            raise
        except Exception as exc:
            raise ScraperError(f"{refused}; the cloud browser failed: {exc}") from exc

    async def _fetch_via_httpcloak(self, base: str, company: str) -> list[Job]:
        """TLS+h2 impersonation fallback. Free, ~1-10s/page, beats
        Avature's 406 LB block on ~80% of the tenants where httpx
        fails.

        Raises :class:`_BlockedTenantError` when even httpcloak gets
        406'd, the rare case that needs the cloud browser.
        """
        try:
            import httpcloak  # noqa: F401  — availability check
        except ImportError as exc:
            raise ScraperError(
                "Avature 406 fallback needs httpcloak — "
                "`pip install httpcloak`."
            ) from exc

        sem = asyncio.Semaphore(LISTING_CONCURRENCY * self._width)
        first = True

        async def page(url: str, offset: int) -> tuple[str, str]:
            nonlocal first
            async with sem:
                try:
                    read = await asyncio.to_thread(
                        self._fetch_page_via_httpcloak_sync, base, offset, url, first=first,
                    )
                except _BlockedTenantError:
                    if first or offset == 0:
                        # Refused at the start of the board or of a slice:
                        # escalate, rather than read the board without it.
                        raise
                    raise _ListingStoppedError("refused (406) through every route") from None
            first = False
            return read

        async def options(endpoint: str, body: dict[str, Any]) -> Any:
            async with sem:
                response = await asyncio.to_thread(
                    self._post_json_via_httpcloak_sync, endpoint, body
                )
            if response is None or response.status_code != 200:
                return None
            return json.loads(response.text)

        all_jobs = await self._read_board(page, options, base, company)
        self._reader = "httpcloak"

        # Same TLS fingerprint for detail enrichment so we don't lose
        # the descriptions we just unlocked. Best-effort — a single
        # detail failure must not throw away the listing row.
        if self.include_descriptions:
            sem = asyncio.Semaphore(DETAIL_CONCURRENCY * self._width)
            await asyncio.gather(*(
                self._enrich_with_detail_via_httpcloak(sem, job)
                for job in all_jobs
            ))
        return all_jobs

    def _fetch_page_via_httpcloak_sync(
        self, base: str, offset: int, url: str | None = None, *, first: bool | None = None,
    ) -> tuple[str, str]:
        """``(html, final URL)`` of one listing page. ``first`` is the board's
        first request, by default the one at offset 0."""
        if first is None:
            first = offset == 0
        target = url or _search_url(base)
        attempt = switches = 0
        while True:
            attempt += 1
            route = self._route_for(target)
            self._pace_sync(target, route)
            try:
                response = cloak_request(
                    "GET", target, route.address,
                    params=None if url else _pagination_params(base, offset),
                    headers=_BROWSER_HEADERS,
                    timeout=self.timeout,
                )
            except Exception as exc:
                if self._refused(route, None, switches):
                    switches += 1
                    attempt -= 1
                    continue
                raise ScraperError(
                    f"Avature ({base}) httpcloak fetch failed at "
                    f"offset={offset}: {exc}"
                ) from exc
            status = response.status_code
            if status == 406 and not first and offset < OFFSET_CAP:
                # Once the board has answered, 406 is the address's rate limit.
                if self._refused(route, target, switches):
                    switches += 1
                    attempt -= 1
                    continue
                wait = RATE_LIMIT_WAITS[min(attempt, len(RATE_LIMIT_WAITS)) - 1]
                if attempt >= MAX_RETRIES or wait > MAX_RETRY_AFTER:
                    break
                time.sleep(wait)
                continue
            if status == 429 or 500 <= status < 600:
                at_cap = offset >= OFFSET_CAP and _is_error_page(status, response.text)
                if not at_cap and self._refused(route, None, switches):
                    switches += 1
                    attempt -= 1
                    continue
                if status != 429 and attempt < MAX_RETRIES:
                    time.sleep(RETRY_BASE_DELAY * (2 ** attempt))
                    continue
            break
        if offset >= OFFSET_CAP and (
            response.status_code == 406 or _is_error_page(response.status_code, response.text)
        ):
            raise _OffsetCapError()
        if response.status_code == 406:
            raise _BlockedTenantError()
        if response.status_code == 404:
            raise CompanyNotFoundError(f"Avature tenant not found: {base}")
        if response.status_code != 200:
            raise ScraperError(
                f"Avature ({base}) httpcloak returned {response.status_code} "
                f"at offset={offset}"
            )
        return response.text, str(response.url or url or _search_url(base))

    async def _enrich_with_detail_via_httpcloak(
        self, sem: asyncio.Semaphore, job: Job,
    ) -> None:
        async def get(url: str) -> str | None:
            async with sem:
                return await asyncio.to_thread(self._get_page_via_httpcloak_sync, url)

        await self._read_detail(job, get)

    def _get_page_via_httpcloak_sync(self, url: str) -> str | None:
        try:
            response = self._http_get_via_httpcloak_sync(url)
        except Exception:
            return None
        if response is None or response.status_code != 200:
            return None
        return response.text

    def _http_get_via_httpcloak_sync(self, url: str):
        """One job page through a route's kept httpcloak session."""
        route = self._route_for(url)
        self._pace_sync(url, route)
        try:
            response = self._detail_session(route).get(url, headers=_BROWSER_HEADERS)
        except Exception:
            return None
        if getattr(response, "status_code", None) == 406:
            self._rest(route)
        return response

    def _detail_session(self, route: _Route) -> Any:
        """The httpcloak session job pages are read with through ``route``,
        opened on first use: each request through a proxy would otherwise
        open a connection."""
        import httpcloak

        with self._detail_lock:
            if route.cloak is None:
                session = httpcloak.Session(
                    timeout=max(1, math.ceil(self.timeout)), **cloak_options(route.address),
                )
                self._detail_finalizers.append(weakref.finalize(self, session.close))
                route.cloak = session
            return route.cloak

    def _get_page_sync(self, url: str) -> str | None:
        """One job page through a route's kept httpx client; None unless it
        answers 200."""
        route = self._route_for(url)
        with self._detail_lock:
            if route.http is None:
                client = httpx.Client(
                    timeout=self.timeout, follow_redirects=True, **client_options(route.address, sync=True),
                )
                self._detail_finalizers.append(weakref.finalize(self, client.close))
                route.http = client
            client = route.http
        self._pace_sync(url, route)
        try:
            response = client.get(url, headers=_BROWSER_HEADERS)
        except httpx.HTTPError:
            return None
        if response.status_code == 406:
            self._rest(route)
        return response.text if response.status_code == 200 else None

    def _post_json_via_httpcloak_sync(self, url: str, body: dict[str, Any]):
        route = self._route_for(url)
        self._pace_sync(url, route)
        try:
            return cloak_request(
                "POST", url, route.address, json=body, headers=_OPTIONS_HEADERS, timeout=self.timeout,
            )
        except Exception:
            return None

    async def _pace(self, url: str, route: _Route) -> None:
        if route.pacer is not None:
            await route.pacer.wait(url)

    def _pace_sync(self, url: str, route: _Route) -> None:
        if route.pacer is not None:
            route.pacer.wait_sync(url)

    async def _fetch_direct(self, base: str, company: str) -> list[Job]:
        async with contextlib.AsyncExitStack() as stack:
            clients: dict[int, httpx.AsyncClient] = {}

            def client_for(route: _Route) -> httpx.AsyncClient:
                """The listing's client through ``route``, opened on first use."""
                if id(route) not in clients:
                    client = httpx.AsyncClient(
                        timeout=self.timeout, follow_redirects=True, **client_options(route.address),
                    )
                    stack.push_async_callback(client.aclose)
                    clients[id(route)] = client
                return clients[id(route)]

            sem = asyncio.Semaphore(LISTING_CONCURRENCY * self._width)
            first = True

            async def page(url: str, offset: int) -> tuple[str, str]:
                nonlocal first
                async with sem:
                    read = await self._fetch_page(client_for, base, offset, url, first=first)
                first = False
                return read

            async def options(endpoint: str, body: dict[str, Any]) -> Any:
                async with sem:
                    route = self._route_for(endpoint)
                    await self._pace(endpoint, route)
                    response = await client_for(route).post(
                        endpoint, json=body, headers=_OPTIONS_HEADERS,
                    )
                if response.status_code != 200:
                    return None
                return response.json()

            all_jobs = await self._read_board(
                page, options, base, company, pages_ahead=PAGES_AHEAD,
            )
            self._reader = "httpx"

            # Per-job detail fetch — Avature's search-results page has
            # only title/location/department; everything else (description,
            # employment type, requisition id, posted date, full location)
            # lives on /JobDetail/. We fetch concurrently with a small
            # semaphore so a slow tenant doesn't stall the pipeline.
            if self.include_descriptions:
                sem = asyncio.Semaphore(DETAIL_CONCURRENCY * self._width)
                await asyncio.gather(*(
                    self._enrich_with_detail(client_for, sem, job)
                    for job in all_jobs
                ))
        return all_jobs

    async def _enrich_with_detail(
        self,
        client_for: Callable[[_Route], httpx.AsyncClient],
        sem: asyncio.Semaphore,
        job: Job,
    ) -> None:
        async def get(url: str) -> str | None:
            async with sem:
                route = self._route_for(url)
                await self._pace(url, route)
                try:
                    response = await client_for(route).get(url, headers=_BROWSER_HEADERS)
                except httpx.HTTPError:
                    return None  # Detail enrichment is best-effort; keep the search row.
            if response.status_code == 406:
                self._rest(route)
            return response.text if response.status_code == 200 else None

        await self._read_detail(job, get)

    async def _fetch_via_browser(
        self, browser: CloudBrowser, base: str, company: str,
    ) -> list[Job]:
        """The listing and detail flow, with each page rendered by ``browser``,
        or by a detail browser on one of the board's routes.

        A browser that runs code in its pages (``run_page``) also calls the
        filter values API, from a page of the board, with the cookies a
        challenge set. Otherwise only filters whose values the search form
        lists can split a capped board.
        """
        browsers = self._listing_browsers(browser)
        paces = [self._pace_of(each, base) for each in browsers]
        sems = [asyncio.Semaphore(BROWSER_DETAIL_CONCURRENCY) for _ in browsers]
        turns = itertools.count()

        async def page(url: str, offset: int) -> tuple[str, str]:
            at_cap = offset >= OFFSET_CAP
            waits = iter(
                [RETRY_BASE_DELAY * n for n in range(1, MAX_RETRIES)]
                if at_cap else BROWSER_RETRY_WAITS
            )
            # Browsers this page failed in since its last wait.
            failed: set[int] = set()
            while True:
                place = _first_turn(paces, failed, next(turns))
                pace = paces[place]
                try:
                    async with sems[place]:
                        await pace.turn()
                        rendered = await browsers[place].render(url)
                    if not at_cap and _is_waf_challenge(rendered.html):
                        # The render ended before the challenge reloaded the
                        # page, as the first one in a new session can.
                        raise ScraperError(f"Avature ({base}): the AWS WAF challenge did not pass")
                    return rendered.html, rendered.url or url
                except Exception as exc:
                    status = exc.status if isinstance(exc, PageStatusError) else None
                    # Past the cap, 406 is the cap's answer: it is asked again
                    # after a wait, in another browser.
                    if not at_cap and status in _REFUSED_STATUSES:
                        pace.rest()
                    failed.add(place)
                    if len(failed) < len(browsers) and not (at_cap and status in _CAP_STATUSES):
                        # Another browser loads it from another address now.
                        continue
                    if len(failed) == len(browsers):
                        failed.clear()
                    wait = next(waits, None)
                    if wait is None or wait > MAX_RETRY_AFTER:
                        # The bundled browsers raise on the 406 refusal.
                        if at_cap:
                            raise _OffsetCapError() from None
                        if offset == 0:
                            raise
                        raise _ListingStoppedError(f"{type(exc).__name__}: {exc}") from exc
                    # A session the provider ended is replaced at the next
                    # render. The wait leaves the browser to other pages.
                    await asyncio.sleep(wait)

        start = _paginated_search_url(base, 0)
        options = _paced([
            (_options_in_browser(each, start, self.timeout), pace)
            for each, pace in zip(browsers, paces, strict=True)
        ])
        # Pages ahead keep every browser busy while a walk reads one page.
        ahead = PAGES_AHEAD if len(browsers) > 1 else 0
        all_jobs = await self._read_board(page, options, base, company, pages_ahead=ahead)
        self._reader = "browser"
        self._board_url = board_url = _paginated_search_url(base, 0)

        if self.include_descriptions:
            pending = iter(all_jobs)

            async def read_with(session: CloudBrowser) -> None:
                # One job at a time, its widget included: see BROWSER_DETAIL_PAGES.
                if not await self._warm_up(session, board_url):
                    return
                for job in pending:
                    if self._browser_details >= BROWSER_DETAIL_PAGES:
                        return
                    await self._read_detail(
                        job, lambda url: self._get_detail_via_browser(session, url),
                    )

            await asyncio.gather(*(read_with(s) for s in (browser, *self.detail_browsers)))
        return all_jobs

    async def _get_detail_via_browser(self, browser: CloudBrowser, url: str) -> str | None:
        """A job page, or the widget it loads its body from, rendered in the
        browser and counted against ``BROWSER_DETAIL_PAGES``; None past it."""
        with self._browser_detail_lock:
            if self._browser_details >= BROWSER_DETAIL_PAGES:
                return None
            self._browser_details += 1
        try:
            page = (await self._render_paced(browser, url)).html
        except Exception:
            return None  # Detail enrichment is best-effort; keep the search row.
        if _is_waf_challenge(page):
            # The session passes the challenge again before its next page.
            self._warm_browsers.discard(id(browser))
            return None
        return page

    @property
    def reads_in_browser(self) -> bool:
        """Whether the board was read in the cloud browser, where its job pages
        load too."""
        return self._reader == "browser"

    def _pace_of(self, browser: CloudBrowser, url: str) -> _BrowserPace | _RoutePace:
        """The pace of the pages ``browser`` loads from the board at ``url``."""
        route = self._route_of(browser)
        return _RoutePace(self, route, url) if route is not None else _browser_pace(browser)

    def _route_of(self, browser: CloudBrowser) -> _Route | None:
        """The paced route of the board ``browser``'s pages leave through. A
        spare is paced as the board's own route, not as its address."""
        if proxy := route_proxy(browser.proxy):
            for route in self._routes:
                if route.proxy == proxy and route.pacer is not None and not route.spare:
                    return route
        return None

    def _listing_browsers(self, browser: CloudBrowser) -> list[CloudBrowser]:
        """``browser``, then each detail browser on another paced route of the
        board: listing pages are spread over their addresses."""
        found = [browser]
        routes = {id(self._route_of(browser))}
        for other in self.detail_browsers:
            route = self._route_of(other)
            if route is not None and id(route) not in routes:
                routes.add(id(route))
                found.append(other)
        return found

    async def _render_paced(self, browser: CloudBrowser, url: str) -> RenderedPage:
        """``url`` rendered at its turn of the pace of ``browser``'s address; a
        refusal rests every page and request sent from it."""
        pace = self._pace_of(browser, url)
        await pace.turn()
        try:
            return await browser.render(url)
        except PageStatusError as exc:
            if exc.status in _REFUSED_STATUSES:
                pace.rest()
            raise

    async def _read_detail(
        self, job: Job, get: Callable[[str], Awaitable[str | None]],
    ) -> bool:
        """Fill ``job`` from its page; False when ``get`` could not load it or
        the body it loads."""
        url = str(job.url)
        page = await get(url)
        if page is None:
            return False
        detail = _parse_detail(page, url)
        loaded = True
        if detail.widget is not None:
            body = await get(detail.widget)
            loaded = body is not None
            detail = _with_widget(detail, body)
        _apply_detail_to_job(job, detail)
        return loaded

    def _read_detail_sync(self, job: Job, get: Callable[[str], str | None]) -> bool:
        """:meth:`_read_detail` with a blocking ``get``."""
        url = str(job.url)
        page = get(url)
        if page is None:
            return False
        detail = _parse_detail(page, url)
        loaded = True
        if detail.widget is not None:
            body = get(detail.widget)
            loaded = body is not None
            detail = _with_widget(detail, body)
        _apply_detail_to_job(job, detail)
        return loaded

    async def _fetch_page(
        self,
        client_for: Callable[[_Route], httpx.AsyncClient],
        base: str,
        offset: int,
        url: str | None = None,
        *,
        first: bool = True,
    ) -> tuple[str, str]:
        """``(html, final URL)`` of one listing page. ``first`` is the board's
        first request; a slice of a capped board starts at offset 0 as well."""
        list_url = url or _paginated_search_url(base, offset)
        attempt = switches = 0
        while attempt < MAX_RETRIES:
            attempt += 1
            route = self._route_for(list_url)
            await self._pace(list_url, route)
            try:
                response = await client_for(route).get(list_url, headers=_BROWSER_HEADERS)
            except httpx.HTTPError as exc:
                if _host_does_not_resolve(exc) and not route.proxied:
                    # Avature drops the DNS record of a closed tenant.
                    raise CompanyNotFoundError(
                        f"Avature site not found: {base} (host does not resolve)"
                    ) from exc
                if first and _certificate_unverified(exc):
                    raise _UntrustedTenantError(base) from exc
                if (
                    first
                    and attempt == 1
                    and route.proxied
                    and await _host_is_gone(list_url)
                ):
                    # A proxy reports a host without an address as its own
                    # failure, such as a 500 to the tunnel request.
                    raise CompanyNotFoundError(
                        f"Avature site not found: {base} (host does not resolve)"
                    ) from exc
                if self._refused(route, None, switches):
                    switches += 1
                    attempt -= 1
                    continue
                if attempt == MAX_RETRIES:
                    raise ScraperError(
                        f"Avature fetch failed for {base} at offset={offset}: {exc}"
                    ) from exc
                await asyncio.sleep(RETRY_BASE_DELAY * attempt)
                continue
            if response.status_code == 404:
                raise CompanyNotFoundError(f"Avature site not found: {base}")
            if response.status_code == 200:
                return response.text, str(response.url)
            if response.headers.get("x-amzn-waf-action", "").lower() == "challenge":
                raise _ChallengedTenantError(base)
            if response.status_code == 406:
                if offset >= OFFSET_CAP:
                    raise _OffsetCapError()
                if not first and self._refused(route, list_url, switches):
                    # Once the board has answered, 406 is the rate limit of
                    # the address: another one sends the request now.
                    switches += 1
                    attempt -= 1
                    continue
                # Only the board's first request escalates to the fallback
                # clients once every retry fails.
                if attempt == MAX_RETRIES and first:
                    raise _BlockedTenantError(base)
                if attempt == MAX_RETRIES:
                    raise ScraperError(
                        f"Avature ({base}) returned 406 at offset={offset} "
                        f"after {MAX_RETRIES} retries"
                    )
                if first:
                    await asyncio.sleep(RETRY_BASE_DELAY * (2 ** attempt))
                    continue
                # Once the board has answered, 406 is Avature's rate limit
                # for the address, over all tenants. It lets the address
                # through once its recent requests fall under the limit.
                wait = RATE_LIMIT_WAITS[min(attempt, len(RATE_LIMIT_WAITS)) - 1]
                if wait > MAX_RETRY_AFTER:
                    raise RetryExhaustedError(
                        f"Avature ({base}) returned 406 at offset={offset} "
                        f"{attempt} times; the next try would wait {wait:,.0f}s"
                    )
                await asyncio.sleep(wait)
                continue
            if response.status_code == 429 or 500 <= response.status_code < 600:
                seconds = retry_after_seconds(response.headers)
                at_cap = offset >= OFFSET_CAP and _is_error_page(
                    response.status_code, response.text,
                )
                if not at_cap and self._refused(
                    route,
                    None if seconds is None else list_url,
                    switches,
                    None if seconds is None else min(seconds, MAX_RETRY_AFTER),
                ):
                    # Another address sends it now; one that asked for a wait
                    # rests that long, no longer than the cap.
                    switches += 1
                    attempt -= 1
                    continue
                if seconds is not None and seconds > MAX_RETRY_AFTER:
                    raise RetryExhaustedError(
                        f"Avature ({base}) returned {response.status_code} at "
                        f"offset={offset} and asked to retry after {seconds:,.0f}s"
                    )
                if attempt == MAX_RETRIES:
                    if offset >= OFFSET_CAP and _is_error_page(
                        response.status_code, response.text,
                    ):
                        raise _OffsetCapError()
                    raise ScraperError(
                        f"Avature ({base}) returned {response.status_code} at "
                        f"offset={offset} after {MAX_RETRIES} retries"
                    )
                await asyncio.sleep(
                    seconds if seconds is not None else RETRY_BASE_DELAY * (2 ** attempt)
                )
                continue
            raise ScraperError(
                f"Avature ({base}) returned {response.status_code} at offset={offset}"
            )
        raise ScraperError(f"Avature ({base}) exhausted retries at offset={offset}")

    async def _read_board(
        self,
        fetch: _PageFetch,
        options: _OptionsFetch | None,
        base: str,
        company: str,
        *,
        pages_ahead: int = 0,
    ) -> list[Job]:
        """Every job of the board, split by search filter past ``OFFSET_CAP``."""
        board = _Board(fetch, base, company, pages_ahead=pages_ahead)
        url = _paginated_search_url(base, 0)
        listing = await self._walk(board, url)
        _keep(board.jobs, listing.jobs)
        if listing.capped:
            logger.info(
                "Avature (%s): the listing refuses offsets past %d after %d jobs; "
                "reading it one search filter value at a time",
                base, OFFSET_CAP, len(listing.jobs),
            )
            board.filters = await _search_filters(
                listing.first_html, listing.first_url, options,
            )
            # A filter the board URL already sets keeps its value.
            preset = frozenset(key for key, _ in parse_qsl(urlparse(_search_url(base)).query))
            await self._split(board, _landed_search(url, listing.first_url), listing, preset)
        return list(board.jobs.values())

    async def _split(
        self, board: _Board, url: str, listing: _Listing, applied: frozenset[str],
    ) -> set[str]:
        """Read a capped search one filter value at a time; return the ids read.

        A filter is enough once the jobs the capped walk read turned up in its
        slices. Otherwise the next filter is read as well, since a job without
        a value for the filter is in none of its slices. A search no filter
        splits is read sorted by posting date both ways.
        """
        found = {j.ats_id for j in listing.jobs}
        missing = set(found)
        slack = len(found) * COVERAGE_SLACK
        for name, values in board.filters:
            if name in applied:
                continue
            parts = await _run_all([
                self._read_slice(
                    board, _with_query(url, [(name, value)]), listing, applied | {name},
                )
                for value in values
            ])
            for ids in parts:
                found |= ids
                missing -= ids
            if len(missing) <= slack:
                return found
        ids, complete = await self._read_both_ways(board, url, listing)
        if complete:
            return found | ids
        found |= ids
        logger.warning(
            "Avature (%s): a search filtered on %s stops at offset %d and no "
            "filter splits it; %d of its first %d jobs are in no slice, so "
            "jobs after them may be missing",
            board.base, sorted(applied) or "nothing", OFFSET_CAP, len(missing),
            len(listing.jobs),
        )
        return found

    async def _read_both_ways(
        self, board: _Board, url: str, listing: _Listing,
    ) -> tuple[set[str], bool]:
        """Read the capped search at ``url`` oldest first, then newest first
        until it meets what the first walk read; return the ids read and
        whether they are all the search's jobs."""
        match = _SORT_PARAM_RE.search(listing.first_html)
        if match is None:
            return set(), False
        param = match.group(1)

        def ordered(way: str) -> str:
            return _with_query(url, [(param, _SORT_KEY), (f"{param}Direction", way)])

        oldest = await self._walk(board, ordered("ASC"))
        _keep(board.jobs, oldest.jobs)
        read = {job.ats_id for job in oldest.jobs}
        if not oldest.capped:
            return read, True
        newest = await self._walk(
            board, ordered("DESC"),
            meet={job.ats_id: place for place, job in enumerate(oldest.jobs)},
        )
        _keep(board.jobs, newest.jobs)
        read |= {job.ats_id for job in newest.jobs}
        if newest.jobs[:1] and newest.jobs[0].ats_id == oldest.jobs[0].ats_id:
            # The search ignores the order.
            return read, False
        return read, newest.met or not newest.capped

    async def _read_slice(
        self, board: _Board, url: str, parent: _Listing, applied: frozenset[str],
    ) -> set[str]:
        listing = await self._walk(board, url, parent=parent)
        _keep(board.jobs, listing.jobs)
        if listing.repeats_parent:
            return set()
        if listing.capped:
            return await self._split(board, url, listing, applied)
        return {j.ats_id for j in listing.jobs}

    async def _walk(
        self,
        board: _Board,
        url: str,
        *,
        parent: _Listing | None = None,
        meet: dict[str, int] | None = None,
    ) -> _Listing:
        """Page through the search at ``url`` until its last page or the cap.

        A search that lists the first two pages and the last page of
        ``parent`` as ``parent`` does stops there with ``repeats_parent`` set.
        ``meet`` places each job an oldest-first walk of the search read. A
        newest-first walk stops, with ``met`` set, once it lists a job placed
        before the first such job it listed. Jobs posted the same day can
        come in the same order both ways: a walk entering them at the first
        read one reaches the unread ones before it comes back past it.
        """
        base = board.base
        listing = _Listing()
        seen: set[str] = set()
        first_met: int | None = None
        page_size = _page_size(base)
        offset, target = 0, url
        # Pages asked for ahead, by where they sit in the search.
        ahead: dict[tuple[Any, ...], asyncio.Future[tuple[str, str]]] = {}
        try:
            for page_num in range(MAX_PAGES):
                pending = ahead.pop(_page_key(target, offset), None)
                try:
                    html_text, page_url = await (
                        pending if pending is not None else board.fetch(target, offset)
                    )
                except _OffsetCapError:
                    listing.capped = True
                    return listing
                except _ListingStoppedError as exc:
                    raise ScraperError(
                        f"Avature ({base}): the listing page at offset={offset} could not "
                        f"be loaded after {len(listing.jobs)} jobs: {exc}"
                    ) from exc
                page_jobs = self._parse_page(html_text, base, board.company)
                if page_num == 0:
                    listing.first_html, listing.first_url = html_text, page_url
                    if not page_jobs:
                        _check_empty_listing(html_text, page_url, base)
                elif not page_jobs and offset >= OFFSET_CAP:
                    # A browser shows the 406 refusal as a page without jobs.
                    listing.capped = True
                    return listing
                elif not page_jobs and not _PORTAL_META_RE.search(html_text):
                    # A challenge a browser did not get past, or a page from
                    # in front of the site: not the end of the listing.
                    raise ScraperError(
                        f"Avature ({base}) answered a page that is not an Avature "
                        f"listing at offset={offset} after {len(listing.jobs)} jobs"
                    )
                new = [j for j in page_jobs if j.ats_id not in seen]
                if not new:
                    return listing
                seen.update(j.ats_id for j in new)
                listing.jobs.extend(new)
                if meet is not None:
                    for job in page_jobs:
                        place = meet.get(job.ats_id)
                        if place is None:
                            continue
                        if first_met is None:
                            first_met = place
                        elif place < first_met:
                            listing.met = True
                    if listing.met:
                        return listing
                if offset < OFFSET_CAP:
                    listing.tail = (offset, [j.ats_id for j in page_jobs])
                if page_num < 2:
                    listing.head = [j.ats_id for j in listing.jobs]
                following = _next_page(
                    html_text, page_url, offset, len(page_jobs), page_size
                )
                if following is None:
                    return listing
                if (
                    page_num == 1
                    and parent is not None
                    and listing.head == parent.head
                    and await self._lists_tail_of(board, url, parent, offset)
                ):
                    listing.repeats_parent = True
                    return listing
                step = following[0] - offset
                offset, link = following
                target = link or _with_query(url, _pagination_items(base, offset))
                if page_num >= 1 and meet is None and step > 0:
                    for later in range(offset + step, offset + step * (board.pages_ahead + 1), step):
                        if later >= OFFSET_CAP:
                            break
                        later_target = _at_offset(target, offset, later)
                        key = _page_key(later_target, later) if later_target else None
                        if key is not None and key not in ahead:
                            ahead[key] = asyncio.ensure_future(board.fetch(later_target, later))
            raise _page_guard_error(base, len(listing.jobs))
        finally:
            for pending in ahead.values():
                pending.cancel()
            await asyncio.gather(*ahead.values(), return_exceptions=True)

    async def _lists_tail_of(
        self, board: _Board, url: str, parent: _Listing, read_to: int,
    ) -> bool:
        """Whether the search at ``url`` lists ``parent``'s last page read at
        the same offset. Pages up to ``read_to`` already match."""
        if parent.tail is None:
            return False
        offset, ids = parent.tail
        if offset <= read_to:
            return True
        try:
            html_text, _ = await board.fetch(
                _with_query(url, _pagination_items(board.base, offset)), offset,
            )
        except (_ListingStoppedError, _OffsetCapError):
            return False
        page = [j.ats_id for j in self._parse_page(html_text, board.base, board.company)]
        # The page may hold more rows than the parent's page link asked for.
        return bool(ids) and page[:len(ids)] == ids

    def _resolve_base_url(self) -> str:
        slug = self.company_slug
        if slug.startswith(("http://", "https://")):
            return slug.rstrip("/")
        return f"https://{slug}.avature.net"

    def _parse_page(self, html_text: str, base: str, company: str) -> list[Job]:
        try:
            from bs4 import BeautifulSoup
        except ImportError as exc:  # pragma: no cover
            raise ScraperError(
                "Avature scraper requires beautifulsoup4. Install with "
                "`pip install ats-scrapers[scrapers]` or `pip install beautifulsoup4`."
            ) from exc

        soup = BeautifulSoup(html_text, "html.parser")
        # Strategy: find all job-detail anchors, then for each walk up to
        # the nearest wrapping container
        # (article / div / li / tr). The wrapper is where title/location/
        # department live as sibling elements. This handles all tenant
        # markups (Bloomberg `article--result`, IBM `div.job-item`, etc.)
        # without maintaining a per-tenant selector list.
        anchors = soup.find_all(
            "a", href=lambda h: bool(h) and _is_detail_href(str(h))
        )
        seen_ids: set[str] = set()
        jobs: list[Job] = []
        for anchor in anchors:
            # Walk up to the first sensible container.
            container = anchor.find_parent(["article", "li", "tr"]) or anchor.find_parent(
                "div",
                class_=lambda v: bool(v) and any(
                    k in str(v).lower() for k in ("job", "result", "listing", "article")
                ),
            )
            element = container or anchor
            job = _parse_job_element(element, anchor, base, company)
            if job is None or job.ats_id in seen_ids:
                continue
            seen_ids.add(job.ats_id)
            jobs.append(job)
        return jobs


def _parse_job_element(
    element: object, anchor: object, base: str, company: str
) -> Job | None:
    href = (anchor.get("href") or "").strip()  # type: ignore[union-attr]
    if not href or not _is_detail_href(href):
        return None

    # Build absolute URL.
    url = (
        href
        if href.startswith(("http://", "https://"))
        else _join_avature_url(base, href)
    )

    # Job ID = path tail for JobDetail/ProjectDetail pages, ``jobId`` for
    # ``JobDetail?jobId=N`` links, or pipelineId for the
    # SearchJobsMaps/PipelineDetail variant.
    parsed_href = urlparse(href)
    query = parse_qs(parsed_href.query)
    ats_id = (query.get("pipelineId") or [""])[0]
    if not ats_id:
        ats_id = href.rsplit("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]
        if ats_id == "JobDetail":
            ats_id = (query.get("jobId") or [""])[0]
    if not ats_id:
        return None

    # Title preference order:
    # 1. A heading inside the wrapper (`<h2>` / `<h3>`).
    # 2. An element with a *title* class.
    # 3. The anchor text itself — fine when the anchor IS the title link
    #    (Bloomberg, IBM), useless when it's an "Apply" button (skip those).
    title = ""
    title_el = (
        element.find(["h2", "h3"])  # type: ignore[union-attr]
        or element.find(  # type: ignore[union-attr]
            class_=lambda v: bool(v) and "title" in str(v).lower()
        )
    )
    if title_el is not None:
        title = title_el.get_text(strip=True)
    if not title:
        anchor_text = anchor.get_text(strip=True)  # type: ignore[union-attr]
        if anchor_text.lower() in _PSEUDO_TITLES:
            return None
        title = anchor_text
    title = re.sub(r"\s+", " ", title).strip()
    if not title or title.lower() in _PSEUDO_TITLES:
        return None

    location, country_iso = _listed_place(element)

    # Department: class contains "department" or "category".
    department: str | None = None
    dept_el = element.find(  # type: ignore[union-attr]
        class_=lambda v: bool(v) and any(
            k in str(v).lower() for k in ("department", "category")
        )
    )
    if dept_el is not None:
        department = (
            re.sub(r"\s+", " ", dept_el.get_text(strip=True)).strip() or None
        )

    return Job(
        url=url,
        title=title,
        company=company,
        ats_type=ATSType.AVATURE,
        ats_id=ats_id,
        location=location,
        country_iso=country_iso,
        department=department,
        posted_at=None,
        fetched_at=datetime.now(UTC),
    )


# The parts of a result's line of facts: "Cambodia", "Woodstock, Virginia, United States", "Ref #147986".
_FACT_LINE_CLASSES = ("__subtitle", "tpad05")
# A part named for its place: "list-item-jobCountry", "list-item-town".
_PLACE_CLASS_RE = re.compile(r"(?i)(?:^|[-_]|job)(country|state|town|city|location)$")
_FACT_LABEL_RE = re.compile(r"(?i)^(country|state|city|(?:work |job |office )?locations?)\s*:\s*(.+)$")
_LOCATION_PREFIX_RE = re.compile(r"(?i)^locations?\s*:\s*")
_ZIP_RE = re.compile(r",\s*\d{5}(?:-\d{4})?$")
_PLACE_SEPARATOR_RE = re.compile(r"\s*(?:,|\s·\s|\s-\s)\s*")
_FACT_SEPARATOR_RE = re.compile(r"\s[|•]\s")
_IN_COUNTRY_RE = re.compile(r"^([^()]+?)\s*\([^()]+\)$")
# "Irvine, CA", "High Point, North Carolina", "Brisbane, QLD": a town and its state or province.
_STATES = US_STATE_CODES | {
    "AB", "BC", "MB", "NB", "NL", "NS", "ON", "PE", "QC", "SK", "ACT", "NSW", "NT", "QLD", "SA", "TAS", "VIC",
}
_STATE_NAMES = frozenset({
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado", "connecticut", "delaware",
    "district of columbia", "florida", "georgia", "hawaii", "idaho", "illinois", "indiana", "iowa", "kansas",
    "kentucky", "louisiana", "maine", "maryland", "massachusetts", "michigan", "minnesota", "mississippi",
    "missouri", "montana", "nebraska", "nevada", "new hampshire", "new jersey", "new mexico", "new york",
    "north carolina", "north dakota", "ohio", "oklahoma", "oregon", "pennsylvania", "rhode island",
    "south carolina", "south dakota", "tennessee", "texas", "utah", "vermont", "virginia", "washington",
    "west virginia", "wisconsin", "wyoming",
    "alberta", "british columbia", "manitoba", "new brunswick", "newfoundland and labrador", "nova scotia",
    "ontario", "prince edward island", "quebec", "québec", "saskatchewan",
})


def _listed_place(element: Any) -> tuple[str | None, str | None]:
    """The place of a search result, and its country when the text names it: an element with a "location"
    class, a labelled value ("Location: Zhuhai, Guangdong"), the column under a "Location(s)" heading, or the
    part of the line of facts that is a place."""
    named = element.find(class_=lambda v: bool(v) and "location" in str(v).lower())
    text = " ".join(named.get_text(strip=True).split()) if named is not None else ""
    text = _LOCATION_PREFIX_RE.sub("", text)
    text = text or _labelled_place(element) or _column_place(element) or ""
    country = _place_country(text)
    if country is None:
        lines = element.find_all(class_=lambda v: bool(v) and str(v).lower().endswith(_FACT_LINE_CLASSES))
        fact = next(filter(None, map(_place_in_facts, lines)), None) or _place_by_class(element)
        text, country = text or fact or "", _place_country(fact or "")
    return text or None, country


def _flat(element: Any) -> str:
    return " ".join(element.get_text(" ", strip=True).split())


def _labelled_place(element: Any) -> str | None:
    for label in element.find_all(class_=lambda v: bool(v) and str(v).lower().endswith("__label")):
        if _flat(label).lower().rstrip(": ") not in _LOCATION_LABELS:
            continue
        value = label.find_next_sibling()
        if value is not None and (text := _flat(value)):
            return text
    icon = element.find("img", alt=lambda v: bool(v) and v.lower().rstrip(": ") in _LOCATION_LABELS)
    value = icon.find_next_sibling() if icon is not None else None
    return _flat(value) or None if value is not None else None


def _column_place(element: Any) -> str | None:
    table = element.find_parent("table") if element.name == "tr" else None
    head = table.find("thead") if table is not None else None
    if head is None:
        return None
    for heading, cell in zip(head.find_all("th"), element.find_all(["th", "td"], recursive=False), strict=False):
        if _flat(heading).lower() in _LOCATION_LABELS:
            return _flat(cell) or None
    return None


def _place_in_facts(line: Any) -> str | None:
    """The place among a result's facts, whose order and meaning each site chooses: a part named for a place by its
    class or label, else the one part that names a country or a town and its state. Two places give none."""
    leaves = [part for part in line.find_all(["span", "li"]) if part.find(["span", "li"]) is None]
    parts: dict[str, str] = {}
    texts: list[str] = []
    label = ""
    for leaf in leaves:
        if not (text := _flat(leaf).rstrip(".,;").strip()):
            continue
        before, label = label, text.lower().rstrip(": ")
        if before in _LOCATION_LABELS:
            parts.setdefault("location", text)
        kinds = [match[1].lower() for name in leaf.get("class") or [] if (match := _PLACE_CLASS_RE.search(name))]
        if labelled := _FACT_LABEL_RE.match(text):
            kinds, text = [labelled[1].lower().rpartition(" ")[2].rstrip("s")], labelled[2]
        if kinds and parts.setdefault(kinds[0], text) != text:
            return None
        texts.append(text)
    if parts:
        order = ("location", "town", "city", "state", "country")
        named = ", ".join(dict.fromkeys(parts[kind] for kind in order if kind in parts))
        countries = {text for text in texts if _place_country(text)}
        # "Remote" as the place, beside "United States".
        return f"{named}, {countries.pop()}" if len(countries) == 1 and not _place_country(named) else named
    if not texts:
        texts = [text for part in _FACT_SEPARATOR_RE.split(_flat(line)) if (text := part.strip(" .,;"))]
    places = [text for text in texts if _is_place(text)]
    return places[0] if len(set(places)) == 1 else None


def _place_by_class(element: Any) -> str | None:
    """The one country the result names in parts named for a place."""
    named = {text for leaf in element.find_all("span", class_=_PLACE_CLASS_RE) if _place_country(text := _flat(leaf))}
    return named.pop() if len(named) == 1 else None


def _is_place(text: str) -> bool:
    if _place_country(text):
        return True
    town, comma, state = text.rpartition(", ")
    return bool(comma and town) and "," not in town and (state in _STATES or state.lower() in _STATE_NAMES)


def _place_country(text: str) -> str | None:
    """The country a place's text names in full, first or last: "Woodstock, Virginia, United States",
    "India, Bangalore", "Mexico · Guanajuato · LEÓN GTO", "Romania (Bucharest)"."""
    if not text or len(text) > 120 or re.search(r"[;|]", text):
        return None
    text = _ZIP_RE.sub("", text)
    if match := _IN_COUNTRY_RE.match(text):
        text = match[1]
    if text.lower() != "georgia" and (code := country_from_name(text, alpha3=False)):
        return code
    if code := label_country(text):
        return code
    parts = _PLACE_SEPARATOR_RE.split(text)
    first = parts[0].strip() if len(parts) > 1 else ""
    # "Jamaica, New York" and "Lebanon, OH" are towns.
    if first.lower() == "georgia" or any(
        part in _STATES or part.lower() in _STATE_NAMES or country_from_name(part, alpha3=False)
        for part in parts[1:]
    ):
        return None
    return country_from_name(first, alpha3=False)


def _search_url(base: str) -> str:
    """Return the SearchJobs URL for default and custom-path portals."""
    parsed = urlparse(base)
    path = parsed.path.rstrip("/")
    lowered = path.lower()
    if lowered.endswith(_LISTING_PAGES):
        search_path = f"{path}/"
    elif not path or path.lstrip("/") in _LOCALE_PREFIXES:
        search_path = f"{path}/careers/SearchJobs/"
    else:
        search_path = f"{path}/SearchJobs/"
    return urlunparse(
        (parsed.scheme, parsed.netloc, search_path, "", parsed.query, parsed.fragment)
    )


def _landed_search(asked: str, landed: str) -> str:
    """The search ``asked`` on the page it redirected to. A portal that drops
    the query on the way would make every filtered slice the whole search."""
    request, page = urlparse(asked), urlparse(landed)
    if not page.netloc or (page.netloc, page.path.rstrip("/")) == (
        request.netloc, request.path.rstrip("/"),
    ):
        return asked
    landed_search = urlunparse(page._replace(path=page.path.rstrip("/") + "/", fragment=""))
    return _with_query(landed_search, parse_qsl(request.query, keep_blank_values=True))


_OFFSET_PARAM_RE = re.compile(r"^(?:job|project|pipeline|folder)Offset$")
# A query's parameters: ``&`` or ``;`` between them, as Avature's links use both.
_QUERY_ITEM_RE = re.compile(r"[^&;]+")


def _at_offset(url: str, offset: int, later: int) -> str | None:
    """``url``, the page at ``offset``, with ``later`` in its place; ``None``
    when the offset is not one parameter of it."""
    parsed = urlparse(url)
    items = _QUERY_ITEM_RE.findall(parsed.query)
    places = [
        i for i, item in enumerate(items)
        if _OFFSET_PARAM_RE.match(item.partition("=")[0]) and item.partition("=")[2] == str(offset)
    ]
    if len(places) != 1:
        return None
    name = items[places[0]].partition("=")[0]
    query = re.sub(
        rf"(^|[&;]){re.escape(name)}={offset}(?=$|[&;])", rf"\g<1>{name}={later}", parsed.query,
    )
    return urlunparse(parsed._replace(query=query))


def _page_key(url: str, offset: int) -> tuple[Any, ...]:
    """Where a listing page sits: its search, whatever the order of the query,
    and its offset."""
    parsed = urlparse(url)
    params = sorted(
        item.partition("=")[::2] for item in _QUERY_ITEM_RE.findall(parsed.query)
        if not _OFFSET_PARAM_RE.match(item.partition("=")[0])
    )
    return (parsed.netloc.lower(), parsed.path.rstrip("/"), tuple(params), offset)


def _paginated_search_url(base: str, offset: int) -> str:
    """Build a listing URL while preserving tenant-specific query params."""
    return _with_query(_search_url(base), _pagination_items(base, offset))


def _pagination_items(base: str, offset: int) -> list[tuple[str, str]]:
    return [(key, str(value)) for key, value in _pagination_params(base, offset).items()]


def _with_query(url: str, items: list[tuple[str, str]]) -> str:
    """``url`` with ``items`` appended to its query, replacing same-name params."""
    parsed = urlparse(url)
    keys = {key for key, _ in items}
    query = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if key not in keys
    ]
    return urlunparse(parsed._replace(query=urlencode([*query, *items])))


def _keep(jobs: dict[str, Job], found: list[Job]) -> None:
    for job in found:
        jobs.setdefault(job.ats_id, job)


async def _run_all(aws: list[Awaitable[set[str]]]) -> list[set[str]]:
    """Await ``aws`` together. When one fails, the others are cancelled and
    awaited before the error is raised, so none outlives the client."""
    tasks = [asyncio.ensure_future(aw) for aw in aws]
    try:
        return await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _search_filters(
    html_text: str, page_url: str, options: _OptionsFetch | None,
) -> list[tuple[str, list[str]]]:
    """``(param, values)`` of each filter of the search form, fewest values first.

    A select lists its values, or (``731[]``) the form loads them as you type
    from the values API, which ``options`` calls. Filters with one value or
    more than ``MAX_SPLIT_VALUES`` are left out. Two-value filters (remote or
    not, full or part time) come last: one of their slices is usually nearly
    the whole search.
    """
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html_text, "html.parser")
    datasources = _datasources(soup) if options is not None else {}
    found: list[tuple[str, list[str]]] = []
    for form in soup.find_all("form"):
        action = urlparse(str(form.get("action") or "")).path.rstrip("/").lower()
        if form.get("role") != "search" and not action.endswith(_LISTING_PAGES):
            continue
        for select in form.find_all("select"):
            name = str(select.get("name") or "")
            if not name:
                continue
            values = [
                str(option.get("value")).strip()
                for option in select.find_all("option")
                if str(option.get("value") or "").strip()
            ]
            settings = datasources.get(name.removesuffix("[]"))
            if not values and settings is not None and options is not None:
                values = await _datasource_values(options, page_url, name, settings)
            values = list(dict.fromkeys(values))
            if 2 <= len(values) <= MAX_SPLIT_VALUES:
                found.append((name, values))
    return sorted(found, key=lambda item: (len(item[1]) == 2, len(item[1])))


# Sends JSON from inside a page and hands back the answer, aborted after
# ``ms`` milliseconds.
_POST_JSON_IN_PAGE = """async ([url, body, ms]) => {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), ms);
    try {
        const response = await fetch(url, {
            method: "POST",
            headers: {"Content-Type": "application/json", "X-Requested-With": "XMLHttpRequest"},
            body: JSON.stringify(body),
            signal: controller.signal,
        });
        return {status: response.status, text: await response.text()};
    } finally {
        clearTimeout(timer);
    }
}"""


def _options_in_browser(
    browser: CloudBrowser, start: str, timeout: float,
) -> _OptionsFetch | None:
    """The values API called from a page of ``browser`` opened at ``start``;
    None for a browser that runs no code in its pages."""
    run_page = getattr(browser, "run_page", None)
    if run_page is None:
        return None
    ms = timeout * 1000

    async def options(endpoint: str, body: dict[str, Any]) -> Any:
        async def post(page: Any) -> Any:
            response = await page.goto(start, wait_until="domcontentloaded", timeout=ms)
            status = getattr(response, "status", None)
            if status in _REFUSED_STATUSES:
                raise PageStatusError(f"Avature: answered {status} for {start}", status=status)
            if response is not None and response.headers.get("x-amzn-waf-action") == "challenge":
                # The challenge solves itself, then reloads the page. A page
                # that never goes quiet is asked all the same.
                with contextlib.suppress(Exception):
                    await page.wait_for_load_state("networkidle", timeout=ms)
            return await page.evaluate(_POST_JSON_IN_PAGE, [endpoint, body, ms])

        answer = await run_page(post)
        status = answer.get("status") if isinstance(answer, dict) else None
        if status in _REFUSED_STATUSES:
            raise PageStatusError(f"Avature: answered {status} for {endpoint}", status=status)
        if not isinstance(answer, dict) or answer.get("status") != 200:
            return None
        return json.loads(str(answer.get("text") or ""))

    return options


def _paced(
    calls: Sequence[tuple[_OptionsFetch | None, _BrowserPace | _RoutePace]],
) -> _OptionsFetch | None:
    """The values API of each browser, at its pace: a call loads a page in the
    browser that would start one first. A call that fails in one browser goes
    to another one; a refusal also rests that browser's pace. Refused in every
    browser it is asked again after a wait. A filter whose values never come
    is left out of the split."""
    usable = [(fetch, pace) for fetch, pace in calls if fetch is not None]
    if not usable:
        return None
    paces = [pace for _, pace in usable]
    turns = itertools.count()

    async def paced(endpoint: str, body: dict[str, Any]) -> Any:
        waits = iter(BROWSER_RETRY_WAITS)
        refused: set[int] = set()
        failed: set[int] = set()
        while True:
            place = _first_turn(paces, refused | failed, next(turns))
            fetch, pace = usable[place]
            await pace.turn()
            error: Exception | None = None
            try:
                answer = await fetch(endpoint, body)
            except PageStatusError as exc:
                error = exc
                if exc.status in _REFUSED_STATUSES:
                    pace.rest()
                    refused.add(place)
                else:
                    failed.add(place)
            except Exception as exc:
                error = exc
                failed.add(place)
            else:
                if answer is not None:
                    return answer
                failed.add(place)
            if len(refused | failed) < len(usable):
                continue
            wait = next(waits, None) if refused else None
            if wait is None or wait > MAX_RETRY_AFTER:
                if error is not None:
                    raise error
                return None
            refused.clear()
            await asyncio.sleep(wait)

    return paced


def _datasources(soup: Any) -> dict[str, dict[str, Any]]:
    """Settings of the values API for each form field id that uses it."""
    meta = soup.find("meta", attrs={"name": "avature.wizard.registrars"})
    try:
        wizards = json.loads(str(meta.get("content") or "")) if meta else []
    except ValueError:
        return {}
    found: dict[str, dict[str, Any]] = {}
    for wizard in wizards if isinstance(wizards, list) else []:
        fields = wizard.get("fields") if isinstance(wizard, dict) else None
        for item in fields if isinstance(fields, list) else []:
            if not isinstance(item, dict):
                continue
            for registrar in item.get("registrars") or []:
                if (
                    isinstance(registrar, dict)
                    and registrar.get("name") == "DatasetSingleColumnFieldOptionsDatasource"
                    and isinstance(registrar.get("settings"), dict)
                ):
                    found[str(item.get("fieldId"))] = registrar["settings"]
    return found


async def _datasource_values(
    options: _OptionsFetch, page_url: str, name: str, settings: dict[str, Any],
) -> list[str]:
    """Every value of the filter ``name``, or none past ``MAX_SPLIT_VALUES``."""
    parsed = urlparse(page_url)
    portal = str(settings.get("portalUrlPath") or "")
    if not portal.startswith("/"):
        portal = re.split(r"/(?:searchjobs|alljobs)", parsed.path, maxsplit=1, flags=re.IGNORECASE)[0]
    endpoint = f"{parsed.scheme}://{parsed.netloc}{portal.rstrip('/')}/{_OPTIONS_API}"
    body = {
        "fieldId": name.removesuffix("[]"),
        "datasetFieldSchemaFieldId": settings.get("datasetSchemaFieldId"),
        "schemaFieldIdToUseForIndirectFiltering": settings.get(
            "schemaFieldIdToUseForIndirectFiltering"
        ),
        "filters": settings.get("datasetFilters") or [],
        "optionFormatComponents": settings.get("optionFormatComponents") or [],
        "searchIds": None,
        "currentOptionsIds": [],
        "page": 1,
        "limit": MAX_SPLIT_VALUES,
        "searchText": None,
        "exactMatch": False,
        "datasetSchemaSpecId": settings.get("datasetSchemaSpecId"),
    }
    try:
        payload = await options(endpoint, body)
    except Exception:
        return []
    if not isinstance(payload, dict) or payload.get("more"):
        return []
    results = payload.get("results")
    if not isinstance(results, list):
        return []
    return [
        str(item["id"])
        for item in results
        if isinstance(item, dict) and item.get("id") is not None
    ]


def _page_size(base: str) -> int:
    return MAP_PAGE_SIZE if _is_map_search(base) else PAGE_SIZE


def _page_guard_error(base: str, found: int) -> ScraperError:
    return ScraperError(
        f"Avature ({base}) still lists new jobs after {MAX_PAGES} pages "
        f"({found} jobs); refusing to return a partial list"
    )


def _next_page(
    html_text: str, page_url: str, offset: int, rows: int, page_size: int,
) -> tuple[int, str | None] | None:
    """``(offset, url)`` of the listing page after ``offset``, or None after
    the last. ``url`` is None when the page should be built from the base.
    Links are relative to ``page_url``, the address that served the page.

    The page's own pagination link leads: some portals serve fewer rows than
    ``jobRecordsPerPage`` asks for (6 instead of 12), page by
    ``projectOffset``, or redirect to a host that drops the query. A page
    without such a link continues only when it is full.
    """
    links = [
        (int(number), urljoin(page_url, html.unescape(href)))
        for href, number in _PAGE_LINK_RE.findall(html_text)
        if int(number) > offset
    ]
    if links:
        return min(links)
    if rows >= page_size:
        return offset + page_size, None
    return None


def _pagination_params(base: str, offset: int) -> dict[str, int]:
    if _is_map_search(base):
        return {"pipelineOffset": offset}
    return {"jobOffset": offset, "jobRecordsPerPage": PAGE_SIZE}


def _is_map_search(base: str) -> bool:
    path = urlparse(_search_url(base)).path.rstrip("/").lower()
    return path.endswith("/searchjobsmaps")


def _is_detail_href(href: str) -> bool:
    # Share links (mailto:, social sites) carry a job URL in their query, so
    # only the path counts.
    parsed = urlparse(href)
    if parsed.scheme not in ("", "http", "https"):
        return False
    path = f"{parsed.path}/"
    return any(f"/{page}/" in path for page in _DETAIL_PAGES)


def _is_waf_challenge(html_text: str) -> bool:
    return bool(_WAF_CHALLENGE_RE.search(html_text)) and not _PORTAL_META_RE.search(html_text)


def _check_empty_listing(html_text: str, page_url: str, base: str) -> None:
    """Raise unless a first listing page without job links is an empty board."""
    if "avature" not in html_text.lower():
        if urlparse(page_url).netloc != urlparse(base).netloc:
            raise CompanyNotFoundError(
                f"Avature ({base}) redirects to {page_url}, which is not an Avature site"
            )
        raise ScraperError(f"Avature ({base}) answered a page that is not an Avature listing")
    legend, pagination = _RESULT_COUNT_RES
    # The legend's attributes come in any order: read the count from its tag.
    tag = legend.search(html_text)
    stated = _ARIA_COUNT_RE.search(tag.group(0)) if tag else None
    stated = stated or pagination.search(html_text)
    if stated and int(re.sub(r"\D", "", stated.group(1))) > 0:
        raise ScraperError(
            f"Avature ({base}) lists {stated.group(1)} results on {page_url} "
            "but no job link could be read"
        )


def _join_avature_url(base: str, href: str) -> str:
    """Resolve Avature detail links without duplicating custom base paths."""
    if href.startswith(("http://", "https://")):
        return href
    base = _link_base(base)
    if not href.startswith("/"):
        return f"{base.rstrip('/')}/{href}"

    parsed = urlparse(base)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    base_path = parsed.path.rstrip("/")
    if base_path and (href == base_path or href.startswith(f"{base_path}/")):
        return f"{origin}{href}"
    return f"{base.rstrip('/')}{href}"


def _link_base(base: str) -> str:
    parsed = urlparse(base.rstrip("/"))
    path = parsed.path.rstrip("/")
    lowered = path.lower()
    if lowered.endswith(_LISTING_PAGES):
        path = path.rsplit("/", 1)[0]
    return urlunparse((parsed.scheme, parsed.netloc, path, "", "", parsed.fragment))


@dataclass
class _Detail:
    """What a job page gives."""

    # Label/value facts, keyed by the label as shown.
    fields: dict[str, str] = field(default_factory=dict)
    description: str | None = None
    # The page's schema.org JobPosting, or ``{}``.
    posting: dict[str, Any] = field(default_factory=dict)
    # Where the page loads the job body from, when the body is not in it.
    widget: str | None = None


@dataclass
class _Field:
    """One ``article__content__view__field`` row of a job page."""

    label: str
    # The value, one line per block.
    text: str
    # The value on one line.
    flat: str
    body: bool
    hidden: bool
    label_hidden: bool

    @property
    def passage(self) -> str:
        if self.label and not self.label_hidden:
            return f"{self.label}\n{self.text}"
        return self.text


def _parse_detail(page: str, url: str = "") -> _Detail:
    """Read a job page: its label/value fields and its body.

    The body is read from the first template the page uses: the portal's
    ``article--details`` blocks, the description sections of older career
    sites, ``infoSection`` blocks, then the page's JobPosting data.
    """
    try:
        from bs4 import BeautifulSoup
    except ImportError as exc:  # pragma: no cover
        raise ScraperError(
            "Avature scraper requires beautifulsoup4."
        ) from exc

    soup = BeautifulSoup(page, "html.parser")
    fields: dict[str, str] = {}
    parts = _portal_body(soup, fields) or _classic_body(soup) or _section_body(soup)
    for row in soup.find_all(class_="fieldSet"):
        label = row.find(class_="fieldSetLabel")
        value = row.find(class_="fieldSetValue")
        if label is not None and value is not None:
            name = label.get_text(" ", strip=True)
            text = re.sub(r"\s+", " ", value.get_text(" ", strip=True))
            if name and text:
                fields.setdefault(name, text)
    description = "\n\n".join(parts).strip()
    description = re.sub(r"\n{3,}", "\n\n", description)
    posting = job_posting(page)
    description = description or body_text(posting.get("description"))
    widget = None
    if not description and (match := _DETAIL_WIDGET_RE.search(page)):
        widget = urljoin(url, html.unescape(match.group(1)))
    return _Detail(fields, description or None, posting, widget)


def _portal_body(soup: Any, fields: dict[str, str]) -> list[str]:
    """Passages of the body in ``article--details`` blocks; the facts go to
    ``fields``.

    A block whose passages hold at least half its text is body: its labelled
    fields are sections ("Job Description", "Requirements"), except the
    facts above its first passage. Otherwise it is a block of facts, unless
    it has fewer than two labelled fields: then its unlabelled ones are body.
    Some pages wrap their blocks in one more block; a row is read in the
    block nearest to it.
    """
    parts: list[str] = []
    for block in soup.find_all(class_=_BLOCK):
        if block.find_parent("div", class_=_FIELD) is not None:
            continue  # Pasted into a field from another job page.
        # Rich text pasted from another job page can hold rows of its own.
        rows = [
            _read_field(row) for row in _outermost(block.find_all("div", class_=_FIELD))
            if row.find_parent(class_=_BLOCK) is block
        ]
        if not rows:
            if block.find(class_=_BLOCK) is None:
                content = block.find("div", class_="article__content") or block
                text = content.get_text(separator="\n", strip=True)
                if len(text) > 100:
                    parts.append(text)
            continue
        fields.update({row.label: row.flat for row in rows if row.label and row.flat})
        shown = [row for row in rows if row.text and not row.hidden]
        body = sum(len(row.flat) for row in shown if row.body)
        if body and body * 2 >= sum(len(row.flat) for row in shown):
            first = next(i for i, row in enumerate(shown) if row.body)
            parts.extend(
                row.passage for i, row in enumerate(shown)
                if i >= first or not row.label
            )
        elif sum(bool(row.label) for row in rows) < 2:
            parts.extend(row.text for row in shown if not row.label)
    return parts


def _read_field(row: Any) -> _Field:
    classes = row.get("class") or []
    label_el = row.find("div", class_=f"{_FIELD}__label", recursive=False)
    value_el = row.find("div", class_=f"{_FIELD}__value", recursive=False)
    label = label_el.get_text(strip=True) if label_el is not None else ""
    if value_el is None:
        # An unlabelled row may hold its text without a value element.
        value_el = None if label else row
    text = value_el.get_text(separator="\n", strip=True) if value_el is not None else ""
    flat = re.sub(r"\s+", " ", value_el.get_text(" ", strip=True)) if value_el is not None else ""
    return _Field(
        label=label,
        text=text,
        flat=flat,
        body=bool(text) and (
            len(flat) >= BODY_VALUE_CHARS or value_el.find(_BODY_MARKUP) is not None
        ),
        hidden="visibility--hidden" in classes,
        label_hidden="regular-field-label--hidden" in classes,
    )


def _classic_body(soup: Any) -> list[str]:
    """The description sections of the older career-site templates, each
    under its heading when it has one."""
    parts: list[str] = []
    for section in _outermost(soup.find_all(_is_classic_body)):
        text = section.get_text(separator="\n", strip=True)
        if not text:
            continue
        heading = section.find_previous_sibling(["h2", "h3", "h4"])
        title = heading.get_text(" ", strip=True) if heading is not None else ""
        parts.append(f"{title}\n{text}" if title else text)
    return parts


def _is_classic_body(tag: Any) -> bool:
    return tag.name == "div" and (
        tag.get("itemprop") == "description"
        or not _CLASSIC_BODY_CLASSES.isdisjoint(tag.get("class") or [])
    )


_CLASSIC_BODY_CLASSES = frozenset({"jobDetailDescription", "jobDescription", "detailDescription"})


def _section_body(soup: Any) -> list[str]:
    """``infoSection`` blocks: a title and its text."""
    parts: list[str] = []
    for section in soup.find_all("div", class_="infoSection"):
        content = section.find("div", class_="infoDes")
        text = content.get_text(separator="\n", strip=True) if content is not None else ""
        if not text:
            continue
        heading = section.find("div", class_="infoTitle")
        title = heading.get_text(" ", strip=True) if heading is not None else ""
        parts.append(f"{title}\n{text}" if title else text)
    return parts


def _with_widget(detail: _Detail, page: str | None) -> _Detail:
    """``detail`` with the body its page loads from ``detail.widget``."""
    if page is None:
        return detail
    loaded = _parse_detail(page, detail.widget or "")
    return _Detail(
        fields={**detail.fields, **loaded.fields},
        description=loaded.description,
        posting=detail.posting or loaded.posting,
    )


def _outermost(elements: list[Any]) -> list[Any]:
    """``elements`` without those inside another of them."""
    ids = {id(element) for element in elements}
    return [
        element for element in elements
        if not any(id(parent) in ids for parent in element.parents)
    ]


def _apply_detail_to_job(job: Job, detail: _Detail) -> None:
    """Mutate ``job`` in place with values pulled from the detail page.

    Pydantic models with ``frozen=False`` (the default) allow attribute
    assignment, but we still need to coerce strings to enums or
    datetimes where the schema expects them.
    """
    # Lower-cased field map for vocabulary lookup.
    flat = {k.strip().lower().rstrip(":").strip(): v for k, v in detail.fields.items() if v}
    posting = detail.posting

    def first(label_set: set[str]) -> str | None:
        for label, value in flat.items():
            if label in label_set:
                return value
        return None

    # Department: prefer the search-page hint (already set), only
    # backfill if the detail page provides one and the row is empty.
    if not job.department:
        dept = first(_DEPARTMENT_LABELS)
        if dept:
            job.department = dept

    # Location: detail page often has the canonical version (city +
    # state + country) compared to the listing page snippet.
    detail_loc = first(_LOCATION_LABELS) or ", ".join(
        dict.fromkeys(part for part in map(first, _PLACE_PART_LABELS) if part)
    )
    if detail_loc and (not job.location or (
        len(detail_loc) > len(job.location)
        # "High Point, North Carolina" is no worse for a page that says "Acme Health Network".
        and (_is_place(detail_loc) or not _is_place(job.location) or job.location in detail_loc)
    )):
        if job.location and job.location not in detail_loc:
            job.country_iso = None
        job.location = detail_loc
    if not job.location:
        job.location = _posting_place(posting.get("jobLocation"))
    if not job.country_iso or detail_loc == job.location:
        job.country_iso = _place_country(first(_PLACE_PART_LABELS[-1]) or "") or _place_country(
            job.location or ""
        ) or job.country_iso

    # Employment type — coerce to our enum.
    emp_raw = first(_EMPLOYMENT_TYPE_LABELS)
    if emp_raw:
        norm = emp_raw.strip().lower()
        for key, mapped in _EMPLOYMENT_TYPE_NORMALIZED.items():
            if key in norm:
                job.employment_type = mapped  # type: ignore[assignment]
                break
    if not job.employment_type:
        kinds = posting.get("employmentType")
        for kind in kinds if isinstance(kinds, list) else [kinds]:
            if kind in _POSTING_EMPLOYMENT_TYPES:
                job.employment_type = kind
                break

    # Requisition id (employer's own ref).
    req = first(_REQ_ID_LABELS)
    if req and not job.requisition_id:
        job.requisition_id = req

    if not job.posted_at:
        job.posted_at = _iso_date(posting.get("datePosted")) or _shown_date(
            first(_POSTED_LABELS)
        )
    if not job.application_deadline:
        job.application_deadline = _iso_date(posting.get("validThrough")) or _shown_date(
            first(_DEADLINE_LABELS)
        )

    # Remote flag.
    remote_raw = first(_REMOTE_LABELS)
    if remote_raw is not None and job.is_remote is None:
        norm = remote_raw.strip().lower()
        if norm in ("yes", "remote", "fully remote", "true", "y"):
            job.is_remote = True
        elif norm in ("no", "on-site", "onsite", "in office", "in-office", "false", "n"):
            job.is_remote = False

    # Description.
    if detail.description and not job.description:
        # Cap at ~12kB to avoid Pydantic warnings on extreme outliers.
        job.description = detail.description[:25_000]


_POSTING_EMPLOYMENT_TYPES = frozenset(
    {"FULL_TIME", "PART_TIME", "CONTRACT", "INTERN", "TEMPORARY"}
)


def _posting_place(value: object) -> str | None:
    """A JobPosting ``jobLocation`` as ``city, region, country``."""
    places = value if isinstance(value, list) else [value]
    labels: list[str] = []
    for place in places:
        address = place.get("address") if isinstance(place, dict) else None
        if not isinstance(address, dict):
            continue
        parts = (
            address.get(key) for key in ("addressLocality", "addressRegion", "addressCountry")
        )
        label = ", ".join(dict.fromkeys(
            part.strip() for part in parts if isinstance(part, str) and part.strip()
        ))
        if label:
            labels.append(label)
    return "; ".join(dict.fromkeys(labels)) or None


def _iso_date(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return datetime.fromisoformat(value.strip())
    except ValueError:
        return None


def _shown_date(value: str | None) -> datetime | None:
    """A date as a job page shows it; None in a form not known here."""
    for fmt in _POSTED_FORMATS:
        try:
            return datetime.strptime((value or "").strip(), fmt)
        except ValueError:
            continue
    return None


def _is_error_page(status: int, text: str) -> bool:
    """Whether a response is the 500 error page of Avature's application."""
    return status == 500 and _ERROR_PAGE_IMAGE in text


_NO_ADDRESS = frozenset({socket.EAI_NONAME, getattr(socket, "EAI_NODATA", socket.EAI_NONAME)})


def _certificate_unverified(exc: BaseException) -> bool:
    """True when TLS failed on a certificate that could not be verified."""
    # An error can carry the failure as its message alone.
    return certificate_error(exc) is not None or "CERTIFICATE_VERIFY_FAILED" in str(exc)


def _host_does_not_resolve(exc: BaseException) -> bool:
    """True when DNS answered that the host has no address.

    A transient resolver failure (``EAI_AGAIN``) does not count.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, socket.gaierror):
            return current.errno in _NO_ADDRESS
        current = current.__cause__ or current.__context__
    return False


async def _host_is_gone(url: str) -> bool:
    """True when DNS answers that the host of ``url`` has no address while
    its parent domain has one, so the resolver itself works."""
    host = urlparse(url).hostname or ""
    labels = host.split(".")
    if len(labels) < 3:
        return False

    async def resolves(name: str) -> bool | None:
        """Whether ``name`` has an address; None when DNS gave no answer."""
        try:
            await asyncio.to_thread(socket.getaddrinfo, name, 443)
        except socket.gaierror as exc:
            return False if exc.errno in _NO_ADDRESS else None
        except OSError:
            return None
        return True

    if await resolves(host) is not False:
        return False
    return await resolves(".".join(labels[1:])) is True


def _company_from_base(base: str) -> str | None:
    """Best-effort company name from an Avature URL.

    ``bloomberg.avature.net`` → ``"Bloomberg"``
    ``careers.ibm.com``       → ``"Ibm"``
    """
    host = (urlparse(base).netloc or "").lower()
    parts = [p for p in host.split(".") if p]
    if not parts:
        return None
    name = parts[0]
    if name in {"careers", "jobs"} and len(parts) > 1:
        name = parts[1]
    return name.replace("-", " ").title()


def _ensure_locale_in_base(base: str) -> str:
    """If the URL's first path segment is a locale, keep it; else strip path."""
    parsed = urlparse(base)
    path_parts = [p for p in parsed.path.split("/") if p]
    if path_parts and path_parts[0] in _LOCALE_PREFIXES:
        return f"{parsed.scheme}://{parsed.netloc}/{path_parts[0]}"
    return f"{parsed.scheme}://{parsed.netloc}"
