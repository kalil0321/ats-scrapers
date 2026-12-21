"""Unit tests for PaycorScraper (Paycor Recruiting / Newton Atom XML feeds)."""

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
from ats_scrapers.scrapers.paycor import PaycorScraper, parse_paycor_client_id

CID = "8a7883c67ce7e82c017d2a86de7b1592"

SAMPLE_FEED = f"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:newton="http://www.newtonsoftware.com" version="1.0">
  <title>Paycor Recruiting Feed</title>
  <generator>Information Technology and Innovation Foundation</generator>
  <entry>
    <title>External Affairs Manager</title>
    <link rel="alternate" href="https://itif.org/jobs?gnk=job&amp;gni=8a7887a1a0f425da01a0fe78d63121e0" />
    <category term="Communications" />
    <author><name>United States Washington DC 20001</name></author>
    <id>8a7887a1a0f425da01a0fe78d63121e0</id>
    <updated>2026-11-05T19:06:56Z</updated>
    <published>2026-10-02T21:15:27Z</published>
    <summary type="html">&lt;div&gt;&lt;b&gt;External Affairs Manager&lt;/b&gt;&lt;p&gt;Lead policy engagement.&lt;/p&gt;&lt;/div&gt;</summary>
    <newton:jobId>244</newton:jobId>
    <newton:department>Communications</newton:department>
    <newton:location>Washington</newton:location>
    <newton:state>DC</newton:state>
    <newton:country>United States</newton:country>
    <newton:postal_code>20001</newton:postal_code>
    <newton:salary>$60,000 - $80,000 per year</newton:salary>
  </entry>
  <entry>
    <title>Remote Data Analyst</title>
    <link rel="alternate" href="https://recruitingbypaycor.com/career/CareerHome.action?clientId={CID}&amp;gnk=job&amp;gni=8a7887a1a0f425da01a0fe78d6319999" />
    <category term="Analytics" />
    <id>8a7887a1a0f425da01a0fe78d6319999</id>
    <published>2026-11-10T10:00:00Z</published>
    <summary type="html">&lt;p&gt;Remote analytics role.&lt;/p&gt;</summary>
    <newton:location>Remote</newton:location>
    <newton:country>United States</newton:country>
  </entry>
