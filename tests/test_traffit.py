"""Unit tests for TraffitScraper ({tenant}.traffit.com/public/job_posts/published)."""

from __future__ import annotations

import json

import httpx
import pytest

from ats_scrapers.exceptions import CompanyNotFoundError, PostingClosedError, ScraperError
from ats_scrapers.models import ATSType
from ats_scrapers.scrapers.traffit import TraffitScraper, parse_traffit_tenant

SAMPLE_POSTS = [
    {
        "id": 178,
        "url": "https://applandeo.traffit.com/public/an/7ecab7c4e68e69bef63e50ba3781119f76385541?source=career_page",
        "application_form": "https://applandeo.traffit.com/public/form/a/30037c96f8a0dc02ac237d0bd4ec263e50337668?source=career_page",
        "valid_start": "2026-10-30 15:41:48",
        "options": {"x_location": "Polska", "number_of_openings": "2"},
        "advert": {
            "name": "Fullstack Engineer",
            "language": "en",
            "values": [
                {"field_id": "description", "name": None, "value": "<p>Build geospatial platforms.</p>"},
                {
                    "field_id": "geolocation",
                    "name": None,
                    "value": json.dumps({"country": "Polska", "iso": "pl", "locality": "Kraków", "region1": "Małopolskie"}),
                },
                {"field_id": "requirements", "name": "Requirements", "value": "<ul><li>Python</li></ul>"},
                {"field_id": "f1", "name": "Google Is remote work", "value": "<p>YES</p>"},
                {"field_id": "f2", "name": "Google employment type", "value": "<p>FULL_TIME</p>"},
            ],
        },
    }
]


def _mock_transport(status: int = 200, body: object = SAMPLE_POSTS) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://applandeo.traffit.com/public/job_posts/published"
        if isinstance(body, str):
            return httpx.Response(status, text=body, request=request)
        return httpx.Response(status, json=body, request=request)

    return httpx.MockTransport(handler)


def test_parse_traffit_tenant() -> None:
    assert parse_traffit_tenant("applandeo") == "applandeo"
    assert parse_traffit_tenant("https://Applandeo.traffit.com/public/job_posts/published") == "applandeo"
    with pytest.raises(ScraperError):
        parse_traffit_tenant("www")
    with pytest.raises(ScraperError):
        parse_traffit_tenant("https://example.com/")


@pytest.mark.asyncio
async def test_afetch_parses_traffit_json_and_geolocation() -> None:
    scraper = TraffitScraper("applandeo", company_name="Applandeo")
    scraper.transport = _mock_transport()
    jobs = await scraper.afetch()

    assert len(jobs) == 1
    job = jobs[0]
    assert job.ats_type == ATSType.TRAFFIT
    assert job.ats_id == "178"
    assert job.title == "Fullstack Engineer"
    assert job.company == "Applandeo"
    assert job.location == "Kraków, Małopolskie, Polska"
    assert job.country_iso == "PL"
    assert job.is_remote is True
    assert job.employment_type == "FULL_TIME"
    assert str(job.apply_url).startswith("https://applandeo.traffit.com/public/form/a/")
    assert job.description and "Build geospatial platforms." in job.description
    assert "Requirements" in job.description
    assert job.posted_at is not None and job.posted_at.year == 2026


@pytest.mark.asyncio
async def test_afetch_omits_descriptions_when_disabled() -> None:
    scraper = TraffitScraper("applandeo", include_descriptions=False)
    scraper.transport = _mock_transport()
    jobs = await scraper.afetch()
    assert len(jobs) == 1
    assert jobs[0].description is None


@pytest.mark.asyncio
async def test_afetch_404_raises_company_not_found() -> None:
    scraper = TraffitScraper("applandeo")
    scraper.transport = _mock_transport(status=404, body="Not Found")
    with pytest.raises(CompanyNotFoundError):
        await scraper.afetch()


def test_get_details_returns_live_job_and_raises_when_closed() -> None:
    scraper = TraffitScraper("applandeo", include_descriptions=False)
    scraper.transport = _mock_transport()
    jobs = scraper.fetch()
    filled = scraper.get_details(jobs[0])
    assert filled.description and "Build geospatial platforms." in filled.description

    closed = jobs[0].model_copy(update={"ats_id": "999999"})
    with pytest.raises(PostingClosedError):
        scraper.get_details(closed)
