"""Factorial HR career portals (``https://{slug}.factorial.com`` / ``*.factorialhr.com``).

Every Factorial career portal exposes an XML sitemap at ``/sitemap.xml``
listing all live postings under ``/job_posting/{slug}-{id}``. Each posting page
renders the job title in ``<h1>``, structured metadata pills in sidebar ``<li>``
items, and the formatted body inside ``<div class="styledText">``. A pill's icon
says what it states, whatever the portal's language: the contract, the working
hours, the pay, the place (or "Hybrid (place)", or "Remote") or the team.
"""

from __future__ import annotations

import asyncio
import re
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, ClassVar
from urllib.parse import urljoin, urlsplit

import httpx
from pydantic import HttpUrl

from ats_scrapers.exceptions import (
    CompanyNotFoundError,
    DetailFetchError,
    PostingClosedError,
    ScraperError,
)
from ats_scrapers.models import ATSType, EmploymentType, Job, SalaryPeriod, WorkplaceType
from ats_scrapers.scrapers._conditional import conditional_get, response_validators
from ats_scrapers.scrapers._details import (
    detail_request,
    is_challenge,
    response_error,
    transport_error,
    with_known,
)
from ats_scrapers.scrapers._htmltree import collapse, parse_html
from ats_scrapers.scrapers._job_places import label_country
from ats_scrapers.scrapers._slug import require_host_label
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from ats_scrapers.fetch import Fetcher
    from ats_scrapers.scrapers._htmltree import Node

FACTORIAL_SUFFIXES = (
    ".factorial.com",
    ".factorial.co",
    ".factorial.es",
    ".factorial.fr",
    ".factorial.it",
    ".factorial.mx",
    ".factorialhr.com",
    ".factorialhr.com.br",
    ".factorialhr.es",
    ".factorialhr.de",
    ".factorialhr.fr",
    ".factorialhr.it",
    ".factorialhr.pt",
)
_RESERVED = frozenset({
    "www", "api", "app", "assets", "auth", "blog", "cdn", "demo", "dev",
    "docs", "help", "login", "mail", "sandbox", "staging", "status",
    "support", "test", "trust",
})
_POSTING_PATH_RE = re.compile(r"^/job_posting/[^/?#]*?-(\d+)/?$", re.IGNORECASE)
_DETAIL_CONCURRENCY = 2

_WORKPLACE_PATTERNS: list[tuple[re.Pattern[str], WorkplaceType, bool | None]] = [
    (re.compile(r"^(?:remote|remoto|t[eé]l[eé]travail|home[\s-]*office|100%\s*remoto)$", re.I), "remote", True),
    (re.compile(r"^(?:hybrid|h[ií]brido|hybride)$", re.I), "hybrid", None),
    (re.compile(r"^(?:on[\s-]*site|onsite|presencial|vor\s+ort|sur\s+site|in\s+office)$", re.I), "onsite", None),
]

_EMPLOYMENT_PATTERNS: list[tuple[re.Pattern[str], EmploymentType]] = [
    (re.compile(r"\b(?:intern(?:ship)?|pr[aá]cticas|praktikum|est[aá]gio|stage|beca)\b", re.I), "INTERN"),
    (re.compile(r"\b(?:temp(?:orary)?|temporal|befristet|saisonal|cdd)\b", re.I), "TEMPORARY"),
    (re.compile(r"\b(?:contract(?:or)?|freelance|aut[oô]nomo|pj)\b", re.I), "CONTRACT"),
    (re.compile(r"\b(?:part[\s-]*time|media\s+jornada|teilzeit|tempo\s+parcial|temps\s+partiel)\b", re.I), "PART_TIME"),
    (re.compile(r"\b(?:full[\s-]*time|tiempo\s+completo|jornada\s+completa|vollzeit|tempo\s+integral|temps\s+plein|permanent|indefinido|unbefristet|cdi)\b", re.I), "FULL_TIME"),
]

