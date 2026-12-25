"""Sites that list their job pages in sitemaps, each page carrying schema.org
JobPosting data.

The sitemaps name no titles, so posting pages are read, with or without
``include_descriptions``: their schema.org data gives the title, the
employer, the places, the dates, the pay and the description (left out with
``include_descriptions=False``). A posting missing from the sitemaps is
closed. A sitemap ``lastmod`` is kept as ``source_updated_at``.

``known`` holds postings read before, by posting URL, as the scraper read
them, those it leaves out too (``raw["left_out"]``). A posting whose sitemap
``lastmod`` is the one stored (or that has none, like the stored one) is taken
from it without reading its page. A posting without ``lastmod`` is therefore
read again only once ``known`` forgets it: give a store that drops entries
after a while (the pipeline's reads each page again every week or two).

robots.txt of each host read is honoured for the ``ats-scrapers`` token: a
sitemap or page it keeps closed fails the read, and so does a robots.txt that
answers a server error. Its ``Crawl-delay`` spaces every later request to the
host, each try included, on top of ``pacer``.

``pacer`` spaces every try and honours a 429's ``Retry-After`` unless
``retry_routes`` gives another address to try at once. Readers that accept
``proxies`` spread posting pages over those routes instead, each paced by
its entry in ``pacers`` or by ``pacer``, and rest a refused or failed route
for two minutes while another is available.
A site that answers 403 refuses the reader (a bot wall answers so): the read
fails and is not tried another way.
"""

from __future__ import annotations

import asyncio
import html
import ipaddress
import logging
import re
import time
from contextlib import AsyncExitStack, asynccontextmanager, closing
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, ClassVar
from urllib.parse import urljoin, urlsplit

import httpx
from pydantic import HttpUrl

from ats_scrapers.exceptions import (
    CompanyNotFoundError,
    DetailFetchError,
    PostingClosedError,
    ScraperError,
)
from ats_scrapers.fetch import MAX_RETRY_AFTER, HostPacer, RetryExhaustedError, cloak_options
from ats_scrapers.models import (
    EmploymentType,
    Job,
    JobLocation,
    normalize_compensation_period,
    primary_country,
)
from ats_scrapers.scrapers._details import (
    detail_request,
    httpcloak_response,
    response_error,
    transport_error,
)
from ats_scrapers.scrapers._job_places import (
    COUNTRY_ALIASES,
    distinct_places,
    job_location,
    label_country,
)
from ats_scrapers.scrapers._posting_detail import body_text, job_posting
from ats_scrapers.scrapers._posting_fields import finite_number
from ats_scrapers.scrapers._public_page import REDIRECTS
from ats_scrapers.scrapers._robots import CLOSED, Rule, allowed, crawl_delay, rules
from ats_scrapers.scrapers._slug import require_http_url
from ats_scrapers.scrapers._source_timestamp import source_timestamp
from ats_scrapers.scrapers.base import BaseScraper

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Mapping, MutableMapping, Sequence

    from ats_scrapers.fetch import Fetcher, FetchResponse

logger = logging.getLogger(__name__)

DETAIL_CONCURRENCY = 2
ROUTE_REST_SECONDS = 120.0
# Tries at a request when a pacer is given, each one paced.
PACED_ATTEMPTS = 3
# Seconds a site that refuses a request (429) without a Retry-After is left
# alone, times the try.
REFUSED_SECONDS = 30.0
MAX_DESCRIPTION_LEN = 25_000
ROBOTS_TOKEN = "ats-scrapers"
# Redirects followed to reach a robots.txt (RFC 9309 asks for five at least).
ROBOTS_REDIRECTS = 5
# Starts a second, per host, of the pacer that keeps the crawl delays sites
# ask for: hosts that ask for none are not held back.
DELAY_PACER_PER_SECOND = 1_000.0

