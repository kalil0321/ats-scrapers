"""Lever scraper.

Lever exposes a public JSON board at:
    https://api.lever.co/v0/postings/{slug}?mode=json

Single fetch returns every posting with rich fields:

* ``descriptionPlain`` — full plain-text job body (intro + sections).
* ``categories.commitment`` — "Full-time" / "Part-time" / "Internship" /
  "Contract"; we map to the canonical employment-type enum and keep
  the original string in ``commitment``.
* ``salaryRange`` — ``{min, max, currency, interval}`` when published.
* ``workplaceType`` — "remote" / "hybrid" / "onsite" → ``is_remote``.

No per-job fetch needed.

Lever hosts its customers in two regions that do not share data. A board
on ``jobs.lever.co`` is served by ``api.lever.co``; a board on
``jobs.eu.lever.co`` is served by ``api.eu.lever.co`` and answers 404 on
the other API. A slug says nothing about its region, so the region is given
with the slug: ``LeverScraper("acme", region="eu")``, or the board URL as
the slug (``https://jobs.eu.lever.co/acme``). A bare slug is the US region.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from urllib.parse import quote, unquote, urlparse

import httpx

from ats_scrapers.exceptions import (
    CompanyNotFoundError,
    DetailFetchError,
    NotModifiedError,
    PostingClosedError,
    ScraperError,
)
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers._conditional import conditional_get, response_validators
from ats_scrapers.scrapers._details import (
    detail_request,
    json_text,
    response_error,
    transport_error,
    with_known,
)
from ats_scrapers.scrapers._engagement import engagement_from_label
from ats_scrapers.scrapers._job_places import (
    distinct_places,
    job_location,
    places_text,
    workplace_type,
)
from ats_scrapers.scrapers._public_page import PAGE_CHECK_ATTEMPTS, page_is_gone
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from typing import Any

    from ats_scrapers.fetch import Fetcher, FetchResponse
    from ats_scrapers.models import EmploymentType, JobLocation, SalaryPeriod

API_TEMPLATE = "https://{host}/v0/postings/{slug}?mode=json"
# One posting, in the shape of a listing entry.
DETAIL_TEMPLATE = "https://{host}/v0/postings/{slug}/{posting_id}"
DEFAULT_REGION = "us"
# The two regions, each with its API host and its board host.
API_HOSTS = {"us": "api.lever.co", "eu": "api.eu.lever.co"}
BOARD_HOSTS = {"jobs.lever.co": "us", "jobs.eu.lever.co": "eu"}

_LEVER_INTERVAL_MAP: dict[str, SalaryPeriod] = {
    "1-YEAR": "YEAR",
    "PER-YEAR-SALARY": "YEAR",
    "1-MONTH": "MONTH",
    "1-WEEK": "WEEK",
    "1-DAY": "DAY",
    "1-HOUR": "HOUR",
    "PER-HOUR-WAGE": "HOUR",
    "PER-MONTH-SALARY": "MONTH",
    "PER-WEEK-SALARY": "WEEK",
    "PER-DAY-WAGE": "DAY",
    "YEAR": "YEAR",
    "MONTH": "MONTH",
    "WEEK": "WEEK",
    "DAY": "DAY",
    "HOUR": "HOUR",
}

# ``categories.commitment`` is a freeform string set by the employer.
# Map common variants to the canonical employment-type enum; keep the
# original string in ``commitment`` for downstream display.
_COMMITMENT_TO_EMPLOYMENT_TYPE: dict[str, EmploymentType] = {
    "full-time": "FULL_TIME",
    "fulltime": "FULL_TIME",
    "full time": "FULL_TIME",
    "regular": "FULL_TIME",
    # French for full-time and part-time: before "temp", which they contain.
    "temps plein": "FULL_TIME",
    "temps complet": "FULL_TIME",
    "temps partiel": "PART_TIME",
    "part-time": "PART_TIME",
    "parttime": "PART_TIME",
    "part time": "PART_TIME",
    "contract": "CONTRACT",
    "contractor": "CONTRACT",
    "consultant": "CONTRACT",
    "freelance": "CONTRACT",
    "fixed-term": "CONTRACT",
    "internship": "INTERN",
    "intern": "INTERN",
    "co-op": "INTERN",
    "temporary": "TEMPORARY",
    "temp": "TEMPORARY",
    "seasonal": "TEMPORARY",
}


@ScraperRegistry.register(ATSType.LEVER)
class LeverScraper(BaseScraper):
    """``company_slug`` is the board slug (``acme``) or the board URL
    (``https://jobs.eu.lever.co/acme``). ``region`` is ``"us"`` or ``"eu"``;
    left out, it is read from a board URL, else it is the US region."""

    ats = ATSType.LEVER
    conditional_reads = True

    def __init__(
        self,
        company_slug: str,
        *,
        region: str | None = None,
        timeout: float = 30.0,
        include_descriptions: bool = True,
        proxy: str | None = None,
        validators: dict[str, str] | None = None,
    ) -> None:
        super().__init__(
            company_slug,
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=proxy,
            validators=validators,
        )
        try:
            self.tenant, self.region = _parse_slug(company_slug, region)
        except ValueError as exc:
            raise ScraperError(str(exc)) from exc

    async def afetch(self) -> list[Job]:
        url = API_TEMPLATE.format(
            host=API_HOSTS[self.region], slug=quote(self.tenant, safe="")
        )
        async with self.make_fetcher() as fetch:
            try:
                response, closed = await self._listing(fetch, url)
            except CompanyNotFoundError as exc:
                if self.region != DEFAULT_REGION:
                    raise
                # The other region is not tried: the same slug can be
                # another company there.
                raise CompanyNotFoundError(
                    f"{exc} (no such board in Lever's US region; a board on "
                    f"jobs.eu.lever.co needs region='eu')"
                ) from exc
            payload = response.json()
        if payload and (closed or (closed is None and await self._board_page_is_gone())):
            raise CompanyNotFoundError(
                f"Lever still lists postings for {self.tenant!r}, "
                f"but its board page is closed"
            )
        if closed:  # the 304 stands: the board was empty and still is
            raise NotModifiedError(f"{url} not modified since the last read")
        jobs = [self._parse_job(item) for item in payload]
        self.validators = response_validators(response)
        return jobs

    async def _listing(self, fetch: Fetcher, url: str) -> tuple[FetchResponse, bool | None]:
        """The listing, and whether its board page is closed when a 304 made it known.

        Lever keeps listing the postings of a board whose page is closed, so a
        304 is checked as a full read is. A closed page needs the listing
        itself, as the page of an empty board is not checked: the validators of
        an empty board cost a HEAD and a GET more when its page answers 404.
        """
        try:
            return await conditional_get(fetch, url, self.validators), None
        except NotModifiedError:
            if not await self._board_page_is_gone():
                raise
        return await fetch.request("GET", url), True

    async def _board_page_is_gone(self) -> bool:
        async with self.make_fetcher(retries=PAGE_CHECK_ATTEMPTS) as probe:
            return await page_is_gone(probe, self._board_url())

    def _board_url(self, region: str | None = None) -> str:
        wanted = region or self.region
        host = next(h for h, found in BOARD_HOSTS.items() if found == wanted)
        return f"https://{host}/{quote(self.tenant, safe='')}"

    def get_details(self, job: Job) -> Job:
        """Read ``job``'s posting, then its board page, and return a filled
        copy, parsed as the listing parses it. Raises
        :class:`DetailFetchError` on any failure, status 404 once the
        posting is taken down, and :class:`PostingClosedError` when its
        board page is closed; never mutates ``job``."""
        region = self._job_region(job)
        read = self._read_posting(job, region)
        self._check_board_page(region, job)
        return with_known(read, job)

    def get_description(self, job: Job) -> str | None:
        """The listing carries descriptions; a job without one is read again."""
        if job.description:
            return job.description
        try:
            return self._read_posting(job, self._job_region(job)).description
        except DetailFetchError:
            return None

    def _job_region(self, job: Job) -> str:
        """The region of the board host in ``job.url``, where the posting
        lives whatever region the scraper was built with; else the scraper's."""
        host = (urlparse(str(job.url)).hostname or "").lower()
        return BOARD_HOSTS.get(host, self.region)

    def _read_posting(self, job: Job, region: str) -> Job:
        """GET one posting and parse it. No retry."""
        posting_id = (job.ats_id or "").strip()
        if not posting_id:
            raise DetailFetchError("Lever job has no ats_id", status_code=None, url=str(job.url))
        url = DETAIL_TEMPLATE.format(
            host=API_HOSTS[region],
            slug=quote(self.tenant, safe=""),
            posting_id=quote(posting_id, safe=""),
        )
        try:
            response = detail_request(self, url)
        except httpx.HTTPError as exc:
            raise transport_error("Lever", url, exc) from exc
        # A posting taken down answers 404 {"ok":false,"error":"Document not found"},
        # and so does every posting of a board taken down, or of the other region.
        if response.status_code != 200:
            error = json_text(response, "error")
            reason = f"{response.status_code} {error}" if error else None
            raise response_error("Lever", url, response, reason=reason)
        try:
            item = response.json()
        except ValueError as exc:
            content_type = response.headers.get("Content-Type", "unknown")
            raise response_error(
                "Lever", url, response, reason=f"non-JSON (content-type {content_type})"
            ) from exc
        if not (
            isinstance(item, dict)
            and item.get("id") == posting_id
            and all(isinstance(item.get(key), str) for key in ("text", "hostedUrl"))
            and item["text"].strip()
        ):
            # A posting is live only when its own answer names it: its id and title.
            raise response_error(
                "Lever", url, response, reason="a payload that does not name the posting"
            )
        try:
            return self._parse_job(item)
        except (AttributeError, TypeError, ValueError) as exc:  # ValidationError included
            raise response_error("Lever", url, response, reason="a malformed posting") from exc

    def _check_board_page(self, region: str, job: Job) -> None:
        """A board whose public page is closed (404) still serves its postings
        through the API. Unlike afetch's best-effort check, a page that cannot
        be read fails: a posting is not called open on a guess."""
        url = self._board_url(region)
        try:
            response = detail_request(self, url, method="HEAD")
        except httpx.HTTPError as exc:
            raise transport_error("Lever", url, exc) from exc
        if response.status_code == 404:
            raise PostingClosedError(
                f"Lever still serves posting {job.ats_id} of {self.tenant!r}, "
                f"but its board page is closed"
            )
        if not 200 <= response.status_code < 300:
            raise response_error(
                "Lever", url, response, reason=f"{response.status_code} on the board page"
            )

    def _parse_job(self, item: dict[str, Any]) -> Job:
        categories = item.get("categories") or {}
        commitment = categories.get("commitment")
        salary_range = item.get("salaryRange") or {}
        salary_min = salary_range.get("min")
        salary_max = salary_range.get("max")
        salary_currency = salary_range.get("currency")
        salary_interval = (salary_range.get("interval") or "").upper()
        salary_period = _LEVER_INTERVAL_MAP.get(salary_interval)

        # Map the freeform ``commitment`` text to our canonical
        # employment-type enum. Keep the original in ``commitment``.
        employment_type: EmploymentType | None = None
        if isinstance(commitment, str):
            norm = commitment.strip().lower()
            for key, mapped in _COMMITMENT_TO_EMPLOYMENT_TYPE.items():
                if key in norm:
                    employment_type = mapped
                    break

        # Description assembly. Lever's API exposes the body across multiple
        # fields: ``description`` (intro HTML) plus a separate ``lists``
        # array carrying the structured sections (Responsibilities,
        # Requirements, Compensation Details, etc.) as HTML chunks. The
        # ``descriptionPlain`` text-only field is shorter than ``description``
        # AND completely omits ``lists`` content, so previously preferring it
        # silently dropped 50–80% of each posting's body.
        #
        # Now we always concatenate the HTML intro with each lists section
        # (prefixing the section's heading) and leave the HTML for a
        # markdownify step to render as clean markdown.
        intro_html = item.get("description") or ""
        if not isinstance(intro_html, str):
            intro_html = ""
        sections = item.get("lists") or []
        parts: list[str] = []
        if intro_html.strip():
            parts.append(intro_html)
        for section in sections:
            if not isinstance(section, dict):
                continue
            heading = (section.get("text") or "").strip()
            content = (section.get("content") or "").strip()
            if not content:
                continue
            if heading:
                parts.append(f"<h3>{heading}</h3>\n{content}")
            else:
                parts.append(content)
        # The posting page ends with the salary note and the closing section.
        for key in ("salaryDescription", "additional"):
            closing = item.get(key)
            if isinstance(closing, str) and closing.strip():
                parts.append(closing)
        description: str | None = None
        if parts:
            assembled = "\n\n".join(parts)
            description = assembled.strip()[:25_000] or None
        elif isinstance(item.get("descriptionPlain"), str):
            # Last-ditch fallback: the legacy plain-text field. Rare —
            # only fires when both ``description`` and ``lists`` are empty.
            description = item["descriptionPlain"].strip()[:25_000] or None

        raw: dict[str, Any] = {}
        if categories:
            raw["categories"] = categories
        for k in ("workplaceType", "country", "tags", "additionalPlain"):
            v = item.get(k)
            if v:
                raw[k] = v

        is_remote = None
        source_mode = item.get("workplaceType")
        wp = source_mode.lower() if isinstance(source_mode, str) else None
        if wp == "remote":
            is_remote = True
        elif wp in {"on-site", "onsite", "in-office"}:
            is_remote = False
        # ``hybrid`` stays None — neither purely remote nor onsite.

        created_at = _parse_ms(item.get("createdAt"))
        places = _lever_places(categories, item.get("country"))
        return Job(
            url=item["hostedUrl"],
            title=item["text"],
            company=self.tenant,
            ats_type=ATSType.LEVER,
            ats_id=item["id"],
            location=places_text(categories.get("location"), places),
            locations=places,
            workplace_type=workplace_type(source_mode),
            country_iso=_country_iso(item.get("country")),
            department=categories.get("department"),
            team=categories.get("team"),
            commitment=commitment,
            employment_type=employment_type,
            engagement_type=engagement_from_label(commitment),
            description=description,
            apply_url=item.get("applyUrl"),
            is_remote=is_remote,
            salary_min=salary_min,
            salary_max=salary_max,
            salary_currency=salary_currency,
            salary_period=salary_period,
            posted_at=created_at,
            source_created_at=created_at,
            fetched_at=datetime.now(UTC),
            raw=raw or None,
        )




def _lever_places(categories: dict[str, Any], country: object) -> list[JobLocation] | None:
    primary = categories.get("location")
    labels = categories.get("allLocations")
    labels = list(labels) if isinstance(labels, list) else []
    if primary and primary not in labels:
        labels.insert(0, primary)
    return distinct_places(
        job_location(label, primary=(label == primary) if primary else None,
                     country_code=_country_iso(country) if label == primary else None)
        for label in labels if isinstance(label, str) and label.strip()
    )


def _parse_slug(value: str, region: str | None) -> tuple[str, str]:
    """``(tenant, region)`` from a board slug or a board URL."""
    raw = (value or "").strip()
    wanted = (region or "").strip().lower() or None
    if wanted is not None and wanted not in API_HOSTS:
        raise ValueError(
            f"Lever region must be one of {sorted(API_HOSTS)}, got {region!r}"
        )
    if "://" not in raw:
        if not raw:
            raise ValueError("Lever needs a board slug or a board URL")
        return raw, wanted or DEFAULT_REGION
    parsed = urlparse(raw)
    found = BOARD_HOSTS.get((parsed.hostname or "").lower())
    segments = [segment for segment in parsed.path.split("/") if segment]
    if (
        parsed.scheme != "https"
        or parsed.username
        or parsed.password
        or parsed.port
        or found is None
        or not segments
    ):
        raise ValueError(
            f"Lever board URL must be https://jobs.lever.co/{{slug}} or "
            f"https://jobs.eu.lever.co/{{slug}}, got {value!r}"
        )
    if wanted is not None and wanted != found:
        raise ValueError(
            f"Lever board URL {value!r} is in region {found!r}, "
            f"not {wanted!r}"
        )
    return unquote(segments[0]), found


def _parse_ms(value: object) -> datetime | None:
    if not isinstance(value, int) or isinstance(value, bool):
        return None
    try:
        return datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=value)
    except OverflowError:
        return None


def _country_iso(value: object) -> str | None:
    """Lever's posting ``country`` is an ISO 3166-1 alpha-2 code or null."""
    if not isinstance(value, str):
        return None
    code = value.strip()
    # ASCII letters only, checked before uppercasing: "ß".upper() is "SS".
    return code.upper() if len(code) == 2 and code.isascii() and code.isalpha() else None
