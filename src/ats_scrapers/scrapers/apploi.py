"""Apploi postings for all employers on ``apply-jobs.apploi.com``.

``/sitemap.xml`` names the numbered sitemaps (``/sitemap/{number}.xml``) of
the open postings. Their text comes from the search behind Apploi's company
pages, ``ats-integrations.apploi.com/search/jobs/``, asked by employer team
id: one request returns up to 1,000 postings, text included. Its order
shifts from one page to the next, so team ids are asked in ranges that fit
one page, and a range that fills it is split in two. A posting is returned
when the sitemap lists it and the search returns it published.

A posting page names the employer of its team (the search names the team);
one is read for each employer no stored page names. Listed postings the
search leaves out are read from their pages. Pages, ``known``, ``pacer`` and
robots.txt are read as :mod:`ats_scrapers.scrapers._sitemap_postings` says.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter, deque
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from pydantic import HttpUrl

from ats_scrapers.exceptions import ScraperError
from ats_scrapers.fetch import HostPacer
from ats_scrapers.models import ATSType, EmploymentType, Job, SalaryPeriod
from ats_scrapers.scrapers._job_places import job_location
from ats_scrapers.scrapers._posting_detail import body_text
from ats_scrapers.scrapers._sitemap_postings import (
    MAX_DESCRIPTION_LEN,
    SitemapPostingScraper,
    clean,
    fill_posting,
    moment,
    sitemap_children,
    sitemap_entries,
)
from ats_scrapers.scrapers.base import ScraperRegistry

if TYPE_CHECKING:
    from collections.abc import Iterable, MutableMapping, Sequence

    from ats_scrapers.fetch import Fetcher

HOST = "apply-jobs.apploi.com"
SITE = f"https://{HOST}"
INDEX = f"{SITE}/sitemap.xml"
MAX_SITEMAPS = 50
SEARCH = "https://ats-integrations.apploi.com/search/jobs/"
SEARCH_PAGE = 1000
# The search refuses a page whose number times its size reaches 10,000.
SEARCH_PAGES = 9
# Team ids one request names: the search host refuses a request line over 4 KB.
TEAM_BATCH = 400
# Ranges asked past the highest team id found: past gaps between team ids
# (14,966 from 3,939 to 18,905 on 25 Dec 2026) and to teams created since.
TEAM_TAIL = 63
SEARCH_RATE = 1.0
# Listed postings the search leaves out (1.2% on 25 Dec 2026), read from their
# pages; more means the search was not read whole.
MISSING_SHARE = 0.03

_JOB_SITEMAP = re.compile(rf"{re.escape(SITE)}/sitemap/[0-9]+\.xml")
_POSTING = re.compile(rf"{re.escape(SITE)}/job/([0-9]+)/?")
_DATA_LAYER = re.compile(r"window\.dataLayer\.push\(\s*(\{.*?\})\s*\)\s*;", re.DOTALL)
_EMPLOYMENT: dict[str, EmploymentType] = {
    "full time": "FULL_TIME",
    "part time": "PART_TIME",
    "per diem": "PART_TIME",
    "contract": "CONTRACT",
    "temporary": "TEMPORARY",
    "internship": "INTERN",
}
_PERIODS: dict[str, SalaryPeriod] = {
    "PER_HOUR": "HOUR", "PER_DAY": "DAY", "PER_WEEK": "WEEK", "PER_MONTH": "MONTH", "PER_YEAR": "YEAR",
}
_COUNTRY = re.compile(r"(?:\b(USA|United States|Canada)|\b[0-9]{5}(?:-[0-9]{4})?)\s*$", re.IGNORECASE)
_US_STATES = frozenset({
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado", "connecticut", "delaware",
    "district of columbia", "florida", "georgia", "hawaii", "idaho", "illinois", "indiana", "iowa", "kansas",
    "kentucky", "louisiana", "maine", "maryland", "massachusetts", "michigan", "minnesota", "mississippi", "missouri",
    "montana", "nebraska", "nevada", "new hampshire", "new jersey", "new mexico", "new york", "north carolina",
    "north dakota", "ohio", "oklahoma", "oregon", "pennsylvania", "rhode island", "south carolina",
    "south dakota", "tennessee", "texas", "utah", "vermont", "virginia", "washington", "west virginia", "wisconsin",
    "wyoming",
})


@ScraperRegistry.register(ATSType.APPLOI)
class ApploiScraper(SitemapPostingScraper):
    """All of Apploi's open postings, regardless of ``company_slug``.

    ``pacer`` paces the sitemaps and posting pages; ``proxies``, ``pacers``
    and ``known`` are taken as :class:`SitemapPostingScraper` takes them.
    """

    ats = ATSType.APPLOI
    source = "Apploi"
    unreadable_share = 0.5

    def __init__(
        self,
        company_slug: str = "apploi",
        *,
        timeout: float = 30.0,
        include_descriptions: bool = True,
        proxy: str | None = None,
        pacer: HostPacer | None = None,
        proxies: Sequence[str | None] | None = None,
        pacers: Sequence[HostPacer | None] | None = None,
        known: MutableMapping[str, Job] | None = None,
    ) -> None:
        super().__init__(
            SITE,
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=proxy,
            pacer=pacer,
            proxies=proxies,
            pacers=pacers,
            known=known,
        )

    async def afetch(self) -> list[Job]:
        async with AsyncExitStack() as stack:
            pages = await self._open_pages(stack)
            postings = await self._postings(pages.first)
            async with self.make_fetcher(pacer=HostPacer(SEARCH_RATE)) as fetch:
                found = await _search(fetch)
            left = {url: posting for url, posting in postings.items() if posting[0] not in found}
            if len(left) > MISSING_SHARE * len(postings):
                raise ScraperError(
                    f"Apploi: the search returns {len(postings) - len(left)} of the {len(postings)}"
                    " postings the sitemaps list",
                )
            groups = {team: _group(row) for row in found.values() if isinstance(team := row.get("team_id"), int)}
            employers = _Employers(groups)
            employers.learn(_stored(self.known))
            read = await self._read_pages(pages, {**left, **employers.samples(postings, found)})
        employers.learn((url, job, True) for url, job in read.items() if job is not None)
        jobs = []
        for url, (posting_id, changed) in postings.items():
            row = found.get(posting_id)
            job = read.get(url) if row is None else self._job(posting_id, row, changed, employers.name(row))
            if job is not None and self._keep(job):
                jobs.append(job)
        return jobs

    async def _postings(self, fetch: Fetcher) -> dict[str, tuple[str, datetime | None]]:
        _, index = await self._sitemap(fetch, INDEX, "sitemapindex")
        maps = [url for url in sitemap_children(index) if _JOB_SITEMAP.fullmatch(url)]
        if not maps:
            raise ScraperError(f"Apploi: {INDEX} names no posting sitemap")
        if len(maps) > MAX_SITEMAPS:
            raise ScraperError(f"Apploi: {INDEX} names {len(maps)} posting sitemaps, at most {MAX_SITEMAPS} expected")
        postings: dict[str, tuple[str, datetime | None]] = {}
        for sitemap in maps:
            _, text = await self._sitemap(fetch, sitemap, "urlset")
            for address, changed in sitemap_entries(text):
                posting_id = self._posting_id(address)
                if posting_id is not None:
                    postings.setdefault(f"{SITE}/job/{posting_id}", (posting_id, changed))
        return postings

    def _posting_id(self, url: str) -> str | None:
        match = _POSTING.fullmatch(url)
        return match.group(1) if match else None

    def _fill(self, job: Job, posting: dict[str, Any], page: str, posting_id: str) -> None:
        fill_posting(job, posting, None)
        raw = _team_fields(page)
        team = raw.get("team")
        if job.company == HOST and isinstance(team, str):
            job.company = team
        job.raw = raw or None

    def _job(self, posting_id: str, row: dict[str, Any], changed: datetime | None, company: str | None) -> Job:
        brand = _text(row.get("brand_name"))
        job = Job(
            url=HttpUrl(f"{SITE}/job/{posting_id}"),
            title=_text(row.get("name")) or posting_id,
            company=company or brand or HOST,
            ats_type=self.ats,
            ats_id=f"{HOST}:{posting_id}",
            source_updated_at=changed,
            posted_at=moment(row.get("published_date")),
            employment_type=_EMPLOYMENT.get((_text(row.get("job_type")) or "").casefold()),
            requisition_id=_text(row.get("job_code")),
            fetched_at=datetime.now(UTC),
        )
        if self.include_descriptions:
            job.description = body_text(row.get("description"))[:MAX_DESCRIPTION_LEN] or None
        state = _text(row.get("state"))
        country = _country(row.get("address")) or ("US" if state and state.casefold() in _US_STATES else None)
        place = job_location(city=row.get("city"), region=state, country_code=country)
        if place is not None:
            job.locations = [place]
            job.location = place.label
            job.country_iso = place.country_iso
        _fill_pay(job, row)
        raw: dict[str, object] = {"team": brand} if brand else {}
        team = row.get("team_id")
        if isinstance(team, int) and not isinstance(team, bool):
            raw["team_id"] = team
        job.raw = raw or None
        return job


def _group(row: dict[str, Any]) -> str:
    """The employer a search row's team belongs to: teams of one employer
    share its logo, apart from the placeholder of those without one."""
    logo = row.get("company_logo_url")
    name = logo.rstrip("/").rsplit("/", 1)[-1] if isinstance(logo, str) else ""
    return f"logo:{name}" if name and not name.startswith("missing") else f"team:{row.get('team_id')}"


def _stored(known: MutableMapping[str, Job] | None) -> Iterable[tuple[str, Job, bool]]:
    """The postings in ``known`` by URL, and whether each still stands: a store
    with ``last`` also gives those due to be read again."""
    last = getattr(known, "last", None)
    for url in list(known or ()):
        try:
            yield url, known[url], True  # type: ignore[index]
        except KeyError:
            if last is not None and (job := last(url)) is not None:
                yield url, job, False


class _Employers:
    """The employer posting pages name for each team, else for its group: the
    name most of its pages give, those due to be read again included, so that
    it does not change with the pages due."""

    def __init__(self, groups: dict[int, str]) -> None:
        self._groups = groups
        self._pages: dict[str, tuple[int, str]] = {}
        self._standing: set[int | str] = set()
        self._names: dict[int | str, str] = {}

    def learn(self, pages: Iterable[tuple[str, Job, bool]]) -> None:
        for url, job, stands in pages:
            team = (job.raw or {}).get("team_id")
            if isinstance(team, int) and job.company != HOST:
                self._pages[url] = (team, job.company)
                if stands:
                    self._standing.update(self._keys(team))
        counts: dict[int | str, Counter[str]] = {}
        for team, company in self._pages.values():
            for key in self._keys(team):
                counts.setdefault(key, Counter())[company] += 1
        self._names = {key: max(names, key=lambda name: (names[name], name)) for key, names in counts.items()}

    def _keys(self, team: int) -> tuple[int | str, ...]:
        group = self._groups.get(team)
        return (team, group) if group else (team,)

    def name(self, row: dict[str, Any]) -> str | None:
        return self._names.get(row.get("team_id")) or self._names.get(_group(row))  # type: ignore[arg-type]

    def samples(
        self, postings: dict[str, tuple[str, datetime | None]], found: dict[str, dict[str, Any]],
    ) -> dict[str, tuple[str, datetime | None]]:
        """A listed posting of each group without a standing page that names its employer."""
        picked: dict[str, tuple[str, datetime | None]] = {}
        groups: set[str] = set()
        for url, posting in postings.items():
            row = found.get(posting[0])
            if row is None or not self._standing.isdisjoint((row.get("team_id"), group := _group(row))):
                continue
            if group not in groups:
                groups.add(group)
                picked[url] = posting
        return picked


async def _search(fetch: Fetcher) -> dict[str, dict[str, Any]]:
    """The published postings the search returns for every team, by id. A
    request that fails, or a team with more postings than the search pages
    through, fails the read: a team left unread would report its postings
    closed."""
    found: dict[str, dict[str, Any]] = {}
    top = 0
    start = 1
    pending: deque[tuple[int, int]] = deque()
    while pending or start <= top + TEAM_TAIL * TEAM_BATCH:
        if not pending:
            pending.append((start, start + TEAM_BATCH - 1))
            start += TEAM_BATCH
        low, high = pending.popleft()
        rows = await _rows(fetch, low, high, 1)
        if len(rows) >= SEARCH_PAGE and low < high:
            middle = (low + high) // 2
            pending.extendleft([(middle + 1, high), (low, middle)])
            continue
        if len(rows) >= SEARCH_PAGE:
            rows = await _team(fetch, low, rows)
        for row in rows:
            team = row.get("team_id")
            if isinstance(team, int) and not isinstance(team, bool):
                top = max(top, team)
            posting_id = str(row.get("id") or "")
            published = row.get("published") is True and row.get("hidden") is False
            if posting_id and published and _text(row.get("name")):
                found[posting_id] = row
    return found


async def _team(fetch: Fetcher, team: int, first: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every posting of one team with more than a page of them, its pages read
    twice: the order shifts between pages, so one pass can skip a posting."""
    rows = list(first)
    for attempt in range(2):
        page, last = 1, first
        if attempt:
            last = await _rows(fetch, team, team, 1)
            rows += last
        while len(last) >= SEARCH_PAGE:
            if page == SEARCH_PAGES:
                raise ScraperError(f"Apploi: team {team} has more postings than the search pages through")
            page += 1
            last = await _rows(fetch, team, team, page)
            rows += last
    return rows