# The start of a pill's icon, which says what the pill states.
_PILL_ICONS = {
    "M10.21 1.43": "contract", "M8 0a8 8": "hours", "M15.239 5.063": "pay",
    "M16 4.678": "place", "M6.335 7.665": "team",
}
_CONTRACTS: list[tuple[re.Pattern[str], EmploymentType]] = [
    (re.compile(r"\b(?:intern(?:ship)?|pr[aàá]ctic\w*|praktik\w*|est[aá]gi\w*|stage|bec(?:a|ari[ao]?))\b", re.I), "INTERN"),
    (re.compile(r"\b(?:temp(?:orary)?|temporal|tempor[aá]rio|befristet|saisonal|cdd)\b", re.I), "TEMPORARY"),
    (re.compile(r"\b(?:contract(?:or)?|freelance\w*|aut[oóòô]nom[oe]?|selbst[aä]ndig|pj)\b", re.I), "CONTRACT"),
]
_PART_TIME = re.compile(r"\bpart|parcial|parziale|teilzeit|\bmedi[ao]\b", re.I)
_FULL_TIME = re.compile(r"\bfull|complet|integral|vollzeit|plein|pieno", re.I)
_MODE_AND_PLACE = re.compile(r"(?P<mode>[^()]+?)\s*(?:\((?P<place>.+)\))?")
_HYBRID = re.compile(r"h[iíy]bride?o?", re.I)
_REMOTE = re.compile(r"remot[eo]|teletrabajo|t[eé]l[eé]travail|teletreball|(?:a|à) dist[aà]ncia|home[\s-]*office", re.I)
_AMOUNT = r"\d{1,3}(?:[.,\s']\d{3})+(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,2})?"
_SIGN = r"(?:R\$|S/|MXN|€|£)?"
_PAY = re.compile(
    rf"{_SIGN}\s*(?P<low>{_AMOUNT})\s*{_SIGN}(?:\s*[-–]\s*{_SIGN}\s*(?P<high>{_AMOUNT})\s*{_SIGN})?\s+(?P<period>[^\d]+)")
_PAY_CURRENCIES = (("R$", "BRL"), ("S/", "PEN"), ("MXN", "MXN"), ("€", "EUR"), ("£", "GBP"))
_PAY_PERIODS: list[tuple[re.Pattern[str], SalaryPeriod]] = [
    (re.compile(r"\b(?:annual|anual|j[aä]hrlich|annuel|annuale)\b", re.I), "YEAR"),
    (re.compile(r"\b(?:monthly|mensual|mensal|monatlich|mensuel|mensile)\b", re.I), "MONTH"),
    (re.compile(r"\b(?:hourly|por hora|per hora|st[uü]ndlich|horaire)\b", re.I), "HOUR"),
]

_GENERIC_PILLS = frozenset({
    "permanent", "indefinido", "unbefristet", "cdi", "fixed-term", "fixed term",
    "full-time", "full time", "part-time", "part time", "remote", "remoto",
    "hybrid", "híbrido", "hibrido", "on-site", "onsite", "presencial",
    "temporary", "temporal", "internship", "intern", "contract", "freelance",
})


def parse_factorial_slug(value: str) -> str:
    """Extract and validate a Factorial career-portal slug from a bare slug or URL."""
    raw = value.strip()
    if "://" in raw:
        parsed = urlsplit(raw)
        host = (parsed.hostname or "").lower().rstrip(".")
        if parsed.scheme not in ("http", "https"):
            raise ScraperError(f"Invalid Factorial URL: {value!r}")
        matched = False
        for suffix in FACTORIAL_SUFFIXES:
            if host.endswith(suffix):
                prefix = host[: -len(suffix)]
                # Regional hosts like ``aebgroup.eu4.factorialhr.com`` carry the slug first.
                raw = prefix.split(".")[0]
                matched = True
                break
        if not matched:
            raise ScraperError(f"Invalid Factorial URL: {value!r}")
    slug = require_host_label(raw, provider="FactorialScraper").lower()
    if slug in _RESERVED:
        raise ScraperError(f"Factorial requires an employer-specific slug: {value!r}")
    return slug


def _is_factorial_host(host: str) -> bool:
    h = host.lower().rstrip(".")
    return any(h.endswith(suffix) for suffix in FACTORIAL_SUFFIXES)


