"""Magnit: the job site of Russia's second food retailer, its own jobs only.

    GET https://rabota.magnit.ru/api/v1/locality?per_page=100&page=N
    GET https://rabota.magnit.ru/api/v1/vacancy?locality_id[]=3047&per_page=100&page=N
    GET https://rabota.magnit.ru/api/v1/vacancy/<id>

A listing takes several cities at once and carries each job's text, pay and
address, but not its city, and a job can be listed in several. The sitemap
names the page of most jobs, and so their city; the day's new ones are not in
it yet, and their own record names it. The site refuses some requests from some
addresses: the scraper reads through its ``retry_routes`` at the same time, and
a refused request goes out again through the next.

Jobs in the occupied territories of Ukraine are left out, and the cities
robots.txt closes.
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, ClassVar

from ats_scrapers.exceptions import CompanyNotFoundError, ScraperError
from ats_scrapers.models import ATSType, Job, JobLocation
from ats_scrapers.scrapers._lanes import Lanes
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from collections.abc import Iterator

log = logging.getLogger(__name__)

SITE = "https://rabota.magnit.ru"
API = f"{SITE}/api/v1"
PAGE_SIZE = 100
REQUESTS_PER_ADDRESS = 4
CITIES_AT_ONCE = 200
# Pages past the 10,000th row of a listing are not known to answer.
JOBS_AT_ONCE = 5_000
# Of each batch's own total: jobs open and close while its pages are read.
MIN_COMPLETE = 0.97
_OCCUPIED = re.compile(
    r"(?:донецк|луганск)\w* (?:народн|респ)|\b[дл]нр\b|(?:запорожск|херсонск)\w* обл|\bкрым респ|\bресп\w*\.? крым\b|\bг\.? севастополь\b|\bсевастополь г\b",
    re.IGNORECASE,
)
# The cities robots.txt closes by name.
_CLOSED = frozenset({
    "alusta", "cernomorskoe", "desna", "gvardeiskoe", "inkerman", "kerc", "lugansk", "mariupol",
    "vinogradovo-golopristanskii", "zaporoze",
})
_SITEMAPS = re.compile(r"<loc>\s*(\S+/sitemap-vacancy-\d+\.xml)\s*</loc>")
_PAGES = re.compile(rf"<loc>\s*{re.escape(SITE)}/([^/<\s]+)/vacancy/([0-9a-f]{{24}})\s*</loc>")


@ScraperRegistry.register(ATSType.MAGNIT)
class MagnitScraper(BaseScraper):
    """Magnit's own jobs, one list. ``company_slug`` is ignored."""

    ats = ATSType.MAGNIT
    default_headers: ClassVar[dict[str, str] | None] = {"Accept": "application/json"}

    def __init__(self, company_slug: str = "magnit", **kwargs: Any) -> None:
        super().__init__(company_slug, **kwargs)

    async def afetch(self) -> list[Job]:
        async with Lanes(self, REQUESTS_PER_ADDRESS, retries=12, retry_base_delay=5.0, max_retry_delay=10.0) as lanes:
            slugs, cities = await asyncio.gather(_city_of_each_job(lanes), _cities(lanes))
            rows: dict[str, dict[str, Any]] = {}
            readable = [city for city in cities.values() if not _left_out(city)]
            for found in await asyncio.gather(*(_jobs(lanes, batch) for batch in _batches(readable))):
                rows.update(found)
            slug_of = {city["id"]: slug for slug, city in cities.items()}
            unnamed = [key for key in rows if key not in slugs]
            for key, city_id in zip(unnamed, await asyncio.gather(*(_city_id(lanes, key) for key in unnamed)), strict=True):
                slugs[key] = slug_of.get(city_id, "")
        if not rows:
            raise ScraperError("Magnit returned no jobs")
        jobs = [job for key, row in rows.items() if (job := _parse(row, cities.get(slugs.get(key, "")))) is not None]
        log.info("Magnit: %d jobs, %d left out", len(rows), len(rows) - len(jobs))
        return jobs


async def _json(lanes: Lanes, url: str, params: list[tuple[str, Any]] | None = None) -> dict[str, Any]:
    payload = await lanes.json(url, params)
    if not isinstance(payload, dict) or not payload.get("success"):
        raise ScraperError(f"Magnit: {url} answered without success")
    return payload


async def _page(lanes: Lanes, url: str, params: list[tuple[str, Any]], number: int) -> tuple[list[dict[str, Any]], int]:
    """The rows of a page, and the rows the whole list announces."""
    payload = await _json(lanes, url, [*params, ("per_page", PAGE_SIZE), ("page", number)])
    return list(payload["results"]), int(payload["meta"]["total"])


