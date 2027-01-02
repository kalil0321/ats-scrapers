"""Softgarden public career feed scraper.

Current Softgarden career sites expose every active posting as a complete
Schema.org ``DataFeed``:

    GET https://{tenant}.career.softgarden.de/jobs.feed.json

The credential-free feed includes descriptions, employer identity, dates,
employment type, canonical job URLs, and structured locations. No browser,
API key, or per-job detail requests are required.

Older career boards on ``{tenant}.softgarden.io`` have no feed. Their job
list page names every open job, and each job page carries the posting's
text. robots.txt there keeps readers out of /api/, /apply/ and /rest/, so
only the list and the job pages are read.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, ClassVar
from urllib.parse import urljoin, urlparse

from pydantic import HttpUrl

from ats_scrapers.exceptions import CompanyNotFoundError, ScraperError
from ats_scrapers.models import ATSType, EmploymentType, Job
from ats_scrapers.scrapers._htmltree import Node, parse_html
from ats_scrapers.scrapers._posting_detail import fill_missing
from ats_scrapers.scrapers._public_page import REDIRECTS
from ats_scrapers.scrapers._slug import require_host_label, require_http_url
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from ats_scrapers.fetch import Fetcher

logger = logging.getLogger(__name__)

FEED_URL = "https://{tenant}.career.softgarden.de/jobs.feed.json"
HOST_SUFFIX = ".career.softgarden.de"
BOARD_URL = "https://{host}/vacancies"
BOARD_SUFFIX = ".softgarden.io"
# softgarden.io hosts that serve the product, not a client's board.
_PRODUCT_LABELS = frozenset({"app", "www"})
# ``var complete_job_id_list = jobs_selected = [7, 8];``
_BOARD_IDS_RE = re.compile(r"var complete_job_id_list = (?:\w+ = )*\[([\d,\s]*)\]")
_BOARD_LANGUAGE_RE = re.compile(r"/([a-z]{2})/vacancies")
EMPTY_BOARD_READS = 6
BOARD_DETAIL_CONCURRENCY = 2
# The feed answers 400 with one of these when the domain belongs to no
# client, or to a client whose company was removed.
_GONE_SITE_MESSAGES = (
    "No such client for domain",
    "Cannot read properties of null (reading 'companyId')",
)
_EMPLOYMENT_TYPE_MAP: dict[str, EmploymentType] = {
    "FULL_TIME": "FULL_TIME",
    "PART_TIME": "PART_TIME",
    "CONTRACTOR": "CONTRACT",
    "CONTRACT": "CONTRACT",
    "TEMPORARY": "TEMPORARY",
    "INTERN": "INTERN",
    "INTERNSHIP": "INTERN",
}
_COUNTRY_CODES = {
    "angola": "AO",
    "argentina": "AR",
    "austria": "AT",
    "belgien": "BE",
    "belgium": "BE",
    "bosnien und herzegowina": "BA",
    "bulgarien": "BG",
    "croatia": "HR",
    "dänemark": "DK",
    "deutschland": "DE",
    "egypt": "EG",
    "españa": "ES",
    "france": "FR",
    "frankreich": "FR",
    "germany": "DE",
    "greece": "GR",
    "hong kong": "HK",
    "hungary": "HU",
    "ireland": "IE",
    "italien": "IT",
    "italy": "IT",
    "kroatien": "HR",
    "luxemburg": "LU",
    "malaysia": "MY",
    "marokko": "MA",
    "niederlande": "NL",
    "nigeria": "NG",
    "nordmazedonien": "MK",
    "north macedonia": "MK",
    "norway": "NO",
    "österreich": "AT",
    "poland": "PL",
    "polen": "PL",
    "polska": "PL",
    "portugal": "PT",
    "qatar": "QA",
    "romania": "RO",
    "rumänien": "RO",
    "saudi arabia": "SA",
    "schweden": "SE",
    "schweiz": "CH",
    "singapore": "SG",
    "slovenia": "SI",
    "south africa": "ZA",
    "south korea": "KR",
    "spanien": "ES",
    "spain": "ES",
    "südafrika": "ZA",
    "suisse": "CH",
    "sweden": "SE",
    "tansania": "TZ",
    "thailand": "TH",
    "tschechien": "CZ",
    "ukraine": "UA",
    "united kingdom": "GB",
    "united states": "US",
    "usa": "US",
    "vereinigtes königreich": "GB",
}
_EUROPE_CODES = frozenset(
    {
        "AT",
        "BA",
        "BE",
        "BG",
        "CH",
        "CZ",
        "DE",
        "DK",
        "ES",
        "FR",
        "GB",
        "GR",
        "HR",
        "HU",
        "IE",
        "IT",
        "LU",
        "MK",
        "NL",
        "NO",
        "PL",
        "PT",
        "RO",
        "SE",
        "SI",
        "UA",
    }
)
_ASIA_CODES = frozenset({"HK", "KR", "MY", "QA", "SA", "SG", "TH"})
_AFRICA_CODES = frozenset({"AO", "EG", "MA", "NG", "TZ", "ZA"})
_REMOTE_RE = re.compile(r"\b(?:homeoffice|remote|remote work|mobiles arbeiten)\b", re.I)


@ScraperRegistry.register(ATSType.SOFTGARDEN)
class SoftgardenScraper(BaseScraper):
    """Scrape one public Softgarden career feed."""

    ats = ATSType.SOFTGARDEN
    default_headers: ClassVar[dict[str, str]] = {
        "Accept": "application/json",
        "User-Agent": "Mozilla/5.0",
    }

    def __init__(
        self,
        company_slug: str,
        *,
        timeout: float = 30.0,
        include_descriptions: bool = True,
        proxy: str | None = None,
        company_name: str | None = None,
    ) -> None:
        super().__init__(
            company_slug,
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=proxy,
        )
        self.company_slug = _normalize_tenant(company_slug)
        self.feed_url = FEED_URL.format(tenant=self.company_slug)
        # Names the jobs of a softgarden.io board; a feed names each job's
        # employer itself.
        self.company_name = " ".join((company_name or "").split()) or None

    @property
    def board_host(self) -> str | None:
        return self.company_slug if self.company_slug.endswith(BOARD_SUFFIX) else None

    async def afetch(self) -> list[Job]:
        if self.board_host is not None:
            return await self._fetch_board(self.board_host)
        async with self.make_fetcher() as fetch:
            response = await fetch.request("GET", self.feed_url, handled={400})
        if response.status_code == 400:
            if any(message in response.text for message in _GONE_SITE_MESSAGES):
                raise CompanyNotFoundError(
                    f"Softgarden site {self.company_slug} does not exist"
                )
            raise ScraperError(
                f"Softgarden ({self.company_slug}) feed returned 400"
            )
        return self._parse_feed(response.json())

    async def _fetch_board(self, host: str) -> list[Job]:
        # A board can have a server that shows the no-jobs notice while others
        # list its jobs, and a connection stays with one server: each read has
        # its own, and a list found in any of them counts.
        for _ in range(EMPTY_BOARD_READS):
            jobs = await self._read_board(host)
            if jobs is not None:
                return jobs
        return []

    async def _read_board(self, host: str) -> list[Job] | None:
        """The board's jobs, or None when it shows the no-jobs notice."""
        async with self.make_fetcher(follow_redirects=False) as fetch:
            page, language = await _board_page(fetch, host)
            if _shows_no_job(page):
                return None
            jobs = self._parse_board(page, host)
            if self.include_descriptions:
                await fill_missing(
                    jobs,
                    lambda job: _read_job_page(fetch, job, language),
                    BOARD_DETAIL_CONCURRENCY,
                )
        return jobs

    def _parse_board(self, page: str, host: str) -> list[Job]:
        listed = _BOARD_IDS_RE.search(page)
        if listed is None:
            raise ScraperError(f"Softgarden board {host} did not list its jobs")
        expected = set(re.findall(r"\d+", listed.group(1)))
        tree = parse_html(page)
        company = self.company_name or _board_name(tree) or host
        jobs: dict[str, Job] = {}
        for node in tree.walk():
            # The list's header row is a matchElement too, without a job id.
            if "matchElement" in node.classes and "matchHeadline" not in node.classes:
                job = _board_job(node, host, company)
                jobs.setdefault(job.ats_id or "", job)
        if set(jobs) != expected:
            raise ScraperError(
                f"Softgarden board {host} lists {len(expected)} jobs "
                f"but shows {len(jobs)}"
            )
        return list(jobs.values())

    def _parse_feed(self, payload: object) -> list[Job]:
        if not isinstance(payload, dict):
            raise ScraperError(
                f"Softgarden ({self.company_slug}) feed was not an object"
            )
        elements = payload.get("dataFeedElement")
        expected_total = payload.get("numberOfItems")
        if not isinstance(elements, list) or not isinstance(expected_total, int):
            raise ScraperError(
                f"Softgarden ({self.company_slug}) feed omitted its jobs/count"
            )
        if expected_total != len(elements):
            raise ScraperError(
                f"Softgarden ({self.company_slug}) expected {expected_total} jobs "
                f"but received {len(elements)}"
            )

        jobs: list[Job] = []
        seen: set[str] = set()
        for index, element in enumerate(elements):
            if not isinstance(element, dict) or not isinstance(
                element.get("item"), dict
            ):
                raise ScraperError(
                    f"Softgarden ({self.company_slug}) row {index} "
                    "was not a JobPosting"
                )
            job = self._parse_job(element["item"], element.get("dateModified"))
            if job.ats_id in seen:
                raise ScraperError(
                    f"Softgarden ({self.company_slug}) returned duplicate "
                    f"job ID {job.ats_id}"
                )
            seen.add(job.ats_id or "")
            jobs.append(job)
        return jobs

    def _parse_job(
        self,
        item: dict[str, Any],
        date_modified: object,
    ) -> Job:
        identifier = item.get("identifier")
        organization = item.get("hiringOrganization")
        if not isinstance(identifier, dict) or not isinstance(organization, dict):
            raise ScraperError(
                f"Softgarden ({self.company_slug}) job omitted identity metadata"
            )
        job_id = _job_id(identifier.get("value"))
        title = _required_string(item, "title")
        company = _required_string(organization, "name")
        url = item.get("url")
        if _string(url) is None:
            # A job listed without ``url`` is named by its ``@id``, the same
            # page with ``#jobposting``. Its ``identifier`` then holds another
            # number: the page's number is the job's id.
            url, job_id = _page_of(item.get("@id"))
        job_url = _trusted_job_url(url, job_id)
        description = _string(item.get("description"))
        location, country_iso = _locations(item.get("jobLocation"))
        employment_raw = _string(item.get("employmentType"))
        employment_type = _employment_type(employment_raw)
        remote_text = " ".join(
            part for part in (title, location) if isinstance(part, str)
        )
        raw = {
            key: value
            for key, value in {
                "feed_modified_at": date_modified,
                "industry": organization.get("industry"),
                "organization_url": organization.get("url"),
            }.items()
            if value not in (None, "")
        }
        return Job(
            url=job_url,
            title=title,
            company=company,
            ats_type=ATSType.SOFTGARDEN,
            ats_id=job_id,
            location=location,
            country_iso=country_iso,
            region=_region(country_iso),
            is_remote=True if _REMOTE_RE.search(remote_text) else None,
            employment_type=employment_type,
            commitment=employment_raw,
            description=(
                description[:25_000]
                if self.include_descriptions and description
                else None
            ),
            posted_at=_parse_datetime(item.get("datePosted")),
            fetched_at=datetime.now(UTC),
            apply_url=job_url,
            raw=raw or None,
        )


