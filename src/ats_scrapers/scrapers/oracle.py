"""Oracle HCM Cloud scraper.

⚠️  EXPERIMENTAL — the Oracle Recruiting Cloud REST API wraps job results in
a `requisitionList` envelope whose exact path varies per tenant. Title,
location, and posted-date field names also differ across versions. The basic
flow below works for many tenants but not all. For production-grade
reliability, fall back to the legacy `oracle/main.py` until 0.2.0.

Oracle Recruiting Cloud sites live at:
    https://{subdomain}.fa.{region}.oraclecloud.com/hcmUI/CandidateExperience/...

The unauthenticated REST endpoint:
    GET {base}/hcmRestApi/resources/latest/recruitingCEJobRequisitions
        ?onlyData=true&limit=200&offset=0&finder=findReqs;siteNumber={site}

The companion detail endpoint
``/recruitingCEJobRequisitionDetails?finder=ById;Id={id}`` exposes the
full job description (``ExternalDescriptionStr``) plus the qualifications
and responsibilities sections. A posting without any of those shows only
the employer's sections (``CorporateDescriptionStr``,
``OrganizationDescriptionStr``), which then stand in. Detail enrichment in
a full read is best-effort so published rows carry descriptions when Oracle
exposes them. ``get_description`` reads one posting's detail through a
connection it keeps, and raises when the detail cannot be read.
``get_details`` reads it once on the same connection, to fill a job or
tell that its posting is closed.

Pass the full base URL (and optionally a site number) as the slug.
"""

from __future__ import annotations

import asyncio
import logging
import re
import threading
import time
import weakref
from datetime import UTC, datetime
from typing import TYPE_CHECKING, ClassVar
from urllib.parse import urlparse

import httpx

from ats_scrapers.exceptions import DetailFetchError, PostingClosedError, ScraperError
from ats_scrapers.fetch import (
    borrowed_transport,
    client_options,
    proxy_url_from_env,
    retry_after_wait,
)
from ats_scrapers.models import ATSType, Job, JobLocation, WorkplaceType
from ats_scrapers.scrapers._details import response_error, transport_error
from ats_scrapers.scrapers._engagement import engagement_from_label
from ats_scrapers.scrapers._job_places import job_location
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from typing import Any

    from ats_scrapers.fetch import Fetcher, FetchResponse

PAGE_LIMIT = 200
# A page past this many rows comes back empty while TotalJobsCount still
# counts every job.
RESULT_WINDOW = 10_000
# ``postingDatesFacet`` ids: 30 is "less than 30 days", 31 "greater than 30
# days". Together they hold every job once.
POSTING_DATE_PARTS = ("30", "31")
# Listing requests a site past the result window sends at once, while its
# parts are read.
LISTING_CONCURRENCY = 4
SITE_RE = re.compile(r"site_number=([^&]+)")
SITE_PATH_RE = re.compile(r"/sites/([^/?#]+)")
DEFAULT_SITE = "CX_1"
DETAIL_CONCURRENCY = 8
DETAIL_ATTEMPTS = 3
# A detail read holds a thread of the caller while it waits.
DETAIL_MAX_DELAY = 30.0
_RETRYABLE_STATUSES = frozenset({408, 429}) | frozenset(range(500, 600))
# Each requisition's places past the primary are a child the request expands.
# A client error other than a block or a rate limit is answered by sending the
# request again without it; only Oracle's refusal of the expand itself keeps
# the tenant's later requests without it.
LISTING_EXPAND = "requisitionList.secondaryLocations"
LISTING_PLAIN = "requisitionList"
_REFUSED_STATUSES = frozenset(range(400, 500)) - {403, 406, 408, 429}
_EXPAND_REFUSED_RE = re.compile(r"parameter expand with value .* is not valid", re.IGNORECASE)

_TAG_RE = re.compile(r"<[^>]+>")

logger = logging.getLogger(__name__)

# ``WorkplaceTypeCode`` is a stable code; the ``WorkplaceType`` label is
# translated. A requisition without a code states no arrangement, although
# the site's facet counts it as on-site.
_WORKPLACE_BY_CODE: dict[str, WorkplaceType] = {
    "ORA_ON_SITE": "onsite",
    "ORA_ONSITE": "onsite",
    "ORA_HYBRID": "hybrid",
    "ORA_REMOTE": "remote",
    "ORA_FULL_TIME_REMOTE": "remote",
}
_REMOTE_BY_WORKPLACE = {"onsite": False, "remote": True}

