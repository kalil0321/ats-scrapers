"""Zoho Recruit career sites.

An employer on Zoho Recruit publishes a career site at
``https://{tenant}.zohorecruit.{tld}/jobs/{portal}`` (the portal is usually
``Careers``). The page carries every published job, with its text, in a
hidden ``<input id="jobs">`` and the employer in ``<input id="meta">``::

    GET /jobs/{portal}          -> all jobs of the portal
    GET /jobs/{portal}/{id}     -> the page of one job

Some portals list their jobs without the text and the opening date; the page
of each job has both. ``include_descriptions=False`` skips the job pages and
keeps what the list carries. A site can go on listing a job whose page says
it is no longer available: that job is closed.

A career site served on the employer's own domain is the same site: pass its
address (``https://careers.example.com/jobs/Careers``) instead of the
``zohorecruit`` one.
"""

from __future__ import annotations

import asyncio
import html
import ipaddress
import json
import logging
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from urllib.parse import urljoin, urlparse

from pydantic import HttpUrl

from ats_scrapers.exceptions import (
    CompanyNotFoundError,
    DetailFetchError,
    PostingClosedError,
    ScraperError,
)
from ats_scrapers.models import ATSType, EmploymentType, Job
from ats_scrapers.scrapers._details import (
    detail_request,
    response_error,
    transport_error,
    with_known,
)
from ats_scrapers.scrapers._engagement import engagement_from_label
from ats_scrapers.scrapers._htmltree import Node, parse_html
from ats_scrapers.scrapers._public_page import REDIRECTS
from ats_scrapers.scrapers._slug import require_http_url
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from typing import Any

    from ats_scrapers.fetch import Fetcher

logger = logging.getLogger(__name__)

DEFAULT_PORTAL = "Careers"
# A site on the employer's own domain is followed only within its host.
OWN_HOST_REDIRECTS = 5

_HOST_RE = re.compile(
    r"[a-z0-9][a-z0-9-]*\.zohorecruit\.(?:com|eu|in|jp|sa|ca|com\.au|com\.cn)"
)
# Zoho's own domains: a host on one is a tenant's (``_HOST_RE``) or none.
_ZOHO_DOMAIN_RE = re.compile(
    r"(?:.+\.)?zohorecruit\.(?:com|eu|in|jp|sa|ca|com\.au|com\.cn)"
)
_PORTAL_RE = re.compile(r"[A-Za-z0-9._~%-]+")
# Checked in order: "Temps plein" (full time, in French) must not read as
# temporary.
_EMPLOYMENT_TYPES: tuple[tuple[str, EmploymentType], ...] = (
    ("intern", "INTERN"),
    ("stage", "INTERN"),
    ("part", "PART_TIME"),
    ("teilzeit", "PART_TIME"),
    ("full", "FULL_TIME"),
    ("plein", "FULL_TIME"),
    ("completo", "FULL_TIME"),
    ("vollzeit", "FULL_TIME"),
    ("permanent", "FULL_TIME"),
    ("contract", "CONTRACT"),
    ("freelance", "CONTRACT"),
    ("temporar", "TEMPORARY"),
    ("temporaire", "TEMPORARY"),
    ("seasonal", "TEMPORARY"),
)
_JS_PARSE_RE = re.compile(r"JSON\.parse\('((?:[^'\\]|\\.)*)'\)")
_JS_ESCAPE_RE = re.compile(r"\\(x[0-9a-fA-F]{2}|u[0-9a-fA-F]{4}|.)", re.DOTALL)
_JS_SIMPLE_ESCAPES = {"n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f", "v": "\v", "0": "\0"}
DETAIL_CONCURRENCY = 4
# A career site page carries at most this many jobs, and no parameter reaches
# the others.
LIST_CAP = 750
_HTML_TAG_RE = re.compile(r"<[a-zA-Z/][^>]*>")
# Zoho leaves ``>`` unescaped inside attribute values: a tag ends at the
# first ``>`` outside quotes.
_INPUT_TAG_RE = re.compile(r"""<input\b(?:[^>"']|"[^"]*"|'[^']*')*>""")
_MISSING_PAGE_RE = re.compile(r"<title>\s*Page does not exist\s*</title>", re.IGNORECASE)
_HIDDEN_STYLE = re.compile(
    r"display\s*:\s*none|visibility\s*:\s*(?:hidden|collapse)|content-visibility\s*:\s*hidden",
    re.I,
)
_CONFLICT = re.compile(
    r"on[ -]hold|paused|temporar|try again|just a moment|captcha|challenge|"
    r"\bzoho(?: recruit)? is (?:currently )?(?:under|undergoing|performing) (?:scheduled )?maintenance\b|"
    r"verify (?:that )?you|checking your browser|access denied|apply|applications? (?:are )?open",
    re.I,
)
_MAINTENANCE_STATUS = re.compile(r"(?:scheduled )?maintenance (?:is )?(?:in progress|underway)[.!]?", re.I)
_CHALLENGE_WIDGET = re.compile(r"captcha|cf-turnstile|cf-chl-|challenge-form", re.I)
# The notice a job page shows in place of a closed job, in the languages of
# the sites, as ``_sorry_notice`` reads it.
_CLOSED_NOTICES = frozenset({
    "this job posting is no longer available.",
    "cette offre d'emploi n'est plus disponible.",
    "este anuncio de empleo ya no está disponible.",
    "a postagem desta vaga não está mais disponível.",
    "esta vaga de emprego já não está disponível.",
    "dieses jobangebot ist nicht mehr verfügbar.",
})