async def _board_page(fetch: Fetcher, host: str) -> tuple[str, str]:
    """The board's job list and the language its pages are read in."""
    url = BOARD_URL.format(host=host)
    response = await fetch.request("GET", url, handled=REDIRECTS | {404})
    language = "de"
    if response.status_code in REDIRECTS:
        location = next(
            (v for k, v in response.headers.items() if k.lower() == "location"), ""
        )
        target = urlparse(urljoin(url, location))
        match = _BOARD_LANGUAGE_RE.fullmatch(target.path)
        if target.scheme != "https" or target.hostname != host or match is None:
            raise CompanyNotFoundError(
                f"Softgarden board {host} redirects away from its job list"
            )
        language = match.group(1)
        response = await fetch.request(
            "GET", f"https://{host}{target.path}", handled={404}
        )
    if response.status_code == 404:
        raise CompanyNotFoundError(f"Softgarden board {host} does not exist")
    return response.text, language


def _shows_no_job(page: str) -> bool:
    """Whether a notice stands in place of the board's job list."""
    return _BOARD_IDS_RE.search(page) is None and any(
        "no-jobs" in node.classes for node in parse_html(page).walk()
    )


def _board_name(tree: Node) -> str | None:
    """The employer in the page title, ``Career board | GROHE``."""
    title = tree.find("title")
    name = title.text().rpartition("|")[2].strip() if title is not None else ""
    return name or None


