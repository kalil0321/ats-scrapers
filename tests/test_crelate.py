"""Unit tests for CrelateScraper (jobs.crelate.com/portal/{org}/rss)."""

from __future__ import annotations

import httpx
import pytest

from ats_scrapers.exceptions import (
    CompanyNotFoundError,
    DetailFetchError,
    PostingClosedError,
    ScraperError,
)
from ats_scrapers.models import ATSType
from ats_scrapers.scrapers.crelate import CrelateScraper, parse_crelate_org

SAMPLE_FEED = """<?xml version="1.0" encoding="utf-8"?>
<rss xmlns:a10="http://www.w3.org/2005/Atom" version="2.0">
  <channel xml:base="https://jobs.crelate.com/portal/cerecore" xmlns:crelate="https://jobs.crelate.com/portal/cerecore">
    <title>CereCore Jobs Feed</title>
    <link>https://jobs.crelate.com/portal/cerecore</link>
    <item>
      <guid isPermaLink="true">https://jobs.crelate.com/portal/cerecore/job/4cnqkiagjmnggg65eume93pqmw</guid>
      <link>https://jobs.crelate.com/portal/cerecore/job/4cnqkiagjmnggg65eume93pqmw</link>
      <title>Sr. Product Analyst</title>
      <description>&lt;p&gt;Lead integration requirements across healthcare systems.&lt;/p&gt;</description>
      <pubDate>Tue, 15 Dec 2026 18:00:00 GMT</pubDate>
      <crelate:location>Nashville, TN, United States</crelate:location>
      <crelate:jobNumber>2904</crelate:jobNumber>
    </item>
    <item>
      <link>https://jobs.crelate.com/portal/cerecore/job/abc1234567890xyz</link>
      <title>Remote Cloud Engineer</title>
      <description>&lt;p&gt;Manage cloud infrastructure.&lt;/p&gt;</description>
      <crelate:location>Remote, United States</crelate:location>
    </item>
  </channel>
</rss>
"""


def _mock_transport(status: int = 200, body: str = SAMPLE_FEED) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://jobs.crelate.com/portal/cerecore/rss"
        return httpx.Response(status, text=body, request=request)

    return httpx.MockTransport(handler)


class _CountingTransport(httpx.MockTransport):
    def __init__(self, status: int = 200, body: str = SAMPLE_FEED) -> None:
        self.calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            self.calls += 1
            return httpx.Response(status, text=body, request=request)

        super().__init__(handler)


def test_parse_crelate_org() -> None:
    assert parse_crelate_org("CereCore") == "cerecore"
    assert parse_crelate_org("https://jobs.crelate.com/portal/cerecore") == "cerecore"
    assert parse_crelate_org("https://jobs.crelate.com/portal/v2/cerecore/job/abc123") == "cerecore"
    for bad in ("v2", "www", "https://example.com/portal/cerecore", "https://jobs.crelate.com/"):
        with pytest.raises(ScraperError):
            parse_crelate_org(bad)


@pytest.mark.asyncio
async def test_afetch_parses_rss_items() -> None:
    scraper = CrelateScraper("cerecore")
    scraper.transport = _mock_transport()
    jobs = await scraper.afetch()

    assert len(jobs) == 2
    first = jobs[0]
    assert first.ats_type == ATSType.CRELATE
    assert first.ats_id == "4cnqkiagjmnggg65eume93pqmw"
    assert first.title == "Sr. Product Analyst"
    assert first.company == "CereCore"
    assert first.location == "Nashville, TN, United States"
    assert first.country_iso == "US"
    assert first.requisition_id == "2904"
    assert first.posted_at is not None and first.posted_at.year == 2026
    assert first.description and "Lead integration requirements" in first.description

    second = jobs[1]
    assert second.is_remote is True


@pytest.mark.asyncio
async def test_afetch_404_and_doctype_errors() -> None:
    scraper = CrelateScraper("cerecore")
    scraper.transport = _mock_transport(status=404, body="Not found")
    with pytest.raises(CompanyNotFoundError):
        await scraper.afetch()

    scraper.transport = _mock_transport(body="<!DOCTYPE foo><rss/>")
    with pytest.raises(ScraperError, match="unsupported XML declaration"):
        await scraper.afetch()


def test_get_details_and_enrich_descriptions() -> None:
    scraper = CrelateScraper("cerecore", include_descriptions=False)
    scraper.transport = _mock_transport()
    jobs = scraper.fetch()
    assert all(j.description is None for j in jobs)

    listed = jobs[0].model_copy(update={"uuid": "0194f9d7-c1e0-7000-8000-000000000001"})
    scraper.transport = _CountingTransport()
    filled = scraper.get_details(listed)
    assert filled.uuid == listed.uuid
    assert filled.description and "Lead integration requirements" in filled.description
    assert scraper.transport.calls == 1

    closed = listed.model_copy(update={"ats_id": "dead0000"})
    with pytest.raises(PostingClosedError):
        scraper.get_details(closed)

    scraper.transport = _CountingTransport(503, "down")
    with pytest.raises(DetailFetchError) as raised:
        scraper.get_details(listed)
    assert raised.value.status_code == 503
    assert scraper.get_description(listed) is None

    scraper.transport = _CountingTransport()
    assert scraper.enrich_descriptions(jobs) is jobs
    assert all(j.description for j in jobs)
    assert scraper.transport.calls == 1
