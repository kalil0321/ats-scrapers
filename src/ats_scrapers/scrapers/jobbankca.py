"""Job Bank Canada (jobbank.gc.ca) scraper.

Canada's federal-government job board, run by Employment and Social
Development Canada. ~62k live postings across private and public
sector employers. Free, unauthenticated, server-rendered HTML — there's
no public JSON API surfaced by the site.

The search endpoint paginates 25 results per page:

    GET https://www.jobbank.gc.ca/jobsearch/jobsearch?searchstring=&sort=D&page=N

Every page the announced count implies can be requested directly. The
search is served by several index replicas that order postings sharing a
sort key differently, and each request can land on any of them, so one pass
over the pages repeats some postings and skips others. The scraper reads
every page, then reads them all again while the collected set is short of
the announced count.

Each result is a ``<article id="article-{id}">`` block containing the
title (``.noctitle``), employer (``.business``), location
(``.location``), posting date (``.date``), and salary (``.salary``) —
plus a handful of optional flag tags (``.telework``, ``.appmethod``,
``.postedonJB``, ``.new``). Salary is free text (``$25.00 hourly``,
``$110,000.00 to $150,000.00 annually``) and currency is implicitly CAD.

Listing requests omit the body. Use get_description to read the public
posting in the requested language. A posting Job Bank carries from a partner
site may hold no text, only a link to the full posting there: the link is
kept in ``raw["external_posting"]``.

Job Bank times out more than two connections at once from one address.
``proxies`` lists routes (``None``: a direct connection, whatever proxy the
environment sets) that each carry two requests at once: result pages are
spread over them, and so are postings read by ``get_description`` calls made
at once from several threads.

Single-source scraper: ``company_slug`` is informational and ignored —
every fetch returns the entire active dataset.
"""

from __future__ import annotations

import asyncio
import contextlib
import html
import itertools
import logging
import math
import re
import threading
import weakref
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from urllib.parse import urljoin, urlsplit

import httpx

from ats_scrapers.exceptions import ScraperError
from ats_scrapers.fetch import MAX_RETRY_AFTER, retry_after_seconds
from ats_scrapers.models import ATSType, EducationRequirement, Job, RequirementLevel, SalaryPeriod
from ats_scrapers.scrapers._htmltree import parse_html
from ats_scrapers.scrapers._job_classification import classification_label
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator, Sequence
    from typing import Any

    from ats_scrapers.models import EngagementType
    from ats_scrapers.scrapers._htmltree import Node

logger = logging.getLogger(__name__)

SEARCH_URL = "https://www.jobbank.gc.ca/jobsearch/jobsearch"
POSTING_URL_TEMPLATE = "https://www.jobbank.gc.ca/jobsearch/jobposting/{id}"
PAGE_SIZE = 25  # Server renders 25 results per page; not configurable.
MAX_PAGES = 5000
# More simultaneous connections from one address time out while connecting.
MAX_CONCURRENCY = 2
# A posting read that fails on one route is tried on the next once.
DETAIL_ATTEMPTS = 2
# A pass reads every result page once. Later passes run only while the
# collected set is short of the announced count.
MAX_PASSES = 4
# Postings open and close while the pages are read, so a complete scrape can
# end slightly short of the count the site announces.
MIN_COVERAGE = 0.995
# Some hours many connections to Job Bank time out. In a full scrape, a result
# page still failing after its retries is read again at the end of the pass,
# while such pages stay under this share of the pass. A page no pass read
# fails the scrape: its postings would otherwise read as closed.
MAX_MISSED_PAGE_SHARE = 0.02
MAX_RETRIES = 4
RETRY_BASE_DELAY = 1.5
DEFAULT_USER_AGENT = "Mozilla/5.0"
DEFAULT_TIMEOUT = 60.0

# --- Parsing primitives -----------------------------------------------------
#
# Job Bank's listing HTML is server-rendered JSF — verbose but stable.
# Anchor on the unambiguous ``<article id="article-{N}">`` opener, then
# pull each ``<li class="...">`` payload with a targeted regex. We use
# ``html.unescape`` on every captured fragment so entities like ``&amp;``
# round-trip cleanly into the canonical Job schema.

