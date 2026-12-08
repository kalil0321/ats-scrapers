"""Homerun career sites.

An employer on Homerun has a career site at ``https://{company}.homerun.co``
or on its own domain, and lists every published job in a public Atom feed::

    GET https://feed.homerun.co/{company}    -> every published job, with its text

``company_slug`` is the company's Homerun name: the label of its
``homerun.co`` address and the key of its feed. One request reads a site.
Open applications are left out. ``include_descriptions=False`` leaves the
feed's texts out.

A job page usually carries the posting as schema.org data, with the full
address and the employer's website; ``get_details`` reads it. Many pages carry
an empty posting instead, and then only confirm the job is live. A company or a
job that is gone is sent to ``404.homerun.co``.
"""

from __future__ import annotations

import ipaddress
import re
from datetime import UTC, datetime
from typing import Any, ClassVar
from urllib.parse import urljoin, urlsplit
from xml.etree import ElementTree as ET

import httpx
from pydantic import HttpUrl, ValidationError

from ats_scrapers.exceptions import (
    CompanyNotFoundError,
    DetailFetchError,
    PostingClosedError,
    ScraperError,
)
from ats_scrapers.models import ATSType, EmploymentType, Job
from ats_scrapers.scrapers._company_website import company_website, organization_link
from ats_scrapers.scrapers._details import detail_request, response_error, transport_error
from ats_scrapers.scrapers._job_places import (
    country_from_name,
    distinct_places,
    job_location,
    label_country,
    workplace_type,
)
from ats_scrapers.scrapers._posting_detail import body_text, job_posting
from ats_scrapers.scrapers._public_page import REDIRECTS
from ats_scrapers.scrapers._slug import require_host_label, require_http_url
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

FEED_URL = "https://feed.homerun.co/{company}"
# Where Homerun sends an unknown company, and a job that is closed.
GONE_HOST = "404.homerun.co"

_ATOM = "{http://www.w3.org/2005/Atom}"
_JOB_ID = re.compile(r"job_[A-Za-z0-9]{1,64}")
_PAGE_JOB_ID = re.compile(
    r"""<meta\b(?=[^>]*\bname=["']homerun:job_id["'])(?=[^>]*\bcontent=["'](job_[A-Za-z0-9]{1,64})["'])[^>]*>""",
    re.IGNORECASE,
)
# Labels of Homerun's own hosts, never a company.
PLATFORM_LABELS = frozenset({
    "www", "app", "api", "feed", "cdn", "proxy", "404", "help", "status", "assets", "static",
})
# A feed title that is a page title ("Werken bij X", "Dopper | Vacatures")
# rather than the employer's name.
_PAGE_TITLE = re.compile(
    r"\b(?:werken|work(?:ing)?|vacatures?|vacancies|jobs?|careers?|karriere)\b|\s[|\u2013-]\s", re.IGNORECASE
)
# Homerun's default choice when an employer names no location or department.
_PLACEHOLDER = "other"
_OPEN_APPLICATION = re.compile(
    r"\bopen\s+(?:job\s+)?(?:sollicitatie|applications?)\b|\b(?:unsolicited|spontaneous)\s+applications?\b|"
    r"\bspontane?\s+(?:sollicitatie|bewerbung)\b|\bcandidature\s+spontan[ée]e\b|"
    r"\binitiativ(?:e|-)?\s*-?\s*bewerb|\bexpressions?\s+of\s+interest\b|\bsollicitatieformulier\b|"
    r"^\s*solliciteer\b",
    re.IGNORECASE,
)
# The job types Homerun offers; "Full-time / Part-time", "Traineeship" and
# "Volunteer" name no single type.
_EMPLOYMENT: dict[str, EmploymentType] = {
    "full-time": "FULL_TIME",
    "part-time": "PART_TIME",
    "temporary": "TEMPORARY",
    "seasonal": "TEMPORARY",
    "contracted": "CONTRACT",
    "freelance": "CONTRACT",
    "internship": "INTERN",
}
_LD_EMPLOYMENT: dict[str, EmploymentType] = {
    "FULL_TIME": "FULL_TIME",
    "PART_TIME": "PART_TIME",
    "CONTRACTOR": "CONTRACT",
    "TEMPORARY": "TEMPORARY",
    "INTERN": "INTERN",
}
_DATE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")


