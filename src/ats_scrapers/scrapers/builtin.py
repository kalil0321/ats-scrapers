"""Built In (https://builtin.com): tech jobs scraper.

Built In is a tech-jobs board, US first, with postings in many other
countries. Each listing page embeds a
schema.org ``ItemList`` with its jobs (title and URL) and a card
per job with its company, places, attendance and pay, which we parse
without any JS rendering. The ``ItemList`` description is a summary Built
In writes, not the posting: the posting is the ``JobPosting`` JSON-LD of
the job's own page, read by :meth:`BuiltInScraper.get_description` (and
for every job when ``include_descriptions`` is set), along with its
posting date, structured places and pay. :meth:`BuiltInScraper.fetch_stream`
hands on each job as soon as a listing page names it, so a caller can read
job pages while the listing goes on. :meth:`BuiltInScraper.get_details` reads
one job's page once and tells a removed job from a live one.

The listing serves 10 jobs a page unless asked for up to 25, and stops at
its 10,000th job, newest first, so the unfiltered ``/jobs`` walk only
reaches the newest 10k US jobs of a far larger catalogue. The scraper also walks the board's own filter views, one per
remote preference, category and experience level, across every country;
a view still full at its last page is split by company size. The filter
options come from the listing's ``Builtin.jobBoardInit`` state. Deep
pages of a large view drop jobs that its narrower views list, so the
narrow views read more than their parent.

With ``changed_since``, the scraper reads instead the views by attendance
(remote, hybrid, office) for every country, filtered to the jobs posted or
updated within the board's shortest window that covers that time (a day,
3 days, a week or a month); a view still full at its last page is split by
category. A day is about 12k jobs over the three views, under 500 pages.

Requests go through ``httpx`` first and switch to ``httpcloak`` (TLS+h2
impersonation, in the ``scrapers`` extra) on the first 403.

Each route paces its listing pages and its job pages together: Cloudflare
counts every request of an address against one limit.

A job page refused or not answered through one route goes again at once
through another that is not resting, and the refused route rests. A listing
reader moves on at once to a spare route (an address of ``retry_routes``
that is not among the routes); without one, it waits on its own route while
the other readers carry on.

Single-source scraper: ``company_slug`` is informational and ignored.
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
import threading
import time
import weakref
from collections import Counter
from datetime import UTC, datetime
from importlib.util import find_spec
from typing import TYPE_CHECKING, ClassVar

import httpx

from ats_scrapers.exceptions import DetailFetchError, PostingClosedError, ScraperError
from ats_scrapers.fetch import (
    HostPacer,
    borrowed_transport,
    client_options,
    cloak_options,
    cloak_request,
    proxy_url_from_env,
)
from ats_scrapers.models import ATSType, Job, normalize_compensation_period, primary_country
from ats_scrapers.scrapers._details import transport_error
from ats_scrapers.scrapers._job_places import (
    country_from_name,
    distinct_places,
    job_location,
    label_country,
)
from ats_scrapers.scrapers._posting_detail import job_posting
from ats_scrapers.scrapers._posting_fields import finite_number
from ats_scrapers.scrapers._source_timestamp import source_timestamp
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

log = logging.getLogger(__name__)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Sequence
    from typing import Any

    from ats_scrapers.fetch import Fetcher
    from ats_scrapers.models import EmploymentType, JobLocation, WorkplaceType

API_ROOT = "https://builtin.com"
LISTING_PATH = "/jobs"
# Jobs a listing page asks for: the most the listing serves on one page.
PAGE_SIZE = 25
# The listing serves no job past its 10,000th.
DEFAULT_MAX_PAGES = 10_000 // PAGE_SIZE
# A filter view without a place falls back to the country of the caller's IP.
EVERY_COUNTRY = "allLocations=true"
# One address reads about 0.4 pages a second under Cloudflare's limit: the
# whole catalogue takes most of a day on a single route.
DEFAULT_MAX_SECONDS = 6 * 3600
# Pages a route starts each second, listing and job pages together, when the
# caller gives no pacers. Cloudflare refuses an address past about 130 pages
# in 5 minutes. A route carries several at once: a slow answer does not slow
# the next start.
DETAIL_RATE = 0.38
# A route refused (403, 429) or cut off rests this long before it carries
# another job page, twice as long for each refusal in a row, at most
# MAX_RETRY_DELAY.
ROUTE_REST = 15.0
# Reads of one page, each by whichever route is free, before its view stops.
PAGE_ATTEMPTS = 3
# Cloudflare answers a burst of 25 to 50 pages with a 429 challenge that
# lifts after about 15 seconds. A refused page goes at once through another
# route it may take (one not resting for a job page, a spare one for a
# listing reader); with none, it waits the challenge out (5, 10, 20, 40, 60 s)
# instead of giving up.
MAX_RETRIES = 6
RETRY_BASE_DELAY = 5.0
MAX_RETRY_DELAY = 60.0
UNKNOWN_COMPANY = "Unknown"

# Built In serves the JSON-LD with `&#x2B;` instead of '+' in the type
# attribute. Match either; one regex per page payload.
_LD_RE = re.compile(
    r'<script[^>]+type="application/ld(?:\+|&#x2B;)json"[^>]*>(.*?)</script>',
    re.DOTALL | re.IGNORECASE,
)
_JOB_URL_ID_RE = re.compile(r"^https?://[^/]+/job/[^/]+/(?P<id>\d+)/?$")
_BOARD_INIT = "Builtin.jobBoardInit("
# View path segments in the board's own order: remote preference, category,
# experience level, then company size for a view still capped.
_VIEW_FACETS = (
    "remotePreferenceFilterOptions",
    "categoriesFilterOptions",
    "experiencesFilterOptions",
)
_SPLIT_FACET = "companySizesFilterOptions"
# Days of the board's "posted" filter (``daysSinceUpdated``), shortest first.
_POSTED_WITHIN_DAYS = (1, 3, 7, 30)

_CARD_RE = re.compile(r'<div id="job-card-(\d+)"')
_CARD_COMPANY_RE = re.compile(r'data-id="company-title"[^>]*>\s*<span>([^<]*)</span>')
# A card value follows its Font Awesome icon: in a span of its own, or, for
# the posting age, in the icon's span.
_CARD_VALUE_RE = re.compile(
    r'<i class="fa-[a-z]+ fa-(?P<icon>house-building|location-dot|sack-dollar)[ "][^>]*></i>'
    r'\s*</div>\s*(?:<div>)?\s*<span(?P<attrs>[^>]*)>(?P<text>[^<]*)'
)
# A card with several places lists them in its tooltip.
_CARD_PLACES_RE = re.compile(r'data-bs-title="([^"]*)"')
_TOOLTIP_PLACE_RE = re.compile(r">([^<]+)</div>")
_PLACE_COUNT_RE = re.compile(r"\d+ Locations", re.IGNORECASE)
# A job page shows its places after its first location icon: one in a span,
# several in the tooltip (``title``) of an "N Locations" span.
_PAGE_PLACES_RE = re.compile(
    r'fa-location-dot[ "][^>]*></i>\s*</div>\s*<div[^>]*>(?P<block>.*?)</div>', re.S
)
_PAGE_SPAN_RE = re.compile(r"<span[^>]*>([^<]*)</span>")
_PAGE_TOOLTIP_RE = re.compile(r'\btitle="([^"]*)"')
_ATTENDANCE: dict[str, WorkplaceType] = {
    "in-office": "onsite", "hybrid": "hybrid", "remote": "remote",
}
_EMPLOYMENT: dict[str, EmploymentType] = {
    "FULL_TIME": "FULL_TIME", "PART_TIME": "PART_TIME", "CONTRACT": "CONTRACT",
    "CONTRACTOR": "CONTRACT", "INTERN": "INTERN", "INTERNSHIP": "INTERN",
    "TEMPORARY": "TEMPORARY",
}
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
# A removed job's page still answers 200 with its posting, under this notice:
# "Sorry, this job was removed at 02:00 a.m. (UTC) on Tuesday, Dec 08, 2026".
# Its styling sets it apart from the same words in a description.
_REMOVED_RE = re.compile(
    r'<span class="[^"]*\btext-lava\b[^"]*">\s*(Sorry, this job was removed\b[^<]*)'
)


class _NoAnswerError(Exception):
    """A job page request that got no answer; the transport's error is its cause."""


