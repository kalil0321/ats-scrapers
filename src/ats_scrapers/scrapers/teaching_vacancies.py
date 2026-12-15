"""Teaching Vacancies: the Department for Education's jobs in England's schools.

    GET https://teaching-vacancies.service.gov.uk/api/v1/jobs.json?page=N

Each page holds 100 postings as schema.org ``JobPosting`` objects, text
included. Pages are ordered by day alone, so postings of one day repeat on
some pages and are absent from all: about one in eight. The sitemap lists every
live posting, and those the pages left out are read by name
(``/api/v1/jobs/<slug>.json``).

Open Government Licence v3.0: reuse is free with attribution, but nobody may be
charged for contacting, interviewing or hiring a respondent to a listing (terms
for API users).
"""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, ClassVar

from ats_scrapers.exceptions import CompanyNotFoundError, ScraperError
from ats_scrapers.models import ATSType, Job, JobLocation
from ats_scrapers.scrapers._htmltree import parse_html
from ats_scrapers.scrapers._lanes import Lanes
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from ats_scrapers.models import EmploymentType

SITE = "https://teaching-vacancies.service.gov.uk"
API = f"{SITE}/api/v1/jobs"
SITEMAP = f"{SITE}/sitemap.xml"
MAX_PAGES = 1_000
REQUESTS_PER_ADDRESS = 2
# Postings close between the sitemap and their own read.
MIN_COMPLETE = 0.98
_LISTED = re.compile(rf"<loc>\s*{re.escape(SITE)}/jobs/([^<\s/?#]+)\s*</loc>")
_SPACES = re.compile(r"\s+")


@ScraperRegistry.register(ATSType.TEACHING_VACANCIES)
class TeachingVacanciesScraper(BaseScraper):
    """England's public school job service, one feed. ``company_slug`` is ignored."""

    ats = ATSType.TEACHING_VACANCIES
    default_headers: ClassVar[dict[str, str] | None] = {"Accept": "application/json"}

    def __init__(self, company_slug: str = "teaching_vacancies", **kwargs: Any) -> None:
        super().__init__(company_slug, **kwargs)

    async def afetch(self) -> list[Job]:
        jobs: dict[str, Job] = {}

        def absorb(item: dict[str, Any]) -> None:
            job = _parse(item)
            if job is not None and job.ats_id:
                jobs[job.ats_id] = job

        async with Lanes(self, REQUESTS_PER_ADDRESS) as lanes:
            (first, pages), sitemap = await asyncio.gather(_page(lanes, 1), lanes.text(SITEMAP))
            others = await asyncio.gather(*(_page(lanes, number) for number in range(2, pages + 1)))
            for items in (first, *(items for items, _ in others)):
                for item in items:
                    absorb(item)
            listed = set(_LISTED.findall(sitemap))
            for found in await asyncio.gather(*(_one(lanes, slug) for slug in sorted(listed - jobs.keys()))):
                if found is not None:
                    absorb(found)
        if not listed or len(listed & jobs.keys()) < len(listed) * MIN_COMPLETE:
            raise ScraperError(f"Teaching Vacancies: read {len(listed & jobs.keys())} of {len(listed)} listed postings")
        return list(jobs.values())


async def _page(lanes: Lanes, number: int) -> tuple[list[dict[str, Any]], int]:
    """The postings of a page, and how many pages there are."""
    payload = await lanes.json(f"{API}.json", {"page": number})
    pages = int((payload.get("meta") or {}).get("totalPages") or 0)
    return payload.get("data") or [], min(pages, MAX_PAGES)


async def _one(lanes: Lanes, slug: str) -> dict[str, Any] | None:
    try:
        posting: dict[str, Any] = await lanes.json(f"{API}/{slug}.json")
    except CompanyNotFoundError:
        return None
    return posting


def _parse(item: dict[str, Any]) -> Job | None:
    url = str(item.get("url") or "")
    title = _clean(item.get("title"))
    school = item.get("hiringOrganization") or {}
    company = _clean(school.get("name"))
    if not url.startswith(f"{SITE}/jobs/") or not title or not company:
        return None
    labels = [str(label) for label in item.get("employmentType") or []]
    pay = ((item.get("baseSalary") or {}).get("value") or {}).get("value")
    benefits = item.get("jobBenefits")
    raw = {
        "employment_types": labels,
        "role": item.get("occupationalCategory"),
        "school_urn": school.get("identifier"),
        "benefits": parse_html(benefits).lines().strip() if isinstance(benefits, str) else None,
    }
    return Job(
        url=url,
        title=title,
        company=company,
        ats_type=ATSType.TEACHING_VACANCIES,
        ats_id=url.rsplit("/", 1)[-1],
        country_iso="GB",
        region="Europe",
        locations=_places(item.get("jobLocation")) or None,
        language="en",
        salary_summary=_clean(pay) or None,
        salary_currency="GBP" if _clean(pay) else None,
        employment_type=_employment(labels),
        company_website=_website(school.get("sameAs")),
        job_category=_clean(item.get("occupationalCategory")).replace("_", " ") or None,
        description=parse_html(str(item.get("description") or "")).lines().strip() or None,
        posted_at=_time(item.get("datePosted")),
        application_deadline=_time(item.get("validThrough")),
        raw={key: value for key, value in raw.items() if value},
    )


def _clean(value: object) -> str:
    return _SPACES.sub(" ", value).strip() if isinstance(value, str) else ""


def _employment(labels: list[str]) -> EmploymentType | None:
    """The one type every label agrees on: a job open as full or part time has none."""
    if "TEMPORARY" in labels:
        return "TEMPORARY"
    return labels[0] if len(labels) == 1 and labels[0] in ("FULL_TIME", "PART_TIME") else None  # type: ignore[return-value]


def _places(value: object) -> list[JobLocation]:
    places = []
    for place in value if isinstance(value, list) else [value]:
        address = (place or {}).get("address") or {}
        city, region = _clean(address.get("addressLocality")), _clean(address.get("addressRegion"))
        label = ", ".join(part for part in (city, region) if part)
        if label:
            places.append(JobLocation(label=f"{label}, United Kingdom", city=city or None,
                                      region=region or None, country_iso="GB"))
    return places


def _website(value: object) -> str | None:
    text = _clean(value)
    return text if text.startswith(("http://", "https://")) and " " not in text else None


def _time(value: object) -> datetime | None:
    try:
        read = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return read if read.tzinfo else read.replace(tzinfo=UTC)
