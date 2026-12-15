"""Dayforce public job-feed scraper.

A tenant can limit its services API, and so the job feed, to its own
addresses. Its career site still answers a search that needs no more than the
site's anti-forgery token, so the board is read from there instead.
"""

from __future__ import annotations

import contextlib
import html
import json
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, ClassVar
from urllib.parse import urlparse

import httpx
from pydantic import HttpUrl, ValidationError

from ats_scrapers.exceptions import DetailFetchError, PostingClosedError, ScraperError
from ats_scrapers.models import ATSType, EmploymentType, Job, JobLocation
from ats_scrapers.scrapers._details import detail_request, response_error, transport_error
from ats_scrapers.scrapers._job_classification import classification_label, education_level
from ats_scrapers.scrapers._job_places import job_location
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from ats_scrapers.fetch import Fetcher

API_ROOT = "https://www.dayforcehcm.com/api"
CAREERS_HOST = "jobs.dayforcehcm.com"
_IP_RESTRICTED = "SYS_IP_RESTRICTED"
# The career site's search pages 25 postings at a time; the cap stops a search
# that never runs out.
_SITE_MAX_PAGES = 400
_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
_LOCALE_RE = re.compile(r"^[A-Za-z]{2}(?:-[A-Za-z]{2})?$")
_NEXT_DATA_RE = re.compile(
    r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', re.S
)
# A job page asked for under another locale redirects to the posting's own;
# every page of a career site its tenant turned off redirects here.
_DISABLED_SITE = "disabledsite"
# ``postingStatus`` of a job page, as the career site names them: it shows a
# posting as deleted unless it is Posted (1) and not past its expiry.
# Unknown (0) and Pending (3) are not taken for closed.
_POSTED = 1
_CLOSED_STATUSES = {2: "expired", 4: "deleted", 5: "closed", 6: "inactive"}

_EMPLOYMENT_TYPE_MAP: tuple[tuple[str, EmploymentType], ...] = (
    ("full time", "FULL_TIME"),
    ("full-time", "FULL_TIME"),
    ("part time", "PART_TIME"),
    ("part-time", "PART_TIME"),
    ("contractor", "CONTRACT"),
    ("contract", "CONTRACT"),
    ("fixed term", "CONTRACT"),
    ("fixed-term", "CONTRACT"),
    ("temporary", "TEMPORARY"),
    ("seasonal", "TEMPORARY"),
    ("casual", "TEMPORARY"),
    ("internship", "INTERN"),
    ("intern", "INTERN"),
    ("apprentice", "INTERN"),
)

_COUNTRY_CODES: tuple[tuple[str, str, str], ...] = (
    ("AR", "ARG", "South America"),
    ("AU", "AUS", "Oceania"),
    ("AT", "AUT", "Europe"),
    ("BE", "BEL", "Europe"),
    ("BR", "BRA", "South America"),
    ("CA", "CAN", "North America"),
    ("CH", "CHE", "Europe"),
    ("CL", "CHL", "South America"),
    ("CN", "CHN", "Asia"),
    ("CO", "COL", "South America"),
    ("CZ", "CZE", "Europe"),
    ("DE", "DEU", "Europe"),
    ("DK", "DNK", "Europe"),
    ("ES", "ESP", "Europe"),
    ("FI", "FIN", "Europe"),
    ("FR", "FRA", "Europe"),
    ("GB", "GBR", "Europe"),
    ("HK", "HKG", "Asia"),
    ("IN", "IND", "Asia"),
    ("IE", "IRL", "Europe"),
    ("IT", "ITA", "Europe"),
    ("JP", "JPN", "Asia"),
    ("KR", "KOR", "Asia"),
    ("MX", "MEX", "North America"),
    ("MY", "MYS", "Asia"),
    ("NL", "NLD", "Europe"),
    ("NO", "NOR", "Europe"),
    ("NZ", "NZL", "Oceania"),
    ("PL", "POL", "Europe"),
    ("PT", "PRT", "Europe"),
    ("SG", "SGP", "Asia"),
    ("SE", "SWE", "Europe"),
    ("TH", "THA", "Asia"),
    ("US", "USA", "North America"),
    ("ZA", "ZAF", "Africa"),
)
_COUNTRY_METADATA: dict[str, tuple[str, str]] = {
    code: (iso2, region)
    for iso2, iso3, region in _COUNTRY_CODES
    for code in (iso2, iso3)
}
_CONTINENTS = {iso2: region for iso2, _, region in _COUNTRY_CODES}


