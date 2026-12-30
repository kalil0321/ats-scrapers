"""Tests for ``GreenhouseScraper.get_details`` and ``get_description``.

``live_job.json`` (trimmed) and ``closed_job.json`` were recorded from
boards-api.greenhouse.io on 2026-12-02; the closed id was a real Anthropic
posting. ``throttled_429.txt`` is synthesized: a 429 could not be provoked.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from ats_scrapers.exceptions import DetailFetchError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers import GreenhouseScraper

FIXTURES = Path(__file__).parent / "fixtures" / "greenhouse_details"
LIVE_ID = "4017544008"
CLOSED_ID = "4961070008"
DETAIL = "https://boards-api.greenhouse.io/v1/boards/anthropic/jobs/{}?pay_transparency=true"
LISTING = "https://boards-api.greenhouse.io/v1/boards/anthropic/jobs?content=true&pay_transparency=true"
UUID = "0190b3a0-1c2d-7e3f-8a4b-5c6d7e8f9a0b"


def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _live_item() -> dict[str, Any]:
    item: dict[str, Any] = json.loads(_fixture("live_job.json"))
    return item


def _job(ats_id: str = LIVE_ID, *, description: str | None = None) -> Job:
    """A job as the caller builds it: no raw, no description."""
    return Job(
        url=f"https://job-boards.greenhouse.io/anthropic/jobs/{ats_id}",
        title="Staff+ Research Scientist, Multi-Agent",
        company="Anthropic",
        ats_type=ATSType.GREENHOUSE,
        ats_id=ats_id,
        location="San Francisco, CA",
        description=description,
        uuid=UUID,
    )


def test_live_posting_is_read_as_the_listing_reads_it(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL.format(LIVE_ID), json=_live_item())
    httpx_mock.add_response(url=LISTING, json={"jobs": [_live_item()]})
    job = _job()
    before = job.model_dump()

    result = GreenhouseScraper("anthropic").get_details(job)
    listed = GreenhouseScraper("anthropic", company_name="Anthropic").fetch()[0]

    assert job.model_dump() == before
    assert result is not job
    assert result.model_dump(exclude={"fetched_at", "uuid"}) == listed.model_dump(
        exclude={"fetched_at", "uuid"}
    )
    assert result.uuid == UUID
    assert result.company == "Anthropic"
    assert result.title == "Staff+ Research Scientist, Multi-Agent"
    assert result.location == "San Francisco, CA | New York City, NY | Seattle, WA"
    assert result.department == "AI Research & Engineering"
    assert result.requisition_id == "1135"
    assert result.description is not None
    assert result.description.startswith('<div class="content-intro"><h2>')
    assert result.posted_at == datetime(2024, 4, 22, 16, 52, 37, tzinfo=UTC)
    assert result.source_updated_at == datetime(2026, 12, 1, 18, 29, 50, tzinfo=UTC)
    assert result.raw is not None
    assert result.raw["internal_job_id"] == 4011709008
    assert result.raw["offices"] == ["New York City, NY", "San Francisco, CA", "Seattle, WA"]
    assert result.raw["metadata"][0]["value"] == "Hybrid (Travel-Required)"


def test_given_company_name_wins_over_the_posting(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL.format(LIVE_ID), json=_live_item())

    result = GreenhouseScraper("anthropic", company_name="Anthropic PBC").get_details(_job())

    assert result.company == "Anthropic PBC"


def test_closed_posting_is_a_404(httpx_mock) -> None:
    httpx_mock.add_response(
        url=DETAIL.format(CLOSED_ID), status_code=404, text=_fixture("closed_job.json")
    )

    with pytest.raises(DetailFetchError) as caught:
        GreenhouseScraper("anthropic").get_details(_job(CLOSED_ID))

    assert caught.value.status_code == 404
    assert caught.value.url == DETAIL.format(CLOSED_ID)
    assert caught.value.body is not None
    assert "Job not found" in caught.value.body
    assert "404 Job not found" in str(caught.value)


def test_throttled_read_carries_status_and_body(httpx_mock) -> None:
    httpx_mock.add_response(
        url=DETAIL.format(LIVE_ID), status_code=429, text=_fixture("throttled_429.txt")
    )

    with pytest.raises(DetailFetchError) as caught:
        GreenhouseScraper("anthropic").get_details(_job())

    assert caught.value.status_code == 429
    assert caught.value.body == "Too Many Requests\n"
    assert len(httpx_mock.get_requests()) == 1


def test_transport_failure_has_no_status(httpx_mock) -> None:
    httpx_mock.add_exception(httpx.ConnectTimeout("timed out"), url=DETAIL.format(LIVE_ID))

    with pytest.raises(DetailFetchError) as caught:
        GreenhouseScraper("anthropic").get_details(_job())

    assert caught.value.status_code is None
    assert isinstance(caught.value.__cause__, httpx.ConnectTimeout)


def test_html_answer_is_not_a_posting(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL.format(LIVE_ID), text="<html></html>")

    with pytest.raises(DetailFetchError) as caught:
        GreenhouseScraper("anthropic").get_details(_job())

    assert caught.value.status_code == 200
    assert "non-JSON" in str(caught.value)


def test_job_without_numeric_id_sends_nothing(httpx_mock) -> None:
    with pytest.raises(DetailFetchError) as caught:
        GreenhouseScraper("anthropic").get_details(_job("abc"))

    assert caught.value.status_code is None
    assert httpx_mock.get_requests() == []


def test_get_description_keeps_a_listed_description(httpx_mock) -> None:
    job = _job(description="Listed.")

    assert GreenhouseScraper("anthropic").get_description(job) == "Listed."
    assert httpx_mock.get_requests() == []


def test_get_description_reads_a_missing_description(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL.format(LIVE_ID), json=_live_item())
    job = _job()

    description = GreenhouseScraper("anthropic").get_description(job)

    assert description is not None
    assert description.startswith('<div class="content-intro">')
    assert job.description is None


def test_get_description_of_a_closed_posting_is_none(httpx_mock) -> None:
    httpx_mock.add_response(
        url=DETAIL.format(CLOSED_ID), status_code=404, text=_fixture("closed_job.json")
    )

    assert GreenhouseScraper("anthropic").get_description(_job(CLOSED_ID)) is None


@pytest.mark.parametrize(
    "change",
    [{"id": 999}, {"id": None}, {"title": " "}, {"departments": 7}],
)
def test_a_partial_or_malformed_posting_is_not_live(httpx_mock, change) -> None:
    httpx_mock.add_response(url=DETAIL.format(LIVE_ID), json={**_live_item(), **change})

    with pytest.raises(DetailFetchError) as caught:
        GreenhouseScraper("anthropic").get_details(_job())

    assert caught.value.status_code == 200
    assert caught.value.body is not None


def test_an_async_only_transport_is_left_to_its_loop(httpx_mock) -> None:
    class AsyncOnly(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            raise AssertionError("a synchronous detail read must not drive it")

    httpx_mock.add_response(url=DETAIL.format(LIVE_ID), json=_live_item())
    scraper = GreenhouseScraper("anthropic")
    scraper.transport = AsyncOnly()

    assert scraper.get_details(_job()).ats_id == LIVE_ID


def test_a_not_modified_answer_keeps_its_status_and_body(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL.format(LIVE_ID), status_code=304, text="not modified")

    with pytest.raises(DetailFetchError) as caught:
        GreenhouseScraper("anthropic").get_details(_job())

    assert caught.value.status_code == 304
    assert caught.value.body == "not modified"


def test_description_uses_the_configured_proxy_after_a_listing_route_change(httpx_mock) -> None:
    original = "http://original.test:8080"
    fallback = "http://fallback.test:8080"
    scraper = GreenhouseScraper("anthropic", proxy=original)
    scraper.retry_routes = [fallback]
    assert scraper.shared_routes().move_on(0, LISTING, "429")
    assert scraper.shared_routes().current() == (1, fallback)
    httpx_mock.add_response(
        url=DETAIL.format(LIVE_ID), proxy_url=f"{original}/", status_code=429,
        text=_fixture("throttled_429.txt"), is_optional=True,
    )
    httpx_mock.add_response(
        url=DETAIL.format(LIVE_ID), proxy_url=f"{fallback}/", json=_live_item(), is_optional=True,
    )

    assert scraper.get_description(_job()) is None
    assert len(httpx_mock.get_requests()) == 1
    assert len(httpx_mock.get_requests(proxy_url=f"{original}/")) == 1