async def _rows(lanes: Lanes, url: str, params: list[tuple[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """Every page of a list, read together once the first has said how many."""
    first, total = await _page(lanes, url, params, 1)
    pages = range(2, -(-total // PAGE_SIZE) + 1)
    others = await asyncio.gather(*(_page(lanes, url, params, number) for number in pages))
    return [*first, *(row for rows, _ in others for row in rows)], total


async def _city_of_each_job(lanes: Lanes) -> dict[str, str]:
    sitemaps = _SITEMAPS.findall(await lanes.text(f"{SITE}/sitemap.xml"))
    texts = await asyncio.gather(*(lanes.text(sitemap) for sitemap in sitemaps))
    return {job: slug for text in texts for slug, job in _PAGES.findall(text)}


async def _cities(lanes: Lanes) -> dict[str, dict[str, Any]]:
    """The cities with jobs, by the name their pages carry."""
    rows, _ = await _rows(lanes, f"{API}/locality", [])
    return {city["slug"]: city for city in rows if city.get("vacancies_count")}


async def _city_id(lanes: Lanes, job: str) -> int | None:
    try:
        record = (await _json(lanes, f"{API}/vacancy/{job}"))["results"]
    except CompanyNotFoundError:
        return None
    return (record.get("locality") or {}).get("id")


async def _jobs(lanes: Lanes, cities: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    rows, total = await _rows(lanes, f"{API}/vacancy", [("locality_id[]", city["id"]) for city in cities])
    jobs = {str(row["id"]): row for row in rows}
    if len(jobs) < total * MIN_COMPLETE:
        raise ScraperError(f"Magnit returned {len(jobs)} of {total} jobs")
    return jobs


def _batches(cities: list[dict[str, Any]]) -> Iterator[list[dict[str, Any]]]:
    batch: list[dict[str, Any]] = []
    jobs = 0
    for city in cities:
        if batch and (len(batch) == CITIES_AT_ONCE or jobs + city["vacancies_count"] > JOBS_AT_ONCE):
            yield batch
            batch, jobs = [], 0
        batch.append(city)
        jobs += city["vacancies_count"]
    if batch:
        yield batch


def _left_out(city: dict[str, Any]) -> bool:
    return city["slug"] in _CLOSED or bool(_OCCUPIED.search(city.get("region_human") or ""))


def _parse(row: dict[str, Any], city: dict[str, Any] | None) -> Job | None:
    title, address = _clean(row.get("name")), _clean(row.get("address"))
    if city is None or not title or not row.get("active") or row.get("closed_at"):
        return None
    if _left_out(city) or _OCCUPIED.search(address):
        return None
    job_id = str(row["id"])
    low, high = _amount(row.get("salary_from")), _amount(row.get("salary_to"))
    if low and high and low > high:
        low = high = None
    shop = row.get("company_division_format") or {}
    schedule = [name for item in row.get("schedule") or [] if (name := _clean(item.get("name")))]
    duties = [duty for item in row.get("responsibilities") or [] if (duty := _clean(item))]
    raw = {
        "address": address,
        "store": _clean(row.get("department")),
        "format": _clean(shop.get("name")),
        "schedule": schedule,
        "without_experience": row.get("without_experience") or None,
    }
    region = _clean(city.get("region_human")).split(", ")[0]
    # Moscow and Saint Petersburg are regions of their own.
    label = city["name"] if region.split(" ")[0] in ("", city["name"]) else f"{city['name']}, {region}"
    return Job(
        url=f"{SITE}/{city['slug']}/vacancy/{job_id}",
        title=title,
        company="Magnit",
        ats_type=ATSType.MAGNIT,
        ats_id=job_id,
        country_iso="RU",
        region="Europe",
        locations=[JobLocation(label=label, city=city["name"], region=region or None, country_iso="RU")],
        lat=_coordinate(row.get("latitude"), 90),
        lon=_coordinate(row.get("longitude"), 180),
        language="ru",
        salary_min=low,
        salary_max=high,
        salary_currency="RUB" if low or high else None,
        salary_period="MONTH" if low or high else None,
        employment_type="INTERN" if row.get("intership") else None,
        department=_clean(shop.get("name")) or None,
        description="\n".join([*(f"- {duty}" for duty in duties), *([f"График: {', '.join(schedule)}"] if schedule else [])]) or None,
        posted_at=_time(row.get("created_at")),
        raw={key: value for key, value in raw.items() if value},
    )


def _clean(value: object) -> str:
    return " ".join(value.split()) if isinstance(value, str) else ""


def _amount(value: object) -> float | None:
    try:
        return float(str(value)) or None
    except ValueError:
        return None


def _coordinate(value: object, limit: int) -> float | None:
    read = _amount(value)
    return read if read is not None and abs(read) <= limit else None


def _time(value: object) -> datetime | None:
    try:
        read = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return read if read.tzinfo else read.replace(tzinfo=UTC)
