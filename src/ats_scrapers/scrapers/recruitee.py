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

import html as html_mod
import re
from copy import deepcopy
from datetime import UTC, datetime
from typing import TYPE_CHECKING, ClassVar, cast
from urllib.parse import unquote, urlparse, urlsplit

from ats_scrapers.exceptions import (
    CompanyNotFoundError,
    DetailFetchError,
    PostingClosedError,
    ScraperError,
)
from ats_scrapers.models import ATSType, EmploymentType, Job
from ats_scrapers.scrapers._details import (
    detail_request,
    json_text,
    response_error,
    transport_error,
    with_known,
)
from ats_scrapers.scrapers._engagement import engagement_from_label
from ats_scrapers.scrapers._public_page import PAGE_CHECK_ATTEMPTS, redirect_target
from ats_scrapers.scrapers._slug import require_host_label, require_http_url
from ats_scrapers.scrapers._source_timestamp import source_timestamp
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from typing import Any

    from pydantic import HttpUrl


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
        self._listing_url: str | None = None

    async def afetch(self) -> list[Job]:
        api_url = self._resolve_api_url()
        async with self.make_fetcher() as fetch:
            response = await fetch.request("GET", api_url, handled={403})
        if response.status_code == 403:
            await self._raise_if_site_gone(api_url)
            if API_DISABLED_MARKER in response.text:
                raise CompanyNotFoundError(
                    f"Recruitee board {self.company_slug!r} has its public API disabled"
                )
            raise ScraperError(
                f"RecruiteeScraper({self.company_slug!r}): {api_url} returned 403"
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise ScraperError(f"Recruitee returned non-JSON: {exc}") from exc
        offers = payload.get("offers") or []
        if offers and await self._site_is_closed(api_url):
            raise CompanyNotFoundError(
                f"Recruitee still lists offers for {self.company_slug!r}, "
                f"but its careers site is closed"
            )
        self._listing_url = response.url
        return [self._parse_offer(o) for o in offers if isinstance(o, dict)]

    def get_details(self, job: Job) -> Job:
        """Read one offer by its native id on the configured listing host.

        An offer without an id can pass if its numeric fallback slug differs from its public slug.

        The API's not-found answer is board-relative. A moved board can
        give the same answer. It raises :class:`PostingClosedError`. Other
        failures raise :class:`DetailFetchError`.
        """
        url = str(job.url)
        response = None
        try:
            url = self._offer_url(job)
            response = detail_request(self, url, follow_redirects=False, preserve_status=True)
            if response.status_code == 404 and response.json() == {"error": "Not Found"}:
                raise PostingClosedError(f"Recruitee offer {job.ats_id} not found: {url}")
            if response.status_code != 200:
                raise response_error("Recruitee", url, response, error_code=json_text(response, "code"))
            payload = response.json()
            offer = payload.get("offer") if isinstance(payload, dict) else None
            if (
                not isinstance(offer, dict)
                or any(key in payload or key in offer for key in ("error", "errors"))
                or str(offer.get("id")) != job.ats_id
                or offer.get("status") != "published"
                or not isinstance(offer.get("title"), str)
                or not offer["title"].strip()
            ):
                raise response_error("Recruitee", url, response, reason="no matching published offer")
            if not any(offer.get(key) for key in ("careers_url", "careers_apply_url", "slug")):
                offer = {**offer, "careers_url": str(job.url)}
            read = self._parse_offer(offer)
            if read.posted_at is not None and read.posted_at.tzinfo is None:
                read.posted_at = read.posted_at.replace(tzinfo=UTC)
            if not offer.get("company_name"):
                read.company = job.company
            if job.raw and read.raw == {"recruitee_offer_url": url}:
                read.raw = {**deepcopy(job.raw), **read.raw}
            stated = set()
            if read.url != job.url or "careers_apply_url" in offer:
                stated.add("apply_url")
            if offer.get("locations"):
                stated.update(("location", "locations", "country_iso", "region", "lat", "lon"))
            elif "country_code" in offer:
                stated.add("country_iso")
                if read.country_iso != job.country_iso:
                    stated.update(("locations", "region", "lat", "lon"))
            if "employment_type_code" in offer or "employment_type" in offer:
                stated.update(("employment_type", "engagement_type"))
            if any(value is not None for value in (read.salary_min, read.salary_max, read.salary_currency)):
                stated.update((
                    "salary_min", "salary_max", "salary_currency", "salary_period",
                    "salary_summary", "compensation_components",
                ))
            return with_known(read, job, stated=stated)
        except (PostingClosedError, DetailFetchError):
            raise
        except Exception as exc:
            if response is None:
                raise transport_error("Recruitee", url, exc) from exc
            raise response_error("Recruitee", url, response, reason="an unreadable response") from exc

    def _native_offer_url(self, offer_id: str) -> str | None:
        api = urlsplit(self._listing_url or self._resolve_api_url())
        if (
            not re.fullmatch(r"[1-9][0-9]*", offer_id)
            or api.path.rstrip("/") != "/api/offers"
            or api.query
            or api.fragment
        ):
            return None
        return f"{api.scheme}://{api.netloc.lower()}/api/offers/{offer_id}"

    def _offer_url(self, job: Job) -> str:
        url = self._native_offer_url(job.ats_id or "")
        if not url or not _matches_offer_page(job, url):
            raise DetailFetchError(
                f"Recruitee job has no matching offer id or page on {self.company_slug}: {job.url}",
                status_code=None,
                url=str(job.url),
            )
        return url

    def get_description(self, job: Job) -> str | None:
        """Recruitee includes the description and requirements in its listing."""
        return job.description

    async def _site_redirect(self, api_url: str) -> tuple[str, str | None]:
        site_url = api_url.removesuffix("/api/offers") + "/"
        async with self.make_fetcher(
            follow_redirects=False, retries=PAGE_CHECK_ATTEMPTS
        ) as fetch:
            return site_url, await redirect_target(fetch, site_url)

    async def _site_is_closed(self, api_url: str) -> bool:
        """Recruitee sends a closed careers site to its own "not hosted" page."""
        _, target = await self._site_redirect(api_url)
        return target is not None and CLOSED_SITE_MARKER in target

    async def _raise_if_site_gone(self, api_url: str) -> None:
        """Explain a 403 by a careers site that no longer exists.

        Either Recruitee closed it, or the employer's own careers domain now
        sends readers to another job site. A ``*.recruitee.com`` board that
        redirects to the employer's domain is normal, so only custom domains
        count as moved.
        """
        site_url, target = await self._site_redirect(api_url)
        if target is None:
            return
        if CLOSED_SITE_MARKER in target:
            raise CompanyNotFoundError(
                f"Recruitee careers site of {self.company_slug!r} is closed"
            )
        site_host = urlparse(site_url).hostname or ""
        moved_to = urlparse(target).hostname
        if (
            not _is_recruitee_host(site_host)
            and moved_to
            and moved_to != site_host
            and not _is_recruitee_host(moved_to)
        ):
            raise CompanyNotFoundError(
                f"Recruitee careers site {site_url} now redirects to {moved_to}"
            )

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
        place = offer.get("location")
        loc_obj = place if isinstance(place, dict) else {}

        url = offer.get("careers_url") or offer.get("careers_apply_url") or _fallback_url(self.company_slug, offer)
        apply_url = offer.get("careers_apply_url")

        is_remote = None
        if isinstance(offer.get("remote"), bool):
            is_remote = offer["remote"]

        commitment = offer.get("category") or offer.get("schedule")
        salary_obj = offer.get("salary") if isinstance(offer.get("salary"), dict) else {}

        raw: dict[str, Any] = {}
        # Link custom careers domains to the listing board and detect changed ids.
        if native_url := self._native_offer_url(str(offer.get("id") or "")):
            raw["recruitee_offer_url"] = native_url
        for k in ("category", "experience", "education", "tags", "industry",
                  "function", "kind", "schedule", "employment_type", "employment_type_code"):
            v = offer.get(k)
            if v:
                raw[k] = v

        return Job(
            url=cast("HttpUrl", url),
            title=offer.get("title") or offer.get("position") or "Untitled",
            company=offer.get("company_name") or self.company_slug,
            ats_type=ATSType.RECRUITEE,
            ats_id=str(offer.get("id") or offer.get("slug") or ""),
            location=location,
            country_iso=_country_iso(offer),
            lat=_to_float(offer.get("lat") or loc_obj.get("lat")),
            lon=_to_float(offer.get("lng") or loc_obj.get("lng")),
            is_remote=is_remote,
            employment_type=_map_employment_type(offer.get("employment_type_code") or offer.get("employment_type")),
            engagement_type=engagement_from_label(offer.get("employment_type_code") or offer.get("employment_type")),
            department=offer.get("department") or offer.get("department_name"),
            commitment=commitment if isinstance(commitment, str) else None,
            apply_url=cast("HttpUrl", apply_url) if isinstance(apply_url, str) and apply_url != url else None,
            salary_min=_to_float(salary_obj.get("min")) if salary_obj else None,
            salary_max=_to_float(salary_obj.get("max")) if salary_obj else None,
            salary_currency=salary_obj.get("currency") if salary_obj else None,
            description=_compose_description(offer),
            posted_at=_parse_iso(offer.get("created_at") or offer.get("published_at")),
            source_created_at=source_timestamp(offer.get("created_at")),
            source_updated_at=source_timestamp(offer.get("updated_at")),
            fetched_at=datetime.now(UTC),
            raw=raw or None,
        )


# Where Recruitee sends visitors of a careers site that is no longer hosted.
CLOSED_SITE_MARKER = "recruitee.com/careers_not_hosted"
# What /api/offers answers (403) when the employer turned the public feed off.
API_DISABLED_MARKER = "Public API disabled"

_EMPLOYMENT_MAP: dict[str, EmploymentType] = {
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


def _matches_offer_page(job: Job, offer_url: str) -> bool:
    page = urlsplit(str(job.url))
    match = re.fullmatch(r"/o/([^/]+)/?", page.path)
    slug = unquote(match[1]).strip() if match else ""
    # Reject all numeric slugs, including the listing fallback /o/{ats_id}.
    if not slug or "/" in slug or slug.isdigit():
        return False

    api = urlsplit(offer_url)
    raw = job.raw or {}
    if page.scheme == api.scheme and page.netloc == api.netloc:
        return raw.get("recruitee_offer_url", offer_url) == offer_url

    # A listing or a previous detail read must link the custom domain to this offer.
    return (
        raw.get("recruitee_offer_url") == offer_url
        and page.scheme == "https"
        and page.netloc == page.hostname
        and _is_recruitee_host(page.hostname) != _is_recruitee_host(api.hostname or "")
    )


def _is_recruitee_host(host: str) -> bool:
    return host == "recruitee.com" or host.endswith(".recruitee.com")


def _map_employment_type(value: object) -> EmploymentType | None:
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
    location = offer.get("location")
    if isinstance(location, str) and location.strip():
        return location.strip()
    parts = [offer.get("city"), offer.get("state_code"), offer.get("country_code")]
    formatted = ", ".join(p for p in parts if p)
    return formatted or None


def _country_iso(offer: dict[str, Any]) -> str | None:
    """The one ``country_code`` the ``locations`` entries that carry one
    share (``None`` when they differ), else the offer-level ``country_code``."""
    locations = offer.get("locations")
    entries = locations if isinstance(locations, list) else []
    for values in (
        [loc.get("country_code") for loc in entries if isinstance(loc, dict)],
        [offer.get("country_code")],
    ):
        codes = {
            value.strip().upper()
            for value in values
            if isinstance(value, str)
            and len(value.strip()) == 2
            and value.strip().isascii()
            and value.strip().isalpha()
        }
        if codes:
            return codes.pop() if len(codes) == 1 else None
    return None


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
