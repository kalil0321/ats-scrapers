"""Oracle Taleo Enterprise Edition career sections.

Taleo Enterprise is the large-employer edition of Taleo. (The small-business
edition, on ``*.tbe.taleo.net``, is a different product with different pages
and is handled by ``TaleoScraper``.)

A customer has a zone host, ``{zone}.taleo.net``, and one or more career
sections under it:

    https://{zone}.taleo.net/careersection/{section}/jobsearch.ftl

The search page carries the section's portal number and loads its results
from the endpoint its own search form calls:

    POST https://{zone}.taleo.net/careersection/rest/jobboard/searchjobs
         ?lang=en&portal={portal}

which answers one page of postings and the paging data:

    {"requisitionList": [{"jobId": "314420", "contestNo": "26001GK",
                          "column": ["Title", "[\\"US-SD-Aurora\\"]",
                                     "Nov 12, 2026"],
                          "linkedColumn": 0, "locationsColumns": [1]}],
     "pagingData": {"currentPageNo": 1, "pageSize": 25, "totalCount": 50}}

``totalCount`` is not a count of the postings the pages hold. On many
sections it is larger (682 announced for 258 listed on one, 38 for 15 on
another, whatever the sort order), and the gap is not at the end of the
list: a page can hold fewer than ``pageSize`` postings, or none, with more
postings on the pages after it, and a requisition can come back on more
than one page. The walk therefore reads every one of the
``ceil(totalCount / pageSize)`` pages, never stops at a short or empty page,
keeps each requisition once, and does not compare the number of postings
with the total.

The total is not taken as an upper bound either. A page past the end
answers the last page again, or no posting at all, and echoes the page
number it was asked for, so the walk reads on after the announced pages
and stops at the first page that lists no row it has not been given before
(rows are compared as listed, whether or not they can be read). Past the
announced pages that is the only end signal there is.

``column`` follows the section's own layout, so only the positions the
payload names are trusted: ``linkedColumn`` is the title and
``locationsColumns`` are locations (each a JSON list of place names). A row
that does not name its title column is not read (no position is guessed).
A remaining column that reads as a date is taken as the posting date. One
with a time of day is not: some sections list their closing date that way.
Nor is a column with a date still to come on any row.

The description is on the detail page (``jobdetail.ftl?job={contestNo}``),
inside the hidden ``initialHistory`` field: values separated by ``!|!``,
URL-encoded, with rich-text values marked by a ``!*!`` prefix. The page names
the values of the posting in the ``_hlid`` array of ``descRequisition``. A
posting listed without a date takes the one named ``postingdate`` there.

Older sections have no portal number. Their search page lists the postings
through its own pager, and names the values of a listed row in the
``_hlid`` array of ``listRequisition``. The pager is a call the page makes
with the session its load opened:

    POST https://{zone}.taleo.net/careersection/{section}/jobsearch.ajax
         ?ftlpageid={page id}&ftlinterfaceid=requisitionListInterface
         &ftlcompid=rlPager&rlPager.currentPage={n}&dropListSize=100&...

It answers four parts separated by ``!$!``: the call, a header naming the
list, the values of the rows one after the other (as many per row as the
page names), and the list's state as name and value pairs, the number of
postings (``listRequisition.nbElements``) among them. Values are
URL-encoded. Only named values are read: the requisition number, the title,
the locations as listed and the posting date. A page holds up to 100 rows,
the largest size the page offers, newest first.

``company_slug`` is ``{zone}.taleo.net/{section}`` or any URL of the section.
A customer may serve its sections on a host of its own, with the same pages
and endpoints: ``company_slug`` is then a URL of the section, as a bare host
does not say what product it runs. The same requisition is often listed in
several sections of a zone, so ``ats_id`` is ``{zone}:{contestNo}``: unique
across zones, equal across the sections of one zone. The zone of a customer's
own host is the whole host name.
"""

from __future__ import annotations

import asyncio
import html
import json
import math
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, ClassVar
from urllib.parse import quote, unquote, urlparse

from ats_scrapers.exceptions import CompanyNotFoundError, ScraperError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers._slug import require_http_url
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from ats_scrapers.fetch import Fetcher

