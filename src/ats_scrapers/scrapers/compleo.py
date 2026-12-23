"""Compleo career portals (``https://{slug}.compleo.com.br``).

Every Compleo employer portal publishes an XML sitemap at ``/sitemap.xml``
listing live postings at ``/Visualizar/{id}``. Each posting page carries a
schema.org ``JobPosting`` JSON-LD block with title, full HTML description,
employer name and website (``sameAs``), location, posting date, and contract
type. Pages, ``known``, ``pacer`` and ``robots.txt`` are read as
:mod:`ats_scrapers.scrapers._sitemap_postings` says.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from pydantic import HttpUrl

from ats_scrapers.exceptions import ScraperError
from ats_scrapers.models import ATSType, EmploymentType, Job
from ats_scrapers.scrapers._company_website import company_website
from ats_scrapers.scrapers._sitemap_postings import (
    SitemapPostingScraper,
    fill_posting,
    sitemap_entries,
)
from ats_scrapers.scrapers._slug import require_host_label
from ats_scrapers.scrapers.base import ScraperRegistry

if TYPE_CHECKING:
    from collections.abc import MutableMapping
    from datetime import datetime

    from ats_scrapers.fetch import Fetcher, HostPacer

_RESERVED = frozenset({
    "www", "admin", "api", "app", "ats", "blog", "candidato", "cdn",
    "demo", "dev", "docs", "help", "login", "mail", "portal",
    "sandbox", "staging", "status", "support", "test",
})
_POSTING_PATH = re.compile(r"^/visualizar/(\d+)/?$", re.IGNORECASE)

_PT_EMPLOYMENT: list[tuple[re.Pattern[str], EmploymentType]] = [
    (re.compile(r"\b(?:est[aá]gio|estagi[aá]rio|aprendiz|intern(?:ship)?)\b", re.I), "INTERN"),
    (re.compile(r"\b(?:tempor[aá]ri[oa]|temp(?:orary)?|intermitente)\b", re.I), "TEMPORARY"),
    (re.compile(r"\b(?:pj|pessoa\s+jur[ií]dica|aut[oô]nomo|freelance|prestador|contract)\b", re.I), "CONTRACT"),
    (re.compile(r"\b(?:meio\s+per[ií]odo|part[\s-]*time)\b", re.I), "PART_TIME"),
    (re.compile(r"\b(?:clt|efetivo|tempo\s+integral|full[\s-]*time)\b", re.I), "FULL_TIME"),
]


def parse_compleo_slug(value: str) -> str:
    """Extract and validate a Compleo subdomain slug from a bare slug or URL."""
    raw = value.strip()
    if "://" in raw:
        parsed = urlsplit(raw)
        host = (parsed.hostname or "").lower().rstrip(".")
        if parsed.scheme not in ("http", "https") or not host.endswith(".compleo.com.br"):
            raise ScraperError(f"Invalid Compleo URL: {value!r}")
        raw = host[: -len(".compleo.com.br")]
    slug = require_host_label(raw, provider="CompleoScraper").lower()
    if slug in _RESERVED:
        raise ScraperError(f"Compleo requires an employer-specific slug: {value!r}")
    return slug


@ScraperRegistry.register(ATSType.COMPLEO)
class CompleoScraper(SitemapPostingScraper):
    """Fetch open job postings for one Compleo employer portal (``{slug}.compleo.com.br``)."""

    ats = ATSType.COMPLEO
    source = "Compleo"
    unreadable_share = 0.5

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
        self.slug = parse_compleo_slug(company_slug)
        self.host = f"{self.slug}.compleo.com.br"
        super().__init__(
            f"https://{self.host}",
            company_name=company_name,
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=proxy,
            pacer=pacer,
            known=known,
        )

    async def _postings(self, fetch: Fetcher) -> dict[str, tuple[str, datetime | None]]:
        _, text = await self._sitemap(fetch, f"{self.company_slug}/sitemap.xml", "urlset")
        postings: dict[str, tuple[str, datetime | None]] = {}
        seen: set[str] = set()
        for address, changed in sitemap_entries(text):
            try:
                url = str(HttpUrl(address))
            except ValueError:
                continue
            posting_id = self._posting_id(url)
            if posting_id is None or posting_id in seen:
                continue
            seen.add(posting_id)
            canonical = f"https://{self.host}{urlsplit(url).path}"
            postings[canonical] = (posting_id, changed)
        return postings

    def _posting_id(self, url: str) -> str | None:
        try:
            parts = urlsplit(url)
        except ValueError:
            return None
        if parts.scheme not in ("http", "https"):
            return None
        if parts.netloc.lower() not in (self.host, f"{self.host}:443", f"{self.host}:80"):
            return None
        match = _POSTING_PATH.match(parts.path)
        return match.group(1) if match else None

    def _fill(self, job: Job, posting: dict[str, Any], page: str, posting_id: str) -> None:
        fill_posting(job, posting, self.company_name)
        org = posting.get("hiringOrganization")
        if job.company_website is None and isinstance(org, dict):
            job.company_website = company_website(org.get("sameAs") or org.get("url"))
        if job.employment_type is None:
            raw_emp = posting.get("employmentType")
            emp_text = " ".join(raw_emp) if isinstance(raw_emp, list) else (raw_emp if isinstance(raw_emp, str) else "")
            if emp_text.strip():
                matched = {kind for pat, kind in _PT_EMPLOYMENT if pat.search(emp_text)}
                if len(matched) == 1:
                    job.employment_type = next(iter(matched))
