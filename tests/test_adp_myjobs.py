"""Tests for the ADP Recruiting Management (myjobs.adp.com) scraper, on
requisitions recorded from live sites in December 2026."""

from __future__ import annotations

import copy
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from ats_scrapers.exceptions import CompanyNotFoundError, ScraperError
from ats_scrapers.models import ATSType, JobLocation
from ats_scrapers.resolve import resolve_careers_url
from ats_scrapers.scrapers import ADPMyJobsScraper, ScraperRegistry
from ats_scrapers.scrapers.adp_myjobs import site_domain

FIXTURES = Path(__file__).parent / "fixtures" / "adp_myjobs"
SITE_URL = "https://myjobs.adp.com/public/staffing/v1/career-site/esacareers"
LISTING_RE = re.compile(
    r"^https://my\.adp\.com/myadp_prefix/mycareer/public/staffing/v1/"
    r"job-requisitions/apply-custom-filters\?"
)
# Recorded rows: a five-place posting, one without a work level, a Wendy's
# posting and a Hendrickson posting without a posting date.
MULTI, NO_LEVEL, WENDYS, UNDATED = "5001240037906", "5001242264806", "5001151050106", "5001232599506"


def _site() -> dict[str, Any]:
    return json.loads((FIXTURES / "career_site.json").read_text())


def _rows() -> dict[str, dict[str, Any]]:
    rows = json.loads((FIXTURES / "requisitions.json").read_text())
    return {row["reqId"]: row for row in rows}


def _serve(httpx_mock, pages: list[list[dict[str, Any]]], count: int) -> list[httpx.Request]:
    """Answer the site, then each listing page by its ``$skip``."""
    httpx_mock.add_response(url=SITE_URL, json=_site())
    starts = [sum(len(page) for page in pages[:index]) for index in range(len(pages))]
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        skip = int(request.url.params["$skip"])
        page = pages[starts.index(skip)] if skip in starts else []
        return httpx.Response(200, json={"count": count, "jobRequisitions": page})

    httpx_mock.add_callback(answer, url=LISTING_RE, is_reusable=True)
    return seen


def test_registered_and_resolved() -> None:
    assert ScraperRegistry.get(ATSType.ADP_MYJOBS) is ADPMyJobsScraper
    resolved = resolve_careers_url("https://myjobs.adp.com/wendys/cx/job-details?reqId=5001151050106")
    assert resolved is not None and resolved.ats is ATSType.ADP_MYJOBS
    assert site_domain(resolved.slug) == "wendys"


@pytest.mark.parametrize(
    ("slug", "domain"),
    [
        ("wendys", "wendys"),
        (" Wendys ", "wendys"),
        ("https://myjobs.adp.com/wendys/cx/job-listing", "wendys"),
        ("myjobs.adp.com/esacareers/cx/job-details?reqId=1", "esacareers"),
    ],
)
def test_site_domain_accepts_names_and_addresses(slug: str, domain: str) -> None:
    assert site_domain(slug) == domain


@pytest.mark.parametrize(
    "slug",
    ["", "public", "wen.dys", "../wendys", "https://evil.example/wendys/cx/job-listing"],
)
def test_site_domain_rejects_other_input(slug: str) -> None:
    with pytest.raises(ScraperError):
        site_domain(slug)


def test_reads_every_page_with_the_site_token(httpx_mock) -> None:
    rows = _rows()
    seen = _serve(httpx_mock, [[rows[MULTI], rows[NO_LEVEL]], [rows[WENDYS], rows[UNDATED]]], count=4)

    jobs = ADPMyJobsScraper("esacareers", company_name="ESA Management").fetch()

    assert [job.ats_id for job in jobs] == [MULTI, NO_LEVEL, WENDYS, UNDATED]
    assert [request.url.params["$skip"] for request in seen] == ["0", "2"]
    for request in seen:
        assert request.headers["myjobstoken"] == "scrubbed-token"
        assert request.url.params["$top"] == "100"
        assert request.url.params["tz"] == "America/Denver"
    job = jobs[1]
    assert job.global_id == f"adp_myjobs:{NO_LEVEL}"
    assert str(job.url) == f"https://myjobs.adp.com/esacareers/cx/job-details?reqId={NO_LEVEL}"
    assert job.title == "Account Services Coordinator"
    assert job.company == "ESA Management"
    assert job.requisition_id == rows[NO_LEVEL]["clientRequisitionID"]
    assert job.posted_at == datetime(2026, 12, 8, 20, 29, 53, tzinfo=UTC)
    # No work level: nothing to say about the hours.
    assert job.employment_type is None and job.commitment is None
    assert jobs[2].employment_type == "PART_TIME" and jobs[2].commitment == "Part-time"
    assert jobs[3].posted_at is None


def test_places_come_from_the_requisition_addresses(httpx_mock) -> None:
    rows = _rows()
    _serve(httpx_mock, [[rows[MULTI], rows[WENDYS]]], count=2)

    multi, wendys = ADPMyJobsScraper("esacareers").fetch()

    # Five offices in source order; the primary one sets the coordinates.
    assert [place.city for place in multi.locations or []] == [
        "Phoenix", "Alexandria", "Irving", "Orlando", "Charlotte",
    ]
    assert multi.locations is not None and multi.locations[-1] == JobLocation(
        label="Charlotte, NC, United States", city="Charlotte", region="NC",
        country_iso="US", is_primary=True,
    )
    assert multi.location is not None and multi.location.startswith(
        "Phoenix, AZ, United States; Alexandria, VA, United States; "
    )
    primary = rows[MULTI]["requisitionLocations"][-1]["address"]["geoCoordinate"]
    assert (multi.lat, multi.lon) == (primary["latitude"], primary["longitude"])
    assert multi.country_iso == "US" and multi.region == "North America"
    # Wendy's marks its only place as not posted; it is still where the job is.
    assert wendys.location == "Houston, TX, United States"