def _parse_sitemap(xml_text: str) -> list[tuple[str, str, str | None]]:
    text = xml_text.lstrip("\ufeff").strip()
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", text, re.IGNORECASE):
        raise ScraperError("Factorial sitemap contains an unsupported XML declaration")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise ScraperError("Factorial returned malformed sitemap XML") from exc
    if root.tag.split("}", 1)[-1] != "urlset":
        raise ScraperError(f"Factorial returned unexpected sitemap root: {root.tag}")

    entries: list[tuple[str, str, str | None]] = []
    seen: set[str] = set()
    for url_el in root:
        if url_el.tag.split("}", 1)[-1] != "url":
            continue
        loc = ""
        lastmod: str | None = None
        for child in url_el:
            tag = child.tag.split("}", 1)[-1]
            if tag == "loc":
                loc = (child.text or "").strip()
            elif tag == "lastmod":
                lastmod = (child.text or "").strip() or None
        if not loc:
            continue
        parts = urlsplit(loc)
        match = _POSTING_PATH_RE.match(parts.path)
        if not match:
            continue
        if parts.scheme not in ("http", "https") or not _is_factorial_host(parts.hostname or ""):
            raise ScraperError(f"Factorial sitemap lists a posting on an unknown host: {loc!r}")
        ats_id = match.group(1)
        if ats_id in seen:
            continue
        seen.add(ats_id)
        entries.append((ats_id, f"https://{parts.hostname}{parts.path}", lastmod))
    return entries


def _has_icons(page: str) -> bool:
    return any(f'd="{start}' in page or f"d='{start}" in page for start in _PILL_ICONS)


def _pill_kind(pill: Node) -> str | None:
    icon = pill.find("path")
    drawn = icon.attrs.get("d", "") if icon else ""
    return next((kind for start, kind in _PILL_ICONS.items() if drawn.startswith(start)), None)


def _amount(text: str) -> float:
    """A figure as an ``_AMOUNT`` writes it: "22.000", "1,800", "1.789,50"."""
    whole, _, cents = re.sub(r"[.,](\d{1,2})$", r"|\1", text).partition("|")
    return float(f"{re.sub(r'[^0-9]', '', whole)}.{cents or 0}")


def _pay(pill: str) -> dict[str, Any]:
    """The pay a pill states: its text, and its figures when all of it is understood."""
    found = _PAY.fullmatch(pill)
    period = next((name for pattern, name in _PAY_PERIODS if found and pattern.fullmatch(found["period"])), None)
    currency = next((code for sign, code in _PAY_CURRENCIES if sign in pill), None)
    if not found or not period or not currency:
        return {"salary_summary": pill}
    low = _amount(found["low"])
    high = _amount(found["high"]) if found["high"] else low
    if not low or low > high:
        return {}  # "0 € - 1 €", left as the form gives it
    return {"salary_summary": pill, "salary_min": low, "salary_max": high,
            "salary_currency": currency, "salary_period": period}


#: What a page whose pills have known icons settles, also by leaving it out.
_STATED = frozenset({"location", "workplace_type", "is_remote", "employment_type", "department", "salary_summary"})


def _stated(pills: list[tuple[str | None, str]]) -> dict[str, Any]:
    """The job fields given by pills whose icon says what each one states, then by the others' words."""
    texts: dict[str, str] = {}
    for kind, text in pills:
        if kind:
            texts.setdefault(kind, text)
    fields: dict[str, Any] = {}
    contract, hours, place = texts.get("contract", ""), texts.get("hours", ""), texts.get("place")
    fields["employment_type"] = next((name for pattern, name in _CONTRACTS if pattern.search(contract)), None) or (
        "PART_TIME" if _PART_TIME.search(hours) else "FULL_TIME" if _FULL_TIME.search(hours) else None)
    if place and (found := _MODE_AND_PLACE.fullmatch(place)):
        mode = next(((kind, remote) for pattern, kind, remote in _WORKPLACE_PATTERNS if pattern.match(found["mode"])), None)
        if mode is None and _HYBRID.fullmatch(found["mode"]):
            mode = ("hybrid", None)
        if mode is None and _REMOTE.fullmatch(found["mode"]):
            mode = ("remote", True)
        if mode:
            fields["workplace_type"], fields["is_remote"] = mode
            place = found["place"]
    fields["location"] = place.strip() if place else None
    fields["department"] = texts.get("team")
    if pay := texts.get("pay"):
        fields.update(_pay(pay))
    known = {name for name, value in fields.items() if value is not None}
    left = tuple(name for name, kind in (("location", "place"), ("department", "team")) if kind not in texts)
    guessed = _guessed([text for kind, text in pills if not kind], left)
    return fields | {name: value for name, value in guessed.items() if name not in known}


