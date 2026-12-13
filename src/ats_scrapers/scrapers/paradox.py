"""Paradox career sites, on the employer's own host (``careers.example.com``).

``/sitemap.xml`` names the site's job sitemaps (``sitemap-{search}-{language}.xml``,
one per job search the site offers). They list each posting at
``/{title}/job/{id}`` (``/{language}/{title}/job/{id}`` in another language)
with the time it last changed (``lastmod``, kept as ``source_updated_at``).
Searches overlap: a posting listed twice is read once, at its first address.
A posting missing from every job sitemap is closed. The sitemaps name no
titles, so posting pages are read, with or without ``include_descriptions``:
their schema.org data gives the title, the employer, the places, the date and
the description (left out with ``include_descriptions=False``).

A site also shows postings that Paradox copies from the employer's other ATS
(Workday, Greenhouse): their apply button leads to that ATS, which is read on
its own, so they are left out. The others apply through Paradox, by a link
(``https://{x}.paradox.ai/co/{account}/Job?job_id={id}...``, kept as
``apply_url``) or through its chat on the page, whose button has no link.

``known`` holds postings read before, by posting URL, as this scraper read
them, the copies too (``raw["paradox_copy"]``). A posting whose sitemap
``lastmod`` is the one stored is taken from it without reading its page.

``pacer`` spaces each request, every try included, shared with any other
scraper given the same pacer. A 429's ``Retry-After`` holds the whole pacer.
A site that answers 403 refuses the reader (a bot wall answers so): the read
fails and is not tried another way.
"""

from __future__ import annotations

import asyncio
import html
import ipaddress
import logging
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, ClassVar
from urllib.parse import parse_qs, unquote, urlsplit

import httpx
from pydantic import HttpUrl

from ats_scrapers.exceptions import (
    CompanyNotFoundError,
    DetailFetchError,
    PostingClosedError,
    ScraperError,
)
from ats_scrapers.fetch import RetryExhaustedError
from ats_scrapers.models import ATSType, EmploymentType, Job, primary_country
from ats_scrapers.scrapers._details import detail_request, response_error, transport_error
from ats_scrapers.scrapers._job_places import distinct_places, job_location
from ats_scrapers.scrapers._posting_detail import body_text, job_posting
from ats_scrapers.scrapers._public_page import REDIRECTS
from ats_scrapers.scrapers._slug import require_http_url
from ats_scrapers.scrapers._source_timestamp import source_timestamp
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from collections.abc import Mapping, MutableMapping

    from ats_scrapers.fetch import Fetcher, FetchResponse, HostPacer

logger = logging.getLogger(__name__)

INDEX_URL = "https://{host}/sitemap.xml"
DETAIL_CONCURRENCY = 2
# Tries at a request when a pacer is given, each one paced.
PACED_ATTEMPTS = 3
MAX_DESCRIPTION_LEN = 25_000

_LOC = re.compile(r"<loc>\s*([^<\s]+)\s*</loc>")
_URL = re.compile(r"<url>(.*?)</url>", re.DOTALL)
_LASTMOD = re.compile(r"<lastmod>\s*([^<\s]+)\s*</lastmod>")
# Job sitemaps; the others list the site's content pages (sitemap-content.xml)
# or brand pages (sitemap-group-...).
_JOB_SITEMAP = re.compile(r"^/sitemap-[0-9a-f]{8}-[a-z]{2}(?:-[a-z]{2})?\.xml$", re.IGNORECASE)
_POSTING_PATH = re.compile(r"^(?:/[a-z]{2}(?:-[a-z]{2})?)?/[^/]+/job/([^/]+?)/?$", re.IGNORECASE)
_TAG = re.compile(r"<(?:a|button)\b([^>]*)>", re.IGNORECASE)
_ATTRIBUTE = re.compile(r"""([a-z][a-z-]*)\s*=\s*(?:"([^"]*)"|'([^']*)')""", re.IGNORECASE)
_APPLY = re.compile(r"apply", re.IGNORECASE)
# Answers after which a paced request is sent again.
_AGAIN = frozenset({408, 429}) | frozenset(range(500, 600))
_INVISIBLE = re.compile(r"[­​-‍⁠﻿]")
_EMPLOYMENT: dict[str, EmploymentType] = {
    "FULL_TIME": "FULL_TIME",
    "PART_TIME": "PART_TIME",
    "CONTRACTOR": "CONTRACT",
    "TEMPORARY": "TEMPORARY",
    "INTERN": "INTERN",
}


