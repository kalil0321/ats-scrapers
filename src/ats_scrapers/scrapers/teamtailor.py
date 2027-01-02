"""Teamtailor scraper.

Teamtailor's main API requires authentication (`api.teamtailor.com/v1/...`
returns 406 without an API key), but every public careers site exposes a
free RSS feed at `/jobs.rss` with all the structured fields we need:

    GET https://{slug}.teamtailor.com/jobs.rss

Each `<item>` carries title, link, pubDate, guid, custom `tt:` location
(city, country, name), `tt:department`, `tt:role`, and an HTML description.

The feed returns at most 100 items per request. A tenant with more open
jobs is read page by page with ``?offset=100``, ``?offset=200``, ... until
a page comes back short or brings no posting that was not already seen.
The first request carries no parameter, so a tenant with fewer than 100
jobs is still a single-request scrape.

A career site served on the employer's own domain has the same feed: pass
its address (``https://careers.example.com``) instead of the subdomain.

A posting's own page (``/jobs/{id}-{slug}``) names its job id in its main
element, and most sites add a schema.org JobPosting whose ``identifier`` is
the job id. Once the posting is closed the page shows a "no longer active"
notice, in the site's language, in place of the posting, and answers 410 or
200. A deleted posting answers the site's generic 404 page, which names no job.
"""

from __future__ import annotations

import html
import re
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING, ClassVar
from urllib.parse import urlparse
from xml.etree import ElementTree as ET

import httpx

from ats_scrapers.exceptions import DetailFetchError, PostingClosedError, ScraperError
from ats_scrapers.models import ATSType, Job, WorkplaceType
from ats_scrapers.scrapers._conditional import conditional_get, response_validators
from ats_scrapers.scrapers._details import (
    detail_request,
    response_error,
    transport_error,
    with_known,
)
from ats_scrapers.scrapers._htmltree import Node, parse_html, visible_html
from ats_scrapers.scrapers._job_text import job_text
from ats_scrapers.scrapers._posting_detail import job_posting
from ats_scrapers.scrapers._slug import require_host_label, require_http_url
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from typing import Any

RSS_TEMPLATE = "https://{slug}.teamtailor.com/jobs.rss"
PAGE_SIZE = 100  # items the feed returns per request
MAX_PAGES = 200  # 20,000 postings: past this the walk raises instead of going on
TT_NS = {"tt": "https://teamtailor.com/locations"}

# URL form: `https://{slug}.teamtailor.com/jobs/{numeric_id}-{slug-title}`
_URL_ID_RE = re.compile(r"/jobs/(\d+)")
# The job id a posting page's main element carries, JobPosting or not.
_PAGE_JOB_ID_RE = re.compile(r'data-careersite--jobs--form-overlay-job-id-value="(\d+)"')
_TAG_RE = re.compile(r"<[^>]+>")