@ScraperRegistry.register(ATSType.ZOHO_RECRUIT)
class ZohoRecruitScraper(BaseScraper):
    """One Zoho Recruit career site.

    ``company_slug`` is the career site URL
    (``https://acme.zohorecruit.com/jobs/Careers``) or its host, in which
    case the default portal ``Careers`` is read. A site on the employer's own
    domain is given by its URL (``https://careers.example.com/jobs/Careers``).
    """

    ats = ATSType.ZOHO_RECRUIT

    def __init__(
        self,
        company_slug: str,
        *,
        timeout: float = 30.0,
        include_descriptions: bool = True,
        proxy: str | None = None,
        company_name: str | None = None,
    ) -> None:
        host, portal, self._own_host = _split_slug(company_slug)
        self.portal_url = f"https://{host}/jobs/{portal}"
        super().__init__(
            self.portal_url,
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=proxy,
        )
        self.company_name = (company_name or "").strip() or None

    async def afetch(self) -> list[Job]:
        async with self._fetcher() as fetch:
            page, listing_url = await _get_page(fetch, self.portal_url)
            postings = _hidden_json(page, "jobs")
            if not isinstance(postings, list):
                if _MISSING_PAGE_RE.search(page):
                    raise CompanyNotFoundError(
                        f"Zoho Recruit page {self.portal_url} does not exist"
                    )
                raise ScraperError(
                    f"Zoho Recruit page {self.portal_url} carries no list of jobs"
                )
            if len(postings) >= LIST_CAP:
                logger.warning(
                    "Zoho Recruit page %s lists %d jobs, the most a page carries; "
                    "the site may have more",
                    self.portal_url,
                    len(postings),
                )
            company = (
                self.company_name or _company_name(page) or _tenant(self.portal_url)
            )
            # Stored jobs may carry only their URL to identify the serving portal.
            served = urlparse(listing_url)
            portal_url = f"{served.scheme}://{served.netloc}{served.path.rstrip('/')}"
            jobs = [
                job
                for item in postings
                if isinstance(item, dict)
                and (job := self._parse_job(item, company, portal_url)) is not None
            ]
            if self.include_descriptions:
                jobs = await self._add_missing_descriptions(fetch, jobs)
        return jobs

    def get_details(self, job: Job) -> Job:
        """Read the posting's own URL once, without following redirects.

        Zoho's unavailable notice is board-relative. Another tenant can
        show it for a live id. It raises :class:`PostingClosedError`. Other
        failures raise :class:`DetailFetchError`.
        """
        url = str(job.url)
        response = None
        try:
            match = re.fullmatch(rf"{re.escape(self.portal_url)}/([1-9][0-9]*)(?:/[^/?#]+)?/?(?:[?#].*)?", url)
            if not match or job.ats_id not in (None, match[1]):
                raise DetailFetchError(
                    f"Zoho Recruit job URL does not name this posting on {self.portal_url}",
                    status_code=None,
                    url=url,
                )
            response = detail_request(self, url, follow_redirects=False, preserve_status=True)
            if response.status_code != 200:
                raise response_error("Zoho Recruit", url, response)
            page = response.text
            if "\ufffd" in page:
                raise response_error("Zoho Recruit", url, response, reason="an unreadable page")
            record = _job_page_record(page, single=True)
            if record is None and not _missing_page(page) and _visible_sorry_notice(page) in _CLOSED_NOTICES:
                raise PostingClosedError(f"Zoho Recruit job page {url} says the job is no longer available")
            if (
                record is None
                or str(record.get("id")) != match[1]
                or "error" in record
                or "errors" in record
                or ("Publish" in record and record["Publish"] is not True)
            ):
                raise response_error("Zoho Recruit", url, response, reason="a page without this posting")
            read = self._parse_job(record, self.company_name or job.company, self.portal_url)
            if read is None:
                raise response_error("Zoho Recruit", url, response, reason="no published posting")
            if isinstance(record.get("Remote_Job"), bool):
                read.is_remote = record["Remote_Job"]
            stated = {"employment_type", "engagement_type", "commitment"} if "Job_Type" in record else set()
            return with_known(read, job, stated=stated)
        except (PostingClosedError, DetailFetchError):
            raise
        except Exception as exc:
            if response is None:
                raise transport_error("Zoho Recruit", url, exc) from exc
            raise response_error("Zoho Recruit", url, response, reason="an unreadable response") from exc

    def get_description(self, job: Job) -> str | None:
        """The text of ``job`` from its page, which also gives ``job`` its
        opening date when the list had none."""
        if job.description:
            return job.description
        record = self._run_sync(self._job_record(str(job.url)))
        if not record:
            return None
        if job.posted_at is None:
            job.posted_at = _parse_date(record.get("Date_Opened"))
        return _description_text(record.get("Job_Description"))

    async def _job_record(self, url: str) -> dict[str, Any] | None:
        async with self._fetcher() as fetch:
            return await _read_job_page(fetch, url)

    def _fetcher(self) -> Fetcher:
        """A site on the employer's own domain is read without following
        redirects: ``_get_page`` follows those that stay on its host."""
        return self.make_fetcher(follow_redirects=False) if self._own_host else self.make_fetcher()

    async def _add_missing_descriptions(self, fetch: Fetcher, jobs: list[Job]) -> list[Job]:
        """Some portals list jobs without their text; it is on the job page.

        Returns the jobs whose page still exists.
        """
        semaphore = asyncio.Semaphore(DETAIL_CONCURRENCY)
        closed: set[str | None] = set()

        async def fill(job: Job) -> None:
            async with semaphore:
                try:
                    record = await _read_job_page(fetch, str(job.url))
                except (CompanyNotFoundError, PostingClosedError):
                    # Closed, though the list may still name it.
                    closed.add(job.ats_id)
                    return
                except ScraperError as exc:
                    # The job stays, without its text.
                    logger.warning("Zoho Recruit job %s could not be read: %s", job.url, exc)
                    return
            if not record:
                return
            if description := _description_text(record.get("Job_Description")):
                job.description = description
            if job.posted_at is None:
                job.posted_at = _parse_date(record.get("Date_Opened"))

        await asyncio.gather(*(fill(job) for job in jobs if not job.description))
        return [job for job in jobs if job.ats_id not in closed]

    @staticmethod
    def _parse_job(item: dict[str, Any], company: str, portal_url: str) -> Job | None:
        ats_id = str(item.get("id") or "").strip()
        title = _text(item.get("Posting_Title")) or _text(item.get("Job_Opening_Name"))
        if not ats_id or not title or item.get("Publish") is False:
            return None
        place = [
            part
            for key in ("City", "State", "Country")
            if (part := _text(item.get(key)))
        ]
        job_type = _text(item.get("Job_Type"))
        raw: dict[str, Any] = {}
        if industry := _text(item.get("Industry")):
            raw["industry"] = industry
        return Job(
            url=HttpUrl(f"{portal_url}/{ats_id}"),
            title=title,
            company=company,
            ats_type=ATSType.ZOHO_RECRUIT,
            ats_id=ats_id,
            location=", ".join(dict.fromkeys(place)) or None,
            is_remote=True if item.get("Remote_Job") is True else None,
            employment_type=_employment_type(job_type),
            engagement_type=engagement_from_label(job_type),
            commitment=job_type,
            description=_description_text(item.get("Job_Description")),
            posted_at=_parse_date(item.get("Date_Opened")),
            fetched_at=datetime.now(tz=UTC),
            raw=raw or None,
        )


