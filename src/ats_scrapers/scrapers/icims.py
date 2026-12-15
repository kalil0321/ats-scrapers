"""iCIMS Talent Cloud careers scraper.

Used by Disney, Kroger, AT&T, Visa, Peraton, Audacy, Vioc, and many others.

iCIMS career sites are HTML only — no public JSON. Each tenant lives on
``careers-{slug}.icims.com`` (sometimes ``uscareers-{slug}.icims.com``). The
visible careers page embeds an iframe with the actual job listings; we hit
the iframe URL directly to skip the wrapper:

    GET https://careers-{slug}.icims.com/jobs/search?ss=1&pr={page}&in_iframe=1

Each posting is wrapped in a ``<li class="iCIMS_JobCardItem">`` block:

    <li class="iCIMS_JobCardItem">
      <div class="col-xs-6 header left">
        <span class="sr-only field-label">Job Locations</span>
        <span> US-CA-Monrovia</span>          ← location lives here
      </div>
      <div class="col-xs-6 header right">
        <span title="5/6/2026 10:23 AM">3 hours ago</span>   ← posted_at
      </div>
      <div class="col-xs-12 title">
        <a href=".../jobs/{id}/{slug}/job?in_iframe=1" class="iCIMS_Anchor">
          <h3>Title</h3>
        </a>
      </div>
      <div class="col-xs-12 description">summary text...</div>
    </li>

Pagination via ``pr={N}``, 0-indexed. Each page typically holds 25 jobs.
We paginate until a page yields no new IDs.

Detail enrichment: each job's iframe URL (``/jobs/{id}/{slug}/job?in_iframe=1``)
ships a schema.org ``JobPosting`` JSON-LD with the full description,
``employmentType``, ``datePosted``, ``occupationalCategory``, and
structured ``jobLocation``. We pull from JSON-LD when the listing
truncates the summary or omits employment type / posted date. Its
``hiringOrganization.sameAs`` names the employer's site
(``company_website``).

A removed posting's page answers 410: the board's search page, or its "no
jobs" page, under an error message in the portal's language ("The job that
you were looking for either does not exist or is no longer open").
"""

from __future__ import annotations

import asyncio
import contextlib
import html
import json
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, ClassVar
from urllib.parse import urlsplit

import httpx

from ats_scrapers.exceptions import (
    CompanyNotFoundError,
    DetailFetchError,
    PostingClosedError,
    ScraperError,
)
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers._company_website import company_website, organization_link
from ats_scrapers.scrapers._details import detail_request, response_error, transport_error
from ats_scrapers.scrapers._slug import require_host_label, require_http_url
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from ats_scrapers.fetch import Fetcher

# Runaway guard. The largest boards list 500+ pages of 20 jobs.
MAX_PAGES = 2_000
DETAIL_CONCURRENCY = 8  # per-tenant cap on detail-page fetches
# An employer that closes its portal to the public leaves a password form,
# served with 403 or 503.
_PASSWORD_FIELD = 'name="loginToAccessPortalPassword"'
# The page a removed posting answers 410 with: not a job page, and an error message.
_GONE_PAGE_RE = re.compile(
    r'class="iCIMS_MainWrapper (?:iCIMS_ListingsPage|iCIMS_JobsNotFoundPage)\b'
)
_GONE_MESSAGE_RE = re.compile(
    r'<div[^>]+class="iCIMS_Message iCIMS_ErrorMessage iCIMS_GenericMessage"'
)
_POSTING_PATH_RE = re.compile(r"^/jobs/(\d+)/(?:[^/]+/)?job/?$")

_EMPLOYMENT_TYPE_MAP = {
    "FULL_TIME": "FULL_TIME",
    "PART_TIME": "PART_TIME",
    "CONTRACT": "CONTRACT",
    "CONTRACTOR": "CONTRACT",
    "TEMPORARY": "TEMPORARY",
    "INTERN": "INTERN",
    "INTERNSHIP": "INTERN",
}

_JSON_LD_RE = re.compile(
    r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>([\s\S]+?)</script>',
    re.IGNORECASE,
)

