"""Join.com scraper.

Two-step API: resolve slug → company_id, then list the company's jobs
through the GraphQL query join.com's own company page uses.

    GET  https://join.com/companies/{slug}        # returns metadata with id
    POST https://join.com/candidate-api/graphql   # publicJobs(companyId)

``GET /api/public/companies/{id}/jobs`` is not used: it rejects
``pageSize`` above 5 with a 422 and rate-limits per IP (about 2 req/s,
nginx 429 without ``Retry-After``). ``publicJobs`` is limited per IP too
(a ``TOO_MANY_REQUESTS`` error past about 10 requests a second). The
company page embeds the first jobs of the same search with their total,
so a company whose page counts no job is not queried.

After the listing pass we enrich each job with the schema.org JSON-LD
JobPosting block on its detail page (description body, baseSalary,
jobLocationType). Detail fetches run in a small thread pool so a tenant
with 50 open positions still finishes in a few seconds.

A job page also embeds the job as ``publicJobs`` gives it (``island-page-data``)
with its ``status``: ``ONLINE``, or ``ARCHIVED`` or ``OFFLINE`` with a
``closedAt`` once taken down, when the page answers 410 with a "no longer
available" notice. A page under an older ``idParam`` redirects to the latest
one.

The company page is cached by Cloudflare, and join.com refreshes it whenever
the company's jobs open, close or change; only the ad number in a job's URL
moves without a refresh, and the older URL redirects. A board read again with
``validators`` raises :class:`NotModifiedError` instead of querying
``publicJobs`` while its page is the copy the last read saw: ``last_modified``
is when that copy was cached (the answer's time less its ``Age``), ``etag`` a
hash of the jobs and total its search shows, with the read's time. Only a
whole read records them, and they stand for a day: a closure join.com would
not refresh the page for still shows within one.
"""

from __future__ import annotations

import asyncio
import hashlib
import html as html_mod
import json
import re
import time
from datetime import UTC, datetime
from email.utils import format_datetime, parsedate_to_datetime
from typing import TYPE_CHECKING

import httpx

from ats_scrapers.exceptions import (
    CompanyNotFoundError,
    DetailFetchError,
    NotModifiedError,
    PostingClosedError,
    ScraperError,
)
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers._company_website import with_company_website
from ats_scrapers.scrapers._details import (
    detail_request,
    response_error,
    transport_error,
    with_known,
)
from ats_scrapers.scrapers._job_places import workplace_type
from ats_scrapers.scrapers._source_timestamp import source_timestamp
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from typing import Any

    from ats_scrapers.fetch import Fetcher

BASE_URL = "https://join.com"
GRAPHQL_URL = f"{BASE_URL}/candidate-api/graphql"
PAGE_SIZE = 100
DETAIL_CONCURRENCY = 8
# A copy cached this soon before a read may be ahead of what ``publicJobs``
# gave it: the next read queries again. The page's total is no check, as it
# also counts entries without a job (above the listing on most pages).
_SETTLE_SECONDS = 7_200
# ``Age`` is in whole seconds and read at our clock: one copy seen twice.
_SAME_COPY_SECONDS = 10
# A record stands this long after its read: a closure join.com would not
# refresh the page for still shows within a day.
_RECORD_SECONDS = 86_400

# Category and employment type names are localized by this header.
_GRAPHQL_HEADERS = {"content-language": "en-us"}

_JOBS_QUERY = """
query PublicJobsList($input: PublicJobsQueryInput!) {
  publicJobs(input: $input) {
    items {
      id
      idParam
      title
      createdAt
      workplaceType
      remoteType
      city { cityName countryName }
      category { name }
      employmentType { name }
    }
    pageInfo { pageCount rowCount }
  }
}
"""

# Per-job JSON-LD detail fetches are best-effort — any error keeps the
# listing-derived row, so error statuses come back unmapped.
_DETAIL_HANDLED = frozenset(range(400, 600))

