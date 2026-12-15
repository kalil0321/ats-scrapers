"""BITE career sites, on the employer's own host (``bewerbung.example.de``).

A site lists its postings in its sitemap, each at ``/jobposting/{hash}``
with the time it was last changed (``lastmod``, kept as
``source_updated_at``); the hash names the posting across BITE, and another
site's host redirects it to its own. A posting missing from the sitemap is
closed. The sitemap names no titles, so posting pages are read, with or
without ``include_descriptions``: their schema.org data gives the title, the
employer, the places, the dates and the description (left out with
``include_descriptions=False``). A posting page that does not answer fails
the read; one without readable posting data or answering 404 or 410 is left
out. Open applications are left out. The apply form is linked, not read
(``robots.txt`` disallows it).

``known`` holds postings read before, by posting URL, as this scraper
returned them; each posting read is stored there. A posting whose sitemap
``lastmod`` is the one stored is taken from it without reading its page.

A site is read on its own host only: redirects are followed within it, and a
site that redirects elsewhere has left BITE.

Every site is served by the same BITE servers. ``pacer`` spaces each request,
every try included, shared with any other scraper given the same pacer: to
count all sites together, group every host, e.g.
``HostPacer(rate, key=lambda _host: "")``. A 429's ``Retry-After`` holds the
whole pacer. With ``retry_routes``, a refused or failed try is made again at
once through the next address instead, and the pacer is not held.
"""

from __future__ import annotations

import asyncio
import ipaddress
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
from ats_scrapers.fetch import MAX_RETRY_AFTER, RetryExhaustedError
from ats_scrapers.models import ATSType, EmploymentType, Job, SalaryPeriod, primary_country
from ats_scrapers.scrapers._details import detail_request, response_error, transport_error
from ats_scrapers.scrapers._job_places import country_from_name, distinct_places, job_location
from ats_scrapers.scrapers._posting_detail import body_text, job_posting
from ats_scrapers.scrapers._posting_fields import finite_number
from ats_scrapers.scrapers._public_page import REDIRECTS
from ats_scrapers.scrapers._slug import require_http_url
from ats_scrapers.scrapers._source_timestamp import source_timestamp
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from collections.abc import Mapping, MutableMapping

    from ats_scrapers.fetch import Fetcher, FetchResponse, HostPacer

logger = logging.getLogger(__name__)

SITEMAP_URL = "https://{host}/sitemap.xml.gz"
POSTING_URL = "https://{host}/jobposting/{hash}"
DETAIL_CONCURRENCY = 2
# A site with more postings than this is not read: a list cut short would
# pass for a complete one.
MAX_POSTINGS = 3000
SITE_REDIRECTS = 5
# Tries at a request when a pacer is given, each one paced.
PACED_ATTEMPTS = 3

_POSTING_PATH = re.compile(r"^/jobposting/([0-9a-f]{40})/?$")
_URL = re.compile(r"<url>(.*?)</url>", re.DOTALL)
_LOC = re.compile(r"<loc>\s*([^<\s]+)\s*</loc>")
_LASTMOD = re.compile(r"<lastmod>\s*([^<\s]+)\s*</lastmod>")
# Answers after which a paced request is sent again.
_AGAIN = frozenset({408, 429}) | frozenset(range(500, 600))
# Soft hyphens and zero-width characters that employers leave in titles and names.
_INVISIBLE = re.compile(r"[\u00ad\u200b-\u200d\u2060\ufeff]")
# Hosts of BITE itself: ``jobs.b-ite.com`` lists the postings of many employers.
_VENDOR_HOST = re.compile(r"(?:.+\.)?b-ite\.(?:com|de|io|net)")
# An open application ("Initiativbewerbung") is published like a job but offers none.
_OPEN_APPLICATION = re.compile(
    r"\binitiativ(?:e|-)?\s*-?\s*bewerb|\binitiativstelle\b|^\s*initiativ\s*(?:\(|$)|\binitiativ bewerben\b|"
    r"\bspontanbewerbung|\bopen application\b|\bunsolicited application\b|"
    # Spanish, French and Dutch sites.
    r"\bauto-?candidatura\b|\bcandidatura espont|\bcandidature spontan|\bopen sollicitatie\b",
    re.IGNORECASE,
)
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


