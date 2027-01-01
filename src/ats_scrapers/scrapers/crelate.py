"""Crelate public job portal RSS feeds (``https://jobs.crelate.com/portal/{org}/rss``).

Every employer or staffing portal on Crelate exposes an unauthenticated RSS 2.0
feed at ``https://jobs.crelate.com/portal/{org}/rss`` carrying all open
postings with full HTML descriptions, location (``crelate:location``),
requisition number (``crelate:jobNumber``), and canonical job URLs.
"""

from __future__ import annotations

import html
import re
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, ClassVar
from urllib.parse import urlsplit

import httpx
from pydantic import HttpUrl

from ats_scrapers.exceptions import (
    CompanyNotFoundError,
    DetailFetchError,
    PostingClosedError,
    ScraperError,
)
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers._conditional import conditional_get, response_validators
from ats_scrapers.scrapers._details import (
    detail_request,
    is_challenge,
    response_error,
    transport_error,
    with_known,
)
from ats_scrapers.scrapers._htmltree import collapse
from ats_scrapers.scrapers._job_places import label_country
from ats_scrapers.scrapers._job_text import job_text
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

_ORG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_RESERVED = frozenset({
    "v2", "www", "api", "app", "admin", "portal", "public", "dist",
    "test", "demo", "sandbox", "staging",
})
_JOB_CODE_RE = re.compile(r"/job/([A-Za-z0-9_-]+)")
_FEED_SUFFIX_RE = re.compile(r"\s+Jobs\s+Feed\s*$", re.IGNORECASE)
_REMOTE_RE = re.compile(r"\bremote\b", re.IGNORECASE)


def parse_crelate_org(value: str) -> str:
    """Extract and validate a Crelate portal org slug from a bare slug or URL."""
    raw = value.strip()
    if "://" in raw:
        parsed = urlsplit(raw)
        host = (parsed.hostname or "").lower().removeprefix("www.")
        if parsed.scheme not in ("http", "https") or host != "jobs.crelate.com":
            raise ScraperError(f"Invalid Crelate URL: {value!r}")
        segments = [seg for seg in parsed.path.split("/") if seg]
        if len(segments) >= 2 and segments[0].lower() == "portal":
            idx = 2 if (len(segments) >= 3 and segments[1].lower() == "v2") else 1
            raw = segments[idx]
        else:
            raise ScraperError(f"Invalid Crelate portal URL: {value!r}")
    org = raw.lower()
    if not _ORG_RE.fullmatch(org) or org in _RESERVED:
        raise ScraperError(f"Invalid Crelate org slug: {value!r}")
    return org


