"""Tests for ``UKGProScraper.get_details`` and ``get_description``.

A closed opportunity's page carries ``"OpportunityIsClosed": true``; an id the
board does not show gets the page without data and the
``OpportunityUnavailableMessage`` notice. Both recorded from
recruiting.ultipro.com on 15 Dec 2026.
"""

from __future__ import annotations

import json
from typing import Any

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


def _page(**changes: Any) -> str:
    """The recorded page shape with some opportunity fields changed."""
    head, rest = _detail(JOB_ID).split("CandidateOpportunityDetail(", 1)
    payload = json.loads(rest.rsplit(");", 1)[0])
    payload.update(changes)
    return f"{head}CandidateOpportunityDetail({json.dumps(payload)});</script>"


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


def test_page_pay_replaces_the_jobs_whole(httpx_mock) -> None:
    httpx_mock.add_response(
        url=DETAIL_URL,
        text=_page(CompensationAnnualMinimum=None, CompensationAnnualMaximum=125000),
    )
    job = _job(
        salary_min=25.0,
        salary_max=30.0,
        salary_currency="CAD",
        salary_period="HOUR",
        salary_summary="$25 - $30 an hour",
    )

    read = UKGProScraper(BOARD).get_details(job)

    assert (read.salary_min, read.salary_max) == (None, 125000)
    assert (read.salary_currency, read.salary_period) == ("USD", "YEAR")
    assert read.salary_summary is None


def test_page_without_pay_keeps_the_jobs(httpx_mock) -> None:
    httpx_mock.add_response(
        url=DETAIL_URL,
        text=_page(
            CompensationAnnualMinimum=None,
            CompensationAnnualMaximum=None,
            PayRangeCurrencyCode="USD",
        ),
    )
    job = _job(salary_min=25.0, salary_max=30.0, salary_currency="CAD", salary_period="HOUR")

    read = UKGProScraper(BOARD).get_details(job)

    assert (read.salary_min, read.salary_max) == (25.0, 30.0)
    assert (read.salary_currency, read.salary_period) == ("CAD", "HOUR")


def test_page_naming_another_location_drops_the_old_places(httpx_mock) -> None:
    two_places = [
        {"LocalizedName": "Austin", "Address": {"Country": {"Code": "USA", "Name": "United States"}},
         "Coordinates": {"Latitude": 30.3, "Longitude": -97.7}},
        {"LocalizedName": "Toronto", "Address": {"Country": {"Code": "CAN", "Name": "Canada"}},
         "Coordinates": {"Latitude": 43.7, "Longitude": -79.4}},
    ]
    httpx_mock.add_response(url=DETAIL_URL, text=_page(Locations=two_places))
    job = _job(location="Houston", country_iso="US", region="North America", lat=29.8, lon=-95.4)

    read = UKGProScraper(BOARD).get_details(job)

    assert read.location == "Austin, United States; Toronto, Canada"
    assert (read.country_iso, read.region, read.lat, read.lon) == (None, None, None, None)


AUSTIN = [{"LocalizedName": "Austin", "Address": {"Country": {"Code": "USA", "Name": "United States"}}}]


@pytest.mark.parametrize(("code", "workplace", "remote"), [(0, "hybrid", None), (1, "onsite", False), (2, "remote", True)])
def test_page_attendance_replaces_the_jobs_whole(httpx_mock, code: int, workplace: str, remote: bool | None) -> None:
    httpx_mock.add_response(url=DETAIL_URL, text=_page(JobLocationType=code, Locations=AUSTIN))
    job = _job(location="Austin, United States", is_remote=not remote, workplace_type="remote" if code != 2 else "onsite")

    read = UKGProScraper(BOARD).get_details(job)

    assert (read.workplace_type, read.is_remote) == (workplace, remote)


def test_page_naming_another_location_drops_the_old_attendance(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL_URL, text=_page(JobLocationType=None, Locations=AUSTIN))
    job = _job(location="Remote, Canada", is_remote=True, workplace_type="remote")

    read = UKGProScraper(BOARD).get_details(job)

    assert (read.location, read.workplace_type, read.is_remote) == ("Austin, United States", None, None)


def test_page_without_attendance_keeps_the_jobs(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL_URL, text=_page(JobLocationType=None, Locations=AUSTIN))
    job = _job(location="Austin, United States", is_remote=False, workplace_type="onsite")

    read = UKGProScraper(BOARD).get_details(job)

    assert (read.workplace_type, read.is_remote) == ("onsite", False)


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

