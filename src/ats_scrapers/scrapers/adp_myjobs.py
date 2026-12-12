"""ADP Recruiting Management career sites on ``myjobs.adp.com``.

A site lives at ``https://myjobs.adp.com/{domain}/cx/job-listing``; this is a
different ADP product from Workforce Now (``adp``). Two public JSON calls
read a site::

    GET https://myjobs.adp.com/public/staffing/v1/career-site/{domain}
        -> the site's settings, with the token the job API wants
    GET https://my.adp.com/.../job-requisitions/apply-custom-filters?$top=100&$skip=N
        -> {"count": total, "jobRequisitions": [...]}, each with its full text

``company_slug`` is the site's domain (``wendys``) or an address on it. Pages
hold at most 100 postings (more answers 502), and the API wants a real time
zone (``UTC`` answers 500). The listing carries the description;
``include_descriptions=False`` drops it.

A posting's ``reqId`` is ADP's item id, unique across employers: the same
requisition listed on two sites of one employer is one posting.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, ClassVar
from urllib.parse import urlsplit

from pydantic import HttpUrl

from ats_scrapers.exceptions import CompanyNotFoundError, ScraperError
from ats_scrapers.models import ATSType, Job, JobLocation
from ats_scrapers.scrapers._job_places import country_from_name, distinct_places, job_location
from ats_scrapers.scrapers._posting_detail import body_text
from ats_scrapers.scrapers._posting_fields import finite_number
from ats_scrapers.scrapers._source_timestamp import source_timestamp
from ats_scrapers.scrapers.adp import _REGION_BY_COUNTRY, _employment_type
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from ats_scrapers.fetch import FetchResponse

HOST = "myjobs.adp.com"
SITE_API = f"https://{HOST}/public/staffing/v1/career-site/{{domain}}"
LISTING_API = (
    "https://my.adp.com/myadp_prefix/mycareer/public/staffing/v1/"
    "job-requisitions/apply-custom-filters"
)
PAGE_SIZE = 100
FIELDS = (
    "reqId,jobTitle,publishedJobTitle,jobDescription,jobQualifications,"
    "workLevelCode,clientRequisitionID,postingDate,requisitionLocations"
)
_DOMAIN = re.compile(r"[a-z0-9][a-z0-9_-]{0,99}")


def site_url(domain: str) -> str:
    return f"https://{HOST}/{domain}/cx/job-listing"


def site_domain(slug: str) -> str:
    """The site's domain from a bare domain or an address on the site."""
    text = slug.strip()
    if "/" in text:
        parts = urlsplit(text if "//" in text else f"https://{text}")
        if (parts.hostname or "").casefold() != HOST:
            raise ScraperError(f"ADP myjobs: {slug!r} is not a {HOST} address")
        text = next((part for part in parts.path.split("/") if part), "")
    domain = text.casefold()
    if not _DOMAIN.fullmatch(domain) or domain == "public":
        raise ScraperError(f"ADP myjobs: invalid site domain {slug!r}")
    return domain


def _site_gone(response: FetchResponse) -> str | None:
    # An unknown domain answers 400 {"message": "Careersite not found"}.
    if response.status_code == 400 and "not found" in response.text.casefold():
        return "no such career site"
    return None


