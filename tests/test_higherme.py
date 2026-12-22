"""Unit tests for HigherMeScraper (api.higherme.com bulk XML feed + JSON details)."""

from __future__ import annotations

import httpx
import pytest

from ats_scrapers.exceptions import DetailFetchError, PostingClosedError, ScraperError
from ats_scrapers.models import ATSType
from ats_scrapers.scrapers.higherme import (
    DETAIL_API_BASE,
    DETAIL_INCLUDES,
    FEED_URL,
    HigherMeScraper,
)

SAMPLE_XML = """<?xml version="1.0" encoding="utf-8"?>
<source>
  <publisher><![CDATA[HigherMe]]></publisher>
  <job>
    <title><![CDATA[Counter Staff Gelato Team Member]]></title>
    <company><![CDATA[Amorino]]></company>
    <date><![CDATA[Thu, 08 Oct 26 18:30:46 +0000]]></date>
    <referencenumber><![CDATA[6ac7e15689b883.01800024-0]]></referencenumber>
    <url><![CDATA[https://app.higherme.com/jobs/289?utm_source=indeed&utm_medium=job_board]]></url>
    <sourcename><![CDATA[Amorino | NIMBA, LLC | Boston]]></sourcename>
    <description><![CDATA[<p>Welcome every customer.</p><ul><li>Serve gelato</li><li>Keep store clean</li></ul>]]></description>
    <jobtype><![CDATA[fulltime]]></jobtype>
    <city><![CDATA[Boston]]></city>
    <postalcode><![CDATA[02116]]></postalcode>
    <state><![CDATA[MA]]></state>
    <country><![CDATA[US]]></country>
    <email><![CDATA[private@example.com]]></email>
    <salary><![CDATA[$17.00 - $20.00 / hour]]></salary>
  </job>
  <job>
    <title><![CDATA[Shift Supervisor]]></title>
    <company><![CDATA[Tim Hortons]]></company>
    <date><![CDATA[Fri, 09 Oct 26 12:00:00 +0000]]></date>
    <url><![CDATA[https://app.higherme.com/jobs/64343b92820cd]]></url>
    <description><![CDATA[<p>Lead the morning shift.</p>]]></description>
    <jobtype><![CDATA[fulltime, parttime]]></jobtype>
    <city><![CDATA[Nanaimo]]></city>
    <state><![CDATA[BC]]></state>
    <country><![CDATA[CA]]></country>
  </job>
</source>
"""

DETAIL_JSON = {
    "data": {
        "id": "289",
        "attributes": {
            "title": "Counter Staff Gelato Team Member",
            "full_time": True,
            "part_time": False,
            "summary": "<p>Welcome every customer.</p>",
            "about": "<p>Amorino crafts artisanal gelato.</p>",
            "requirements": ["Friendly attitude", "Evening availability"],
            "salary": {"min": 17.0, "max": 20.0, "type": "hourly"},
            "status": "published",
            "date_posted": "2026-10-08T18:30:46+00:00",
            "updated_at": "2026-12-22T22:10:11+00:00",
            "valid_through": {"date": "2027-01-21 22:10:11", "timezone": "UTC"},
        },
        "relations": {
            "location": {
                "attributes": {
                    "city": "Boston",
                    "state": {"name": "Massachusetts", "short": "MA"},
                    "country": {"name": "United States", "short": "US"},
                    "latitude": 42.3492,
                    "longitude": -71.0819,
                },
                "relations": {
                    "brand": {
                        "attributes": {
                            "name": "Amorino",
                            "industry_key": "restaurant",
                        }
                    }
                },
            }
        },
    }
}


def _mock_transport(*, detail_status: int = 200, detail_body: object = DETAIL_JSON) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == FEED_URL:
            return httpx.Response(200, text=SAMPLE_XML, request=request)
        if url == f"{DETAIL_API_BASE}/289?includes={DETAIL_INCLUDES}":
            if isinstance(detail_body, str):
                return httpx.Response(detail_status, text=detail_body, request=request)
            return httpx.Response(detail_status, json=detail_body, request=request)
        return httpx.Response(404, json={"error": {"status_code": 404}}, request=request)

    return httpx.MockTransport(handler)


@pytest.mark.asyncio
async def test_afetch_streams_xml_feed_and_strips_tracking_and_email() -> None:
    scraper = HigherMeScraper()
    scraper.transport = _mock_transport()
    jobs = await scraper.afetch()

    assert len(jobs) == 2
    first = jobs[0]
    assert first.ats_type == ATSType.HIGHERME
    assert first.ats_id == "289"
    assert str(first.url) == "https://app.higherme.com/jobs/289"
    assert first.title == "Counter Staff Gelato Team Member"
    assert first.company == "Amorino"
    assert first.location == "Boston, MA, US"
    assert first.country_iso == "US"
    assert first.salary_summary == "$17.00 - $20.00 / hour"
    assert first.employment_type == "FULL_TIME"
    assert first.posted_at is not None and first.posted_at.year == 2026
    assert first.description == "Welcome every customer.\nServe gelato\nKeep store clean"
    assert first.raw and "email" not in first.raw

    second = jobs[1]
    assert second.ats_id == "64343b92820cd"
    assert second.country_iso == "CA"
    assert second.employment_type is None  # both fulltime & parttime


@pytest.mark.asyncio
async def test_afetch_rejects_doctype() -> None:
    scraper = HigherMeScraper()
    scraper.transport = httpx.MockTransport(lambda req: httpx.Response(200, text="<!DOCTYPE foo><source/>", request=req))
    with pytest.raises(ScraperError, match="unsupported XML declaration"):
        await scraper.afetch()


def test_get_details_and_get_description_preserve_uuid_and_metadata() -> None:
    scraper = HigherMeScraper(include_descriptions=False)
    scraper.transport = _mock_transport()
    listed = scraper.fetch()[0].model_copy(
        update={"uuid": "0194f9d7-c1e0-7000-8000-000000000001"}
    )
    assert listed.description is None

    filled = scraper.get_details(listed)
    assert filled.uuid == listed.uuid
    assert filled.lat == pytest.approx(42.3492)
    assert filled.salary_min == 17.0
    assert filled.salary_max == 20.0
    assert filled.salary_currency == "USD"
    assert filled.salary_period == "HOUR"
    assert filled.department == "restaurant"
    assert filled.description and "artisanal gelato" in filled.description

    # Deferred description enrichment adopts metadata onto job in-place
    desc = scraper.get_description(listed)
    assert desc and "artisanal gelato" in desc
    assert listed.department == "restaurant"

    # Closed (404) & unpublished status
    closed = listed.model_copy(update={"ats_id": "dead999"})
    with pytest.raises(PostingClosedError):
        scraper.get_details(closed)

    scraper.transport = _mock_transport(detail_status=503, detail_body="down")
    with pytest.raises(DetailFetchError) as raised:
        scraper.get_details(listed)
    assert raised.value.status_code == 503
