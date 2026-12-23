"""Unit tests for KallidusScraper ({tenant}.kallidusrecruit.com)."""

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
from ats_scrapers.scrapers.kallidus import KallidusScraper, parse_kallidus_tenant

LIST_HTML = """<html><body>
  <a href="VacancyInformation.aspx?VId=18681">Marine Operative</a>
  <a href="VacancyInformation.aspx?VId=99999">Closed Role</a>
</body></html>"""

LD_JSON = {
    "@context": "http://schema.org",
    "@type": "JobPosting",
    "hiringOrganization": {
        "@type": "Organization",
        "name": "Bakkafrost Scotland",
        "sameAs": "https://www.bakkafrost.com",
    },
    "datePosted": "09/09/2026 00:00:00",
    "validThrough": "2027-01-31",
    "employmentType": ["FULL_TIME"],
    "jobLocation": [
        {
            "@type": "Place",
            "address": {
                "@type": "PostalAddress",
                "addressLocality": "Lochgilphead",
                "addressRegion": "Argyll and Bute",
                "addressCountry": "United Kingdom",
            },
        }
    ],
    "occupationalCategory": "Marine Operations",
    "title": "Marine Operative",
    "description": "<p>Support marine operations in the West Highlands.</p>",
}

JOB_HTML = f"""<html><head>
<script type="application/ld+json">{json.dumps(LD_JSON)}</script>
</head><body><h1>Marine Operative</h1></body></html>"""


def _mock_transport(*, root_status: int = 200) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://bakkafrost.kallidusrecruit.com/":
            if root_status == 302:
                return httpx.Response(302, headers={"location": "/Error.aspx"}, request=request)
            return httpx.Response(root_status, text=LIST_HTML, request=request)
        if url == "https://bakkafrost.kallidusrecruit.com/VacancyInformation.aspx?VId=18681":
            return httpx.Response(200, text=JOB_HTML, request=request)
        return httpx.Response(302, headers={"location": "/Error.aspx"}, request=request)

    return httpx.MockTransport(handler)


def test_parse_kallidus_tenant() -> None:
    assert parse_kallidus_tenant("Bakkafrost") == "bakkafrost"
    assert parse_kallidus_tenant("https://bakkafrost.kallidusrecruit.com/VacancyInformation.aspx?VId=18681") == "bakkafrost"
    for bad in ("www", "indeed-feed", "https://example.com/"):
        with pytest.raises(ScraperError):
            parse_kallidus_tenant(bad)


@pytest.mark.asyncio
async def test_afetch_parses_jsonld_vacancies_and_company_website() -> None:
    scraper = KallidusScraper("bakkafrost")
    scraper.transport = _mock_transport()
    jobs = await scraper.afetch()

    assert len(jobs) == 1
    job = jobs[0]
    assert job.ats_type == ATSType.KALLIDUS
    assert job.ats_id == "18681"
    assert job.global_id == "kallidus:bakkafrost.kallidusrecruit.com:18681"
    assert job.title == "Marine Operative"
    assert job.company == "Bakkafrost Scotland"
    assert str(job.company_website) == "https://www.bakkafrost.com/"
    assert job.location == "Lochgilphead, Argyll and Bute, United Kingdom"
    assert job.country_iso == "GB"
    assert job.employment_type == "FULL_TIME"
    assert job.department == "Marine Operations"
    assert job.posted_at is not None and job.posted_at.year == 2026
    assert job.application_deadline is not None and job.application_deadline.year == 2027
    assert job.description and "Support marine operations" in job.description


@pytest.mark.asyncio
async def test_afetch_error_redirect_raises_company_not_found() -> None:
    scraper = KallidusScraper("bakkafrost")
    scraper.transport = _mock_transport(root_status=302)
    with pytest.raises(CompanyNotFoundError):
        await scraper.afetch()


def test_get_details_preserves_uuid_and_handles_closed_and_errors() -> None:
    scraper = KallidusScraper("bakkafrost", include_descriptions=False)
    scraper.transport = _mock_transport()
    listed = scraper.fetch()[0].model_copy(
        update={"uuid": "0194f9d7-c1e0-7000-8000-000000000001"}
    )
    assert listed.description is None

    filled = scraper.get_details(listed)
    assert filled.uuid == listed.uuid
    assert filled.description and "Support marine operations" in filled.description

    closed = listed.model_copy(update={"ats_id": "99999"})
    with pytest.raises(PostingClosedError):
        scraper.get_details(closed)

    scraper.transport = httpx.MockTransport(lambda req: httpx.Response(503, text="down", request=req))
    with pytest.raises(DetailFetchError) as raised:
        scraper.get_details(listed)
    assert raised.value.status_code == 503
    assert scraper.get_description(listed) is None


@pytest.mark.asyncio
async def test_challenge_pages_rejected_on_listing_vacancy_and_details() -> None:
    challenge_html = "<html><head><title>Just a moment...</title></head><body><h1>Checking</h1></body></html>"
    scraper = KallidusScraper("bakkafrost")
    scraper.transport = httpx.MockTransport(
        lambda req: httpx.Response(200, text=challenge_html, request=req)
    )
    with pytest.raises(ScraperError, match="challenge"):
        await scraper.afetch()

    def vacancy_challenge(req: httpx.Request) -> httpx.Response:
        if str(req.url) == "https://bakkafrost.kallidusrecruit.com/":
            return httpx.Response(200, text=LIST_HTML, request=req)
        return httpx.Response(200, headers={"cf-mitigated": "challenge"}, text="<html></html>", request=req)

    scraper.transport = httpx.MockTransport(vacancy_challenge)
    with pytest.raises(ScraperError, match="challenge"):
        await scraper.afetch()

    scraper.transport = _mock_transport()
    listed = (await scraper.afetch())[0]
    scraper.transport = httpx.MockTransport(
        lambda req: httpx.Response(200, text=challenge_html, request=req)
    )
    with pytest.raises(DetailFetchError):
        scraper.get_details(listed)
