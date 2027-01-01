"""Pinpoint (pinpointhq.com) careers scraper.

Pinpoint exposes a single public, unauthenticated JSON endpoint per tenant:

    GET https://{slug}.pinpointhq.com/postings.json

Returns ``{"data": [{"id": "...", "title": "...", "url": "...",
"location": {"city": ..., "name": ..., "province": ...},
"compensation_minimum": ..., "compensation_maximum": ...,
"compensation_currency": "USD", "compensation_frequency": "yearly",
"workplace_type": "remote"|"hybrid"|"onsite", "employment_type": "full_time"|...,
"job": {"department": {"name": ...}}}]}`` — every active posting in one
response, no pagination.

The advert's HTML is split across ``description`` plus three more
sections — ``key_responsibilities``, ``skills_knowledge_expertise`` and
``benefits`` — each with the employer's own heading in
``<field>_header``. We join them into ``Job.description``.

The answer carries no date. The site's RSS feed, one more request per tenant,
gives the day each job was published:

    GET https://{slug}.pinpointhq.com/en/jobs.xml

Its items are jobs, by the ``job.id`` of the postings. A job can have several
postings, each published on its own day: those keep ``posted_at`` empty.

Tenants without an active Pinpoint careers site return 404. Locale variants
(``/fr/postings.json``) are supported but we always pull English.
"""

from __future__ import annotations

import logging
import re
from collections import Counter
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING, ClassVar
from xml.etree import ElementTree as ET

from ats_scrapers.exceptions import CompanyNotFoundError, ScraperError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers._company_website import jsonld_organization_url, with_company_website
from ats_scrapers.scrapers._conditional import conditional_get, response_validators
from ats_scrapers.scrapers._engagement import engagement_from_label
from ats_scrapers.scrapers._job_places import workplace_type
from ats_scrapers.scrapers._slug import require_host_label
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from collections.abc import Iterable
    from typing import Any

    from ats_scrapers.fetch import Fetcher

API_TEMPLATE = "https://{slug}.pinpointhq.com/postings.json"
FEED_TEMPLATE = "https://{slug}.pinpointhq.com/en/jobs.xml"
logger = logging.getLogger(__name__)

# Tenants without an active careers site 3xx-redirect to the marketing
# site — that's a "not found", not an error, so the shared Fetcher hands
# these statuses back to us unmapped.
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
HTML_TAG_RE = re.compile(r"<[^>]+>")
WHITESPACE_RE = re.compile(r"\s+")
MAX_DESCRIPTION_LEN = 25_000
_POSTING = re.compile(
    r"/(?:[a-z]{2}(?:-[a-z]{2})?/)?postings/"
    r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}/?", re.IGNORECASE
)

# Pinpoint sometimes prefixes the employment-type code with the
# contract status (``permanent_full_time``, ``permanent_part_time``,
# ``fixed_term_full_time``…). We collapse the prefix and then match
# against the canonical FT/PT/CONTRACT/etc. codes.
_TYPE_MAP = {
    "full_time": "FULL_TIME",
    "part_time": "PART_TIME",
    "contract": "CONTRACT",
    "fixed_term": "CONTRACT",
    "fixed_term_full_time": "CONTRACT",
    "fixed_term_part_time": "CONTRACT",
    "freelance": "CONTRACT",
    "intern": "INTERN",
    "internship": "INTERN",
    "trainee": "INTERN",
    "apprentice": "INTERN",
    "apprenticeship": "INTERN",
    "temporary": "TEMPORARY",
    "casual": "TEMPORARY",
    "seasonal": "TEMPORARY",
    "permanent_full_time": "FULL_TIME",
    "permanent_part_time": "PART_TIME",
    "permanent": "FULL_TIME",
}

# Sections appended after ``description``, in this order, each
# paired with the field holding its heading.
_DESCRIPTION_SECTIONS = (
    ("key_responsibilities", "key_responsibilities_header"),
    ("skills_knowledge_expertise", "skills_knowledge_expertise_header"),
    ("benefits", "benefits_header"),
)

_PERIOD_MAP = {
    "yearly": "YEAR",
    "monthly": "MONTH",
    "weekly": "WEEK",
    "daily": "DAY",
    "hourly": "HOUR",
}


