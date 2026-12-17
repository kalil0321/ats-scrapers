"""Breezy position pages from a2h.breezy.hr recorded on 17 Dec 2026.
Fixtures retain the canonical URL, position id and either the closure
notice or a shortened description with its JobPosting.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from ats_scrapers.exceptions import DetailFetchError, PostingClosedError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers import BreezyScraper

FIXTURES = Path(__file__).parent / "fixtures" / "breezy_details"
BOARD = "https://a2h.breezy.hr"
LIVE = f"{BOARD}/p/8bec5c6351a7-civil-designer"
CLOSED = f"{BOARD}/p/1fea0ec5f71a-senior-structural-engineer"
UUID = "0190b3a0-1c2d-7e3f-8a4b-5c6d7e8f9a0b"


def _page(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _job(url: str = LIVE, **fields: object) -> Job:
    return Job(
        url=url,
        title="Listed title",
        company="A2H",
        ats_type=ATSType.BREEZY,
        uuid=UUID,
        department="Civil",
        location="Memphis, TN",
        **{"ats_id": url.rsplit("/", 1)[1].split("-")[0], **fields},
    )


def test_live_posting_returns_a_filled_copy(httpx_mock) -> None:
    httpx_mock.add_response(url=LIVE, text=_page("live.html"))
    job = _job(description="Listed.", fetched_at=datetime(2026, 1, 1, tzinfo=UTC))
    before = job.model_dump()

    read = BreezyScraper("a2h", include_descriptions=False).get_details(job)

    assert job.model_dump() == before
    assert read is not job
    assert read.ats_id == job.ats_id
    assert read.url == job.url
    assert read.uuid == UUID
    assert read.title == "Civil Designer"
    assert read.description.startswith("A2H is currently seeking a Civil Designer in our Memphis, TN office")
    assert read.location == "Memphis, TN, US"
    assert read.country_iso == "US"
    assert read.employment_type == "FULL_TIME"
    assert read.posted_at == datetime(2026, 5, 21, tzinfo=UTC)
    assert read.department == "Civil"
    assert read.fetched_at > job.fetched_at
    [request] = httpx_mock.get_requests()
    assert request.headers["User-Agent"] == "Mozilla/5.0"


def test_a_changed_title_slug_still_names_the_position(httpx_mock) -> None:
    url = f"{BOARD}/p/8bec5c6351a7-designer"
    httpx_mock.add_response(url=url, text=_page("live.html"))

    read = BreezyScraper("a2h").get_details(_job(url))

    assert read.title == "Civil Designer"


def test_jobposting_description_is_read_without_visible_text(httpx_mock) -> None:
    page = _page("live.html").partition('<div class="description">')[0]
    httpx_mock.add_response(url=LIVE, text=page)

    read = BreezyScraper("a2h").get_details(_job())

    assert read.description.startswith("A2H is currently seeking a Civil Designer")


def test_position_closed_notice_on_its_own_404_is_closed(httpx_mock) -> None:
    httpx_mock.add_response(url=CLOSED, status_code=404, text=_page("closed_404.html"))

    with pytest.raises(PostingClosedError, match="1fea0ec5f71a"):
        BreezyScraper("a2h").get_details(_job(CLOSED, description="Listed."))

    assert len(httpx_mock.get_requests()) == 1


def test_get_description_of_a_closed_position_is_none(httpx_mock) -> None:
    httpx_mock.add_response(url=CLOSED, status_code=404, text=_page("closed_404.html"))
    assert BreezyScraper("a2h").get_description(_job(CLOSED)) is None


@pytest.mark.parametrize(
    "body",
    [
        "<h1>Page not found</h1>",
        _page("closed_404.html").replace("Position Closed", "Not Found"),
        _page("closed_404.html").replace('positionId="1fea0ec5f71a"', 'positionId="other"'),
        _page("closed_404.html").replace("a2h.breezy.hr", "other.breezy.hr"),
        _page("closed_404.html").replace("/p/1fea0ec5f71a-", "/p/other-"),
        _page("closed_404.html") + _page("live.html"),
    ],
)
def test_ambiguous_404_is_a_failed_read(httpx_mock, body: str) -> None:
    httpx_mock.add_response(url=CLOSED, status_code=404, text=body)

    with pytest.raises(DetailFetchError) as caught:
        BreezyScraper("a2h").get_details(_job(CLOSED))

    assert caught.value.status_code == 404
    assert caught.value.url == CLOSED
    assert caught.value.body == body


@pytest.mark.parametrize(
    "body",
    [
        "<html>Just a moment...</html>",
        '<div class="description">Access denied</div>',
        _page("live.html").replace('positionId="8bec5c6351a7"', 'positionId="other"'),
        _page("live.html").replace('"value": "8bec5c6351a7"', '"value": "other"'),
        _page("live.html").replace('"title": "Civil Designer"', '"title": null'),
        _page("closed_404.html"),
    ],
)
def test_unexpected_page_is_a_failed_read(httpx_mock, body: str) -> None:
    httpx_mock.add_response(url=LIVE, text=body)

    with pytest.raises(DetailFetchError) as caught:
        BreezyScraper("a2h").get_details(_job(description="Listed."))

    assert caught.value.status_code == 200
    assert caught.value.body == body


@pytest.mark.parametrize("location", ["/", "https://breezy.hr/", f"{LIVE}-new-title"])
def test_redirect_is_a_failed_read(httpx_mock, location: str) -> None:
    httpx_mock.add_response(url=LIVE, status_code=302, headers={"Location": location})

    with pytest.raises(DetailFetchError) as caught:
        BreezyScraper("a2h").get_details(_job())

    assert caught.value.status_code == 302
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.parametrize("status", [200, 403, 410, 429, 503])
def test_notice_without_404_is_a_failed_read_sent_once(httpx_mock, status: int) -> None:
    httpx_mock.add_response(url=CLOSED, status_code=status, text=_page("closed_404.html"))
    scraper = BreezyScraper("a2h")
    scraper.retry_routes = ["http://other.test:1"]

    with pytest.raises(DetailFetchError) as caught:
        scraper.get_details(_job(CLOSED))

    assert caught.value.status_code == status
    assert caught.value.url == CLOSED
    assert len(httpx_mock.get_requests()) == 1


def test_transport_failure_has_no_status(httpx_mock) -> None:
    httpx_mock.add_exception(httpx.ReadTimeout("timed out"), url=LIVE)

    with pytest.raises(DetailFetchError) as caught:
        BreezyScraper("a2h").get_details(_job())

    assert caught.value.status_code is None
    assert isinstance(caught.value.__cause__, httpx.ReadTimeout)
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.parametrize(
    "job",
    [
        _job(f"{BOARD}/json"), _job(LIVE.replace("a2h", "other")), _job(f"{LIVE}/apply"),
        _job(ats_id="other"), _job(ats_id=None), _job(f"{BOARD}/p/8bec5c6351-designer"),
        _job(f"{BOARD}/p/8bec5c6351a7%41-designer"),
    ],
)
def test_url_that_does_not_name_this_position_sends_nothing(httpx_mock, job: Job) -> None:
    with pytest.raises(DetailFetchError) as caught:
        BreezyScraper("a2h").get_details(job)

    assert caught.value.status_code is None
    assert httpx_mock.get_requests() == []


def test_get_description_keeps_a_listed_description(httpx_mock) -> None:
    assert BreezyScraper("a2h").get_description(_job(description="Listed.")) == "Listed."
    assert httpx_mock.get_requests() == []



@pytest.mark.parametrize("inline", [True, False])
@pytest.mark.parametrize("host", ["a2h.breezy.hr", "careers.example.org"])
def test_description_follows_listing_links_and_renames(httpx_mock, host, inline) -> None:
    link = LIVE.replace("a2h.breezy.hr", host)
    item = {
        "name": "Civil Designer", "id": "8bec5c6351a7", "url": link,
        "published_date": "2026-12-01T14:00:00Z",
    }
    httpx_mock.add_response(url=f"{BOARD}/json", json=[item])
    httpx_mock.add_response(url=link, status_code=302, headers={"Location": f"{link}-new"})
    httpx_mock.add_response(url=f"{link}-new", text=_page("live.html"))
    scraper = BreezyScraper("a2h", include_descriptions=inline)
    [job] = scraper.fetch()
    description = job.description if inline else scraper.get_description(job)
    if not inline:
        assert job.description is None
    assert description.startswith("A2H is currently seeking")
    assert job.posted_at == datetime(2026, 12, 1, 14, tzinfo=UTC)


@pytest.mark.parametrize(
    "wrapper",
    [
        "<template>{}</template>", "<noscript>{}</noscript>", "<!--{}-->", "<script>{}</script>",
        "<div hidden>{}</div>", '<div style="display: none">{}</div>',
    ],
)
def test_invisible_notice_is_not_a_closure(httpx_mock, wrapper) -> None:
    head, _, notice = _page("closed_404.html").partition("<div")
    page = head + wrapper.format("<div" + notice)
    httpx_mock.add_response(url=CLOSED, status_code=404, text=page)

    with pytest.raises(DetailFetchError) as caught:
        BreezyScraper("a2h").get_details(_job(CLOSED))

    assert caught.value.status_code == 404


@pytest.mark.parametrize(
    "conflict",
    [
        '<div class="description">Design products.</div>',
        '<a href="/apply">Apply</a>', "<h1>Civil Designer</h1>", "<p>Hiring on hold.</p>",
        "<p>Under maintenance</p>", '<div id="challenge-form">Verify you are human</div>',
    ],
)
def test_visible_content_vetoes_a_closure(httpx_mock, conflict) -> None:
    httpx_mock.add_response(url=CLOSED, status_code=404, text=_page("closed_404.html") + conflict)

    with pytest.raises(DetailFetchError) as caught:
        BreezyScraper("a2h").get_details(_job(CLOSED))

    assert caught.value.status_code == 404


def test_visible_description_with_a_closure_template_is_unknown(httpx_mock) -> None:
    head, _, notice = _page("closed_404.html").partition("<div")
    page = head + '<div class="description">Design products.</div><template><div' + notice + "</template>"
    httpx_mock.add_response(url=CLOSED, status_code=404, text=page)

    with pytest.raises(DetailFetchError) as caught:
        BreezyScraper("a2h").get_details(_job(CLOSED))

    assert caught.value.status_code == 404


def test_challenge_header_vetoes_a_closure(httpx_mock) -> None:
    httpx_mock.add_response(
        url=CLOSED, status_code=404, text=_page("closed_404.html"), headers={"cf-mitigated": "challenge"},
    )

    with pytest.raises(DetailFetchError) as caught:
        BreezyScraper("a2h").get_details(_job(CLOSED))

    assert caught.value.status_code == 404


@pytest.mark.parametrize(
    ("content", "charset", "error"),
    [
        (b"<html>", "UTF-16", UnicodeError),
        (b"&#" + b"9" * 5000 + b";", "UTF-8", ValueError),
    ],
    ids=["bad-encoding", "bad-reference"],
)
def test_unreadable_body_keeps_the_status(httpx_mock, content, charset, error) -> None:
    httpx_mock.add_response(url=LIVE, headers={"Content-Type": f"text/html; charset={charset}"}, content=content)

    with pytest.raises(DetailFetchError) as caught:
        BreezyScraper("a2h").get_details(_job())

    assert caught.value.status_code == 200
    assert isinstance(caught.value.__cause__, error)


def test_details_use_a_synchronous_transport() -> None:
    seen = []

    class Transport(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            seen.append(str(request.url))
            return httpx.Response(200, text=_page("live.html"))

    scraper = BreezyScraper("a2h", proxy="http://proxy.test:8080")
    scraper.transport = Transport()
    assert scraper.get_details(_job()).title == "Civil Designer"
    assert seen == [LIVE]


def test_synchronous_read_leaves_the_async_transport_alone(httpx_mock) -> None:
    class Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            raise AssertionError("Async transport used outside its loop")

    httpx_mock.add_response(url=LIVE, text=_page("live.html"))
    scraper = BreezyScraper("a2h")
    scraper.transport = Transport()

    assert scraper.get_details(_job()).title == "Civil Designer"


def test_new_position_fields_displace_the_old_place_and_pay(httpx_mock) -> None:
    page = _page("live.html").replace(
        '"employmentType":', '"baseSalary": {"currency":"EUR","value":{"unitText":"YEAR"}}, "employmentType":',
    )
    httpx_mock.add_response(url=LIVE, text=page)
    job = _job(
        salary_currency="USD", salary_min=15, salary_period="HOUR", salary_summary="USD 15 per hour",
    ).model_copy(update={"location": "Seattle, WA", "lat": 47.6, "lon": -122.3})

    read = BreezyScraper("a2h").get_details(job)

    assert read.location == "Memphis, TN, US"
    assert (read.lat, read.lon) == (None, None)
    assert (read.salary_currency, read.salary_period) == ("EUR", "YEAR")
    assert (read.salary_min, read.salary_summary) == (None, None)