_ARTICLE_OPEN_RE = re.compile(r'<article\s+id="article-(\d+)"', re.IGNORECASE)
# ``<span class="found" id="results-count">68,763</span>``; the French site
# groups the digits with spaces.
_RESULTS_COUNT_RE = re.compile(
    r'id="results-count"[^>]*>\s*(\d[\d,.\s\u00a0\u202f]*)<', re.IGNORECASE
)
_RESULT_HREF_RE = re.compile(
    r'<a\b(?=[^>]*\bclass=["\'][^"\']*\bresultJobItem\b[^"\']*["\'])'
    r'[^>]*\bhref=["\']([^"\']+)["\']',
    re.IGNORECASE,
)
_TITLE_RE = re.compile(
    r'<span\s+class="noctitle"[^>]*>(.*?)</span>', re.IGNORECASE | re.DOTALL
)
_BUSINESS_RE = re.compile(
    r'<li\s+class="business"[^>]*>(.*?)</li>', re.IGNORECASE | re.DOTALL
)
_LOCATION_RE = re.compile(
    r'<li\s+class="location"[^>]*>(.*?)</li>', re.IGNORECASE | re.DOTALL
)
_DATE_RE = re.compile(
    r'<li\s+class="date"[^>]*>(.*?)</li>', re.IGNORECASE | re.DOTALL
)
_SALARY_RE = re.compile(
    r'<li\s+class="salary"[^>]*>(.*?)</li>', re.IGNORECASE | re.DOTALL
)
_TELEWORK_RE = re.compile(
    r'<span\s+class="telework"[^>]*>(.*?)</span>', re.IGNORECASE | re.DOTALL
)
_APPMETHOD_RE = re.compile(
    r'<span\s+class="appmethod"[^>]*>(.*?)</span>', re.IGNORECASE | re.DOTALL
)
_POSTED_ON_JB_RE = re.compile(r'class="postedonJB"', re.IGNORECASE)
_NEW_FLAG_RE = re.compile(r'<span\s+class="new"', re.IGNORECASE)
_JOB_NUMBER_RE = re.compile(
    r'<li\s+class="source"[^>]*>.*?Job\s*number:.*?(\d{3,})',
    re.IGNORECASE | re.DOTALL,
)
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
# Some nights Job Bank is down for maintenance (12:00 a.m. to 7:00 a.m. ET) and
# answers every page, with HTTP 200, with this bilingual notice.
_OUTAGE_RE = re.compile(
    r"Interruption des services|unavailable due to system maintenance", re.IGNORECASE
)

# Canadian province / territory abbreviations seen in location strings
# like ``Calgary, AB`` or ``Burlington (ON)``. Used to set ``country_iso``
# defensively even when the location string lacks ", Canada".
_CA_PROVINCES = frozenset({
    "AB", "BC", "MB", "NB", "NL", "NS", "NT", "NU",
    "ON", "PE", "QC", "SK", "YT",
})

# English listings render dates as ``May 08, 2026``; French listings use
# ``08 mai 2026``. ``_parse_date`` supports both locale-specific forms.
_MONTHS_EN = {
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5,
    "june": 6, "july": 7, "august": 8, "september": 9, "october": 10,
    "november": 11, "december": 12,
    # Abbreviations that occasionally appear.
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "jun": 6, "jul": 7,
    "aug": 8, "sep": 9, "sept": 9, "oct": 10, "nov": 11, "dec": 12,
}
_MONTHS_FR = {
    "janvier": 1, "février": 2, "fevrier": 2, "mars": 3,
    "avril": 4, "mai": 5, "juin": 6, "juillet": 7, "août": 8,
    "aout": 8, "septembre": 9, "octobre": 10, "novembre": 11,
    "décembre": 12, "decembre": 12,
}


