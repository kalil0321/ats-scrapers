"""Built In ``get_details``: one read of a job's page. A removed job's page
still answers 200 with its posting, under a removal notice; its markup here is
the one recorded on 2026-12-15."""

from __future__ import annotations

import json
import sys
import types
from datetime import UTC, datetime
from importlib.machinery import ModuleSpec

import httpx
import pytest

from ats_scrapers.exceptions import DetailFetchError, PostingClosedError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers import BuiltInScraper

URL = "https://builtin.com/job/planner-scheduler/11"
_POSTING = {
    "@type": "JobPosting",
    "title": "Planner Scheduler",
    "description": "<p>The planner <b>builds</b> schedules.</p>",
    "datePosted": "2026-10-16",
    "employmentType": "FULL_TIME",
    "hiringOrganization": {"@type": "Organization", "name": "Flex"},
    "jobLocation": {
        "@type": "Place",
        "address": {"addressLocality": "Milpitas", "addressRegion": "California", "addressCountry": "USA"},
    },
}
_NOTICE = (
    '<div class="mb-sm">\n'
    '<i class="fa-light text-lava fa-exclamation-circle me-sm fs-sm" aria-hidden="true" '
    'title="Sorry, this job was removed"></i>\n'
    '<span class="font-barlow text-lava fs-md fw-regular">Sorry, this job was removed at '
    "02:00 a.m. (UTC) on Tuesday, Dec 08, 2026</span>\n</div>"
)


@pytest.fixture(autouse=True)
def _no_rest(monkeypatch: pytest.MonkeyPatch) -> None:
    import ats_scrapers.scrapers.builtin as bi

    monkeypatch.setattr(bi, "ROUTE_REST", 0.0)


def _page(posting: dict | None = _POSTING, notice: str = "") -> str:
    data = "" if posting is None else (
        '<script type="application/ld&#x2B;json">'
        f'{json.dumps({"@context": "https://schema.org", "@graph": [posting]})}</script>'
    )
    return f"<html><head>{data}</head><body><h1>Planner Scheduler</h1>{notice}</body></html>"


def _job() -> Job:
    return Job(
        url=URL, title="Planner Scheduler", company="Unknown", ats_type=ATSType.BUILTIN,
        ats_id="11", description="A summary Built In wrote.",
    )


def test_a_live_job_is_returned_with_its_posting(httpx_mock) -> None:
    httpx_mock.add_response(url=URL, text=_page())
    job = _job()
    before = job.model_copy(deep=True)

    read = BuiltInScraper("any").get_details(job)

    assert read.description == "<p>The planner <b>builds</b> schedules.</p>"
    assert read.company == "Flex"
    assert read.posted_at == datetime(2026, 10, 16, tzinfo=UTC)
    assert read.employment_type == "FULL_TIME"
    assert read.location == "Milpitas, California, USA"
    assert (str(read.url), read.ats_id, read.global_id) == (URL, "11", job.global_id)
    assert job == before
    assert len(httpx_mock.get_requests()) == 1


def test_a_removed_job_is_a_closed_posting(httpx_mock) -> None:
    httpx_mock.add_response(url=URL, text=_page(notice=_NOTICE))

    with pytest.raises(PostingClosedError, match=r"removed at 02:00 a\.m\. \(UTC\) on Tuesday, Dec 08, 2026"):
        BuiltInScraper("any").get_details(_job())


def test_a_posting_that_mentions_removal_is_live(httpx_mock) -> None:
    posting = {**_POSTING, "description": "<span>Sorry, this job was removed from the old site.</span>"}
    httpx_mock.add_response(url=URL, text=_page(posting))

    assert BuiltInScraper("any").get_details(_job()).description is not None


def test_a_404_is_a_failure_not_a_closed_posting(httpx_mock) -> None:
    """A live job asked for under another slug answers the same 404."""
    httpx_mock.add_response(url=URL, status_code=404, text="<title>404. Page Not Found. | Built In</title>")

    with pytest.raises(DetailFetchError) as caught:
        BuiltInScraper("any").get_details(_job())

    assert caught.type is DetailFetchError
    assert caught.value.status_code == 404
    assert "Page Not Found" in (caught.value.body or "")


