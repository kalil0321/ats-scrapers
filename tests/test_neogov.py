"""Unit tests for NeogovScraper (NEOGOV / GovernmentJobs RSS 2.0 XML feeds)."""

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
from ats_scrapers.scrapers.neogov import NeogovScraper, parse_neogov_agency

AGENCY = "cityofcoweta"

SAMPLE_FEED = """<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0" xmlns:joblisting="http://www.neogov.com/namespaces/JobListing" xmlns:atom="http://www.w3.org/2005/Atom">
  <channel>
    <title>City of Boulder City, NV, NV</title>
    <link>https://agency.governmentjobs.com/cityofcoweta</link>
    <description>Latest Employment Information</description>
    <item>
      <guid isPermaLink="true">https://www.governmentjobs.com/careers/cityofcoweta/jobs/5545104-0</guid>
      <link>https://www.governmentjobs.com/careers/cityofcoweta/jobs/5545104-0</link>
      <title>Library Assistant</title>
      <description>&lt;strong&gt;Job Summary&lt;/strong&gt;: Support library patrons.</description>
      <pubDate>Tue, 15 Dec 2026 23:58:51 GMT</pubDate>
      <joblisting:jobNumberSingle>00145</joblisting:jobNumberSingle>
      <joblisting:jobId>5545104</joblisting:jobId>
      <joblisting:advertiseFromDateUTC>Mon, 09 Nov 2026 06:00:00:0</joblisting:advertiseFromDateUTC>
      <joblisting:advertiseToDateTimeUTC>Mon, 01 Feb 2027 05:59:00:0</joblisting:advertiseToDateTimeUTC>
      <joblisting:minimumSalary>14.5</joblisting:minimumSalary>
      <joblisting:maximumSalary>22</joblisting:maximumSalary>
      <joblisting:salaryCurrency>USD</joblisting:salaryCurrency>
      <joblisting:salaryInterval>Hour</joblisting:salaryInterval>
      <joblisting:jobType>Full-Time Regular</joblisting:jobType>
      <joblisting:department>Library</joblisting:department>
      <joblisting:examplesofduties>&lt;p&gt;Shelve books and assist visitors.&lt;/p&gt;</joblisting:examplesofduties>
      <joblisting:qualifications>&lt;p&gt;High school diploma or equivalent.&lt;/p&gt;</joblisting:qualifications>
      <joblisting:supplementalinformation>&lt;p&gt;Background check required.&lt;/p&gt;</joblisting:supplementalinformation>
      <joblisting:ShowClosingDateTime>Yes</joblisting:ShowClosingDateTime>
      <joblisting:continuous>No</joblisting:continuous>
      <joblisting:location>Boulder City</joblisting:location>
      <joblisting:employerzipcode>89005</joblisting:employerzipcode>
    </item>
    <item>
      <link>https://www.governmentjobs.com/careers/cityofcoweta/jobs/5549999-0</link>
      <title>Seasonal Parks Worker</title>
      <description>&lt;p&gt;Maintain city parks.&lt;/p&gt;</description>
      <pubDate>Wed, 16 Dec 2026 12:00:00 GMT</pubDate>
      <joblisting:jobId>5549999</joblisting:jobId>
      <joblisting:advertiseToDateTimeUTC>Continuous</joblisting:advertiseToDateTimeUTC>
      <joblisting:minimumSalary></joblisting:minimumSalary>
      <joblisting:maximumSalary></joblisting:maximumSalary>
      <joblisting:salaryCurrency>USD</joblisting:salaryCurrency>
      <joblisting:salaryInterval>Hour</joblisting:salaryInterval>
      <joblisting:jobType>Temporary/Seasonal</joblisting:jobType>
      <joblisting:department>Parks</joblisting:department>
      <joblisting:ShowClosingDateTime>No</joblisting:ShowClosingDateTime>
      <joblisting:continuous>Yes</joblisting:continuous>
      <joblisting:location>Remote, NV</joblisting:location>
    </item>
  </channel>
</rss>
"""

ERROR_FEED = """<?xml version="1.0" encoding="utf-8"?>
<Error>Invalid agency or RSS feed not enabled, please specify a valid agency key.</Error>
"""


def _mock_transport(status: int = 200, body: str = SAMPLE_FEED) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == f"https://www.governmentjobs.com/SearchEngine/JobsFeed?agency={AGENCY}"
        return httpx.Response(status, text=body, request=request)

    return httpx.MockTransport(handler)


class _CountingTransport(httpx.MockTransport):
    def __init__(self, status: int = 200, body: str = SAMPLE_FEED) -> None:
        self.calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            self.calls += 1
            return httpx.Response(status, text=body, request=request)

        super().__init__(handler)


def _listed_jobs():
    scraper = NeogovScraper(AGENCY, include_descriptions=False)
    scraper.transport = _mock_transport()
    return scraper.fetch()


def test_parse_neogov_agency_accepts_slug_and_urls() -> None:
    assert parse_neogov_agency("CityOfCoweta") == "cityofcoweta"
    assert parse_neogov_agency("https://www.governmentjobs.com/careers/cityofcoweta") == "cityofcoweta"
    assert parse_neogov_agency("https://www.governmentjobs.com/careers/cityofcoweta/jobs/5545104-0") == "cityofcoweta"
    assert parse_neogov_agency("https://agency.governmentjobs.com/aberdeenwa/default.cfm?format=xml") == "aberdeenwa"
    assert parse_neogov_agency("https://www.governmentjobs.com/SearchEngine/JobsFeed?agency=3cenergy") == "3cenergy"
    for bad in ("careers", "jobs", "not valid!", "https://example.com/careers/foo", "https://www.governmentjobs.com/jobs"):
        with pytest.raises(ScraperError):
            parse_neogov_agency(bad)