# WorkerType / JobType / JobSchedule labels → canonical employment-type
# enum. Oracle tenants pick from a freeform-ish vocabulary; match against
# the most common terms.
_EMPLOYMENT_TYPE_PATTERNS = {
    "intern": "INTERN",
    "internship": "INTERN",
    "co-op": "INTERN",
    "temporary": "TEMPORARY",
    "seasonal": "TEMPORARY",
    "contractor": "CONTRACT",
    "contract": "CONTRACT",
    "fixed-term": "CONTRACT",
    "fixed term": "CONTRACT",
    "part-time": "PART_TIME",
    "part time": "PART_TIME",
    "parttime": "PART_TIME",
    "full-time": "FULL_TIME",
    "full time": "FULL_TIME",
    "fulltime": "FULL_TIME",
    "regular": "FULL_TIME",
    "permanent": "FULL_TIME",
}


def _normalize_oracle_target(raw_url: str) -> tuple[str, str]:
    """Return ``(host_root, site_number)`` for Oracle careers URLs.

    The tenant CSV stores public CandidateExperience URLs such as
    ``https://host/hcmUI/CandidateExperience/en/sites/CX_1``. Oracle's REST API
    lives at the host root, while the site number belongs in the finder string.
    Keep supporting the older ``https://host?site_number=CX_...`` form too.
    """
    match = SITE_RE.search(raw_url)
    site = match.group(1) if match else DEFAULT_SITE
    parsed = urlparse(raw_url)
    if parsed.scheme and parsed.netloc:
        path_site = SITE_PATH_RE.search(parsed.path)
        if not match and path_site:
            site = path_site.group(1)
        return f"{parsed.scheme}://{parsed.netloc}".rstrip("/"), site
    return raw_url.split("?", 1)[0].rstrip("/"), site


