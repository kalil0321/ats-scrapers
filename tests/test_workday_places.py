"""Workday places: every place in ``locations`` with the country its payload or
label states, ``location`` built from the same labels, and the job's country
taken from the primary place."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers import workday
from ats_scrapers.scrapers.workday import WorkdayScraper

FIXTURES = Path(__file__).parent / "fixtures" / "workday_details"

NVIDIA = "https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite"
HP = "https://hp.wd5.myworkdayjobs.com/ExternalCareerSite"
SALESFORCE = "https://salesforce.wd12.myworkdayjobs.com/External_Career_Site"
ACME = "https://acme.wd1.myworkdayjobs.com/External"
ACME_API = "https://acme.wd1.myworkdayjobs.com/wday/cxs/acme/External"


def _detail_url(site: str, path: str) -> str:
    host, board = site.rsplit("/", 1)
    tenant = host.split("//", 1)[1].split(".", 1)[0]
    return f"{host}/wday/cxs/{tenant}/{board}{path}"


def _job(site: str, path: str, location: str | None = "2 Locations") -> Job:
    return Job(
        url=site + path,
        title="Engineer",
        company="Acme",
        ats_type=ATSType.WORKDAY,
        location=location,
        raw={"externalPath": path},
        fetched_at=datetime.now(UTC),
    )


def _places(job: Job) -> list[tuple[str, str | None, bool | None]]:
    return [(place.label, place.country_iso, place.is_primary) for place in job.locations or []]


@pytest.mark.parametrize(
    ("site", "path", "fixture", "country", "places"),
    [
        (
            NVIDIA,
            "/job/UK-Remote/Senior-Solutions-Architect--FDE_JR2031154",
            "two_countries_named_first.json",
            "GB",
            [("UK, Remote", "GB", True), ("Switzerland, Remote", "CH", False)],
        ),
        (
            HP,
            "/job/Sant-Cugat-del-Valles-Barcelona-Spain/EMEA-Factory-Services-Project-Manager_3170585-1",
            "two_countries_named_last.json",
            "ES",
            [
                ("Sant Cugat del Valles, Barcelona, Spain", "ES", True),
                ("Praha, Praha, Czechia", "CZ", False),
            ],
        ),
        (
            SALESFORCE,
            "/job/India---Mumbai/Salesforce-Technical-Architect_JR369891",
            "one_country_named_first.json",
            "IN",
            [("India - Mumbai", "IN", True), ("India - Gurgaon", "IN", False)],
        ),
    ],
)
def test_every_place_of_a_recorded_posting_has_its_country(
    httpx_mock, site: str, path: str, fixture: str, country: str, places: list[Any],
) -> None:
    payload = json.loads((FIXTURES / fixture).read_text())
    httpx_mock.add_response(url=_detail_url(site, path), json=payload)

    result = WorkdayScraper(site).get_details(_job(site, path))

    assert _places(result) == places
    assert result.country_iso == country
    assert result.location == " | ".join(label for label, *_ in places)


def _info(label: str, code: str | None, additional: list[Any]) -> dict[str, Any]:
    info: dict[str, Any] = {"location": label, "additionalLocations": additional}
    if code:
        info["jobRequisitionLocation"] = {"descriptor": label, "country": {"alpha2Code": code}}
    return info


@pytest.mark.parametrize(
    ("info", "countries"),
    [
        # Codes first, the tenant's own and others.
        (
            _info("USA - CA - San Jose", "US", [
                "GBR-London", "DEU - Munich", "US-NY-New York", "Georgia - Remote", "California - Irvine",
            ]),
            ["US", "GB", "DE", "US", None, None],
        ),
        # Names first; a city named like a country stays in the country before it.
        (
            _info("US, CA, Santa Clara", "US", ["US, PA, Lebanon", "Israel, Yokneam", "Korea, Seoul"]),
            ["US", "US", "IL", None],
        ),
        # "City, ST" labels open with no country, so a town named like one is no country.
        (
            _info("Holland, MI", "US", ["Lebanon, PA", "Berlin, Germany", "Jordan, MN"]),
            ["US", None, "DE", None],
        ),
        # A primary that also ends with its country shows no order.
        (
            _info("Singapore, Singapore", "SG", ["Lebanon, Ohio, United States", "Jordan, MN"]),
            ["SG", "US", None],
        ),
        # A hyphenated name is no code followed by a place.
        (_info("India - Mumbai", "IN", ["Guinea-Bissau"]), ["IN", "GW"]),
        # Without a code the primary's label counts only by its ending.
        (_info("USA - NY - New York", None, ["Berlin, Germany", "USA - CA - San Francisco"]), [None, "DE", None]),
    ],
)
def test_additional_places_take_the_country_their_label_states(
    info: dict[str, Any], countries: list[str | None],
) -> None:
    places = workday._detail_places(info)

    assert [place.country_iso for place in places or []] == countries


def test_the_posting_country_stands_in_for_a_missing_code() -> None:
    info = {
        "location": "UK, Remote",
        "additionalLocations": ["Switzerland, Remote"],
        "country": {"descriptor": "United Kingdom"},
    }

    places = workday._detail_places(info) or []

    assert [(place.label, place.country_iso) for place in places] == [
        ("UK, Remote", "GB"), ("Switzerland, Remote", "CH"),
    ]


def test_location_keeps_the_source_strings_including_described_ones(httpx_mock) -> None:
    path = "/job/Berlin/Engineer_R1"
    httpx_mock.add_response(url=f"{ACME_API}{path}", json={"jobPostingInfo": {
        "title": "Engineer",
        "location": "Berlin, Germany",
        "additionalLocations": [{"descriptor": "Paris, France"}, "Remote"],
        "jobRequisitionLocation": {"descriptor": "Berlin, Germany", "country": {"alpha2Code": "DE"}},
    }})

    result = WorkdayScraper(ACME).get_details(_job(ACME, path, location="Berlin, Germany"))

    assert result.location == "Berlin, Germany | Paris, France | Remote"
    assert _places(result) == [("Berlin, Germany", "DE", True), ("Paris, France", "FR", False)]
    assert result.country_iso == "DE"


def test_a_remote_primary_stays_remote_in_the_text(httpx_mock) -> None:
    path = "/job/Remote/Engineer_R1"
    httpx_mock.add_response(url=f"{ACME_API}{path}", json={"jobPostingInfo": {
        "title": "Engineer",
        "location": "Remote",
        "additionalLocations": ["Berlin, Germany"],
        "jobRequisitionLocation": {"descriptor": "Remote", "country": {"alpha2Code": "US"}},
    }})

    result = WorkdayScraper(ACME).get_details(_job(ACME, path))

    assert result.location == "Remote | Berlin, Germany"
    assert _places(result) == [("US", "US", True), ("Berlin, Germany", "DE", False)]
    assert result.country_iso == "US"


def test_a_dropped_primary_leaves_the_job_without_a_country(httpx_mock) -> None:
    path = "/job/Remote/Engineer_R1"
    httpx_mock.add_response(url=f"{ACME_API}{path}", json={"jobPostingInfo": {
        "title": "Engineer", "location": "Remote", "additionalLocations": ["Berlin, Germany"],
    }})

    result = WorkdayScraper(ACME).get_details(_job(ACME, path))

    assert result.location == "Remote | Berlin, Germany"
    assert _places(result) == [("Berlin, Germany", "DE", False)]
    assert result.country_iso is None


@pytest.mark.parametrize(
    "requisition",
    [
        {"descriptor": "Berlin, Germany", "country": {"alpha2Code": "DE"}},
        {"descriptor": "BER01 - Berlin, Germany (BER01)", "country": {"alpha2Code": "DE"}},
    ],
)
def test_a_single_place_leaves_the_listing_text_as_it_is(
    httpx_mock, requisition: dict[str, Any],
) -> None:
    path = "/job/Berlin/Engineer_R1"
    info: dict[str, Any] = {"title": "Engineer", "jobRequisitionLocation": requisition}
    if requisition["descriptor"] == "Berlin, Germany":
        info["location"] = "Berlin, Germany"
    httpx_mock.add_response(url=f"{ACME_API}{path}", json={"jobPostingInfo": info})

    result = WorkdayScraper(ACME).get_details(_job(ACME, path, location="Berlin, Germany"))

    assert result.location == "Berlin, Germany"
    assert [place.country_iso for place in result.locations or []] == ["DE"]
    assert result.country_iso == "DE"


def test_a_work_mode_alone_replaces_the_rollup_as_text(httpx_mock) -> None:
    path = "/job/Remote/Engineer_R1"
    httpx_mock.add_response(url=f"{ACME_API}{path}", json={"jobPostingInfo": {
        "title": "Engineer", "location": "Remote", "additionalLocations": ["Remote"],
    }})

    result = WorkdayScraper(ACME).get_details(_job(ACME, path))

    assert result.location == "Remote"
    assert result.locations is None
    assert result.country_iso is None


def test_listing_places_take_a_country_only_from_their_ending(httpx_mock) -> None:
    rows = [
        ("Berlin, Germany", "R1"), ("US, CA, Santa Clara", "R2"), ("3 Locations", "R3"), ("Remote", "R4"),
    ]
    httpx_mock.add_response(url=f"{ACME_API}/jobs", json={"total": len(rows), "jobPostings": [
        {"title": "Engineer", "externalPath": f"/job/X/Engineer_{req}", "locationsText": text,
         "bulletFields": [req]}
        for text, req in rows
    ]})

    jobs = WorkdayScraper(ACME, include_descriptions=False).fetch()

    found = {job.requisition_id: (job.location, job.country_iso, _places(job)) for job in jobs}
    assert found == {
        "R1": ("Berlin, Germany", "DE", [("Berlin, Germany", "DE", None)]),
        "R2": ("US, CA, Santa Clara", None, [("US, CA, Santa Clara", None, None)]),
        "R3": ("3 Locations", None, []),
        "R4": ("Remote", None, []),
    }


def test_a_listing_without_a_place_text_takes_the_bullet_its_path_is_filed_under(httpx_mock) -> None:
    rows = [
        ("/job/Chennai/Engineer_ATCI-1-S2", ["ATCI-1-S2", "Chennai"]),
        ("/job/Navi-Mumbai/Engineer_ATCI-2-S3", ["ATCI-2-S3", "Navi Mumbai"]),
        ("/job/Paris/Engineer_JR3", ["France", "Paris", "JR3"]),
        ("/job/Sao-Paulo/Engineer_R4", ["R4", "São Paulo"]),
        ("/job/NA/Engineer_R5", ["R5"]),
        ("/job/Easley/Engineer_24919", ["24919", "Greenville"]),
        ("/job/北京/Engineer_R6", ["中国", "北京", "R6"]),
        ("/job/%E4%B8%8A%E6%B5%B7/Engineer_R7", ["中国", "上海", "R7"]),
        ("/job/---/Engineer_R8", ["-", "R8"]),
    ]
    httpx_mock.add_response(url=f"{ACME_API}/jobs", json={"total": len(rows), "jobPostings": [
        {"title": "Engineer", "externalPath": path, "bulletFields": bullets} for path, bullets in rows
    ]})

    jobs = WorkdayScraper(ACME, include_descriptions=False).fetch()

    found = {str(job.url).rsplit("_", 1)[-1]: (job.location, [place.label for place in job.locations or []]) for job in jobs}
    assert found == {
        "ATCI-1-S2": ("Chennai", ["Chennai"]),
        "ATCI-2-S3": ("Navi Mumbai", ["Navi Mumbai"]),
        "JR3": ("Paris", ["Paris"]),
        "R4": ("São Paulo", ["São Paulo"]),
        "R5": (None, []),
        "24919": (None, []),
        "R6": ("北京", ["北京"]),
        "R7": ("上海", ["上海"]),
        "R8": (None, []),
    }


@pytest.mark.parametrize("listing", [None, "2 Locations"])
@pytest.mark.parametrize("primary", [None, "   "])
def test_requisition_place_fills_missing_primary_text(httpx_mock, listing, primary) -> None:
    path = "/job/Engineer_R1"
    httpx_mock.add_response(url=f"{ACME_API}{path}", json={"jobPostingInfo": {
        "title": "Engineer",
        "location": primary,
        "jobRequisitionLocation": {"descriptor": " Leeds, UK ", "country": {"alpha2Code": "GB"}},
        "additionalLocations": ["York, UK", "Leeds, UK"],
    }})
    result = WorkdayScraper(ACME).get_details(_job(ACME, path, location=listing))

    assert result.location == "Leeds, UK | York, UK"
    assert result.country_iso == "GB"
    assert _places(result)[0] == ("Leeds, UK", "GB", True)
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.parametrize("descriptor", [None, "   ", 1, "Other (DO NOT USE)"])
def test_invalid_requisition_label_does_not_fill_an_empty_location(httpx_mock, descriptor) -> None:
    path = "/job/Engineer_R1"
    httpx_mock.add_response(url=f"{ACME_API}{path}", json={"jobPostingInfo": {
        "title": "Engineer",
        "jobRequisitionLocation": {"descriptor": descriptor},
    }})
    result = WorkdayScraper(ACME).get_details(_job(ACME, path, location=None))
    assert result.location is None


@pytest.mark.parametrize(
    "listing, extra, expected",
    [
        (None, {}, "Leeds"),
        pytest.param("   ", {}, "Leeds", id="blank-listing"),
        ("Leeds City Centre", {}, "Leeds City Centre"),
        pytest.param("Leeds City Centre", {"additionalLocations": [None]}, "Leeds City Centre", id="null-additional"),
    ],
)
def test_requisition_place_preserves_specific_listing_text(httpx_mock, listing, extra, expected) -> None:
    path = "/job/Engineer_R1"
    httpx_mock.add_response(url=f"{ACME_API}{path}", json={"jobPostingInfo": {
        "title": "Engineer",
        "jobRequisitionLocation": {"descriptor": "Leeds"},
        **extra,
    }})
    result = WorkdayScraper(ACME).get_details(_job(ACME, path, location=listing))
    assert _places(result) == [("Leeds", None, True)]
    assert result.location == expected
