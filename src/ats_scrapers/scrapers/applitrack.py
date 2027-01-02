"""Frontline AppliTrack public job-posting scraper.

AppliTrack hosts credential-free employer portals at:

    https://www.applitrack.com/{tenant}/onlineapp/

The all-postings endpoint returns JavaScript containing server-rendered job
markup, including full descriptions. This scraper parses the inert string
content directly and never executes the JavaScript.

Some postings keep their text in attached documents, which the site serves
as PDFs. Such a posting's description is read from them (with pypdf, from
the ``scrapers`` extra), after the short text the listing shows for it
unless that only points to the attachments. A scanned document, one that is
not the posting's own (a handbook, a salary schedule) and one that reads as
no prose give no text. ``include_descriptions=False`` reads no attachment
and keeps the texts the listing carries; :meth:`get_description` then reads
the attachments of one posting, and raises :class:`ScraperError` when one of
them cannot be downloaded.
"""

from __future__ import annotations

import asyncio
import re
import tempfile
from datetime import UTC, datetime
from itertools import chain
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar
from urllib.parse import quote, urlparse

from ats_scrapers.exceptions import DetailFetchError, PostingClosedError, ScraperError
from ats_scrapers.models import ATSType, EmploymentType, Job
from ats_scrapers.scrapers._bs4 import bs4_soup, text_lines
from ats_scrapers.scrapers._details import (
    detail_request,
    response_error,
    transport_error,
    with_known,
)
from ats_scrapers.scrapers._htmltree import Node, parse_html
from ats_scrapers.scrapers._pdf_text import MAX_PDF_BYTES, pdf_text
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from ats_scrapers.fetch import Fetcher

