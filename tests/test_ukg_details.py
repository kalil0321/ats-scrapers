"""Tests for ``UKGProScraper.get_details`` and ``get_description``.

A closed opportunity's page carries ``"OpportunityIsClosed": true``; an id the
board does not show gets the page without data and the
``OpportunityUnavailableMessage`` notice. Both recorded from
recruiting.ultipro.com on 15 Dec 2026.
"""

from __future__ import annotations

import httpx
import pytest

from ats_scrapers.exceptions import DetailFetchError, PostingClosedError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers.ukg import UKGProScraper
from tests.test_ukg import BOARD, _detail

JOB_ID = "aaaaaaaa-1111-2222-3333-444444444444"
DETAIL_URL = f"{BOARD}/OpportunityDetail?opportunityId={JOB_ID}"
OTHER_BOARD = (
    "https://recruiting2.ultipro.com/ACM1000/JobBoard/99999999-2222-3333-4444-555555555555"
)
UNAVAILABLE = (
    '<html><h3 data-i18n="Opportunity.OpportunityError.OpportunityUnavailableMessage" '
    'data-automation="opportunity-internal-only-message"></h3></html>'
)


def _closed_detail(job_id: str = JOB_ID) -> str:
    return _detail(job_id).replace('"OpportunityIsClosed": false', '"OpportunityIsClosed": true')


def _job(url: str = DETAIL_URL, ats_id: str | None = JOB_ID, **extra: object) -> Job:
    """A job as a caller rebuilds it from a stored row: no raw, no description."""
    return Job(
        url=url,
        title="Engineer (listed)",
        company="Acme",
        ats_type=ATSType.UKG,
        ats_id=ats_id,
        **extra,
    )


def test_live_opportunity_returns_a_filled_copy(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL_URL, text=_detail(JOB_ID))
    job = _job()
    before = job.model_dump()

    read = UKGProScraper(BOARD).get_details(job)

    assert job.model_dump() == before
    assert read is not job
    assert read.title == "Engineer"
    assert read.description == "Build systems."
    assert read.location == "Remote, United States"
    assert read.country_iso == "US"
    assert read.workplace_type == "remote"
    assert (read.salary_min, read.salary_max, read.salary_period) == (100000, 125000, "YEAR")
    assert read.ats_id == JOB_ID


def test_closed_opportunity_raises_posting_closed(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL_URL, text=_closed_detail())

    with pytest.raises(PostingClosedError, match="is closed"):
        UKGProScraper(BOARD).get_details(_job())


def test_unavailable_opportunity_carries_its_notice(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL_URL, text=UNAVAILABLE)

    with pytest.raises(DetailFetchError) as caught:
        UKGProScraper(BOARD).get_details(_job())

    assert caught.value.status_code == 200
    assert caught.value.error_code == "OpportunityUnavailableMessage"
    assert caught.value.url == DETAIL_URL


def test_page_without_data_or_notice_has_no_code(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL_URL, text="<html>Maintenance</html>")

    with pytest.raises(DetailFetchError) as caught:
        UKGProScraper(BOARD).get_details(_job())

    assert caught.value.status_code == 200
    assert caught.value.error_code is None


def test_page_of_another_opportunity_is_a_failed_read(httpx_mock) -> None:
    httpx_mock.add_response(
        url=DETAIL_URL, text=_closed_detail("bbbbbbbb-1111-2222-3333-444444444444")
    )

    with pytest.raises(DetailFetchError, match="does not name the opportunity"):
        UKGProScraper(BOARD).get_details(_job())


def test_redirect_is_not_followed(httpx_mock) -> None:
    httpx_mock.add_response(
        url=DETAIL_URL, status_code=302, headers={"Location": "/Account/Login"}
    )

    with pytest.raises(DetailFetchError) as caught:
        UKGProScraper(BOARD).get_details(_job())

    assert caught.value.status_code == 302
    assert len(httpx_mock.get_requests()) == 1


def test_throttled_read_is_not_retried(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL_URL, status_code=429, text="Too Many Requests")

    with pytest.raises(DetailFetchError) as caught:
        UKGProScraper(BOARD).get_details(_job())

    assert caught.value.status_code == 429
    assert len(httpx_mock.get_requests()) == 1


def test_transport_failure_has_no_status(httpx_mock) -> None:
    httpx_mock.add_exception(httpx.ConnectError("refused"), url=DETAIL_URL)

    with pytest.raises(DetailFetchError) as caught:
        UKGProScraper(BOARD).get_details(_job())

    assert caught.value.status_code is None
    assert isinstance(caught.value.__cause__, httpx.ConnectError)


def test_opportunity_is_read_on_the_board_its_url_names(httpx_mock) -> None:
    url = f"{OTHER_BOARD}/OpportunityDetail?opportunityId={JOB_ID}"
    httpx_mock.add_response(url=url, text=_detail(JOB_ID))

    read = UKGProScraper(BOARD).get_details(_job(url=url))

    assert read.description == "Build systems."


def test_job_without_a_board_url_is_read_on_this_board(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL_URL, text=_detail(JOB_ID))

    read = UKGProScraper(BOARD).get_details(_job(url="https://example.com/jobs/1"))

    assert read.title == "Engineer"


def test_opportunity_id_is_read_from_the_url_without_ats_id(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL_URL, text=_detail(JOB_ID))

    read = UKGProScraper(BOARD).get_details(_job(ats_id=None))

    assert read.title == "Engineer"


def test_job_without_an_opportunity_id_sends_nothing(httpx_mock) -> None:
    with pytest.raises(DetailFetchError) as caught:
        UKGProScraper(BOARD).get_details(_job(url=BOARD, ats_id="R123"))

    assert caught.value.status_code is None
    assert httpx_mock.get_requests() == []


def test_get_description_is_none_for_a_closed_opportunity(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL_URL, text=_closed_detail())

    assert UKGProScraper(BOARD).get_description(_job()) is None


def test_get_description_keeps_a_listed_description(httpx_mock) -> None:
    assert UKGProScraper(BOARD).get_description(_job(description="Listed.")) == "Listed."
    assert httpx_mock.get_requests() == []

