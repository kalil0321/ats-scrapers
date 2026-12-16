"""Emply career sites.

An employer on Emply has a career site on ``{tenant}.career.emply.com``. Its
job list page loads the published jobs, with their texts, from the site's own
list call, a page at a time::

    POST https://{tenant}.career.emply.com/api/integration/vacancy/get-page

``company_slug`` is the tenant (``molslinjen``), the site's host or an address
on it. The site's robots.txt is read first, and the list is not requested
when it closes the call. Pages are read one after another. Open applications
(talent pools) are left out. A job's facts, its contact person among them,
are never read: its title, text, department, place and dates come from the
job itself. ``include_descriptions=False`` leaves the texts out.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, ClassVar, cast
from urllib.parse import urlsplit

from pydantic import HttpUrl, ValidationError

from ats_scrapers.exceptions import CompanyNotFoundError, ScraperError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers._posting_detail import body_text
from ats_scrapers.scrapers._public_page import REDIRECTS
from ats_scrapers.scrapers._robots import read_site
from ats_scrapers.scrapers._slug import require_host_label, require_http_url
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from ats_scrapers.fetch import Fetcher

HOST_SUFFIX = ".career.emply.com"
LIST_PATH = "/api/integration/vacancy/get-page"
PAGE_SIZE = 50
# A list longer than this is cut short somewhere; reading on would not end.
MAX_PAGES = 40

_SHORT_ID = re.compile(r"[a-z0-9]{4,16}")
_URL_SLUG = re.compile(r"[a-z0-9-]{1,200}")
_LANGUAGE = re.compile(r"([a-z]{2})(?:-[A-Z]{2})?")


@ScraperRegistry.register(ATSType.EMPLY)
class EmplyScraper(BaseScraper):
    """Scrape one Emply career site through its job list call.

    ``company_slug`` is the tenant, ``molslinjen``, or an address on
    ``molslinjen.career.emply.com``.
    """

    ats = ATSType.EMPLY

    default_headers: ClassVar[dict[str, str]] = {
        "User-Agent": "Mozilla/5.0",
        "Accept": "application/json, text/plain;q=0.9, */*;q=0.8",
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
        super().__init__(
            company_slug,
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=proxy,
        )
        self.company_slug = site_tenant(company_slug)
        self.host = f"{self.company_slug}{HOST_SUFFIX}"
        self.list_url = f"https://{self.host}{LIST_PATH}"
        self.company_name = " ".join((company_name or "").split()) or None

    async def afetch(self) -> list[Job]:
        async with self.make_fetcher(follow_redirects=True) as fetch:
            robots = await read_site(fetch, f"https://{self.host}")
        if not robots.allows(self.list_url):
            raise ScraperError(f"robots.txt of {self.host} closes its Emply job list")
        jobs: dict[str, Job] = {}
        async with self.make_fetcher(follow_redirects=False) as fetch:
            offset = 0
            for _ in range(MAX_PAGES):
                vacancies, total = await self._page(fetch, offset)
                for vacancy in vacancies:
                    job = self._job(vacancy)
                    if job is not None and job.ats_id is not None:
                        jobs.setdefault(job.ats_id, job)
                offset += len(vacancies)
                if not vacancies or offset >= total:
                    break
            else:
                raise ScraperError(f"Emply job list of {self.host} has more than {MAX_PAGES} pages")
        if offset < total:
            raise ScraperError(f"Emply job list of {self.host} counts {total} jobs but lists {offset}")
        return list(jobs.values())

    async def _page(self, fetch: Fetcher, offset: int) -> tuple[list[dict[str, Any]], int]:
        body = {
            "count": PAGE_SIZE, "offset": offset, "filters": [], "langCode": None, "searchText": "",
            "sectionId": None, "sortByProjectDataId": "", "sortAscending": False, "light": False,
            "isJobAgent": False, "siteId": None,
        }
        response = await fetch.request("POST", self.list_url, json=body, handled=REDIRECTS | {404})
        if response.status_code in REDIRECTS or response.status_code == 404:
            raise CompanyNotFoundError(f"{self.host} has no Emply job list")
        try:
            payload = response.json()
        except ValueError as exc:
            raise ScraperError(f"Emply job list of {self.host} is not JSON") from exc
        found = payload.get("vacancies") if isinstance(payload, dict) else None
        total = payload.get("count") if isinstance(payload, dict) else None
        if not isinstance(found, list) or isinstance(total, bool) or not isinstance(total, int):
            raise ScraperError(f"Emply job list of {self.host} omitted its jobs or their count")
        return [cast("dict[str, Any]", v) for v in found if isinstance(v, dict)], total

    def _job(self, vacancy: dict[str, Any]) -> Job | None:
        if vacancy.get("talentPool") is True:
            return None
        short_id = vacancy.get("shortId")
        url_slug = vacancy.get("titleAsUrl")
        title = _text(vacancy.get("title"))
        translation = _translation(vacancy)
        language = _language(translation.get("languageKey"))
        if (
            title is None
            or not isinstance(short_id, str)
            or not _SHORT_ID.fullmatch(short_id)
            or not isinstance(url_slug, str)
            or not _URL_SLUG.fullmatch(url_slug)
        ):
            return None
        prefix = f"https://{self.host}/{language or 'en'}"
        try:
            return Job(
                url=HttpUrl(f"{prefix}/ad/{url_slug}/{short_id}"),
                title=title,
                company=self.company_name or self.company_slug,
                ats_type=self.ats,
                ats_id=f"{self.company_slug}/{short_id}",
                location=_text(vacancy.get("location")),
                department=_text(vacancy.get("department")),
                apply_url=HttpUrl(f"{prefix}/apply/{url_slug}/{short_id}"),
                posted_at=_instant(vacancy.get("published")),
                source_created_at=_instant(vacancy.get("created")),
                application_deadline=_instant(vacancy.get("deadline")),
                language=language,
                description=(
                    body_text(translation.get("content"))[:25_000] or None
                    if self.include_descriptions
                    else None
                ),
                fetched_at=datetime.now(UTC),
            )
        except ValidationError:
            return None


def site_tenant(value: str) -> str:
    """The tenant of an Emply career site given as a tenant, host or address."""
    text = value.strip().rstrip("/")
    if "://" in text:
        host = urlsplit(require_http_url(text, provider="EmplyScraper")).hostname or ""
    else:
        host = text.split("/", 1)[0]
    host = host.lower()
    if "." in host and not host.endswith(HOST_SUFFIX):
        raise ScraperError(f"EmplyScraper needs a tenant or a {HOST_SUFFIX.lstrip('.')} host, got {value!r}")
    return require_host_label(host.removesuffix(HOST_SUFFIX), provider="EmplyScraper")


def _translation(vacancy: dict[str, Any]) -> dict[str, Any]:
    found = vacancy.get("translations")
    if isinstance(found, list) and found and isinstance(found[0], dict):
        return cast("dict[str, Any]", found[0])
    return {}


def _language(value: object) -> str | None:
    match = _LANGUAGE.fullmatch(value) if isinstance(value, str) else None
    return match.group(1) if match else None


def _instant(value: object) -> datetime | None:
    """An Emply time such as ``2026-10-09T08:47:48.9121579Z``, in UTC."""
    if not isinstance(value, str):
        return None
    match = re.fullmatch(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.\d+)?Z", value)
    if match is None:
        return None
    try:
        return datetime.fromisoformat(match.group(1)).replace(tzinfo=UTC)
    except ValueError:
        return None


def _text(value: object) -> str | None:
    return " ".join(value.split()) or None if isinstance(value, str) else None
