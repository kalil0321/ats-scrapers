"""SAP SuccessFactors careers scraper.

Used by Procter & Gamble, Pfizer, Daimler, Schindler, and many others.

SuccessFactors exposes two credential-free public job feeds:

* Recruiting Marketing sites expose RSS 2.0 at the canonical
  (typo-included, undocumented but stable) path:

      GET https://{recruiting-marketing-host}/sitemal.xml

* Legacy Recruiting Management sites expose ``Job-Listing`` XML:

      GET https://career{N}.successfactors.com/career
          ?company={ID}
          &career_ns=job_listing_summary
          &resultType=XML

Pass either a recruiting-marketing host or a public legacy career URL as
``company_slug``.

A recruiting-marketing site on the employer's own domain is that domain
pointed at SAP's ``*.jobs2web.com`` servers, which serve it by ``Host``. When
the employer lets its certificate lapse, the feed is read from SAP's name for
the site, whose certificate is checked instead.

A recruiting-marketing feed holds every posting with its full text: a large
employer's runs to hundreds of MB. It is written to a temporary file and
parsed one ``<item>`` at a time.

``get_details`` reads one posting's own page: its feed link on a
recruiting-marketing site, ``/sfcareer/jobreqcareer?jobId=…&company=…`` on a
legacy one.
"""

from __future__ import annotations

import asyncio
import contextlib
import html
import itertools
import os
import re
import socket
import tempfile
from collections.abc import Callable, Iterable, Iterator
from datetime import UTC, datetime, time
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar
from urllib.parse import parse_qs, unquote, urlencode, urljoin, urlparse, urlunparse
from xml.etree import ElementTree as ET

import httpx

from ats_scrapers.exceptions import (
    CompanyNotFoundError,
    DetailFetchError,
    PostingClosedError,
    ScraperError,
)
from ats_scrapers.fetch import RetryExhaustedError, certificate_error
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers._details import detail_request, response_error, transport_error
from ats_scrapers.scrapers._engagement import engagement_from_label
from ats_scrapers.scrapers._job_places import (
    ISO3_TO_ISO2,
    US_STATE_CODES,
    country_from_name,
    job_location,
    label_country,
)
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from ats_scrapers.fetch import Fetcher, FetchResponse

_TAG_RE = re.compile(r"<[^>]+>")
_TEMPLATE_TOKEN_RE = re.compile(r"\[\[([^\[\]]+)\]\]")
_INVALID_EMPTY_ELEMENT_RE = re.compile(r"<>\s*[^<]*?</>")
_EMPTY_LEGACY_VALUES = {"", "n/a", "na", "none", "not applicable"}
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_MAX_REDIRECTS = 5
# A retired site answers 410 at /deactivated-site/.
_GONE_STATUSES = frozenset({410})
_FEED_STATUSES = _REDIRECT_STATUSES | _GONE_STATUSES
_FEED_CHUNK = 1 << 16
# The legacy feed renders every posting in one response; large tenants take
# close to a minute before the first byte.
_LEGACY_FEED_TIMEOUT = 120.0
# Legacy career pages answer an unknown or disabled company with this box.
_LEGACY_ERROR_PAGE_RE = re.compile(r'class="[^"]*\bsysmsg error\b')
_SAP_SITE_ZONE = ".jobs2web.com"
_WORKDAY_NAMESPACE = "{http://www.workday.com/"
# Job titles are often `"Title (City, State, Country)"` — extract location
# from the trailing parens when no other source is available.
_TITLE_LOCATION_RE = re.compile(r"^(?P<title>.+?)\s*\((?P<loc>[^()]+)\)\s*$")
_LEGACY_LOCATION_COUNTRIES = {
    "australia",
    "brazil",
    "canada",
    "china",
    "denmark",
    "france",
    "germany",
    "india",
    "ireland",
    "italy",
    "japan",
    "malaysia",
    "mexico",
    "netherlands",
    "poland",
    "romania",
    "singapore",
    "south africa",
    "spain",
    "sweden",
    "switzerland",
    "taiwan",
    "thailand",
    "united arab emirates",
    "united kingdom",
    "united states",
    "vietnam",
}
# Google Merchant namespace
_GOOGLE_NS = {"g": "http://base.google.com/ns/1.0"}
_COUNTRY_CODE_ALIASES = {"UK": "GB"}
# Sites whose ``g:employer`` (and job page ``hiringOrganization``) names the
# vendor or group account that set the site up, on every job: their jobs take
# the tenant's listed name, else the channel title.
_EMPLOYER_TAG_IGNORED = frozenset({
    "careers.burckhardtcompression.com",  # Gaius HR AG
    "careers.faurecia.com",  # ADP LLC
    "careers.gpt.com.au",  # Careers at GPT Group
    "careers.irco.com",  # Gardner Denver, Inc.
    "careers.syensqo.com",  # syensqo
    "jobpostings.alberta.ca",  # Accenture Inc.
    "jobs.aegeanair.com",  # aegeanairl
    "jobs.buschvacuum.com",  # Busch Dienste GmbH
    "jobs.efw.aero",  # stengineer
    "jobs.galp.com",  # Jobs at Galp
    "jobs.prezero.com",  # Schwarz IT KG
    "jobs.scania.com",  # Volkswagen AG
    "jobs.vibrantm.com",  # SUSONITY
    "jobsearch.createyourowncareer.com",  # Levio
    "lavoraconnoi.finiper.it",  # Northgate Information Solutions Holdings
    "workforindiana.in.gov",  # INDIANAOFFICEOFTECHNOLOGY
})
# Many sites tag ``g:employer`` with the account id ("lidlstiftup2",
# "novonord"): one lower-case word. Such a job takes the tenant's listed name.
_ACCOUNT_ID_RE = re.compile(r"[a-z0-9][a-z0-9._-]*")


def _employer_name(value: str | None) -> str | None:
    """``value`` when it names an employer, not an account id."""
    return None if value is None or _ACCOUNT_ID_RE.fullmatch(value) else value

