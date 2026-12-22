"""Unit tests for SolidesScraper (apigw.solides.com.br/jobs/v3)."""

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
from ats_scrapers.scrapers.solides import SolidesScraper, parse_solides_slug

COMPANY_PAYLOAD = {
    "referenceId": 671,
    "name": "Ciarama Máquinas",
    "slug": "ciarama",
    "site": "https://ciarama.com.br",
}

VACANCY_ITEM = {
    "id": 968655,
    "title": "Assistente Financeiro",
    "description": "<p>Atuar em contas a pagar e conciliação bancária.</p>",
    "companyName": "Ciarama Máquinas",
    "slug": "ciarama",
    "redirectLink": "https://ciarama.vagas.solides.com.br/vaga/968655",
    "city": {"id": 5135, "name": "Dourados"},
    "state": {"id": 24, "name": "Mato Grosso do Sul", "code": "MS"},
    "address": {
        "latitude": -22.2231,
        "longitude": -54.8120,
        "country": {"id": 30, "name": "Brasil", "code": "BR"},
    },
    "homeOffice": False,
    "jobType": "hibrido",
    "openPositions": 2,
    "isDisabled": False,
    "isHiddenJob": False,
    "salary": {
        "showRangeToApplicant": True,
        "initialRange": 3500,
        "finalRange": 4500,
    },
    "seniority": [{"id": 6, "name": "Pleno"}],
    "recruitmentContractType": [{"id": 10, "name": "CLT"}],
    "occupationAreas": [{"id": 1, "name": "Financeiro"}],
    "benefits": [{"id": 1, "name": "Vale alimentação"}],
    "createdAt": "2026-12-16",
    "date": {"due": "2027-01-31", "show": True},
}

VACANCIES_PAGE = {"totalPages": 1, "currentPage": 1, "count": 1, "data": [VACANCY_ITEM]}


def _mock_transport(*, company_status: int = 200, detail_status: int = 200) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://apigw.solides.com.br/jobs/v3/companies/ciarama":
            if company_status != 200:
                return httpx.Response(company_status, json={"title": "Company not found"}, request=request)
            return httpx.Response(200, json=COMPANY_PAYLOAD, request=request)
        if url.startswith("https://apigw.solides.com.br/jobs/v3/companies/ciarama/vacancies"):
            return httpx.Response(200, json=VACANCIES_PAGE, request=request)
        if url == "https://apigw.solides.com.br/jobs/v3/vacancies/968655":
            if detail_status != 200:
                return httpx.Response(detail_status, text="error", request=request)
            return httpx.Response(200, json=VACANCY_ITEM, request=request)
        return httpx.Response(404, json={"title": "Vacancy not found"}, request=request)

    return httpx.MockTransport(handler)


def test_parse_solides_slug() -> None:
    assert parse_solides_slug("Ciarama") == "ciarama"
    assert parse_solides_slug("https://ciarama.vagas.solides.com.br/vaga/968655") == "ciarama"
    for bad in ("www", "auth", "https://example.com/", "https://vagas.solides.com.br"):
        with pytest.raises(ScraperError):
            parse_solides_slug(bad)


@pytest.mark.asyncio
async def test_afetch_parses_vacancies_salary_and_geo() -> None:
    scraper = SolidesScraper("ciarama")
    scraper.transport = _mock_transport()
    jobs = await scraper.afetch()

    assert len(jobs) == 1
    job = jobs[0]
    assert job.ats_type == ATSType.SOLIDES
    assert job.ats_id == "968655"
    assert job.title == "Assistente Financeiro"
    assert job.company == "Ciarama Máquinas"
    assert str(job.company_website) == "https://ciarama.com.br/"
    assert job.location == "Dourados, MS, Brasil"
    assert job.country_iso == "BR"
    assert job.lat == pytest.approx(-22.2231)
    assert job.lon == pytest.approx(-54.8120)
    assert job.workplace_type == "hybrid"
    assert job.salary_min == 3500.0
    assert job.salary_max == 4500.0
    assert job.salary_currency == "BRL"
    assert job.salary_period == "MONTH"
    assert job.employment_type == "FULL_TIME"
    assert job.department == "Financeiro"
    assert job.raw and job.raw["seniority"] == "Pleno"
    assert job.posted_at is not None and job.posted_at.year == 2026
    assert job.application_deadline is not None and job.application_deadline.year == 2027
    assert job.description and "contas a pagar" in job.description


@pytest.mark.asyncio
async def test_afetch_omits_descriptions_when_disabled() -> None:
    scraper = SolidesScraper("ciarama", include_descriptions=False)
    scraper.transport = _mock_transport()
    jobs = await scraper.afetch()
    assert len(jobs) == 1
    assert jobs[0].description is None


@pytest.mark.asyncio
async def test_afetch_404_raises_company_not_found() -> None:
    scraper = SolidesScraper("ciarama")
    scraper.transport = _mock_transport(company_status=404)
    with pytest.raises(CompanyNotFoundError):
        await scraper.afetch()


def test_get_details_preserves_uuid_and_handles_closed_and_errors() -> None:
    scraper = SolidesScraper("ciarama", include_descriptions=False)
    scraper.transport = _mock_transport()
    listed = scraper.fetch()[0].model_copy(
        update={"uuid": "0194f9d7-c1e0-7000-8000-000000000001"}
    )

    filled = scraper.get_details(listed)
    assert filled.uuid == listed.uuid
    assert filled.description and "contas a pagar" in filled.description

    closed = listed.model_copy(update={"ats_id": "999999999"})
    with pytest.raises(PostingClosedError):
        scraper.get_details(closed)

    scraper.transport = _mock_transport(detail_status=503)
    with pytest.raises(DetailFetchError) as raised:
        scraper.get_details(listed)
    assert raised.value.status_code == 503
    assert scraper.get_description(listed) is None
