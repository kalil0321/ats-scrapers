"""ReachMee career sites (``webNNN.reachmee.com/ext/...``).

A board is named by the address of its job list, which carries the
customer's instance, its number, the site, the site's validator and the
language: ``https://web103.reachmee.com/ext/I018/846/main?site=6&validator=...&lang=SE``.
A job or apply address of the same site names the same board.

The list is one table whose columns each customer picks: always the title,
and as configured the place, the county, the country, the department, the
reference, the kind of employment, the publication date and the closing
date. Each column is read by its field id, whatever its heading says. An open
application or a standing call for interest is left out. Sites
on the older template open a job from its row and name each cell's column. A
job's page carries its full title, its description, its reference number
and, when the employer takes applications online, the link to its form.
``include_descriptions=False`` reads the list alone.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, ClassVar
from urllib.parse import parse_qs, urlsplit

import httpx
from pydantic import HttpUrl

from ats_scrapers.exceptions import (
    CompanyNotFoundError,
    DetailFetchError,
    PostingClosedError,
    ScraperError,
)
from ats_scrapers.models import ATSType, EmploymentType, EngagementType, Job
from ats_scrapers.scrapers._details import detail_request, response_error, transport_error
from ats_scrapers.scrapers._htmltree import parse_html
from ats_scrapers.scrapers._job_places import country_from_name, job_location
from ats_scrapers.scrapers._posting_detail import fill_missing
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from ats_scrapers.fetch import Fetcher
    from ats_scrapers.scrapers._htmltree import Node

logger = logging.getLogger(__name__)

DETAIL_CONCURRENCY = 2

_HOST = re.compile(r"web\d{1,4}\.reachmee\.com")
_PATH = re.compile(r"/ext/(I\d{1,5})/(\d{1,7})(?:/(?:main|job|apply))?/?")
_VALIDATOR = re.compile(r"[0-9a-f]{32}")
_JOB_ID = re.compile(r"\d{1,10}")
_LANG = re.compile(r"[A-Z]{2}")
_DATE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_REDIRECTS = frozenset({301, 302, 303, 307, 308})
_OPENS = re.compile(r"document\.location\s*=\s*'([^']+)'")
# The language a site's code names, as ISO 639-1.
_LANGUAGES = {
    "SE": "sv", "UK": "en", "EN": "en", "NO": "nb", "DK": "da", "FI": "fi", "DE": "de",
    "NL": "nl", "FR": "fr", "ES": "es", "PL": "pl",
}
# Country names a site prints in its own language.
_COUNTRIES = {
    "sverige": "SE", "norge": "NO", "danmark": "DK", "suomi": "FI", "tyskland": "DE",
    "island": "IS", "storbritannien": "GB", "nederländerna": "NL", "polen": "PL",
}
# What a list's script shows when the table has no row.
_EMPTY_TABLE = re.compile(r'"sZeroRecords":("(?:[^"\\]|\\.)*")')
# What a closed posting's page says instead of the posting.
_CLOSED = re.compile(
    r"inte längre tillgänglig|no longer available|ikke lenger tilgjengelig|"
    r"ikke længere tilgængelig|nicht mehr verfügbar|ei ole enää saatavilla",
    re.IGNORECASE,
)
# An open application or a standing call for interest is listed like a job but
# offers none.
_OPEN_APPLICATION = re.compile(
    r"^\s*(?:generell\s+)?intresseanmälan\b|\(intresseanmälan\)|\bspontan\s?ansökan\b|\böppen ansökan\b|\båpen søknad\b|"
    # In English only a title that is the phrase, alone or before a separator:
    # "Open Application Security Engineer" is a job.
    r"^\s*(?:(?:open|general|unsolicited|spontaneous) application|expression of interest)(?:\s*[-–—:(|/,].*)?$",
    re.IGNORECASE,
)
_PERMANENT = re.compile(r"tillsvidare|fast anställning|permanent", re.IGNORECASE)
_FIXED_TERM = re.compile(r"visstid|vikariat|tidsbegränsad|fixed[- ]term|temporary", re.IGNORECASE)
_FULL_TIME = re.compile(r"heltid|full[- ]time", re.IGNORECASE)
_PART_TIME = re.compile(r"deltid|part[- ]time", re.IGNORECASE)

# Field ids of the list's columns.
_ASSIGNMENT = "col-2"
_REFERENCE = "col-3"
_PUBLISHED = "col-5"
_CLOSING = "col-6"
_COUNTRY = "col-7"
_COUNTY = "col-8"
_PLACE = "col-9"
_POSITION = "col-10"
_UNIT = "col-11"
_DEPARTMENT = "col-12"
_FIELD = "col-14"
_EMPLOYMENT = "col-17"


class Board:
    """One ReachMee site: where its list is and how its jobs are named."""

    __slots__ = ("customer", "host", "instance", "lang", "site", "validator")

    def __init__(self, address: str) -> None:
        parts = urlsplit(address.strip())
        query = parse_qs(parts.query)
        host = (parts.hostname or "").lower()
        path = _PATH.fullmatch(parts.path)
        site = (query.get("site") or [""])[0]
        validator = (query.get("validator") or [""])[0].lower()
        lang = (query.get("lang") or ["SE"])[0].upper()
        if (
            parts.scheme != "https" or not _HOST.fullmatch(host) or parts.port
            or parts.username or not path or not site.isdigit() or len(site) > 4
            or not _VALIDATOR.fullmatch(validator) or not _LANG.fullmatch(lang)
        ):
            raise ScraperError(
                "ReachMeeScraper: expected a site's job list address, "
                "https://webNNN.reachmee.com/ext/I000/000/main?site=N&validator=...&lang=SE; "
                f"got {address!r}"
            )
        self.host, self.instance, self.customer = host, path.group(1), path.group(2)
        self.site, self.validator, self.lang = site, validator, lang

    @property
    def base(self) -> str:
        return f"https://{self.host}/ext/{self.instance}/{self.customer}"

    @property
    def list_url(self) -> str:
        return f"{self.base}/main?site={self.site}&validator={self.validator}&lang={self.lang}"

    def page(self, kind: str, job_id: str) -> str:
        return (
            f"{self.base}/{kind}?site={self.site}&lang={self.lang}"
            f"&validator={self.validator}&job_id={job_id}"
        )

    def job_id(self, url: str, kind: str = "job") -> str | None:
        """The id of a job's page (or of another ``kind`` of its pages) on this
        site, or ``None``."""
        parts = urlsplit(url)
        query = parse_qs(parts.query)
        job_id = (query.get("job_id") or [""])[0]
        same_site = (
            parts.scheme == "https"
            and (parts.hostname or "").lower() == self.host
            and parts.path == f"/ext/{self.instance}/{self.customer}/{kind}"
            and (query.get("site") or [""])[0] == self.site
            and (query.get("validator") or [""])[0].lower() == self.validator
        )
        return job_id if same_site and _JOB_ID.fullmatch(job_id) else None

    def apply_link(self, url: str, job_id: str) -> bool:
        """``url`` is the apply form of job ``job_id`` on this site."""
        return self.job_id(url, "apply") == job_id


@ScraperRegistry.register(ATSType.REACHMEE)
class ReachMeeScraper(BaseScraper):
    """Scrape one ReachMee career site."""

    ats = ATSType.REACHMEE

    default_headers: ClassVar[dict[str, str]] = {
        "User-Agent": "Mozilla/5.0",
        "Accept": "text/html,application/xhtml+xml",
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
        self.board = Board(company_slug)
        self.company_slug = self.board.list_url
        self.company_name = " ".join((company_name or "").split()) or None

    async def afetch(self) -> list[Job]:
        async with self.make_fetcher(follow_redirects=False) as fetch:
            response = await fetch.request(
                "GET", self.board.list_url, handled=_REDIRECTS | frozenset({404}),
            )
            if response.status_code == 404:
                raise CompanyNotFoundError(f"ReachMee has no site at {self.board.list_url}")
            if response.status_code in _REDIRECTS:
                target = response.headers.get("location", "")[:200]
                raise ScraperError(f"ReachMee ({self.board.base}) list moved to {target!r}")
            jobs = self._parse_list(response.text)
            if self.include_descriptions:
                await fill_missing(jobs, lambda job: self._detail(fetch, job), DETAIL_CONCURRENCY)
        return jobs

    def get_description(self, job: Job) -> str | None:
        """Fill ``job`` from its page and return the description; ``None``
        when the page cannot be read or the posting is closed."""
        if not job.description:

            async def run() -> None:
                async with self.make_fetcher(follow_redirects=False) as fetch:
                    await self._detail(fetch, job)

            self._run_sync(run())
        return job.description

    def get_details(self, job: Job) -> Job:
        """Read ``job``'s page and return a filled copy; never mutates ``job``.

        Raises :class:`PostingClosedError` when the page says the posting is
        no longer available and :class:`DetailFetchError` on any other answer
        that is not the posting. One request, no retry.
        """
        url = str(job.url)
        if self.board.job_id(url) is None:
            raise DetailFetchError(
                f"ReachMee job URL is not a job page of {self.board.base}: {url}",
                status_code=None,
                url=url,
            )
        try:
            response = detail_request(self, url, follow_redirects=False)
        except httpx.HTTPError as exc:
            raise transport_error("ReachMee", url, exc) from exc
        if response.status_code != 200:
            raise response_error("ReachMee", url, response)
        tree = parse_html(response.text)
        if _heading(tree) is None:
            if _CLOSED.search(tree.text()):
                raise PostingClosedError(f"ReachMee posting {url} is no longer available")
            raise response_error("ReachMee", url, response, reason="a page without the posting")
        detail = job.model_copy(deep=True)
        _apply_page(detail, tree, self.board)
        detail.fetched_at = datetime.now(UTC)
        return detail

    def _parse_list(self, page: str) -> list[Job]:
        tree = parse_html(page)
        table = next(
            (node for node in tree.walk() if node.tag == "table" and node.attrs.get("id") == "jobsTable"),
            None,
        )
        if table is None:
            # With no job open, a site may print its notice in place of the table.
            if _shows_no_job(page, tree) or any("jobs-none" in node.classes for node in tree.walk()):
                return []
            raise ScraperError(f"ReachMee ({self.board.base}) returned an unrecognized job list")
        head = next((node for node in table.walk() if node.tag == "thead"), None)
        columns = [cell.attrs.get("id", "") for cell in (head.walk() if head else ()) if cell.tag == "th"]
        company = self.company_name or _site_owner(tree) or self.board.host
        language = _LANGUAGES.get(self.board.lang)
        jobs: dict[str, Job] = {}
        rows = opened = 0
        for body in (node for node in table.walk() if node.tag == "tbody"):
            for row in (node for node in body.children if not isinstance(node, str) and node.tag == "tr"):
                cells = [cell for cell in row.children if not isinstance(cell, str) and cell.tag == "td"]
                # A row that opens no job (an empty list's notice) is no job.
                opens = row.attrs.get("onclick") or any(
                    node.tag == "a" and "job_id=" in node.attrs.get("href", "") for node in row.walk()
                )
                if not cells or not opens:
                    continue
                rows += 1
                # Older sites name each cell's column; newer ones keep the heading order.
                named = {cell.attrs["headers"]: cell for cell in cells if cell.attrs.get("headers")}
                fields = named or dict(zip(columns, cells, strict=False))
                job = self._job(row, fields, company, language)
                if job is not None and _OPEN_APPLICATION.search(job.title):
                    opened += 1
                elif job is not None and job.ats_id is not None:
                    jobs.setdefault(job.ats_id, job)
        if rows > opened and not jobs:
            raise ScraperError(f"ReachMee ({self.board.base}) lists {rows} jobs and none could be read")
        return list(jobs.values())

    def _job(
        self, row: Node, fields: dict[str, Node], company: str, language: str | None,
    ) -> Job | None:
        # A newer site links the title; an older one opens the job from the row
        # and marks the title cell.
        link = next(
            (node for node in row.walk() if node.tag == "a" and self.board.job_id(node.attrs.get("href", ""))),
            None,
        )
        if link is not None:
            job_id, title = self.board.job_id(link.attrs["href"]), link.text()
        else:
            opened = _OPENS.search(row.attrs.get("onclick", ""))
            job_id = self.board.job_id(opened.group(1)) if opened else None
            cell = next((node for node in row.walk() if "comHeader" in node.classes), None)
            title = cell.text() if cell is not None else ""
        if not job_id or not title:
            return None

        def value(column: str) -> str | None:
            cell = fields.get(column)
            text = cell.text() if cell is not None else ""
            return text or None

        place, county, country = value(_PLACE), value(_COUNTY), value(_COUNTRY)
        code = _country(country)
        # A site may show the county or the country without the place.
        located = job_location(place, city=place, region=county, country_code=code)
        kind = value(_EMPLOYMENT)
        employment, engagement = _kind(kind)
        unit, department = value(_UNIT), value(_DEPARTMENT)
        return Job(
            url=self.board.page("job", job_id),
            title=title,
            company=company,
            ats_type=self.ats,
            ats_id=f"{self.board.instance}/{self.board.customer}/{job_id}",
            location=place or (located.label if located else None),
            locations=[located] if located else None,
            country_iso=code,
            department=unit or department,
            team=department if unit else None,
            job_category=value(_FIELD) or value(_POSITION),
            requisition_id=value(_REFERENCE) or value(_ASSIGNMENT),
            commitment=kind,
            employment_type=employment,
            engagement_type=engagement,
            posted_at=_day(fields.get(_PUBLISHED)),
            application_deadline=_day(fields.get(_CLOSING)),
            language=language,
            # The apply form is linked from the job page only when the
            # employer takes applications online.
            apply_url=self.board.page("job", job_id),
            fetched_at=datetime.now(UTC),
        )

    async def _detail(self, fetch: Fetcher, job: Job) -> None:
        """Fill ``job`` from its page; a page that cannot be read leaves it as listed."""
        try:
            response = await fetch.request(
                "GET", str(job.url), handled=_REDIRECTS | frozenset({404, 410}),
            )
        except ScraperError as exc:
            logger.warning("ReachMee job page %s not read: %s", job.url, exc)
            return
        if response.status_code != 200:
            logger.warning("ReachMee job page %s answered HTTP %s", job.url, response.status_code)
            return
        tree = parse_html(response.text)
        if _heading(tree) is None:
            logger.warning("ReachMee job page %s has no posting", job.url)
            return
        try:
            _apply_page(job, tree, self.board)
        except ValueError as exc:  # ValidationError included
            logger.warning("ReachMee job page %s cannot be read: %s", job.url, exc)
            return


def _apply_page(job: Job, tree: Node, board: Board) -> None:
    job_id = board.job_id(str(job.url)) or ""
    heading = _heading(tree)
    # A site may list a shortened title; the page's heading is the posting's
    # own. An older page adds the place to the heading in a span.
    title = _own_text(heading) if heading is not None else ""
    job.title = title or job.title
    apply = next(
        (
            node.attrs["href"] for node in tree.walk()
            if node.tag == "a" and board.apply_link(node.attrs.get("href", ""), job_id)
        ),
        None,
    )
    if apply:
        job.apply_url = HttpUrl(apply)
    body = next(
        (node for node in tree.walk() if {"jobad-body", "jobDescription"} & set(node.classes)), None,
    )
    if body is not None:
        job.description = body.lines()[:25_000] or job.description
    for node in tree.walk():
        # The reference is printed after its label; a site may print the
        # place in the same style without one.
        label = node.find("span") if "extid" in node.classes else None
        if label is not None and not job.requisition_id:
            job.requisition_id = node.text().removeprefix(label.text()).strip() or None


def _own_text(node: Node) -> str:
    """The text of ``node`` outside its child elements, or all of it when it has none."""
    own = " ".join(" ".join(child.split()) for child in node.children if isinstance(child, str))
    return " ".join(own.split()) or node.text()


def _shows_no_job(page: str, tree: Node) -> bool:
    """Whether the page's job list holds only the site's own words for an
    empty table, which its script names in the site's language."""
    named = _EMPTY_TABLE.search(page)
    shown = next((node for node in tree.walk() if node.attrs.get("id") == "mainjoblist"), None)
    if named is None or shown is None:
        return False
    try:
        notice = str(json.loads(named.group(1))).strip()
    except ValueError:
        # A script's string can hold escapes that JSON has not (\\x27).
        return False
    return bool(notice) and shown.text().strip() == notice