_EMPLOYMENT_TYPE_MAP = {
    "FULL_TIME": "FULL_TIME",
    "PART_TIME": "PART_TIME",
    "CONTRACT": "CONTRACT",
    "CONTRACTOR": "CONTRACT",
    "TEMPORARY": "TEMPORARY",
    "INTERN": "INTERN",
    "INTERNSHIP": "INTERN",
}

_SALARY_PERIOD_MAP = {
    "HOUR": "HOUR",
    "DAY": "DAY",
    "WEEK": "WEEK",
    "MONTH": "MONTH",
    "YEAR": "YEAR",
}

_JSON_LD_RE = re.compile(
    r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>([\s\S]+?)</script>',
    re.IGNORECASE,
)
_TAG_RE = re.compile(r"<[^>]+>")
# The company page's own job search: its first jobs, then
# ``"pagination":{...,"total":N}`` and the filters applied. The total also
# counts entries the search index lists without a job, so unfiltered it is
# never below what ``publicJobs`` gives.
# Any ``"jobs"`` object counts as a search, read or not.
_SEARCH_START_RE = re.compile(r'"jobs"\s*:\s*\{')
_SEARCH_RE = re.compile(
    r'"jobs"\s*:\s*\{\s*"items"\s*:\s*\[(?:(?!"pagination").)*?\]\s*,\s*"pagination"\s*:\s*'
    r'(\{[^{}]*\})\s*,\s*"filters"\s*:\s*(\{\s*\}?)',
    re.DOTALL,
)
_TOTAL_RE = re.compile(r'"total"\s*:\s*(\d+)')
_SEARCH_ITEMS_RE = re.compile(r'"jobs"\s*:\s*\{\s*"items"\s*:\s*\[(.*?)\]\s*,\s*"pagination"', re.DOTALL)
_PAGE_DATA_RE = re.compile(
    r'<script[^>]*\bid=["\']island-page-data["\'][^>]*>(.*?)</script\s*>', re.DOTALL
)
# The job page path the listing builds, which join.com redirects (308) to
# the same path without ``/jobs``.
_LISTED_PATH_RE = re.compile(r"^(https://join\.com/companies/[^/?#]+)/jobs/([^/?#]+)$")
_DETAIL_HEADERS = {"User-Agent": "Mozilla/5.0"}
_CLOSED_STATUSES = frozenset({"ARCHIVED", "OFFLINE"})
_SPACE_RE = re.compile(r"\s+")


