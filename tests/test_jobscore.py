"""Unit tests for the JobScore JSON feed scraper."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import httpx
import pytest

from ats_scrapers.exceptions import (
    CompanyNotFoundError,
    DetailFetchError,
    PostingClosedError,
    ScraperError,
)
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers.jobscore import JobScoreScraper, parse_jobscore_slug

FEED_PAYLOAD = {
    "publisher": "JobScore",
    "company_name": "6am CoreCollective",
    "company_code": "6amcc",
    "company_url": "http://www.6amcc.com",
    "jobs": [
        {
            "id": "a3a4sLhOnnpPDZCxBZSzOX",
            "title": "Rehab Coordinator Specialist  ",
            "company_name": "6am CoreCollective",
            "company_code": "6amcc",
            "apply_url": "https://careers.jobscore.com/apply_flow/applications/go?job_id=a3a4sLhOnnpPDZCxBZSzOX",
            "detail_url": "https://careers.jobscore.com/careers/6amcc/jobs/rehab-coordinator-specialist-a3a4sLhOnnpPDZCxBZSzOX?",
            "department": "CoreLend Financial",
            "location": "Memphis, TN",
            "city": "Memphis",
            "state": "TN",
            "country": "US",
            "experience_level": "Associate",
            "opened_date": "2026-09-15T02:43:19.521Z",
            "last_updated_date": "2026-09-17T20:13:28.657Z",
            "description": "<p>Coordinate rehab operations.</p><ul><li>Manage schedules</li><li>Track budgets</li></ul>",
            "job_type": "Full Time",
            "remote": "No | Must be able to work onsite all of the time",
            "public_salary_minimum": 4000000,
            "public_salary_maximum": 5000000,
            "public_compensation_interval": "per year",
            "currency_code": "USD",
            "formatted_public_compensation": "From $40,000 to $50,000 per year",
        },
        {
            "id": "b7c8dLhOnnpPDZCxBZSzOY",
            "title": "Remote Support Specialist",
            "detail_url": "https://careers.jobscore.com/careers/6amcc/jobs/remote-support-b7c8dLhOnnpPDZCxBZSzOY",
            "location": "Remote",
            "country": "US",
            "job_type": "Full Time, Part Time",
            "remote": "Yes | Can telecommute / work remotely 100% of the time",
            "public_salary_minimum": 1705,
            "public_salary_maximum": 2200,
            "public_compensation_interval": "per hour",
            "currency_code": "USD",
            "description": "<p>Help customers remotely.</p>",
        },
    ],
}


def test_parse_jobscore_slug() -> None:
    assert parse_jobscore_slug("6amcc") == "6amcc"
    assert parse_jobscore_slug("https://careers.jobscore.com/careers/6amcc") == "6amcc"
    assert (
        parse_jobscore_slug(
            "https://careers.jobscore.com/careers/6amcc/jobs/rehab-coordinator-a3a4sLhOnnpPDZCxBZSzOX"
        )
        == "6amcc"
    )
    assert parse_jobscore_slug("https://careers.jobscore.com/jobs/6amcc/feed.json") == "6amcc"

    for bad in ("careers", "jobs", "https://example.com/careers/acme", "https://careers.jobscore.com/", ""):
        with pytest.raises(ScraperError):
            parse_jobscore_slug(bad)


def test_fetch_parses_jobs_salary_and_website() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://careers.jobscore.com/jobs/6amcc/feed.json"
        return httpx.Response(200, text=json.dumps(FEED_PAYLOAD), request=request)

    scraper = JobScoreScraper("6amcc")
    scraper.transport = httpx.MockTransport(handler)
    jobs = scraper.fetch()

    assert len(jobs) == 2
    first = jobs[0]
    assert first.ats_type is ATSType.JOBSCORE
    assert first.ats_id == "a3a4sLhOnnpPDZCxBZSzOX"
    assert first.title == "Rehab Coordinator Specialist"
    assert first.company == "6am CoreCollective"
    assert str(first.company_website) == "http://www.6amcc.com/"
    assert str(first.url) == (
        "https://careers.jobscore.com/careers/6amcc/jobs/rehab-coordinator-specialist-a3a4sLhOnnpPDZCxBZSzOX"
    )
    assert first.department == "CoreLend Financial"
    assert first.location == "Memphis, TN"
    assert first.country_iso == "US"
    assert first.raw is not None and first.raw["experience_level"] == "Associate"
    assert first.employment_type == "FULL_TIME"
    assert first.workplace_type == "onsite"
    assert first.is_remote is False
    assert first.salary_min == 40000.0
    assert first.salary_max == 50000.0
    assert first.salary_currency == "USD"
    assert first.salary_period == "YEAR"
    assert first.posted_at == datetime(2026, 9, 15, 2, 43, 19, 521000, tzinfo=UTC)
    assert first.description == "Coordinate rehab operations.\nManage schedules\nTrack budgets"

    second = jobs[1]
    assert second.employment_type is None  # ambiguous "Full Time, Part Time"
    assert second.workplace_type == "remote"
    assert second.is_remote is True
    assert second.salary_min == 17.05
    assert second.salary_max == 22.0
    assert second.salary_period == "HOUR"


def test_fetch_404_raises_company_not_found() -> None:
    scraper = JobScoreScraper("missingco")
    scraper.transport = httpx.MockTransport(lambda req: httpx.Response(404, text="Not Found", request=req))
    with pytest.raises(CompanyNotFoundError):
        scraper.fetch()


def test_get_details_and_description_contracts() -> None:
    scraper = JobScoreScraper("6amcc", include_descriptions=False)
    scraper.transport = httpx.MockTransport(
        lambda req: httpx.Response(200, text=json.dumps(FEED_PAYLOAD), request=req)
    )

    stub = Job(
        url="https://careers.jobscore.com/careers/6amcc/jobs/remote-support-b7c8dLhOnnpPDZCxBZSzOY",
        title="Remote Support Specialist",
        company="Custom Employer",
        ats_type=ATSType.JOBSCORE,
        employment_type="FULL_TIME",
    )
    enriched = scraper.get_details(stub)
    assert enriched.uuid == stub.uuid
    assert enriched.company == "Custom Employer"
    assert enriched.ats_id == "b7c8dLhOnnpPDZCxBZSzOY"
    assert enriched.employment_type is None  # cleared because feed states ambiguous multi-type
    assert enriched.description == "Help customers remotely."
    assert scraper.get_description(stub) == "Help customers remotely."

    closed = Job(
        url="https://careers.jobscore.com/careers/6amcc/jobs/gone-zzzzzzzzzzzzzzzzzzzzzz",
        title="Gone",
        company="6am CoreCollective",
        ats_type=ATSType.JOBSCORE,
        ats_id="zzzzzzzzzzzzzzzzzzzzzz",
    )
    with pytest.raises(PostingClosedError):
        scraper.get_details(closed)
    assert scraper.get_description(closed) is None

    scraper.transport = httpx.MockTransport(lambda req: httpx.Response(503, text="down", request=req))
    with pytest.raises(DetailFetchError) as raised:
        scraper.get_details(stub)
    assert raised.value.status_code == 503
    assert scraper.get_description(stub) is None


def test_get_details_replaces_stale_compensation_fields() -> None:
    updated_feed = {
        "company_name": "6am CoreCollective",
        "jobs": [
            {
                "id": "a3a4sLhOnnpPDZCxBZSzOX",
                "title": "Rehab Coordinator Specialist",
                "detail_url": "https://careers.jobscore.com/careers/6amcc/jobs/rehab-a3a4sLhOnnpPDZCxBZSzOX",
                "public_salary_minimum": 1705,
                "public_salary_maximum": None,
                "public_compensation_interval": "per hour",
                "currency_code": "USD",
                "formatted_public_compensation": "$17.05 per hour",
                "description": "<p>Updated pay.</p>",
            }
        ],
    }
    scraper = JobScoreScraper("6amcc")
    scraper.transport = httpx.MockTransport(
        lambda req: httpx.Response(200, text=json.dumps(updated_feed), request=req)
    )
    stale = Job(
        url="https://careers.jobscore.com/careers/6amcc/jobs/rehab-a3a4sLhOnnpPDZCxBZSzOX",
        title="Rehab Coordinator Specialist",
        company="6am CoreCollective",
        ats_type=ATSType.JOBSCORE,
        ats_id="a3a4sLhOnnpPDZCxBZSzOX",
        salary_min=40000.0,
        salary_max=50000.0,
        salary_currency="USD",
        salary_period="YEAR",
        salary_summary="From $40,000 to $50,000 per year",
    )
    refreshed = scraper.get_details(stale)
    assert refreshed.salary_min == 17.05
    assert refreshed.salary_max is None
    assert refreshed.salary_currency == "USD"
    assert refreshed.salary_period == "HOUR"
    assert refreshed.salary_summary == "$17.05 per hour"