# Each posting is one <li class="iCIMS_JobCardItem">…</li>. We match the whole
# card so location, posted_at and description (which sit OUTSIDE the anchor)
# stay associated with the right job.
_JOB_CARD_RE = re.compile(
    r'<li[^>]+class="[^"]*iCIMS_JobCardItem[^"]*"[^>]*>(?P<body>.*?)</li>',
    re.DOTALL | re.IGNORECASE,
)
# Anchor inside a card — gives us href, id, and the <h3> title.
_JOB_ANCHOR_RE = re.compile(
    r'<a[^>]+href="(?P<href>https?://[^"]*?/jobs/(?P<id>\d+)/[^"]*?/job[^"]*)"[^>]*'
    r'class="[^"]*iCIMS_Anchor[^"]*"[^>]*>'
    r'(?P<inner>.*?)</a>',
    re.DOTALL | re.IGNORECASE,
)
_TITLE_RE = re.compile(r'<h3[^>]*>(?P<title>.*?)</h3>', re.DOTALL | re.IGNORECASE)
# `<span class="sr-only field-label">Job Locations</span> <span>VALUE</span>`
# captures the visible location string (iCIMS uses the format
# "US-SC-Prosperity" — country-state-city).
_LOCATION_RE = re.compile(
    r'<span[^>]+class="[^"]*sr-only[^"]*field-label[^"]*"[^>]*>\s*Job Locations\s*</span>'
    r'\s*<span[^>]*>\s*(?P<loc>[^<]*?)\s*</span>',
    re.DOTALL | re.IGNORECASE,
)
# Posted-at: `<span title="5/6/2026 10:23 AM">3 hours ago…</span>`. The
# title attribute is the absolute timestamp; relative ("3 hours ago") is the
# label. We parse the title.
_DATE_TITLE_RE = re.compile(
    r'<span[^>]+title="(?P<date>\d{1,2}/\d{1,2}/\d{4}\s+\d{1,2}:\d{2}\s*(?:AM|PM)?)"',
    re.IGNORECASE,
)
# Per-job header tags inside `iCIMS_JobHeaderGroup`. Two shapes:
#   <dt class="iCIMS_JobHeaderField">Requisition ID</dt>            ← plain
#   <dt><span class="glyphicons …"></span>                          ← icon
#       <span class="sr-only field-label">Location : City</span></dt>
# The label is whatever readable text sits inside the <dt>, with any
# leading icon/sr-only wrappers stripped — extract by removing tags.
_HEADER_TAG_RE = re.compile(
    r'<dt[^>]*>(?P<label_html>.*?)</dt>'
    r'\s*<dd[^>]*>\s*<span[^>]*>(?P<value>.*?)</span>',
    re.DOTALL | re.IGNORECASE,
)
_DESC_RE = re.compile(
    r'<div[^>]+class="[^"]*col-xs-12[^"]*description[^"]*"[^>]*>(?P<desc>.*?)</div>',
    re.DOTALL | re.IGNORECASE,
)
_TAG_RE = re.compile(r"<[^>]+>")