# Tags may carry a namespace prefix (``<sm:url>``) and attributes
# (``<url xmlns="...">``).
_NS = r"(?:[A-Za-z_][\w.-]*:)?"
_ATTRS = r"(?:\s[^>]*)?"
_LOC_TAG = rf"<{_NS}loc{_ATTRS}>"
_LOC = re.compile(rf"{_LOC_TAG}\s*(?:<!\[CDATA\[)?\s*([^<\]\s]+)")
_URL = re.compile(rf"<{_NS}url{_ATTRS}>(.*?)</{_NS}url>", re.DOTALL)
_SITEMAP = re.compile(rf"<{_NS}sitemap{_ATTRS}>(.*?)</{_NS}sitemap>", re.DOTALL)
_LASTMOD = re.compile(rf"<{_NS}lastmod{_ATTRS}>\s*([^<\s]+)\s*</{_NS}lastmod>")
# Some plugins sign their sitemaps in a comment after the last tag.
_AFTER_ROOT = r"\s*(?:<!--[^>]*-->\s*)*"
# Each root's entries: every opening tag must start an entry that is read.
_ENTRIES = {
    "urlset": (re.compile(rf"<{_NS}url(?=[\s>])"), _URL),
    "sitemapindex": (re.compile(rf"<{_NS}sitemap(?=[\s>])"), _SITEMAP),
}
# Answers after which a paced request is sent again.
_AGAIN = frozenset({408, 429}) | frozenset(range(500, 600))
_INVISIBLE = re.compile(r"[­​-‍⁠﻿]")
# Countries as sites write them in their own language.
_ENDONYMS = {
    "belgië": "BE", "belgique": "BE", "česká republika": "CZ", "česko": "CZ", "danmark": "DK",
    "deutschland": "DE", "españa": "ES", "frankreich": "FR", "italia": "IT", "luxemburg": "LU",
    "magyarország": "HU", "nederland": "NL", "niederlande": "NL", "norge": "NO", "österreich": "AT",
    "polska": "PL", "românia": "RO", "schweiz": "CH", "slovensko": "SK", "suisse": "CH", "suomi": "FI",
    "sverige": "SE", "svizzera": "CH",
}
_EMPLOYMENT: dict[str, EmploymentType] = {
    "FULL_TIME": "FULL_TIME",
    "PART_TIME": "PART_TIME",
    "CONTRACTOR": "CONTRACT",
    "TEMPORARY": "TEMPORARY",
    "INTERN": "INTERN",
}


class UnreadableError(Exception):
    """A page that carries no posting that can be read."""


class LeftOutError(Exception):
    """A posting page whose posting the scraper leaves out; the message says why."""


@dataclass(eq=False)
class _Route:
    fetch: Fetcher
    pacer: HostPacer | None
    active: int = 0
    resting_until: float = 0.0

    def expected_wait(self, url: str) -> float:
        estimate = getattr(self.pacer, "expected_wait", None)
        return estimate(url) if estimate is not None else 0.0


class _Routes:
    """Clients for one read, in turn order for equally paced requests."""

    def __init__(self, routes: list[_Route]) -> None:
        self.first = routes[0].fetch
        self.size = len(routes)
        self._order = routes
        self._available = asyncio.Event()

    def _ready(self) -> list[_Route]:
        now = time.monotonic()
        return [route for route in self._order if route.resting_until <= now] or self._order

    @asynccontextmanager
    async def turn(self, url: str, delays: HostPacer | None) -> AsyncIterator[_Route]:
        if self.size == 1:
            route = self._order[0]
            if delays is not None:
                await delays.wait(url)
            if route.pacer is not None:
                await route.pacer.wait(url)
            yield route
            return

        while True:
            free = [route for route in self._ready() if route.active < DETAIL_CONCURRENCY]
            if not free:
                self._available.clear()
                await self._available.wait()
                continue
            # A shared pacer's estimate shrinks between calls, even for a tie.
            route = free[0]
            if any(other.pacer is not route.pacer for other in free):
                route = min(free, key=lambda candidate: candidate.expected_wait(url))
            self._order.remove(route)
            self._order.append(route)
            route.active += 1
            try:
                if route.pacer is not None:
                    await route.pacer.wait(url)
                if delays is not None:
                    await delays.wait(url)
                # Another page may have rested this route during either wait.
                if route not in self._ready():
                    continue
                yield route
                return
            finally:
                route.active -= 1
                self._available.set()

    def move_on(self, route: _Route, url: str, failure: str, used: int) -> bool:
        if self.size == 1:
            return route.fetch.rotate(url, failure, used)
        now = time.monotonic()
        route.resting_until = now + ROUTE_REST_SECONDS
        return any(other.resting_until <= now for other in self._order)