def test_country_comes_from_the_alpha3_code(httpx_mock) -> None:
    row = copy.deepcopy(_rows()[UNDATED])
    row["requisitionLocations"][0]["address"].update(
        cityName="Woodstock", countrySubdivisionLevel1={"codeValue": "ON"},
        country={"codeValue": "CAN", "longName": "Canada"},
    )
    other = copy.deepcopy(_rows()[UNDATED])
    other["reqId"] = "5001232599507"
    del other["requisitionLocations"][0]["address"]["country"]
    del other["requisitionLocations"][0]["address"]["geoCoordinate"]
    _serve(httpx_mock, [[row, other]], count=2)

    canada, unknown = ADPMyJobsScraper("esacareers").fetch()

    assert canada.country_iso == "CA" and canada.location == "Woodstock, ON, Canada"
    assert unknown.country_iso is None and unknown.region is None
    assert unknown.location == "Mount Vernon, MO"
    assert (unknown.lat, unknown.lon) == (None, None)


def test_places_in_several_countries_leave_the_country_unset(httpx_mock) -> None:
    row = copy.deepcopy(_rows()[MULTI])
    row["requisitionLocations"][0]["address"]["country"] = {"codeValue": "CAN", "longName": "Canada"}
    _serve(httpx_mock, [[row]], count=1)

    (job,) = ADPMyJobsScraper("esacareers").fetch()

    assert job.country_iso is None and job.region is None
    assert {place.country_iso for place in job.locations or []} == {"CA", "US"}


def test_descriptions_can_be_left_out(httpx_mock) -> None:
    _serve(httpx_mock, [[_rows()[NO_LEVEL]]], count=1)

    (job,) = ADPMyJobsScraper("esacareers", include_descriptions=False).fetch()

    assert job.description is None and job.title == "Account Services Coordinator"


def test_description_is_text_from_both_sections(httpx_mock) -> None:
    rows = _rows()
    _serve(httpx_mock, [[rows[NO_LEVEL], rows[WENDYS]]], count=2)

    coordinator, wendys = ADPMyJobsScraper("esacareers").fetch()

    text = coordinator.description or ""
    assert "<" not in text and "&amp;" not in text and "\xa0" not in text
    # The job text, then the qualifications ADP shows as "Requirements".
    assert text.index("POSITION PURPOSE AND SUMMARY") < text.index("KNOWLEDGE, SKILLS, ABILITIES & COMPETENCIES")
    assert wendys.description == "Location: 3710 Scott St, Houston, Texas 77004"


def test_a_posting_repeated_across_pages_is_kept_once(httpx_mock) -> None:
    rows = _rows()
    moved = copy.deepcopy(rows[NO_LEVEL])
    moved["jobTitle"] = moved["publishedJobTitle"] = "Shifted copy"
    _serve(httpx_mock, [[rows[MULTI], rows[NO_LEVEL]], [moved, rows[WENDYS]]], count=4)

    jobs = ADPMyJobsScraper("esacareers").fetch()

    assert [job.ats_id for job in jobs] == [MULTI, NO_LEVEL, WENDYS]
    assert jobs[1].title == "Account Services Coordinator"


def test_rows_without_an_id_or_title_are_skipped(httpx_mock) -> None:
    rows = _rows()
    untitled = {**rows[MULTI], "jobTitle": " ", "publishedJobTitle": None}
    unnumbered = {**rows[NO_LEVEL], "reqId": None}
    _serve(httpx_mock, [[untitled, unnumbered, rows[WENDYS]]], count=3)

    assert [job.ats_id for job in ADPMyJobsScraper("esacareers").fetch()] == [WENDYS]


def test_company_defaults_to_the_site_client_name(httpx_mock) -> None:
    _serve(httpx_mock, [[_rows()[WENDYS]]], count=1)

    assert ADPMyJobsScraper("esacareers").fetch()[0].company == "ESA Management, LLC"


def test_an_empty_site_reads_one_page(httpx_mock) -> None:
    seen = _serve(httpx_mock, [], count=0)

    assert ADPMyJobsScraper("esacareers").fetch() == []
    assert len(seen) == 1


def test_a_listing_that_ends_early_raises(httpx_mock) -> None:
    rows = _rows()
    _serve(httpx_mock, [[rows[MULTI], rows[NO_LEVEL]]], count=5)

    with pytest.raises(ScraperError, match="listed 2 of 5"):
        ADPMyJobsScraper("esacareers").fetch()


def test_unknown_site_is_not_found(httpx_mock) -> None:
    httpx_mock.add_response(
        url="https://myjobs.adp.com/public/staffing/v1/career-site/nosuchsite",
        status_code=400,
        json={"requestId": "7590174b-b739-4a6f-a787-88cb34b2e09a", "message": "Careersite not found"},
    )

    with pytest.raises(CompanyNotFoundError):
        ADPMyJobsScraper("nosuchsite").fetch()


def test_inactive_site_is_not_found(httpx_mock) -> None:
    httpx_mock.add_response(url=SITE_URL, json={**_site(), "active": False})

    with pytest.raises(CompanyNotFoundError):
        ADPMyJobsScraper("esacareers").fetch()


def test_site_without_a_token_raises(httpx_mock) -> None:
    httpx_mock.add_response(url=SITE_URL, json={**_site(), "myJobsToken": None})

    with pytest.raises(ScraperError, match="no job token"):
        ADPMyJobsScraper("esacareers").fetch()
