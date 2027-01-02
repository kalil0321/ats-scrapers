"""NEOGOV / GovernmentJobs public RSS 2.0 job feeds.

Every public-sector agency on NEOGOV exposes an unauthenticated RSS 2.0 feed at
``https://www.governmentjobs.com/SearchEngine/JobsFeed?agency={agency}``
carrying all open postings with full HTML descriptions (summary, examples of
duties, qualifications, supplemental information), structured salary ranges,
employment type, department, requisition number, location, postal code, and
closing dates.
"""

from __future__ import annotations

import html
import re
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, ClassVar
from urllib.parse import parse_qs, urlsplit

import httpx
from pydantic import HttpUrl

from ats_scrapers.exceptions import (
    CompanyNotFoundError,
    DetailFetchError,
    PostingClosedError,
    ScraperError,
)
from ats_scrapers.models import (
    ATSType,
    EmploymentType,
    Job,
    normalize_compensation_period,
)
from ats_scrapers.scrapers._details import (
    detail_request,
    is_challenge,
    response_error,
    stated_pay,
    transport_error,
    with_known,
)
from ats_scrapers.scrapers._htmltree import collapse, parse_html
from ats_scrapers.scrapers._job_places import label_country
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

_NS = {"j": "http://www.neogov.com/namespaces/JobListing"}
_AGENCY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_RESERVED_SLUGS = frozenset({
    "about", "apply", "careers", "default.cfm", "help", "home",
    "jobs", "login", "search", "searchengine",
})
_JOB_ID_IN_URL_RE = re.compile(r"/jobs/(\d+)")
_AGENCY_IN_URL_RE = re.compile(r"/careers/([^/]+)/jobs/")
_DOUBLE_STATE_RE = re.compile(r"^(.*),\s*([A-Z]{2}),\s*\2$")
_TRAILING_STATE_RE = re.compile(r",\s*([A-Z]{2})$")
_TRAILING_SUBSECOND_RE = re.compile(r"(\d{2}:\d{2}:\d{2}):\d+$")
_REMOTE_RE = re.compile(r"\bremote\b", re.IGNORECASE)

_US_STATES = frozenset({
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "DC", "FL",
    "GA", "HI", "ID", "IL", "IN", "IA", "KS", "KY", "LA", "ME",
    "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH",
    "NJ", "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI",
    "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY",
})
_US_TERRITORY_ISO = {"AS": "AS", "GU": "GU", "MP": "MP", "PR": "PR", "VI": "VI"}


def _item_link(item: ET.Element) -> str:
    return (item.findtext("link") or item.findtext("guid") or "").strip()


def parse_neogov_agency(value: str) -> str:
    """Extract and validate a NEOGOV agency key from a bare slug or portal URL."""
    raw = value.strip()
    if _AGENCY_RE.fullmatch(raw) and raw.lower() not in _RESERVED_SLUGS:
        return raw.lower()
    parsed = urlsplit(raw)
    host = (parsed.hostname or "").lower()
    if parsed.scheme in ("http", "https") and host in (
        "www.governmentjobs.com",
        "governmentjobs.com",
        "agency.governmentjobs.com",
    ):
        qs = parse_qs(parsed.query)
        agency_param = (qs.get("agency") or qs.get("Agency") or [""])[0].strip().lower()
        if agency_param and _AGENCY_RE.fullmatch(agency_param) and agency_param not in _RESERVED_SLUGS:
            return agency_param
        segments = [seg for seg in parsed.path.split("/") if seg]
        if host == "agency.governmentjobs.com" and segments:
            candidate = segments[0].lower()
            if _AGENCY_RE.fullmatch(candidate) and candidate not in _RESERVED_SLUGS:
                return candidate
        if len(segments) >= 2 and segments[0].lower() == "careers":
            candidate = segments[1].lower()
            if _AGENCY_RE.fullmatch(candidate) and candidate not in _RESERVED_SLUGS:
                return candidate
    raise ScraperError(f"Invalid NEOGOV agency slug or URL: {value!r}")


