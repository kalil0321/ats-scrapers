"""Traffit public job-post feeds at ``https://{tenant}.traffit.com/public/job_posts/published``.

Every Traffit employer exposes an unauthenticated JSON array of published job
posts carrying full HTML sections (description, responsibilities, requirements,
benefits), structured geolocation JSON (``country``, ``iso``, ``locality``,
``region1``), publication timestamp, and direct application-form URL.
"""

from __future__ import annotations

import json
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
from ats_scrapers.models import ATSType, EmploymentType, Job
from ats_scrapers.scrapers._details import (
    detail_request,
    is_challenge,
    response_error,
    transport_error,
    with_known,
)
from ats_scrapers.scrapers._htmltree import collapse, parse_html
from ats_scrapers.scrapers._job_places import label_country
from ats_scrapers.scrapers._job_text import SECTIONS, job_text, one_line
from ats_scrapers.scrapers._slug import require_host_label
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

_RESERVED = frozenset({"www", "app", "api", "cdn", "cdn3", "login", "support", "help", "docs", "status"})
_EMPLOYMENT_MAP: dict[str, EmploymentType] = {
    "full_time": "FULL_TIME",
    "full-time": "FULL_TIME",
    "full time": "FULL_TIME",
    "part_time": "PART_TIME",
    "part-time": "PART_TIME",
    "part time": "PART_TIME",
    "contractor": "CONTRACT",
    "contract": "CONTRACT",
    "b2b": "CONTRACT",
    "temporary": "TEMPORARY",
    "intern": "INTERN",
    "internship": "INTERN",
}
_SECTION_FIELDS = ("description", "responsibilities", "requirements", "benefits")


def parse_traffit_tenant(value: str) -> str:
    """Extract and validate a Traffit subdomain tenant from a slug or URL."""
    raw = value.strip()
    if "://" in raw:
        parsed = urlsplit(raw)
        host = (parsed.hostname or "").lower().rstrip(".")
        if parsed.scheme not in ("http", "https") or not host.endswith(".traffit.com"):
            raise ScraperError(f"Invalid Traffit URL: {value!r}")
        raw = host[: -len(".traffit.com")]
    tenant = require_host_label(raw, provider="TraffitScraper").lower()
    if tenant in _RESERVED:
        raise ScraperError(f"Traffit requires an employer-specific tenant: {value!r}")
    return tenant


