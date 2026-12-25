"""EURES ``get_details`` on recorded answers of the detail API: a live
vacancy, one taken down (404 ``se.jv.error.notAvailable``) and failures.
The 503, 307 and transport failures are synthesized."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from ats_scrapers import fetch as fetch_mod
from ats_scrapers.exceptions import DetailFetchError, PostingClosedError
from ats_scrapers.models import ATSType, Job, JobLocation
from ats_scrapers.scrapers import eures
from ats_scrapers.scrapers.eures import EuresScraper, _epoch_ms_to_dt

FIXTURES = Path(__file__).parent / "fixtures" / "eures_details"

API = "https://europa.eu/eures/api/jv-searchengine/public/jv/id/{}?requestLang=en&preferredLang=en"
PORTAL = "https://europa.eu/eures/portal/jv-se/jv-details/{}?lang=en"
# Bundesagentur vacancy 10001-1004096932-S, listed on 2 Dec 2026.
LIVE_ID = "MTAwMDEtMTAwNDA5NjkzMi1TIDE"
# Vacancy 35000 of the Arbeitsamt der Deutschsprachigen Gemeinschaft, whose
# numbers run in sequence (38300 was live on 2 Dec 2026).
CLOSED_ID = "MzUwMDAgOTAx"


def _job(jv_id: str, *, ats_id: str | None = None) -> Job:
    """A job as a caller holds it from an earlier listing: no raw payload."""
    return Job(
        url=PORTAL.format(jv_id),
        title="Kaufmännischer Mitarbeiter",
        company="Saveway",
        ats_type=ATSType.EURES,
        ats_id=ats_id,
        location=None,
        fetched_at=datetime(2026, 11, 30, tzinfo=UTC),
    )


def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text()


def test_live_vacancy_is_returned_filled_from_its_id(httpx_mock) -> None:
    httpx_mock.add_response(url=API.format(LIVE_ID), json=json.loads(_fixture("live.json")))
    job = _job(LIVE_ID, ats_id=LIVE_ID)
    before = job.model_dump()

    result = EuresScraper("eures").get_details(job)

    assert result.title == "KAUFMÄNNISCHER MITARBEITER – EINKAUF (M/W/D) (Industriekaufmann/-frau)"
    assert result.company == "Saveway GmbH & Co. KG"
    assert result.location == "DE (DEG0T)"
    assert result.locations == [JobLocation(label="DEG0T", country_iso="DE")]
    assert result.country_iso == "DE"
    assert result.employment_type == "FULL_TIME"
    assert result.commitment == "directhire"
    assert result.posted_at == _epoch_ms_to_dt(1796165870876)
    assert result.description is not None
    assert result.description.startswith("Arbeitgeber:Die Saveway GmbH & Co. KG")
    assert "&amp;" not in result.description
    assert result.raw == {
        "euresFlag": False,
        "numberOfPosts": 1,
        "positionOfferingCode": "directhire",
        "positionScheduleCodes": ["fulltime", "parttime"],
    }
    assert result.fetched_at is not None and result.fetched_at > job.fetched_at
    assert result.global_id == f"eures:{LIVE_ID}"
    assert job.model_dump() == before
    assert len(httpx_mock.get_requests()) == 1


# A clock away from 31 December and 1 January, which name no deadline.
NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)


@pytest.fixture
def frozen_now(monkeypatch):
    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    monkeypatch.setattr(eures, "datetime", Frozen)


def _ms(when: datetime) -> int:
    return int(when.timestamp() * 1000)


def _with_last_application(when: datetime, **answer_fields: object) -> dict:
    answer = json.loads(_fixture("live.json"))
    for profile in answer["jvProfiles"].values():
        profile["lastApplicationDate"] = _ms(when)
    answer["creationDate"] = _ms(when - timedelta(days=30))
    return {**answer, **answer_fields}


def test_a_vacancy_past_its_last_application_date_is_closed(httpx_mock, frozen_now) -> None:
    passed = NOW - timedelta(days=2)
    httpx_mock.add_response(url=API.format(LIVE_ID), json=_with_last_application(passed))

    with pytest.raises(PostingClosedError, match=f"took applications until {passed:%Y-%m-%d}"):
        EuresScraper("eures").get_details(_job(LIVE_ID, ats_id=LIVE_ID))


def test_a_vacancy_open_for_applications_gives_its_last_date(httpx_mock, frozen_now) -> None:
    # A date of yesterday is still within the day's grace somewhere.
    for when in (NOW - timedelta(hours=12), NOW + timedelta(days=20)):
        httpx_mock.add_response(url=API.format(LIVE_ID), json=_with_last_application(when))

        result = EuresScraper("eures").get_details(_job(LIVE_ID, ats_id=LIVE_ID))

        assert result.application_deadline == datetime.fromtimestamp(_ms(when) / 1000, tz=UTC)


@pytest.mark.parametrize(
    "case",
    ["year end", "new year", "on its creation day", "modified since"],
)
def test_a_date_that_names_no_deadline_closes_nothing(httpx_mock, frozen_now, case) -> None:
    # Placeholder dates seen on vacancies still open at their source.
    passed = NOW - timedelta(days=40)
    answer = {
        "year end": lambda: _with_last_application(datetime(passed.year - 1, 12, 31, tzinfo=UTC)),
        "new year": lambda: _with_last_application(datetime(passed.year - 1, 1, 1, tzinfo=UTC)),
        "on its creation day": lambda: _with_last_application(passed, creationDate=_ms(passed)),
        "modified since": lambda: _with_last_application(passed, lastModificationDate=_ms(passed + timedelta(days=5))),
    }[case]()
    httpx_mock.add_response(url=API.format(LIVE_ID), json=answer)

    result = EuresScraper("eures").get_details(_job(LIVE_ID, ats_id=LIVE_ID))

    assert result.application_deadline is None


def test_live_vacancy_is_read_from_its_portal_url_alone(httpx_mock) -> None:
    httpx_mock.add_response(url=API.format(LIVE_ID), json=json.loads(_fixture("live.json")))

    result = EuresScraper("eures").get_details(_job(LIVE_ID))

    assert result.ats_id == LIVE_ID
    assert result.global_id == f"eures:{LIVE_ID}"
    assert str(result.url) == PORTAL.format(LIVE_ID)


def test_closed_vacancy_is_a_404_with_the_api_error_code(httpx_mock) -> None:
    httpx_mock.add_response(
        url=API.format(CLOSED_ID),
        status_code=404,
        text=_fixture("closed_404.json"),
        headers={"Content-Type": "application/json"},
    )

    with pytest.raises(DetailFetchError) as excinfo:
        EuresScraper("eures").get_details(_job(CLOSED_ID, ats_id=CLOSED_ID))

    error = excinfo.value
    assert error.status_code == 404
    assert error.error_code == "se.jv.error.notAvailable"
    assert error.url == API.format(CLOSED_ID)
    assert error.body is not None and '"errorType":"NOT_FOUND"' in error.body
    assert len(httpx_mock.get_requests()) == 1


def test_server_error_carries_status_and_body_without_retry(httpx_mock) -> None:
    httpx_mock.add_response(
        url=API.format(LIVE_ID),
        status_code=503,
        text=_fixture("unavailable_503.html"),
        headers={"Content-Type": "text/html"},
    )

    with pytest.raises(DetailFetchError) as excinfo:
        EuresScraper("eures").get_details(_job(LIVE_ID, ats_id=LIVE_ID))

    assert excinfo.value.status_code == 503
    assert excinfo.value.error_code is None
    assert excinfo.value.body is not None and "Service Unavailable" in excinfo.value.body
    assert len(httpx_mock.get_requests()) == 1


def test_cdn_redirect_is_not_followed(httpx_mock) -> None:
    httpx_mock.add_response(
        url=API.format(LIVE_ID),
        status_code=307,
        headers={"Location": "https://europa.eu/eures/error.html"},
        text="<html><body>Network Error</body></html>",
    )

    with pytest.raises(DetailFetchError) as excinfo:
        EuresScraper("eures").get_details(_job(LIVE_ID, ats_id=LIVE_ID))

    assert excinfo.value.status_code == 307
    assert len(httpx_mock.get_requests()) == 1


def test_transport_error_has_no_status(httpx_mock) -> None:
    httpx_mock.add_exception(httpx.ConnectTimeout("timed out"), url=API.format(LIVE_ID))

    with pytest.raises(DetailFetchError) as excinfo:
        EuresScraper("eures").get_details(_job(LIVE_ID, ats_id=LIVE_ID))

    assert excinfo.value.status_code is None
    assert excinfo.value.__cause__ is not None
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.parametrize("body", ['["unexpected"]', '{"jvProfiles": {}}', "<html></html>"])
def test_answer_without_a_vacancy_is_a_failure(httpx_mock, body) -> None:
    httpx_mock.add_response(url=API.format(LIVE_ID), text=body)

    with pytest.raises(DetailFetchError) as excinfo:
        EuresScraper("eures").get_details(_job(LIVE_ID, ats_id=LIVE_ID))

    assert excinfo.value.status_code == 200
    assert excinfo.value.body == body


@pytest.mark.parametrize("profiles", [{"en": None}, {"de": {"title": " "}}])
def test_profiles_without_a_title_are_not_a_live_vacancy(httpx_mock, profiles) -> None:
    httpx_mock.add_response(url=API.format(LIVE_ID), json={"id": LIVE_ID, "jvProfiles": profiles})

    with pytest.raises(DetailFetchError) as excinfo:
        EuresScraper("eures").get_details(_job(LIVE_ID, ats_id=LIVE_ID))

    assert excinfo.value.status_code == 200
    assert excinfo.value.body is not None


@pytest.mark.parametrize("answer_id", [None, "", "T3RoZXIgdmFjYW5jeQ"])
def test_an_answer_without_the_vacancys_id_is_not_live(httpx_mock, answer_id) -> None:
    payload = json.loads(_fixture("live.json"))
    payload["id"] = answer_id
    httpx_mock.add_response(url=API.format(LIVE_ID), json=payload)

    with pytest.raises(DetailFetchError, match="does not name it") as excinfo:
        EuresScraper("eures").get_details(_job(LIVE_ID, ats_id=LIVE_ID))

    assert excinfo.value.status_code == 200


@pytest.mark.parametrize("created", [10**20])
def test_an_out_of_range_creation_date_is_a_failure(httpx_mock, created) -> None:
    payload = json.loads(_fixture("live.json"))
    payload["creationDate"] = created
    httpx_mock.add_response(url=API.format(LIVE_ID), json=payload)

    with pytest.raises(DetailFetchError, match="malformed") as excinfo:
        EuresScraper("eures").get_details(_job(LIVE_ID, ats_id=LIVE_ID))

    assert excinfo.value.status_code == 200


def test_a_payload_the_parser_cannot_read_is_a_failure(httpx_mock, monkeypatch) -> None:
    httpx_mock.add_response(url=API.format(LIVE_ID), json=json.loads(_fixture("live.json")))

    def broken(self: EuresScraper, row: object) -> None:
        raise AttributeError("'int' object has no attribute 'get'")

    monkeypatch.setattr(EuresScraper, "_parse", broken)

    with pytest.raises(DetailFetchError, match="malformed") as excinfo:
        EuresScraper("eures").get_details(_job(LIVE_ID, ats_id=LIVE_ID))

    assert excinfo.value.status_code == 200
    assert excinfo.value.body is not None


def test_the_callers_link_is_kept(httpx_mock) -> None:
    httpx_mock.add_response(url=API.format(LIVE_ID), json=json.loads(_fixture("live.json")))
    link = "https://europa.eu/eures/portal/jv-se/jv-details/" + LIVE_ID + "?lang=de"
    job = Job.model_validate({**_job(LIVE_ID, ats_id=LIVE_ID).model_dump(), "url": link})

    assert str(EuresScraper("eures").get_details(job).url) == link


def test_job_without_a_vacancy_id_sends_nothing(httpx_mock) -> None:
    job = _job(LIVE_ID).model_copy(update={"url": "https://europa.eu/eures/portal/jv-se/search"})

    with pytest.raises(DetailFetchError) as excinfo:
        EuresScraper("eures").get_details(job)

    assert excinfo.value.status_code is None
    assert not httpx_mock.get_requests()


def test_get_description_reads_the_same_answers(httpx_mock) -> None:
    httpx_mock.add_response(url=API.format(LIVE_ID), json=json.loads(_fixture("live.json")))
    httpx_mock.add_response(
        url=API.format(CLOSED_ID), status_code=404, text=_fixture("closed_404.json")
    )
    scraper = EuresScraper("eures")
    job = _job(LIVE_ID, ats_id=LIVE_ID)

    description = scraper.get_description(job)

    assert description is not None
    assert description.startswith("Arbeitgeber:Die Saveway GmbH & Co. KG")
    assert job.description is None
    assert scraper.get_description(_job(CLOSED_ID, ats_id=CLOSED_ID)) is None


def test_get_description_still_retries_a_server_error(httpx_mock, monkeypatch) -> None:
    monkeypatch.setattr(fetch_mod, "DEFAULT_RETRY_BASE_DELAY", 0.0)
    httpx_mock.add_response(
        url=API.format(LIVE_ID), status_code=503, text=_fixture("unavailable_503.html")
    )
    httpx_mock.add_response(url=API.format(LIVE_ID), json=json.loads(_fixture("live.json")))

    description = EuresScraper("eures").get_description(_job(LIVE_ID, ats_id=LIVE_ID))

    assert description is not None
    assert len(httpx_mock.get_requests()) == 2