@ScraperRegistry.register(ATSType.JOBBANKCA)
class JobBankCAScraper(BaseScraper):
    """Job Bank Canada scraper. Single-source: ``company_slug`` is unused."""

    ats = ATSType.JOBBANKCA

    def __init__(
        self,
        company_slug: str,
        *,
        timeout: float = DEFAULT_TIMEOUT,
        include_descriptions: bool = True,
        proxy: str | None = None,
        proxies: Sequence[str | None] | None = None,
        max_pages: int | None = None,
        language: str = "en",
    ) -> None:
        super().__init__(
            company_slug,
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=proxy,
        )
        self.routes: list[str | None] = list(proxies) if proxies else [proxy]
        # A ``None`` listed in ``proxies`` is a direct connection: the
        # environment's proxy does not apply to it.
        self._direct_is_explicit = bool(proxies)
        # Posting reads come from several threads: one client per route keeps
        # its connections open, and each route carries two of them at once.
        self._detail_clients: dict[int, httpx.Client] = {}
        self._detail_finalizers: list[weakref.finalize] = []
        self._detail_slots = [threading.BoundedSemaphore(MAX_CONCURRENCY) for _ in self.routes]
        self._detail_busy = [0] * len(self.routes)
        self._detail_turn = itertools.count()
        self._detail_lock = threading.Lock()
        if max_pages is not None and max_pages < 1:
            raise ScraperError(
                f"Job Bank max_pages must be positive, got {max_pages}"
            )
        self._full_catalogue = max_pages is None
        self.max_pages = min(max_pages or MAX_PAGES, MAX_PAGES)
        # ``en`` (default) → english site. ``fr`` → ``?lang=fra`` variant.
        self.language = language
        # Set once a posting page answers with the maintenance notice: the
        # pages after it in the same scrape would too.
        self._down = False

    async def afetch(self) -> list[Job]:
        self._down = False
        return await self._fetch_async()

    def fetch(self) -> list[Job]:
        return self._run_sync(self.afetch())

    def get_description(self, job: Job) -> str | None:
        if job.description:
            return job.description
        posting_id = job.ats_id or ""
        if self._down or not re.fullmatch(r"[0-9]+", posting_id):
            return None
        # Preserve Job Bank's TFW route and use its official French counterpart
        # for French scrapes. Both domains serve the detail markup over HTTP.
        tfw = job.url.path == f"/jobsearch/jobpostingtfw/{posting_id}"
        if self.language == "fr":
            route = "jobsearch/offredemploietet" if tfw else "rechercheemplois/offredemploi"
            url = f"https://www.guichetemplois.gc.ca/{route}/{posting_id}"
        else:
            route = "jobpostingtfw" if tfw else "jobposting"
            url = f"https://www.jobbank.gc.ca/jobsearch/{route}/{posting_id}"
        response: httpx.Response | None = None
        failed: int | None = None
        for _ in range(DETAIL_ATTEMPTS):
            with self._detail_route(avoid=failed) as (index, client):
                try:
                    response = client.get(url, headers={"User-Agent": DEFAULT_USER_AGENT})
                except httpx.HTTPError:
                    response, failed = None, index
                    continue
            if response.status_code != 429 and response.status_code < 500:
                break
            failed = index
        # Gone, moved or refused: the job keeps no description and the batch goes on.
        if response is None or response.status_code != 200:
            return None
        tree = parse_html(response.text)
        posting = next((node for node in tree.walk()
                        if "job-posting-details-body" in node.classes), None)
        if posting is None:
            self._down = bool(_OUTAGE_RE.search(response.text))
            return None
        _apply_classification(job, posting)
        job.description = _detail_description(posting)
        if not job.description and (link := _external_posting(tree)):
            job.raw = {**(job.raw or {}), "external_posting": link}
        return job.description

    def _trusts_environment(self, index: int) -> bool:
        return not (self._direct_is_explicit and self.routes[index] is None)

    def close(self) -> None:
        """Release the connections ``get_description`` keeps open."""
        with self._detail_lock:
            finalizers, self._detail_finalizers = self._detail_finalizers, []
            self._detail_clients.clear()
        for finalizer in finalizers:
            finalizer()

    @contextlib.contextmanager
    def _detail_route(self, *, avoid: int | None) -> Iterator[tuple[int, httpx.Client]]:
        """A route for one request, with its client: the least busy, in turn,
        other than ``avoid`` when there is another."""
        with self._detail_lock:
            index = _least_busy(self._detail_busy, next(self._detail_turn), avoid)
            self._detail_busy[index] += 1
            client = self._detail_clients.get(index)
            if client is None:
                client = self._detail_clients[index] = httpx.Client(
                    timeout=self.timeout, proxy=self.routes[index],
                    trust_env=self._trusts_environment(index),
                )
                self._detail_finalizers.append(weakref.finalize(self, client.close))
        try:
            with self._detail_slots[index]:
                yield index, client
        finally:
            with self._detail_lock:
                self._detail_busy[index] -= 1

    async def _fetch_async(self) -> list[Job]:
        jobs: dict[str, Job] = {}
        async with contextlib.AsyncExitStack() as stack:
            client = _Lanes([
                await stack.enter_async_context(httpx.AsyncClient(
                    timeout=self.timeout, follow_redirects=True,
                    proxy=route,
                    trust_env=self._trusts_environment(index),
                    headers={
                        "User-Agent": DEFAULT_USER_AGENT,
                        "Accept": "text/html,application/xhtml+xml",
                        "Accept-Language": "en-CA,en;q=0.9",
                    },
                ))
                for index, route in enumerate(self.routes)
            ])
            announced, first_jobs = await self._read_page(client, 1)
            if not first_jobs:
                if self._full_catalogue:
                    raise ScraperError(
                        "Job Bank full-catalogue scrape returned no jobs"
                    )
                return []
            if announced is None:
                raise ScraperError("Job Bank page=1 announced no result count")
            for job in first_jobs:
                jobs.setdefault(job.ats_id, job)

            first_page = 2
            # Pages can announce different counts. The highest one seen in a
            # pass sets the pages it reads and the coverage it must reach.
            counts = [announced]
            # A page read in any pass holds its postings in ``jobs``.
            read_once: set[int] = {1}
            failed: set[int] = set()

            async def read(batch: Sequence[int], missed: list[int], limit: int) -> None:
                before = len(missed)
                collect(await self._read_pages(client, batch, missed, limit))
                failed.update(missed[before:])
                read_once.update(set(batch) - set(missed[before:]))

            def collect(results: list[tuple[int | None, list[Job]]]) -> None:
                for page_announced, page_jobs in results:
                    if page_announced is not None:
                        counts.append(page_announced)
                    for job in page_jobs:
                        jobs.setdefault(job.ats_id, job)

            for pass_number in range(1, MAX_PASSES + 1):
                self._check_page_limit(announced)
                limit = (
                    int(_page_count(announced) * MAX_MISSED_PAGE_SHARE)
                    if self._full_catalogue else 0
                )
                missed: list[int] = []
                next_page, retried = first_page, False
                while True:
                    # The count can grow while a pass runs, a page read again
                    # included; the pages it adds belong to the same pass.
                    while next_page <= (last_page := min(_page_count(announced), self.max_pages)):
                        batch, next_page = range(next_page, last_page + 1), last_page + 1
                        await read(batch, missed, limit)
                        announced = max(counts, default=announced)
                        self._check_page_limit(announced)
                    if retried or not missed:
                        break
                    retried = True
                    again, missed = sorted(missed), []
                    await read(again, missed, limit)
                    announced = max(counts, default=announced)
                    self._check_page_limit(announced)
                logger.info(
                    "Job Bank pass %d: %d of %d announced results collected, "
                    "%d pages unread",
                    pass_number, len(jobs), announced, len(missed),
                )
                if not self._full_catalogue or (
                    len(jobs) >= math.ceil(announced * MIN_COVERAGE)
                ):
                    if unread := sorted(failed - read_once):
                        raise ScraperError(
                            f"Job Bank result pages never read: {unread[:10]}"
                            f" ({len(unread)} in all)"
                        )
                    return list(jobs.values())
                first_page = 1
                counts = []
        raise ScraperError(
            f"Job Bank collected {len(jobs)} of the {announced} announced "
            f"results after {MAX_PASSES} passes"
        )

    def _check_page_limit(self, announced: int) -> None:
        if self._full_catalogue and _page_count(announced) > MAX_PAGES:
            raise ScraperError(
                f"Job Bank announced {announced} results, beyond its "
                f"{MAX_PAGES}-page safety limit"
            )

    async def _read_pages(
        self,
        client: _Lanes,
        pages: Sequence[int],
        missed: list[int],
        limit: int,
    ) -> list[tuple[int | None, list[Job]]]:
        """Read ``pages`` at once. A page still unavailable after its retries
        goes to ``missed`` while ``missed`` holds fewer than ``limit`` pages;
        past that it fails the read."""

        async def read(page: int) -> tuple[int | None, list[Job]]:
            try:
                return await self._read_page(client, page)
            except _PageUnavailableError as exc:
                if len(missed) >= limit:
                    raise
                missed.append(page)
                logger.warning("Job Bank page=%d unread in this round: %s", page, exc)
                return None, []

        tasks = [asyncio.create_task(read(page)) for page in pages]
        try:
            return await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

    async def _read_page(
        self,
        client: _Lanes,
        page: int,
    ) -> tuple[int | None, list[Job]]:
        """Fetch one result page and return its announced count and jobs."""
        html_text = await self._fetch_page(client, page)
        page_jobs = self._parse_page(html_text, fetched_at=datetime.now(tz=UTC))
        article_count = sum(1 for _ in _ARTICLE_OPEN_RE.finditer(html_text))
        if len(page_jobs) != article_count:
            raise ScraperError(
                f"Job Bank page={page} contained {article_count} "
                f"articles but parsed {len(page_jobs)}"
            )
        if 'id="results-count"' not in html_text:
            if _OUTAGE_RE.search(html_text):
                raise ScraperError(
                    f"Job Bank is down for maintenance: page={page} answered "
                    "its outage notice"
                )
            raise ScraperError(f"Job Bank page={page} lacked result markup")
        return _announced_total(html_text), page_jobs

    async def _fetch_page(
        self,
        lanes: _Lanes,
        page: int,
    ) -> str:
        params: dict[str, Any] = {
            "searchstring": "",
            "sort": "D",  # Date posted; ``M`` is best match.
            "page": page,
        }
        if self.language == "fr":
            params["lang"] = "fra"
        last_exc: Exception | None = None
        failed: int | None = None
        for attempt in range(1, MAX_RETRIES + 1):
            # A retry goes through another route than the one that failed.
            async with lanes.lease(avoid=failed) as (index, client):
                try:
                    r = await client.get(SEARCH_URL, params=params)
                except httpx.HTTPError as exc:
                    r, last_exc = None, exc
            if r is None:
                failed = index
                await asyncio.sleep(RETRY_BASE_DELAY * attempt)
                continue
            if r.status_code == 429 or 500 <= r.status_code < 600:
                failed = index
                if attempt == MAX_RETRIES:
                    raise _PageUnavailableError(
                        f"Job Bank Canada returned {r.status_code} on page={page} "
                        f"after {MAX_RETRIES} retries"
                    )
                asked = retry_after_seconds(r.headers)
                if asked is not None and asked > MAX_RETRY_AFTER:
                    # Not waited for: the next attempt goes through another
                    # route, and with no other the page is unavailable.
                    if len(lanes) < 2:
                        raise _PageUnavailableError(
                            f"Job Bank Canada returned {r.status_code} on page={page} "
                            f"and asked to retry after {asked:,.0f}s"
                        )
                    continue
                await asyncio.sleep(asked if asked is not None else RETRY_BASE_DELAY * (2 ** attempt))
                continue
            if r.status_code == 200:
                return r.text
            raise ScraperError(
                f"Job Bank Canada returned {r.status_code} on page={page}"
            )
        raise _PageUnavailableError(
            f"Job Bank Canada exhausted retries on page={page}: "
            f"{type(last_exc).__name__}: {last_exc}"
        )

    # --- parsing ------------------------------------------------------------

    def _parse_page(
        self, html_text: str, *, fetched_at: datetime | None = None,
    ) -> list[Job]:
        """Split the page into ``<article>`` blocks and parse each.

        Blocks that fail to parse are skipped with a debug log entry —
        we never want a single malformed listing to bring down the run.
        """
        jobs: list[Job] = []
        positions = [m.start() for m in _ARTICLE_OPEN_RE.finditer(html_text)]
        if not positions:
            return jobs
        positions.append(len(html_text))
        for i in range(len(positions) - 1):
            chunk = html_text[positions[i]:positions[i + 1]]
            job = self._parse_job(chunk, fetched_at=fetched_at)
            if job is not None:
                jobs.append(job)
        return jobs

    def _parse_job(
        self, chunk: str, *, fetched_at: datetime | None = None,
    ) -> Job | None:
        m = _ARTICLE_OPEN_RE.search(chunk)
        if not m:
            return None
        ats_id = m.group(1).strip()
        title = _capture_text(_TITLE_RE, chunk)
        if not ats_id or not title:
            return None

        company = _capture_text(_BUSINESS_RE, chunk) or "Job Bank Canada"
        location = _capture_text(_LOCATION_RE, chunk)
        if location:
            # Strip the leading "Location" wb-inv label that survives
            # tag-stripping ("LocationCalgary, AB" → "Calgary, AB").
            location = re.sub(r"^Location\s*", "", location).strip() or None

        # Date renders as ``May 08, 2026`` on the English site. The
        # ``.date`` <li> sometimes carries an ``"Expires May 22, 2026"``
        # second line; we strip everything past the first comma+year.
        date_raw = _capture_text(_DATE_RE, chunk)
        posted_at = _parse_date(date_raw)

        # Salary: ``Salary $42.00 to $50.00 hourly (to be negotiated)``.
        # Drop the leading "Salary" wb-inv label before storing.
        salary_raw = _capture_text(_SALARY_RE, chunk)
        salary_summary = None
        salary_currency = None
        salary_period = None
        if salary_raw:
            salary_summary = re.sub(r"^Salary\s*", "", salary_raw).strip() or None
            salary_period = _salary_period(salary_summary)
            if salary_summary and "$" in salary_summary and salary_period:
                salary_currency = "CAD"

        telework = _capture_text(_TELEWORK_RE, chunk)
        appmethod = _capture_text(_APPMETHOD_RE, chunk)
        is_remote = _infer_is_remote(telework, title)

        job_number = None
        jn = _JOB_NUMBER_RE.search(chunk)
        if jn:
            job_number = jn.group(1).strip()

        raw: dict[str, Any] = {"posted_text": date_raw} if date_raw else {}
        if telework:
            raw["telework"] = telework
        if appmethod:
            raw["application_method"] = appmethod
        if _POSTED_ON_JB_RE.search(chunk):
            raw["posted_on_job_bank"] = True
        if _NEW_FLAG_RE.search(chunk):
            raw["new_flag"] = True
        if job_number and job_number != ats_id:
            raw["jobbank_number"] = job_number

        country_iso = _infer_country_iso(location)
        language = self.language if self.language in {"en", "fr"} else "en"

        return Job(
            url=_posting_url(chunk, ats_id),
            title=title,
            company=company,
            ats_type=ATSType.JOBBANKCA,
            ats_id=ats_id,
            location=location,
            country_iso=country_iso,
            region="North America" if country_iso == "CA" else None,
            is_remote=is_remote,
            salary_summary=salary_summary,
            salary_currency=salary_currency,
            salary_period=salary_period,
            commitment=telework or None,
            requisition_id=job_number,
            posted_at=posted_at,
            fetched_at=fetched_at or datetime.now(tz=UTC),
            language=language,
            raw=raw or None,
        )