@ScraperRegistry.register(ATSType.JOIN_COM)
class JoinComScraper(BaseScraper):
    ats = ATSType.JOIN_COM
    conditional_reads = True
    # The website the company page names, read with the company id.
    _website: str | None = None
    # When the company page read was cached, and when it was read.
    _cached_at: float = 0.0
    _read_at: float = 0.0
    # What the company page's search shows: its first jobs and their total.
    _search: str | None = None
    # The ids of those first jobs, None when they cannot be read.
    _shown: set[str] | None = None
    # Whether the listing came back short: null entries of an out-of-sync
    # search index, or a job repeated across offset pages that moved.
    _short: bool = False

    async def afetch(self) -> list[Job]:
        async with self.make_fetcher() as fetch:
            self._website = None
            self._short = False
            company_id, listed = await self._resolve_company(fetch)
            tag = _search_tag(self._search, self.include_descriptions)
            if listed and _same_copy(self.validators, self._cached_at, tag, self._read_at):
                raise NotModifiedError(
                    f"join.com: the page of {self.company_slug} is the copy the last read saw"
                )
            items = [] if listed == 0 else await self._list_items(fetch, company_id)
            all_jobs = [self._parse_job(item) for item in items]
            with_company_website(all_jobs, self._website)

            described = True
            if self.include_descriptions and all_jobs:
                sem = asyncio.Semaphore(DETAIL_CONCURRENCY)
                described = all(await asyncio.gather(*(
                    self._enrich_with_detail(fetch, sem, j) for j in all_jobs
                )))
        # Only a whole read stands for its page copy: a short one is read again.
        # The page's total also counts entries without a job, its first jobs do not.
        read = {job.ats_id for job in all_jobs}
        whole = (
            described and not self._short and (bool(all_jobs) or not listed)
            and self._shown is not None and self._shown <= read
        )
        settled = self._cached_at <= self._read_at - _SETTLE_SECONDS
        self.validators = {
            "last_modified": format_datetime(datetime.fromtimestamp(self._cached_at, UTC), usegmt=True),
            "etag": f'{tag[:-1]}@{int(self._read_at)}"' if tag else None,
        } if whole and settled and self._search else None
        return all_jobs

    def get_details(self, job: Job) -> Job:
        """Read ``job``'s own page and return a filled copy: its title, and
        the description, type, pay and remote flag the listing's detail pass
        reads. Never mutates ``job``.

        Raises :class:`PostingClosedError` when the page's job is archived or
        offline, and :class:`DetailFetchError` on any other answer that is not
        this posting. One request, redirects followed, no retry.
        """
        return with_known(self._read_page(job), job)

    def get_description(self, job: Job) -> str | None:
        if job.description:
            return job.description
        try:
            read = self.get_details(job)
        except (DetailFetchError, PostingClosedError):
            return None
        # The page also gives the type, pay and remote flag, kept as a full read keeps them.
        self._adopt_detail(job, read)
        return read.description

    def _read_page(self, job: Job) -> Job:
        url = str(job.url)
        job_id = (job.ats_id or "").strip()
        if not (job_id.isascii() and job_id.isdigit()):
            raise DetailFetchError(
                f"join.com job has no numeric ats_id: {job.ats_id!r}", status_code=None, url=url
            )
        listed = _LISTED_PATH_RE.match(url)
        if listed:
            url = f"{listed.group(1)}/{listed.group(2)}"
        try:
            response = detail_request(self, url, headers=_DETAIL_HEADERS)
        except httpx.HTTPError as exc:
            raise transport_error("join.com", url, exc) from exc
        if response.status_code not in (200, 410):
            raise response_error("join.com", url, response)
        item = _page_job(response.text)
        if item is None or str(item.get("id")) != job_id:
            reason = f"{response.status_code}, a page without this posting"
            raise response_error("join.com", url, response, reason=reason)
        status = item.get("status")
        if status in _CLOSED_STATUSES:
            raise PostingClosedError(
                f"join.com job {job_id} is {status} (closed {item.get('closedAt')}): {url}"
            )
        if status != "ONLINE" or response.status_code != 200:
            reason = f"{response.status_code}, a posting with status {status!r}"
            raise response_error("join.com", url, response, reason=reason)
        title = item.get("title")
        if not isinstance(title, str) or not title.strip():
            raise response_error("join.com", url, response, reason="a posting without a title")
        # The page names places, categories and types in the posting's own
        # language: those stay as the listing gives them, in English.
        read = job.model_copy(
            deep=True,
            update={"title": title.strip(), "description": None, "fetched_at": datetime.now(UTC)},
        )
        try:
            _apply_jsonld_to_job(read, response.text)
        except (AttributeError, TypeError, ValueError) as exc:
            raise response_error("join.com", url, response, reason="a malformed posting") from exc
        return read

    async def _enrich_with_detail(
        self,
        fetch: Fetcher,
        sem: asyncio.Semaphore,
        job: Job,
    ) -> bool:
        """Per-job detail fetch — pull JSON-LD (description, salary,
        remote flag) from each job page. Best-effort: any error keeps
        the listing-derived row, and returns False."""
        async with sem:
            try:
                response = await fetch.request(
                    "GET",
                    str(job.url),
                    headers={"User-Agent": "Mozilla/5.0"},
                    handled=_DETAIL_HANDLED,
                )
            except ScraperError:
                return False
        if response.status_code != 200:
            return False
        return _apply_jsonld_to_job(job, response.text)

    async def _resolve_company(self, fetch: Fetcher) -> tuple[str, int | None]:
        """The company id, and the number of jobs its page counts (None when
        the page does not tell)."""
        response = await fetch.request(
            "GET", f"{BASE_URL}/companies/{self.company_slug}", handled={410}
        )
        self._read_at = time.time()
        self._cached_at = _cache_time(response.headers, self._read_at)
        search = _SEARCH_RE.search(response.text)
        self._search = _SPACE_RE.sub("", search.group(0)) if search else None
        self._shown = _shown_ids(search.group(0)) if search else None
        # join.com answers 410 "Resource deleted" for a company it removed.
        if response.status_code == 410:
            raise CompanyNotFoundError(
                f"join.com company {self.company_slug!r} was deleted (410)"
            )
        body = response.text
        # The page embeds the same Next.js page data several times. The
        # *first* numeric ``"id"`` in the body is **not** the company id
        # — that's the first department/category in the picker (e.g.
        # ``"id":233,"name":"Administration and Secretariat"``). Anchor
        # on the explicit company object instead, and *validate* that
        # the embedded ``domain`` matches the slug we asked for. join.com
        # has been observed serving template/default pages for newly-
        # created tenants where ``"company":{"id":233,...}`` (greenteg)
        # is rendered as a placeholder before the real tenant data
        # hydrates — without the domain check we would attribute
        # greenteg's jobs to whichever slug was being scraped.
        with_domain = re.search(
            r'"company"\s*:\s*\{\s*'
            r'"id"\s*:\s*"?(?P<id>\d+)"?\s*,\s*'
            r'"name"\s*:\s*"[^"]*"\s*,\s*'
            r'"domain"\s*:\s*"(?P<domain>[^"]+)"',
            body,
        )
        if with_domain:
            resolved_id = with_domain.group("id")
            resolved_domain = with_domain.group("domain").lower()
            if resolved_domain != self.company_slug.lower():
                raise CompanyNotFoundError(
                    f"join.com slug {self.company_slug!r} resolved to a "
                    f"different tenant (domain={resolved_domain!r}, "
                    f"id={resolved_id}) — likely a placeholder/cached page"
                )
            self._website = _company_url(body, with_domain.start())
            return resolved_id, _listed_total(body)
        # Fallbacks for pages that don't include the domain field. These
        # don't get a domain check, so they're a last resort, and give no
        # website: a placeholder page names another tenant's.
        for pattern in (
            r'"company"\s*:\s*\{\s*"id"\s*:\s*"?(\d+)"?',
            r'"companyId"\s*:\s*"?(\d+)"?',
        ):
            match = re.search(pattern, body)
            if match:
                return match.group(1), None
        raise ScraperError(
            f"join.com page for {self.company_slug} did not expose a company id"
        )

    async def _list_items(
        self, fetch: Fetcher, company_id: str
    ) -> list[dict[str, Any]]:
        by_id: dict[str, dict[str, Any]] = {}
        page = 1
        while True:
            body = await fetch.post_json(
                GRAPHQL_URL,
                json={
                    "query": _JOBS_QUERY,
                    "variables": {
                        "input": {
                            "companyId": int(company_id),
                            "paginationPage": {"page": page, "pageSize": PAGE_SIZE},
                            # ``id`` breaks title ties so offset pages
                            # keep a stable order.
                            "sort": [
                                {"name": "title", "direction": "ASC"},
                                {"name": "id", "direction": "ASC"},
                            ],
                        }
                    },
                },
                headers=_GRAPHQL_HEADERS,
            )
            items, raw_len, page_count, row_count = self._read_listing(body)
            self._short = self._short or len(items) < raw_len
            for item in items:
                self._short = self._short or str(item["id"]) in by_id
                by_id.setdefault(str(item["id"]), item)
            if page >= page_count:
                break
            if raw_len == 0:
                # pageCount says more pages remain but this one is empty:
                # stopping here would publish a partial board.
                raise ScraperError(
                    f"join.com publicJobs for {self.company_slug} returned an "
                    f"empty page {page} of {page_count}"
                )
            # A page of only null entries (stale search index) is skipped,
            # not treated as the end of the listing.
            page += 1
        if row_count and not by_id:
            raise ScraperError(
                f"join.com publicJobs for {self.company_slug} reported "
                f"{row_count} jobs but returned none"
            )
        return list(by_id.values())

    def _read_listing(
        self, body: Any
    ) -> tuple[list[dict[str, Any]], int, int, int]:
        """Return ``(items, raw item count, pageCount, rowCount)`` or raise
        if the response does not have the expected shape. ``items`` has
        null entries removed; the raw count includes them."""
        errors = body.get("errors") if isinstance(body, dict) else None
        data = body.get("data") if isinstance(body, dict) else None
        listing = data.get("publicJobs") if isinstance(data, dict) else None
        page_info = listing.get("pageInfo") if isinstance(listing, dict) else None
        items = listing.get("items") if isinstance(listing, dict) else None
        page_count = page_info.get("pageCount") if isinstance(page_info, dict) else None
        row_count = page_info.get("rowCount") if isinstance(page_info, dict) else None
        if (
            errors
            or not isinstance(items, list)
            or not isinstance(page_count, int)
            or not isinstance(row_count, int)
        ):
            detail = json.dumps(errors or body)[:300]
            raise ScraperError(
                f"join.com publicJobs for {self.company_slug} is unreadable: {detail}"
            )
        # publicJobs returns null entries when its search index is out of
        # sync; join.com's frontend drops them too.
        jobs = [item for item in items if item is not None]
        if not all(isinstance(item, dict) and "id" in item for item in jobs):
            raise ScraperError(
                f"join.com publicJobs for {self.company_slug} returned malformed items"
            )
        return jobs, len(items), page_count, row_count

    def _parse_job(self, item: dict[str, Any]) -> Job:
        raw: dict[str, Any] = {}
        for k in ("category", "industry", "skills",
                  "language", "employmentType", "remoteWork", "workplaceType",
                  "remoteType"):
            v = item.get(k)
            if v:
                raw[k] = v

        # join.com's API returns ``city`` as an object — pull a flat
        # ``City, Country`` label out of it. ``employmentType`` is
        # similarly structured; fall through to None when it isn't a plain
        # string. ``publicJobs`` has no department field.
        location = _flatten_location(item.get("location"), item.get("city"))
        employment_type = _name_or_none(item.get("employmentType"))

        # ``workplaceType``: REMOTE and ONSITE set ``is_remote``; HYBRID
        # and anything else stay None.
        is_remote = None
        wp = item.get("workplaceType")
        workplace = workplace_type(wp)
        if isinstance(wp, str):
            wp = wp.strip().upper()
            if wp == "REMOTE":
                is_remote = True
            elif wp == "ONSITE":
                is_remote = False

        # The browser-visible URL uses the slug-style ``idParam``, not the
        # numeric id (which only the API uses). Falling back to a numeric
        # path 404s.
        slug_param = item.get("idParam") or item["id"]
        url = item.get("url") or (
            f"{BASE_URL}/companies/{self.company_slug}/jobs/{slug_param}"
        )

        return Job(
            url=url,
            title=item["title"].strip(),
            company=self.company_slug,
            ats_type=ATSType.JOIN_COM,
            ats_id=str(item["id"]),
            location=location,
            is_remote=is_remote,
            workplace_type=workplace,
            commitment=employment_type,
            posted_at=_parse_iso(item.get("publishedAt") or item.get("createdAt")),
            source_created_at=source_timestamp(item.get("createdAt")),
            fetched_at=datetime.now(UTC),
            raw=raw or None,
        )


