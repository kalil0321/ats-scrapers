"""JazzHR career pages recorded on 17 Dec 2026, trimmed to the posting
code, header, description and JobPosting fields the reader uses. AAMCO's
live G9AcDcqnVI on the Acclaim board supplied wrong_board_410.html.
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from pytest_httpx import HTTPXMock

from ats_scrapers.exceptions import DetailFetchError, PostingClosedError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers import JazzHRScraper

FIXTURES = Path(__file__).parent / "fixtures" / "jazzhr_details"
BOARD = "acclaimtechnicalservices"
SITE = f"https://{BOARD}.applytojob.com/apply"
LIVE = "3JP8sHVB2t"
CLOSED = "AXo2nhI2Dx"
UUID = "0190b3a0-1c2d-7e3f-8a4b-5c6d7e8f9a0b"


def _page(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _remote_page(requirements: object = None, *, location_type: str | list[str] = "TELECOMMUTE") -> str:
    fields = f'"jobLocationType": {json.dumps(location_type)},'
    if requirements is not None:
        fields += f'"applicantLocationRequirements": {json.dumps(requirements)},'
    return _page("live.html").replace('"jobLocation":', fields + '"jobLocation":')


def _job(reference: str = LIVE, board: str = BOARD, **fields: object) -> Job:
    return Job(
        url=f"https://{board}.applytojob.com/apply/jobs/details/{reference}",
        title="Listed title",
        company=board,
        ats_type=ATSType.JAZZHR,
        uuid=UUID,
        department="Operations",
        **{"ats_id": reference, **fields},
    )


def test_live_posting_returns_a_filled_copy(httpx_mock) -> None:
    httpx_mock.add_response(url=f"{SITE}/{LIVE}", text=_page("live.html"))
    job = _job(description="Listed.", fetched_at=datetime(2026, 1, 1, tzinfo=UTC))
    before = job.model_dump()

    read = JazzHRScraper(BOARD, include_descriptions=False).get_details(job)

    assert job.model_dump() == before
    assert read is not job
    assert read.uuid == UUID
    assert read.url == job.url
    assert read.ats_id == LIVE
    assert read.title == "AI-Integrated Creative Designer (2026-0253)"
    assert read.department == "Operations"
    assert read.description == (
        "ATS is seeking an AI-Integrated Creative Designer with TS/SCI with poly "
        "who blends artistic vision with cutting-edge AI tools."
    )
    assert read.location == "Chantilly, VA"
    assert read.country_iso is None
    assert read.locations is None
    assert read.is_remote is None
    assert read.workplace_type is None
    assert read.requisition_id == "job_20261109192453_9JYDYIVER7ASBNRT"
    assert read.employment_type == "FULL_TIME"
    assert read.posted_at == datetime(2026, 11, 9)
    assert read.fetched_at > job.fetched_at
    assert (read.salary_min, read.salary_max, read.salary_period) == (150000, 190000, "YEAR")
    assert read.salary_currency == "USD"
    [request] = httpx_mock.get_requests()
    assert request.headers["User-Agent"] == "Mozilla/5.0"


@pytest.mark.parametrize(("name", "code"), [("US", "US"), ("UK", "GB")])
def test_remote_posting_uses_the_applicant_country_on_both_reads(httpx_mock, name, code) -> None:
    page = _remote_page({"@type": "Country", "name": name})
    job = _job(location="Remote")
    httpx_mock.add_response(url=f"{SITE}/{LIVE}", text=page)
    httpx_mock.add_response(url=str(job.url), text=page)
    scraper = JazzHRScraper(BOARD)

    read = scraper.get_details(job)
    assert job.country_iso is None
    assert scraper.get_description(job) == read.description
    scraper.close()

    for result in (read, job):
        assert result.location == "Remote"
        assert result.country_iso == code
        assert result.is_remote is True
        assert result.workplace_type == "remote"
        assert [place.country_iso for place in result.locations] == [code]


def test_remote_posting_keeps_distinct_applicant_countries_in_order(httpx_mock) -> None:
    page = _remote_page(
        [
            {"@type": "State", "name": "IN"},
            {"@type": "Country", "name": "Unknown"},
            {"@type": "Country", "name": "Canada"},
            {"@type": "Country", "name": "PH"},
            {"@type": "Country", "name": "ca"},
        ],
        location_type=["OTHER", "Telecommute"],
    )
    httpx_mock.add_response(url=f"{SITE}/{LIVE}", text=page)

    read = JazzHRScraper(BOARD).get_details(_job())

    assert read.location == "Remote"
    assert read.country_iso == "CA"
    assert [place.country_iso for place in read.locations] == ["CA", "PH"]


def test_remote_posting_keeps_listing_location_country_and_attendance(httpx_mock) -> None:
    page = _remote_page({"@type": "Country", "name": "US"})
    httpx_mock.add_response(url=f"{SITE}/{LIVE}", text=page)
    job = _job(location="Remote, Canada", country_iso="CA", is_remote=False, workplace_type="hybrid")

    read = JazzHRScraper(BOARD).get_details(job)

    assert read.location == job.location
    assert read.country_iso == "CA"
    assert read.locations is None
    assert read.is_remote is False
    assert read.workplace_type == "hybrid"


@pytest.mark.parametrize("places", [[{"label": "East Coast"}], []])
def test_remote_posting_fills_the_country_without_replacing_listed_places(httpx_mock, places) -> None:
    page = _remote_page({"@type": "Country", "name": "US"})
    httpx_mock.add_response(url=f"{SITE}/{LIVE}", text=page)
    job = _job(locations=places)

    read = JazzHRScraper(BOARD).get_details(job)

    assert read.country_iso == "US"
    assert read.locations == job.locations
    assert read.locations is not job.locations


def test_remote_posting_without_requirements_ignores_the_office(httpx_mock) -> None:
    httpx_mock.add_response(url=f"{SITE}/{LIVE}", text=_remote_page())

    read = JazzHRScraper(BOARD).get_details(_job())

    assert read.location == "Remote"
    assert read.is_remote is True
    assert read.workplace_type == "remote"
    assert read.country_iso is None
    assert read.locations is None


def test_live_posting_without_jobposting_keeps_listing_fields(httpx_mock) -> None:
    httpx_mock.add_response(
        url="https://aamco.applytojob.com/apply/LyP78GmFbd",
        text=_page("live_without_jobposting.html"),
    )
    job = _job("LyP78GmFbd", "aamco", location="Macon, GA", salary_min=20)

    read = JazzHRScraper("aamco").get_details(job)

    assert read.title == "General Automotive Technician"
    assert read.description.startswith("As a General Automotive/R&R Technician")
    assert read.location == "Macon, GA"
    assert read.salary_min == 20


def test_unavailable_posting_is_closed(httpx_mock) -> None:
    httpx_mock.add_response(url=f"{SITE}/{CLOSED}", status_code=410, text=_page("closed_410.html"))

    with pytest.raises(PostingClosedError, match=CLOSED):
        JazzHRScraper(BOARD).get_details(_job(CLOSED, description="Listed."))

    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.parametrize(
    ("board", "reference", "fixture"),
    [
        ("aamco", "Alr9cBqVyc", "on_hold_410.html"),
        (BOARD, "G9AcDcqnVI", "wrong_board_410.html"),
        (BOARD, LIVE, "closed_410.html"),
        (BOARD, LIVE, "live.html"),
    ],
)
def test_ambiguous_410_is_a_failed_read(httpx_mock, board, reference, fixture) -> None:
    url = f"https://{board}.applytojob.com/apply/{reference}"
    httpx_mock.add_response(url=url, status_code=410, text=_page(fixture))

    with pytest.raises(DetailFetchError) as caught:
        JazzHRScraper(board).get_details(_job(reference, board))

    assert caught.value.status_code == 410
    assert caught.value.url == url
    assert caught.value.body == _page(fixture)


@pytest.mark.parametrize("status", [200, 403, 404, 429, 503])
def test_notice_without_410_is_a_failed_read(httpx_mock, status: int) -> None:
    httpx_mock.add_response(url=f"{SITE}/{CLOSED}", status_code=status, text=_page("closed_410.html"))

    with pytest.raises(DetailFetchError) as caught:
        JazzHRScraper(BOARD).get_details(_job(CLOSED))

    assert caught.value.status_code == status
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.parametrize(
    "body",
    [
        "<html>Just a moment...</html>",
        _page("live.html").replace(LIVE, "Other", 1),
        _page("live.html").replace(f"'{LIVE}'", "'Other'"),
        _page("live.html").replace('id="job-description"', 'id="other"'),
    ],
)
def test_unexpected_page_is_a_failed_read(httpx_mock, body: str) -> None:
    httpx_mock.add_response(url=f"{SITE}/{LIVE}", text=body)

    with pytest.raises(DetailFetchError) as caught:
        JazzHRScraper(BOARD).get_details(_job(description="Listed."))

    assert caught.value.status_code == 200
    assert caught.value.body == body


def test_board_redirect_is_not_followed(httpx_mock) -> None:
    httpx_mock.add_response(url=f"{SITE}/{LIVE}", status_code=302, headers={"Location": "/apply/jobs"})

    with pytest.raises(DetailFetchError) as caught:
        JazzHRScraper(BOARD).get_details(_job())

    assert caught.value.status_code == 302
    assert len(httpx_mock.get_requests()) == 1


def test_transport_failure_has_no_status(httpx_mock) -> None:
    httpx_mock.add_exception(httpx.ConnectTimeout("timed out"), url=f"{SITE}/{LIVE}")

    with pytest.raises(DetailFetchError) as caught:
        JazzHRScraper(BOARD).get_details(_job())

    assert caught.value.status_code is None
    assert isinstance(caught.value.__cause__, httpx.ConnectTimeout)
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.parametrize(
    "job",
    [
        _job(board="other"), _job(ats_id=LIVE.lower()), _job("jobs"), _job(ats_id=None),
        _job(LIVE[:-1]), _job(LIVE + "%41"), _job(LIVE + "/other"),
    ],
)
def test_url_that_does_not_name_this_posting_sends_nothing(httpx_mock, job: Job) -> None:
    with pytest.raises(DetailFetchError) as caught:
        JazzHRScraper(BOARD).get_details(job)

    assert caught.value.status_code is None
    assert httpx_mock.get_requests() == []


def test_get_description_keeps_a_listed_description(httpx_mock) -> None:
    assert JazzHRScraper(BOARD).get_description(_job(description="Listed.")) == "Listed."
    assert httpx_mock.get_requests() == []



def _listing(reference: str) -> str:
    return (
        '<tr id="row_job_1"><td><a class="job_title_link" '
        f'href="/apply/jobs/details/{reference}?&">Designer</a></td></tr>'
    )


@pytest.mark.parametrize("inline", [True, False])
def test_description_follows_redirects_and_keeps_the_listing_date_format(httpx_mock, inline) -> None:
    httpx_mock.add_response(url=f"{SITE}/jobs", text=_listing(LIVE))
    httpx_mock.add_response(
        url=f"{SITE}/jobs/details/{LIVE}", status_code=302, headers={"Location": f"{SITE}/{LIVE}"},
    )
    httpx_mock.add_response(url=f"{SITE}/{LIVE}", text=_page("live.html"))

    scraper = JazzHRScraper(BOARD, include_descriptions=inline)
    [job] = scraper.fetch()
    description = job.description if inline else scraper.get_description(job)
    if not inline:
        assert job.description is None
        scraper.close()
    assert description.startswith("ATS is seeking")
    assert job.posted_at == datetime(2026, 11, 9)
    assert job.salary_min == 150000


@pytest.mark.parametrize(
    "wrapper",
    [
        "<template>{}</template>", "<noscript>{}</noscript>", "<!--{}-->", "<script>{}</script>",
        "<div hidden>{}</div>", '<div style="DISPLAY: none !important">{}</div>',
        '<div aria-hidden="true">{}</div>',
    ],
)
def test_invisible_notice_is_not_a_closure(httpx_mock, wrapper) -> None:
    notice = "<p>This position is no longer available.</p>"
    page = _page("closed_410.html").replace(notice, wrapper.format(notice))
    httpx_mock.add_response(url=f"{SITE}/{CLOSED}", status_code=410, text=page)

    with pytest.raises(DetailFetchError) as caught:
        JazzHRScraper(BOARD).get_details(_job(CLOSED))

    assert caught.value.status_code == 410


@pytest.mark.parametrize("wrapper", ["<template>{}</template>", "<div hidden>{}</div>", "{}"])
def test_hold_vetoes_an_earlier_notice(httpx_mock, wrapper) -> None:
    notice = wrapper.format("<p>This position is no longer available.</p>")
    page = _page("on_hold_410.html").replace("<p>", notice + "<p>")
    httpx_mock.add_response(url="https://aamco.applytojob.com/apply/Alr9cBqVyc", status_code=410, text=page)

    with pytest.raises(DetailFetchError) as caught:
        JazzHRScraper("aamco").get_details(_job("Alr9cBqVyc", "aamco"))

    assert caught.value.status_code == 410


@pytest.mark.parametrize(
    "conflict",
    [
        '<div id="job-description">Design products.</div>',
        '<div class="job_description">Design products.</div>',
        "<button>Apply now</button>", "<p>Scheduled maintenance</p>", "<title>Just a moment...</title>",
    ],
)
def test_conflicting_page_is_unknown(httpx_mock, conflict) -> None:
    httpx_mock.add_response(
        url=f"{SITE}/{CLOSED}", status_code=410, text=_page("closed_410.html") + conflict,
    )

    with pytest.raises(DetailFetchError) as caught:
        JazzHRScraper(BOARD).get_details(_job(CLOSED))

    assert caught.value.status_code == 410


def test_listing_does_not_turn_an_encoded_suffix_into_another_id(httpx_mock) -> None:
    page = _listing(CLOSED + "%41") + _listing(CLOSED)
    httpx_mock.add_response(url=f"{SITE}/jobs", text=page)
    scraper = JazzHRScraper(BOARD, include_descriptions=False)

    encoded, job = scraper.fetch()

    assert encoded.ats_id == CLOSED + "%41"
    with pytest.raises(DetailFetchError) as caught:
        scraper.get_details(encoded)
    assert caught.value.status_code is None
    assert job.ats_id == CLOSED
    assert str(job.url) == f"{SITE}/jobs/details/{CLOSED}"
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.parametrize("inline", [True, False])
def test_redirected_listing_keeps_the_configured_url_for_descriptions(
    httpx_mock: HTTPXMock, inline: bool,
) -> None:
    configured = "https://old.applytojob.com/apply"
    posting = f"{configured}/jobs/details/{LIVE}"
    httpx_mock.add_response(
        url=f"{configured}/jobs", status_code=302, headers={"Location": f"{SITE}/jobs"},
    )
    httpx_mock.add_response(url=f"{SITE}/jobs", text=_listing(LIVE))
    httpx_mock.add_response(url=posting, text=_page("live.html"))
    scraper = JazzHRScraper("old", include_descriptions=inline)
    [job] = scraper.fetch()

    assert str(job.url) == posting
    description = job.description if inline else scraper.get_description(job)
    scraper.close()
    assert description and description.startswith("ATS is seeking")
    assert [str(r.url) for r in httpx_mock.get_requests()] == [
        f"{configured}/jobs", f"{SITE}/jobs", posting,
    ]


def test_redirected_listing_cannot_validate_either_board_for_details(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(
        url="https://old.applytojob.com/apply/jobs", status_code=302, headers={"Location": f"{SITE}/jobs"},
    )
    httpx_mock.add_response(url=f"{SITE}/jobs", text=_listing(LIVE))
    scraper = JazzHRScraper("old", include_descriptions=False)
    [job] = scraper.fetch()

    for posting in (job, _job()):
        with pytest.raises(DetailFetchError) as caught:
            scraper.get_details(posting)
        assert caught.value.status_code is None
    assert len(httpx_mock.get_requests()) == 2


@pytest.mark.parametrize("proxy", ["http://example.org:bad", "other://example.org"])
def test_invalid_proxy_is_a_failed_request(httpx_mock, proxy) -> None:
    with pytest.raises(DetailFetchError) as caught:
        JazzHRScraper(BOARD, proxy=proxy).get_details(_job())

    assert caught.value.status_code is None
    assert caught.value.url == f"{SITE}/{LIVE}"
    assert httpx_mock.get_requests() == []


@pytest.mark.parametrize("amount", ["9" * 5000, "1e400"], ids=["oversized", "infinite"])
def test_malformed_salary_is_a_failed_read(httpx_mock, amount) -> None:
    page = _page("live.html").replace("150000", amount)
    httpx_mock.add_response(url=f"{SITE}/{LIVE}", text=page)

    with pytest.raises(DetailFetchError) as caught:
        JazzHRScraper(BOARD).get_details(_job())

    assert caught.value.status_code == 200


def test_unreadable_body_keeps_the_status(httpx_mock) -> None:
    httpx_mock.add_response(
        url=f"{SITE}/{LIVE}", headers={"Content-Type": "text/html; charset=UTF-16"}, content=b"<html>",
    )
    with pytest.raises(DetailFetchError) as caught:
        JazzHRScraper(BOARD).get_details(_job())

    assert caught.value.status_code == 200
    assert isinstance(caught.value.__cause__, UnicodeError)


@pytest.mark.parametrize("location", [None, "Seattle, WA"])
def test_new_location_replaces_the_listing_place(httpx_mock, location) -> None:
    job = _job(location=location, region="WA", lat=47.6, lon=-122.3, is_remote=True)
    httpx_mock.add_response(url=f"{SITE}/{LIVE}", text=_page("live.html"))

    read = JazzHRScraper(BOARD).get_details(job)

    assert read.location == "Chantilly, VA"
    assert (read.region, read.lat, read.lon, read.is_remote) == (None, None, None, None)
    assert job.lat == 47.6


@pytest.mark.parametrize(("currency", "period"), [("EUR", "YEAR"), ("EUR", "HOUR"), ("USD", "YEAR")])
def test_new_pay_units_do_not_inherit_old_amounts(httpx_mock, currency, period) -> None:
    page = _page("live.html").replace("USD", currency).replace("YEAR", period)
    page = page.replace(',\n      "minValue": 150000,\n      "maxValue": 190000', "")
    httpx_mock.add_response(url=f"{SITE}/{LIVE}", text=page)
    job = _job(
        salary_min=15, salary_max=20, salary_period="HOUR",
        salary_currency="USD", salary_summary="USD 15-20 per hour",
    )
    read = JazzHRScraper(BOARD).get_details(job)

    assert (read.salary_currency, read.salary_period) == (currency, period)
    assert (read.salary_min, read.salary_max, read.salary_summary) == (None, None, None)


def test_details_pick_up_a_replaced_transport() -> None:
    scraper = JazzHRScraper(BOARD, proxy="http://proxy.test:8080")
    scraper.transport = httpx.MockTransport(lambda request: httpx.Response(200, text=_page("live.html")))
    assert scraper.get_details(_job()).description

    scraper.transport = httpx.MockTransport(lambda request: httpx.Response(429))
    with pytest.raises(DetailFetchError) as caught:
        scraper.get_details(_job())

    assert caught.value.status_code == 429


def test_pinned_httpcloak_reads_the_posting_without_httpx(monkeypatch, httpx_mock) -> None:
    sent = []

    def request(method, url, **kwargs):
        sent.append((method, url, kwargs))
        return SimpleNamespace(status_code=200, text=_page("live.html"))

    monkeypatch.setitem(sys.modules, "httpcloak", SimpleNamespace(request=request))
    scraper = JazzHRScraper(BOARD, client_kind="httpcloak", proxy="http://proxy.test:8080", timeout=7)

    assert scraper.get_details(_job()).description
    [(method, url, options)] = sent
    assert (method, url) == ("GET", f"{SITE}/{LIVE}")
    assert options["proxy"] == scraper.proxy
    assert options["timeout"] == 7
    assert options["allow_redirects"] is False
    assert httpx_mock.get_requests() == []


def test_pinned_httpcloak_binds_the_local_address_on_the_session(monkeypatch) -> None:
    calls = []

    class Session:
        def __init__(self, *, local_address, allow_redirects, retry):
            assert (local_address, allow_redirects, retry) == ("192.0.2.10", False, 0)

        def request(self, method, url, *, headers, timeout):
            calls.append((method, url, timeout))
            return SimpleNamespace(status_code=200, text=_page("live.html"))

        def close(self):
            calls.append("closed")

    monkeypatch.setitem(sys.modules, "httpcloak", SimpleNamespace(Session=Session))
    scraper = JazzHRScraper(BOARD, client_kind="httpcloak", proxy="local:192.0.2.10", timeout=7)

    assert scraper.get_details(_job()).description
    assert calls == [("GET", f"{SITE}/{LIVE}", 7), "closed"]


def test_listing_keeps_a_job_next_to_an_inactive_notice(httpx_mock) -> None:
    page = "<template>" + _page("closed_410.html") + "</template>" + _listing(CLOSED)
    httpx_mock.add_response(url=f"{SITE}/jobs", text=page)
    [job] = JazzHRScraper(BOARD, include_descriptions=False).fetch()

    assert job.ats_id == CLOSED
    assert job.title == "Designer"


def test_period_alone_supersedes_the_known_hourly_rate(httpx_mock) -> None:
    page = _page("live.html").replace('"currency": "USD",', "")
    page = page.replace(',\n      "minValue": 150000,\n      "maxValue": 190000', "")
    httpx_mock.add_response(url=f"{SITE}/{LIVE}", text=page)

    read = JazzHRScraper(BOARD).get_details(_job(salary_min=15, salary_period="HOUR"))

    assert read.salary_period == "YEAR"
    assert read.salary_min is None