def _split_slug(company_slug: str) -> tuple[str, str, bool]:
    """``(host, portal, on the employer's own domain)`` of a career site URL or host."""
    slug = company_slug.strip()
    parsed = urlparse(slug if "://" in slug else f"https://{slug}")
    host = (parsed.hostname or "").lower()
    own_host = bool("://" in slug and host and not _ZOHO_DOMAIN_RE.fullmatch(host))
    if own_host:
        # Refuses credentials and hosts that name internal targets.
        require_http_url(slug, provider="ZohoRecruitScraper")
        if _is_ip(host) or parsed.port not in (None, 443):
            raise ScraperError(
                f"ZohoRecruitScraper needs a host name on the default https port, got {company_slug!r}"
            )
    elif not _HOST_RE.fullmatch(host):
        raise ScraperError(
            "ZohoRecruitScraper needs a *.zohorecruit.* career site or the URL of "
            f"one on the employer's own domain, got {company_slug!r}"
        )
    segments = [part for part in parsed.path.split("/") if part]
    portal = DEFAULT_PORTAL
    if len(segments) >= 2 and segments[0].lower() == "jobs":
        portal = segments[1]
    if not _PORTAL_RE.fullmatch(portal):
        raise ScraperError(f"ZohoRecruitScraper got an unsafe portal name {portal!r}")
    return host, portal, own_host


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