@ScraperRegistry.register(ATSType.ADP_MYJOBS)
class ADPMyJobsScraper(BaseScraper):
    """Scrape one ADP Recruiting Management career site."""

    ats = ATSType.ADP_MYJOBS
    default_headers: ClassVar[dict[str, str]] = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0 Safari/537.36",
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US",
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
            company_slug, timeout=timeout, include_descriptions=include_descriptions, proxy=proxy,
        )
        self.company_slug = site_domain(company_slug)
        self.company_name = " ".join((company_name or "").split()) or None

    async def afetch(self) -> list[Job]:
        async with self.make_fetcher(label=f"ADP myjobs site {self.company_slug!r}") as fetch:
            response = await fetch.request(
                "GET", SITE_API.format(domain=self.company_slug), gone=_site_gone,
            )
            site = response.json()
            if not isinstance(site, dict):
                raise ScraperError(f"ADP myjobs site {self.company_slug!r} answered no settings")
            if site.get("active") is False:
                raise CompanyNotFoundError(f"ADP myjobs site {self.company_slug!r} is inactive")
            token = site.get("myJobsToken")
            if not isinstance(token, str) or not token:
                raise ScraperError(f"ADP myjobs site {self.company_slug!r} gave no job token")
            company = self.company_name or _text(site.get("clientName")) or self.company_slug

            jobs: dict[str, Job] = {}
            skip = 0
            while True:
                payload = await fetch.get_json(
                    LISTING_API,
                    params={
                        "$select": FIELDS, "$top": PAGE_SIZE, "$skip": skip,
                        "$filter": "", "tz": "America/Denver",
                    },
                    headers={"myjobstoken": token},
                )
                rows = payload.get("jobRequisitions") if isinstance(payload, dict) else None
                count = payload.get("count") if isinstance(payload, dict) else None
                if not isinstance(rows, list) or not isinstance(count, int):
                    raise ScraperError(f"ADP myjobs site {self.company_slug!r}: malformed listing")
                if not rows:
                    if skip < count:
                        raise ScraperError(
                            f"ADP myjobs site {self.company_slug!r} listed {skip} of {count} postings"
                        )
                    break
                for row in rows:
                    job = self._job(row, company) if isinstance(row, dict) else None
                    # Pages can shift while they are read: keep the first copy.
                    if job is not None and job.ats_id:
                        jobs.setdefault(job.ats_id, job)
                skip += len(rows)
                if skip >= count:
                    break
        return list(jobs.values())

    def _job(self, row: dict[str, Any], company: str) -> Job | None:
        req_id = _text(row.get("reqId"))
        title = _text(row.get("publishedJobTitle")) or _text(row.get("jobTitle"))
        if not req_id or not req_id.isdigit() or not title:
            return None
        located = [place for item in row.get("requisitionLocations") or [] if (place := _place(item))]
        main = next((place for place in located if place[0].is_primary), located[0] if located else None)
        places = distinct_places(place for place, _ in located)
        # One country only when every place agrees on it.
        countries = {place.country_iso for place, _ in located}
        country = countries.pop() if len(countries) == 1 else None
        lat, lon = (main[1] if main else None) or (None, None)
        text = "" if not self.include_descriptions else "\n\n".join(
            part for part in (body_text(row.get("jobDescription")), body_text(row.get("jobQualifications")))
            if part
        )
        level = _text(row.get("workLevelCode"))
        return Job(
            url=HttpUrl(f"https://{HOST}/{self.company_slug}/cx/job-details?reqId={req_id}"),
            title=title,
            company=company,
            ats_type=self.ats,
            ats_id=req_id,
            location="; ".join(place.label for place in places or []) or None,
            locations=places,
            country_iso=country,
            region=_REGION_BY_COUNTRY.get(country or ""),
            lat=lat,
            lon=lon,
            employment_type=_employment_type(level),
            commitment=level,
            requisition_id=_text(row.get("clientRequisitionID")),
            posted_at=source_timestamp(row.get("postingDate")),
            description=text[:25_000] or None,
            fetched_at=datetime.now(UTC),
        )


def _place(item: object) -> tuple[JobLocation, tuple[float, float] | None] | None:
    """One requisition location and its coordinates. The country comes as an
    alpha-3 code ("USA"); the store name in ``nameCode`` is internal."""
    address = item.get("address") if isinstance(item, dict) else None
    if not isinstance(item, dict) or not isinstance(address, dict):
        return None
    nation, state, geo = (
        value if isinstance(value, dict) else {}
        for value in (address.get("country"), address.get("countrySubdivisionLevel1"), address.get("geoCoordinate"))
    )
    place = job_location(
        city=address.get("cityName"),
        region=state.get("codeValue"),
        country=nation.get("longName"),
        country_code=country_from_name(nation.get("codeValue")),
        primary=item.get("primaryIndicator"),
    )
    if place is None:
        return None
    lat, lon = finite_number(geo.get("latitude")), finite_number(geo.get("longitude"))
    return place, ((lat, lon) if lat is not None and lon is not None else None)


def _text(value: object) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    return " ".join(str(value).split()) or None
