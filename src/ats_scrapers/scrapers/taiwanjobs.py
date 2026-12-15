"""TaiwanJobs (台灣就業通): the job bank of Taiwan's Ministry of Labor.

    GET https://free.taiwanjobs.gov.tw/webservice_taipei/Webservice.ashx
        ?city=01&jobno=16&zipno=104&count=1000

Open data (data.gov.tw/dataset/44062) under the Open Government Data License,
Taiwan, v1.0, which allows commercial use with attribution. Each row carries
the full text, so no posting page is read.

An answer holds at most 1,000 rows and no total. A full answer is split: a city
by the 22 job categories, then a category by its subcategories. Every split
must return the rows its parent showed, or the read fails.
"""

from __future__ import annotations

import asyncio
import logging
import re
import xml.etree.ElementTree as ET
from datetime import UTC, datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit

from ats_scrapers.exceptions import ScraperError
from ats_scrapers.models import ATSType, Job, JobLocation
from ats_scrapers.scrapers._lanes import Lanes
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from ats_scrapers.models import SalaryPeriod

log = logging.getLogger(__name__)

API = "https://free.taiwanjobs.gov.tw/webservice_taipei/Webservice.ashx"
CAP = 1_000
# More does not read faster: a large city's answer alone takes about 40 seconds.
REQUESTS_PER_ADDRESS = 2
# The service's own city codes, from its documentation.
CITIES = {
    "01": "台北市", "31": "新北市", "11": "基隆市", "33": "桃園市", "12": "新竹市", "34": "新竹縣",
    "35": "苗栗縣", "13": "台中市", "38": "南投縣", "37": "彰化縣", "39": "雲林縣", "14": "嘉義市",
    "40": "嘉義縣", "15": "台南市", "02": "高雄市", "43": "屏東縣", "32": "宜蘭縣", "45": "花蓮縣",
    "46": "台東縣", "44": "澎湖縣", "23": "金門縣", "24": "連江縣",
}
CATEGORIES = [f"{number:02d}" for number in range(1, 23)]
SUBCATEGORIES = [f"{number:02d}" for number in range(1, 21)] + ["90", "99"]
# Rows that close between a full answer and its split.
MAX_LOST = 0.02
_TAIPEI = timezone(timedelta(hours=8))
# Tags carry their label, in brackets no XML name allows: <CITYNAME（工作地點）>.
_TAG_LABEL = re.compile(r"(</?[A-Z][A-Z0-9_]*)（[^）]*）>")
_PERIODS: dict[str, SalaryPeriod] = {"月薪": "MONTH", "時薪": "HOUR", "日薪": "DAY", "年薪": "YEAR", "部分工時(月薪)": "MONTH"}
# A household hiring for itself: a person's name, not an employer's.
_PERSON = re.compile(r"^.{1,3}(?:小姐|先生|女士|太太)$")


@ScraperRegistry.register(ATSType.TAIWANJOBS)
class TaiwanJobsScraper(BaseScraper):
    """Taiwan's public job bank, one feed. ``company_slug`` is ignored."""

    ats = ATSType.TAIWANJOBS

    def __init__(self, company_slug: str = "taiwanjobs", **kwargs: Any) -> None:
        super().__init__(company_slug, **kwargs)

    async def afetch(self) -> list[Job]:
        async with Lanes(self, REQUESTS_PER_ADDRESS, timeout=max(self.timeout, 90.0)) as lanes:
            cities = await asyncio.gather(*(self._read(lanes, {"city": code}) for code in CITIES))
        rows = {key: row for city in cities for key, row in city.items()}
        jobs = [job for key, row in rows.items() if (job := _parse(key, row)) is not None]
        log.info("TaiwanJobs: %d rows, %d left out", len(rows), len(rows) - len(jobs))
        return jobs

    async def _read(self, lanes: Lanes, query: dict[str, str]) -> dict[str, dict[str, str]]:
        rows = _rows(await lanes.text(API, {**query, "count": CAP}))
        if len(rows) < CAP:
            return rows
        category = query.get("jobno", "")
        if len(category) >= 4:
            raise ScraperError(f"TaiwanJobs: {query} still holds {CAP} rows or more")
        codes = [category + code for code in SUBCATEGORIES] if category else CATEGORIES
        parts = await asyncio.gather(*(self._read(lanes, {**query, "jobno": code}) for code in codes))
        split = {key: row for part in parts for key, row in part.items()}
        lost = len(rows.keys() - split.keys())
        if lost > len(rows) * MAX_LOST:
            raise ScraperError(f"TaiwanJobs: splitting {query} lost {lost} of its {len(rows)} rows")
        return rows | split


