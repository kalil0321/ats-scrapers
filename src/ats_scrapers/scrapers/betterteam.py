"""Betterteam job boards, one per employer at ``{board}.betterteam.com``.

One sitemap lists every open posting on every board at ``/{slug}``. Its
address changes, so it is read from ``app.betterteam.com/robots.txt``.
Pages, ``known``, ``pacer`` and robots.txt are read as
:mod:`ats_scrapers.scrapers._sitemap_postings` says. A posting whose
``validThrough`` day has passed is left out.

The boards answer plain HTTP clients with a bot wall, sometimes with
status 200, so requests go through httpcloak.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urlsplit

from pydantic import HttpUrl

from ats_scrapers.exceptions import ScraperError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers._company_website import company_website, organization_link
from ats_scrapers.scrapers._robots import rules, sitemaps
from ats_scrapers.scrapers._sitemap_postings import (
    ROBOTS_TOKEN,
    LeftOutError,
    SitemapPostingScraper,
    _Route,
    _Routes,
    fill_posting,
    https_host,
    sitemap_children,
    sitemap_entries,
)
from ats_scrapers.scrapers._slug import require_host_label
from ats_scrapers.scrapers.base import ScraperRegistry

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, MutableMapping

    from ats_scrapers.fetch import Fetcher, HostPacer

HOST = "app.betterteam.com"
SITE = f"https://{HOST}"
MAX_SITEMAPS = 50
_PLATFORM = frozenset({"app", "www", "jobs", "api", "help", "blog", "status", "cdn"})


@ScraperRegistry.register(ATSType.BETTERTEAM)
class BetterteamScraper(SitemapPostingScraper):
    """Every Betterteam board in one read. The company slug is ignored."""

    ats = ATSType.BETTERTEAM
    source = "Betterteam"
    fetch_engine = "cloak"
    unreadable_share = 0.5

    def __init__(
        self,
        company_slug: str = "betterteam",
        *,
        timeout: float = 30.0,
        include_descriptions: bool = True,
        proxy: str | None = None,
        pacer: HostPacer | None = None,
        known: MutableMapping[str, Job] | None = None,
    ) -> None:
        super().__init__(
            SITE,
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=proxy,
            pacer=pacer,
            known=known,
        )

    async def _postings(self, fetch: Fetcher) -> dict[str, tuple[str, datetime | None]]:
        robots = await self._request(_Routes([_Route(fetch, self.pacer)]), f"{SITE}/robots.txt", frozenset())
        self._robots[SITE] = rules(robots.text, ROBOTS_TOKEN)
        self._keep_delay(SITE, robots.status_code, robots.text, fetch)
        maps = [
            url for url in sitemaps(robots.text)
            if _host(url) == HOST and urlsplit(url).path.startswith("/feed-static/")
        ]
        if not maps:
            raise ScraperError("Betterteam robots.txt names no feed-static sitemap")

        postings: dict[str, tuple[str, datetime | None]] = {}
        seen: set[tuple[str, str]] = set()
        for sitemap in maps:
            async for text in self._urlsets(fetch, sitemap):
                for address, changed in sitemap_entries(text):
                    posting_id = self._posting_id(address)
                    if posting_id is None:
                        continue
                    url = HttpUrl(address)
                    key = (url.host or "", posting_id)
                    if key not in seen:
                        seen.add(key)
                        postings[str(url)] = (posting_id, changed)
        return postings

    async def _urlsets(self, fetch: Fetcher, sitemap: str) -> AsyncIterator[str]:
        root, text = await self._sitemap(fetch, sitemap)
        if root == "urlset":
            yield text
            return
        children = [url for url in sitemap_children(text) if _host(url) == HOST]
        if len(children) > MAX_SITEMAPS:
            raise ScraperError(f"Betterteam {sitemap} names {len(children)} sitemaps")
        for child in children:
            _, listed = await self._sitemap(fetch, child, "urlset")
            yield listed

    def _posting_id(self, url: str) -> str | None:
        board, _, domain = _host(url).partition(".")
        if domain != "betterteam.com" or board in _PLATFORM:
            return None
        try:
            require_host_label(board, provider=self.source)
        except ScraperError:
            return None
        path = urlsplit(url).path
        if "?" in url or "#" in url or path.count("/") != 1:
            return None
        slug = unquote(path[1:])
        # The boards answer a slug that starts with a dot with their security check.
        return None if not slug or slug.startswith(".") or slug in {"apply", "resumes", "cdn-cgi"} else slug

    def _fill(self, job: Job, posting: dict[str, Any], page: str, posting_id: str) -> None:
        fill_posting(job, posting, None)
        # The identifier repeats the board's posting slug.
        job.requisition_id = None
        organization = posting.get("hiringOrganization")
        job.company_website = company_website(organization_link(organization, "sameAs") or organization_link(organization))
        if _expired(job):
            raise LeftOutError("is past its last day")

    def _keep(self, job: Job) -> bool:
        # A posting in known can pass its last day without a change to lastmod.
        return super()._keep(job) and not _expired(job)


def _expired(job: Job) -> bool:
    deadline = job.application_deadline
    return deadline is not None and deadline.date() < datetime.now(UTC).date()


def _host(url: str) -> str:
    try:
        return https_host(url, "Betterteam")
    except (ScraperError, ValueError):
        return ""