class _MovedError(Exception):
    """A redirect to another host."""

    def __init__(self, target: str) -> None:
        super().__init__(target)
        self.target = target


@ScraperRegistry.register(ATSType.BITE)
class BiteScraper(BaseScraper):
    """One BITE career site, given by its address (``https://bewerbung.example.de``)
    or its host."""

    ats = ATSType.BITE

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
        pacer: HostPacer | None = None,
        known: MutableMapping[str, Job] | None = None,
    ) -> None:
        self.host = site_host(company_slug)
        super().__init__(
            f"https://{self.host}",
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=proxy,
        )
        self.company_name = " ".join((company_name or "").split()) or None
        self.pacer = pacer
        self.known = known
        self._unreadable = 0

    async def afetch(self) -> list[Job]:
        self._unreadable = 0
        # With a pacer, each try is made in ``_send`` so that the pacer counts it.
        retries = {"retries": 1} if self.pacer is not None else {}
        async with self.make_fetcher(follow_redirects=False, missing_host_not_found=True, **retries) as fetch:
            postings = await self._postings(fetch)
            jobs = await self._read_all(fetch, postings)
        return jobs

    def get_description(self, job: Job) -> str | None:
        """Fill ``job`` from its page and return the description; ``None``
        when the page cannot be read or the posting is closed."""
        if not job.description:
            try:
                read = self.get_details(job)
            except (DetailFetchError, PostingClosedError) as exc:
                logger.warning("BITE posting %s not read: %s", job.url, exc)
                return None
            self._adopt_detail(job, read)
            job.description = read.description
        return job.description

    def get_details(self, job: Job) -> Job:
        """Read ``job``'s page and return a filled copy; never mutates ``job``.

        Raises :class:`PostingClosedError` when the site answers that the
        posting is gone (404 or 410) and :class:`DetailFetchError` on any
        other answer that is not the posting, a redirect included. One
        request, no retry.
        """
        url = str(job.url)
        parts = urlsplit(url)
        if (
            parts.scheme != "https"
            or (parts.hostname or "").lower() != self.host
            or _port(parts) not in (None, 443)
            or not _POSTING_PATH.match(parts.path)
        ):
            raise DetailFetchError(
                f"BITE job URL is not a posting page of {self.host}: {url}", status_code=None, url=url,
            )
        if self.pacer is not None:
            self.pacer.wait_sync(url)
        try:
            response = detail_request(self, url, follow_redirects=False)
        except httpx.HTTPError as exc:
            raise transport_error("BITE", url, exc) from exc
        if response.status_code in (404, 410):
            raise PostingClosedError(f"BITE posting {url} is gone ({response.status_code})")
        seconds = _retry_after(response.headers)
        if response.status_code == 429 and seconds is not None and self.pacer is not None:
            self.pacer.hold(url, min(seconds, MAX_RETRY_AFTER))
        if response.status_code != 200:
            raise response_error("BITE", url, response)
        posting = job_posting(response.text)
        if not posting:
            raise response_error("BITE", url, response, reason="a page without the posting")
        detail = job.model_copy(deep=True)
        try:
            _apply_posting(detail, posting, self.company_name or self.host)
        except (AttributeError, TypeError, ValueError) as exc:  # ValidationError included
            raise response_error("BITE", url, response, reason="a malformed posting") from exc
        detail.fetched_at = datetime.now(UTC)
        return detail

    async def _postings(self, fetch: Fetcher) -> list[tuple[str, datetime | None]]:
        """The postings the sitemap lists on this host, in order: each hash
        with the time the posting was last changed, when the sitemap gives it."""
        url = SITEMAP_URL.format(host=self.host)
        try:
            response = await self._get(fetch, url)
        except _MovedError as moved:
            raise CompanyNotFoundError(f"BITE site {self.host} redirects to {moved.target}") from None
        text = response.text
        if response.status_code != 200 or "<urlset" not in text or not text.rstrip().endswith("</urlset>"):
            raise ScraperError(f"BITE site {self.host} has no sitemap ({response.status_code})")
        entries = _URL.findall(text)
        postings: dict[str, datetime | None] = {}
        for entry in entries:
            location = _LOC.search(entry)
            parts = urlsplit(location.group(1)) if location else None
            match = _POSTING_PATH.match(parts.path) if parts else None
            if match and parts and (parts.hostname or "").lower() == self.host:
                changed = _LASTMOD.search(entry)
                postings.setdefault(match.group(1), source_timestamp(changed.group(1)) if changed else None)
        if entries and not postings:
            # The host serves another site's sitemap.
            raise CompanyNotFoundError(f"BITE site {self.host} lists no BITE posting")
        if len(postings) > MAX_POSTINGS:
            raise ScraperError(f"BITE site {self.host} lists more than {MAX_POSTINGS} postings")
        return list(postings.items())

    async def _read_all(self, fetch: Fetcher, postings: list[tuple[str, datetime | None]]) -> list[Job]:
        read: dict[str, Job | None] = {}
        pending = iter(postings)
        hashes = [posting_hash for posting_hash, _ in postings]

        async def worker() -> None:
            for posting_hash, changed in pending:
                read[posting_hash] = await self._posting(fetch, posting_hash, changed)

        workers = [asyncio.ensure_future(worker()) for _ in range(min(DETAIL_CONCURRENCY, len(postings)))]
        try:
            await asyncio.gather(*workers)
        finally:
            # One failure ends the pass before the client closes.
            for task in workers:
                task.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
        jobs = [job for posting_hash in hashes if (job := read.get(posting_hash)) is not None]
        if not jobs and self._unreadable and self._unreadable == len(hashes):
            raise ScraperError(f"BITE site {self.host} lists {len(hashes)} postings and none could be read")
        return [job for job in jobs if not _OPEN_APPLICATION.search(job.title)]

    async def _posting(self, fetch: Fetcher, posting_hash: str, changed: datetime | None) -> Job | None:
        """The posting as a job: the one in ``known`` when the sitemap says it
        has not changed since, else read from its page and stored there."""
        url = POSTING_URL.format(host=self.host, hash=posting_hash)
        stored = self.known.get(url) if self.known is not None else None
        if (
            stored is not None
            and changed is not None
            and stored.source_updated_at == changed
            and stored.ats_id == posting_hash
            and str(stored.url) == url
            # A stored posting without its text is read again for it.
            and (stored.description or not self.include_descriptions)
        ):
            job = stored.model_copy(deep=True)
            job.fetched_at = datetime.now(UTC)
        else:
            read = await self._job(fetch, posting_hash, changed)
            if read is None:
                return None
            if self.known is not None:
                self.known[url] = read
            job = read.model_copy(deep=True)
        if not self.include_descriptions:
            job.description = None
        return job

    async def _job(self, fetch: Fetcher, posting_hash: str, changed: datetime | None) -> Job | None:
        """The posting read from its page; ``None`` when it is gone, belongs to
        another site or its page carries no posting. A page that cannot be
        read fails the read: leaving it out would report an open posting closed."""
        url = POSTING_URL.format(host=self.host, hash=posting_hash)
        try:
            response = await self._get(fetch, url, handled=frozenset({404, 410}))
        except _MovedError as moved:
            logger.info("BITE posting %s redirects to %s", url, moved.target)
            return None
        if response.status_code in (404, 410):
            return None
        posting = job_posting(response.text)
        title = posting.get("title")
        if not isinstance(title, str) or not title.strip():
            logger.warning("BITE posting %s has no posting data", url)
            self._unreadable += 1
            return None
        job = Job(
            url=HttpUrl(url),
            title=" ".join(title.split()),
            company=self.company_name or self.host,
            ats_type=self.ats,
            ats_id=posting_hash,
            source_updated_at=changed,
            fetched_at=datetime.now(UTC),
        )
        try:
            _apply_posting(job, posting, self.company_name or self.host)
        except (AttributeError, TypeError, ValueError) as exc:  # ValidationError included
            logger.warning("BITE posting %s cannot be read: %s", url, exc)
            self._unreadable += 1
            return None
        return job

    async def _get(
        self, fetch: Fetcher, url: str, *, handled: frozenset[int] = frozenset(),
    ) -> FetchResponse:
        """``url``, following redirects within the site's host only."""
        for _ in range(SITE_REDIRECTS + 1):
            response = await self._send(fetch, url, REDIRECTS | handled)
            if response.status_code not in REDIRECTS:
                return response
            location = next((v for k, v in response.headers.items() if k.lower() == "location"), "")
            target = urljoin(url, location)
            parts = urlsplit(target)
            if (
                not location
                or parts.scheme != "https"
                or (parts.hostname or "").lower() != self.host
                or _port(parts) not in (None, 443)
            ):
                raise _MovedError(target or "nowhere")
            url = target
        raise ScraperError(f"BITE site {self.host}: {url} redirects more than {SITE_REDIRECTS} times")

    async def _send(self, fetch: Fetcher, url: str, handled: frozenset[int]) -> FetchResponse:
        if self.pacer is None:
            return await fetch.request("GET", url, handled=handled)
        for attempt in range(1, PACED_ATTEMPTS + 1):
            last = attempt == PACED_ATTEMPTS
            await self.pacer.wait(url)
            route = fetch.route
            try:
                response = await fetch.request("GET", url, handled=handled | _AGAIN)
            except RetryExhaustedError:
                # No answer (connection failed): tried again, unless it was the last try.
                if last:
                    raise
                fetch.rotate(url, "got no answer", route)
                continue
            if response.status_code not in _AGAIN:
                return response
            if not last and fetch.rotate(url, f"returned {response.status_code}", response.route):
                # Not held: the pacer spaces this scraper's requests through
                # every address, and the wait asked is for the one left.
                continue
            seconds = _retry_after(response.headers)
            if response.status_code == 429 and seconds is not None:
                # Held on the last try too: the other sites behind this pacer wait.
                self.pacer.hold(url, min(seconds, MAX_RETRY_AFTER))
            if seconds is not None and seconds > MAX_RETRY_AFTER:
                raise RetryExhaustedError(
                    f"{fetch.label}: {url} returned {response.status_code} and asked "
                    f"to retry after {seconds:,.0f}s"
                )
            if last:
                break
            if response.status_code != 429 and seconds is not None:
                # Only this request was asked to wait.
                await asyncio.sleep(seconds)
        raise RetryExhaustedError(
            f"{fetch.label}: {url} returned {response.status_code} after {PACED_ATTEMPTS} attempts"
        )


