"""Personio posting pages recorded on 2026-12-17. The fixtures keep the
description excerpt and Next.js data read from 4C Services and 1SP Agency.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from ats_scrapers.exceptions import DetailFetchError, PostingClosedError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers.personio import PersonioScraper

FIXTURES = Path(__file__).parent / "fixtures" / "personio_details"
BOARD = "4c-services"
BASE = f"https://{BOARD}.jobs.personio.com"
PAGE = f"{BASE}/job/2628633"
REMOVED = f"{BASE}/job/2896517"
UUID = "0190b3a0-1c2d-7e3f-8a4b-5c6d7e8f9a0b"


def _page(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _job(url: str = PAGE, ats_id: str | None = "2628633", **fields: object) -> Job:
    return Job(
        url=url,
        title="Listed title",
        company=BOARD,
        ats_type=ATSType.PERSONIO,
        ats_id=ats_id,
        uuid=UUID,
        **fields,
    )


def test_live_posting_returns_a_filled_copy(httpx_mock) -> None:
    httpx_mock.add_response(url=PAGE, text=_page("live.html"))
    job = _job(description="Stored.", location="Berlin", country_iso="DE")
    before = job.model_dump()

    read = PersonioScraper(BOARD, include_descriptions=False).get_details(job)

    assert job.model_dump() == before
    assert read.uuid == UUID
    assert read.global_id == job.global_id
    assert read.title.startswith("4C Integrity Auditor (Freelancer)")
    assert read.description == (
        "Your tasks\n4C (Certification for Climate, Conservation, and Communities)\n"
        "is a global certification scheme for sustainable coffee and cocoa."
    )
    assert read.location == "Remote"
    assert read.country_iso is None
    assert read.department == "Integrity Management"
    assert read.employment_type == "CONTRACT"
    assert read.engagement_type == "independent_contractor"
    assert read.commitment == "Part-time"
    assert read.posted_at == datetime(2026, 5, 8, 12, 12, 44, tzinfo=UTC)
    assert read.fetched_at is not None
    [request] = httpx_mock.get_requests()
    assert request.headers["User-Agent"] == "Mozilla/5.0"


def test_a_site_without_a_feed_takes_text_and_date_from_the_pages(httpx_mock) -> None:
    asked: list[str] = []

    class Pacer:
        async def wait(self, url: str, **_: object) -> None:
            asked.append(url)

        def wait_sync(self, url: str, **_: object) -> None:
            asked.append(url)

    httpx_mock.add_response(url=f"{BASE}/search.json", json=[
        {"id": 2628633, "name": "Auditor"}, {"id": 7, "name": "Coffee taster"},
    ])
    httpx_mock.add_response(url=f"{BASE}/xml", status_code=404)
    httpx_mock.add_response(url=PAGE, text=_page("live.html"))
    httpx_mock.add_response(url=f"{BASE}/job/7", text='<script>self.__next_f.push([1,"cut"])</script>')

    auditor, taster = PersonioScraper(BOARD, pacer=Pacer()).fetch()

    assert auditor.posted_at == datetime(2026, 5, 8, 12, 12, 44, tzinfo=UTC)
    assert auditor.description.startswith("Your tasks\n4C (Certification for Climate")
    assert (taster.posted_at, taster.description) == (None, None)
    # Every request waits for its turn.
    assert sorted(asked) == sorted(str(request.url) for request in httpx_mock.get_requests())
    assert len(asked) == 4

    httpx_mock.add_response(url=PAGE, text=_page("live.html"))
    PersonioScraper(BOARD, pacer=Pacer()).get_details(auditor)
    assert asked[4:] == [PAGE]


def test_detail_keeps_the_resolved_employer_name(httpx_mock) -> None:
    httpx_mock.add_response(url=PAGE, text=_page("live.html"))
    job = _job().model_copy(update={"company": "4C Services GmbH"})

    read = PersonioScraper(BOARD).get_details(job)

    assert read.company == job.company == "4C Services GmbH"


def test_posting_id_from_url_and_offices_in_listing_order(httpx_mock) -> None:
    base = "https://1sp-agency.jobs.personio.com"
    page = f"{base}/job/2455992?language=de"
    httpx_mock.add_response(url=page, text=_page("multiple_offices.html"))

    job = _job(
        page, ats_id=None, employment_type="CONTRACT", engagement_type="independent_contractor",
        commitment="Part-time", location="Remote", is_remote=True,
    )
    read = PersonioScraper(base).get_details(job)

    assert read.ats_id == "2455992"
    assert str(read.url) == page
    assert read.location == "Lübeck,München,Berlin,Hamburg"
    assert read.is_remote is None
    assert read.commitment == "Vollzeit"
    assert read.raw["employment_type"] == "Festanstellung"
    assert read.employment_type is None
    assert read.engagement_type is None
    assert read.description.startswith("Werde Teil unseres Teams")


def test_only_fields_missing_from_the_page_are_restored(httpx_mock) -> None:
    item = {"id": "2628633", "name": "Auditor", "offices": [], "department": None}
    record = json.dumps({"currentHost": f"{BOARD}.jobs.personio.com", "job": item}, separators=(",", ":"))
    httpx_mock.add_response(url=PAGE, text=f"<script>self.__next_f.push([1,{json.dumps(record)}])</script>")
    job = _job(
        employment_type="CONTRACT", engagement_type="independent_contractor", commitment="Part-time",
        location="Berlin", country_iso="DE", department="Finance", description="Listed.",
    )

    read = PersonioScraper(BOARD).get_details(job)

    assert (read.department, read.location, read.country_iso) == (None, None, None)
    assert (read.employment_type, read.engagement_type) == ("CONTRACT", "independent_contractor")
    assert (read.commitment, read.description) == ("Part-time", "Listed.")


def test_page_data_can_span_script_blocks(httpx_mock) -> None:
    page = _page("live.html").replace(
        "Integrity Auditor", 'Integrity "])</script><script>self.__next_f.push([1,"Auditor'
    )
    httpx_mock.add_response(url=PAGE, text=page)

    assert PersonioScraper(BOARD).get_details(_job()).title.startswith("4C Integrity Auditor")


def test_listing_and_detail_keep_the_serving_host_and_ignore_an_error_template(httpx_mock) -> None:
    base = BASE.replace(".com", ".de")
    page = f"{base}/job/2628633"
    html = f'<template>{_page("removed_404.html")}</template>' + _page("live.html").replace(
        ".jobs.personio.com", ".jobs.personio.de"
    )
    httpx_mock.add_response(url=f"{base}/search.json", json=[{"id": 2628633, "name": "Auditor"}])
    httpx_mock.add_response(url=f"{base}/xml", status_code=404)
    httpx_mock.add_response(url=page, text=html, is_reusable=True)
    scraper = PersonioScraper(base)

    [listed] = scraper.fetch()
    assert str(listed.url) == page
    assert listed.description.startswith("Your tasks")
    assert scraper.get_details(listed).description == listed.description
    assert [str(r.url) for r in httpx_mock.get_requests()] == [
        f"{base}/search.json", f"{base}/xml", page, page,
    ]


def test_removed_posting_is_closed(httpx_mock) -> None:
    httpx_mock.add_response(url=REMOVED, status_code=404, text=_page("removed_404.html"))

    with pytest.raises(PostingClosedError, match="2896517"):
        PersonioScraper(BOARD).get_details(_job(REMOVED, "2896517"))

    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.parametrize(
    "marker",
    ["__next_error__", "NEXT_HTTP_ERROR_FALLBACK;404", "positionId", "aria-label", "canonical", "2896517", BOARD],
)
def test_404_without_this_postings_error_is_a_failure(httpx_mock, marker) -> None:
    page = _page("removed_404.html").replace(marker, "other")
    httpx_mock.add_response(url=REMOVED, status_code=404, text=page)

    with pytest.raises(DetailFetchError) as caught:
        PersonioScraper(BOARD).get_details(_job(REMOVED, "2896517"))

    assert caught.value.status_code == 404
    assert caught.value.body == page


def test_error_page_alongside_a_job_is_a_failed_read(httpx_mock) -> None:
    page = _page("removed_404.html") + _page("live.html")
    httpx_mock.add_response(url=REMOVED, status_code=404, text=page)

    with pytest.raises(DetailFetchError) as caught:
        PersonioScraper(BOARD).get_details(_job(REMOVED, "2896517"))

    assert caught.value.status_code == 404


@pytest.mark.parametrize(
    "wrapper",
    [
        "<template>{}</template>",
        "<noscript>{}</noscript>",
        "<!--{}-->",
        "<div hidden>{}</div>",
        '<div style="display: none !important">{}</div>',
        '<div aria-hidden="true">{}</div>',
        "<h1>Scheduled maintenance</h1>{}",
        "{}<div>This position is on hold.</div>",
        "{}<form><button>Apply</button></form>",
        "{}<iframe src='/challenge'></iframe>",
        "{}<title>Verify you are human</title>",
    ],
)
def test_inactive_error_or_visible_page_is_inconclusive(httpx_mock, wrapper) -> None:
    page = _page("removed_404.html")
    script = page[page.index("<script>"):page.index("</body>")]
    page = page.replace(script, wrapper.format(script))
    httpx_mock.add_response(url=REMOVED, status_code=404, text=page)

    with pytest.raises(DetailFetchError) as caught:
        PersonioScraper(BOARD).get_details(_job(REMOVED, "2896517"))

    assert caught.value.status_code == 404


def test_an_unrelated_script_cannot_supply_the_error(httpx_mock) -> None:
    page = _page("removed_404.html").replace("<script>", "<script>// ")
    httpx_mock.add_response(url=REMOVED, status_code=404, text=page)

    with pytest.raises(DetailFetchError) as caught:
        PersonioScraper(BOARD).get_details(_job(REMOVED, "2896517"))

    assert caught.value.status_code == 404


def test_inactive_job_templates_are_not_visible_content(httpx_mock) -> None:
    page = _page("removed_404.html").replace(
        "<body>", f'<body><template>{_page("live.html")}</template><div hidden>Apply now</div>'
    )
    httpx_mock.add_response(url=REMOVED, status_code=404, text=page)

    with pytest.raises(PostingClosedError):
        PersonioScraper(BOARD).get_details(_job(REMOVED, "2896517"))


def test_challenge_vetoes_a_posting_error(httpx_mock) -> None:
    httpx_mock.add_response(
        url=REMOVED, status_code=404, text=_page("removed_404.html"),
        headers={"cf-mitigated": "challenge"},
    )

    with pytest.raises(DetailFetchError) as caught:
        PersonioScraper(BOARD).get_details(_job(REMOVED, "2896517"))

    assert caught.value.status_code == 404


def test_404_under_a_requested_locale_is_inconclusive(httpx_mock) -> None:
    url = f"{REMOVED}?language=fr"
    httpx_mock.add_response(url=url, status_code=404, text=_page("removed_404.html"))

    with pytest.raises(DetailFetchError) as caught:
        PersonioScraper(BOARD).get_details(_job(url, "2896517"))

    assert caught.value.status_code == 404


@pytest.mark.parametrize(
    "page",
    [
        _page("live.html").replace("2628633", "123"),
        _page("live.html").replace(BOARD, "another"),
        _page("live.html").split("<script>")[0],
        _page("live.html")[:-40],
        _page("removed_404.html"),
    ],
)
def test_page_without_this_posting_is_a_failed_read(httpx_mock, page) -> None:
    httpx_mock.add_response(url=PAGE, text=page)

    with pytest.raises(DetailFetchError) as caught:
        PersonioScraper(BOARD).get_details(_job())

    assert caught.value.status_code == 200
    assert caught.value.url == PAGE


@pytest.mark.parametrize("status", [200, 302, 403, 404, 410, 429, 503])
def test_failed_read_carries_status_and_body_without_retry(httpx_mock, status) -> None:
    httpx_mock.add_response(url=PAGE, status_code=status, text="Unavailable", headers={"Location": "/"})

    with pytest.raises(DetailFetchError) as caught:
        PersonioScraper(BOARD).get_details(_job())

    assert caught.value.status_code == status
    assert caught.value.body == "Unavailable"
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.parametrize(
    ("status", "headers"),
    [(429, {"Content-Encoding": "gzip"}), (302, {"Location": "https://jobs.example.com:bad/"})],
)
def test_failure_after_receiving_headers_keeps_the_status(httpx_mock, status, headers) -> None:
    httpx_mock.add_response(
        url=PAGE, status_code=status, headers=headers, stream=httpx.ByteStream(b"invalid")
    )

    with pytest.raises(DetailFetchError) as caught:
        PersonioScraper(BOARD).get_details(_job())

    assert caught.value.status_code == status
    assert caught.value.url == PAGE
    assert len(httpx_mock.get_requests()) == 1


def test_transport_failure_has_no_status(httpx_mock) -> None:
    httpx_mock.add_exception(httpx.ReadTimeout("timed out"), url=PAGE)

    with pytest.raises(DetailFetchError) as caught:
        PersonioScraper(BOARD).get_details(_job())

    assert caught.value.status_code is None
    assert isinstance(caught.value.__cause__, httpx.ReadTimeout)
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.parametrize(
    "url", [PAGE.replace(BOARD, "another"), REMOVED, BASE, PAGE + "-other", PAGE + "/1"]
)
def test_url_that_does_not_name_this_posting_sends_nothing(httpx_mock, url) -> None:
    with pytest.raises(DetailFetchError) as caught:
        PersonioScraper(BOARD).get_details(_job(url))

    assert caught.value.status_code is None
    assert httpx_mock.get_requests() == []


@pytest.mark.parametrize("proxy", ["ftp://proxy.example", "http://proxy.example:bad"])
def test_invalid_proxy_is_a_failed_read(httpx_mock, proxy) -> None:
    scraper = PersonioScraper(BOARD, proxy=proxy)
    assert scraper.get_description(_job()) is None
    with pytest.raises(DetailFetchError) as caught:
        scraper.get_details(_job())

    assert caught.value.status_code is None
    assert caught.value.url == PAGE
    assert httpx_mock.get_requests() == []


def test_undecodable_page_keeps_the_status(httpx_mock) -> None:
    httpx_mock.add_response(
        url=PAGE, content=b"Unavailable", headers={"Content-Type": "text/html; charset=utf-16"}
    )

    with pytest.raises(DetailFetchError) as caught:
        PersonioScraper(BOARD).get_details(_job())

    assert caught.value.status_code == 200
    assert caught.value.body is None


def test_date_outside_utc_range_keeps_the_status(httpx_mock) -> None:
    page = _page("live.html").replace("2026-05-08T12:12:44Z", "0001-01-01T00:00:00+01:00")
    httpx_mock.add_response(url=PAGE, text=page)

    with pytest.raises(DetailFetchError) as caught:
        PersonioScraper(BOARD).get_details(_job())

    assert caught.value.status_code == 200
    assert isinstance(caught.value.__cause__, OverflowError)


def test_get_description_keeps_a_listed_description(httpx_mock) -> None:
    assert PersonioScraper(BOARD).get_description(_job(description="Listed.")) == "Listed."
    assert httpx_mock.get_requests() == []


def test_get_description_reads_the_page(httpx_mock) -> None:
    httpx_mock.add_response(url=PAGE, text=_page("live.html"))
    assert PersonioScraper(BOARD).get_description(_job()).startswith("Your tasks")


def test_get_description_retries_on_another_route_and_accepts_html_alone(httpx_mock) -> None:
    scraper = PersonioScraper(BOARD, include_descriptions=False, proxy="")
    scraper.retry_routes = ["http://proxy.example:8080"]
    httpx_mock.add_response(url=PAGE, status_code=503)
    httpx_mock.add_response(url=PAGE, text=_page("live.html").split("<script>")[0])

    assert scraper.get_description(_job()).startswith("Your tasks")
    assert scraper.shared_routes().current()[0] == 1
    first, retry = httpx_mock.get_requests()
    assert first not in httpx_mock.get_requests(proxy_url=re.compile(".+"))
    assert httpx_mock.get_request(proxy_url="http://proxy.example:8080/") is retry


@pytest.mark.parametrize("status", [404, 503])
def test_get_description_of_an_unavailable_posting_is_none(httpx_mock, status) -> None:
    httpx_mock.add_response(
        url=REMOVED, status_code=status, text=_page("removed_404.html"), is_reusable=True
    )
    assert PersonioScraper(BOARD).get_description(_job(REMOVED, "2896517")) is None
