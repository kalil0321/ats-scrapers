"""Unit tests for EployScraper ({tenant}.eploy.net/live-jobs.xml)."""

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
from ats_scrapers.scrapers.eploy import EployScraper, parse_eploy_tenant

SITEMAP_XML = """<?xml version="1.0" encoding="utf-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url>
    <loc>https://careers.7im.co.uk/vacancies/632/data-engineer.html</loc>
    <lastmod>2026-10-13T02:08:34+01:00</lastmod>
  </url>
  <url>
    <loc>https://7imweb.eploy.net/vacancies/645/closed-role.html</loc>
    <lastmod>2026-10-08T11:23:46+01:00</lastmod>
  </url>
</urlset>
"""

JOB_HTML = """<!DOCTYPE html>
<html>
<head>
  <meta property="og:site_name" content="Seven Investment Management" />
</head>
<body>
  <h1 id="ctl00_ctl00_topContent_title_h1JobTitle">Data Engineer</h1>
  <span id="ctl00_ctl00_topContent_title_lblDatePosted">Posted on 09/12/2026</span>
  <div id="ctl00_ctl00_ContentContainer_fullWidthContainer_fcVacancyDetails_ITSFields">
    <div id="div_VacV_LocationID"><div class="label">Location</div><div class="value">London, United Kingdom</div></div>
    <div id="div_VacV_DisplaySalary"><div class="label">Salary</div><div class="value">£65,000 - £75,000 per annum</div></div>
    <div id="div_VacV_VacancyTypeID"><div class="label">Contract Type</div><div class="value">Permanent</div></div>
    <div id="div_VacV_ComCD_Name"><div class="label">Department</div><div class="value">Technology</div></div>
    <div id="div_VacV_AdvertisingEndDate"><div class="label">Closing Date</div><div class="value">15 Jan 2027</div></div>
  </div>
  <div id="ctl00_ctl00_ContentContainer_mainContent_fcVacancyDetailsDescription_ITSFields">
    <div id="div_VacV_Description"><div class="fullwidth"><p>Build reliable data pipelines.</p></div></div>
    <div id="div_VacV_Qualifications"><div class="fullwidth"><p>Strong Python and SQL.</p></div></div>
    <div id="div_VacV_Benefits"><div class="fullwidth"><p>Not Specified</p></div></div>
  </div>
</body>
</html>
"""


def _mock_transport(*, sitemap_status: int = 200, sitemap_body: str = SITEMAP_XML) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://7imweb.eploy.net/live-jobs.xml":
            return httpx.Response(sitemap_status, text=sitemap_body, request=request)
        if url == "https://7imweb.eploy.net/vacancies/632/data-engineer.html":
            return httpx.Response(200, text=JOB_HTML, request=request)
        if url == "https://7imweb.eploy.net/vacancies/645/closed-role.html":
            return httpx.Response(
                302,
                headers={"location": "/vacancies/vacancy-not-found.aspx"},
                request=request,
            )
        return httpx.Response(410, text="Gone", request=request)

    return httpx.MockTransport(handler)


def test_parse_eploy_tenant() -> None:
    assert parse_eploy_tenant("7imWeb") == "7imweb"
    assert parse_eploy_tenant("https://7imweb.eploy.net/vacancies/632/data-engineer.html") == "7imweb"
    for bad in ("www", "demo", "https://example.com/vacancies/1"):
        with pytest.raises(ScraperError):
            parse_eploy_tenant(bad)


@pytest.mark.asyncio
async def test_afetch_reads_sitemap_and_parses_vacancies() -> None:
    scraper = EployScraper("7imweb")
    scraper.transport = _mock_transport()
    jobs = await scraper.afetch()

    assert len(jobs) == 1
    job = jobs[0]
    assert job.ats_type == ATSType.EPLOY
    assert job.ats_id == "632"
    assert job.global_id == "eploy:7imweb.eploy.net:632"
    assert job.title == "Data Engineer"
    assert job.company == "Seven Investment Management"
    assert job.location == "London, United Kingdom"
    assert job.country_iso == "GB"
    assert job.salary_summary == "£65,000 - £75,000 per annum"
    assert job.employment_type == "FULL_TIME"
    assert job.department == "Technology"
    assert job.posted_at is not None and job.posted_at.year == 2026
    assert job.application_deadline is not None and job.application_deadline.year == 2027
    assert job.description is not None
    assert "Build reliable data pipelines." in job.description
    assert "Strong Python and SQL." in job.description
    assert "Not Specified" not in job.description


@pytest.mark.asyncio
async def test_afetch_omits_descriptions_when_disabled() -> None:
    scraper = EployScraper("7imweb", include_descriptions=False)
    scraper.transport = _mock_transport()
    jobs = await scraper.afetch()
    assert len(jobs) == 1
    assert jobs[0].description is None


@pytest.mark.asyncio
async def test_afetch_404_raises_company_not_found() -> None:
    scraper = EployScraper("7imweb")
    scraper.transport = _mock_transport(sitemap_status=404, sitemap_body="Not found")
    with pytest.raises(CompanyNotFoundError):
        await scraper.afetch()


def test_get_details_preserves_uuid_and_handles_closed_and_errors() -> None:
    scraper = EployScraper("7imweb", include_descriptions=False)
    scraper.transport = _mock_transport()
    listed = scraper.fetch()[0].model_copy(
        update={"uuid": "0194f9d7-c1e0-7000-8000-000000000001"}
    )

    filled = scraper.get_details(listed)
    assert filled.uuid == listed.uuid
    assert filled.description and "Build reliable data pipelines." in filled.description

    closed = listed.model_copy(
        update={"url": "https://7imweb.eploy.net/vacancies/645/closed-role.html", "ats_id": "645"}
    )
    with pytest.raises(PostingClosedError):
        scraper.get_details(closed)

    scraper.transport = httpx.MockTransport(lambda req: httpx.Response(503, text="down", request=req))
    with pytest.raises(DetailFetchError) as raised:
        scraper.get_details(listed)
    assert raised.value.status_code == 503
    assert scraper.get_description(listed) is None