@ScraperRegistry.register(ATSType.BUILTIN)
class BuiltInScraper(BaseScraper):
    """Built In (builtin.com): tech jobs, in the US and abroad.

    Single-source: ``company_slug`` is ignored.

    Knobs:
    - ``max_pages``: pagination cap of each view (default 400, the
      last page the listing serves at 25 jobs a page).
    - ``proxies``: routes the views and job pages are spread over, one
      listing reader each; ``None`` is a direct connection, even with a
      proxy in the environment. Defaults to ``[proxy]``. The other
      addresses of ``retry_routes`` are spares: a listing reader moves on
      to them when its route refuses a page, and job pages take them while
      every route rests.
    - ``pacers``: one per route, pacing the listing and job pages it
      starts; ``get_description`` takes the route that would start first.
      Defaults to ``DETAIL_RATE`` pages a second on each route.
    - ``max_seconds``: time budget of the listing and job pages. Past it
      the views left unread are dropped, and the jobs left unread keep
      no description, with a warning. ``None`` reads everything.
    - ``include_descriptions``: read every job's page after the listing.
      Off, :meth:`get_description` reads one job's page on demand.
    - ``changed_since``: read only the jobs posted or updated since about
      then. ``changes_complete`` is False when a view was not read to its
      end.
    """

    ats = ATSType.BUILTIN

    default_headers: ClassVar[dict[str, str]] = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) "
                      "AppleWebKit/537.36 (KHTML, like Gecko) "
                      "Chrome/120.0.0.0 Safari/537.36",
        "Accept": "text/html,*/*",
    }

    def __init__(
        self,
        company_slug: str,
        *,
        timeout: float = 30.0,
        include_descriptions: bool = True,
        proxy: str | None = None,
        proxies: Sequence[str | None] | None = None,
        pacers: Sequence[HostPacer | None] | None = None,
        max_pages: int = DEFAULT_MAX_PAGES,
        max_seconds: float | None = DEFAULT_MAX_SECONDS,
        changed_since: datetime | None = None,
    ) -> None:
        if changed_since is not None and changed_since.utcoffset() is None:
            raise ValueError("changed_since needs a time zone")
        if pacers is not None and len(pacers) != len(proxies or [proxy]):
            raise ValueError("pacers needs one pacer for each route in proxies")
        super().__init__(
            company_slug,
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=proxy,
        )
        self.max_pages = max_pages
        self.max_seconds = max_seconds
        self.changed_since = changed_since
        self.changes_complete = True
        # ``""`` is the fetcher's direct connection: a ``None`` route given
        # in ``proxies`` must not fall back to the environment's proxy.
        self.routes: list[str | None] = (
            [route or "" for route in proxies] if proxies else [proxy]
        )
        self._pacers: list[HostPacer | None] = (
            list(pacers) if pacers is not None
            else [HostPacer(DETAIL_RATE, key=_one_group) for _ in self.routes]
        )
        # The spare routes, which follow ``routes`` in the job pages' lists
        # below from the first job page on.
        self._spares: list[str] | None = None
        self._detail_lock = threading.Lock()
        self._resting_until = [0.0] * len(self.routes)
        self._refusals_in_a_row = [0] * len(self.routes)
        # Job pages chosen for each route and not yet started.
        self._waiting = [0] * len(self.routes)
        self._turns = itertools.count()
        # Job page clients by (httpcloak, route index).
        self._clients: dict[tuple[bool, int], Any] = {}
        self._finalizers: list[weakref.finalize[[], BuiltInScraper]] = []
        # Job page reads that did not answer, by status ("network" when no
        # answer came), retried or not, since this scraper was made.
        self.detail_failures: Counter[str] = Counter()
        # Flipped to True the first time the direct ``httpx`` path
        # returns 403; subsequent requests in this scraper instance
        # then go through ``httpcloak``. Reset by re-instantiating.
        self._use_httpcloak = False

    async def afetch(self) -> list[Job]:
        jobs: dict[str, Job] = {}
        deadline = self._deadline()

        def absorb(items: list[Job]) -> None:
            for job in items:
                jobs.setdefault(job.ats_id, job)

        await self._list(absorb, deadline)
        if self.include_descriptions:
            await self._read_postings(list(jobs.values()), deadline)
        return list(jobs.values())

    async def fetch_stream(self) -> AsyncGenerator[Job, None]:
        """Each job once, as soon as a listing page names it, with its card
        but no posting: :meth:`get_description` reads that."""
        found: asyncio.Queue[Job | None] = asyncio.Queue()
        seen: set[str | None] = set()

        def absorb(items: list[Job]) -> None:
            for job in items:
                if job.ats_id not in seen:
                    seen.add(job.ats_id)
                    found.put_nowait(job)

        listing = asyncio.create_task(self._list(absorb, self._deadline()))
        listing.add_done_callback(lambda _: found.put_nowait(None))
        try:
            while (job := await found.get()) is not None:
                yield job
            await listing
        finally:
            if not listing.done():
                listing.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await listing

    def _deadline(self) -> float | None:
        return None if self.max_seconds is None else time.monotonic() + self.max_seconds

    async def _list(self, absorb: Callable[[list[Job]], None], deadline: float | None) -> None:
        """Every listing view, each page's jobs handed to ``absorb``."""
        spares = self._spare_routes()
        async with contextlib.AsyncExitStack() as stack:
            # A reader moves on to the spare routes only: one on another
            # reader's route would double the load there.
            readers: list[tuple[Fetcher, list[str | None]]] = []
            for index, route in enumerate(self.routes):
                pacer = _ReaderPacer(self, self._pacers[index], spares)
                fetcher = await stack.enter_async_context(self.make_fetcher(
                    proxy=route,
                    retries=MAX_RETRIES,
                    retry_base_delay=RETRY_BASE_DELAY,
                    max_retry_delay=MAX_RETRY_DELAY,
                    routes=spares,
                    pacer=pacer,
                ))
                pacer.fetcher = fetcher
                readers.append((fetcher, [route, *spares]))
            first = await self._request_html(*readers[0], _listing_url(LISTING_PATH, 1))
            absorb(self._parse_listing(first))
            facets = _board_facets(first)
            days = _posted_within(self.changed_since) if self.changed_since else None
            if days is not None and facets is not None:
                levels, _ = facets
                views = {f"{LISTING_PATH}/{alias}" for alias in levels[0]}
                self.changes_complete = await self._walk(
                    readers, [(view, 1) for view in sorted(views)], views, levels[1],
                    absorb, deadline, days=days,
                )
                return
            seeds = [(LISTING_PATH, 2)] if self.max_pages > 1 else []
            views = set()
            sizes: list[str] = []
            if facets is None:
                log.warning(
                    "Built In: no filter options on the listing; reading the "
                    "unfiltered listing only, which stops at page %d.",
                    self.max_pages,
                )
            else:
                levels, sizes = facets
                views = {
                    LISTING_PATH + "/" + "/".join(combo)
                    for combo in itertools.product(*levels)
                }
                seeds += [(view, 1) for view in sorted(views)]
            walked = await self._walk(readers, seeds, views, sizes, absorb, deadline)
            self.changes_complete = walked and facets is not None

    async def _walk(
        self,
        readers: list[tuple[Fetcher, list[str | None]]],
        seeds: list[tuple[str, int]],
        splittable: set[str],
        sizes: list[str],
        absorb: Callable[[list[Job]], None],
        deadline: float | None,
        *,
        days: int | None = None,
    ) -> bool:
        """Read every view to its first empty page, one reader per route
        (its fetcher and its routes for httpcloak), ``days`` back when given.
        Whether every view was read to its end.

        The lowest page number goes first, so a run cut by the time budget
        still holds the newest jobs of every view.
        """
        queue_: asyncio.PriorityQueue[tuple[int, int, str, int]] = asyncio.PriorityQueue()
        order = itertools.count()
        for path, page in seeds:
            queue_.put_nowait((page, next(order), path, 1))
        lost: list[str] = []
        capped: list[str] = []
        unread: set[str] = set()

        async def reader(fetcher: Fetcher, routes: list[str | None]) -> None:
            while True:
                page, _, path, attempt = await queue_.get()
                try:
                    if deadline is not None and time.monotonic() > deadline:
                        unread.add(path)
                        continue
                    try:
                        text = await self._request_html(
                            fetcher, routes, _listing_url(path, page, days)
                        )
                    except ScraperError as exc:
                        if attempt < PAGE_ATTEMPTS:
                            queue_.put_nowait((page, next(order), path, attempt + 1))
                        else:
                            lost.append(f"{path} page {page} ({exc})")
                        continue
                    items = self._parse_listing(text)
                    absorb(items)
                    if not items:
                        continue
                    if page < self.max_pages:
                        queue_.put_nowait((page + 1, next(order), path, 1))
                    elif path in splittable and sizes:
                        for size in sizes:
                            queue_.put_nowait((1, next(order), f"{path}/{size}", 1))
                    elif path != LISTING_PATH:
                        capped.append(path)
                finally:
                    queue_.task_done()

        tasks = [asyncio.create_task(reader(*one)) for one in readers]
        drained = asyncio.create_task(queue_.join())
        try:
            done, _ = await asyncio.wait(
                [drained, *tasks], return_when=asyncio.FIRST_COMPLETED
            )
            for task in done:
                if task is not drained:
                    task.result()  # A reader only stops by raising.
        finally:
            for task in (drained, *tasks):
                task.cancel()
            await asyncio.gather(drained, *tasks, return_exceptions=True)

        if lost:
            log.warning(
                "Built In: %d views stopped on a page that failed %d times, "
                "e.g. %s", len(lost), PAGE_ATTEMPTS, "; ".join(lost[:3]),
            )
        if capped:
            log.warning(
                "Built In: %d views still list jobs on page %d, the last one "
                "served: %s", len(capped), self.max_pages, ", ".join(capped[:5]),
            )
        if unread:
            log.warning(
                "Built In: the %ss time budget ran out with %d views unfinished.",
                self.max_seconds, len(unread),
            )
        return not (lost or capped or unread)

    async def _read_postings(self, jobs: list[Job], deadline: float | None) -> None:
        """Every job's page, one reader per route, until the time budget ends."""
        waiting = iter(jobs)
        failed: list[str] = []
        unread = 0

        async def reader() -> None:
            nonlocal unread
            for job in waiting:
                if deadline is not None and time.monotonic() > deadline:
                    unread += 1
                    continue
                try:
                    await asyncio.to_thread(self.get_description, job)
                except ScraperError as exc:
                    failed.append(str(exc))

        await asyncio.gather(*(reader() for _ in self.routes))
        if failed:
            log.warning(
                "Built In: %d job pages failed, e.g. %s", len(failed), "; ".join(failed[:3]),
            )
        if unread:
            log.warning(
                "Built In: the %ss time budget ran out with %d job pages unread.",
                self.max_seconds, unread,
            )

    # --- job pages ----------------------------------------------------------

    def get_description(self, job: Job) -> str | None:
        """The posting from the job's own page; also sets the posting date,
        deadline, employment type, pay and structured places it gives."""
        if job.description:
            return job.description
        page = self._job_page(str(job.url))
        if page is None:
            return None
        # The shared reader expects the type attribute unencoded.
        posting = job_posting(page.replace("ld&#x2B;json", "ld+json"))
        if not posting:
            return None
        _apply_posting(job, posting, _page_offices(page))
        return job.description

    def get_details(self, job: Job) -> Job:
        """Read the job's page once and return a copy of ``job`` with its
        posting: description, dates, employment type, pay and places. Never
        mutates ``job`` and never retries.

        Raises :class:`PostingClosedError` when the page carries Built In's
        removal notice, and :class:`DetailFetchError` when it does not answer
        200 with the posting. A 404 is no proof of removal: a live job asked
        for under another slug of its link answers 404 too. A 403 through
        httpx fails the read; the scraper's next reads go through httpcloak.
        """
        url = str(job.url)
        index = self._start(url)
        try:
            status, text = self._answer(url, index, fallback=False)
        except _NoAnswerError as exc:
            self._rest(index)
            cause = exc.__cause__ or exc
            raise transport_error("Built In", url, cause) from cause
        except ScraperError as exc:  # a transport that cannot carry a synchronous request
            raise DetailFetchError(str(exc), status_code=None, url=url) from exc
        if status in (403, 429):
            self._rest(index)
        else:
            with self._detail_lock:
                self._refusals_in_a_row[index] = 0
        if status != 200:
            raise DetailFetchError(
                f"Built In detail returned {status} for {url}",
                status_code=status, url=url, body=text,
            )
        if removed := _REMOVED_RE.search(text):
            raise PostingClosedError(f"Built In job {url}: {removed.group(1).strip()}")
        posting = job_posting(text.replace("ld&#x2B;json", "ld+json"))
        if not posting:
            raise DetailFetchError(
                f"Built In detail returned a page without the posting for {url}",
                status_code=status, url=url, body=text,
            )
        read = job.model_copy(deep=True)
        _apply_posting(read, posting, _page_offices(text))
        return read

    def close(self) -> None:
        """Release the connections the job pages keep open."""
        with self._detail_lock:
            finalizers, self._finalizers = self._finalizers, []
            self._clients.clear()
        for finalizer in finalizers:
            finalizer()

    def _job_page(self, url: str) -> str | None:
        """The job's page, or ``None`` once Built In no longer serves it. A
        page that failed goes again at once through another route not
        resting; with none, after a backoff."""
        status = 0
        failed = -1
        for attempt in range(1, MAX_RETRIES + 1):
            index = self._start(url, avoid=failed)
            status, text = self._get_sync(url, index)
            if status in (200, 404, 410):
                with self._detail_lock:
                    self._refusals_in_a_row[index] = 0
                return text if status == 200 else None
            with self._detail_lock:
                self.detail_failures[str(status) if status else "network"] += 1
            if status in (0, 403, 429):
                self._rest(index)
            if (status not in (0, 403, 429) and status < 500) or attempt == MAX_RETRIES:
                break
            failed = index
            if self._another_awake(index):
                continue
            delay = min(RETRY_BASE_DELAY * 2 ** (attempt - 1), MAX_RETRY_DELAY)
            if delay > 0:
                time.sleep(delay)
        raise ScraperError(
            f"Built In answered {status or 'no response'} for {url} after "
            f"{MAX_RETRIES} attempts"
        )

    def _start(self, url: str, avoid: int = -1) -> int:
        """The route of ``url``'s next request, once its pacer starts it: of
        the routes not resting, the one with the fewest job pages waiting to
        start, then the one whose pacer would start first, ties taking turns.
        The spare routes carry pages while every route rests, and ``avoid``,
        the route the page just failed through, only when no other is awake.
        While every route rests, waits for the first one to wake."""
        while True:
            with self._detail_lock:
                self._take_spares()
                now = time.monotonic()
                first = next(self._turns) % len(self.routes)
                own = [
                    index for index in (*range(first, len(self.routes)), *range(first))
                    if self._resting_until[index] <= now
                ]
                spare = [
                    index for index in range(len(self.routes), len(self._resting_until))
                    if self._resting_until[index] <= now
                ]
                awake = (
                    [index for index in own if index != avoid]
                    or [index for index in spare if index != avoid]
                    or own or spare
                )

                def order(index: int) -> tuple[int, float]:
                    pacer = self._pacers[index]
                    return self._waiting[index], pacer.expected_wait(url) if pacer else 0.0

                index = min(awake, key=order) if awake else -1
                if awake:
                    self._waiting[index] += 1
                wake = min(self._resting_until) - now
            if index < 0:
                time.sleep(wake)
                continue
            pacer = self._pacers[index]
            try:
                if pacer is not None:
                    pacer.wait_sync(url)
            finally:
                with self._detail_lock:
                    self._waiting[index] -= 1
            # A route that began to rest while this waited hands the page on.
            with self._detail_lock:
                if self._resting_until[index] <= time.monotonic():
                    return index

    def _another_awake(self, index: int) -> bool:
        """Whether a route other than ``index`` is not resting."""
        with self._detail_lock:
            self._take_spares()
            now = time.monotonic()
            return any(
                until <= now for other, until in enumerate(self._resting_until) if other != index
            )

    def _spare_routes(self) -> list[str]:
        """The addresses of ``retry_routes`` that are not among ``routes``."""
        # An unset route is the environment's proxy: ``""`` stays beside it.
        own = set(self.routes)
        return [route for route in dict.fromkeys(self.retry_routes or ()) if route not in own]

    def _take_spares(self) -> None:
        """Add the spare routes to the job pages' routes, once. Called with
        the lock held."""
        if self._spares is not None:
            return
        self._spares = self._spare_routes()
        for _ in self._spares:
            self._pacers.append(HostPacer(DETAIL_RATE, key=_one_group))
            self._resting_until.append(0.0)
            self._refusals_in_a_row.append(0)
            self._waiting.append(0)

    def _route_pacer(self, route: str | None) -> HostPacer | None:
        """The pacer of ``route``'s job pages, one of ``routes`` or a spare."""
        with self._detail_lock:
            self._take_spares()
            addresses = [*self.routes, *(self._spares or [])]
        return self._pacers[addresses.index(route)] if route in addresses else None

    def _route(self, index: int) -> str | None:
        """Route ``index`` of the job pages: one of ``routes``, then the spares."""
        if index < len(self.routes):
            return self.routes[index]
        return (self._spares or [])[index - len(self.routes)]

    def _rest(self, index: int) -> None:
        """Rest a route that refused a job page or did not answer."""
        with self._detail_lock:
            self._refusals_in_a_row[index] += 1
            rest = min(ROUTE_REST * 2 ** (self._refusals_in_a_row[index] - 1), MAX_RETRY_DELAY)
            until = time.monotonic() + rest
            self._resting_until[index] = max(self._resting_until[index], until)

    def _get_sync(self, url: str, index: int) -> tuple[int, str]:
        """Status and text of one GET through route ``index``; status 0 when
        no answer came."""
        try:
            return self._answer(url, index)
        except _NoAnswerError:
            return 0, ""

    def _answer(self, url: str, index: int, *, fallback: bool = True) -> tuple[int, str]:
        """Status and text of a GET through route ``index``. A 403 through
        httpx switches the scraper to httpcloak and, with ``fallback``, sends
        the page again through it at once. Raises :class:`_NoAnswerError` from
        the transport's error when no answer came."""
        if self.transport is not None:
            return self._get_through_transport(url)
        if not self._use_httpcloak:
            try:
                response = self._detail_client(index, cloak=False).get(url)
            except httpx.HTTPError as exc:
                raise _NoAnswerError(url) from exc
            if response.status_code != 403 or find_spec("httpcloak") is None:
                return response.status_code, response.text
            log.info("Built In: 403 on %s, switching to httpcloak fallback", url)
            self._use_httpcloak = True
            if not fallback:
                return response.status_code, response.text
        try:
            response = self._detail_client(index, cloak=True).get(url)
        except Exception as exc:  # httpcloak reports every network failure this way
            raise _NoAnswerError(url) from exc
        content = response.content
        if isinstance(content, bytes):
            content = content.decode("utf-8", errors="replace")
        return int(response.status_code), content or ""

    def _detail_client(self, index: int, *, cloak: bool) -> Any:
        """The job pages' client for route ``index``, kept open so its pages
        share a connection: an ``httpcloak.Session`` with ``cloak``, else an
        ``httpx.Client``."""
        with self._detail_lock:
            key = (cloak, index)
            client = self._clients.get(key)
            if client is None:
                client = self._new_client(self._route(index), cloak=cloak)
                self._finalizers.append(weakref.finalize(self, client.close))
                self._clients[key] = client
            return client

    def _new_client(self, route: str | None, *, cloak: bool) -> Any:
        if cloak:
            import httpcloak

            timeout = max(1, math.ceil(self.timeout))
            return httpcloak.Session(timeout=timeout, **cloak_options(route))
        proxy = route if route is not None else proxy_url_from_env()
        return httpx.Client(
            timeout=self.timeout,
            **client_options(proxy, sync=True),
            headers=self.default_headers,
            follow_redirects=True,
        )

    def _get_through_transport(self, url: str) -> tuple[int, str]:
        """The caller's transport carries the job pages as it does the listing."""
        if not isinstance(self.transport, httpx.BaseTransport):
            raise ScraperError(
                "Built In reads job pages with synchronous requests: the "
                "transport must also be an httpx.BaseTransport"
            )
        try:
            with httpx.Client(
                timeout=self.timeout,
                headers=self.default_headers,
                follow_redirects=True,
                transport=borrowed_transport(self.transport),
            ) as client:
                response = client.get(url)
        except httpx.HTTPError as exc:
            raise _NoAnswerError(url) from exc
        return response.status_code, response.text

    # --- listing pages ------------------------------------------------------

    def _parse_listing(self, text: str) -> list[Job]:
        # The page embeds a single JSON-LD block whose ``@graph`` array
        # contains a CollectionPage + an ItemList. The ItemList's
        # ``itemListElement`` is the per-page job array.
        for match in _LD_RE.finditer(text):
            try:
                payload = json.loads(match.group(1))
            except json.JSONDecodeError:
                continue
            graph = (
                payload.get("@graph", [payload])
                if isinstance(payload, dict) else payload
            )
            if not isinstance(graph, list):
                graph = [graph]
            for node in graph:
                if not isinstance(node, dict):
                    continue
                if node.get("@type") == "ItemList":
                    items = node.get("itemListElement") or []
                    cards = _cards(text)
                    return [j for j in (self._parse_item(it, cards) for it in items) if j]
        return []

    def _parse_item(self, item: dict[str, Any], cards: dict[str, str]) -> Job | None:
        if not isinstance(item, dict):
            return None
        url = (item.get("url") or "").strip()
        title = (item.get("name") or "").strip()
        if not url or not title:
            return None
        match = _JOB_URL_ID_RE.match(url)
        if not match:
            return None
        ats_id = match.group("id")
        job = Job(
            url=url,
            title=title,
            company=UNKNOWN_COMPANY,
            ats_type=ATSType.BUILTIN,
            ats_id=ats_id,
            fetched_at=datetime.now(UTC),
        )
        if ats_id in cards:
            _apply_card(job, cards[ats_id])
        return job

    async def _request_html(
        self,
        fetcher: Fetcher,
        routes: list[str | None],
        url: str,
    ) -> str:
        # Once a 403 has flipped the instance to httpcloak mode, every
        # subsequent request skips the wasted direct attempt.
        if self._use_httpcloak:
            return await self._request_via_httpcloak(url, routes)

        # The shared Fetcher owns retries/backoff and 429/5xx handling.
        # 403 is a Cloudflare block signal, not an error: handle it
        # here so we can flip to the httpcloak fallback.
        response = await fetcher.request("GET", url, handled={403})
        if response.status_code == 403:
            log.info(
                "Built In: 403 on %s, switching to httpcloak fallback", url,
            )
            self._use_httpcloak = True
            return await self._request_via_httpcloak(url, routes)
        return response.text

    async def _request_via_httpcloak(self, url: str, routes: list[str | None]) -> str:
        """TLS+h2 impersonation fallback used when builtin.com 403's
        the direct httpx user-agent. Verified live 2026-05-09: 200 with
        full ~390 KB HTML where direct returns 403/919 B.

        Cloudflare also rate-limits deep pagination via httpcloak: a
        403 or 429 here is treated as transient and only escalates to a
        hard ``ScraperError`` if it survives every retry. ``routes`` are the
        reader's, its current one first: a page refused or not answered goes
        again at once through the next one, which keeps the reader's later
        pages. With no other route, it is read again after a backoff.
        """
        if find_spec("httpcloak") is None:
            raise ScraperError(
                "Built In's 403 fallback needs httpcloak: "
                "`pip install ats-scrapers[scrapers]`."
            )

        last_status: int | None = None
        for attempt in range(1, MAX_RETRIES + 1):
            if (pacer := self._route_pacer(routes[0])) is not None:
                await pacer.wait(url)
            text = await asyncio.to_thread(self._httpcloak_get_sync, url, routes[0])
            if isinstance(text, str):
                return text
            # ``_httpcloak_get_sync`` returned the int status on non-200
            # so we can decide here whether to retry or escalate.
            last_status = text
            if last_status not in (0, 403, 429) or attempt == MAX_RETRIES:
                break
            if len(routes) > 1:
                routes.append(routes.pop(0))
                log.info(
                    "Built In: %s answered %s through httpcloak; sent again through "
                    "another address", url, last_status or "nothing",
                )
                continue
            await asyncio.sleep(
                min(RETRY_BASE_DELAY * (2 ** (attempt - 1)), MAX_RETRY_DELAY)
            )
        raise ScraperError(
            f"Built In httpcloak fallback returned {last_status or 'no response'} for "
            f"{url} after {MAX_RETRIES} retries"
        )

    def _httpcloak_get_sync(self, url: str, route: str | None) -> str | int:
        """Sync fetch via httpcloak. Returns the page text on 200, the
        bare status int otherwise so the async caller can decide
        retry/escalate without raising for transient blocks, 0 when no
        answer came."""
        try:
            r = cloak_request("GET", url, route, timeout=self.timeout)
        except Exception:  # httpcloak reports every network failure this way
            return 0
        if r.status_code != 200:
            return int(r.status_code)
        content = r.content
        if isinstance(content, bytes):
            return content.decode("utf-8", errors="replace")
        return content