@ScraperRegistry.register(ATSType.TEAMTAILOR)
class TeamtailorScraper(BaseScraper):
    """Teamtailor scraper — `company_slug` is the tenant subdomain, or the
    address of a career site on the employer's own domain."""

    ats = ATSType.TEAMTAILOR
    conditional_reads = True

    default_headers: ClassVar[dict[str, str]] = {
        "User-Agent": "Mozilla/5.0",
        "Accept": "application/rss+xml, text/xml",
    }

    def __init__(
        self,
        company_slug: str,
        *,
        timeout: float = 30.0,
        include_descriptions: bool = True,
        proxy: str | None = None,
        validators: dict[str, str] | None = None,
    ) -> None:
        super().__init__(
            company_slug,
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=proxy,
            validators=validators,
        )
        slug = company_slug.strip()
        if slug.startswith(("http://", "https://")):
            # The feed sits under the site's path: a query string or a
            # fragment in the address is not part of it.
            site = urlparse(require_http_url(slug, provider="TeamtailorScraper"))
            self.company_slug = f"{site.scheme}://{site.netloc}{site.path.rstrip('/')}"
            self._feed_url = f"{self.company_slug}/jobs.rss"
            self._company = site.hostname or self.company_slug
        else:
            self.company_slug = require_host_label(slug, provider="TeamtailorScraper")
            self._feed_url = RSS_TEMPLATE.format(slug=self.company_slug)
            self._company = self.company_slug

    async def afetch(self) -> list[Job]:
        url = self._feed_url
        jobs: list[Job] = []
        seen: set[str] = set()
        validators: dict[str, str] | None = None
        async with self.make_fetcher() as fetch:
            for page in range(MAX_PAGES):
                # The first request is the plain feed; later pages add the
                # offset. A failed later page raises: a partial list must
                # not pass for the tenant's full catalogue.
                if page:
                    response = await fetch.request("GET", url, params={"offset": str(page * PAGE_SIZE)})
                else:
                    response = await conditional_get(fetch, url, self.validators)
                items, added = self._absorb(response.text, jobs, seen)
                if items < PAGE_SIZE or added == 0:
                    # A page's validators say nothing of the other pages.
                    if items < PAGE_SIZE and not page:
                        validators = response_validators(response)
                    # A short page is the last one. A full page with nothing
                    # new means the feed ignored the offset or the walk has
                    # wrapped around: either way there is nothing more to read.
                    break
            else:
                # Every page up to the guard was full: the list is cut, and
                # a cut list must not pass for the tenant's full catalogue.
                raise ScraperError(
                    f"Teamtailor ({self.company_slug}) still returned full "
                    f"pages after {len(jobs)} postings (page guard "
                    f"{MAX_PAGES}); refusing to return a partial list"
                )
        self.validators = validators
        return jobs

    def get_details(self, job: Job) -> Job:
        """Read ``job``'s own page and return a copy filled from its
        JobPosting, when the site gives one: title, description and
        publication date. Never mutates ``job``.

        Raises :class:`PostingClosedError` when the page answers 410 for this
        posting or shows its closed notice, and :class:`DetailFetchError` on
        any other answer that is not this posting. One request, redirects
        followed, no retry.
        """
        url = str(job.url)
        match = _URL_ID_RE.search(url)
        job_id = match.group(1) if match else ""
        if not job_id or (job.ats_id and job.ats_id != job_id):
            raise DetailFetchError(
                f"Teamtailor job url names no posting {job.ats_id!r}: {url}",
                status_code=None,
                url=url,
            )
        try:
            response = detail_request(self, url, headers={"Accept": "text/html"})
        except httpx.HTTPError as exc:
            raise transport_error("Teamtailor", url, exc) from exc
        if response.status_code not in (200, 410):
            raise response_error("Teamtailor", url, response)
        posting = job_posting(response.text)
        if not _names_posting(response.text, posting, job_id):
            reason = f"{response.status_code}, a page without this posting"
            raise response_error("Teamtailor", url, response, reason=reason)
        if response.status_code == 410 or _shows_closed_notice(response.text, job_id):
            raise PostingClosedError(f"Teamtailor posting {job_id} is no longer active: {url}")
        read = job.model_copy(deep=True)
        read.fetched_at = datetime.now(UTC)
        if posting:
            try:
                self._apply_posting(read, posting)
            except (AttributeError, TypeError, ValueError) as exc:  # ValidationError included
                raise response_error("Teamtailor", url, response, reason="a malformed posting") from exc
        return with_known(read, job)

    def get_description(self, job: Job) -> str | None:
        """The feed carries descriptions; a job without one is read again."""
        if job.description:
            return job.description
        # Ask for the page's own date. get_details normally fills gaps
        # from the caller, which would make a feed date look confirmed.
        try:
            read = self.get_details(job.model_copy(update={"posted_at": None}))
        except (DetailFetchError, PostingClosedError):
            return None
        raw = dict(job.raw or {})
        if read.posted_at is not None:
            raw.setdefault("pubDate", job.posted_at.isoformat() if job.posted_at else None)
            raw["datePosted"] = read.posted_at.isoformat()
            job.raw = raw
            job.posted_at = read.posted_at
        elif "datePosted" in raw:
            del raw["datePosted"]
            job.raw = raw
            job.posted_at = _parse_iso(raw.get("pubDate"))
        return read.description

    def _apply_posting(self, job: Job, posting: dict[str, Any]) -> None:
        title = posting.get("title")
        if not isinstance(title, str) or not title.strip():
            raise ValueError("a posting without a title")
        job.title = html.unescape(title).strip()
        description = posting.get("description")
        job.description = self._strip_description(
            description if isinstance(description, str) else None
        )
        job.posted_at = _parse_iso(posting.get("datePosted"))

    def _absorb(
        self, xml_text: str, jobs: list[Job], seen: set[str],
    ) -> tuple[int, int]:
        """Add one feed page to ``jobs``.

        Returns ``(items, added)``: how many ``<item>`` elements the page
        held, and how many of them were postings not seen before.
        """
        try:
            root = ET.fromstring(xml_text)
        except ET.ParseError as exc:
            raise ScraperError(
                f"Teamtailor ({self.company_slug}) returned malformed RSS: {exc}"
            ) from exc
        # The response parses as XML but isn't an RSS feed (e.g. an HTML
        # error page wrapped in <html>...). Treat as malformed so callers
        # don't get an empty list and assume "tenant has no jobs".
        if root.tag.lower() != "rss" and root.find(".//channel") is None:
            raise ScraperError(
                f"Teamtailor ({self.company_slug}) returned malformed RSS: "
                f"root element <{root.tag}> is not <rss>"
            )

        items = 0
        added = 0
        for item in root.iter("item"):
            items += 1
            job = self._parse_item(item)
            if job is None or job.ats_id in seen:
                continue
            seen.add(job.ats_id)
            jobs.append(job)
            added += 1
        return items, added

    def _parse_item(self, item: ET.Element) -> Job | None:
        link = (item.findtext("link") or "").strip()
        if not link:
            return None
        # Prefer the numeric ID from the URL — it's stable, public, and
        # shorter than the GUID UUID. Fall back to GUID if the URL lacks one.
        ats_id = ""
        if (m := _URL_ID_RE.search(link)):
            ats_id = m.group(1)
        if not ats_id:
            ats_id = (item.findtext("guid") or "").strip()
        if not ats_id:
            return None
        title = (item.findtext("title") or "").strip() or "Untitled"
        description = self._strip_description(item.findtext("description"))
        dept = (item.findtext("tt:department", namespaces=TT_NS) or "").strip()
        return Job(
            url=link,
            title=title,
            company=self._company,
            ats_type=ATSType.TEAMTAILOR,
            ats_id=ats_id,
            location=_format_location(item),
            is_remote=_extract_remote(item),
            workplace_type=_WORKPLACES.get((item.findtext("remoteStatus") or "").strip().lower()),
            department=dept or None,
            posted_at=_parse_pubdate(item.findtext("pubDate")),
            description=description,
            fetched_at=datetime.now(UTC),
        )

    def _strip_description(self, raw: str | None) -> str | None:
        if not raw:
            return None
        text = job_text(html.unescape(raw), decode=False)
        if not text:
            return None
        return text[:25_000]