class _CopyError(Exception):
    """A posting page that applies through another ATS."""


class _UnreadableError(Exception):
    """A posting page that carries no posting that can be read."""


@ScraperRegistry.register(ATSType.PARADOX)
class ParadoxScraper(BaseScraper):
    """One Paradox career site, given by its address (``https://careers.example.com``)
    or its host."""

    ats = ATSType.PARADOX

    default_headers: ClassVar[dict[str, str]] = {
        "User-Agent": "Mozilla/5.0 (compatible; ats-scrapers/1.0)",
        "Accept": "text/html,application/xhtml+xml,application/xml",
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

    async def afetch(self) -> list[Job]:
        # With a pacer, each try is made in ``_send`` so that the pacer counts it.
        retries = {"retries": 1} if self.pacer is not None else {}
        async with self.make_fetcher(follow_redirects=False, missing_host_not_found=True, **retries) as fetch:
            postings = await self._postings(fetch)
            read: dict[str, Job | None] = {}
            unreadable: list[str] = []
            pending = iter(postings.items())

            async def worker() -> None:
                for url, (posting_id, changed) in pending:
                    try:
                        read[url] = await self._posting(fetch, url, posting_id, changed)
                    except _UnreadableError:
                        unreadable.append(url)

            workers = [asyncio.ensure_future(worker()) for _ in range(min(DETAIL_CONCURRENCY, len(postings)))]
            try:
                await asyncio.gather(*workers)
            finally:
                # One failure ends the pass before the client closes.
                for task in workers:
                    task.cancel()
                await asyncio.gather(*workers, return_exceptions=True)
        # A job sitemap lists posting pages only: most of them without a
        # posting is a maintenance or block page, not closed postings.
        if unreadable and len(unreadable) * 2 > len(postings):
            raise ScraperError(
                f"Paradox site {self.host}: {len(unreadable)} of {len(postings)} posting pages carry no posting",
            )
        jobs = [job for url in postings if (job := read.get(url)) is not None]
        return [job for job in jobs if not (job.raw or {}).get("paradox_copy")]

    def get_description(self, job: Job) -> str | None:
        """Fill ``job`` from its page and return the description; ``None``
        when the page cannot be read or the posting is gone."""
        if not job.description:
            try:
                read = self.get_details(job)
            except (DetailFetchError, PostingClosedError) as exc:
                logger.warning("Paradox posting %s not read: %s", job.url, exc)
                return None
            self._adopt_detail(job, read)
            job.description = read.description
        return job.description

    def get_details(self, job: Job) -> Job:
        """Read ``job``'s page and return a filled copy; never mutates ``job``.

        Raises :class:`PostingClosedError` when the site answers that the
        posting is gone (404 or 410) or its page now applies through another
        ATS, and :class:`DetailFetchError` on any other answer that is not the
        posting, a redirect included. One request, no retry.
        """
        url = str(job.url)
        parts = urlsplit(url)
        match = _POSTING_PATH.match(parts.path)
        if parts.scheme != "https" or (parts.hostname or "").lower() != self.host or not match:
            raise DetailFetchError(
                f"Paradox job URL is not a posting page of {self.host}: {url}", status_code=None, url=url,
            )
        if self.pacer is not None:
            self.pacer.wait_sync(url)
        try:
            response = detail_request(self, url, follow_redirects=False)
        except httpx.HTTPError as exc:
            raise transport_error("Paradox", url, exc) from exc
        if response.status_code in (404, 410):
            raise PostingClosedError(f"Paradox posting {url} is gone ({response.status_code})")
        seconds = _retry_after(response.headers)
        if response.status_code == 429 and seconds is not None and self.pacer is not None:
            self.pacer.hold(url, seconds)
        if response.status_code != 200:
            raise response_error("Paradox", url, response)
        posting = job_posting(response.text)
        if not posting:
            raise response_error("Paradox", url, response, reason="a page without the posting")
        detail = job.model_copy(deep=True)
        try:
            _apply_posting(detail, posting, response.text, unquote(match.group(1)), self.company_name)
        except _CopyError as exc:
            raise PostingClosedError(f"Paradox posting {url} {exc}") from None
        except (AttributeError, TypeError, ValueError) as exc:  # ValidationError included
            raise response_error("Paradox", url, response, reason="a malformed posting") from exc
        detail.fetched_at = datetime.now(UTC)
        return detail

    async def _postings(self, fetch: Fetcher) -> dict[str, tuple[str, datetime | None]]:
        """The postings the job sitemaps list on this host, in order: each
        posting URL with its id and the time it last changed."""
        index = await self._sitemap(fetch, INDEX_URL.format(host=self.host), "sitemapindex")
        maps = [
            url for url in _LOC.findall(index)
            if (parts := urlsplit(url)).hostname == self.host and _JOB_SITEMAP.match(parts.path)
        ]
        postings: dict[str, tuple[str, datetime | None]] = {}
        seen: set[str] = set()
        for sitemap in maps:
            for entry in _URL.findall(await self._sitemap(fetch, sitemap, "urlset")):
                location = _LOC.search(entry)
                parts = urlsplit(html.unescape(location.group(1))) if location else None
                match = _POSTING_PATH.match(parts.path) if parts else None
                if not (parts and match and (parts.hostname or "").lower() == self.host):
                    continue
                posting_id = unquote(match.group(1))
                if posting_id in seen:
                    continue
                seen.add(posting_id)
                changed = _LASTMOD.search(entry)
                url = str(HttpUrl(f"https://{self.host}{parts.path}"))
                postings[url] = (posting_id, source_timestamp(changed.group(1)) if changed else None)
        return postings

    async def _sitemap(self, fetch: Fetcher, url: str, root: str) -> str:
        response = await self._send(fetch, url, REDIRECTS)
        if response.status_code in REDIRECTS:
            raise CompanyNotFoundError(f"Paradox site {self.host}: {url} redirects elsewhere")
        text = response.text
        if f"<{root}" not in text or not text.rstrip().endswith(f"</{root}>"):
            raise ScraperError(f"Paradox site {self.host}: {url} is not a complete sitemap")
        return text

    async def _posting(self, fetch: Fetcher, url: str, posting_id: str, changed: datetime | None) -> Job | None:
        """The posting as a job: the one in ``known`` when the sitemap says it
        has not changed since, else read from its page and stored there."""
        stored = self.known.get(url) if self.known is not None else None
        if (
            stored is not None
            and changed is not None
            and stored.source_updated_at == changed
            and str(stored.url) == url
            # A stored posting without its text is read again for it.
            and (stored.description or not self.include_descriptions or (stored.raw or {}).get("paradox_copy"))
        ):
            job = stored.model_copy(deep=True)
            job.fetched_at = datetime.now(UTC)
        else:
            read = await self._read(fetch, url, posting_id, changed)
            if read is None:
                return None
            if self.known is not None:
                self.known[url] = read
            job = read.model_copy(deep=True)
        if not self.include_descriptions:
            job.description = None
        return job

    async def _read(self, fetch: Fetcher, url: str, posting_id: str, changed: datetime | None) -> Job | None:
        """The posting read from its page; ``None`` when it is gone or moved.
        Raises :class:`_UnreadableError` when its page carries no posting. A
        page that cannot be read fails the read: leaving it out would report
        an open posting closed."""
        response = await self._send(fetch, url, REDIRECTS | {404, 410})
        if response.status_code in REDIRECTS or response.status_code in (404, 410):
            logger.info("Paradox posting %s answered %d", url, response.status_code)
            return None
        posting = job_posting(response.text)
        if not posting:
            logger.warning("Paradox posting %s has no posting data", url)
            raise _UnreadableError(url)
        job = Job(
            url=HttpUrl(url),
            title=posting_id,
            company=self.company_name or self.host,
            ats_type=self.ats,
            ats_id=f"{self.host}:{posting_id}",
            source_updated_at=changed,
            fetched_at=datetime.now(UTC),
        )
        try:
            _apply_posting(job, posting, response.text, posting_id, self.company_name)
        except _CopyError:
            job.raw = {"paradox_copy": True}
        except (AttributeError, TypeError, ValueError) as exc:  # ValidationError included
            logger.warning("Paradox posting %s cannot be read: %s", url, exc)
            raise _UnreadableError(url) from exc
        return job

    async def _send(self, fetch: Fetcher, url: str, handled: frozenset[int]) -> FetchResponse:
        if self.pacer is None:
            return await fetch.request("GET", url, handled=handled)
        response: FetchResponse | None = None
        for attempt in range(1, PACED_ATTEMPTS + 1):
            last = attempt == PACED_ATTEMPTS
            await self.pacer.wait(url)
            try:
                response = await fetch.request("GET", url, handled=handled | _AGAIN)
            except RetryExhaustedError:
                # No answer (connection failed): tried again, unless it was the last try.
                if last:
                    raise
                continue
            if response.status_code not in _AGAIN:
                return response
            seconds = _retry_after(response.headers)
            if response.status_code == 429 and seconds is not None:
                # Held on the last try too: the other sites behind this pacer wait.
                self.pacer.hold(url, seconds)
            if not last and response.status_code != 429 and seconds is not None:
                await asyncio.sleep(seconds)
        status = response.status_code if response is not None else "no answer"
        raise RetryExhaustedError(f"{fetch.label}: {url} returned {status} after {PACED_ATTEMPTS} attempts")


def site_host(slug: str) -> str:
    """The host of a Paradox site address or host name; refuses addresses
    that are not an https site on a public host name and the default port,
    and Paradox's own hosts (the apply chat, the assets)."""
    text = slug.strip()
    address = text if "://" in text else f"https://{text}"
    # Refuses credentials and hosts that name internal targets.
    require_http_url(address, provider="ParadoxScraper")
    parts = urlsplit(address)
    host = (parts.hostname or "").lower().rstrip(".")
    try:
        port = parts.port
    except ValueError:
        port = -1
    if parts.scheme != "https" or port not in (None, 443) or _is_ip(host) or "." not in host:
        raise ScraperError(f"ParadoxScraper needs an https site on a host name, got {slug!r}")
    if host == "paradox.ai" or host.endswith(".paradox.ai"):
        raise ScraperError(f"ParadoxScraper needs an employer's career site, not Paradox's own host {host!r}")
    return host


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    return True


def _retry_after(headers: Mapping[str, str]) -> float | None:
    """The seconds a ``Retry-After`` header asks to wait, when it gives a number."""
    wait = headers.get("Retry-After") or headers.get("retry-after")
    return float(wait) if isinstance(wait, str) and wait.isdigit() else None


def apply_targets(page: str) -> list[str]:
    """Where the page's apply buttons lead: the links of its ``a`` and
    ``button`` tags whose class or label names applying."""
    targets = []
    for tag in _TAG.finditer(page):
        attributes = {
            match.group(1).lower(): html.unescape(match.group(2) if match.group(2) is not None else match.group(3))
            for match in _ATTRIBUTE.finditer(tag.group(1))
        }
        if not _APPLY.search(f"{attributes.get('class', '')} {attributes.get('aria-label', '')}"):
            continue
        target = attributes.get("href") or attributes.get("data-href")
        if target and target.lower().startswith("https://"):
            targets.append(target.strip())
    return targets


def _through_paradox(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return host == "paradox.ai" or host.endswith(".paradox.ai")


def _applies_for(url: str, posting_id: str) -> bool:
    """Whether ``url`` applies through Paradox for this posting: its ``job_id``
    is the posting's id, or the id and a ``_`` suffix."""
    parts = urlsplit(url)
    job_id = parse_qs(parts.query).get("job_id", [""])[0]
    return (
        _through_paradox(url)
        and "/co/" in parts.path
        and (job_id == posting_id or job_id.startswith(f"{posting_id}_"))
    )


def _apply_posting(job: Job, posting: dict[str, Any], page: str, posting_id: str, company: str | None) -> None:
    """Fill ``job`` from its page; the employer is ``company`` when the caller
    names it, else the one the posting names, else the site's host."""
    title = posting.get("title")
    if not isinstance(title, str) or not _clean(title):
        raise ValueError("a posting without a title")
    job.title = _clean(title)
    site = (urlsplit(str(job.url)).hostname or "").lower()
    targets = apply_targets(page)
    elsewhere = [t for t in targets if not _through_paradox(t) and (urlsplit(t).hostname or "").lower() != site]
    if elsewhere:
        raise _CopyError(f"applies through {urlsplit(elsewhere[0]).hostname}")
    link = next((t for t in targets if _applies_for(t, posting_id)), None)
    job.apply_url = HttpUrl(link) if link else None
    # The page gives the whole posting: on a refresh, a field it no longer
    # gives is cleared.
    job.description = body_text(posting.get("description"))[:MAX_DESCRIPTION_LEN] or None
    job.posted_at = _moment(posting.get("datePosted"))
    job.application_deadline = _moment(posting.get("validThrough"))
    organization = posting.get("hiringOrganization")
    name = organization.get("name") if isinstance(organization, dict) else None
    job.company = company or (_clean(name) if isinstance(name, str) else "") or urlsplit(str(job.url)).hostname or job.company
    kind = posting.get("employmentType")
    kinds = [kind] if isinstance(kind, str) else [k for k in kind or [] if isinstance(k, str)]
    types = {_EMPLOYMENT[k.upper()] for k in kinds if k.upper() in _EMPLOYMENT}
    job.employment_type = types.pop() if len(types) == 1 else None
    identifier = posting.get("identifier")
    value = identifier.get("value") if isinstance(identifier, dict) else None
    job.requisition_id = (_clean(value) or None) if isinstance(value, str) else None
    job.is_remote = True if posting.get("jobLocationType") == "TELECOMMUTE" else None
    _apply_places(job, posting.get("jobLocation"))


def _apply_places(job: Job, found: object) -> None:
    places = [p for p in (found if isinstance(found, list) else [found]) if isinstance(p, dict)]
    addresses = [p["address"] for p in places if isinstance(p.get("address"), dict)]
    located = distinct_places(
        job_location(
            city=address.get("addressLocality"),
            region=address.get("addressRegion"),
            **_country(address.get("addressCountry")),
        )
        for address in addresses
    )
    job.locations = located or None
    job.country_iso = primary_country(located) if located else None
    job.location = "; ".join(place.label for place in located) if located else None


def _country(value: object) -> dict[str, str]:
    """``addressCountry`` as a code or a name: schema.org allows a two-letter
    code, a name, or a Country with its name."""
    if isinstance(value, dict):
        value = value.get("name")
    text = _clean(value) if isinstance(value, str) else ""
    if len(text) == 2 and text.isalpha():
        return {"country_code": text.upper()}
    return {"country": text} if text else {}


def _clean(text: str) -> str:
    return " ".join(_INVISIBLE.sub("", text).split())


def _moment(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