class _ReaderPacer(HostPacer):
    """Paces each attempt of a listing reader's fetcher with the job pages of
    the route it goes through: the reader's own, or the spare a refusal moved
    the fetcher to."""

    def __init__(
        self, scraper: BuiltInScraper, own: HostPacer | None, spares: list[str],
    ) -> None:
        super().__init__(DETAIL_RATE)
        self._scraper = scraper
        self._own = own
        self._spares = list(spares)
        self.fetcher: Fetcher | None = None

    async def wait(self, url: str, *, timeout: float | None = None) -> None:
        # The fetcher's routes are its own, then the spares in this order.
        moved = self.fetcher.route if self.fetcher is not None else 0
        pacer = (
            self._scraper._route_pacer(self._spares[moved - 1])
            if 0 < moved <= len(self._spares)
            else self._own
        )
        if pacer is not None:
            await pacer.wait(url, timeout=timeout)


def _one_group(_host: str) -> str:
    """Paces every job page of a route together."""
    return ""


def _listing_url(path: str, page: int, days: int | None = None) -> str:
    """``/jobs`` defaults to the US; a filter view is read for every country."""
    query = f"pageSize={PAGE_SIZE}&page={page}"
    if days is not None:
        query = f"daysSinceUpdated={days}&{query}"
    if path == LISTING_PATH:
        return f"{API_ROOT}{path}?{query}"
    return f"{API_ROOT}{path}?{EVERY_COUNTRY}&{query}"


