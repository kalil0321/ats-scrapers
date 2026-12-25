"""EdJoin, California's school job and application service.

``/Home/LoadJobs`` lists every open posting, up to 1,000 a request, sorted by
posting id. A listing whose postings do not add up to its total, or whose
total moves while it is read, is read again once, then fails the read. The
job sitemaps named by ``https://www.edjoin.org/sitemap.xml`` give each
posting its last change; a posting they leave out takes its creation day.
Each posting is read from the schema.org JobPosting on
``/Home/JobPosting/<id>``, again when its title or closing day in the
listing differs from the one read, or when the listing still shows it past
its closing day: the page decides, as an employer can keep a posting open.
Postings past their closing day and pages that are gone or redirect are left
out.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from ats_scrapers.exceptions import ScraperError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers._sitemap_postings import (
    LeftOutError,
    SitemapPostingScraper,
    _Route,
    _Routes,
    clean,
    fill_posting,
    sitemap_children,
    sitemap_entries,
)
from ats_scrapers.scrapers.base import ScraperRegistry

if TYPE_CHECKING:
    from collections.abc import MutableMapping

    from ats_scrapers.fetch import Fetcher, HostPacer

HOST = "www.edjoin.org"
SITE = f"https://{HOST}"
INDEX = f"{SITE}/sitemap.xml"
POSTING = f"{SITE}/Home/JobPosting/"
LISTING = (
    f"{SITE}/Home/LoadJobs?rows={{rows}}&page={{page}}&sort=postingID&sortVal=0&order=desc&keywords=&location="
    "&searchType=all&regions=&jobTypes=&days=0&empType=&catID=0&onlineApps=&recruitmentCenterID=0&stateID=0"
    "&regionID=0&districtID=0&searchID=0"
)
# The listing answers a server error above 1,500 rows.
LISTING_ROWS = 1_000
LISTING_ATTEMPTS = 2
MAX_LISTING_PAGES = 100
MAX_SITEMAPS = 50
_JOB_SITEMAP = re.compile(r"/sitemap/jobs/[0-9]+(?:\.xml)?")
_POSTING_PATH = re.compile(r"/Home/JobPosting/([0-9]+)", re.IGNORECASE | re.ASCII)
_DATE = re.compile(r"/Date\((-?[0-9]+)\)/", re.ASCII)
_US_STATE_CODES = frozenset({
    "AK", "AL", "AR", "AZ", "CA", "CO", "CT", "DC", "DE", "FL", "GA", "HI", "IA", "ID", "IL",
    "IN", "KS", "KY", "LA", "MA", "MD", "ME", "MI", "MN", "MO", "MS", "MT", "NC", "ND", "NE",
    "NH", "NJ", "NM", "NV", "NY", "OH", "OK", "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT",
    "VA", "VT", "WA", "WI", "WV", "WY",
})


@ScraperRegistry.register(ATSType.EDJOIN)
class EdJoinScraper(SitemapPostingScraper):
    """All EdJoin employers in one feed. ``company_slug`` is ignored."""

    ats = ATSType.EDJOIN
    source = "EdJoin"
    unreadable_share = 0.5

    def __init__(
        self,
        company_slug: str = "edjoin",
        *,
        timeout: float = 30.0,
        include_descriptions: bool = True,
        proxy: str | None = None,
        pacer: HostPacer | None = None,
        known: MutableMapping[str, Job] | None = None,
    ) -> None:
        super().__init__(
            SITE,
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=proxy,
            pacer=pacer,
            known=known,
        )
        # Each listed posting's row, by posting URL.
        self._listed: dict[str, dict[str, Any]] = {}

    async def _postings(self, fetch: Fetcher) -> dict[str, tuple[str, datetime | None]]:
        changed = await self._sitemap_changes(fetch)
        rows = await self._listing(fetch)
        postings: dict[str, tuple[str, datetime | None]] = {}
        self._listed = {}
        for posting_id, row in rows.items():
            url = f"{POSTING}{posting_id}"
            self._listed[url] = row
            postings[url] = (posting_id, changed.get(posting_id) or _creation_day(row))
        return postings

    async def _listing(self, fetch: Fetcher) -> dict[str, dict[str, Any]]:
        """Every listed posting's row by posting id, read whole."""
        found = ""
        for _ in range(LISTING_ATTEMPTS):
            rows: dict[str, dict[str, Any]] = {}
            totals: set[int] = set()
            listed = 0
            for page in range(1, MAX_LISTING_PAGES + 1):
                total, data = await self._listing_page(fetch, page)
                totals.add(total)
                if not data:
                    break
                listed += len(data)
                for row in data:
                    rows.setdefault(str(row["postingID"]), row)
            else:
                raise ScraperError(f"EdJoin listing runs past {MAX_LISTING_PAGES} pages")
            if len(totals) == 1 and len(rows) == listed == next(iter(totals)):
                return rows
            found = f"{len(rows)} postings in {listed} rows against a total of {sorted(totals)}"
        raise ScraperError(f"EdJoin listing changed while read: {found}")

    async def _listing_page(self, fetch: Fetcher, page: int) -> tuple[int, list[dict[str, Any]]]:
        url = LISTING.format(rows=LISTING_ROWS, page=page)
        response = await self._send(_Routes([_Route(fetch, self.pacer)]), url, frozenset())
        if response.status_code != 200:
            raise ScraperError(f"EdJoin listing page {page} answered {response.status_code}")
        try:
            body = json.loads(response.text)
        except ValueError as exc:
            raise ScraperError(f"EdJoin listing page {page} is not JSON") from exc
        total = body.get("totalRecords") if isinstance(body, dict) else None
        data = body.get("data") if isinstance(body, dict) else None
        if (
            not isinstance(total, int) or isinstance(total, bool) or total <= 0 or not isinstance(data, list)
            or not all(_posting_row(row) for row in data)
        ):
            raise ScraperError(f"EdJoin listing page {page} is not a listing")
        return total, data

    async def _sitemap_changes(self, fetch: Fetcher) -> dict[str, datetime | None]:
        """Each posting id the job sitemaps list, with its last change."""
        _, index = await self._sitemap(fetch, INDEX, "sitemapindex")
        maps = [
            url for url in sitemap_children(index)
            if (parts := urlsplit(url)).scheme == "https" and parts.netloc.lower() == HOST
            and _JOB_SITEMAP.fullmatch(parts.path)
        ]
        if not maps:
            raise ScraperError(f"EdJoin {INDEX} names no job sitemap")
        if len(maps) > MAX_SITEMAPS:
            raise ScraperError(f"EdJoin {INDEX} names {len(maps)} job sitemaps, limit {MAX_SITEMAPS}")

        changes: dict[str, datetime | None] = {}
        for sitemap in maps:
            _, text = await self._sitemap(fetch, sitemap, "urlset")
            for address, changed in sitemap_entries(text):
                parts = urlsplit(address)
                if parts.scheme != "https" or parts.netloc.lower() not in (HOST, "edjoin.org"):
                    continue
                if match := _POSTING_PATH.fullmatch(parts.path):
                    changes.setdefault(match.group(1), changed)
        return changes

    async def _posting(self, pages: _Routes, url: str, posting_id: str, changed: datetime | None) -> Job | None:
        stored = self.known.get(url) if self.known is not None else None
        row = self._listed.get(url)
        if stored is None or row is None or (_agrees(stored, row) and not _past(row)):
            return await super()._posting(pages, url, posting_id, changed)
        # The listing shows an edit the sitemap does not date, or a posting
        # still listed past its closing day.
        read = await self._read(pages, url, posting_id, changed)
        if read is None:
            return None
        if self.known is not None:
            self.known[url] = read
        job = read.model_copy(deep=True)
        if not self.include_descriptions:
            job.description = None
        return job

    def _posting_id(self, url: str) -> str | None:
        if not url.startswith(POSTING):
            return None
        posting_id = url.removeprefix(POSTING)
        return posting_id if posting_id.isascii() and posting_id.isdigit() else None

    def _fill(self, job: Job, posting: dict[str, Any], page: str, posting_id: str) -> None:
        places = posting.get("jobLocation")
        locations = places if isinstance(places, list) else [places]
        posting = {**posting, "jobLocation": [_place(p) for p in locations if isinstance(p, dict)]}
        fill_posting(job, posting, None)
        if _expired(job):
            raise LeftOutError("is past its closing day")

        identifier = posting.get("identifier")
        value = identifier.get("value") if isinstance(identifier, dict) else None
        if isinstance(value, int) and not isinstance(value, bool):
            job.requisition_id = str(value)

        organization = posting.get("hiringOrganization")
        profile = organization.get("sameAs") if isinstance(organization, dict) else None
        # Some employers link EdJoin's home page, which names no one.
        own_page = isinstance(profile, str) and profile.startswith(f"{SITE}/") and profile.rstrip("/") != SITE
        job.raw = {"employer_page": profile} if own_page else None

    def _keep(self, job: Job) -> bool:
        # The closing day can pass while lastmod stays the same.
        return super()._keep(job) and not _expired(job)


