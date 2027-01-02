"""Personio scraper.

Each Personio tenant is hosted at `{slug}.jobs.personio.com` (or `.com`/`.de`).
Two listing endpoints work in practice:

    GET https://{slug}.jobs.personio.com/search.json
    GET https://{slug}.jobs.personio.com/api/careers/jobs/list/

The listing returns title/department/office/schedule plus an
``employment_type`` label, but no creation date, and the ``description``
field is always empty on the public board. The site's XML feed (``/xml``)
carries every position's creation date and description sections in one
request; a job missing from it takes both from its HTML detail page
(``<div class="page_jobDescription...">`` and the embedded job), read with a
small concurrent pool.

The `slug` argument can be either the bare slug or the full base URL.

Personio counts an address's requests over all its careers sites and answers
429 past a few a second. ``pacer`` spaces every request: to read many sites,
give one grouping every host to all the scrapers of an address, e.g.
``HostPacer(3.0, key=lambda host: "")``.
"""

from __future__ import annotations

import asyncio
import html as html_mod
import json
import re
import xml.etree.ElementTree as ElementTree
from datetime import UTC, datetime
from typing import TYPE_CHECKING, NamedTuple
from urllib.parse import urlparse, urlsplit

import httpx

from ats_scrapers.exceptions import (
    CompanyNotFoundError,
    DetailFetchError,
    NotModifiedError,
    PostingClosedError,
    ScraperError,
)
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers._bs4 import text_lines
from ats_scrapers.scrapers._conditional import content_validators
from ats_scrapers.scrapers._details import (
    detail_request,
    is_challenge,
    response_error,
    transport_error,
    with_known,
)
from ats_scrapers.scrapers._engagement import engagement_from_label
from ats_scrapers.scrapers._htmltree import parse_html
from ats_scrapers.scrapers._slug import require_host_label, require_http_url
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from typing import Any

    from ats_scrapers.fetch import Fetcher, HostPacer