def _posted_within(since: datetime) -> int | None:
    """The shortest window of the "posted" filter that reaches back to
    ``since``; None past the longest."""
    age = datetime.now(UTC) - since
    for days in _POSTED_WITHIN_DAYS:
        if age.total_seconds() <= days * 86_400:
            return days
    return None


def _board_facets(text: str) -> tuple[list[list[str]], list[str]] | None:
    """The view facets' aliases, and the company sizes, from the
    ``Builtin.jobBoardInit`` state; ``None`` when one is missing."""
    start = text.find(_BOARD_INIT)
    if start == -1:
        return None
    try:
        state, _ = json.JSONDecoder().raw_decode(text, start + len(_BOARD_INIT))
    except json.JSONDecodeError:
        return None
    if not isinstance(state, dict):
        return None
    levels: list[list[str]] = []
    for key in (*_VIEW_FACETS, _SPLIT_FACET):
        options = state.get(key)
        aliases = [
            option["alias"]
            for option in (options if isinstance(options, list) else [])
            if isinstance(option, dict)
            and isinstance(option.get("alias"), str)
            and option["alias"]
        ]
        if not aliases:
            return None
        levels.append(aliases)
    return levels[:-1], levels[-1]


# --- cards and postings -------------------------------------------------------


def _cards(text: str) -> dict[str, str]:
    """Each job card's markup on a listing page, by job id."""
    starts = list(_CARD_RE.finditer(text))
    ends = [match.start() for match in starts[1:]] + [len(text)]
    return {
        match.group(1): text[match.start():end]
        for match, end in zip(starts, ends, strict=False)
    }