@ScraperRegistry.register(ATSType.ORACLE)
class OracleScraper(BaseScraper):
    """Oracle scraper — `company_slug` is the full careers URL.

    Optionally append `?site_number=CX_xxxxx` to the URL to target a specific
    Oracle careers site within the tenant.
    """

    ats = ATSType.ORACLE

    default_headers: ClassVar[dict[str, str]] = {"Accept": "application/json"}

    def __init__(
        self,
        company_slug: str,
        *,
        company_name: str | None = None,
        timeout: float = 30.0,
        include_descriptions: bool = True,
        proxy: str | None = None,
    ) -> None:
        super().__init__(
            company_slug,
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=proxy,
        )
        self.company_name = company_name
        # Detail clients by route, ``None`` the scraper's own.
        self._detail_clients: dict[str | None, httpx.Client] = {}
        self._detail_finalizers: list[weakref.finalize[[], OracleScraper]] = []
        # The route detail reads go through: an index of ``_detail_routes()``.
        self._detail_route = 0
        self._detail_lock = threading.Lock()
        self._listing_gate = asyncio.Semaphore(LISTING_CONCURRENCY)
        self._listing_expand = LISTING_EXPAND
        # Hosts whose detail answers only without the places.
        self._plain_detail_hosts: set[str] = set()

    def get_details(self, job: Job) -> Job:
        """Read the posting's detail once and return a filled copy of ``job``:
        title, location, dates, employment fields, description and ``raw``.

        Raises :class:`PostingClosedError` when Oracle no longer posts the
        requisition and :class:`DetailFetchError` when the detail cannot be
        read. No retry; never mutates ``job``.
        """
        base, site = self._detail_tenant(job)
        source_id = _oracle_source_id(job)
        if not source_id:
            raise DetailFetchError(
                "Oracle job has no requisition id", status_code=None, url=str(job.url)
            )
        places = base not in self._plain_detail_hosts
        url = _detail_request_url(base, source_id, places=places)
        response = self._request_detail(url)
        if places and response.status_code in _REFUSED_STATUSES:
            if _EXPAND_REFUSED_RE.search(response.text):
                logger.warning(
                    "Oracle (%s) refused the detail's places (%d): read without them",
                    base, response.status_code,
                )
                self._plain_detail_hosts.add(base)
            places = False
            url = _detail_request_url(base, source_id)
            response = self._request_detail(url)
        detail = _detail_answer(url, response)
        if detail is None:
            # A requisition no longer posted answers 200 with an empty
            # ``items`` list, not 404. The ById finder ignores the site
            # number and the language, so a live posting of the tenant always
            # comes back.
            raise PostingClosedError(f"Oracle no longer posts requisition {source_id}: {url}")
        title = detail.get("Title")
        if str(detail.get("Id") or "") != source_id or not (
            isinstance(title, str) and title.strip()
        ):
            # A requisition is live only when its own record names it: its id and title.
            raise response_error("Oracle", url, response, reason="a record that does not name it")
        if _is_unposted(detail):
            raise PostingClosedError(f"Oracle no longer posts requisition {source_id}: {url}")
        try:
            read = self._parse_job(_as_listing(detail), base, site)
            # A known text wins over the record's summary; the record's own
            # sections still replace it, and the employer's boilerplate fills
            # in only when no posting text is known.
            read.description = job.description or read.description
            _apply_detail(read, detail)
        except (AttributeError, TypeError, ValueError) as exc:  # ValidationError included
            raise response_error("Oracle", url, response, reason="a malformed record") from exc
        filled = job.model_copy(deep=True)
        for name in type(job).model_fields:
            value = getattr(read, name)
            if name in _CALLER_FIELDS or value is None or value == "":
                continue
            if not places and name in _PLACE_FIELDS and getattr(job, name) not in (None, ""):
                # A read without the places names the primary only.
                continue
            setattr(filled, name, value)
        filled.raw = {**(job.raw or {}), **(read.raw or {})}
        if deadline := _parse_iso(detail.get("ExternalPostedEndDate")):
            filled.application_deadline = deadline
        return filled

    def get_description(self, job: Job) -> str | None:
        """Read the posting's detail: its text, and the fields only the
        detail carries.

        Returns ``None`` for a posting without text or no longer posted, and
        raises :class:`ScraperError` when the detail cannot be read.
        """
        if job.description:
            return job.description
        base, _site = _normalize_oracle_target(self.company_slug)
        source_id = _oracle_source_id(job)
        if not source_id or not base.startswith(("http://", "https://")):
            return None
        detail = self._read_detail(_detail_request_url(base, source_id))
        copy = job.model_copy()
        if detail is not None:
            _apply_detail(copy, detail)
        self._adopt_detail(job, copy)
        return copy.description

    def close(self) -> None:
        """Release the connections ``get_description`` keeps open."""
        with self._detail_lock:
            finalizers, self._detail_finalizers = self._detail_finalizers, []
            self._detail_clients = {}
        for finalizer in finalizers:
            finalizer()

    def _detail_tenant(self, job: Job) -> tuple[str, str]:
        """``(host root, site)`` of the tenant ``job`` is read from: the
        slug's, else the job URL's."""
        base, site = _normalize_oracle_target(self.company_slug)
        if not base.startswith(("http://", "https://")):
            base, site = _normalize_oracle_target(str(job.url))
        host, sep, _ = (job.ats_id or "").rpartition(":")
        if sep and host and host.casefold() != (urlparse(base).hostname or "").casefold():
            # Another tenant answers this id with an empty list, which reads as closed.
            raise DetailFetchError(
                f"Oracle job {job.ats_id} is not on the tenant {base}",
                status_code=None,
                url=str(job.url),
            )
        return base, site

    def _read_detail(self, url: str) -> dict[str, Any] | None:
        """The detail's record. A refused or failed read goes again at once
        through the next route, and later reads stay there; with no other
        route, after a backoff."""
        failure = ""
        delay = 0.0
        for attempt in range(1, DETAIL_ATTEMPTS + 1):
            if delay:
                time.sleep(delay)
            delay = min(1.5 * 2 ** (attempt - 1), DETAIL_MAX_DELAY)
            route = self._detail_route
            try:
                response = self._request_detail(url, route)
            except DetailFetchError as exc:
                if not isinstance(exc.__cause__, httpx.TransportError):
                    raise
                failure = type(exc.__cause__).__name__
                if attempt < DETAIL_ATTEMPTS and self._move_detail_on(route, f"{url} failed: {failure}"):
                    delay = 0.0
                continue
            if response.status_code in _RETRYABLE_STATUSES:
                failure = str(response.status_code)
                if attempt == DETAIL_ATTEMPTS:
                    continue
                if self._move_detail_on(route, f"{url} returned {failure}"):
                    delay = 0.0
                else:
                    delay = min(
                        retry_after_wait(
                            response.headers, delay, f"Oracle answered {failure} for the detail {url}"
                        ),
                        DETAIL_MAX_DELAY,
                    )
                continue
            return _detail_answer(url, response)
        raise ScraperError(
            f"Oracle could not give the detail {url} in "
            f"{DETAIL_ATTEMPTS} attempts (last: {failure})"
        )

    def _request_detail(self, url: str, route: int | None = None) -> httpx.Response:
        """GET one detail on the kept connection of ``route``, by default the
        one detail reads go through. Raises :class:`DetailFetchError` when no
        answer came."""
        try:
            return self._detail_client(self._detail_route if route is None else route).get(url)
        except httpx.TransportError as exc:
            raise transport_error("Oracle", url, exc) from exc
        except httpx.HTTPError as exc:
            # A body that cannot be decoded, a redirect loop: not transient.
            raise DetailFetchError(
                f"Oracle could not read the detail {url}: {type(exc).__name__}: {exc}",
                status_code=None,
                url=url,
            ) from exc

    def _detail_routes(self) -> list[str | None]:
        """``None`` for the scraper's own route, then the other addresses of
        ``retry_routes``. A transport carries every detail alone."""
        if self.transport is not None:
            return [None]
        # ``""`` stays beside a ``None`` proxy: the environment may name one.
        return [
            None,
            *(route for route in dict.fromkeys(self.retry_routes or ()) if route != self.proxy),
        ]

    def _move_detail_on(self, route: int, failure: str) -> bool:
        """Move detail reads past ``route`` unless a read that failed there
        already did; whether there is another route."""
        with self._detail_lock:
            count = len(self._detail_routes())
            if count < 2:
                return False
            if self._detail_route == route:
                self._detail_route = (route + 1) % count
                logger.info("Oracle: %s, sent again through another address", failure)
            return True

    def _detail_client(self, route: int = 0) -> httpx.Client:
        """The client of ``route`` that ``get_description`` reads with, kept
        open between calls: a new one per posting costs more CPU than the
        request itself."""
        with self._detail_lock:
            routes = self._detail_routes()
            address = routes[route % len(routes)]
            client = self._detail_clients.get(address)
            if client is None:
                if self.transport is not None:
                    if not isinstance(self.transport, httpx.BaseTransport):
                        raise TypeError(
                            "get_description sends synchronous requests: the "
                            "transport must also be an httpx.BaseTransport"
                        )
                    client = httpx.Client(
                        timeout=self.timeout,
                        follow_redirects=True,
                        headers=type(self).default_headers,
                        transport=borrowed_transport(self.transport),
                    )
                else:
                    proxy = (
                        address if address is not None
                        else self.proxy if self.proxy is not None
                        else proxy_url_from_env()
                    )
                    client = httpx.Client(
                        timeout=self.timeout,
                        follow_redirects=True,
                        headers=type(self).default_headers,
                        **client_options(proxy, sync=True),
                    )
                self._detail_finalizers.append(weakref.finalize(self, client.close))
                self._detail_clients[address] = client
            return client

    async def afetch(self) -> list[Job]:
        base, site = _normalize_oracle_target(self.company_slug)
        if not base.startswith(("http://", "https://")):
            raise ScraperError(
                f"Oracle slug must be a full URL (https://...oraclecloud.com), got {base!r}"
            )
        api = f"{base}/hcmRestApi/resources/latest/recruitingCEJobRequisitions"

        jobs: dict[str, Job] = {}
        # Made in the loop that reads: a semaphore keeps the first loop it waits in.
        self._listing_gate = asyncio.Semaphore(LISTING_CONCURRENCY)
        self._listing_expand = LISTING_EXPAND
        async with self.make_fetcher(missing_host_not_found=True) as fetch:
            total = await self._collect(fetch, api, base, site, jobs)
            if isinstance(total, int) and len(jobs) < total:
                logger.warning(
                    "Oracle (%s, site %s) announced %d jobs, collected %d",
                    base, site, total, len(jobs),
                )
            all_jobs = list(jobs.values())

            if self.include_descriptions and all_jobs:
                sem = asyncio.Semaphore(DETAIL_CONCURRENCY)
                detail_url = _detail_url(base)
                await asyncio.gather(*(
                    self._enrich_detail(fetch, sem, detail_url, j)
                    for j in all_jobs
                ))
        return all_jobs

    async def _collect(
        self,
        fetch: Fetcher,
        api: str,
        base: str,
        site: str,
        jobs: dict[str, Job],
        facets: tuple[str, ...] = (),
        location: str | None = None,
    ) -> int | None:
        """Read every listing matching ``facets`` into ``jobs``; return the
        announced count.

        Past the result window a query is read in parts: by posting date,
        then by the locations one level below ``location`` (country, then
        region, then city) that the postings read so far name."""
        first = await self._fetch_page(fetch, api, site, offset=0, facets=facets)
        items, total = _unwrap(first)
        self._add_jobs(items, base, site, jobs)
        if not isinstance(total, int) or total <= len(items):
            return total
        if total > RESULT_WINDOW and not facets:
            for part in POSTING_DATE_PARTS:
                await self._collect(
                    fetch, api, base, site, jobs,
                    facets=(f"selectedPostingDatesFacet={part}",),
                )
            return total
        places = _primary_locations(items)
        # Use `len(items)` as the actual page size (Oracle may return less
        # than the requested limit on the first page, e.g. 198 instead of 200).
        page_size = max(len(items), 1)
        for offset in range(page_size, min(total, RESULT_WINDOW), page_size):
            payload = await self._fetch_page(
                fetch, api, site, offset=offset, facets=facets
            )
            page_items, _ = _unwrap(payload)
            if not page_items:
                break
            self._add_jobs(page_items, base, site, jobs)
            places |= _primary_locations(page_items)
        if total > RESULT_WINDOW:
            parts = await self._sublocations(fetch, api, site, first, places, location)
            # A part's location replaces its parent's, which holds it: a
            # repeated facet key is not documented.
            kept = tuple(f for f in facets if not f.startswith("selectedLocationsFacet="))
            await asyncio.gather(*(
                self._collect(
                    fetch, api, base, site, jobs,
                    facets=(*kept, f"selectedLocationsFacet={place_id}"),
                    location=name,
                )
                for place_id, name in parts
            ))
        return total

    async def _sublocations(
        self,
        fetch: Fetcher,
        api: str,
        site: str,
        first: dict[str, Any],
        places: set[str],
        location: str | None,
    ) -> list[tuple[str, str]]:
        """``(facet id, name)`` of the locations below ``location`` that
        ``places`` or the location facet name, at the first level holding
        more than one. The facet lists only its ten largest values; the
        others are found by searching it for their name."""
        listed = {
            _place_name(name): entry.get("Id")
            for entry in _facet_values(first, "locationsFacet")
            if isinstance(name := entry.get("Name"), str) and name.strip()
        }
        names = _child_locations(places | set(listed), location)

        async def resolve(name: str) -> tuple[str, str] | None:
            place_id = listed.get(name)
            if place_id is None:
                term = name.split(",", 1)[0].strip()
                found = await self._fetch_page(
                    fetch, api, site, offset=0, limit=1,
                    facets=(
                        "facetsList=LOCATIONS",
                        "userTargetFacetName=LOCATIONS",
                        f"userTargetFacetInputTerm={term}",
                    ),
                )
                place_id = next(
                    (
                        entry.get("Id")
                        for entry in _facet_values(found, "locationsFacet")
                        if isinstance(entry.get("Name"), str)
                        and _place_name(entry["Name"]) == name
                    ),
                    None,
                )
            if place_id is None:
                logger.warning("Oracle (%s, site %s): no location facet for %r", api, site, name)
                return None
            return str(place_id), name

        resolved = await asyncio.gather(*(resolve(name) for name in sorted(names)))
        return [part for part in resolved if part is not None]

    def _add_jobs(
        self,
        items: list[dict[str, Any]],
        base: str,
        site: str,
        jobs: dict[str, Job],
    ) -> None:
        for item in items:
            job = self._parse_job(item, base, site)
            if job.ats_id and job.ats_id not in jobs:
                jobs[job.ats_id] = job

    async def _enrich_detail(
        self,
        fetch: Fetcher,
        sem: asyncio.Semaphore,
        detail_url: str,
        job: Job,
    ) -> None:
        # Best-effort: detail failures keep the listing-derived row
        # (CompanyNotFoundError subclasses ScraperError). A listing
        # ``ShortDescriptionStr`` is only a summary, so it does not skip
        # the request; it stays as the fallback when the detail has no
        # external sections.
        source_id = _oracle_source_id(job)
        if not source_id:
            return
        async with sem:
            try:
                response = await fetch.request(
                    "GET", detail_url, params=_detail_params(source_id)
                )
            except ScraperError:
                return
        try:
            detail = _detail_record(response.json())
        except ValueError:
            return
        if detail is not None:
            _apply_detail(job, detail)

    async def _fetch_page(
        self,
        fetch: Fetcher,
        api: str,
        site: str,
        *,
        offset: int,
        facets: tuple[str, ...] = (),
        limit: int | None = None,
    ) -> dict[str, Any]:
        finder = ",".join((
            f"findReqs;siteNumber={site}",
            f"limit={limit or PAGE_LIMIT}",
            f"offset={offset}",
            *facets,
        ))
        params = {
            "onlyData": "true",
            # Pagination params MUST live inside the `finder` string —
            # Oracle silently ignores top-level `limit`/`offset` and returns
            # a fixed 25 results from the first page when they're external.
            "finder": finder,
            # Without `expand=requisitionList`, the response only contains
            # search-context metadata (facets, totalCount), not actual jobs.
            "expand": self._listing_expand,
        }
        async with self._listing_gate:
            if params["expand"] == LISTING_PLAIN:
                return await fetch.get_json(api, params=params, gone=_subscription_suspended)
            response = await fetch.request(
                "GET", api, params=params, handled=_REFUSED_STATUSES, gone=_subscription_suspended
            )
            if response.status_code not in _REFUSED_STATUSES:
                page: dict[str, Any] = response.json()
                return page
            plain: dict[str, Any] = await fetch.get_json(
                api, params={**params, "expand": LISTING_PLAIN}, gone=_subscription_suspended
            )
            if _EXPAND_REFUSED_RE.search(response.text) and self._listing_expand != LISTING_PLAIN:
                logger.warning(
                    "Oracle (%s, site %s) refused the listing's places (%d): read without them",
                    api, site, response.status_code,
                )
                self._listing_expand = LISTING_PLAIN
            return plain

    def _parse_job(self, item: dict[str, Any], base: str, site: str) -> Job:
        source_id = str(item.get("Id") or item.get("RequisitionNumber") or "")
        host = urlparse(base).hostname or self.company_slug
        ats_id = f"{host.casefold()}:{source_id}" if source_id else ""
        company = self.company_name or host
        title = item.get("Title") or "Untitled"

        # Description from the listing's ``ShortDescriptionStr`` when
        # populated. Detail enrichment overwrites this with the longer
        # ``ExternalDescriptionStr`` when enabled.
        short_desc = item.get("ShortDescriptionStr")
        description = (
            _strip_html(short_desc)[:25_000]
            if isinstance(short_desc, str) and short_desc.strip()
            else None
        )

        workplace_code = item.get("WorkplaceTypeCode")
        workplace = (
            _WORKPLACE_BY_CODE.get(workplace_code.strip().upper())
            if isinstance(workplace_code, str)
            else None
        )
        is_remote = _REMOTE_BY_WORKPLACE.get(workplace) if workplace else None
        places = _places(item)
        # The primary's country only: another location's never stands in.
        # job_location keeps a valid code only.
        stated = job_location(country_code=item.get("PrimaryLocationCountry"))
        country = stated.country_iso if stated else None

        # Department — Oracle tenants populate one of these three; pick
        # the most specific available.
        department: str | None = None
        for key in ("Department", "Organization", "BusinessUnit"):
            v = item.get(key)
            if isinstance(v, str) and v.strip():
                department = v.strip()
                break

        # Employment type — try a chain of fields, mapping each through
        # the freeform-vocabulary table.
        employment_type: str | None = None
        commitment: str | None = None
        for key in ("WorkerType", "JobType", "ContractType", "JobSchedule"):
            v = item.get(key)
            if isinstance(v, str) and v.strip():
                norm = v.strip().lower()
                if commitment is None:
                    commitment = v.strip()
                if employment_type is None:
                    for needle, mapped in _EMPLOYMENT_TYPE_PATTERNS.items():
                        if needle in norm:
                            employment_type = mapped
                            break
                if employment_type is not None:
                    break

        # Requisition id — Oracle stores the human-readable req number
        # under multiple keys depending on the API version.
        req_raw = (
            item.get("RequisitionNumber")
            or item.get("RequisitionId")
            or item.get("ReqNumber")
        )
        requisition_id = str(req_raw).strip() if req_raw else None

        # Team — JobFamily is the closest analog when it's a string.
        team_raw = item.get("JobFamilyName") or item.get("JobFamily")
        team = (
            team_raw.strip() if isinstance(team_raw, str) and team_raw.strip()
            else None
        )

        raw: dict[str, Any] = {"oracle_id": source_id} if source_id else {}
        for k in ("Category", "JobFamily", "JobFamilyName",
                  "JobFunction", "JobFunctionCode", "WorkLocation",
                  "WorkerType", "WorkerCategory", "WorkplaceTypeCode",
                  "ContractType", "JobSchedule", "JobShift", "JobType",
                  "Department", "Organization", "BusinessUnit",
                  "PrimaryLocationCountry", "GeographyId", "LegalEmployer"):
            v = item.get(k)
            if v not in (None, "", [], False):
                raw[k] = v

        return Job(
            url=item.get("ExternalURL")
            or f"{base}/hcmUI/CandidateExperience/en/sites/{site}/job/{source_id}",
            title=title,
            company=company,
            ats_type=ATSType.ORACLE,
            ats_id=ats_id,
            location=_location_text(item),
            country_iso=country,
            locations=places,
            workplace_type=workplace,
            is_remote=is_remote,
            department=department,
            team=team,
            employment_type=employment_type,
            engagement_type=engagement_from_label(item.get("ContractType")),
            commitment=commitment,
            description=description,
            requisition_id=requisition_id,
            posted_at=_parse_iso(item.get("PostedDate") or item.get("CreatedOn")),
            fetched_at=datetime.now(UTC),
            raw=raw or None,
        )


