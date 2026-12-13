"""Dayforce places on recorded Greenfield Global feed rows: the feed repeats a
posting once per place and culture, and names no primary place."""

from __future__ import annotations

import json
from pathlib import Path

from ats_scrapers.models import Job, JobLocation
from ats_scrapers.scrapers.dayforce import DayforceScraper

FIXTURE = Path(__file__).parent / "fixtures" / "dayforce" / "multi_place_feed.json"
API_URL = (
    "https://www.dayforcehcm.com/api/GGI/V1/JobFeeds"
    "?includeActivePostingOnly=true&internalJobBoardCode=CANDIDATEPORTAL"
)


def _jobs(httpx_mock) -> dict[str, Job]:
    httpx_mock.add_response(url=API_URL, json=json.loads(FIXTURE.read_text()))
    jobs = DayforceScraper("GGI/CANDIDATEPORTAL").fetch()
    return {job.requisition_id or "": job for job in jobs}


def test_a_posting_open_in_two_countries(httpx_mock) -> None:
    # Its third row is the virtual location, which names no place.
    job = _jobs(httpx_mock)["2675"]

    assert job.locations == [
        JobLocation(label="US", country_iso="US"),
        JobLocation(label="CA", country_iso="CA"),
    ]
    assert job.location == "US; CA"
    assert job.country_iso == "US"
    assert job.region == "North America"


def test_every_address_of_a_posting(httpx_mock) -> None:
    job = _jobs(httpx_mock)["2632"]

    assert job.locations == [
        JobLocation(
            label="1101 Isaac Shelby Drive, Shelbyville, KY, USA",
            city="Shelbyville",
            region="KY",
            country_iso="US",
        ),
        JobLocation(
            label="58 Vale Road, Brookfield, CT, USA", city="Brookfield", region="CT", country_iso="US"
        ),
    ]
    assert job.location == (
        "1101 Isaac Shelby Drive, Shelbyville, KY, USA; 58 Vale Road, Brookfield, CT, USA"
    )
    assert job.country_iso == "US"


def test_places_repeated_in_another_culture_are_kept_once(httpx_mock) -> None:
    job = _jobs(httpx_mock)["2695"]

    assert [(place.label, place.city, place.country_iso) for place in job.locations or []] == [
        ("3300 Marie-Victorin Blvd, Varennes, QC, CAN", "Varennes", "CA"),
        ("Mississauga, ON, CA", "Mississauga", "CA"),
    ]
    assert job.location == "3300 Marie-Victorin Blvd, Varennes, QC, CAN; Mississauga, ON, CA"
    assert job.language == "en"
    assert job.raw is not None
    assert job.raw["AvailableCultures"] == ["en-US", "fr-CA"]


def test_the_text_is_every_rows_own_location(httpx_mock) -> None:
    rows = json.loads(FIXTURE.read_text())
    first, second = (row for row in rows if row["ReferenceNumber"] == 2632)
    second.update(AddressLine1=None, City="Remote", State=None, Country=None, PostalCode=None)
    httpx_mock.add_response(url=API_URL, json=[first, second])

    [job] = DayforceScraper("GGI/CANDIDATEPORTAL").fetch()

    assert job.location == "1101 Isaac Shelby Drive, Shelbyville, KY, USA; Remote"
    assert [place.label for place in job.locations or []] == [
        "1101 Isaac Shelby Drive, Shelbyville, KY, USA"
    ]


def test_a_single_row_keeps_its_text(httpx_mock) -> None:
    first = next(row for row in json.loads(FIXTURE.read_text()) if row["ReferenceNumber"] == 2632)
    httpx_mock.add_response(url=API_URL, json=[first])

    [job] = DayforceScraper("GGI/CANDIDATEPORTAL").fetch()

    assert job.location == "1101 Isaac Shelby Drive, Shelbyville, KY, USA"


def test_the_text_comes_from_an_addressed_row_when_the_chosen_row_has_none(httpx_mock) -> None:
    addressed = next(
        row for row in json.loads(FIXTURE.read_text()) if row["ReferenceNumber"] == 2632
    )
    # The row without an address has the description, so it is the one chosen.
    unaddressed = {
        key: value
        for key, value in addressed.items()
        if key not in {"AddressLine1", "City", "State", "Country", "PostalCode"}
    }
    httpx_mock.add_response(url=API_URL, json=[{**addressed, "Description": ""}, unaddressed])

    [job] = DayforceScraper("GGI/CANDIDATEPORTAL").fetch()

    assert job.description == unaddressed["Description"]
    assert job.location == "1101 Isaac Shelby Drive, Shelbyville, KY, USA"
    assert job.country_iso == "US"
    assert [place.label for place in job.locations or []] == [
        "1101 Isaac Shelby Drive, Shelbyville, KY, USA"
    ]
