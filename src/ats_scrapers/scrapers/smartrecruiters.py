"""SmartRecruiters scraper.

Listing API (no auth, paginated):
    GET https://api.smartrecruiters.com/v1/companies/{slug}/postings
        ?limit=100&offset={n}

Detail API (per-job, best-effort):
    GET https://api.smartrecruiters.com/v1/companies/{slug}/postings/{id}

A closed posting still answers 200 there, with ``"active": false``.

The listing comes newest first and moves while it is read: a posting renewed
meanwhile goes back to the first page. That page is read again after the last.

The listing returns title/location/department/typeOfEmployment but
not the description body. The detail endpoint adds ``jobAd.sections``
(companyDescription / jobDescription / qualifications /
additionalInformation), ``applyUrl``, ``postingUrl`` and, when the employer
gives the pay, ``compensation`` (min, max, currency, period).

Detail enrichment is enabled by default so published rows carry descriptions
when the public detail endpoint exposes them.
"""

from __future__ import annotations

import asyncio
import contextlib
import html as html_mod
import json
import re
from copy import deepcopy
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from pydantic import HttpUrl, ValidationError

from ats_scrapers.exceptions import DetailFetchError, PostingClosedError, ScraperError
from ats_scrapers.models import ATSType, Job, normalize_compensation_period
from ats_scrapers.scrapers._conditional import conditional_get, response_validators
from ats_scrapers.scrapers._details import (
    json_text,
    response_error,
    stated_pay,
    transport_error,
    with_known,
)
from ats_scrapers.scrapers._job_classification import classification_label
from ats_scrapers.scrapers._job_places import distinct_places, job_location
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

if TYPE_CHECKING:
    from typing import Any

    import httpx

    from ats_scrapers.fetch import Fetcher
    from ats_scrapers.models import JobLocation, WorkplaceType

API_TEMPLATE = "https://api.smartrecruiters.com/v1/companies/{slug}/postings"
DETAIL_TEMPLATE = (
    "https://api.smartrecruiters.com/v1/companies/{slug}/postings/{id}"
)
PAGE_LIMIT = 100
DETAIL_CONCURRENCY = 8

# Detail enrichment is best-effort: any final 3xx, 4xx or 5xx just skips the
# job, so hand every such status back unmapped instead of retrying/raising.
_DETAIL_HANDLED = frozenset(range(300, 600))

_TAG_RE = re.compile(r"<[^>]+>")

# ``typeOfEmployment.id`` is a stable enum.
_EMPLOYMENT_TYPE_MAP = {
    "permanent": "FULL_TIME",
    "regular": "FULL_TIME",
    "full-time": "FULL_TIME",
    "fulltime": "FULL_TIME",
    "full_time": "FULL_TIME",
    "part-time": "PART_TIME",
    "parttime": "PART_TIME",
    "part_time": "PART_TIME",
    "contract": "CONTRACT",
    "contractor": "CONTRACT",
    "freelance": "CONTRACT",
    "fixed-term": "CONTRACT",
    "fixed_term": "CONTRACT",
    "intern": "INTERN",
    "internship": "INTERN",
    "trainee": "INTERN",
    "apprentice": "INTERN",
    "temporary": "TEMPORARY",
    "seasonal": "TEMPORARY",
    "casual": "TEMPORARY",
}


