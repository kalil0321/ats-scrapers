"""BrassRing Talent Gateway career sites.

A Talent Gateway site lists its openings through its search page and the
search the page runs::

    GET  https://sjobs.brassring.com/TGnewUI/Search/Home/Home?partnerid={partner}&siteid={site}
    POST https://sjobs.brassring.com/TgNewUI/Search/Ajax/ProcessSortAndShowMoreJobs

The page carries the session value and request token the search sends, and
which of the site's fields hold the title and the place. Each search page
lists 50 openings with their full text. ``company_slug`` is
``{partner}/{site}`` (``25307/5238``) or the site's address. Requests start
one second apart.

A client may serve its sites on its own domain (``jobs.ubs.com``): the
search page then moves there, and the search and the job links follow it.
"""

from __future__ import annotations

import html
import json
import re
from datetime import UTC, datetime
from typing import Any, ClassVar
from urllib.parse import parse_qs, urlsplit

from pydantic import HttpUrl, ValidationError

from ats_scrapers.exceptions import ScraperError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers._job_places import country_from_name, job_location, label_country
from ats_scrapers.scrapers._posting_detail import body_text
from ats_scrapers.scrapers._throttle import Throttle
from ats_scrapers.scrapers.base import BaseScraper, ScraperRegistry

HOST = "sjobs.brassring.com"
HOME_URL = "https://sjobs.brassring.com/TGnewUI/Search/Home/Home?partnerid={partner}&siteid={site}"
SEARCH_URL = "https://{host}/TgNewUI/Search/Ajax/ProcessSortAndShowMoreJobs"
JOB_URL = (
    "https://{host}/TGnewUI/Search/home/HomeWithPreLoad"
    "?partnerid={partner}&siteid={site}&PageType=JobDetails&jobid={job}"
)
_HOME_PATH = "/tgnewui/search/home/home"
PAGE_SIZE = 50
MAX_PAGES = 200
REQUEST_INTERVAL = 1.0

_ID = re.compile(r"\d{1,9}")
_HIDDEN = r'id="{name}"[^>]*?\bvalue="([^"]*)"'
_TOKEN = re.compile(r'name="__RequestVerificationToken"[^>]*?\bvalue="([^"]*)"')
_FIELD = re.compile(r"formtext\d+|location", re.IGNORECASE)
# Fields a site may show beside the title that never name a place.
_NOT_PLACES = frozenset({"department", "jobtitle", "autoreq", "lastupdated", "reqid"})


@ScraperRegistry.register(ATSType.BRASSRING)
class BrassRingScraper(BaseScraper):
    """Scrape one Talent Gateway site, ``{partner}/{site}`` or its address."""

    ats = ATSType.BRASSRING

    default_headers: ClassVar[dict[str, str]] = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/json",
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
        super().__init__(
            company_slug,
            timeout=timeout,
            include_descriptions=include_descriptions,
            proxy=proxy,
        )
        self.partner, self.site = _site(company_slug)
        self.company_slug = f"{self.partner}/{self.site}"
        self.home_url = HOME_URL.format(partner=self.partner, site=self.site)
        self.company_name = " ".join((company_name or "").split()) or None

    async def afetch(self) -> list[Job]:
        throttle = Throttle(1, REQUEST_INTERVAL)
        async with self.make_fetcher() as fetch:
            async with throttle:
                home = await fetch.request("GET", self.home_url)
            page, page_url = home.text, str(home.url)
            host = self._host(page_url)
            results = _hidden_json(page, "searchResults")
            session = _hidden(page, "CookieValue")
            token = _TOKEN.search(page)
            if results is None or session is None or token is None:
                raise ScraperError(f"BrassRing site {self.company_slug} has no job search")
            fields = results.get("JobFieldsToDisplay")
            fields = fields if isinstance(fields, dict) else {}
            title_field = _name(fields.get("JobTitle")) or "jobtitle"
            text_field = _name(fields.get("Summary")) or "jobdescription"
            places = _place_fields(results.get("LocationCustomSolrFields"), fields.get("Position3"))
            body = {
                "partnerId": self.partner,
                "siteId": self.site,
                "keyword": "",
                "location": "",
                "keywordCustomSolrFields": results.get("KeywordCustomSolrFields") or "",
                "locationCustomSolrFields": results.get("LocationCustomSolrFields") or "",
                "linkId": "",
                "Latitude": 0,
                "Longitude": 0,
                "facetfilterfields": {"Facet": []},
                "powersearchoptions": {"PowerSearchOption": []},
                "SortType": "LastUpdated",
                "encryptedSessionValue": html.unescape(session),
            }
            headers = {"RFT": html.unescape(token.group(1)), "Referer": page_url}
            jobs: dict[str, Job] = {}
            listed = 0
            for number in range(1, MAX_PAGES + 1):
                async with throttle:
                    response = await fetch.request(
                        "POST", SEARCH_URL.format(host=host), json={**body, "pageNumber": number}, headers=headers
                    )
                payload = _json(response.text)
                found = payload.get("Jobs")
                rows = found.get("Job") if isinstance(found, dict) else None
                if not isinstance(rows, list) or not rows:
                    break
                listed += len(rows)
                for row in rows:
                    job = self._job(row, title_field, text_field, places, host)
                    if job is not None and job.ats_id is not None:
                        jobs.setdefault(job.ats_id, job)
                total = payload.get("JobsCount")
                if len(rows) < PAGE_SIZE or (isinstance(total, int) and listed >= total):
                    break
            else:
                raise ScraperError(
                    f"BrassRing site {self.company_slug} lists more than {MAX_PAGES} pages"
                )
        if listed and not jobs:
            raise ScraperError(f"BrassRing site {self.company_slug} lists {listed} openings and none could be read")
        counted = results.get("TotalCount")
        if not listed and isinstance(counted, int) and counted > 0:
            raise ScraperError(f"BrassRing site {self.company_slug} counts {counted} openings and its search lists none")
        return list(jobs.values())

    def _host(self, page_url: str) -> str:
        """The host serving the site: the shared one, or the client's own
        domain when the search page moved there."""
        parts = urlsplit(page_url)
        host = (parts.hostname or "").lower()
        if host == HOST:
            return host
        query = {k.casefold(): v[0] for k, v in parse_qs(parts.query).items()}
        if (
            parts.scheme != "https"
            or parts.path.casefold() != _HOME_PATH
            or (query.get("partnerid"), query.get("siteid")) != (self.partner, self.site)
        ):
            raise ScraperError(f"BrassRing site {self.company_slug} moved to {page_url}")
        return host

    def _job(self, row: object, title_field: str, text_field: str, places: list[str], host: str) -> Job | None:
        if not isinstance(row, dict):
            return None
        answers = _answers(row.get("Questions"), text_field)
        job_id = answers.get("reqid")
        title = answers.get(title_field) or answers.get("jobtitle")
        if not job_id or not _ID.fullmatch(job_id) or not title:
            return None
        link = row.get("Link")
        url = link if isinstance(link, str) and urlsplit(link).hostname == host else JOB_URL.format(
            host=host, partner=self.partner, site=self.site, job=job_id
        )
        label = ", ".join(dict.fromkeys(v for f in places if (v := answers.get(f)))) or None
        country = _label_country(label)
        place = job_location(label, country_code=country)
        text = answers.get(text_field) or answers.get("jobdescription")
        description = body_text(text) if self.include_descriptions else ""
        try:
            return Job(
                url=HttpUrl(url),
                title=title,
                company=self.company_name or self.company_slug,
                ats_type=self.ats,
                # Scoped by the partner: a req id is the client's, listed on each of its sites.
                ats_id=f"{self.partner}/{job_id}",
                location=label,
                locations=[place] if place else None,
                country_iso=country,
                department=answers.get("department"),
                requisition_id=answers.get("autoreq") or job_id,
                source_updated_at=_day(answers.get("lastupdated")),
                description=description[:25_000] or None,
                fetched_at=datetime.now(UTC),
            )
        except ValidationError:
            return None