</feed>
"""


def _mock_transport(status: int = 200, body: str = SAMPLE_FEED) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == f"https://recruitingbypaycor.com/career/CareerAtomFeed.action?clientId={CID}"
        return httpx.Response(status, text=body, request=request)

    return httpx.MockTransport(handler)


def test_parse_paycor_client_id_accepts_slug_and_urls() -> None:
    assert parse_paycor_client_id(CID) == CID
    assert parse_paycor_client_id(f"https://recruitingbypaycor.com/career/CareerHome.action?clientId={CID}") == CID
    assert parse_paycor_client_id(f"https://newton.newtonsoftware.com/career/CareerAtomFeed.action?clientId={CID}") == CID
    with pytest.raises(ScraperError):
        parse_paycor_client_id("not-valid!")
    with pytest.raises(ScraperError):
        parse_paycor_client_id("https://example.com/career?clientId=" + CID)


@pytest.mark.asyncio
async def test_afetch_parses_atom_entries_and_company_website() -> None:
    scraper = PaycorScraper(CID)
    scraper.transport = _mock_transport()
    jobs = await scraper.afetch()

    assert len(jobs) == 2
    first = jobs[0]
    assert first.ats_type == ATSType.PAYCOR
    assert first.ats_id == "8a7887a1a0f425da01a0fe78d63121e0"
    assert first.title == "External Affairs Manager"
    assert first.company == "Information Technology and Innovation Foundation"
    assert str(first.company_website) == "https://itif.org/jobs?gnk=job&gni=8a7887a1a0f425da01a0fe78d63121e0"
    assert first.location == "Washington, DC, United States"
    assert first.country_iso == "US"
    assert first.department == "Communications"
    assert first.requisition_id == "244"
    assert first.description and "Lead policy engagement." in first.description
    assert first.posted_at is not None and first.posted_at.year == 2026
    assert first.raw and first.raw["salary"] == "$60,000 - $80,000 per year"

    second = jobs[1]
    assert second.company_website is None  # recruitingbypaycor.com is dropped as ATS host
    assert second.is_remote is True


@pytest.mark.asyncio
async def test_afetch_omits_descriptions_when_disabled() -> None:
    scraper = PaycorScraper(CID, include_descriptions=False)
    scraper.transport = _mock_transport()
    jobs = await scraper.afetch()
    assert len(jobs) == 2
    assert all(j.description is None for j in jobs)


@pytest.mark.asyncio
async def test_afetch_404_raises_company_not_found() -> None:
    scraper = PaycorScraper(CID)
    scraper.transport = _mock_transport(status=404, body="<html>Not found</html>")
    with pytest.raises(CompanyNotFoundError):
        await scraper.afetch()


@pytest.mark.asyncio
async def test_afetch_rejects_doctype_xml() -> None:
    scraper = PaycorScraper(CID)
    scraper.transport = _mock_transport(body="<!DOCTYPE foo><feed/>")
    with pytest.raises(ScraperError, match="unsupported XML declaration"):
        await scraper.afetch()


def test_get_details_returns_live_job_and_raises_when_closed() -> None:
    scraper = PaycorScraper(CID, include_descriptions=False)
    scraper.transport = _mock_transport()
    jobs = scraper.fetch()
    filled = scraper.get_details(jobs[0])
    assert filled.description and "Lead policy engagement." in filled.description

    closed = jobs[0].model_copy(update={"ats_id": "dead0000000000000000000000000000"})
    with pytest.raises(PostingClosedError):
        scraper.get_details(closed)


class _CountingTransport(httpx.MockTransport):
    def __init__(self, status: int = 200, body: str = SAMPLE_FEED) -> None:
        self.calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            self.calls += 1
            return httpx.Response(status, text=body, request=request)

        super().__init__(handler)


def _listed_jobs():
    scraper = PaycorScraper(CID, include_descriptions=False)
    scraper.transport = _mock_transport()
    return scraper.fetch()


def test_get_details_keeps_fields_the_feed_does_not_give() -> None:
    listed = _listed_jobs()[0].model_copy(
        update={"uuid": "4f9d7c1e-0000-4000-8000-000000000001", "employment_type": "FULL_TIME", "lat": 38.9}
    )
    scraper = PaycorScraper(CID)
    scraper.transport = _CountingTransport()

    filled = scraper.get_details(listed)

    assert filled.uuid == listed.uuid
    assert filled.employment_type == "FULL_TIME"
    assert filled.lat == 38.9
    assert filled.description and "Lead policy engagement." in filled.description
    assert scraper.transport.calls == 1


def test_a_rate_limited_detail_read_is_one_request_with_its_status() -> None:
    listed = _listed_jobs()[0]
    scraper = PaycorScraper(CID)
    scraper.transport = _CountingTransport(429, "slow down")

    with pytest.raises(DetailFetchError) as raised:
        scraper.get_details(listed)

    assert (raised.value.status_code, raised.value.body) == (429, "slow down")
    assert scraper.transport.calls == 1


def test_a_malformed_feed_is_a_detail_error() -> None:
    scraper = PaycorScraper(CID)
    scraper.transport = _CountingTransport(200, "<html>maintenance</html>")

    with pytest.raises(DetailFetchError):
        scraper.get_details(_listed_jobs()[0])


def test_get_description_is_none_when_the_read_fails() -> None:
    listed = _listed_jobs()[0]
    scraper = PaycorScraper(CID)
    scraper.transport = _CountingTransport(503, "down")

    assert scraper.get_description(listed) is None
    assert scraper.transport.calls == 1


def test_enrich_descriptions_reads_the_feed_once_for_the_board() -> None:
    jobs = _listed_jobs()
    assert all(job.description is None for job in jobs)
    scraper = PaycorScraper(CID, include_descriptions=False)
    scraper.transport = _CountingTransport()

    enriched = scraper.enrich_descriptions(jobs)

    assert enriched is jobs
    assert all(job.description for job in jobs)
    assert scraper.transport.calls == 1


def test_enrich_descriptions_keeps_jobs_when_the_read_fails() -> None:
    jobs = _listed_jobs()
    scraper = PaycorScraper(CID, include_descriptions=False)
    scraper.transport = _CountingTransport(429, "slow down")

    assert scraper.enrich_descriptions(jobs) is jobs
    assert all(job.description is None for job in jobs)
