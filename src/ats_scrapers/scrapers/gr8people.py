"""GR8 People career sites, each on one host under ``gr8people.com`` or
``workgr8.com``.

``/sitemap.xml`` lists the site root and each posting at ``/jobs/{id}/{slug}``
with its last change date. Each posting page carries a schema.org JobPosting.
On newer sites the page also gives the posting's status, type of work,
workplace, pay and apply link in ``__NEXT_DATA__``.
Pages, ``known``, ``pacer`` and robots.txt are read as
:mod:`ats_scrapers.scrapers._sitemap_postings` says.
"""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from pydantic import HttpUrl

from ats_scrapers.exceptions import ScraperError
from ats_scrapers.models import ATSType, EmploymentType, Job, SalaryPeriod, WorkplaceType
from ats_scrapers.resolve import is_gr8people_host
from ats_scrapers.scrapers._posting_fields import finite_number
from ats_scrapers.scrapers._sitemap_postings import (
    LeftOutError,
    SitemapPostingScraper,
    fill_posting,
    https_host,
    moment,
    sitemap_entries,
)
from ats_scrapers.scrapers.base import ScraperRegistry

if TYPE_CHECKING:
    from collections.abc import MutableMapping
    from datetime import datetime

    from ats_scrapers.fetch import Fetcher, HostPacer

_POSTING_PATH = re.compile(r"^/jobs/(\d+)(?:/[^/]*)?/?$")
_NEXT_DATA = re.compile(
    r"""<script\b[^>]*\sid\s*=\s*['"]__NEXT_DATA__['"][^>]*>(.*?)</script>""", re.IGNORECASE | re.DOTALL
)
_EMPLOYMENT: dict[str, EmploymentType] = {
    "full": "FULL_TIME",
    "part": "PART_TIME",
    "temp": "TEMPORARY",
    "seasonal": "TEMPORARY",
    "contract": "CONTRACT",
    "intern": "INTERN",
}
_WORKPLACES: dict[str, WorkplaceType] = {"ON_SITE": "onsite", "HYBRID": "hybrid", "REMOTE": "remote"}
_PERIODS: dict[str, SalaryPeriod] = {"ANNUAL": "YEAR", "HOURLY": "HOUR"}


@ScraperRegistry.register(ATSType.GR8PEOPLE)
class Gr8PeopleScraper(SitemapPostingScraper):
    """One GR8 People career site, given by its address or its host."""

    ats = ATSType.GR8PEOPLE
    source = "GR8 People"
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
            postings[url] = (posting_id, changed)
        return postings

    def _posting_id(self, url: str) -> str | None:
        try:
            parts = urlsplit(url)
        except ValueError:
            return None
        if parts.scheme != "https" or parts.netloc.lower() not in (self.host, f"{self.host}:443"):
            return None
        match = _POSTING_PATH.match(parts.path)
        return match.group(1) if match else None

    def _fill(self, job: Job, posting: dict[str, Any], page: str, posting_id: str) -> None:
        fill_posting(job, posting, self.company_name)
        identifier = posting.get("identifier")
        if isinstance(identifier, (str, int)) and not isinstance(identifier, bool):
            job.requisition_id = str(identifier).strip() or None

        job.apply_url = None
        job.workplace_type = None
        data = _page_job(page)
        if data is None:
            return
        status = data.get("status")
        if isinstance(status, str) and status != "OPEN":
            raise LeftOutError("is not open")

        position = data.get("positionType")
        name = position.get("name") if isinstance(position, dict) else None
        if isinstance(name, str):
            name = name.casefold()
            for word, kind in _EMPLOYMENT.items():
                if word in name:
                    job.employment_type = kind
                    break

        workplace = data.get("workplaceType")
        if isinstance(workplace, str):
            job.workplace_type = _WORKPLACES.get(workplace)
            if workplace == "REMOTE":
                job.is_remote = True

        _fill_pay(job, data)
        path = data.get("applyUrlAsPath")
        if isinstance(path, str) and path.startswith("/jobs/") and data.get("applyOnExternalATS") is not True:
            job.apply_url = HttpUrl(f"{self.company_slug}{path}")
        if job.posted_at is None:
            job.posted_at = moment(data.get("postedOn"))


def site_host(slug: str) -> str:
    """The host of a GR8 People career site, given its address or host name."""
    text = slug.strip()
    if "://" in text:
        try:
            host = https_host(text, "Gr8PeopleScraper")
        except ValueError as exc:
            raise ScraperError(f"Invalid GR8 People site address {slug!r}") from exc
    else:
        host = text.lower()
    if not is_gr8people_host(host):
        raise ScraperError(f"Gr8PeopleScraper needs a GR8 People career site, got {host!r}")
    return host


def _page_job(page: str) -> dict[str, Any] | None:
    match = _NEXT_DATA.search(page)
    if not match:
        return None
    try:
        job = json.loads(match.group(1))["props"]["pageProps"]["job"]
    except (KeyError, TypeError, ValueError):
        return None
    return job if isinstance(job, dict) else None


def _fill_pay(job: Job, data: dict[str, Any]) -> None:
    """The pay the site shows, including the midpoint when given."""
    if data.get("payTransparencyRequired") is not True:
        return
    kind = data.get("payRangeType")
    period = _PERIODS.get(kind) if isinstance(kind, str) else None
    currency = data.get("currencyCode")
    if period is None or not isinstance(currency, str) or not re.fullmatch(r"[a-zA-Z]{3}", currency):
        return
    amounts = [
        amount for field in ("payRangeLow", "payRangeMid", "payRangeHigh")
        if (amount := finite_number(data.get(field))) is not None and amount > 0
    ]
    if amounts:
        job.salary_min, job.salary_max = min(amounts), max(amounts)
        job.salary_currency = currency.upper()
        job.salary_period = period
