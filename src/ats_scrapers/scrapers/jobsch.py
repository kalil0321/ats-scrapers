"""jobs.ch: Switzerland's largest direct-posting job board (~38k open in Nov 2026).

Companies pay to list on jobs.ch — postings are not syndicated from
LinkedIn / Indeed. Coverage spans all of Switzerland (DE-CH, FR-CH,
IT-CH, EN) across every sector (the API doesn't restrict to tech).
The May 2026 audit had Switzerland at 0.2% of the dataset; this is
roughly a 25× lift.

Public REST API at ``https://www.jobs.ch/api/v1/public/search`` — no
auth, no key. Pagination is ``?start=N&rows=20`` (rows hard-capped
at 20; >20 → 422). Each entry has ``company_name`` embedded so no
separate company-resolution fetch is needed. The detail-page URL
template is in ``_links.detail_*`` (German is the canonical default).

Three quirks to handle:

  - Datacenter IP geo-fence: bare httpx from a datacenter address
    returns 403 with a 919-byte block page. The scraper tries direct
    first and, on 403, falls back to a residential proxy pulled
    from the ``PROXY`` env var (``http://host:port:user:pass``,
    matching Tesla / Meta).
    Without ``PROXY`` set we raise a clear error rather than
    silently 0-scraping. Detail requests keep to the route that last
    answered and move to the other one when it answers 403.

  - Blocks partway through a run: through the proxy, jobs.ch starts
    answering 403 to every request partway through a run and keeps
    doing so for minutes. A 403 after the first answered request
    pauses every search request over its route, reopens the route's
    connections and paces the rest of the run over it, slower after
    each new block. The request goes out again at once through another
    route no block holds, else after the pause. A block that outlasts
    every pause fails the fetch: the newest windows hold most of the
    board, so skipping one would publish a fraction of it. Detail
    requests share the pacing and the pauses of their route, including
    across threads: a 403 on every route, from one that answered
    before, waits for the block to lift and asks again. A detail block
    that outlasts every pause ends the detail requests over that route.

  - Deep-pagination cap: ``start>=2000`` always returns 422
    regardless of IP, so one query reads at most 2 000 of the ~38 000
    live postings. Facet filters do not help: many postings carry no
    region, category or industry. Every posting but a few dozen has an
    initial publication date, so the scraper splits the board into
    ``publication-date-from`` / ``publication-date-to`` windows (local
    time, ``Y-m-d H:i:s``, from inclusive, to exclusive) and halves any
    window that still matches more than 2 000 postings. The unfiltered
    newest 2 000 are read first, which also picks up recent postings
    without a date.

``proxies`` spreads the search and the detail requests over several routes,
each with its own pacing and pauses: a block on one address holds only that
address. A route refused at its first search request leaves the search while
another route is still open. Without ``proxies``, the search keeps to one
route of ``proxy`` and ``retry_routes`` until it is blocked or fails, then
moves to the next one, and detail requests try them in turn. Over several
routes, a search request that fails at the network, or meets a rate limit or a
server error, goes out again at once through another route.

Single-source scraper: ``company_slug`` is informational and ignored.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import logging
import re
import threading
import time
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, ClassVar, Literal
from urllib.parse import quote

import httpx

from ats_scrapers import fetch as fetch_layer
from ats_scrapers.exceptions import ScraperError
from ats_scrapers.fetch import Fetcher, FetchResponse, RetryExhaustedError, proxy_url_from_env
from ats_scrapers.models import ATSType, Job, WorkloadPercentages
from ats_scrapers.scrapers._htmltree import parse_html
from ats_scrapers.scrapers._posting_detail import body_text, fill_missing, job_posting
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine, Sequence
    from typing import Any

    from ats_scrapers.models import EngagementType
    from ats_scrapers.scrapers._htmltree import Node

log = logging.getLogger(__name__)

API_URL = "https://www.jobs.ch/api/v1/public/search"
PER_PAGE = 20  # API hard-caps ``rows`` at 20 (>20 → 422).
MAX_CONCURRENCY = 4
DETAIL_CONCURRENCY = 4
# Public jobs.ch translation keys employment_type.1 through employment_type.6.
# ID 4 ("Supplementary income") does not specify a contractual relationship.
_ENGAGEMENT_TYPES: dict[str, EngagementType] = {
    "1": "temporary", "2": "independent_contractor", "3": "internship",
    "5": "permanent", "6": "apprenticeship",
}
# The API hard-caps deep pagination at start=2000 (==page 100). Any
# per-query fetch therefore tops out at 2 000 rows.
MAX_USABLE_OFFSET = 2000
# Default cap on pages per query — 100 × 20 rows = the API's per-query
# ceiling. Lower via ``max_pages`` for quick smoke runs.
DEFAULT_MAX_PAGES = 100

# Errors that say a detail request's route is down, not the posting.
_ROUTE_DOWN = (httpx.ProxyError, httpx.ConnectError, httpx.ConnectTimeout)

# How a route took a detail request: ``refused`` is a 403, ``down`` no connection,
# ``closed`` the route closed while the request waited for its turn.
_Outcome = Literal["answered", "refused", "down", "closed"]

# Lower bound of the publication-date walk; live postings are far younger.
EARLIEST_PUBLICATION = datetime(2000, 1, 1)
_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"
# A walk over today's board takes well under a hundred windows; a search
# that ignores the date filter would split until one-second windows.
MAX_DATE_WINDOWS = 1_000

# Seconds every search request over a route waits after a 403 that follows an
# answered request, one entry per refusal in a row. A block lifts once the
# address's request rate has dropped, which takes minutes; each pause is at most
# fetch.MAX_RETRY_AFTER, and a longer block makes the route leave or fails the read.
BLOCK_PAUSES = (30.0, 60.0)
# Search requests per second after the first block, the second, and any later.
PACED_RATES = (2.0, 1.0, 0.5)
# Requests per second each route starts at when they are spread over several:
# an address held to it read the search and every detail of a night's run
# without a block.
SPREAD_RATE = 1.0


class _PinLostError(Exception):
    """The route a search's pages go through left the search, or met a block
    or a failure while another route is free: the search is read again from
    its first page through ``lane``, or another route."""

    def __init__(self, lane: _Lane | None = None) -> None:
        super().__init__()
        self.lane = lane


class _RouteFailedError(Exception):
    """A search request failed over its route, at the network or with a rate
    limit or a server error."""

    def __init__(self, lane: _Lane, error: RetryExhaustedError) -> None:
        super().__init__(str(error))
        self.lane = lane
        self.error = error


class _BlockedError(Exception):
    """Internal marker — the API returned 403, retry the whole fetch
    via the residential-proxy fallback. Not raised at the public
    boundary."""


class _Throttle:
    """Paces the requests sent over one route and holds them all during a block.

    Requests already in flight when a pause begins neither lengthen it nor
    end the block: only the ones sent after it do. Event loops in several
    threads may share one: callers read descriptions from threads.
    """

    def __init__(self, interval: float = 0.0) -> None:
        self.answered = False
        # Refused with no request answered since: the route goes last.
        self.refused_outright = False
        self.interval = interval
        # A detail block outlasted every pause: no more detail requests.
        self.closed = False
        self._lock = threading.Lock()
        self._blocks = 0
        self._refusals = 0
        self._paused_at = float("-inf")
        self._resume_at = 0.0
        self._next_start = 0.0

    async def wait(self) -> float:
        """Wait for this request's turn and return its start time."""
        while True:
            with self._lock:
                now = time.monotonic()
                delay = max(self._resume_at, self._next_start) - now
                if delay <= 0:
                    self._next_start = now + self.interval
                    return now
            await asyncio.sleep(delay)

    async def turn(self) -> float | None:
        """``wait`` for a detail request: ``None`` once the route is closed."""
        sent_at = await self.wait()
        return None if self.closed else sent_at

    def passed(self, sent_at: float) -> None:
        with self._lock:
            self.answered = True
            self.refused_outright = False
            if sent_at >= self._paused_at:
                self._refusals = 0

    def paused_since(self, sent_at: float) -> bool:
        return sent_at < self._paused_at

    def held(self) -> bool:
        """Whether a pause holds the requests over this route."""
        with self._lock:
            return time.monotonic() < self._resume_at

    def ready_at(self) -> float:
        """When the next request over this route may start."""
        with self._lock:
            return max(self._resume_at, self._next_start)

    @property
    def spent(self) -> bool:
        return self._refusals == len(BLOCK_PAUSES)

    def pause(self) -> float:
        """Hold every request for the next pause and return its length."""
        with self._lock:
            return self._pause()

    def refused(self, sent_at: float) -> float | None:
        """Take a 403 to a request sent at ``sent_at``: the pause it starts,
        ``0.0`` when a later pause covers it, ``None`` once none is left."""
        with self._lock:
            if self.paused_since(sent_at):
                return 0.0
            if self.spent:
                return None
            return self._pause()

    def _pause(self) -> float:
        if not self._refusals:
            self._blocks += 1
            paced = 1 / PACED_RATES[min(self._blocks, len(PACED_RATES)) - 1]
            self.interval = max(self.interval, paced)
        seconds = BLOCK_PAUSES[self._refusals]
        self._refusals += 1
        self._paused_at = time.monotonic()
        self._resume_at = self._paused_at + seconds
        return seconds