_PAGE_HEADERS = {
    "User-Agent": "Mozilla/5.0",
    "Accept": "text/html,application/xhtml+xml",
}
_JOB_SHELL_RE = re.compile(r'<div\b[^>]*\bclass="[^"]*\bjobDisplayShell\b[^>]*>', re.IGNORECASE)
_JOB_POSTING_TYPE_RE = re.compile(r'itemtype="https?://schema\.org/JobPosting"', re.IGNORECASE)
_JOB_MESSAGE_RE = re.compile(r'<div\b[^>]*\bclass="job(?:\s[^"]*)?"[^>]*>', re.IGNORECASE)
# The notice alone in that box, as every site shows it.
_JOB_NOTICE_RE = re.compile(r"\s*<p>\s*<strong>([^<]+)</strong>\s*</p>\s*</div>", re.IGNORECASE)
# What a requisition's address shows instead, there also when the job is open in
# another language. The same box may hold an error, so only known texts count.
_UNAVAILABLE_RE = re.compile(
    r'\s*<p\s+class="jobErrMsg">\s*<strong>([^<]+)</strong>\s*</p>\s*</div>', re.IGNORECASE
)
_UNAVAILABLE_TEXTS = frozenset({
    "You can't view this job because it's not available at this time.",
    "Sie können diese Stelle nicht anzeigen, da sie derzeit nicht verfügbar ist.",
    "Vous ne pouvez pas voir cette offre d’emploi car elle n’est pas disponible actuellement.",
    "No puede ver este puesto porque no está disponible en este momento.",
    "No puede visualizar este empleo porque no está disponible en este momento.",
    "Impossibile visualizzare questo lavoro perché non è disponibile al momento.",
    "U kunt deze vacature niet weergeven omdat deze momenteel niet beschikbaar is.",
    "Du kan inte visa jobbet då det inte är tillgängligt just nu.",
    "Du kan ikke få vist dette job, da det ikke er tilgængeligt p.t.",
    "Bạn không thể xem công việc này vì nó không khả dụng vào lúc này.",
    "Şu anda mevcut olmadığından bu işi görüntüleyemezsiniz.",
})
# The end of a job page's path: its posting id, or its requisition id and language.
_PAGE_ID_RE = re.compile(r"/job/(?:.*/)?(\d+)(-[a-z]{2}_[A-Z]{2})?/?$")
_INVITE_ID_RE = re.compile(r"/job-invite/(\d+)/?$")
# A requisition's address leads to its invitation, then its page.
_MAX_MOVES = 3
_NOINDEX_RE = re.compile(r'<meta\b[^>]*\bname="robots"[^>]*\bcontent="[^"]*noindex', re.IGNORECASE)
_APPLY_ID_RE = re.compile(r'\bhref="[^"]*/talentcommunity/apply/(\d+)', re.IGNORECASE)
_APPLY_BUTTON_RE = re.compile(
    r'<(?:a|button)\b[^>]*\bclass="[^"]*\bunify-apply-now\b', re.IGNORECASE
)
_APPLY_CONTROL_RE = re.compile(r'/talentcommunity/apply/|\bclass="[^"]*\bapply\b', re.IGNORECASE)
_TITLE_START_RE = re.compile(
    r'<(?P<tag>[a-z][a-z0-9]*)\b[^>]*\bitemprop="title"[^>]*>', re.IGNORECASE
)
_OG_TITLE_RE = re.compile(r'<meta\s+property="og:title"\s+content="([^"]*)"', re.IGNORECASE)
_DESCRIPTION_START_RE = re.compile(
    r'<(?P<tag>[a-z][a-z0-9]*)\b[^>]*\bitemprop="description"[^>]*>', re.IGNORECASE
)
_LEGACY_HEADING_RE = re.compile(
    r'<h1\b[^>]*\bid="candidateProfileTitle"[^>]*>(.*?)</h1>', re.IGNORECASE | re.DOTALL
)
_LEGACY_DESCRIPTION_RE = re.compile(
    r'<(?P<tag>div)\b[^>]*\bclass="[^"]*\bjoqReqDescription\b[^>]*>', re.IGNORECASE
)
_LEGACY_POSTED_RE = re.compile(r'\bid="postedOnFastDate"\s+value="(\d+)"')
# A closed posting's notice is one sentence; a job body is far longer.
_CLOSED_MESSAGE_LIMIT = 400
_STYLE_RE = re.compile(r"<(style|script)\b[^>]*>.*?</\1\s*>", re.IGNORECASE | re.DOTALL)
_LEGACY_CLOSED_RE = re.compile(
    r"<td\b[^>]*>[^<]*It has either been deleted or is no longer available for application\."
)

_EMPLOYMENT_TYPE_PATTERNS = {
    "intern": "INTERN",
    "internship": "INTERN",
    "apprentice": "INTERN",
    "trainee": "INTERN",
    "contract": "CONTRACT",
    "fixed-term": "CONTRACT",
    "fixed term": "CONTRACT",
    "freelance": "CONTRACT",
    "temporary": "TEMPORARY",
    "casual": "TEMPORARY",
    "seasonal": "TEMPORARY",
    "part-time": "PART_TIME",
    "part time": "PART_TIME",
    "parttime": "PART_TIME",
    "full-time": "FULL_TIME",
    "full time": "FULL_TIME",
    "fulltime": "FULL_TIME",
    "permanent": "FULL_TIME",
    "regular": "FULL_TIME",
}