def _detail_url(base: str) -> str:
    return f"{base}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails"


def _detail_params(source_id: str, *, places: bool = False) -> dict[str, str]:
    params = {"finder": f"ById;Id={source_id}", "onlyData": "true"}
    if places:
        params["expand"] = "secondaryLocations"
    return params


def _detail_request_url(base: str, source_id: str, *, places: bool = False) -> str:
    return str(httpx.URL(_detail_url(base), params=_detail_params(source_id, places=places)))


def _detail_record(data: Any) -> dict[str, Any] | None:
    """The requisition in a detail answer; ``None`` when it holds none (the
    posting is no longer posted). ``ValueError`` for any other shape, which
    says nothing about the posting."""
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list) or (items and not isinstance(items[0], dict)):
        raise ValueError("the detail answer holds no requisition list")
    return items[0] if items else None


def _detail_answer(url: str, response: httpx.Response) -> dict[str, Any] | None:
    """The requisition in a detail response, ``None`` when it holds none.
    Raises :class:`DetailFetchError` for any other answer."""
    if response.status_code != 200:
        # Oracle's error bodies are plain text without an error code.
        raise response_error("Oracle", url, response)
    try:
        return _detail_record(response.json())
    except ValueError as exc:
        raise response_error("Oracle", url, response, reason="an unreadable body") from exc


