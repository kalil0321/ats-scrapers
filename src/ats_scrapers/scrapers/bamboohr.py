"""BambooHR scraper.

BambooHR's old `/careers/list` JSON endpoint was deprecated in 2024 — every
tenant now serves a 404 there. The current public source of truth is the
embedded careers widget at `/jobs/embed2.php`, which renders all open jobs
as static HTML grouped by department:

    GET https://{slug}.bamboohr.com/jobs/embed2.php

Widget structure (one block per department, one `<li>` per job):

    <li id="bhrDepartmentID_{dept_id}" class="BambooHR-ATS-Department-Item">
      <div id="department_{dept_id}" class="BambooHR-ATS-Department-Header">
        {Department}
      </div>
      <ul class="BambooHR-ATS-Jobs-List">
        <li id="bhrPositionID_{job_id}" class="BambooHR-ATS-Jobs-Item">
          <a href="//{slug}.bamboohr.com/careers/{job_id}">{Title}</a>
          <span class="BambooHR-ATS-Location">{City, State}</span>
        </li>
      </ul>
    </li>

Tenants without open jobs return a 200 with an empty widget (~270 bytes).

Since October 2026 BambooHR has also been rolling out a JSON form of the
same URL (history repeating the 2024 `/careers/list` deprecation): the
body arrives as a plain JSON object whose `departments[].positions[]`
carries the listing instead of the HTML widget. Detection is
content-based and Accept-header-agnostic — a body that starts with `{`
is decoded as JSON, anything else (including a failed decode) goes
through the HTML widget parser unchanged. Both paths emit identical
`Job` rows. Inside the JSON, `labels.blankStateTitle` is template text:
an empty `departments` list is a genuine zero-jobs tenant, not an error.

For descriptions and the rest of the per-job fields the careers detail
page itself is JS-rendered, but the SPA hydrates from a clean public
JSON XHR at `/careers/{id}/detail`. We hit that directly to enrich each
job with description, employment type, compensation, posted date, and
canonical location.
"""

from __future__ import annotations

import asyncio
import contextlib
import html
import json
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, ClassVar
from urllib.parse import urlsplit

import httpx
from pydantic import HttpUrl

from ats_scrapers.exceptions import DetailFetchError, PostingClosedError, ScraperError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers._details import (
    detail_request,
    is_challenge,
    response_error,
    transport_error,
    with_known,
)
from ats_scrapers.scrapers._job_text import job_text
from ats_scrapers.scrapers._slug import require_host_label
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from ats_scrapers.fetch import Fetcher

WIDGET_TEMPLATE = "https://{slug}.bamboohr.com/jobs/embed2.php"
DETAIL_TEMPLATE = "https://{slug}.bamboohr.com/careers/{id}/detail"
SHARE_URL_TEMPLATE = "https://{slug}.bamboohr.com/careers/{id}"
_POSTING_PATH = re.compile(r"/careers/([1-9][0-9]*)/?")
_DETAIL_HEADERS = {"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"}
_MISSING_ID = "Looks like the id you provided doesn't exist."
_OPENING_FIELDS = {
    "departmentLabel": "department",
    "employmentStatusLabel": "employment_type",
    "description": "description",
    "location": "location",
    "locationType": "is_remote",
    "compensation": "salary_summary",
    "datePosted": "posted_at",
}

MAX_CONCURRENCY = 8

# Detail enrichment is best-effort: any non-2xx leaves the listing row
# intact instead of failing the run, so the Fetcher hands every error
# status back to us unmapped (and un-retried).
_DETAIL_HANDLED = frozenset(range(300, 600))

# BambooHR's ``employmentStatusLabel`` is freeform but tenants stick to
# a small set. Map to the shared employment-type enum.
_EMPLOYMENT_TYPE_MAP = {
    "full-time": "FULL_TIME",
    "fulltime": "FULL_TIME",
    "full time": "FULL_TIME",
    "regular full-time": "FULL_TIME",
    "part-time": "PART_TIME",
    "parttime": "PART_TIME",
    "part time": "PART_TIME",
    "regular part-time": "PART_TIME",
    "contract": "CONTRACT",
    "contractor": "CONTRACT",
    "temporary": "TEMPORARY",
    "temp": "TEMPORARY",
    "seasonal": "TEMPORARY",
    "intern": "INTERN",
    "internship": "INTERN",
}

