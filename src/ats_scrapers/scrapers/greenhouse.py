"""Greenhouse scraper.

Greenhouse exposes a public JSON board at:
    https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true&pay_transparency=true

The most permissive ATS API — no auth, no rate limits in practice. The
``content=true`` flag inflates the response with full job descriptions
(HTML-encoded entities — we decode + strip tags). ``pay_transparency=true``
adds ``pay_input_ranges``, the pay ranges the description also shows. The board exposes
first publication and the last update as separate job post attributes.

The list response also carries ``departments`` (array of named groups)
and ``offices`` (locations the role is open in). Employment type is
NOT in the list response — Greenhouse doesn't expose it on the public
board API, only via the authenticated harvest API.
"""

from __future__ import annotations

import html as html_mod
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from urllib.parse import quote

import httpx

from ats_scrapers.exceptions import DetailFetchError
from ats_scrapers.models import ATSType, CompensationComponent, Job
from ats_scrapers.scrapers._conditional import conditional_get, response_validators
from ats_scrapers.scrapers._details import (
    detail_request,
    json_text,
    response_error,
    stated_pay,
    transport_error,
    with_known,
)
from ats_scrapers.scrapers._source_timestamp import source_timestamp
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from typing import Any

    from ats_scrapers.models import SalaryPeriod

# ``content=true`` opts the API into returning the full HTML description
# in each job entry. The flag adds ~5x to the response size but saves
# us per-job detail fetches across ~3,000 boards.
API_TEMPLATE = (
    "https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true&pay_transparency=true"
)
# Board metadata. ``name`` is the employer's display name ("Stripe"); each
# listed job also carries ``company_name``, used when this request fails.
BOARD_TEMPLATE = "https://boards-api.greenhouse.io/v1/boards/{slug}"
# One posting, in the shape of a listing entry.
DETAIL_TEMPLATE = "https://boards-api.greenhouse.io/v1/boards/{slug}/jobs/{job_id}?pay_transparency=true"

_TAG_RE = re.compile(r"<[^>]+>")
# Attributes pasted in from word processors, often most of a long description.
_STYLING_RE = re.compile(r"""\s(?:style|class|data-[\w-]+)=(?:"[^"]*"|'[^']*')""")

# A pay range's title that names something other than the base pay: on-target
# earnings, a bonus, a rate per visit ("Routine Assessment Rate").
_NOT_BASE_PAY = re.compile(
    r"\b(?:OTE|on[- ]target|target earnings|total|commissions?|bonus(?:es)?|incentives?|variable|equity|stipend"
    r"|allowance|differential|(?:assessment|clinical|visit|session|shift) rate|(?:shift|visit) rate of pay)\b",
    re.IGNORECASE,
)
# "Annual base salary range (excluding bonus)" is base pay.
_LEFT_OUT = re.compile(r"\b(?:excluding|excludes|not including|exclusive of)\b.*", re.IGNORECASE)
_HOURLY = re.compile(r"\b(?:hourly|per hour)\b", re.IGNORECASE)
_ANNUAL = re.compile(r"\b(?:annual|annually|yearly|per year|per annum)\b", re.IGNORECASE)
_MONTHLY = re.compile(r"\b(?:monthly|per month)\b", re.IGNORECASE)
# "Estimated Hourly Pay Range" also heads yearly amounts.
_HOURLY_CEILING = 1_000
_MONTHLY_CEILING = 50_000


def _posting_company(item: dict[str, Any]) -> str | None:
    """The employer a posting names: used when the board name cannot be read."""
    name = item.get("company_name")
    return name.strip() if isinstance(name, str) and name.strip() else None


