"""Jobtoolz career sites.

An employer on Jobtoolz publishes a career site on its own domain
(``jobs.example.be``) or at ``{tenant}.jobtoolz.com``. The home page forwards
to the site's main language (``/nl``, ``/fr``, ``/en``...). Each language
lists, in the page's data, every job published in it: its number, title,
place and working hours. A job published in several languages keeps its
number in each; it is listed once, in the first language that lists it. A
job page carries the text and, as schema.org data, the employer, the posting
and closing dates, the address and the pay. ``include_descriptions=False``
reads the lists alone.

The slug is the site's host (or its address); a bare name is a
``{name}.jobtoolz.com`` site. The site is read on that host only: a redirect
to another host means the site moved. ``robots.txt`` disallows addresses
with a query string, so none is requested.
"""

from __future__ import annotations

import html
import json
import logging
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, ClassVar
from urllib.parse import SplitResult, urljoin, urlsplit

import httpx
from pydantic import HttpUrl

from ats_scrapers.exceptions import (
    CompanyNotFoundError,
    DetailFetchError,
    PostingClosedError,
    ScraperError,
)
from ats_scrapers.models import ATSType, EmploymentType, Job, SalaryPeriod
from ats_scrapers.scrapers._company_website import company_website, organization_link
from ats_scrapers.scrapers._details import detail_request, response_error, transport_error
from ats_scrapers.scrapers._htmltree import parse_html
from ats_scrapers.scrapers._job_places import country_from_name, distinct_places, job_location
from ats_scrapers.scrapers._posting_detail import body_text, fill_missing, job_posting
from ats_scrapers.scrapers._posting_fields import finite_number
from ats_scrapers.scrapers._public_page import REDIRECTS
from ats_scrapers.scrapers._slug import require_host_label, require_http_url
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from ats_scrapers.fetch import Fetcher
    from ats_scrapers.scrapers._htmltree import Node

logger = logging.getLogger(__name__)

DETAIL_CONCURRENCY = 2
# Redirects followed within the site's host.
SAME_HOST_REDIRECTS = 3
# Languages read per site; real sites have up to six.
MAX_LANGUAGES = 12

VENDOR_DOMAIN = "jobtoolz.com"
# Jobtoolz's own hosts under its domain, never a career site.
PLATFORM_LABELS = frozenset({
    "www", "app", "api", "images", "cname", "connect", "marketplace", "onboarding",
    "help", "status", "mail", "go", "demo", "test", "stage", "staging", "testing",
})