# Each department block is wrapped in a <li class="BambooHR-ATS-Department-Item">.
# Inside, the header div carries the department name and the <ul> holds jobs.
_DEPARTMENT_BLOCK_RE = re.compile(
    r'<li\s+id="bhrDepartmentID_(?P<dept_id>\d+)"[^>]*'
    r'class="BambooHR-ATS-Department-Item"[^>]*>'
    r'(?P<body>.*?)'
    r'(?=<li\s+id="bhrDepartmentID_|\Z)',
    re.DOTALL | re.IGNORECASE,
)
_DEPARTMENT_NAME_RE = re.compile(
    r'<div[^>]*class="BambooHR-ATS-Department-Header"[^>]*>\s*(?P<name>[^<]+?)\s*</div>',
    re.DOTALL | re.IGNORECASE,
)
_POSITION_RE = re.compile(
    r'<li\s+id="bhrPositionID_(?P<id>\d+)"[^>]*'
    r'class="BambooHR-ATS-Jobs-Item"[^>]*>'
    r'(?P<body>.*?)</li>',
    re.DOTALL | re.IGNORECASE,
)
_POSITION_LINK_RE = re.compile(
    r'<a[^>]+href="(?P<href>[^"]+)"[^>]*>\s*(?P<title>.*?)\s*</a>',
    re.DOTALL | re.IGNORECASE,
)
_POSITION_LOCATION_RE = re.compile(
    r'<span[^>]*class="BambooHR-ATS-Location"[^>]*>\s*(?P<loc>[^<]+?)\s*</span>',
    re.IGNORECASE,
)
# /careers/{id} detail page: description lives in a div with this class
_DETAIL_DESCRIPTION_RE = re.compile(
    r'<div[^>]*class="(?:[^"]*\b)?BambooHR-ATS-Description\b[^"]*"[^>]*>\s*(?P<body>.*?)\s*</div>\s*(?:<div|<footer|</body)',
    re.DOTALL | re.IGNORECASE,
)
_TAG_RE = re.compile(r"<[^>]+>")