def _format_location(item: ET.Element) -> str | None:
    """Compose 'City, Country' for every `<tt:location>` child.

    Multi-office postings list one child per office; they are joined
    with '; ' in feed order, duplicates dropped."""
    rendered: list[str] = []
    for loc in item.findall("tt:locations/tt:location", TT_NS):
        parts: list[str] = []
        for tag in ("city", "country"):
            value = (loc.findtext(f"tt:{tag}", namespaces=TT_NS) or "").strip()
            if value:
                parts.append(value)
        if parts:
            rendered.append(", ".join(parts))
            continue
        name = (loc.findtext("tt:name", namespaces=TT_NS) or "").strip()
        if name:
            rendered.append(name)
    return "; ".join(dict.fromkeys(rendered)) or None


# ``none`` says no remote work, not where the work is; ``temporary`` is remote for a while only.
_WORKPLACES: dict[str, WorkplaceType] = {"fully": "remote", "hybrid": "hybrid", "onsite": "onsite"}


def _extract_remote(item: ET.Element) -> bool | None:
    """Teamtailor's `<remoteStatus>` is one of: 'fully', 'temporary',
    'hybrid', 'none'. Map the unambiguous extremes; treat hybrid/temporary
    as None ("we don't know")."""
    status = (item.findtext("remoteStatus") or "").strip().lower()
    if not status:
        return None
    if status == "fully":
        return True
    if status == "none":
        return False
    return None


def _names_posting(page: str, posting: dict[str, Any], job_id: str) -> bool:
    """Whether a posting page is the posting ``job_id``: its JobPosting says
    so, or, on a site without one, its main element."""
    if posting:
        identifier = posting.get("identifier")
        value = identifier.get("value") if isinstance(identifier, dict) else None
        return isinstance(value, (str, int)) and str(value).strip() == job_id
    return set(_PAGE_JOB_ID_RE.findall(page)) == {job_id}


def _shows_closed_notice(page: str, job_id: str) -> bool:
    """Whether the page shows what Teamtailor puts in place of the closed posting
    ``job_id``, in any language: a page kept from search engines, whose main element
    opens on the title, one line and one sentence, with neither a link to this job's
    application form nor the form itself."""
    try:
        main = visible_html(page)[0].find("main")
        everything = parse_html(page)
    except ValueError:  # a malformed character reference
        return False
    if main is None or main.attrs.get("data-careersite--jobs--form-overlay-job-id-value") != job_id:
        return False
    first = next((child for child in main.children if isinstance(child, Node)), None)
    if first is None or [node.tag for node in first.walk()] != ["div", "h1", "h2", "p"]:
        return False
    if not all(node.text() for node in first.walk()):
        return False
    applying = re.compile(rf"^(?:[^?#]*/)?{job_id}(?:-[^/?#]*)?/applications\b")
    noindex = False
    # A link shown on wide screens only is hidden by its class: any link counts.
    for node in everything.walk():
        if applying.search(node.attrs.get({"a": "href", "form": "action"}.get(node.tag, ""), "")):
            return False
        if node.tag == "meta" and node.attrs.get("name", "").lower() == "robots":
            noindex = noindex or "noindex" in node.attrs.get("content", "").lower()
    return noindex


def _parse_iso(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _parse_pubdate(value: str | None) -> datetime | None:
    """RFC 2822 dates from RSS, e.g. 'Fri, 20 Mar 2026 09:30:04 +0100'."""
    if not value:
        return None
    try:
        return parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