@ScraperRegistry.register(ATSType.ICIMS)
class iCIMSScraper(BaseScraper):  # noqa: N801  matches public iCIMS branding
    """iCIMS scraper. ``company_slug`` is either:

    - A bare slug — ``"peraton"`` → ``https://careers-peraton.icims.com``
    - A full URL — ``"https://uscareers-rws.icims.com"`` (for the
      ``uscareers-`` variant or any custom subdomain)
    """

    ats = ATSType.ICIMS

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
        slug = company_slug.strip()
        if slug.startswith(("http://", "https://")):
            self.company_slug = require_http_url(slug, provider="iCIMSScraper")
        else:
            self.company_slug = require_host_label(slug, provider="iCIMSScraper")
        self._configured_company_name = (company_name or "").strip() or None
        self.base_url = self._resolve_base_url(self.company_slug)

    def get_description(self, job: Job) -> str | None:
        """Fill ``job`` from its posting page and return the description;
        ``None`` when the page cannot be read or the posting is closed."""
        if job.description:
            return job.description
        try:
            page = self._read_page(self._posting_url(job)).text
        except (DetailFetchError, PostingClosedError):
            return None
        copy = job.model_copy()
        _apply_jsonld_to_job(copy, page, replace_company=self._name_is_host_label())
        self._adopt_detail(job, copy)
        return copy.description

    def get_details(self, job: Job) -> Job:
        """Read ``job``'s posting page and return a filled copy, as a full
        read fills it; never mutates ``job``.

        Raises :class:`PostingClosedError` when the page answers 410 with
        iCIMS' "job could not be found" page, and :class:`DetailFetchError`
        on any other answer that is not the posting. One request, no retry.
        """
        url = self._posting_url(job)
        response = self._read_page(url)
        posting = _find_job_posting(response.text)
        title = posting.get("title") if posting else None
        if not (isinstance(title, str) and title.strip()):
            # A page is the posting only when its JobPosting names it.
            raise response_error("iCIMS", url, response, reason="a page without the posting")
        read = job.model_copy(deep=True)
        try:
            _apply_jsonld_to_job(read, response.text, replace_company=self._name_is_host_label())
        except (AttributeError, TypeError, ValueError) as exc:  # ValidationError included
            raise response_error("iCIMS", url, response, reason="a malformed posting") from exc
        return read

    def _read_page(self, url: str) -> httpx.Response:
        """GET one posting page (the iframe one): a 200 answer."""
        try:
            response = detail_request(self, url)
        except httpx.HTTPError as exc:
            raise transport_error("iCIMS", url, exc) from exc
        text = response.text
        if (
            response.status_code == 410
            and _GONE_PAGE_RE.search(text)
            and _GONE_MESSAGE_RE.search(text)
        ):
            raise PostingClosedError(f"iCIMS posting {url} could not be found: it is closed")
        if response.status_code != 200:
            reason = None
            if _PASSWORD_FIELD in text:
                reason = f"{response.status_code} (a portal closed by a password)"
            raise response_error("iCIMS", url, response, reason=reason)
        return response

    def _posting_url(self, job: Job) -> str:
        """``job``'s own link, on this board's host, as its iframe page."""
        url = str(job.url)
        parts = urlsplit(url)
        match = _POSTING_PATH_RE.match(parts.path)
        if (
            parts.hostname != urlsplit(self.base_url).hostname
            or match is None
            or (job.ats_id and job.ats_id != match[1])
        ):
            raise DetailFetchError(
                f"iCIMS job URL is not a posting of {self.base_url}: {url}",
                status_code=None,
                url=url,
            )
        if "in_iframe=1" in parts.query.split("&"):
            return url
        query = f"{parts.query}&in_iframe=1" if parts.query else "in_iframe=1"
        return parts._replace(query=query, fragment="").geturl()

    async def afetch(self) -> list[Job]:
        seen: set[str] = set()
        all_jobs: list[Job] = []
        async with self.make_fetcher() as fetch:
            for page_num in range(MAX_PAGES):
                html_text = await self._fetch_page(fetch, page=page_num)
                page_jobs = self._parse_page(html_text)
                new = [j for j in page_jobs if j.ats_id not in seen]
                if not new:
                    break
                for j in new:
                    seen.add(j.ats_id)
                all_jobs.extend(new)
            else:
                raise ScraperError(
                    f"iCIMS ({self.base_url}) still lists new jobs after "
                    f"{MAX_PAGES} pages ({len(all_jobs)} jobs); refusing to "
                    "return a partial list"
                )

            # Detail enrichment: pull schema.org JSON-LD from each job's
            # iframe page. Best-effort — failures keep the listing-derived
            # row.
            if self.include_descriptions and all_jobs:
                sem = asyncio.Semaphore(DETAIL_CONCURRENCY)
                await asyncio.gather(*(
                    self._enrich_detail(fetch, sem, j) for j in all_jobs
                ))
        return all_jobs

    async def _enrich_detail(
        self,
        fetch: Fetcher,
        sem: asyncio.Semaphore,
        job: Job,
    ) -> None:
        # Best-effort: any fetch failure keeps the listing-derived row
        # (CompanyNotFoundError subclasses ScraperError).
        async with sem:
            try:
                response = await fetch.request("GET", str(job.url))
            except ScraperError:
                return
        _apply_jsonld_to_job(job, response.text, replace_company=self._name_is_host_label())

    def _resolve_base_url(self, slug: str) -> str:
        if slug.startswith(("http://", "https://")):
            return slug.rstrip("/")
        return f"https://careers-{slug}.icims.com"

    async def _fetch_page(self, fetch: Fetcher, *, page: int) -> str:
        url = f"{self.base_url}/jobs/search"
        params = {"ss": "1", "pr": page, "in_iframe": "1"}
        response = await fetch.request("GET", url, params=params, handled={403, 503})
        if response.status_code not in (403, 503):
            return response.text
        if _PASSWORD_FIELD in response.text:
            raise CompanyNotFoundError(
                f"iCIMS portal {self.base_url} asks for a password: it is "
                "closed to the public"
            )
        return await fetch.get_text(url, params=params)

    def _parse_page(self, html_text: str) -> list[Job]:
        jobs: list[Job] = []
        seen_in_page: set[str] = set()
        company = self._company_name()
        for card in _JOB_CARD_RE.finditer(html_text):
            body = card.group("body")
            anchor = _JOB_ANCHOR_RE.search(body)
            if anchor is None:
                continue
            ats_id = anchor.group("id")
            if ats_id in seen_in_page:
                # iCIMS sometimes renders multiple anchors per job (title +
                # icon link); dedup within the page so cross-page logic
                # gets clean input.
                continue
            seen_in_page.add(ats_id)
            title_match = _TITLE_RE.search(anchor.group("inner"))
            if not title_match:
                continue
            title = _strip(title_match.group("title"))
            if not title:
                continue
            jobs.append(
                Job(
                    url=html.unescape(anchor.group("href")),
                    title=title,
                    company=company,
                    ats_type=ATSType.ICIMS,
                    ats_id=ats_id,
                    location=_extract_location(body),
                    posted_at=_extract_posted_at(body),
                    description=_extract_description(body),
                    requisition_id=_extract_requisition_id(body),
                    department=_extract_header_value(body, "Category"),
                    fetched_at=datetime.now(UTC),
                )
            )
        return jobs

    def _company_name(self) -> str:
        return self._configured_company_name or self._host_label()

    def _name_is_host_label(self) -> bool:
        """Whether the company name stands in for a missing display name: no
        name was given, or the catalog repeated the board's slug."""
        name = self._configured_company_name
        return name is None or name.casefold() in {
            self._host_label().casefold(), self.company_slug.casefold(),
        }

    def _host_label(self) -> str:
        # `careers-peraton.icims.com` → `peraton`
        # `uscareers-rws.icims.com` → `rws`
        host = self.base_url.replace("https://", "").replace("http://", "")
        host = host.split("/", 1)[0]
        if host.startswith("careers-"):
            return host.removeprefix("careers-").split(".", 1)[0]
        if host.startswith("uscareers-"):
            return host.removeprefix("uscareers-").split(".", 1)[0]
        return host.split(".", 1)[0]


