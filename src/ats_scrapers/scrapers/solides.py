"""Sólides Vagas public REST API (``https://{slug}.vagas.solides.com.br``).

Each employer portal is backed by Sólides' public jobs API:
- Company profile: ``GET https://apigw.solides.com.br/jobs/v3/companies/{slug}``
- Paginated open vacancies: ``GET https://apigw.solides.com.br/jobs/v3/companies/{slug}/vacancies?take=25&page={page}``
- Single vacancy detail: ``GET https://apigw.solides.com.br/jobs/v3/vacancies/{id}``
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
from ats_scrapers.models import ATSType, EmploymentType, Job, SalaryPeriod, WorkplaceType
from ats_scrapers.scrapers._company_website import company_website
from ats_scrapers.scrapers._details import (
    detail_request,
    is_challenge,
    response_error,
    stated_pay,
    transport_error,
    with_known,
)
from ats_scrapers.scrapers._htmltree import collapse
from ats_scrapers.scrapers._job_places import label_country
from ats_scrapers.scrapers._job_text import job_text
from ats_scrapers.scrapers._slug import require_host_label
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

_API_BASE = "https://apigw.solides.com.br/jobs/v3"
_RESERVED = frozenset({
    "www", "api", "app", "auth", "perfil", "portal", "staging", "admin",
    "test", "demo", "sandbox", "vagas",
})
_PAGE_SIZE = 25
_MAX_PAGES = 100

_WORKPLACE_MAP: dict[str, tuple[WorkplaceType, bool | None]] = {
    "remoto": ("remote", True),
    "remote": ("remote", True),
    "home_office": ("remote", True),
    "home office": ("remote", True),
    "hibrido": ("hybrid", None),
    "híbrido": ("hybrid", None),
    "hybrid": ("hybrid", None),
    "presencial": ("onsite", None),
    "onsite": ("onsite", None),
    "on-site": ("onsite", None),
}


def parse_solides_slug(value: str) -> str:
    """Extract and validate a Sólides Vagas subdomain slug from a bare slug or URL."""
    raw = value.strip()
    if "://" in raw:
        parsed = urlsplit(raw)
        host = (parsed.hostname or "").lower().rstrip(".")
        if parsed.scheme not in ("http", "https") or not host.endswith(".vagas.solides.com.br"):
            raise ScraperError(f"Invalid Sólides Vagas URL: {value!r}")
        raw = host[: -len(".vagas.solides.com.br")]
    slug = require_host_label(raw, provider="SolidesScraper").lower()
    if slug in _RESERVED:
        raise ScraperError(f"Sólides Vagas requires an employer-specific slug: {value!r}")
    return slug


def _parse_date_utc(raw: object) -> datetime | None:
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


def _parse_positive_float(raw: object) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(str(raw).strip().replace(",", "."))
    except ValueError:
        return None
    return val if val > 0 else None


def _parse_employment_type(contracts: object) -> EmploymentType | None:
    if not isinstance(contracts, list):
        return None
    names = " ".join(
        str(c.get("name") or "") for c in contracts if isinstance(c, dict)
    ).strip()
    if not names:
        return None
    if re.search(r"\b(?:est[aá]gio|intern(?:ship)?|aprendiz|trainee)\b", names, re.IGNORECASE):
        return "INTERN"
    if re.search(r"\b(?:tempor[aá]rio|temp(?:orary)?|sazonal|freelanc|intermitente)\b", names, re.IGNORECASE):
        return "TEMPORARY"
    if re.search(r"\b(?:pj|aut[oô]nomo|contract(?:or)?|cooperado|prestador|pessoa\s+jur[ií]dica)\b", names, re.IGNORECASE):
        return "CONTRACT"
    if re.search(r"\b(?:part[\s-]*time|meio[\s-]*per[ií]odo|parcial)\b", names, re.IGNORECASE):
        return "PART_TIME"
    if re.search(r"\b(?:clt|efetivo|full[\s-]*time|tempo\s+integral|permanente)\b", names, re.IGNORECASE):
        return "FULL_TIME"
    return None


@ScraperRegistry.register(ATSType.SOLIDES)
class SolidesScraper(BaseScraper):
    """Fetch open vacancies for one Sólides Vagas employer portal."""

    ats = ATSType.SOLIDES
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
    ) -> None:
        slug = parse_solides_slug(company_slug)
        super().__init__(
            slug,
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=proxy,
        )
        self.slug = slug
        self.company_name = " ".join((company_name or "").split()) or None
        self.company_url = f"{_API_BASE}/companies/{slug}"
        self.vacancies_url = f"{_API_BASE}/companies/{slug}/vacancies"
        self._resolved_name: str | None = None
        self._resolved_website: HttpUrl | None = None

    async def afetch(self) -> list[Job]:
        async with self.make_fetcher(follow_redirects=True) as fetch:
            comp_resp = await fetch.request("GET", self.company_url, handled=frozenset({404}))
            if comp_resp.status_code == 404:
                raise CompanyNotFoundError(f"Sólides Vagas company {self.slug!r} was not found")
            try:
                comp = comp_resp.json()
            except ValueError as exc:
                raise ScraperError(f"Sólides Vagas ({self.slug}) returned invalid company JSON") from exc
            if isinstance(comp, dict):
                self._resolved_name = collapse(str(comp.get("name") or "")) or None
                for key in ("site", "website", "url"):
                    site = company_website(comp.get(key))
                    if site is not None:
                        self._resolved_website = site
                        break

            jobs: list[Job] = []
            seen: set[str] = set()
            page = 1
            while page <= _MAX_PAGES:
                resp = await fetch.request(
                    "GET",
                    self.vacancies_url,
                    params={"take": str(_PAGE_SIZE), "page": str(page)},
                    handled=frozenset({404}),
                )
                if resp.status_code == 404:
                    break
                try:
                    payload = resp.json()
                except ValueError as exc:
                    raise ScraperError(f"Sólides Vagas ({self.slug}) returned invalid vacancies JSON") from exc
                if not isinstance(payload, dict):
                    raise ScraperError(f"Sólides Vagas ({self.slug}) returned unexpected vacancies payload")
                items = payload.get("data")
                if not isinstance(items, list) or not items:
                    break
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    job = self._parse_vacancy(item, include_description=self.include_descriptions)
                    if job is not None and job.ats_id and job.ats_id not in seen:
                        seen.add(job.ats_id)
                        jobs.append(job)
                total_pages = int(payload.get("totalPages") or 1)
                if total_pages > _MAX_PAGES:
                    raise ScraperError(
                        f"Sólides Vagas ({self.slug}) has {total_pages} pages, exceeding limit {_MAX_PAGES}"
                    )
                if page >= total_pages:
                    break
                page += 1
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
        """Fetch one vacancy directly from Sólides' public API and return an enriched copy.

        Raises PostingClosedError on 404 (or disabled/hidden vacancy) and
        DetailFetchError on any other failure. One request, no retries.
        """
        if not job.ats_id:
            raise ScraperError("Sólides Vagas get_details requires job.ats_id")
        url = f"{_API_BASE}/vacancies/{job.ats_id}"
        response = None
        try:
            response = detail_request(self, url, preserve_status=True)
        except DetailFetchError:
            raise
        except (httpx.HTTPError, OSError) as exc:
            raise transport_error("Sólides", url, exc) from exc

        if response.status_code == 404:
            raise PostingClosedError(f"Sólides vacancy {job.ats_id!r} is no longer open")
        if response.status_code != 200 or is_challenge(response):
            raise response_error("Sólides", url, response)
        try:
            item = response.json()
        except ValueError as exc:
            raise response_error("Sólides", url, response, reason="invalid JSON") from exc
        if not isinstance(item, dict):
            raise response_error("Sólides", url, response, reason="an unexpected JSON payload")
        if item.get("isDisabled") is True or item.get("isHiddenJob") is True:
            raise PostingClosedError(f"Sólides vacancy {job.ats_id!r} is closed")

        try:
            parsed = self._parse_vacancy(item, include_description=True)
        except (AttributeError, TypeError, ValueError) as exc:
            raise response_error("Sólides", url, response, reason="a malformed vacancy") from exc
        if parsed is None:
            raise response_error("Sólides", url, response, reason="a malformed vacancy")
        if job.company:
            parsed.company = job.company
        stated = stated_pay(parsed)
        raw_sal = item.get("salary")
        if isinstance(raw_sal, dict) and raw_sal.get("showRangeToApplicant") is False:
            stated |= {"salary_min", "salary_max", "salary_currency", "salary_period", "salary_summary"}
        return with_known(parsed, job, stated=stated)

    def _parse_vacancy(self, item: dict[str, Any], *, include_description: bool) -> Job | None:
        if item.get("isDisabled") is True or item.get("isHiddenJob") is True:
            return None
        raw_id = item.get("id")
        if raw_id is None:
            return None
        ats_id = str(raw_id).strip()
        title = collapse(str(item.get("title") or ""))
        if not ats_id or not title:
            return None

        redirect = str(item.get("redirectLink") or "").strip()
        url_str = (
            redirect
            if redirect.startswith(("http://", "https://"))
            else f"https://{self.slug}.vagas.solides.com.br/vaga/{ats_id}"
        )
        canonical_url = HttpUrl(url_str)

        company = (
            self.company_name
            or collapse(str(item.get("companyName") or ""))
            or self._resolved_name
            or self.slug
        )

        raw_city = item.get("city")
        city_obj: dict[str, Any] = raw_city if isinstance(raw_city, dict) else {}
        raw_state = item.get("state")
        state_obj: dict[str, Any] = raw_state if isinstance(raw_state, dict) else {}
        raw_addr = item.get("address")
        addr_obj: dict[str, Any] = raw_addr if isinstance(raw_addr, dict) else {}
        raw_country = addr_obj.get("country")
        country_obj: dict[str, Any] = raw_country if isinstance(raw_country, dict) else {}

        city = collapse(str(city_obj.get("name") or addr_obj.get("foreignCity") or ""))
        state = collapse(str(state_obj.get("code") or state_obj.get("name") or addr_obj.get("foreignState") or ""))
        country_code = str(country_obj.get("code") or "").strip().upper()
        country_name = collapse(str(country_obj.get("name") or ""))

        parts: list[str] = []
        for p in (city, state, country_name):
            if p and p not in parts:
                parts.append(p)
        location = ", ".join(parts) or None
        country_iso = (
            country_code
            if re.fullmatch(r"[A-Z]{2}", country_code)
            else label_country(country_name) or ("BR" if state_obj.get("code") else label_country(location))
        )

        lat_val: float | None = None
        lon_val: float | None = None
        if addr_obj.get("latitude") is not None and addr_obj.get("longitude") is not None:
            try:
                la = float(addr_obj["latitude"])
                lo = float(addr_obj["longitude"])
                if -90.0 <= la <= 90.0 and -180.0 <= lo <= 180.0 and (la != 0.0 or lo != 0.0):
                    lat_val, lon_val = la, lo
            except (TypeError, ValueError):
                pass

        job_type_raw = collapse(str(item.get("jobType") or "")).lower()
        workplace_type, is_remote = _WORKPLACE_MAP.get(job_type_raw, (None, None))
        if item.get("homeOffice") is True:
            is_remote = True
            if workplace_type is None:
                workplace_type = "remote"

        raw_sal = item.get("salary")
        sal_obj: dict[str, Any] = raw_sal if isinstance(raw_sal, dict) else {}
        sal_min: float | None = None
        sal_max: float | None = None
        sal_currency: str | None = None
        sal_period: SalaryPeriod | None = None
        if sal_obj.get("showRangeToApplicant") is True:
            sal_min = _parse_positive_float(sal_obj.get("initialRange"))
            sal_max = _parse_positive_float(sal_obj.get("finalRange"))
            if sal_min is not None and sal_max is not None and sal_min > sal_max:
                sal_min, sal_max = sal_max, sal_min
            if sal_min is not None or sal_max is not None:
                sal_currency = "BRL" if (country_iso or "BR") == "BR" else None
                sal_period = "MONTH" if sal_currency == "BRL" else None

        employment_type = _parse_employment_type(item.get("recruitmentContractType"))

        occ_areas = item.get("occupationAreas")
        department: str | None = None
        if isinstance(occ_areas, list):
            area_names = [collapse(str(a.get("name") or "")) for a in occ_areas if isinstance(a, dict)]
            area_names = [a for a in area_names if a]
            if area_names:
                department = ", ".join(area_names)

        seniority_list = item.get("seniority")
        seniority: str | None = None
        if isinstance(seniority_list, list):
            sen_names = [collapse(str(s.get("name") or "")) for s in seniority_list if isinstance(s, dict)]
            sen_names = [s for s in sen_names if s]
            if sen_names:
                seniority = ", ".join(sen_names)

        posted_at = _parse_date_utc(item.get("createdAt"))
        raw_date = item.get("date")
        date_obj: dict[str, Any] = raw_date if isinstance(raw_date, dict) else {}
        deadline = _parse_date_utc(date_obj.get("due")) if date_obj.get("show") is True else None

        description: str | None = None
        if include_description:
            raw_desc = item.get("description")
            if isinstance(raw_desc, str) and raw_desc.strip():
                description = job_text(raw_desc, parsed=True)[:25_000] or None

        raw: dict[str, Any] = {}
        if seniority:
            raw["seniority"] = seniority
        if item.get("pcdOnly") is True:
            raw["pcd_only"] = True
        if item.get("openPositions"):
            raw["open_positions"] = item["openPositions"]
        benefits = item.get("benefits")
        if isinstance(benefits, list):
            bnames = [collapse(str(b.get("name") or "")) for b in benefits if isinstance(b, dict) and b.get("name")]
            if bnames:
                raw["benefits"] = bnames

        return Job(
            url=canonical_url,
            title=title,
            company=company,
            ats_type=ATSType.SOLIDES,
            ats_id=ats_id,
            location=location,
            country_iso=country_iso,
            lat=lat_val,
            lon=lon_val,
            is_remote=is_remote,
            workplace_type=workplace_type,
            salary_currency=sal_currency,
            salary_period=sal_period,
            salary_min=sal_min,
            salary_max=sal_max,
            employment_type=employment_type,
            department=department,
            company_website=self._resolved_website,
            description=description,
            posted_at=posted_at,
            application_deadline=deadline,
            fetched_at=datetime.now(UTC),
            raw=raw or None,
        )
