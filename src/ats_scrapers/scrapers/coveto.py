"""coveto career portals (``{portal}.coveto.de``).

A portal lists its open jobs 25 to a page, as cards or as a table, each with
its title, its place of work and its reference number or category; an open
application listed among them is left out. A job page carries the posting as schema.org data: the
description, the dates, the address and the employer's name. The application
form is linked, not read.
``include_descriptions=False`` reads the list alone.

A portal may also be served on the employer's own domain, where the list links
its jobs; the same pages are read from the portal's coveto address.
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, ClassVar
from urllib.parse import urlsplit

import httpx

from ats_scrapers.exceptions import (
    CompanyNotFoundError,
    DetailFetchError,
    PostingClosedError,
    ScraperError,
)
from ats_scrapers.models import ATSType, EmploymentType, Job
from ats_scrapers.scrapers._details import detail_request, response_error, transport_error
from ats_scrapers.scrapers._htmltree import parse_html
from ats_scrapers.scrapers._job_places import distinct_places, job_location
from ats_scrapers.scrapers._posting_detail import body_text, fill_missing, job_posting
from ats_scrapers.scrapers._posting_fields import finite_number
from ats_scrapers.scrapers._slug import require_host_label
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from collections.abc import Coroutine, Iterable

    from ats_scrapers.fetch import Fetcher
    from ats_scrapers.scrapers._htmltree import Node

logger = logging.getLogger(__name__)

LIST_URL = "https://{host}/public/jobs/"
PAGE_CONCURRENCY = 2
DETAIL_CONCURRENCY = 2
MAX_PAGES = 200

_REDIRECTS = frozenset({301, 302, 303, 307, 308})
# The number ends the page name, after "job-" or a word of the title.
_JOB_PATH = re.compile(r"^/job-(?:[^/]*-)?(\d{1,9})\.html$")
_CARD_ID = re.compile(r"^coveto_job_id_(\d{1,9})$")
_PAGE = re.compile(r"[?&]page=(\d{1,4})\b")
_REFERENCE = re.compile(r"#\s*(\S+)")
# An open application ("Initiativbewerbung") is listed like a job but offers none.
_OPEN_APPLICATION = re.compile(
    r"\binitiativ(?:e|-)?\s*-?\s*bewerb|\binitiativstelle\b|^\s*initiativ\s*$|"
    r"\bspontanbewerbung|\bopen application\b|\bunsolicited application\b",
    re.IGNORECASE,
)
# What a removed posting's page (a 404) says.
_GONE = "Stelle nicht gefunden"
# The two list templates a portal can use: cards, or a table.
_LISTS = ("coveto_jobs_liste", "coveto_jobs_table")
_EMPLOYMENT: dict[str, EmploymentType] = {
    "FULL_TIME": "FULL_TIME",
    "PART_TIME": "PART_TIME",
    "CONTRACTOR": "CONTRACT",
    "TEMPORARY": "TEMPORARY",
    "INTERN": "INTERN",
}


@ScraperRegistry.register(ATSType.COVETO)
class CovetoScraper(BaseScraper):
    """Scrape one public coveto career portal."""

    ats = ATSType.COVETO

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
        self.company_slug = require_host_label(company_slug, provider="CovetoScraper").lower()
        if self.company_slug in {"www", "app"}:
            raise ScraperError("CovetoScraper requires a portal's own name, such as 'k12345'")
        self.host = f"{self.company_slug}.coveto.de"
        self.company_name = " ".join((company_name or "").split()) or self.company_slug

    async def afetch(self) -> list[Job]:
        # A portal whose name no longer resolves is gone.
        async with self.make_fetcher(follow_redirects=False, missing_host_not_found=True) as fetch:
            first = await self._page(fetch, 1)
            pages = [first]
            last = _last_page(parse_html(first))
            if last > MAX_PAGES:
                # A list cut short would pass for a complete one.
                raise ScraperError(f"coveto ({self.host}) lists more than {MAX_PAGES} pages of jobs")
            if last > 1:
                semaphore = asyncio.Semaphore(PAGE_CONCURRENCY)

                async def read(number: int) -> str:
                    async with semaphore:
                        return await self._page(fetch, number)

                pages += await _together(read(number) for number in range(2, last + 1))
            jobs: dict[str, Job] = {}
            cards = opened = 0
            for page in pages:
                for card in _cards(parse_html(page)):
                    cards += 1
                    job = self._job(card)
                    if job is not None and _OPEN_APPLICATION.search(job.title):
                        opened += 1
                    elif job is not None and job.ats_id is not None:
                        jobs.setdefault(job.ats_id, job)
            if cards and not jobs and cards > opened:
                raise ScraperError(f"coveto ({self.host}) lists {cards} jobs and none could be read")
            found = list(jobs.values())
            if self.include_descriptions:
                await fill_missing(found, lambda job: self._detail(fetch, job), DETAIL_CONCURRENCY)
        return found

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

        Raises :class:`PostingClosedError` when the portal answers that the
        posting is not found and :class:`DetailFetchError` on any other answer
        that is not the posting. One request, no retry.
        """
        url = str(job.url)
        parts = urlsplit(url)
        if (parts.hostname or "").lower() != self.host or not _JOB_PATH.match(parts.path):
            raise DetailFetchError(
                f"coveto job URL is not a job page of {self.host}: {url}", status_code=None, url=url,
            )
        try:
            response = detail_request(self, url, headers=self.default_headers, follow_redirects=False)
        except httpx.HTTPError as exc:
            raise transport_error("coveto", url, exc) from exc
        if response.status_code == 404 and _GONE in response.text:
            raise PostingClosedError(f"coveto posting {url} is gone")
        if response.status_code != 200:
            raise response_error("coveto", url, response)
        posting = job_posting(response.text)
        if not posting:
            raise response_error("coveto", url, response, reason="a page without the posting")
        detail = job.model_copy(deep=True)
        try:
            _apply_posting(detail, posting)
        except (AttributeError, TypeError, ValueError) as exc:  # ValidationError included
            raise response_error("coveto", url, response, reason="a malformed posting") from exc
        detail.fetched_at = datetime.now(UTC)
        return detail

    async def _page(self, fetch: Fetcher, number: int) -> str:
        url = LIST_URL.format(host=self.host)
        response = await fetch.request(
            "GET", url, params={"page": number} if number > 1 else None,
            handled=_REDIRECTS | frozenset({404}),
        )
        if response.status_code == 404 and number == 1:
            raise CompanyNotFoundError(f"coveto has no public job list at {self.host}")
        if response.status_code != 200 or not any(marker in response.text for marker in _LISTS):
            raise ScraperError(
                f"coveto ({self.host}) page {number} of the list is not a job list "
                f"({response.status_code})"
            )
        return response.text

    def _job(self, card: Node) -> Job | None:
        if card.tag == "tr":
            # A table row: the title links the job, which carries the number.
            link = next((n for n in card.walk() if "coveto_jobs_table__link" in n.classes), None)
            title = link.text() if link is not None else None
            card_id = None
            place = _part(card, "einsatzort")
            category = _part(card, "kategorie")
            reference = None
        else:
            card_id = next((m.group(1) for c in card.classes if (m := _CARD_ID.match(c))), None)
            link = next((node for node in card.walk() if node.tag == "a"), None)
            title = _part(card, "coveto_job_stellenname")
            place_node = next((n for n in card.walk() if "coveto_job_einsatzort" in n.classes), None)
            place = None
            if place_node is not None:
                label = _part(place_node, "coveto_job_einsatzort_label") or ""
                place = place_node.text().removeprefix(label).strip() or None
            category = None
            reference = _REFERENCE.search(_part(card, "coveto_job_id") or "")
        path = urlsplit(link.attrs.get("href", "")).path if link is not None else ""
        match = _JOB_PATH.match(path)
        if not match or not title or (card_id is not None and match.group(1) != card_id):
            return None
        card_id = match.group(1)
        url = f"https://{self.host}{path}"
        return Job(
            url=url,
            title=title,
            company=self.company_name,
            ats_type=self.ats,
            # Numbers count up within each portal.
            ats_id=f"{self.company_slug}/{card_id}",
            location=place,
            job_category=category,
            requisition_id=reference.group(1) if reference else None,
            apply_url=f"https://{self.host}/public/bewerbung/?id={card_id}",
            fetched_at=datetime.now(UTC),
        )

    async def _detail(self, fetch: Fetcher, job: Job) -> None:
        """Fill ``job`` from its page; a page that cannot be read leaves it as listed."""
        try:
            response = await fetch.request(
                "GET", str(job.url), handled=_REDIRECTS | frozenset({404, 410}),
            )
        except ScraperError as exc:
            logger.warning("coveto job page %s not read: %s", job.url, exc)
            return
        posting = job_posting(response.text) if response.status_code == 200 else {}
        if not posting:
            logger.warning("coveto job page %s has no posting (HTTP %s)", job.url, response.status_code)
            return
        try:
            _apply_posting(job, posting)
        except (AttributeError, TypeError, ValueError) as exc:  # ValidationError included
            logger.warning("coveto job page %s has a posting that cannot be read: %s", job.url, exc)
            return


