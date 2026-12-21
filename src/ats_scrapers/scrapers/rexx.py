"""rexx systems job portals.

An employer on rexx Recruitment publishes a job portal on its own host
(``https://karriere.example.de``) or on one of rexx's
(``https://{name}-portal.rexx-systems.com``). The portal page loads its jobs
from a list endpoint, which answers every published job, in every language,
in one response: the title, the languages, the place, the department, the
category, the dates and the address of the job's page::

    GET /vacancies/ajax/xml_http_vacancy_load_requests.php?f=load_vacancy_xhr&p0={pages}

A job's page (``/{title}-{lang}-j{id}.html``) carries the posting as
schema.org data: the description, the employer and the address.
``include_descriptions=False`` reads the list alone.

Only the portal's host is read: a redirect to another host means the portal
moved.
"""

from __future__ import annotations

import ipaddress
import logging
import math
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
from ats_scrapers.models import ATSType, EmploymentType, Job, JobLocation
from ats_scrapers.scrapers._details import detail_request, response_error, transport_error
from ats_scrapers.scrapers._job_places import (
    country_from_name,
    distinct_places,
    job_location,
    workplace_type,
)
from ats_scrapers.scrapers._posting_detail import body_text, fill_missing, job_posting
from ats_scrapers.scrapers._public_page import REDIRECTS
from ats_scrapers.scrapers._slug import require_http_url
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from ats_scrapers.fetch import Fetcher, FetchResponse

logger = logging.getLogger(__name__)

LIST_PATH = "/vacancies/ajax/xml_http_vacancy_load_requests.php"
# The list answers this many of the portal's pages at once (10 or 100 jobs a
# page, as the portal is set up).
LIST_PAGES = 100
DETAIL_CONCURRENCY = 2
OWN_HOST_REDIRECTS = 5

_JOB_PATH = re.compile(r"^/[^/?#]*-([a-z]{2,3})-j(\d{1,9})\.html$")
_JOB_PAGE = re.compile(r"[^/?#]*-[a-z]{2,3}-j(\d{1,9})\.html")
_HREF = re.compile(r"""\bhref\s*=\s*["']([^"']+)["']""", re.IGNORECASE)
_ID = re.compile(r"\d{1,9}")
_DATE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
# A job published in several languages lists them joined by this mark.
_LANGUAGE_MARK = "*+#+*"
# rexx's own hosts, not a portal.
_PLATFORM_HOSTS = frozenset({
    "rexx-systems.com", "www.rexx-systems.com", "rexx-recruitment.com", "www.rexx-recruitment.com",
})
# An open application is listed like a job but offers none.
_OPEN_APPLICATION = re.compile(
    r"\binitiativ(?:e|-)?\s*-?\s*bewerb|\binitiativstelle\b|^\s*initiativ\s*$|"
    r"\bspontanbewerbung|\bcandidature spontan|\bopen application\b|\bunsolicited application\b",
    re.IGNORECASE,
)
# Portals give the employer of their postings as set up in rexx: often its
# name, sometimes with what the portal is ("... Jobportal", "... - Karriere"),
# sometimes a sentence about the employer.
_PORTAL_SUFFIX = re.compile(
    r"\s*[-|:]?\s*(?:(?:job|karriere|stellen|bewerber)portal|karriere|jobs)\s*$", re.IGNORECASE,
)
_PORTAL_PREFIX = re.compile(r"^(?:jobs|karriere|stellenangebote)\s*[-|:]\s*", re.IGNORECASE)
# A legal form names the company that posts the job, which on a group's
# portal can be one of its members.
_LEGAL_FORM = re.compile(
    r"(?<![\w.])(?:gGmbH|GmbH|mbH|AG|KG|KGaA|OHG|SE|eG|e\.\s?V\.|AöR|UG|Ges\.\s?m\.?\s?b\.?\s?H\.?"
    r"|S\.A\.|SA|S\.à\s?r\.l\.|Sàrl|S\.r\.l\.|Ltd\.?|Limited|Inc\.?|LLC|B\.V\.|N\.V\.|plc"
    r"|Sp\.\s?z\s?o\.\s?o\.|s\.r\.o\.|a\.s\.|Oy|AB|A/S|ApS)(?![\w])",
)
# What a portal set up without its employer's name gives instead.
_PLACEHOLDER = re.compile(r"(?:muster|test|demo|example)\w*(?:\s+(?:gmbh|ag|firma))?", re.IGNORECASE)
_EMPLOYMENT: dict[str, EmploymentType] = {
    "FULL_TIME": "FULL_TIME",
    "PART_TIME": "PART_TIME",
    "CONTRACTOR": "CONTRACT",
    "TEMPORARY": "TEMPORARY",
    "INTERN": "INTERN",
}
# Countries as the list names them, in German.
_COUNTRIES: dict[str, str] = {
    "deutschland": "DE", "österreich": "AT", "schweiz": "CH", "liechtenstein": "LI",
    "luxemburg": "LU", "belgien": "BE", "niederlande": "NL", "frankreich": "FR",
    "italien": "IT", "spanien": "ES", "portugal": "PT", "polen": "PL", "tschechien": "CZ",
    "tschechische republik": "CZ", "slowakei": "SK", "ungarn": "HU", "slowenien": "SI",
    "kroatien": "HR", "rumänien": "RO", "bulgarien": "BG", "serbien": "RS", "dänemark": "DK",
    "schweden": "SE", "norwegen": "NO", "finnland": "FI", "großbritannien": "GB",
    "vereinigtes königreich": "GB", "irland": "IE", "griechenland": "GR", "türkei": "TR",
    "vereinigte staaten": "US", "usa": "US", "kanada": "CA", "china": "CN", "indien": "IN",
    "japan": "JP", "singapur": "SG", "mexiko": "MX", "brasilien": "BR",
}
# Parts of a posting, in the order the job page shows them.
_SECTIONS = ("description", "responsibilities", "qualifications", "jobBenefits")


