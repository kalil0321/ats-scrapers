"""Unit tests for FactorialScraper ({slug}.factorial.com/sitemap.xml)."""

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
from ats_scrapers.scrapers.factorial import FactorialScraper, parse_factorial_slug

SITEMAP_XML = """<?xml version="1.0" encoding="utf-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url>
    <loc>https://4rooks.factorial.com</loc>
  </url>
  <url>
    <loc>https://4rooks.factorial.com/job_posting/inside-sales-executive-295763</loc>
    <lastmod>2026-12-14</lastmod>
  </url>
  <url>
    <loc>https://4rooks.factorial.com/job_posting/closed-role-999999</loc>
  </url>
</urlset>
"""

JOB_HTML = """<!DOCTYPE html>
<html>
<body>
  <h1>Inside Sales Executive</h1>
  <ul>
    <li class="flex items-center border-b border-gray-50 py-4 text-gray-350"><span>Part-time</span></li>
    <li class="flex items-center border-b border-gray-50 py-4 text-gray-350"><span>Remote</span></li>
    <li class="flex items-center border-b border-gray-50 py-4 text-gray-350"><span>Palma, Spain</span></li>
    <li class="flex items-center border-b border-gray-50 py-4 text-gray-350"><span>Sales</span></li>
  </ul>
  <div class="styledText">
    <p>Build outreach for connected device manufacturers.</p>
    <p>At least 20 hours per week.</p>
  </div>
</body>
</html>
"""


def _mock_transport(*, sitemap_status: int = 200) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://4rooks.factorial.com/sitemap.xml":
            return httpx.Response(sitemap_status, text=SITEMAP_XML, request=request)
        if url == "https://4rooks.factorial.com/job_posting/inside-sales-executive-295763":
            return httpx.Response(200, text=JOB_HTML, request=request)
        if url == "https://4rooks.factorial.com/job_posting/closed-role-999999":
            return httpx.Response(301, headers={"location": "https://4rooks.factorial.com/#jobs"}, request=request)
        return httpx.Response(404, text="Not Found", request=request)

    return httpx.MockTransport(handler)


def test_parse_factorial_slug() -> None:
    assert parse_factorial_slug("4Rooks") == "4rooks"
    assert parse_factorial_slug("https://4rooks.factorial.com/job_posting/inside-sales-executive-295763") == "4rooks"
    assert parse_factorial_slug("https://aebgroup.eu4.factorialhr.com/job_posting/role-123") == "aebgroup"
    for bad in ("www", "api", "https://example.com/job_posting/role-1"):
        with pytest.raises(ScraperError):
            parse_factorial_slug(bad)


@pytest.mark.asyncio
async def test_afetch_reads_sitemap_and_parses_posting() -> None:
    scraper = FactorialScraper("4rooks", company_name="4Rooks GmbH")
    scraper.transport = _mock_transport()
    jobs = await scraper.afetch()

    assert len(jobs) == 1
    job = jobs[0]
    assert job.ats_type == ATSType.FACTORIAL
    assert job.ats_id == "295763"
    assert job.title == "Inside Sales Executive"
    assert job.company == "4Rooks GmbH"
    assert job.location == "Palma, Spain"
    assert job.country_iso == "ES"
    assert job.workplace_type == "remote"
    assert job.is_remote is True
    assert job.employment_type == "PART_TIME"
    assert job.department == "Sales"
    assert job.posted_at is None  # never derived from sitemap lastmod
    assert job.description == "Build outreach for connected device manufacturers.\nAt least 20 hours per week."


@pytest.mark.asyncio
async def test_afetch_404_raises_company_not_found() -> None:
    scraper = FactorialScraper("4rooks")
    scraper.transport = _mock_transport(sitemap_status=404)
    with pytest.raises(CompanyNotFoundError):
        await scraper.afetch()


def test_get_details_preserves_uuid_and_handles_closed_and_errors() -> None:
    scraper = FactorialScraper("4rooks", company_name="4Rooks GmbH", include_descriptions=False)
    scraper.transport = _mock_transport()
    listed = scraper.fetch()[0].model_copy(
        update={"uuid": "0194f9d7-c1e0-7000-8000-000000000001"}
    )
    assert listed.description is None

    filled = scraper.get_details(listed)
    assert filled.uuid == listed.uuid
    assert filled.description and "connected device manufacturers" in filled.description

    closed = listed.model_copy(
        update={"url": "https://4rooks.factorial.com/job_posting/closed-role-999999", "ats_id": "999999"}
    )
    with pytest.raises(PostingClosedError):
        scraper.get_details(closed)

    scraper.transport = httpx.MockTransport(lambda req: httpx.Response(503, text="down", request=req))
    with pytest.raises(DetailFetchError) as raised:
        scraper.get_details(listed)
    assert raised.value.status_code == 503
    assert scraper.get_description(listed) is None
