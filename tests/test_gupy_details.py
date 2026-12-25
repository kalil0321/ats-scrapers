"""Gupy ``get_details``: one read of a job's own page, whose job keeps its
status after it leaves the board. The fields are those of the pages read on
2026-12-15."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from ats_scrapers.exceptions import DetailFetchError, PostingClosedError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers import GupyScraper

URL = "https://irssl.gupy.io/jobs/12693515"
_TODAY = datetime.now(UTC) - timedelta(hours=3)


def _detail(**changes: object) -> dict:
    detail = {
        "id": 12693515,
        "name": "AJUDANTE DE COZINHA - DIURNO (5X2)",
        "description": "<p>Preparar refeições.</p>",
        "responsibilities": "<ul><li>Higienizar a cozinha</li></ul>",
        "prerequisites": "<p>Ensino Médio Completo</p>",
        "addressCity": "São Paulo",
        "addressState": "São Paulo",
        "addressStateShortName": "SP",
        "addressCountry": "Brasil",
        "jobType": "vacancy_type_effective",
        "workplaceType": "on-site",
        "status": "published",
        "publishedAt": "2026-10-19T22:40:12.174Z",
        "expiresAt": "2026-12-14",
        "registerEndDate": (_TODAY + timedelta(days=30)).date().isoformat(),
        "quickApply": False,
        "careerPage": {"name": "Instituto de Responsabilidade Social Sírio-Libanês"},
    }
    detail.update(changes)
    return detail


def _page(detail: dict | None) -> str:
    props = {"page": "/jobs/[id]", "props": {"pageProps": {"job": detail, "subdomain": "irssl"}}}
    return f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(props)}</script>'


def _job() -> Job:
    return Job(
        url=URL, title="Ajudante de cozinha", company="IRSSL", ats_type=ATSType.GUPY,
        ats_id="12693515", department="Apoio",
    )


def test_a_published_job_is_returned_with_its_page(httpx_mock) -> None:
    httpx_mock.add_response(url=URL, text=_page(_detail()))
    job = _job()
    before = job.model_copy(deep=True)

    read = GupyScraper("irssl").get_details(job)

    assert read.title == "AJUDANTE DE COZINHA - DIURNO (5X2)"
    assert read.company == "Instituto de Responsabilidade Social Sírio-Libanês"
    assert read.location == "São Paulo, São Paulo, Brasil"
    assert (read.country_iso, read.is_remote, read.employment_type) == ("BR", False, "FULL_TIME")
    assert read.posted_at == datetime(2026, 10, 19, 22, 40, 12, 174000, tzinfo=UTC)
    assert read.description == "Preparar refeições.\n\nHigienizar a cozinha\n\nEnsino Médio Completo"
    assert read.department == "Apoio"  # only the board lists it
    assert (str(read.url), read.ats_id, read.global_id) == (URL, "12693515", job.global_id)
    assert job == before
    [request] = httpx_mock.get_requests()
    assert request.method == "GET"


@pytest.mark.parametrize("status", ["closed", "canceled", "frozen"])
def test_a_job_candidates_can_no_longer_apply_to_is_a_closed_posting(httpx_mock, status) -> None:
    httpx_mock.add_response(url=URL, text=_page(_detail(status=status)))

    with pytest.raises(PostingClosedError, match=status):
        GupyScraper("irssl").get_details(_job())


def test_a_published_job_whose_applications_ended_is_a_closed_posting(httpx_mock) -> None:
    ended = (_TODAY - timedelta(days=1)).date().isoformat()
    httpx_mock.add_response(url=URL, text=_page(_detail(registerEndDate=ended)))

    with pytest.raises(PostingClosedError, match=f"applications ended on {ended}"):
        GupyScraper("irssl").get_details(_job())


def test_a_job_open_for_applications_until_today_is_live(httpx_mock) -> None:
    httpx_mock.add_response(url=URL, text=_page(_detail(registerEndDate=_TODAY.date().isoformat())))

    assert GupyScraper("irssl").get_details(_job()).title.startswith("AJUDANTE")


def test_an_unknown_status_is_a_failure_with_its_code(httpx_mock) -> None:
    httpx_mock.add_response(url=URL, text=_page(_detail(status="draft")))

    with pytest.raises(DetailFetchError) as caught:
        GupyScraper("irssl").get_details(_job())

    assert caught.type is DetailFetchError
    assert (caught.value.status_code, caught.value.error_code) == (200, "draft")


def test_the_sign_in_redirect_is_a_failure_not_followed(httpx_mock) -> None:
    """Gupy sends an id it does not know to its sign-in page."""
    httpx_mock.add_response(url=URL, status_code=307, headers={"location": "/candidates/signin"})

    with pytest.raises(DetailFetchError, match="307 to /candidates/signin") as caught:
        GupyScraper("irssl").get_details(_job())

    assert caught.value.status_code == 307
    assert len(httpx_mock.get_requests()) == 1


def test_a_404_carries_its_status_and_body(httpx_mock) -> None:
    httpx_mock.add_response(url=URL, status_code=404, text=_page(None))

    with pytest.raises(DetailFetchError) as caught:
        GupyScraper("irssl").get_details(_job())

    assert caught.value.status_code == 404
    assert "__NEXT_DATA__" in (caught.value.body or "")


@pytest.mark.parametrize("page", ["<html>Erro</html>", _page(None), _page(_detail(id=1))])
def test_a_page_without_the_job_is_a_failure(httpx_mock, page) -> None:
    httpx_mock.add_response(url=URL, text=page)

    with pytest.raises(DetailFetchError, match="without the job") as caught:
        GupyScraper("irssl").get_details(_job())

    assert caught.value.status_code == 200


def test_a_job_without_a_title_is_a_failure(httpx_mock) -> None:
    httpx_mock.add_response(url=URL, text=_page(_detail(name="")))

    with pytest.raises(DetailFetchError, match="without a title"):
        GupyScraper("irssl").get_details(_job())


def test_a_transport_error_has_no_status(httpx_mock) -> None:
    httpx_mock.add_exception(httpx.ConnectError("refused"), url=URL)

    with pytest.raises(DetailFetchError) as caught:
        GupyScraper("irssl").get_details(_job())

    assert caught.value.status_code is None
    assert isinstance(caught.value.__cause__, httpx.ConnectError)


def test_the_id_comes_from_the_link_when_the_job_has_none(httpx_mock) -> None:
    httpx_mock.add_response(url=URL, text=_page(_detail()))

    read = GupyScraper("irssl").get_details(_job().model_copy(update={"ats_id": None}))

    assert read.ats_id == "12693515"


def test_a_job_without_an_id_is_not_requested(httpx_mock) -> None:
    job = _job().model_copy(update={"ats_id": None, "url": "https://irssl.gupy.io/"})

    with pytest.raises(DetailFetchError, match="no job id") as caught:
        GupyScraper("irssl").get_details(job)

    assert caught.value.status_code is None
    assert httpx_mock.get_requests() == []


def test_get_description_reads_the_same_page(httpx_mock) -> None:
    httpx_mock.add_response(url=URL, text=_page(_detail()))

    assert GupyScraper("irssl").get_description(_job()) == (
        "Preparar refeições.\n\nHigienizar a cozinha\n\nEnsino Médio Completo"
    )


@pytest.mark.parametrize("known", [None, datetime(2026, 10, 1, tzinfo=UTC)])
def test_get_description_dates_a_job_listed_without_a_date(httpx_mock, known) -> None:
    httpx_mock.add_response(url=URL, text=_page(_detail()))
    job = _job().model_copy(update={"posted_at": known})

    GupyScraper("irssl").get_description(job)

    assert job.posted_at == (known or datetime(2026, 10, 19, 22, 40, 12, 174000, tzinfo=UTC))


def test_get_description_of_a_page_that_fails_is_none(httpx_mock) -> None:
    httpx_mock.add_response(url=URL, status_code=503)

    assert GupyScraper("irssl").get_description(_job()) is None