_HOST_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+")
_LANGUAGE = r"[a-z]{2}(?:[-_][a-z]{2})?"
# The separators of a label that lists towns: "Brugge / Gent", "Aalst, Sint-Niklaas of Waregem".
_LABEL_PARTS = re.compile(r"\s*(?:[,;/|]|\s-\s|\s(?:en|of|et|ou|and|or)\s)\s*", re.IGNORECASE)
_LANGUAGE_PATH = re.compile(rf"^/({_LANGUAGE})/?$", re.IGNORECASE)
_JOB_PATH = re.compile(rf"^/({_LANGUAGE})/[^/?#]+$", re.IGNORECASE)
_JOB_ID = re.compile(r"^\d{1,12}$")
# The job list: the HTML-escaped arguments of the page's job component.
_COMPONENT = re.compile(r'x-data\s*=\s*"\s*window\.jobComponent\(([^"]*)\)\s*"')
# Every page of a Jobtoolz site mounts its app here.
_SITE_APP = 'id="jobsite-app"'
# "Hybrid (Zaventem)": the place of a job labelled hybrid. A place may hold
# parentheses itself ("Sint-Kruis (Brugge)"). Employers label field and
# on-the-road jobs (drivers, technicians) remote or hybrid as well, so the
# label gives the place only, never the way of working.
_HYBRID = re.compile(r"^(?:hybrid|hybride|híbrido|ibrido)\s*\((.*)\)$", re.IGNORECASE)
_REMOTE = frozenset({
    "remotely", "remote", "op afstand", "aus der ferne", "à distance", "a distance",
    "en remoto", "a distancia", "remotamente", "da remoto", "a distanza", "zdalnie",
})
# An open application, a talent pool or a call to get in touch is listed
# like a job but offers none.
_OPEN_APPLICATION = re.compile(
    r"\bspontane?\s+(?:sollicitatie|sollizitation|sollizitatie|kandidatuur|bewerbung|application)"
    r"|\b(?:open|vrije)\s+(?:sollicitatie|kandidatuur|application)\b|\bcandidature\s+(?:spontan[ée]e|libre)\b"
    r"|\binitiativbewerbung\b|\bunsolicited\s+application\b|\bspontaneous\s+application\b"
    r"|\b(?:talent|creator|recruitment)\s*pool\b|\bstage\s*aanvraag\b|\binteresse\s+in\s+(?:een\s+)?stage\b"
    r"|\bget\s+in\s+touch\b",
    re.IGNORECASE,
)
# A copied job not yet renamed ("Copy", "Copy Copy") is not a job.
_COPY_TITLE = re.compile(r"^(?:(?:copy|kopie|copie|kopia)\s*)+$", re.IGNORECASE)
# Jobtoolz fills an unset employer website with a reserved example domain.
_EXAMPLE_SITE = re.compile(r"^https?://(?:www\.)?example\.(?:org|com|net)(?:[/:?#]|$)", re.IGNORECASE)
_WORKING_HOURS: dict[str, EmploymentType] = {"fulltime": "FULL_TIME", "parttime": "PART_TIME"}
_EMPLOYMENT: dict[str, EmploymentType] = {
    "FULL_TIME": "FULL_TIME",
    "PART_TIME": "PART_TIME",
    "CONTRACTOR": "CONTRACT",
    "TEMPORARY": "TEMPORARY",
    "INTERN": "INTERN",
}
_PERIODS: dict[str, SalaryPeriod] = {
    "HOUR": "HOUR", "DAY": "DAY", "WEEK": "WEEK", "MONTH": "MONTH", "YEAR": "YEAR",
}