def _is_unposted(detail: dict[str, Any]) -> bool:
    """Whether the record is of a requisition its career site no longer lists.
    An employer that takes applications for those has Oracle still answer them,
    without the day the posting started."""
    return (
        detail.get("ApplyWhenNotPostedFlag") is True
        and detail.get("ExternalPostedStartDate", "") is None
    )


# Fields of a ``get_details`` result that stay as the caller's job has them.
_CALLER_FIELDS = frozenset(
    {"global_id", "uuid", "url", "company", "ats_type", "ats_id", "fetched_at", "raw"}
)
# Fields the caller's job keeps when known, after a detail read without the places.
_PLACE_FIELDS = frozenset({"location", "locations", "country_iso"})


def _as_listing(detail: dict[str, Any]) -> dict[str, Any]:
    """A detail record under the names a listing record uses, for
    ``_parse_job``. ``RequisitionId`` is Oracle's internal key, which the
    listing does not carry; ``Category`` is the job family's name."""
    item = {key: value for key, value in detail.items() if key != "RequisitionId"}
    for key, fallback in (("JobFamily", "Category"), ("PostedDate", "ExternalPostedStartDate")):
        if not item.get(key):
            item[key] = detail.get(fallback)
    return item


def _apply_detail(job: Job, detail: dict[str, Any]) -> None:
    contract = detail.get("ContractType")
    if isinstance(contract, str) and contract.strip():
        job.raw = {**(job.raw or {}), "ContractType": contract}
        job.engagement_type = engagement_from_label(contract)

    # Concatenate the three external sections (description, responsibilities,
    # qualifications) into a single plain-text body, capped at 25k chars.
    parts = _sections(
        detail,
        "ExternalDescriptionStr",
        "ExternalResponsibilitiesStr",
        "ExternalQualificationsStr",
    )
    if not parts and not job.description:
        # A posting without text of its own still shows the employer's
        # "about us" and "about the team" sections on its page.
        parts = _sections(detail, "CorporateDescriptionStr", "OrganizationDescriptionStr")
    if parts:
        job.description = "\n\n".join(dict.fromkeys(parts))[:25_000]