def _heading(tree: Node) -> Node | None:
    """The posting's heading: marked on a newer site (an ``h1`` or an ``h2``),
    the page's only ``h1`` on an older site, whose job pages have a
    ``jobPage`` body."""
    older = any(node.tag == "body" and "jobPage" in node.classes for node in tree.walk())
    return next(
        (
            node for node in tree.walk()
            if node.attrs.get("id") == "jobad-heading" or (older and node.tag == "h1")
        ),
        None,
    )


def _site_owner(tree: Node) -> str | None:
    """The employer a page's title names before its first bar: ``Ludvika kommun | Lediga jobb``."""
    title = tree.find("title")
    name = title.text().split("|")[0].strip() if title is not None else ""
    return name or None


def _country(name: str | None) -> str | None:
    if not name:
        return None
    return _COUNTRIES.get(name.strip().casefold()) or country_from_name(name, alpha3=False)


def _kind(label: str | None) -> tuple[EmploymentType | None, EngagementType | None]:
    if not label:
        return None, None
    full, part = bool(_FULL_TIME.search(label)), bool(_PART_TIME.search(label))
    employment: EmploymentType | None = ("FULL_TIME" if full else "PART_TIME") if full != part else None
    engagement: EngagementType | None = None
    if _FIXED_TERM.search(label):
        engagement = "fixed_term"
    elif _PERMANENT.search(label):
        engagement = "permanent"
    return employment, engagement


def _day(cell: Node | None) -> datetime | None:
    """A date the list prints as ``YYYY-MM-DD``."""
    match = _DATE.search(cell.text()) if cell is not None else None
    if match is None:
        return None
    try:
        return datetime(int(match.group(1)), int(match.group(2)), int(match.group(3)), tzinfo=UTC)
    except ValueError:
        return None