class SitemapPostingScraper(BaseScraper):
    """Subclasses list the postings (:meth:`_postings`), say which URLs are
    posting pages (:meth:`_posting_id`) and may fill more (:meth:`_fill`)."""

    #: Names the source in messages ("Paradox").
    source: ClassVar[str]
    # A read fails when more of the listed pages than this share carry no
    # posting, and always when none does.
    unreadable_share: ClassVar[float] = 1.0

    default_headers: ClassVar[dict[str, str]] = {
        "User-Agent": f"Mozilla/5.0 (compatible; {ROBOTS_TOKEN}/1.0)",
        "Accept": "text/html,application/xhtml+xml,application/xml",
    }

    def __init__(
        self,
        site: str,
        *,
        company_name: str | None = None,
        timeout: float = 30.0,
        include_descriptions: bool = True,
        proxy: str | None = None,
        pacer: HostPacer | None = None,
        proxies: Sequence[str | None] | None = None,
        pacers: Sequence[HostPacer | None] | None = None,
        known: MutableMapping[str, Job] | None = None,
    ) -> None:
        addresses = [address or "" for address in proxies] if proxies else [proxy]
        if pacers is None:
            pacers = [pacer] * len(addresses)
        if len(pacers) != len(addresses):
            raise ValueError("pacers needs one pacer for each route in proxies")
        super().__init__(site, timeout=timeout, include_descriptions=include_descriptions, proxy=addresses[0])
        self.company_name = " ".join((company_name or "").split()) or None
        self.pacer = pacers[0]
        self._spread = list(zip(addresses, pacers, strict=True)) if len(addresses) > 1 else []
        self.known = known
        self._robots: dict[str, list[Rule]] = {}
        # Per host, apart from ``pacer``: one that groups every host (a pacer per
        # egress address) would space them all.
        self._delays: HostPacer | None = None

    async def _postings(self, fetch: Fetcher) -> dict[str, tuple[str, datetime | None]]:
        """The postings the sitemaps list, in order: each posting URL with its
        id and the time it last changed."""
        raise NotImplementedError

    def _posting_id(self, url: str) -> str | None:
        """The id of the posting whose page ``url`` is; ``None`` when it is not
        one of this site's posting pages."""
        raise NotImplementedError

    def _fill(self, job: Job, posting: dict[str, Any], page: str, posting_id: str) -> None:
        """Fill ``job`` from its page; raises :class:`LeftOutError` for a
        posting the scraper leaves out."""
        fill_posting(job, posting, self.company_name)

    def _keep(self, job: Job) -> bool:
        """Whether a posting read, or taken from ``known``, is returned."""
        return not (job.raw or {}).get("left_out")

    async def afetch(self) -> list[Job]:
        async with AsyncExitStack() as stack:
            pages = await self._open_pages(stack)
            postings = await self._postings(pages.first)
            read = await self._read_pages(pages, postings)
        jobs = [job for url in postings if (job := read.get(url)) is not None]
        return [job for job in jobs if self._keep(job)]

    async def _open_pages(self, stack: AsyncExitStack) -> _Routes:
        """The routes posting pages are read through, open until ``stack`` closes."""
        async def open_route(**options: Any) -> Fetcher:
            fetcher = self.make_fetcher(follow_redirects=False, missing_host_not_found=True, **options)
            return await stack.enter_async_context(fetcher)

        if self._spread:
            return _Routes([
                _Route(await open_route(proxy=address, routes=None, retries=1), pacer)
                for address, pacer in self._spread
            ])
        fetch = await open_route(retries=1 if self.pacer is not None else None)
        if self.pacer is None:
            fetch.pacer = self._delays
        return _Routes([_Route(fetch, self.pacer)])

    async def _read_pages(
        self, pages: _Routes, postings: dict[str, tuple[str, datetime | None]],
    ) -> dict[str, Job | None]:
        """Each posting by URL, ``None`` when it is gone; one page that cannot
        be read fails the read."""
        read: dict[str, Job | None] = {}
        unreadable: list[str] = []
        pending = iter(postings.items())

        async def worker() -> None:
            for url, (posting_id, changed) in pending:
                try:
                    read[url] = await self._posting(pages, url, posting_id, changed)
                except UnreadableError:
                    unreadable.append(url)

        limit = DETAIL_CONCURRENCY * pages.size
        workers = [asyncio.ensure_future(worker()) for _ in range(min(limit, len(postings)))]
        try:
            await asyncio.gather(*workers)
        finally:
            # One failure ends the pass before the client closes.
            for task in workers:
                task.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
        # Pages without a posting past the share are a maintenance or block
        # page, not closed postings.
        if unreadable and (
            len(unreadable) == len(postings) or len(unreadable) > self.unreadable_share * len(postings)
        ):
            raise ScraperError(
                f"{self.source} site {self.company_slug}: {len(unreadable)} of {len(postings)} posting pages"
                " carry no posting",
            )
        return read

    def get_description(self, job: Job) -> str | None:
        """Fill ``job`` from its page and return the description; ``None``
        when the page cannot be read or the posting is gone."""
        if not job.description:
            try:
                read = self.get_details(job)
            except (DetailFetchError, PostingClosedError) as exc:
                logger.warning("%s posting %s not read: %s", self.source, job.url, exc)
                return None
            self._adopt_detail(job, read)
            job.description = read.description
        return job.description

    def get_details(self, job: Job) -> Job:
        """Read ``job``'s page and return a filled copy; never mutates ``job``.

        Raises :class:`PostingClosedError` when the site answers that the
        posting is gone (404 or 410) or the scraper now leaves it out, and
        :class:`DetailFetchError` on any other answer that is not the
        posting, a redirect included, and when robots.txt keeps the page
        closed. One request (and robots.txt once), no retry.
        """
        url = str(job.url)
        posting_id = self._posting_id(url)
        if posting_id is None:
            raise DetailFetchError(
                f"{self.source} job URL is not a posting page of {self.company_slug}: {url}", status_code=None, url=url,
            )
        if not self._robots_allow_sync(url):
            raise DetailFetchError(f"robots.txt keeps {url} closed", status_code=None, url=url)
        response = self._get_sync(url)
        if response.status_code in (404, 410):
            raise PostingClosedError(f"{self.source} posting {url} is gone ({response.status_code})")
        if response.status_code != 200:
            raise response_error(self.source, url, response)
        posting = job_posting(response.text)
        if not posting:
            raise response_error(self.source, url, response, reason="a page without the posting")
        detail = job.model_copy(deep=True)
        try:
            self._fill(detail, posting, response.text, posting_id)
        except LeftOutError as exc:
            raise PostingClosedError(f"{self.source} posting {url} {exc}") from None
        except (AttributeError, TypeError, ValueError) as exc:  # ValidationError included
            raise response_error(self.source, url, response, reason="a malformed posting") from exc
        if not self._keep(detail):
            raise PostingClosedError(f"{self.source} posting {url} is no longer open")
        detail.fetched_at = datetime.now(UTC)
        return detail

    def _get_sync(self, url: str) -> httpx.Response:
        for pacer in (self._delays, self.pacer):
            if pacer is not None:
                pacer.wait_sync(url)
        try:
            response = detail_request(
                self, url, follow_redirects=False,
                send=self._cloak_detail if self.fetch_engine == "cloak" and self.transport is None else None,
            )
        except httpx.HTTPError as exc:
            raise transport_error(self.source, url, exc) from exc
        if response.status_code == 429 and self.pacer is not None:
            _refused(self.pacer, url, retry_after(response.headers), 1)
        return response

    def _cloak_detail(
        self, request: httpx.Request, proxy: str | None, follow_redirects: bool,
    ) -> httpx.Response:
        import httpcloak  # type: ignore[import-untyped]

        route = cloak_options(proxy)
        route.update(allow_redirects=follow_redirects, retry=0)
        url, headers = str(request.url), dict(request.headers)
        try:
            if "local_address" in route:
                with closing(httpcloak.Session(**route)) as session:
                    response = session.request(request.method, url, headers=headers, timeout=self.timeout)
            else:
                response = httpcloak.request(request.method, url, headers=headers, timeout=self.timeout, **route)
        except Exception as exc:
            raise transport_error(self.source, url, exc) from exc
        return httpcloak_response(self.source, request, response)

    def _robots_allow_sync(self, url: str) -> bool:
        origin = _origin(url)
        if origin not in self._robots:
            location = f"{origin}/robots.txt"
            found = CLOSED
            for _ in range(ROBOTS_REDIRECTS + 1):
                response = self._get_sync(location)
                if response.status_code in REDIRECTS and (target := _redirect(location, response.headers)):
                    location = target
                    continue
                found = _robots_rules(response.status_code, response.text)
                self._keep_delay(url, response.status_code, response.text)
                break
            self._robots[origin] = found
        return allowed(self._robots[origin], url)

    async def _robots_allow(self, fetch: Fetcher, url: str) -> bool:
        origin = _origin(url)
        if origin not in self._robots:
            routes = _Routes([_Route(fetch, self.pacer)])
            location = f"{origin}/robots.txt"
            found = CLOSED
            for _ in range(ROBOTS_REDIRECTS + 1):
                try:
                    response = await self._request(routes, location, REDIRECTS | frozenset(range(400, 500)))
                except RetryExhaustedError:
                    break
                if response.status_code in REDIRECTS and (target := _redirect(location, response.headers)):
                    location = target
                    continue
                found = _robots_rules(response.status_code, response.text)
                self._keep_delay(url, response.status_code, response.text, fetch)
                break
            self._robots[origin] = found
        return allowed(self._robots[origin], url)

    def _keep_delay(self, url: str, status: int, text: str, fetch: Fetcher | None = None) -> None:
        """Space the requests to ``url``'s host as its robots.txt, the last
        request sent there, asks."""
        seconds = crawl_delay(text, ROBOTS_TOKEN) if 200 <= status < 300 else None
        if seconds is None:
            return
        if self._delays is None:
            self._delays = HostPacer(DELAY_PACER_PER_SECOND)
        self._delays.space(url, seconds)
        self._delays.hold(url, seconds)
        if self.pacer is None and not self._spread and fetch is not None:
            # The fetcher's own tries wait for it too.
            fetch.pacer = self._delays

    async def _sitemap(self, fetch: Fetcher, url: str, root: str | None = None) -> tuple[str, str]:
        """The sitemap at ``url`` and its root (``sitemapindex`` or ``urlset``),
        which must be ``root`` when given; a sitemap that is cut or not one
        fails the read."""
        response = await self._send(_Routes([_Route(fetch, self.pacer)]), url, REDIRECTS)
        if response.status_code in REDIRECTS:
            raise CompanyNotFoundError(f"{self.source} site {self.company_slug}: {url} redirects elsewhere")
        text = response.text
        for found in (root,) if root else ("sitemapindex", "urlset"):
            if re.search(rf"<{_NS}{found}\b", text) and re.search(
                rf"</{_NS}{found}>{_AFTER_ROOT}$", text,
            ):
                opening, entry = _ENTRIES[found]
                # An entry left unread would report its postings closed.
                if len(opening.findall(text)) != len(entry.findall(text)):
                    raise ScraperError(f"{self.source} site {self.company_slug}: {url} has entries in a form not read")
                return found, text
        raise ScraperError(f"{self.source} site {self.company_slug}: {url} is not a complete sitemap")

    async def _posting(self, pages: _Routes, url: str, posting_id: str, changed: datetime | None) -> Job | None:
        """The posting as a job: the one in ``known`` when the sitemap says it
        has not changed since, else read from its page and stored there."""
        stored = self.known.get(url) if self.known is not None else None
        if (
            stored is not None
            and stored.source_updated_at == changed
            and str(stored.url) == url
            # A stored posting without its text is read again for it.
            and (stored.description or not self.include_descriptions or (stored.raw or {}).get("left_out"))
        ):
            job = stored.model_copy(deep=True)
            job.fetched_at = datetime.now(UTC)
        else:
            read = await self._read(pages, url, posting_id, changed)
            if read is None:
                return None
            if self.known is not None:
                self.known[url] = read
            job = read.model_copy(deep=True)
        if not self.include_descriptions:
            job.description = None
        return job

    async def _read(self, pages: _Routes, url: str, posting_id: str, changed: datetime | None) -> Job | None:
        """The posting read from its page; ``None`` when it is gone or moved.
        Raises :class:`UnreadableError` when its page carries no posting. A
        page that cannot be read fails the read: leaving it out would report
        an open posting closed."""
        response = await self._send(pages, url, REDIRECTS | {404, 410})
        if response.status_code in REDIRECTS or response.status_code in (404, 410):
            logger.info("%s posting %s answered %d", self.source, url, response.status_code)
            return None
        if response.status_code != 200:
            # A bot challenge stands in for the page (AWS WAF answers 202):
            # leaving the posting out would report it closed.
            raise ScraperError(
                f"{self.source} site {self.company_slug}: {url} answered {response.status_code}, not its page"
            )
        posting = job_posting(response.text)
        if not posting:
            logger.warning("%s posting %s has no posting data", self.source, url)
            raise UnreadableError(url)
        host = (urlsplit(url).hostname or "").lower()
        job = Job(
            url=HttpUrl(url),
            title=posting_id,
            company=self.company_name or host,
            ats_type=self.ats,
            ats_id=f"{host}:{posting_id}",
            source_updated_at=changed,
            fetched_at=datetime.now(UTC),
        )
        try:
            self._fill(job, posting, response.text, posting_id)
        except LeftOutError as exc:
            job.raw = {"left_out": str(exc) or True}
        except (AttributeError, TypeError, ValueError) as exc:  # ValidationError included
            logger.warning("%s posting %s cannot be read: %s", self.source, url, exc)
            raise UnreadableError(url) from exc
        return job

    async def _send(self, routes: _Routes, url: str, handled: frozenset[int]) -> FetchResponse:
        """``url`` read, once robots.txt allows it."""
        if not await self._robots_allow(routes.first, url):
            raise ScraperError(f"{self.source} site {self.company_slug}: robots.txt keeps {url} closed")
        return await self._request(routes, url, handled)

    async def _request(self, routes: _Routes, url: str, handled: frozenset[int]) -> FetchResponse:
        if self.pacer is None and not self._spread:
            return await routes.first.request("GET", url, handled=handled)
        attempts = PACED_ATTEMPTS + (routes.size if routes.size > 1 else 0)
        response: FetchResponse | None = None
        for attempt in range(1, attempts + 1):
            last = attempt == attempts
            async with routes.turn(url, self._delays) as route:
                used = route.fetch.route
                try:
                    response = await route.fetch.request("GET", url, handled=handled | _AGAIN)
                except RetryExhaustedError:
                    if last:
                        raise
                    routes.move_on(route, url, "got no answer", used)
                    continue
                if response.status_code not in _AGAIN:
                    return response
                if (not last or routes.size > 1) and routes.move_on(
                    route, url, f"returned {response.status_code}", response.route,
                ):
                    continue
            seconds = retry_after(response.headers)
            if response.status_code == 429 and route.pacer is not None:
                # Held on the last try too: the other requests behind this pacer wait.
                _refused(route.pacer, url, seconds, attempt)
            if seconds is not None and seconds > MAX_RETRY_AFTER:
                raise RetryExhaustedError(
                    f"{routes.first.label}: {url} returned {response.status_code} and asked "
                    f"to retry after {seconds:,.0f}s"
                )
            if not last and (response.status_code != 429 or route.pacer is None) and seconds is not None:
                await asyncio.sleep(seconds)
        status = response.status_code if response is not None else "no answer"
        raise RetryExhaustedError(f"{routes.first.label}: {url} returned {status} after {attempts} attempts")