def _sections(detail: dict[str, Any], *keys: str) -> list[str]:
    """The text of each section in ``keys`` that has some once the markup
    is gone: ``<p></p>`` must not replace the listing summary with ""."""
    texts = (detail.get(key) for key in keys)
    return [text for value in texts if isinstance(value, str) and (text := _strip_html(value))]


def _subscription_suspended(response: FetchResponse) -> str | None:
    """Oracle's 503 on every address of the pod once the customer's
    subscription has lapsed past its grace period. Termination follows."""
    if response.status_code != 503:
        return None
    marker = next(
        (v for k, v in response.headers.items() if k.casefold() == "x-oracle-rats-data"),
        "",
    )
    if "suspension" in marker.casefold() or "Subscription Suspension Outage" in response.text:
        return "its Oracle Cloud subscription is suspended (503 Subscription Suspension Outage)"
    return None


def _oracle_source_id(job: Job) -> str | None:
    if job.raw:
        raw_id = job.raw.get("oracle_id")
        if raw_id is not None and str(raw_id).strip():
            return str(raw_id).strip()
    if not job.ats_id:
        return None
    return job.ats_id.rsplit(":", 1)[-1].strip() or None


def _unwrap(payload: dict[str, Any]) -> tuple[list[dict[str, Any]], int | None]:
    """Pull ``(requisitions, totalJobsCount)`` from Oracle's response.

    Oracle wraps the actual list at ``items[0].requisitionList`` and exposes
    the real total at ``items[0].TotalJobsCount``. Without ``expand=requisitionList``
    the inner list is missing entirely (only facet metadata returns).
    """
    items = payload.get("items") or []
    if not items or not isinstance(items[0], dict):
        return [], None
    item0 = items[0]
    reqs = item0.get("requisitionList")
    if not isinstance(reqs, list):
        return [], item0.get("TotalJobsCount")
    return reqs, item0.get("TotalJobsCount")


