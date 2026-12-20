"""Paradox job lists on olivia.paradox.ai/co/{slug}/jobs.

Read the site's search results one page at a time. The list gives only the
first 250 characters of each description and the job pages require JavaScript.
Job pages are never read, so descriptions stay empty and
``include_descriptions`` has no effect.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, quote, urlsplit

from pydantic import HttpUrl, ValidationError

from ats_scrapers.exceptions import CompanyNotFoundError, ScraperError
from ats_scrapers.models import ATSType, EmploymentType, Job, JobLocation
from ats_scrapers.resolve import resolve_careers_url
from ats_scrapers.scrapers._job_places import (
    distinct_places,
    job_location,
    label_country,
    workplace_type,
)
from ats_scrapers.scrapers._robots import read_site
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from ats_scrapers.fetch import Fetcher

API_ORIGIN = "https://api.paradox.ai"
LIST_URL = f"{API_ORIGIN}/api/v1/job-list-site/search-job"
SITE_HOST = "olivia.paradox.ai"
PAGE_SIZE = 100

_CITY_REGION = re.compile(
    r"(.+) ([A-Z]{2}) (?:\d{5}(?:-\d{4})?|[A-Z]\d[A-Z] ?\d[A-Z]\d)", re.IGNORECASE
)
_EMPLOYMENT: dict[str, EmploymentType] = {
    "full time": "FULL_TIME",
    "part time": "PART_TIME",
    "contract": "CONTRACT",
    "temporary": "TEMPORARY",
    "intern": "INTERN",
    "internship": "INTERN",
}


@ScraperRegistry.register(ATSType.PARADOX_OLIVIA)
class ParadoxOliviaScraper(BaseScraper):
    """Read one Paradox job list given its slug or an address on the site."""

    ats = ATSType.PARADOX_OLIVIA

    def __init__(
        self,
        company_slug: str,
        *,
        company_name: str | None = None,
        timeout: float = 60.0,
        include_descriptions: bool = True,
        proxy: str | None = None,
    ) -> None:
        super().__init__(
            site_slug(company_slug),
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=proxy,
        )
        self.company_name = _text(company_name) or self.company_slug

    async def afetch(self) -> list[Job]:
        async with self.make_fetcher(follow_redirects=True) as fetch:
            robots = await read_site(fetch, API_ORIGIN, raise_unanswered=True)
        if not robots.allows(LIST_URL):
            raise ScraperError("robots.txt of api.paradox.ai closes the job list")

        jobs: dict[str, Job] = {}
        listed: set[str] = set()
        unlinked: set[str] = set()
        async with self.make_fetcher(follow_redirects=False) as fetch:
            page = 1
            rows, total = await self._page(fetch, page)
            while True:
                before = len(listed) + len(unlinked)
                for row in rows:
                    link = _text(row.get("original_apply_url"))
                    identity = _identity(link, self.company_slug)
                    # The list counts postings even when we cannot publish them.
                    if not identity:
                        key = link or _text(row.get("job_id"))
                        if not key:
                            raise ScraperError(f"Paradox site {self.company_slug} lists an unidentified posting")
                        unlinked.add(key)
                        continue
                    listed.add(identity)
                    if identity not in jobs and (job := self._job(row, identity)):
                        jobs[identity] = job
                found = len(listed) + len(unlinked)
                if found >= total or len(rows) < PAGE_SIZE or found == before:
                    break
                page += 1
                rows, _ = await self._page(fetch, page)
        if found < total:
            raise ScraperError(f"Paradox site {self.company_slug} counts {total} jobs but lists {found}")
        return list(jobs.values())

    async def _page(self, fetch: Fetcher, page: int) -> tuple[list[dict[str, Any]], int]:
        params = {
            "compsite_slug": self.company_slug,
            "language_code": "en",
            "keyword": "*",
            "location": "*",
            "limit": PAGE_SIZE,
            "page": page,
        }
        response = await fetch.request("GET", LIST_URL, params=params, handled={404})
        try:
            payload = response.json()
        except ValueError as exc:
            raise ScraperError(
                f"Paradox site {self.company_slug} returned {response.status_code} without JSON on page {page}"
            ) from exc
        if response.status_code == 404 and isinstance(payload, dict):
            errors = payload.get("errors")
            if isinstance(errors, list) and any(
                isinstance(error, dict) and error.get("code") == 1005 for error in errors
            ):
                raise CompanyNotFoundError(f"Paradox site {self.company_slug} not found")
        if response.status_code != 200:
            raise ScraperError(f"Paradox site {self.company_slug} returned {response.status_code}")
        rows = payload.get("jobs") if isinstance(payload, dict) else None
        total = payload.get("total_jobs") if isinstance(payload, dict) else None
        if (
            not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows)
            or isinstance(total, bool) or not isinstance(total, int) or total < 0
        ):
            raise ScraperError(f"Malformed job list from Paradox site {self.company_slug} on page {page}")
        return rows, total

    def _job(self, row: dict[str, Any], identity: str) -> Job | None:
        title = _text(row.get("job_title"))
        if not title or row.get("is_disabled_application") is True:
            return None
        location, places = _places(row.get("job_full_location") or row.get("location_name") or [])
        try:
            url = HttpUrl(f"https://{SITE_HOST}/co/{self.company_slug}/Job?job_id={quote(identity, safe='')}")
            return Job(
                url=url,
                apply_url=url,
                title=title,
                company=self.company_name,
                ats_type=self.ats,
                ats_id=identity,
                requisition_id=_text(row.get("requisition_id")) or _text(row.get("job_req_id")) or None,
                location=location,
                locations=places,
                workplace_type=workplace_type(location),
                salary_summary=_text(row.get("pay_rate")) or None,
                employment_type=_employment_type(row.get("employment_types")),
                fetched_at=datetime.now(UTC),
            )
        except ValidationError as exc:
            raise ScraperError(f"Malformed Paradox posting {identity}") from exc


def site_slug(value: str) -> str:
    if not isinstance(value, str):
        raise ScraperError("ParadoxOliviaScraper needs a site slug or address")
    if re.fullmatch(r"[A-Za-z0-9_-]+", value):
        return value
    if value.lower().startswith("/co/"):
        value = f"https://{SITE_HOST}{value}"
    if value.lower().startswith("https://"):
        try:
            resolved = resolve_careers_url(value)
        except ValueError as exc:
            raise ScraperError(f"Invalid Paradox site address {value!r}") from exc
        if resolved and resolved.ats == ATSType.PARADOX_OLIVIA:
            return resolved.slug
    raise ScraperError(f"Invalid Paradox site slug or address {value!r}")


def _identity(link: str, slug: str) -> str | None:
    try:
        parts = urlsplit(link)
    except ValueError:
        return None
    if (
        parts.scheme != "https" or parts.netloc.lower() != SITE_HOST
        or parts.path.lower() != f"/co/{slug}/job".lower()
    ):
        return None
    values = parse_qs(parts.query, keep_blank_values=True).get("job_id", [])
    return values[0].strip() if len(values) == 1 else None


def _places(addresses: object) -> tuple[str | None, list[JobLocation] | None]:
    if not isinstance(addresses, list):
        raise ScraperError("Malformed Paradox posting locations")
    labels: list[str] = []
    places: list[JobLocation | None] = []
    for entry in addresses:
        address = _text(entry)
        if not address:
            continue
        parts = address.rsplit(",", 2)
        if len(parts) == 3 and (match := _CITY_REGION.fullmatch(parts[1].strip())):
            place = job_location(city=match[1], region=match[2].upper(), country=parts[2])
        else:
            place = job_location(address, country_code=label_country(address))
        # A work mode alone belongs in the display text.
        labels.append(place.label if place else address)
        places.append(place)
    return "; ".join(dict.fromkeys(labels)) or None, distinct_places(places)


def _employment_type(value: object) -> EmploymentType | None:
    if isinstance(value, list):
        if len(value) != 1:
            return None
        value = value[0]
    return _EMPLOYMENT.get(_text(value).casefold().replace("-", " "))


def _text(value: object) -> str:
    return " ".join(value.replace("\ufeff", "").split()) if isinstance(value, str) else ""
