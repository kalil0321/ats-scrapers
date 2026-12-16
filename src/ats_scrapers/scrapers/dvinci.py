"""d.vinci career sites.

An employer on d.vinci has a career site on ``{tenant}.dvinci-hr.com``,
``{tenant}.dvinci.de`` or its own host, which lists every published job, with
its text, as JSON::

    GET https://{host}/jobPublication/list.json   -> every published job

``company_slug`` is the site's host (``bomag.dvinci.de``, ``jobs.msg.group``)
or an address on it. The site's robots.txt is read first, and the list is not
requested when it is closed. A job published in several languages is one
opening: the first publication listed is kept. The contact person a
publication names is never read. ``include_descriptions=False`` leaves the
texts out.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any, ClassVar, cast
from urllib.parse import urlsplit

from pydantic import HttpUrl, ValidationError

from ats_scrapers.exceptions import CompanyNotFoundError, ScraperError
from ats_scrapers.models import ATSType, EmploymentType, Job, JobLocation, SalaryPeriod
from ats_scrapers.scrapers._job_places import distinct_places, job_location
from ats_scrapers.scrapers._posting_detail import body_text
from ats_scrapers.scrapers._public_page import REDIRECTS
from ats_scrapers.scrapers._robots import read_site
from ats_scrapers.scrapers._slug import require_http_url
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

LIST_URL = "https://{host}/jobPublication/list.json"
# Hosts d.vinci serves tenants under; any other host is the employer's own.
PLATFORM_DOMAINS = ("dvinci-hr.com", "dvinci.de")

_HOST = re.compile(r"(?=.{4,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+")
# A publication's sections, in the order its page shows them. The contact
# section names a person and is left out.
_SECTIONS = ("introduction", "tasks", "profile", "weOffer", "additionalInformation")
_EMPLOYMENT: dict[str, EmploymentType] = {
    "FULL_TIME": "FULL_TIME",
    "PART_TIME": "PART_TIME",
    "TEMPORARY": "TEMPORARY",
    "INTERNSHIP": "INTERN",
    "FREELANCE": "CONTRACT",
}
_PERIODS: dict[str, SalaryPeriod] = {
    "HOUR": "HOUR", "DAY": "DAY", "WEEK": "WEEK", "MONTH": "MONTH", "YEAR": "YEAR",
}
_LANGUAGE = re.compile(r"[a-z]{2}")


@ScraperRegistry.register(ATSType.DVINCI)
class DvinciScraper(BaseScraper):
    """Scrape one d.vinci career site through its job list.

    ``company_slug`` is the site's host or an address on it:
    ``bomag.dvinci.de`` or ``https://jobs.msg.group/de/jobs``.
    """

    ats = ATSType.DVINCI

    default_headers: ClassVar[dict[str, str]] = {
        "User-Agent": "Mozilla/5.0",
        # A site answers robots.txt with 404 to a request that accepts only JSON.
        "Accept": "application/json, text/plain;q=0.9, */*;q=0.8",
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
        self.company_slug = site_host(company_slug)
        self.list_url = LIST_URL.format(host=self.company_slug)
        self.company_name = " ".join((company_name or "").split()) or None

    async def afetch(self) -> list[Job]:
        async with self.make_fetcher(follow_redirects=True) as fetch:
            robots = await read_site(fetch, f"https://{self.company_slug}")
        if not robots.allows(self.list_url):
            raise ScraperError(f"robots.txt of {self.company_slug} closes its d.vinci job list")
        async with self.make_fetcher(follow_redirects=False) as fetch:
            response = await fetch.request("GET", self.list_url, handled=REDIRECTS | {404})
        if response.status_code in REDIRECTS or response.status_code == 404:
            raise CompanyNotFoundError(f"{self.company_slug} has no d.vinci job list")
        try:
            listed = response.json()
        except ValueError as exc:
            raise ScraperError(f"d.vinci job list {self.list_url} is not JSON") from exc
        if not isinstance(listed, list):
            raise ScraperError(f"d.vinci job list {self.list_url} is not a list of jobs")
        jobs: dict[str, Job] = {}
        for publication in listed:
            if isinstance(publication, dict):
                job = self._job(publication)
                if job is not None and job.ats_id is not None:
                    jobs.setdefault(job.ats_id, job)
        if listed and not jobs:
            raise ScraperError(f"d.vinci job list {self.list_url} lists {len(listed)} jobs and none could be read")
        return list(jobs.values())

    def _job(self, publication: dict[str, Any]) -> Job | None:
        title = _text(publication.get("position"))
        url = self._link(publication.get("jobPublicationURL"))
        found = publication.get("jobOpening")
        opening: dict[str, Any] = found if isinstance(found, dict) else {}
        number = opening.get("id") if isinstance(opening.get("id"), int) else publication.get("id")
        if title is None or url is None or not isinstance(number, int) or isinstance(number, bool):
            return None
        places = distinct_places(_place(p) for p in _dicts(opening.get("locations")))
        kinds = {_EMPLOYMENT.get(str(w.get("internalName"))) for w in _dicts(opening.get("workingTimes"))}
        categories = [name for c in _dicts(opening.get("categories")) if (name := _text(c.get("name")))]
        salary = _dict(opening.get("salary"))
        amounts = _dict(salary.get("value"))
        apply = self._link(publication.get("applicationFormURL"))
        language = publication.get("language")
        try:
            return Job(
                url=HttpUrl(url),
                title=title,
                company=self.company_name or _company(opening) or self.company_slug,
                ats_type=self.ats,
                # Opening numbers count up per site.
                ats_id=f"{self.company_slug}/{number}",
                location="; ".join(p.label for p in places) if places else None,
                locations=places,
                department=_text(opening.get("department")),
                requisition_id=_text(opening.get("reference")),
                job_category=categories[0] if categories else None,
                employment_type=kinds.pop() if len(kinds) == 1 else None,
                salary_summary=_text(opening.get("salaryRange")),
                salary_currency=_text(salary.get("currency")),
                salary_min=_amount(amounts.get("minValue")),
                salary_max=_amount(amounts.get("maxValue")),
                salary_period=_PERIODS.get(str(amounts.get("unitText"))),
                apply_url=HttpUrl(apply) if apply else None,
                posted_at=_instant(publication.get("startDate")),
                source_created_at=_instant(opening.get("createdDate")),
                language=language if isinstance(language, str) and _LANGUAGE.fullmatch(language) else None,
                description=self._description(publication),
                fetched_at=datetime.now(UTC),
            )
        except ValidationError:
            return None

    def _link(self, value: object) -> str | None:
        """``value`` when it is an https address on this site."""
        if not isinstance(value, str):
            return None
        parts = urlsplit(value.strip())
        if parts.scheme != "https" or (parts.hostname or "").lower() != self.company_slug:
            return None
        return value.strip()

    def _description(self, publication: dict[str, Any]) -> str | None:
        if not self.include_descriptions:
            return None
        found = publication.get("renderedContent")
        rendered: dict[str, Any] = found if isinstance(found, dict) else {}
        parts = []
        for name in _SECTIONS:
            section = rendered.get(name)
            if isinstance(section, dict):
                text = body_text(section.get("body"))
                heading = _text(section.get("headline"))
            else:
                text, heading = body_text(publication.get(name)), None
            if text:
                parts.append(f"{heading}\n{text}" if heading else text)
        return "\n\n".join(parts)[:25_000] or None


def site_host(value: str) -> str:
    """The host of a d.vinci site given as a host or an address on it."""
    text = value.strip()
    if "://" in text:
        host = urlsplit(require_http_url(text, provider="DvinciScraper")).hostname or ""
    else:
        host = text.split("/", 1)[0]
    host = host.lower().rstrip(".")
    if not _HOST.fullmatch(host) or host in PLATFORM_DOMAINS or host.startswith("www.dvinci"):
        raise ScraperError(f"DvinciScraper needs a career site host such as acme.dvinci-hr.com, got {value!r}")
    require_http_url(f"https://{host}", provider="DvinciScraper")
    return host


def _place(location: dict[str, Any]) -> JobLocation | None:
    found = location.get("address")
    address: dict[str, Any] = found if isinstance(found, dict) else {}
    country = location.get("country") if isinstance(location.get("country"), dict) else address.get("country")
    code = country.get("isoA2") if isinstance(country, dict) else None
    return job_location(location.get("name"), city=address.get("city"), country_code=code)


def _company(opening: dict[str, Any]) -> str | None:
    company = opening.get("company")
    return _text(company.get("name")) if isinstance(company, dict) else None


def _dict(value: object) -> dict[str, Any]:
    return cast("dict[str, Any]", value) if isinstance(value, dict) else {}


def _dicts(value: object) -> list[dict[str, Any]]:
    return [cast("dict[str, Any]", v) for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def _amount(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float) or value <= 0:
        return None
    return float(value)


def _instant(value: object) -> datetime | None:
    """A d.vinci time such as ``2026-11-22T23:00Z``, in UTC."""
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?Z", value):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)
    except ValueError:
        return None


def _text(value: object) -> str | None:
    return " ".join(value.split()) or None if isinstance(value, str) else None