@ScraperRegistry.register(ATSType.DAYFORCE)
class DayforceScraper(BaseScraper):
    """Scrape one public Dayforce career-site feed without credentials."""

    ats = ATSType.DAYFORCE
    default_headers: ClassVar[dict[str, str]] = {
        "Accept": "application/json",
        "User-Agent": "Mozilla/5.0",
    }

    def __init__(
        self,
        company_slug: str,
        *,
        timeout: float = 30.0,
        include_descriptions: bool = True,
        proxy: str | None = None,
        company_name: str | None = None,
    ) -> None:
        super().__init__(
            company_slug,
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=proxy,
        )
        self.tenant, self.board = _normalize_tenant_board(company_slug)
        self.company_name = (
            company_name.strip()
            if isinstance(company_name, str) and company_name.strip()
            else None
        )

    async def afetch(self) -> list[Job]:
        api_url = f"{API_ROOT}/{self.tenant}/V1/JobFeeds"
        async with self.make_fetcher() as fetch:
            response = await fetch.request(
                "GET",
                api_url,
                params={
                    "includeActivePostingOnly": "true",
                    "internalJobBoardCode": self.board,
                },
                handled={403},
            )
            if response.status_code != 403:
                payload = response.json()
            elif _IP_RESTRICTED in response.text:
                payload = await self._career_site_rows(fetch)
            else:
                raise ScraperError(
                    f"Dayforce ({self.tenant}/{self.board}): {api_url} returned "
                    f"403 — the load balancer is blocking plain HTTP clients"
                )
        if not isinstance(payload, list):
            raise ScraperError(
                f"Dayforce ({self.tenant}/{self.board}) returned a non-list feed"
            )

        variants_by_id: dict[str, list[tuple[Job, dict[str, Any]]]] = {}
        for index, item in enumerate(payload):
            if not isinstance(item, dict):
                raise ScraperError(
                    f"Dayforce feed row {index} was not an object"
                )
            job = self._parse_job(item)
            if not job.ats_id:
                raise ScraperError(f"Dayforce feed row {index} omitted its job id")
            variants_by_id.setdefault(job.ats_id, []).append((job, item))
        return [
            _select_job_variant(ats_id, variants)
            for ats_id, variants in variants_by_id.items()
        ]

    def get_details(self, job: Job) -> Job:
        """Read ``job``'s page on the career site and return a filled copy;
        never mutates ``job``.

        Raises :class:`PostingClosedError` when the page says the posting is
        deleted, closed, inactive or expired, and :class:`DetailFetchError` on
        any other failed request or a page without the posting. One request,
        and the redirect to the posting's own locale when the url names
        another; no retry.
        """
        return self._read_posting(job)

    def get_description(self, job: Job) -> str | None:
        if job.description:
            return job.description
        try:
            return self._read_posting(job).description
        except (DetailFetchError, PostingClosedError):
            return None

    def _read_posting(self, job: Job) -> Job:
        """GET one job page, following its redirect to the posting's own
        locale, and return ``job``'s copy filled from it."""
        reference, url = self._posting_address(job)
        try:
            response = detail_request(self, url)
        except httpx.HTTPError as exc:
            raise transport_error("Dayforce", url, exc) from exc
        final_path = urlparse(str(response.url)).path.rstrip("/")
        if final_path.rpartition("/")[2].casefold() == _DISABLED_SITE:
            # Its job feed can still list the posting.
            raise response_error("Dayforce", url, response, reason="a disabled career site")
        if response.status_code != 200:
            raise response_error("Dayforce", url, response)
        data = _page_posting(response.text)
        title = _string(data.get("jobTitle")) if data else None
        if data is None or _string(data.get("jobPostingId")) != reference or not title:
            raise response_error(
                "Dayforce", url, response, reason="a page that does not name the posting"
            )
        if data.get("postingType") not in (None, 0):
            raise response_error(
                "Dayforce", url, response,
                reason=f"a posting of type {data.get('postingType')!r}",
            )
        status = data.get("postingStatus")
        if status in _CLOSED_STATUSES:
            raise PostingClosedError(
                f"Dayforce posting {url} is {_CLOSED_STATUSES[status]}"
            )
        if status not in (None, _POSTED):
            raise response_error(
                "Dayforce", url, response, reason=f"a posting with status {status!r}"
            )
        expiry = _parse_date(data.get("postingExpiryTimestampUTC"))
        if expiry is not None and expiry < datetime.now(UTC):
            raise PostingClosedError(
                f"Dayforce posting {url} expired on {expiry.isoformat()}"
            )
        read = job.model_copy(deep=True)
        try:
            _apply_posting(read, data, title)
        except (TypeError, ValueError) as exc:  # ValidationError included
            raise response_error("Dayforce", url, response, reason="a malformed posting") from exc
        read.fetched_at = datetime.now(UTC)
        return read

    def _posting_address(self, job: Job) -> tuple[str, str]:
        """The posting's reference and the page to read: the job's own url
        when it is a career-site posting page, else this board's."""
        url = str(job.url)
        parsed = urlparse(url)
        segments = [segment for segment in parsed.path.split("/") if segment]
        # A locale leads only a five-segment path: "fi" and "gm" are tenants too.
        if len(segments) == 5 and _LOCALE_RE.fullmatch(segments[0]):
            segments = segments[1:]
        if (
            parsed.scheme == "https"
            and parsed.hostname == CAREERS_HOST
            and parsed.port in (None, 443)
            and len(segments) == 4
            and _SEGMENT_RE.fullmatch(segments[0])
            and _SEGMENT_RE.fullmatch(segments[1])
            and segments[2].casefold() == "jobs"
            and segments[3].isascii()
            and segments[3].isdigit()
        ):
            return segments[3], url
        reference = (job.ats_id or "").rpartition(":")[2]
        if not (reference.isascii() and reference.isdigit()):
            raise DetailFetchError(
                f"Dayforce job has no posting reference: {job.ats_id!r}",
                status_code=None,
                url=url,
            )
        return reference, (
            f"https://{CAREERS_HOST}/en-US/{self.tenant}/{self.board}/jobs/{reference}"
        )

    async def _career_site_rows(self, fetch: Fetcher) -> list[dict[str, Any]]:
        """The board's postings from its career site's search, as feed rows."""
        site = f"https://{CAREERS_HOST}"
        token = (await fetch.get_json(f"{site}/api/auth/csrf")).get("csrfToken")
        if not isinstance(token, str) or not token:
            raise ScraperError(
                f"Dayforce ({self.tenant}/{self.board}) career site gave no "
                f"anti-forgery token"
            )
        rows: list[dict[str, Any]] = []
        offset = 0
        for _ in range(_SITE_MAX_PAGES):
            page = await fetch.post_json(
                f"{site}/api/geo/{self.tenant}/jobposting/search",
                json={
                    "clientNamespace": self.tenant,
                    "jobBoardCode": self.board,
                    "cultureCode": "en-US",
                    "paginationStart": offset,
                },
                headers={"X-CSRF-TOKEN": token},
            )
            postings = page.get("jobPostings") if isinstance(page, dict) else None
            if not isinstance(postings, list):
                raise ScraperError(
                    f"Dayforce ({self.tenant}/{self.board}) career site "
                    f"returned no posting list"
                )
            total = page.get("maxCount")
            if not isinstance(total, int) or isinstance(total, bool) or total < 0:
                raise ScraperError(
                    f"Dayforce ({self.tenant}/{self.board}) career site "
                    f"returned no posting count"
                )
            for posting in postings:
                if not isinstance(posting, dict):
                    raise ScraperError(
                        f"Dayforce ({self.tenant}/{self.board}) career site "
                        f"returned a posting that was not an object"
                    )
                rows.extend(_feed_rows(posting))
            offset += len(postings)
            if offset >= total:
                return rows
            if not postings:
                raise ScraperError(
                    f"Dayforce ({self.tenant}/{self.board}) career site search "
                    f"stopped at {offset} of {total} postings"
                )
        raise ScraperError(
            f"Dayforce ({self.tenant}/{self.board}) career site search did not "
            f"end after {_SITE_MAX_PAGES} pages"
        )

    def _parse_job(self, item: dict[str, Any]) -> Job:
        reference = _required_string(item, "ReferenceNumber")
        title = _required_string(item, "Title")
        ats_id = f"{self.tenant}:{self.board}:{reference}"
        details_url = _validated_details_url(
            item.get("JobDetailsUrl"),
            tenant=self.tenant,
            board=self.board,
            reference=reference,
            culture=_string(item.get("CultureCode")),
        )
        company = (
            self.company_name
            or _string(item.get("CompanyName"))
            or _string(item.get("ParentCompanyName"))
            or self.tenant
        )
        location = _location(item)
        place = _place(item, location)
        country = place.country_iso if place else None
        virtual = item.get("IsVirtualLocation")
        is_remote = (
            virtual
            if isinstance(virtual, bool)
            else (True if location and "remote" in location.lower() else None)
        )
        employment_label = _string(item.get("EmploymentIndicator"))
        description = (
            _clean_description(item.get("Description"))
            if self.include_descriptions
            else None
        )
        raw = {
            key: value
            for key in (
                "ClientSiteName",
                "ClientSiteXRefCode",
                "CultureCode",
                "ParentCompanyName",
                "ParentRequisitionCode",
                "LastUpdated",
                "JobType",
                "TravelPercentage",
                "TravelRequired",
                "Education",
                "PostalCode",
            )
            if (value := item.get(key)) not in (None, "", [], {})
        }

        return Job(
            url=details_url,
            title=title,
            company=company,
            ats_type=ATSType.DAYFORCE,
            ats_id=ats_id,
            location=location,
            country_iso=country,
            region=_CONTINENTS.get(country) if country else None,
            locations=[place] if place else None,
            is_remote=is_remote,
            employment_type=_employment_type(employment_label),
            department=_string(item.get("JobFamily")),
            team=_string(item.get("JobFunction")),
            job_category=classification_label(item.get("JobFunction")),
            education_requirements=education_level(item.get("Education"), requirement="required"),
            description=description,
            posted_at=_parse_date(item.get("DatePosted")),
            fetched_at=datetime.now(tz=UTC),
            language=_language(item.get("CultureCode")),
            requisition_id=reference,
            apply_url=_validated_apply_url(
                item.get("ApplyUrl"),
                tenant=self.tenant,
                board=self.board,
                reference=reference,
            ),
            commitment=employment_label,
            raw=raw or None,
        )