async def _rows(fetch: Fetcher, low: int, high: int, page: int) -> list[dict[str, Any]]:
    params = {
        "language": "en", "page": page, "size": SEARCH_PAGE,
        "teams": ",".join(str(team) for team in range(low, high + 1)),
    }
    body = await fetch.get_json(SEARCH, params=params)
    if not isinstance(body, dict) or body.get("errors") or body.get("elasticsearch_errors"):
        raise ScraperError(f"Apploi: the search for teams {low}-{high} answered with errors")
    data = body.get("data")
    if isinstance(data, dict):
        data = data.get("data")
    if not isinstance(data, list) or not all(isinstance(row, dict) for row in data):
        raise ScraperError(f"Apploi: the search for teams {low}-{high} returned no list")
    return data


def _text(value: object) -> str | None:
    return (clean(value) or None) if isinstance(value, str) else None


def _country(address: object) -> str | None:
    """The country an address ends with; a bare ZIP code is the United States."""
    match = _COUNTRY.search(address) if isinstance(address, str) else None
    if match is None:
        return None
    return "CA" if (match.group(1) or "").casefold() == "canada" else "US"


def _fill_pay(job: Job, row: dict[str, Any]) -> None:
    amounts = [
        float(value)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0
        else None
        for value in (row.get("salary_min"), row.get("salary_max"))
    ]
    period = _PERIODS.get(str(row.get("salary_rate") or ""))
    if period is None or amounts == [None, None] or job.country_iso != "US":
        return
    if amounts[0] is not None and amounts[1] is not None and amounts[0] > amounts[1]:
        return
    job.salary_min, job.salary_max = amounts
    job.salary_currency = "USD"
    job.salary_period = period


def _team_fields(page: str) -> dict[str, object]:
    for match in _DATA_LAYER.finditer(page):
        try:
            data = json.loads(match.group(1))
        except ValueError:
            continue
        raw: dict[str, object] = {}
        team_id = data.get("teamId")
        if isinstance(team_id, int) and not isinstance(team_id, bool):
            raw["team_id"] = team_id
        for field, key in (("teamName", "team"), ("parentTeamName", "parent_team")):
            name = data.get(field)
            if isinstance(name, str) and (name := clean(name)):
                raw[key] = name
        if raw:
            return raw
    return {}