def _page_job(page: str) -> dict[str, Any] | None:
    """The job a job page embeds, as ``publicJobs`` gives it."""
    match = _PAGE_DATA_RE.search(page)
    if match is None:
        return None
    try:
        data = json.loads(match.group(1))
    except ValueError:
        return None
    page_data = data.get("pageData") if isinstance(data, dict) else None
    item = page_data.get("job") if isinstance(page_data, dict) else None
    return item if isinstance(item, dict) else None


def _cache_time(headers: dict[str, str], received: float) -> float:
    """When Cloudflare cached the page answered at ``received``."""
    lower = {name.lower(): value for name, value in headers.items()}
    age = lower.get("age", "").strip()
    if lower.get("cf-cache-status", "").upper() == "HIT" and age.isdigit():
        return received - int(age)
    return received


def _shown_ids(search: str) -> set[str] | None:
    """The ids of the jobs a page search shows, None when it cannot be read."""
    items = _SEARCH_ITEMS_RE.match(search)
    try:
        shown = json.loads(f"[{items.group(1)}]") if items else None
    except ValueError:
        return None
    if not isinstance(shown, list):
        return None
    return {str(item["id"]) for item in shown if isinstance(item, dict) and "id" in item}


def _search_tag(search: str | None, described: bool) -> str | None:
    """What the page search shows, and whether the read also took the job pages."""
    if search is None:
        return None
    mode = "described" if described else "listed"
    return f'W/"join-search:{mode}:{hashlib.sha256(search.encode()).hexdigest()[:16]}"'