def _feed_rows(posting: dict[str, Any]) -> list[dict[str, Any]]:
    """A career-site posting as job-feed rows, one per location like the feed."""
    row = {
        "ReferenceNumber": posting.get("jobPostingId"),
        "Title": posting.get("jobTitle"),
        "Description": posting.get("jobDescription"),
        "DatePosted": posting.get("postingStartTimestampUTC"),
        "IsVirtualLocation": posting.get("hasVirtualLocation"),
        "CultureCode": "en-US",
    }
    locations = [
        location
        for location in posting.get("postingLocations") or []
        if isinstance(location, dict)
    ]
    return [
        {
            **row,
            "City": location.get("cityName"),
            "State": location.get("stateCode"),
            "Country": location.get("isoCountryCode"),
        }
        for location in locations
    ] or [row]


def _page_posting(page: str) -> dict[str, Any] | None:
    """The posting a career-site job page carries in its Next.js data."""
    match = _NEXT_DATA_RE.search(page)
    if match is None:
        return None
    try:
        data = json.loads(match[1])
    except ValueError:
        return None
    props = data.get("props") if isinstance(data, dict) else None
    page_props = props.get("pageProps") if isinstance(props, dict) else None
    posting = page_props.get("jobData") if isinstance(page_props, dict) else None
    return posting if isinstance(posting, dict) else None