def _posting_row(row: object) -> bool:
    if not isinstance(row, dict):
        return False
    posting_id = row.get("postingID")
    return isinstance(posting_id, int) and not isinstance(posting_id, bool) and posting_id > 0


def _moment(value: object) -> datetime | None:
    match = _DATE.fullmatch(value) if isinstance(value, str) else None
    if match is None or int(match.group(1)) <= 0:
        return None
    return datetime.fromtimestamp(int(match.group(1)) / 1000, UTC)


def _closing_day(row: dict[str, Any]) -> date | None:
    """The listing's closing day, by the UTC date the page's closing time has."""
    until = _moment(row.get("displayUntil"))
    return until.date() if until is not None else None


def _past(row: dict[str, Any]) -> bool:
    until = _closing_day(row)
    return until is not None and until < datetime.now(UTC).date()


def _creation_day(row: dict[str, Any]) -> datetime | None:
    created = _moment(row.get("CreationDate"))
    return datetime(created.year, created.month, created.day, tzinfo=UTC) if created is not None else None


def _agrees(stored: Job, row: dict[str, Any]) -> bool:
    """Whether the posting read before has the listing's title and closing day."""
    title = row.get("positionTitle")
    if isinstance(title, str) and clean(title).casefold() != clean(stored.title).casefold():
        return False
    until = _closing_day(row)
    deadline = stored.application_deadline
    if until is None or deadline is None:
        # A closing day added, or dropped to reopen the posting, is an edit.
        return until is None and deadline is None
    return abs((deadline.date() - until).days) <= 1


def _expired(job: Job) -> bool:
    deadline = job.application_deadline
    return deadline is not None and deadline.date() < datetime.now(UTC).date()


def _place(place: dict[str, Any]) -> dict[str, Any]:
    """A locality can repeat the state already given as the region."""
    address = place.get("address")
    if not isinstance(address, dict) or not isinstance(city := address.get("addressLocality"), str):
        return place
    name, _, state = city.rpartition(",")
    if address.get("addressRegion") and name and state.strip().upper() in _US_STATE_CODES:
        city = name.strip()
    if city.isupper():
        city = city.title()
    return {**place, "address": {**address, "addressLocality": city}}
