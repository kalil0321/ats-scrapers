"""Eploy career portals (``https://{tenant}.eploy.net``).

Every Eploy employer portal publishes an XML sitemap of live postings at
``/live-jobs.xml`` listing each vacancy page at ``/vacancies/{id}/{slug}.html``
with its ``<lastmod>`` timestamp. Each vacancy page carries standardized
``fcVacancyDetails_ITSFields`` metadata (location, salary, contract type,
department, closing date) and ``fcVacancyDetailsDescription_ITSFields``
descriptions.
"""

from __future__ import annotations

import asyncio
import html
import re
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, ClassVar
from urllib.parse import urlsplit

import httpx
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
    is_challenge,
    response_error,
    transport_error,
    with_known,
)
from ats_scrapers.scrapers._htmltree import Node, collapse, parse_html
from ats_scrapers.scrapers._job_places import label_country
from ats_scrapers.scrapers._slug import require_host_label
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from ats_scrapers.fetch import Fetcher

_RESERVED = frozenset({
    "www", "api", "app", "cdn", "demo", "dev", "help", "mail",
    "qa", "sandbox", "staging", "status", "support", "test", "training", "uat",
})
_VACANCY_PATH_RE = re.compile(r"^/vacancies/(\d+)(?:/[^?#]*)?$", re.IGNORECASE)
_CLOSED_LOCATION_RE = re.compile(r"(?:vacancy-not-found|filenotfound)", re.IGNORECASE)
_NOT_SPECIFIED = frozenset({"not specified", "n/a", "none", "-", "tbc", "tba"})
_REMOTE_RE = re.compile(r"\b(?:remote|home[\s-]*based|work\s+from\s+home)\b", re.IGNORECASE)
_DETAIL_CONCURRENCY = 4


def parse_eploy_tenant(value: str) -> str:
    """Extract and validate an Eploy subdomain tenant from a bare slug or URL."""
    raw = value.strip()
    if "://" in raw:
        parsed = urlsplit(raw)
        host = (parsed.hostname or "").lower().rstrip(".")
        if parsed.scheme not in ("http", "https") or not host.endswith(".eploy.net"):
            raise ScraperError(f"Invalid Eploy URL: {value!r}")
        raw = host[: -len(".eploy.net")]
    tenant = require_host_label(raw, provider="EployScraper").lower()
    if tenant in _RESERVED:
        raise ScraperError(f"Eploy requires an employer-specific tenant: {value!r}")
    return tenant