def _apply_jsonld_to_job(job: Job, html_text: str, *, replace_company: bool = False) -> None:
    """Hydrate ``job`` from the schema.org JobPosting JSON-LD on iCIMS
    detail pages.

    iCIMS embeds a clean ``<script type="application/ld+json">``
    JobPosting block on every job iframe page. Fields:

    * ``description`` — full HTML body (strip + decode for plain text).
    * ``employmentType`` — already in ``FULL_TIME`` / ``PART_TIME`` form.
    * ``datePosted`` — ISO 8601.
    * ``occupationalCategory`` — the iCIMS "Category" facet.
    * ``jobLocation`` — structured ``Place`` object with addressLocality.
    * ``hiringOrganization.sameAs`` — the employer's site, per posting.

    ``replace_company``: ``job.company`` is the board's host label, so the
    posting's ``hiringOrganization`` name replaces it.

    Best-effort: silently skips jobs without a parseable LD block.
    """
    posting = _find_job_posting(html_text)
    if posting is None:
        return

    if replace_company:
        employer = _hiring_organization(posting.get("hiringOrganization"))
        if employer:
            job.company = employer

    website = company_website(organization_link(posting.get("hiringOrganization"), "sameAs"))
    if website is not None:
        job.company_website = website

    desc_html = posting.get("description")
    if isinstance(desc_html, str):
        full = _strip(desc_html)[:25_000]
        # The search card shows only the posting's first paragraph or two.
        if len(full) > len(job.description or ""):
            job.description = full

    emp_raw = posting.get("employmentType")
    if isinstance(emp_raw, str):
        norm = emp_raw.strip().upper().replace("-", "_").replace(" ", "_")
        mapped = _EMPLOYMENT_TYPE_MAP.get(norm)
        if mapped and not job.employment_type:
            job.employment_type = mapped

    if not job.posted_at:
        date_raw = posting.get("datePosted")
        if isinstance(date_raw, str) and date_raw:
            with contextlib.suppress(ValueError):
                job.posted_at = datetime.fromisoformat(
                    date_raw.replace("Z", "+00:00")
                )

    if not job.department:
        cat = posting.get("occupationalCategory")
        if isinstance(cat, str) and cat.strip():
            job.department = cat.strip()

    if not job.location:
        loc_str = _location_from_jsonld(posting.get("jobLocation"))
        if loc_str:
            job.location = loc_str


def _hiring_organization(value: object) -> str | None:
    name = value.get("name") if isinstance(value, dict) else None
    if not isinstance(name, str):
        return None
    name = " ".join(name.split())
    return name if name and name.upper() != "UNAVAILABLE" else None