class _Lane:
    """One route of a fetch's search: its client, throttle and requests."""

    def __init__(self, fetcher: Fetcher, throttle: _Throttle, index: int) -> None:
        self.fetcher = fetcher
        self.throttle = throttle
        self.index = index
        # Whether this fetch's search has been answered over this route: the
        # throttle outlives the fetch.
        self.answered = False
        self.dropped = False
        self.reopen = False
        # Requests sent or waiting to be sent over this route.
        self.load = 0
        self._sem = asyncio.Semaphore(MAX_CONCURRENCY)
        self._reopening = asyncio.Lock()
        self._in_flight = 0
        self._idle = asyncio.Event()
        self._idle.set()

    async def send(self, query: dict[str, Any]) -> tuple[float, FetchResponse]:
        """Send one search request in its turn; return its start time and response."""
        self.load += 1
        try:
            async with self._sem:
                async with self._reopening:
                    if self.reopen:
                        # Closing the client cuts requests still in flight, and the
                        # Fetcher would resend those at once, inside the pause.
                        await self._idle.wait()
                        await self.fetcher.aclose()
                        self.reopen = False
                sent_at = await self.throttle.wait()
                self._in_flight += 1
                self._idle.clear()
                try:
                    response = await self.fetcher.request(
                        "GET",
                        API_URL,
                        params=query,
                        headers={"Accept": "application/json"},
                        handled={403, 422},
                    )
                finally:
                    self._in_flight -= 1
                    if not self._in_flight:
                        self._idle.set()
        finally:
            self.load -= 1
        return sent_at, response