def _apply_card(job: Job, card: str) -> None:
    company = _CARD_COMPANY_RE.search(card)
    if company and (name := html.unescape(company.group(1)).strip()):
        job.company = name
    values: dict[str, tuple[str, str]] = {}
    for match in _CARD_VALUE_RE.finditer(card):
        # The pay shows twice, for wide and narrow screens.
        values.setdefault(match["icon"], (match["attrs"], match["text"]))
    if "house-building" in values:
        job.workplace_type, job.is_remote = _attendance(html.unescape(values["house-building"][1]))
    if "sack-dollar" in values:
        job.salary_summary = html.unescape(values["sack-dollar"][1]).strip() or None
    if "location-dot" in values:
        attrs, text = values["location-dot"]
        tooltip = _CARD_PLACES_RE.search(attrs)
        labels = (
            _TOOLTIP_PLACE_RE.findall(html.unescape(tooltip.group(1))) if tooltip
            else [text]
        )
        labels = [
            label for label in (html.unescape(x).strip() for x in labels)
            if label and not _PLACE_COUNT_RE.fullmatch(label)
        ]
        labels = [label for label in labels if not _office_word(_card_place(label))]
        if job.is_remote:
            labels = [label for label in labels if not _fully_remote(_card_place(label))]
        if labels:
            job.location = "; ".join(labels)
            _set_places(job, [_card_place(label) for label in labels])