async def _get_page(fetch: Fetcher, url: str) -> tuple[str, str]:
    """The page and its final URL. A fetcher built without following redirects gets
    those that stay on the host followed here; one to another host is a site
    that moved."""
    host = urlparse(url).hostname
    for _ in range(OWN_HOST_REDIRECTS + 1):
        response = await fetch.request("GET", url, handled=REDIRECTS)
        if response.status_code not in REDIRECTS:
            return response.text, response.url or url
        location = next((v for k, v in response.headers.items() if k.lower() == "location"), "")
        target = urljoin(url, location)
        parts = urlparse(target)
        if not location or parts.scheme != "https" or parts.hostname != host or parts.port not in (None, 443):
            raise CompanyNotFoundError(f"Zoho Recruit site {url} redirects to {target or 'nowhere'}")
        url = target
    raise ScraperError(f"Zoho Recruit site {url} redirects more than {OWN_HOST_REDIRECTS} times")


def _hidden_json(page: str, element_id: str) -> Any:
    """The JSON held by ``<input type="hidden" id="{element_id}">``, or ``None``."""
    for tag in _INPUT_TAG_RE.findall(page):
        if re.search(rf'\bid="{re.escape(element_id)}"', tag):
            value = re.search(r'\bvalue="([^"]*)"', tag)
            if not value:
                return None
            try:
                return json.loads(html.unescape(value.group(1)))
            except ValueError as exc:
                raise ScraperError(
                    f"Zoho Recruit page holds unreadable {element_id!r} data"
                ) from exc
    return None


async def _read_job_page(fetch: Fetcher, url: str) -> dict[str, Any] | None:
    """The job behind a job page; a page that is gone is not found, and one
    that says the job is no longer available is closed."""
    page, _ = await _get_page(fetch, url)
    record = _job_page_record(page)
    if record is not None:
        return record
    if _MISSING_PAGE_RE.search(page):
        raise CompanyNotFoundError(f"Zoho Recruit job page {url} does not exist")
    if (notice := _sorry_notice(page)) is not None:
        if notice in _CLOSED_NOTICES:
            raise PostingClosedError(f"Zoho Recruit job page {url} says the job is no longer available")
        # A notice not known to mean closed keeps the job.
        logger.warning("Zoho Recruit job page %s shows a notice: %r", url, notice)
    return None


def _sorry_notice(page: str) -> str | None:
    """Listing and description reads use the first apology heading regardless of CSS."""
    if "sorry-block" not in page:
        return None
    block = next(
        (node for node in parse_html(page).walk() if "sorry-block" in node.classes), None
    )
    notice = block.find("h4") if block is not None else None
    return _notice_text(notice) if notice is not None else None


def _notice_text(heading: Node) -> str:
    return " ".join(heading.text().replace("\u2019", "'").split()).casefold()