def _board_job(node: Node, host: str, company: str) -> Job:
    job_id = _job_id(node.attrs.get("id", "").removeprefix("job_id_"))
    link = next((n for n in node.walk() if n.tag == "a"), None)
    title = link.text() if link is not None else ""
    if not title:
        raise ScraperError(f"Softgarden board {host} job {job_id} has no title")
    places = [
        n.text().rstrip(",").strip()
        for n in node.walk()
        if "location-view-item" in n.classes
    ]
    location = "; ".join(dict.fromkeys(place for place in places if place)) or None
    category = next(
        (n.text() for n in node.walk() if "jobcategory" in n.classes), None
    )
    url = HttpUrl(f"https://{host}/job/{job_id}")
    return Job(
        url=url,
        title=title,
        company=company,
        ats_type=ATSType.SOFTGARDEN,
        ats_id=job_id,
        location=location,
        is_remote=True if _REMOTE_RE.search(f"{title} {location or ''}") else None,
        job_category=category or None,
        fetched_at=datetime.now(UTC),
        apply_url=url,
    )


async def _read_job_page(fetch: Fetcher, job: Job, language: str) -> None:
    """Fill ``job`` from its page; a page that cannot be read leaves it as listed."""
    url = f"{job.url}?l={language}"
    try:
        response = await fetch.request("GET", url, handled={404, 410})
    except ScraperError as exc:
        logger.warning("Softgarden job page %s not read: %s", url, exc)
        return
    if response.status_code != 200:
        logger.warning("Softgarden job page %s answered %s", url, response.status_code)
        return
    _apply_job_page(job, parse_html(response.text))