def _apply_posting(job: Job, data: dict[str, Any], title: str) -> None:
    job.title = title
    content = data.get("jobPostingContent")
    if isinstance(content, dict):
        parts = (
            content.get(key)
            for key in ("jobDescriptionHeader", "jobDescription", "jobDescriptionFooter")
        )
        text = "\n".join(part for part in parts if isinstance(part, str) and part.strip())
        if description := _clean_description(text):
            job.description = description
    if posted := _parse_date(data.get("postingStartTimestampUTC")):
        job.posted_at = posted
    labels: list[str] = []
    places: list[JobLocation] = []
    for row in _feed_rows(data):
        label = _location(row)
        if label and label.casefold() not in {known.casefold() for known in labels}:
            labels.append(label)
            if place := _place(row, label):
                places.append(place)
    moved = bool(labels) and "; ".join(labels) != job.location
    if labels:
        # The page's places replace the job's whole: none of another location stays.
        location = "; ".join(labels)
        if moved:
            job.lat = None
            job.lon = None
        country = places[0].country_iso if places else None
        job.location = location
        job.locations = places or None
        job.country_iso = country
        job.region = _CONTINENTS.get(country) if country else None
    virtual = data.get("hasVirtualLocation")
    if isinstance(virtual, bool):
        job.is_remote = virtual
        # An attendance the flag contradicts does not stay beside it.
        if job.workplace_type == ("onsite" if virtual else "remote"):
            job.workplace_type = None
    elif moved:
        # The old location's attendance goes with it.
        job.is_remote = job.workplace_type = None