@ScraperRegistry.register(ATSType.SMARTRECRUITERS)
class SmartRecruitersScraper(BaseScraper):
    ats = ATSType.SMARTRECRUITERS
    conditional_reads = True

    def __init__(
        self,
        company_slug: str,
        *,
        timeout: float = 30.0,
        include_descriptions: bool = True,
        proxy: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        changed_since: datetime | None = None,
        validators: dict[str, str] | None = None,
    ) -> None:
        """With ``changed_since``, only the first pages of the listing are
        read, while each lists a posting released at that time or later, and
        only those postings and undated ones are returned. The listing comes newest first by
        ``releasedDate``: a posting listed out of that order after the last
        page read is missed."""
        super().__init__(
            company_slug,
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=proxy,
            transport=transport,
            validators=validators,
        )
        if changed_since is not None and changed_since.utcoffset() is None:
            raise ValueError("changed_since needs a time zone")
        self.changed_since = changed_since
        # Whether a read of the whole listing found as many postings as it states.
        self.listing_whole: bool | None = None

    def get_description(self, job: Job) -> str | None:
        if job.description:
            return job.description
        copy = job.model_copy()

        async def run() -> str | None:
            async with self.make_fetcher() as fetch:
                sem = asyncio.Semaphore(1)
                await self._enrich_detail(fetch, sem, copy)
            self._adopt_detail(job, copy)
            return copy.description

        return self._run_sync(run())

    def get_details(self, job: Job) -> Job:
        """Read the detail payload of ``job`` and return a filled copy; never
        mutates ``job``. One request, no retry.

        Raises :class:`PostingClosedError` when the payload says the posting
        is no longer active, and :class:`DetailFetchError` on any failure.
        """
        if not job.ats_id:
            raise DetailFetchError(
                "SmartRecruiters job has no ats_id", status_code=None, url=str(job.url)
            )
        url = DETAIL_TEMPLATE.format(slug=self.company_slug, id=job.ats_id)

        posting_id = job.ats_id

        async def run() -> tuple[dict[str, Any], str | None]:
            async with self.make_fetcher(retries=1) as fetch:
                return await _detail_payload(fetch, url, posting_id, self.company_slug)

        detail, target = self._run_sync(run())
        try:
            read = self._parse_job(detail)
            _apply_detail_to_job(read, detail)
        except (AttributeError, TypeError, ValueError) as exc:  # ValidationError included
            raise DetailFetchError(
                f"SmartRecruiters detail returned a malformed posting for {url}: {exc}",
                status_code=200,
                url=url,
                body=json.dumps(detail)[:2048],
            ) from exc
        read.url = job.url
        if job.raw and read.raw:
            read.raw = {**deepcopy(job.raw), **read.raw}
        # A pay the posting states replaces the known one whole.
        result = with_known(read, job, stated=stated_pay(read))
        _set_replacement(result, target)
        return result

    async def afetch(self) -> list[Job]:
        url = API_TEMPLATE.format(slug=self.company_slug)
        listed: dict[str, dict[str, Any]] = {}
        validators: dict[str, str] | None = None
        offset = 0
        self.listing_whole = None
        async with self.make_fetcher() as fetch:
            while True:
                response = await conditional_get(
                    fetch, url, None if offset or self.changed_since else self.validators,
                    params={"limit": PAGE_LIMIT, "offset": offset},
                )
                payload = response.json()
                content, total = payload.get("content", []), _stated_total(payload)
                recent = [item for item in content if self._is_recent(item)]
                before = len(listed)
                for item in recent:
                    listed.setdefault(item["id"], item)
                # A server that repeats a page would otherwise be read for ever.
                repeated = len(listed) == before and offset >= (total or 0)
                if len(content) < PAGE_LIMIT or not recent or repeated:
                    # A page's validators say nothing of the other pages, and a
                    # read since a date leaves out what it saw close.
                    if len(content) < PAGE_LIMIT and not offset and self.changed_since is None:
                        validators = response_validators(response)
                    break
                offset += PAGE_LIMIT

            if self.changed_since is None:
                if offset:
                    total = await self._read_moved(fetch, url, listed)
                if total is not None:
                    self.listing_whole = len(listed) >= total

            all_jobs = [self._parse_job(item) for item in listed.values()]
            if self.include_descriptions and all_jobs:
                sem = asyncio.Semaphore(DETAIL_CONCURRENCY)
                await asyncio.gather(*(
                    self._enrich_detail(fetch, sem, j) for j in all_jobs
                ))
        self.validators = validators
        return all_jobs

    @staticmethod
    async def _read_moved(fetch: Fetcher, url: str, listed: dict[str, dict[str, Any]]) -> int | None:
        """Add to ``listed`` the postings that went to the top while the pages
        were read; the number of postings the listing states now."""
        offset = 0
        while True:
            payload = await fetch.get_json(url, params={"limit": PAGE_LIMIT, "offset": offset})
            content = payload.get("content", [])
            before = len(listed)
            listed.update((item["id"], item) for item in content)
            if len(content) < PAGE_LIMIT or len(listed) == before:
                return _stated_total(payload)
            offset += PAGE_LIMIT

    def _is_recent(self, item: dict[str, Any]) -> bool:
        """Whether a posting was released since ``changed_since``, or may have
        been: an undated one counts. Always without ``changed_since``."""
        if self.changed_since is None:
            return True
        released = _parse_iso(item.get("releasedDate"))
        if released is None:
            return True
        if released.tzinfo is None:
            released = released.replace(tzinfo=UTC)
        return released >= self.changed_since

    async def _enrich_detail(
        self,
        fetch: Fetcher,
        sem: asyncio.Semaphore,
        job: Job,
    ) -> None:
        if not job.ats_id:
            return
        url = DETAIL_TEMPLATE.format(slug=self.company_slug, id=job.ats_id)
        async with sem:
            try:
                data, target = await _detail_payload(fetch, url, job.ats_id, self.company_slug)
            except PostingClosedError as closed:
                _set_replacement(job, closed.replacement_url)
                return
            except DetailFetchError:
                return
        _apply_detail_to_job(job, data)
        _set_replacement(job, target)

    def _parse_job(self, item: dict[str, Any]) -> Job:
        location = item.get("location") or {}
        loc_str = _format_location(location) if isinstance(location, dict) else None

        # ``location.remote`` is an explicit bool; ``country == "remote"``
        # is the legacy convention some tenants still use.
        is_remote: bool | None = None
        if isinstance(location, dict):
            remote_flag = location.get("remote")
            if (isinstance(remote_flag, bool) and remote_flag) or (
                location.get("country") == "remote"
            ):
                is_remote = True
            elif isinstance(remote_flag, bool):
                is_remote = False  # explicitly non-remote

        department = (
            item.get("department", {}).get("label")
            if isinstance(item.get("department"), dict) else None
        )

        # Function (e.g. ``Customer Service``, ``Engineering``) is the
        # closest to "team" SmartRecruiters exposes — fall through to
        # it when ``department`` is empty (~65% of rows had no dept).
        function = (
            item.get("function", {}).get("label")
            if isinstance(item.get("function"), dict) else None
        )
        team = function if isinstance(function, str) else None
        if not department and team:
            department = team
            team = None

        # ``typeOfEmployment`` ships as ``{id, label}``; the ``id`` is
        # the canonical enum (``permanent``, ``intern``, ``contract``,
        # ``temporary``…), label is the localised display string.
        type_obj = item.get("typeOfEmployment") or {}
        emp_id = type_obj.get("id") if isinstance(type_obj, dict) else None
        emp_label = type_obj.get("label") if isinstance(type_obj, dict) else None
        employment_type = _map_employment_type(emp_id) or _map_employment_type(emp_label)
        commitment = (
            emp_label.strip() if isinstance(emp_label, str) and emp_label.strip()
            else (emp_id.strip() if isinstance(emp_id, str) and emp_id.strip() else None)
        )

        raw: dict[str, Any] = {}
        for k in ("industry", "function", "department", "experienceLevel",
                  "creator", "company", "refNumber", "customField",
                  "language"):
            v = item.get(k)
            if v:
                raw[k] = v

        return Job(
            url=f"https://jobs.smartrecruiters.com/{self.company_slug}/{item['id']}",
            title=item["name"],
            company=self.company_slug,
            ats_type=ATSType.SMARTRECRUITERS,
            ats_id=item["id"],
            job_category=_job_function(item.get("function")),
            location=loc_str,
            locations=distinct_places([_posting_place(location)]),
            workplace_type=_posting_mode(location),
            is_remote=is_remote,
            department=department,
            team=team,
            employment_type=employment_type,
            commitment=commitment,
            requisition_id=item.get("refNumber") or None,
            posted_at=_parse_iso(item.get("releasedDate")),
            fetched_at=datetime.now(UTC),
            raw=raw or None,
        )