def _retry_after(headers: Mapping[str, str]) -> float | None:
    """The seconds a ``Retry-After`` header asks to wait, when it gives a number."""
    wait = headers.get("Retry-After") or headers.get("retry-after")
    return float(wait) if isinstance(wait, str) and wait.isdigit() else None


def site_host(slug: str) -> str:
    """The host of a BITE site address or host name; refuses addresses that
    are not an https site on a public host name and the default port."""
    text = slug.strip()
    address = text if "://" in text else f"https://{text}"
    # Refuses credentials and hosts that name internal targets.
    require_http_url(address, provider="BiteScraper")
    parts = urlsplit(address)
    host = (parts.hostname or "").lower().rstrip(".")
    if parts.scheme != "https" or _port(parts) not in (None, 443) or _is_ip(host):
        raise ScraperError(f"BiteScraper needs an https site on a host name, got {slug!r}")
    if _VENDOR_HOST.fullmatch(host):
        raise ScraperError(f"BiteScraper needs an employer's career site, not BITE's own host {host!r}")
    return host


def _port(parts: SplitResult) -> int | None:
    """The address's port; -1 when it is not a valid one."""
    try:
        return parts.port
    except ValueError:
        return -1


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    return True


def _apply_posting(job: Job, posting: dict[str, Any], company: str) -> None:
    title = posting.get("title")
    if not isinstance(title, str) or not _clean(title):
        raise ValueError("a posting without a title")
    job.title = _clean(title)
    # The page gives the whole posting: on a refresh, a field it no longer
    # gives is cleared.
    job.description = body_text(posting.get("description"))[:25_000] or None
    job.posted_at = _moment(posting.get("datePosted"))
    job.application_deadline = _moment(posting.get("validThrough"))
    organization = posting.get("hiringOrganization")
    name = organization.get("name") if isinstance(organization, dict) else None
    job.company = _clean(name) if isinstance(name, str) and _clean(name) else _clean(company)
    kind = posting.get("employmentType")
    kinds = [kind] if isinstance(kind, str) else [k for k in kind or [] if isinstance(k, str)]
    types = {_EMPLOYMENT[k.upper()] for k in kinds if k.upper() in _EMPLOYMENT}
    job.employment_type = types.pop() if len(types) == 1 else None
    _apply_places(job, posting.get("jobLocation"))
    _apply_salary(job, posting.get("baseSalary"))