def _find_job_posting(html_text: str) -> dict | None:
    """Walk every JSON-LD block until one matches ``@type: JobPosting``."""
    for match in _JSON_LD_RE.finditer(html_text):
        body = match.group(1).strip()
        try:
            data = json.loads(body)
        except json.JSONDecodeError:
            continue
        for candidate in _iter_ld_dicts(data):
            if candidate.get("@type") == "JobPosting":
                return candidate
    return None


def _iter_ld_dicts(node: object):
    """JSON-LD payloads can be a single dict, a list of dicts, or a
    ``@graph`` wrapper. Yield every dict so the caller can pick the
    JobPosting one."""
    if isinstance(node, dict):
        yield node
        graph = node.get("@graph")
        if isinstance(graph, list):
            yield from (g for g in graph if isinstance(g, dict))
    elif isinstance(node, list):
        for item in node:
            yield from _iter_ld_dicts(item)


def _location_from_jsonld(value: object) -> str | None:
    """Schema.org ``jobLocation`` is either a Place dict or a list of them."""
    candidates = value if isinstance(value, list) else [value]
    for c in candidates:
        if not isinstance(c, dict):
            continue
        addr = c.get("address")
        if not isinstance(addr, dict):
            continue
        parts = [
            str(addr.get(k) or "").strip()
            for k in ("addressLocality", "addressRegion", "addressCountry")
            if addr.get(k)
        ]
        joined = ", ".join(p for p in parts if p)
        if joined:
            return joined
    return None


def _strip(text: str) -> str:
    """Strip tags + entities + collapse whitespace from inner HTML."""
    cleaned = _TAG_RE.sub(" ", text)
    cleaned = html.unescape(cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


# iCIMS encodes locations as Country-State-City (e.g. "US-SC-Prosperity",
# "USA-MD-Baltimore", "CA-ON-Toronto", "FR-Paris"). We reverse to City,
# State, Country for human readability and consistency with the other ATS
# scrapers — but only when we recognize the dash-separated shape; opaque
# strings ("Remote", "Multiple Locations") pass through unchanged.
_DASH_LOC_RE = re.compile(
    r'^(?P<country>[A-Z]{2,3})-(?P<state>[A-Z0-9 ]{1,40})(?:-(?P<city>[^-].*))?$'
)


def _extract_location(card_body: str) -> str | None:
    match = _LOCATION_RE.search(card_body)
    if match:
        raw = _strip(match.group("loc"))
        if raw:
            return _normalize_location(raw)
    # Fall back to the per-job header tags (City / State / Country).
    parts: dict[str, str] = {}
    for tag in _HEADER_TAG_RE.finditer(card_body):
        label = _strip(tag.group("label_html")).lower()
        value = _strip(tag.group("value"))
        if not value:
            continue
        if "city" in label:
            parts["city"] = value
        elif "state" in label or "province" in label:
            parts["state"] = value
        elif "country" in label:
            parts["country"] = value
    if parts:
        ordered = [parts.get(k) for k in ("city", "state", "country")]
        return ", ".join(p for p in ordered if p)
    return None


def _normalize_location(raw: str) -> str:
    match = _DASH_LOC_RE.match(raw)
    if not match:
        return raw
    parts = [match.group("city"), match.group("state"), match.group("country")]
    return ", ".join(p.strip() for p in parts if p and p.strip())


def _extract_posted_at(card_body: str) -> datetime | None:
    match = _DATE_TITLE_RE.search(card_body)
    if not match:
        return None
    raw = match.group("date").strip()
    for fmt in ("%m/%d/%Y %I:%M %p", "%m/%d/%Y %H:%M"):
        try:
            return datetime.strptime(raw, fmt)
        except ValueError:
            continue
    return None


def _extract_description(card_body: str) -> str | None:
    match = _DESC_RE.search(card_body)
    if not match:
        return None
    text = _strip(match.group("desc"))
    return text or None


def _extract_requisition_id(card_body: str) -> str | None:
    return _extract_header_value(card_body, "Requisition ID") or _extract_header_value(card_body, "ID")


def _extract_header_value(card_body: str, label_match: str) -> str | None:
    """Look up a `<dt>{label}</dt><dd>{value}</dd>` pair by exact label."""
    needle = label_match.lower()
    for tag in _HEADER_TAG_RE.finditer(card_body):
        if _strip(tag.group("label_html")).lower() == needle:
            value = _strip(tag.group("value"))
            return value or None
    return None