PAGE_SIZE = 25
# 2,000 pages is 50,000 postings: past this the walk raises instead of
# going on.
MAX_PAGES = 2_000
# At least this share of the rows listed must parse into a job.
MIN_COVERAGE = 0.9
DETAIL_CONCURRENCY = 6
MAX_DESCRIPTION_CHARS = 25_000

_HOST_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.taleo\.net$")
_OWN_HOST_RE = re.compile(
    r"^(?!.*\.taleo\.net)(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,61}[a-z0-9]$"
)
_SECTION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$")
# The whole path: the section, then at most one page name ("jobsearch.ftl").
_SECTION_PATH_RE = re.compile(
    r"^/careersection/([^/]+)(?:/(?:[A-Za-z0-9_-]+\.[A-Za-z0-9]+)?)?$"
)
_PORTAL_RE = re.compile(r"\bportal=(\d{3,})")
_TITLE_RE = re.compile(r"<title>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_HISTORY_INPUT_RE = re.compile(
    r"<input\b[^>]*\binitialHistory\b[^>]*>", re.IGNORECASE
)
_VALUE_RE = re.compile(r'\bvalue="([^"]*)"', re.IGNORECASE)
_TAG_RE = re.compile(r"<[^>]+>")
_BLOCK_END_RE = re.compile(r"</(?:p|div|li|ul|ol|h[1-6]|tr)>|<br\s*/?>", re.IGNORECASE)
_ESCAPE_RE = re.compile(r"\\(.)")
_PAGER_PLACE_RE = re.compile(r"[^-]+(?:-[^-]+){2,}")

_FIELD_SEPARATOR = "!|!"
_PART_SEPARATOR = "!$!"
_RICH_TEXT_PREFIX = "!*!"

# Legacy sections: the search page's pager.
LEGACY_PAGE_SIZE = 100
_LEGACY_SORT = "10"  # posting date, newest first
_LEGACY_LIST = "listRequisition"
_LEGACY_INTERFACE = "requisitionListInterface"
_LEGACY_FIELDS_RE = re.compile(r"\blistRequisition:\s*\{[^{}]*?\b_hlid:\s*\[([^\]]*)\]")
_DETAIL_FIELDS_RE = re.compile(r"\bdescRequisition:\s*\{[^{}]*?\b_hlid:\s*\[([^\]]*)\]")
# What comes right before the first of the posting's values.
_DETAIL_START = "rdPager!$!"
_TIME_OF_DAY_RE = re.compile(r",? \d{1,2}:\d{2}(?::\d{2})?(?: [AP]M)?$", re.IGNORECASE)
_QUOTED_RE = re.compile(r"'([^'\\]*)'")
_INPUT_RE = re.compile(r"<input\b[^>]*>", re.IGNORECASE)
_NAME_RE = re.compile(r'\bname="([^"]*)"', re.IGNORECASE)

_DATE_FORMATS = (
    "%b %d, %Y",
    "%B %d, %Y",
    "%d %b %Y",
    "%d %B %Y",
    "%Y-%m-%d",
)

# The filters the search form sends when nothing is selected.
_BASIC_FILTERS = ("POSTING_DATE", "LOCATION", "JOB_FIELD")
_ADVANCED_FILTERS = (
    "ORGANIZATION",
    "LOCATION",
    "JOB_FIELD",
    "JOB_NUMBER",
    "URGENT_JOB",
    "EMPLOYEE_STATUS",
    "STUDY_LEVEL",
    "WILL_TRAVEL",
    "JOB_SHIFT",
)


@dataclass(frozen=True)
class _LegacyList:
    """What a legacy search page gives its pager."""

    page_id: str
    token: str | None
    # The names of a row's values, in order. Names repeat (a row carries
    # its number several times); the first of each is read.
    fields: tuple[str, ...]


