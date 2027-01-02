"""Apple careers, read through the JSON API of jobs.apple.com.

1. ``GET /api/v1/CSRFToken`` gives the token and cookie the search asks for.
2. ``POST /api/v1/search`` lists 20 rows a page, one for each place of a
   position. Only the ``newest`` order lists them all.
3. ``GET /api/v1/jobDetails/{position id}`` gives a posting whole: its text,
   qualifications, places with their state, and the pay range of each US place.
   A closed position answers 404.

A position is one job with all its places.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import httpx

from ats_scrapers.exceptions import DetailFetchError, PostingClosedError, ScraperError
from ats_scrapers.fetch import borrowed_transport, client_options
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers._details import (
    detail_request,
    is_challenge,
    json_text,
    response_error,
    transport_error,
    with_known,
)
from ats_scrapers.scrapers._htmltree import parse_html
from ats_scrapers.scrapers._job_places import country_from_name, distinct_places, job_location
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from collections.abc import Iterable
    from typing import Any, ClassVar

    from ats_scrapers.fetch import Fetcher
    from ats_scrapers.models import JobLocation

BASE_URL = "https://jobs.apple.com"
CSRF_URL = f"{BASE_URL}/api/v1/CSRFToken"
SEARCH_URL = f"{BASE_URL}/api/v1/search"
DETAIL_URL = f"{BASE_URL}/api/v1/jobDetails/{{}}?locale=en-us"
PAGE_SIZE = 20
LIST_CONCURRENCY = 8
# A posting takes 3 to 5 seconds to answer, however many are asked at once.
DETAIL_CONCURRENCY = 25
MAX_DESCRIPTION = 25_000

# 401 is a stale token and 400 a bad payload: another try gives the same.
_HANDLED_4XX = frozenset(range(400, 500)) - {429}
_RAW_FIELDS = (
    "type", "managedPipelineRole", "isMultiLocation", "postExternal", "minimumQualifications",
    "preferredQualifications", "education", "keyQualifications",
)
_CITY_LEVEL = 5
_PLACE_FIELDS = ("location", "country_iso", "region", "lat", "lon")
#: What the API answers, with a 404, for a position the site no longer shows.
_CLOSED = "jobsite.general.serviceError"
_SECTIONS = (
    ("description", "Description"),
    ("responsibilities", "Responsibilities"),
    ("minimumQualifications", "Minimum qualifications"),
    ("keyQualifications", "Key qualifications"),
    ("preferredQualifications", "Preferred qualifications"),
    ("educationAndExperience", "Education & Experience"),
    ("additionalRequirements", "Additional requirements"),
)
_PAY = re.compile(r"base pay range for this role is between \$([\d,]+(?:\.\d+)?) and \$([\d,]+(?:\.\d+)?)(/hr)?")

_LOG = logging.getLogger(__name__)


@ScraperRegistry.register(ATSType.APPLE)
class AppleScraper(BaseScraper):
    """Apple scraper. ``company_slug`` is informational: the jobs are global."""

    ats = ATSType.APPLE

    default_headers: ClassVar[dict[str, str]] = {
        "User-Agent": "Mozilla/5.0",
        "Accept": "application/json",
        "Origin": BASE_URL,
        "Referer": f"{BASE_URL}/en-us/search",
    }

    async def afetch(self) -> list[Job]:
        async with self.make_fetcher() as fetch:
            token = (await fetch.request("GET", CSRF_URL)).headers.get("x-apple-csrf-token")
            if not token:
                raise ScraperError("Apple did not return an x-apple-csrf-token header")
            rows, total = await self._page(fetch, token, 1)
            sem = asyncio.Semaphore(LIST_CONCURRENCY)

            async def page(number: int) -> list[dict[str, Any]]:
                async with sem:
                    return (await self._page(fetch, token, number))[0]

            pages = range(2, math.ceil(total / PAGE_SIZE) + 1)
            for more in await asyncio.gather(*(page(number) for number in pages)):
                rows += more
        # A posting opened or closed meanwhile moves a row or two across pages.
        # A list short of more would read as closed jobs.
        listed = len({str(row.get("id")) for row in rows})
        if listed <= total - PAGE_SIZE // 2:
            raise ScraperError(f"Apple listed {listed} of {total} postings")

        positions: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            positions.setdefault(str(row.get("positionId") or row.get("id") or ""), []).append(row)
        jobs = [self._parse_position(position, group) for position, group in positions.items() if position]
        return await self._with_details(jobs) if self.include_descriptions else jobs

    async def _page(self, fetch: Fetcher, token: str, number: int) -> tuple[list[dict[str, Any]], int]:
        """The rows of a page and the count of all of them."""
        payload = {
            "query": "",
            "filters": {},
            "page": number,
            "locale": "en-us",
            "sort": "newest",
            "format": {"longDate": "MMMM D, YYYY", "mediumDate": "MMM D, YYYY"},
        }
        try:
            response = await fetch.request(
                "POST", SEARCH_URL, json=payload, headers={"X-Apple-CSRF-Token": token}, handled=_HANDLED_4XX,
            )
        except ScraperError as exc:
            raise ScraperError(f"Apple search page {number} failed after retries ({exc})") from exc
        if response.status_code != 200:
            raise ScraperError(f"Apple search returned {response.status_code}: {response.text[:120]}")
        found = response.json().get("res") or {}
        return found.get("searchResults") or [], int(found.get("totalRecords") or 0)

    def _parse_position(self, position: str, rows: list[dict[str, Any]]) -> Job:
        """A position and its places, in the order of their row ids: the order
        of the list changes between reads."""
        rows = sorted(rows, key=lambda row: str(row.get("id") or ""))
        item = rows[0]
        # An evergreen role has the time of the request as its date.
        dates = [] if item.get("managedPipelineRole") else [
            date for row in rows if (date := _parse_iso(row.get("postDateInGMT")))
        ]
        team = item.get("team")
        hours = item.get("standardWeeklyHours")
        timed = isinstance(hours, (int, float)) and hours > 0
        remote = item.get("homeOffice")
        raw = {key: value for key in _RAW_FIELDS if (value := item.get(key)) not in (None, "", [], False)}
        if isinstance(team, dict):
            raw["team"] = team
        return Job(
            url=f"{BASE_URL}/en-us/details/{position}/{item.get('transformedPostingTitle') or 'role'}",
            title=item.get("postingTitle") or "Untitled",
            company="Apple",
            ats_type=ATSType.APPLE,
            ats_id=position,
            locations=_places(place for row in rows for place in row.get("locations") or []),
            is_remote=remote if isinstance(remote, bool) else None,
            team=(team.get("teamName") or team.get("teamCode")) if isinstance(team, dict) else team,
            description=(item.get("jobSummary") or None) if self.include_descriptions else None,
            employment_type=("FULL_TIME" if hours >= 30 else "PART_TIME") if timed else None,
            commitment=f"{int(hours)}h/week" if timed else None,
            requisition_id=str(item.get("reqId") or position),
            posted_at=min(dates, default=None),
            fetched_at=datetime.now(UTC),
            raw=raw or None,
        )

    async def _with_details(self, jobs: list[Job]) -> list[Job]:
        """``jobs`` read whole. One whose posting cannot be read keeps its summary."""
        sem = asyncio.Semaphore(DETAIL_CONCURRENCY)
        async with httpx.AsyncClient(
            timeout=self.timeout, headers=self.default_headers,
            **client_options(self.proxy, transport=borrowed_transport(self.transport) if self.transport else None),
        ) as client:

            async def read(job: Job) -> Job:
                url = DETAIL_URL.format(job.ats_id)
                async with sem:
                    try:
                        return _detailed(job, await client.get(url), url)
                    except (httpx.HTTPError, OSError, DetailFetchError, PostingClosedError) as exc:
                        _LOG.debug("Apple posting %s kept with its summary: %s", job.ats_id, exc)
                        return job

            return list(await asyncio.gather(*(read(job) for job in jobs)))

    def get_description(self, job: Job) -> str | None:
        try:
            return self.get_details(job).description
        except (DetailFetchError, PostingClosedError):
            return None

    def get_details(self, job: Job) -> Job:
        """Read the posting and return a copy of ``job`` filled from it. One
        request, no retry. Raises :class:`PostingClosedError` for a closed one
        and :class:`DetailFetchError` on any other failure."""
        if not job.ats_id:
            raise DetailFetchError("Apple job has no position id", status_code=None, url=str(job.url))
        url = DETAIL_URL.format(job.ats_id)
        try:
            response = detail_request(self, url)
        except httpx.HTTPError as exc:
            raise transport_error("Apple", url, exc) from exc
        return _detailed(job, response, url)


def _detailed(job: Job, response: httpx.Response, url: str) -> Job:
    """``job`` with what its posting says."""
    if response.status_code == 404 and json_text(response, "error") == _CLOSED:
        raise PostingClosedError(f"Apple position {job.ats_id} is closed")
    if response.status_code != 200 or is_challenge(response):
        raise response_error("Apple", url, response, error_code=json_text(response, "error"))
    try:
        answer = response.json()
    except ValueError as exc:
        raise response_error("Apple", url, response, reason="no JSON") from exc
    posting = answer.get("res") if isinstance(answer, dict) else None
    if not isinstance(posting, dict) or str(posting.get("jobNumber")) != job.ats_id:
        raise response_error("Apple", url, response, reason="another posting")
    pay = _pay_texts(posting)
    description = _description(posting, pay)
    if description is None:
        raise response_error("Apple", url, response, reason="a posting without text")
    read = job.model_copy(update={"description": description[:MAX_DESCRIPTION], **_salary(pay)})
    if places := _places(posting.get("locations") or []):
        read = read.model_copy(update={"locations": places, **dict.fromkeys(_PLACE_FIELDS)})
        read = Job.model_validate(read.model_dump())
    if read.posted_at is None:
        read.posted_at = _first_posted(posting)
    return with_known(read, job)


def _places(entries: Iterable[dict[str, Any]]) -> list[JobLocation] | None:
    """The country comes as ``iso-country-USA``. Only the details name the city
    and the state apart; the search gives the level of the place."""
    places = []
    for entry in entries:
        name = (entry.get("name") or "").strip() or None
        country = entry.get("countryName") or None
        places.append(job_location(
            name,
            city=entry.get("city") or (name if entry.get("level") == _CITY_LEVEL else None),
            region=entry.get("stateProvince") or None,
            country=country,
            country_code=country_from_name(str(entry.get("countryID") or "").removeprefix("iso-country-")),
        ))
    return distinct_places(places)


def _pay_texts(posting: dict[str, Any]) -> list[str]:
    """The different pay sections of the places of a posting."""
    texts = []
    for footer in posting.get("postingFooters") or []:
        for section in (footer.get("localizations") or {}).get("en_US") or []:
            if str(section.get("name") or "").startswith("Pay") and section.get("content"):
                texts.append(parse_html(section["content"]).lines())
    return list(dict.fromkeys(texts))


def _salary(texts: list[str]) -> dict[str, Any]:
    """The pay range that all the places of a position share. Places with
    different ranges give the widest one."""
    found = [match for text in texts if (match := _PAY.search(text))]
    if not found or len({match[3] for match in found}) > 1:
        return {}
    low = min(float(match[1].replace(",", "")) for match in found)
    high = max(float(match[2].replace(",", "")) for match in found)
    hourly = bool(found[0][3])
    figure = "{:,.2f}" if hourly else "{:,.0f}"
    return {
        "salary_min": low,
        "salary_max": high,
        "salary_currency": "USD",
        "salary_period": "HOUR" if hourly else "YEAR",
        "salary_summary": f"${figure.format(low)} - ${figure.format(high)} per {'hour' if hourly else 'year'}",
    }


def _first_posted(posting: dict[str, Any]) -> datetime | None:
    """The day a place of an evergreen role was first posted."""
    places = (posting.get("postingPostLocationData") or {}).get("en_US") or {}
    return min(
        (date for place in places.values() if (date := _parse_iso((place or {}).get("postingDate")))),
        default=None,
    )


def _description(posting: dict[str, Any], pay: list[str]) -> str | None:
    """The sections of the page, in its order. Some postings give a section
    only among their localized texts."""
    localized = ((posting.get("localizations") or {}).get("en_US") or {}).get("posting") or {}

    def section(name: str) -> str:
        return (posting.get(name) or localized.get(name) or "").strip()

    parts = [section("jobSummary")]
    parts.extend(f"## {title}\n\n{text}" for name, title in _SECTIONS if (text := section(name)))
    parts = [part for part in parts if part]
    if not parts:
        return None
    return "\n\n".join([*parts, *(f"## Pay & Benefits\n\n{text}" for text in pay)])


def _parse_iso(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