@ScraperRegistry.register(ATSType.JOBTOOLZ)
class JobtoolzScraper(BaseScraper):
    """Scrape one Jobtoolz career site.

    ``company_slug`` is the site's host (``jobs.example.be``), its address
    (``https://jobs.example.be``) or the name of a ``{name}.jobtoolz.com``
    site.
    """

    ats = ATSType.JOBTOOLZ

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
        self.host = site_host(company_slug)
        super().__init__(
            self.host,
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=proxy,
        )
        self.company_name = " ".join((company_name or "").split()) or None

    async def afetch(self) -> list[Job]:
        async with self.make_fetcher(follow_redirects=False, missing_host_not_found=True) as fetch:
            url, page = await self._page(fetch, f"https://{self.host}/", home=True)
            # The home page forwards to the list of the main language.
            first = _language(url)
            company = self.company_name or _site_name(page) or self.host
            listed: list[tuple[str | None, list[Any] | None]] = [(first, self._listing(url, page))]
            for language in self._languages(page, first):
                other, more = await self._page(fetch, f"https://{self.host}/{language}")
                if _language(other) != language:
                    raise ScraperError(f"Jobtoolz site {self.host} answers {other} for /{language}")
                listed.append((language, self._listing(other, more)))
            # A language whose page has no job list publishes no job; a site
            # where no page has one is not read.
            if all(items is None for _, items in listed):
                raise ScraperError(f"Jobtoolz site {self.host} has no job list at {url}")
            jobs: dict[str, Job] = {}
            unread = 0
            for listed_in, listed_items in listed:
                for item in listed_items or []:
                    job = self._job(item, company, listed_in) if isinstance(item, dict) else None
                    if job is not None and job.ats_id is not None:
                        jobs.setdefault(job.ats_id, job)
                    elif not _placeholder(item):
                        unread += 1
            if unread and not jobs:
                raise ScraperError(f"Jobtoolz site {self.host} lists {unread} jobs and none could be read")
            result = list(jobs.values())
            if self.include_descriptions:
                await fill_missing(result, lambda job: self._detail(fetch, job), DETAIL_CONCURRENCY)
        return result

    def get_description(self, job: Job) -> str | None:
        """Fill ``job`` from its page and return the description; ``None``
        when the page cannot be read or the job is closed."""
        if not job.description:

            async def run() -> None:
                async with self.make_fetcher(follow_redirects=False) as fetch:
                    await self._detail(fetch, job)

            self._run_sync(run())
        return job.description

    def get_details(self, job: Job) -> Job:
        """Read ``job``'s page and return a filled copy; never mutates ``job``.

        Raises :class:`PostingClosedError` when the site answers 404 for the
        job and :class:`DetailFetchError` on any other answer that is not the
        job. One request, no retry.
        """
        url = str(job.url)
        if not self._is_job_url(url):
            raise DetailFetchError(
                f"Jobtoolz job URL is not a job page of {self.host}: {url}", status_code=None, url=url,
            )
        try:
            response = detail_request(self, url, follow_redirects=False)
        except httpx.HTTPError as exc:
            raise transport_error("Jobtoolz", url, exc) from exc
        if response.status_code in (404, 410):
            raise PostingClosedError(f"Jobtoolz job {url} is gone")
        if response.status_code != 200:
            raise response_error("Jobtoolz", url, response)
        detail = job.model_copy(deep=True)
        try:
            if not _apply_page(detail, response.text, refresh=True):
                raise response_error("Jobtoolz", url, response, reason="a page without the job")
        except (AttributeError, TypeError, ValueError) as exc:  # ValidationError included
            raise response_error("Jobtoolz", url, response, reason="a malformed job page") from exc
        detail.fetched_at = datetime.now(UTC)
        return detail

    async def _page(self, fetch: Fetcher, url: str, *, home: bool = False) -> tuple[str, str]:
        """The page at ``url`` and its address, following redirects within
        the host. A home page that is missing or redirects elsewhere is a site
        that is gone or moved; a language page that does so is an error."""
        for _ in range(SAME_HOST_REDIRECTS + 1):
            response = await fetch.request("GET", url, handled=REDIRECTS | frozenset({404, 410}))
            if response.status_code in (404, 410):
                if home:
                    raise CompanyNotFoundError(f"Jobtoolz site {self.host} answers {response.status_code}")
                raise ScraperError(f"Jobtoolz site {self.host} answers {response.status_code} at {url}")
            if response.status_code not in REDIRECTS:
                return url, response.text
            location = next((v for k, v in response.headers.items() if k.lower() == "location"), "")
            target = urljoin(url, location)
            parts = urlsplit(target)
            if (
                not location or parts.scheme != "https" or (parts.hostname or "").lower() != self.host
                or _port(parts) not in (None, 443)
            ):
                moved = f"Jobtoolz site {self.host} redirects {url} to {target or 'nowhere'}"
                raise CompanyNotFoundError(moved) if home else ScraperError(moved)
            if parts.query:
                raise ScraperError(f"Jobtoolz site {self.host} redirects to an address with a query: {target}")
            url = target
        raise ScraperError(f"Jobtoolz site {self.host} redirects more than {SAME_HOST_REDIRECTS} times")

    def _listing(self, url: str, page: str) -> list[Any] | None:
        """The jobs a list page shows; ``None`` for a page of the site without a job list."""
        try:
            items = _items(page)
        except ValueError as exc:
            raise ScraperError(f"Jobtoolz site {self.host} answers {url} with a job list that cannot be read") from exc
        if items is None and _SITE_APP not in page:
            raise ScraperError(f"Jobtoolz site {self.host} answers {url} with a page that is not its site")
        return items

    def _languages(self, page: str, first: str | None) -> list[str]:
        """The other languages the page links, in the order it links them."""
        found: list[str] = []
        for node in parse_html(page).walk():
            href = node.attrs.get("href", "") if node.tag == "a" else ""
            parts = urlsplit(urljoin(f"https://{self.host}/", href)) if href else None
            if parts is None or (parts.hostname or "").lower() != self.host or parts.query:
                continue
            match = _LANGUAGE_PATH.match(parts.path)
            language = match.group(1).lower() if match else None
            if language and language != first and language not in found:
                found.append(language)
        if len(found) >= MAX_LANGUAGES:
            raise ScraperError(f"Jobtoolz site {self.host} links {len(found) + 1} or more languages")
        return found

    def _is_job_url(self, url: str) -> bool:
        parts = urlsplit(url)
        return (
            parts.scheme == "https" and (parts.hostname or "").lower() == self.host
            and _port(parts) in (None, 443) and not parts.query and not parts.fragment
            and bool(_JOB_PATH.match(parts.path))
        )

    def _job(self, item: dict[str, Any], company: str, language: str | None) -> Job | None:
        number, title, url = str(item.get("id", "")).strip(), item.get("title"), item.get("url")
        if not _JOB_ID.match(number) or not isinstance(title, str) or not isinstance(url, str):
            return None
        title = " ".join(title.split())
        if not title or not self._is_job_url(url) or _placeholder(item):
            return None
        filters = item.get("filters")
        codes = filters.get("types") if isinstance(filters, dict) else None
        kinds = {_WORKING_HOURS[c] for c in codes or [] if isinstance(c, str) and c in _WORKING_HOURS}
        hours = item.get("types")
        return Job(
            url=HttpUrl(url),
            title=title,
            company=company,
            ats_type=self.ats,
            # Job numbers are unique across Jobtoolz: its app addresses a
            # job by number alone.
            ats_id=number,
            location=_place(item.get("location")),
            employment_type=kinds.pop() if len(kinds) == 1 else None,
            commitment=(" ".join(hours.split()) or None) if isinstance(hours, str) else None,
            language=language[:2] if language else None,
            fetched_at=datetime.now(UTC),
        )

    async def _detail(self, fetch: Fetcher, job: Job) -> None:
        """Fill ``job`` from its page; a page that cannot be read leaves it as listed."""
        url = str(job.url)
        if not self._is_job_url(url):
            logger.warning("Jobtoolz job %s is not on %s; not read", url, self.host)
            return
        try:
            response = await fetch.request("GET", url, handled=REDIRECTS | frozenset({404, 410}))
        except ScraperError as exc:
            logger.warning("Jobtoolz job page %s not read: %s", url, exc)
            return
        if response.status_code != 200:
            logger.warning("Jobtoolz job page %s answered HTTP %s", url, response.status_code)
            return
        # Read into a copy, so that a page that fails half way leaves the job as listed.
        read = job.model_copy(deep=True)
        try:
            if not _apply_page(read, response.text):
                logger.warning("Jobtoolz job page %s has no job", url)
                return
        except (AttributeError, TypeError, ValueError) as exc:  # ValidationError included
            logger.warning("Jobtoolz job page %s cannot be read: %s", url, exc)
            return
        for name in type(job).model_fields:
            setattr(job, name, getattr(read, name))


