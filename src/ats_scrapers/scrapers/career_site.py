"""Employers' own career sites that list their job pages in a sitemap, each
page carrying schema.org JobPosting data.

A site is given by the address prefix of its job pages
(``https://careers.example.com/en/job/``): every page under it that the
sitemap lists is a posting, read at that address (its path is the posting's
id). ``sitemap`` is the sitemap that lists them, ``/sitemap.xml`` of the
prefix's host when not given. A sitemap index is followed one level down,
to sitemaps on its own host or the prefix's. A sitemap that lists the pages on
the host without ``www.`` (or with it, the prefix's host having none) lists
addresses that redirect to the prefix's host: they are read there.

A posting whose ``validThrough`` day has passed is left out, and so is an
open application ("Initiativbewerbung"), which offers no job. Pages,
``known``, ``pacer`` and robots.txt are read as
:mod:`ats_scrapers.scrapers._sitemap_postings` says.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import SplitResult, urlsplit

from pydantic import HttpUrl

from ats_scrapers.exceptions import ScraperError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers._open_application import is_open_application
from ats_scrapers.scrapers._robots import canonical
from ats_scrapers.scrapers._sitemap_postings import (
    LeftOutError,
    SitemapPostingScraper,
    ascii_host,
    https_host,
    sitemap_children,
    sitemap_entries,
)
from ats_scrapers.scrapers.base import ScraperRegistry

if TYPE_CHECKING:
    from collections.abc import MutableMapping

    from ats_scrapers.fetch import Fetcher, HostPacer

# Sitemaps an index may name; a site with more is given by the one that
# lists its job pages.
MAX_SITEMAPS = 50


@ScraperRegistry.register(ATSType.CAREER_SITE)
class CareerSiteScraper(SitemapPostingScraper):
    """One employer's job pages, given by the address prefix they share."""

    ats = ATSType.CAREER_SITE
    source = "Career site"

    def __init__(
        self,
        company_slug: str,
        *,
        sitemap: str | None = None,
        company_name: str | None = None,
        timeout: float = 30.0,
        include_descriptions: bool = True,
        proxy: str | None = None,
        pacer: HostPacer | None = None,
        known: MutableMapping[str, Job] | None = None,
    ) -> None:
        prefix = company_slug.strip()
        self.host = https_host(prefix, "CareerSiteScraper")
        parts = urlsplit(prefix)
        if (parts.path in ("", "/") and not parts.query) or parts.fragment:
            raise ScraperError(f"CareerSiteScraper needs the address prefix of the job pages, got {company_slug!r}")
        # A path prefix ends a segment: ``/jobs`` would also take ``/jobs-archive/``.
        if not parts.query and not parts.path.endswith("/"):
            raise ScraperError(f"CareerSiteScraper needs a prefix ending in '/' or a query, got {company_slug!r}")
        # The prefix may hold a query: ``/index.php?ac=jobad&id=``. Prefix and
        # pages are compared percent-encoded alike (``/carrières/`` as
        # ``/carri%C3%A8res/``).
        self.path = canonical((parts.path or "/") + (f"?{parts.query}" if parts.query else ""))
        self.prefix = f"https://{self.host}{self.path}"
        self.sitemap = (sitemap or "").strip() or f"https://{self.host}/sitemap.xml"
        self.sitemap_host = https_host(self.sitemap, "CareerSiteScraper")
        super().__init__(
            self.prefix,
            company_name=company_name,
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=proxy,
            pacer=pacer,
            known=known,
        )

    async def _postings(self, fetch: Fetcher) -> dict[str, tuple[str, datetime | None]]:
        root, text = await self._sitemap(fetch, self.sitemap)
        texts = [text]
        if root == "sitemapindex":
            hosts = {self.host, self.sitemap_host}
            children = [url for url in sitemap_children(text) if _host(urlsplit(url)) in hosts]
            if len(children) > MAX_SITEMAPS:
                raise ScraperError(
                    f"Career site {self.prefix}: {self.sitemap} names {len(children)} sitemaps;"
                    " give the one that lists the job pages"
                )
            texts = [(await self._sitemap(fetch, child, "urlset"))[1] for child in children]
        postings: dict[str, tuple[str, datetime | None]] = {}
        for listed in texts:
            for address, changed in sitemap_entries(listed):
                posting_id = self._posting_id(address := self._on_prefix_host(address))
                if posting_id is not None and (url := str(HttpUrl(address))) not in postings:
                    postings[url] = (posting_id, changed)
        return postings

    def _on_prefix_host(self, address: str) -> str:
        parts = urlsplit(address)
        other = self.host.removeprefix("www.") if self.host.startswith("www.") else f"www.{self.host}"
        if parts.scheme == "https" and _host(parts) in (self.host, other):
            return parts._replace(netloc=self.host).geturl()
        return address

    def _posting_id(self, url: str) -> str | None:
        parts = urlsplit(url)
        if parts.scheme != "https" or _host(parts) != self.host:
            return None
        target = canonical((parts.path or "/") + (f"?{parts.query}" if parts.query else ""))
        if not target.startswith(self.path) or target == self.path:
            return None
        return target

    def _fill(self, job: Job, posting: dict[str, Any], page: str, posting_id: str) -> None:
        super()._fill(job, posting, page, posting_id)
        if is_open_application(job.title):
            raise LeftOutError("is an open application")

    def _keep(self, job: Job) -> bool:
        deadline = job.application_deadline
        return super()._keep(job) and (deadline is None or deadline.date() >= datetime.now(UTC).date())


def _host(parts: SplitResult) -> str | None:
    """The host of an address on the default https port, else ``None``."""
    try:
        port = parts.port
    except ValueError:
        return None
    if parts.username or parts.password or port not in (None, 443):
        return None
    return ascii_host(parts.hostname or "") or None