ENDPOINTS = ("/search.json", "/api/careers/jobs/list/")
FEED_PATH = "/xml"
_LIST_KEYS = ("data", "jobs", "results", "items")
DETAIL_CONCURRENCY = 8
_POSTING_PATH = re.compile(r"/job/([1-9][0-9]*)/?")
_PAGE_HEADERS = {"User-Agent": "Mozilla/5.0"}
_NEXT_CHUNK = re.compile(r'self\.__next_f\.push\(\[1,(".*")\]\);?')
_NOT_FOUND = re.compile(r'^[0-9a-f]+:E{"digest":"NEXT_HTTP_ERROR_FALLBACK;404"}$', re.MULTILINE)
_HIDDEN_STYLE = re.compile(r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\b", re.I)

# Endpoint fallback (listing) and per-job detail fetches are both
# scraper-driven: a 404 means "try the next endpoint" / "skip this
# job", never CompanyNotFoundError, so it comes back unmapped for the
# scraper to branch on. Everything else goes through the Fetcher's
# normal mapping — transient 429/5xx get retried before this scraper
# falls back to the next endpoint (or skips the description).
_HANDLED_STATUSES = frozenset({404})

_TAG_RE = re.compile(r"<[^>]+>")
_DESC_CLASS_RE = re.compile(r"page_jobDescription", re.IGNORECASE)

# Personio's ``employment_type`` is freeform — typical values include
# "Permanent employee", "Working student", "Internship", "Trainee",
# "Freelancer", "Fixed term contract".
_EMPLOYMENT_TYPE_PATTERNS = {
    "intern": "INTERN",
    "trainee": "INTERN",
    "working student": "INTERN",
    "apprentice": "INTERN",
    "freelance": "CONTRACT",
    "freelancer": "CONTRACT",
    "contract": "CONTRACT",
    "fixed term": "CONTRACT",
    "fixed-term": "CONTRACT",
    "temp": "TEMPORARY",
    "temporary": "TEMPORARY",
    "seasonal": "TEMPORARY",
    "permanent": "FULL_TIME",
    "regular": "FULL_TIME",
    "full-time": "FULL_TIME",
    "fulltime": "FULL_TIME",
    "part-time": "PART_TIME",
    "parttime": "PART_TIME",
}
# "tempo" (Portuguese, Italian) and "temps" (French) mean time, not temporary.
_TIME_WORD = re.compile(r"\btemp[os]\b")
_PART_TIME_SCHEDULE = re.compile(
    r"part[\s-]?time|teilzeit|deeltijd|tiempo parcial|a tempo parcial|temps partiel"
)


@ScraperRegistry.register(ATSType.PERSONIO)
class PersonioScraper(BaseScraper):
    ats = ATSType.PERSONIO
    conditional_reads = True

    def __init__(
        self,
        company_slug: str,
        *,
        timeout: float = 30.0,
        include_descriptions: bool = True,
        proxy: str | None = None,
        validators: dict[str, str] | None = None,
        pacer: HostPacer | None = None,
    ) -> None:
        super().__init__(
            company_slug,
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=proxy,
            validators=validators,
        )
        self.pacer = pacer
        slug = company_slug.strip()
        if slug.startswith(("http://", "https://")):
            self.company_slug = require_http_url(slug, provider="PersonioScraper")
        else:
            self.company_slug = require_host_label(slug, provider="PersonioScraper")

    async def afetch(self) -> list[Job]:
        base = self._resolve_base_url()
        error: ScraperError | None = None
        answered = False
        jobs: list[Job] = []
        validators: dict[str, str] | None = None
        async with self.make_fetcher(pacer=self.pacer) as fetch:
            for path in ENDPOINTS:
                try:
                    response = await fetch.request(
                        "GET", f"{base}{path}", handled=_HANDLED_STATUSES,
                    )
                except ScraperError as exc:
                    error = error or exc
                    continue
                if response.status_code == 404:
                    continue
                if response.status_code != 200:
                    error = error or ScraperError(
                        f"Personio tenant {self.company_slug}: {path} returned "
                        f"{response.status_code}"
                    )
                    continue
                try:
                    payload = response.json()
                except ValueError:
                    error = error or ScraperError(
                        f"Personio tenant {self.company_slug}: {path} is not JSON"
                    )
                    continue
                items = _job_items(payload)
                if items is None:
                    error = error or ScraperError(
                        f"Personio tenant {self.company_slug}: {path} returned "
                        f"no job list: {json.dumps(payload)[:200]}"
                    )
                    continue
                answered = True
                if items:
                    # Personio sends no ETag with its listing: the feed's would
                    # say nothing of a job the listing gains or loses.
                    validators = content_validators(items)
                    if validators == self.validators:
                        raise NotModifiedError(f"{base}{path} not modified since the last read")
                    jobs = [self._parse_job(item, base) for item in items]
                    break
            if jobs:
                feed = await self._read_feed(fetch, base)
                for job in jobs:
                    entry = feed.get(job.ats_id or "")
                    if entry:
                        job.posted_at = job.posted_at or entry.created
                        job.description = job.description or entry.description
                        if entry.stated:
                            job.raw = {**(job.raw or {}), **entry.stated}
                if self.include_descriptions:
                    sem = asyncio.Semaphore(DETAIL_CONCURRENCY)
                    await asyncio.gather(*(
                        self._enrich_description(fetch, sem, j) for j in jobs
                    ))
                self.validators = validators
                return jobs
        # A path that failed may hold openings the paths that answered do not list.
        if error:
            raise error
        if answered:
            self.validators = None
            return []
        # Personio answers 404 on every path of a careers site that does not exist.
        raise CompanyNotFoundError(
            f"Personio tenant {self.company_slug} has no careers site (404)"
        )

    def get_details(self, job: Job) -> Job:
        """Read one posting page and return a filled copy.

        Raises PostingClosedError for the careers site's 404 page for this
        posting, and DetailFetchError for any other failed read.
        One request, no redirects or retries.
        """
        url = str(job.url)
        response = None
        try:
            page = urlsplit(url)
            base = self._resolve_base_url()
            board = urlsplit(base)
            match = _POSTING_PATH.fullmatch(page.path)
            if (
                page.scheme != board.scheme
                or page.netloc != board.netloc.lower()
                or not match
                or job.ats_id not in (None, match[1])
            ):
                raise DetailFetchError(
                    f"Personio URL does not name this posting: {url}", status_code=None, url=url
                )
            if self.pacer is not None:
                self.pacer.wait_sync(url)
            response = detail_request(
                self, url, headers=_PAGE_HEADERS, follow_redirects=False, preserve_status=True
            )
            if response.status_code not in (200, 404) or is_challenge(response):
                raise response_error("Personio", url, response)
            return self._read_page(job, match[1], base, response)
        except (DetailFetchError, PostingClosedError):
            raise
        except Exception as exc:
            if response is None:
                raise transport_error("Personio", url, exc) from exc
            raise response_error("Personio", url, response) from exc

    def _read_page(
        self, job: Job, job_id: str, base: str, response: httpx.Response,
    ) -> Job:
        url = str(job.url)
        page = urlsplit(url)
        data = _page_data(response.text, error_page=response.status_code == 404)
        if response.status_code == 404:
            # The 404 template also ships on live pages. Require the error
            # itself, the tenant header and this posting's canonical link.
            origin = f"{page.scheme}://{page.netloc}"
            if (
                not page.query
                and _NOT_FOUND.search(data)
                and f'["positionId","{job_id}",' in data
                and f'"href":"{origin}","aria-label":' in data
                and f'"rel":"canonical","href":"{origin}/job/{job_id}?language=' in data
                and '"job":' not in data
            ):
                raise PostingClosedError(f"Personio posting {url} was not found")
            raise response_error("Personio", url, response)
        item = _page_job(data, page.netloc)
        if (
            not item
            or str(item.get("id")) != job_id
            or not isinstance(item.get("name"), str)
            or not item["name"].strip()
        ):
            raise response_error("Personio", url, response, reason="a page without the posting")
        item["url"] = url
        read = self._parse_job(item, base)
        read.company = job.company
        description = _extract_description(response.text)
        read.description = description[:25_000] if description else None
        stated: set[str] = set()
        if "employment_type" in item or "employmentType" in item:
            stated.update(("employment_type", "engagement_type"))
        if "schedule" in item or "employmentType" in item:
            stated.update(("employment_type", "commitment"))
        if "office" in item or "location" in item:
            stated.add("location")
        if "department" in item:
            stated.add("department")
        if "created_at" in item or "createdAt" in item:
            stated.add("posted_at")
        return with_known(read, job, stated=stated)

    def get_description(self, job: Job) -> str | None:
        if job.description:
            return job.description

        async def run() -> str | None:
            async with self.make_fetcher(pacer=self.pacer) as fetch:
                return (await self._read_posting(fetch, job))[0]

        return self._run_sync(run())

    async def _read_feed(self, fetch: Fetcher, base: str) -> dict[str, _FeedEntry]:
        """Best-effort: a site without the feed keeps listing rows without a
        date and reads detail pages for descriptions."""
        try:
            response = await fetch.request(
                "GET", f"{base}{FEED_PATH}", handled=_HANDLED_STATUSES,
            )
        except ScraperError:
            return {}
        if response.status_code != 200:
            return {}
        return _parse_feed(response.text, descriptions=self.include_descriptions)

    async def _read_posting(self, fetch: Fetcher, job: Job) -> tuple[str | None, datetime | None]:
        """The description body of the detail page's ``page_jobDescription``
        block, and the creation date of its embedded job. Best-effort: any
        error keeps the listing-derived row."""
        try:
            response = await fetch.request(
                "GET",
                str(job.url),
                headers={"User-Agent": "Mozilla/5.0"},
                handled=_HANDLED_STATUSES,
            )
        except ScraperError:
            return None, None
        if response.status_code != 200:
            return None, None
        description = _extract_description(response.text)
        created = None if job.posted_at else _page_created(response.text, urlsplit(str(job.url)).netloc)
        return description[:25_000] if description else None, created

    async def _enrich_description(
        self,
        fetch: Fetcher,
        sem: asyncio.Semaphore,
        job: Job,
    ) -> None:
        if job.description:
            return
        async with sem:
            description, created = await self._read_posting(fetch, job)
        if description:
            job.description = description
        job.posted_at = job.posted_at or created

    def _resolve_base_url(self) -> str:
        slug = self.company_slug
        if slug.startswith(("http://", "https://")):
            return slug.rstrip("/")
        return f"https://{slug}.jobs.personio.com"

    def _parse_job(self, item: dict[str, Any], base: str) -> Job:
        ats_id = str(item.get("id") or item.get("jobId") or item.get("uuid") or "")
        commitment = item.get("schedule") or item.get("employmentType")

        # Map Personio's freeform ``employment_type`` (and the
        # ``schedule`` fallback) to the canonical enum.
        employment_type: str | None = None
        for label in (
            item.get("employment_type"),
            item.get("employmentType"),
            item.get("schedule"),
        ):
            if isinstance(label, str) and label.strip():
                norm = _TIME_WORD.sub("", label.strip().lower())
                for needle, mapped in _EMPLOYMENT_TYPE_PATTERNS.items():
                    if needle in norm:
                        employment_type = mapped
                        break
                if employment_type:
                    break
        # A permanent contract says nothing of the hours: the schedule does.
        if (
            employment_type == "FULL_TIME"
            and isinstance(commitment, str)
            and _PART_TIME_SCHEDULE.fullmatch(commitment.strip().lower())
        ):
            employment_type = "PART_TIME"

        raw: dict[str, Any] = {}
        for k in ("subcompany", "department", "office", "occupation",
                  "occupationCategory", "seniority", "yearsOfExperience",
                  "employment_type", "employmentType", "schedule", "category"):
            v = item.get(k)
            if v:
                raw[k] = v

        department = item.get("department")
        if isinstance(department, dict):
            department = department.get("name")

        return Job(
            url=item.get("url") or f"{base}/job/{ats_id}",
            title=item.get("name") or item.get("title") or item.get("subcompany"),
            company=urlparse(base).hostname or self.company_slug,
            ats_type=ATSType.PERSONIO,
            ats_id=ats_id,
            location=_extract_location(item),
            department=department if isinstance(department, str) else None,
            employment_type=employment_type,
            engagement_type=engagement_from_label(item.get("employment_type") or item.get("employmentType")),
            commitment=commitment if isinstance(commitment, str) else None,
            posted_at=_parse_iso(item.get("createdAt") or item.get("created_at")),
            fetched_at=datetime.now(UTC),
            raw=raw or None,
        )


def _page_data(page: str, *, error_page: bool) -> str:
    """Read active Next.js records. The posting error has an empty page body."""
    chunks = []
    error_shell = False
    pending = list(reversed(parse_html(page).children))
    while pending:
        node = pending.pop()
        if isinstance(node, str):
            if error_page and node.strip():
                return ""
            continue
        if (
            node.tag in {"template", "noscript", "style", "link", "meta"}
            or "hidden" in node.attrs
            or node.attrs.get("aria-hidden", "").lower() == "true"
            or _HIDDEN_STYLE.search(node.attrs.get("style", ""))
        ):
            continue
        if node.tag in {"html", "head", "body"}:
            if node.tag == "html":
                error_shell = node.attrs.get("id") == "__next_error__"
            pending.extend(reversed(node.children))
        elif node.tag == "script":
            if "src" in node.attrs or node.attrs.get("type") not in (None, "text/javascript"):
                continue
            script = "".join(part for part in node.children if isinstance(part, str))
            match = _NEXT_CHUNK.fullmatch(script.strip())
            if match:
                chunks.append(json.loads(match[1]))
        elif error_page and (node.tag != "title" or node.text() != "Career Site"):
            # A visible job, interstitial or maintenance notice vetoes the error.
            return ""
    if error_page and not error_shell:
        return ""
    return "".join(chunks)


def _page_job(data: str, host: str) -> dict[str, Any] | None:
    """The embedded job, with the listing's comma-separated office names."""
    prefix = f'"currentHost":"{host}","job":'
    start = data.find(prefix)
    if start < 0:
        return None
    job, _ = json.JSONDecoder().raw_decode(data, start + len(prefix))
    if not isinstance(job, dict):
        return None
    offices = job.get("offices")
    if isinstance(offices, list):
        names = [
            office["name"] for office in offices
            if isinstance(office, dict) and isinstance(office.get("name"), str)
        ]
        job["office"] = ",".join(names) or None
    return job


def _page_created(page: str, host: str) -> datetime | None:
    try:
        item = _page_job(_page_data(page, error_page=False), host)
    except ValueError:
        return None
    return _parse_iso(item.get("created_at") or item.get("createdAt")) if item else None


def _extract_description(html: str) -> str | None:
    """Pull the description body from a Personio detail page.

    Personio renders the body inside a ``<div class="page_jobDescription...">``
    block (the suffix is a build-hashed CSS-modules class so we match
    on the prefix). Returns plain text with whitespace collapsed.
    """
    try:
        from bs4 import BeautifulSoup
    except ImportError:  # pragma: no cover
        return None
    soup = BeautifulSoup(html, "html.parser")
    block = soup.find(class_=_DESC_CLASS_RE)
    if block is None:
        return None
    text = text_lines(block)
    text = html_mod.unescape(text)
    return re.sub(r"\n{3,}", "\n\n", text).strip() or None


class _FeedEntry(NamedTuple):
    created: datetime | None
    description: str | None
    stated: dict[str, str]


def _parse_feed(feed: str, *, descriptions: bool = True) -> dict[str, _FeedEntry]:
    """Each position of a Personio XML feed by id. The description is each
    section's name, then its text, as the detail page shows them. ``stated``
    has codes ("entry-level", "1-2") where the listing has a label in the
    site's language ("Berufseinstieg"), or nothing."""
    try:
        # expat refuses entity expansion attacks since 2.4.1 (Python 3.11+).
        root = ElementTree.fromstring(feed)
    except ElementTree.ParseError:
        return {}
    entries: dict[str, _FeedEntry] = {}
    for position in root.iter("position"):
        position_id = (position.findtext("id") or "").strip()
        if not position_id:
            continue
        parts = []
        for section in position.iter("jobDescription") if descriptions else ():
            name = (section.findtext("name") or "").strip()
            body = _html_text(section.findtext("value") or "")
            if body:
                parts.append(f"{name}\n{body}" if name else body)
        entries[position_id] = _FeedEntry(
            created=_parse_iso((position.findtext("createdAt") or "").strip()),
            description="\n\n".join(parts)[:25_000] if parts else None,
            stated={
                name: value for name in ("seniority", "yearsOfExperience")
                if (value := (position.findtext(name) or "").strip())
            },
        )
    return entries


def _html_text(fragment: str) -> str:
    try:
        from bs4 import BeautifulSoup
    except ImportError:  # pragma: no cover
        return _TAG_RE.sub(" ", fragment).strip()
    text = text_lines(BeautifulSoup(fragment, "html.parser"))
    return re.sub(r"\n{3,}", "\n\n", html_mod.unescape(text)).strip()


def _job_items(payload: Any) -> list[dict[str, Any]] | None:
    """The job entries of a listing payload, or None when it holds no job list."""
    if isinstance(payload, dict):
        if payload.get("success") is False:
            return None
        payload = next(
            (payload[key] for key in _LIST_KEYS if isinstance(payload.get(key), list)),
            None,
        )
    if not isinstance(payload, list):
        return None
    items = [p for p in payload if isinstance(p, dict)]
    if payload and not items:
        return None
    return items


def _extract_location(item: dict[str, Any]) -> str | None:
    if isinstance(item.get("office"), str):
        return item["office"]
    loc = item.get("location") or item.get("office") or {}
    if isinstance(loc, str):
        return loc
    if isinstance(loc, dict):
        return loc.get("name") or loc.get("city")
    return None


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo else parsed
