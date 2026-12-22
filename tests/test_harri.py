"""Unit tests for HarriScraper (gateway.harri.com)."""

from __future__ import annotations

import json

import httpx
import pytest

from ats_scrapers.exceptions import DetailFetchError, PostingClosedError
from ats_scrapers.models import ATSType
from ats_scrapers.scrapers.harri import SEARCH_URL, HarriScraper

SAMPLE_RESULT = {
    "id": 2885627,
    "brand": {
        "id": 22236011,
        "name": "Via 313 Food Truck #1",
        "slug": "Via-313-Food-Truck-1-B3GccpjoaQPJ",
        "external_business_name": "Via 313 Pizza",
    },
    "hecs": ["Full Service"],
    "cuisines": ["Pizza"],
    "position": {"name": "Food Truck Team Member"},
    "locations": [
        {
            "longitude": -97.8384521,
            "latitude": 30.2364737,
            "city": "Austin",
            "state": "Texas",
            "country": "United States",
            "country_code": "US",
            "formatted_address": "12005 W US Hwy 290, Austin, TX 78737",
        }
    ],
    "createdTime": "2026-12-22T21:16:56Z",
    "publishTime": "2026-12-22T21:17:03Z",
    "compensation": {
        "rate": {"code": "PER_HOUR"},
        "compensation_from": 16.0,
        "compensation_to": 20.0,
        "plus_tips": True,
    },
}

JOB_LD = {
    "@context": "http://schema.org/",
    "@type": "JobPosting",
    "title": "Food Truck Team Member",
    "description": "<p>Join our food truck crew in Austin.</p>",
    "employmentType": ["FULL_TIME"],
    "industry": "Restaurant",
    "baseSalary": {
        "@type": "MonetaryAmount",
        "currency": "USD",
        "value": {"minValue": 16, "maxValue": 20, "unitText": "HOUR"},
    },
}

JOB_HTML = f"""<html><head>
<script type="application/ld+json">{json.dumps(JOB_LD)}</script>
</head><body><h1>Food Truck Team Member</h1></body></html>"""


def _mock_transport(*, detail_status: int = 200) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == SEARCH_URL:
            return httpx.Response(200, json={"data": {"hits": 1, "results": [SAMPLE_RESULT]}}, request=request)
        if str(request.url) == "https://harri.com/Via-313-Food-Truck-1-B3GccpjoaQPJ/job/2885627":
            if detail_status != 200:
                return httpx.Response(detail_status, text="gone", request=request)
            return httpx.Response(200, text=JOB_HTML, request=request)
        return httpx.Response(410, text="Gone", request=request)

    return httpx.MockTransport(handler)


@pytest.mark.asyncio
async def test_afetch_parses_search_and_jsonld_descriptions() -> None:
    scraper = HarriScraper(max_pages=1)
    scraper.transport = _mock_transport()
    jobs = await scraper.afetch()

    assert len(jobs) == 1
    job = jobs[0]
    assert job.ats_type == ATSType.HARRI
    assert job.ats_id == "2885627"
    assert job.title == "Food Truck Team Member"
    assert job.company == "Via 313 Pizza"
    assert job.location == "Austin, Texas, United States"
    assert job.country_iso == "US"
    assert job.lat == pytest.approx(30.2364737)
    assert job.lon == pytest.approx(-97.8384521)
    assert job.salary_min == 16.0
    assert job.salary_max == 20.0
    assert job.salary_currency == "USD"
    assert job.salary_period == "HOUR"
    assert job.employment_type == "FULL_TIME"
    assert job.department == "Restaurant"
    assert job.description and "food truck crew in Austin" in job.description
    assert job.posted_at is not None and job.posted_at.year == 2026


@pytest.mark.asyncio
async def test_afetch_without_descriptions_skips_html_requests() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200, json={"data": {"hits": 1, "results": [SAMPLE_RESULT]}}, request=request)

    scraper = HarriScraper(max_pages=1, include_descriptions=False)
    scraper.transport = httpx.MockTransport(handler)
    jobs = await scraper.afetch()
    assert len(jobs) == 1
    assert jobs[0].description is None
    assert calls == [SEARCH_URL]


def test_get_details_preserves_uuid_and_handles_closed_and_errors() -> None:
    scraper = HarriScraper(max_pages=1, include_descriptions=False)
    scraper.transport = _mock_transport()
    listed = scraper.fetch()[0].model_copy(
        update={"uuid": "0194f9d7-c1e0-7000-8000-000000000001"}
    )

    filled = scraper.get_details(listed)
    assert filled.uuid == listed.uuid
    assert filled.description and "food truck crew in Austin" in filled.description

    scraper.transport = _mock_transport(detail_status=410)
    with pytest.raises(PostingClosedError):
        scraper.get_details(listed)

    scraper.transport = _mock_transport(detail_status=503)
    with pytest.raises(DetailFetchError) as raised:
        scraper.get_details(listed)
    assert raised.value.status_code == 503
    assert scraper.get_description(listed) is None
