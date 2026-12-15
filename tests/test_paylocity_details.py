"""Tests for ``PaylocityScraper.get_details`` and ``get_description``.

The redirect of a posting no longer active to ``/Recruiting/Jobs/JobNotFound``
was recorded from recruiting.paylocity.com on 15 Dec 2026.
"""

from __future__ import annotations

import httpx
import pytest

from ats_scrapers.exceptions import DetailFetchError, PostingClosedError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers.paylocity import PaylocityScraper
from tests.test_paylocity import BOARD_ID, _detail, _legacy_detail

JOB_ID = "4363000"
DETAIL_URL = f"https://recruiting.paylocity.com/Recruiting/Jobs/Details/{JOB_ID}"
NOT_FOUND = "/Recruiting/Jobs/JobNotFound"


def _job(ats_id: str | None = f"{BOARD_ID}:{JOB_ID}", **extra: object) -> Job:
    """A job as a caller rebuilds it from a stored row: no raw, no description."""
    return Job(
        url=DETAIL_URL,
        title="Platform Engineer",
        company="Acme",
        ats_type=ATSType.PAYLOCITY,
        ats_id=ats_id,
        location="Houston, TX, US",
        **extra,
    )


def test_live_posting_returns_a_filled_copy(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL_URL, text=_detail(title="Staff Engineer"))
    job = _job()
    before = job.model_dump()

    read = PaylocityScraper(BOARD_ID).get_details(job)

    assert job.model_dump() == before
    assert read is not job
    assert read.title == "Staff Engineer"
    assert read.company == "Acme Corp"
    assert read.description == "<p>Build reliable systems.</p>"
    assert read.location == "Austin, TX, US"
    assert read.country_iso == "US"
    assert (read.salary_min, read.salary_max, read.salary_period) == (100000, 130000, "YEAR")
    assert read.ats_id == job.ats_id


def test_legacy_page_is_read(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL_URL, text=_legacy_detail())

    read = PaylocityScraper(BOARD_ID).get_details(_job())

    assert read.description is not None
    assert read.description.startswith("<p>Description</p><p>Repair heavy trucks.</p>")


def test_redirect_to_job_not_found_is_closed(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL_URL, status_code=302, headers={"Location": NOT_FOUND})

    with pytest.raises(PostingClosedError, match="is not active"):
        PaylocityScraper(BOARD_ID).get_details(_job())

    assert len(httpx_mock.get_requests()) == 1


def test_other_redirect_is_a_failed_read(httpx_mock) -> None:
    httpx_mock.add_response(
        url=DETAIL_URL, status_code=302, headers={"Location": "/Recruiting/Account/Login"}
    )

    with pytest.raises(DetailFetchError, match="Login") as caught:
        PaylocityScraper(BOARD_ID).get_details(_job())

    assert caught.value.status_code == 302
    assert len(httpx_mock.get_requests()) == 1


def test_throttled_read_is_not_retried(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL_URL, status_code=429, text="Too Many Requests")

    with pytest.raises(DetailFetchError) as caught:
        PaylocityScraper(BOARD_ID).get_details(_job())

    assert caught.value.status_code == 429
    assert caught.value.body == "Too Many Requests"
    assert len(httpx_mock.get_requests()) == 1


def test_page_without_the_posting_is_a_failed_read(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL_URL, text="<html><title>Maintenance</title></html>")

    with pytest.raises(DetailFetchError, match="omitted job content") as caught:
        PaylocityScraper(BOARD_ID).get_details(_job())

    assert caught.value.status_code == 200


def test_transport_failure_has_no_status(httpx_mock) -> None:
    httpx_mock.add_exception(httpx.ReadTimeout("timed out"), url=DETAIL_URL)

    with pytest.raises(DetailFetchError) as caught:
        PaylocityScraper(BOARD_ID).get_details(_job())

    assert caught.value.status_code is None
    assert isinstance(caught.value.__cause__, httpx.ReadTimeout)


def test_job_id_is_read_from_the_url_without_ats_id(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL_URL, text=_detail())

    read = PaylocityScraper(BOARD_ID).get_details(_job(ats_id=None))

    assert read.title == "Platform Engineer"


def test_job_without_an_id_sends_nothing(httpx_mock) -> None:
    job = _job(ats_id=None).model_copy(
        update={"url": "https://recruiting.paylocity.com/Recruiting/Jobs/All/" + BOARD_ID}
    )

    with pytest.raises(DetailFetchError) as caught:
        PaylocityScraper(BOARD_ID).get_details(job)

    assert caught.value.status_code is None
    assert httpx_mock.get_requests() == []


def test_get_description_reads_the_page(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL_URL, text=_detail())

    assert PaylocityScraper(BOARD_ID).get_description(_job()) == "<p>Build reliable systems.</p>"


def test_get_description_is_none_for_a_closed_posting(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL_URL, status_code=302, headers={"Location": NOT_FOUND})

    assert PaylocityScraper(BOARD_ID).get_description(_job()) is None


def test_get_description_keeps_a_listed_description(httpx_mock) -> None:
    assert PaylocityScraper(BOARD_ID).get_description(_job(description="Listed.")) == "Listed."
    assert httpx_mock.get_requests() == []