def _attendance(label: str) -> tuple[WorkplaceType | None, bool | None]:
    """``In-Office``, ``Hybrid``, ``Remote``, or two of them joined by ``or``."""
    modes = {_ATTENDANCE.get(part.strip().lower()) for part in label.split(" or ")}
    if None in modes:
        return None, None
    if len(modes) == 1:
        workplace = next(iter(modes))
    else:
        workplace = "onsite_or_remote" if modes == {"onsite", "remote"} else None
    remote = True if "remote" in modes else False if modes == {"onsite"} else None
    return workplace, remote


def _card_place(label: str) -> JobLocation | None:
    """A card place: ``Boise, ID, USA``, ``Zürich, CHE`` or ``Germany``."""
    return job_location(label, country_code=label_country(label, alpha3=True))


def _fully_remote(place: JobLocation | None) -> bool:
    """Built In places an office written "Fully remote" in Fully, a village in Valais."""
    if place is None or place.country_iso != "CH":
        return False
    city = place.city or (place.label or "").split(",")[0]
    return city.strip().casefold() == "fully"


# Built In reads an office written as a word, not a town ("NYC Head Office", "Headquarters"),
# as a place of that name: Office in Machaze, Mozambique or in Lilongwe, Malawi, Headquarters
# in Arizona.
_OFFICE_WORDS = frozenset({"office", "head office", "main office", "corporate office", "headquarters", "hq"})


