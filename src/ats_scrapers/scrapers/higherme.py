"""HigherMe retail & hospitality ATS bulk feed (``https://api.higherme.com``).

HigherMe publishes all live customer postings in an official bulk XML feed
updated twice daily:

    GET https://api.higherme.com/classic/xml/indeed-ats

Individual postings can be refreshed directly via HigherMe's public JSON:API
endpoint, which returns HTTP 404 when a posting is closed:

    GET https://api.higherme.com/classic/jobs/{id}?includes=location,location.company,location.brand

Single-source scraper: ``company_slug`` is ignored.
"""

from __future__ import annotations

import html
import io
import re
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, ClassVar
from urllib.parse import urlsplit

import httpx
from pydantic import HttpUrl

from ats_scrapers.exceptions import (
    DetailFetchError,
    PostingClosedError,
    ScraperError,
)
from ats_scrapers.models import ATSType, EmploymentType, Job, SalaryPeriod
from ats_scrapers.scrapers._details import (
    detail_request,
    is_challenge,
    response_error,
    stated_pay,
    transport_error,
    with_known,
)
from ats_scrapers.scrapers._htmltree import collapse, parse_html
from ats_scrapers.scrapers._job_places import label_country
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

FEED_URL = "https://api.higherme.com/classic/xml/indeed-ats"
DETAIL_API_BASE = "https://api.higherme.com/classic/jobs"
DETAIL_INCLUDES = "location,location.company,location.brand"

_JOB_ID_RE = re.compile(r"/jobs/([A-Za-z0-9_-]+)")
_REMOTE_RE = re.compile(r"\bremote\b", re.IGNORECASE)

_SALARY_TYPE_MAP: dict[str, SalaryPeriod] = {
    "hourly": "HOUR",
    "hour": "HOUR",
    "daily": "DAY",
    "day": "DAY",
    "weekly": "WEEK",
    "week": "WEEK",
    "monthly": "MONTH",
    "month": "MONTH",
    "yearly": "YEAR",
    "annual": "YEAR",
    "annually": "YEAR",
    "year": "YEAR",
}

_COUNTRY_CURRENCY: dict[str, str] = {
    "US": "USD",
    "CA": "CAD",
    "GB": "GBP",
    "UK": "GBP",
}


def _parse_rfc2822_utc(raw: str | None) -> datetime | None:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        dt = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _parse_iso_utc(raw: object) -> datetime | None:
    if isinstance(raw, dict):
        raw = raw.get("date")
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _parse_positive_float(raw: object) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(str(raw).strip())
    except ValueError:
        return None
    return val if val > 0 else None


def _parse_xml_jobtype(raw: str) -> EmploymentType | None:
    tokens = {t.strip().lower().replace("-", "").replace(" ", "") for t in raw.split(",") if t.strip()}
    if not tokens or len(tokens) > 1:
        return None
    token = next(iter(tokens))
    if token == "fulltime":
        return "FULL_TIME"
    if token == "parttime":
        return "PART_TIME"
    if token in ("contract", "contractor"):
        return "CONTRACT"
    if token in ("temporary", "temp", "seasonal"):
        return "TEMPORARY"
    if token in ("intern", "internship"):
        return "INTERN"
    return None


def _canonical_job_url(raw_url: str, fallback_id: str) -> tuple[str, HttpUrl]:
    cleaned = raw_url.strip()
    match = _JOB_ID_RE.search(cleaned)
    if match:
        job_id = match.group(1)
        return job_id, HttpUrl(f"https://app.higherme.com/jobs/{job_id}")
    if cleaned.startswith(("http://", "https://")):
        parts = urlsplit(cleaned)
        stripped = f"{parts.scheme}://{parts.netloc}{parts.path}"
        return fallback_id, HttpUrl(stripped)
    return fallback_id, HttpUrl(f"https://app.higherme.com/jobs/{fallback_id}")


