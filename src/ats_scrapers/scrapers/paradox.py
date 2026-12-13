"""Paradox career sites, on the employer's own host (``careers.example.com``).

``/sitemap.xml`` names the site's job sitemaps (``sitemap-{search}-{language}.xml``,
one per job search the site offers). They list each posting at
``/{title}/job/{id}`` (``/{language}/{title}/job/{id}`` in another language).
Searches overlap: a posting listed twice is read once, at its first address.
Pages, ``known``, ``pacer`` and robots.txt are read as
:mod:`ats_scrapers.scrapers._sitemap_postings` says.

A site also shows postings that Paradox copies from the employer's other ATS
(Workday, Greenhouse): their apply button leads to that ATS, which is read on
its own, so they are left out. The others apply through Paradox, by a link
(``https://{x}.paradox.ai/co/{account}/Job?job_id={id}...``, kept as
``apply_url``) or through its chat on the page, whose button has no link.
"""

from __future__ import annotations

import html
import re
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, unquote, urlsplit

from pydantic import HttpUrl

from ats_scrapers.exceptions import ScraperError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers._sitemap_postings import (
    LeftOutError,
    SitemapPostingScraper,
    ascii_host,
    fill_posting,
    https_host,
    sitemap_children,
    sitemap_entries,
)
from ats_scrapers.scrapers.base import ScraperRegistry

if TYPE_CHECKING:
    from collections.abc import MutableMapping
    from datetime import datetime

    from ats_scrapers.fetch import Fetcher, HostPacer

INDEX_URL = "https://{host}/sitemap.xml"

# Job sitemaps; the others list the site's content pages (sitemap-content.xml)
# or brand pages (sitemap-group-...).
_JOB_SITEMAP = re.compile(r"^/sitemap-[0-9a-f]{8}-[a-z]{2}(?:-[a-z]{2})?\.xml$", re.IGNORECASE)
_POSTING_PATH = re.compile(r"^(?:/[a-z]{2}(?:-[a-z]{2})?)?/[^/]+/job/([^/]+?)/?$", re.IGNORECASE)
_TAG = re.compile(r"<(?:a|button)\b([^>]*)>", re.IGNORECASE)
_ATTRIBUTE = re.compile(r"""([a-z][a-z-]*)\s*=\s*(?:"([^"]*)"|'([^']*)')""", re.IGNORECASE)
_APPLY = re.compile(r"apply", re.IGNORECASE)


@ScraperRegistry.register(ATSType.PARADOX)
class ParadoxScraper(SitemapPostingScraper):
    """One Paradox career site, given by its address (``https://careers.example.com``)
    or its host."""

    ats = ATSType.PARADOX
    source = "Paradox"
    # A job sitemap lists posting pages only.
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
        self.host = site_host(company_slug)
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
        _, index = await self._sitemap(fetch, INDEX_URL.format(host=self.host), "sitemapindex")
        maps = [
            url for url in sitemap_children(index)
            if ascii_host((parts := urlsplit(url)).hostname or "") == self.host and _JOB_SITEMAP.match(parts.path)
        ]
        postings: dict[str, tuple[str, datetime | None]] = {}
        seen: set[str] = set()
        for sitemap in maps:
            _, text = await self._sitemap(fetch, sitemap, "urlset")
            for address, changed in sitemap_entries(text):
                parts = urlsplit(address)
                match = _POSTING_PATH.match(parts.path)
                if not (match and ascii_host(parts.hostname or "") == self.host):
                    continue
                posting_id = unquote(match.group(1))
                if posting_id in seen:
                    continue
                seen.add(posting_id)
                postings[str(HttpUrl(f"https://{self.host}{parts.path}"))] = (posting_id, changed)
        return postings

    def _posting_id(self, url: str) -> str | None:
        parts = urlsplit(url)
        match = _POSTING_PATH.match(parts.path)
        if parts.scheme != "https" or ascii_host(parts.hostname or "") != self.host or not match:
            return None
        return unquote(match.group(1))

    def _fill(self, job: Job, posting: dict[str, Any], page: str, posting_id: str) -> None:
        fill_posting(job, posting, self.company_name)
        targets = apply_targets(page)
        elsewhere = [t for t in targets if not _through_paradox(t) and ascii_host(urlsplit(t).hostname or "") != self.host]
        if elsewhere:
            raise LeftOutError(f"applies through {urlsplit(elsewhere[0]).hostname}")
        link = next((t for t in targets if _applies_for(t, posting_id)), None)
        job.apply_url = HttpUrl(link) if link else None


def site_host(slug: str) -> str:
    """The host of a Paradox site address or host name; refuses addresses
    that are not an https site on a public host name and the default port,
    and Paradox's own hosts (the apply chat, the assets)."""
    text = slug.strip()
    host = https_host(text if "://" in text else f"https://{text}", "ParadoxScraper")
    if host == "paradox.ai" or host.endswith(".paradox.ai"):
        raise ScraperError(f"ParadoxScraper needs an employer's career site, not Paradox's own host {host!r}")
    return host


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