@ScraperRegistry.register(ATSType.PINPOINT)
class PinpointScraper(BaseScraper):
    """Pinpoint scraper. ``company_slug`` is the tenant subdomain
    (e.g. ``"workwithus"`` → ``https://workwithus.pinpointhq.com/postings.json``).
    Set ``fetch_company_website=True`` to read the employer's website from
    one posting on this tenant's own Pinpoint host.
    """

    ats = ATSType.PINPOINT
    conditional_reads = True

    default_headers: ClassVar[dict[str, str]] = {
        "User-Agent": "Mozilla/5.0",
        "Accept": "application/json",
    }

    def __init__(
        self,
        company_slug: str,
        *,
        timeout: float = 30.0,
        include_descriptions: bool = True,
        proxy: str | None = None,
        fetch_company_website: bool = False,
        validators: dict[str, str] | None = None,
    ) -> None:
        super().__init__(
            company_slug,
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=proxy,
            validators=validators,
        )
        self.fetch_company_website = fetch_company_website
        self.company_slug = require_host_label(
            company_slug, provider="PinpointScraper"
        )

    async def afetch(self) -> list[Job]:
        url = API_TEMPLATE.format(slug=self.company_slug)
        async with self.make_fetcher(follow_redirects=False) as fetch:
            response = await conditional_get(fetch, url, self.validators, handled=_REDIRECT_STATUSES)
            if response.status_code in _REDIRECT_STATUSES:
                raise CompanyNotFoundError(
                    f"Pinpoint tenant has no active careers site: {self.company_slug}"
                )
            try:
                payload = response.json()
            except ValueError as exc:
                raise ScraperError(
                    f"Pinpoint returned malformed JSON for {self.company_slug}: {exc}"
                ) from exc
            data = payload.get("data") if isinstance(payload, dict) else None
            if not isinstance(data, list):
                raise ScraperError(
                    f"Pinpoint returned unexpected payload for {self.company_slug}"
                )
            jobs: dict[str, Job] = {}
            job_ids: dict[str, str] = {}
            for item in data:
                if not isinstance(item, dict):
                    continue
                job = self._parse_posting(item)
                if job is None or job.ats_id is None or job.ats_id in jobs:
                    continue
                jobs[job.ats_id] = job
                job_ids[job.ats_id] = _job_id(item)
            # Postings left out above count too: the feed's day may be theirs.
            postings = Counter(
                job_id
                for _, job_id in {
                    (str(item.get("id")), _job_id(item)) for item in data if isinstance(item, dict)
                }
            )
            undated = {
                job_ids[ats_id]: job
                for ats_id, job in jobs.items()
                if job.posted_at is None and job_ids[ats_id] and postings[job_ids[ats_id]] == 1
            }
            if undated:
                published = await self._published(fetch)
                for job_id, job in undated.items():
                    job.posted_at = published.get(job_id)
        if self.fetch_company_website and jobs:
            with_company_website(jobs.values(), await self._website(jobs.values()))
        self.validators = response_validators(response)
        return list(jobs.values())

    async def _website(self, jobs: Iterable[Job]) -> str | None:
        """One optional read. Never follow a posting off this tenant's host."""
        host = f"{self.company_slug.lower()}.pinpointhq.com"
        for job in jobs:
            path = job.url.path or ""
            if job.url.host != host or not _POSTING.fullmatch(path):
                continue
            try:
                async with self.make_fetcher(retries=1, follow_redirects=False) as fetch:
                    response = await fetch.request(
                        "GET", f"https://{host}{path}", headers={"Accept": "text/html"},
                        handled=frozenset(range(300, 600)),
                    )
            except ScraperError as exc:
                logger.warning("Pinpoint (%s) website not read: %s", self.company_slug, exc)
                return None
            if response.status_code != 200:
                return None
            posting_id = path.rstrip("/").rsplit("/", 1)[-1]
            return jsonld_organization_url(response.text, posting_id=posting_id)
        return None

    async def _published(self, fetch: Fetcher) -> dict[str, datetime]:
        """The day each job of the feed was published, by job id. A job given
        two different dates has none, and a feed that fails gives none: the
        jobs are kept without a date."""
        try:
            feed = await fetch.get_text(
                FEED_TEMPLATE.format(slug=self.company_slug),
                headers={"Accept": "application/rss+xml, application/xml"},
            )
            items = ET.fromstring(feed).findall("./channel/item")
        except (ScraperError, ET.ParseError) as exc:
            logger.warning("Pinpoint (%s) feed not read: %s", self.company_slug, exc)
            return {}
        published: dict[str, set[datetime]] = {}
        for item in items:
            job_id = (item.findtext("guid") or "").rstrip("/").rsplit("/", 1)[-1]
            try:
                day = parsedate_to_datetime(item.findtext("pubDate") or "")
                if job_id and day.tzinfo is not None:
                    published.setdefault(job_id, set()).add(day.astimezone(UTC))
            except (OverflowError, ValueError):
                continue
        return {job_id: days.pop() for job_id, days in published.items() if len(days) == 1}

    def _parse_posting(self, item: dict[str, Any]) -> Job | None:
        ats_id = str(item.get("id") or "").strip()
        title = (item.get("title") or "").strip()
        url = item.get("url")
        if not ats_id or not title or not url:
            return None

        comp_currency = item.get("compensation_currency")
        comp_min = _to_float(item.get("compensation_minimum"))
        comp_max = _to_float(item.get("compensation_maximum"))
        comp_period = _PERIOD_MAP.get(
            (item.get("compensation_frequency") or "").lower()
        )
        if not item.get("compensation_visible"):
            # Pinpoint surfaces compensation only when the recruiter has chosen
            # to make it public; otherwise the numeric fields can leak internal
            # band data. Respect the visibility flag.
            comp_min = comp_max = None
            comp_currency = None
            comp_period = None

        job_meta = item.get("job") if isinstance(item.get("job"), dict) else {}
        dept = job_meta.get("department") if isinstance(job_meta, dict) else None
        department = (
            dept.get("name") if isinstance(dept, dict) and dept.get("name") else None
        )

        raw: dict[str, Any] = {}
        for k in ("employment_type", "workplace_type", "experience_level", "office",
                  "schedule", "tags", "remote_country_restriction"):
            v = item.get(k)
            if v:
                raw[k] = v

        return Job(
            url=url,
            title=title,
            company=self.company_slug,
            ats_type=ATSType.PINPOINT,
            ats_id=ats_id,
            location=_format_location(item.get("location")),
            is_remote=_extract_is_remote(item.get("workplace_type")),
            workplace_type=workplace_type(item.get("workplace_type")),
            employment_type=_map_employment_type(item.get("employment_type")),
            engagement_type=engagement_from_label(item.get("employment_type")),
            department=department,
            commitment=item.get("schedule") if isinstance(item.get("schedule"), str) else None,
            requisition_id=item.get("reference") if isinstance(item.get("reference"), str) else None,
            description=_html_unescape_for_desc(_assemble_description(item)),
            salary_currency=comp_currency,
            salary_min=comp_min,
            salary_max=comp_max,
            salary_period=comp_period,
            posted_at=_parse_iso(item.get("first_published_at")),
            fetched_at=datetime.now(UTC),
            raw=raw or None,
        )