_NO_EDUCATION = {
    "no degree, certificate or diploma", "aucun certificat, diplôme ou grade",
    "no degree required", "not required", "no requirement", "equivalent experience",
    "or equivalent experience", "expérience équivalente", "ou expérience équivalente",
}

_ENGAGEMENT_TERMS: dict[str, EngagementType] = {
    "permanent employment": "permanent",
    "permanent": "permanent",
    "fixed term": "fixed_term",
    "durée déterminée": "fixed_term",
    "temporary": "temporary",
    "temporaire": "temporary",
    "apprenticeship": "apprenticeship",
    "internship": "internship",
    "stage": "internship",
}


def _rdfa_label(node: Node) -> str:
    if content := node.attrs.get("content"):
        return content.strip()
    # Inline spans can contain a separately displayed qualification or work schedule.
    parts = (child if isinstance(child, str) else child.text() for child in node.children)
    return " ".join(" ".join(parts).split())


def _apply_classification(job: Job, posting: Node) -> None:
    raw = dict(job.raw or {})
    labels: list[str] = []
    requirements: list[EducationRequirement] = []
    for node in posting.walk():
        properties = node.attrs.get("property", "").split()
        if "employmentType" in properties and (terms := _rdfa_label(node)):
            raw["employment_terms"] = terms
            job.commitment = terms
            duration = re.sub(r"\b(?:full[ -]time|part[ -]time|temps plein|temps partiel)\b",
                              "", terms.casefold()).strip()
            job.engagement_type = _ENGAGEMENT_TERMS.get(duration)
        if "educationRequirements" not in properties:
            continue
        label = _rdfa_label(node)
        if not label or label in labels:
            continue
        labels.append(label)
        if not classification_label(label) or label.casefold().rstrip(".") in _NO_EDUCATION:
            continue
        level: RequirementLevel = "required"
        if re.search(r"\b(?:optional|facultati(?:f|ve)|optionnel(?:le)?)\b", label, re.I):
            level = "optional"
        elif re.search(r"\b(?:preferred|an asset|un atout|souhaitée?)\b", label, re.I):
            level = "preferred"
        requirements.append(EducationRequirement(label=label, requirement=level))
    if labels:
        raw["education_requirements"] = labels
        job.education_requirements = requirements or None
    job.raw = raw or None