_HOST_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.applitrack\.com$",
    re.IGNORECASE,
)
_TENANT_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$",
    re.IGNORECASE,
)
_POSTING_RE = re.compile(
    r"<ul class=\\?['\"]postingsList\\?['\"] "
    r"id=\\?['\"]p(?P<job>\d+)_(?P<district>[^\\'\"\s>]*)",
    re.IGNORECASE,
)
_ADVERTISED_RE = re.compile(
    r"Viewing All Types(?:&nbsp;|\s)*\(<b>([\d,]+)</b>\s+openings?\)",
    re.IGNORECASE,
)
_CONFLICT_RE = re.compile(
    r"\b(?:maintenance|temporar(?:y|ily)|unavailable|on[- ]hold|paused|suspended"
    r"|try again|access denied|blocked|challenge|captcha|verify (?:that )?you"
    r"|error|apply (?:now|online)|accepting applications|job\s*id|date posted"
    r"|position type|job description|viewing all types|\d+ openings?)\b",
    re.IGNORECASE,
)
_HIDDEN_STYLE = re.compile(r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\b", re.I)
_TITLE_RE = re.compile(
    r"<td id=\\?['\"]wrapword\\?['\"][^>]*>(.*?)</td>",
    re.IGNORECASE | re.DOTALL,
)
_BOARD_RE = re.compile(
    r"found at (.*?)\. The position is",
    re.IGNORECASE | re.DOTALL,
)
_COMPENSATION_RE = re.compile(
    r"Salary Range:</td>.*?Full/Part-Time:</td>.*?"
    r"Work Days/Year:</td>.*?</tr><tr>"
    r"<td><span[^>]*>(?P<salary>.*?)</span></td>"
    r"<td><span[^>]*>(?P<commitment>.*?)</span></td>"
    r"<td><span[^>]*>(?P<work_days>.*?)</span></td>",
    re.IGNORECASE | re.DOTALL,
)
_DOCUMENT_BOUNDARY_RE = re.compile(
    r"'\);\s*document\.write\('",
    re.IGNORECASE,
)
# The listing defines its page-break function once, between two of its
# document.write calls, wherever its output was flushed: inside a posting's
# text too.
_PAGE_BREAK_SCRIPT_RE = re.compile(
    r"(?<='\);)\s*function setUpPageBreaks\(\)\{.*?\}\s*var h = 0\s*"
    r"setTimeout\(\"setUpPageBreaks\(\)\",\s*\d+\)\s*;?\s*(?=document\.write\(')",
    re.DOTALL,
)
# Read the detail script from left to right. Only a literal write produces
# markup. Consume strings and comments in the site's boilerplate as units so
# a fake end of the setup code inside either cannot expose another write.
_JS_COMMENT = r"(?>//[^\r\n\u2028\u2029]*|/\*.*?\*/)"
_JS_STRING = r"""(?:'(?:[^'\\]++|\\.)*'|"(?:[^"\\]++|\\.)*")"""
_JS_SETUP_TOKEN = rf"""(?:{_JS_COMMENT}|{_JS_STRING}|[^'"/`}}]++)"""
_DETAIL_STATEMENT_RE = re.compile(
    rf"""
      \s++ | {_JS_COMMENT}
    | document\.write\('(?P<markup>(?:[^'\\]++|\\.)*)'\);
    | var\s+addthis_config\s*=\s*\{{ {_JS_SETUP_TOKEN}* \}}\s*;?
    | function\s+setUpPageBreaks\(\)\{{ (?:{_JS_SETUP_TOKEN}|\}})*? \}}
      \s*var\s+h\s*=\s*0\s*setTimeout\("setUpPageBreaks\(\)",\s*\d+\)\s*;?
    | var\s+VacanciesAreOnThisPage\s*=\s*(?:true|false)\s*;?
    | setTimeout\('AppliTrackInit\(\)',\s*\d+\)\s*;?
    | var\s+gaJsHost\s*=\s*(?:{_JS_STRING}|[^'"/`;<]++)+;
    | document\.write\(unescape\((?:{_JS_STRING}|\s++|\+|gaJsHost)+\)\);
    | try\s*\{{\s*var\s+pageTracker\b (?:{_JS_STRING}|[^'"/`{{}}]++)* \}}\s*catch\s*\(err\)\s*\{{\s*\}}
    """,
    re.VERBOSE | re.DOTALL,
)
_JS_FUNCTION_RE = re.compile(r"function\s+[\w$]+\s*\([^()]*\)\s*\{")
_JS_BODY_TOKEN_RE = re.compile(rf"""{_JS_COMMENT}|{_JS_STRING}|[^'"`/{{}}]++|[/{{}}]""", re.DOTALL)
_UNICODE_SURROGATE_PAIR_RE = re.compile(
    r"\\u([dD][89aAbB][0-9a-fA-F]{2})"
    r"\\u([dD][c-fC-F][0-9a-fA-F]{2})"
)
_UNICODE_ESCAPE_RE = re.compile(r"\\u([0-9a-fA-F]{4})")
_HEX_ESCAPE_RE = re.compile(r"\\x([0-9a-fA-F]{2})")
_SPACE_RE = re.compile(r"[ \t\f\v]+")
_EMPTY_MARKERS = (
    "&nbsp;(no results)",
    "We currently do not have any vacant positions",
)
_REGION_BY_COUNTRY = {
    "CA": "North America",
    "US": "North America",
}
# The posting's own text when the listing shows it without a toggle, after
# an optional ``Description:`` label.
_LISTING_TEXT_RE = re.compile(
    r"<span>&nbsp&nbsp</span>(?:<span class=\\?['\"]label\\?['\"][^>]*>[^<]*</span>"
    r"(?:<br\s*/?>)?(?:&nbsp;)*)?(.*?)<br\s*/?><img[^>]+clear\.gif",
    re.IGNORECASE | re.DOTALL,
)
_ATTACHMENTS_RE = re.compile(
    r"AppliTrackJobPostingAttachments\\?['\"]>(.*?)</div>",
    re.IGNORECASE | re.DOTALL,
)
_LINK_RE = re.compile(
    r"<a\b[^>]*?\bhref=\\?['\"]([^'\"\\]+)\\?['\"][^>]*>(.*?)</a>",
    re.IGNORECASE | re.DOTALL,
)
# Consortium boards link a member's files under ``[database server].member``,
# which the site answers with a 500; the member's own path serves them.
_ATTACHMENT_PATH_RE = re.compile(
    r"/(?:\[[a-z0-9.-]+\]\.)?(?P<tenant>[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)"
    r"/onlineapp/(?P<page>\d?BrowseFile\.aspx)",
    re.IGNORECASE,
)
_ATTACHMENT_ID_RE = re.compile(r"id=(\d{1,12})")
_FILE_EXTENSION_RE = re.compile(r"\.(?:pdf|docx?|rtf|txt|odt)$", re.IGNORECASE)
# Documents a posting attaches besides its own text.
_NOT_THE_POSTING_RE = re.compile(
    r"\b(?:handbooks?|benefits?|salary|salaries|pay\s*scales?|schedules?|calendars?"
    r"|fingerprint\w*|background|guides?|articles?|contracts?|agreements?|polic(?:y|ies)"
    r"|rate\s*sheets?|insurance|forms?|checklists?|brochures?|maps?|directions"
    r"|instructions|applications?)\b",
    re.IGNORECASE,
)
# A file named as the posting's own; the others beside it are extras (a
# poster, a benefits summary).
_THE_POSTING_RE = re.compile(
    r"\b(?:job\s*descriptions?|jd|postings?|vacanc(?:y|ies))\b",
    re.IGNORECASE,
)
# Read even when the role in its name is an excluded word ("Benefits
# Coordinator Job Description").
_JOB_DESCRIPTION_RE = re.compile(r"\b(?:job\s*descriptions?|jd)\b", re.IGNORECASE)
# A short sentence of the listing's text that sends the reader to the files
# ("See attached job description"). One asking applicants to attach a
# document is kept.
_POINTER_RE = re.compile(r"\battach(?:ed|ments?)\b", re.IGNORECASE)
_POINTER_SENDS_RE = re.compile(
    r"\b(?:see|view|click|refer|review|read|open|download|find|descriptions?"
    r"|details|information|duties|postings?)\b",
    re.IGNORECASE,
)
_POINTER_MAX_CHARS = 150
_SENTENCE_BREAK_RE = re.compile(r"(?<=[.!?])\s+")
# Attachments read for one posting, in the listing's order.
MAX_ATTACHMENTS = 3
# Postings whose attachments are read at once during a listing.
ATTACHMENT_CONCURRENCY = 4
# Attachment texts one scraper remembers: a district often attaches the same
# file to many postings.
_REMEMBERED_TEXTS = 512
_GONE = frozenset({404, 410})


def _undeclared_encoding(content: bytes) -> str:
    """AppliTrack answers in Windows-1252 and names no charset."""
    try:
        content.decode("utf-8")
    except UnicodeDecodeError:
        return "windows-1252"
    return "utf-8"


@ScraperRegistry.register(ATSType.APPLITRACK)
class AppliTrackScraper(BaseScraper):
    """Scrape one public Frontline AppliTrack tenant."""

    ats = ATSType.APPLITRACK
    keeps_detail_connections = True
    default_headers: ClassVar[dict[str, str]] = {
        "Accept": "text/javascript,text/html;q=0.9,*/*;q=0.1",
        "User-Agent": "Mozilla/5.0",
    }

    def __init__(
        self,
        company_slug: str,
        *,
        timeout: float = 120.0,
        include_descriptions: bool = True,
        proxy: str | None = None,
        company_name: str | None = None,
        country_iso: str | None = None,
        connect_timeout: float = 15.0,
        max_fetch_seconds: float | None = None,
    ) -> None:
        """``max_fetch_seconds`` bounds the whole listing read, retries
        included: a board whose server trickles its answer fails instead of
        holding a caller for an hour. ``None`` or ``0``, the default, sets no
        bound, as for Workday."""
        super().__init__(
            company_slug,
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=proxy,
        )
        self.host, self.tenant = _normalize_tenant(company_slug)
        self.company_slug = (
            f"https://{self.host}/{self.tenant}/onlineapp"
        )
        self.company_name = _string(company_name)
        self.country_iso = _country_iso(country_iso)
        self.connect_timeout = connect_timeout
        self.max_fetch_seconds = max_fetch_seconds
        self.listing_url = (
            f"{self.company_slug}/JobPostings/Output.asp?all=1"
        )
        # Text of each attachment read, ``None`` for one without text.
        self._attachment_texts: dict[str, str | None] = {}

    async def afetch(self) -> list[Job]:
        async with self._fetcher() as fetch:
            read = fetch.get_text(self.listing_url)
            if not self.max_fetch_seconds:
                payload = await read
            else:
                try:
                    payload = await asyncio.wait_for(read, self.max_fetch_seconds)
                except TimeoutError as exc:
                    raise ScraperError(
                        f"AppliTrack ({self.tenant}): listing not read within "
                        f"max_fetch_seconds={self.max_fetch_seconds:g}"
                    ) from exc
            jobs = self._parse_payload(payload)
            if self.include_descriptions:
                await self._describe_from_attachments(fetch, jobs)
        return jobs

    def get_details(self, job: Job) -> Job:
        """Read one posting and return a filled copy. One request, no retry.

        An empty result is board-relative. Check the listed board before
        acting on :class:`PostingClosedError`. Consortium searches can show
        the same empty result for live jobs and remain ambiguous.
        """
        url = ""
        response = None
        try:
            url = str(job.url)
            job_id, district_id = self._posting_reference(job)
            # On a consortium board the display parameters hide even listed postings.
            url = url.replace("/view.asp?", "/Output.asp?")
            if district_id:
                url = url.partition("&")[0]
            response = detail_request(
                self,
                url,
                follow_redirects=False,
                connect_timeout=min(self.connect_timeout, self.timeout),
                preserve_status=True,
            )
            if (
                response.status_code != 200
                or response.headers.get("cf-mitigated", "").lower() == "challenge"
            ):
                raise response_error("AppliTrack", url, response)
            if response.charset_encoding is None:
                response.encoding = _undeclared_encoding(response.content)
            read = self._page_posting(response.text, job_id, district_id)
            if read is None:
                raise PostingClosedError(f"AppliTrack has no result for posting {url}")
            return _with_listing_fields(read, job)
        except (DetailFetchError, PostingClosedError):
            raise
        except Exception as exc:
            if response is None:
                raise transport_error("AppliTrack", url, exc) from exc
            raise response_error("AppliTrack", url, response, reason="an unreadable response") from exc

    def _page_posting(self, page: str, job_id: str, district_id: str) -> Job | None:
        page = _detail_markup(page)
        matches = list(_POSTING_RE.finditer(page))
        if not matches:
            if not district_id and _empty_posting(page):
                return None
            raise ScraperError("a page without this posting")
        visible = _visible_html(page)
        blocks = [
            node for node in visible.walk()
            if node.tag == "ul" and "postingsList" in node.classes
        ]
        if (
            len(blocks) != len(matches)
            or any(node.tag == "td" and node.text() == "(no results)" for node in visible.walk())
            or any(m.groups() != (job_id, district_id) for m in matches)
            or any(
                not any(td.attrs.get("id") == "wrapword" and td.text() for td in block.walk())
                for block in blocks
            )
        ):
            raise ScraperError("a page without this posting")
        return self._parse_postings(page, matches)[0]

    def _posting_reference(self, job: Job) -> tuple[str, str]:
        url = str(job.url)
        match = re.fullmatch(
            re.escape(self.company_slug)
            + r"/JobPostings/view\.asp\?AppliTrackJobId=([1-9][0-9]*)(?:_([1-9][0-9]*))?"
            + r"&AppliTrackLayoutMode=detail&AppliTrackViewPosting=1",
            url,
        )
        job_id, district_id = match.groups("") if match else ("", "")
        if (
            not job_id
            or job.ats_id != f"{district_id or self.tenant}:{job_id}"
            or (job.apply_url is not None and str(job.apply_url) != url)
            or (job.raw or {}).get("source_tenant") not in (None, self.tenant)
            or (job.raw or {}).get("district_id") not in (None, district_id)
        ):
            raise DetailFetchError(
                f"AppliTrack job URL is not a posting of {self.tenant}: {url}",
                status_code=None,
                url=url,
            )
        return job_id, district_id

    def get_description(self, job: Job) -> str | None:
        if job.description:
            return job.description
        if not _stored_attachments(job.raw):
            return None

        async def run() -> str | None:
            async with self._fetcher() as fetch:
                return _composed(
                    _stored_listing_text(job.raw),
                    [
                        (name, await self._attachment_text(fetch, url))
                        for name, url in _posting_files(job.raw)
                    ],
                )

        return self._run_sync(run())

    def _fetcher(self) -> Fetcher:
        # A connection opens in well under a second when the site is up.
        return self.make_fetcher(
            connect_timeout=min(self.connect_timeout, self.timeout),
            default_encoding=_undeclared_encoding,
        )

    async def _describe_from_attachments(
        self, fetch: Fetcher, jobs: list[Job]
    ) -> None:
        """Fill the postings whose text is in attachments, each file read
        once; a posting with a file that cannot be read stays without."""
        waiting = [
            job for job in jobs
            if not job.description and _stored_attachments(job.raw)
        ]
        urls = iter(dict.fromkeys(
            url for job in waiting for _, url in _posting_files(job.raw)
        ))
        texts: dict[str, str | None] = {}

        async def reader() -> None:
            for url in urls:
                try:
                    texts[url] = await self._attachment_text(fetch, url)
                except ScraperError:
                    continue

        await asyncio.gather(
            *(reader() for _ in range(ATTACHMENT_CONCURRENCY))
        )
        for job in waiting:
            files = _posting_files(job.raw)
            if all(url in texts for _, url in files):
                job.description = _composed(
                    _stored_listing_text(job.raw),
                    [(name, texts[url]) for name, url in files],
                )

    async def _attachment_text(self, fetch: Fetcher, url: str) -> str | None:
        if url in self._attachment_texts:
            return self._attachment_texts[url]
        with tempfile.TemporaryDirectory(prefix="applitrack-") as folder:
            path = Path(folder) / "attachment"
            response = await fetch.request("GET", url, handled=_GONE, into=path)
            if (
                response.status_code in _GONE
                or path.stat().st_size > MAX_PDF_BYTES
            ):
                text = None
            else:
                # The site answers a file it cannot find with an HTML page,
                # which gives no text.
                data = path.read_bytes()
                text = await asyncio.to_thread(pdf_text, data)
        if len(self._attachment_texts) >= _REMEMBERED_TEXTS:
            self._attachment_texts.clear()
        self._attachment_texts[url] = text
        return text

    def _parse_payload(self, payload: str) -> list[Job]:
        payload = _PAGE_BREAK_SCRIPT_RE.sub("", payload)
        if "AppliTrackOutput" not in payload:
            raise ScraperError(
                f"AppliTrack ({self.tenant}) response omitted "
                "AppliTrackOutput"
            )
        advertised_match = _ADVERTISED_RE.search(payload)
        advertised = (
            int(advertised_match.group(1).replace(",", ""))
            if advertised_match
            else None
        )
        matches = list(_POSTING_RE.finditer(payload))
        if not matches:
            if advertised:
                raise ScraperError(
                    f"AppliTrack ({self.tenant}) advertised {advertised} "
                    "openings but exposed 0 posting blocks"
                )
            if advertised == 0 or any(
                marker in payload for marker in _EMPTY_MARKERS
            ):
                return []
            raise ScraperError(
                f"AppliTrack ({self.tenant}) response contained no "
                "recognized postings or empty-board marker"
            )
        if advertised is None:
            raise ScraperError(
                f"AppliTrack ({self.tenant}) response omitted its "
                "advertised opening count"
            )
        if advertised != len(matches):
            raise ScraperError(
                f"AppliTrack ({self.tenant}) advertised {advertised} "
                f"openings but exposed {len(matches)} posting blocks"
            )
        return self._parse_postings(payload, matches)

    def _parse_postings(self, payload: str, matches: list[re.Match[str]]) -> list[Job]:
        jobs_by_id: dict[str, Job] = {}
        for index, match in enumerate(matches):
            end = (
                matches[index + 1].start()
                if index + 1 < len(matches)
                else len(payload)
            )
            job = self._parse_block(
                payload[match.start():end],
                match.group("job"),
                match.group("district"),
            )
            ats_id = job.ats_id or ""
            existing = jobs_by_id.get(ats_id)
            if existing is not None:
                jobs_by_id[ats_id] = _merge_duplicate_job(
                    existing,
                    job,
                    self.tenant,
                )
                continue
            jobs_by_id[ats_id] = job
        return list(jobs_by_id.values())

    def _parse_block(
        self,
        block: str,
        job_id: str,
        district_id: str,
    ) -> Job:
        title_match = _TITLE_RE.search(block)
        title = (
            _clean_fragment(title_match.group(1))
            if title_match
            else None
        )
        if title is None:
            raise ScraperError(
                f"AppliTrack ({self.tenant}) posting {job_id} "
                "omitted its title"
            )
        district = _field(block, "District")
        board_match = _BOARD_RE.search(block)
        board = (
            _clean_fragment(board_match.group(1))
            if board_match
            else None
        )
        company = (
            district
            or board
            or self.company_name
            or self.tenant
        )
        position_type = _field(block, "Position Type")
        location = _field(block, "Location")
        posted = _field(block, "Date Posted")
        salary_summary, commitment, work_days = _compensation(block)
        employment_type = _employment_type(commitment)
        posting_code = (
            f"{job_id}_{district_id}" if district_id else job_id
        )
        ats_id = (
            f"{district_id}:{job_id}"
            if district_id
            else f"{self.tenant}:{job_id}"
        )
        job_url = (
            f"{self.company_slug}/JobPostings/view.asp?"
            f"AppliTrackJobId={quote(posting_code, safe='')}"
            "&AppliTrackLayoutMode=detail"
            "&AppliTrackViewPosting=1"
        )
        description = _description(block, job_id, district_id)
        attachments: list[dict[str, str]] = []
        listing_text = None
        if description is None:
            listing_text = _listing_text(block)
            attachments = [
                {"name": name, "url": url} for name, url in _attachments(block)
            ]
            if not attachments:
                description, listing_text = listing_text, None
        raw = {
            key: value
            for key, value in {
                "source_tenant": self.tenant,
                "district_id": district_id or None,
                "position_type": position_type,
                "date_available": _field(block, "Date Available"),
                "closing_date": _field(block, "Closing Date"),
                "work_days_per_year": work_days,
                "attachments": attachments or None,
                "listing_text": listing_text,
            }.items()
            if value not in (None, "")
        }
        return Job(
            url=job_url,
            title=title,
            company=company,
            ats_type=ATSType.APPLITRACK,
            ats_id=ats_id,
            location=location,
            country_iso=self.country_iso,
            region=_REGION_BY_COUNTRY.get(self.country_iso or ""),
            salary_summary=salary_summary,
            employment_type=employment_type,
            department=position_type,
            description=description[:25_000] if description else None,
            posted_at=_parse_date(posted),
            fetched_at=datetime.now(UTC),
            apply_url=job_url,
            commitment=commitment,
            raw=raw or None,
        )


def _with_listing_fields(read: Job, job: Job) -> Job:
    """Keep listing data only while the fields it depends on still agree."""
    stale: set[str] = set()
    if read.title != job.title:
        stale.update(("is_remote", "workplace_type"))
    if read.commitment is not None and read.commitment != job.commitment:
        stale.add("employment_type")
    if read.salary_summary is None:
        stale.add("salary_summary")
    if (
        _stored_attachments(read.raw) != _stored_attachments(job.raw)
        or _stored_listing_text(read.raw) != _stored_listing_text(job.raw)
    ):
        stale.add("description")
    return with_known(read, job, stated=stale)


def _visible_html(page: str) -> Node:
    """Check visible posting and search markers separately from collapsible descriptions."""
    root = parse_html(_unescape_markup(page))
    for node in chain((root,), root.walk()):
        node.children = [
            child for child in node.children
            if isinstance(child, str) or not (
                child.tag in {"script", "style", "template", "noscript"}
                or "hidden" in child.attrs
                or child.attrs.get("aria-hidden", "").strip().lower() == "true"
                or _HIDDEN_STYLE.search(child.attrs.get("style", ""))
            )
        ]
    return root


def _function_end(page: str, pos: int) -> int | None:
    """Where the function declared at ``pos`` ends, ``None`` without one."""
    declared = _JS_FUNCTION_RE.match(page, pos)
    if not declared:
        return None
    pos, depth = declared.end(), 1
    while depth:
        token = _JS_BODY_TOKEN_RE.match(page, pos)
        if not token:
            return None
        depth += {"{": 1, "}": -1}.get(token.group(), 0)
        pos = token.end()
    return pos


def _detail_markup(page: str) -> str:
    """Collect only the output of AppliTrack's top-level document.write calls."""
    parts: list[str] = []
    pos = 0
    while pos < len(page):
        statement = _DETAIL_STATEMENT_RE.match(page, pos)
        if not statement:
            if end := _function_end(page, pos):
                pos = end
                continue
            raise ScraperError("unexpected AppliTrack detail script")
        if (markup := statement.group("markup")) is not None:
            parts.append(markup)
        pos = statement.end()
    return "".join(parts)


def _empty_posting(markup: str) -> bool:
    if "LastMultiJobOutput" in markup or "UpdatingMultiJobBoard:" in markup:
        return False
    tree = _visible_html(markup)
    if _CONFLICT_RE.search(tree.text()) or any(
        "postingsList" in node.classes or node.attrs.get("id") == "wrapword"
        or "applitrackjobid=" in node.attrs.get("href", "").lower()
        or (node.tag in {"button", "input"} and "apply" in node.attrs.get("value", "").lower())
        for node in tree.walk()
    ):
        return False
    output = next((n for n in tree.walk() if n.attrs.get("id") == "AppliTrackOutput"), None)
    form = output.find("form") if output else None
    return (
        form is not None and form.attrs.get("id") == "AppliTrackSearchForm"
        and any(n.tag == "td" and n.text() == "(no results)" for n in form.walk())
        and any(
            n.tag == "div" and n.attrs.get("id") == "AppliTrackListContent" and not n.children
            for n in form.walk()
        )
    )


def _normalize_tenant(value: str) -> tuple[str, str]:
    cleaned = value.strip()
    if not cleaned:
        raise ScraperError("AppliTrackScraper requires a tenant or URL")
    if "://" not in cleaned:
        tenant = cleaned.casefold()
        if not _TENANT_RE.fullmatch(tenant):
            raise ScraperError(
                f"AppliTrackScraper rejected invalid tenant: {value!r}"
            )
        return "www.applitrack.com", tenant
    try:
        parsed = urlparse(cleaned)
    except ValueError as error:
        raise ScraperError(
            f"AppliTrackScraper rejected untrusted URL: {value!r}"
        ) from error
    if (
        parsed.scheme != "https"
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ScraperError(
            f"AppliTrackScraper rejected untrusted URL: {value!r}"
        )
    try:
        if parsed.port is not None:
            raise ScraperError(
                f"AppliTrackScraper rejected untrusted URL: {value!r}"
            )
    except ValueError as error:
        raise ScraperError(
            f"AppliTrackScraper rejected untrusted URL: {value!r}"
        ) from error
    host = (parsed.hostname or "").casefold()
    if host == "applitrack.com":
        host = "www.applitrack.com"
    if not _HOST_RE.fullmatch(host):
        raise ScraperError(
            f"AppliTrackScraper rejected untrusted URL: {value!r}"
        )
    segments = [
        segment for segment in parsed.path.split("/") if segment
    ]
    if (
        len(segments) < 2
        or segments[1].casefold() != "onlineapp"
        or not _TENANT_RE.fullmatch(segments[0])
    ):
        raise ScraperError(
            f"AppliTrackScraper rejected untrusted URL: {value!r}"
        )
    return host, segments[0].casefold()


def _merge_duplicate_job(
    existing: Job,
    duplicate: Job,
    tenant: str,
) -> Job:
    excluded = {"fetched_at", "department", "raw"}
    if (
        existing.model_dump(exclude=excluded)
        != duplicate.model_dump(exclude=excluded)
    ):
        raise ScraperError(
            f"AppliTrack ({tenant}) returned conflicting duplicate "
            f"posting ID {existing.ats_id}"
        )

    existing_raw = dict(existing.raw or {})
    duplicate_raw = dict(duplicate.raw or {})
    existing_position = existing_raw.pop("position_type", None)
    duplicate_position = duplicate_raw.pop("position_type", None)
    existing_positions = existing_raw.pop("position_types", [])
    duplicate_positions = duplicate_raw.pop("position_types", [])
    if existing_raw != duplicate_raw:
        raise ScraperError(
            f"AppliTrack ({tenant}) returned conflicting duplicate "
            f"posting metadata for ID {existing.ats_id}"
        )

    positions = list(
        dict.fromkeys(
            value
            for value in (
                existing_position,
                *existing_positions,
                duplicate_position,
                *duplicate_positions,
            )
            if value
        )
    )
    merged_raw = existing_raw
    if positions:
        merged_raw["position_type"] = positions[0]
    if len(positions) > 1:
        merged_raw["position_types"] = positions
    return existing.model_copy(
        update={
            "department": positions[0] if positions else None,
            "raw": merged_raw or None,
        }
    )


def _field(block: str, label: str) -> str | None:
    match = re.search(
        rf"{re.escape(label)}:\s*</span><br\s*/?>.*?"
        r"<span[^>]*>(.*?)</span>",
        block,
        re.IGNORECASE | re.DOTALL,
    )
    return _clean_fragment(match.group(1)) if match else None


def _description(
    block: str,
    job_id: str,
    district_id: str,
) -> str | None:
    marker = re.escape(f"DescriptionText{job_id}_{district_id}")
    match = re.search(
        rf"id=\\?['\"]{marker}\\?['\"][^>]*>(.*?)"
        r"<br\s*/?><img[^>]+clear\.gif",
        block,
        re.IGNORECASE | re.DOTALL,
    )
    return _clean_fragment(match.group(1)) if match else None


def _listing_text(block: str) -> str | None:
    match = _LISTING_TEXT_RE.search(block)
    if match is None or any(
        marker in match.group(1)
        for marker in ("AppliTrackJobPostingAttachments", "DescriptionText")
    ):
        return None
    return _clean_fragment(match.group(1))


def _attachments(block: str) -> list[tuple[str, str]]:
    """The name and address of each file the posting attaches."""
    section = _ATTACHMENTS_RE.search(_DOCUMENT_BOUNDARY_RE.sub("", block))
    if section is None:
        return []
    found: list[tuple[str, str]] = []
    for href, label in _LINK_RE.findall(section.group(1)):
        url = _attachment_url(href)
        if url is not None and all(url != seen for _, seen in found):
            name = _FILE_EXTENSION_RE.sub("", _clean_fragment(label) or "").strip()
            found.append((name or "Attachment", url))
    return found


def _attachment_url(href: str) -> str | None:
    """The address a file is served from, for a link to a file of an
    AppliTrack board; ``None`` for any other link."""
    try:
        parsed = urlparse(href.strip())
        port = parsed.port
    except ValueError:
        return None
    host = (parsed.hostname or "").casefold()
    path = _ATTACHMENT_PATH_RE.fullmatch(parsed.path)
    file_id = _ATTACHMENT_ID_RE.fullmatch(parsed.query)
    if (
        parsed.scheme != "https"
        or parsed.username
        or parsed.password
        or port is not None
        or not _HOST_RE.fullmatch(host)
        or path is None
        or file_id is None
    ):
        return None
    tenant = path.group("tenant").casefold()
    return (
        f"https://{host}/{tenant}/onlineapp/{path.group('page')}"
        f"?id={file_id.group(1)}"
    )


def _stored_attachments(raw: dict[str, Any] | None) -> list[tuple[str, str]]:
    """The attachments a job's ``raw`` lists, each address checked again."""
    stored = (raw or {}).get("attachments")
    if not isinstance(stored, list):
        return []
    found: list[tuple[str, str]] = []
    for item in stored:
        if not isinstance(item, dict):
            continue
        url = _attachment_url(str(item.get("url") or ""))
        if url is not None:
            found.append((str(item.get("name") or "Attachment"), url))
    return found


def _posting_files(raw: dict[str, Any] | None) -> list[tuple[str, str]]:
    """The attachments read for a posting: the first of those that are not
    documents besides the posting's own, only those named as the posting's
    own when some are."""
    files = [
        (name, url) for name, url in _stored_attachments(raw)
        if _JOB_DESCRIPTION_RE.search(name) or not _NOT_THE_POSTING_RE.search(name)
    ]
    own = [file for file in files if _THE_POSTING_RE.search(file[0])]
    return (own or files)[:MAX_ATTACHMENTS]


def _stored_listing_text(raw: dict[str, Any] | None) -> str | None:
    text = (raw or {}).get("listing_text")
    return text if isinstance(text, str) else None


def _composed(
    listing_text: str | None, files: list[tuple[str, str | None]]
) -> str | None:
    """A posting's description: the listing's text, then the text of each
    file (under its name when there are several)."""
    texts: list[tuple[str, str]] = []
    for name, text in files:
        if text and all(text != kept for _, kept in texts):
            texts.append((name, text))
    parts = [_without_pointers(listing_text)]
    if len(texts) == 1:
        parts.append(texts[0][1])
    else:
        parts.extend(f"{name}\n{text}" for name, text in texts)
    description = "\n\n".join(part for part in parts if part)
    return description[:25_000] or None


def _without_pointers(text: str | None) -> str | None:
    """``text`` without its sentences that send the reader to the attachments."""
    if not text:
        return None
    kept = []
    for line in text.splitlines():
        sentences = _SENTENCE_BREAK_RE.split(line)
        rest = [sentence for sentence in sentences if not _is_pointer(sentence)]
        if len(rest) == len(sentences):
            kept.append(line)
        elif rest:
            kept.append(" ".join(rest))
    return "\n".join(kept).strip() or None


def _is_pointer(sentence: str) -> bool:
    return (
        len(sentence) <= _POINTER_MAX_CHARS
        and _POINTER_RE.search(sentence) is not None
        and _POINTER_SENDS_RE.search(sentence) is not None
    )


def _compensation(
    block: str,
) -> tuple[str | None, str | None, str | None]:
    match = _COMPENSATION_RE.search(block)
    if match is None:
        return None, None, None
    return (
        _clean_fragment(match.group("salary")),
        _clean_fragment(match.group("commitment")),
        _clean_fragment(match.group("work_days")),
    )


def _unescape_markup(value: str) -> str:
    value = _DOCUMENT_BOUNDARY_RE.sub("", value)
    value = _UNICODE_SURROGATE_PAIR_RE.sub(
        lambda match: chr(
            0x10000
            + ((int(match.group(1), 16) - 0xD800) << 10)
            + (int(match.group(2), 16) - 0xDC00)
        ),
        value,
    )
    value = _UNICODE_ESCAPE_RE.sub(
        lambda match: (
            "\N{REPLACEMENT CHARACTER}"
            if 0xD800 <= int(match.group(1), 16) <= 0xDFFF
            else chr(int(match.group(1), 16))
        ),
        value,
    )
    value = _HEX_ESCAPE_RE.sub(
        lambda match: chr(int(match.group(1), 16)),
        value,
    )
    return (
        value.replace("\\'", "'")
        .replace('\\"', '"')
        .replace("\\/", "/")
        .replace("\\r", "\n")
        .replace("\\n", "\n")
        .replace("\\t", " ")
        .replace("\\\\", "\\")
    )


def _clean_fragment(value: str | None) -> str | None:
    if not value:
        return None
    value = _unescape_markup(value)
    # The parser decodes entities itself. Decoding them first would turn
    # escaped text such as ``&lt;hr@example.org&gt;`` into a tag, which the
    # parser then drops.
    text = text_lines(bs4_soup(value, scraper="AppliTrack"))
    text = "\n".join(
        _SPACE_RE.sub(" ", line).strip()
        for line in text.splitlines()
        if line.strip()
    )
    return text or None


def _parse_date(value: str | None) -> datetime | None:
    if value is None:
        return None
    try:
        return datetime.strptime(value, "%m/%d/%Y").replace(tzinfo=UTC)
    except ValueError:
        return None


def _employment_type(value: str | None) -> EmploymentType | None:
    normalized = (value or "").casefold()
    has_time = "time" in normalized
    has_part = "part" in normalized
    has_full = "full" in normalized
    if has_time and has_part and has_full:
        return None
    if has_time and has_part:
        return "PART_TIME"
    if has_time and has_full:
        return "FULL_TIME"
    return None


def _country_iso(value: str | None) -> str | None:
    cleaned = _string(value)
    if cleaned is None:
        return None
    candidate = cleaned.upper()
    if not re.fullmatch(r"[A-Z]{2}", candidate):
        raise ScraperError(
            f"AppliTrackScraper rejected invalid country code: {value!r}"
        )
    return candidate


def _string(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return cleaned or None