def _stated_total(payload: dict[str, Any]) -> int | None:
    """How many postings a listing page says the board has."""
    try:
        return int(payload.get("totalFound"))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _replacement_url(value: object, board: str, posting_id: str) -> str | None:
    """Only trust another posting on the requested board, never follow the link."""
    if not isinstance(value, str):
        return None
    match = re.fullmatch(
        r"https://jobs\.smartrecruiters\.com/([\w.-]+)/([0-9]+)(?:-[^/?#\s]+)?/?", value, re.ASCII
    )
    if not match or match[1] in {".", ".."} or match[1].lower() != board.lower() or match[2] == posting_id:
        return None
    return f"https://jobs.smartrecruiters.com/{match[1].lower()}/{match[2]}"


def _set_replacement(job: Job, target: str | None) -> None:
    if target:
        job.raw = {**(job.raw or {}), "replacement_url": target}
    elif job.raw and "replacement_url" in job.raw:
        job.raw = {k: v for k, v in job.raw.items() if k != "replacement_url"} or None


async def _detail_payload(
    fetch: Fetcher, url: str, posting_id: str, board: str,
) -> tuple[dict[str, Any], str | None]:
    """The posting and its replacement candidate. Raise :class:`PostingClosedError` when
    it says ``"active": false``, :class:`DetailFetchError` for any other answer.

    Error bodies are JSON with a ``code``: a posting of another company
    answers 400 ``ILLEGAL_ARGUMENT``.
    """
    try:
        response = await fetch.request("GET", url, handled=_DETAIL_HANDLED)
    except ScraperError as exc:
        raise transport_error("SmartRecruiters", url, exc) from exc
    if response.status_code != 200:
        code = json_text(response, "code")
        reason = f"{response.status_code} {code}" if code else None
        raise response_error("SmartRecruiters", url, response, reason=reason, error_code=code)
    try:
        data = response.json()
    except ValueError as exc:
        raise response_error("SmartRecruiters", url, response, reason="200 non-JSON") from exc
    if not isinstance(data, dict):
        raise response_error("SmartRecruiters", url, response, reason="200 non-object JSON")
    name = data.get("name")
    if data.get("id") != posting_id or not (isinstance(name, str) and name.strip()):
        # Only an answer that names the posting (its id and title) says anything
        # about it, live or closed.
        raise response_error(
            "SmartRecruiters", url, response, reason="a posting that does not name it"
        )
    # An old id can still serve its description while pointing to another posting.
    target = _replacement_url(data.get("postingUrl"), board, posting_id)
    if data.get("active") is False:
        closed = PostingClosedError(f"SmartRecruiters posting {url} is closed (active: false)")
        closed.replacement_url = target
        raise closed
    return data, target