def site_host(slug: str) -> str:
    """The host of a Jobtoolz site given as a host, an address or a name."""
    text = slug.strip()
    if "://" in text:
        # Refuses credentials and hosts that name internal targets.
        require_http_url(text, provider="JobtoolzScraper")
        parts = urlsplit(text)
        if parts.scheme != "https" or _port(parts) not in (None, 443):
            raise ScraperError(f"JobtoolzScraper needs an https address on the default port, got {slug!r}")
        host = (parts.hostname or "").lower()
    elif "." in text:
        host = text.lower().rstrip("/")
        require_http_url(f"https://{host}", provider="JobtoolzScraper")
    else:
        host = f"{require_host_label(text, provider='JobtoolzScraper').lower()}.{VENDOR_DOMAIN}"
    if not _HOST_RE.fullmatch(host) or host.replace(".", "").isdigit():
        raise ScraperError(f"JobtoolzScraper needs a host name, got {slug!r}")
    if host == VENDOR_DOMAIN or host.endswith(f".{VENDOR_DOMAIN}"):
        label = host.removesuffix(f".{VENDOR_DOMAIN}")
        if host == VENDOR_DOMAIN or "." in label or label in PLATFORM_LABELS:
            raise ScraperError(f"JobtoolzScraper needs a career site, not Jobtoolz's own host {host!r}")
    return host


