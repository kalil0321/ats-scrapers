"""Phenom (PhenomPeople) scraper.

Phenom-powered career sites (Bell Canada, GE Healthcare, T-Mobile, etc.) all
share the same search widget endpoint:

    POST {base_url}/widgets

with a JSON payload that ``deviceType``, ``country``, ``lang``, pagination,
and the magic ``ddoKey: "refineSearch"`` and ``pageName: "search-results"``.
The endpoint requires a CSRF token that's seeded by a prior GET to:

    GET {base_url}/{country}/{lang}/search-results

The CSRF token comes back as a cookie; we replay it on the POST.

Tenants vary on ``country`` (``"ca"``, ``"global"``, ``"us"``) and ``locale``
(``"en_ca"``, ``"en_global"``, ``"en_us"``) — pass them at construction.

Pagination: the first response includes ``totalHits``; we fan out the
remaining offsets concurrently. The search serves only the first
``RESULT_WINDOW`` rows of a query, so a larger search is split by facet
(category, then state, ...) until every part fits.

Most sites list only ``descriptionTeaser``, the posting's first 200 to 300
characters. The full text comes from the same endpoint, one job at a time::

    POST {base_url}/widgets  {"ddoKey": "jobDetail", "jobId": ..., ...}

``afetch`` reads it for every such job when ``include_descriptions`` is set;
otherwise ``get_description`` reads it on demand.

``get_details`` reads the job page instead, which embeds the same
``jobDetail`` block in ``phApp.ddo`` and needs no session::

    GET {base_url}/{country}/{lang}/job/{jobId}

``postedDate`` is the employer's posting day, ``dateCreated`` the time the
posting came to the site, within a day of it or before it (a posting can be
dated again). Some sites give all their postings one same old ``postedDate``,
whatever the day they came: a date well before ``dateCreated`` is left out. The
``datePosted`` of the page's JSON-LD follows the page's updates, so it is not
read.
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import re
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from urllib.parse import quote, unquote, urlparse

import httpx

from ats_scrapers.exceptions import (
    CompanyNotFoundError,
    DetailFetchError,
    PostingClosedError,
    ScraperError,
)
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers._details import detail_request, response_error, transport_error
from ats_scrapers.scrapers._engagement import engagement_from_label
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from typing import Any

    from ats_scrapers.fetch import Fetcher

PAGE_SIZE = 100  # Phenom accepts up to 100 per page.
MAX_CONCURRENCY = 8
# Pages past this many rows come back empty while ``totalHits`` still counts
# every job.
RESULT_WINDOW = 9_900
# How long after its posting day a posting may come to the site.
MAX_ARRIVAL_DELAY = timedelta(days=90)
# A site whose posting widget gives no text this many times in a row gives none
# for any job: the rest keep their teasers without a request each.
MAX_POSTING_REFUSALS = 5
# The error code of a 410 page with no job under a link the scraper built.
NO_JOB = "no_job"
# Facets that split a search larger than the window, in order of preference.
# ``city`` is last: its aggregation lists at most 1,000 values.
PARTITION_FIELDS = ("category", "state", "country", "city")

logger = logging.getLogger(__name__)

_CSRF_RE = re.compile(r'"csrfToken"\s*:\s*"([^"]+)"')
_SITE_PATH_RE = re.compile(r"^/([a-z]{2,6})/([a-z]{2})(?:/|$)")
_PAGE_BASE_URL_RE = re.compile(r'"baseUrl"\s*:\s*"(https?://[^"]+)"')
_DDO_RE = re.compile(r"phApp\.ddo\s*=\s*")
# A job link's site path and posting id: /{country}/{lang}/job/{id}[/{slug}]
_JOB_PATH_RE = re.compile(r"^(/[a-z]{2,6}/[a-z]{2})/job/([^/?#]+)")
# ``raw`` key of the link a listing row gave itself.
_OWN_LINK = "jobUrl"
# Values of a served posting's ``postingStatus`` that say it is closed.
_CLOSED_POSTING_STATUSES = frozenset({"closed", "expired", "filled"})
# Fields a detail read leaves as the caller's job has them.
_IDENTITY_FIELDS = frozenset({"url", "company", "ats_type", "ats_id", "global_id", "uuid"})

# Akamai in front of some sites holds a request whose agent is a bare
# "Mozilla/5.0" until it times out.
_USER_AGENT = "Mozilla/5.0 (compatible; ats-scrapers/1.0)"
# Every page of a Phenom site loads its client from these names.
_PHENOM_PAGE_MARKERS = ("phApp", "phenompeople")
# Imperva Incapsula in front of some sites answers the first requests of a
# session with a challenge page that loads this script, then lets the same
# session through.
_INCAPSULA_MARKER = "/_Incapsula_Resource"
CHALLENGE_ATTEMPTS = 3

_BASE_HEADERS = {
    "User-Agent": _USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

# Phenom's ``jobType`` is freeform per tenant (``"Full Time"``,
# ``"Part Time"``, ``"Regular"``, ``"Other"``, ``"Intern"``…). Map the
# common ones to the canonical employment-type enum.
_EMPLOYMENT_TYPE_PATTERNS = {
    "intern": "INTERN",
    "internship": "INTERN",
    "trainee": "INTERN",
    "co-op": "INTERN",
    "contract": "CONTRACT",
    "contractor": "CONTRACT",
    "freelance": "CONTRACT",
    "fixed-term": "CONTRACT",
    "fixed term": "CONTRACT",
    "temporary": "TEMPORARY",
    "seasonal": "TEMPORARY",
    "casual": "TEMPORARY",
    "part time": "PART_TIME",
    "part-time": "PART_TIME",
    "parttime": "PART_TIME",
    "full time": "FULL_TIME",
    "full-time": "FULL_TIME",
    "fulltime": "FULL_TIME",
    "regular": "FULL_TIME",
    "permanent": "FULL_TIME",
}


@ScraperRegistry.register(ATSType.PHENOM)
class PhenomScraper(BaseScraper):
    """Phenom scraper. ``company_slug`` is the full base URL of the careers
    site (e.g. ``"https://jobs.bell.ca"``). ``locale`` and ``country`` are
    tenant-specific and typically appear in the public URL path.

    The canonical tenant list at ``ats-companies/phenom.csv`` ships the
    correct ``locale``/``country`` per tenant (columns:
    ``url,name,company_code,locale,country``). For brand-new tenants the
    default ``"en_us"``/``"us"`` works for the majority of US sites."""

    ats = ATSType.PHENOM

    def __init__(
        self,
        company_slug: str,
        *,
        timeout: float = 30.0,
        locale: str = "en_us",
        country: str = "us",
        include_descriptions: bool = True,
        proxy: str | None = None,
    ) -> None:
        super().__init__(
            company_slug,
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=proxy,
        )
        if not company_slug.startswith(("http://", "https://")):
            raise ScraperError(
                f"Phenom slug must be a full URL (e.g. https://jobs.bell.ca), "
                f"got {company_slug!r}"
            )
        self.base_url = company_slug.rstrip("/")
        self._resolved_site_path: str | None = None
        self.locale = locale
        self.country = country
        host = urlparse(self.base_url).hostname or company_slug
        self.company_name = host
        # Listing teasers of the jobs listed without their full text, by job
        # id: what a job keeps when its posting cannot be read.
        self._teasers: dict[str, str] = {}
        self._refusals = 0
        # The CSRF token and cookies the last search page gave, which the
        # posting widget is asked with.
        self._session: tuple[str | None, dict[str, str]] | None = None

    async def afetch(self) -> list[Job]:
        async with self.make_fetcher(missing_host_not_found=True) as fetch:
            csrf = await self._init_session(fetch)
            self._refusals = 0
            jobs: dict[str, Job] = {}
            sem = asyncio.Semaphore(MAX_CONCURRENCY)
            total = await self._collect(fetch, csrf, {}, sem, jobs)
            if total and len(jobs) < total:
                logger.warning(
                    "Phenom (%s) announced %d jobs, collected %d",
                    self.base_url, total, len(jobs),
                )
            if self.include_descriptions:
                await asyncio.gather(*(
                    self._fill_description(fetch, csrf, sem, job)
                    for job in jobs.values()
                    if not job.description
                ))
            return list(jobs.values())

    def get_description(self, job: Job) -> str | None:
        if job.description:
            return job.description
        if self._refusals >= MAX_POSTING_REFUSALS:
            return self._teasers.get(job.ats_id)

        async def run() -> str | None:
            async with self.make_fetcher() as fetch:
                if self._session is None:
                    csrf = await self._init_session(fetch)
                else:
                    csrf, cookies = self._session
                    fetch.cookies.update(cookies)
                return await self._description(fetch, csrf, job)

        try:
            return self._run_sync(run())
        except ScraperError as exc:
            # The search page that opens a session could not be read.
            self._refusals += 1
            logger.warning("Phenom (%s) session could not be opened: %s", self.base_url, exc)
            return self._teasers.get(job.ats_id)

    def get_details(self, job: Job) -> Job:
        """Read ``job``'s page and return a filled copy: title, location,
        category, dates and the full description. Never mutates ``job``.

        Raises :class:`PostingClosedError` when the posting's own status
        says it is closed, or when its page answers 410 with no job (a
        removed posting), and :class:`DetailFetchError` when the answer is
        not the posting otherwise.
        """
        read, posting = self._read_page(job)
        updates = {
            name: value
            for name in type(read).model_fields
            if name not in _IDENTITY_FIELDS and (value := getattr(read, name)) is not None
        }
        if read.posted_at is None and job.posted_at == _parse_iso(posting.get("postedDate")):
            updates["posted_at"] = None
        if job.raw and read.raw:
            updates["raw"] = {**job.raw, **read.raw}
        return job.model_copy(deep=True, update=updates)

    def _read_page(self, job: Job) -> tuple[Job, dict[str, Any]]:
        """The posting of ``job``'s page, parsed as a listing row, and as the
        page gives it. One GET, no retry."""
        # A removed posting's page answers 410 with no job in its data
        # (``phApp.ddo.jobDetail`` with ``hits: 0``). A live posting asked for
        # under a /{country}/{lang} it is not published in answers the same,
        # so the path comes from the job's link, and such a page is a closed
        # posting only at the link the listing row gave itself (``raw``): a
        # link built from the scraper's site path proves nothing. The "job has
        # been filled" notice is in the markup of every job page, live ones
        # included.
        path = urlparse(str(job.url)).path
        match = _JOB_PATH_RE.match(path)
        job_id = (unquote(match.group(2)) if match else "") or job.ats_id or ""
        if not job_id:
            raise DetailFetchError(
                f"Phenom job has no posting id: {job.url}", status_code=None, url=str(job.url)
            )
        site_path = match.group(1) if match else self._site_path()
        url = f"{self.base_url}{site_path}/job/{quote(job_id, safe='')}"
        try:
            response = self._detail_get(url)
        except httpx.HTTPError as exc:
            raise transport_error("Phenom", url, exc) from exc
        if response.status_code != 200:
            if response.status_code == 410 and match is not None and _no_job(response.text):
                if _own_link_is(job, site_path, job_id):
                    raise PostingClosedError(
                        f"Phenom posting {url} is removed: its page answers 410 with no job"
                    )
                if str(response.url) == url:
                    # Under a link the scraper built, this page can be a live posting
                    # published elsewhere: the caller weighs it with other evidence.
                    raise response_error(
                        "Phenom", url, response, reason="410 with no job", error_code=NO_JOB
                    )
            raise response_error("Phenom", url, response)
        posting = _posting_of(_page_job_detail(response.text), job_id)
        # The posting's own status says it is closed, with or without its title.
        status = (posting or {}).get("postingStatus")
        if isinstance(status, str) and status.strip().lower() in _CLOSED_POSTING_STATUSES:
            raise PostingClosedError(f"Phenom posting {url} has status {status}")
        try:
            read = self._parse_job(posting) if posting is not None and _titled(posting) else None
        except (AttributeError, TypeError, ValueError) as exc:  # ValidationError included
            raise response_error("Phenom", url, response, reason="a malformed posting") from exc
        if posting is None or read is None:
            if _INCAPSULA_MARKER in response.text:
                reason = "an Imperva Incapsula bot challenge"
            else:
                moved = f" at {response.url}" if str(response.url) != url else ""
                reason = f"a page without the posting{moved}"
            raise response_error("Phenom", url, response, reason=reason)
        if read.description is None:
            read.description = _clean_description(posting.get("descriptionTeaser"))
        return read, posting

    def _detail_get(self, url: str) -> httpx.Response:
        return detail_request(self, url, headers=_BASE_HEADERS)

    async def _fill_description(
        self,
        fetch: Fetcher,
        csrf: str | None,
        sem: asyncio.Semaphore,
        job: Job,
    ) -> None:
        async with sem:
            job.description = await self._description(fetch, csrf, job)

    async def _description(
        self,
        fetch: Fetcher,
        csrf: str | None,
        job: Job,
    ) -> str | None:
        """The posting's full text, or its listing teaser when it cannot be read."""
        if self._refusals < MAX_POSTING_REFUSALS:
            try:
                description = await self._posting_description(fetch, csrf, job.ats_id)
            except (ScraperError, ValueError) as exc:
                description = None
                logger.warning("Phenom posting %s could not be read: %s", job.url, exc)
            if description:
                self._refusals = 0
                return description
            self._refusals += 1
        return self._teasers.get(job.ats_id)

    async def _posting_description(
        self,
        fetch: Fetcher,
        csrf: str | None,
        job_id: str,
    ) -> str | None:
        """The full text of one posting, from the job page's own widget."""
        payload = {
            "lang": self.locale,
            "deviceType": "desktop",
            "country": self.country,
            "pageName": "job",
            "ddoKey": "jobDetail",
            "jobId": job_id,
        }
        headers = {
            "Content-Type": "application/json",
            "Accept": "*/*",
            "Origin": self.base_url,
            "Referer": self._job_url(job_id),
            "User-Agent": _USER_AGENT,
        }
        if csrf:
            headers["x-csrf-token"] = csrf
        response = await fetch.request(
            "POST", f"{self.base_url}/widgets", json=payload, headers=headers
        )
        body = response.json()
        posting = _posting_of(body.get("jobDetail") if isinstance(body, dict) else None, job_id)
        return _clean_description(posting.get("description")) if posting is not None else None

    async def _collect(
        self,
        fetch: Fetcher,
        csrf: str | None,
        selected: dict[str, list[str]],
        sem: asyncio.Semaphore,
        jobs: dict[str, Job],
    ) -> int | None:
        """Read every job matching ``selected`` into ``jobs``; return the
        announced count."""
        async with sem:
            first = await self._search(fetch, csrf, start=0, selected=selected)
        self._add_jobs(first, jobs)
        total = self._extract_total(first)
        first_page = len(self._extract_jobs(first))
        if not total or total <= first_page:
            return total

        if total > RESULT_WINDOW:
            split = _partition(first, selected, total)
            if split is not None:
                field, values = split
                await asyncio.gather(*(
                    self._collect(fetch, csrf, {**selected, field: [value]}, sem, jobs)
                    for value in values
                ))
                return total

        async def page(offset: int) -> None:
            async with sem:
                payload = await self._search(
                    fetch, csrf, start=offset, selected=selected
                )
            self._add_jobs(payload, jobs)

        await asyncio.gather(*(
            page(offset)
            for offset in range(first_page, min(total, RESULT_WINDOW), PAGE_SIZE)
        ))
        return total

    def _add_jobs(self, payload: dict[str, Any], jobs: dict[str, Job]) -> None:
        for item in self._extract_jobs(payload):
            job = self._parse_job(item)
            if job is not None and job.ats_id not in jobs:
                jobs[job.ats_id] = job

    # --- session / csrf -------------------------------------------------

    async def _init_session(self, fetch: Fetcher) -> str | None:
        """Seed cookies + extract CSRF token. The POST /widgets endpoint
        requires both — without them it returns 403.

        The Fetcher's persistent httpx client keeps the seeded cookies and
        replays them on the subsequent POSTs automatically; we only reach
        into its cookie jar to read the CSRF token's *value* for the
        ``x-csrf-token`` header."""
        search_url = self._search_results_url()
        response = await fetch.request("GET", search_url, headers=_BASE_HEADERS)
        if _left_phenom(search_url, response.url, response.text):
            raise CompanyNotFoundError(
                f"Phenom site {self.base_url} redirects to {response.url}"
            )
        self._resolved_site_path = _site_path_of(response.text, self.base_url)
        # Cookie-based csrf is the canonical path; some tenants only embed
        # the token in the page HTML.
        token = next(
            (cookie.value for cookie in fetch.cookies.jar if "csrf" in cookie.name.lower()),
            None,
        )
        if token is None:
            match = _CSRF_RE.search(response.text)
            token = match.group(1) if match else None
        self._session = (token, {cookie.name: cookie.value for cookie in fetch.cookies.jar})
        return token

    def _search_results_url(self) -> str:
        # `lang.split("_")[0]` → "en" from "en_ca" — Phenom URLs use the
        # bare language, not the locale.
        lang = self.locale.split("_", 1)[0]
        return f"{self.base_url}/{self.country}/{lang}/search-results"

    # --- search request -------------------------------------------------

    async def _search(
        self,
        fetch: Fetcher,
        csrf: str | None,
        *,
        start: int,
        selected: dict[str, list[str]] | None = None,
    ) -> dict[str, Any]:
        payload = {
            "lang": self.locale,
            "deviceType": "desktop",
            "country": self.country,
            "pageName": "search-results",
            "ddoKey": "refineSearch",
            "sortBy": "",
            "subsearch": "",
            "from": start,
            "jobs": True,
            "counts": True,
            "all_fields": [
                "category", "jobFamilies", "country", "state", "city",
                "experienceLevel",
            ],
            "size": PAGE_SIZE,
            "clearAll": False,
            "jdsource": "facets",
            "isSliderEnable": False,
            "pageId": "page20",
            "siteType": "external",
            "keywords": "",
            "global": True,
            "selected_fields": selected or {},
            "locationData": {},
        }
        headers = {
            "Content-Type": "application/json",
            "Accept": "*/*",
            "Origin": self.base_url,
            "Referer": self._search_results_url(),
            "User-Agent": _USER_AGENT,
        }
        if csrf:
            headers["x-csrf-token"] = csrf

        for _ in range(CHALLENGE_ATTEMPTS):
            response = await fetch.request(
                "POST",
                f"{self.base_url}/widgets",
                json=payload,
                headers=headers,
            )
            try:
                return response.json()
            except ValueError as exc:
                if _INCAPSULA_MARKER not in response.text:
                    raise ScraperError(
                        f"Phenom returned malformed JSON for {self.base_url}: {exc}"
                    ) from exc
        raise ScraperError(
            f"Phenom ({self.base_url}) answered the search with an Imperva "
            f"Incapsula bot challenge {CHALLENGE_ATTEMPTS} times"
        )

    # --- extraction ----------------------------------------------------

    def _extract_jobs(self, payload: dict[str, Any]) -> list[dict[str, Any]]:
        """Phenom's response shape varies — check the known paths in order
        of likelihood."""
        rs = payload.get("refineSearch") or {}
        if isinstance(rs, dict):
            data = rs.get("data") or {}
            if isinstance(data.get("jobs"), list):
                return data["jobs"]
            if isinstance(rs.get("jobs"), list):
                return rs["jobs"]
            if isinstance(rs.get("hits"), list):
                return rs["hits"]
        if isinstance(payload.get("jobs"), list):
            return payload["jobs"]
        return []

    def _extract_total(self, payload: dict[str, Any]) -> int | None:
        rs = payload.get("refineSearch") or {}
        if not isinstance(rs, dict):
            return None
        for path in (
            ("totalHits",),
            ("data", "totalHits"),
            ("hitsCount",),
        ):
            value: Any = rs
            for key in path:
                value = value.get(key) if isinstance(value, dict) else None
                if value is None:
                    break
            if isinstance(value, int):
                return value
        return None

    def _job_url(self, ats_id: str) -> str:
        """Job page link, under the site's ``/{country}/{lang}`` path."""
        return f"{self.base_url}{self._site_path()}/job/{ats_id}"

    def _site_path(self) -> str:
        if self._resolved_site_path:
            return self._resolved_site_path
        return f"/{self.country}/{self.locale.split('_', 1)[0]}"

    def _parse_job(self, item: dict[str, Any]) -> Job | None:
        ats_id = str(item.get("jobId") or item.get("id") or "")
        if not ats_id:
            return None
        title = (
            item.get("title")
            or item.get("jobTitle")
            or "Untitled"
        )
        url = item.get("jobUrl") or item.get("url")
        raw: dict[str, Any] = {}
        if not url or not isinstance(url, str):
            url = self._job_url(ats_id)
        else:
            # The row's own link: only there does a removed posting's page
            # prove it closed (``get_details``).
            raw[_OWN_LINK] = url
            if not url.startswith(("http://", "https://")):
                url = f"{self.base_url}{url if url.startswith('/') else '/' + url}"

        for k in ("category", "subCategory", "businessUnit",
                  "jobType", "jobFamily", "remoteType",
                  "jobSeqNo", "internalCategoryName"):
            v = item.get(k)
            if v:
                raw[k] = v

        # ``remoteType`` is the structured signal when present;
        # ``jobType`` sometimes carries "remote"/"hybrid" prefixes.
        is_remote: bool | None = None
        for source in (item.get("remoteType"), item.get("jobType"), item.get("locationType")):
            if isinstance(source, str):
                norm = source.strip().lower()
                if not norm:
                    continue
                if "remote" in norm or "wfh" in norm or "work from home" in norm:
                    is_remote = True
                    break
                if norm in ("onsite", "on-site", "in-office", "in office", "office"):
                    is_remote = False

        # Map ``jobType`` to the canonical ``employment_type`` enum;
        # keep the original label in ``commitment`` for display.
        commitment = (
            item.get("jobType") if isinstance(item.get("jobType"), str) else None
        )
        employment_type: str | None = None
        if commitment:
            norm = commitment.strip().lower()
            for needle, mapped in _EMPLOYMENT_TYPE_PATTERNS.items():
                if needle in norm:
                    employment_type = mapped
                    break

        description = _clean_description(item.get("description"))
        if description is None:
            teaser = _clean_description(item.get("descriptionTeaser"))
            if teaser:
                self._teasers[ats_id] = teaser

        return Job(
            url=url,
            title=title,
            company=self.company_name,
            ats_type=ATSType.PHENOM,
            ats_id=ats_id,
            location=_format_location(item),
            is_remote=is_remote,
            department=item.get("department") or item.get("category"),
            employment_type=employment_type,
            engagement_type=engagement_from_label(commitment),
            commitment=commitment,
            requisition_id=str(item.get("jobSeqNo")) if item.get("jobSeqNo") else None,
            description=description,
            posted_at=_posting_date(item),
            fetched_at=datetime.now(UTC),
            raw=raw or None,
        )