def _guessed(pills: list[str], left: tuple[str, ...] = ("location", "department")) -> dict[str, Any]:
    """The job fields given by pills without a known icon, told apart by their words; those that are
    neither a contract nor a work mode are the ``left`` fields, in order."""
    fields: dict[str, Any] = {}
    others: list[str] = []
    for pill in pills:
        mode = next(((kind, remote) for pattern, kind, remote in _WORKPLACE_PATTERNS if pattern.match(pill)), None)
        employment = next((name for pattern, name in _EMPLOYMENT_PATTERNS if pattern.search(pill)), None)
        if mode:
            fields.setdefault("workplace_type", mode[0])
            if mode[1]:
                fields["is_remote"] = True
        elif employment:
            fields.setdefault("employment_type", employment)
        elif pill.lower() not in _GENERIC_PILLS:
            others.append(pill)
    return fields | dict(zip(left, others, strict=False))


def _is_closed_redirect(location: str) -> bool:
    if not location:
        return False
    parts = urlsplit(location.strip())
    path = parts.path.rstrip("/")
    return path == "" or parts.fragment == "jobs"


@ScraperRegistry.register(ATSType.FACTORIAL)
class FactorialScraper(BaseScraper):
    """Fetch open job postings for one Factorial HR employer portal."""

    ats = ATSType.FACTORIAL
    conditional_reads = True
    default_headers: ClassVar[dict[str, str]] = {
        "User-Agent": "Mozilla/5.0",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }

    def __init__(
        self,
        company_slug: str,
        *,
        company_name: str | None = None,
        timeout: float = 30.0,
        include_descriptions: bool = True,
        proxy: str | None = None,
        validators: dict[str, str] | None = None,
    ) -> None:
        slug = parse_factorial_slug(company_slug)
        super().__init__(
            slug,
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=proxy,
            validators=validators,
        )
        self.slug = slug
        self.company_name = " ".join((company_name or "").split()) or None
        self.sitemap_url = f"https://{slug}.factorial.com/sitemap.xml"

    async def afetch(self) -> list[Job]:
        async with self.make_fetcher(follow_redirects=True, missing_host_not_found=True) as fetch:
            response = await conditional_get(
                fetch, self.sitemap_url, self.validators, handled=frozenset({404, 410})
            )
            if response.status_code in (404, 410):
                raise CompanyNotFoundError(f"Factorial portal {self.slug!r} was not found")
            entries = _parse_sitemap(response.text)
            if not entries:
                self.validators = response_validators(response)
                return []

        results: list[Job | None] = [None] * len(entries)
        pending = iter(enumerate(entries))
        async with self.make_fetcher(follow_redirects=False) as fetch:

            async def _worker() -> None:
                for idx, entry in pending:
                    ats_id, url, lastmod = entry
                    results[idx] = await self._fetch_posting(fetch, ats_id, url, lastmod)

            workers = [
                asyncio.ensure_future(_worker())
                for _ in range(min(_DETAIL_CONCURRENCY, len(entries)))
            ]
            try:
                await asyncio.gather(*workers)
            finally:
                for task in workers:
                    task.cancel()
                await asyncio.gather(*workers, return_exceptions=True)

        self.validators = response_validators(response)
        return [job for job in results if job is not None]

    async def _fetch_posting(
        self,
        fetch: Fetcher,
        ats_id: str,
        url: str,
        lastmod: str | None,
    ) -> Job | None:
        response = await fetch.request("GET", url, handled=frozenset({301, 302, 303, 307, 308, 404, 410}))
        if response.status_code in (404, 410):
            return None
        if 300 <= response.status_code < 400:
            raw_loc = response.headers.get("location", "").strip()
            if not raw_loc:
                raise ScraperError(f"Factorial ({self.slug}) redirected {url} without a Location header")
            loc = urljoin(url, raw_loc)
            if _is_closed_redirect(loc):
                return None
            # Follow one same-platform canonical redirect (e.g. .factorialhr.com -> .factorial.com).
            target_parts = urlsplit(loc)
            if _is_factorial_host(target_parts.hostname or "") and _POSTING_PATH_RE.match(target_parts.path):
                response = await fetch.request("GET", loc, handled=frozenset({301, 302, 303, 307, 308, 404, 410}))
                if response.status_code in (404, 410):
                    return None
                if 300 <= response.status_code < 400:
                    inner_loc = response.headers.get("location", "").strip()
                    if inner_loc and _is_closed_redirect(urljoin(loc, inner_loc)):
                        return None
                    raise ScraperError(f"Factorial ({self.slug}) redirected {url} unexpectedly")
                url = loc
            else:
                raise ScraperError(f"Factorial ({self.slug}) redirected {url} unexpectedly to {loc!r}")

        return self._parse_posting_html(
            response.text,
            ats_id=ats_id,
            url=url,
            lastmod=lastmod,
            include_description=self.include_descriptions,
        )

    def get_description(self, job: Job) -> str | None:
        if job.description:
            return job.description
        try:
            detail = self.get_details(job)
        except (DetailFetchError, PostingClosedError, ScraperError):
            return None
        self._adopt_detail(job, detail)
        return detail.description

    def get_details(self, job: Job) -> Job:
        """Read one Factorial posting page once and return an enriched copy.

        Raises PostingClosedError on 404/410 or redirect to ``/#jobs``, and
        DetailFetchError on any other failure. One request, no retries.
        """
        url = str(job.url)
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not _is_factorial_host(parts.hostname or ""):
            raise DetailFetchError(
                f"Factorial job URL is not a Factorial host: {url}",
                status_code=None,
                url=url,
            )
        match = _POSTING_PATH_RE.match(parts.path)
        ats_id = job.ats_id or (match.group(1) if match else None)
        if not ats_id:
            raise DetailFetchError(
                f"Factorial job URL carries no posting id: {url}",
                status_code=None,
                url=url,
            )

        response = None
        try:
            response = detail_request(self, url, follow_redirects=False, preserve_status=True)
        except DetailFetchError:
            raise
        except (httpx.HTTPError, OSError) as exc:
            raise transport_error("Factorial", url, exc) from exc

        if response.status_code in (404, 410):
            raise PostingClosedError(f"Factorial posting {url} is closed")
        if 300 <= response.status_code < 400:
            loc = response.headers.get("location", "")
            if _is_closed_redirect(loc):
                raise PostingClosedError(f"Factorial posting {url} is closed")
            raise response_error("Factorial", url, response)
        if response.status_code != 200 or is_challenge(response):
            raise response_error("Factorial", url, response)

        try:
            parsed = self._parse_posting_html(
                response.text,
                ats_id=ats_id,
                url=url,
                lastmod=None,
                include_description=True,
            )
        except (AttributeError, TypeError, ValueError) as exc:
            raise response_error("Factorial", url, response, reason="a malformed posting") from exc
        if parsed is None:
            raise response_error("Factorial", url, response, reason="a page without a posting")
        if job.company:
            parsed.company = job.company
        return with_known(parsed, job, stated=_STATED if _has_icons(response.text) else ())

    def _parse_posting_html(
        self,
        page_html: str,
        *,
        ats_id: str,
        url: str,
        lastmod: str | None,
        include_description: bool,
    ) -> Job | None:
        tree = parse_html(page_html)

        title = ""
        description_text: str | None = None
        has_posting_marker = False
        kinds: list[tuple[str | None, str]] = []

        for node in tree.walk():
            if not title and node.tag == "h1":
                cand = collapse(node.text())
                if cand:
                    title = cand
            elif node.tag == "div" and "styledText" in node.classes:
                has_posting_marker = True
                if include_description and description_text is None:
                    description_text = node.lines()[:25_000] or None
            elif node.tag == "li" and "border-b" in node.classes and "py-4" in node.classes:
                has_posting_marker = True
                val = collapse(node.text())
                if val and (entry := (_pill_kind(node), val)) not in kinds:
                    kinds.append(entry)

        if not title or not has_posting_marker:
            return None

        pills = [text for _, text in kinds]
        fields = _stated(kinds) if any(kind for kind, _ in kinds) else _guessed(pills)

        raw: dict[str, Any] = {}
        if pills:
            raw["pills"] = pills
        if lastmod:
            raw["sitemap_lastmod"] = lastmod

        return Job(
            url=HttpUrl(url),
            title=title,
            company=self.company_name or self.slug,
            ats_type=ATSType.FACTORIAL,
            ats_id=ats_id,
            country_iso=label_country(fields.get("location")),
            description=description_text if include_description else None,
            fetched_at=datetime.now(UTC),
            raw=raw or None,
            **fields,
        )