def _secondaries(item: dict[str, Any]) -> list[dict[str, Any]]:
    others = item.get("secondaryLocations")
    return [entry for entry in others if isinstance(entry, dict)] if isinstance(others, list) else []


def _location_text(item: dict[str, Any]) -> Any:
    """``PrimaryLocation``, then each other location's name it does not hold yet.

    Names are compared whole: "MO, United States" is a place of its own next
    to "Kansas City, MO, United States"."""
    primary = item.get("PrimaryLocation")
    parts = [primary.strip()] if isinstance(primary, str) and primary.strip() else []
    known = {part.casefold() for part in parts}
    added = False
    for entry in _secondaries(item):
        name = entry.get("Name")
        if isinstance(name, str) and name.strip() and name.strip().casefold() not in known:
            known.add(name.strip().casefold())
            parts.append(name.strip())
            added = True
    return "; ".join(parts) if added else primary


def _places(item: dict[str, Any]) -> list[JobLocation] | None:
    """The primary location, then the requisition's other locations. Those are
    never primary, so a requisition without a primary has no country from its places."""
    primary = _place(item.get("PrimaryLocation"), item.get("PrimaryLocationCountry"), primary=True)
    places = [primary] if primary else []
    for entry in _secondaries(item):
        place = _place(entry.get("Name"), entry.get("CountryCode"), primary=False)
        if place is None:
            continue
        key = (place.label.casefold(), place.country_iso)
        if all((known.label.casefold(), known.country_iso) != key for known in places):
            places.append(place)
    return places or None