@ScraperRegistry.register(ATSType.HIGHERME)
class HigherMeScraper(BaseScraper):
    """Fetch all live postings from HigherMe's official bulk XML feed.

    Single-source scraper: ``company_slug`` is ignored.
    """

    ats = ATSType.HIGHERME
    default_headers: ClassVar[dict[str, str]] = {
        "User-Agent": "Mozilla/5.0",
        "Accept": "application/xml, application/json;q=0.9, */*;q=0.8",
    }

    def __init__(
        self,
        company_slug: str = "any",
        *,
        timeout: float = 120.0,
        include_descriptions: bool = True,
        proxy: str | None = None,
    ) -> None:
        super().__init__(
            company_slug or "any",
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=proxy,
        )

    async def afetch(self) -> list[Job]:
        async with self.make_fetcher(follow_redirects=True) as fetch:
            response = await fetch.request("GET", FEED_URL)
        return self._parse_xml_feed(response.text.encode("utf-8"))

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
        """Fetch one posting from HigherMe's public JSON API and return an enriched copy.

        Raises PostingClosedError on 404 or non-published status, and
        DetailFetchError on any other failure. One request, no retries.
        """
        job_id = job.ats_id
        if not job_id:
            match = _JOB_ID_RE.search(str(job.url))
            job_id = match.group(1) if match else None
        if not job_id:
            raise ScraperError("HigherMe get_details requires job.ats_id or a /jobs/{id} URL")

        url = f"{DETAIL_API_BASE}/{job_id}?includes={DETAIL_INCLUDES}"
        response = None
        try:
            response = detail_request(self, url, preserve_status=True)
        except DetailFetchError:
            raise
        except (httpx.HTTPError, OSError) as exc:
            raise transport_error("HigherMe", url, exc) from exc

        if response.status_code == 404:
            raise PostingClosedError(f"HigherMe posting {job_id!r} is closed")
        if response.status_code != 200 or is_challenge(response):
            raise response_error("HigherMe", url, response)

        try:
            payload = response.json()
        except ValueError as exc:
            raise response_error("HigherMe", url, response, reason="invalid JSON") from exc
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            raise response_error("HigherMe", url, response, reason="an unexpected JSON payload")
        attrs = data.get("attributes")
        if isinstance(attrs, dict):
            status = str(attrs.get("status") or "").strip().lower()
            if status and status != "published":
                raise PostingClosedError(f"HigherMe posting {job_id!r} has status {status!r}")

        try:
            parsed = self._parse_detail_json(data, fallback_company=job.company)
        except (AttributeError, TypeError, ValueError) as exc:
            raise response_error("HigherMe", url, response, reason="a malformed posting") from exc
        if parsed is None:
            raise response_error("HigherMe", url, response, reason="a malformed posting")
        stated = stated_pay(parsed)
        if isinstance(attrs, dict) and ("full_time" in attrs or "part_time" in attrs):
            stated.add("employment_type")
        return with_known(parsed, job, stated=stated)

    def _parse_xml_feed(self, raw_bytes: bytes) -> list[Job]:
        head = raw_bytes[:4096].lstrip(b"\xef\xbb\xbf").lstrip()
        if re.search(rb"<!\s*(?:DOCTYPE|ENTITY)\b", head, re.IGNORECASE):
            raise ScraperError("HigherMe feed contains an unsupported XML declaration")

        jobs: list[Job] = []
        seen: set[str] = set()
        now = datetime.now(UTC)

        try:
            context = ET.iterparse(io.BytesIO(raw_bytes), events=("start", "end"))
            root_checked = False
            for event, elem in context:
                tag = elem.tag.split("}", 1)[-1]
                if event == "start" and not root_checked:
                    root_checked = True
                    if tag != "source":
                        raise ScraperError(f"HigherMe returned an unrecognized XML root: {elem.tag}")
                    continue
                if event != "end" or tag != "job":
                    continue

                title = collapse(html.unescape(elem.findtext("title") or ""))
                company = collapse(html.unescape(elem.findtext("company") or ""))
                ref_num = (elem.findtext("referencenumber") or "").strip()
                raw_url = (elem.findtext("url") or "").strip()

                if not title or not company or (not raw_url and not ref_num):
                    elem.clear()
                    continue

                try:
                    ats_id, canonical_url = _canonical_job_url(raw_url, ref_num)
                except ValueError:
                    elem.clear()
                    continue

                if not ats_id or ats_id in seen:
                    elem.clear()
                    continue
                seen.add(ats_id)

                city = collapse(html.unescape(elem.findtext("city") or ""))
                state = collapse(html.unescape(elem.findtext("state") or ""))
                country = collapse(html.unescape(elem.findtext("country") or ""))
                parts: list[str] = []
                for p in (city, state, country):
                    if p and p not in parts:
                        parts.append(p)
                location = ", ".join(parts) or None
                country_iso = (
                    country.upper()
                    if len(country) == 2 and country.isalpha()
                    else label_country(country) or label_country(location)
                )
                is_remote = True if (location and _REMOTE_RE.search(location)) else None

                salary_summary = collapse(html.unescape(elem.findtext("salary") or "")) or None
                jobtype_raw = collapse(html.unescape(elem.findtext("jobtype") or ""))
                employment_type = _parse_xml_jobtype(jobtype_raw) if jobtype_raw else None
                posted_at = _parse_rfc2822_utc(elem.findtext("date"))

                description: str | None = None
                if self.include_descriptions:
                    raw_desc = elem.findtext("description") or ""
                    if raw_desc.strip():
                        description = parse_html(raw_desc).lines()[:25_000] or None

                raw: dict[str, Any] = {}
                if jobtype_raw:
                    raw["job_type"] = jobtype_raw
                postal = (elem.findtext("postalcode") or "").strip()
                if postal:
                    raw["postal_code"] = postal
                sourcename = collapse(html.unescape(elem.findtext("sourcename") or ""))
                if sourcename and sourcename.casefold() != company.casefold():
                    raw["location_brand"] = sourcename

                jobs.append(
                    Job(
                        url=canonical_url,
                        title=title,
                        company=company,
                        ats_type=ATSType.HIGHERME,
                        ats_id=ats_id,
                        location=location,
                        country_iso=country_iso,
                        is_remote=is_remote,
                        salary_summary=salary_summary,
                        employment_type=employment_type,
                        description=description,
                        posted_at=posted_at,
                        fetched_at=now,
                        raw=raw or None,
                    )
                )
                elem.clear()
        except ET.ParseError as exc:
            raise ScraperError("HigherMe returned malformed XML") from exc

        return jobs

    @staticmethod
    def _parse_detail_json(
        data: dict[str, Any],
        *,
        fallback_company: str | None = None,
    ) -> Job | None:
        ats_id = str(data.get("id") or "").strip()
        raw_attrs = data.get("attributes")
        attrs: dict[str, Any] = raw_attrs if isinstance(raw_attrs, dict) else {}
        title = collapse(str(attrs.get("title") or ""))
        if not ats_id or not title:
            return None

        raw_rels = data.get("relations")
        rels: dict[str, Any] = raw_rels if isinstance(raw_rels, dict) else {}
        raw_loc = rels.get("location")
        loc_node: dict[str, Any] = raw_loc if isinstance(raw_loc, dict) else {}
        raw_loc_attrs = loc_node.get("attributes")
        loc_attrs: dict[str, Any] = raw_loc_attrs if isinstance(raw_loc_attrs, dict) else {}
        raw_loc_rels = loc_node.get("relations")
        loc_rels: dict[str, Any] = raw_loc_rels if isinstance(raw_loc_rels, dict) else {}
        raw_brand = loc_rels.get("brand")
        brand_node: dict[str, Any] = raw_brand if isinstance(raw_brand, dict) else {}
        raw_brand_attrs = brand_node.get("attributes")
        brand_attrs: dict[str, Any] = raw_brand_attrs if isinstance(raw_brand_attrs, dict) else {}

        company = (
            collapse(str(brand_attrs.get("name") or loc_attrs.get("nickname") or ""))
            or fallback_company
            or "HigherMe Employer"
        )

        city = collapse(str(loc_attrs.get("city") or ""))
        raw_state = loc_attrs.get("state")
        state = collapse(str(raw_state.get("short") or raw_state.get("name") or "")) if isinstance(raw_state, dict) else ""
        raw_country = loc_attrs.get("country")
        country_code = str(raw_country.get("short") or "").strip().upper() if isinstance(raw_country, dict) else ""
        country_name = collapse(str(raw_country.get("name") or "")) if isinstance(raw_country, dict) else ""

        parts: list[str] = []
        for p in (city, state, country_code or country_name):
            if p and p not in parts:
                parts.append(p)
        location = ", ".join(parts) or collapse(str(loc_attrs.get("formatted") or "")) or None
        country_iso = (
            country_code
            if len(country_code) == 2 and country_code.isalpha()
            else label_country(country_name) or label_country(location)
        )

        lat_val: float | None = None
        lon_val: float | None = None
        if loc_attrs.get("latitude") is not None and loc_attrs.get("longitude") is not None:
            try:
                la = float(loc_attrs["latitude"])
                lo = float(loc_attrs["longitude"])
                if -90.0 <= la <= 90.0 and -180.0 <= lo <= 180.0 and (la != 0.0 or lo != 0.0):
                    lat_val, lon_val = la, lo
            except (TypeError, ValueError):
                pass

        ft = attrs.get("full_time") is True
        pt = attrs.get("part_time") is True
        employment_type: EmploymentType | None = None
        if ft and not pt:
            employment_type = "FULL_TIME"
        elif pt and not ft:
            employment_type = "PART_TIME"

        raw_sal = attrs.get("salary")
        sal_obj: dict[str, Any] = raw_sal if isinstance(raw_sal, dict) else {}
        sal_min = _parse_positive_float(sal_obj.get("min"))
        sal_max = _parse_positive_float(sal_obj.get("max"))
        if sal_min is not None and sal_max is not None and sal_min > sal_max:
            sal_min, sal_max = sal_max, sal_min
        sal_period: SalaryPeriod | None = None
        sal_currency: str | None = None
        if sal_min is not None or sal_max is not None:
            sal_type = str(sal_obj.get("type") or "").strip().lower()
            sal_period = _SALARY_TYPE_MAP.get(sal_type)
            if country_iso:
                sal_currency = _COUNTRY_CURRENCY.get(country_iso)

        sections: list[str] = []
        for field in ("summary", "about"):
            val = attrs.get(field)
            if isinstance(val, str) and val.strip():
                cleaned = parse_html(val).lines()
                if cleaned and cleaned not in sections:
                    sections.append(cleaned)
        reqs = attrs.get("requirements")
        if isinstance(reqs, list):
            req_lines = [collapse(str(r)) for r in reqs if isinstance(r, str) and r.strip()]
            if req_lines:
                sections.append("Requirements:\n" + "\n".join(f"- {r}" for r in req_lines))
        description = "\n\n".join(sections)[:25_000] if sections else None

        department = collapse(str(brand_attrs.get("industry_key") or "")) or None
        posted_at = _parse_iso_utc(attrs.get("date_posted"))
        updated_at = _parse_iso_utc(attrs.get("updated_at"))
        deadline = _parse_iso_utc(attrs.get("valid_through"))

        return Job(
            url=HttpUrl(f"https://app.higherme.com/jobs/{ats_id}"),
            title=title,
            company=company,
            ats_type=ATSType.HIGHERME,
            ats_id=ats_id,
            location=location,
            country_iso=country_iso,
            lat=lat_val,
            lon=lon_val,
            salary_currency=sal_currency,
            salary_period=sal_period,
            salary_min=sal_min,
            salary_max=sal_max,
            employment_type=employment_type,
            department=department,
            description=description,
            posted_at=posted_at,
            source_updated_at=updated_at,
            application_deadline=deadline,
            fetched_at=datetime.now(UTC),
        )