def _office_word(place: JobLocation | None) -> bool:
    if place is None:
        return False
    city = place.city or (place.label or "").split(",")[0]
    return city.strip().casefold() in _OFFICE_WORDS


def _page_offices(page: str) -> list[tuple[str | None, frozenset[str]]]:
    """The places a job page writes with an office word ("Office, Machaze,
    Manica, MOZ"): each one's country and the parts after the word. The
    page's posting gives them without the word ("Manica, MOZ")."""
    found = _PAGE_PLACES_RE.search(page)
    if not found:
        return []
    tooltip = _PAGE_TOOLTIP_RE.search(found["block"])
    labels = (
        _TOOLTIP_PLACE_RE.findall(html.unescape(tooltip.group(1))) if tooltip
        else _PAGE_SPAN_RE.findall(found["block"])
    )
    offices = []
    for label in (html.unescape(x).strip() for x in labels):
        place = _card_place(label) if label else None
        if place is not None and _office_word(place):
            offices.append((place.country_iso, frozenset(x.strip().casefold() for x in label.split(",")[1:])))
    return offices


def _an_office(place: JobLocation | None, offices: list[tuple[str | None, frozenset[str]]]) -> bool:
    """``place``, from a posting, is one of the page's ``offices`` without its word."""
    if place is None or place.country_iso is None:
        return False
    parts = {x.casefold() for x in (place.city, place.region) if x}
    return any(country == place.country_iso and parts <= words for country, words in offices)


