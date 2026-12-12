"""onapply career sites (``{company}.onapply.de``).

A company's site publishes its open jobs as one JSON feed, the one its career
page widget reads, so a company whose page forwards to its own website is read
the same way. The feed gives each job's title, department, places, kinds of
work and closing date; an open application listed among the jobs is left out.
A job page, on the company's host or on the platform's shared one, carries the
posting as schema.org data: the description, the posting date and the
employer's name. ``include_descriptions=False`` reads the feed alone.
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any, ClassVar
from urllib.parse import urlsplit

import httpx

from ats_scrapers.exceptions import (
    CompanyNotFoundError,
    DetailFetchError,
    PostingClosedError,
    ScraperError,
)
from ats_scrapers.models import ATSType, EmploymentType, EngagementType, Job, JobLocation
from ats_scrapers.scrapers._details import detail_request, response_error, transport_error
from ats_scrapers.scrapers._job_places import (
    country_from_name,
    distinct_places,
    job_location,
    places_text,
)
from ats_scrapers.scrapers._posting_detail import body_text, fill_missing, job_posting
from ats_scrapers.scrapers._slug import require_host_label
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from ats_scrapers.fetch import Fetcher

logger = logging.getLogger(__name__)

FEED_URL = "https://{host}/feed/render.html?format=json"
DETAIL_CONCURRENCY = 4

_REDIRECTS = frozenset({301, 302, 303, 307, 308})
# The platform's host for the job pages of a company that has none of its own.
_SHARED_HOST = "jobad.onapply.de"
_JOB_PATH = re.compile(r"^/details/(\d+)\.html$")
_APPLY_PATH = re.compile(r"^/bewerbung/(\d+)\.html$")
_LOCALE_RE = re.compile(r"([a-z]{2})(?:-[A-Z]{2})?")
# An open application ("Initiativbewerbung", "Initiativstelle") is listed
# like a job but offers none.
_OPEN_APPLICATION = re.compile(
    r"\binitiativ(?:e|-)?\s*-?\s*bewerb|\binitiativstelle\b|^\s*initiativ\s*$|\bspontanbewerbung|"
    # In English only a title that is the phrase, alone or before a separator:
    # "Open Application Security Engineer" is a job.
    r"^\s*(?:open|unsolicited|spontaneous) application(?:\s*[-–:(|].*)?$",
    re.IGNORECASE,
)
# What a closed posting's page says instead of the posting.
_CLOSED = "nicht mehr zu vergeben"
_FULL_TIME = "fullTime"
_PART_TIME = "partTime"
# Kinds of work besides full and part time, as the feed names them.
_KINDS: dict[str, tuple[EmploymentType | None, EngagementType | None]] = {
    "apprenticeship": (None, "apprenticeship"),
    "dualStudy": (None, "apprenticeship"),
    "internship": ("INTERN", "internship"),
    "workingStudent": ("INTERN", "internship"),
    "finalAssignment": ("INTERN", "internship"),
    "freelancer": ("CONTRACT", "independent_contractor"),
}


@ScraperRegistry.register(ATSType.ONAPPLY)
class OnapplyScraper(BaseScraper):
    """Scrape one company's onapply career site."""

    ats = ATSType.ONAPPLY

    default_headers: ClassVar[dict[str, str]] = {
        "User-Agent": "Mozilla/5.0",
        "Accept": "application/json, text/html;q=0.9",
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
        self.company_slug = require_host_label(
            company_slug, provider="OnapplyScraper"
        ).lower()
        self.host = f"{self.company_slug}.onapply.de"
        self.company_name = " ".join((company_name or "").split()) or self.company_slug

    async def afetch(self) -> list[Job]:
        async with self.make_fetcher(follow_redirects=False) as fetch:
            response = await fetch.request(
                "GET", FEED_URL.format(host=self.host), handled=_REDIRECTS | frozenset({404}),
            )
            if response.status_code == 404:
                raise CompanyNotFoundError(f"onapply has no career site {self.host}")
            if response.status_code in _REDIRECTS:
                target = response.headers.get("location", "")[:200]
                raise ScraperError(f"onapply ({self.host}) feed moved to {target!r}")
            try:
                feed = response.json()
            except ValueError as exc:
                raise ScraperError(f"onapply ({self.host}) returned a feed that is not JSON") from exc
            # A company without open jobs is sent an empty list.
            listings = [] if feed == [] else feed.get("listings") if isinstance(feed, dict) else None
            if not isinstance(listings, list):
                raise ScraperError(f"onapply ({self.host}) returned an unrecognized feed")
            jobs: dict[str, Job] = {}
            for listing in listings:
                job = self._job(listing) if isinstance(listing, dict) else None
                if job is not None and job.ats_id is not None:
                    jobs.setdefault(job.ats_id, job)
            if not jobs and any(
                not _OPEN_APPLICATION.search(_text(listing.get("name")) or "")
                for listing in listings if isinstance(listing, dict)
            ):
                raise ScraperError(
                    f"onapply ({self.host}) lists {len(listings)} jobs and none could be read"
                )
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

        Raises :class:`PostingClosedError` when the page says the posting is
        no longer open and :class:`DetailFetchError` on any other answer that
        is not the posting. One request, no retry.
        """
        url = str(job.url)
        if not self._job_page(url):
            raise DetailFetchError(
                f"onapply job URL is not a job page of {self.host}: {url}",
                status_code=None,
                url=url,
            )
        try:
            response = detail_request(self, url, follow_redirects=False)
        except httpx.HTTPError as exc:
            raise transport_error("onapply", url, exc) from exc
        if response.status_code != 200:
            raise response_error("onapply", url, response)
        posting = job_posting(response.text)
        # A posting without its title is not the job's page.
        if not posting or not _text(posting.get("title")):
            if _CLOSED in response.text:
                raise PostingClosedError(f"onapply posting {url} is no longer open")
            raise response_error("onapply", url, response, reason="a page without the posting")
        detail = job.model_copy(deep=True)
        try:
            _apply_posting(detail, posting)
        except (AttributeError, TypeError, ValueError) as exc:  # ValidationError included
            raise response_error("onapply", url, response, reason="a malformed posting") from exc
        detail.fetched_at = datetime.now(UTC)
        return detail

    def _job_page(self, url: str) -> tuple[str, str] | None:
        """The host and id of a job page on the company's host or the
        platform's shared one."""
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        match = _JOB_PATH.match(parts.path)
        if parts.scheme != "https" or host not in (self.host, _SHARED_HOST) or not match:
            return None
        return host, match.group(1)

    def _job(self, listing: dict[str, Any]) -> Job | None:
        title = _text(listing.get("name"))
        page = self._job_page(_text(listing.get("linkJobAd")) or "")
        if not title or not page or _OPEN_APPLICATION.search(title):
            return None
        host, job_id = page
        url = f"https://{host}/details/{job_id}.html"
        apply = urlsplit(_text(listing.get("link")) or "")
        apply_match = _APPLY_PATH.match(apply.path)
        apply_url = (
            f"https://{host}/bewerbung/{job_id}.html"
            if apply_match and apply_match.group(1) == job_id and (apply.hostname or "").lower() == host
            else url
        )
        locale = _text(listing.get("locale")) or ""
        language = _LOCALE_RE.fullmatch(locale)
        places = distinct_places(_place(place, locale) for place in listing.get("locations") or [])
        countries = {place.country_iso for place in places or []}
        kinds = [kind for kind in listing.get("employmentTypes") or [] if isinstance(kind, dict)]
        employment, engagement = _kind([str(kind.get("name") or "") for kind in kinds])
        labels = [
            label for kind in kinds
            if (label := _text(kind.get(f"name_{locale}")) or _text(kind.get("name")))
        ]
        return Job(
            url=url,
            title=title,
            company=self.company_name,
            ats_type=self.ats,
            ats_id=job_id,
            location=places_text(listing.get("city"), places),
            locations=places,
            country_iso=countries.pop() if len(countries) == 1 else None,
            department=_text(listing.get("department")),
            employment_type=employment,
            engagement_type=engagement,
            commitment=" | ".join(labels) or None,
            application_deadline=_day(listing.get("deadline")),
            language=language.group(1) if language else None,
            apply_url=apply_url,
            fetched_at=datetime.now(UTC),
        )

    async def _detail(self, fetch: Fetcher, job: Job) -> None:
        """Fill ``job`` from its page; a page that cannot be read leaves it as listed."""
        try:
            response = await fetch.request(
                "GET", str(job.url), handled=_REDIRECTS | frozenset({404, 410}),
            )
        except ScraperError as exc:
            logger.warning("onapply job page %s not read: %s", job.url, exc)
            return
        posting = job_posting(response.text) if response.status_code == 200 else {}
        if not posting:
            logger.warning("onapply job page %s has no posting (HTTP %s)", job.url, response.status_code)
            return
        try:
            _apply_posting(job, posting)
        except (AttributeError, TypeError, ValueError) as exc:  # ValidationError included
            logger.warning("onapply job page %s has a posting that cannot be read: %s", job.url, exc)
            return


def _apply_posting(job: Job, posting: dict[str, Any]) -> None:
    job.description = body_text(posting.get("description"))[:25_000] or job.description
    job.posted_at = _moment(posting.get("datePosted")) or job.posted_at
    job.application_deadline = job.application_deadline or _moment(posting.get("validThrough"))
    organization = posting.get("hiringOrganization")
    name = _text(organization.get("name")) if isinstance(organization, dict) else None
    if name:
        job.company = name


def _place(place: object, locale: str) -> JobLocation | None:
    if not isinstance(place, dict):
        return None
    return job_location(
        _text(place.get(f"name_{locale}")) or _text(place.get("name")),
        city=place.get("locality"),
        region=place.get("region"),
        country_code=country_from_name(place.get("country_en-US")),
    )


def _kind(names: list[str]) -> tuple[EmploymentType | None, EngagementType | None]:
    """The kind of work a job's labels name. A job offered full or part time
    claims neither; an apprenticeship or internship wins over the hours."""
    for name in names:
        if name in _KINDS:
            return _KINDS[name]
    full, part = _FULL_TIME in names, _PART_TIME in names
    if full != part:
        return ("FULL_TIME" if full else "PART_TIME"), None
    return None, None


def _text(value: object) -> str | None:
    return " ".join(value.split()) or None if isinstance(value, str) else None


def _day(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        day = date.fromisoformat(value.strip())
    except ValueError:
        return None
    return datetime(day.year, day.month, day.day, tzinfo=UTC)


def _moment(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
