"""Recruitee scraper.

Recruitee exposes a clean public JSON API per tenant:

    GET https://{slug}.recruitee.com/api/offers

Returns a single payload with every active offer — no pagination, full
description and requirements inline. Custom domains are also supported by
passing the full careers URL as `company_slug`.

    >>> RecruiteeScraper("monzo").fetch()
    >>> RecruiteeScraper("https://careers.acme.com").fetch()
"""

from __future__ import annotations

import asyncio
import html as html_mod
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, ClassVar

from ats_scrapers.exceptions import CompanyNotFoundError, ScraperError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers._slug import require_host_label, require_http_url
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from typing import Any


@ScraperRegistry.register(ATSType.RECRUITEE)
class RecruiteeScraper(BaseScraper):
    """Recruitee scraper.

    `company_slug` semantics:
      * bare slug like `"monzo"` — resolves to `https://monzo.recruitee.com`
      * full URL — used as the API host directly (custom domain support)
    """

    ats = ATSType.RECRUITEE

    default_headers: ClassVar[dict[str, str]] = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}

    def __init__(
        self,
        company_slug: str,
        *,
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
        slug = company_slug.strip()
        if slug.startswith(("http://", "https://")):
            self.company_slug = require_http_url(slug, provider="RecruiteeScraper")
        else:
            self.company_slug = require_host_label(slug, provider="RecruiteeScraper")

    def get_description(self, job: Job) -> str | None:
        return job.description

    async def aget_description(self, job: Job) -> str | None:
        # Recruitee API returns full descriptions in the listing payload.
        return job.description

    async def afetch(self) -> list[Job]:
        api_url = self._resolve_api_url()
        async with self.make_fetcher() as fetch:
            payload = await self._fetch_with_retry(fetch, api_url)
        offers = payload.get("offers") or []
        return [self._parse_offer(o) for o in offers if isinstance(o, dict)]

    async def _fetch_with_retry(self, fetch: Fetcher, api_url: str):
        """Fetch the Recruitee offers API with 429-aware retry backoff."""
        max_429_retries = 4
        for attempt in range(max_429_retries + 1):
            try:
                response = await fetch.request(
                    "GET", api_url, handled={404, 403, 410, 429, 502, 503}
                )
            except Exception as exc:
                err_s = str(exc).lower()
                if "404" in err_s or "410" in err_s or "not found" in err_s:
                    raise CompanyNotFoundError(
                        f"Recruitee tenant {self.company_slug!r} not found: {exc}"
                    ) from exc
                raise

            if response.status_code == 429:
                if attempt >= max_429_retries:
                    raise ScraperError(
                        f"Recruitee {self.company_slug!r}: rate limited (429) after "
                        f"{max_429_retries} retries"
                    )
                # Respect Retry-After header, or use exponential backoff
                retry_after = response.headers.get("Retry-After") or response.headers.get("retry-after")
                try:
                    wait = float(retry_after)
                except (TypeError, ValueError):
                    wait = 2.0 * (2 ** attempt)  # 2s, 4s, 8s, 16s
                wait = min(wait, 30.0)
                await asyncio.sleep(wait)
                continue

            if response.status_code in {404, 410}:
                raise CompanyNotFoundError(
                    f"Recruitee tenant {self.company_slug!r} returned {response.status_code}"
                )
            if response.status_code == 403:
                raise CompanyNotFoundError(
                    f"Recruitee tenant {self.company_slug!r} returned 403 (inactive)"
                )
            if response.status_code not in {200, 502, 503}:
                raise ScraperError(
                    f"Recruitee returned {response.status_code} for {self.company_slug!r}"
                )
            if response.status_code in {502, 503}:
                if attempt >= max_429_retries:
                    raise ScraperError(
                        f"Recruitee {self.company_slug!r}: server error {response.status_code}"
                    )
                await asyncio.sleep(2.0 * (2 ** attempt))
                continue

            try:
                payload = response.json()
            except ValueError as exc:
                # Parked domains / redirects return HTML instead of JSON
                raise CompanyNotFoundError(
                    f"Recruitee tenant {self.company_slug!r} returned non-JSON (parked domain?): {exc}"
                ) from exc
            return payload

        raise ScraperError(f"Recruitee {self.company_slug!r}: exhausted retries")

    def _resolve_api_url(self) -> str:
        slug = self.company_slug.strip().rstrip("/")
        if slug.startswith(("http://", "https://")):
            base = slug
            if not base.endswith("/api/offers"):
                base = f"{base}/api/offers"
            return base
        return f"https://{slug}.recruitee.com/api/offers"

    def _parse_offer(self, offer: dict[str, Any]) -> Job:
        location = _format_location(offer)
        loc_obj = offer.get("location") if isinstance(offer.get("location"), dict) else {}

        url = offer.get("careers_url") or offer.get("careers_apply_url") or _fallback_url(self.company_slug, offer)
        apply_url = offer.get("careers_apply_url")

        is_remote = None
        if isinstance(offer.get("remote"), bool):
            is_remote = offer["remote"]

        commitment = offer.get("category") or offer.get("schedule")
        salary_obj = offer.get("salary") if isinstance(offer.get("salary"), dict) else {}

        raw: dict[str, Any] = {}
        for k in ("category", "experience", "education", "tags", "industry",
                  "function", "kind", "schedule"):
            v = offer.get(k)
            if v:
                raw[k] = v

        return Job(
            url=url,
            title=offer.get("title") or offer.get("position") or "Untitled",
            company=offer.get("company_name") or self.company_slug,
            ats_type=ATSType.RECRUITEE,
            ats_id=str(offer.get("id") or offer.get("slug") or ""),
            location=location,
            lat=_to_float(offer.get("lat") or loc_obj.get("lat")),
            lon=_to_float(offer.get("lng") or loc_obj.get("lng")),
            is_remote=is_remote,
            employment_type=_map_employment_type(offer.get("employment_type_code") or offer.get("employment_type")),
            department=offer.get("department") or offer.get("department_name"),
            commitment=commitment if isinstance(commitment, str) else None,
            apply_url=apply_url if isinstance(apply_url, str) and apply_url != url else None,
            salary_min=_to_float(salary_obj.get("min")) if salary_obj else None,
            salary_max=_to_float(salary_obj.get("max")) if salary_obj else None,
            salary_currency=salary_obj.get("currency") if salary_obj else None,
            description=_compose_description(offer),
            posted_at=_parse_iso(offer.get("created_at") or offer.get("published_at")),
            fetched_at=datetime.now(UTC),
            raw=raw or None,
        )


_EMPLOYMENT_MAP = {
    "permanent": "FULL_TIME",
    "fulltime": "FULL_TIME",
    "fulltime_permanent": "FULL_TIME",
    "full_time": "FULL_TIME",
    "permanent_fulltime": "FULL_TIME",
    "permanent_full_time": "FULL_TIME",
    "fixed_term": "CONTRACT",
    "temporary": "TEMPORARY",
    "contract": "CONTRACT",
    "freelance": "CONTRACT",
    "internship": "INTERN",
    "intern": "INTERN",
    "trainee": "INTERN",
    "apprentice": "INTERN",
    "part_time": "PART_TIME",
    "parttime": "PART_TIME",
    "parttime_permanent": "PART_TIME",
    "permanent_parttime": "PART_TIME",
    "permanent_part_time": "PART_TIME",
    "casual": "TEMPORARY",
    "seasonal": "TEMPORARY",
}

_TAG_RE = re.compile(r"<[^>]+>")


def _map_employment_type(value: object) -> str | None:
    """Coerce Recruitee's ``employment_type_code`` to the canonical enum.

    Accepts both bare codes (``permanent``) and the prefixed variants
    Recruitee added in 2024 (``parttime_permanent``,
    ``fulltime_permanent``, ``fixed_term_fulltime``…).
    """
    if not isinstance(value, str) or not value.strip():
        return None
    norm = value.lower().replace("-", "_").strip()
    if norm in _EMPLOYMENT_MAP:
        return _EMPLOYMENT_MAP[norm]
    # Substring match for tenant-specific oddities.
    for needle, mapped in _EMPLOYMENT_MAP.items():
        if needle in norm:
            return mapped
    return None


def _format_location(offer: dict[str, Any]) -> str | None:
    if isinstance(offer.get("location"), str) and offer["location"].strip():
        return offer["location"].strip()
    parts = [offer.get("city"), offer.get("state_code"), offer.get("country_code")]
    formatted = ", ".join(p for p in parts if p)
    return formatted or None


def _compose_description(offer: dict[str, Any]) -> str | None:
    """Concatenate ``description`` and ``requirements`` into a single
    plain-text body. Recruitee renders both fields as HTML; we strip
    tags + decode entities so consumers don't have to."""
    parts: list[str] = []
    for key in ("description", "requirements"):
        value = offer.get(key)
        if isinstance(value, str) and value.strip():
            cleaned = _TAG_RE.sub(" ", value)
            cleaned = html_mod.unescape(cleaned)
            cleaned = re.sub(r"\s+", " ", cleaned).strip()
            if cleaned:
                parts.append(cleaned)
    if not parts:
        return None
    return "\n\n".join(parts)[:25_000]


def _fallback_url(slug: str, offer: dict[str, Any]) -> str:
    offer_slug = offer.get("slug") or offer.get("id", "")
    base = slug.strip().rstrip("/")
    if base.startswith(("http://", "https://")):
        return f"{base}/o/{offer_slug}"
    return f"https://{base}.recruitee.com/o/{offer_slug}"


def _to_float(value: object) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _parse_iso(value: object) -> datetime | None:
    """Parse Recruitee's published_at / created_at timestamps.

    Recruitee ships dates in the ``"2025-12-05 21:44:46 UTC"`` form
    (space separator, trailing ``UTC``) — neither ISO 8601 nor the
    ``Z`` suffix. We try ISO first, then fall through to the Recruitee
    locale string.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    cleaned = value.strip()
    try:
        return datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
    except ValueError:
        pass
    # Recruitee form: "YYYY-MM-DD HH:MM:SS UTC"
    cleaned_no_tz = re.sub(r"\s+UTC\s*$", "", cleaned)
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(cleaned_no_tz, fmt)
        except ValueError:
            continue
    return None