@ScraperRegistry.register(ATSType.GREENHOUSE)
class GreenhouseScraper(BaseScraper):
    ats = ATSType.GREENHOUSE
    conditional_reads = True

    def __init__(self, company_slug: str, *, company_name: str | None = None, **kwargs: Any) -> None:
        super().__init__(company_slug, **kwargs)
        #: Display name. Read from the board when not given; falls back
        #: to the slug if the board endpoint fails.
        self.company_name = (company_name or "").strip() or None

    async def afetch(self) -> list[Job]:
        url = API_TEMPLATE.format(slug=self.company_slug)
        async with self.make_fetcher() as fetch:
            response = await conditional_get(fetch, url, self.validators)
            payload = response.json()
            items = payload.get("jobs", [])
            if items and not self.company_name:
                self.company_name = await self._board_name(fetch)
        jobs = [self._parse_job(item) for item in items]
        self.validators = response_validators(response)
        return jobs

    async def _board_name(self, fetch: Any) -> str | None:
        try:
            board = await fetch.get_json(BOARD_TEMPLATE.format(slug=self.company_slug))
        except Exception:  # cosmetic field: never fail a scrape over it
            return None
        name = board.get("name") if isinstance(board, dict) else None
        return name.strip() if isinstance(name, str) and name.strip() else None

    def get_details(self, job: Job) -> Job:
        """Read ``job``'s posting again and return a filled copy, parsed as
        the listing parses it. Raises :class:`DetailFetchError` on any
        failure, status 404 once the posting is taken down; never mutates
        ``job``."""
        item, read = self._read_posting(job)
        company = self.company_name or _posting_company(item) or job.company
        return with_known(read.model_copy(update={"company": company}), job, stated=stated_pay(read))

    def get_description(self, job: Job) -> str | None:
        """The listing carries descriptions; a job without one is read again."""
        if job.description:
            return job.description
        try:
            return self._read_posting(job)[1].description
        except DetailFetchError:
            return None

    def _read_posting(self, job: Job) -> tuple[dict[str, Any], Job]:
        """GET one posting and parse it. One request, no retry."""
        job_id = (job.ats_id or "").strip()
        if not (job_id.isascii() and job_id.isdigit()):
            raise DetailFetchError(
                f"Greenhouse job has no numeric ats_id: {job.ats_id!r}",
                status_code=None,
                url=str(job.url),
            )
        url = DETAIL_TEMPLATE.format(slug=quote(self.company_slug, safe=""), job_id=job_id)
        try:
            response = detail_request(self, url)
        except httpx.HTTPError as exc:
            raise transport_error("Greenhouse", url, exc) from exc
        # A posting taken down answers 404 {"status":404,"error":"Job not found"},
        # and so does every posting of a board taken down: no closed marker exists.
        if response.status_code != 200:
            error = json_text(response, "error")
            reason = f"{response.status_code} {error}" if error else None
            raise response_error("Greenhouse", url, response, reason=reason)
        try:
            item = response.json()
        except ValueError as exc:
            content_type = response.headers.get("Content-Type", "unknown")
            raise response_error(
                "Greenhouse", url, response, reason=f"non-JSON (content-type {content_type})"
            ) from exc
        title = item.get("title") if isinstance(item, dict) else None
        if not (
            isinstance(item, dict)
            and str(item.get("id")) == job_id
            and isinstance(title, str)
            and title.strip()
            and isinstance(item.get("absolute_url"), str)
        ):
            # A posting is live only when its own answer names it: its id and title.
            raise response_error(
                "Greenhouse", url, response, reason="a payload that does not name the posting"
            )
        try:
            return item, self._parse_job(item)
        except (AttributeError, TypeError, ValueError) as exc:  # ValidationError included
            raise response_error("Greenhouse", url, response, reason="a malformed posting") from exc

    def _parse_job(self, item: dict[str, Any]) -> Job:
        offices = item.get("offices") or []
        departments = item.get("departments") or []
        first_dept = next(
            (d.get("name") for d in departments if isinstance(d, dict) and d.get("name")),
            None,
        )
        metadata = item.get("metadata") or []
        # Greenhouse "metadata" is a list of {name, value, value_type} dicts —
        # custom fields the employer set. Capture verbatim in ``raw``.
        raw: dict[str, Any] = {}
        if metadata:
            raw["metadata"] = metadata
        if departments:
            raw["departments"] = [d.get("name") for d in departments if isinstance(d, dict)]
        if offices:
            raw["offices"] = [o.get("name") for o in offices if isinstance(o, dict)]
        if item.get("internal_job_id") is not None:
            raw["internal_job_id"] = item["internal_job_id"]

        # Greenhouse's ``content`` is HTML-encoded twice on the public
        # API (the entities are escaped, then the whole string wrapped):
        # ``&lt;h2&gt;`` etc. We unescape once, then strip tags to plain
        # text for storage.
        description = _clean_description(item.get("content"))

        # Historical posted_at fallback for boards missing first publication.
        posted_at = _parse_iso(item.get("first_published")) or _parse_iso(
            item.get("updated_at")
        )

        # ``requisition_id`` is sometimes a placeholder ("See Opening
        # ID", "TBD"); only keep when it looks like a real identifier.
        req_raw = item.get("requisition_id")
        requisition_id: str | None = None
        if isinstance(req_raw, (str, int)):
            req_str = str(req_raw).strip()
            if req_str and req_str.lower() not in (
                "see opening id", "tbd", "n/a", "tba",
            ):
                requisition_id = req_str

        components = _pay_components(item.get("pay_input_ranges"))

        return Job(
            url=item["absolute_url"],
            title=item["title"],
            company=self.company_name or _posting_company(item) or self.company_slug,
            ats_type=ATSType.GREENHOUSE,
            ats_id=str(item["id"]),
            location=(item.get("location") or {}).get("name"),
            department=first_dept,
            description=description,
            requisition_id=requisition_id,
            posted_at=posted_at,
            source_updated_at=source_timestamp(item.get("updated_at")),
            fetched_at=datetime.now(UTC),
            raw=raw or None,
            compensation_components=components or None,
            **_base_pay(components),
        )


