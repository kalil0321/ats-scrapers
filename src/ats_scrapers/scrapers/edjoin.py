"""EdJoin, California's school job and application service.

``https://www.edjoin.org/sitemap.xml`` names the job sitemaps at
``/sitemap/jobs/<number>``. Each posting is read once, from the schema.org
JobPosting on ``/Home/JobPosting/<id>``. Postings past their closing day
and pages that are gone or redirect are left out.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from ats_scrapers.exceptions import ScraperError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers._sitemap_postings import (
    LeftOutError,
    SitemapPostingScraper,
    fill_posting,
    sitemap_children,
    sitemap_entries,
)
from ats_scrapers.scrapers.base import ScraperRegistry

if TYPE_CHECKING:
    from collections.abc import MutableMapping

    from ats_scrapers.fetch import Fetcher, HostPacer

HOST = "www.edjoin.org"
SITE = f"https://{HOST}"
INDEX = f"{SITE}/sitemap.xml"
POSTING = f"{SITE}/Home/JobPosting/"
MAX_SITEMAPS = 50
_JOB_SITEMAP = re.compile(r"/sitemap/jobs/[0-9]+(?:\.xml)?")
_POSTING_PATH = re.compile(r"/Home/JobPosting/([0-9]+)", re.IGNORECASE | re.ASCII)
_US_STATE_CODES = frozenset({
    "AK", "AL", "AR", "AZ", "CA", "CO", "CT", "DC", "DE", "FL", "GA", "HI", "IA", "ID", "IL",
    "IN", "KS", "KY", "LA", "MA", "MD", "ME", "MI", "MN", "MO", "MS", "MT", "NC", "ND", "NE",
    "NH", "NJ", "NM", "NV", "NY", "OH", "OK", "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT",
    "VA", "VT", "WA", "WI", "WV", "WY",
})


@ScraperRegistry.register(ATSType.EDJOIN)
class EdJoinScraper(SitemapPostingScraper):
    """All EdJoin employers in one feed. ``company_slug`` is ignored."""

    ats = ATSType.EDJOIN
    source = "EdJoin"
    unreadable_share = 0.5

    def __init__(
        self,
        company_slug: str = "edjoin",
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
        _, index = await self._sitemap(fetch, INDEX, "sitemapindex")
        maps = [
            url for url in sitemap_children(index)
            if (parts := urlsplit(url)).scheme == "https" and parts.netloc.lower() == HOST
            and _JOB_SITEMAP.fullmatch(parts.path)
        ]
        if not maps:
            raise ScraperError(f"EdJoin {INDEX} names no job sitemap")
        if len(maps) > MAX_SITEMAPS:
            raise ScraperError(f"EdJoin {INDEX} names {len(maps)} job sitemaps, limit {MAX_SITEMAPS}")

        postings: dict[str, tuple[str, datetime | None]] = {}
        for sitemap in maps:
            _, text = await self._sitemap(fetch, sitemap, "urlset")
            for address, changed in sitemap_entries(text):
                parts = urlsplit(address)
                if parts.scheme != "https" or parts.netloc.lower() not in (HOST, "edjoin.org"):
                    continue
                if match := _POSTING_PATH.fullmatch(parts.path):
                    posting_id = match.group(1)
                    postings.setdefault(f"{POSTING}{posting_id}", (posting_id, changed))
        return postings

    def _posting_id(self, url: str) -> str | None:
        if not url.startswith(POSTING):
            return None
        posting_id = url.removeprefix(POSTING)
        return posting_id if posting_id.isascii() and posting_id.isdigit() else None

    def _fill(self, job: Job, posting: dict[str, Any], page: str, posting_id: str) -> None:
        places = posting.get("jobLocation")
        locations = places if isinstance(places, list) else [places]
        posting = {**posting, "jobLocation": [_place(p) for p in locations if isinstance(p, dict)]}
        fill_posting(job, posting, None)
        if _expired(job):
            raise LeftOutError("is past its closing day")

        identifier = posting.get("identifier")
        value = identifier.get("value") if isinstance(identifier, dict) else None
        if isinstance(value, int) and not isinstance(value, bool):
            job.requisition_id = str(value)

        organization = posting.get("hiringOrganization")
        profile = organization.get("sameAs") if isinstance(organization, dict) else None
        # Some employers link EdJoin's home page, which names no one.
        own_page = isinstance(profile, str) and profile.startswith(f"{SITE}/") and profile.rstrip("/") != SITE
        job.raw = {"employer_page": profile} if own_page else None

    def _keep(self, job: Job) -> bool:
        # The closing day can pass while lastmod stays the same.
        return super()._keep(job) and not _expired(job)


def _expired(job: Job) -> bool:
    deadline = job.application_deadline
    return deadline is not None and deadline.date() < datetime.now(UTC).date()


def _place(place: dict[str, Any]) -> dict[str, Any]:
    """A locality can repeat the state already given as the region."""
    address = place.get("address")
    if not isinstance(address, dict) or not isinstance(city := address.get("addressLocality"), str):
        return place
    name, _, state = city.rpartition(",")
    if address.get("addressRegion") and name and state.strip().upper() in _US_STATE_CODES:
        city = name.strip()
    if city.isupper():
        city = city.title()
    return {**place, "address": {**address, "addressLocality": city}}