def _refused(pacer: HostPacer, url: str, seconds: float | None, attempt: int) -> None:
    """A 429: the site's requests are spaced further apart for the rest of the
    run and held for the wait it asks, or ``REFUSED_SECONDS`` times the try,
    at most ``MAX_RETRY_AFTER``."""
    pacer.slow(url)
    pacer.hold(url, min(seconds if seconds is not None else REFUSED_SECONDS * attempt, MAX_RETRY_AFTER))


def sitemap_entries(text: str) -> list[tuple[str, datetime | None]]:
    """The addresses a ``urlset`` lists, each with its ``lastmod``."""
    entries = []
    for entry in _URL.findall(text):
        location = _LOC.search(entry)
        if location:
            changed = _LASTMOD.search(entry)
            entries.append((html.unescape(location.group(1)), _lastmod(changed.group(1)) if changed else None))
    return entries


def _lastmod(value: str) -> datetime | None:
    """A W3C datetime, a bare date included (midnight UTC)."""
    return source_timestamp(value) or moment(value)


def sitemap_children(text: str) -> list[str]:
    """The sitemaps a ``sitemapindex`` names."""
    return [html.unescape(m.group(1)) for entry in _SITEMAP.findall(text) if (m := _LOC.search(entry))]


def https_host(address: str, provider: str) -> str:
    """The host of an https address on a public host name and the default
    port; refuses anything else."""
    # Refuses credentials and hosts that name internal targets.
    require_http_url(address, provider=provider)
    parts = urlsplit(address)
    host = ascii_host(parts.hostname or "")
    try:
        port = parts.port
    except ValueError:
        port = -1
    if parts.scheme != "https" or port not in (None, 443) or _is_ip(host) or "." not in host:
        raise ScraperError(f"{provider} needs an https address on a host name, got {address!r}")
    return host