def _drop_fully(job: Job) -> None:
    """Takes a Fully, Valais place the card gave off a job that can be remote."""
    kept = [place for place in job.locations or [] if not _fully_remote(place)]
    if len(kept) == len(job.locations or []):
        return
    job.locations = kept or None
    job.country_iso = primary_country(kept)
    job.location = "; ".join(place.label for place in kept) or None


def _set_places(job: Job, places: list[JobLocation | None]) -> None:
    kept = distinct_places(places)
    if not kept:
        return
    job.locations = kept
    job.country_iso = primary_country(kept)


def _apply_posting(
    job: Job, posting: dict[str, Any], offices: list[tuple[str | None, frozenset[str]]] = (),
) -> None:
    """The fields a job page's ``JobPosting`` adds to its listing card.
    ``offices``: the page's places written with an office word (``_page_offices``)."""
    description = _html_unescape_for_desc(posting.get("description"))
    if description:
        job.description = description
    organization = posting.get("hiringOrganization")
    if job.company == UNKNOWN_COMPANY and isinstance(organization, dict):
        name = organization.get("name")
        if isinstance(name, str) and name.strip():
            job.company = name.strip()
    job.posted_at = _posting_time(posting.get("datePosted")) or job.posted_at
    job.application_deadline = (
        source_timestamp(posting.get("validThrough")) or job.application_deadline
    )
    kinds = posting.get("employmentType")
    for kind in kinds if isinstance(kinds, list) else [kinds]:
        if isinstance(kind, str) and kind.upper() in _EMPLOYMENT:
            job.employment_type = _EMPLOYMENT[kind.upper()]
            break
    _apply_salary(job, posting.get("baseSalary"))
    places = posting.get("jobLocation")
    places = [p for p in (places if isinstance(places, list) else [places])
              if isinstance(p, dict) and not _office_word(place := _posting_place(p))
              and not _an_office(place, offices)]
    if job.is_remote or posting.get("jobLocationType") == "TELECOMMUTE":
        places = [p for p in places if not _fully_remote(_posting_place(p))]
        _drop_fully(job)
    _set_places(job, [_posting_place(place) for place in places])
    if job.location is None and job.locations:
        job.location = "; ".join(place.label for place in job.locations)
    if len(places) == 1 and isinstance(geo := places[0].get("geo"), dict):
        lat, lon = finite_number(geo.get("latitude")), finite_number(geo.get("longitude"))
        if lat is not None and lon is not None:
            job.lat, job.lon = lat, lon
    if job.is_remote is None and posting.get("jobLocationType") == "TELECOMMUTE":
        job.is_remote = True


def _posting_place(place: dict[str, Any]) -> JobLocation | None:
    address = place.get("address")
    if not isinstance(address, dict):
        return None
    country = address.get("addressCountry")
    if isinstance(country, dict):
        country = country.get("name")
    return job_location(
        city=address.get("addressLocality"),
        region=address.get("addressRegion"),
        country=country,
        country_code=country_from_name(country),
    )


def _apply_salary(job: Job, salary: object) -> None:
    if not isinstance(salary, dict):
        return
    amounts = salary.get("value")
    if not isinstance(amounts, dict):
        amounts = {"value": amounts}
    low = finite_number(amounts.get("minValue"))
    if low is None:
        low = finite_number(amounts.get("value"))
    high = finite_number(amounts.get("maxValue"))
    currency = salary.get("currency")
    if low is None or not (isinstance(currency, str) and len(currency.strip()) == 3):
        return
    job.salary_currency = currency.strip().upper()
    job.salary_min = low
    job.salary_max = high if high is not None else low
    job.salary_period = normalize_compensation_period(amounts.get("unitText"))


def _posting_time(value: object) -> datetime | None:
    """``datePosted``: a day, or an instant with its offset."""
    if isinstance(value, str) and _DATE_RE.fullmatch(value.strip()):
        try:
            return datetime.fromisoformat(value.strip()).replace(tzinfo=UTC)
        except ValueError:  # a day that does not exist, e.g. 2026-02-30
            return None
    return source_timestamp(value)


def _html_unescape_for_desc(value: object, *, cap: int = 25_000) -> str | None:
    """Unescape HTML entities and trim/cap, but keep tags intact so the
    post-scrape markdownify pass can preserve paragraph and list structure."""
    if not isinstance(value, str):
        return None
    out = html.unescape(value).strip()
    if not out:
        return None
    return out[:cap]