def _clean_agency_name(raw: str) -> str:
    name = collapse(html.unescape(raw))
    match = _DOUBLE_STATE_RE.match(name)
    if match:
        return f"{match.group(1).strip()}, {match.group(2)}"
    return name


def _parse_rfc2822_utc(raw: str | None) -> datetime | None:
    text = (raw or "").strip()
    if not text or text.lower() == "continuous":
        return None
    text = _TRAILING_SUBSECOND_RE.sub(r"\1", text)
    try:
        dt = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _parse_positive_float(raw: str | None) -> float | None:
    text = (raw or "").strip().replace(",", "")
    if not text:
        return None
    try:
        val = float(text)
    except ValueError:
        return None
    return val if val > 0 else None


def _parse_employment_type(raw: str | None) -> EmploymentType | None:
    text = (raw or "").strip()
    if not text:
        return None
    if re.search(r"\bintern(?:ship)?\b", text, re.IGNORECASE):
        return "INTERN"
    if re.search(r"\b(?:temp(?:orary)?|seasonal)\b", text, re.IGNORECASE):
        return "TEMPORARY"
    if re.search(r"\bcontract(?:or)?\b", text, re.IGNORECASE):
        return "CONTRACT"
    if re.search(r"\bpart[\s-]*time\b", text, re.IGNORECASE):
        return "PART_TIME"
    if re.search(r"\bfull[\s-]*time\b", text, re.IGNORECASE):
        return "FULL_TIME"
    return None


def _country_from_state(state: str | None) -> str | None:
    if not state:
        return None
    if state in _US_STATES:
        return "US"
    return _US_TERRITORY_ISO.get(state)


def _format_location(raw_location: str, agency_state: str | None) -> str | None:
    loc = collapse(html.unescape(raw_location))
    if not loc:
        return None
    if agency_state and not re.search(rf"\b{re.escape(agency_state)}\b", loc):
        return f"{loc}, {agency_state}"
    return loc