def _clean(text: str) -> str:
    return " ".join(_INVISIBLE.sub("", text).split())


def _apply_places(job: Job, found: object) -> None:
    places = [p for p in (found if isinstance(found, list) else [found]) if isinstance(p, dict)]
    addresses = [p["address"] for p in places if isinstance(p.get("address"), dict)]
    located = distinct_places(
        job_location(
            city=address.get("addressLocality"),
            region=_region(address.get("addressRegion"), address.get("addressCountry")),
            country_code=_country_code(address.get("addressCountry")),
        )
        for address in addresses
    )
    # A refreshed posting may have moved: nothing of its previous place is kept.
    raw = {key: value for key, value in (job.raw or {}).items() if key != "postal_code"}
    job.raw = raw or None
    job.lat = job.lon = None
    job.locations = located or None
    if not located:
        job.location = job.country_iso = None
        return
    job.country_iso = primary_country(located)
    job.location = "; ".join(place.label for place in located)
    postal = [a["postalCode"].strip() for a in addresses if isinstance(a.get("postalCode"), str) and a["postalCode"].strip()]
    if len(addresses) == 1 and len(postal) == 1:
        raw["postal_code"] = postal[0]
        job.raw = raw
    # Coordinates only for a posting with a single place.
    geo = places[0].get("geo") if len(places) == 1 else None
    if isinstance(geo, dict):
        lat, lon = finite_number(geo.get("latitude")), finite_number(geo.get("longitude"))
        if lat is not None and lon is not None and -90 <= lat <= 90 and -180 <= lon <= 180 and (lat, lon) != (0, 0):
            job.lat, job.lon = lat, lon