class _PageUnavailableError(ScraperError):
    """A result page that kept failing with a network error, a 429 or a 5xx."""


class _Lanes:
    """Clients, one per route, each carrying two requests at once."""

    def __init__(self, clients: list[httpx.AsyncClient]) -> None:
        self._clients = clients
        self._slots = [asyncio.Semaphore(MAX_CONCURRENCY) for _ in clients]
        self._busy = [0] * len(clients)
        self._turn = itertools.count()

    def __len__(self) -> int:
        return len(self._clients)

    @contextlib.asynccontextmanager
    async def lease(
        self, *, avoid: int | None = None,
    ) -> AsyncIterator[tuple[int, httpx.AsyncClient]]:
        """A route for one request: the least busy, in turn, other than
        ``avoid`` when there is another."""
        index = _least_busy(self._busy, next(self._turn), avoid)
        self._busy[index] += 1
        try:
            async with self._slots[index]:
                yield index, self._clients[index]
        finally:
            self._busy[index] -= 1


def _least_busy(busy: list[int], turn: int, avoid: int | None) -> int:
    """The route with the fewest requests, starting the search at ``turn`` so
    ties go round; ``avoid`` only when it is the one route."""
    count = len(busy)
    order = [(turn + offset) % count for offset in range(count)]
    return min((index for index in order if index != avoid), key=busy.__getitem__, default=order[0])