class _Search:
    """The routes the search requests of one fetch go through: spread over
    all of them, or with ``failover`` one at a time."""

    def __init__(self, lanes: list[_Lane], *, via_proxy: bool, failover: bool = False) -> None:
        self.lanes = lanes
        self.via_proxy = via_proxy
        self.failover = failover
        # Failing over, the route that carries the requests.
        self.active = 0
        # Whether this fetch's search has been answered over any route.
        self.answered = False
        # The route that answered each query's first page reads its other
        # pages: two routes can list the same search in different orders,
        # so pages from both would skip some postings and repeat others.
        self.pinned: dict[tuple[tuple[str, str], ...], _Lane] = {}
        self._turns = itertools.count()

    @property
    def spread(self) -> bool:
        return len(self.lanes) > 1 and not self.failover

    def open_lanes(self) -> list[_Lane]:
        return [lane for lane in self.lanes if not lane.dropped]

    def elsewhere(self, lane: _Lane) -> bool:
        """Whether another open route can take a request no pause holds."""
        return any(other is not lane and not other.throttle.held() for other in self.open_lanes())

    def other(self, lane: _Lane) -> _Lane | None:
        """The open route other than ``lane`` to send a request through, one no
        pause holds first. Failing over, the next requests go through it too."""
        others = [other for other in self.open_lanes() if other is not lane]
        if not others:
            return None
        now = time.monotonic()
        count = len(self.lanes)
        chosen = min(others, key=lambda other: (
            other.throttle.held(),
            (other.index - lane.index) % count
            if self.failover else max(other.throttle.ready_at(), now),
            other.load,
        ))
        if self.failover and self.active == lane.index:
            self.active = chosen.index
        return chosen

    def drop(self, lane: _Lane, reason: str) -> None:
        if not lane.dropped:
            lane.dropped = True
            log.warning(
                "jobs.ch: route %d of %d leaves the search: %s",
                lane.index + 1, len(self.lanes), reason,
            )

    async def send(
        self, query: dict[str, Any], *, prefer: _Lane | None = None,
    ) -> tuple[_Lane, float, FetchResponse]:
        """Send one search request over ``prefer`` while it is open, else over
        the active route when failing over, else over the open route that can
        send it first. Over several routes, a failure raises
        :class:`_RouteFailedError`."""
        lane = prefer
        if lane is None or lane.dropped:
            lane = self._pick()
        try:
            sent_at, response = await lane.send(query)
        except RetryExhaustedError as exc:
            if len(self.lanes) == 1:
                raise
            raise _RouteFailedError(lane, exc) from exc
        return lane, sent_at, response

    def _pick(self) -> _Lane:
        lanes = self.open_lanes()
        if self.failover:
            active = self.lanes[self.active]
            return (self.other(active) or lanes[0]) if active.dropped else active
        shift = next(self._turns) % len(lanes)
        now = time.monotonic()
        return min(
            lanes[shift:] + lanes[:shift],
            key=lambda lane: (max(lane.throttle.ready_at(), now), lane.load),
        )