def _apply_salary(job: Job, salary: object) -> None:
    """Pay from ``baseSalary``: amounts on the salary itself or in its
    ``value``; BITE sends the fields with empty amounts when none is given."""
    job.salary_min = job.salary_max = job.salary_currency = job.salary_period = None
    if not isinstance(salary, dict):
        return
    value = salary.get("value")
    holder = value if isinstance(value, dict) else salary
    low = finite_number(holder.get("minValue"))
    high = finite_number(holder.get("maxValue"))
    if low is None and high is None:
        low = high = finite_number(holder.get("value") if holder is value else value)
    currency = salary.get("currency")
    if (low is None and high is None) or not isinstance(currency, str) or len(currency.strip()) != 3:
        return
    if (low is not None and low <= 0) or (high is not None and high <= 0):
        return
    if low is not None and high is not None and low > high:
        return
    unit = holder.get("unitText") or salary.get("unitText")
    job.salary_min, job.salary_max = low, high
    job.salary_currency = currency.strip().upper()
    job.salary_period = _PERIODS.get(unit.strip().upper()) if isinstance(unit, str) else None


def _region(value: object, country: object) -> object:
    """The region, unless it repeats the country (``DE`` for ``de``)."""
    country = _country(country)
    if isinstance(value, str) and isinstance(country, str) and value.strip().casefold() == country.strip().casefold():
        return None
    return value


def _country(value: object) -> object:
    """A country given as text, or as a schema.org Country with a name."""
    return value.get("name") if isinstance(value, dict) else value


def _country_code(value: object) -> str | None:
    """The ISO code of a country given by its code or its name."""
    name = _country(value)
    text = " ".join(name.split()) if isinstance(name, str) else ""
    if len(text) == 2 and text.isascii() and text.isalpha():
        # "UK" is an alias, not an ISO code.
        return country_from_name(text) or text.upper()
    return country_from_name(text)


def _moment(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