def _port(parts: SplitResult) -> int | None:
    """The address's port; -1 when it is not a valid one."""
    try:
        return parts.port
    except ValueError:
        return -1


def _items(page: str) -> list[Any] | None:
    """The jobs of a list page, or ``None`` for a page without the list.
    Raises ``ValueError`` for a list that cannot be read."""
    match = _COMPONENT.search(page)
    if not match:
        return None
    found, _ = json.JSONDecoder().raw_decode(html.unescape(match.group(1)).strip())
    if not isinstance(found, list):
        raise ValueError("the job list is not a list")
    return found


def _placeholder(item: object) -> bool:
    """An open application or a copied job not yet renamed."""
    title = item.get("title") if isinstance(item, dict) else None
    text = " ".join(title.split()) if isinstance(title, str) else ""
    return bool(text) and bool(_OPEN_APPLICATION.search(text) or _COPY_TITLE.match(text))


def _language(url: str) -> str | None:
    match = _LANGUAGE_PATH.match(urlsplit(url).path)
    return match.group(1).lower() if match else None


def _site_name(page: str) -> str | None:
    """The employer as the site's header logo names it."""
    tree = parse_html(page)
    header = next((n for n in tree.walk() if n.attrs.get("id") == "site__header"), None)
    logo = next((n for n in header.walk() if n.tag == "img"), None) if header is not None else None
    name = " ".join(logo.attrs.get("alt", "").split()) if logo is not None else ""
    return name or None


