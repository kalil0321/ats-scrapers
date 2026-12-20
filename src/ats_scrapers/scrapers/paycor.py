"""Paycor Recruiting (formerly Newton Software) public Atom job feeds.

Every employer board exposes an unauthenticated Atom 1.0 feed at
``https://recruitingbypaycor.com/career/CareerAtomFeed.action?clientId={client_id}``
containing all open jobs with full HTML descriptions, Newton extension metadata
(city, state, country, postal code, department, requisition id, salary text),
publication timestamps, and often the employer's own website in ``<link rel="alternate">``.
"""

from __future__ import annotations

import html
import re
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from typing import Any, ClassVar
from urllib.parse import parse_qs, urlsplit

from pydantic import HttpUrl

from ats_scrapers.exceptions import CompanyNotFoundError, PostingClosedError, ScraperError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers._company_website import company_website
from ats_scrapers.scrapers._htmltree import collapse, parse_html
from ats_scrapers.scrapers._job_places import label_country
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

_ATOM_NS = {"a": "http://www.w3.org/2005/Atom", "n": "http://www.newtonsoftware.com"}
_CLIENT_ID_RE = re.compile(r"^[A-Za-z0-9]{16,40}$")
_PAYCOR_HOSTS = frozenset({"recruitingbypaycor.com", "newton.newtonsoftware.com"})
_REMOTE_RE = re.compile(r"\bremote\b", re.I)


def parse_paycor_client_id(value: str) -> str:
    """Extract and validate a Paycor ``clientId`` from a bare id or board URL."""
    raw = value.strip()
    if _CLIENT_ID_RE.fullmatch(raw):
        return raw
    parsed = urlsplit(raw)
    host = (parsed.hostname or "").lower().removeprefix("www.")
    if parsed.scheme in ("http", "https") and host in _PAYCOR_HOSTS:
        qs = parse_qs(parsed.query)
        cid = (qs.get("clientId") or qs.get("clientid") or [""])[0].strip()
        if _CLIENT_ID_RE.fullmatch(cid):
            return cid
    raise ScraperError(f"Invalid Paycor clientId or URL: {value!r}")


