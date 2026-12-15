"""MyCareersFuture ``get_details`` on answers shaped as ``/v2/jobs/{uuid}``
gives them: a live posting, a closed one (status ``Closed``) and failures."""

from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest

from ats_scrapers.exceptions import DetailFetchError, PostingClosedError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers import MyCareersFutureScraper

UUID = "2f52e5d7456b68e4fe5c719509d548de"
DETAIL = f"https://api.mycareersfuture.gov.sg/v2/jobs/{UUID}"
PAGE = f"https://www.mycareersfuture.gov.sg/job/others/delivery-driver-av-media-{UUID}"
# The answer for an id the API does not know, as it sent it on 15 Dec 2026.
UNKNOWN_BODY = '{"message":"UUID is not found in the database."}'
_STATUS_IDS = {"Open": 102, "Re-open": 103, "Closed": 9}


def _posting(status: str = "Open", **fields: object) -> dict:
    posting = {
        "uuid": UUID,
        "title": "Delivery Driver",
        "description": "<p>Delivery of goods to customers.</p>",
        "minimumYearsExperience": 2,
        "numberOfVacancies": 1,
        "categories": [{"id": 41, "category": "Others"}],
        "employmentTypes": [{"id": 8, "employmentType": "Full Time"}],
        "positionLevels": [{"id": 12, "position": "Fresh/entry level"}],
        "status": {"id": _STATUS_IDS.get(status), "jobStatus": status},
        "postedCompany": {"uen": "199206138H", "name": "AV MEDIA PTE LTD"},
        "hiringCompany": None,
        "address": {
            "isOverseas": False,
            "overseasCountry": None,
            "districts": [{"id": 23, "location": "D23 Hillview, Bukit Panjang"}],
        },
        "metadata": {
            "jobPostId": "MCF-2026-1920097",
            "deletedAt": None if status == "Open" else "2026-11-28T17:15:04.000Z",
            "newPostingDate": "2026-10-29",
            "expiryDate": "2026-11-28",
            "isHideSalary": False,
            "isHideEmployerName": False,
            "isHideHiringEmployerName": False,
            "jobDetailsUrl": PAGE,
        },
        "salary": {"minimum": 2000, "maximum": 2500, "type": {"salaryType": "Monthly"}},
    }
    posting.update(fields)
    return posting


def _job(*, ats_id: str | None = UUID, description: str | None = None) -> Job:
    """A job as a caller holds it from an earlier read of the feed."""
    return Job(
        url=PAGE,
        title="Driver",
        company="AV MEDIA",
        ats_type=ATSType.MYCAREERSFUTURE,
        ats_id=ats_id,
        location="Singapore",
        description=description,
        fetched_at=datetime(2026, 11, 1, tzinfo=UTC),
    )


def test_live_posting_is_returned_filled_as_the_feed_parses_it(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL, json=_posting())
    job = _job()
    before = job.model_dump()

    result = MyCareersFutureScraper("mycareersfuture").get_details(job)

    assert result.title == "Delivery Driver"
    assert result.company == "AV MEDIA PTE LTD"
    assert result.location == "Hillview, Bukit Panjang, Singapore"
    assert result.description == "Delivery of goods to customers."
    assert result.salary_summary == "SGD 2,000 - 2,500 Monthly"
    assert result.posted_at == datetime(2026, 10, 29, tzinfo=UTC)
    assert result.fetched_at is not None and result.fetched_at > job.fetched_at
    assert result.global_id == f"mycareersfuture:{UUID}"
    assert job.model_dump() == before
    assert len(httpx_mock.get_requests()) == 1


def test_a_reopened_posting_is_live_although_it_was_deleted_once(httpx_mock) -> None:
    reopened = _posting("Re-open")
    assert reopened["metadata"]["deletedAt"]
    httpx_mock.add_response(url=DETAIL, json=reopened)

    result = MyCareersFutureScraper("mycareersfuture").get_details(_job())

    assert result.title == "Delivery Driver"


def test_live_posting_is_read_from_its_page_url_alone(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL, json=_posting())

    result = MyCareersFutureScraper("mycareersfuture").get_details(_job(ats_id=None))

    assert result.ats_id == UUID


def test_a_closed_posting_raises_posting_closed(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL, json=_posting("Closed"))

    with pytest.raises(PostingClosedError, match=UUID):
        MyCareersFutureScraper("mycareersfuture").get_details(_job())

    assert len(httpx_mock.get_requests()) == 1


def test_an_unknown_posting_is_a_404_with_the_api_message(httpx_mock) -> None:
    httpx_mock.add_response(
        url=DETAIL, status_code=404, text=UNKNOWN_BODY, headers={"Content-Type": "application/json"}
    )

    with pytest.raises(DetailFetchError) as excinfo:
        MyCareersFutureScraper("mycareersfuture").get_details(_job())

    error = excinfo.value
    assert error.status_code == 404
    assert "UUID is not found in the database." in str(error)
    assert error.url == DETAIL
    assert error.body == UNKNOWN_BODY


@pytest.mark.parametrize("status", [429, 503])
def test_a_failed_request_carries_its_status_without_retry(httpx_mock, status) -> None:
    httpx_mock.add_response(url=DETAIL, status_code=status, text="busy")

    with pytest.raises(DetailFetchError) as excinfo:
        MyCareersFutureScraper("mycareersfuture").get_details(_job())

    assert excinfo.value.status_code == status
    assert excinfo.value.body == "busy"
    assert len(httpx_mock.get_requests()) == 1


def test_a_network_error_has_no_status(httpx_mock) -> None:
    httpx_mock.add_exception(httpx.ReadTimeout("timed out"), url=DETAIL)

    with pytest.raises(DetailFetchError) as excinfo:
        MyCareersFutureScraper("mycareersfuture").get_details(_job())

    assert excinfo.value.status_code is None
    assert isinstance(excinfo.value.__cause__, httpx.ReadTimeout)


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        ({"text": "<html></html>"}, "non-JSON"),
        ({"json": _posting(uuid="0" * 32)}, "does not name the posting"),
        ({"json": _posting("Draft")}, "status Draft"),
        ({"json": _posting(status=None)}, "status missing"),
        ({"json": _posting(title="")}, "without a title"),
    ],
)
def test_an_answer_that_is_not_an_open_posting_fails(httpx_mock, answer, reason) -> None:
    httpx_mock.add_response(url=DETAIL, **answer)

    with pytest.raises(DetailFetchError, match=reason) as excinfo:
        MyCareersFutureScraper("mycareersfuture").get_details(_job())

    assert excinfo.value.status_code == 200


def test_a_job_without_a_posting_id_sends_nothing(httpx_mock) -> None:
    job = _job(ats_id=None).model_copy(update={"url": "https://www.mycareersfuture.gov.sg/search"})

    with pytest.raises(DetailFetchError, match="no posting id"):
        MyCareersFutureScraper("mycareersfuture").get_details(job)

    assert httpx_mock.get_requests() == []


def test_a_description_is_read_only_when_the_job_has_none(httpx_mock) -> None:
    scraper = MyCareersFutureScraper("mycareersfuture")
    assert scraper.get_description(_job(description="Known.")) == "Known."
    assert httpx_mock.get_requests() == []

    httpx_mock.add_response(url=DETAIL, json=_posting())
    assert scraper.get_description(_job()) == "Delivery of goods to customers."


def test_a_closed_posting_has_no_description(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL, json=_posting("Closed"))

    assert MyCareersFutureScraper("mycareersfuture").get_description(_job()) is None
