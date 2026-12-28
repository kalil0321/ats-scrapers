"""Tests for ``JoinComScraper.get_details`` and ``get_description``.

Fixtures are real job pages recorded on 15 Dec 2026, trimmed to the parts
read: a live posting (JobPosting and page data, ``status: ONLINE``) and an
archived one (410, ``status: ARCHIVED``). A posting taken offline answers
the same 410 page with ``status: OFFLINE``.
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from ats_scrapers.exceptions import DetailFetchError, PostingClosedError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers import JoinComScraper

FIXTURES = Path(__file__).parent / "fixtures" / "join_com_details"
LIVE_ID = "17011235"
LIVE = "https://join.com/companies/gloorlang/17011235-global-gxp-qms-training-management"
CLOSED_ID = "16278329"
CLOSED = "https://join.com/companies/gloorlang/17003626-fachkraft-pharma-produktion-und-herstellung"
UUID = "0190b3a0-1c2d-7e3f-8a4b-5c6d7e8f9a0b"


def _page(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _listed(url: str) -> str:
    """The address the listing gives a job, which join.com redirects."""
    return url.replace("/gloorlang/", "/gloorlang/jobs/")


def _job(url: str = LIVE, ats_id: str = LIVE_ID, *, description: str | None = None) -> Job:
    """A job as the listing gives it, without the detail pass."""
    return Job(
        url=_listed(url),
        title="Listed title",
        company="gloorlang",
        ats_type=ATSType.JOIN_COM,
        ats_id=ats_id,
        location="Basel, Switzerland",
        workplace_type="onsite",
        commitment="Employee",
        description=description,
        uuid=UUID,
    )


def test_live_posting_is_read_from_its_page(httpx_mock) -> None:
    httpx_mock.add_response(url=LIVE, text=_page("live.html"))
    job = _job()
    before = job.model_dump()

    result = JoinComScraper("gloorlang").get_details(job)

    assert job.model_dump() == before
    assert result is not job
    assert result.title == "Global GxP QMS – Training Management"
    assert result.description is not None
    assert result.description.startswith("## 12-month assignment | Basel region | Global Quality")
    assert "<" not in result.description
    assert result.employment_type == "FULL_TIME"
    assert result.fetched_at is not None
    # The listing's English names stay: the page gives them in the posting's language.
    assert result.location == "Basel, Switzerland"
    assert result.commitment == "Employee"
    assert result.uuid == UUID
    # The listing's address is asked for in the form join.com redirects it to.
    assert [str(r.url) for r in httpx_mock.get_requests()] == [LIVE]


def test_archived_posting_is_closed(httpx_mock) -> None:
    httpx_mock.add_response(url=CLOSED, status_code=410, text=_page("closed_410.html"))

    with pytest.raises(PostingClosedError, match="ARCHIVED"):
        JoinComScraper("gloorlang").get_details(_job(CLOSED, CLOSED_ID))

    assert len(httpx_mock.get_requests()) == 1


def test_offline_posting_is_closed(httpx_mock) -> None:
    page = _page("closed_410.html").replace('"status": "ARCHIVED"', '"status": "OFFLINE"')
    httpx_mock.add_response(url=CLOSED, status_code=410, text=page)

    with pytest.raises(PostingClosedError, match="OFFLINE"):
        JoinComScraper("gloorlang").get_details(_job(CLOSED, CLOSED_ID))


def test_an_older_address_redirects_to_the_latest_one(httpx_mock) -> None:
    older = "https://join.com/companies/gloorlang/16278329-fachkraft-pharma"
    httpx_mock.add_response(url=older, status_code=301, headers={"Location": CLOSED})
    httpx_mock.add_response(url=CLOSED, status_code=410, text=_page("closed_410.html"))

    with pytest.raises(PostingClosedError):
        JoinComScraper("gloorlang").get_details(_job(older, CLOSED_ID))


def test_page_of_another_job_is_not_this_posting(httpx_mock) -> None:
    httpx_mock.add_response(url=CLOSED, status_code=410, text=_page("closed_410.html"))

    with pytest.raises(DetailFetchError) as caught:
        JoinComScraper("gloorlang").get_details(_job(CLOSED, "16278330"))

    assert caught.value.status_code == 410
    assert "without this posting" in str(caught.value)


def test_410_with_a_live_status_is_not_a_closure(httpx_mock) -> None:
    page = _page("closed_410.html").replace('"status": "ARCHIVED"', '"status": "ONLINE"')
    httpx_mock.add_response(url=CLOSED, status_code=410, text=page)

    with pytest.raises(DetailFetchError) as caught:
        JoinComScraper("gloorlang").get_details(_job(CLOSED, CLOSED_ID))

    assert caught.value.status_code == 410
    assert "'ONLINE'" in str(caught.value)


def test_unknown_status_is_not_live(httpx_mock) -> None:
    page = _page("live.html").replace('"status": "ONLINE"', '"status": "PAUSED"')
    httpx_mock.add_response(url=LIVE, text=page)

    with pytest.raises(DetailFetchError, match="PAUSED"):
        JoinComScraper("gloorlang").get_details(_job())


def test_page_without_page_data_is_not_live(httpx_mock) -> None:
    httpx_mock.add_response(url=LIVE, text="<html><body>Moved</body></html>")

    with pytest.raises(DetailFetchError) as caught:
        JoinComScraper("gloorlang").get_details(_job())

    assert caught.value.status_code == 200


def test_throttled_read_carries_status_and_body(httpx_mock) -> None:
    httpx_mock.add_response(url=LIVE, status_code=429, text="Too Many Requests")

    with pytest.raises(DetailFetchError) as caught:
        JoinComScraper("gloorlang").get_details(_job())

    assert caught.value.status_code == 429
    assert caught.value.body == "Too Many Requests"
    assert len(httpx_mock.get_requests()) == 1


def test_transport_failure_has_no_status(httpx_mock) -> None:
    httpx_mock.add_exception(httpx.ConnectTimeout("timed out"), url=LIVE)

    with pytest.raises(DetailFetchError) as caught:
        JoinComScraper("gloorlang").get_details(_job())

    assert caught.value.status_code is None
    assert isinstance(caught.value.__cause__, httpx.ConnectTimeout)


def test_job_without_numeric_id_sends_nothing(httpx_mock) -> None:
    with pytest.raises(DetailFetchError) as caught:
        JoinComScraper("gloorlang").get_details(_job(ats_id="abc"))

    assert caught.value.status_code is None
    assert httpx_mock.get_requests() == []


def test_get_description_keeps_a_listed_description(httpx_mock) -> None:
    assert JoinComScraper("gloorlang").get_description(_job(description="Listed.")) == "Listed."
    assert httpx_mock.get_requests() == []


def test_get_description_reads_the_page_and_keeps_its_type(httpx_mock) -> None:
    httpx_mock.add_response(url=LIVE, text=_page("live.html"))
    job = _job()

    description = JoinComScraper("gloorlang").get_description(job)

    assert description is not None
    assert description.startswith("## 12-month assignment")
    assert job.employment_type == "FULL_TIME"
    assert job.description is None


def test_get_description_of_an_archived_posting_is_none(httpx_mock) -> None:
    httpx_mock.add_response(url=CLOSED, status_code=410, text=_page("closed_410.html"))

    assert JoinComScraper("gloorlang").get_description(_job(CLOSED, CLOSED_ID)) is None