def _partition(
    payload: dict[str, Any],
    selected: dict[str, list[str]],
    total: int,
) -> tuple[str, list[str]] | None:
    """The first facet whose values split ``payload``'s search, if any.

    A facet qualifies only when its counts add up to the whole search, so no
    job falls outside every part. Values combine with AND across facets.
    """
    rs = payload.get("refineSearch")
    data = rs.get("data") if isinstance(rs, dict) else None
    aggregations = data.get("aggregations") if isinstance(data, dict) else None
    counts: dict[str, dict[str, Any]] = {}
    for aggregation in aggregations if isinstance(aggregations, list) else []:
        if isinstance(aggregation, dict) and isinstance(aggregation.get("value"), dict):
            counts[str(aggregation.get("field"))] = aggregation["value"]
    for field in PARTITION_FIELDS:
        values = counts.get(field) or {}
        if field in selected or len(values) < 2:
            continue
        covered = sum(n for n in values.values() if isinstance(n, int))
        if covered >= total:
            return field, list(values)
    return None


def _format_location(item: dict[str, Any]) -> str | None:
    """Compose 'City, State, Country' from Phenom's split fields."""
    parts: list[str] = []
    for key in ("city", "state", "country"):
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            parts.append(value.strip())
    if parts:
        return ", ".join(parts)
    direct = item.get("location") or item.get("cityState") or item.get("cityStateCountry")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    return None


