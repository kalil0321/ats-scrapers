"""Visma EasyCruit career portals (``https://{tenant}.easycruit.com``).

Every EasyCruit employer portal exposes a public XML feed of live vacancies at
``/export/xml/vacancy/list.xml`` and a single-vacancy XML document carrying
the full HTML ``<Description>`` at ``/export/xml/vacancy/{id}.xml``.
"""

from __future__ import annotations

import asyncio
import re
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, ClassVar
from urllib.parse import urlsplit

import httpx
from pydantic import HttpUrl

from ats_scrapers.exceptions import (
    CompanyNotFoundError,
    DetailFetchError,
    PostingClosedError,
    ScraperError,
)
from ats_scrapers.models import ATSType, EmploymentType, Job
from ats_scrapers.scrapers._details import (
    detail_request,
    is_challenge,
    response_error,
    transport_error,
    with_known,
)
from ats_scrapers.scrapers._htmltree import collapse, parse_html
from ats_scrapers.scrapers._job_places import label_country
from ats_scrapers.scrapers._slug import require_host_label
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from ats_scrapers.fetch import Fetcher

_RESERVED = frozenset({
    "www", "admin", "api", "app", "cdn", "demo", "dev", "docs", "help",
    "login", "mail", "sandbox", "staging", "static", "status", "support", "test",
})
_VACANCY_ID_RE = re.compile(
    r"^/(?:vacancy/(?:application/)?(\d+)|export/xml/vacancy/(\d+)\.xml)(?:/|$)",
    re.IGNORECASE,
)
_ENGLISH_LANGS = ("en", "gb", "us", "en-gb", "en-us")
_DETAIL_CONCURRENCY = 6

_INTERN_RE = re.compile(r"\b(?:intern(?:ship)?|praktik(?:ant|um)?|stage|stagiair|lærling|trainee)\b", re.I)
_TEMP_RE = re.compile(r"\b(?:temp(?:orary)?|vikar(?:iat)?|tijdelijk|befristet|seasonal|tilkalling)\b", re.I)
_CONTRACT_RE = re.compile(r"\b(?:contract(?:or)?|freelance|zzp|konsulent|fixed[\s-]*term)\b", re.I)
_PART_TIME_RE = re.compile(r"\b(?:part[\s-]*time|deltid|deeltijd|teilzeit|temps\s+partiel)\b", re.I)
_FULL_TIME_RE = re.compile(
    r"\b(?:full[\s-]*time|heltid|fuldtid|voltijd|vollzeit|temps\s+plein)\b",
    re.I,
)
_LOCALIZED_COUNTRIES: dict[str, str] = {
    "belgië": "BE",
    "belgie": "BE",
    "belgique": "BE",
    "danmark": "DK",
    "deutschland": "DE",
    "españa": "ES",
    "espana": "ES",
    "frankreich": "FR",
    "frankrijk": "FR",
    "frankrike": "FR",
    "færøerne": "FO",
    "færøyene": "FO",
    "grønland": "GL",
    "holland": "NL",
    "island": "IS",
    "ísland": "IS",
    "italia": "IT",
    "italien": "IT",
    "nederland": "NL",
    "nederlandene": "NL",
    "norge": "NO",
    "polska": "PL",
    "schweiz": "CH",
    "spania": "ES",
    "spanien": "ES",
    "storbritannia": "GB",
    "storbritannien": "GB",
    "suisse": "CH",
    "suomi": "FI",
    "sveits": "CH",
    "sverige": "SE",
    "tyskland": "DE",
    "österreich": "AT",
    "osterreich": "AT",
    "østerrike": "AT",
    "østrig": "AT",
}


def parse_easycruit_tenant(value: str) -> str:
    """Extract and validate an EasyCruit subdomain tenant from a bare slug or URL."""
    raw = value.strip()
    if "://" in raw:
        parsed = urlsplit(raw)
        host = (parsed.hostname or "").lower().rstrip(".")
        if parsed.scheme not in ("http", "https") or not host.endswith(".easycruit.com"):
            raise ScraperError(f"Invalid EasyCruit URL: {value!r}")
        raw = host[: -len(".easycruit.com")]
    tenant = require_host_label(raw, provider="EasyCruitScraper").lower()
    if tenant in _RESERVED:
        raise ScraperError(f"EasyCruit requires an employer-specific tenant: {value!r}")
    return tenant