def ascii_host(host: str) -> str:
    """``host`` lower-cased, without a final dot, in the ASCII form ``HttpUrl``
    keeps (``bücher.example`` as ``xn--bcher-kva.example``)."""
    host = host.lower().rstrip(".")
    if host.isascii():
        return host
    try:
        return urlsplit(str(HttpUrl(f"https://{host}/"))).hostname or host
    except ValueError:  # ValidationError included
        return host


def retry_after(headers: Mapping[str, str]) -> float | None:
    """The seconds a ``Retry-After`` header asks to wait, when it gives a number."""
    wait = headers.get("Retry-After") or headers.get("retry-after")
    return float(wait) if isinstance(wait, str) and wait.isdigit() else None


def fill_posting(job: Job, posting: dict[str, Any], company: str | None) -> None:
    """Fill ``job`` from its schema.org JobPosting; the employer is ``company``
    when the caller names it, else the one the posting names, else the
    page's host. The page gives the whole posting: on a refresh, a field it
    no longer gives is cleared."""
    title = posting.get("title")
    if not isinstance(title, str) or not clean(title):
        raise ValueError("a posting without a title")
    job.title = clean(title)
    job.description = body_text(posting.get("description"))[:MAX_DESCRIPTION_LEN] or None
    job.posted_at = moment(posting.get("datePosted"))
    job.application_deadline = moment(posting.get("validThrough"))
    organization = posting.get("hiringOrganization")
    name = organization.get("name") if isinstance(organization, dict) else None
    host = urlsplit(str(job.url)).hostname
    job.company = company or (clean(name) if isinstance(name, str) else "") or host or job.company
    kind = posting.get("employmentType")
    kinds = [kind] if isinstance(kind, str) else [k for k in kind or [] if isinstance(k, str)]
    keys = (k.strip().upper().replace("-", "_").replace(" ", "_") for k in kinds)
    types = {_EMPLOYMENT[k] for k in keys if k in _EMPLOYMENT}
    job.employment_type = types.pop() if len(types) == 1 else None
    identifier = posting.get("identifier")
    value = identifier.get("value") if isinstance(identifier, dict) else None
    job.requisition_id = (clean(value) or None) if isinstance(value, str) else None
    job.is_remote = True if posting.get("jobLocationType") == "TELECOMMUTE" else None
    applicants = posting.get("applicantLocationRequirements") if job.is_remote else None
    _fill_places(job, posting.get("jobLocation"), applicants)
    _fill_salary(job, posting.get("baseSalary"))