async def _gather(coros: list[Coroutine[Any, Any, None]]) -> None:
    """Run ``coros`` together; on the first failure cancel the rest and raise it."""
    try:
        async with asyncio.TaskGroup() as group:
            for coro in coros:
                group.create_task(coro)
    except BaseExceptionGroup as failed:
        raise failed.exceptions[0] from None


@ScraperRegistry.register(ATSType.JOBSCH)
class JobsChScraper(BaseScraper):
    """jobs.ch (Switzerland) — direct-posting board.

    Single-source: ``company_slug`` is ignored.

    Knobs:
    - ``max_pages``: page cap per query (default 100, the API's own
      2,000-row window).
    - ``query_seeds``: extra keyword searches run after the date walk.
    """

    ats = ATSType.JOBSCH

    default_headers: ClassVar[dict[str, str]] = {"User-Agent": "Mozilla/5.0"}

    def __init__(
        self,
        company_slug: str,
        *,
        timeout: float = 30.0,
        include_descriptions: bool = True,
        proxy: str | None = None,
        max_pages: int = DEFAULT_MAX_PAGES,
        query_seeds: tuple[str, ...] | None = None,
        proxies: Sequence[str | None] | None = None,
    ) -> None:
        super().__init__(
            company_slug,
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=proxy,
        )
        self.max_pages = max_pages
        self._windows = 0
        self.query_seeds: tuple[str, ...] = tuple(query_seeds or ())
        # Route of the next detail request: a proxy URL, or this scraper's
        # own ``proxy`` (``None`` reads directly).
        self._detail_route: str | None = self.proxy
        self._throttles: dict[str | None, _Throttle] = {}
        self._throttles_lock = threading.Lock()
        # Routes the requests are spread over; ``""`` is a direct connection,
        # never the environment's proxy.
        self.routes: list[str | None] | None = (
            list(dict.fromkeys(route or "" for route in proxies)) if proxies else None
        )
        self._detail_turns = itertools.count()

    def _throttle(self, route: str | None) -> _Throttle:
        """The throttle every request over ``route`` shares, search and detail."""
        with self._throttles_lock:
            if route not in self._throttles:
                self._throttles[route] = _Throttle(1 / SPREAD_RATE if self.routes else 0.0)
            return self._throttles[route]

    def get_description(self, job: Job) -> str | None:
        if job.description:
            return job.description
        self._run_sync(self._enrich_descriptions([job]))
        return job.description

    async def afetch(self) -> list[Job]:
        # A new fetch gives detail routes an earlier block closed another chance.
        with self._throttles_lock:
            for throttle in self._throttles.values():
                throttle.closed = False
        if self.routes:
            return await self._fetch_all(self.routes, via_proxy=True)
        # Probe IP routing on the empty query: if the datacenter IP is
        # 403-blocked, the same probe-then-proxy escalation runs once,
        # and every subsequent seed reuses the resulting proxy_url.
        try:
            return await self._fetch_all([self.proxy, *self._retry_routes()], via_proxy=False)
        except _BlockedError:
            pass

        proxy_url = proxy_url_from_env()
        if proxy_url is None:
            raise ScraperError(
                "jobs.ch returned 403 (likely datacenter IP block) and "
                "no PROXY env var is set. Set PROXY=http://host:port:user:pass "
                "to a residential proxy to enable the "
                "fallback path."
            )
        log.info(
            "jobs.ch: direct request 403'd — retrying via PROXY "
            "residential fallback."
        )
        return await self._fetch_all([proxy_url], via_proxy=True)

    async def _fetch_all(self, routes: list[str | None], *, via_proxy: bool) -> list[Job]:
        """Read the unfiltered search, then every publication-date window,
        then each keyword seed, deduping by ``job_id``.

        Without the proxy, a 403 on the first request, or a block that
        outlasts every pause, escalates to the caller (proxy fallback).
        Through the proxy, a block that outlasts every pause fails the fetch.
        Over several routes, it fails once no route is left.
        """
        seen: set[str] = set()
        all_jobs: list[Job] = []

        def absorb(items: list[dict[str, Any]]) -> None:
            for it in items:
                job = self._parse(it)
                if job is None or job.ats_id in seen:
                    continue
                seen.add(job.ats_id)
                all_jobs.append(job)

        async with contextlib.AsyncExitStack() as stack:
            lanes: list[_Lane] = []
            for index, route in enumerate(routes):
                # A lane keeps to its route: the pages of one search come from
                # one address. Over several, a failed request goes out again at
                # once through another lane.
                fetcher = self.make_fetcher(
                    proxy=route, routes=None, retries=1 if len(routes) > 1 else None,
                )
                # A ``None`` route is the direct-IP probe: it must not fall back
                # to the env proxy (the Fetcher's default), which is kept for
                # the explicit 403 escalation in :meth:`afetch`.
                fetcher.proxy = route
                await stack.enter_async_context(fetcher)
                lanes.append(_Lane(fetcher, self._throttle(route), index))
            search = _Search(lanes, via_proxy=via_proxy, failover=self.routes is None)
            first = await self._fetch_page(search, start=0)
            total = int(first.get("total_hits") or 0)

            async def unfiltered() -> None:
                await self._drain(search, {}, first, absorb)
                log.info("jobs.ch: unfiltered search → %d of %d rows", len(all_jobs), total)

            async def dated() -> None:
                latest = datetime.now(UTC).replace(tzinfo=None) + timedelta(days=2)
                await self._check_date_filter(search, latest)
                self._windows = 0
                await self._walk_dates(
                    search, EARLIEST_PUBLICATION, latest.replace(microsecond=0), absorb,
                )
                log.info(
                    "jobs.ch: date windows → %d unique rows of %d", len(all_jobs), total,
                )

            if total <= MAX_USABLE_OFFSET:
                await unfiltered()
            elif search.spread:
                # Each search keeps to one route: the others read the windows.
                await _gather([unfiltered(), dated()])
            else:
                await unfiltered()
                await dated()

            for seed in self.query_seeds:
                params = {"query": seed}
                first = await self._fetch_page(search, start=0, params=params)
                await self._drain(search, params, first, absorb)
                log.info("jobs.ch: query=%s → total %d unique rows", seed, len(all_jobs))

        self._detail_route = routes[search.active]
        if self.include_descriptions and all_jobs:
            await self._enrich_descriptions(all_jobs)
        return all_jobs

    async def _check_date_filter(self, search: _Search, latest: datetime) -> None:
        """Raise unless a window before 2000 and one a year ahead are empty.

        A search that ignores either bound would match postings there.
        """
        for start in (datetime(1990, 1, 1), latest + timedelta(days=365)):
            params = {
                "publication-date-from": start.strftime(_DATE_FORMAT),
                "publication-date-to": (start + timedelta(days=1)).strftime(_DATE_FORMAT),
            }
            page = await self._fetch_page(search, start=0, params=params)
            if int(page.get("total_hits") or 0):
                raise ScraperError(
                    f"jobs.ch matched postings in the empty window {params}; "
                    "the search no longer filters by publication date"
                )

    async def _walk_dates(
        self,
        search: _Search,
        start: datetime,
        end: datetime,
        absorb: Callable[[list[dict[str, Any]]], None],
    ) -> None:
        """Read every posting first published in ``[start, end)``."""
        self._windows += 1
        if self._windows > MAX_DATE_WINDOWS:
            raise ScraperError(
                f"jobs.ch: the publication-date walk passed {MAX_DATE_WINDOWS} "
                "windows; refusing to go on"
            )
        params = {
            "publication-date-from": start.strftime(_DATE_FORMAT),
            "publication-date-to": end.strftime(_DATE_FORMAT),
        }
        first = await self._fetch_page(search, start=0, params=params)
        total = int(first.get("total_hits") or 0)
        if total > MAX_USABLE_OFFSET:
            middle = (start + (end - start) / 2).replace(microsecond=0)
            if start < middle < end:
                await _gather([
                    self._walk_dates(search, start, middle, absorb),
                    self._walk_dates(search, middle, end, absorb),
                ])
                return
            log.warning(
                "jobs.ch: %d postings first published at %s; only %d are reachable",
                total, params["publication-date-from"], MAX_USABLE_OFFSET,
            )
        await self._drain(search, params, first, absorb)

    async def _drain(
        self,
        search: _Search,
        params: dict[str, str],
        first: dict[str, Any],
        absorb: Callable[[list[dict[str, Any]]], None],
    ) -> None:
        """Absorb ``first`` and every following page of the same query."""

        async def one(offset: int) -> None:
            payload = await self._fetch_page(search, start=offset, params=params)
            absorb(payload.get("documents") or [])

        # A route loses the search when it leaves, or at a block or a failure.
        for _ in range(len(search.lanes) * (len(BLOCK_PAUSES) + 1)):
            absorb(first.get("documents") or [])
            total = int(first.get("total_hits") or 0)
            if total <= PER_PAGE:
                return
            usable = min(total, MAX_USABLE_OFFSET)
            page_count = min((usable + PER_PAGE - 1) // PER_PAGE, self.max_pages)
            try:
                await _gather([one(PER_PAGE * i) for i in range(1, page_count)])
                return
            except _PinLostError as lost:
                first = await self._fetch_page(search, start=0, params=params, prefer=lost.lane)
        raise ScraperError(f"jobs.ch: the routes that read the search {params} kept losing it")

    async def _enrich_descriptions(self, jobs: list[Job]) -> None:
        """Fill descriptions, reading a job on the other route when one answers 403.

        Refused on every route, by one that answered before, the job waits for
        that route's block to lift and is asked again.
        """
        routes = self.routes or list(dict.fromkeys(
            [self._detail_route, self.proxy, proxy_url_from_env(), *self._retry_routes()]
        ))
        clients: dict[str | None, httpx.AsyncClient] = {}

        async with contextlib.AsyncExitStack() as stack:
            def client(route: str | None) -> httpx.AsyncClient:
                if route not in clients:
                    clients[route] = httpx.AsyncClient(
                        timeout=self.timeout, follow_redirects=True,
                        **fetch_layer.client_options(route),
                    )
                    stack.push_async_callback(clients[route].aclose)
                return clients[route]

            async def enrich(job: Job) -> None:
                while True:
                    blocked: tuple[_Throttle, float] | None = None
                    for route in self._detail_order(routes):
                        throttle = self._throttle(route)
                        if throttle.closed:
                            continue
                        outcome, sent_at = await self._enrich_description(
                            client(route), throttle, job,
                        )
                        if outcome == "answered":
                            throttle.passed(sent_at)
                            self._detail_route = route
                            return
                        if outcome == "refused" and not throttle.answered:
                            throttle.refused_outright = True
                        if outcome == "refused" and throttle.answered and blocked is None:
                            blocked = (throttle, sent_at)
                    if blocked is None:
                        return
                    throttle, sent_at = blocked
                    pause = throttle.refused(sent_at)
                    if pause is None:
                        throttle.closed = True
                        log.warning(
                            "jobs.ch: detail requests still refused after pausing %.0fs; "
                            "no more detail requests over that route",
                            sum(BLOCK_PAUSES),
                        )
                    elif pause:
                        log.warning(
                            "jobs.ch: 403 on a detail request; pausing every request "
                            "over its route for %.0fs", pause,
                        )

            await fill_missing(jobs, enrich, DETAIL_CONCURRENCY)

    def _retry_routes(self) -> list[str]:
        """``retry_routes`` other than this scraper's own ``proxy``."""
        # A ``None`` route is the direct one here, as ``""`` is.
        own = self.proxy or ""
        return [route for route in dict.fromkeys(self.retry_routes or ()) if route != own]

    def _detail_order(self, routes: list[str | None]) -> list[str | None]:
        """The routes in the order a posting tries them.

        One route: the one that last answered goes first. Spread over
        ``proxies``: the one that can send first leads, and the routes refused
        outright go last.
        """
        if not self.routes:
            first = self._detail_route
            return [first, *(r for r in routes if r != first)]
        shift = next(self._detail_turns) % len(routes)
        now = time.monotonic()
        return sorted(
            routes[shift:] + routes[:shift],
            key=lambda route: (
                self._throttle(route).refused_outright,
                max(self._throttle(route).ready_at(), now),
            ),
        )

    async def _enrich_description(
        self, client: httpx.AsyncClient, throttle: _Throttle, job: Job,
    ) -> tuple[_Outcome, float]:
        """Fill ``job.description``, each request in its turn on the client's route.

        Returns how the route took the job and when its last request was sent.
        """
        if job.ats_id:
            if (sent_at := await throttle.turn()) is None:
                return "closed", 0.0
            url = f"{API_URL}/job/{quote(job.ats_id, safe='')}"
            try:
                response = await client.get(url, headers={"Accept": "application/json"})
                if response.status_code == 403:
                    return "refused", sent_at
                if response.status_code in {401, 410, 429}:
                    return "answered", sent_at
                if response.status_code == 200:
                    item = response.json()
                    if isinstance(item, dict) and item.get("job_id") == job.ats_id:
                        _apply_employment_fields(job, item)
                        job.description = _api_description(item)
                        if job.description:
                            return "answered", sent_at
            except _ROUTE_DOWN:
                return "down", sent_at
            except (httpx.HTTPError, ValueError):
                pass
        if (sent_at := await throttle.turn()) is None:
            return "closed", 0.0
        try:
            page = await client.get(str(job.url), headers={"Accept": "text/html"})
        except _ROUTE_DOWN:
            return "down", sent_at
        except httpx.HTTPError:
            return "answered", sent_at
        if page.status_code == 200:
            tree = parse_html(page.text)
            if job.workload_percentages is None:
                job.workload_percentages = _page_workload(tree)
            text = _extract_description(page.text, tree)
            job.description = None if text and _OUTAGE_NOTICE.match(text) else text
        return ("refused" if page.status_code == 403 else "answered"), sent_at

    async def _fetch_page(
        self,
        search: _Search,
        *,
        start: int,
        params: dict[str, str] | None = None,
        prefer: _Lane | None = None,
    ) -> dict[str, Any]:
        query: dict[str, Any] = {"start": start, "rows": PER_PAGE, **(params or {})}
        pin = tuple(sorted((params or {}).items()))
        failures = 0
        # The shared Fetcher owns retries/backoff for 429/5xx and network
        # errors over one route; over several, a failed request goes out
        # again through another one. 403 (address blocked) and 422 (past the
        # deep-pagination cap) are provider quirks handled here.
        while True:
            pinned = search.pinned.get(pin) if start else None
            if pinned is not None and pinned.dropped:
                raise _PinLostError
            try:
                lane, sent_at, response = await search.send(query, prefer=pinned or prefer)
            except _RouteFailedError as failed:
                failures += 1
                prefer = search.other(failed.lane)
                if failures >= max(len(search.lanes), fetch_layer.DEFAULT_RETRIES):
                    raise failed.error from failed.error.__cause__
                if prefer is None:
                    # The last open route: sent again over it after a short
                    # backoff, as a fetcher of its own would.
                    await asyncio.sleep(min(
                        fetch_layer.DEFAULT_RETRY_BASE_DELAY * 2 ** (failures - 1),
                        fetch_layer.DEFAULT_MAX_RETRY_DELAY,
                    ))
                    continue
                log.info("jobs.ch: %s; sent again through another route", failed.error)
                if pinned is not None:
                    raise _PinLostError(prefer) from None
                continue
            prefer = None
            throttle = lane.throttle
            if response.status_code == 403 and lane.dropped:
                # Refused on a route that left the search while this waited.
                continue
            if response.status_code != 403:
                throttle.passed(sent_at)
                lane.answered = search.answered = True
                if not start:
                    search.pinned[pin] = lane
                break
            if not lane.answered and len(search.open_lanes()) > 1:
                # Refused outright: the other routes read on.
                throttle.refused_outright = True
                search.drop(lane, f"403 at its first search request (start={start})")
                continue
            if not search.via_proxy and not search.answered:
                # The address is refused outright (datacenter IPs).
                raise _BlockedError(f"jobs.ch returned 403 at start={start}")
            if not throttle.paused_since(sent_at):
                if throttle.spent:
                    message = (
                        f"jobs.ch returned 403 at start={start} {params or {}} "
                        f"after pausing {sum(BLOCK_PAUSES):.0f}s for the block to lift"
                    )
                    if len(search.open_lanes()) > 1:
                        search.drop(lane, message)
                        continue
                    if search.via_proxy:
                        raise ScraperError(message)
                    raise _BlockedError(message)
                pause = throttle.pause()
                log.warning(
                    "jobs.ch: 403 at start=%d %s on route %d of %d; pausing its search "
                    "requests for %.0fs",
                    start, params or {}, lane.index + 1, len(search.lanes), pause,
                )
                # A rotating proxy hands new connections a new exit address.
                lane.reopen = True
            if search.elsewhere(lane):
                prefer = search.other(lane)
                if pinned is not None:
                    # Its other pages would wait out the pause.
                    raise _PinLostError(prefer)
        if response.status_code == 422:
            if start == 0:
                # The first page of a search is never past the cap: the
                # API rejected the search itself.
                raise ScraperError(
                    f"jobs.ch rejected the search {params or {}}: {response.text[:200]}"
                )
            # Past the search-engine cap (rare; API caps deep
            # pagination differently per query). Treat as exhausted.
            return {"documents": [], "total_hits": 0}
        try:
            return response.json()
        except ValueError as exc:
            raise ScraperError(
                f"jobs.ch returned non-JSON at start={start}: {exc}"
            ) from exc

    def _parse(self, item: dict[str, Any]) -> Job | None:
        ats_id = str(item.get("job_id") or "")
        title = (item.get("title") or "").strip()
        company = (item.get("company_name") or "").strip()
        if not ats_id or not title:
            return None

        url = _detail_url(item, ats_id)

        # ``place`` is the city name; ``regions`` is a numeric path
        # (cantons + sub-regions) we don't have a name table for. The
        # city is enough for downstream geo-search.
        place = (item.get("place") or "").strip() or None
        location = f"{place}, Switzerland" if place else "Switzerland"
        # Region 5 holds postings abroad ("Bayern Deutschland/ Österreich", Vaduz).
        regions = item.get("regions")
        abroad = isinstance(regions, list) and any(
            isinstance(r, dict) and r.get("lvl_0") == 5 for r in regions
        )

        posted_at = _parse_iso(
            item.get("publication_date") or item.get("initial_publication_date")
        )

        raw: dict[str, Any] = {}
        languages = [
            entry.get("language") for entry in (item.get("language_skills") or [])
            if isinstance(entry, dict) and entry.get("language")
        ]
        if languages:
            raw["languages"] = languages
        if item.get("company_id"):
            raw["company_id"] = str(item["company_id"])
        if item.get("company_segmentation"):
            raw["company_segmentation"] = item["company_segmentation"]

        job = Job(
            url=url,
            title=title,
            company=company or "Unknown",
            ats_type=ATSType.JOBSCH,
            ats_id=ats_id,
            description=_api_description(item),
            location=location,
            country_iso=None if abroad else "CH",
            posted_at=posted_at,
            fetched_at=datetime.now(UTC),
            raw=raw or None,
        )
        _apply_employment_fields(job, item)
        return job


def _apply_employment_fields(job: Job, item: dict[str, Any]) -> None:
    raw = dict(job.raw or {})
    if grades := item.get("employment_grades"):
        raw["employment_grades"] = grades
        if isinstance(grades, list) and all(
            type(n) in (int, float) and 0 <= n <= 100 for n in grades
        ):
            job.workload_percentages = WorkloadPercentages(values=list(dict.fromkeys(grades)))
            if all(n == 100 for n in grades):
                job.employment_type = "FULL_TIME"
            elif all(n < 100 for n in grades):
                job.employment_type = "PART_TIME"
            else:
                job.employment_type = None
    if isinstance(ids := item.get("employment_type_ids"), list) and ids:
        raw["employment_type_ids"] = ids
        choices = {_ENGAGEMENT_TYPES.get(str(value)) for value in ids}
        job.engagement_type = choices.pop() if len(choices) == 1 else None
    job.raw = raw or None


def _detail_url(item: dict[str, Any], job_id: str) -> str:
    """Prefer ``_links.detail_{lang}.href`` when present (jobs.ch ships
    a localized detail URL per row), else fall back to the documented
    canonical English URL pattern.
    """
    links = item.get("_links") or {}
    if isinstance(links, dict):
        for key in ("detail_en", "detail_de", "detail_fr", "detail_it"):
            entry = links.get(key)
            if isinstance(entry, dict):
                href = entry.get("href")
                if isinstance(href, str) and href:
                    return href
    return f"https://www.jobs.ch/en/vacancies/detail/{job_id}/"


def _parse_iso(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


# The notice of an employer's own site, kept by jobs.ch as the posting (Leonteq).
_OUTAGE_NOTICE = re.compile(r"Due to maintenance, our service is currently suspended\.")


def _api_description(item: dict[str, Any]) -> str | None:
    text = _api_text(item)
    return None if text and _OUTAGE_NOTICE.match(text) else text


def _api_text(item: dict[str, Any]) -> str | None:
    # Search and the multi-ID endpoint return a preview. Only the vacancy
    # endpoint normally supplies the employer's original template sections.
    body = body_text(item.get("template_text"))
    if body:
        sections = [body_text(item.get("template_lead_text")), body,
                    body_text(item.get("template_contact_address"))]
        return "\n\n".join(dict.fromkeys(s for s in sections if s))[:25_000]

    if isinstance(template := item.get("template"), str) and template.strip():
        root = parse_html(template)
        content = root.find("body") or root
        if content.find("p") or content.find("li"):
            return content.lines()[:25_000] or None
    return None


def _page_workload(tree: Node) -> WorkloadPercentages | None:
    for node in tree.walk():
        if node.attrs.get("data-cy") != "info-workload":
            continue
        match = re.fullmatch(r"(\d+(?:[.,]\d+)?)\s*(?:%?\s*[–-]\s*(\d+(?:[.,]\d+)?)\s*)?%", node.text())
        if match:
            low = float(match[1].replace(",", "."))
            high = float(match[2].replace(",", ".")) if match[2] else low
            if 0 <= low <= high <= 100:
                if match[2] is None:
                    return WorkloadPercentages(values=[low])
                return WorkloadPercentages(minimum=low, maximum=high)
    return None


def _extract_description(page: str, tree: Node) -> str | None:
    # The JSON-LD can be automatically translated. The visible vacancy
    # section preserves the original and may also contain a separate summary.
    for node in tree.walk():
        if node.attrs.get("data-cy") == "vacancy-description":
            labels = {"About the job", "Über den Job", "À propos de l’emploi"}
            node.children = [
                child for child in node.children
                if isinstance(child, str) or (
                    child.attrs.get("data-cy") != "info-block"
                    and not (child.tag == "h4" and child.text() in labels)
                )
            ]
        elif not {"vacancy-description", "job-description"}.intersection(node.classes):
            continue
        if text := node.lines():
            return text[:25_000]
    return body_text(job_posting(page).get("description"))[:25_000] or None