def _hidden(node: Node) -> bool:
    return (
        node.tag in {"script", "template", "noscript"}
        or (node.tag == "input" and node.attrs.get("type", "").lower() == "hidden")
        or (node.tag == "dialog" and "open" not in node.attrs)
        or "hidden" in node.attrs
        or "inert" in node.attrs
        or "hidden" in node.classes
        or "d-none" in node.classes
        or node.attrs.get("aria-hidden", "").strip().lower() == "true"
        or bool(_HIDDEN_STYLE.search(node.attrs.get("style", "")))
    )


def _missing_page(page: str) -> bool:
    if "page does not exist" not in page.lower():
        return False
    root = parse_html(page)
    for tag in ("html", "head"):
        root = next((n for n in root.children if isinstance(n, Node) and n.tag == tag), root)
        if _hidden(root):
            return False
    return any(
        isinstance(node, Node) and node.tag == "title" and not _hidden(node)
        and node.text().casefold() == "page does not exist"
        for node in root.children
    )


def _visible_sorry_notice(page: str) -> str | None:
    """Only get_details requires an unambiguous, visible apology page."""
    if "sorry-block" not in page:
        return None
    root = parse_html(page)
    blocks = []
    for node in root.walk():
        if _hidden(node):
            node.children.clear()
        elif node.tag == "style":
            # Without a CSS cascade, a rule hiding the notice is ambiguous.
            css = "".join(text for text in node.children if isinstance(text, str))
            if _HIDDEN_STYLE.search(css):
                return None
        elif node.tag == "title":
            if node.text().casefold().rstrip(".") == "just a moment":
                return None
            node.children.clear()
        elif (
            node.tag in {"form", "button", "iframe", "h1"}
            or node.attrs.get("property") == "og:url"
            or _CHALLENGE_WIDGET.search(node.attrs.get("id", ""))
            or _CHALLENGE_WIDGET.search(node.attrs.get("class", ""))
        ):
            return None
        elif "sorry-block" in node.classes:
            blocks.append(node)
    if len(blocks) != 1:
        return None
    block = blocks[0]
    headings = [node for node in block.walk() if node.tag == "h4"]
    if len(headings) != 1:
        return None
    notice = _notice_text(headings[0])
    if notice in _CLOSED_NOTICES:
        if head := root.find("head"):
            head.children.clear()
        text = root.text()
        if any(
            node.attrs.get("role") in {"alert", "status"} and _MAINTENANCE_STATUS.fullmatch(node.text())
            for node in block.walk()
        ):
            return None
        if text != block.text() or _CONFLICT.search(text):
            return None
    return notice


def _job_page_record(page: str, *, single: bool = False) -> dict[str, Any] | None:
    """The job a job page was rendered from, or ``None``.

    The page holds it as ``JSON.parse('[{...}]')``, a JavaScript string.
    """
    for literal in _JS_PARSE_RE.findall(page):
        if "Posting_Title" not in literal:
            continue
        try:
            records = json.loads(_JS_ESCAPE_RE.sub(_js_unescape, literal))
        except ValueError:
            continue
        if isinstance(records, list) and records and isinstance(records[0], dict):
            return records[0] if not single or len(records) == 1 else None
    return None


def _js_unescape(match: re.Match[str]) -> str:
    escape = match.group(1)
    if len(escape) > 1:
        return chr(int(escape[1:], 16))
    return _JS_SIMPLE_ESCAPES.get(escape, escape)


def _company_name(page: str) -> str | None:
    try:
        meta = _hidden_json(page, "meta")
    except ScraperError:
        return None
    org = meta.get("org_info") if isinstance(meta, dict) else None
    return _text(org.get("company_name")) if isinstance(org, dict) else None


def _tenant(portal_url: str) -> str:
    """The tenant label of a ``zohorecruit`` host; the host itself for one on
    the employer's own domain."""
    host = urlparse(portal_url).hostname or ""
    return host.split(".", 1)[0] if _HOST_RE.fullmatch(host) else host.removeprefix("www.")


def _text(value: object) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


def _description_text(value: object) -> str | None:
    """A job text as plain text; job pages hold it as HTML."""
    text = _text(value)
    if text and _HTML_TAG_RE.search(text):
        text = parse_html(text).lines().strip() or None
    return text[:25_000] if text else None


def _employment_type(job_type: str | None) -> EmploymentType | None:
    if not job_type:
        return None
    normalized = job_type.lower()
    return next((mapped for needle, mapped in _EMPLOYMENT_TYPES if needle in normalized), None)


def _parse_date(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
