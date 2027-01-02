"""BambooHR detail answers from activategames on 2026-12-17, trimmed to
the fields read here and one paragraph of the live description.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import httpx
import pytest

from ats_scrapers.exceptions import DetailFetchError, PostingClosedError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers.bamboohr import BambooHRScraper

FIXTURES = Path(__file__).parent / "fixtures" / "bamboohr_details"
BOARD = "activategames"
PAGE = f"https://{BOARD}.bamboohr.com/careers/960"
REMOVED = f"https://{BOARD}.bamboohr.com/careers/958"
UUID = "0190b3a0-1c2d-7e3f-8a4b-5c6d7e8f9a0b"


def _answer(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _job(url: str = PAGE, ats_id: str | None = "960", **fields: object) -> Job:
    return Job(
        url=url,
        title="Listed title",
        company=BOARD,
        ats_type=ATSType.BAMBOOHR,
        ats_id=ats_id,
        uuid=UUID,
        **fields,
    )


def test_live_opening_returns_a_filled_copy(httpx_mock) -> None:
    httpx_mock.add_response(url=f"{PAGE}/detail", json=_answer("live.json"))
    job = _job(
        location="Berlin", country_iso="DE", is_remote=True, salary_summary="Old pay",
        salary_min=42, description="Stored.",
    )
    before = job.model_dump()

    read = BambooHRScraper(BOARD, include_descriptions=False).get_details(job)

    assert job.model_dump() == before
    assert read.uuid == UUID
    assert read.global_id == job.global_id
    assert read.title == "Revenue & Receivables Accountant"
    assert read.description == "Revenue Accounting & Accounts Receivable"
    assert read.location == "Winnipeg, Manitoba, Canada"
    assert read.country_iso is None
    assert read.is_remote is False
    assert read.department == "Corporate Services"
    assert read.employment_type == "FULL_TIME"
    assert read.salary_summary == "$50,000 - $60,000 annually"
    assert read.salary_min is None
    assert read.posted_at == datetime(2026, 11, 20)
    assert read.fetched_at is not None
    [request] = httpx_mock.get_requests()
    assert request.headers["Accept"] == "application/json"
    assert request.headers["X-Requested-With"] == "XMLHttpRequest"
    assert request.headers["User-Agent"] == "Mozilla/5.0"


def test_posting_id_from_page_and_hybrid_attendance(httpx_mock) -> None:
    data = _answer("live.json")
    data["result"]["jobOpening"]["locationType"] = "2"
    httpx_mock.add_response(url=f"{PAGE}/detail", json=data)
    job = _job(ats_id=None, is_remote=True, workplace_type="remote", location="Winnipeg, Manitoba, Canada")

    read = BambooHRScraper(BOARD).get_details(job)

    assert read.ats_id == "960"
    assert read.is_remote is None
    assert read.workplace_type is None


def test_stated_fields_replace_old_values_and_omissions_keep_them(httpx_mock) -> None:
    data = _answer("live.json")
    opening = data["result"]["jobOpening"]
    del opening["description"], opening["datePosted"], opening["departmentLabel"]
    opening.update(
        locationType=False, employmentStatusLabel="Other", compensation=None, minimumExperience="Mid-level",
    )
    httpx_mock.add_response(url=f"{PAGE}/detail", json=data)
    job = _job(
        employment_type="CONTRACT", description="Listed.", department="Finance",
        location="Winnipeg, Manitoba, Canada", country_iso="CA", posted_at=datetime(2026, 1, 1),
        salary_summary="EUR 50000", salary_currency="EUR", salary_min=50000,
        is_remote=True, workplace_type="remote", raw={"own": 1},
    )

    read = BambooHRScraper(BOARD).get_details(job)

    assert (read.raw, job.raw) == ({"own": 1, "minimumExperience": "Mid-level"}, {"own": 1})
    assert read.is_remote is False
    assert read.workplace_type is None
    assert read.employment_type is None
    assert (read.salary_summary, read.salary_currency, read.salary_min) == (None, None, None)
    assert (read.department, read.description, read.posted_at) == ("Finance", "Listed.", job.posted_at)
    assert read.country_iso == "CA"


def test_missing_opening_id_is_closed(httpx_mock) -> None:
    httpx_mock.add_response(
        url=f"{REMOVED}/detail", status_code=404, json=_answer("removed_404.json")
    )

    with pytest.raises(PostingClosedError, match="958"):
        BambooHRScraper(BOARD).get_details(_job(REMOVED, "958"))

    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.parametrize(
    "change",
    [
        {"type": "other"},
        {"details": "Resource not found."},
        {"result": _answer("live.json")["result"]},
        {"title": "Maintenance"},
        {"meta": ["On hold"]},
        {"jobOpeningStatus": "Open"},
    ],
)
def test_ambiguous_404_is_a_failed_read(httpx_mock, change) -> None:
    data = _answer("removed_404.json") | change
    httpx_mock.add_response(url=f"{PAGE}/detail", status_code=404, json=data)

    with pytest.raises(DetailFetchError) as caught:
        BambooHRScraper(BOARD).get_details(_job())

    assert caught.value.status_code == 404
    assert caught.value.error_code == data["type"]


def test_challenge_vetoes_a_missing_id(httpx_mock) -> None:
    httpx_mock.add_response(
        url=f"{REMOVED}/detail", status_code=404, json=_answer("removed_404.json"),
        headers={"cf-mitigated": "challenge"},
    )

    with pytest.raises(DetailFetchError) as caught:
        BambooHRScraper(BOARD).get_details(_job(REMOVED, "958"))

    assert caught.value.status_code == 404


@pytest.mark.parametrize(
    "change",
    [
        {"jobOpeningShareUrl": REMOVED},
        {"jobOpeningShareUrl": PAGE.replace(BOARD, "another")},
        {"jobOpeningShareUrl": None},
        {"jobOpeningName": " "},
        {"jobOpeningStatus": "Draft"},
    ],
)
def test_answer_without_this_open_posting_is_a_failure(httpx_mock, change) -> None:
    data = _answer("live.json")
    data["result"]["jobOpening"].update(change)
    httpx_mock.add_response(url=f"{PAGE}/detail", json=data)

    with pytest.raises(DetailFetchError) as caught:
        BambooHRScraper(BOARD).get_details(_job())

    assert caught.value.status_code == 200


@pytest.mark.parametrize("data", [[], {"result": []}, _answer("removed_404.json")])
def test_unexpected_json_is_a_failed_read(httpx_mock, data) -> None:
    httpx_mock.add_response(url=f"{PAGE}/detail", json=data)
    with pytest.raises(DetailFetchError) as caught:
        BambooHRScraper(BOARD).get_details(_job())
    assert caught.value.status_code == 200


@pytest.mark.parametrize("status", [200, 302, 403, 404, 410, 429, 503])
def test_failed_read_carries_status_and_body_without_retry(httpx_mock, status) -> None:
    httpx_mock.add_response(
        url=f"{PAGE}/detail", status_code=status, text="Unavailable",
        headers={"Location": "https://www.bamboohr.com"},
    )

    with pytest.raises(DetailFetchError) as caught:
        BambooHRScraper(BOARD).get_details(_job())

    assert caught.value.status_code == status
    assert caught.value.url == f"{PAGE}/detail"
    assert caught.value.body == "Unavailable"
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.parametrize(
    ("status", "headers"),
    [(429, {"Content-Encoding": "gzip"}), (302, {"Location": "https://jobs.example.com:bad/"})],
)
def test_failure_after_receiving_headers_keeps_the_status(httpx_mock, status, headers) -> None:
    httpx_mock.add_response(
        url=f"{PAGE}/detail", status_code=status, headers=headers, stream=httpx.ByteStream(b"invalid")
    )

    with pytest.raises(DetailFetchError) as caught:
        BambooHRScraper(BOARD).get_details(_job())

    assert caught.value.status_code == status
    assert caught.value.url == f"{PAGE}/detail"
    assert len(httpx_mock.get_requests()) == 1


def test_transport_failure_has_no_status(httpx_mock) -> None:
    httpx_mock.add_exception(httpx.ConnectTimeout("timed out"), url=f"{PAGE}/detail")

    with pytest.raises(DetailFetchError) as caught:
        BambooHRScraper(BOARD).get_details(_job())

    assert caught.value.status_code is None
    assert isinstance(caught.value.__cause__, httpx.ConnectTimeout)
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.parametrize(
    "url",
    [PAGE.replace(BOARD, "another"), REMOVED, PAGE.rsplit("/", 1)[0], PAGE + "-other", PAGE + "/1"],
)
def test_url_that_does_not_name_this_opening_sends_nothing(httpx_mock, url) -> None:
    with pytest.raises(DetailFetchError) as caught:
        BambooHRScraper(BOARD).get_details(_job(url))

    assert caught.value.status_code is None
    assert httpx_mock.get_requests() == []


@pytest.mark.parametrize("proxy", ["ftp://proxy.example", "http://proxy.example:bad"])
def test_invalid_proxy_is_a_failed_read(httpx_mock, proxy) -> None:
    scraper = BambooHRScraper(BOARD, proxy=proxy)
    assert scraper.get_description(_job()) is None
    with pytest.raises(DetailFetchError) as caught:
        scraper.get_details(_job())

    assert caught.value.status_code is None
    assert caught.value.url == f"{PAGE}/detail"
    assert httpx_mock.get_requests() == []


def test_unreadable_description_keeps_the_status(httpx_mock) -> None:
    data = _answer("live.json")
    data["result"]["jobOpening"]["description"] = "&#" + "9" * 5000 + ";"
    httpx_mock.add_response(url=f"{PAGE}/detail", json=data)

    with pytest.raises(DetailFetchError) as caught:
        BambooHRScraper(BOARD).get_details(_job())

    assert caught.value.status_code == 200
    assert isinstance(caught.value.__cause__, ValueError)


def test_get_description_keeps_a_listed_description(httpx_mock) -> None:
    assert BambooHRScraper(BOARD).get_description(_job(description="Listed.")) == "Listed."
    assert httpx_mock.get_requests() == []


def test_get_description_accepts_a_partial_opening(httpx_mock) -> None:
    opening = {"description": "<p>Join us.</p>", "datePosted": "2026-11-20"}
    httpx_mock.add_response(url=f"{PAGE}/detail", json={"result": {"jobOpening": opening}})
    job = _job()

    assert BambooHRScraper(BOARD, include_descriptions=False).get_description(job) == "Join us."
    assert job.posted_at == datetime(2026, 11, 20)
    assert job.title == "Listed title"


@pytest.mark.parametrize("status", [404, 503])
def test_get_description_of_an_unavailable_opening_is_none(httpx_mock, status) -> None:
    httpx_mock.add_response(
        url=f"{REMOVED}/detail", status_code=status, json=_answer("removed_404.json")
    )
    assert BambooHRScraper(BOARD).get_description(_job(REMOVED, "958")) is None