def _parse_iso_utc(raw: str | None) -> datetime | None:
    text = (raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _format_location(city: str, state: str, country: str, author_name: str) -> str | None:
    parts = [p for p in (city, state, country) if p]
    if parts:
        return ", ".join(parts)
    return author_name or None


@ScraperRegistry.register(ATSType.PAYCOR)
class PaycorScraper(BaseScraper):
    """Fetch open jobs for one Paycor Recruiting (Newton) employer board."""

    ats = ATSType.PAYCOR
    default_headers: ClassVar[dict[str, str]] = {
        "User-Agent": "Mozilla/5.0",
        "Accept": "application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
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
        client_id = parse_paycor_client_id(company_slug)
        super().__init__(
            client_id,
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=proxy,
        )
        self.client_id = client_id
        self.company_name = (company_name or "").strip() or None
        self.board_url = f"https://recruitingbypaycor.com/career/CareerHome.action?clientId={client_id}"
        self.feed_url = f"https://recruitingbypaycor.com/career/CareerAtomFeed.action?clientId={client_id}"

    async def afetch(self) -> list[Job]:
        async with self.make_fetcher(follow_redirects=True) as fetch:
            response = await fetch.request("GET", self.feed_url, handled=frozenset({404}))
        if response.status_code == 404:
            raise CompanyNotFoundError(f"Paycor board {self.client_id!r} was not found")
        return self._parse_feed(response.text)

    def get_description(self, job: Job) -> str | None:
        if job.description:
            return job.description
        jobs = self._run_sync(self._fetch_with_descriptions())
        return next((item.description for item in jobs if item.ats_id == job.ats_id), None)

    def get_details(self, job: Job) -> Job:
        """Reload the employer's Atom feed and return the matching live posting."""
        if not job.ats_id:
            raise ScraperError("Paycor get_details requires job.ats_id")
        jobs = self._run_sync(self._fetch_with_descriptions())
        for item in jobs:
            if item.ats_id == job.ats_id:
                return item
        raise PostingClosedError(f"Paycor posting {job.ats_id!r} is no longer open")

    async def _fetch_with_descriptions(self) -> list[Job]:
        prev = self.include_descriptions
        self.include_descriptions = True
        try:
            return await self.afetch()
        finally:
            self.include_descriptions = prev

    def _parse_feed(self, xml_text: str) -> list[Job]:
        text = xml_text.lstrip("\ufeff").strip()
        if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", text, re.I):
            raise ScraperError("Paycor feed contains an unsupported XML declaration")
        try:
            root = ET.fromstring(text)
        except ET.ParseError as exc:
            raise ScraperError(f"Paycor ({self.client_id}) returned malformed Atom XML") from exc

        if not root.tag.endswith("}feed") and root.tag != "feed":
            raise ScraperError(f"Paycor ({self.client_id}) returned an unrecognized XML root: {root.tag}")

        generator = collapse(html.unescape(root.findtext("a:generator", default="", namespaces=_ATOM_NS)))
        company = self.company_name or generator or self.client_id

        jobs: list[Job] = []
        seen_ids: set[str] = set()
        now = datetime.now(UTC)

        for entry in root.findall("a:entry", namespaces=_ATOM_NS):
            ats_id = (entry.findtext("a:id", default="", namespaces=_ATOM_NS) or "").strip()
            title = collapse(html.unescape(entry.findtext("a:title", default="", namespaces=_ATOM_NS)))
            if not ats_id or not title or ats_id in seen_ids:
                continue
            seen_ids.add(ats_id)

            canonical_url = HttpUrl(
                f"https://recruitingbypaycor.com/career/JobIntroduction.action"
                f"?clientId={self.client_id}&id={ats_id}"
            )
            link_el = entry.find("a:link[@rel='alternate']", namespaces=_ATOM_NS)
            if link_el is None:
                link_el = entry.find("a:link", namespaces=_ATOM_NS)
            alt_href = (link_el.attrib.get("href", "") if link_el is not None else "").strip()
            site = company_website(alt_href) if alt_href else None

            city = collapse(html.unescape(entry.findtext("n:location", default="", namespaces=_ATOM_NS)))
            state = collapse(html.unescape(entry.findtext("n:state", default="", namespaces=_ATOM_NS)))
            country = collapse(html.unescape(entry.findtext("n:country", default="", namespaces=_ATOM_NS)))
            postal_code = collapse(html.unescape(entry.findtext("n:postal_code", default="", namespaces=_ATOM_NS)))
            author_name = collapse(
                html.unescape(entry.findtext("a:author/a:name", default="", namespaces=_ATOM_NS))
            )
            location = _format_location(city, state, country, author_name)
            country_iso = label_country(country) or label_country(location)
            is_remote = True if (location and _REMOTE_RE.search(location)) else None

            dept = collapse(html.unescape(entry.findtext("n:department", default="", namespaces=_ATOM_NS)))
            if not dept:
                cat_el = entry.find("a:category", namespaces=_ATOM_NS)
                if cat_el is not None:
                    dept = collapse(html.unescape(cat_el.attrib.get("term", "")))

            req_id = (entry.findtext("n:jobId", default="", namespaces=_ATOM_NS) or "").strip() or None
            salary_text = collapse(html.unescape(entry.findtext("n:salary", default="", namespaces=_ATOM_NS))) or None
            published = _parse_iso_utc(entry.findtext("a:published", default="", namespaces=_ATOM_NS))
            updated = _parse_iso_utc(entry.findtext("a:updated", default="", namespaces=_ATOM_NS))

            description: str | None = None
            if self.include_descriptions:
                summary_raw = entry.findtext("a:summary", default="", namespaces=_ATOM_NS) or ""
                if summary_raw.strip():
                    description = parse_html(summary_raw).text().strip() or None

            raw: dict[str, Any] = {}
            if salary_text:
                raw["salary"] = salary_text
            if postal_code:
                raw["postal_code"] = postal_code
            if updated:
                raw["updated_at"] = updated.isoformat()
            if alt_href:
                raw["alternate_url"] = alt_href

            jobs.append(
                Job(
                    url=canonical_url,
                    apply_url=canonical_url,
                    ats_type=self.ats,
                    ats_id=ats_id,
                    title=title,
                    company=company,
                    company_website=site,
                    location=location,
                    country_iso=country_iso,
                    is_remote=is_remote,
                    department=dept or None,
                    requisition_id=req_id,
                    description=description,
                    posted_at=published or updated,
                    fetched_at=now,
                    raw=raw or None,
                )
            )
        return jobs