def _fill_places(job: Job, found: object, applicants: object = None) -> None:
    """Places from ``jobLocation``; a remote posting without one is placed in
    the countries its ``applicantLocationRequirements`` name."""
    places = [p for p in (found if isinstance(found, list) else [found]) if isinstance(p, dict)]
    addresses = [p["address"] for p in places if isinstance(p.get("address"), dict)]
    located = distinct_places(_place(address) for address in addresses)
    if not located:
        areas = applicants if isinstance(applicants, list) else [applicants]
        countries = [a for a in areas if isinstance(a, dict) and a.get("@type") == "Country"]
        located = distinct_places(_place({"addressCountry": country}) for country in countries)
    job.locations = located or None
    job.country_iso = primary_country(located) if located else None
    job.location = "; ".join(place.label for place in located) if located else None


def _place(address: dict[str, Any]) -> JobLocation | None:
    city, region = _part(address.get("addressLocality")), _part(address.get("addressRegion"))
    country = _part(address.get("addressCountry"))
    if city and "," in city and not (region or country):
        # The whole place written as its locality ("Pullman Hamburg, Hamburg, Germany").
        last = city.rsplit(",", 1)[1].strip()
        return job_location(city, country_code=label_country(city) or _ENDONYMS.get(last.casefold()))
    if country and len(country) == 2:
        # "UK" is written like a code but is not one.
        return job_location(city=city, region=region, country_code=COUNTRY_ALIASES.get(country.casefold(), country))
    code = _ENDONYMS.get(country.casefold()) if country else None
    return job_location(city=city, region=region, country=country, country_code=code)


