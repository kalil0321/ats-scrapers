"""Comeet career pages.

An employer on Comeet has a hosted careers page that carries every open
position, with its full text, as data in the page::

    GET https://www.comeet.com/jobs/{company}/{uid}   -> COMPANY_DATA, COMPANY_POSITIONS_DATA

``company_slug`` is ``{company}/{uid}`` (``enlightenergy/99.006``) or the
page's address on ``comeet.com`` or ``comeet.co``. One request reads a
company. Comeet sends an unknown company to its home page. Positions open to
employees only are left out.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from typing import Any, ClassVar
from urllib.parse import urlsplit

from pydantic import HttpUrl, ValidationError

from ats_scrapers.exceptions import CompanyNotFoundError, ScraperError
from ats_scrapers.models import ATSType, EmploymentType, Job
from ats_scrapers.scrapers._company_website import company_website
from ats_scrapers.scrapers._job_places import job_location, workplace_type
from ats_scrapers.scrapers._posting_detail import body_text
from ats_scrapers.scrapers._public_page import REDIRECTS
from ats_scrapers.scrapers._source_timestamp import source_timestamp
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

PAGE_URL = "https://www.comeet.com/jobs/{company}/{uid}"
HOSTS = frozenset({"www.comeet.com", "comeet.com", "www.comeet.co", "comeet.co"})

_COMPANY = re.compile(r"[a-z0-9](?:[a-z0-9._-]{0,98}[a-z0-9])?")
_UID = re.compile(r"[0-9A-F]{2}\.[0-9A-F]{3}")
# A position posted in several places has one uid per place: its own, then the place's.
_POSITION_UID = re.compile(r"[0-9A-F]{2}\.[0-9A-F]{3}(?:-[0-9A-F]{2}\.[0-9A-F]{3})?")
_DATA = re.compile(r"\b(COMPANY_DATA|COMPANY_POSITIONS_DATA)\s*=\s*")
_EMPLOYMENT: dict[str, EmploymentType] = {
    "full-time": "FULL_TIME",
    "part-time": "PART_TIME",
    "contractor": "CONTRACT",
    "freelance": "CONTRACT",
    "temporary": "TEMPORARY",
    "internship": "INTERN",
}


@ScraperRegistry.register(ATSType.COMEET)
class ComeetScraper(BaseScraper):
    """Scrape one Comeet company through its hosted careers page.

    ``company_slug`` is ``{company}/{uid}`` or the page's address,
    ``https://www.comeet.com/jobs/{company}/{uid}``.
    """

    ats = ATSType.COMEET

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
        company, uid = _company(company_slug)
        self.company_slug = f"{company}/{uid}"
        self.company_uid = uid
        self.page_url = PAGE_URL.format(company=company, uid=uid)
        self.company_name = " ".join((company_name or "").split()) or None

    async def afetch(self) -> list[Job]:
        async with self.make_fetcher(follow_redirects=False) as fetch:
            response = await fetch.request("GET", self.page_url, handled=REDIRECTS)
        if response.status_code in REDIRECTS:
            raise CompanyNotFoundError(f"Comeet has no company {self.company_slug!r}")
        data = _page_data(response.text)
        company_data = data.get("COMPANY_DATA")
        positions = data.get("COMPANY_POSITIONS_DATA")
        if not isinstance(company_data, dict) or not isinstance(positions, list):
            raise ScraperError(f"Comeet page {self.page_url} carries no company data")
        listed = company_data.get("name")
        company = self.company_name or (" ".join(listed.split()) if isinstance(listed, str) else "") or None
        website = company_website(company_data.get("website"))
        jobs: dict[str, Job] = {}
        for position in positions:
            if isinstance(position, dict) and position.get("is_internal") is not True:
                job = self._job(position, company, website)
                if job is not None and job.ats_id is not None:
                    jobs.setdefault(job.ats_id, job)
        if positions and not jobs and any(isinstance(p, dict) and p.get("is_internal") is not True for p in positions):
            raise ScraperError(f"Comeet page {self.page_url} lists {len(positions)} positions and none could be read")
        return list(jobs.values())

    def _job(self, position: dict[str, Any], company: str | None, website: HttpUrl | None) -> Job | None:
        uid = position.get("uid")
        title = position.get("name")
        url = _page_link(position.get("url_active_page")) or _page_link(position.get("url_comeet_hosted_page"))
        if not isinstance(uid, str) or not _POSITION_UID.fullmatch(uid) or not isinstance(title, str) or not title.strip():
            return None
        if url is None:
            return None
        found = position.get("location")
        place: dict[str, Any] = found if isinstance(found, dict) else {}
        located = job_location(
            place.get("name"), city=place.get("city"), region=place.get("state"), country_code=place.get("country"),
        )
        kind = position.get("employment_type")
        mode = workplace_type(position.get("workplace_type"))
        if mode is None and place.get("is_remote") is True:
            mode = "remote"
        department = position.get("department")
        level = _text(position.get("experience_level"))
        try:
            return Job(
                url=HttpUrl(url),
                title=" ".join(title.split()),
                company=company or _text(position.get("company_name")) or self.company_slug,
                company_website=website,
                ats_type=self.ats,
                # Scoped by the company's uid: Comeet does not say a position uid is unique across companies.
                ats_id=f"{self.company_uid}/{uid}",
                location=located.label if located else None,
                locations=[located] if located else None,
                country_iso=located.country_iso if located else None,
                workplace_type=mode,
                is_remote=True if mode == "remote" else None,
                department=_text(department),
                employment_type=_EMPLOYMENT.get(kind.strip().casefold()) if isinstance(kind, str) else None,
                commitment=_text(kind),
                source_updated_at=source_timestamp(position.get("time_updated")),
                description=self._description(position),
                fetched_at=datetime.now(UTC),
                raw={"experience_level": level} if level else None,
            )
        except ValidationError:
            return None

    def _description(self, position: dict[str, Any]) -> str | None:
        if not self.include_descriptions:
            return None
        fields = position.get("custom_fields")
        details = fields.get("details") if isinstance(fields, dict) else None
        if not isinstance(details, list):
            return None
        parts = []
        for detail in sorted(
            (d for d in details if isinstance(d, dict)),
            key=lambda d: order if isinstance(order := d.get("order"), int) else 0,
        ):
            text = body_text(detail.get("value"))
            if text:
                name = _text(detail.get("name"))
                parts.append(f"{name}\n{text}" if name else text)
        return "\n\n".join(parts)[:25_000] or None


def _company(value: str) -> tuple[str, str]:
    """The company name and uid in ``{company}/{uid}`` or a careers page address."""
    text = value.strip()
    if "://" in text or text.split("/", 1)[0].casefold() in HOSTS:
        parts = urlsplit(text if "://" in text else f"https://{text}")
        if (parts.hostname or "").lower() not in HOSTS:
            raise ScraperError(f"ComeetScraper needs a comeet.com careers page, got {value!r}")
        segments = [s for s in parts.path.split("/") if s]
        if len(segments) < 3 or segments[0] != "jobs":
            raise ScraperError(f"ComeetScraper needs a company page /jobs/{{company}}/{{uid}}, got {value!r}")
        company, uid = segments[1], segments[2]
    else:
        company, _, uid = text.partition("/")
    company = company.lower()
    uid = uid.strip("/").upper()
    if not _COMPANY.fullmatch(company) or not _UID.fullmatch(uid):
        raise ScraperError(f"ComeetScraper needs {{company}}/{{uid}} such as acme/A1.00B, got {value!r}")
    return company, uid


def _page_data(page: str) -> dict[str, Any]:
    """The page's ``COMPANY_DATA`` and ``COMPANY_POSITIONS_DATA`` values."""
    found: dict[str, Any] = {}
    decoder = json.JSONDecoder()
    for match in _DATA.finditer(page):
        try:
            found[match.group(1)], _ = decoder.raw_decode(page, match.end())
        except json.JSONDecodeError:
            continue
    return found


def _page_link(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    parts = urlsplit(value.strip())
    return value.strip() if parts.scheme == "https" and parts.hostname else None


def _text(value: object) -> str | None:
    return " ".join(value.split()) or None if isinstance(value, str) else None