def _parse_iso_datetime(raw: str | None) -> datetime | None:
    text = (raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _parse_uk_date(raw: str | None) -> datetime | None:
    text = collapse(raw or "")
    if not text or text.lower() in _NOT_SPECIFIED:
        return None
    text = re.sub(r"^(?:posted\s+on|closing\s+date)\s*:?\s*", "", text, flags=re.IGNORECASE).strip()
    for fmt in ("%d %b %Y", "%d %B %Y", "%d/%m/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=UTC)
        except ValueError:
            continue
    return None


def _parse_employment_type(raw: str | None) -> EmploymentType | None:
    text = (raw or "").strip()
    if not text:
        return None
    if re.search(r"\bintern(?:ship)?\b", text, re.IGNORECASE):
        return "INTERN"
    if re.search(r"\b(?:temp(?:orary)?|casual|sessional|seasonal|bank)\b", text, re.IGNORECASE):
        return "TEMPORARY"
    if re.search(r"\b(?:fixed[\s-]*term|contract(?:or)?)\b", text, re.IGNORECASE):
        return "CONTRACT"
    if re.search(r"\bpart[\s-]*time\b", text, re.IGNORECASE):
        return "PART_TIME"
    if re.search(r"\b(?:full[\s-]*time|permanent)\b", text, re.IGNORECASE):
        return "FULL_TIME"
    return None


def _node_text_without_labels(node: Node, *, preserve_blocks: bool = False) -> str:
    if preserve_blocks:
        blocks: list[str] = []
        for child in node.children:
            if isinstance(child, str):
                txt = collapse(child)
                if txt:
                    blocks.append(txt)
                continue
            cls = (child.attrs.get("class") or "").lower().split()
            if "label" in cls or "its-u-visually-hidden" in cls or child.tag in ("script", "style"):
                continue
            txt = child.text().strip()
            if txt:
                blocks.append(txt)
        return "\n\n".join(blocks)

    parts: list[str] = []

    def _visit(cur: Node | str) -> None:
        if isinstance(cur, str):
            parts.append(cur)
            return
        cls = (cur.attrs.get("class") or "").lower().split()
        if "label" in cls or "its-u-visually-hidden" in cls:
            return
        if cur.tag in ("script", "style"):
            return
        for child in cur.children:
            _visit(child)

    _visit(node)
    return collapse("".join(parts))


def _extract_meta(tree: Node, prop: str) -> str | None:
    for node in tree.walk():
        if node.tag != "meta":
            continue
        if (node.attrs.get("property") or node.attrs.get("name") or "").lower() == prop:
            val = collapse(html.unescape(node.attrs.get("content") or ""))
            if val:
                return val
    return None


def _parse_sitemap(xml_text: str, tenant_host: str) -> list[tuple[str, str, datetime | None]]:
    text = xml_text.lstrip("\ufeff").strip()
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", text, re.IGNORECASE):
        raise ScraperError("Eploy sitemap contains an unsupported XML declaration")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise ScraperError(f"Eploy ({tenant_host}) returned malformed sitemap XML") from exc

    local_root = root.tag.split("}", 1)[-1]
    if local_root != "urlset":
        raise ScraperError(f"Eploy ({tenant_host}) returned unexpected sitemap root: {root.tag}")

    entries: list[tuple[str, str, datetime | None]] = []
    seen: set[str] = set()
    for url_el in root:
        if url_el.tag.split("}", 1)[-1] != "url":
            continue
        loc = ""
        lastmod: datetime | None = None
        for child in url_el:
            tag = child.tag.split("}", 1)[-1]
            if tag == "loc":
                loc = (child.text or "").strip()
            elif tag == "lastmod":
                lastmod = _parse_iso_datetime(child.text)
        if not loc:
            continue
        parts = urlsplit(loc)
        match = _VACANCY_PATH_RE.match(parts.path)
        if not match:
            continue
        ats_id = match.group(1)
        if ats_id in seen:
            continue
        seen.add(ats_id)
        portal_url = f"https://{tenant_host}{parts.path}"
        entries.append((ats_id, portal_url, lastmod))
    return entries


@ScraperRegistry.register(ATSType.EPLOY)
class EployScraper(BaseScraper):
    """Fetch open vacancies for one Eploy employer portal (``{tenant}.eploy.net``)."""

    ats = ATSType.EPLOY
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
    ) -> None:
        tenant = parse_eploy_tenant(company_slug)
        super().__init__(
            tenant,
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=proxy,
        )
        self.tenant = tenant
        self.host = f"{tenant}.eploy.net"
        self.company_name = " ".join((company_name or "").split()) or None
        self.sitemap_url = f"https://{self.host}/live-jobs.xml"

    async def afetch(self) -> list[Job]:
        async with self.make_fetcher(follow_redirects=False, missing_host_not_found=True) as fetch:
            response = await fetch.request("GET", self.sitemap_url, handled=frozenset({404, 410}))
            if response.status_code in (404, 410):
                raise CompanyNotFoundError(f"Eploy portal {self.host!r} was not found")
            if 300 <= response.status_code < 400:
                raise CompanyNotFoundError(f"Eploy portal {self.host!r} redirected away from live-jobs.xml")
            entries = _parse_sitemap(response.text, self.host)
            if not entries:
                return []

            sem = asyncio.Semaphore(_DETAIL_CONCURRENCY)
            results: list[Job | None] = [None] * len(entries)

            async def _load(idx: int, entry: tuple[str, str, datetime | None]) -> None:
                ats_id, url, lastmod = entry
                async with sem:
                    results[idx] = await self._fetch_posting(fetch, ats_id, url, lastmod)

            async with asyncio.TaskGroup() as tg:
                for idx, entry in enumerate(entries):
                    tg.create_task(_load(idx, entry))
        return [job for job in results if job is not None]

    async def _fetch_posting(
        self,
        fetch: Fetcher,
        ats_id: str,
        url: str,
        lastmod: datetime | None,
    ) -> Job | None:
        response = await fetch.request("GET", url, handled=frozenset({301, 302, 303, 307, 308, 404, 410}))
        if response.status_code in (404, 410):
            return None
        if 300 <= response.status_code < 400:
            loc = response.headers.get("location", "")
            if _CLOSED_LOCATION_RE.search(loc):
                return None
            return None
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
            return self.get_details(job).description
        except (DetailFetchError, PostingClosedError):
            return None

    def get_details(self, job: Job) -> Job:
        """Read the vacancy page once and return an enriched copy.

        Raises PostingClosedError on 404/410 or redirect to vacancy-not-found,
        and DetailFetchError on any other failure. One request, no retries.
        """
        url = self._portal_url(str(job.url))
        if url is None:
            raise DetailFetchError(
                f"Eploy job URL does not match portal {self.host}: {job.url}",
                status_code=None,
                url=str(job.url),
            )
        ats_id = job.ats_id or self._id_from_url(url)
        if not ats_id:
            raise DetailFetchError(
                f"Eploy job URL carries no vacancy id: {url}",
                status_code=None,
                url=url,
            )
        response = None
        try:
            response = detail_request(self, url, follow_redirects=False, preserve_status=True)
        except DetailFetchError:
            raise
        except (httpx.HTTPError, OSError) as exc:
            raise transport_error("Eploy", url, exc) from exc

        if response.status_code in (404, 410):
            raise PostingClosedError(f"Eploy posting {url} is closed")
        if 300 <= response.status_code < 400:
            loc = response.headers.get("location", "")
            if _CLOSED_LOCATION_RE.search(loc):
                raise PostingClosedError(f"Eploy posting {url} is closed")
            raise response_error("Eploy", url, response)
        if response.status_code != 200 or is_challenge(response):
            raise response_error("Eploy", url, response)

        parsed = self._parse_posting_html(
            response.text,
            ats_id=ats_id,
            url=url,
            lastmod=None,
            include_description=True,
        )
        if parsed is None:
            raise response_error("Eploy", url, response, reason="a page without a vacancy")
        if job.company:
            parsed.company = job.company
        return with_known(parsed, job)

    def _portal_url(self, raw_url: str) -> str | None:
        parts = urlsplit(raw_url.strip())
        if parts.scheme not in ("http", "https"):
            return None
        match = _VACANCY_PATH_RE.match(parts.path)
        if not match:
            return None
        host = (parts.hostname or "").lower()
        if host != self.host and host.endswith(".eploy.net"):
            return None
        return f"https://{self.host}{parts.path}"

    @staticmethod
    def _id_from_url(url: str) -> str | None:
        match = _VACANCY_PATH_RE.match(urlsplit(url).path)
        return match.group(1) if match else None

    def _parse_posting_html(
        self,
        page_html: str,
        *,
        ats_id: str,
        url: str,
        lastmod: datetime | None,
        include_description: bool,
    ) -> Job | None:
        tree = parse_html(page_html)

        title = ""
        has_vacancy_marker = False
        posted_label: str | None = None
        fields: dict[str, str] = {}
        description_parts: list[str] = []

        for node in tree.walk():
            nid = node.attrs.get("id", "")
            if nid.endswith("h1JobTitle"):
                has_vacancy_marker = True
                cand = collapse(node.text())
                if cand:
                    title = cand
            elif not title and node.tag == "h1":
                cand = collapse(node.text())
                if cand:
                    title = cand
            elif posted_label is None and nid.endswith("lblDatePosted"):
                has_vacancy_marker = True
                posted_label = collapse(node.text()) or None
            elif nid.endswith("fcVacancyDetails_ITSFields"):
                has_vacancy_marker = True
                for child in node.children:
                    if not isinstance(child, Node):
                        continue
                    cid = child.attrs.get("id", "")
                    if not cid.startswith(("div_VacV_", "li_VacV_")):
                        continue
                    key = cid.split("_VacV_", 1)[1]
                    if re.search(r"_\d+$", key):
                        continue
                    val = _node_text_without_labels(child)
                    if val and val.lower() not in _NOT_SPECIFIED:
                        fields[key] = val
            elif nid.endswith("fcVacancyDetailsDescription_ITSFields"):
                has_vacancy_marker = True
                if not include_description:
                    continue
                for child in node.children:
                    if not isinstance(child, Node):
                        continue
                    cid = child.attrs.get("id", "")
                    if cid.startswith(("div_VacV_", "li_VacV_")):
                        txt = _node_text_without_labels(child, preserve_blocks=True)
                        if txt and txt.lower() not in _NOT_SPECIFIED:
                            description_parts.append(txt)
                if not description_parts:
                    full_desc = node.text().strip()
                    if full_desc:
                        description_parts.append(full_desc)

        if not title or not has_vacancy_marker:
            return None

        site_name = _extract_meta(tree, "og:site_name")
        company = self.company_name or site_name or self.tenant

        location = fields.get("LocationID") or fields.get("Location") or None
        country_iso = label_country(location)
        is_remote = True if (location and _REMOTE_RE.search(location)) else None

        salary_summary = fields.get("DisplaySalary") or fields.get("Salary") or None
        vacancy_type = fields.get("VacancyTypeID") or fields.get("ContractTypeID") or None
        employment_type = _parse_employment_type(vacancy_type)

        department = (
            fields.get("ComCD_Name")
            or fields.get("DepartmentID")
            or fields.get("PositionID")
            or fields.get("IndustryID")
            or None
        )
        posted_at = _parse_uk_date(fields.get("DatePosted") or posted_label)
        deadline = _parse_uk_date(fields.get("AdvertisingEndDate") or fields.get("ClosingDate"))

        description: str | None = None
        if include_description and description_parts:
            description = "\n\n".join(description_parts)[:25_000]

        raw: dict[str, Any] = {}
        if vacancy_type:
            raw["vacancy_type"] = vacancy_type
        if fields.get("PositionID"):
            raw["position"] = fields["PositionID"]
        if fields.get("IndustryID"):
            raw["industry"] = fields["IndustryID"]
        if lastmod:
            raw["sitemap_lastmod"] = lastmod.isoformat()

        return Job(
            url=HttpUrl(url),
            title=title,
            company=company,
            ats_type=ATSType.EPLOY,
            ats_id=ats_id,
            location=location,
            country_iso=country_iso,
            is_remote=is_remote,
            salary_summary=salary_summary,
            employment_type=employment_type,
            department=department,
            description=description,
            posted_at=posted_at,
            application_deadline=deadline,
            fetched_at=datetime.now(UTC),
            raw=raw or None,
        )