def _page_job_detail(page: str) -> object:
    """The ``jobDetail`` block a job page embeds in ``phApp.ddo``."""
    match = _DDO_RE.search(page)
    if match is None:
        return None
    try:
        ddo, _ = json.JSONDecoder().raw_decode(page, match.end())
    except ValueError:
        return None
    return ddo.get("jobDetail") if isinstance(ddo, dict) else None


def _own_link_is(job: Job, site_path: str, job_id: str) -> bool:
    """Whether the listing row's own link (``raw``) is the page at
    ``site_path`` for ``job_id``."""
    own = (job.raw or {}).get(_OWN_LINK)
    match = _JOB_PATH_RE.match(urlparse(own).path) if isinstance(own, str) else None
    return match is not None and match.group(1) == site_path and unquote(match.group(2)) == job_id


def _no_job(page: str) -> bool:
    """Whether a job page's ``jobDetail`` found no job (``hits: 0``)."""
    detail = _page_job_detail(page)
    return (
        isinstance(detail, dict)
        and detail.get("hits") == 0
        and not (detail.get("data") or {}).get("job")
    )


def _titled(posting: dict[str, Any] | None) -> bool:
    """Whether a served posting names itself: a posting is live only when
    its own answer gives its title."""
    title = (posting or {}).get("title") or (posting or {}).get("jobTitle")
    return isinstance(title, str) and bool(title.strip())


