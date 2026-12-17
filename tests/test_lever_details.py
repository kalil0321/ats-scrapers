"""Tests for ``LeverScraper.get_details`` and ``get_description``.

``live_posting.json`` (trimmed) and ``closed_posting.json`` were recorded
from api.lever.co on 2026-12-02. The closed answer is for an unknown id on a
live board; real postings of boards since taken down answered the same.
``unavailable_503.html`` is synthesized, and so are the board page answers.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from pytest_httpx import HTTPXMock

from ats_scrapers.exceptions import DetailFetchError, PostingClosedError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers import LeverScraper

FIXTURES = Path(__file__).parent / "fixtures" / "lever_details"
LIVE_ID = "2a55d6c9-c564-443a-be3e-a3851db5a93b"
CLOSED_ID = "00000000-0000-4000-8000-000000000000"
DETAIL = "https://api.lever.co/v0/postings/spotify/{}"
EU_DETAIL = "https://api.eu.lever.co/v0/postings/spotify/{}"
BOARD = "https://jobs.lever.co/spotify"
EU_BOARD = "https://jobs.eu.lever.co/spotify"
LISTING = "https://api.lever.co/v0/postings/spotify?mode=json"
UUID = "0190b3a0-1c2d-7e3f-8a4b-5c6d7e8f9a0b"


def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _live_item() -> dict[str, Any]:
    item: dict[str, Any] = json.loads(_fixture("live_posting.json"))
    return item


def _job(
    ats_id: str = LIVE_ID, *, host: str = "jobs.lever.co", description: str | None = None
) -> Job:
    """A job as the caller builds it: no raw, no description."""
    return Job(
        url=f"https://{host}/spotify/{ats_id}",
        title="Account Executive - Commercial, Spotify Technology",
        company="spotify",
        ats_type=ATSType.LEVER,
        ats_id=ats_id,
        location="New York, NY",
        description=description,
        uuid=UUID,
    )


def test_live_posting_is_read_as_the_listing_reads_it(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL.format(LIVE_ID), json=_live_item())
    httpx_mock.add_response(method="HEAD", url=BOARD, is_reusable=True)
    httpx_mock.add_response(url=LISTING, json=[_live_item()])
    job = _job()
    before = job.model_dump()

    result = LeverScraper("spotify").get_details(job)
    listed = LeverScraper("spotify").fetch()[0]

    assert job.model_dump() == before
    assert result is not job
    assert result.model_dump(exclude={"fetched_at", "uuid"}) == listed.model_dump(
        exclude={"fetched_at", "uuid"}
    )
    assert result.uuid == UUID
    assert result.title == "Account Executive - Commercial, Spotify Technology"
    assert result.location == "New York, NY"
    assert result.country_iso == "US"
    assert result.workplace_type == "hybrid"
    assert result.department == "Operations and Business Support"
    assert result.team == "Platform"
    assert result.commitment == "Permanent"
    assert str(result.apply_url).endswith(f"{LIVE_ID}/apply")
    assert result.posted_at == datetime(2026, 10, 23, 15, 0, 40, 768000, tzinfo=UTC)
    assert result.description is not None
    assert "<h3>What You'll Do</h3>" in result.description
    assert result.raw is not None
    assert result.raw["categories"]["team"] == "Platform"


def test_adding_the_salary_period_keeps_the_stored_summary(httpx_mock: HTTPXMock) -> None:
    item = _live_item()
    item["salaryRange"] = {"min": 87069, "max": 124385, "currency": "USD", "interval": "1-year"}
    httpx_mock.add_response(url=DETAIL.format(LIVE_ID), json=item)
    httpx_mock.add_response(method="HEAD", url=BOARD)
    job = _job()
    job.salary_min, job.salary_max = 87069, 124385
    job.salary_currency = "USD"
    job.salary_summary = "$87,069-$124,385 plus equity"

    result = LeverScraper("spotify").get_details(job)

    assert result.salary_period == "YEAR"
    assert result.salary_summary == job.salary_summary


def test_eu_posting_is_read_in_the_eu_region_from_its_url(httpx_mock) -> None:
    item = {**_live_item(), "hostedUrl": f"https://jobs.eu.lever.co/spotify/{LIVE_ID}"}
    httpx_mock.add_response(url=EU_DETAIL.format(LIVE_ID), json=item)
    httpx_mock.add_response(method="HEAD", url=EU_BOARD)

    result = LeverScraper("spotify").get_details(_job(host="jobs.eu.lever.co"))

    assert str(result.url) == f"https://jobs.eu.lever.co/spotify/{LIVE_ID}"
    assert [str(request.url) for request in httpx_mock.get_requests()] == [
        EU_DETAIL.format(LIVE_ID),
        EU_BOARD,
    ]


def test_closed_posting_is_a_404_without_a_page_check(httpx_mock) -> None:
    httpx_mock.add_response(
        url=DETAIL.format(CLOSED_ID), status_code=404, text=_fixture("closed_posting.json")
    )

    with pytest.raises(DetailFetchError) as caught:
        LeverScraper("spotify").get_details(_job(CLOSED_ID))

    assert caught.value.status_code == 404
    assert caught.value.url == DETAIL.format(CLOSED_ID)
    assert caught.value.body is not None
    assert "Document not found" in caught.value.body
    assert "404 Document not found" in str(caught.value)
    assert len(httpx_mock.get_requests()) == 1


def test_posting_of_a_closed_board_page_is_closed(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL.format(LIVE_ID), json=_live_item())
    httpx_mock.add_response(method="HEAD", url=BOARD, status_code=404)

    with pytest.raises(PostingClosedError, match="board page is closed"):
        LeverScraper("spotify").get_details(_job())


def test_unreadable_board_page_is_not_a_guess(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL.format(LIVE_ID), json=_live_item())
    httpx_mock.add_response(method="HEAD", url=BOARD, status_code=429)

    with pytest.raises(DetailFetchError) as caught:
        LeverScraper("spotify").get_details(_job())

    assert caught.value.status_code == 429
    assert caught.value.url == BOARD


def test_unavailable_api_carries_status_and_body(httpx_mock) -> None:
    httpx_mock.add_response(
        url=DETAIL.format(LIVE_ID), status_code=503, text=_fixture("unavailable_503.html")
    )

    with pytest.raises(DetailFetchError) as caught:
        LeverScraper("spotify").get_details(_job())

    assert caught.value.status_code == 503
    assert caught.value.body is not None
    assert "503 Service Unavailable" in caught.value.body
    assert len(httpx_mock.get_requests()) == 1


def test_transport_failure_has_no_status(httpx_mock) -> None:
    httpx_mock.add_exception(httpx.ConnectError("refused"), url=DETAIL.format(LIVE_ID))

    with pytest.raises(DetailFetchError) as caught:
        LeverScraper("spotify").get_details(_job())

    assert caught.value.status_code is None
    assert isinstance(caught.value.__cause__, httpx.ConnectError)


def test_unexpected_payload_is_not_a_posting(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL.format(LIVE_ID), json={"ok": False})

    with pytest.raises(DetailFetchError) as caught:
        LeverScraper("spotify").get_details(_job())

    assert caught.value.status_code == 200
    assert "does not name the posting" in str(caught.value)


def test_get_description_keeps_a_listed_description(httpx_mock) -> None:
    job = _job(description="Listed.")

    assert LeverScraper("spotify").get_description(job) == "Listed."
    assert httpx_mock.get_requests() == []


def test_get_description_reads_a_missing_description(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL.format(LIVE_ID), json=_live_item())
    job = _job()

    description = LeverScraper("spotify").get_description(job)

    assert description is not None
    assert "<h3>Who You Are</h3>" in description
    assert job.description is None
    assert len(httpx_mock.get_requests()) == 1


def test_get_description_of_a_closed_posting_is_none(httpx_mock) -> None:
    httpx_mock.add_response(
        url=DETAIL.format(CLOSED_ID), status_code=404, text=_fixture("closed_posting.json")
    )

    assert LeverScraper("spotify").get_description(_job(CLOSED_ID)) is None


@pytest.mark.parametrize(
    "change",
    [
        {"id": "00000000-0000-4000-8000-000000000001"},
        {"text": " "},
        {"categories": "Engineering"},
        {"salaryRange": [1, 2]},
    ],
)
def test_a_partial_or_malformed_posting_is_not_live(httpx_mock, change) -> None:
    httpx_mock.add_response(url=DETAIL.format(LIVE_ID), json={**_live_item(), **change})

    with pytest.raises(DetailFetchError) as caught:
        LeverScraper("spotify").get_details(_job())

    assert caught.value.status_code == 200
    assert caught.value.body is not None


def test_an_async_only_transport_is_left_to_its_loop(httpx_mock) -> None:
    class AsyncOnly(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            raise AssertionError("a synchronous detail read must not drive it")

    httpx_mock.add_response(url=DETAIL.format(LIVE_ID), json=_live_item())
    httpx_mock.add_response(url=BOARD, method="HEAD")
    scraper = LeverScraper("spotify")
    scraper.transport = AsyncOnly()

    assert scraper.get_details(_job()).ats_id == LIVE_ID


def test_a_not_modified_answer_keeps_its_status_and_body(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL.format(LIVE_ID), status_code=304, text="not modified")

    with pytest.raises(DetailFetchError) as caught:
        LeverScraper("spotify").get_details(_job())

    assert caught.value.status_code == 304
    assert caught.value.body == "not modified"