def _select_job_variant(
    ats_id: str,
    variants: list[tuple[Job, dict[str, Any]]],
) -> Job:
    cultures_to_titles: dict[str, set[str]] = {}
    companies: set[str] = set()
    for job, item in variants:
        culture = (_string(item.get("CultureCode")) or "").casefold()
        cultures_to_titles.setdefault(culture, set()).add(
            " ".join(job.title.split()).casefold()
        )
        feed_company = (
            _string(item.get("CompanyName"))
            or _string(item.get("ParentCompanyName"))
            or ""
        )
        companies.add(" ".join(feed_company.split()).casefold())

    if len(companies) != 1 or any(
        len(titles) != 1 for titles in cultures_to_titles.values()
    ):
        raise ScraperError(
            f"Dayforce returned conflicting duplicate job id {ats_id!r}"
        )

    selected_job, _ = max(
        variants,
        key=lambda variant: _variant_rank(*variant),
    )
    cultures = sorted(
        {
            culture
            for _, item in variants
            if (culture := _string(item.get("CultureCode")))
        }
    )
    locations = list(
        dict.fromkeys(
            job.location for job, _ in variants if job.location
        )
    )
    raw = dict(selected_job.raw or {})
    if len(cultures) > 1:
        raw["AvailableCultures"] = cultures
    if len(locations) > 1:
        raw["AllLocations"] = locations
    selected_job.raw = raw or None
    texts: dict[str, str] = {}
    for location in locations:
        texts.setdefault(location.casefold(), location)
    if len(texts) > 1 or (texts and not selected_job.location):
        selected_job.location = "; ".join(texts.values())
    # The feed names no primary place: the job's country is its first row's.
    places: list[JobLocation] = []
    for job, _ in variants:
        for place in job.locations or ():
            if all(place.label.casefold() != known.label.casefold() for known in places):
                places.append(place)
    if places:
        country = places[0].country_iso
        selected_job.locations = places
        selected_job.country_iso = country
        selected_job.region = _CONTINENTS.get(country) if country else None
    return selected_job


def _variant_rank(job: Job, item: dict[str, Any]) -> tuple[bool, bool, bool, bool]:
    culture = (_string(item.get("CultureCode")) or "").casefold()
    country = (_string(item.get("Country")) or "").upper()
    return (
        bool(job.description),
        culture == "en-us",
        culture.startswith("en-"),
        country in _COUNTRY_METADATA,
    )


