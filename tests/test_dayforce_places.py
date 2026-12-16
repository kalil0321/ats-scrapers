"""Dayforce places on a recorded Greenfield Global career-site search: a posting
names each of its places, and is listed again in every language of the site.
The recorded texts are cut to 160 characters; the listing does not read them."""

from __future__ import annotations

import json
from pathlib import Path

from ats_scrapers.models import Job, JobLocation
from ats_scrapers.scrapers.dayforce import DayforceScraper

FIXTURE = Path(__file__).parent / "fixtures" / "dayforce" / "multi_place_search.json"
SITE = "https://jobs.dayforcehcm.com"


def _jobs(httpx_mock) -> dict[str, Job]:
    recorded = json.loads(FIXTURE.read_text())
    httpx_mock.add_response(
        url=f"{SITE}/api/geo/GGI/sitecontext/GGI/CANDIDATEPORTAL/en-US", json=recorded["context"]
    )
    httpx_mock.add_response(url=f"{SITE}/api/auth/csrf", json={"csrfToken": "tok"})
    for culture, page in recorded["search"].items():
        httpx_mock.add_response(
            url=f"{SITE}/api/geo/GGI/jobposting/search",
            method="POST",
            match_json={
                "clientNamespace": "GGI",
                "jobBoardCode": "CANDIDATEPORTAL",
                "cultureCode": culture,
                "paginationStart": 0,
            },
            json=page,
        )
    jobs = DayforceScraper("GGI/CANDIDATEPORTAL").fetch()
    return {job.requisition_id or "": job for job in jobs}


def test_a_remote_posting_open_in_two_countries(httpx_mock) -> None:
    job = _jobs(httpx_mock)["2675"]

    assert job.locations == [
        JobLocation(label="CA", country_iso="CA"),
        JobLocation(label="US", country_iso="US"),
    ]
    assert job.location == "CA; US"
    assert (job.country_iso, job.region) == ("CA", "North America")
    assert job.is_remote is True


def test_every_place_of_a_posting(httpx_mock) -> None:
    job = _jobs(httpx_mock)["2632"]

    assert job.locations == [
        JobLocation(label="Brookfield, CT, US", city="Brookfield", region="CT", country_iso="US"),
        JobLocation(label="Shelbyville, KY, US", city="Shelbyville", region="KY", country_iso="US"),
    ]
    assert job.location == "Brookfield, CT, US; Shelbyville, KY, US"
    assert job.company == "Greenfield Global Inc."


def test_places_repeated_in_another_language_are_kept_once(httpx_mock) -> None:
    job = _jobs(httpx_mock)["2695"]

    assert [(place.label, place.city) for place in job.locations or []] == [
        ("Varennes, QC, CA", "Varennes"),
        ("Mississauga, ON, CA", "Mississauga"),
    ]
    assert job.location == "Varennes, QC, CA; Mississauga, ON, CA"
    assert job.language == "en"
    assert str(job.url) == f"{SITE}/en-US/GGI/CANDIDATEPORTAL/jobs/2695"
    assert job.raw is not None
    assert job.raw["AvailableCultures"] == ["en-IE", "en-US", "fr-CA"]


def test_a_posting_only_in_french(httpx_mock) -> None:
    job = _jobs(httpx_mock)["2067"]

    assert job.language == "fr"
    assert str(job.url) == f"{SITE}/fr-CA/GGI/CANDIDATEPORTAL/jobs/2067"
    assert job.location == "Varennes, QC, CA"