def _parse_date_utc(raw: str | None) -> datetime | None:
    text = (raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        iso = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(iso)
            return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
        except ValueError:
            pass
    try:
        dt = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


@ScraperRegistry.register(ATSType.CRELATE)
class CrelateScraper(BaseScraper):
    """Fetch open postings for one Crelate job portal."""

    ats = ATSType.CRELATE
    conditional_reads = True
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
        validators: dict[str, str] | None = None,
    ) -> None:
        org = parse_crelate_org(company_slug)
        super().__init__(
            org,
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=proxy,
            validators=validators,
        )
        self.org = org
        self.company_name = " ".join((company_name or "").split()) or None
        self.board_url = f"https://jobs.crelate.com/portal/{org}"
        self.feed_url = f"https://jobs.crelate.com/portal/{org}/rss"

    async def afetch(self) -> list[Job]:
        async with self.make_fetcher(follow_redirects=True) as fetch:
            response = await conditional_get(fetch, self.feed_url, self.validators, handled=frozenset({404}))
        if response.status_code == 404:
            raise CompanyNotFoundError(f"Crelate portal {self.org!r} was not found")
        jobs = self._parse_feed(response.text)
        self.validators = response_validators(response)
        return jobs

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
        """Reload the portal's RSS feed once and return the matching live posting.

        Raises PostingClosedError when the feed no longer lists it, and
        DetailFetchError for any failed or malformed read. One request, no retries.
        """
        if not job.ats_id:
            raise ScraperError("Crelate get_details requires job.ats_id")
        for item in self._read_feed_once():
            if item.ats_id == job.ats_id:
                if job.company:
                    item.company = job.company
                return with_known(item, job)
        raise PostingClosedError(f"Crelate posting {job.ats_id!r} is no longer open")

    def enrich_descriptions(self, jobs: list[Job]) -> list[Job]:
        """Fill missing descriptions from one feed read for the whole portal."""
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
                raise response_error("Crelate", url, response)
            return self._parse_feed(response.text, descriptions=True)
        except DetailFetchError:
            raise
        except (ScraperError, AttributeError, TypeError, ValueError) as exc:
            raise response_error("Crelate", url, response, reason="a malformed feed") from exc
        except (httpx.HTTPError, OSError) as exc:
            if response is None:
                raise transport_error("Crelate", url, exc) from exc
            raise response_error("Crelate", url, response) from exc

    def _parse_feed(self, xml_text: str, *, descriptions: bool | None = None) -> list[Job]:
        if descriptions is None:
            descriptions = self.include_descriptions
        text = xml_text.lstrip("\ufeff").strip()
        if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", text, re.IGNORECASE):
            raise ScraperError("Crelate feed contains an unsupported XML declaration")
        try:
            root = ET.fromstring(text)
        except ET.ParseError as exc:
            raise ScraperError(f"Crelate ({self.org}) returned malformed RSS XML") from exc

        if root.tag.split("}", 1)[-1] != "rss":
            raise ScraperError(f"Crelate ({self.org}) returned an unrecognized XML root: {root.tag}")
        channel = root.find("channel")
        if channel is None:
            raise ScraperError(f"Crelate ({self.org}) RSS feed is missing <channel>")

        raw_ch_title = collapse(html.unescape(channel.findtext("title") or ""))
        feed_company = _FEED_SUFFIX_RE.sub("", raw_ch_title).strip()
        company = self.company_name or feed_company or self.org

        jobs: list[Job] = []
        seen: set[str] = set()
        now = datetime.now(UTC)

        for item in channel.findall("item"):
            fields: dict[str, str] = {}
            for child in item:
                local = child.tag.split("}", 1)[-1]
                val = (child.text or "").strip()
                if val and local not in fields:
                    fields[local] = val

            link = fields.get("link") or fields.get("guid") or ""
            match = _JOB_CODE_RE.search(link)
            ats_id = match.group(1) if match else fields.get("jobNumber") or ""
            title = collapse(html.unescape(fields.get("title") or ""))
            if not ats_id or not title or ats_id in seen:
                continue
            seen.add(ats_id)

            url_str = (
                link
                if link.startswith(("http://", "https://"))
                else f"https://jobs.crelate.com/portal/{self.org}/job/{ats_id}"
            )
            canonical_url = HttpUrl(url_str)

            location = collapse(html.unescape(fields.get("location") or "")) or None
            country_iso = label_country(location)
            is_remote = True if (location and _REMOTE_RE.search(location)) else None
            req_id = fields.get("jobNumber") or None
            posted_at = _parse_date_utc(fields.get("pubDate") or fields.get("updated"))

            description: str | None = None
            if descriptions:
                raw_desc = fields.get("description") or ""
                if raw_desc:
                    description = job_text(raw_desc, parsed=True)[:25_000] or None

            raw: dict[str, Any] = {}
            if fields.get("category"):
                raw["category"] = collapse(html.unescape(fields["category"]))

            jobs.append(
                Job(
                    url=canonical_url,
                    title=title,
                    company=company,
                    ats_type=ATSType.CRELATE,
                    ats_id=ats_id,
                    location=location,
                    country_iso=country_iso,
                    is_remote=is_remote,
                    requisition_id=req_id,
                    description=description,
                    posted_at=posted_at,
                    fetched_at=now,
                    raw=raw or None,
                )
            )
        return jobs