def test_a_rate_limited_page_is_not_read_again(httpx_mock, monkeypatch) -> None:
    import ats_scrapers.scrapers.builtin as bi

    monkeypatch.setattr(bi, "ROUTE_REST", 15.0)
    httpx_mock.add_response(url=URL, status_code=429, text="Too many requests")
    scraper = BuiltInScraper("any")

    with pytest.raises(DetailFetchError) as caught:
        scraper.get_details(_job())

    assert (caught.value.status_code, caught.value.body) == (429, "Too many requests")
    assert len(httpx_mock.get_requests()) == 1
    assert scraper._resting_until[0] > 0  # the next job page waits for the route


def test_a_page_without_the_posting_is_a_failure(httpx_mock) -> None:
    httpx_mock.add_response(url=URL, text=_page(None))

    with pytest.raises(DetailFetchError, match="without the posting") as caught:
        BuiltInScraper("any").get_details(_job())

    assert caught.value.status_code == 200


def test_a_transport_error_has_no_status(httpx_mock) -> None:
    httpx_mock.add_exception(httpx.ConnectError("refused"), url=URL)

    with pytest.raises(DetailFetchError) as caught:
        BuiltInScraper("any").get_details(_job())

    assert caught.value.status_code is None
    assert isinstance(caught.value.__cause__, httpx.ConnectError)


def test_an_async_only_transport_is_a_failure_without_status() -> None:
    class AsyncOnly(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(200)

    scraper = BuiltInScraper("any")
    scraper.transport = AsyncOnly()

    with pytest.raises(DetailFetchError, match="BaseTransport") as caught:
        scraper.get_details(_job())

    assert caught.value.status_code is None


def _httpcloak(monkeypatch: pytest.MonkeyPatch, status: int, page: str) -> list[str]:
    """Stand in for httpcloak: every page answers ``status`` and ``page``. The
    pages asked for are recorded."""
    sent: list[str] = []

    class Session:
        def __init__(self, timeout: int, proxy: str | None = None) -> None:
            pass

        def get(self, url: str) -> object:
            sent.append(url)
            return types.SimpleNamespace(status_code=status, content=page.encode())

        def close(self) -> None:
            pass

    stub = types.ModuleType("httpcloak")
    stub.__spec__ = ModuleSpec("httpcloak", loader=None)
    stub.Session = Session  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "httpcloak", stub)
    return sent


def test_an_answer_through_httpcloak_keeps_its_body(monkeypatch) -> None:
    sent = _httpcloak(monkeypatch, 404, "<title>404. Page Not Found.</title>")
    scraper = BuiltInScraper("any")
    scraper._use_httpcloak = True

    with pytest.raises(DetailFetchError) as caught:
        scraper.get_details(_job())

    assert caught.value.status_code == 404
    assert "Page Not Found" in (caught.value.body or "")
    assert sent == [URL]


def test_a_403_through_httpx_is_not_sent_again_through_httpcloak(httpx_mock, monkeypatch) -> None:
    import ats_scrapers.scrapers.builtin as bi

    monkeypatch.setattr(bi, "ROUTE_REST", 15.0)
    sent = _httpcloak(monkeypatch, 200, _page())
    httpx_mock.add_response(url=URL, status_code=403, text="Just a moment...")
    scraper = BuiltInScraper("any")

    with pytest.raises(DetailFetchError) as caught:
        scraper.get_details(_job())

    assert (caught.value.status_code, caught.value.body) == (403, "Just a moment...")
    assert sent == []
    assert len(httpx_mock.get_requests()) == 1
    assert scraper._resting_until[0] > 0
    scraper._resting_until[0] = 0.0
    assert scraper.get_details(_job()).company == "Flex"  # the next read goes through httpcloak
    assert sent == [URL]


def test_a_description_read_refused_through_httpx_goes_through_httpcloak_at_once(
    httpx_mock, monkeypatch,
) -> None:
    sent = _httpcloak(monkeypatch, 200, _page())
    httpx_mock.add_response(url=URL, status_code=403, text="Just a moment...")
    job = _job().model_copy(update={"description": None})

    assert BuiltInScraper("any").get_description(job) == "<p>The planner <b>builds</b> schedules.</p>"
    assert sent == [URL]
