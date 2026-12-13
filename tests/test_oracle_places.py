"""Oracle places on a recorded listing page of ACI Worldwide: the primary
location, the requisition's other locations, their countries and the
workplace code."""

from __future__ import annotations

import json
import re
from pathlib import Path

import httpx
import pytest

from ats_scrapers.models import Job, JobLocation
from ats_scrapers.scrapers import oracle
from ats_scrapers.scrapers.oracle import OracleScraper

FIXTURE = Path(__file__).parent / "fixtures" / "oracle_listing" / "multi_place.json"
BASE = "https://ebwg.fa.us2.oraclecloud.com"
LISTING = (
    f"{BASE}/hcmRestApi/resources/latest/recruitingCEJobRequisitions?onlyData=true"
    "&finder=findReqs%3BsiteNumber%3DCX%2Climit%3D200%2Coffset%3D0"
    "&expand=requisitionList.secondaryLocations"
)


def _jobs(httpx_mock) -> dict[str, Job]:
    httpx_mock.add_response(url=LISTING, json=json.loads(FIXTURE.read_text()))
    scraper = OracleScraper(
        f"{BASE}/hcmUI/CandidateExperience/en/sites/CX", include_descriptions=False
    )
    return {(job.ats_id or "").rsplit(":", 1)[-1]: job for job in scraper.fetch()}


def test_every_place_of_a_multi_country_requisition(httpx_mock) -> None:
    job = _jobs(httpx_mock)["19624"]

    assert job.locations == [
        JobLocation(label="Omaha, NE, United States", country_iso="US", is_primary=True),
        JobLocation(label="Timisoara, Timis, Romania", country_iso="RO", is_primary=False),
        JobLocation(label="Norcross, GA, United States", country_iso="US", is_primary=False),
    ]
    assert job.location == (
        "Omaha, NE, United States; Timisoara, Timis, Romania; Norcross, GA, United States"
    )
    assert job.country_iso == "US"
    assert job.workplace_type == "hybrid"
    assert job.is_remote is None


def test_a_remote_country_with_a_place_in_another(httpx_mock) -> None:
    job = _jobs(httpx_mock)["18862"]

    assert job.locations == [
        JobLocation(label="South Africa", country_iso="ZA", is_primary=True),
        JobLocation(label="Timisoara, Timis, Romania", country_iso="RO", is_primary=False),
    ]
    assert job.location == "South Africa; Timisoara, Timis, Romania"
    assert job.country_iso == "ZA"
    assert job.workplace_type == "remote"
    assert job.is_remote is True


def test_several_places_in_one_country(httpx_mock) -> None:
    job = _jobs(httpx_mock)["20535"]

    assert [(place.label, place.country_iso) for place in job.locations or []] == [
        ("Pune, Maharashtra, India", "IN"),
        ("Bangalore, Karnataka, India", "IN"),
        ("Mumbai, Maharashtra, India", "IN"),
    ]
    assert job.country_iso == "IN"


def test_a_single_place_without_a_workplace_code(httpx_mock) -> None:
    job = _jobs(httpx_mock)["17608"]

    assert job.locations == [
        JobLocation(label="Timisoara, Timis, Romania", country_iso="RO", is_primary=True)
    ]
    assert job.location == "Timisoara, Timis, Romania"
    assert job.country_iso == "RO"
    assert job.workplace_type is None
    assert job.is_remote is None


def _parse(**fields: object) -> Job:
    return OracleScraper(BASE)._parse_job({"Id": "1", "Title": "Clerk", **fields}, BASE, "CX")


@pytest.mark.parametrize(
    ("code", "workplace", "remote"),
    [
        ("ORA_ON_SITE", "onsite", False),
        ("ORA_HYBRID", "hybrid", None),
        ("ORA_REMOTE", "remote", True),
        (None, None, None),
        ("ORA_OTHER", None, None),
    ],
)
def test_workplace_code(code: str | None, workplace: str | None, remote: bool | None) -> None:
    job = _parse(WorkplaceTypeCode=code)

    assert job.workplace_type == workplace
    assert job.is_remote is remote


def test_a_place_repeated_among_the_others_is_kept_once() -> None:
    place = {"Name": "Omaha, NE, United States", "CountryCode": "US"}
    job = _parse(
        PrimaryLocation="Omaha, NE, United States",
        PrimaryLocationCountry="US",
        secondaryLocations=[place, place],
    )

    assert job.locations == [
        JobLocation(label="Omaha, NE, United States", country_iso="US", is_primary=True)
    ]


def test_without_a_primary_name_the_others_are_the_places() -> None:
    job = _parse(
        PrimaryLocationCountry="RO",
        secondaryLocations=[{"Name": "Pune, Maharashtra, India", "CountryCode": "IN"}],
    )

    assert job.locations == [
        JobLocation(label="Pune, Maharashtra, India", country_iso="IN", is_primary=False)
    ]
    assert job.location == "Pune, Maharashtra, India"
    # The primary's country, which the requisition states without its name.
    assert job.country_iso == "RO"