def _same_copy(
    validators: dict[str, str] | None, cached_at: float, tag: str | None, now: float
) -> bool:
    """Whether the page cached at ``cached_at`` is no newer than the copy
    ``validators`` describe, its search tagged ``tag`` as then, in a record
    under a day old."""
    stamp = (validators or {}).get("last_modified")
    recorded, _, read_at = ((validators or {}).get("etag") or "").rpartition("@")
    if not stamp or tag is None or recorded != tag[:-1] or not read_at[:-1].isdigit():
        return False
    if now - int(read_at[:-1]) >= _RECORD_SECONDS:
        return False
    try:
        last = parsedate_to_datetime(stamp).timestamp()
    except (TypeError, ValueError):
        return False
    return cached_at <= last + _SAME_COPY_SECONDS


def _company_url(body: str, start: int) -> str | None:
    """The website of the company object at ``start`` (its ``"company"`` key)."""
    brace = body.find("{", start)
    try:
        company, _ = json.JSONDecoder().raw_decode(body, brace)
    except ValueError:
        return None
    url = company.get("url") if isinstance(company, dict) else None
    return url if isinstance(url, str) else None


def _apply_jsonld_to_job(job: Job, html_text: str) -> bool:
    """Hydrate ``job`` from the ``JobPosting`` JSON-LD on a join.com detail page.

    join.com renders one LD block per detail page with:

    * ``description`` — HTML, double-encoded (entities like ``&lt;p&gt;``).
    * ``employmentType`` — already canonical (``FULL_TIME``, ``PART_TIME``…).
    * ``baseSalary`` — ``MonetaryAmount`` with ``min/maxValue`` + ``unitText``.
    * ``jobLocationType`` — ``"TELECOMMUTE"`` for remote roles.
    * ``directApply`` — boolean (informational, kept in raw).

    Returns whether the page had the block.
    """
    posting = _find_job_posting(html_text)
    if posting is None:
        return False

    if not job.description:
        desc = posting.get("description")
        if isinstance(desc, str) and desc.strip():
            job.description = _strip_double_encoded(desc)[:25_000] or None

    emp = posting.get("employmentType")
    if isinstance(emp, str) and not job.employment_type:
        norm = emp.strip().upper().replace("-", "_").replace(" ", "_")
        mapped = _EMPLOYMENT_TYPE_MAP.get(norm)
        if mapped:
            job.employment_type = mapped

    if posting.get("jobLocationType") == "TELECOMMUTE" and job.is_remote is None:
        job.is_remote = True

    salary = _salary_from_jsonld(posting.get("baseSalary"))
    if salary:
        sal_min, sal_max, currency, period, summary = salary
        if sal_min is not None and job.salary_min is None:
            job.salary_min = sal_min
        if sal_max is not None and job.salary_max is None:
            job.salary_max = sal_max
        if currency and not job.salary_currency:
            job.salary_currency = currency
        if period and not job.salary_period:
            job.salary_period = period  # type: ignore[assignment]
        if summary and not job.salary_summary:
            job.salary_summary = summary
    return True