@ScraperRegistry.register(ATSType.HOMERUN)
class HomerunScraper(BaseScraper):
    """Scrape one Homerun company through its job feed.

    ``company_slug`` is the Homerun name (``acme``) or an address that holds
    it: ``https://acme.homerun.co`` or ``https://feed.homerun.co/acme``.
    """

    ats = ATSType.HOMERUN

    default_headers: ClassVar[dict[str, str]] = {
        "User-Agent": "Mozilla/5.0",
        "Accept": "application/atom+xml, application/xml;q=0.9, text/html;q=0.8",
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
        self.company_slug = _company(company_slug)
        self.feed_url = FEED_URL.format(company=self.company_slug)
        self.company_name = " ".join((company_name or "").split()) or None

    async def afetch(self) -> list[Job]:
        async with self.make_fetcher(follow_redirects=False) as fetch:
            response = await fetch.request("GET", self.feed_url, handled=REDIRECTS)
        if response.status_code in REDIRECTS:
            target = _location(self.feed_url, response.headers)
            if urlsplit(target).hostname == GONE_HOST:
                raise CompanyNotFoundError(f"Homerun has no company {self.company_slug!r}")
            raise ScraperError(f"Homerun feed {self.feed_url} redirects to {target or 'nowhere'}")
        try:
            root = ET.fromstring(response.text)
        except ET.ParseError as exc:
            raise ScraperError(f"Homerun feed {self.feed_url} is not XML: {exc}") from exc
        if root.tag != f"{_ATOM}feed":
            raise ScraperError(f"Homerun feed {self.feed_url} is not an Atom feed")
        title = _text(root.find(f"{_ATOM}title"))
        company = self.company_name or (title if title and not _PAGE_TITLE.search(title) else self.company_slug)
        jobs: dict[str, Job] = {}
        entries = root.findall(f"{_ATOM}entry")
        for entry in entries:
            job = self._job(entry, company)
            if job is not None and job.ats_id is not None:
                jobs.setdefault(job.ats_id, job)
        listed = sum(1 for entry in entries if not _is_open_application(entry))
        if listed and not jobs:
            raise ScraperError(f"Homerun feed {self.feed_url} lists {listed} jobs and none could be read")
        return list(jobs.values())

    def get_description(self, job: Job) -> str | None:
        """The text of ``job``, read from its page when the feed's was left out;
        ``None`` when the page cannot be read or the job is closed."""
        if job.description:
            return job.description
        try:
            read = self.get_details(job)
        except (DetailFetchError, PostingClosedError):
            return None
        self._adopt_detail(job, read)
        return read.description

    def get_details(self, job: Job) -> Job:
        """Read ``job``'s page and return a filled copy; never mutates ``job``.

        Raises :class:`PostingClosedError` when Homerun sends the page to its
        "not found" host and :class:`DetailFetchError` on any other answer
        that is not this posting. One request, no redirect followed, no retry.
        """
        url = str(job.url)
        _job_page(url)
        try:
            response = detail_request(self, url, follow_redirects=False)
        except httpx.HTTPError as exc:
            raise transport_error("Homerun", url, exc) from exc
        if response.status_code in REDIRECTS:
            target = _location(url, response.headers)
            parts = urlsplit(target)
            if parts.hostname == GONE_HOST and parts.path.startswith("/vacancies/"):
                raise PostingClosedError(f"Homerun job {url} is closed")
            raise response_error("Homerun", url, response, reason=f"a redirect to {target or 'nowhere'}")
        if response.status_code != 200:
            raise response_error("Homerun", url, response)
        posting = job_posting(response.text)
        identifier = posting.get("identifier")
        posted_id = identifier.get("value") if isinstance(identifier, dict) else None
        detail = job.model_copy(deep=True)
        if posting and (not job.ats_id or posted_id == job.ats_id):
            try:
                _apply_posting(detail, posting)
            except (AttributeError, TypeError, ValueError) as exc:  # ValidationError included
                raise response_error("Homerun", url, response, reason="a malformed posting") from exc
        # Some live job pages carry an empty JobPosting; the page's job id meta still names the job.
        elif posting or not job.ats_id or _page_job_id(response.text) != job.ats_id:
            raise response_error("Homerun", url, response, reason="a page without this posting")
        detail.fetched_at = datetime.now(UTC)
        return detail

    def _job(self, entry: ET.Element, company: str) -> Job | None:
        job_id = _text(entry.find(f"{_ATOM}id"))
        title = _text(entry.find(f"{_ATOM}title"))
        link = next(
            (node.get("href") for node in entry.findall(f"{_ATOM}link") if node.get("rel", "alternate") == "alternate"),
            None,
        )
        if not job_id or not _JOB_ID.fullmatch(job_id) or not title or not link:
            return None
        if _is_open_application(entry):
            return None
        place = _named(entry, "location")
        kind = _named(entry, "type")
        description = None
        if self.include_descriptions:
            description = body_text(_text(entry.find(f"{_ATOM}description")))[:25_000] or None
        located = job_location(place)
        country = label_country(place)
        try:
            return Job(
                url=HttpUrl(link),
                title=title,
                company=company,
                ats_type=self.ats,
                # Homerun's job ids are unique across companies.
                ats_id=job_id,
                location=place,
                locations=[located] if located is not None else None,
                country_iso=country,
                workplace_type=workplace_type(place),
                department=_named(entry, "department"),
                employment_type=_EMPLOYMENT.get((kind or "").casefold()),
                commitment=kind,
                # The feed's ``updated`` date: the job page gives the same day as datePosted.
                posted_at=_day(_text(entry.find(f"{_ATOM}updated"))),
                description=description,
                fetched_at=datetime.now(UTC),
            )
        except ValidationError:
            return None


def _country_code(value: object) -> str | None:
    """The ISO code of a country given by its code, its name or a schema.org Country."""
    name = value.get("name") if isinstance(value, dict) else value
    text = " ".join(name.split()) if isinstance(name, str) else ""
    if len(text) == 2 and text.isascii() and text.isalpha():
        return text.upper()
    return country_from_name(text)


def _page_job_id(page: str) -> str | None:
    match = _PAGE_JOB_ID.search(page)
    return match.group(1) if match else None


def _company(value: str) -> str:
    """The Homerun name in a bare name or in an address that holds it."""
    text = value.strip()
    if "/" in text or "." in text:
        parts = urlsplit(text if "://" in text else f"https://{text}")
        host = (parts.hostname or "").lower()
        segments = [part for part in parts.path.split("/") if part]
        if host == "feed.homerun.co" and segments:
            text = segments[0]
        elif host.endswith(".homerun.co") and host.count(".") == 2:
            text = host.removesuffix(".homerun.co")
        else:
            raise ScraperError(
                f"HomerunScraper needs a Homerun company name or its homerun.co address, got {value!r}"
            )
    name = require_host_label(text, provider="HomerunScraper").lower()
    if name in PLATFORM_LABELS:
        raise ScraperError(f"HomerunScraper needs a company's Homerun name, got {value!r}")
    return name


def _job_page(url: str) -> None:
    """Refuse a job address that is not a page over https on a public host name."""
    try:
        require_http_url(url, provider="HomerunScraper")
    except ScraperError as exc:
        raise DetailFetchError(str(exc), status_code=None, url=url) from exc
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.port not in (None, 443) or _is_ip(parts.hostname or ""):
        raise DetailFetchError(
            f"Homerun job URL is not an https page on a host name: {url}", status_code=None, url=url,
        )


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def _location(url: str, headers: Any) -> str:
    location = next((v for k, v in headers.items() if k.lower() == "location"), "")
    return urljoin(url, location) if location else ""


def _text(node: ET.Element | None) -> str | None:
    if node is None or node.text is None:
        return None
    return " ".join(node.text.split()) or None


def _named(entry: ET.Element, tag: str) -> str | None:
    """The name of an entry's location, department or type, unless Homerun's
    placeholder."""
    name = _text(entry.find(f"{_ATOM}{tag}/{_ATOM}name"))
    return name if name and name.casefold() != _PLACEHOLDER else None


def _is_open_application(entry: ET.Element) -> bool:
    # Some employers file real jobs under an "Open sollicitatie" department.
    return bool(_OPEN_APPLICATION.search(_text(entry.find(f"{_ATOM}title")) or ""))


def _day(value: str | None) -> datetime | None:
    match = _DATE.match(value or "")
    if not match:
        return None
    try:
        return datetime(int(match[1]), int(match[2]), int(match[3]), tzinfo=UTC)
    except ValueError:
        return None


def _apply_posting(job: Job, posting: dict[str, Any]) -> None:
    title = posting.get("title")
    if isinstance(title, str) and title.strip():
        job.title = " ".join(title.split())
    job.description = body_text(posting.get("description"))[:25_000] or job.description
    posted = posting.get("datePosted")
    job.posted_at = _day(posted if isinstance(posted, str) else None) or job.posted_at
    website = company_website(organization_link(posting.get("hiringOrganization"), "sameAs"))
    if website is not None:
        job.company_website = website
    kind = posting.get("employmentType")
    kinds = [kind] if isinstance(kind, str) else [k for k in kind or [] if isinstance(k, str)]
    types = {_LD_EMPLOYMENT[k.upper()] for k in kinds if k.upper() in _LD_EMPLOYMENT}
    if len(types) == 1:
        job.employment_type = types.pop()
    found = posting.get("jobLocation")
    places = [p for p in (found if isinstance(found, list) else [found]) if isinstance(p, dict)]
    addresses = [p["address"] for p in places if isinstance(p.get("address"), dict)]
    located = distinct_places(
        job_location(
            job.location if len(addresses) == 1 else None,
            city=address.get("addressLocality"),
            region=address.get("addressRegion"),
            country_code=_country_code(address.get("addressCountry")),
        )
        for address in addresses
    )
    if located:
        job.locations = located
        countries = {place.country_iso for place in located}
        known = countries - {None}
        if len(known) > 1:
            job.country_iso = None
        elif known and None not in countries:
            job.country_iso = known.pop()
        regions = {place.region for place in located}
        if len(regions) == 1 and None not in regions:
            job.region = regions.pop()
        job.location = job.location or "; ".join(place.label for place in located)
    postal = [
        a["postalCode"].strip() for a in addresses
        if isinstance(a.get("postalCode"), str) and a["postalCode"].strip()
    ]
    if len(addresses) == 1 and len(postal) == 1:
        job.raw = {**(job.raw or {}), "postal_code": postal[0]}