def _place(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = " ".join(value.split())
    if text.casefold() in _REMOTE:
        return None
    hybrid = _HYBRID.match(text)
    return (hybrid.group(1).strip() or None) if hybrid else text


def _description(tree: Node) -> str:
    """The job's sections with their headings. The page repeats them for
    printing; each is kept once."""
    parts: list[str] = []
    seen: set[str] = set()
    heading: str | None = None
    for node in tree.walk():
        classes = node.classes
        if node.tag in ("h2", "h3") and ("content-title" in classes or "job-print__heading" in classes):
            heading = node.text() or None
        elif (
            node.tag == "section" and "wysiwyg-content" in classes
            and node.attrs.get("id") != "applications__company-intro"
        ):
            text = node.lines()
            if text and text not in seen:
                seen.add(text)
                parts.extend([heading, text] if heading else [text])
            heading = None
    return "\n".join(parts)


def _apply_page(job: Job, page: str, *, refresh: bool = False) -> bool:
    """Fill ``job`` from its page. ``False`` when the page is not a job's.
    ``refresh``: ``job`` may be an old read, whose place the page may change."""
    tree = parse_html(page)
    posting = job_posting(page)
    heading = next((n for n in tree.walk() if n.attrs.get("id") == "job_title"), None)
    description = _description(tree) or body_text(posting.get("description"))
    if not posting and not description:
        return False
    title = heading.text() if heading is not None else ""
    if title:
        job.title = title
    job.description = description[:25_000] or job.description
    job.posted_at = _moment(posting.get("datePosted")) or job.posted_at
    job.application_deadline = _moment(posting.get("validThrough")) or job.application_deadline
    organization = posting.get("hiringOrganization")
    name = organization.get("name") if isinstance(organization, dict) else None
    # The site's name (the catalog's or its header logo's) stands: the
    # posting's employer only replaces the host used when the site has none.
    if isinstance(name, str) and name.strip() and job.company == urlsplit(str(job.url)).hostname:
        job.company = " ".join(name.split())
    link = organization_link(organization, "sameAs")
    website = company_website(link) if link and not _EXAMPLE_SITE.match(link) else None
    if website is not None:
        job.company_website = website
    if job.employment_type is None:
        kind = posting.get("employmentType")
        kinds = [kind] if isinstance(kind, str) else [k for k in kind or [] if isinstance(k, str)]
        types = {_EMPLOYMENT[k.upper()] for k in kinds if k.upper() in _EMPLOYMENT}
        if len(types) == 1:
            job.employment_type = types.pop()
    _apply_places(job, posting.get("jobLocation"), refresh=refresh)
    _apply_pay(job, posting.get("baseSalary"))
    return True


def _apply_places(job: Job, found: object, *, refresh: bool = False) -> None:
    places = [p for p in (found if isinstance(found, list) else [found]) if isinstance(p, dict)]
    addresses = [p["address"] for p in places if isinstance(p.get("address"), dict)]
    if refresh and addresses and not _same_towns(job, addresses):
        # The job moved: nothing of its old place is kept.
        job.location = job.country_iso = job.region = job.lat = job.lon = None
        job.locations = None
    located = distinct_places(
        job_location(
            job.location if len(addresses) == 1 else None,
            city=address.get("addressLocality"),
            region=address.get("addressRegion"),
            country_code=_country_code(address.get("addressCountry")),
        )
        for address in addresses
    )
    if not located:
        return
    job.locations = located
    countries = {place.country_iso for place in located}
    if len(countries) > 1:
        job.country_iso = None
    elif None not in countries:
        job.country_iso = countries.pop()
    job.location = job.location or "; ".join(place.label for place in located)


def _country_code(value: object) -> str | None:
    """The ISO code of a country given by its code, its name or a schema.org Country."""
    name = value.get("name") if isinstance(value, dict) else value
    text = " ".join(name.split()) if isinstance(name, str) else ""
    if len(text) == 2 and text.isascii() and text.isalpha():
        # "UK" is an alias, not an ISO code.
        return country_from_name(text) or text.upper()
    return country_from_name(text)


def _same_towns(job: Job, addresses: list[dict[str, Any]]) -> bool:
    """Whether the page names the towns ``job`` had: those of its read places,
    else those its label lists."""
    towns = {_town(a.get("addressLocality")) for a in addresses} - {""}
    before = {_town(place.city) for place in job.locations or []} - {""}
    if not before:
        before = {_town(part) for part in _LABEL_PARTS.split(job.location or "")} - {""}
    return bool(towns) and towns == before


def _town(value: object) -> str:
    return " ".join(value.split()).casefold() if isinstance(value, str) else ""


def _apply_pay(job: Job, base: object) -> None:
    value = base.get("value") if isinstance(base, dict) else None
    if not isinstance(base, dict) or not isinstance(value, dict):
        return
    low, high = finite_number(value.get("minValue")), finite_number(value.get("maxValue"))
    if low is None and high is None:
        return
    if low is not None and high is not None and low > high:
        return
    period = str(value.get("unitText") or "").upper()
    currency = base.get("currency")
    job.salary_min, job.salary_max = low, high
    job.salary_period = _PERIODS.get(period)
    if isinstance(currency, str) and len(currency) == 3 and currency.isalpha():
        job.salary_currency = currency.upper()


def _moment(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