@ScraperRegistry.register(ATSType.SUCCESSFACTORS)
class SuccessFactorsScraper(BaseScraper):
    """SAP SuccessFactors Recruiting Marketing and legacy XML scraper.

    ``company_slug`` may be a recruiting-marketing host or a legacy public
    career URL containing the tenant's ``company`` query parameter.
    """

    ats = ATSType.SUCCESSFACTORS
    # Some employers put Cloudflare in front of their site, which challenges
    # httpx but lets httpcloak through.
    fetch_escalate = True

    default_headers: ClassVar[dict[str, str]] = {
        "User-Agent": "Mozilla/5.0",
        "Accept": "application/rss+xml, application/xml, text/xml",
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
        self.company_name = company_name

    async def afetch(self) -> list[Job]:
        feed_url, legacy_company_id = self._resolve_feed_target()
        if legacy_company_id is not None:
            async with self.make_fetcher(
                timeout=max(self.timeout, _LEGACY_FEED_TIMEOUT)
            ) as fetch:
                xml_text = await fetch.get_text(feed_url)
            return self._parse_legacy_feed(
                xml_text,
                feed_url=feed_url,
                company_id=legacy_company_id,
            )
        fd, name = tempfile.mkstemp(prefix="successfactors-", suffix=".xml")
        os.close(fd)
        path = Path(name)
        try:
            async with self.make_fetcher(
                follow_redirects=False,
                missing_host_not_found=True,
            ) as fetch:
                await self._get_feed(fetch, feed_url, path)
            return self._parse_feed_file(path)
        finally:
            path.unlink(missing_ok=True)

    async def _get_feed(self, fetch: Fetcher, url: str, path: Path) -> None:
        """Write the feed to ``path``, following redirects that keep
        pointing at a feed.

        A retired site redirects its feed to ``/deactivated-site/``, to the
        employer's homepage, or to another ATS.
        """
        # Custom domains whose certificate failed, and SAP's name for each.
        sap_hosts: dict[str, str] = {}
        for _ in range(_MAX_REDIRECTS + 1):
            response = await _request_feed(fetch, url, sap_hosts, path)
            if response.status_code in _GONE_STATUSES:
                raise CompanyNotFoundError(
                    f"SuccessFactors site {self.company_slug} is deactivated"
                )
            if response.status_code not in _REDIRECT_STATUSES:
                return
            location = next(
                (
                    value
                    for key, value in response.headers.items()
                    if key.lower() == "location"
                ),
                "",
            )
            target = urljoin(url, location)
            if not urlparse(target).path.lower().endswith("/sitemal.xml"):
                raise CompanyNotFoundError(
                    f"SuccessFactors feed of {self.company_slug} redirects "
                    f"to {target}"
                )
            url = target
        raise ScraperError(
            f"SuccessFactors feed of {self.company_slug} redirects too many times"
        )

    def _resolve_feed_target(self) -> tuple[str, str | None]:
        parsed = urlparse(self.company_slug)
        query = parse_qs(parsed.query)
        company_values = query.get("company")
        if (
            parsed.scheme in {"http", "https"}
            and parsed.hostname
            and _is_legacy_host(parsed.hostname)
            and company_values
            and company_values[0].strip()
        ):
            company_id = company_values[0].strip()
            legacy_query = {
                "company": company_id,
                "career_ns": "job_listing_summary",
                "resultType": "XML",
            }
            locale_values = query.get("rcm_site_locale")
            if locale_values and locale_values[0].strip():
                legacy_query["rcm_site_locale"] = locale_values[0].strip()
            feed_url = urlunparse(
                (
                    "https",
                    parsed.hostname,
                    "/career",
                    "",
                    urlencode(legacy_query),
                    "",
                )
            )
            return feed_url, company_id
        return self._resolve_feed_url(), None

    def _resolve_feed_url(self) -> str:
        slug = self.company_slug
        if slug.startswith(("http://", "https://")):
            parsed = urlparse(slug)
            base = urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", "", ""))
            base = base.rstrip("/")
        elif "." in slug:
            base = f"https://{slug}"
        else:
            base = f"https://job.{slug}.com"
        return f"{base}/sitemal.xml"

    def _parse_legacy_feed(
        self,
        xml_text: str,
        *,
        feed_url: str,
        company_id: str,
    ) -> list[Job]:
        try:
            root = _parse_xml(xml_text)
        except ET.ParseError as exc:
            if _LEGACY_ERROR_PAGE_RE.search(xml_text):
                raise CompanyNotFoundError(
                    f"SuccessFactors company {company_id} not found"
                ) from exc
            raise ScraperError(
                f"SuccessFactors returned malformed XML: {exc}"
            ) from exc
        if root.tag != "Job-Listing":
            if _LEGACY_ERROR_PAGE_RE.search(xml_text):
                raise CompanyNotFoundError(
                    f"SuccessFactors company {company_id} not found"
                )
            raise ScraperError(
                f"SuccessFactors returned non-job-listing XML for "
                f"{self.company_slug} (root <{root.tag}>)"
            )

        parsed_feed = urlparse(feed_url)
        feed_host = parsed_feed.hostname or ""
        company = self.company_name or company_id
        day_first_dates = _legacy_dates_are_day_first(root)
        jobs: list[Job] = []
        seen: set[str] = set()
        for item in root.findall("./Job"):
            requisition_id = _first_text(item.findtext("ReqId"))
            title_raw = _first_text(item.findtext("JobTitle"))
            if not requisition_id or not title_raw or requisition_id in seen:
                continue
            title, title_location = _split_legacy_title_location(
                html.unescape(title_raw)
            )
            location = _legacy_location(item) or title_location
            seen.add(requisition_id)
            job_url = _legacy_job_url(feed_host, requisition_id, company_id)
            description = None
            if self.include_descriptions:
                replacements = {
                    child.tag: value
                    for child in item
                    if (value := _legacy_field_value(child))
                }
                replacements["id"] = requisition_id
                description = _clean_description(
                    _render_template(
                        item.findtext("Job-Description"),
                        replacements,
                    )
                )
            jobs.append(
                Job(
                    url=job_url,
                    title=title,
                    company=company,
                    ats_type=ATSType.SUCCESSFACTORS,
                    ats_id=f"{company_id}:{requisition_id}",
                    requisition_id=requisition_id,
                    location=location,
                    country_iso=_legacy_country(item) or label_country(location),
                    description=description,
                    department=_legacy_department(item),
                    posted_at=_parse_legacy_date(
                        item.findtext("Posted-Date"),
                        day_first=day_first_dates,
                    ),
                    fetched_at=datetime.now(UTC),
                )
            )
        return jobs

    def _parse_feed(self, xml_text: str) -> list[Job]:
        return self._parse_feed_with_fallback(
            lambda: _text_chunks(xml_text), lambda: xml_text
        )

    def _parse_feed_file(self, path: Path) -> list[Job]:
        return self._parse_feed_with_fallback(
            lambda: _file_chunks(path),
            lambda: path.read_text(encoding="utf-8", errors="replace"),
        )

    def _parse_feed_with_fallback(
        self,
        chunks: Callable[[], Iterable[bytes | str]],
        whole_text: Callable[[], str],
    ) -> list[Job]:
        try:
            try:
                return self._parse_feed_chunks(chunks())
            except ET.ParseError:
                # Rare: the whole text is read to strip the invalid elements.
                xml_text = whole_text()
                sanitized = _INVALID_EMPTY_ELEMENT_RE.sub("", xml_text)
                if sanitized == xml_text:
                    raise
                return self._parse_feed_chunks(_text_chunks(sanitized))
        except ET.ParseError as exc:
            raise ScraperError(
                f"SuccessFactors returned malformed XML: {exc}"
            ) from exc

    def _parse_feed_chunks(self, chunks: Iterable[bytes | str]) -> list[Job]:
        """Jobs of an RSS feed fed in pieces. Each ``<item>`` is dropped
        from the tree once read, so the parse holds one item at a time."""
        parser: ET.XMLPullParser[ET.Element] = ET.XMLPullParser(events=("start", "end"))
        host = urlparse(self._resolve_feed_url()).hostname or ""
        employer_tagged = host not in _EMPLOYER_TAG_IGNORED
        open_elements: list[ET.Element] = []
        root_tag: str | None = None
        has_channel = False
        listed = (self.company_name or "").strip() or None
        company: str | None = None if employer_tagged else listed
        # Jobs read before the channel title, which RSS does not force first.
        untitled: list[Job] = []
        jobs: list[Job] = []
        seen: set[str] = set()

        def events() -> Iterator[Any]:
            for chunk in chunks:
                parser.feed(chunk)
                yield from parser.read_events()
            parser.close()
            yield from parser.read_events()

        for event, element in events():
            if event == "start":
                if root_tag is None:
                    root_tag = element.tag
                    if root_tag.startswith(_WORKDAY_NAMESPACE):
                        raise CompanyNotFoundError(
                            f"{self.company_slug} now serves a Workday site"
                        )
                has_channel = has_channel or element.tag == "channel"
                open_elements.append(element)
                continue
            open_elements.pop()
            parent = open_elements[-1] if open_elements else None
            if (
                element.tag == "title"
                and company is None
                and parent is not None
                and parent.tag == "channel"
            ):
                company = (element.text or "").strip() or None
                continue
            if element.tag != "item":
                continue
            job = self._parse_item(
                element,
                company=company or self.company_slug,
                host=host,
                employer_tagged=employer_tagged,
            )
            tag = _first_text(element.findtext("g:employer", namespaces=_GOOGLE_NS))
            has_employer = employer_tagged and bool(_employer_name(tag) or (tag and listed))
            if parent is not None:
                parent.remove(element)
            if job is None or job.ats_id in seen:
                continue
            seen.add(job.ats_id)
            jobs.append(job)
            if company is None and not has_employer:
                untitled.append(job)

        # Some tenants front the feed with an HTML error page that parses
        # as XML but isn't RSS. Catch that.
        if root_tag is not None and root_tag.lower() != "rss" and not has_channel:
            raise ScraperError(
                f"SuccessFactors returned non-RSS XML for {self.company_slug} "
                f"(root <{root_tag}>); tenant may not expose sitemal.xml"
            )
        if company is not None:
            for job in untitled:
                job.company = company
        return jobs

    def _parse_item(
        self, item: ET.Element, *, company: str, host: str, employer_tagged: bool = True
    ) -> Job | None:
        link = (item.findtext("link") or "").strip()
        if not link:
            return None
        # ats_id: prefer the Google ID, else the trailing numeric/hash from URL.
        gid = item.findtext("g:id", namespaces=_GOOGLE_NS)
        ats_id = (gid or "").strip()
        if not ats_id:
            tail = link.rstrip("/").rsplit("/", 1)[-1]
            ats_id = re.split(r"[?&#]", tail, maxsplit=1)[0] or link
        guid = item.findtext("guid")
        if not ats_id and guid:
            ats_id = guid.strip()

        title_raw = (item.findtext("title") or "").strip() or "Untitled"
        title, location = _split_title_location(title_raw)
        feed_location = _first_text(item.findtext("g:location", namespaces=_GOOGLE_NS))
        location = location or feed_location

        description = _clean_description(item.findtext("description"))
        posted_at = _parse_pubdate(item.findtext("pubDate"))

        # Most SuccessFactors RSS feeds omit ``pubDate`` and instead
        # carry only ``g:expiration_date``. We don't surface that as
        # ``posted_at`` (it would be misleading) but a small subset of
        # tenants ship a non-namespaced ``date`` element with the post
        # date.
        if posted_at is None:
            for tag in ("postDate", "publishedDate", "pubdate", "date"):
                v = item.findtext(tag)
                if v:
                    posted_at = _parse_pubdate(v)
                    if posted_at:
                        break

        # ``g:employer`` is the actual employer name (the recruiting-
        # marketing channel title is typically the parent brand).
        employer = _first_text(item.findtext("g:employer", namespaces=_GOOGLE_NS))
        if employer and employer_tagged:
            company = _employer_name(employer) or (self.company_name or "").strip() or company

        # ``g:job_function`` is the closest analog to a ``department``
        # facet (categories like ``Professionals`` / ``Engineering`` /
        # ``Sales``).
        department = _first_text(
            item.findtext("g:job_function", namespaces=_GOOGLE_NS),
        )

        # ``g:job_type`` (rare) — when present, map to the canonical
        # employment-type enum.
        employment_type: str | None = None
        commitment: str | None = None
        job_type_text = _first_text(
            item.findtext("g:job_type", namespaces=_GOOGLE_NS),
        ) or _first_text(item.findtext("g:employment_type", namespaces=_GOOGLE_NS))
        if job_type_text:
            commitment = job_type_text
            norm = job_type_text.lower()
            for needle, mapped in _EMPLOYMENT_TYPE_PATTERNS.items():
                if needle in norm:
                    employment_type = mapped
                    break

        # ``g:expiration_date`` (Google Merchant namespace) is the source's
        # posting-expiration / valid-through value. Tenants ship it as
        # ``YYYY-MM-DD`` (date-only) or ISO 8601. Parse with
        # ``datetime.fromisoformat`` (accepts both date-only and full ISO 8601
        # with offset/``Z``) — NOT ``_parse_pubdate`` which is RFC 822 for
        # ``pubDate``. ``None`` on absence/invalid; never fall back to
        # ``posted_at``.
        application_deadline = _parse_expiration_date(
            item.findtext("g:expiration_date", namespaces=_GOOGLE_NS),
        )

        return Job(
            url=link,
            title=title,
            company=company,
            ats_type=ATSType.SUCCESSFACTORS,
            ats_id=ats_id,
            location=location,
            country_iso=_site_country(feed_location),
            description=description,
            department=department,
            employment_type=employment_type,
            engagement_type=engagement_from_label(job_type_text),
            commitment=commitment,
            posted_at=posted_at,
            application_deadline=application_deadline,
            fetched_at=datetime.now(UTC),
        )

    def get_details(self, job: Job) -> Job:
        """Read ``job``'s own page and return a filled copy; never mutates
        ``job``.

        Raises :class:`PostingClosedError` when the page says the posting is
        closed and :class:`DetailFetchError` on any other answer that is not
        the posting. No retry.
        """
        url = str(job.url)
        legacy = _legacy_posting(url)
        if legacy is not None:
            host, company_id, requisition_id = legacy
            url = _legacy_job_url(host, requisition_id, company_id)
        elif _is_legacy_host(urlparse(url).hostname or ""):
            raise DetailFetchError(
                f"SuccessFactors job URL names no requisition: {url}",
                status_code=None,
                url=url,
            )
        asked, response = url, self._detail_response(url)
        seen = {url}
        requisition = legacy[2] if legacy else None
        while len(seen) <= _MAX_MOVES:
            requisition = requisition or _requisition_in(url)
            moved = _moved_to(url, response, requisition)
            if moved is None or moved in seen:
                break
            seen.add(moved)
            url, response = moved, self._detail_response(moved)
        if response.status_code != 200:
            location = response.headers.get("Location")
            reason = f"{response.status_code} to {location}" if location else None
            raise response_error("SuccessFactors", url, response, reason=reason)
        detail = job.model_copy(deep=True)
        try:
            if legacy is not None and _legacy_posting(url):
                self._apply_legacy_page(detail, url, response, legacy)
            else:
                posting = _PAGE_ID_RE.search(unquote(urlparse(asked).path))
                if legacy is not None:
                    detail.ats_id = detail.ats_id or f"{legacy[1]}:{legacy[2]}"
                    detail.requisition_id = legacy[2]
                elif url != asked and posting:
                    detail.ats_id = detail.ats_id or posting[1] + (posting[2] or "")
                # The caller may have named the language, in an address or for the board.
                named = (posting and posting[2]) or "locale=" in f"{job.url} {self.company_slug}"
                _apply_site_page(detail, url, response, moved=url != asked and not named)
        except (AttributeError, TypeError, ValueError) as exc:  # ValidationError included
            raise response_error("SuccessFactors", url, response, reason="a malformed page") from exc
        detail.fetched_at = datetime.now(UTC)
        if detail.ats_id != job.ats_id:
            # Validated again so ``global_id`` follows the ``ats_id`` the page filled.
            return Job.model_validate(detail.model_dump())
        return detail

    def get_description(self, job: Job) -> str | None:
        """Return the listing or page text, or ``None`` for a closed or unreadable page.
        A page read fills in any missing location, country or posting date on ``job``."""
        if job.description:
            return job.description
        try:
            detail = self.get_details(job)
        except (DetailFetchError, PostingClosedError):
            return None
        if job.location is None and detail.location:
            job.location = detail.location
        if job.country_iso is None and detail.country_iso:
            job.country_iso = detail.country_iso
        if job.posted_at is None and detail.posted_at:
            job.posted_at = detail.posted_at
        return detail.description

    def _detail_response(self, url: str) -> httpx.Response:
        """GET one job page without following redirects.

        A custom domain whose certificate lapsed is read from SAP's name for
        it, as the feed is.
        """
        host = urlparse(url).hostname or ""
        try:
            return detail_request(self, url, headers=_PAGE_HEADERS, follow_redirects=False)
        except httpx.HTTPError as exc:
            sap_host = self._run_sync(_sap_host_after_certificate_failure(host, exc))
            if sap_host is None:
                raise transport_error("SuccessFactors", url, exc) from exc
        target = urlunparse(urlparse(url)._replace(netloc=sap_host))
        try:
            return detail_request(
                self, target, headers={**_PAGE_HEADERS, "Host": host}, follow_redirects=False
            )
        except httpx.HTTPError as exc:
            raise transport_error("SuccessFactors", target, exc) from exc

    def _apply_legacy_page(
        self,
        job: Job,
        url: str,
        response: httpx.Response,
        posting: tuple[str, str, str],
    ) -> None:
        # A removed requisition answers 200 with a message in place of the job,
        # under an empty title, the site's own one or none. Only the English
        # message is matched: other locales and other empty pages stay unknown.
        _, company_id, requisition_id = posting
        page = response.text
        described = _LEGACY_DESCRIPTION_RE.search(page)
        if (
            _LEGACY_CLOSED_RE.search(page)
            and not described
            and not re.search(r'\bid="applyButton', page)
        ):
            raise PostingClosedError(
                f"SuccessFactors requisition {requisition_id} of {company_id} is closed: {url}"
            )
        heading = _LEGACY_HEADING_RE.search(page)
        if heading is None and described:
            # A site's own heading has no fixed markup, the page's title names the job.
            heading = re.search(
                rf"<title>([^<]*\({re.escape(requisition_id)}\))\s*</title>", page, re.IGNORECASE
            )
        title = _clean_description(heading[1]) if heading else None
        if not title:
            raise response_error(
                "SuccessFactors", url, response, reason="a page without the requisition"
            )
        # "Career Opportunities: {title} ({id})", the label in the site's language.
        title = re.sub(rf"\s*\({re.escape(requisition_id)}\)$", "", title)
        title = title.split(": ", 1)[-1]
        job.title, title_location = _split_legacy_title_location(title)
        row_location, row_country = _legacy_row_location(page, requisition_id) or (None, None)
        job.location = title_location or row_location or job.location
        job.country_iso = label_country(title_location) or row_country or job.country_iso
        job.company = self.company_name or job.company
        job.ats_id = job.ats_id or f"{company_id}:{requisition_id}"
        job.requisition_id = requisition_id
        if description := _page_text(_element_html(page, _LEGACY_DESCRIPTION_RE)):
            job.description = description
        if posted := _LEGACY_POSTED_RE.search(page):
            with contextlib.suppress(OverflowError, OSError, ValueError):
                job.posted_at = datetime.fromtimestamp(int(posted[1]) / 1000, UTC)


def _moved_to(url: str, response: httpx.Response, requisition: str | None) -> str | None:
    """Where the page of the same job is, when ``response`` redirects there.

    A site gives the requisition of a posting id, a legacy URL the invitation of
    its requisition, and a renamed host the same id. Any other address,
    ``/errorpage/`` first, says nothing about the job. ``requisition`` is the
    one known so far.
    """
    if not response.has_redirect_location:
        return None
    try:
        # A page read under SAP's name still redirects within the public host.
        target = urljoin(url, response.headers["Location"])
        to, source = urlparse(target), urlparse(url)
    except ValueError:
        return None
    if to.scheme != "https":
        return None
    if invite := _INVITE_ID_RE.search(to.path):
        handed = _is_legacy_host(source.hostname or "") and invite[1] == requisition
        return target if handed else None
    if not (goal := _PAGE_ID_RE.search(unquote(to.path))):
        return None
    page = _PAGE_ID_RE.search(unquote(source.path))
    same_host = source.netloc == to.netloc
    # Another employer can have the same id.
    named = page is not None and _same_name(source.path, to.path)
    if goal[2] and requisition:
        same = goal[1] == requisition and (same_host or named)
    elif goal[2]:
        same = same_host and named
    elif page:
        same = not page[2] and goal[1] == page[1] and (same_host or named)
    else:
        same = same_host and _INVITE_ID_RE.search(source.path) is not None
    return target if same else None


def _requisition_in(url: str) -> str | None:
    path = unquote(urlparse(url).path)
    if invite := _INVITE_ID_RE.search(path):
        return invite[1]
    page = _PAGE_ID_RE.search(path)
    return page[1] if page and page[2] else None


def _same_name(path: str, other: str) -> bool:
    """Whether two job addresses name the same job: one may add a place to it."""
    names = []
    for address in (path, other):
        name = html.unescape(unquote(address.rstrip("/").split("/")[-2]))
        words = re.findall(r"\w+", name.lower())
        names.append(f" {' '.join(words)} ")
    short, long = sorted(names, key=len)
    enough = 2 * len(short.split()) >= len(long.split())
    return enough and short.strip() not in ("", "job") and short in long


def _takes_applications(page: str, url: str) -> bool:
    """Whether the page has an apply button for its own id, and for no other."""
    own = _PAGE_ID_RE.search(unquote(urlparse(url).path))
    if own is None or not re.search(rf"\bjobID\s*:\s*{own[1]}\b", page):
        return False
    ids = set(_APPLY_ID_RE.findall(page))
    return ids == {own[1]} or (not ids and _APPLY_BUTTON_RE.search(page) is not None)


def _apply_site_page(
    job: Job, url: str, response: httpx.Response, *, moved: bool = False
) -> None:
    """Fill ``job`` from a recruiting-marketing job page.

    ``moved``: the site itself chose this address, and so the language of the job.
    """
    # A closed posting answers 200 with the site's "position filled" message in
    # place of the job, on a page kept from search engines. Some live pages hold a
    # title only, or load their text with a script, so a short text proves nothing:
    # the page must also have no description and no way to apply.
    # An id the site never had redirects to /errorpage/, as a server error does.
    page = response.text
    shell = _JOB_SHELL_RE.search(page)
    if shell is None:
        raise response_error("SuccessFactors", url, response, reason="a page without a job")
    box = _JOB_MESSAGE_RE.search(page, shell.end())
    notice = _JOB_NOTICE_RE.match(page, box.end()) if box else None
    message = html.unescape(notice[1]).strip() if notice else ""
    unavailable = _UNAVAILABLE_RE.match(page, box.end()) if box else None
    if unavailable:
        message = html.unescape(unavailable[1]).strip()
        if not moved or message not in _UNAVAILABLE_TEXTS:
            message = ""
    if (
        0 < len(message) <= _CLOSED_MESSAGE_LIMIT
        and _NOINDEX_RE.search(page)
        and not _DESCRIPTION_START_RE.search(page)
        and not _APPLY_CONTROL_RE.search(page)
    ):
        raise PostingClosedError(f"SuccessFactors posting is closed ({message}): {url}")
    if unavailable:
        raise response_error("SuccessFactors", url, response, reason="a message without a job")
    # Some templates leave out the JobPosting type or the title's markup.
    open_page = _takes_applications(page, url)
    if not open_page and not _JOB_POSTING_TYPE_RE.search(shell[0]):
        raise response_error(
            "SuccessFactors", url, response, reason="an untyped job without a closed notice"
        )
    title_text = _clean_description(_element_html(page, _TITLE_START_RE))
    if not title_text and open_page and (named := _OG_TITLE_RE.search(page)):
        title_text = _first_text(html.unescape(named[1]))
    if not title_text:
        # A posting is live only when its own page names it.
        raise response_error("SuccessFactors", url, response, reason="a job without a title")
    job.title, title_location = _split_title_location(title_text)
    address = _meta_content(page, "streetAddress")
    if location := title_location or address:
        job.location = location
    job.country_iso = _site_country(address) or job.country_iso
    company = _employer_name(_meta_content(page, "hiringOrganization"))
    if company and (urlparse(url).hostname or "") not in _EMPLOYER_TAG_IGNORED:
        job.company = company
    if description := _page_text(_element_html(page, _DESCRIPTION_START_RE)):
        job.description = description
    # A posting day is a midnight. A site that posts its jobs again on a schedule
    # writes the time of the last round instead, later than the posting.
    posted = _parse_page_date(_meta_content(page, "datePosted"))
    if posted and posted.time() == time.min:
        job.posted_at = posted
    elif posted and posted == job.posted_at:
        job.posted_at = None
    if deadline := _parse_page_date(_meta_content(page, "validThrough")):
        job.application_deadline = deadline
    if not job.ats_id:
        job.ats_id = urlparse(url).path.rstrip("/").rsplit("/", 1)[-1] or None


def _legacy_row_location(page: str, requisition_id: str) -> tuple[str, str | None] | None:
    """The place and country in a requisition row whose fields vary by employer."""
    row = re.search(rf"<b>\s*{re.escape(requisition_id)}\s*</b>(.*?)</div>", page, re.DOTALL)
    if row is None:
        return None
    values = [
        value
        for raw in re.findall(r"<b>([^<]*)</b>", row[1])
        if (value := html.unescape(raw).strip())
    ]
    for value in values:
        parts = value.split("-")
        if len(parts) < 3:
            continue
        code, region, *rest = parts
        # The city ends where the street address starts with its number.
        city_parts = list(itertools.takewhile(lambda part: not part.strip()[:1].isdigit(), rest))
        city = "-".join(city_parts).strip()
        # The country lookup also accepts names and aliases.
        if code.upper() in ISO3_TO_ISO2 and region.isalnum() and city:
            return f"{city}, {region}", country_from_name(code, alpha3=True)
    for value in values:
        country = label_country(value)
        if country or "," in value:
            return value, country
    return (values[0], None) if len(values) == 1 else None


def _page_text(value: str | None) -> str | None:
    """Text of a page fragment, without its style and script blocks."""
    return _clean_description(_STYLE_RE.sub(" ", value)) if value else None


def _legacy_job_url(host: str, requisition_id: str, company_id: str) -> str:
    return urlunparse(
        (
            "https",
            host,
            "/sfcareer/jobreqcareer",
            "",
            urlencode({"jobId": requisition_id, "company": company_id}),
            "",
        )
    )


def _legacy_posting(url: str) -> tuple[str, str, str] | None:
    """Host, company id and requisition id of a legacy career job URL."""
    parsed = urlparse(url)
    host = parsed.hostname or ""
    if not _is_legacy_host(host):
        return None
    query = parse_qs(parsed.query)
    company = _first_text(next(iter(query.get("company", [])), None))
    requisition = _first_text(
        next(iter(query.get("jobId") or query.get("career_job_req_id") or []), None)
    )
    if not company or not requisition:
        return None
    return host, company, requisition


def _meta_content(page: str, name: str) -> str | None:
    match = re.search(
        rf'<meta\b(?=[^>]*\bitemprop="{name}")[^>]*\bcontent="([^"]*)"', page, re.IGNORECASE
    )
    return _first_text(html.unescape(match[1])) if match else None


def _element_html(page: str, start: re.Pattern[str], pos: int = 0) -> str | None:
    """The inner HTML of the first element whose start tag ``start`` matches
    (its ``tag`` group naming the element), or ``None`` when it never closes."""
    opening = start.search(page, pos)
    if opening is None:
        return None
    tags = re.compile(rf"<(/?){opening['tag']}\b[^>]*>", re.IGNORECASE)
    depth = 1
    for tag in tags.finditer(page, opening.end()):
        if tag[1]:
            depth -= 1
            if depth == 0:
                return page[opening.end() : tag.start()]
        elif not tag[0].endswith("/>"):
            depth += 1
    return None


def _parse_page_date(value: str | None) -> datetime | None:
    """A job page's Java date, such as ``Thu Nov 19 02:00:00 UTC 2026``."""
    parts = (value or "").split()
    if len(parts) != 6 or parts[4] not in {"UTC", "GMT"}:
        return None
    _, month, day, clock, _, year = parts
    try:
        return datetime.strptime(f"{month} {day} {year} {clock}", "%b %d %Y %H:%M:%S").replace(
            tzinfo=UTC
        )
    except ValueError:
        return None


def _split_title_location(raw: str) -> tuple[str, str | None]:
    """Some tenants format titles as ``"Title (City, State, Country)"``.
    Strip the parens into a separate location. Leave the title untouched
    when the trailing parens look like a department/category instead."""
    match = _TITLE_LOCATION_RE.match(raw)
    if not match:
        return raw, None
    inner = match.group("loc").strip()
    # Heuristic: a location usually has a comma OR ends in a 2-letter
    # country/state code. Reject single-word parens like "(Remote)".
    if "," in inner or re.search(r"\b[A-Z]{2}\b", inner):
        return match.group("title").strip(), inner
    return raw, None


def _split_legacy_title_location(raw: str) -> tuple[str, str | None]:
    match = _TITLE_LOCATION_RE.match(raw)
    if not match:
        return raw, None
    inner = match.group("loc").strip()
    parts = [part.strip() for part in inner.split(",")]
    if len(parts) < 2:
        return raw, None
    tail = parts[-1]
    is_country = tail.casefold() in _LEGACY_LOCATION_COUNTRIES
    is_three_letter_code = re.fullmatch(r"[A-Z]{3}", tail) is not None
    has_state_and_country_codes = (
        len(parts) >= 3
        and re.fullmatch(r"[A-Z]{2}", parts[-2]) is not None
        and re.fullmatch(r"[A-Z]{2}", tail) is not None
    )
    if not (is_country or is_three_letter_code or has_state_and_country_codes):
        return raw, None
    return match.group("title").strip(), inner


def _first_text(value: object) -> str | None:
    if isinstance(value, str):
        return value.strip() or None
    return None


def _legacy_field_value(element: ET.Element) -> str | None:
    return _first_text(element.text) or _first_text(element.findtext("value"))


def _legacy_labeled_fields(item: ET.Element) -> list[tuple[str, str]]:
    fields: list[tuple[str, str]] = []
    for child in item:
        label = _first_text(child.findtext("label"))
        value = _first_text(child.findtext("value"))
        if (
            not label
            or not value
            or _legacy_value_is_empty(value)
        ):
            continue
        fields.append((label, value))
    return fields


def _legacy_value_is_empty(value: str) -> bool:
    normalized = re.sub(r"\s+", " ", value).strip().casefold()
    return (
        normalized in _EMPTY_LEGACY_VALUES
        or "not applicable" in normalized
    )


def _legacy_location(item: ET.Element) -> str | None:
    direct = _first_text(item.findtext("Location"))
    if direct and not _legacy_value_is_empty(direct):
        return html.unescape(direct)

    generic_locations: list[str] = []
    specific_locations: list[str] = []
    cities: list[str] = []
    states: list[str] = []
    countries: list[str] = []
    for label, value in _legacy_labeled_fields(item):
        normalized = re.sub(r"[^a-z]+", " ", label.casefold()).strip()
        if "additional" in normalized:
            continue
        if normalized == "location":
            generic_locations.append(value)
        elif "location" in normalized:
            specific_locations.append(value)
        elif "city" in normalized or "town" in normalized:
            cities.append(value)
        elif "state" in normalized or "province" in normalized:
            states.append(value)
        elif "country" in normalized or normalized == "region":
            countries.append(value)

    if specific_locations:
        return html.unescape(specific_locations[0])

    if generic_locations:
        generic = generic_locations[0]
        generic_normalized = generic.casefold()
        atomic_values = [*cities, *states, *countries]
        if "," in generic or (
            len(atomic_values) >= 2
            and all(
                value.casefold() in generic_normalized
                for value in atomic_values
            )
        ):
            return html.unescape(generic)

    components: list[str] = []
    seen_components: set[str] = set()
    for value in (*cities, *states, *countries, *generic_locations):
        normalized = value.casefold()
        if normalized not in seen_components:
            components.append(value)
            seen_components.add(normalized)
    if not components:
        return None
    return html.unescape(", ".join(components))


def _legacy_country(item: ET.Element) -> str | None:
    """The first country a legacy country field names. Multi-select fields
    join their values with ``|`` ("Finland|Sweden"); some values carry a code
    ("UK - United Kingdom")."""
    for label, value in _legacy_labeled_fields(item):
        normalized = re.sub(r"[^a-z]+", " ", label.casefold()).strip()
        if "country" not in normalized or "additional" in normalized:
            continue
        first = html.unescape(value).split("|", 1)[0].strip()
        if code := (
            _country_code(first)
            or country_from_name(first)
            or country_from_name(first.rpartition(" - ")[2])
        ):
            return code
    return None


def _site_country(place: str | None) -> str | None:
    """The country of a recruiting-marketing place, written "City, State,
    Country, Postcode" with the parts it lacks left out: a code ("Bratislava,
    SK", "Mexico City, MX, CP 53390") or a name ("Canton, OH, United States")."""
    parts = [part.strip() for part in (place or "").split(",") if part.strip()]
    # Postcodes come last, alone ("92611", "1012 CH") or after the country ("US 97458").
    while parts and any(char.isdigit() for char in parts[-1]):
        chunk = parts.pop()
        letters = " ".join(word for word in chunk.split() if not any(c.isdigit() for c in word))
        if not chunk[0].isdigit() and _country_part(letters):
            parts.append(letters)
            break
    if not parts:
        return None
    # "Atlanta, GA" names a state; "Berlin, Berlin, DE" and a lone "DE" a country.
    if len(parts) == 2 and parts[-1] in US_STATE_CODES:
        return None
    return _country_part(parts[-1])


def _country_part(value: str) -> str | None:
    # A state name gives none: "Atlanta, Georgia".
    return _country_code(value) or label_country(value)


def _country_code(value: str) -> str | None:
    """The country an ISO 3166-1 alpha-2 code names ("CH", and "UK" for GB)."""
    if not re.fullmatch(r"[A-Z]{2}", value):
        return None
    entry = job_location(country_code=_COUNTRY_CODE_ALIASES.get(value, value))
    return entry.country_iso if entry else None


def _legacy_department(item: ET.Element) -> str | None:
    for tag in ("Department", "Division"):
        direct = _first_text(item.findtext(tag))
        if direct and not _legacy_value_is_empty(direct):
            return html.unescape(direct)
    for label, value in _legacy_labeled_fields(item):
        normalized = re.sub(r"[^a-z]+", " ", label.casefold()).strip()
        if normalized in {"department", "job function", "function"}:
            return html.unescape(value)
    return None


def _is_legacy_host(host: str) -> bool:
    normalized = host.lower().rstrip(".")
    return normalized.endswith(
        (
            ".successfactors.com",
            ".successfactors.eu",
            ".sapsf.com",
            ".sapsf.eu",
            ".sapsf.cn",
        )
    )


async def _sap_host_after_certificate_failure(
    host: str, exc: BaseException
) -> str | None:
    """SAP's name for ``host`` when ``exc`` is its certificate failing to verify."""
    if not host or host.endswith(_SAP_SITE_ZONE) or certificate_error(exc) is None:
        return None
    canonical = await _canonical_name(host)
    return canonical if canonical and canonical.endswith(_SAP_SITE_ZONE) else None


async def _canonical_name(host: str) -> str | None:
    """The name ``host``'s DNS aliases end at."""
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(
            host, 443, type=socket.SOCK_STREAM, flags=socket.AI_CANONNAME
        )
    except OSError:
        return None
    names = [info[3] for info in infos if info[3]]
    return names[0].rstrip(".").lower() if names else None


async def _request_feed(
    fetch: Fetcher, url: str, sap_hosts: dict[str, str], path: Path
) -> FetchResponse:
    """GET ``url`` into ``path``, from SAP's name for its host once the host's
    certificate failed; ``sap_hosts`` keeps the names found."""
    host = urlparse(url).hostname or ""
    if host not in sap_hosts:
        try:
            return await fetch.request(
                "GET", url, handled=_FEED_STATUSES, into=path
            )
        except (RetryExhaustedError, CompanyNotFoundError) as exc:
            sap_host = await _sap_host_after_certificate_failure(host, exc)
            if sap_host is None:
                raise
            sap_hosts[host] = sap_host
    target = urlunparse(urlparse(url)._replace(netloc=sap_hosts[host]))
    return await fetch.request(
        "GET", target, headers={"Host": host}, handled=_FEED_STATUSES, into=path
    )


def _file_chunks(path: Path) -> Iterator[bytes]:
    with path.open("rb") as fh:
        while chunk := fh.read(_FEED_CHUNK):
            yield chunk


def _text_chunks(text: str) -> Iterator[str]:
    for start in range(0, len(text), _FEED_CHUNK):
        yield text[start : start + _FEED_CHUNK]


def _parse_xml(xml_text: str) -> ET.Element:
    try:
        return ET.fromstring(xml_text)
    except ET.ParseError:
        sanitized = _INVALID_EMPTY_ELEMENT_RE.sub("", xml_text)
        if sanitized == xml_text:
            raise
        return ET.fromstring(sanitized)


def _render_template(
    value: object,
    replacements: dict[str, str],
) -> object:
    if not isinstance(value, str):
        return value
    return _TEMPLATE_TOKEN_RE.sub(
        lambda match: replacements.get(match.group(1), ""),
        value,
    )


def _clean_description(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = html.unescape(value)
    text = _TAG_RE.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:25_000] or None


def _parse_pubdate(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None


def _parse_expiration_date(value: object) -> datetime | None:
    """Parse ``g:expiration_date`` (SuccessFactors application deadline).

    Tenants ship this as date-only ``YYYY-MM-DD`` or full ISO 8601 (optionally
    ending in ``Z``). Use ``datetime.fromisoformat`` — NOT ``_parse_pubdate``
    (RFC 822, for ``pubDate``). Return ``None`` on absence or invalid input; the
    caller never falls back to ``posted_at``.
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _legacy_dates_are_day_first(root: ET.Element) -> bool:
    day_first_votes = 0
    month_first_votes = 0
    for value in root.iterfind("./Job/Posted-Date"):
        parts = (value.text or "").strip().split("/")
        if len(parts) != 3:
            continue
        try:
            first, second = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        if first > 12 >= second:
            day_first_votes += 1
        elif second > 12 >= first:
            month_first_votes += 1
    return day_first_votes > month_first_votes


def _parse_legacy_date(
    value: object,
    *,
    day_first: bool = False,
) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    slash_format = "%d/%m/%Y" if day_first else "%m/%d/%Y"
    for date_format in (slash_format, "%Y-%m-%d"):
        try:
            return datetime.strptime(value.strip(), date_format).replace(
                tzinfo=UTC
            )
        except ValueError:
            continue
    return None