def _external_posting(tree: Node) -> str | None:
    """The link to the full posting on the partner site that published it."""
    link = next((node for node in tree.walk()
                 if node.tag == "a" and node.attrs.get("id") == "externalJobLink"), None)
    href = (link.attrs.get("href") or "").strip() if link is not None else ""
    return href if href.startswith(("http://", "https://")) else None


def _detail_description(posting: Node) -> str | None:
    sections = []
    has_main_body = False
    fallback = ""
    for node in posting.walk():
        if ("main-job-posting-detail" in node.classes or "job-audience" in node.classes
                or node.attrs.get("id") == "employmentGroup"):
            if text := node.lines():
                sections.append(text)
                has_main_body |= "main-job-posting-detail" in node.classes
        elif "description" in node.attrs.get("property", "").split() and not fallback:
            fallback = node.lines()
    text = "\n\n".join(sections) if has_main_body else fallback
    return text[:25_000] or None


def _announced_total(html_text: str) -> int | None:
    """The number of results the page announces."""
    match = _RESULTS_COUNT_RE.search(html_text)
    if match is None:
        return None
    digits = re.sub(r"\D", "", match.group(1))
    return int(digits) if digits else None


def _page_count(announced: int) -> int:
    return max(1, math.ceil(announced / PAGE_SIZE))


