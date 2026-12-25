"""EURES (European Employment Services) scraper.

EURES aggregates job vacancies across the 31 EU/EEA countries. The
public portal at ``europa.eu/eures`` exposes an unauthenticated JSON
API the frontend consumes:

    POST https://europa.eu/eures/api/jv-searchengine/public/jv-search/search

The API caps every query at 10,000 results (50 ``resultsPerPage`` x
200 ``page``). A query above the cap is split into narrower queries,
recursively, until every slice fits:

- Each response carries a ``facets`` block with per-value counts for
  location, contract type, experience, education, EURES flag, sector,
  schedule, required languages and benefits. Facets ignore their own
  filter and apply all the others, so the counts describe the children
  of the current slice. Every facet lists an ``NS`` (not specified)
  value, which the filters accept, so no vacancy falls outside a facet
  (languages need one more child, see ``_ISO_639_1``).
- ``_plan_split`` picks the facet that leaves the fewest vacancies above
  the cap and repeats the fewest (a vacancy can carry several regions,
  sectors or schedules). Location is a tree: countries, then the NUTS
  regions the portal indexes for that country (deeper NUTS codes match
  nothing).
- When no facet can split a slice further, the ISCO occupation tree
  (``occupationUris``) takes over. It has no facet, so its child counts
  come from the child queries themselves, and vacancies without an
  occupation fall outside it.

Values of one filter are ORed, so one extra query with every child value
counts the union of the children, which must reach the parent total. It
also catches facet values the filter does not accept. A shortfall, or a
slice that cannot be split below the cap, is logged as a warning with the
number of vacancies left out.

Sorting does not help past the cap: ``BEST_MATCH`` and ``MOST_RECENT``
return the same order when no keyword is set, the most recently modified
vacancy first (``lastModificationDate``). That order lets ``changed_since``
read only the vacancies modified since a given time (``_read_changed``):
2,000 to 3,000 an hour across the portal (December 2026).

Single-source scraper: ``company_slug`` is informational and ignored.
The output rows carry the publishing employer's name as ``company`` so
the publisher's cross-ATS dedup still works.
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, ClassVar
from urllib.parse import quote, unquote, urlsplit

from ats_scrapers import fetch as fetch_mod
from ats_scrapers.exceptions import DetailFetchError, PostingClosedError, ScraperError
from ats_scrapers.models import ATSType, Job, JobLocation
from ats_scrapers.scrapers._details import json_text, response_error, transport_error
from ats_scrapers.scrapers._engagement import engagement_from_label
from ats_scrapers.scrapers._job_places import distinct_places, job_location
from ats_scrapers.scrapers._posting_detail import decode_encoded_tags, decode_references
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable
    from typing import Any

    from ats_scrapers.fetch import Fetcher

log = logging.getLogger(__name__)

API_URL = (
    "https://europa.eu/eures/api/jv-searchengine/public/jv-search/search"
)
DETAIL_URL_FMT = (
    "https://europa.eu/eures/portal/jv-se/jv-details/{jv_id}?lang=en"
)
DETAIL_API_URL_FMT = (
    "https://europa.eu/eures/api/jv-searchengine/public/jv/id/{jv_id}?requestLang=en&preferredLang=en"
)
# Detail answers returned as they are, for their status and body: all of them
# for ``get_details``; ``get_description`` leaves 408, 429 and 5xx to the
# fetcher's retries.
_DETAIL_ANSWERS = frozenset(range(300, 600))
_DETAIL_FINAL_ANSWERS = _DETAIL_ANSWERS - {408, 429} - frozenset(range(500, 600))
# The search keeps listing a vacancy past its last application date: once that
# day is over everywhere, the detail answer counts as closed.
APPLICATION_GRACE = timedelta(days=1)
PAGE_SIZE = 50  # API caps `resultsPerPage` at 50 (>50 returns 400).
# ``page`` x ``resultsPerPage`` above 10,000 returns 400, whatever the size.
PAGE_LIMIT = 200
PAGINATION_CAP = PAGE_SIZE * PAGE_LIMIT  # 10,000 jobs per query.
# A page takes about a second whatever its size, and the portal answers
# more at once: 6 at once read 2.9 pages a second, 18 at once 6.7 (1 Dec
# 2026). At 24 at once, a third of the pages came back 400 in one test.
MAX_CONCURRENCY = 18
# Slices reading their pages at once. Each keeps the ids and timestamps of
# its pages (up to 10,000 rows) until its rereads are done, and rereads
# queue behind the pages of the other active slices; enough slices to keep
# every request busy, few enough to bound that memory.
MAX_ACTIVE_SLICES = 2 * MAX_CONCURRENCY
_REREAD_ROUNDS = 4  # See ``_rereads``.
# A slice reads its changes page after page, newest first (``_read_changed``):
# a vacancy modified meanwhile moves to page 1 and pushes the others onto the
# pages not read yet, so none is missed. A slice whose page this deep still
# holds only changes is split, and its parts read at once.
_CHANGED_PAGES_IN_A_ROW = 20
# Slices that lost a read are read again when the crawl is done.
_LOST_ROUNDS = 2
# A crawl that read fewer of the vacancies the API announces fails, so a
# partial file never replaces a whole one. Whole crawls read about all.
MIN_READ_SHARE = 0.95


class _RejectedError(ScraperError):
    """The API refused a page past the cap (400); asking again changes nothing."""


@dataclass(frozen=True)
class _Lost:
    """A slice to read again: all of it, or with ``capped`` only the
    first ``PAGINATION_CAP`` vacancies of a slice read past its cap."""

    base: dict[str, Any]
    capped: bool = False


@dataclass(frozen=True)
class _Dimension:
    name: str
    facet: str | None
    field: str


_LOCATION = _Dimension("location", "POSITION_LOCATION", "locationCodes")
_EDUCATION = _Dimension(
    "education",
    "EDUCATION_AND_QUALIFICATION_LEVEL",
    "educationAndQualificationLevelCodes",
)
_LANGUAGE = _Dimension("language", "LANGUAGE_SKILLS", "requiredLanguages")
_OCCUPATION = _Dimension("occupation", None, "occupationUris")
_FACET_DIMENSIONS = (
    _Dimension("contract", "POSITION_OFFERING", "positionOfferingCodes"),
    _Dimension("experience", "REQUIRED_EXPERIENCE", "requiredExperienceCodes"),
    _EDUCATION,
    _Dimension("flag", "EURES_FLAG", "euresFlagCodes"),
    _Dimension("sector", "NACE_CODE", "sectorCodes"),
    _Dimension("schedule", "POSITION_SCHEDULE", "positionScheduleCodes"),
    _LANGUAGE,
    _Dimension("benefit", "EXTRA_BENEFIT", "otherBenefitsCodes"),
)

# The language filter takes {isoCode, level} and matches vacancies that
# require the language at or below that CEFR level, so C2 matches them all.
# Any other level string fails with a server error.
_LANGUAGE_ANY_LEVEL = "C2"

# The language facet lists only the EU/EEA languages, but the filter takes
# any ISO 639-1 code, and some vacancies require only others (Russian,
# Luxembourgish, Ukrainian, ...). One extra child ORs every code the facet
# does not list.
_ISO_639_1 = (
    "aa", "ab", "ae", "af", "ak", "am", "an", "ar", "as", "av", "ay", "az", "ba",
    "be", "bg", "bh", "bi", "bm", "bn", "bo", "br", "bs", "ca", "ce", "ch", "co",
    "cr", "cs", "cu", "cv", "cy", "da", "de", "dv", "dz", "ee", "el", "en", "eo",
    "es", "et", "eu", "fa", "ff", "fi", "fj", "fo", "fr", "fy", "ga", "gd", "gl",
    "gn", "gu", "gv", "ha", "he", "hi", "ho", "hr", "ht", "hu", "hy", "hz", "ia",
    "id", "ie", "ig", "ii", "ik", "io", "is", "it", "iu", "ja", "jv", "ka", "kg",
    "ki", "kj", "kk", "kl", "km", "kn", "ko", "kr", "ks", "ku", "kv", "kw", "ky",
    "la", "lb", "lg", "li", "ln", "lo", "lt", "lu", "lv", "mg", "mh", "mi", "mk",
    "ml", "mn", "mr", "ms", "mt", "my", "na", "nb", "nd", "ne", "ng", "nl", "nn",
    "no", "nr", "nv", "ny", "oc", "oj", "om", "or", "os", "pa", "pi", "pl", "ps",
    "pt", "qu", "rm", "rn", "ro", "ru", "rw", "sa", "sc", "sd", "se", "sg", "si",
    "sk", "sl", "sm", "sn", "so", "sq", "sr", "ss", "st", "su", "sv", "sw", "ta",
    "te", "tg", "th", "ti", "tk", "tl", "tn", "to", "tr", "ts", "tt", "tw", "ty",
    "ug", "uk", "ur", "uz", "ve", "vi", "vo", "wa", "wo", "xh", "yi", "yo", "za",
    "zh", "zu",
)

# The education facet reports groups, but the filter takes the ISCED and
# EQF levels behind each group (mapping from the portal's frontend). A
# group name sent as a filter value matches nothing.
_EDUCATION_FILTER_CODES = {
    "basic": ("isced_0", "isced_1", "isced_2", "eqf_1", "eqf_2", "eqf_3"),
    "medium": ("isced_3", "isced_4", "eqf_4"),
    "tertiary": ("isced_5", "eqf_5"),
    "bachelor": ("isced_6", "eqf_6"),
    "master": ("isced_7", "eqf_7"),
    "doctoral": ("isced_8", "eqf_8"),
    "not_classified": ("isced_9",),
}

# ISCO-08 groups as ESCO concept URIs. The filter matches a group and
# everything below it (C2 > C25 > C251 > C2512), and a vacancy may carry
# several occupations.
_ISCO_URI_PREFIX = "http://data.europa.eu/esco/isco/C"
_ISCO_UNIT_DIGITS = 4


@dataclass(frozen=True)
class _Child:
    values: tuple[Any, ...]
    # Count announced by the parent's facet; None for occupations.
    count: int | None


@dataclass(frozen=True)
class _Split:
    dimension: _Dimension
    children: tuple[_Child, ...]

    def union_values(self) -> list[Any]:
        return [value for child in self.children for value in child.values]

# Many EURES rows ship with a placeholder employer — confirmed
# 86% of FR rows ("non renseigné") and 60% of ES rows ("") in a
# May 2026 dump. These are real jobs (titles, descriptions and
# locations are all meaningful) but the employer is hidden by the
# source NES (France Travail, SEPE, …) for privacy reasons and is
# only revealed once a candidate applies via the official portal.
#
# Earlier versions dropped these rows entirely — costing the 1.7 M
# FR+ES catalog the user asked us to keep. We now pass the source
# value through verbatim (including the localized placeholder
# string or empty value): the locale of the placeholder is itself
# useful signal about the source NES, and downstream consumers
# can decide how to render it without us hard-coding a canonical
# English marker on their behalf.


def _empty_search_body(rpp: int = PAGE_SIZE, page: int = 1) -> dict[str, Any]:
    """Skeleton search body. Extra keys override the empty defaults."""
    return {
        "resultsPerPage": rpp,
        "page": page,
        "sortSearch": "MOST_RECENT",
        "keywords": [],
        "publicationPeriod": None,
        "occupationUris": [],
        "skillUris": [],
        "requiredExperienceCodes": [],
        "positionScheduleCodes": [],
        "sectorCodes": [],
        "educationAndQualificationLevelCodes": [],
        "positionOfferingCodes": [],
        "locationCodes": [],
        "euresFlagCodes": [],
        "otherBenefitsCodes": [],
        "requiredLanguages": [],
        "minNumberPost": None,
        "sessionId": "ats-scrapers",
        "requestLanguage": "en",
    }


# The ``keywords`` body field expects a list of objects, not plain strings
# (a list of strings is rejected with 400 "invalid-json" — measured live):
#     "keywords": [{"keyword": "Praktikum", "specificSearchCode": "..."}]
# ``specificSearchCode`` values observed in the official frontend bundle:
# EVERYWHERE (title+description+employer), TITLE, DESCRIPTION, EMPLOYER.
# Measured in DE for "Praktikum": EVERYWHERE 35,486 · TITLE 299 ·
# DESCRIPTION 3,706 · EMPLOYER 1. Multiple entries are ANDed by the API
# (Praktikum+internship+trainee together → 79 rows), so pass a single
# keyword per query unless an intersection is intended.
KEYWORD_SEARCH_CODE = "EVERYWHERE"


def _keyword_entries(keywords: list[str]) -> list[dict[str, Any]]:
    return [
        {"keyword": keyword, "specificSearchCode": KEYWORD_SEARCH_CODE}
        for keyword in keywords
    ]


@ScraperRegistry.register(ATSType.EURES)
class EuresScraper(BaseScraper):
    """EURES (EU public employment services) jobs API. Single-source —
    ``company_slug`` is ignored."""

    ats = ATSType.EURES

    default_headers: ClassVar[dict[str, str] | None] = {
        "Accept": "application/json",
        "User-Agent": "Mozilla/5.0",
    }

    def __init__(
        self,
        company_slug: str,
        *,
        timeout: float = 30.0,
        include_descriptions: bool = True,
        proxy: str | None = None,
        keywords: list[str] | None = None,
        changed_since: datetime | None = None,
    ) -> None:
        super().__init__(
            company_slug,
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=proxy,
        )
        # Optional keyword filter, opt-in. ``None`` (default) sends an empty
        # ``keywords`` list — full catalogue, zero behaviour change. When
        # set, each keyword becomes a ``{"keyword": ..., "specificSearchCode":
        # "EVERYWHERE"}`` entry (see ``_keyword_entries`` for the measured
        # shape and the AND semantics of multiple entries).
        self.keywords = list(keywords) if keywords else None
        # Only the vacancies modified at or after this time (see
        # ``_read_changed``); the others are not listed. With ``keywords``,
        # the changed vacancies that match them. ``changes_complete`` tells
        # whether the last such read reached every change.
        if changed_since is not None and changed_since.utcoffset() is None:
            raise ValueError("changed_since needs a time zone")
        self.changed_since = changed_since
        self.changes_complete = True

    def get_description(self, job: Job) -> str | None:
        if job.description:
            cleaned = _clean_description_text(job.description)
            if cleaned:
                return cleaned
        if not job.ats_id:
            return None
        try:
            payload = self._run_sync(self._adetail_payload(job.ats_id, retry=True))
        except (DetailFetchError, PostingClosedError):
            return None
        return _extract_detail_description(payload)

    def get_details(self, job: Job) -> Job:
        """Read the vacancy from the detail API and return a copy of ``job``
        with the listing fields and the description; never mutates ``job``.

        Works from ``job.ats_id`` or the portal URL. One request, no retry.
        Raises :class:`DetailFetchError` on any failure: a vacancy taken
        down answers 404 with error code ``se.jv.error.notAvailable``.
        Raises :class:`PostingClosedError` for a vacancy whose last
        application date is more than ``APPLICATION_GRACE`` past.
        """
        jv_id = _vacancy_id(job)
        if not jv_id:
            raise DetailFetchError(
                "EURES job has no vacancy id", status_code=None, url=str(job.url)
            )
        payload = self._run_sync(self._adetail_payload(jv_id, vacancy=True))
        deadline = _last_application(payload)
        if deadline is not None and deadline + APPLICATION_GRACE < datetime.now(UTC):
            raise PostingClosedError(
                f"EURES vacancy {jv_id} took applications until {deadline:%Y-%m-%d}"
            )
        try:
            read = self._parse(_listing_row(payload, jv_id, job))
            if read is None:
                raise ValueError("no title")
            fields = {
                name: value
                for name, value in read
                if value is not None and name not in ("global_id", "raw", "url")
            }
            if read.raw or job.raw:
                fields["raw"] = {**(job.raw or {}), **(read.raw or {})}
            if description := _extract_detail_description(payload):
                fields["description"] = description
            if deadline is not None:
                fields["application_deadline"] = deadline
            return Job.model_validate({**job.model_dump(exclude={"global_id"}), **fields})
        # ValidationError is a ValueError; a timestamp out of range raises the other two.
        except (AttributeError, TypeError, ValueError, OverflowError, OSError) as exc:
            raise DetailFetchError(
                f"EURES detail for {jv_id} is malformed: {exc}",
                status_code=200,
                url=_detail_api_url(jv_id),
                body=json.dumps(payload)[:2048],
            ) from exc

    async def _adetail_payload(
        self, jv_id: str, *, retry: bool = False, vacancy: bool = False
    ) -> dict[str, Any]:
        """GET one vacancy from the detail API: one request, or with
        ``retry`` the fetcher's retries of 408, 429, 5xx and network errors.
        With ``vacancy``, an answer must carry ``jv_id`` and a titled profile.

        A vacancy that left the index answers 404 with the body
        ``{"errorType": "NOT_FOUND", "errorMessage": "se.jv.error.notAvailable"}``,
        as an id that never existed does. A live one has no status or
        closing date of its own (``employmentPeriod`` is the contract's).
        """
        url = _detail_api_url(jv_id)
        try:
            # A 307 is the CDN timing out (see ``_search``), never the vacancy.
            async with self.make_fetcher(
                follow_redirects=False, retries=None if retry else 1
            ) as fetcher:
                response = await fetcher.request(
                    "GET", url, handled=_DETAIL_FINAL_ANSWERS if retry else _DETAIL_ANSWERS
                )
        except ScraperError as exc:
            raise transport_error("EURES", url, exc) from exc
        if response.status_code != 200:
            code = json_text(response, "errorMessage")
            reason = f"{response.status_code} {code}" if code else None
            raise response_error("EURES", url, response, reason=reason, error_code=code)
        try:
            payload = response.json()
        except ValueError as exc:
            raise response_error("EURES", url, response, reason="non-JSON") from exc
        profiles = payload.get("jvProfiles") if isinstance(payload, dict) else None
        if not (isinstance(payload, dict) and isinstance(profiles, dict) and profiles):
            raise response_error("EURES", url, response, reason="no vacancy profile")
        if vacancy and (
            payload.get("id") != jv_id or not any(map(_titled, profiles.values()))
        ):
            # A vacancy is live only when its own answer names it: its id and a title.
            raise response_error("EURES", url, response, reason="an answer that does not name it")
        return payload

    async def fetch_stream(self) -> AsyncGenerator[Job, None]:
        """Stream jobs as they're parsed.

        Memory profile: ~200 MB regardless of corpus size — only the
        ``seen`` ID set + a bounded in-flight queue stays resident.
        Prefer this over the in-memory :meth:`fetch` / :meth:`afetch`
        from cron contexts that write straight to disk — at ~2.7 M jobs
        the accumulated list is ~10 GB RSS, more than a small server has.
        The producer-side fan-out and dedup logic is shared with the
        legacy :meth:`fetch` via :meth:`afetch`; we just plug a
        queue-pushing ``on_job`` callback into it and yield from the
        queue on the consumer side.

        Termination uses an ``asyncio.Event`` rather than a queue
        sentinel: the consumer polls ``queue.get`` with a 500 ms
        timeout and checks ``producer_done`` between polls. This
        avoids the deadlock that a bounded-queue sentinel-put would
        introduce if the consumer ever stops draining (cubic PR #69
        P1) and means producer cleanup is always non-blocking.

        Usage when the full output would exceed RAM:

        .. code-block:: python

            scraper = EuresScraper("eures", timeout=30)
            async for job in scraper.fetch_stream():
                writer.writerow(_job_to_row(job))
        """
        queue: asyncio.Queue[Job] = asyncio.Queue(maxsize=2000)
        producer_done = asyncio.Event()

        async def on_job(job: Job) -> None:
            await queue.put(job)

        async def producer() -> None:
            try:
                await self.afetch(on_job=on_job)
            finally:
                producer_done.set()

        task = asyncio.create_task(producer())
        try:
            while True:
                if producer_done.is_set() and queue.empty():
                    # Propagate any producer exception.
                    await task
                    break
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=0.5)
                except TimeoutError:
                    continue  # re-check producer_done on next iteration
                yield item
        except BaseException:
            task.cancel()
            raise

    async def afetch(
        self,
        *,
        on_job: Callable[[Job], Awaitable[None]] | None = None,
    ) -> list[Job]:
        """Crawl the whole portal, split by ``_exhaust_query``, with dedup.

        Two modes:

        - ``on_job is None`` (default): accumulate every deduped job
          into a list and return it. Used by :meth:`fetch` for small-
          corpus / test paths.

        - ``on_job`` set to an async callback: dispatch each deduped
          job to the callback instead of accumulating. Used by
          :meth:`fetch_stream` so the queue consumer can write jobs
          to disk as they land; the in-memory footprint drops to just
          the ``seen`` ID set (~100 MB at full corpus). Returns an
          empty list in this mode.
        """
        seen: set[str] = set()
        all_jobs: list[Job] = []
        lock = asyncio.Lock()
        self._announced = 0

        # ``follow_redirects=False`` matters: the CDN's transient 307
        # "Network Error" responses must surface to ``_search`` so it
        # can retry them instead of httpx chasing the redirect into an
        # HTML error page.
        async with self.make_fetcher(follow_redirects=False) as fetcher:
            sem = asyncio.Semaphore(MAX_CONCURRENCY)

            async def absorb(items: list[dict[str, Any]]) -> None:
                # Dedup under the lock, then dispatch to the sink outside
                # the lock so a slow ``on_job`` callback can't serialise
                # every absorbing task on the lock.
                new_jobs: list[Job] = []
                async with lock:
                    for it in items:
                        job = self._parse(it)
                        if job is None or job.ats_id in seen:
                            continue
                        seen.add(job.ats_id)
                        new_jobs.append(job)
                if on_job is not None:
                    for job in new_jobs:
                        await on_job(job)
                else:
                    all_jobs.extend(new_jobs)

            if self.changed_since is not None:
                self.changes_complete = True
                since = int(self.changed_since.timestamp() * 1000)
                await self._read_changed(fetcher, sem, base={}, since=since, absorb=absorb)
                return all_jobs

            slices = asyncio.Semaphore(MAX_ACTIVE_SLICES)
            lost: list[_Lost] = []
            await self._exhaust_query(
                fetcher, sem, base={}, absorb=absorb, slices=slices, lost=lost,
            )

            async def again(entry: _Lost, lost: list[_Lost]) -> None:
                try:
                    if entry.capped:
                        await self._read_capped(
                            fetcher, sem, base=entry.base, absorb=absorb,
                            slices=slices, lost=lost, first_page=True,
                        )
                    else:
                        await self._exhaust_query(
                            fetcher, sem, base=entry.base, absorb=absorb,
                            slices=slices, lost=lost,
                        )
                except _RejectedError:
                    raise
                except ScraperError:
                    lost.append(entry)
                    raise

            for round_ in range(_LOST_ROUNDS):
                if not lost:
                    break
                if round_:
                    await asyncio.sleep(fetch_mod.DEFAULT_MAX_RETRY_DELAY)
                todo, lost = lost, []
                log.info("EURES reads %d slices again", len(todo))
                await _gather_tolerant(
                    (again(entry, lost) for entry in todo), label="lost slice",
                )
            for entry in lost:
                log.warning(
                    "EURES slice %s was not read whole", _describe(entry.base),
                )
        # The share check below lets up to 5% go: a crawl missing whole
        # slices must not stand for the whole portal.
        if lost:
            named = ", ".join(_describe(entry.base) for entry in lost[:5])
            more = f" and {len(lost) - 5} more" if len(lost) > 5 else ""
            raise ScraperError(
                f"EURES could not read {len(lost)} of its slices in {_LOST_ROUNDS} more rounds: {named}{more}"
            )
        if self._announced and len(seen) < MIN_READ_SHARE * self._announced:
            raise ScraperError(
                f"EURES read {len(seen):,} of the {self._announced:,} vacancies it announces"
            )
        return all_jobs

    async def _exhaust_query(
        self,
        fetcher: Fetcher,
        sem: asyncio.Semaphore,
        *,
        base: dict[str, Any],
        absorb: Callable[[list[dict[str, Any]]], Awaitable[None]],
        slices: asyncio.Semaphore | None = None,
        lost: list[_Lost] | None = None,
    ) -> None:
        """Pull every job matching ``base``, splitting it while it is
        above the pagination cap. ``slices`` bounds how many slices read
        their pages at once; ``lost`` collects the slices to read again."""
        if slices is None:
            slices = asyncio.Semaphore(MAX_ACTIVE_SLICES)
        if lost is None:
            lost = []

        async def read_capped() -> None:
            await self._read_capped(
                fetcher, sem, base=base, absorb=absorb, slices=slices, lost=lost,
            )

        async def read_whole() -> dict[str, Any] | None:
            """Read a slice that fit under the cap when planned, starting
            from a fresh page 1: while it waited for its turn, modified
            vacancies moved to the top and the slice may have grown.
            Returns that page 1 if the slice no longer fits."""
            async with slices:
                fresh = await self._search(fetcher, sem, base=base, page=1)
                total = int(fresh.get("numberRecords") or 0)
                items = fresh.get("jvs") or []
                await absorb(items)
                if total > PAGINATION_CAP:
                    return fresh
                first_page = _slim(items)
                del fresh, items
                if await self._fan_out_pages(
                    fetcher, sem, base=base, total=total, absorb=absorb,
                    first_page=first_page,
                ):
                    lost.append(_Lost(base))
                return None

        # Lost slices are read again after the crawl; the opening query is
        # not, so a failure there ends the whole run.
        search = self._search if base else self._search_with_rest
        payload = await search(fetcher, sem, base=base, page=1)
        total = int(payload.get("numberRecords") or 0)
        if not base:
            self._announced = total
        if total == 0:
            return
        await absorb(payload.get("jvs") or [])
        if total <= PAGE_SIZE:
            return
        if total <= PAGINATION_CAP:
            # Full rows are not kept while the slice waits for its turn.
            del payload
            grown = await read_whole()
            if grown is None:
                return
            payload, total = grown, int(grown.get("numberRecords") or 0)

        split = _plan_split(payload.get("facets") or {}, base, total)
        # Nor while its children are read.
        del payload
        if split is None:
            log.warning(
                "EURES slice %s holds %d vacancies and cannot be split "
                "further; %d beyond the first %d are not reachable",
                _describe(base), total, total - PAGINATION_CAP, PAGINATION_CAP,
            )
            await read_capped()
            return

        dimension = split.dimension
        # Vacancies without an occupation cannot be isolated. When an
        # occupation split may leave some out, reading the slice itself
        # keeps those in its first pages.
        read_slice = False
        # Values of one filter are ORed, so this counts the union of the
        # children. It also catches facet values the filter does not accept.
        try:
            union = await self._search(
                fetcher, sem,
                base={**base, dimension.field: split.union_values()},
                page=1, size=1,
            )
        except ScraperError as exc:
            log.warning(
                "EURES could not check the split of %s by %s: %s",
                _describe(base), dimension.name, exc,
            )
            read_slice = dimension is _OCCUPATION
        else:
            covered = int(union.get("numberRecords") or 0)
            # Its facets are not kept while the children are read.
            del union
            if covered < total:
                log.warning(
                    "EURES split of %s by %s covers %d of %d vacancies; "
                    "%d fall outside it",
                    _describe(base), dimension.name, covered, total,
                    total - covered,
                )
                read_slice = dimension is _OCCUPATION

        async def child_slice(child: _Child) -> None:
            child_base = {**base, dimension.field: list(child.values)}
            try:
                await self._exhaust_query(
                    fetcher, sem, base=child_base, absorb=absorb, slices=slices,
                    lost=lost,
                )
            except ScraperError as exc:
                # Failures inside the child's own children are logged
                # there, so this is the child's first request.
                if not isinstance(exc, _RejectedError):
                    lost.append(_Lost(child_base))
                announced = "?" if child.count is None else child.count
                raise ScraperError(
                    f"{_describe(child_base)} ({announced} announced): {exc}"
                ) from exc

        tasks = [child_slice(child) for child in split.children]
        if read_slice:
            tasks.append(read_capped())
        await _gather_tolerant(tasks, label=dimension.name)

    async def _search_with_rest(
        self,
        fetcher: Fetcher,
        sem: asyncio.Semaphore,
        *,
        base: dict[str, Any],
        page: int,
        size: int | None = None,
    ) -> dict[str, Any]:
        """Give a transient failure one more chance after a rest, for a read
        with no later round: a changes read, and the crawl's opening query."""
        try:
            return await self._search(fetcher, sem, base=base, page=page, size=size)
        except fetch_mod.RetryExhaustedError as exc:
            log.info("EURES will retry %s page %d: %s", _describe(base), page, exc)
            await asyncio.sleep(fetch_mod.DEFAULT_MAX_RETRY_DELAY)
            return await self._search(fetcher, sem, base=base, page=page, size=size)

    async def _checked_split(
        self,
        fetcher: Fetcher,
        sem: asyncio.Semaphore,
        *,
        base: dict[str, Any],
        facets: dict[str, Any],
        total: int,
    ) -> _Split | None:
        """Use a facet or occupation split only if a query combining all
        its values reaches the whole slice. A vacancy may match several
        values, or have no occupation at all."""
        split = _plan_split(facets, base, total)
        if split is None:
            return None
        try:
            union = await self._search_with_rest(
                fetcher, sem, base={**base, split.dimension.field: split.union_values()},
                page=1, size=1,
            )
        except ScraperError as exc:
            log.warning("EURES could not check the split of %s: %s", _describe(base), exc)
            return None
        if int(union.get("numberRecords") or 0) != total:
            return None
        return split

    async def _read_changed(
        self,
        fetcher: Fetcher,
        sem: asyncio.Semaphore,
        *,
        base: dict[str, Any],
        since: int,
        absorb: Callable[[list[dict[str, Any]]], Awaitable[None]],
        rechecks: int = _LOST_ROUNDS,
    ) -> None:
        """Pull the vacancies of ``base`` modified at or after ``since``
        (epoch ms), reading its pages in order until one reaches an older
        vacancy. A slice with more than ``_CHANGED_PAGES_IN_A_ROW`` pages of
        changes is split by place. A region can itself have more than
        10,000 changes. Check its last reachable page before reading the
        intervening pages, then split further by a verified filter.

        A vacancy modified after its slice's page 1 was read is left to the
        next read, which starts from before this one. One that leaves the
        portal meanwhile moves the others up a place, which can skip one at
        a page boundary. A slice that fails fails the read, so that the next
        one starts from the same time.
        """
        payload = await self._search_with_rest(fetcher, sem, base=base, page=1)
        total = int(payload.get("numberRecords") or 0)
        facets = payload.get("facets") or {}
        split: _Split | None = None
        place = _changes_split(facets, base, total)
        deep = min(_CHANGED_PAGES_IN_A_ROW, PAGE_LIMIT) if place else PAGE_LIMIT
        if total > deep * PAGE_SIZE and _all_changed(payload.get("jvs") or [], since):
            probe = await self._search_with_rest(fetcher, sem, base=base, page=deep)
            if _all_changed(probe.get("jvs") or [], since):
                split = place or await self._checked_split(
                    fetcher, sem, base=base, facets=facets, total=total,
                )
            del probe
        if split is None:
            rows: list[dict[str, Any]] = []
            settled: set[tuple[Any, int]] = set()
            page = 1
            while True:
                items = payload.get("jvs") or []
                rows += _slim(items)
                await absorb([item for item in items if _modified(item) >= since])
                done = not _all_changed(items, since) or page * PAGE_SIZE >= total
                unresolved = await self._settle_ties(
                    fetcher, sem, base=base, rows=rows, since=since, settled=settled,
                    known=len(rows) if done else len(rows) - 1, absorb=absorb,
                )
                if unresolved is not None:
                    first, last = unresolved
                    if rechecks:
                        # A new listing may have moved the whole batch. Start
                        # just this slice over with fresh positions. The sink
                        # deduplicates against every page already delivered.
                        log.info(
                            "EURES rereading %s after a tie at positions %d-%d",
                            _describe(base), first, last,
                        )
                        del rows, items, payload, facets
                        await self._read_changed(
                            fetcher, sem, base=base, since=since, absorb=absorb,
                            rechecks=rechecks - 1,
                        )
                        return
                    self.changes_complete = False
                    log.warning(
                        "EURES slice %s: %d tied changes at positions %d-%d still unresolved",
                        _describe(base), last - first + 1, first, last,
                    )
                if done:
                    return
                if page == PAGE_LIMIT:
                    break
                page += 1
                payload = await self._search_with_rest(fetcher, sem, base=base, page=page)
            split = place
        del payload, facets
        if split is None:
            log.warning(
                "EURES slice %s holds more than %d vacancies modified since %s; "
                "the others are not read",
                _describe(base), PAGINATION_CAP, _epoch_ms_to_dt(since),
            )
            self.changes_complete = False
            return
        results = await asyncio.gather(
            *(
                self._read_changed(
                    fetcher, sem, base={**base, split.dimension.field: list(child.values)},
                    since=since, absorb=absorb, rechecks=rechecks,
                )
                for child in split.children
            ),
            return_exceptions=True,
        )
        failed = [result for result in results if isinstance(result, BaseException)]
        if failed:
            raise ScraperError(
                f"EURES read the changes of {_describe(base)} without {len(failed)} of its "
                f"{len(results)} slices: {failed[0]}"
            ) from failed[0]

    async def _settle_ties(
        self,
        fetcher: Fetcher,
        sem: asyncio.Semaphore,
        *,
        base: dict[str, Any],
        rows: list[dict[str, Any]],
        since: int,
        settled: set[tuple[Any, int]],
        known: int,
        absorb: Callable[[list[dict[str, Any]]], Awaitable[None]],
    ) -> tuple[int, int] | None:
        """Read again, each in one window, the runs of changes sharing a
        ``lastModificationDate`` across a page boundary of ``rows``, once
        their end is known (before position ``known``): the order inside a
        run changes between requests, so the pages on either side can
        repeat one of its vacancies and skip another. Read at once, before
        later changes shift it. Return the first batch that still cannot
        be accounted for after checking different page boundaries."""
        stamps = [row.get("lastModificationDate") for row in rows]
        for boundary in range(PAGE_SIZE, len(rows), PAGE_SIZE):
            stamp = stamps[boundary]
            if stamp is None or _modified(rows[boundary]) < since or stamps[boundary - 1] != stamp:
                continue
            first, last = boundary - 1, boundary
            while first and stamps[first - 1] == stamp:
                first -= 1
            while last + 1 < len(rows) and stamps[last + 1] == stamp:
                last += 1
            if last >= known or (stamp, first) in settled:
                continue
            settled.add((stamp, first))
            window = _window(first, last)
            held = False
            if window is not None:
                page, size = window
                vacancies = len({str(row.get("id")) for row in rows[first:last + 1]})
                payload = await self._search_with_rest(fetcher, sem, base=base, page=page, size=size)
                items = payload.get("jvs") or []
                await absorb([item for item in items if _modified(item) >= since])
                held = _Reread(page, size, stamp, vacancies, first, last).holds_run(items)
            if not held:
                held = await self._read_tied_pages(
                    fetcher, sem, base=base, rows=rows, first=first, last=last, absorb=absorb,
                )
            if not held:
                return first, last
        return None

    async def _read_tied_pages(
        self,
        fetcher: Fetcher,
        sem: asyncio.Semaphore,
        *,
        base: dict[str, Any],
        rows: list[dict[str, Any]],
        first: int,
        last: int,
        absorb: Callable[[list[dict[str, Any]]], Awaitable[None]],
    ) -> bool:
        """Check a batch that did not fit in one window. Identical page
        requests can repeat the same subset forever. Move the boundaries
        and require both edges and one distinct id per position."""
        stamp = rows[first]["lastModificationDate"]
        seen = {row["id"] for row in rows[first:last + 1] if row["id"] not in ("", "None")}
        # Include the row on either side, unless the batch touches the
        # start or end of the slice. Use 43, 37, 31, then 25 rows per page.
        left = max(0, first - 1)
        right = min(len(rows), last + 2)
        for eighths in (7, 6, 5, 4):
            size = PAGE_SIZE * eighths // 8
            if not size:
                break
            start = left // size
            stop = (right + size - 1) // size
            if stop * size > PAGINATION_CAP:
                continue
            positions: list[int] = []
            for index in range(start, stop):
                payload = await self._search_with_rest(
                    fetcher, sem, base=base, page=index + 1, size=size,
                )
                items = payload.get("jvs") or []
                if last + 1 == len(rows) and payload.get("numberRecords") != len(rows):
                    return False
                if len(items) < min(size, right - index * size):
                    return False
                tied = []
                for offset, item in enumerate(items):
                    if item.get("lastModificationDate") == stamp:
                        if not item.get("id"):
                            return False
                        positions.append(index * size + offset)
                        seen.add(str(item["id"]))
                        tied.append(item)
                await absorb(tied)
            if positions != list(range(first, last + 1)):
                return False
            if len(seen) == last - first + 1:
                return True
        return False

    async def _read_capped(
        self,
        fetcher: Fetcher,
        sem: asyncio.Semaphore,
        *,
        base: dict[str, Any],
        absorb: Callable[[list[dict[str, Any]]], Awaitable[None]],
        slices: asyncio.Semaphore,
        lost: list[_Lost],
        first_page: bool = False,
    ) -> None:
        """Read the first ``PAGINATION_CAP`` vacancies of a slice whose
        page 1 the caller absorbed; with ``first_page``, that page too."""
        async with slices:
            if first_page:
                payload = await self._search(fetcher, sem, base=base, page=1)
                await absorb(payload.get("jvs") or [])
                del payload
            if await self._fan_out_pages(
                fetcher, sem, base=base, total=PAGINATION_CAP, absorb=absorb,
            ):
                lost.append(_Lost(base, capped=True))

    async def _fan_out_pages(
        self,
        fetcher: Fetcher,
        sem: asyncio.Semaphore,
        *,
        base: dict[str, Any],
        total: int,
        absorb: Callable[[list[dict[str, Any]]], Awaitable[None]],
        first_page: list[dict[str, Any]] | None = None,
    ) -> int:
        """Read pages 2.. of a slice whose page 1 the caller absorbed.
        Returns how many of its reads failed and were not made up for.

        With ``first_page``, a slice that comes back short is checked for
        vacancies repeated across pages, and the runs of tied vacancies
        around them are read again (``_rereads``).
        """
        page_count = min((total + PAGE_SIZE - 1) // PAGE_SIZE, PAGE_LIMIT)
        page_label = f"page of {_describe(base)}"
        pages: dict[int, list[dict[str, Any]]] = {}
        seen: set[str] = set()
        failed: set[int] = set()

        def keep(page: int | None, items: list[dict[str, Any]]) -> None:
            if first_page is None:
                return
            slim = _slim(items)
            if page is not None:
                pages[page] = slim
            seen.update(item["id"] for item in slim)

        async def one(page: int) -> None:
            try:
                payload = await self._search(fetcher, sem, base=base, page=page)
            except _RejectedError:
                raise
            except ScraperError:
                failed.add(page)
                raise
            failed.discard(page)
            items = payload.get("jvs") or []
            keep(page, items)
            await absorb(items)

        if first_page is not None:
            keep(1, first_page)
        await _gather_tolerant(
            (one(p) for p in range(2, page_count + 1)), label=page_label,
        )
        if failed:
            # Once more while the slice is at hand; what still fails is
            # left to the end of the crawl.
            await _gather_tolerant(
                [one(p) for p in sorted(failed)], label=page_label,
            )
        if first_page is None:
            return len(failed)

        windows_read: set[_Reread] = set()
        windows_failed: set[_Reread] = set()
        refresh: set[int] = set()

        async def window(reread: _Reread) -> None:
            try:
                payload = await self._search(
                    fetcher, sem, base=base, page=reread.page, size=reread.size,
                )
            except _RejectedError:
                raise
            except ScraperError:
                # Asked again in the next round.
                windows_read.discard(reread)
                windows_failed.add(reread)
                raise
            windows_failed.discard(reread)
            items = payload.get("jvs") or []
            keep(None, items)
            await absorb(items)
            if not reread.holds_run(items):
                refresh.update(_pages_around(reread.first, reread.last))

        for _ in range(_REREAD_ROUNDS):
            if len(seen) >= total:
                return 0
            # A window that held its run is not read twice. Pages are,
            # since a run that moved shows up again in the fresh pages.
            todo = [r for r in _rereads(pages) if r not in windows_read]
            windows_read.update(r for r in todo if r.size)
            regular = {r.page for r in todo if not r.size} | refresh
            refresh = set()
            regular &= set(range(1, page_count + 1))
            if not todo and not regular:
                break
            await _gather_tolerant(
                [
                    *(window(r) for r in todo if r.size),
                    *(one(page) for page in sorted(regular)),
                ],
                label=page_label,
            )
        if len(seen) < total:
            log.warning(
                "EURES slice %s returned %d of %d vacancies",
                _describe(base), len(seen), total,
            )
        return len(failed) + len(windows_failed)

    async def _search(
        self,
        fetcher: Fetcher,
        sem: asyncio.Semaphore,
        *,
        base: dict[str, Any],
        page: int,
        size: int | None = None,
    ) -> dict[str, Any]:
        body = _empty_search_body(size or PAGE_SIZE, page)
        body.update(base)
        # Opt-in keyword filter (see ``__init__``): overrides the empty
        # ``keywords`` default with the API's object shape.
        if self.keywords:
            body["keywords"] = _keyword_entries(self.keywords)
        # Network errors and 429/5xx are retried inside the shared
        # Fetcher. Two provider quirks stay here via ``handled``:
        #
        # - 400 past the cap is final. Within it, EURES also answers 400
        #   to pages it serves later (thousands a night on 2026-11-23 and
        #   24), so such a read is retried, then read again with its
        #   slice at the end of the crawl.
        # - 307 with an HTML "Network Error" body is the CDN/load-
        #   balancer in front of EURES timing out; the next attempt
        #   routes through a fresh upstream and almost always succeeds,
        #   so we retry it here like the Fetcher retries 429/5xx.
        #   Observed 2026-05-11: 5 711 page failures were
        #   307-with-error-page, costing ~285 k rows of the EURES
        #   corpus when the previous code treated 307 as terminal.
        #   (Retry budget/backoff read the fetch-module defaults at
        #   call time, same as the Fetcher itself.)
        #
        # Both go out again at once through the fetcher's next route when
        # it has one, as the Fetcher sends a 429/5xx.
        retries = fetch_mod.DEFAULT_RETRIES
        for attempt in range(1, retries + 1):
            async with sem:
                r = await fetcher.request(
                    "POST", API_URL, json=body, handled={307, 400},
                )
            if r.status_code == 400:
                if page * (size or PAGE_SIZE) > PAGINATION_CAP:
                    raise _RejectedError(
                        f"EURES rejected the query {_describe(base)} page={page}"
                    )
                if attempt == retries:
                    raise fetch_mod.RetryExhaustedError(
                        f"EURES answered 400 {retries} times to "
                        f"{_describe(base)} page={page}"
                    )
            if r.status_code == 307 and attempt == retries:
                raise fetch_mod.RetryExhaustedError(
                    f"EURES returned 307 after "
                    f"{retries} retries for {base} page={page}"
                )
            if r.status_code in (307, 400):
                if fetcher.rotate(API_URL, f"returned {r.status_code}", r.route):
                    continue
                await asyncio.sleep(fetch_mod.retry_after_wait(
                    r.headers,
                    min(
                        fetch_mod.DEFAULT_RETRY_BASE_DELAY * (2 ** (attempt - 1)),
                        fetch_mod.DEFAULT_MAX_RETRY_DELAY,
                    ),
                    f"EURES returned {r.status_code} for {_describe(base)} page={page}",
                ))
                continue
            try:
                return r.json()
            except ValueError as exc:
                raise ScraperError(
                    f"EURES returned non-JSON for {base}: {exc}"
                ) from exc
        raise ScraperError(
            f"EURES exhausted retries for {base} page={page}"
        )

    def _parse(self, item: dict[str, Any]) -> Job | None:
        jv_id = item.get("id")
        title = _clean_title(item.get("title"))
        if not jv_id or not title:
            return None

        # Employer — sometimes nested in ``employerName``, sometimes a
        # flat string. The source NES often anonymizes the employer
        # for privacy reasons (FR uses "non renseigné" at ~86%,
        # ES uses an empty string at ~60%). Pass the source value
        # through verbatim — see the module-level comment for the
        # rationale around keeping the localized placeholder text
        # instead of canonicalizing it.
        employer = (
            item.get("employerName")
            or (item.get("employer") or {}).get("name")
            or ""
        ).strip()

        location_map = item.get("locationMap") or {}
        location = _flatten_location(location_map)
        places = _places(location_map) or []
        posted_at = _epoch_ms_to_dt(item.get("creationDate"))

        # EURES ships a freeform-ish ``positionOfferingCode``
        # ("directhire", "temporary", "contract", "apprenticeship",
        # "seasonal", "oncall", "selfemployed", …) — map to the
        # canonical employment-type enum and surface the original
        # code as ``commitment`` for display.
        offering = item.get("positionOfferingCode")
        commitment: str | None = None
        employment_type: str | None = None
        if isinstance(offering, str) and offering.strip():
            commitment = offering.strip()
            norm = commitment.lower()
            employment_type = _OFFERING_CODE_TO_EMPLOYMENT_TYPE.get(norm)
            if not employment_type:
                for needle, mapped in _OFFERING_CODE_TO_EMPLOYMENT_TYPE.items():
                    if needle in norm:
                        employment_type = mapped
                        break

        # The schedule (full-time / part-time) is the fallback when the
        # contract type is missing or unspecific. Search rows carry a
        # ``positionScheduleCodes`` list.
        schedules = item.get("positionScheduleCodes")
        if not isinstance(schedules, list):
            schedules = [item.get("positionScheduleCode")]
        for schedule in schedules if not employment_type else ():
            sched_norm = schedule.strip().lower() if isinstance(schedule, str) else ""
            if sched_norm in ("fulltime", "full-time", "full_time"):
                employment_type = "FULL_TIME"
            elif sched_norm in ("parttime", "part-time", "part_time"):
                employment_type = "PART_TIME"
            if employment_type:
                break

        raw: dict[str, Any] = {}
        for k in ("euresFlag", "numberOfPosts", "lastModificationDate",
                  "positionOfferingCode", "positionScheduleCodes",
                  "positionScheduleCode"):
            v = item.get(k)
            if v not in (None, "", []):
                raw[k] = v

        return Job(
            url=DETAIL_URL_FMT.format(jv_id=jv_id),
            title=title,
            company=employer,
            ats_type=ATSType.EURES,
            ats_id=str(jv_id),
            location=location,
            locations=places or None,
            country_iso=next((place.country_iso for place in places if place.country_iso), None),
            employment_type=employment_type,
            engagement_type=engagement_from_label(offering),
            commitment=commitment,
            description=_extract_description(item),
            posted_at=posted_at,
            fetched_at=datetime.now(UTC),
            raw=raw or None,
        )


# EURES ``positionOfferingCode`` is a stable enum across PES feeds.
_OFFERING_CODE_TO_EMPLOYMENT_TYPE = {
    "directhire": "FULL_TIME",
    "permanent": "FULL_TIME",
    "regular": "FULL_TIME",
    "fulltime": "FULL_TIME",
    "parttime": "PART_TIME",
    "contract": "CONTRACT",
    "contracttohire": "CONTRACT",
    "selfemployed": "CONTRACT",
    "freelance": "CONTRACT",
    "temporary": "TEMPORARY",
    "temporarytohire": "TEMPORARY",
    "seasonal": "TEMPORARY",
    "oncall": "TEMPORARY",
    "casual": "TEMPORARY",
    "apprenticeship": "INTERN",
    "internship": "INTERN",
    "trainee": "INTERN",
    "traineeship": "INTERN",
}


def _epoch_ms_to_dt(value: object) -> datetime | None:
    """EURES dates are unix-epoch milliseconds. Convert to UTC datetime
    or return None on missing/garbage."""
    try:
        ms = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if ms <= 0:
        return None
    return datetime.fromtimestamp(ms / 1000)


def _flatten_location(loc_map: dict[str, Any]) -> str | None:
    """``locationMap`` is ``{"DE": ["DE12", "DE34"], ...}``. Render the
    first country's code(s) as a short string."""
    if not loc_map:
        return None
    country = next(iter(loc_map))
    regions = [r for r in (loc_map[country] or []) if isinstance(r, str)]
    if regions:
        return f"{country} ({', '.join(regions[:3])})"
    return country


# NUTS writes Greece EL; ``NS`` marks a vacancy without a country or region.
_COUNTRY_CODES = {"EL": "GR", "UK": "GB"}
_NOT_SPECIFIED = "NS"


def _places(loc_map: dict[str, Any]) -> list[JobLocation] | None:
    """One entry per NUTS code of ``locationMap``, or per country without one."""
    places: list[JobLocation | None] = []
    for country, regions in loc_map.items():
        code = country.strip().upper() if isinstance(country, str) else ""
        if not code or code == _NOT_SPECIFIED:
            continue
        unknown = {"", _NOT_SPECIFIED, f"{code}-{_NOT_SPECIFIED}"}
        labels = [
            region.strip()
            for region in regions or []
            if isinstance(region, str) and region.strip().upper() not in unknown
        ]
        places.extend(
            job_location(label, country_code=_COUNTRY_CODES.get(code, code))
            for label in labels or [code]
        )
    return distinct_places(places)


def _extract_description(item: dict[str, Any]) -> str | None:
    if body := _description_field(item):
        return body
    translations = item.get("translations")
    if isinstance(translations, dict):
        for translation in translations.values():
            if body := _description_field(translation):
                return body
    return None


def _description_field(record: object) -> str | None:
    value = record.get("description") if isinstance(record, dict) else None
    return _clean_description_text(value) if isinstance(value, str) else None


def _extract_detail_description(payload: object) -> str | None:
    if not isinstance(payload, dict):
        return None
    profiles = payload.get("jvProfiles")
    if isinstance(profiles, dict):
        preferred = payload.get("preferredLanguage")
        for language in sorted(profiles, key=lambda lang: lang != preferred):
            if body := _description_field(profiles[language]):
                return body
    return _description_field(payload.get("translation")) or _extract_description(payload)


def _detail_api_url(jv_id: str) -> str:
    return DETAIL_API_URL_FMT.format(jv_id=quote(jv_id, safe=""))


def _vacancy_id(job: Job) -> str | None:
    """The vacancy id: ``ats_id``, else the end of the portal URL."""
    if job.ats_id:
        return job.ats_id
    _, marker, rest = urlsplit(str(job.url)).path.partition("/jv-details/")
    jv_id = unquote(rest.strip("/")) if marker else ""
    return jv_id or None



def _titled(profile: object) -> bool:
    title = profile.get("title") if isinstance(profile, dict) else None
    return isinstance(title, str) and bool(title.strip())


def _listing_row(payload: dict[str, Any], jv_id: str, job: Job) -> dict[str, Any]:
    """A detail payload in the shape of a search row, for ``_parse``. The
    original language's profile holds what the search rows carry."""
    profiles = payload["jvProfiles"]
    preferred = payload.get("preferredLanguage")
    profile = profiles.get(preferred) if isinstance(preferred, str) else None
    if not _titled(profile):
        profile = next((p for p in profiles.values() if _titled(p)), {})
    title = profile.get("title")
    employer = profile.get("employer")
    name = employer.get("name") if isinstance(employer, dict) else None
    row = {
        key: profile.get(key)
        for key in ("numberOfPosts", "euresFlag", "positionOfferingCode", "positionScheduleCodes")
    }
    row.update(
        id=payload.get("id") or jv_id,
        # No fallback to the caller's title: a vacancy is live only when its own
        # answer names it, and a row without a title fails in ``get_details``.
        title=title,
        employerName=name if isinstance(name, str) else job.company,
        locationMap=_location_map(profile.get("locations")),
        creationDate=payload.get("creationDate"),
        lastModificationDate=payload.get("lastModificationDate"),
    )
    return row


def _utc_ms(value: object) -> datetime | None:
    """An epoch-ms value in UTC; None for one that is no date."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return None
    try:
        return datetime.fromtimestamp(value / 1000, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _last_application(payload: dict[str, Any]) -> datetime | None:
    """The latest ``lastApplicationDate`` of the detail answer's profiles,
    when it reads as the day applications close.

    Some services fill in a date that is no deadline, and their vacancies stay
    open past it. None for a date on 31 December or 1 January, a date on or
    before the vacancy's creation day, or a date the vacancy was modified
    after (more than ``APPLICATION_GRACE`` later)."""
    profiles = payload.get("jvProfiles")
    dates = [
        date
        for profile in (profiles.values() if isinstance(profiles, dict) else ())
        if isinstance(profile, dict) and (date := _utc_ms(profile.get("lastApplicationDate")))
    ]
    deadline = max(dates, default=None)
    if deadline is None or (deadline.month, deadline.day) in ((12, 31), (1, 1)):
        return None
    created = _utc_ms(payload.get("creationDate"))
    if created is not None and deadline.date() <= created.date():
        return None
    modified = _utc_ms(payload.get("lastModificationDate"))
    if modified is not None and modified > deadline + APPLICATION_GRACE:
        return None
    return deadline


def _location_map(locations: object) -> dict[str, list[str]]:
    """The search rows' ``locationMap`` from a profile's ``locations``:
    ``{"countryCode": "de", "region": "deg0t"}`` becomes ``{"DE": ["DEG0T"]}``."""
    out: dict[str, list[str]] = {}
    for place in locations if isinstance(locations, list) else ():
        country = place.get("countryCode") if isinstance(place, dict) else None
        if not isinstance(country, str) or not country.strip():
            continue
        regions = out.setdefault(country.strip().upper(), [])
        region = place.get("region")
        if isinstance(region, str) and region.strip() and region.strip().upper() not in regions:
            regions.append(region.strip().upper())
    return out


def _clean_title(value: object) -> str:
    """Some national services send titles HTML-escaped ("Sushi &amp; Wok")."""
    if not isinstance(value, str):
        return ""
    return " ".join(re.sub(r"[\u200b\u2060\ufeff]", "", decode_references(value)).split())


def _clean_description_text(value: str) -> str | None:
    text = re.sub(r"<br\s*/?>", "\n", decode_encoded_tags(value), flags=re.IGNORECASE)
    text = re.sub(r"</?[A-Za-z][A-Za-z0-9:-]*(?:\s[^<>]*)?\s*/?>", " ", text)
    text = re.sub(r"[\u200b\ufeff]", "", html.unescape(text))
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = text.strip()[:25_000]
    return text if re.search(r"[^\s\u200c\u200d]", text) else None


async def _gather_tolerant(
    coros: Any,
    *,
    label: str,
) -> None:
    """Run every coroutine concurrently, log + swallow failures instead
    of cancelling siblings.

    The default ``asyncio.gather`` re-raises the first exception, which
    cancels every other pending task — one transient network blip in a
    deep recursion (300+ sub-queries per country) used to abort the
    whole scrape and leave the CSV at ~12 k of the ~1 M corpus
    (observed on the 2026-05-11 cron). With this helper, a failed
    sibling logs a warning and the rest of the tree keeps writing.
    """
    results = await asyncio.gather(*coros, return_exceptions=True)
    for r in results:
        if isinstance(r, BaseException):
            log.warning("EURES %s subtask failed: %s", label, r)


def _changes_split(facets: dict[str, Any], base: dict[str, Any], total: int) -> _Split | None:
    """The split of a slice by place: countries, then a country's regions.
    Every vacancy has a place, unknown included. A split beyond that
    needs its own coverage check (``_checked_split``)."""
    counted = _location_children(facets, base.get("locationCodes"))
    counts = [count for _, count in counted]
    if len(counts) < 2 or max(counts) >= total:
        return None
    return _Split(
        _LOCATION,
        tuple(_Child(_filter_values(_LOCATION, code), count) for code, count in counted),
    )


def _modified(item: dict[str, Any]) -> int:
    return int(item.get("lastModificationDate") or 0)


def _all_changed(items: list[dict[str, Any]], since: int) -> bool:
    """Whether a full page holds only vacancies modified since ``since``."""
    return len(items) >= PAGE_SIZE and all(_modified(item) >= since for item in items)


def _slim(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Ids and timestamps only, all ``_rereads`` needs of a page."""
    return [
        {"id": str(item.get("id")),
         "lastModificationDate": item.get("lastModificationDate")}
        for item in items
    ]


@dataclass(frozen=True)
class _Reread:
    """A regular page (``size`` None) or a custom-size window that must
    return the whole run of ``rows`` vacancies stamped ``stamp``, which
    held positions ``first``..``last`` in the regular pages."""

    page: int
    size: int | None = None
    stamp: Any = None
    rows: int = 0
    first: int = 0
    last: int = 0

    def holds_run(self, items: list[dict[str, Any]]) -> bool:
        """Whether a window came back with its run whole. Vacancies that
        arrived or left since the regular pages shift the run, so an edge
        the window left room at must lie outside it."""
        stamps = [item.get("lastModificationDate") for item in items]
        if stamps.count(self.stamp) < self.rows:
            return False
        top = (self.page - 1) * (self.size or PAGE_SIZE)
        if top < self.first and stamps and stamps[0] == self.stamp:
            return False
        bottom = top + (self.size or PAGE_SIZE) - 1
        return not (
            bottom > self.last
            and len(stamps) == self.size
            and stamps[-1] == self.stamp
        )


def _pages_around(first: int, last: int) -> range:
    """The regular pages covering positions ``first``..``last`` and their
    neighbours."""
    low, high = max(0, first - 1), last + 1
    return range(low // PAGE_SIZE + 1, high // PAGE_SIZE + 2)


def _rereads(pages: dict[int, list[dict[str, Any]]]) -> list[_Reread]:
    """Requests for each run of vacancies sharing a ``lastModificationDate``
    around a vacancy seen on two pages.

    Results are ordered by that date, and the order inside a run changes
    over time, so pages read moments apart can repeat one vacancy of a run
    and skip another. A run that fits in one page is read again in a
    single window of a custom size, with room around it where possible;
    a longer run gets its regular pages read again. A repeat with other
    timestamps between its two places is a vacancy that arrived or left
    meanwhile, which skips nothing.
    """
    stamps: dict[int, Any] = {}
    found_at: dict[str, list[int]] = {}
    for page, items in pages.items():
        for index, item in enumerate(items):
            position = (page - 1) * PAGE_SIZE + index
            stamps[position] = item.get("lastModificationDate")
            found_at.setdefault(str(item.get("id")), []).append(position)
    runs: set[tuple[Any, int, int]] = set()
    for positions in found_at.values():
        if len(positions) < 2:
            continue
        stamp = stamps[positions[0]]
        start, end = min(positions), max(positions)
        if any(stamps.get(p, stamp) != stamp for p in range(start, end + 1)):
            continue
        while start - 1 in stamps and stamps[start - 1] == stamp:
            start -= 1
        while end + 1 in stamps and stamps[end + 1] == stamp:
            end += 1
        runs.add((stamp, start, end))
    requests: set[_Reread] = set()
    for stamp, start, end in runs:
        window = _window(start, end)
        if window is None:
            requests.update(_Reread(page) for page in _pages_around(start, end))
        else:
            page, size = window
            requests.add(_Reread(page, size, stamp, end - start + 1, start, end))
    return sorted(requests, key=lambda r: (r.page, r.size or 0))


def _window(start: int, end: int) -> tuple[int, int] | None:
    """``(page, size)`` of the window holding positions ``start``..``end``
    with the most room on its tighter side."""
    best: tuple[int, int, int] | None = None
    for size in range(end - start + 1, PAGE_SIZE + 1):
        index = start // size
        if index != end // size or (index + 1) * size > PAGINATION_CAP:
            continue
        room = min(start - index * size if start else size,
                   (index + 1) * size - 1 - end)
        if best is None or room > best[0]:
            best = (room, index + 1, size)
    return None if best is None else best[1:]


def _plan_split(
    facets: dict[str, Any],
    base: dict[str, Any],
    total: int,
) -> _Split | None:
    """Pick how to split a slice of ``total`` vacancies above the cap.

    Among the facets not yet filtered on, prefer one whose counts reach
    the parent total, then the fewest vacancies left above the cap plus
    repeated across children. Falls back to the next ISCO level.
    """
    candidates: list[tuple[tuple[int, ...], _Split]] = []
    for priority, dimension in enumerate((_LOCATION, *_FACET_DIMENSIONS)):
        if dimension is _LOCATION:
            counted = _location_children(facets, base.get("locationCodes"))
        elif base.get(dimension.field):
            continue
        else:
            counted = _counted(_facet_entries(facets, dimension.facet))
        children = [
            _Child(_filter_values(dimension, code), count)
            for code, count in counted
        ]
        counts = [count for _, count in counted]
        unlisted = _unlisted_languages(facets) if dimension is _LANGUAGE else None
        # An empty filter would match the whole parent again.
        if unlisted is not None and unlisted.values:
            # The vacancies no listed language covers need an unlisted one.
            children.append(unlisted)
            counts.append(max(0, total - sum(counts)))
        if len(counts) < 2 or max(counts) >= total:
            continue
        volume = sum(counts)
        overflow = sum(max(0, count - PAGINATION_CAP) for count in counts)
        duplicates = max(0, volume - total)
        key = (int(volume < total), overflow + duplicates, len(counts), priority)
        candidates.append((key, _Split(dimension, tuple(children))))
    if candidates:
        return min(candidates, key=lambda c: c[0])[1]

    uris = _occupation_children(base.get("occupationUris"))
    if not uris:
        return None
    return _Split(_OCCUPATION, tuple(_Child((uri,), None) for uri in uris))


def _filter_values(dimension: _Dimension, code: str) -> tuple[Any, ...]:
    if dimension is _EDUCATION:
        return _EDUCATION_FILTER_CODES.get(code, (code,))
    if dimension is _LANGUAGE:
        return ({"isoCode": code, "level": _LANGUAGE_ANY_LEVEL},)
    return (code,)


def _unlisted_languages(facets: dict[str, Any]) -> _Child:
    listed = {e.get("code") for e in _facet_entries(facets, _LANGUAGE.facet)}
    return _Child(
        tuple(
            {"isoCode": code, "level": _LANGUAGE_ANY_LEVEL}
            for code in _ISO_639_1
            if code not in listed
        ),
        None,
    )


def _facet_entries(facets: dict[str, Any], name: str | None) -> list[dict[str, Any]]:
    facet = (facets or {}).get(name or "") or {}
    entries = facet.get("facetEntriesList") if isinstance(facet, dict) else None
    return [e for e in entries or [] if isinstance(e, dict)]


def _counted(entries: list[dict[str, Any]]) -> list[tuple[str, int]]:
    out: list[tuple[str, int]] = []
    for entry in entries:
        code = entry.get("code")
        count = int(entry.get("count") or 0)
        if isinstance(code, str) and code and count > 0:
            out.append((code, count))
    return out


def _location_children(
    facets: dict[str, Any],
    selected: list[str] | None,
) -> list[tuple[str, int]]:
    """Countries for an unlocated slice, the regions of a country, and
    nothing below a region. ``NS`` and ``<country>-NS`` hold vacancies
    without a country or region."""
    entries = _facet_entries(facets, _LOCATION.facet)
    if not selected:
        return _counted(entries)
    if len(selected) != 1:
        return []
    target = selected[0].lower()
    for entry in entries:
        if str(entry.get("code") or "").lower() == target:
            children = entry.get("childrenList") or []
            return _counted([c for c in children if isinstance(c, dict)])
    return []


def _occupation_children(selected: list[str] | None) -> list[str]:
    if not selected:
        return [f"{_ISCO_URI_PREFIX}{d}" for d in range(10)]
    if len(selected) != 1 or not selected[0].startswith(_ISCO_URI_PREFIX):
        return []
    code = selected[0].removeprefix(_ISCO_URI_PREFIX)
    if len(code) >= _ISCO_UNIT_DIGITS:
        return []
    return [f"{_ISCO_URI_PREFIX}{code}{d}" for d in range(10)]


def _describe(base: dict[str, Any]) -> str:
    parts = []
    for key, value in base.items():
        if not isinstance(value, list) or not value:
            continue
        labels = [_label(v) for v in value[:8]]
        if len(value) > len(labels):
            labels.append(f"+{len(value) - len(labels)}")
        parts.append(f"{key}={','.join(labels)}")
    return " ".join(parts).replace(_ISCO_URI_PREFIX, "isco:") or "(all)"


def _label(value: Any) -> str:
    if isinstance(value, dict):
        return str(value.get("isoCode") or value)
    return str(value)
