"""Quickin public career-site REST API (``https://jobs.quickin.io/{slug}``).

Each employer board maps its career-site slug to an account id via
``GET https://api.quickin.io/public/accounts/{slug}`` (which also provides the
employer name and website), then lists published postings via
``GET https://api.quickin.io/public/{account_id}/jobs?page={page}&limit=100``
and single postings via ``GET https://api.quickin.io/public/{account_id}/jobs/{id}``.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any, ClassVar
from urllib.parse import urlsplit

import httpx
from pydantic import HttpUrl

from ats_scrapers.exceptions import (
    CompanyNotFoundError,
    DetailFetchError,
    PostingClosedError,
    ScraperError,
)
from ats_scrapers.models import ATSType, EmploymentType, Job, WorkplaceType
from ats_scrapers.scrapers._company_website import company_website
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
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

_API_BASE = "https://api.quickin.io/public"
_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_RESERVED = frozenset({
    "api", "app", "apply", "auth", "jobs", "login", "public", "signup", "static", "www",
})
_PAGE_LIMIT = 100
_MAX_PAGES = 50

_WORKPLACE_MAP: dict[str, tuple[WorkplaceType, bool | None]] = {
    "remote": ("remote", True),
    "remoto": ("remote", True),
    "hybrid": ("hybrid", None),
    "híbrido": ("hybrid", None),
    "hibrido": ("hybrid", None),
    "on-site": ("onsite", None),
    "onsite": ("onsite", None),
    "presencial": ("onsite", None),
}


def parse_quickin_slug(value: str) -> str:
    """Extract and validate a Quickin career-site slug from a bare slug or URL."""
    raw = value.strip()
    if "://" in raw:
        parsed = urlsplit(raw)
        host = (parsed.hostname or "").lower().removeprefix("www.")
        if parsed.scheme not in ("http", "https") or host != "jobs.quickin.io":
            raise ScraperError(f"Invalid Quickin URL: {value!r}")
        segments = [seg for seg in parsed.path.split("/") if seg]
        if not segments:
            raise ScraperError(f"Invalid Quickin URL (missing company slug): {value!r}")
        raw = segments[0]
    slug = raw.lower()
    if not _SLUG_RE.fullmatch(slug) or slug in _RESERVED:
        raise ScraperError(f"Invalid Quickin slug: {value!r}")
    return slug


def _parse_iso_utc(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _parse_employment_type(raw: object) -> EmploymentType | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if re.search(r"\b(?:est[aá]gio|intern(?:ship)?|aprendiz|trainee)\b", text, re.IGNORECASE):
        return "INTERN"
    if re.search(r"\b(?:tempor[aá]rio|temp(?:orary)?|sazonal|freelanc)\b", text, re.IGNORECASE):
        return "TEMPORARY"
    if re.search(r"\b(?:pj|aut[oô]nomo|contract(?:or)?|cooperado|prestador)\b", text, re.IGNORECASE):
        return "CONTRACT"
    if re.search(r"\b(?:part[\s-]*time|meio[\s-]*per[ií]odo|parcial)\b", text, re.IGNORECASE):
        return "PART_TIME"
    if re.search(r"\b(?:clt|efetivo|full[\s-]*time|tempo\s+integral|permanente)\b", text, re.IGNORECASE):
        return "FULL_TIME"
    return None


def _extract_website(account: dict[str, Any]) -> HttpUrl | None:
    social = account.get("social")
    if isinstance(social, dict):
        site = company_website(social.get("website"))
        if site is not None:
            return site
    return company_website(account.get("website"))


def _build_description(doc: dict[str, Any]) -> str | None:
    sections: list[str] = []
    for field in ("description", "requirements", "benefits"):
        raw = doc.get(field)
        if isinstance(raw, str) and raw.strip():
            cleaned = parse_html(raw).text().strip()
            if cleaned and cleaned not in sections:
                sections.append(cleaned)
    return "\n\n".join(sections)[:25_000] if sections else None


@ScraperRegistry.register(ATSType.QUICKIN)
class QuickinScraper(BaseScraper):
    """Fetch published jobs for one Quickin employer board."""

    ats = ATSType.QUICKIN
    conditional_reads = True
    default_headers: ClassVar[dict[str, str]] = {
        "User-Agent": "Mozilla/5.0",
        "Accept": "application/json",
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
        slug = parse_quickin_slug(company_slug)
        super().__init__(
            slug,
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=proxy,
            validators=validators,
        )
        self.slug = slug
        self.company_name = " ".join((company_name or "").split()) or None
        self.account_url = f"{_API_BASE}/accounts/{slug}"
        self._account_id: str | None = None
        self._account_name: str | None = None
        self._account_website: HttpUrl | None = None

    async def afetch(self) -> list[Job]:
        async with self.make_fetcher(follow_redirects=True) as fetch:
            acc_resp = await fetch.request("GET", self.account_url, handled=frozenset({404}))
            if acc_resp.status_code == 404:
                raise CompanyNotFoundError(f"Quickin board {self.slug!r} was not found")
            try:
                account = acc_resp.json()
            except ValueError as exc:
                raise ScraperError(f"Quickin ({self.slug}) returned invalid account JSON") from exc
            if not isinstance(account, dict) or not account.get("_id"):
                raise ScraperError(f"Quickin ({self.slug}) returned an unexpected account payload")

            account_id = str(account["_id"]).strip()
            self._account_id = account_id
            self._account_name = collapse(str(account.get("name") or "")) or None
            self._account_website = _extract_website(account)

            jobs: list[Job] = []
            seen: set[str] = set()
            validators: dict[str, str] | None = None
            page = 1
            while page <= _MAX_PAGES:
                url = f"{_API_BASE}/{account_id}/jobs"
                resp = await conditional_get(
                    fetch,
                    url,
                    self.validators if page == 1 else None,
                    params={"page": str(page), "limit": str(_PAGE_LIMIT)},
                    handled=frozenset({404}),
                )
                if resp.status_code == 404:
                    break
                try:
                    payload = resp.json()
                except ValueError as exc:
                    raise ScraperError(f"Quickin ({self.slug}) returned invalid jobs JSON") from exc
                if not isinstance(payload, dict):
                    raise ScraperError(f"Quickin ({self.slug}) returned an unexpected jobs payload")
                docs = payload.get("docs")
                if not isinstance(docs, list):
                    break
                for doc in docs:
                    if not isinstance(doc, dict):
                        continue
                    job = self._parse_doc(doc, include_description=self.include_descriptions)
                    if job is not None and job.ats_id and job.ats_id not in seen:
                        seen.add(job.ats_id)
                        jobs.append(job)
                pages = int(payload.get("pages") or 1)
                # A page's validators say nothing of the other pages.
                if page == 1 and pages == 1:
                    validators = response_validators(resp)
                if page >= pages or not docs:
                    break
                page += 1
        self.validators = validators
        return jobs

    def get_description(self, job: Job) -> str | None:
        if job.description:
            return job.description
        if not job.ats_id:
            return None
        try:
            return self.get_details(job).description
        except (DetailFetchError, PostingClosedError):
            return None

    def get_details(self, job: Job) -> Job:
        """Fetch one posting directly from Quickin's public API and return an enriched copy.

        Raises PostingClosedError on 404 and DetailFetchError on any other failure.
        """
        if not job.ats_id:
            raise ScraperError("Quickin get_details requires job.ats_id")
        account_id = self._resolve_account_id_sync()
        url = f"{_API_BASE}/{account_id}/jobs/{job.ats_id}"
        response = None
        try:
            response = detail_request(self, url, preserve_status=True)
        except DetailFetchError:
            raise
        except (httpx.HTTPError, OSError) as exc:
            raise transport_error("Quickin", url, exc) from exc

        if response.status_code == 404:
            raise PostingClosedError(f"Quickin posting {job.ats_id!r} is no longer open")
        if response.status_code != 200 or is_challenge(response):
            raise response_error("Quickin", url, response)
        try:
            doc = response.json()
        except ValueError as exc:
            raise response_error("Quickin", url, response, reason="invalid JSON") from exc
        if not isinstance(doc, dict):
            raise response_error("Quickin", url, response, reason="an unexpected JSON payload")

        try:
            parsed = self._parse_doc(doc, include_description=True)
        except (AttributeError, TypeError, ValueError) as exc:
            raise response_error("Quickin", url, response, reason="a malformed posting") from exc
        if parsed is None:
            raise response_error("Quickin", url, response, reason="a malformed posting")
        if job.company:
            parsed.company = job.company
        return with_known(parsed, job)

    def _resolve_account_id_sync(self) -> str:
        if self._account_id:
            return self._account_id
        url = self.account_url
        try:
            response = detail_request(self, url, preserve_status=True)
        except DetailFetchError:
            raise
        except (httpx.HTTPError, OSError) as exc:
            raise transport_error("Quickin", url, exc) from exc
        if response.status_code != 200 or is_challenge(response):
            raise response_error("Quickin", url, response)
        try:
            account = response.json()
        except ValueError as exc:
            raise response_error("Quickin", url, response, reason="invalid account JSON") from exc
        if not isinstance(account, dict) or not account.get("_id"):
            raise response_error("Quickin", url, response, reason="an unexpected account payload")
        self._account_id = str(account["_id"]).strip()
        self._account_name = collapse(str(account.get("name") or "")) or None
        self._account_website = _extract_website(account)
        return self._account_id

    def _parse_doc(self, doc: dict[str, Any], *, include_description: bool) -> Job | None:
        ats_id = str(doc.get("_id") or "").strip()
        title = collapse(str(doc.get("title") or ""))
        if not ats_id or not title:
            return None

        career_url = str(doc.get("career_url") or "").strip()
        url_str = (
            career_url
            if career_url.startswith(("http://", "https://"))
            else f"https://jobs.quickin.io/{self.slug}/jobs/{ats_id}"
        )
        canonical_url = HttpUrl(url_str)

        company = self.company_name or self._account_name or self.slug
        city = collapse(str(doc.get("city") or ""))
        region = collapse(str(doc.get("region") or ""))
        country = collapse(str(doc.get("country") or ""))
        parts: list[str] = []
        for p in (city, region, country):
            if p and p not in parts:
                parts.append(p)
        location = ", ".join(parts) or None
        country_iso = (
            country.upper()
            if re.fullmatch(r"[A-Za-z]{2}", country)
            else label_country(country) or label_country(location)
        )

        wp_raw = str(doc.get("workplace_type") or "").strip().lower()
        workplace_type, is_remote = _WORKPLACE_MAP.get(wp_raw, (None, None))

        contract_obj = doc.get("contract_id")
        contract_name = (
            collapse(str(contract_obj.get("name") or ""))
            if isinstance(contract_obj, dict)
            else None
        )
        employment_type = _parse_employment_type(contract_name)

        req_id = collapse(str(doc.get("code") or "")) or None
        posted_at = _parse_iso_utc(doc.get("created_at"))
        description = _build_description(doc) if include_description else None

        raw: dict[str, Any] = {}
        if contract_name:
            raw["contract"] = contract_name
        if doc.get("position_category"):
            raw["position_category"] = doc["position_category"]
        comp_obj = doc.get("company_id")
        if isinstance(comp_obj, dict) and comp_obj.get("name"):
            client_name = collapse(str(comp_obj["name"]))
            if client_name and client_name.casefold() != company.casefold():
                raw["client_company"] = client_name

        return Job(
            url=canonical_url,
            title=title,
            company=company,
            ats_type=ATSType.QUICKIN,
            ats_id=ats_id,
            location=location,
            country_iso=country_iso,
            is_remote=is_remote,
            workplace_type=workplace_type,
            employment_type=employment_type,
            requisition_id=req_id,
            company_website=self._account_website,
            description=description,
            posted_at=posted_at,
            fetched_at=datetime.now(UTC),
            raw=raw or None,
        )