def _part(value: object) -> str | None:
    """One address field: a text, the first of a list, or a ``Country``'s name."""
    if isinstance(value, list):
        value = next((v for v in value if isinstance(v, (str, dict))), None)
    if isinstance(value, dict):
        value = value.get("name")
    return clean(value) or None if isinstance(value, str) else None


def _fill_salary(job: Job, salary: object) -> None:
    """Pay from ``baseSalary``: amounts on the salary itself or in its ``value``."""
    job.salary_min = job.salary_max = job.salary_currency = job.salary_period = None
    if not isinstance(salary, dict):
        return
    value = salary.get("value")
    holder = salary
    unit = salary.get("unitText")
    if isinstance(value, dict):
        # The nested value may give only the unit, with the range on the salary.
        unit = value.get("unitText") or unit
        if any(value.get(key) is not None for key in ("minValue", "maxValue", "value")):
            holder = value
    low = finite_number(holder.get("minValue"))
    high = finite_number(holder.get("maxValue"))
    if low is None and high is None:
        low = high = finite_number(holder.get("value"))
    currency = salary.get("currency")
    if (low is None and high is None) or not isinstance(currency, str) or len(currency.strip()) != 3:
        return
    if (low is not None and low <= 0) or (high is not None and high <= 0):
        return
    if low is not None and high is not None and low > high:
        return
    job.salary_min, job.salary_max = low, high
    job.salary_currency = currency.strip().upper()
    job.salary_period = normalize_compensation_period(unit)