@pytest.mark.asyncio
async def test_afetch_parses_rss_items_salary_dates_and_descriptions() -> None:
    scraper = NeogovScraper(AGENCY)
    scraper.transport = _mock_transport()
    jobs = await scraper.afetch()

    assert len(jobs) == 2
    first = jobs[0]
    assert first.ats_type == ATSType.NEOGOV
    assert first.ats_id == "5545104"
    assert first.title == "Library Assistant"
    assert first.company == "City of Boulder City, NV"
    assert first.location == "Boulder City, NV"
    assert first.country_iso == "US"
    assert first.salary_min == 14.5
    assert first.salary_max == 22.0
    assert first.salary_currency == "USD"
    assert first.salary_period == "HOUR"
    assert first.employment_type == "FULL_TIME"
    assert first.department == "Library"
    assert first.requisition_id == "00145"
    assert first.posted_at is not None and first.posted_at.year == 2026
    assert first.application_deadline is not None and first.application_deadline.year == 2027
    assert first.description is not None
    assert "Support library patrons." in first.description
    assert "Shelve books and assist visitors." in first.description
    assert "High school diploma" in first.description
    assert "Background check required." in first.description

    second = jobs[1]
    assert second.employment_type == "TEMPORARY"
    assert second.salary_min is None
    assert second.salary_currency is None
    assert second.salary_period is None
    assert second.application_deadline is None
    assert second.is_remote is True
    assert second.location == "Remote, NV"


@pytest.mark.asyncio
async def test_afetch_omits_descriptions_when_disabled() -> None:
    scraper = NeogovScraper(AGENCY, include_descriptions=False)
    scraper.transport = _mock_transport()
    jobs = await scraper.afetch()
    assert len(jobs) == 2
    assert all(j.description is None for j in jobs)


@pytest.mark.asyncio
async def test_afetch_error_xml_and_404_raise_company_not_found() -> None:
    scraper = NeogovScraper(AGENCY)
    scraper.transport = _mock_transport(status=200, body=ERROR_FEED)
    with pytest.raises(CompanyNotFoundError):
        await scraper.afetch()

    scraper.transport = _mock_transport(status=404, body="Not found")
    with pytest.raises(CompanyNotFoundError):
        await scraper.afetch()


@pytest.mark.asyncio
async def test_afetch_rejects_doctype_xml() -> None:
    scraper = NeogovScraper(AGENCY)
    scraper.transport = _mock_transport(body="<!DOCTYPE foo><rss/>")
    with pytest.raises(ScraperError, match="unsupported XML declaration"):
        await scraper.afetch()


@pytest.mark.asyncio
@pytest.mark.parametrize("tag", ["link", "guid"])
async def test_afetch_refuses_the_feed_of_another_agency(tag: str) -> None:
    own, other = "/careers/cityofcoweta/", "/careers/phsc/"
    feed = SAMPLE_FEED.replace("<link>https://www.", f"<{tag}>https://www.").replace("-0</link>", f"-0</{tag}>")
    scraper = NeogovScraper(AGENCY)
    scraper.transport = _mock_transport(body=feed.replace(own, other))
    with pytest.raises(ScraperError, match="the feed of phsc"):
        await scraper.afetch()

    one_foreign = feed.replace(f"{own}jobs/5549999", f"{other}jobs/5549999")
    for answered in (feed.replace(own, "/careers/CityOfCoweta/"), one_foreign):
        scraper.transport = _mock_transport(body=answered)
        assert len(await scraper.afetch()) == 2


def test_get_details_returns_live_job_preserves_uuid_and_raises_when_closed() -> None:
    listed = _listed_jobs()[0].model_copy(
        update={"uuid": "0194f9d7-c1e0-7000-8000-000000000001", "lat": 35.97}
    )
    scraper = NeogovScraper(AGENCY)
    scraper.transport = _CountingTransport()

    filled = scraper.get_details(listed)
    assert filled.uuid == listed.uuid
    assert filled.lat == 35.97
    assert filled.description and "Support library patrons." in filled.description
    assert scraper.transport.calls == 1

    closed = listed.model_copy(update={"ats_id": "9999999"})
    with pytest.raises(PostingClosedError):
        scraper.get_details(closed)


def test_get_details_failure_and_malformed_raise_detail_fetch_error() -> None:
    listed = _listed_jobs()[0]
    scraper = NeogovScraper(AGENCY)
    scraper.transport = _CountingTransport(429, "slow down")

    with pytest.raises(DetailFetchError) as raised:
        scraper.get_details(listed)
    assert (raised.value.status_code, raised.value.body) == (429, "slow down")
    assert scraper.transport.calls == 1

    scraper.transport = _CountingTransport(200, ERROR_FEED)
    with pytest.raises(DetailFetchError):
        scraper.get_details(listed)


def test_get_description_returns_none_on_failure() -> None:
    listed = _listed_jobs()[0]
    scraper = NeogovScraper(AGENCY)
    scraper.transport = _CountingTransport(503, "down")
    assert scraper.get_description(listed) is None
    assert scraper.transport.calls == 1


def test_enrich_descriptions_reads_feed_once() -> None:
    jobs = _listed_jobs()
    assert all(j.description is None for j in jobs)
    scraper = NeogovScraper(AGENCY, include_descriptions=False)
    scraper.transport = _CountingTransport()

    enriched = scraper.enrich_descriptions(jobs)
    assert enriched is jobs
    assert all(j.description for j in jobs)
    assert scraper.transport.calls == 1

    jobs2 = _listed_jobs()
    scraper.transport = _CountingTransport(429, "rate limit")
    assert scraper.enrich_descriptions(jobs2) is jobs2
    assert all(j.description is None for j in jobs2)