def _parse_timestamp(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip().replace(" ", "T")
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _extract_geo(values: list[dict[str, Any]]) -> tuple[str | None, str | None]:
    for entry in values:
        if entry.get("field_id") != "geolocation":
            continue
        raw_val = entry.get("value")
        geo: dict[str, Any] | None = None
        if isinstance(raw_val, dict):
            geo = raw_val
        elif isinstance(raw_val, str) and raw_val.strip().startswith("{"):
            try:
                parsed = json.loads(raw_val)
                if isinstance(parsed, dict):
                    geo = parsed
            except ValueError:
                pass
        if not geo:
            continue
        city = str(geo.get("locality") or "").strip()
        region = str(geo.get("region1") or "").strip()
        country = str(geo.get("country") or "").strip()
        iso = str(geo.get("iso") or "").strip().upper()
        parts: list[str] = []
        for p in (city, region, country):
            if p and p not in parts:
                parts.append(p)
        location = ", ".join(parts) or None
        country_iso = iso if re.fullmatch(r"[A-Z]{2}", iso) else label_country(country)
        return location, country_iso
    return None, None


def _extract_description(values: list[dict[str, Any]]) -> str | None:
    sections: list[str] = []
    for fid in _SECTION_FIELDS:
        for entry in values:
            if entry.get("field_id") != fid:
                continue
            raw_val = entry.get("value")
            if not isinstance(raw_val, str) or not raw_val.strip():
                continue
            text = job_text(raw_val, parsed=True)
            if not text:
                continue
            heading = str(entry.get("name") or "").strip()
            if heading and not one_line(text).startswith(heading):
                sections.append(f"{heading}\n{text}")
            else:
                sections.append(text)
    return SECTIONS.join(sections) or None


@ScraperRegistry.register(ATSType.TRAFFIT)
class TraffitScraper(BaseScraper):
    """Fetch published jobs for one Traffit employer tenant."""

    ats = ATSType.TRAFFIT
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
        tenant = parse_traffit_tenant(company_slug)
        super().__init__(
            tenant,
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=proxy,
        )
        self.company_name = (company_name or "").strip() or None
        self.host = f"{tenant}.traffit.com"
        self.feed_url = f"https://{self.host}/public/job_posts/published"

    async def afetch(self) -> list[Job]:
        async with self.make_fetcher(follow_redirects=False) as fetch:
            response = await fetch.request("GET", self.feed_url, handled=frozenset({404}))
        if response.status_code == 404:
            raise CompanyNotFoundError(f"Traffit board {self.company_slug!r} was not found")
        try:
            payload = response.json()
        except ValueError as exc:
            raise ScraperError(f"Traffit ({self.company_slug}) returned invalid JSON") from exc
        if not isinstance(payload, list):
            raise ScraperError(f"Traffit ({self.company_slug}) returned unexpected JSON payload")
        return self._parse_posts(payload)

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
        """Reload the employer's published JSON feed once and return the matching live posting.

        Raises PostingClosedError when the feed no longer lists it, and
        DetailFetchError for any failed or malformed read. One request, no retries.
        """
        if not job.ats_id:
            raise ScraperError("Traffit get_details requires job.ats_id")
        for item in self._read_feed_once():
            if item.ats_id == job.ats_id:
                if job.company:
                    item.company = job.company
                return with_known(item, job)
        raise PostingClosedError(f"Traffit posting {job.ats_id!r} is no longer open")

    def enrich_descriptions(self, jobs: list[Job]) -> list[Job]:
        """Fill missing descriptions from one feed read for the whole board."""
        if not any(not job.description and job.ats_id for job in jobs):
            return jobs
        try:
            live = self._read_feed_once()
        except DetailFetchError:
            return jobs
        descriptions = {item.ats_id: item.description for item in live if item.description}
        for job in jobs:
            if not job.description and (description := descriptions.get(job.ats_id)):
                job.description = description[:25_000]
        return jobs

    def _read_feed_once(self) -> list[Job]:
        url = self.feed_url
        response = None
        try:
            response = detail_request(self, url, follow_redirects=False, preserve_status=True)
            if response.status_code != 200 or is_challenge(response):
                raise response_error("Traffit", url, response)
            try:
                payload = response.json()
            except ValueError as exc:
                raise response_error("Traffit", url, response, reason="invalid JSON") from exc
            if not isinstance(payload, list):
                raise response_error("Traffit", url, response, reason="an unexpected JSON payload")
            return self._parse_posts(payload, descriptions=True)
        except DetailFetchError:
            raise
        except (httpx.HTTPError, OSError) as exc:
            if response is None:
                raise transport_error("Traffit", url, exc) from exc
            raise response_error("Traffit", url, response) from exc

    def _parse_posts(self, items: list[Any], *, descriptions: bool | None = None) -> list[Job]:
        if descriptions is None:
            descriptions = self.include_descriptions
        jobs: list[Job] = []
        seen: set[str] = set()
        now = datetime.now(UTC)
        company = self.company_name or self.company_slug

        for item in items:
            if not isinstance(item, dict):
                continue
            raw_id = item.get("id")
            if raw_id is None:
                continue
            ats_id = str(raw_id).strip()
            if not ats_id or ats_id in seen:
                continue
            advert = item.get("advert")
            if not isinstance(advert, dict):
                continue
            title = collapse(str(advert.get("name") or ""))
            raw_url = str(item.get("url") or "").strip()
            if not title or not raw_url.startswith(("http://", "https://")):
                continue
            seen.add(ats_id)

            raw_values = advert.get("values")
            values: list[Any] = raw_values if isinstance(raw_values, list) else []
            dict_values = [v for v in values if isinstance(v, dict)]
            raw_options = item.get("options")
            options: dict[str, Any] = raw_options if isinstance(raw_options, dict) else {}

            location, country_iso = _extract_geo(dict_values)
            if not location:
                x_loc = str(options.get("x_location") or "").strip()
                if x_loc:
                    location = x_loc
                    country_iso = country_iso or label_country(x_loc)

            is_remote: bool | None = None
            employment_type: EmploymentType | None = None
            for entry in dict_values:
                fname = str(entry.get("name") or "").lower()
                raw_val = entry.get("value")
                text_val = collapse(parse_html(raw_val).text()) if isinstance(raw_val, str) else ""
                if not text_val:
                    continue
                if "remote" in fname:
                    if text_val.lower() in ("yes", "tak", "true", "1"):
                        is_remote = True
                    elif text_val.lower() in ("no", "nie", "false", "0"):
                        is_remote = False
                if "employment type" in fname and employment_type is None:
                    employment_type = _EMPLOYMENT_MAP.get(text_val.lower())

            apply_raw = str(item.get("application_form") or "").strip()
            apply_url = HttpUrl(apply_raw) if apply_raw.startswith(("http://", "https://")) else HttpUrl(raw_url)
            description = _extract_description(dict_values) if descriptions else None

            raw_meta: dict[str, Any] = {}
            if advert.get("language"):
                raw_meta["language"] = advert["language"]
            if options.get("number_of_openings"):
                raw_meta["openings"] = options["number_of_openings"]

            jobs.append(
                Job(
                    url=HttpUrl(raw_url),
                    apply_url=apply_url,
                    ats_type=self.ats,
                    ats_id=ats_id,
                    title=title,
                    company=company,
                    location=location,
                    country_iso=country_iso,
                    is_remote=is_remote,
                    employment_type=employment_type,
                    description=description,
                    posted_at=_parse_timestamp(item.get("valid_start")),
                    fetched_at=now,
                    raw=raw_meta or None,
                )
            )
        return jobs