async def _together(reads: Iterable[Coroutine[Any, Any, str]]) -> list[str]:
    """Read pages side by side. One failure stops the others before the client closes."""
    tasks = [asyncio.ensure_future(read) for read in reads]
    try:
        return list(await asyncio.gather(*tasks))
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def _last_page(tree: Node) -> int:
    """The highest page the list's pager links."""
    pages = [
        int(match.group(1)) for node in tree.walk()
        if node.tag == "a" and "coveto_jobs__pager__item" in node.classes
        and (match := _PAGE.search(node.attrs.get("href", "")))
    ]
    return max(pages, default=1)


def _cards(tree: Node) -> list[Node]:
    return [
        node for node in tree.walk()
        if (node.tag == "div" and "coveto_job" in node.classes)
        or (node.tag == "tr" and any("coveto_jobs_table__link" in n.classes for n in node.walk()))
    ]


def _part(node: Node, name: str) -> str | None:
    found = next((child for child in node.walk() if name in child.classes), None)
    return (found.text() or None) if found is not None else None


def _apply_posting(job: Job, posting: dict[str, Any]) -> None:
    job.description = body_text(posting.get("description"))[:25_000] or job.description
    job.posted_at = _moment(posting.get("datePosted")) or job.posted_at
    job.application_deadline = _moment(posting.get("validThrough")) or job.application_deadline
    organization = posting.get("hiringOrganization")
    name = organization.get("name") if isinstance(organization, dict) else None
    if isinstance(name, str) and name.strip():
        job.company = " ".join(name.split())
    kind = posting.get("employmentType")
    kinds = [kind] if isinstance(kind, str) else [k for k in kind or [] if isinstance(k, str)]
    types = {_EMPLOYMENT[k.upper()] for k in kinds if k.upper() in _EMPLOYMENT}
    if len(types) == 1:
        job.employment_type = types.pop()
    found = posting.get("jobLocation")
    places = [p for p in (found if isinstance(found, list) else [found]) if isinstance(p, dict)]
    addresses = [p["address"] for p in places if isinstance(p.get("address"), dict)]
    located = distinct_places(
        job_location(
            job.location if len(addresses) == 1 else None,
            city=address.get("addressLocality"),
            region=address.get("addressRegion"),
            country_code=_country(address.get("addressCountry")),
        )
        for address in addresses
    )
    if located:
        job.locations = located
        countries = {place.country_iso for place in located}
        if len(countries) == 1 and None not in countries:
            job.country_iso = countries.pop()
        job.location = job.location or "; ".join(place.label for place in located)
    postal = [a["postalCode"].strip() for a in addresses if isinstance(a.get("postalCode"), str) and a["postalCode"].strip()]
    if len(addresses) == 1 and len(postal) == 1:
        job.raw = {**(job.raw or {}), "postal_code": postal[0]}
    # Coordinates only for a posting with a single place.
    geo = places[0].get("geo") if len(places) == 1 else None
    if isinstance(geo, dict):
        lat, lon = finite_number(geo.get("latitude")), finite_number(geo.get("longitude"))
        if lat is not None and lon is not None and -90 <= lat <= 90 and -180 <= lon <= 180:
            job.lat, job.lon = lat, lon


def _country(value: object) -> object:
    """A country given as text, or as a schema.org Country with a name."""
    return value.get("name") if isinstance(value, dict) else value


def _moment(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