@ScraperRegistry.register(ATSType.BAMBOOHR)
class BambooHRScraper(BaseScraper):
    """BambooHR scraper — `company_slug` is the tenant subdomain.

    Each job is enriched with the public ``/careers/{id}/detail`` JSON,
    which carries the full description, employment type, compensation,
    posted date, and canonical city/state/country. The enrichment runs
    in parallel under ``MAX_CONCURRENCY``."""

    ats = ATSType.BAMBOOHR

    default_headers: ClassVar[dict[str, str]] = {"User-Agent": "Mozilla/5.0"}

    def __init__(
        self,
        company_slug: str,
        *,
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
        self.company_slug = require_host_label(
            company_slug, provider="BambooHRScraper"
        )

    def get_details(self, job: Job) -> Job:
        """Read one opening from the detail API and return a filled copy.

        Raises PostingClosedError when the API says the opening's id does
        not exist, and DetailFetchError for any other failed read.
        One request, no redirects or retries.
        """
        url = str(job.url)
        response = None
        try:
            page = urlsplit(url)
            match = _POSTING_PATH.fullmatch(page.path)
            if (
                page.scheme != "https"
                or page.netloc != f"{self.company_slug.lower()}.bamboohr.com"
                or not match
                or job.ats_id not in (None, match[1])
            ):
                raise DetailFetchError(
                    f"BambooHR URL does not name this opening: {url}", status_code=None, url=url
                )
            job_id = match[1]
            url = DETAIL_TEMPLATE.format(slug=self.company_slug, id=job_id)
            response = detail_request(
                self, url, headers=_DETAIL_HEADERS, follow_redirects=False, preserve_status=True
            )
            if response.status_code not in (200, 404) or is_challenge(response):
                raise response_error("BambooHR", url, response)
            return self._read_opening(job, job_id, url, response)
        except (DetailFetchError, PostingClosedError):
            raise
        except Exception as exc:
            if response is None:
                raise transport_error("BambooHR", url, exc) from exc
            raise response_error("BambooHR", url, response) from exc

    def _read_opening(
        self, job: Job, job_id: str, url: str, response: httpx.Response,
    ) -> Job:
        data = response.json()
        if response.status_code == 404:
            code = data.get("type") if isinstance(data, dict) else None
            if (
                code == "not_found"
                and data.get("details") == _MISSING_ID
                and data.get("title", "Resource not found.") == "Resource not found."
                and not data.get("meta")
                and data.keys() <= {"type", "details", "title", "meta"}
            ):
                raise PostingClosedError(f"BambooHR opening {url} does not exist")
            raise response_error("BambooHR", url, response, error_code=code if isinstance(code, str) else None)
        opening = _job_opening(data)
        title = opening.get("jobOpeningName") if opening else None
        if (
            not opening
            or opening.get("jobOpeningShareUrl") != SHARE_URL_TEMPLATE.format(
                slug=self.company_slug.lower(), id=job_id
            )
            or opening.get("jobOpeningStatus") != "Open"
            or not isinstance(title, str)
            or not title.strip()
        ):
            raise response_error("BambooHR", url, response, reason="an answer without this open posting")
        department = opening.get("departmentLabel")
        read = Job(
            url=job.url,
            title=_collapse_ws(title),
            company=job.company,
            department=_collapse_ws(department) if isinstance(department, str) and department.strip() else None,
            ats_type=self.ats,
            ats_id=job_id,
            fetched_at=datetime.now(UTC),
            raw=dict(job.raw) if job.raw else None,
        )
        _apply_opening_to_job(read, opening)
        attendance = str(opening.get("locationType")).strip().lower()
        if attendance in ("true", "false"):
            read.is_remote = attendance == "true"
        stated = {field for key, field in _OPENING_FIELDS.items() if key in opening}
        return with_known(read, job, stated=stated)

    def get_description(self, job: Job) -> str | None:
        if job.description:
            return job.description
        copy = job.model_copy()

        async def run() -> str | None:
            async with self.make_fetcher() as fetch:
                sem = asyncio.Semaphore(1)
                await self._enrich_one(fetch, sem, copy)
            return copy.description

        description = self._run_sync(run())
        # The page also gives the type, pay, date and place, kept as a full read keeps them.
        self._adopt_detail(job, copy)
        return description

    async def afetch(self) -> list[Job]:
        async with self.make_fetcher() as fetch:
            widget_html = await fetch.get_text(
                WIDGET_TEMPLATE.format(slug=self.company_slug)
            )
            # Some tenants now serve this URL as pure JSON instead of the
            # HTML widget. Detection is content-based: a body starting
            # with `{` is decoded as JSON; a decode failure falls through
            # to the HTML parser, so HTML tenants behave exactly as before.
            # Only the ``json.loads`` decode is guarded — a malformed
            # payload must raise loudly, not silently hide the board.
            if widget_html.lstrip().startswith("{"):
                try:
                    payload = json.loads(widget_html)
                except ValueError:
                    payload = None
                if payload is not None:
                    jobs = self._parse_widget_json(payload)
                    if self.include_descriptions and jobs:
                        await self._enrich_from_detail_api(fetch, jobs)
                    return jobs
            jobs = self._parse_widget(widget_html)
            if re.search(r"bhrPositionID_", widget_html, re.IGNORECASE) and not jobs:
                raise ScraperError(
                    f"BambooHR widget for {self.company_slug} contains jobs "
                    "but none matched the parser"
                )
            if self.include_descriptions and jobs:
                await self._enrich_from_detail_api(fetch, jobs)
            return jobs

    def _parse_widget(self, html: str) -> list[Job]:
        jobs: list[Job] = []
        seen: set[str] = set()
        # Walk department blocks so each job inherits its department name.
        # Some legacy tenants render jobs without a wrapping department —
        # handle those by also scanning the document tail.
        consumed_end = 0
        for dept_match in _DEPARTMENT_BLOCK_RE.finditer(html):
            consumed_end = dept_match.end()
            dept_body = dept_match.group("body")
            dept_name_match = _DEPARTMENT_NAME_RE.search(dept_body)
            dept_name = (
                _strip_tags(dept_name_match.group("name"))
                if dept_name_match
                else None
            )
            for position_match in _POSITION_RE.finditer(dept_body):
                job = self._parse_position(
                    position_match.group("id"),
                    position_match.group("body"),
                    department=dept_name,
                )
                if job is None or job.ats_id in seen:
                    continue
                seen.add(job.ats_id)
                jobs.append(job)
        # Stragglers outside any department block.
        for position_match in _POSITION_RE.finditer(html, pos=consumed_end):
            job = self._parse_position(
                position_match.group("id"),
                position_match.group("body"),
                department=None,
            )
            if job is None or job.ats_id in seen:
                continue
            seen.add(job.ats_id)
            jobs.append(job)
        return jobs

    def _parse_widget_json(self, payload: Any) -> list[Job]:
        """Parse the JSON form of `/jobs/embed2.php` (Oct 2026 rollout).

        Emits the same ``Job`` rows as the HTML widget path: one job per
        ``departments[].positions[]`` entry, inheriting the department
        label. The share URL is taken from the payload when absolute and
        derived from the position id otherwise. ``labels.blankStateTitle``
        is template text — an empty ``departments`` list means a genuine
        zero-jobs tenant, not an error.
        """
        if not isinstance(payload, dict):
            raise ScraperError(
                f"BambooHR widget for {self.company_slug} returned JSON that "
                "is not an object"
            )
        # An explicit application-level failure must not masquerade as an
        # empty board — the silent-empty class this parser guards against.
        if payload.get("success") is False:
            raise ScraperError(
                f"BambooHR widget for {self.company_slug} reported failure "
                "(success=false)"
            )
        # Empty boards send ``"departments": []``; a missing or mistyped key
        # is an unknown shape, not an empty board.
        departments = payload.get("departments")
        if not isinstance(departments, list):
            raise ScraperError(
                f"BambooHR widget for {self.company_slug} returned JSON "
                "without a departments list"
            )
        jobs: list[Job] = []
        seen: set[str] = set()
        positions_seen = 0
        for department in departments:
            if not isinstance(department, dict):
                continue
            label = department.get("label")
            dept_name = _collapse_ws(label) if isinstance(label, str) else None
            positions = department.get("positions")
            if not isinstance(positions, list):
                continue
            for position in positions:
                positions_seen += 1
                if not isinstance(position, dict):
                    continue
                raw_id = position.get("id")
                name = position.get("name")
                if raw_id is None or not isinstance(name, str):
                    continue
                ats_id = str(raw_id).strip()
                if not ats_id:
                    continue
                if ats_id in seen:
                    continue
                title = _collapse_ws(name)
                if not title:
                    continue
                seen.add(ats_id)
                raw_url = position.get("url")
                if (
                    isinstance(raw_url, str)
                    and raw_url.startswith(("http://", "https://"))
                    and urlsplit(raw_url).netloc
                ):
                    url = raw_url
                else:
                    url = SHARE_URL_TEMPLATE.format(
                        slug=self.company_slug, id=ats_id
                    )
                location = position.get("location")
                jobs.append(
                    Job(
                        url=HttpUrl(url),
                        title=title,
                        company=self.company_slug,
                        ats_type=ATSType.BAMBOOHR,
                        ats_id=ats_id,
                        location=(
                            location.strip()
                            if isinstance(location, str) and location.strip()
                            else None
                        ),
                        department=dept_name,
                        posted_at=None,
                        fetched_at=datetime.now(UTC),
                    )
                )
        if positions_seen and not jobs:
            # Mirrors the HTML guard: the payload lists positions but none
            # were usable — raise instead of silently returning [].
            raise ScraperError(
                f"BambooHR widget for {self.company_slug} contains jobs "
                "but none matched the parser"
            )
        return jobs

    def _parse_position(
        self, ats_id: str, body: str, *, department: str | None
    ) -> Job | None:
        link = _POSITION_LINK_RE.search(body)
        if not link:
            return None
        title = _strip_tags(link.group("title"))
        if not title:
            return None
        href = link.group("href").strip()
        url = href if href.startswith("http") else (
            f"https:{href}" if href.startswith("//")
            else f"https://{self.company_slug}.bamboohr.com{href}"
        )
        loc_match = _POSITION_LOCATION_RE.search(body)
        location = loc_match.group("loc").strip() if loc_match else None
        return Job(
            url=url,
            title=title,
            company=self.company_slug,
            ats_type=ATSType.BAMBOOHR,
            ats_id=ats_id,
            location=location,
            department=department,
            posted_at=None,
            fetched_at=datetime.now(UTC),
        )

    async def _enrich_from_detail_api(
        self, fetch: Fetcher, jobs: list[Job]
    ) -> None:
        """Hydrate each job from `/careers/{id}/detail` JSON.

        Best-effort: failures (timeout, 404, JSON shape change) leave the
        listing-derived fields intact rather than crashing the run.
        """
        sem = asyncio.Semaphore(MAX_CONCURRENCY)
        await asyncio.gather(*(self._enrich_one(fetch, sem, j) for j in jobs))

    async def _enrich_one(
        self, fetch: Fetcher, sem: asyncio.Semaphore, job: Job,
    ) -> None:
        url = DETAIL_TEMPLATE.format(slug=self.company_slug, id=job.ats_id)
        async with sem:
            try:
                response = await fetch.request(
                    "GET",
                    url,
                    headers={
                        "Accept": "application/json",
                        "X-Requested-With": "XMLHttpRequest",
                    },
                    handled=_DETAIL_HANDLED,
                )
            except ScraperError:
                return
        if response.status_code != 200:
            return
        try:
            payload = response.json()
        except ValueError:
            return
        opening = (payload.get("result") or {}).get("jobOpening") or {}
        if not isinstance(opening, dict) or not opening:
            return
        _apply_opening_to_job(job, opening)


def _job_opening(payload: Any) -> dict[str, Any] | None:
    result = payload.get("result") if isinstance(payload, dict) else None
    opening = result.get("jobOpening") if isinstance(result, dict) else None
    return opening if isinstance(opening, dict) else None


def _apply_experience(job: Job, opening: dict[str, Any]) -> None:
    """Keep the level the opening states ("Entry-level", "Experienced")."""
    experience = opening.get("minimumExperience")
    if isinstance(experience, str) and experience.strip():
        job.raw = {**(job.raw or {}), "minimumExperience": experience.strip()}


def _apply_opening_to_job(job: Job, opening: dict) -> None:
    """Hydrate ``job`` in place from a BambooHR ``jobOpening`` payload.

    Only fills fields that the listing pass left empty; canonical
    location from the detail page replaces the listing's terse
    "City, ST" snippet.
    """
    desc_html = opening.get("description")
    if isinstance(desc_html, str) and desc_html.strip():
        # ``description`` is HTML on BambooHR's side. Strip tags for
        # plain-text storage; cap at 25k chars to match the Job schema doc.
        job.description = job_text(desc_html)[:25_000] or None

    emp_label = opening.get("employmentStatusLabel")
    if isinstance(emp_label, str) and emp_label.strip():
        norm = emp_label.strip().lower()
        for needle, mapped in _EMPLOYMENT_TYPE_MAP.items():
            if needle in norm:
                job.employment_type = mapped  # type: ignore[assignment]
                break

    _apply_experience(job, opening)

    compensation = opening.get("compensation")
    if (
        isinstance(compensation, str)
        and compensation.strip()
        and not job.salary_summary
    ):
        job.salary_summary = compensation.strip()

    date_posted = opening.get("datePosted")
    if isinstance(date_posted, str) and date_posted and not job.posted_at:
        with contextlib.suppress(ValueError):
            job.posted_at = datetime.fromisoformat(date_posted)

    location = opening.get("location") or {}
    if isinstance(location, dict):
        parts = [
            str(location.get(k) or "").strip()
            for k in ("city", "state", "addressCountry")
            if location.get(k)
        ]
        canonical = ", ".join(p for p in parts if p)
        if canonical:
            # Listing only has "City, ST" — replace with full canonical.
            job.location = canonical

    # ``locationType``: "0" = on-site, "1" = remote, "2" = hybrid (the
    # office stays in ``location``). Hybrid stays None — neither purely
    # remote nor on-site.
    loc_type = opening.get("locationType")
    if loc_type is not None and job.is_remote is None:
        if str(loc_type).strip() in ("1", "true") or (
            isinstance(loc_type, str) and "remote" in loc_type.lower()
        ):
            job.is_remote = True
        elif str(loc_type).strip() == "0":
            job.is_remote = False


def _strip_tags(text: str) -> str:
    """Tiny HTML→text helper. We control the markup (BambooHR widgets), so
    we don't need a full parser — strip tags, decode entities, collapse
    whitespace."""
    text = _TAG_RE.sub(" ", text)
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def _collapse_ws(text: str) -> str:
    """JSON counterpart of ``_strip_tags`` for plain-text fields (position
    names, department labels): collapse whitespace only. No entity
    decoding — JSON text is already literal."""
    return re.sub(r"\s+", " ", text).strip()