def _normalize_tenant_board(value: str) -> tuple[str, str]:
    raw = value.strip().rstrip("/")
    if not raw:
        raise ValueError("Dayforce tenant/board cannot be empty")
    if raw.startswith(("http://", "https://")):
        parsed = urlparse(raw)
        if (
            parsed.scheme != "https"
            or parsed.hostname != CAREERS_HOST
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port not in (None, 443)
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError(
                "Dayforce URL must use https://jobs.dayforcehcm.com"
            )
        segments = [segment for segment in parsed.path.split("/") if segment]
    else:
        segments = [segment for segment in raw.split("/") if segment]

    def parse_parts(parts: list[str]) -> tuple[str, str] | None:
        if len(parts) < 2:
            return None
        tenant, board = parts[:2]
        if (
            not _SEGMENT_RE.fullmatch(tenant)
            or not _SEGMENT_RE.fullmatch(board)
        ):
            return None
        remainder = [segment.casefold() for segment in parts[2:]]
        if remainder and not (
            remainder[0] == "jobs"
            and len(remainder) in {1, 2, 3}
            and (len(remainder) == 1 or remainder[1].isdigit())
            and (len(remainder) < 3 or remainder[2] == "apply")
        ):
            return None
        return tenant, board

    if (tenant_board := parse_parts(segments)) is not None:
        return tenant_board
    if (
        len(segments) >= 3
        and _LOCALE_RE.fullmatch(segments[0])
        and (tenant_board := parse_parts(segments[1:])) is not None
    ):
        return tenant_board
    raise ValueError(f"Invalid Dayforce tenant/board: {value!r}")


def _validated_details_url(
    value: object,
    *,
    tenant: str,
    board: str,
    reference: str,
    culture: str | None,
) -> HttpUrl:
    if isinstance(value, str) and value.strip():
        candidate = value.strip()
        try:
            parsed = urlparse(candidate)
            segments = [segment for segment in parsed.path.split("/") if segment]
            if len(segments) == 5 and _LOCALE_RE.fullmatch(segments[0]):
                segments.pop(0)
            if (
                parsed.scheme != "https"
                or parsed.hostname != CAREERS_HOST
                or parsed.username is not None
                or parsed.password is not None
                or parsed.port not in (None, 443)
                or len(segments) != 4
                or segments[0].casefold() != tenant.casefold()
                or segments[1].casefold() != board.casefold()
                or segments[2].casefold() != "jobs"
                or segments[3] != reference
            ):
                raise ScraperError(
                    f"Dayforce ({tenant}/{board}) returned an unsafe job URL"
                )
            return HttpUrl(candidate)
        except (ValidationError, ValueError) as exc:
            raise ScraperError(
                f"Dayforce ({tenant}/{board}) returned an unsafe job URL"
            ) from exc
    locale = culture if culture and _LOCALE_RE.fullmatch(culture) else "en-US"
    return HttpUrl(
        f"https://{CAREERS_HOST}/{locale}/{tenant}/{board}/jobs/{reference}"
    )


def _validated_apply_url(
    value: object,
    *,
    tenant: str,
    board: str,
    reference: str,
) -> HttpUrl | None:
    if not isinstance(value, str) or not value.strip():
        return None
    candidate = value.strip()
    try:
        parsed = urlparse(candidate)
        segments = [segment for segment in parsed.path.split("/") if segment]
        if len(segments) == 6 and _LOCALE_RE.fullmatch(segments[0]):
            segments.pop(0)
        if (
            parsed.scheme != "https"
            or parsed.hostname != CAREERS_HOST
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port not in (None, 443)
            or len(segments) != 5
            or segments[0].casefold() != tenant.casefold()
            or segments[1].casefold() != board.casefold()
            or segments[2].casefold() != "jobs"
            or segments[3] != reference
            or segments[4].casefold() != "apply"
        ):
            return None
        return HttpUrl(candidate)
    except (ValidationError, ValueError):
        return None


def _location(item: dict[str, Any]) -> str | None:
    parts = [
        value
        for value in (
            _string(item.get("AddressLine1")),
            _string(item.get("City")),
            _string(item.get("State")),
            _string(item.get("Country")),
        )
        if value
    ]
    return ", ".join(dict.fromkeys(parts)) or None


def _place(item: dict[str, Any], label: str | None) -> JobLocation | None:
    if not label:
        return None
    return job_location(
        label, city=item.get("City"), region=item.get("State"), country=item.get("Country")
    )


def _employment_type(value: str | None) -> EmploymentType | None:
    if not value:
        return None
    normalized = value.casefold().replace("_", " ")
    for marker, mapped in _EMPLOYMENT_TYPE_MAP:
        if marker in normalized:
            return mapped
    return None


def _clean_description(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    return html.unescape(value).strip()[:25_000] or None


def _parse_date(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    with contextlib.suppress(ValueError):
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    return None


def _language(value: object) -> str | None:
    culture = _string(value)
    if not culture:
        return None
    language = culture.split("-", 1)[0].lower()
    return language if len(language) == 2 and language.isalpha() else None


def _required_string(item: dict[str, Any], key: str) -> str:
    value = _string(item.get(key))
    if not value:
        raise ScraperError(f"Dayforce job omitted {key}")
    return value


def _string(value: object) -> str | None:
    if isinstance(value, (str, int)) and not isinstance(value, bool):
        normalized = str(value).strip()
        return normalized or None
    return None