def _posting_of(detail: object, job_id: str) -> dict[str, Any] | None:
    """The job a ``jobDetail`` block holds, when it is ``job_id``'s."""
    data = detail.get("data") if isinstance(detail, dict) else None
    posting = data.get("job") if isinstance(data, dict) else None
    if not isinstance(posting, dict) or str(posting.get("jobId") or "") != job_id:
        return None
    return posting


def _clean_description(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = html.unescape(re.sub(r"<[^>]+>", " ", value))
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned:
        return None
    return cleaned[:25_000]


def _posting_date(item: dict[str, Any]) -> datetime | None:
    created = _parse_iso(item.get("dateCreated") or item.get("createdAt"))
    if not item.get("postedDate"):
        return created
    posted = _parse_iso(item["postedDate"])
    if posted is None or created is None:
        return posted
    delay = _utc(created) - _utc(posted)
    return posted if delay <= MAX_ARRIVAL_DELAY else None


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _parse_iso(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _left_phenom(requested: str, answered: str | None, page: str) -> bool:
    """Whether the search page redirected to a page that is not Phenom's.

    A live site may redirect to another of its own pages, and a bot wall
    or a country block answers without redirecting.
    """
    if not answered:
        return False
    before, after = urlparse(requested), urlparse(answered)
    redirected = (before.hostname, before.path) != (after.hostname, after.path)
    return redirected and not any(
        marker in page for marker in _PHENOM_PAGE_MARKERS
    )


def _site_path_of(page: str, base_url: str) -> str | None:
    """``/{country}/{lang}`` the site says it lives under, if the page tells."""
    host = urlparse(base_url).hostname
    for candidate in _PAGE_BASE_URL_RE.findall(page):
        parsed = urlparse(candidate)
        match = _SITE_PATH_RE.match(parsed.path)
        if parsed.hostname == host and match:
            return f"/{match.group(1)}/{match.group(2)}"
    return None
