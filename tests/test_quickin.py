"""Unit tests for QuickinScraper (api.quickin.io/public)."""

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
from ats_scrapers.scrapers.quickin import QuickinScraper, parse_quickin_slug

ACCOUNT_ID = "62bc5af0a1e2700014b0deb1"
JOB_ID = "6b21621810d1f10013cb1a82"

ACCOUNT_PAYLOAD = {
    "_id": ACCOUNT_ID,
    "name": "360 BPO Apoio Administrativo",
    "slug": "360bpo",
    "social": {"website": "https://www.360bpo.com.br/"},
}

JOB_DOC = {
    "_id": JOB_ID,
    "publicate": "published",
    "title": "Supervisor de Vendas",
    "description": "<p>Liderar equipe comercial.</p>",
    "requirements": "<p>Experiência em vendas.</p>",
    "benefits": "<p>Vale alimentação e plano de saúde.</p>",
    "city": "João Pessoa",
    "region": "PB",
    "country": "BR",
    "position_category": "sales",
    "workplace_type": "remote",
    "code": "CDL6594",
    "career_url": f"https://jobs.quickin.io/360bpo/jobs/{JOB_ID}",
    "contract_id": {"_id": "1", "name": "CLT"},
    "company_id": {"_id": "2", "name": "Cliente Exemplo Ltda"},
    "created_at": "2026-12-15T15:51:52.830Z",
}

JOBS_PAGE_1 = {"docs": [JOB_DOC], "total": 1, "limit": 100, "page": 1, "pages": 1}


def _mock_transport(*, account_status: int = 200, detail_status: int = 200) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://api.quickin.io/public/accounts/360bpo":
            if account_status != 200:
                return httpx.Response(account_status, json={"name": "NotFound"}, request=request)
            return httpx.Response(200, json=ACCOUNT_PAYLOAD, request=request)
        if url.startswith(f"https://api.quickin.io/public/{ACCOUNT_ID}/jobs?"):
            return httpx.Response(200, json=JOBS_PAGE_1, request=request)
        if url == f"https://api.quickin.io/public/{ACCOUNT_ID}/jobs/{JOB_ID}":
            if detail_status != 200:
                return httpx.Response(detail_status, text="error", request=request)
            return httpx.Response(200, json=JOB_DOC, request=request)
        return httpx.Response(404, json={"name": "NotFound"}, request=request)

    return httpx.MockTransport(handler)


def test_parse_quickin_slug() -> None:
    assert parse_quickin_slug("360BPO") == "360bpo"
    assert parse_quickin_slug("https://jobs.quickin.io/360bpo/jobs/6b21621810d1f10013cb1a82") == "360bpo"
    for bad in ("jobs", "api", "https://example.com/360bpo", "https://jobs.quickin.io/"):
        with pytest.raises(ScraperError):
            parse_quickin_slug(bad)


@pytest.mark.asyncio
async def test_afetch_parses_jobs_and_company_website() -> None:
    scraper = QuickinScraper("360bpo")
    scraper.transport = _mock_transport()
    jobs = await scraper.afetch()

    assert len(jobs) == 1
    job = jobs[0]
    assert job.ats_type == ATSType.QUICKIN
    assert job.ats_id == JOB_ID
    assert job.title == "Supervisor de Vendas"
    assert job.company == "360 BPO Apoio Administrativo"
    assert str(job.company_website) == "https://www.360bpo.com.br/"
    assert job.location == "João Pessoa, PB, BR"
    assert job.country_iso == "BR"
    assert job.workplace_type == "remote"
    assert job.is_remote is True
    assert job.employment_type == "FULL_TIME"
    assert job.requisition_id == "CDL6594"
    assert job.posted_at is not None and job.posted_at.year == 2026
    assert job.description is not None
    assert "Liderar equipe comercial." in job.description
    assert "Experiência em vendas." in job.description
    assert "Vale alimentação" in job.description
    assert job.raw and job.raw["client_company"] == "Cliente Exemplo Ltda"


@pytest.mark.asyncio
async def test_afetch_omits_descriptions_when_disabled() -> None:
    scraper = QuickinScraper("360bpo", include_descriptions=False)
    scraper.transport = _mock_transport()
    jobs = await scraper.afetch()
    assert len(jobs) == 1
    assert jobs[0].description is None


@pytest.mark.asyncio
async def test_afetch_404_raises_company_not_found() -> None:
    scraper = QuickinScraper("360bpo")
    scraper.transport = _mock_transport(account_status=404)
    with pytest.raises(CompanyNotFoundError):
        await scraper.afetch()


def test_get_details_preserves_uuid_and_handles_closed_and_errors() -> None:
    scraper = QuickinScraper("360bpo", include_descriptions=False)
    scraper.transport = _mock_transport()
    listed = scraper.fetch()[0].model_copy(
        update={"uuid": "0194f9d7-c1e0-7000-8000-000000000001"}
    )

    filled = scraper.get_details(listed)
    assert filled.uuid == listed.uuid
    assert filled.description and "Liderar equipe comercial." in filled.description

    closed = listed.model_copy(update={"ats_id": "000000000000000000000000"})
    with pytest.raises(PostingClosedError):
        scraper.get_details(closed)

    scraper.transport = _mock_transport(detail_status=503)
    with pytest.raises(DetailFetchError) as raised:
        scraper.get_details(listed)
    assert raised.value.status_code == 503
    assert scraper.get_description(listed) is None