def _site(value: str) -> tuple[str, str]:
    """The partner and site ids in ``{partner}/{site}`` or a site address."""
    text = value.strip()
    if "://" in text or text.startswith(HOST):
        parts = urlsplit(text if "://" in text else f"https://{text}")
        if (parts.hostname or "").lower() != HOST:
            raise ScraperError(f"BrassRingScraper needs a {HOST} address, got {value!r}")
        query = {k.casefold(): v[0] for k, v in parse_qs(parts.query).items()}
        partner, site = query.get("partnerid", ""), query.get("siteid", "")
    else:
        partner, _, site = text.partition("/")
    if not _ID.fullmatch(partner) or not _ID.fullmatch(site):
        raise ScraperError(f"BrassRingScraper needs {{partner}}/{{site}} such as 25307/5238, got {value!r}")
    return partner, site


def _hidden(page: str, name: str) -> str | None:
    found = re.search(_HIDDEN.format(name=re.escape(name)), page)
    return found.group(1) if found else None


def _hidden_json(page: str, name: str) -> dict[str, Any] | None:
    value = _hidden(page, name)
    if not value:
        return None
    found = _json(html.unescape(value))
    return found or None


def _json(text: str) -> dict[str, Any]:
    try:
        found = json.loads(text)
    except json.JSONDecodeError:
        return {}
    return found if isinstance(found, dict) else {}


def _answers(questions: object, text_field: str) -> dict[str, str]:
    """Each field's value by its lower-case name; the text fields keep their markup."""
    found: dict[str, str] = {}
    for question in questions if isinstance(questions, list) else []:
        if isinstance(question, dict):
            name, value = question.get("QuestionName"), question.get("Value")
            if isinstance(name, str) and isinstance(value, str) and (text := value.strip()):
                key = name.casefold()
                found[key] = text if key in {text_field, "jobdescription"} else " ".join(html.unescape(text).split())
    return found


def _name(value: object) -> str | None:
    return value.strip().casefold() or None if isinstance(value, str) else None


def _place_fields(searched: object, shown: object) -> list[str]:
    """The fields that hold an opening's place, in the order the site shows them.

    The site's location search names them; a site without one shows them
    beside the title."""
    order = [n for v in (shown if isinstance(shown, list) else []) if (n := _name(v))]
    named = [n for v in (searched or "").split(",") if (n := _name(v)) and _FIELD.fullmatch(n)] if isinstance(searched, str) else []
    if named:
        return sorted(named, key=lambda n: order.index(n) if n in order else len(order))
    return [n for n in order if n not in _NOT_PLACES]


def _label_country(label: str | None) -> str | None:
    """The country of a place label: the one its places start with when they
    are written country first ("United States - New York, United States -
    Texas"), else the one it ends with."""
    if not label:
        return None
    heads = [_head_country(place) for place in label.split(",")]
    if not any(heads):
        return label_country(label)
    return heads[0] if len(set(heads)) == 1 else None


def _head_country(place: str) -> str | None:
    head, dash, _ = place.partition(" - ")
    # A place that starts with "Georgia" is far more often in the US state.
    if not dash or head.strip().casefold() == "georgia":
        return None
    return country_from_name(head, alpha3=False)


def _day(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value.strip(), "%d-%b-%Y").replace(tzinfo=UTC)
    except ValueError:
        return None