def _rows(text: str) -> dict[str, dict[str, str]]:
    try:
        root = ET.fromstring(_TAG_LABEL.sub(r"\1>", text).strip())
    except ET.ParseError as exc:
        raise ScraperError(f"TaiwanJobs returned malformed XML: {exc}") from exc
    rows = {}
    for data in root.iter("Data"):
        row = {cell.tag: (cell.text or "").strip() for cell in data}
        posting = parse_qs(urlsplit(row.get("URL_QUERY", "")).query).get("HIRE_ID")
        if posting:
            rows[posting[0]] = row
    return rows


def _parse(posting: str, row: dict[str, str]) -> Job | None:
    title, company = row.get("OCCU_DESC", ""), row.get("COMPNAME", "")
    closes = _day(row.get("STOP_DATE"), end=True)
    if not title or not company or _PERSON.match(company) or (closes and closes < datetime.now(UTC)):
        return None
    low, high = _number(row.get("NT_L")), _number(row.get("NT_U"))
    period = _PERIODS.get(row.get("SALARYCD", "")) if low or high else None
    place = _place(row.get("CITYNAME", ""))
    raw: dict[str, Any] = {
        "openings": _number(row.get("JOB_PERSON")),
        "shift": row.get("WKTIME"),
        "experience": row.get("EXPERIENCE"),
        "education": row.get("EDGRDESC"),
        "pay_basis": row.get("SALARYCD"),
        "category_code": row.get("CJOB2_COUNT"),
        "subcategory": row.get("CJOB_NAME2"),
    }
    return Job(
        url=row["URL_QUERY"],
        title=title,
        company=company,
        ats_type=ATSType.TAIWANJOBS,
        ats_id=posting,
        country_iso="TW",
        region="Asia",
        locations=[place] if place else None,
        language="zh",
        salary_min=low if period else None,
        salary_max=high if period else None,
        salary_currency="TWD" if period else None,
        salary_period=period,
        employment_type={"全職": "FULL_TIME", "兼職": "PART_TIME"}.get(row.get("WK_TYPE", "")),
        job_category=row.get("CJOB_NAME1") or None,
        description=row.get("JOB_DETAIL") or None,
        source_updated_at=_day(row.get("TRANDATE")),
        application_deadline=closes,
        raw={key: value for key, value in raw.items() if value},
    )


def _place(text: str) -> JobLocation | None:
    """``台北市大安區``: the city, then its district; ``不限`` is anywhere in the city."""
    if not text:
        return None
    city = next((name for name in CITIES.values() if text.startswith(name)), None)
    district = text.removeprefix(city).strip() if city else ""
    # Hsinchu and Chiayi name the city again in place of a district.
    if district in ("不限", city):
        text, district = city or text, ""
    return JobLocation(label=text, city=district or city, region=city, country_iso="TW")


def _number(value: str | None) -> float | None:
    try:
        return float((value or "").replace(",", "")) or None
    except ValueError:
        return None


def _day(value: str | None, *, end: bool = False) -> datetime | None:
    try:
        day = datetime.strptime(value or "", "%Y%m%d").replace(tzinfo=_TAIPEI)
    except ValueError:
        return None
    return (day + timedelta(days=1, seconds=-1) if end else day).astimezone(UTC)