def _job_id(item: dict[str, Any]) -> str:
    job = item.get("job")
    return str(job.get("id") or "") if isinstance(job, dict) else ""


def _map_employment_type(value: object) -> str | None:
    """Coerce Pinpoint's freeform ``employment_type`` to the canonical enum.

    Tries the full string first (``permanent_full_time`` → FULL_TIME),
    then falls through to suffix matches (``permanent_full_time`` →
    look up ``full_time``) so unprefixed and tenant-prefixed values
    both work.
    """
    if not isinstance(value, str):
        return None
    norm = value.strip().lower()
    if not norm:
        return None
    if norm in _TYPE_MAP:
        return _TYPE_MAP[norm]
    # Try stripping known prefixes like ``permanent_`` / ``fixed_term_``.
    for prefix in ("permanent_", "fixed_term_", "regular_"):
        if norm.startswith(prefix):
            tail = norm[len(prefix):]
            if tail in _TYPE_MAP:
                return _TYPE_MAP[tail]
    # Last-resort: substring match.
    for needle, mapped in _TYPE_MAP.items():
        if needle in norm:
            return mapped
    return None


def _format_location(value: object) -> str | None:
    if not isinstance(value, dict):
        return None
    name = value.get("name")
    if isinstance(name, str) and name.strip():
        # `name` is the user-visible label ("Remote", "London", "London, UK").
        return name.strip()
    parts = [
        str(value[k]).strip()
        for k in ("city", "province", "country")
        if isinstance(value.get(k), str) and value.get(k).strip()
    ]
    return ", ".join(parts) or None


def _extract_is_remote(workplace_type: object) -> bool | None:
    if not isinstance(workplace_type, str):
        return None
    wt = workplace_type.strip().lower()
    if wt == "remote":
        return True
    if wt in ("onsite", "on_site", "office"):
        return False
    return None


def _assemble_description(item: dict[str, Any]) -> str:
    """Join ``description`` with the sections that follow it, each under
    its own ``<h3>`` heading (the same shape as Lever's ``lists[]``)."""
    intro = item.get("description")
    parts: list[str] = [intro] if isinstance(intro, str) and intro.strip() else []
    for body_key, header_key in _DESCRIPTION_SECTIONS:
        body = item.get(body_key)
        if not isinstance(body, str) or not body.strip():
            continue
        header = item.get(header_key)
        if isinstance(header, str) and header.strip():
            parts.append(f"<h3>{header.strip()}</h3>\n{body.strip()}")
        else:
            parts.append(body.strip())
    return "\n\n".join(parts)


def _html_unescape_for_desc(value: object, *, cap: int = 25_000) -> str | None:
    """Unescape HTML entities and trim/cap, but keep tags intact so the
    post-scrape markdownify pass can preserve paragraph and list structure.
    Replaces the legacy _strip_html/_html_to_text path for descriptions
    only — title/company/salary fields still use the strip variant."""
    import html as _h
    if not isinstance(value, str):
        return None
    out = _h.unescape(value).strip()
    if not out:
        return None
    return out[:cap]


def _html_to_text(value: object) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    text = HTML_TAG_RE.sub(" ", value)
    text = WHITESPACE_RE.sub(" ", text).strip()
    if not text:
        return None
    return text[:MAX_DESCRIPTION_LEN]


def _to_float(value: object) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _parse_iso(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