def _local(tag: str) -> str:
    return tag.split("}", 1)[-1]


def _child_text(el: ET.Element, name: str) -> str | None:
    for child in el:
        if _local(child.tag) == name:
            val = collapse(child.text or "")
            return val or None
    return None


def _child_raw_text(el: ET.Element, name: str) -> str | None:
    for child in el:
        if _local(child.tag) == name:
            val = (child.text or "").strip()
            return val or None
    return None


def _find_child(el: ET.Element, name: str) -> ET.Element | None:
    for child in el:
        if _local(child.tag) == name:
            return child
    return None


def _parse_date(raw: str | None) -> datetime | None:
    text = (raw or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%d-%m-%Y", "%d.%m.%Y", "%m/%d/%Y"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=UTC)
        except ValueError:
            continue
    return None


def _parse_employment_type(*values: str | None) -> tuple[EmploymentType | None, bool]:
    """Return ``(employment_type, was_stated)`` from Engagement / DailyHours text."""
    combined = " ".join(v.strip() for v in values if v and v.strip())
    if not combined:
        return None, False
    has_full = bool(_FULL_TIME_RE.search(combined))
    has_part = bool(_PART_TIME_RE.search(combined))
    if _INTERN_RE.search(combined):
        return "INTERN", True
    if _TEMP_RE.search(combined):
        return "TEMPORARY", True
    if _CONTRACT_RE.search(combined):
        return "CONTRACT", True
    if has_full and has_part:
        return None, True
    if has_part:
        return "PART_TIME", True
    if has_full:
        return "FULL_TIME", True
    return None, False


def _pick_version(vacancy: ET.Element) -> ET.Element | None:
    versions_el = _find_child(vacancy, "Versions")
    if versions_el is None:
        return None
    versions = [child for child in versions_el if _local(child.tag) == "Version"]
    if not versions:
        return None
    for lang in _ENGLISH_LANGS:
        for ver in versions:
            if (ver.attrib.get("language") or "").lower() == lang and (
                _child_text(ver, "Title") or _child_text(ver, "TitleHeading")
            ):
                return ver
    for ver in versions:
        if _child_text(ver, "Title") or _child_text(ver, "TitleHeading"):
            return ver
    return versions[0]


def _resolve_country_iso(country_name: str | None, location: str | None) -> str | None:
    if country_name:
        key = collapse(country_name).casefold()
        if key in _LOCALIZED_COUNTRIES:
            return _LOCALIZED_COUNTRIES[key]
        iso = label_country(country_name)
        if iso:
            return iso
    if location:
        for segment in reversed([part.strip() for part in location.split(",") if part.strip()]):
            key = segment.casefold()
            if key in _LOCALIZED_COUNTRIES:
                return _LOCALIZED_COUNTRIES[key]
        return label_country(location)
    return None


def _extract_region(version: ET.Element) -> tuple[str | None, str | None]:
    region_el = _find_child(version, "Region")
    if region_el is None:
        return None, None
    country_el = _find_child(region_el, "Country")
    if country_el is None:
        return None, None
    country = collapse(country_el.attrib.get("name") or "") or None
    county = _child_text(country_el, "County")
    return country, county


def _extract_department(vacancy: ET.Element) -> tuple[str | None, str | None, str | None]:
    deps_el = _find_child(vacancy, "Departments")
    if deps_el is None:
        return None, None, None
    for dep in deps_el:
        if _local(dep.tag) != "Department":
            continue
        name = _child_text(dep, "Name")
        vac_url = _child_raw_text(dep, "VacancyURL")
        app_url = _child_raw_text(dep, "ApplicationURL")
        return name, vac_url, app_url
    return None, None, None


def _parse_xml_root(xml_text: str, *, context: str) -> ET.Element:
    text = xml_text.lstrip("\ufeff").strip()
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", text, re.IGNORECASE):
        raise ScraperError(f"EasyCruit {context} contains an unsupported XML declaration")
    try:
        return ET.fromstring(text)
    except ET.ParseError as exc:
        raise ScraperError(f"EasyCruit {context} returned malformed XML") from exc


def _http_url_or_none(raw: str | None) -> HttpUrl | None:
    if not raw:
        return None
    parts = urlsplit(raw.strip())
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    try:
        return HttpUrl(raw.strip())
    except ValueError:
        return None


def _extract_vacancy_id_from_url(url: str) -> str | None:
    parts = urlsplit(url)
    match = _VACANCY_ID_RE.match(parts.path)
    if not match:
        return None
    return match.group(1) or match.group(2)


@ScraperRegistry.register(ATSType.EASYCRUIT)
class EasyCruitScraper(BaseScraper):
    """Fetch open vacancies for one Visma EasyCruit portal (``{tenant}.easycruit.com``)."""

    ats = ATSType.EASYCRUIT
    default_headers: ClassVar[dict[str, str]] = {
        "User-Agent": "Mozilla/5.0",
        "Accept": "application/xml,text/xml;q=0.9,*/*;q=0.8",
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
        tenant = parse_easycruit_tenant(company_slug)
        super().__init__(
            tenant,
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=proxy,
        )
        self.tenant = tenant
        self.host = f"{tenant}.easycruit.com"
        self.company_name = " ".join((company_name or "").split()) or None
        self.list_url = f"https://{self.host}/export/xml/vacancy/list.xml"

    async def afetch(self) -> list[Job]:
        async with self.make_fetcher(follow_redirects=True, missing_host_not_found=True) as fetch:
            response = await fetch.request("GET", self.list_url, handled=frozenset({404, 410}))
            if response.status_code in (404, 410):
                raise CompanyNotFoundError(f"EasyCruit portal {self.host!r} was not found")
            root = _parse_xml_root(response.text, context=f"list feed ({self.host})")
            if _local(root.tag) != "VacancyList":
                raise ScraperError(
                    f"EasyCruit ({self.host}) returned unexpected XML root: {root.tag}"
                )

            jobs: list[Job] = []
            seen: set[str] = set()
            for child in root:
                if _local(child.tag) != "Vacancy":
                    continue
                job, _ = self._parse_vacancy(child, include_description=False)
                if job is None or not job.ats_id or job.ats_id in seen:
                    continue
                seen.add(job.ats_id)
                jobs.append(job)

            if not self.include_descriptions or not jobs:
                return jobs

            results: list[Job | None] = list(jobs)
            pending = iter(enumerate(jobs))

            async def _worker() -> None:
                for idx, job in pending:
                    results[idx] = await self._enrich_vacancy(fetch, job)

            workers = [
                asyncio.ensure_future(_worker())
                for _ in range(min(_DETAIL_CONCURRENCY, len(jobs)))
            ]
            try:
                await asyncio.gather(*workers)
            finally:
                for task in workers:
                    task.cancel()
                await asyncio.gather(*workers, return_exceptions=True)

            return [job for job in results if job is not None]

    async def _enrich_vacancy(self, fetch: Fetcher, job: Job) -> Job | None:
        if not job.ats_id:
            return job
        detail_url = f"https://{self.host}/export/xml/vacancy/{job.ats_id}.xml"
        response = await fetch.request("GET", detail_url, handled=frozenset({404, 410}))
        if response.status_code in (404, 410):
            return None
        root = _parse_xml_root(response.text, context=f"vacancy {job.ats_id} ({self.host})")
        if _local(root.tag) != "Vacancy":
            raise ScraperError(
                f"EasyCruit ({self.host}) returned unexpected vacancy XML root: {root.tag}"
            )
        parsed, stated = self._parse_vacancy(root, include_description=True)
        if parsed is None:
            return job
        if job.company:
            parsed.company = job.company
        return with_known(parsed, job, stated=stated)

    def get_description(self, job: Job) -> str | None:
        if job.description:
            return job.description
        try:
            detail = self.get_details(job)
        except (DetailFetchError, PostingClosedError, ScraperError):
            return None
        self._adopt_detail(job, detail)
        return detail.description

    def get_details(self, job: Job) -> Job:
        """Read one EasyCruit single-vacancy XML document once and return an enriched copy.

        Raises PostingClosedError on 404/410 and DetailFetchError on any other
        failure. One request, no retries.
        """
        url = str(job.url)
        try:
            tenant = parse_easycruit_tenant(url)
        except ScraperError as exc:
            raise DetailFetchError(
                f"EasyCruit job URL is not a valid EasyCruit portal host: {url}",
                status_code=None,
                url=url,
            ) from exc
        host = f"{tenant}.easycruit.com"
        ats_id = (job.ats_id or "").strip() or _extract_vacancy_id_from_url(url)
        if not ats_id or not ats_id.isdigit():
            raise DetailFetchError(
                f"EasyCruit job URL carries no numeric vacancy id: {url}",
                status_code=None,
                url=url,
            )
        detail_url = f"https://{host}/export/xml/vacancy/{ats_id}.xml"
        try:
            response = detail_request(self, detail_url, follow_redirects=True, preserve_status=True)
        except DetailFetchError:
            raise
        except (httpx.HTTPError, OSError) as exc:
            raise transport_error("EasyCruit", detail_url, exc) from exc

        if response.status_code in (404, 410):
            raise PostingClosedError(f"EasyCruit vacancy {ats_id} on {host} is closed")
        if response.status_code != 200 or is_challenge(response):
            raise response_error("EasyCruit", detail_url, response)

        try:
            root = _parse_xml_root(response.text, context=f"vacancy {ats_id} ({host})")
            if _local(root.tag) != "Vacancy":
                raise ScraperError(f"Unexpected root element: {root.tag}")
            parsed, stated = self._parse_vacancy(root, include_description=True, fallback_host=host)
        except (ScraperError, AttributeError, TypeError, ValueError) as exc:
            raise response_error("EasyCruit", detail_url, response, reason="a malformed vacancy") from exc

        if parsed is None:
            raise response_error("EasyCruit", detail_url, response, reason="an empty vacancy")
        if job.company:
            parsed.company = job.company
        return with_known(parsed, job, stated=stated)

    def _parse_vacancy(
        self,
        vacancy: ET.Element,
        *,
        include_description: bool,
        fallback_host: str | None = None,
    ) -> tuple[Job | None, frozenset[str]]:
        ats_id = (vacancy.attrib.get("id") or "").strip()
        if not ats_id:
            return None, frozenset()
        version = _pick_version(vacancy)
        if version is None:
            return None, frozenset()

        title = _child_text(version, "Title") or _child_text(version, "TitleHeading")
        if not title:
            return None, frozenset()

        alt_company = _child_text(version, "AlternativeCompanyName")
        dep_name, vac_url_raw, app_url_raw = _extract_department(vacancy)
        company = self.company_name or alt_company or dep_name or self.tenant
        department = dep_name if dep_name and dep_name.lower() != company.lower() else None

        host = fallback_host or self.host
        url = _http_url_or_none(vac_url_raw) or HttpUrl(f"https://{host}/vacancy/{ats_id}")
        apply_url = _http_url_or_none(app_url_raw)

        loc_text = _child_text(version, "Location")
        country_name, county = _extract_region(version)
        location_parts: list[str] = []
        for part in (loc_text, county, country_name):
            if part and not any(part.lower() in existing.lower() for existing in location_parts):
                location_parts.append(part)
        location = ", ".join(location_parts) if location_parts else None
        country_iso = _resolve_country_iso(country_name, location)

        engagement = _child_text(version, "Engagement")
        daily_hours = _child_text(version, "DailyHours")
        employment_type, emp_stated = _parse_employment_type(engagement, daily_hours)
        stated: set[str] = set()
        if emp_stated:
            stated.add("employment_type")

        posted_at = _parse_date(vacancy.attrib.get("date_start"))

        description: str | None = None
        if include_description:
            desc_raw = _child_raw_text(version, "Description")
            if desc_raw:
                description = parse_html(desc_raw).lines()[:25_000] or None

        raw: dict[str, Any] = {}
        for attr in ("date_start", "date_end", "date_modified", "reference_number"):
            val = (vacancy.attrib.get(attr) or "").strip()
            if val:
                raw[attr] = val
        lang = (version.attrib.get("language") or "").strip()
        if lang:
            raw["language"] = lang
        if engagement:
            raw["engagement"] = engagement
        if daily_hours:
            raw["daily_hours"] = daily_hours
        deadline = _child_text(version, "ApplicationDeadline")
        if deadline:
            raw["application_deadline"] = deadline

        return (
            Job(
                url=url,
                apply_url=apply_url,
                title=title,
                company=company,
                ats_type=ATSType.EASYCRUIT,
                ats_id=ats_id,
                location=location,
                country_iso=country_iso,
                department=department,
                employment_type=employment_type,
                posted_at=posted_at,
                description=description,
                fetched_at=datetime.now(UTC),
                raw=raw or None,
            ),
            frozenset(stated),
        )