def test_without_a_primary_the_job_has_no_country() -> None:
    job = _parse(
        secondaryLocations=[{"Name": "Pune, Maharashtra, India", "CountryCode": "IN"}],
    )

    assert job.locations == [
        JobLocation(label="Pune, Maharashtra, India", country_iso="IN", is_primary=False)
    ]
    assert job.country_iso is None


def test_one_name_in_two_countries_is_two_places() -> None:
    job = _parse(
        PrimaryLocation="London",
        PrimaryLocationCountry="GB",
        secondaryLocations=[{"Name": "London", "CountryCode": "CA"}],
    )

    assert job.locations == [
        JobLocation(label="London", country_iso="GB", is_primary=True),
        JobLocation(label="London", country_iso="CA", is_primary=False),
    ]
    assert job.country_iso == "GB"


def test_a_stated_country_without_any_place_is_the_jobs() -> None:
    job = _parse(PrimaryLocationCountry="ro")

    assert job.locations is None
    assert job.country_iso == "RO"


def test_a_single_remote_place_keeps_its_text() -> None:
    job = _parse(
        PrimaryLocation="Remote", PrimaryLocationCountry="US", WorkplaceTypeCode="ORA_REMOTE"
    )

    assert job.location == "Remote"
    assert job.country_iso == "US"


def test_the_text_is_the_primary_then_the_other_names() -> None:
    job = _parse(
        PrimaryLocation="Remote",
        PrimaryLocationCountry="US",
        secondaryLocations=[
            {"Name": "Kansas City, MO, United States", "CountryCode": "US"},
            {"Name": "MO, United States", "CountryCode": "US"},
            {"Name": "REMOTE", "CountryCode": "US"},
        ],
    )

    assert job.location == "Remote; Kansas City, MO, United States; MO, United States"


def test_a_tenant_refusing_the_places_keeps_its_jobs(httpx_mock, monkeypatch) -> None:
    monkeypatch.setattr(oracle, "PAGE_LIMIT", 2)
    rows = json.loads(FIXTURE.read_text())["items"][0]["requisitionList"]
    for row in rows:
        row.pop("secondaryLocations", None)

    def reply(request: httpx.Request) -> httpx.Response:
        if request.url.params["expand"] != "requisitionList":
            return httpx.Response(
                400,
                text=(
                    "URL request parameter expand with value "
                    "requisitionList.secondaryLocations is not valid."
                ),
            )
        offset = int(re.search(r"offset=(\d+)", request.url.params["finder"]).group(1))
        page = rows[offset:offset + 2]
        return httpx.Response(
            200, json={"items": [{"TotalJobsCount": len(rows), "requisitionList": page}]}
        )

    httpx_mock.add_callback(reply, is_reusable=True)
    scraper = OracleScraper(
        f"{BASE}/hcmUI/CandidateExperience/en/sites/CX", include_descriptions=False
    )

    jobs = {(job.ats_id or "").rsplit(":", 1)[-1]: job for job in scraper.fetch()}

    assert len(jobs) == 5
    assert jobs["19624"].location == "Omaha, NE, United States"
    assert jobs["19624"].locations == [
        JobLocation(label="Omaha, NE, United States", country_iso="US", is_primary=True)
    ]
    # Refused once: the next pages ask without the places at once.
    expands = [request.url.params["expand"] for request in httpx_mock.get_requests()]
    assert expands == [
        "requisitionList.secondaryLocations",
        "requisitionList",
        "requisitionList",
        "requisitionList",
    ]


def test_another_refusal_retries_that_page_without_the_places(httpx_mock, monkeypatch) -> None:
    monkeypatch.setattr(oracle, "PAGE_LIMIT", 2)
    rows = json.loads(FIXTURE.read_text())["items"][0]["requisitionList"]
    refused: list[bool] = []

    def reply(request: httpx.Request) -> httpx.Response:
        if request.url.params["expand"] != "requisitionList" and not refused:
            refused.append(True)
            return httpx.Response(400, text="<html>Bad Request</html>")
        offset = int(re.search(r"offset=(\d+)", request.url.params["finder"]).group(1))
        page = rows[offset:offset + 2]
        return httpx.Response(
            200, json={"items": [{"TotalJobsCount": len(rows), "requisitionList": page}]}
        )

    httpx_mock.add_callback(reply, is_reusable=True)
    scraper = OracleScraper(
        f"{BASE}/hcmUI/CandidateExperience/en/sites/CX", include_descriptions=False
    )

    jobs = {(job.ats_id or "").rsplit(":", 1)[-1]: job for job in scraper.fetch()}

    assert len(jobs) == 5
    expands = [request.url.params["expand"] for request in httpx_mock.get_requests()]
    assert expands == [
        "requisitionList.secondaryLocations",
        "requisitionList",
        "requisitionList.secondaryLocations",
        "requisitionList.secondaryLocations",
    ]
    # A page read with the places still gives them.
    assert len(jobs["20535"].locations or []) == 3
