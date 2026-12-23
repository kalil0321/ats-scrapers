"""Refline Swiss/DACH career portals on ``apply.refline.ch``.

``https://apply.refline.ch/robots.txt`` lists every sharded sitemap
(``/rec{nn}/{n}/sitemap.xml``). Each posting URL has the form
``https://apply.refline.ch/{tenant}/{vacancy}/pub/{variant}/index.html`` and
carries a schema.org ``JobPosting`` JSON-LD block with full description,
employer name and website (``sameAs``), Swiss/DACH address, dates, and
employment type. Closed postings answer HTTP 200 with ``<div id="missing">``.

Pages, ``known``, ``pacer`` and ``robots.txt`` are read as
:mod:`ats_scrapers.scrapers._sitemap_postings` says.
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from pydantic import HttpUrl

from ats_scrapers.exceptions import DetailFetchError, PostingClosedError, ScraperError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers._company_website import company_website
from ats_scrapers.scrapers._details import response_error
from ats_scrapers.scrapers._posting_detail import job_posting
from ats_scrapers.scrapers._public_page import REDIRECTS
from ats_scrapers.scrapers._sitemap_postings import (
    LeftOutError,
    SitemapPostingScraper,
    UnreadableError,
    _Route,
    _Routes,
    fill_posting,
    sitemap_entries,
)
from ats_scrapers.scrapers.base import ScraperRegistry

if TYPE_CHECKING:
    from collections.abc import MutableMapping, Sequence

    from ats_scrapers.fetch import Fetcher, HostPacer

logger = logging.getLogger(__name__)

HOST = "apply.refline.ch"
SITE = f"https://{HOST}"
ROBOTS_URL = f"{SITE}/robots.txt"
MAX_SITEMAPS = 60

_SITEMAP_LINE_RE = re.compile(r"^\s*Sitemap:\s*(\S+)\s*$", re.IGNORECASE | re.MULTILINE)
_SITEMAP_URL_RE = re.compile(rf"^{re.escape(SITE)}/rec\d+/\d+/sitemap\.xml$", re.IGNORECASE)
_POSTING_PATH_RE = re.compile(r"^/(\d+)/(\d+)/pub/([^/]+)/index\.html$", re.IGNORECASE)
_MISSING_RE = re.compile(r"""<div\b[^>]*\bid\s*=\s*["']missing["']""", re.IGNORECASE)

_VARIANT_PRIORITY: dict[str, int] = {
    "en": 0,
    "de": 1,
    "fr": 2,
    "it": 3,
    "1": 4,
}


def _variant_rank(variant: str) -> tuple[int, str]:
    key = variant.lower()
    if key in _VARIANT_PRIORITY:
        return (_VARIANT_PRIORITY[key], key)
    if key.isdigit():
        return (5, f"{int(key):06d}")
    return (6, key)


@ScraperRegistry.register(ATSType.REFLINE)
class ReflineScraper(SitemapPostingScraper):
    """All open Refline postings on ``apply.refline.ch``, regardless of ``company_slug``."""

    ats = ATSType.REFLINE
    source = "Refline"
    unreadable_share = 0.5

    def __init__(
        self,
        company_slug: str = "refline",
        *,
        timeout: float = 30.0,
        include_descriptions: bool = True,
        proxy: str | None = None,
        pacer: HostPacer | None = None,
        proxies: Sequence[str | None] | None = None,
        pacers: Sequence[HostPacer | None] | None = None,
        known: MutableMapping[str, Job] | None = None,
    ) -> None:
        super().__init__(
            SITE,
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=proxy,
            pacer=pacer,
            proxies=proxies,
            pacers=pacers,
            known=known,
        )

    async def _postings(self, fetch: Fetcher) -> dict[str, tuple[str, datetime | None]]:
        response = await self._send(_Routes([_Route(fetch, self.pacer)]), ROBOTS_URL, frozenset())
        sitemaps: list[str] = []
        seen_maps: set[str] = set()
        for match in _SITEMAP_LINE_RE.finditer(response.text):
            sm_url = match.group(1).strip()
            if _SITEMAP_URL_RE.fullmatch(sm_url) and sm_url not in seen_maps:
                seen_maps.add(sm_url)
                sitemaps.append(sm_url)
        if not sitemaps:
            raise ScraperError(f"Refline: {ROBOTS_URL} names no posting sitemaps")
        if len(sitemaps) > MAX_SITEMAPS:
            raise ScraperError(
                f"Refline: {ROBOTS_URL} names {len(sitemaps)} sitemaps, at most {MAX_SITEMAPS} expected"
            )

        best_by_id: dict[str, tuple[tuple[int, str], str, datetime | None]] = {}
        for sm_url in sitemaps:
            if not await self._robots_allow(fetch, sm_url):
                continue
            _, text = await self._sitemap(fetch, sm_url, "urlset")
            for address, changed in sitemap_entries(text):
                try:
                    url = str(HttpUrl(address))
                except ValueError:
                    continue
                parsed = self._posting_parts(url)
                if parsed is None:
                    continue
                posting_id, variant = parsed
                rank = _variant_rank(variant)
                prev = best_by_id.get(posting_id)
                if prev is None or rank < prev[0]:
                    best_by_id[posting_id] = (rank, url, changed)

        return {url: (posting_id, changed) for posting_id, (_, url, changed) in best_by_id.items()}

    def _posting_parts(self, url: str) -> tuple[str, str] | None:
        try:
            parts = urlsplit(url)
        except ValueError:
            return None
        if parts.scheme != "https" or parts.netloc.lower() not in (HOST, f"{HOST}:443"):
            return None
        match = _POSTING_PATH_RE.match(parts.path)
        if not match:
            return None
        return f"{match.group(1)}/{match.group(2)}", match.group(3)

    def _posting_id(self, url: str) -> str | None:
        parsed = self._posting_parts(url)
        return parsed[0] if parsed is not None else None

    async def _read(self, pages: _Routes, url: str, posting_id: str, changed: datetime | None) -> Job | None:
        response = await self._send(pages, url, REDIRECTS | {404, 410})
        if response.status_code in REDIRECTS or response.status_code in (404, 410):
            logger.info("%s posting %s answered %d", self.source, url, response.status_code)
            return None
        if response.status_code != 200:
            raise ScraperError(
                f"{self.source} site {self.company_slug}: {url} answered {response.status_code}, not its page"
            )
        posting = job_posting(response.text)
        if not posting:
            if _MISSING_RE.search(response.text):
                logger.info("%s posting %s reports missing/removed", self.source, url)
                return None
            logger.warning("%s posting %s has no posting data", self.source, url)
            raise UnreadableError(url)
        host = (urlsplit(url).hostname or "").lower()
        job = Job(
            url=HttpUrl(url),
            title=posting_id,
            company=self.company_name or host,
            ats_type=self.ats,
            ats_id=f"{host}:{posting_id}",
            source_updated_at=changed,
            fetched_at=datetime.now(UTC),
        )
        try:
            self._fill(job, posting, response.text, posting_id)
        except LeftOutError as exc:
            logger.info("%s posting %s left out: %s", self.source, url, exc)
            return None
        except (AttributeError, TypeError, ValueError) as exc:
            logger.warning("%s posting %s is malformed: %s", self.source, url, exc)
            raise UnreadableError(url) from exc
        return job

    def get_details(self, job: Job) -> Job:
        """Read ``job``'s Refline page once and return a filled copy."""
        url = str(job.url)
        posting_id = self._posting_id(url)
        if posting_id is None:
            raise DetailFetchError(
                f"{self.source} job URL is not a posting page of {self.company_slug}: {url}",
                status_code=None,
                url=url,
            )
        if not self._robots_allow_sync(url):
            raise DetailFetchError(f"robots.txt keeps {url} closed", status_code=None, url=url)
        response = self._get_sync(url)
        if response.status_code in (404, 410):
            raise PostingClosedError(f"{self.source} posting {url} is gone ({response.status_code})")
        if response.status_code != 200:
            raise response_error(self.source, url, response)
        posting = job_posting(response.text)
        if not posting:
            if _MISSING_RE.search(response.text):
                raise PostingClosedError(f"{self.source} posting {url} is no longer available")
            raise response_error(self.source, url, response, reason="a page without the posting")
        detail = job.model_copy(deep=True)
        try:
            self._fill(detail, posting, response.text, posting_id)
        except LeftOutError as exc:
            raise PostingClosedError(f"{self.source} posting {url} {exc}") from None
        except (AttributeError, TypeError, ValueError) as exc:
            raise response_error(self.source, url, response, reason="a malformed posting") from exc
        if not self._keep(detail):
            raise PostingClosedError(f"{self.source} posting {url} is no longer open")
        detail.fetched_at = datetime.now(UTC)
        return detail

    def _fill(self, job: Job, posting: dict[str, Any], page: str, posting_id: str) -> None:
        fill_posting(job, posting, self.company_name)
        org = posting.get("hiringOrganization")
        job.company_website = (
            company_website(org.get("sameAs") or org.get("url")) if isinstance(org, dict) else None
        )
        identifier = posting.get("identifier")
        req_id: str | None = None
        if isinstance(identifier, dict):
            val = identifier.get("value")
            if isinstance(val, (str, int)) and not isinstance(val, bool):
                req_id = str(val).strip() or None
        elif isinstance(identifier, (str, int)) and not isinstance(identifier, bool):
            req_id = str(identifier).strip() or None
        job.requisition_id = req_id