def _pay_components(ranges: object) -> list[CompensationComponent]:
    """The posting's pay ranges, each under the title the employer gave it."""
    components: list[CompensationComponent] = []
    for entry in ranges if isinstance(ranges, list) else []:
        if not isinstance(entry, dict):
            continue
        low, high = (_amount(entry.get(key)) for key in ("min_cents", "max_cents"))
        currency = entry.get("currency_type")
        if low is None or high is None or low > high or not (isinstance(currency, str) and len(currency) == 3):
            continue
        title = " ".join(str(entry.get("title") or "").split())
        period: SalaryPeriod | None = None
        if _HOURLY.search(title) and high < _HOURLY_CEILING:
            period = "HOUR"
        elif _ANNUAL.search(title) and low >= _HOURLY_CEILING:
            period = "YEAR"
        elif _MONTHLY.search(title) and low >= _HOURLY_CEILING and high < _MONTHLY_CEILING:
            period = "MONTH"
        component = CompensationComponent(
            kind="other" if _NOT_BASE_PAY.search(_LEFT_OUT.sub("", title)) else "base_salary",
            source_label=title or None,
            unit="money",
            currency=currency.upper(),
            period=period,
            minimum=low,
            maximum=high,
        )
        if component not in components:
            components.append(component)
    return components


def _base_pay(components: list[CompensationComponent]) -> dict[str, Any]:
    """The salary fields: from the lowest to the highest base pay when the
    ranges, one per region or level, are in one currency and one period. A
    range of unknown period counts as the others' when its amounts meet theirs."""
    base = [component for component in components if component.kind == "base_salary"]
    currencies = {component.currency for component in base}
    periods = {component.period for component in base if component.period}
    if len(currencies) != 1 or len(periods) > 1:
        return {}
    if periods and not all(component.period or any(_meet(component, known) for known in base if known.period)
                           for component in base):
        return {}
    return {
        "salary_min": min(component.minimum for component in base if component.minimum is not None),
        "salary_max": max(component.maximum for component in base if component.maximum is not None),
        "salary_currency": currencies.pop(),
        "salary_period": periods.pop() if periods else None,
    }


def _meet(one: CompensationComponent, other: CompensationComponent) -> bool:
    return (one.minimum or 0) <= (other.maximum or 0) and (other.minimum or 0) <= (one.maximum or 0)


def _amount(cents: object) -> float | None:
    if isinstance(cents, bool) or not isinstance(cents, (int, float)) or cents <= 0:
        return None
    return cents / 100


def _clean_description(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    # Greenhouse double-encodes ``content``: ``<div>`` shows up as
    # ``&lt;div&gt;``. Unescape once to recover real HTML; then leave the
    # tags in place so the post-scrape markdownify step can preserve
    # paragraph breaks, bullet lists, and headings. The previous brutal
    # tag-strip collapsed the body into a single space-separated blob,
    # losing all visual structure.
    text = html_mod.unescape(value).strip()
    if len(text) > 25_000:
        # Styling would otherwise push the end of the posting past the cap.
        text = _STYLING_RE.sub("", text)
    return text[:25_000] or None


def _parse_iso(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
