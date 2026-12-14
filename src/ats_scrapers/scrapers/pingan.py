"""Ping An (中国平安) careers scraper.

The group publishes the openings of all its companies on its social hiring
page, ``https://talent.pingan.com/recruit/social.html``. The page reads them from
one public endpoint that needs no login::

    POST https://talent.pingan.com/zztj-recruit-talent-webserver/rctt/candidate/position/getPositionList

It takes the page's filters (left empty here), the site's ``tenantId``, and
``pageNum`` / ``pageSize`` (500 a page is accepted). Each row carries the
whole text of an opening (``duty`` and ``qualification``), its city and the
time it last changed, so nothing else is read. An opening's page is
``/recruit/position.html?positionId=…``.

Ping An Bank, Lufax and OneConnect are listed companies of their own: their
openings carry their names. Those of every other unit carry the group's, and
the unit is kept as ``department``.

The list never drops an opening nobody closed: on 13 Dec 2026, 7,204 of its
13,057 openings had not changed since before 2025, among them 2018 intern
and trainee programmes. Openings not changed within ``max_age_days`` (365 by
default, ``None`` for all) are left out.
"""

from __future__ import annotations

import math
import re
from datetime import UTC, datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, ClassVar

from ats_scrapers.exceptions import ScraperError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers._job_places import job_location
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    import httpx

    from ats_scrapers.fetch import Fetcher

LIST_URL = "https://talent.pingan.com/zztj-recruit-talent-webserver/rctt/candidate/position/getPositionList"
POSITION_URL = "https://talent.pingan.com/recruit/position.html?positionId="
BOARD_URL = "https://talent.pingan.com/recruit/social.html"
TENANT = "CHDUIE8QRPG16AJFM2B9NL0OS3TK574"
COMPANY = "Ping An Insurance"
PAGE_SIZE = 500
# Far above what the group publishes (13,057 openings on 13 Dec 2026): a
# total that needs more pages is not believed.
MAX_PAGES = 100
# Openings that close while the pages are read shift the later pages: one
# may be missed. A reading short of more than this share fails.
MIN_COVERAGE = 0.98
MAX_DESCRIPTION_CHARS = 25_000
MAX_AGE_DAYS = 365
OK = "10001"

_UNITS = {"平安银行": "Ping An Bank", "陆控": "Lufax", "金融壹账通": "OneConnect"}
_REGIONS = {"香港": "HK", "澳门": "MO", "台湾": "TW"}
_CHINA_TIME = timezone(timedelta(hours=8))
_ID = re.compile(r"[0-9A-Za-z]{16,64}")


