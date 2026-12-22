"""Unit tests for TraffitScraper ({tenant}.traffit.com/public/job_posts/published)."""

from __future__ import annotations

import json

import httpx
import pytest

from ats_scrapers.exceptions import (
    CompanyNotFoundError,
    DetailFetchError,
    PostingClosedError,
    ScraperError,
)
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
    listed = jobs[0].model_copy(
        update={"uuid": "0194f9d7-c1e0-7000-8000-000000000001", "lat": 50.06}
    )
    filled = scraper.get_details(listed)
    assert filled.uuid == listed.uuid
    assert filled.lat == 50.06
    assert filled.description and "Build geospatial platforms." in filled.description

    closed = listed.model_copy(update={"ats_id": "999999"})
    with pytest.raises(PostingClosedError):
        scraper.get_details(closed)


class _CountingTransport(httpx.MockTransport):
    def __init__(self, status: int = 200, body: object = SAMPLE_POSTS) -> None:
        self.calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            self.calls += 1
            if isinstance(body, str):
                return httpx.Response(status, text=body, request=request)
            return httpx.Response(status, json=body, request=request)

        super().__init__(handler)


def test_get_details_failure_raises_detail_fetch_error_once() -> None:
    scraper = TraffitScraper("applandeo", include_descriptions=False)
    scraper.transport = _mock_transport()
    listed = scraper.fetch()[0]

    scraper.transport = _CountingTransport(429, "slow down")
    with pytest.raises(DetailFetchError) as raised:
        scraper.get_details(listed)
    assert (raised.value.status_code, raised.value.body) == (429, "slow down")
    assert scraper.transport.calls == 1

    scraper.transport = _CountingTransport(200, "not-json")
    with pytest.raises(DetailFetchError):
        scraper.get_details(listed)


def test_get_description_returns_none_on_failure() -> None:
    scraper = TraffitScraper("applandeo", include_descriptions=False)
    scraper.transport = _mock_transport()
    listed = scraper.fetch()[0]

    scraper.transport = _CountingTransport(503, "down")
    assert scraper.get_description(listed) is None
    assert scraper.transport.calls == 1


def test_enrich_descriptions_reads_feed_once() -> None:
    scraper = TraffitScraper("applandeo", include_descriptions=False)
    scraper.transport = _mock_transport()
    jobs = scraper.fetch()
    assert jobs[0].description is None

    scraper.transport = _CountingTransport()
    assert scraper.enrich_descriptions(jobs) is jobs
    assert jobs[0].description and "Build geospatial platforms." in jobs[0].description
    assert scraper.transport.calls == 1

    scraper.transport = _mock_transport()
    jobs2 = scraper.fetch()
    scraper.transport = _CountingTransport(429, "slow down")
    assert scraper.enrich_descriptions(jobs2) is jobs2
    assert jobs2[0].description is None
