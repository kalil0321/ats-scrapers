"""Apploi postings for all employers on ``apply-jobs.apploi.com``.

``/sitemap.xml`` names the numbered sitemaps (``/sitemap/{number}.xml``).
Only ``/job/{id}`` pages on this host are read, once per numeric id. Pages
that redirect or are gone are left out. The posting names the employer.
The page's team names the branch or community.

Pages, ``known``, ``pacer`` and robots.txt are read as
:mod:`ats_scrapers.scrapers._sitemap_postings` says.
"""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any

from ats_scrapers.exceptions import ScraperError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers._sitemap_postings import (
    SitemapPostingScraper,
    clean,
    fill_posting,
    sitemap_children,
    sitemap_entries,
)
from ats_scrapers.scrapers.base import ScraperRegistry

if TYPE_CHECKING:
    from collections.abc import MutableMapping, Sequence
    from datetime import datetime

    from ats_scrapers.fetch import Fetcher, HostPacer

HOST = "apply-jobs.apploi.com"
SITE = f"https://{HOST}"
INDEX = f"{SITE}/sitemap.xml"
MAX_SITEMAPS = 50

_JOB_SITEMAP = re.compile(rf"{re.escape(SITE)}/sitemap/[0-9]+\.xml")
_POSTING = re.compile(rf"{re.escape(SITE)}/job/([0-9]+)/?")
_DATA_LAYER = re.compile(r"window\.dataLayer\.push\(\s*(\{.*?\})\s*\)\s*;", re.DOTALL)


@ScraperRegistry.register(ATSType.APPLOI)
class ApploiScraper(SitemapPostingScraper):
    """All of Apploi's open postings, regardless of ``company_slug``.

    ``proxies`` spreads posting pages over routes (``None`` for direct), each
    paced by its entry in ``pacers`` or by ``pacer``. The first route reads
    robots.txt, sitemaps and individual requests for details or descriptions.
    """

    ats = ATSType.APPLOI
    source = "Apploi"
    unreadable_share = 0.5

    def __init__(
        self,
        company_slug: str = "apploi",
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
        _, index = await self._sitemap(fetch, INDEX, "sitemapindex")
        maps = [url for url in sitemap_children(index) if _JOB_SITEMAP.fullmatch(url)]
        if not maps:
            raise ScraperError(f"Apploi: {INDEX} names no posting sitemap")
        if len(maps) > MAX_SITEMAPS:
            raise ScraperError(f"Apploi: {INDEX} names {len(maps)} posting sitemaps, at most {MAX_SITEMAPS} expected")
        postings: dict[str, tuple[str, datetime | None]] = {}
        for sitemap in maps:
            _, text = await self._sitemap(fetch, sitemap, "urlset")
            for address, changed in sitemap_entries(text):
                posting_id = self._posting_id(address)
                if posting_id is not None:
                    postings.setdefault(f"{SITE}/job/{posting_id}", (posting_id, changed))
        return postings

    def _posting_id(self, url: str) -> str | None:
        match = _POSTING.fullmatch(url)
        return match.group(1) if match else None

    def _fill(self, job: Job, posting: dict[str, Any], page: str, posting_id: str) -> None:
        fill_posting(job, posting, None)
        raw = _team_fields(page)
        team = raw.get("team")
        if job.company == HOST and isinstance(team, str):
            job.company = team
        job.raw = raw or None


def _team_fields(page: str) -> dict[str, object]:
    for match in _DATA_LAYER.finditer(page):
        try:
            data = json.loads(match.group(1))
        except ValueError:
            continue
        raw: dict[str, object] = {}
        team_id = data.get("teamId")
        if isinstance(team_id, int) and not isinstance(team_id, bool):
            raw["team_id"] = team_id
        for field, key in (("teamName", "team"), ("parentTeamName", "parent_team")):
            name = data.get(field)
            if isinstance(name, str) and (name := clean(name)):
                raw[key] = name
        if raw:
            return raw
    return {}