def _place(name: object, country: object, *, primary: bool | None) -> JobLocation | None:
    # Without a name, job_location would name the place after its country code.
    if not isinstance(name, str) or not name.strip():
        return None
    return job_location(name, country_code=country, primary=primary)


def _primary_locations(items: list[dict[str, Any]]) -> set[str]:
    return {
        value.strip()
        for item in items
        if isinstance(value := item.get("PrimaryLocation"), str) and value.strip()
    }


def _place_name(name: str) -> str:
    """``name`` with its parts trimmed, as ``_child_locations`` writes them."""
    return ", ".join(part.strip() for part in name.split(","))


def _child_locations(places: set[str], location: str | None) -> set[str]:
    """The names one level below ``location`` (the whole name, ``"City, Region,
    Country"``, ends with its parent's) that ``places`` hold, from the first
    level with more than one. A query of one place is no split."""
    depth = len(location.split(",")) if location else 0
    deepest = max((len(place.split(",")) for place in places), default=0)
    for level in range(depth + 1, deepest + 1):
        names = set()
        for place in places:
            parts = [part.strip() for part in place.split(",")]
            if len(parts) < level:
                continue
            name = ", ".join(parts[-level:])
            if location is None or name.endswith(f", {location}"):
                names.add(name)
        if len(names) > 1:
            return names
    return set()


def _facet_values(payload: dict[str, Any], facet: str) -> list[dict[str, Any]]:
    items = payload.get("items") or []
    values = items[0].get(facet) if items and isinstance(items[0], dict) else None
    return [value for value in values or [] if isinstance(value, dict)]


def _strip_html(text: str) -> str:
    import html as html_mod
    out = _TAG_RE.sub(" ", text)
    out = html_mod.unescape(out)
    return re.sub(r"\s+", " ", out).strip()


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