@ScraperRegistry.register(ATSType.PINGAN)
class PingAnScraper(BaseScraper):
    """Scrape the openings of the Ping An group.

    ``company_slug`` is not used: the careers site is one list for the whole
    group.
    """

    ats = ATSType.PINGAN

    def __init__(
        self,
        company_slug: str = "pingan",
        *,
        timeout: float = 30.0,
        include_descriptions: bool = True,
        proxy: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        max_age_days: int | None = MAX_AGE_DAYS,
    ) -> None:
        super().__init__(
            company_slug, timeout=timeout, include_descriptions=include_descriptions, proxy=proxy, transport=transport,
        )
        if max_age_days is not None and max_age_days < 0:
            raise ValueError("max_age_days must be zero or more")
        self.max_age_days = max_age_days

    default_headers: ClassVar[dict[str, str]] = {
        "User-Agent": "Mozilla/5.0 (compatible; ats-scrapers/1.0)",
        "Accept": "application/json;charset=utf-8",
        "Referer": BOARD_URL,
    }

    async def afetch(self) -> list[Job]:
        found: dict[str, dict[str, Any]] = {}
        async with self.make_fetcher() as fetch:
            data = await self._page(fetch, 1)
            total = data["totalCount"]
            pages = math.ceil(total / PAGE_SIZE)
            if pages > MAX_PAGES:
                raise ScraperError(f"Ping An announces {total} openings, more than this scraper believes")
            for page in range(1, pages + 1):
                rows = data["list"] if page == 1 else (await self._page(fetch, page))["list"]
                for row in rows:
                    position = row.get("positionId") if isinstance(row, dict) else None
                    if isinstance(position, str) and _ID.fullmatch(position):
                        found.setdefault(position, row)
        if len(found) < math.ceil(total * MIN_COVERAGE):
            raise ScraperError(f"Ping An announces {total} openings and listed {len(found)}")
        fetched_at = datetime.now(UTC)
        oldest = fetched_at - timedelta(days=self.max_age_days) if self.max_age_days is not None else None
        return [
            job for row in found.values()
            if (job := self._parse_job(row, fetched_at)) is not None
            and (oldest is None or (job.source_updated_at is not None and job.source_updated_at >= oldest))
        ]

    async def _page(self, fetch: Fetcher, page: int) -> dict[str, Any]:
        body = {
            "keyword": "", "businessUnitId": "", "addressCode": "", "postCategory": "",
            "wecruitPlatform": False, "tenantId": TENANT,
            "pageNum": page, "pageSize": PAGE_SIZE, "countTotal": True,
        }
        answer = (await fetch.request("POST", LIST_URL, json=body)).json()
        data = answer.get("data") if isinstance(answer, dict) else None
        if (
            not isinstance(answer, dict) or answer.get("responseCode") != OK or not isinstance(data, dict)
            or not isinstance(data.get("list"), list) or isinstance(data.get("totalCount"), bool)
            or not isinstance(data.get("totalCount"), int) or data["totalCount"] < 0
        ):
            code = answer.get("responseCode") if isinstance(answer, dict) else None
            raise ScraperError(f"Ping An page {page} was not a list of openings (code {code})")
        return data

    def _parse_job(self, row: dict[str, Any], fetched_at: datetime) -> Job | None:
        position = row["positionId"]
        title = _text(row.get("positionShowName")) or _text(row.get("positionName"))
        if title is None:
            return None
        unit = _text(row.get("businessUnitName"))
        city = _text(row.get("addressName"))
        place = job_location(city=city, country_code=_country(city)) if city else None
        description = _description(row) if self.include_descriptions else None
        job = Job(
            url=f"{POSITION_URL}{position}",
            title=title,
            company=_UNITS.get(unit or "", COMPANY),
            ats_type=ATSType.PINGAN,
            ats_id=position,
            department=unit,
            team=_text(row.get("structureShowName")),
            description=description[:MAX_DESCRIPTION_CHARS] if description else None,
            source_updated_at=_china_time(row.get("updatedDate")),
            fetched_at=fetched_at,
            language="zh",
        )
        if place is not None:
            job.locations = [place]
            job.location = place.label
            job.country_iso = place.country_iso
        return job


def _country(city: str | None) -> str:
    """Every place the list names sits under mainland China, Hong Kong,
    Macau or Taiwan, written in Chinese."""
    return next((code for name, code in _REGIONS.items() if city and city.startswith(name)), "CN")


def _text(value: object) -> str | None:
    return " ".join(value.split()) or None if isinstance(value, str) else None


def _block(value: object) -> str | None:
    """A text field with its line breaks kept."""
    if not isinstance(value, str):
        return None
    lines = [" ".join(line.split()) for line in value.splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines).strip()) or None


def _description(row: dict[str, Any]) -> str | None:
    """The two parts of an opening under the headings the site gives them."""
    parts = [
        f"{heading}\n{text}"
        for heading, key in (("岗位职责:", "duty"), ("岗位要求:", "qualification"))
        if (text := _block(row.get(key)))
    ]
    return "\n\n".join(parts) or None


def _china_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.strptime(value.strip(), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    return moment.replace(tzinfo=_CHINA_TIME).astimezone(UTC)