def _find_job_posting(html_text: str) -> dict | None:
    for match in _JSON_LD_RE.finditer(html_text):
        body = match.group(1).strip()
        try:
            data = json.loads(body)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and data.get("@type") == "JobPosting":
            return data
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict) and item.get("@type") == "JobPosting":
                    return item
    return None


def _strip_double_encoded(text: str) -> str:
    """join.com's ``description`` is HTML with the *entities* escaped:
    ``&lt;p&gt;...`` literally. Decode once, then strip the resulting tags."""
    decoded = html_mod.unescape(text)
    decoded = _TAG_RE.sub(" ", decoded)
    decoded = html_mod.unescape(decoded)  # second pass for nested entities
    return re.sub(r"\s+", " ", decoded).strip()


def _salary_from_jsonld(
    value: object,
) -> tuple[float | None, float | None, str | None, str | None, str | None] | None:
    if not isinstance(value, dict):
        return None
    currency = value.get("currency")
    if isinstance(currency, str):
        currency = currency.strip().upper()
        if len(currency) > 6:
            currency = None
    else:
        currency = None

    inner = value.get("value")
    sal_min: float | None = None
    sal_max: float | None = None
    period: str | None = None
    if isinstance(inner, dict):
        unit = inner.get("unitText")
        if isinstance(unit, str):
            period = _SALARY_PERIOD_MAP.get(unit.strip().upper())
        v = inner.get("minValue")
        if isinstance(v, (int, float)):
            sal_min = float(v)
        v = inner.get("maxValue")
        if isinstance(v, (int, float)):
            sal_max = float(v)
        if sal_min is None:
            v = inner.get("value")
            if isinstance(v, (int, float)):
                sal_min = float(v)
    elif isinstance(inner, (int, float)):
        sal_min = float(inner)

    if sal_max is None and sal_min is not None:
        sal_max = sal_min

    if sal_min is None and currency is None:
        return None

    summary = None
    if sal_min is not None or sal_max is not None:
        if sal_min == sal_max and sal_min is not None:
            base = (
                f"{currency} {sal_min:,.0f}" if currency else f"{sal_min:,.0f}"
            )
        else:
            base = (
                f"{currency} {sal_min:,.0f}–{sal_max:,.0f}"
                if currency
                else f"{sal_min:,.0f}–{sal_max:,.0f}"
            )
        summary = f"{base} / {period.lower()}" if period else base

    return sal_min, sal_max, currency, period, summary


