"""concludis job boards.

An employer on concludis has a job board on ``{tenant}.concludis.de``. Its
list of open jobs is an HTML page, read a page at a time::

    GET https://{tenant}.concludis.de/prj/lst/{board}/GesamtlisteOffenePositionen.htm?jsinclude=1&page=N

Each job's own page carries its schema.org JobPosting, which gives its
employer, places, text and dates. Both are read as the board's embed on the
employer's own site reads them (``jsinclude=1``): opened without it, an
employer's board can send a visitor to that site instead. A job keeps its
address without the parameter. ``company_slug`` is the tenant (``hhla``),
the board's host or an address on it. The board's robots.txt is read first.
A job page that cannot be read keeps what the list shows. Open applications
are left out. ``include_descriptions=False`` reads the list alone.
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, ClassVar
from urllib.parse import urlsplit

from pydantic import HttpUrl

from ats_scrapers.exceptions import CompanyNotFoundError, ScraperError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers._htmltree import Node, parse_html
from ats_scrapers.scrapers._posting_detail import fill_missing, job_posting
from ats_scrapers.scrapers._public_page import REDIRECTS
from ats_scrapers.scrapers._robots import read_site
from ats_scrapers.scrapers._sitemap_postings import fill_posting
from ats_scrapers.scrapers._slug import require_host_label, require_http_url
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from ats_scrapers.fetch import Fetcher

logger = logging.getLogger(__name__)

HOST_SUFFIX = ".concludis.de"
# Every board serves its full list of open jobs under this name.
LIST_PATH = "/prj/lst/a181a603769c1f98ad927e7367c7aa51/GesamtlisteOffenePositionen.htm"
# What the board's embed adds to its requests.
EMBED_QUERY = "jsinclude=1"
MAX_PAGES = 200
DETAIL_CONCURRENCY = 2
# concludis' own site.
_PLATFORM_LABELS = frozenset({"www"})

_JOB_LINK = re.compile(r"openJob\('([^']+)'\)")
# "35 Stellen gefunden" counts jobs; "112 Arbeitsorte gefunden" counts the
# places the list is grouped by, where one job can show under several.
_JOB_COUNT = re.compile(r"(\d+)\s+Stellen?\s+gefunden")
_PLACE_COUNT = re.compile(r"(\d+)\s+Arbeitsorte?\s+gefunden")
_NO_JOBS = re.compile(r"keine offenen Stellen", re.IGNORECASE)
_PAGE_NUMBER = re.compile(r"[?&]page=(\d+)")
_OPEN_APPLICATION = re.compile(r"\binitiativ(?:e|-)?\s*-?\s*bewerb|\bspontanbewerbung", re.IGNORECASE)


@ScraperRegistry.register(ATSType.CONCLUDIS)
class ConcludisScraper(BaseScraper):
    """Scrape one concludis job board: its list, then each job's page."""

    ats = ATSType.CONCLUDIS

    default_headers: ClassVar[dict[str, str]] = {"User-Agent": "Mozilla/5.0"}

    def __init__(
        self,
        company_slug: str,
        *,
        company_name: str | None = None,
        timeout: float = 30.0,
        include_descriptions: bool = True,
        proxy: str | None = None,
    ) -> None:
        super().__init__(
            company_slug,
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=proxy,
        )
        self.company_slug = board_tenant(company_slug)
        self.host = f"{self.company_slug}{HOST_SUFFIX}"
        self.list_url = f"https://{self.host}{LIST_PATH}"
        self.company_name = " ".join((company_name or "").split()) or None

    async def afetch(self) -> list[Job]:
        async with self.make_fetcher(follow_redirects=True) as fetch:
            robots = await read_site(fetch, f"https://{self.host}")
        if not robots.allows(self.list_url):
            raise ScraperError(f"robots.txt of {self.host} closes its concludis job list")
        async with self.make_fetcher(follow_redirects=False) as fetch:
            first = await self._page(fetch, 1)
            pages = [first]
            last = max((int(n) for n in _PAGE_NUMBER.findall(first)), default=1)
            if last > MAX_PAGES:
                raise ScraperError(f"concludis board {self.host} lists more than {MAX_PAGES} pages")
            for number in range(2, last + 1):
                pages.append(await self._page(fetch, number))
            jobs = self._list(pages)
            if self.include_descriptions:
                readable = [job for job in jobs if robots.allows(str(job.url))]
                await fill_missing(readable, lambda job: self._detail(fetch, job), DETAIL_CONCURRENCY)
        return jobs

    async def _page(self, fetch: Fetcher, number: int) -> str:
        url = f"{self.list_url}?{EMBED_QUERY}" + (f"&page={number}" if number > 1 else "")
        response = await fetch.request("GET", url, handled=REDIRECTS | {404})
        if response.status_code in REDIRECTS or response.status_code == 404:
            raise CompanyNotFoundError(f"concludis board {self.host} does not show its job list")
        return response.text

    def _list(self, pages: list[str]) -> list[Job]:
        first = pages[0]
        jobs: dict[str, Job] = {}
        listed: set[str] = set()
        for page in pages:
            for node in parse_html(page).walk():
                # A job is a block, or a table row on boards that show columns.
                if node.tag in ("div", "tr") and node.attrs.get("id", "").startswith("line_"):
                    listed.add(node.attrs["id"])
                    job = self._job(node)
                    if job is not None and job.ats_id is not None:
                        jobs.setdefault(job.ats_id, job)
        counted = _JOB_COUNT.search(first)
        if counted is not None:
            # A job published while the pages are read moves a listed one to
            # the next page: it shows twice, which is harmless; one missing is not.
            if len(listed) < int(counted.group(1)):
                raise ScraperError(
                    f"concludis board {self.host} counts {counted.group(1)} jobs but lists {len(listed)}"
                )
        elif _PLACE_COUNT.search(first) is None and not (_NO_JOBS.search(first) and not listed):
            raise ScraperError(f"concludis board {self.host} did not say how many jobs it lists")
        return list(jobs.values())

    def _job(self, node: Node) -> Job | None:
        link = _JOB_LINK.search(node.attrs.get("onclick", ""))
        number = node.attrs["id"].removeprefix("line_")
        title_node = next((n for n in node.walk() if "headerlink" in n.classes), None)
        title = title_node.text() if title_node is not None else ""
        if link is None or not number.isdigit() or not title:
            raise ScraperError(f"concludis board {self.host} lists a job it does not name")
        if _OPEN_APPLICATION.search(title):
            return None
        parts = urlsplit(link.group(1))
        if parts.scheme != "https" or parts.hostname != self.host or not parts.path.startswith("/prj/shw/"):
            raise ScraperError(f"concludis board {self.host} links a job off its board: {link.group(1)}")
        url = HttpUrl(f"https://{self.host}{parts.path}")
        return Job(
            url=url,
            title=title,
            company=self.company_name or self.company_slug,
            ats_type=self.ats,
            ats_id=f"{self.company_slug}/{number}",
            apply_url=url,
            fetched_at=datetime.now(UTC),
        )

    async def _detail(self, fetch: Fetcher, job: Job) -> None:
        """Fill ``job`` from its page; a page that cannot be read leaves it as listed."""
        try:
            response = await fetch.request("GET", f"{job.url}?{EMBED_QUERY}", handled=REDIRECTS | {404, 410})
        except ScraperError as exc:
            logger.warning("concludis job page %s not read: %s", job.url, exc)
            return
        posting = job_posting(response.text) if response.status_code == 200 else {}
        if not posting:
            logger.warning("concludis job page %s has no posting (HTTP %s)", job.url, response.status_code)
            return
        try:
            fill_posting(job, posting, self.company_name)
        except ValueError as exc:
            logger.warning("concludis job page %s not read: %s", job.url, exc)


def board_tenant(value: str) -> str:
    """The tenant of a concludis board given as a tenant, host or address."""
    text = value.strip().rstrip("/")
    if "://" in text:
        host = urlsplit(require_http_url(text, provider="ConcludisScraper")).hostname or ""
    else:
        host = text.split("/", 1)[0]
    host = host.lower()
    if "." in host and not host.endswith(HOST_SUFFIX):
        raise ScraperError(f"ConcludisScraper needs a tenant or a concludis.de host, got {value!r}")
    tenant = require_host_label(host.removesuffix(HOST_SUFFIX), provider="ConcludisScraper")
    if tenant in _PLATFORM_LABELS:
        raise ScraperError(f"{tenant}{HOST_SUFFIX} is not a concludis job board")
    return tenant
