"""Bizneo career sites.

A Bizneo ATS career site lists its open jobs at ``/jobs``, a page at a time
(``?page=N``), each card with its title, its place, how the work is
attended and at times its category. A job's page adds the description, the
employer (its title reads "{employer} | {job}") and, in a sidebar, the
place, the category, the department, the working day and the pay when the
site shows it. The page gives the day a job was published without its year,
so no posting date is read. The application form is linked, not read.
``include_descriptions=False`` reads the list alone.

A site is served on a ``bizneo.cloud`` host (``{site}.bizneo.cloud``) or on
the employer's own domain, which is given by its address
(``https://empleo.example.es``). An own domain is read over https on the
default port only, and its redirects are followed only within its host. A
site's cards may link jobs on a ``bizneo.cloud`` host, where they are read.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, ClassVar
from urllib.parse import SplitResult, urljoin, urlsplit

import httpx
from pydantic import HttpUrl

from ats_scrapers.exceptions import (
    CompanyNotFoundError,
    DetailFetchError,
    PostingClosedError,
    ScraperError,
)
from ats_scrapers.models import ATSType, EmploymentType, Job, WorkplaceType
from ats_scrapers.scrapers._details import (
    detail_request,
    response_error,
    transport_error,
    with_known,
)
from ats_scrapers.scrapers._htmltree import parse_html
from ats_scrapers.scrapers._posting_detail import fill_missing
from ats_scrapers.scrapers._public_page import REDIRECTS
from ats_scrapers.scrapers._slug import require_host_label, require_http_url
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from collections.abc import Coroutine, Iterable

    from ats_scrapers.fetch import Fetcher, FetchResponse
    from ats_scrapers.scrapers._htmltree import Node

logger = logging.getLogger(__name__)

PAGE_CONCURRENCY = 2
DETAIL_CONCURRENCY = 2
MAX_PAGES = 200
OWN_HOST_REDIRECTS = 5

_VENDOR_SUFFIX = ".bizneo.cloud"
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
# Bizneo's own hosts under bizneo.cloud, and its test environments. Same sets
# as ``resolve._BIZNEO_PLATFORM_LABELS`` and ``resolve._BIZNEO_TEST_ZONES``.
_PLATFORM_LABELS = frozenset({"www", "app", "ats", "ext", "api", "assets"})
_TEST_ZONES = frozenset({"staging", "stagingblue", "ats-dev", "career-demo", "career-demo2"})
# A job's slug is made from its title, with a UUID added when the title was taken.
_JOB_PATH = re.compile(r"^/jobs/([a-z0-9]+(?:-[a-z0-9]+)*)/?$")
_PAGE = re.compile(r"[?&]page=(\d{1,4})\b")
# An open application is listed like a job but offers none, and so are a
# test posting ("PRUEBA - Administrativo") and a call for volunteers. A title
# that is only an invitation ("Únete a nuestro equipo", "Trabaja con
# nosotros") is one too; it names a job when it goes on with "como ..." or
# "as ..." or a figure.
_OPEN_APPLICATION = re.compile(
    r"\bauto[-\s]?candidatur(?:as?|es?)\b|\bcandidaturas?\s+e?[sx]pont[aâá]ne[ao]s?\b|\bcandidature\s+spontan[ée]e\b"
    r"|\bcandidatura\s+libre\b|\boferta\s+espont[aá]nea\b|\bgeneral\s+application\b|\bcandidatos\s+referenciados\b"
    r"|\b(?:spontaneous|open|unsolicited|self)[- ](?:applications?|candidatures?)\b"
    r"|\binterested\s+in\s+working\s+with\s+us\b|\bbuscamos\s+(?:tu\s+)?talento\b|\btalent\s+(?:community|pool)\b"
    r"|\btalento\s+como\s+el\s+tuyo\b|\b(?:programa\s+de\s+referidos|referral\s+program)\b|\bbring\s+more\s+talent\b"
    r"|\b(?:banco|base)\s+(?:de\s+)?(?:talentos?|curr[ií]culos?)\b|\b(?:bolsa|borsa)\s+(?:de\s+)?(?:empleo|trabajo|talent|treball)\b"
    r"|^\W*(?:banco|base\s+de\s+datos)\s*[-–:]|^\W*\[talentos?\]|^\W*perfiles\b|^\W*evento\b|\bjornada\s+de\s+captaci[oó]n\b"
    r"|\bcadastre\s+seu\s+curr[ií]culo\b|^\W*(?:pruebas?|test|teste)(?:\s*[-–:|\]]|\W*$)|[-–(]\s*(?:prueba|teste?)\W*$"
    r"|^\W*of+ert[ae]\s+(?:di\s+|de\s+)?(?:prova|prueba|teste)\W*$"
    r"|^\W*(?:voluntariado|voluntariat|volunt[aá]rio|volunteer)|\bhaz\s+voluntariado\b|\benvia\s+el\s+teu\s+cv\b"
    r"|(?:\b(?:tu|su|your|seu|votre)|nostu)\s*(?:cv|curr[ií]cul(?:um|o)|resume|hoja de vida)\b|\benviar\s+cv\b"
    r"|\bapply\s+here\b|\bpost[uú]late\s+aqu[ií]\b|^\W*inscr[ií]bete\s+aqu[ií]\W*$|\bcandidati\s+come\s+impresa\b"
    r"|\bno\s+hay\s+match\b|\bd[eé]janos\s+conocerte\b|\bninguna\s+de\s+(?:nuestras|las)\b.*\b(?:ofertas|vacantes)\b"
    r"|\bno\s+(?:encuentras|ves|hay)\b.*\b(?:oferta|trabajo)|\b[úu]n[eé]te\s+a\s+nosotr[oa]s\W*$|\bgrow\s+with\s+us\b"
    r"|^(?!.*\s(?:como|as)\s)(?!.*\d\d)\W*(?:(?:(?:quieres|te\s+interesa)\s+)?trabaja(?:r)?\s+(?:con|en)\b"
    r"|[úu]n[eé]te|uneix-te|s[úu]mate|vols\s+treballar|treballa\s+amb\s+nosaltres|trabalhe\s+conosco|vem\s+trabalhar"
    r"|junte-se|queremos\s+conocerte|join\s+(?:us|our|(?:to\s+)?the\s+team)\b|work\s+with\s+us\b)",
    re.IGNORECASE,
)
# Marks Bizneo puts before some employers' names in a job page's title
# ("🌐CS: EnSuma", "🌐Neolith"): a symbol, then a "CS:" tag.
_NAME_MARKS = re.compile(r"^[^\w(]*(?:CS:\s*)?")
# The sidebar rows of a job page, by their icon: the labels are in the site's language.
_PLACE_ICON = "huge-location-01-stroke-rounded"
_PAY_ICON = "huge-coins-01-stroke-rounded"
_CATEGORY_ICON = "huge-folder-01-stroke-rounded"
_DEPARTMENT_ICON = "huge-departement-stroke-rounded"
_WORKDAY_ICON = "huge-clock-01-stroke-rounded"
_ATTENDANCE_ICON = "huge-laptop-stroke-rounded"
_WORKPLACE: dict[str, WorkplaceType] = {
    "presencial": "onsite",
    "on-site": "onsite",
    "on site": "onsite",
    "remoto": "remote",
    "remote": "remote",
    "teletrabajo": "remote",
    "híbrido": "hybrid",
    "hibrido": "hybrid",
    "hybrid": "hybrid",
}
_WORKDAY: dict[str, EmploymentType] = {
    "completa": "FULL_TIME",
    "jornada completa": "FULL_TIME",
    "tiempo completo": "FULL_TIME",
    "integral": "FULL_TIME",
    "full time": "FULL_TIME",
    "full-time": "FULL_TIME",
    "parcial": "PART_TIME",
    "media jornada": "PART_TIME",
    "jornada parcial": "PART_TIME",
    "tiempo parcial": "PART_TIME",
    "part time": "PART_TIME",
    "part-time": "PART_TIME",
}


@ScraperRegistry.register(ATSType.BIZNEO)
class BizneoScraper(BaseScraper):
    """Scrape one Bizneo career site.

    ``company_slug`` is the site's ``bizneo.cloud`` name (``acme`` for
    ``acme.bizneo.cloud``) or the address of the site
    (``https://empleo.example.es``).
    """

    ats = ATSType.BIZNEO

    default_headers: ClassVar[dict[str, str]] = {
        "User-Agent": "Mozilla/5.0",
        "Accept": "text/html,application/xhtml+xml",
    }

    def __init__(
        self,
        company_slug: str,
        *,
        company_name: str | None = None,
        timeout: float = 30.0,
        include_descriptions: bool = True,
        proxy: str | None = None,
    ) -> None:
        self.host = _site_host(company_slug)
        super().__init__(
            f"https://{self.host}",
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=proxy,
        )
        self.company_name = " ".join((company_name or "").split()) or None

    async def afetch(self) -> list[Job]:
        async with self._fetcher() as fetch:
            tree = parse_html(await self._page(fetch, 1))
            company = self.company_name or _site_name(tree) or self.host
            last = _last_page(tree)
            if last > MAX_PAGES:
                # A list cut short would pass for a complete one.
                raise ScraperError(f"Bizneo ({self.host}) lists more than {MAX_PAGES} pages of jobs")
            trees = [tree]
            if last > 1:
                semaphore = asyncio.Semaphore(PAGE_CONCURRENCY)

                async def read(number: int) -> str:
                    async with semaphore:
                        return await self._page(fetch, number)

                pages = await _together(read(number) for number in range(2, last + 1))
                trees += [parse_html(page) for page in pages]
            jobs: dict[str, Job] = {}
            cards = opened = 0
            for page in trees:
                for card in _cards(page):
                    cards += 1
                    job = self._job(card, company)
                    if job is not None and _OPEN_APPLICATION.search(job.title):
                        opened += 1
                    elif job is not None and job.ats_id is not None:
                        jobs.setdefault(job.ats_id, job)
            if cards and not jobs and cards > opened:
                raise ScraperError(f"Bizneo ({self.host}) lists {cards} jobs and none could be read")
            found = list(jobs.values())
            if self.include_descriptions:
                await fill_missing(found, lambda job: self._detail(fetch, job), DETAIL_CONCURRENCY)
        return found

    def get_description(self, job: Job) -> str | None:
        """Fill ``job`` from its page and return the description; ``None``
        when the page cannot be read or the job is closed."""
        if not job.description:

            async def run() -> None:
                async with self._fetcher() as fetch:
                    await self._detail(fetch, job)

            self._run_sync(run())
        return job.description

    def get_details(self, job: Job) -> Job:
        """Read ``job``'s page and return a filled copy; never mutates ``job``.

        Raises :class:`PostingClosedError` when the site answers its "page
        not found" for the job and :class:`DetailFetchError` on any other
        answer that is not the job. One request, no retry.
        """
        url = str(job.url)
        if _job_slug(url, self.host) is None:
            raise DetailFetchError(
                f"Bizneo job URL is not a job page of {self.host}: {url}", status_code=None, url=url,
            )
        try:
            response = detail_request(self, url, follow_redirects=False)
        except httpx.HTTPError as exc:
            raise transport_error("bizneo", url, exc) from exc
        if response.status_code in {404, 410} and _is_missing_page(response.text):
            raise PostingClosedError(f"Bizneo job {url} is gone")
        if response.status_code != 200:
            raise response_error("bizneo", url, response)
        # Read afresh, so that a moved place or changed pay keeps none of the
        # figures derived from the old one.
        read = Job(
            url=job.url, title=job.title, company=job.company, ats_type=self.ats, ats_id=job.ats_id,
            fetched_at=datetime.now(UTC),
        )
        if not _apply_page(read, parse_html(response.text)):
            raise response_error("bizneo", url, response, reason="a page without the job")
        return with_known(read, job)

    def _fetcher(self) -> Fetcher:
        # A host that no longer resolves is a site taken down.
        return self.make_fetcher(follow_redirects=False, missing_host_not_found=True)

    async def _page(self, fetch: Fetcher, number: int) -> str:
        url = f"https://{self.host}/jobs" + (f"?page={number}" if number > 1 else "")
        response = await _get(fetch, url, handled=frozenset({404}))
        if response.status_code == 404 and number == 1:
            raise CompanyNotFoundError(f"Bizneo has no job list at {self.host}")
        if response.status_code != 200 or 'id="job-board"' not in response.text:
            raise ScraperError(
                f"Bizneo ({self.host}) page {number} of the list is not a job list ({response.status_code})"
            )
        return response.text

    def _job(self, card: Node, company: str) -> Job | None:
        url = urljoin(f"https://{self.host}/jobs", card.attrs.get("href", "").strip())
        slug = _job_slug(url, self.host)
        title_node = next((n for n in card.walk() if "title" in n.classes), None)
        title = title_node.text() if title_node is not None else ""
        if slug is None or not title:
            return None
        host = (urlsplit(url).hostname or "").lower()
        category, places, attendance = _card_details(card)
        return Job(
            url=HttpUrl(f"https://{host}/jobs/{slug}"),
            title=title,
            company=company,
            ats_type=self.ats,
            # A group's site can list the jobs of its companies' sites: the
            # address of the job's page names it once.
            ats_id=f"{host}/{slug}",
            location="; ".join(places) or None,
            job_category=category,
            workplace_type=attendance,
            is_remote=None if attendance is None else attendance == "remote",
            fetched_at=datetime.now(UTC),
        )

    async def _detail(self, fetch: Fetcher, job: Job) -> None:
        """Fill ``job`` from its page; a page that cannot be read leaves it as listed."""
        if _job_slug(str(job.url), self.host) is None:
            logger.warning("Bizneo job URL %s is not a job page of %s", job.url, self.host)
            return
        try:
            response = await _get(fetch, str(job.url), handled=frozenset({404, 410}))
        except ScraperError as exc:
            logger.warning("Bizneo job page %s not read: %s", job.url, exc)
            return
        if response.status_code != 200 or not _apply_page(job, parse_html(response.text)):
            logger.warning("Bizneo job page %s has no job (HTTP %s)", job.url, response.status_code)


def _site_host(company_slug: str) -> str:
    """The host of a site given by its ``bizneo.cloud`` name or its address."""
    slug = company_slug.strip()
    if "://" not in slug:
        label = require_host_label(slug, provider="BizneoScraper").lower()
        if label in _PLATFORM_LABELS | _TEST_ZONES:
            raise ScraperError(f"BizneoScraper requires a site's own name, got {company_slug!r}")
        return f"{label}{_VENDOR_SUFFIX}"
    # Refuses credentials and hosts that name internal targets.
    require_http_url(slug, provider="BizneoScraper")
    parts = urlsplit(slug)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or _is_ip(host) or _port(parts) not in (None, 443):
        raise ScraperError(
            f"BizneoScraper needs an https address with a host name on the default port, got {company_slug!r}"
        )
    if host.endswith(_VENDOR_SUFFIX) and not _is_vendor_site(host):
        raise ScraperError(f"BizneoScraper requires a site's own host, got {company_slug!r}")
    return host


def _port(parts: SplitResult) -> int | None:
    """The address's port; -1 when it is not a valid one."""
    try:
        return parts.port
    except ValueError:
        return -1


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def _is_vendor_site(host: str) -> bool:
    """A career site's host under bizneo.cloud, not one of Bizneo's own."""
    if not host.endswith(_VENDOR_SUFFIX):
        return False
    labels = host.removesuffix(_VENDOR_SUFFIX).split(".")
    return (
        all(_LABEL.fullmatch(label) for label in labels)
        and labels[0] not in _PLATFORM_LABELS
        and labels[-1] not in _TEST_ZONES
    )


def _job_slug(url: str, site_host: str) -> str | None:
    """The slug of a job page on the site's host or on a ``bizneo.cloud`` site."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or _port(parts) not in (None, 443) or parts.username or parts.password:
        return None
    if host != site_host and not _is_vendor_site(host):
        return None
    match = _JOB_PATH.match(parts.path)
    return match.group(1) if match else None


async def _get(fetch: Fetcher, url: str, *, handled: frozenset[int]) -> FetchResponse:
    """``url``, following redirects that stay on its host; one to another
    host is a site that moved."""
    host = urlsplit(url).hostname
    for _ in range(OWN_HOST_REDIRECTS + 1):
        response = await fetch.request("GET", url, handled=handled | REDIRECTS)
        if response.status_code not in REDIRECTS:
            return response
        location = next((v for k, v in response.headers.items() if k.lower() == "location"), "")
        target = urljoin(url, location)
        parts = urlsplit(target)
        if not location or parts.scheme != "https" or parts.hostname != host or _port(parts) not in (None, 443):
            raise CompanyNotFoundError(f"Bizneo site {url} redirects to {target or 'nowhere'}")
        url = target
    raise ScraperError(f"Bizneo site {url} redirects more than {OWN_HOST_REDIRECTS} times")


def _is_missing_page(page: str) -> bool:
    """Bizneo's "page not found", which a site answers for a job it no longer shows."""
    title = parse_html(page).find("title")
    return title is not None and title.text().casefold() == "bizneo"


async def _together(reads: Iterable[Coroutine[Any, Any, str]]) -> list[str]:
    """Read pages side by side. One failure stops the others before the client closes."""
    tasks = [asyncio.ensure_future(read) for read in reads]
    try:
        return list(await asyncio.gather(*tasks))
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def _site_name(tree: Node) -> str | None:
    title = tree.find("title")
    name = title.text() if title is not None else ""
    return name if name and name.casefold() != "bizneo" else None


def _cards(tree: Node) -> list[Node]:
    board = next((n for n in tree.walk() if n.attrs.get("id") == "job-board"), None)
    if board is None:
        return []
    return [node for node in board.walk() if node.tag == "a" and "job-card" in node.classes]


def _last_page(tree: Node) -> int:
    """The highest page the list's pager links."""
    return max(
        (
            int(match.group(1))
            for pager in tree.walk() if pager.tag == "ul" and "pagination" in pager.classes
            for node in pager.walk()
            if node.tag == "a" and (match := _PAGE.search(node.attrs.get("href", "")))
        ),
        default=1,
    )


def _card_details(card: Node) -> tuple[str | None, list[str], WorkplaceType | None]:
    """A card's category, places and attendance, from its ``details`` line."""
    details = next((n for n in card.walk() if "details" in n.classes), None)
    category, places, attendance = None, [], None
    for span in details.children if details is not None else []:
        if isinstance(span, str) or span.tag != "span" or not (text := span.text()):
            continue
        if "aggregation" in span.classes:
            category = text
        elif text.casefold() in _WORKPLACE:
            attendance = _WORKPLACE[text.casefold()]
        else:
            places.append(text)
    return category, places, attendance


def _sidebar(tree: Node) -> dict[str, list[str]]:
    """The values of the job page's sidebar rows, by the icon of the row."""
    rows: dict[str, list[str]] = {}
    for row in tree.walk():
        if row.tag != "div" or "title" not in row.attrs:
            continue
        icon = next((n for n in row.walk() if n.tag == "i" and "huge-icon" in n.classes), None)
        values = [text for n in row.walk() if n.tag == "span" and (text := n.text())]
        if icon is None or not values:
            continue
        for name in icon.classes:
            if name.startswith("huge-") and name != "huge-icon":
                rows.setdefault(name, values)
    return rows


def _description(tree: Node) -> str:
    """The job's text: each block of the page's content under its heading."""
    content = next(
        (n for n in tree.walk() if n.tag == "div" and {"content", "flex-1"} <= set(n.classes)),
        None,
    )
    sections: list[str] = []
    heading = ""
    for node in content.walk() if content is not None else []:
        if node.tag == "p" and "font-bold" in node.classes:
            heading = node.text()
        elif node.tag == "div" and "general-content" in node.classes and (body := node.lines()):
            sections.append(f"{heading}\n{body}" if heading else body)
            heading = ""
    return "\n\n".join(sections)


def _apply_page(job: Job, tree: Node) -> bool:
    """Fill ``job`` from its page. False when the page does not show a job."""
    heading = next((n for n in tree.walk() if n.tag == "h1"), None)
    title = heading.text() if heading is not None else ""
    text = _description(tree)
    if not title or not text:
        return False
    job.title = title
    job.description = text[:25_000]
    page_title = tree.find("title")
    employer, _, rest = (page_title.text() if page_title is not None else "").partition(" | ")
    employer = _NAME_MARKS.sub("", employer).strip()
    if rest and employer and employer.casefold() != "bizneo":
        job.company = employer
    rows = _sidebar(tree)
    if places := rows.get(_PLACE_ICON):
        job.location = "; ".join(places)
    if pay := rows.get(_PAY_ICON):
        job.salary_summary = " ".join(pay)
    if category := rows.get(_CATEGORY_ICON):
        job.job_category = category[0]
    if department := rows.get(_DEPARTMENT_ICON):
        job.department = department[0]
    workday = {_WORKDAY.get(value.casefold()) for value in rows.get(_WORKDAY_ICON, [])} - {None}
    if len(workday) == 1:
        job.employment_type = workday.pop()
    attendance = {_WORKPLACE.get(value.casefold()) for value in rows.get(_ATTENDANCE_ICON, [])} - {None}
    if len(attendance) == 1:
        job.workplace_type = attendance.pop()
        job.is_remote = job.workplace_type == "remote"
    return True