@ScraperRegistry.register(ATSType.NEOGOV)
class NeogovScraper(BaseScraper):
    """Fetch open postings for one NEOGOV / GovernmentJobs public agency."""

    ats = ATSType.NEOGOV
    default_headers: ClassVar[dict[str, str]] = {
        "User-Agent": "Mozilla/5.0",
        "Accept": "application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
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
        agency = parse_neogov_agency(company_slug)
        super().__init__(
            agency,
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=proxy,
        )
        self.agency = agency
        self.company_name = " ".join((company_name or "").split()) or None
        self.board_url = f"https://www.governmentjobs.com/careers/{agency}"
        self.feed_url = f"https://www.governmentjobs.com/SearchEngine/JobsFeed?agency={agency}"

    async def afetch(self) -> list[Job]:
        async with self.make_fetcher(follow_redirects=True) as fetch:
            response = await fetch.request("GET", self.feed_url, handled=frozenset({404}))
        if response.status_code == 404:
            raise CompanyNotFoundError(f"NEOGOV agency {self.agency!r} was not found")
        return self._parse_feed(response.text)

    def get_description(self, job: Job) -> str | None:
        if job.description:
            return job.description
        if not job.ats_id:
            return None
        try:
            return self.get_details(job).description
        except (DetailFetchError, PostingClosedError):
            return None

    def get_details(self, job: Job) -> Job:
        """Reload the agency's RSS feed once and return the matching live posting.

        Raises PostingClosedError when the feed no longer lists it, and
        DetailFetchError for any failed or malformed read. One request, no retries.
        """
        if not job.ats_id:
            raise ScraperError("NEOGOV get_details requires job.ats_id")
        for item in self._read_feed_once():
            if item.ats_id == job.ats_id:
                if job.company:
                    item.company = job.company
                return with_known(item, job, stated=stated_pay(item))
        raise PostingClosedError(f"NEOGOV posting {job.ats_id!r} is no longer open")

    def enrich_descriptions(self, jobs: list[Job]) -> list[Job]:
        """Fill missing descriptions from one feed read for the whole agency."""
        if not any(not job.description and job.ats_id for job in jobs):
            return jobs
        try:
            live = self._read_feed_once()
        except DetailFetchError:
            return jobs
        descriptions = {item.ats_id: item.description for item in live if item.description}
        for job in jobs:
            if not job.description and (description := descriptions.get(job.ats_id)):
                job.description = description[:25_000]
        return jobs

    def _read_feed_once(self) -> list[Job]:
        url = self.feed_url
        response = None
        try:
            response = detail_request(self, url, preserve_status=True)
            if response.status_code != 200 or is_challenge(response):
                raise response_error("NEOGOV", url, response)
            return self._parse_feed(response.text, descriptions=True)
        except DetailFetchError:
            raise
        except CompanyNotFoundError as exc:
            raise response_error("NEOGOV", url, response, reason="an invalid agency feed") from exc
        except ScraperError as exc:
            raise response_error("NEOGOV", url, response, reason="a malformed feed") from exc
        except (httpx.HTTPError, OSError) as exc:
            if response is None:
                raise transport_error("NEOGOV", url, exc) from exc
            raise response_error("NEOGOV", url, response) from exc

    def _parse_feed(self, xml_text: str, *, descriptions: bool | None = None) -> list[Job]:
        if descriptions is None:
            descriptions = self.include_descriptions
        text = xml_text.lstrip("\ufeff").strip()
        if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", text, re.IGNORECASE):
            raise ScraperError("NEOGOV feed contains an unsupported XML declaration")
        try:
            root = ET.fromstring(text)
        except ET.ParseError as exc:
            raise ScraperError(f"NEOGOV ({self.agency}) returned malformed RSS XML") from exc

        local_root = root.tag.split("}", 1)[-1]
        if local_root == "Error":
            msg = collapse(root.text or "") or f"NEOGOV agency {self.agency!r} was not found"
            raise CompanyNotFoundError(msg)
        if local_root != "rss":
            raise ScraperError(f"NEOGOV ({self.agency}) returned an unrecognized XML root: {root.tag}")

        channel = root.find("channel")
        if channel is None:
            raise ScraperError(f"NEOGOV ({self.agency}) RSS feed is missing <channel>")

        # Asked for several agencies at once, the site can answer one with the feed of another.
        agencies = {
            found.group(1).lower()
            for item in channel.findall("item")
            if (found := _AGENCY_IN_URL_RE.search(_item_link(item)))
        }
        if agencies and self.agency.lower() not in agencies:
            raise ScraperError(f"NEOGOV ({self.agency}) answered with the feed of {', '.join(sorted(agencies))}")

        channel_title = _clean_agency_name(channel.findtext("title") or "")
        state_match = _TRAILING_STATE_RE.search(channel_title)
        agency_state = state_match.group(1) if state_match else None
        company = self.company_name or channel_title or self.agency

        jobs: list[Job] = []
        seen_ids: set[str] = set()
        now = datetime.now(UTC)

        for item in channel.findall("item"):
            link = _item_link(item)
            ats_id = (item.findtext("j:jobId", default="", namespaces=_NS) or "").strip()
            if not ats_id and link:
                m = _JOB_ID_IN_URL_RE.search(link)
                if m:
                    ats_id = m.group(1)
            title = collapse(html.unescape(item.findtext("title") or ""))
            if not ats_id or not title or ats_id in seen_ids:
                continue
            seen_ids.add(ats_id)

            url_str = (
                link
                if link.startswith(("http://", "https://"))
                else f"https://www.governmentjobs.com/careers/{self.agency}/jobs/{ats_id}"
            )
            canonical_url = HttpUrl(url_str)

            raw_loc = item.findtext("j:location", default="", namespaces=_NS) or ""
            location = _format_location(raw_loc, agency_state)
            country_iso = _country_from_state(agency_state) or label_country(location)
            is_remote = True if (location and _REMOTE_RE.search(location)) else None

            sal_min = _parse_positive_float(item.findtext("j:minimumSalary", default="", namespaces=_NS))
            sal_max = _parse_positive_float(item.findtext("j:maximumSalary", default="", namespaces=_NS))
            if sal_min is not None and sal_max is not None and sal_min > sal_max:
                sal_min, sal_max = sal_max, sal_min

            raw_currency = (item.findtext("j:salaryCurrency", default="", namespaces=_NS) or "").strip().upper()
            raw_interval = (item.findtext("j:salaryInterval", default="", namespaces=_NS) or "").strip()
            salary_currency: str | None = None
            salary_period = None
            if sal_min is not None or sal_max is not None:
                if re.fullmatch(r"[A-Z]{3}", raw_currency):
                    salary_currency = raw_currency
                salary_period = normalize_compensation_period(raw_interval)

            job_type_raw = collapse(html.unescape(item.findtext("j:jobType", default="", namespaces=_NS) or ""))
            employment_type = _parse_employment_type(job_type_raw)

            dept = collapse(html.unescape(item.findtext("j:department", default="", namespaces=_NS) or "")) or None
            division = collapse(html.unescape(item.findtext("j:division", default="", namespaces=_NS) or "")) or None
            req_id = (item.findtext("j:jobNumberSingle", default="", namespaces=_NS) or "").strip() or None

            posted_at = _parse_rfc2822_utc(item.findtext("pubDate")) or _parse_rfc2822_utc(
                item.findtext("j:advertiseFromDateUTC", default="", namespaces=_NS)
            )
            continuous = (item.findtext("j:continuous", default="", namespaces=_NS) or "").strip().lower()
            show_close = (item.findtext("j:ShowClosingDateTime", default="", namespaces=_NS) or "").strip().lower()
            deadline: datetime | None = None
            if continuous != "yes" and show_close != "no":
                deadline = _parse_rfc2822_utc(
                    item.findtext("j:advertiseToDateTimeUTC", default="", namespaces=_NS)
                )

            description: str | None = None
            if descriptions:
                parts: list[str] = []
                for tag in (
                    "description",
                    "j:examplesofduties",
                    "j:qualifications",
                    "j:supplementalinformation",
                ):
                    raw_part = (
                        item.findtext(tag, default="", namespaces=_NS)
                        if tag.startswith("j:")
                        else (item.findtext(tag) or "")
                    )
                    if raw_part and raw_part.strip():
                        cleaned = parse_html(raw_part).text().strip()
                        if cleaned and cleaned not in parts:
                            parts.append(cleaned)
                if parts:
                    description = "\n\n".join(parts)[:25_000]

            raw: dict[str, Any] = {}
            if job_type_raw:
                raw["job_type"] = job_type_raw
            if division:
                raw["division"] = division
            postal = (item.findtext("j:employerzipcode", default="", namespaces=_NS) or "").strip()
            if postal:
                raw["postal_code"] = postal
            cats = collapse(html.unescape(item.findtext("j:categories", default="", namespaces=_NS) or ""))
            if cats:
                raw["categories"] = cats
            exam_type = collapse(html.unescape(item.findtext("j:examtype", default="", namespaces=_NS) or ""))
            if exam_type:
                raw["exam_type"] = exam_type
            if continuous in ("yes", "no"):
                raw["continuous"] = continuous == "yes"
            if raw_interval and salary_period is None and (sal_min is not None or sal_max is not None):
                raw["salary_interval"] = raw_interval

            jobs.append(
                Job(
                    url=canonical_url,
                    title=title,
                    company=company,
                    ats_type=ATSType.NEOGOV,
                    ats_id=ats_id,
                    location=location,
                    country_iso=country_iso,
                    is_remote=is_remote,
                    salary_currency=salary_currency,
                    salary_period=salary_period,
                    salary_min=sal_min,
                    salary_max=sal_max,
                    employment_type=employment_type,
                    department=dept or division,
                    requisition_id=req_id,
                    description=description,
                    posted_at=posted_at,
                    application_deadline=deadline,
                    fetched_at=now,
                    raw=raw or None,
                )
            )
        return jobs