@ScraperRegistry.register(ATSType.REXX)
class RexxScraper(BaseScraper):
    """Scrape one rexx job portal.

    ``company_slug`` is the portal's address (``https://karriere.example.de``)
    or its host.
    """

    ats = ATSType.REXX

    default_headers: ClassVar[dict[str, str]] = {
        "User-Agent": "Mozilla/5.0",
        "Accept": "text/html,application/xhtml+xml,application/json",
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
        self.host = portal_host(company_slug)
        super().__init__(
            f"https://{self.host}",
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=proxy,
        )
        self.company_name = " ".join((company_name or "").split()) or None

    async def afetch(self) -> list[Job]:
        # A portal whose name no longer resolves is gone.
        async with self.make_fetcher(follow_redirects=False, missing_host_not_found=True) as fetch:
            items = await self._list(fetch)
            jobs: dict[str, Job] = {}
            unread = 0
            for item in items:
                job = self._job(item) if isinstance(item, dict) else None
                if job is None:
                    unread += 1
                elif not _OPEN_APPLICATION.search(job.title):
                    jobs.setdefault(job.ats_id or "", job)
            if unread:
                logger.warning("rexx (%s) lists %d jobs that cannot be read", self.host, unread)
            if items and not jobs and unread == len(items):
                raise ScraperError(f"rexx ({self.host}) lists {len(items)} jobs and none could be read")
            found = list(jobs.values())
            if self.include_descriptions:
                closed: set[str] = set()
                await fill_missing(found, lambda job: self._detail(fetch, job, closed), DETAIL_CONCURRENCY)
                found = [job for job in found if job.ats_id not in closed]
        return found

    def get_description(self, job: Job) -> str | None:
        """Fill ``job`` from its page and return the description; ``None``
        when the page cannot be read or the posting is closed."""
        if not job.description:

            async def run() -> None:
                async with self.make_fetcher(follow_redirects=False) as fetch:
                    await self._detail(fetch, job, set())

            self._run_sync(run())
        return job.description

    def get_details(self, job: Job) -> Job:
        """Read ``job``'s page and return a filled copy; never mutates ``job``.

        Raises :class:`PostingClosedError` when the portal answers that the
        posting is gone (410) and :class:`DetailFetchError` on any other
        answer that is not the posting. One request, no retry.
        """
        url = self._job_url(str(job.url))
        if url is None:
            raise DetailFetchError(
                f"rexx job URL is not a job page of {self.host}: {job.url}",
                status_code=None, url=str(job.url),
            )
        try:
            response = detail_request(self, url, follow_redirects=False)
        except httpx.HTTPError as exc:
            raise transport_error("rexx", url, exc) from exc
        if response.status_code == 410:
            raise PostingClosedError(f"rexx posting {url} is gone")
        if response.status_code != 200:
            raise response_error("rexx", url, response)
        posting = job_posting(response.text)
        if not posting:
            raise response_error("rexx", url, response, reason="a page without the posting")
        detail = job.model_copy(deep=True)
        try:
            _apply_posting(detail, posting, named=self.company_name is not None)
        except (AttributeError, TypeError, ValueError) as exc:  # ValidationError included
            raise response_error("rexx", url, response, reason="a malformed posting") from exc
        detail.fetched_at = datetime.now(UTC)
        return detail

    async def _list(self, fetch: Fetcher) -> list[Any]:
        pages = LIST_PAGES
        for _ in range(2):
            body = await self._list_answer(fetch, pages)
            items, count = body.get("items"), body.get("countitems")
            if not isinstance(items, list) or isinstance(count, bool) or not isinstance(count, int | str):
                raise ScraperError(f"rexx ({self.host}) answers a list without its jobs")
            total = int(count) if str(count).isdigit() else -1
            if total < 0:
                raise ScraperError(f"rexx ({self.host}) answers a list without its job count")
            if len(items) >= total:
                return items
            if not items:
                break
            # The portal shows fewer jobs a page than expected: ask for enough pages.
            pages = math.ceil(total / len(items) * pages) + 1
        # A list cut short would pass for a complete one.
        raise ScraperError(f"rexx ({self.host}) lists {total} jobs and answers fewer")

    async def _list_answer(self, fetch: Fetcher, pages: int) -> dict[str, Any]:
        response = await _on_host(
            fetch, f"https://{self.host}{LIST_PATH}",
            params={"f": "load_vacancy_xhr", "p0": str(pages)},
            handled=frozenset({404}),
        )
        if response.status_code == 404:
            raise CompanyNotFoundError(f"rexx has no job list at {self.host}")
        try:
            body = response.json()
        except ValueError as exc:
            raise ScraperError(f"rexx ({self.host}) answers a list that is not JSON") from exc
        if not isinstance(body, dict):
            raise ScraperError(f"rexx ({self.host}) answers a list that is not JSON")
        return body

    def _job(self, item: dict[str, Any]) -> Job | None:
        job_id = str(item.get("stellen_id") or "").strip()
        title = _text(item.get("stellenbezeichnung")) or _text(item.get("stellenbezeichnungen"))
        url = self._listed_url(item.get("job_plh"), job_id)
        if not _ID.fullmatch(job_id) or not title or url is None:
            return None
        place = _text(item.get("country_str"))
        located = _places(item, place)
        languages = [part for part in str(item.get("sprache") or "").split(_LANGUAGE_MARK) if part]
        mode = workplace_type(item.get("job_location_type"))
        return Job(
            url=HttpUrl(url),
            title=title,
            company=self.company_name or self.host,
            ats_type=self.ats,
            # Numbers count up within each portal.
            ats_id=f"{self.host}/{job_id}",
            location=place or _text(item.get("region_string")) or _text(item.get("land_string")),
            locations=located,
            country_iso=_one_country(located),
            workplace_type=mode,
            is_remote=True if mode == "remote" else None,
            department=_text(item.get("abteilung")),
            job_category=_text(item.get("job_kategorie")),
            requisition_id=_text(item.get("Kennziffer")),
            posted_at=_day(item.get("valid_from")),
            # The end of the job's publication on the portal. The job page's
            # validThrough is the same date, cut to a few months ahead.
            application_deadline=_day(item.get("valid_until")),
            language=_language(languages[0]) if len(languages) == 1 else None,
            fetched_at=datetime.now(UTC),
        )

    def _listed_url(self, markup: object, job_id: str) -> str | None:
        """The page of the job the list links, on this portal. A portal shown
        on the employer's site links its jobs there; the portal serves the
        same page."""
        if not isinstance(markup, str):
            return None
        for href in _HREF.findall(markup):
            page = urlsplit(urljoin(f"https://{self.host}/", href.strip())).path.rsplit("/", 1)[-1]
            match = _JOB_PAGE.fullmatch(page)
            if match and match.group(1) == job_id:
                return f"https://{self.host}/{page}"
        return None

    def _job_url(self, url: str) -> str | None:
        """``url`` without its query when it is a job page of this portal."""
        parts = urlsplit(url)
        if (
            parts.scheme != "https"
            or (parts.hostname or "").lower() != self.host
            or _port(parts) not in (None, 443)
            or not _JOB_PATH.match(parts.path)
        ):
            return None
        return f"https://{self.host}{parts.path}"

    async def _detail(self, fetch: Fetcher, job: Job, closed: set[str]) -> None:
        """Fill ``job`` from its page; a page that cannot be read leaves it as
        listed. A page that answers 410 adds the job's id to ``closed``."""
        url = self._job_url(str(job.url))
        if url is None:
            logger.warning("rexx job URL %s is not a job page of %s", job.url, self.host)
            return
        try:
            response = await _on_host(fetch, url, handled=frozenset({404, 410}))
        except (CompanyNotFoundError, ScraperError) as exc:
            logger.warning("rexx job page %s not read: %s", job.url, exc)
            return
        if response.status_code == 410:
            closed.add(job.ats_id or "")
            return
        posting = job_posting(response.text) if response.status_code == 200 else {}
        if not posting:
            logger.warning("rexx job page %s has no posting (HTTP %s)", job.url, response.status_code)
            return
        try:
            _apply_posting(job, posting, named=self.company_name is not None)
        except (AttributeError, TypeError, ValueError) as exc:  # ValidationError included
            logger.warning("rexx job page %s has a posting that cannot be read: %s", job.url, exc)


def portal_host(slug: str) -> str:
    """The host of a portal address or host name, refused unless it is a
    public host name on the default https port."""
    raw = slug.strip()
    url = raw if "://" in raw else f"https://{raw}"
    # Refuses credentials and hosts that name internal targets.
    require_http_url(url, provider="RexxScraper")
    parts = urlsplit(url)
    host = (parts.hostname or "").lower().rstrip(".")
    try:
        port = parts.port
    except ValueError as exc:
        raise ScraperError(f"RexxScraper got an address with a bad port: {slug!r}") from exc
    if parts.scheme != "https" or port not in (None, 443) or _is_ip(host):
        raise ScraperError(f"RexxScraper needs a host name on the default https port, got {slug!r}")
    if host in _PLATFORM_HOSTS:
        raise ScraperError(f"RexxScraper needs a portal's host, not rexx's own: {slug!r}")
    return host


def _lines(text: str) -> str:
    return "\n".join(" ".join(line.split()) for line in text.splitlines() if line.strip())


def _port(parts: SplitResult) -> int | None:
    """The address's port; -1 when it is not a valid one."""
    try:
        return parts.port
    except ValueError:
        return -1


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


async def _on_host(
    fetch: Fetcher,
    url: str,
    *,
    params: dict[str, str] | None = None,
    handled: frozenset[int] = frozenset(),
) -> FetchResponse:
    """The answer at ``url``, following redirects that stay on its host; one
    to another host is a portal that moved."""
    host = urlsplit(url).hostname
    for _ in range(OWN_HOST_REDIRECTS + 1):
        response = await fetch.request("GET", url, params=params, handled=REDIRECTS | handled)
        if response.status_code not in REDIRECTS:
            return response
        location = next((v for k, v in response.headers.items() if k.lower() == "location"), "")
        target = urljoin(url, location)
        parts = urlsplit(target)
        if not location or parts.scheme != "https" or parts.hostname != host or _port(parts) not in (None, 443):
            raise CompanyNotFoundError(f"rexx portal {url} redirects to {target or 'nowhere'}")
        # The address redirected to carries its own query.
        url, params = target, None
    raise ScraperError(f"rexx portal {url} redirects more than {OWN_HOST_REDIRECTS} times")


def _places(item: dict[str, Any], place: str | None) -> list[JobLocation] | None:
    """The places of a listed job. The list names a job's towns in one label
    (``country_str``), its regions and countries likewise."""
    region, country = _text(item.get("region_string")), _text(item.get("land_string"))
    code = _COUNTRIES.get((country or "").casefold())
    towns = [town.strip() for town in (place or "").split(",")]
    count = len([n for n in str(item.get("location_ids") or "").split(",") if n.strip()])
    if count <= 1:
        return distinct_places([job_location(place, city=place, region=region, country=country, country_code=code)])
    if len(towns) == count and all(towns):
        # One country for every town when the list names one.
        single = "," not in str(item.get("land_id") or "")
        return distinct_places(
            job_location(town, city=town, country_code=code if single else None) for town in towns
        )
    return distinct_places([job_location(place)])


def _one_country(places: list[JobLocation] | None) -> str | None:
    countries = {place.country_iso for place in places or []}
    return countries.pop() if len(countries) == 1 and None not in countries else None


def _apply_posting(job: Job, posting: dict[str, Any], *, named: bool) -> None:
    """Fill ``job`` from its posting. ``named``: the caller gave the
    employer's name, which only a company's legal name replaces."""
    # The description usually holds the other sections already: each is added
    # only when its lines are not there as whole lines.
    text = ""
    for section in _SECTIONS:
        part = body_text(posting.get(section))
        if part and f"\n{_lines(part)}\n" not in f"\n{_lines(text)}\n":
            text = f"{text}\n{part}" if text else part
    job.description = text[:25_000] or job.description
    job.title = _text(posting.get("title")) or job.title
    job.posted_at = _moment(posting.get("datePosted")) or job.posted_at
    organization = posting.get("hiringOrganization")
    name = organization.get("name") if isinstance(organization, dict) else None
    employer = employer_name(name)
    if employer and (not named or _LEGAL_FORM.search(employer)):
        job.company = employer
    kind = posting.get("employmentType")
    kinds = [kind] if isinstance(kind, str) else [k for k in kind or [] if isinstance(k, str)]
    types = {_EMPLOYMENT[k.upper()] for k in kinds if k.upper() in _EMPLOYMENT}
    # The list gives no type: the page is the only source.
    job.employment_type = types.pop() if len(types) == 1 else None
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
        if len(countries) > 1:
            job.country_iso = None
        elif None not in countries:
            job.country_iso = countries.pop()
        job.location = job.location or "; ".join(place.label for place in located)
    postal = [
        a["postalCode"].strip() for a in addresses
        if isinstance(a.get("postalCode"), str) and a["postalCode"].strip()
    ]
    if len(addresses) == 1 and len(postal) == 1:
        job.raw = {**(job.raw or {}), "postal_code": postal[0]}


def employer_name(value: object) -> str | None:
    """The employer a posting names, without what the portal is; ``None``
    for a sentence or a name too long to be one."""
    if not isinstance(value, str):
        return None
    name = _PORTAL_SUFFIX.sub("", _PORTAL_PREFIX.sub("", " ".join(value.split()))).strip()
    words = [word for word in name.split() if any(c.isalpha() for c in word)]
    if not name or len(name) > 100 or len(words) > 10 or _PLACEHOLDER.fullmatch(name):
        return None
    return name


def _text(value: object) -> str | None:
    return " ".join(value.split()) or None if isinstance(value, str) else None


def _language(value: str) -> str | None:
    """rexx names a language by two letters, or three for English ("eng")."""
    code = value.strip().lower()
    if code == "eng":
        return "en"
    return code if re.fullmatch(r"[a-z]{2}", code) else None


def _country(value: object) -> object:
    """A country given as text, or as a schema.org Country with a name."""
    return value.get("name") if isinstance(value, dict) else value


def _country_code(value: object) -> str | None:
    """The ISO code of a country given by its code or its name."""
    text = _text(_country(value))
    if not text:
        return None
    if len(text) == 2 and text.isascii() and text.isalpha():
        # "UK" is an alias, not an ISO code.
        return country_from_name(text) or text.upper()
    return _COUNTRIES.get(text.casefold()) or country_from_name(text)


def _day(value: object) -> datetime | None:
    """A ``YYYY-MM-DD`` date of the list; rexx writes ``0000-00-00`` for none."""
    match = _DATE.fullmatch(value.strip()[:10]) if isinstance(value, str) else None
    if match is None:
        return None
    try:
        return datetime(int(match[1]), int(match[2]), int(match[3]), tzinfo=UTC)
    except ValueError:
        return None


def _moment(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