def _apply_job_page(job: Job, tree: Node) -> None:
    posting = _page_posting(tree)
    if posting is not None:
        description = _string(posting.get("description"))
        location, country_iso = _locations(_filled_places(posting.get("jobLocation")))
        kinds = posting.get("employmentType")
        employment_raw = _string(kinds[0] if isinstance(kinds, list) and kinds else kinds)
        job.posted_at = _parse_datetime(posting.get("datePosted"))
        job.employment_type = _employment_type(employment_raw)
        job.commitment = employment_raw
    else:
        # A board with its own page design shows the text and the place
        # without a JobPosting.
        body = next((n for n in tree.walk() if "free-text" in n.classes), None)
        place = next((n for n in tree.walk() if "job-location" in n.classes), None)
        description = body.lines() if body is not None else None
        location = place.text() if place is not None else None
        country_iso = _country_code(location.rpartition(",")[2].strip()) if location else None
    if description:
        job.description = description[:25_000]
    if location:
        job.location = location
        job.country_iso = country_iso
        job.region = _region(country_iso)


def _filled_places(value: object) -> object:
    """Job pages put ``-`` in the address fields a recruiter left empty."""
    places = value if isinstance(value, list) else [value]
    return [
        {
            **place,
            "address": {
                key: part
                for key, part in place["address"].items()
                if not (isinstance(part, str) and part.strip() == "-")
            },
        }
        if isinstance(place, dict) and isinstance(place.get("address"), dict)
        else place
        for place in places
    ]


def _page_posting(tree: Node) -> dict[str, Any] | None:
    for node in tree.walk():
        if node.tag != "script" or node.attrs.get("type") != "application/ld+json":
            continue
        try:
            data = json.loads("".join(c for c in node.children if isinstance(c, str)))
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("@type") == "JobPosting":
            return data
    return None


def _normalize_tenant(value: str) -> str:
    """The tenant of a career.softgarden.de site, or the host of a
    softgarden.io board."""
    cleaned = value.strip().rstrip("/")
    if cleaned.startswith(("http://", "https://")):
        try:
            parsed = urlparse(cleaned)
            port = parsed.port
        except ValueError as exc:
            raise ScraperError(
                "Softgarden URL must use a public career.softgarden.de or softgarden.io host"
            ) from exc
        host = (parsed.hostname or "").lower()
        if (
            parsed.scheme != "https"
            or not host.endswith((HOST_SUFFIX, BOARD_SUFFIX))
            or parsed.username is not None
            or parsed.password is not None
            or port not in {None, 443}
            or parsed.query
            or parsed.fragment
        ):
            raise ScraperError(
                "Softgarden URL must use a public career.softgarden.de or softgarden.io host"
            )
        cleaned = host
    cleaned = cleaned.lower()
    if cleaned.endswith(BOARD_SUFFIX):
        label = cleaned.removesuffix(BOARD_SUFFIX)
        if label in _PRODUCT_LABELS:
            raise ScraperError(f"{cleaned} is not a Softgarden career board")
        return f"{require_host_label(label, provider='SoftgardenScraper')}{BOARD_SUFFIX}"
    return require_host_label(
        cleaned.removesuffix(HOST_SUFFIX), provider="SoftgardenScraper"
    )