def clean(text: str) -> str:
    """``text`` on one line, its character references decoded (some sites
    escape them twice)."""
    return " ".join(_INVISIBLE.sub("", html.unescape(text)).split())


def moment(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}".lower()


def _redirect(location: str, headers: Mapping[str, str]) -> str | None:
    """Where a robots.txt redirect leads, when it stays on the site: the same
    host, its ``www`` twin, or a parent or subdomain of it, over https on a
    public host name."""
    target = headers.get("Location") or headers.get("location")
    if not target:
        return None
    absolute = urljoin(location, target)
    try:
        there = https_host(absolute, "robots.txt")
    except ScraperError:
        return None
    here = ascii_host(urlsplit(location).hostname or "")
    return absolute if _same_site(here, there) else None


def _same_site(here: str, there: str) -> bool:
    here, there = here.removeprefix("www."), there.removeprefix("www.")
    return here == there or here.endswith(f".{there}") or there.endswith(f".{here}")


def _robots_rules(status: int, text: str) -> list[Rule]:
    """A robots.txt answer as rules: 4xx allows everything; a redirect left
    unfollowed, or any other answer that is not 2xx, closes the site."""
    if 200 <= status < 300:
        return rules(text, ROBOTS_TOKEN)
    if 400 <= status < 500:
        return []
    return CLOSED


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    return True