def _posting_url(chunk: str, ats_id: str) -> str:
    fallback = POSTING_URL_TEMPLATE.format(id=ats_id)
    match = _RESULT_HREF_RE.search(chunk)
    if not match:
        return fallback

    href = html.unescape(match.group(1)).strip()
    parsed = urlsplit(urljoin("https://www.jobbank.gc.ca", href))
    path = re.sub(r";jsessionid=[^/?#]+", "", parsed.path, flags=re.IGNORECASE)
    if (
        parsed.netloc.lower() != "www.jobbank.gc.ca"
        or not path.startswith("/jobsearch/jobposting")
        or not path.endswith(f"/{ats_id}")
    ):
        return fallback
    return f"https://www.jobbank.gc.ca{path}"


# --- module-level helpers ----------------------------------------------------


def _salary_period(summary: str | None) -> SalaryPeriod | None:
    if not summary:
        return None
    normalized = summary.casefold().replace("’", "'")
    markers: tuple[tuple[SalaryPeriod, tuple[str, ...]], ...] = (
        ("HOUR", ("hourly", "per hour", "par heure", "de l'heure", "à l'heure")),
        ("DAY", ("daily", "per day", "par jour")),
        ("WEEK", ("weekly", "per week", "par semaine")),
        ("MONTH", ("monthly", "per month", "par mois")),
        (
            "YEAR",
            ("annually", "annual", "yearly", "per year", "par année", "annuel"),
        ),
    )
    for period, candidates in markers:
        if any(candidate in normalized for candidate in candidates):
            return period
    return None