def _page_of(value: object) -> tuple[str, str]:
    """The page an ``@id`` names and the job id in its path."""
    text = _string(value)
    if not text:
        raise ScraperError("Softgarden job omitted its canonical URL")
    page = text.split("#", 1)[0]
    try:
        segments = [segment for segment in urlparse(page).path.split("/") if segment]
    except ValueError as exc:
        raise ScraperError("Softgarden job returned an untrusted URL") from exc
    if len(segments) < 2 or segments[0] not in {"job", "jobs"}:
        raise ScraperError("Softgarden job returned an untrusted URL")
    return page, _job_id(segments[1])


def _trusted_job_url(value: object, job_id: str) -> str:
    url = _string(value)
    if not url:
        raise ScraperError("Softgarden job omitted its canonical URL")
    trusted_url = require_http_url(url, provider="SoftgardenScraper")
    try:
        parsed = urlparse(trusted_url)
        port = parsed.port
    except ValueError as exc:
        raise ScraperError("Softgarden job returned an untrusted URL") from exc
    segments = [segment for segment in parsed.path.split("/") if segment]
    valid_job_path = (
        len(segments) >= 2
        and segments[0] in {"job", "jobs"}
        and segments[1] == job_id
    )
    if (
        parsed.scheme != "https"
        or parsed.username is not None
        or parsed.password is not None
        or port not in {None, 443}
        or parsed.fragment
        or not valid_job_path
    ):
        raise ScraperError("Softgarden job returned an untrusted URL")
    return parsed._replace(query="", fragment="").geturl()


def _locations(value: object) -> tuple[str | None, str | None]:
    raw_locations = value if isinstance(value, list) else [value]
    rendered: list[str] = []
    country_codes: list[str | None] = []
    for location in raw_locations:
        if not isinstance(location, dict) or not isinstance(
            location.get("address"), dict
        ):
            continue
        address = location["address"]
        country_raw = _string(address.get("addressCountry"))
        country_iso = _country_code(country_raw)
        locality = " ".join(
            part
            for part in (
                _string(address.get("postalCode")),
                _string(address.get("addressLocality")),
            )
            if part
        )
        parts = [
            part
            for part in (
                _string(address.get("streetAddress")),
                locality or None,
                _string(address.get("addressRegion")),
                country_raw if country_raw != "-" else None,
            )
            if part
        ]
        if parts:
            rendered.append(", ".join(dict.fromkeys(parts)))
            country_codes.append(country_iso)
    resolved_codes = {code for code in country_codes if code}
    country_iso = (
        next(iter(resolved_codes))
        if country_codes
        and all(country_codes)
        and len(resolved_codes) == 1
        else None
    )
    return "; ".join(dict.fromkeys(rendered)) or None, country_iso


def _country_code(value: str | None) -> str | None:
    if not value or value == "-":
        return None
    upper = value.upper()
    if len(upper) == 2 and upper.isalpha():
        return upper
    return _COUNTRY_CODES.get(value.casefold())


def _region(country_iso: str | None) -> str | None:
    if country_iso in _EUROPE_CODES:
        return "Europe"
    if country_iso in _ASIA_CODES:
        return "Asia"
    if country_iso in _AFRICA_CODES:
        return "Africa"
    if country_iso == "US":
        return "North America"
    if country_iso in {"AR"}:
        return "South America"
    return None


def _employment_type(value: str | None) -> EmploymentType | None:
    if not value:
        return None
    normalized = re.sub(r"[\s-]+", "_", value.upper())
    return _EMPLOYMENT_TYPE_MAP.get(normalized)


def _parse_datetime(value: object) -> datetime | None:
    text = _string(value)
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _job_id(value: object) -> str:
    if isinstance(value, bool):
        raise ScraperError("Softgarden job ID must be a positive integer")
    text = str(value).strip() if isinstance(value, int | str) else ""
    if not text.isdigit() or int(text) <= 0:
        raise ScraperError("Softgarden job ID must be a positive integer")
    return text


def _required_string(payload: dict[str, Any], key: str) -> str:
    value = _string(payload.get(key))
    if not value:
        raise ScraperError(f"Softgarden job omitted required field {key!r}")
    return value


def _string(value: object) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None
