"""Pandapé ``get_details``: one read of a vacancy's page. The headings of the
404 pages are those served on 2026-12-15, in each language the site offers."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import httpx
import pytest

from ats_scrapers.exceptions import DetailFetchError, PostingClosedError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers import PandapeScraper

URL = "https://acme.pandape.infojobs.com.br/Detail/4012712"
_POSTING = {
    "@context": "http://schema.org",
    "@type": "JobPosting",
    "employmentType": "full-time",
    "title": "Atendente de farmácia",
    "description": "Atender clientes.\nOrganizar a loja.",
    "datePosted": "2026-11-12T12:36:10.9982421",
    "hiringOrganization": {"@type": "Organization", "name": "Acme Varejo"},
    "jobLocation": {
        "@type": "Place",
        "address": {"addressCountry": "BR", "addressLocality": "Uberaba", "addressRegion": "MG"},
    },
}


def _vacancy(posting: dict = _POSTING) -> str:
    return (
        f'<html><head><script type="application/ld+json" >{json.dumps(posting)}</script></head>'
        '<body><a href="/Apply/4012712">Candidatar-me</a></body></html>'
    )


def _notice(heading: str) -> str:
    return (
        '<html><head><title>Candidatura</title></head><body><section class="app-cv">'
        f'<h1 class="fw-600 my-5 my-sm-5 color-title">{heading}</h1>'
        f'<img src="/images/shared/no-result-2.png" alt="{heading}" class="img-fluid" />'
        "</section></body></html>"
    )


def _job(**changes: object) -> Job:
    fields = {
        "url": URL, "title": "Atendente", "company": "Acme", "ats_type": ATSType.PANDAPE,
        "ats_id": "4012712", "location": "Uberaba, MG",
    }
    return Job(**{**fields, **changes})


def test_a_live_vacancy_is_returned_with_its_page(httpx_mock) -> None:
    httpx_mock.add_response(url=URL, text=_vacancy())
    job = _job()
    before = job.model_copy(deep=True)

    read = PandapeScraper("acme").get_details(job)

    assert read.description == "Atender clientes.\nOrganizar a loja."
    assert read.company == "Acme Varejo"
    assert (read.country_iso, read.employment_type) == ("BR", "FULL_TIME")
    assert read.posted_at == datetime(2026, 11, 12, 15, 36, 10, 998242, tzinfo=UTC)
    assert (str(read.url), read.ats_id, read.global_id) == (URL, "4012712", job.global_id)
    assert job == before
    assert len(httpx_mock.get_requests()) == 1


def test_posting_data_whose_script_type_is_encoded_is_read(httpx_mock) -> None:
    httpx_mock.add_response(url=URL, text=_vacancy().replace("ld+json", "ld&#x2B;json"))

    assert PandapeScraper("acme").get_details(_job()).company == "Acme Varejo"


def test_a_vacancy_page_without_posting_data_is_live(httpx_mock) -> None:
    page = (
        '<html><head><meta name="description" content="Vender planos." /></head>'
        '<body><a href="/Apply/4012712">Candidatar-me</a></body></html>'
    )
    httpx_mock.add_response(url=URL, text=page)

    assert PandapeScraper("acme").get_details(_job()).description == "Vender planos."


@pytest.mark.parametrize("heading", [
    "Esta vaga não está mais disponível",
    "Esta vaga n&#xE3;o est&#xE1; mais dispon&#xED;vel",
    "This job is no longer available",
    "Esta oferta ya no está disponible",
])
def test_the_notice_that_the_vacancy_is_gone_is_a_closed_posting(httpx_mock, heading) -> None:
    httpx_mock.add_response(url=URL, status_code=404, text=_notice(heading))

    with pytest.raises(PostingClosedError, match="Detail/4012712: "):
        PandapeScraper("acme").get_details(_job())


@pytest.mark.parametrize("heading", [
    "A Página de Carreiras desta empresa não está mais disponível no Pandapé.",
    "The Microsite of this company is no longer available in Pandapé.",
])
def test_a_company_with_no_career_page_is_a_failure_with_its_code(httpx_mock, heading) -> None:
    httpx_mock.add_response(url=URL, status_code=404, text=_notice(heading))

    with pytest.raises(DetailFetchError) as caught:
        PandapeScraper("acme").get_details(_job())

    assert caught.type is DetailFetchError
    assert (caught.value.status_code, caught.value.error_code) == (404, "career_page_gone")


@pytest.mark.parametrize(("status", "page"), [
    (404, '<h2 class="font-3xl">P&#xE1;gina n&#xE3;o encontrada</h2>'),
    (500, "<title>Erro - Pandapé</title>"),
    (403, "Forbidden"),
])
def test_other_answers_are_failures_with_their_status_and_body(httpx_mock, status, page) -> None:
    httpx_mock.add_response(url=URL, status_code=status, text=page)

    with pytest.raises(DetailFetchError) as caught:
        PandapeScraper("acme").get_details(_job())

    assert caught.type is DetailFetchError
    assert (caught.value.status_code, caught.value.body) == (status, page)
    assert len(httpx_mock.get_requests()) == 1


def test_a_page_that_is_not_of_the_vacancy_is_a_failure(httpx_mock) -> None:
    httpx_mock.add_response(url=URL, text='<html><a href="/Apply/70">Outra</a></html>')

    with pytest.raises(DetailFetchError, match="without the vacancy") as caught:
        PandapeScraper("acme").get_details(_job())

    assert caught.value.status_code == 200


def test_a_renamed_company_s_redirect_is_followed(httpx_mock) -> None:
    moved = "https://acme-brasil.pandape.infojobs.com.br/Detail/4012712"
    httpx_mock.add_response(url=URL, status_code=301, headers={"location": moved})
    httpx_mock.add_response(url=moved, status_code=404, text=_notice("Esta vaga não está mais disponível"))

    with pytest.raises(PostingClosedError):
        PandapeScraper("acme").get_details(_job())


def test_a_transport_error_has_no_status(httpx_mock) -> None:
    httpx_mock.add_exception(httpx.ConnectError("refused"), url=URL)

    with pytest.raises(DetailFetchError) as caught:
        PandapeScraper("acme").get_details(_job())

    assert caught.value.status_code is None
    assert isinstance(caught.value.__cause__, httpx.ConnectError)


def test_the_vacancy_number_comes_from_the_link_when_the_job_has_none(httpx_mock) -> None:
    httpx_mock.add_response(url=URL, text=_vacancy())

    assert PandapeScraper("acme").get_details(_job(ats_id=None)).ats_id == "4012712"


def test_a_job_without_a_vacancy_number_is_not_requested(httpx_mock) -> None:
    job = _job(ats_id=None, url="https://acme.pandape.infojobs.com.br/Vacancies")

    with pytest.raises(DetailFetchError, match="no vacancy number") as caught:
        PandapeScraper("acme").get_details(job)

    assert caught.value.status_code is None
    assert httpx_mock.get_requests() == []