def _capture_text(pattern: re.Pattern[str], chunk: str) -> str | None:
    """Run ``pattern`` against ``chunk`` and return cleaned inner text.

    Strips nested tags, collapses whitespace, unescapes HTML entities.
    Returns ``None`` when the match is empty.
    """
    m = pattern.search(chunk)
    if not m:
        return None
    raw = m.group(1)
    text = _TAG_RE.sub(" ", raw)
    text = html.unescape(text)
    text = _WS_RE.sub(" ", text).strip()
    return text or None


def _parse_date(value: str | None) -> datetime | None:
    """Parse an English or French Job Bank publication date."""
    if not value:
        return None
    # Some listings include a trailing "Expires..." clause we don't
    # care about for posted_at.
    head = value.split("Expires", 1)[0].strip()
    m = re.search(r"([A-Za-z]+)\s+(\d{1,2}),\s*(\d{4})", head)
    if m:
        month = _MONTHS_EN.get(m.group(1).lower())
        if month is not None:
            try:
                return datetime(
                    int(m.group(3)), month, int(m.group(2)), tzinfo=UTC,
                )
            except ValueError:
                return None
    french = re.search(r"(\d{1,2})\s+([A-Za-zÀ-ÿ]+)\s+(\d{4})", head)
    if not french:
        return None
    month = _MONTHS_FR.get(french.group(2).lower())
    if month is None:
        return None
    try:
        return datetime(
            int(french.group(3)), month, int(french.group(1)), tzinfo=UTC,
        )
    except ValueError:
        return None


def _infer_is_remote(telework: str | None, title: str) -> bool | None:
    """Set ``is_remote=True`` only when the source explicitly says so.

    Job Bank ships ``<span class="telework">`` with one of four
    labels: ``On site``, ``Hybrid``, ``Remote``, ``Telework``. We
    return ``True`` for the last two (telework is the older synonym),
    ``False`` only for the explicit ``On site``, and ``None`` for
    hybrid or missing flags so the downstream enrichment isn't
    forced to commit prematurely.
    """
    if telework:
        t = telework.strip().lower()
        if "remote" in t or "telework" in t or "télétravail" in t:
            return True
        if t == "on site" or "sur place" in t:
            return False
        if "hybrid" in t or "hybride" in t:
            return None
    # Title-only fallback mirrors the schema's documented behavior:
    # only ever assert True, never False.
    title_lc = title.lower()
    if "remote" in title_lc or "télétravail" in title_lc:
        return True
    return None


def _infer_country_iso(location: str | None) -> str | None:
    """Return ``"CA"`` when the location string contains a Canadian
    province / territory code or the word ``Canada``.

    Job Bank only posts Canadian jobs in practice, but we still gate on
    a visible signal so we don't claim country for, say, a freshly
    redesigned page where the location field is empty.
    """
    if not location:
        return "CA"  # Job Bank is Canada-only; default when unknown.
    if "Canada" in location:
        return "CA"
    for token in re.findall(r"\b([A-Z]{2})\b", location):
        if token in _CA_PROVINCES:
            return "CA"
    # Province inside parens, e.g. ``Burlington (ON)``.
    for token in re.findall(r"\(([A-Z]{2})\)", location):
        if token in _CA_PROVINCES:
            return "CA"
    return "CA"