def _flatten_location(*values: object) -> str | None:
    """Return the first usable location label across the supplied values.

    join.com sometimes ships ``location`` as a string and sometimes only
    fills ``city`` (object: ``{"cityName": "...", "countryName": "..."}``).
    Walk both and produce a flat ``City, Country`` string."""
    for value in values:
        if not value:
            continue
        if isinstance(value, str):
            stripped = value.strip()
            if stripped:
                return stripped
        if isinstance(value, dict):
            city = (value.get("cityName") or value.get("city") or "").strip()
            country = (value.get("countryName") or value.get("country") or "").strip()
            label = ", ".join(p for p in (city, country) if p)
            if label:
                return label
    return None


def _name_or_none(value: object) -> str | None:
    """``department``/``employmentType`` may be a string or a dict with
    ``name``; only return a non-empty string."""
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, dict):
        name = value.get("name")
        if isinstance(name, str) and name.strip():
            return name.strip()
    return None


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _listed_total(body: str) -> int | None:
    """The number of jobs the company page's search counts, or None unless
    the page holds one search (copies of it aside) and it is unfiltered."""
    searches = _SEARCH_RE.findall(body)
    # A search this cannot read leaves the page undecided.
    if not searches or len(searches) != len(_SEARCH_START_RE.findall(body)):
        return None
    distinct = {
        (_SPACE_RE.sub("", pagination), _SPACE_RE.sub("", filters))
        for pagination, filters in searches
    }
    if len(distinct) != 1:
        return None
    [(pagination, filters)] = distinct
    total = _TOTAL_RE.search(pagination)
    return int(total.group(1)) if total and filters == "{}" else None