@ScraperRegistry.register(ATSType.TALEO_ENTERPRISE)
class TaleoEnterpriseScraper(BaseScraper):
    """All postings of one Taleo Enterprise career section."""

    ats = ATSType.TALEO_ENTERPRISE
    default_headers: ClassVar[dict[str, str]] = {
        "User-Agent": "Mozilla/5.0 (compatible; ats-scrapers/1.0)",
        "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
        # Some zones answer a redirect with a compressed body that does not
        # decompress; plain responses avoid that.
        "Accept-Encoding": "identity",
    }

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
        try:
            self.host, self.section = _parse_slug(company_slug)
        except ValueError as exc:
            raise ScraperError(str(exc)) from exc
        self.zone = self.host.removesuffix(".taleo.net")
        self.section_url = f"https://{self.host}/careersection/{self.section}"
        self.search_url = f"{self.section_url}/jobsearch.ftl?lang=en"
        self.company_name = (
            company_name.strip()
            if isinstance(company_name, str) and company_name.strip()
            else None
        )

    async def afetch(self) -> list[Job]:
        async with self.make_fetcher() as fetch:
            page = await fetch.get_text(self.search_url)
            portal = _PORTAL_RE.search(page)
            if portal:
                jobs = await self._walk(fetch, portal.group(1))
            else:
                jobs = await self._walk_legacy(fetch, self._legacy_list(page))
            _drop_closing_dates(jobs)
            if self.include_descriptions and jobs:
                sem = asyncio.Semaphore(DETAIL_CONCURRENCY)
                await asyncio.gather(
                    *(self._enrich(fetch, sem, job) for job in jobs)
                )
        return jobs

    def get_description(self, job: Job) -> str | None:
        if job.description:
            return job.description

        async def run() -> str | None:
            async with self.make_fetcher() as fetch:
                await self._enrich(fetch, asyncio.Semaphore(1), job)
            return job.description

        return self._run_sync(run())

    def _legacy_list(self, page: str) -> _LegacyList:
        """The pager of a search page without a portal number."""
        fields = _LEGACY_FIELDS_RE.search(page)
        inputs = _inputs(page)
        page_id = inputs.get("ftlpageid")
        if fields and page_id:
            names = tuple(_QUOTED_RE.findall(fields.group(1)))
            if names:
                return _LegacyList(page_id, inputs.get("csrftoken"), names)
        title = _TITLE_RE.search(page)
        label = _collapse(html.unescape(title.group(1))) if title else ""
        if "unavailable" in label.casefold() or "not found" in label.casefold():
            raise CompanyNotFoundError(
                f"Taleo Enterprise ({self.company_slug}): career section is "
                f"not available ({label!r})"
            )
        raise ScraperError(
            f"Taleo Enterprise ({self.company_slug}): the search page has no "
            f"portal number and no job list (page title {label!r})"
        )

    async def _walk_legacy(self, fetch: Fetcher, legacy: _LegacyList) -> list[Job]:
        url = f"{self.section_url}/jobsearch.ajax"
        headers = {"Origin": f"https://{self.host}", "Referer": self.search_url}
        jobs: dict[str, Job] = {}
        rows_seen = 0
        rows_read = 0
        page = 1
        page_count = 1
        while page <= page_count:
            params = {
                "ftlpageid": legacy.page_id,
                "ftlinterfaceid": _LEGACY_INTERFACE,
                "ftlcompid": "rlPager",
                "jsfCmdId": "rlPager",
                "ftlcompclass": "PagerComponent",
                "ftlcallback": "ftlPager_processResponse",
                "ftlajaxid": f"ftlx{page}",
                "rlPager.currentPage": str(page),
                "dropListSize": str(LEGACY_PAGE_SIZE),
                "dropSortBy": _LEGACY_SORT,
                "lang": "en",
            }
            if legacy.token:
                params["csrftoken"] = legacy.token
            answer = (await fetch.request("POST", url, params=params, headers=headers)).text
            rows, total, page_size = self._check_legacy_answer(answer, page, len(legacy.fields))
            page_count = -(-total // page_size)
            if page_count > MAX_PAGES:
                raise ScraperError(
                    f"Taleo Enterprise ({self.company_slug}) announces "
                    f"{total} postings on {page_count} pages (page guard "
                    f"{MAX_PAGES}); refusing to return a partial list"
                )
            for values in rows:
                row: dict[str, str] = {}
                for name, value in zip(legacy.fields, values, strict=True):
                    row.setdefault(name, value)
                job = self._parse_legacy_row(row)
                if job is not None and job.ats_id:
                    rows_read += 1
                    jobs.setdefault(job.ats_id, job)
            rows_seen += len(rows)
            page += 1
        if rows_read < math.ceil(rows_seen * MIN_COVERAGE):
            raise ScraperError(
                f"Taleo Enterprise ({self.company_slug}) could read only "
                f"{rows_read} of the {rows_seen} postings listed"
            )
        return list(jobs.values())

    def _check_legacy_answer(
        self, answer: str, page: int, width: int
    ) -> tuple[list[list[str]], int, int]:
        """Validate one pager answer.

        Returns its rows (each ``width`` values), the announced number of
        postings and the page size.
        """
        where = f"Taleo Enterprise ({self.company_slug}) page {page}"
        parts = answer.split(_PART_SEPARATOR)
        header = parts[1].split(_FIELD_SEPARATOR) if len(parts) == 4 else []
        if header[:3] != [_LEGACY_INTERFACE, "rlPager", _LEGACY_LIST]:
            raise ScraperError(f"{where}: the pager answered no job list")
        pairs = parts[3].split(_FIELD_SEPARATOR)
        state = dict(zip(pairs[::2], pairs[1::2], strict=False))
        if state.get("ftlerrors"):
            raise ScraperError(f"{where}: the pager answered an error")
        current = state.get("rlPager.currentPage")
        if current != str(page):
            raise ScraperError(f"{where}: the pager answered page {current!r}")
        total = _count(state.get(f"{_LEGACY_LIST}.nbElements"))
        size = _count(state.get(f"{_LEGACY_LIST}.size"))
        if total is None or not size:
            raise ScraperError(f"{where}: the pager answered no posting count")
        values = parts[2].split(_FIELD_SEPARATOR) if parts[2] else []
        if len(values) % width:
            raise ScraperError(
                f"{where}: {len(values)} values do not make rows of {width}"
            )
        rows = [values[i : i + width] for i in range(0, len(values), width)]
        return rows, total, size

    def _parse_legacy_row(self, row: dict[str, str]) -> Job | None:
        number = _legacy_text(row.get("reqlistitem.no"))
        contest = _legacy_text(row.get("reqlistitem.contestnumber"))
        key = contest or number
        title = _legacy_text(row.get("reqlistitem.title"))
        if not key or not title:
            return None
        posted = _legacy_text(row.get("reqlistitem.postingdate"))
        return Job(
            url=f"{self.section_url}/jobdetail.ftl?job={quote(key, safe='')}&lang=en",
            title=title,
            company=self.company_name or self.zone,
            ats_type=ATSType.TALEO_ENTERPRISE,
            ats_id=f"{self.zone}:{key}",
            requisition_id=contest,
            location=_legacy_places(row.get("reqlistitem.basiclocations")),
            posted_at=_parse_date(posted) if posted else None,
            fetched_at=datetime.now(UTC),
            raw={"jobId": number, "contestNo": contest},
        )

    async def _walk(self, fetch: Fetcher, portal: str) -> list[Job]:
        url = (
            f"https://{self.host}/careersection/rest/jobboard/searchjobs"
            f"?lang=en&portal={portal}"
        )
        headers = {
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "X-Requested-With": "XMLHttpRequest",
            "Origin": f"https://{self.host}",
            "Referer": f"{self.section_url}/jobsearch.ftl?lang=en",
            # Posting dates are formatted for the caller's time zone.
            "tz": "GMT+00:00",
            "tzname": "UTC",
        }
        jobs: dict[str, Job] = {}
        # Every row listed so far, readable or not.
        listed: set[str] = set()
        page_count = 1
        rows_seen = 0
        rows_read = 0
        page = 1
        while True:
            payload = await fetch.post_json(
                url, json=_search_payload(page), headers=headers
            )
            rows, total, page_size = self._check_payload(payload, page)
            # Integer division: the total is whatever the response says.
            page_count = max(page_count, -(-total // page_size))
            if page_count > MAX_PAGES:
                raise ScraperError(
                    f"Taleo Enterprise ({self.company_slug}) announces "
                    f"{total} postings on {page_count} pages (page guard "
                    f"{MAX_PAGES}); refusing to return a partial list"
                )
            identities = [_identity(row) for row in rows]
            # Within the announced pages there is no early exit: a short
            # or empty page can have postings after it. Past them, the
            # walk goes on only while a page lists a row not listed
            # before (see the module docstring); the page that ends it is
            # the last page again, or an empty one, and is not counted.
            # Rows are compared as listed, not as parsed, so a page of
            # new rows that cannot be read does not pass for the end.
            if page > page_count and listed.issuperset(identities):
                break
            listed.update(identities)
            readable = 0
            for row in rows:
                job = self._parse_row(row)
                if job is not None and job.ats_id:
                    readable += 1
                    jobs.setdefault(job.ats_id, job)
            rows_seen += len(rows)
            rows_read += readable
            if page > MAX_PAGES:
                raise ScraperError(
                    f"Taleo Enterprise ({self.company_slug}) still lists new "
                    f"rows at page {page} (page guard {MAX_PAGES}); "
                    f"refusing to return a partial list"
                )
            page += 1
        # A requisition can come back on more than one page, so the rows
        # are counted, not the distinct postings.
        if rows_read < math.ceil(rows_seen * MIN_COVERAGE):
            raise ScraperError(
                f"Taleo Enterprise ({self.company_slug}) could read only "
                f"{rows_read} of the {rows_seen} postings listed"
            )
        return list(jobs.values())

    def _check_payload(
        self, payload: object, page: int
    ) -> tuple[list[dict[str, Any]], int, int]:
        """Validate one search response.

        Returns its rows, the announced total and the page size.
        """
        if not isinstance(payload, dict):
            raise ScraperError(
                f"Taleo Enterprise ({self.company_slug}) page {page}: "
                f"expected a JSON object"
            )
        if payload.get("careerSectionUnAvailable") is True:
            raise CompanyNotFoundError(
                f"Taleo Enterprise ({self.company_slug}): career section is "
                f"not available"
            )
        rows = payload.get("requisitionList")
        paging = payload.get("pagingData")
        total = paging.get("totalCount") if isinstance(paging, dict) else None
        if (
            not isinstance(rows, list)
            or isinstance(total, bool)
            or not isinstance(total, int)
            or total < 0
        ):
            raise ScraperError(
                f"Taleo Enterprise ({self.company_slug}) page {page}: "
                f"response has no posting list or total"
            )
        if any(not isinstance(row, dict) for row in rows):
            raise ScraperError(
                f"Taleo Enterprise ({self.company_slug}) page {page}: "
                f"a posting is not a JSON object"
            )
        current = paging.get("currentPageNo")
        if (
            isinstance(current, int)
            and not isinstance(current, bool)
            and current != page
        ):
            raise ScraperError(
                f"Taleo Enterprise ({self.company_slug}) answered page "
                f"{current} when asked for page {page}"
            )
        size = paging.get("pageSize")
        page_size = (
            size
            if isinstance(size, int) and not isinstance(size, bool) and size > 0
            else PAGE_SIZE
        )
        return rows, total, page_size

    def _parse_row(self, row: dict[str, Any]) -> Job | None:
        contest = _text(row.get("contestNo"))
        key = contest or _text(row.get("jobId"))
        columns = row.get("column")
        if not key or not isinstance(columns, list) or not columns:
            return None
        title_index = row.get("linkedColumn")
        if (
            not isinstance(title_index, int)
            or isinstance(title_index, bool)
            or not 0 <= title_index < len(columns)
        ):
            # No title position named: the row is not read, and counts
            # against the coverage floor.
            return None
        title = _text(columns[title_index])
        if not title:
            return None

        named = row.get("locationsColumns")
        location_indexes = [
            index
            for index in (named if isinstance(named, list) else [])
            if isinstance(index, int)
            and not isinstance(index, bool)
            and 0 <= index < len(columns)
        ]
        places: list[str] = []
        for index in location_indexes:
            for place in _places(columns[index]):
                if place not in places:
                    places.append(place)

        posted_at = None
        for index, value in enumerate(columns):
            if index == title_index or index in location_indexes:
                continue
            posted_at = _parse_date(value)
            if posted_at is not None:
                break

        return Job(
            url=f"{self.section_url}/jobdetail.ftl?job={quote(key, safe='')}&lang=en",
            title=title,
            company=self.company_name or self.zone,
            ats_type=ATSType.TALEO_ENTERPRISE,
            ats_id=f"{self.zone}:{key}",
            requisition_id=contest,
            location="; ".join(places) or None,
            posted_at=posted_at,
            fetched_at=datetime.now(UTC),
            raw={
                "jobId": _text(row.get("jobId")),
                "contestNo": contest,
                "column": [value for value in columns if isinstance(value, str)],
            },
        )

    async def _enrich(
        self, fetch: Fetcher, sem: asyncio.Semaphore, job: Job
    ) -> None:
        # Best-effort: a detail page that fails must not drop the posting.
        async with sem:
            try:
                page = await fetch.get_text(str(job.url))
            except ScraperError:
                return
        description = _description(page)
        if description and not job.description:
            job.description = description
        if job.posted_at is None:
            job.posted_at = _posting_date(
                page, (job.ats_id or "").partition(":")[2], contest=job.requisition_id is not None
            )


def _identity(row: dict[str, Any]) -> str:
    """What tells one listed row from another, readable or not.

    The requisition number, else the job id, else the row's whole content
    (so that a row with neither still reads as the same row when a page
    comes back a second time).
    """
    key = _text(row.get("contestNo")) or _text(row.get("jobId"))
    return key or json.dumps(row, sort_keys=True, default=str)


def _inputs(page: str) -> dict[str, str]:
    """The first value of each named input of a page."""
    found: dict[str, str] = {}
    for tag in _INPUT_RE.findall(page):
        name = _NAME_RE.search(tag)
        value = _VALUE_RE.search(tag)
        if name and name.group(1) not in found:
            found[name.group(1)] = html.unescape(value.group(1)) if value else ""
    return found


def _count(value: str | None) -> int | None:
    return int(value) if value is not None and value.isdigit() else None


def _legacy_text(value: str | None) -> str | None:
    """A pager value: URL-encoded, separators escaped with a backslash."""
    if value is None:
        return None
    return _text(_ESCAPE_RE.sub(r"\1", unquote(value)))


def _legacy_places(value: str | None) -> str | None:
    """A pager row's places, each once: the pager can list a place twice for
    one posting. Only a label made wholly of Country-State-City places is
    split on its commas, so a place that holds a comma is never cut in two."""
    text = _legacy_text(value)
    if text is None:
        return None
    places = [place.strip() for place in text.split(",")]
    if not all(_PAGER_PLACE_RE.fullmatch(place) for place in places):
        return text
    return ", ".join(dict.fromkeys(places))


def _parse_slug(value: str) -> tuple[str, str]:
    """``(host, section)`` from ``zone.taleo.net/section`` or a section URL, on Taleo's host or the customer's own."""
    raw = (value or "").strip()
    if not raw:
        raise ValueError(
            "Taleo Enterprise needs '{zone}.taleo.net/{section}' or a "
            "career-section URL"
        )
    if "://" in raw:
        parsed = urlparse(raw)
        if (
            parsed.scheme != "https"
            or parsed.username
            or parsed.password
            or parsed.port
        ):
            raise ValueError(
                f"Taleo Enterprise URL must be a plain https:// URL, got {value!r}"
            )
        host = parsed.hostname or ""
        match = _SECTION_PATH_RE.match(parsed.path)
        section = match.group(1) if match else ""
    else:
        host, _, section = raw.partition("/")
        section = section.strip("/")
    host = host.lower().rstrip(".")
    if "://" in raw and _OWN_HOST_RE.match(host):
        require_http_url(raw, provider="TaleoEnterpriseScraper")
    elif not _HOST_RE.match(host):
        raise ValueError(
            "Taleo Enterprise host must be '{zone}.taleo.net', or a customer's "
            f"own host in a full section URL, got {value!r}"
        )
    if not _SECTION_RE.match(section) or section == "rest":
        raise ValueError(
            f"Taleo Enterprise career section is missing or invalid in {value!r}"
        )
    return host, section


def _search_payload(page: int) -> dict[str, Any]:
    """The body the search form posts with no keyword and no filter."""

    def empty(names: tuple[str, ...]) -> dict[str, Any]:
        return {
            "searchFilterSelections": [
                {"id": name, "selectedValues": []} for name in names
            ]
        }

    return {
        "multilineEnabled": False,
        "sortingSelection": {
            "sortBySelectionParam": "3",
            "ascendingSortingOrder": "false",
        },
        "fieldData": {"fields": {"KEYWORD": "", "LOCATION": ""}, "valid": True},
        "filterSelectionParam": empty(_BASIC_FILTERS),
        "advancedSearchFiltersSelectionParam": empty(_ADVANCED_FILTERS),
        "pageNo": page,
    }


def _text(value: object) -> str | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        cleaned = _collapse(html.unescape(value))
        return cleaned or None
    return None


def _collapse(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def _places(value: object) -> list[str]:
    """Place names of a location column: a JSON list, or plain text."""
    if not isinstance(value, str):
        return []
    try:
        decoded = json.loads(value)
    except ValueError:
        decoded = value
    items = decoded if isinstance(decoded, list) else [decoded]
    places: list[str] = []
    for item in items:
        place = _text(item)
        if place:
            places.append(place)
    return places


def _parse_date(value: object, formats: tuple[str, ...] = _DATE_FORMATS) -> datetime | None:
    if not isinstance(value, str):
        return None
    cleaned = _collapse(value)
    if not cleaned or len(cleaned) > 30:
        return None
    for fmt in formats:
        try:
            return datetime.strptime(cleaned, fmt).replace(tzinfo=UTC)
        except ValueError:
            continue
    return None


def _drop_closing_dates(jobs: list[Job]) -> None:
    """Leaves the jobs undated when a date of the list is still to come: its
    column is then the section's closing date, on every row. A day of margin
    covers a section whose own day is ahead of UTC."""
    ahead = datetime.now(UTC) + timedelta(days=1)
    if any(job.posted_at is not None and job.posted_at > ahead for job in jobs):
        for job in jobs:
            job.posted_at = None


def _history(page: str) -> list[str]:
    """The values of a detail page's ``initialHistory`` field."""
    tag = _HISTORY_INPUT_RE.search(page)
    value = _VALUE_RE.search(tag.group(0)) if tag else None
    if not value:
        return []
    return [unquote(field) for field in html.unescape(value.group(1)).split(_FIELD_SEPARATOR)]


def _posting_date(page: str, key: str, *, contest: bool = True) -> datetime | None:
    """The day a detail page names as the posting date of requisition ``key``,
    a contest number or, without ``contest``, a job id.

    The closing date is the next value: names and values that do not line up
    on ``key`` give no date.
    """
    fields = _DETAIL_FIELDS_RE.search(page)
    values = _history(page)
    start = next((i for i, value in enumerate(values) if value.startswith(_DETAIL_START)), None)
    if fields is None or start is None:
        return None
    names = _QUOTED_RE.findall(fields.group(1))
    values = values[start:]
    values[0] = values[0].removeprefix(_DETAIL_START)
    # The separator of the next part is in the last value.
    end = next((i for i, value in enumerate(values, 1) if _PART_SEPARATOR in value), None)
    if end is None or end != len(names):
        return None
    values[end - 1] = values[end - 1].partition(_PART_SEPARATOR)[0]
    row: dict[str, str] = {}
    for name, value in zip(names, values, strict=False):
        row.setdefault(name, _text(_ESCAPE_RE.sub(r"\1", value)) or "")
    if not key or key != row.get("reqlistitem.contestnumber" if contest else "reqlistitem.no"):
        return None
    posted = _TIME_OF_DAY_RE.sub("", row.get("reqlistitem.postingdate", ""))
    return _parse_date(posted, (*_DATE_FORMATS, "%b-%d-%Y"))


def _description(page: str) -> str | None:
    """The posting text from a detail page's ``initialHistory`` field."""
    blocks: list[str] = []
    for decoded in _history(page):
        if not decoded.startswith(_RICH_TEXT_PREFIX):
            continue
        text = _plain_text(decoded[len(_RICH_TEXT_PREFIX):])
        # The page repeats each rich-text value.
        if text and text not in blocks:
            blocks.append(text)
    description = "\n\n".join(blocks)[:MAX_DESCRIPTION_CHARS].strip()
    return description or None


def _plain_text(fragment: str) -> str:
    # Field values escape separators with a backslash (``\:``, ``\,``).
    unescaped = _ESCAPE_RE.sub(r"\1", fragment)
    with_breaks = _BLOCK_END_RE.sub("\n", unescaped)
    text = html.unescape(_TAG_RE.sub(" ", with_breaks))
    lines = [_collapse(line) for line in text.splitlines()]
    return "\n".join(line for line in lines if line)