def _apply_detail_to_job(job: Job, detail: dict[str, Any]) -> None:
    """Hydrate ``job`` from a ``/postings/{id}`` detail payload.

    Pulls description from ``jobAd.sections`` (a dict keyed by
    ``companyDescription`` / ``jobDescription`` / ``qualifications`` /
    ``additionalInformation`` — each carrying ``title`` + HTML
    ``text``). We concatenate the four sections' plain text into a
    single body, capped at 25k chars, with the actual job description
    first so consumers see the most relevant content if truncated.
    """
    location = detail.get("location")
    if place := _posting_place(location):
        if job.locations and job.locations[0].label == place.label:
            listed = job.locations[0]
            place = place.model_copy(update={
                key: getattr(listed, key) for key in ("city", "region", "country_iso")
                if getattr(place, key) is None
            })
        job.locations = [place]
    if mode := _posting_mode(location):
        job.workplace_type = mode
    if job.job_category is None:
        job.job_category = _job_function(detail.get("function"))
    if not job.description:
        sections = (detail.get("jobAd") or {}).get("sections") or {}
        if isinstance(sections, dict):
            parts: list[str] = []
            for key in (
                "jobDescription",
                "qualifications",
                "additionalInformation",
                "companyDescription",
            ):
                section = sections.get(key)
                if isinstance(section, dict):
                    text = section.get("text")
                    if isinstance(text, str) and text.strip():
                        parts.append(_strip_html(text))
            if parts:
                job.description = "\n\n".join(parts)[:25_000]

    _apply_pay(job, detail.get("compensation"))

    if not job.apply_url:
        apply_url = detail.get("applyUrl")
        if isinstance(apply_url, str) and apply_url.strip():
            with contextlib.suppress(ValidationError):
                job.apply_url = HttpUrl(apply_url.strip())


def _apply_pay(job: Job, compensation: object) -> None:
    """Set the posting's pay, whole: a bound it leaves out stays empty."""
    if not isinstance(compensation, dict):
        return
    low, high = (_amount(compensation.get(key)) for key in ("min", "max"))
    currency = compensation.get("currency")
    if (
        (low is None and high is None)
        or (low is not None and high is not None and low > high)
        or not (isinstance(currency, str) and len(currency) == 3)
    ):
        return
    job.salary_min = low
    job.salary_max = high
    job.salary_currency = currency.upper()
    job.salary_period = normalize_compensation_period(compensation.get("period"))
    job.salary_summary = None


def _amount(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return None
    return float(value)


def _posting_place(loc: object) -> JobLocation | None:
    if not isinstance(loc, dict):
        return None
    country = loc.get("country")
    if isinstance(country, str) and country.lower() == "remote":
        country = None
    return job_location(loc.get("fullLocation"), city=loc.get("city"), region=loc.get("region"),
                        country=country, country_code=country)


def _posting_mode(loc: object) -> WorkplaceType | None:
    if not isinstance(loc, dict):
        return None
    remote, hybrid = loc.get("remote"), loc.get("hybrid")
    if remote is True and hybrid is True:
        return None
    if hybrid is True:
        return "hybrid"
    if remote is True:
        return "remote"
    if remote is False and hybrid is False:
        return "onsite"
    return None


def _job_function(value: object) -> str | None:
    if not isinstance(value, dict) or value.get("id") == "other":
        return None
    return classification_label(value.get("label"))


def _format_location(location: dict[str, Any]) -> str | None:
    parts = [
        str(location[k]).strip()
        for k in ("city", "region", "country")
        if isinstance(location.get(k), str) and location.get(k).strip()
    ]
    return ", ".join(parts) or None


def _map_employment_type(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    norm = value.strip().lower().replace("-", "_").replace(" ", "_")
    if norm in _EMPLOYMENT_TYPE_MAP:
        return _EMPLOYMENT_TYPE_MAP[norm]
    for needle, mapped in _EMPLOYMENT_TYPE_MAP.items():
        if needle in norm:
            return mapped
    return None


def _strip_html(text: str) -> str:
    out = _TAG_RE.sub(" ", text)
    out = html_mod.unescape(out)
    return re.sub(r"\s+", " ", out).strip()


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
