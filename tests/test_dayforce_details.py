"""Tests for ``DayforceScraper.get_details`` and ``get_description``.

A career-site job page carries the posting in its Next.js data. Its
``postingStatus`` and ``postingExpiryTimestampUTC`` are what the site reads to
show a posting as deleted; the statuses and the redirect of a turned-off site
to ``disabledSite`` were recorded from jobs.dayforcehcm.com on 15 Dec 2026.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from pytest_httpx import HTTPXMock

from ats_scrapers.exceptions import DetailFetchError, PostingClosedError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers.dayforce import DayforceScraper

PAGE_URL = "https://jobs.dayforcehcm.com/en-GB/nvsgroup/CANDIDATEPORTAL/jobs/1272"


def _posting(**changes: Any) -> dict[str, Any]:
    posting: dict[str, Any] = {
        "jobPostingId": 1272,
        "jobTitle": "Business Intelligence Apprentice",
        "postingStartTimestampUTC": "2026-11-12T06:00:00+00:00",
        "postingExpiryTimestampUTC": None,
        "isInternal": False,
        "jobPostingContent": {
            "jobDescriptionHeader": "<p>About us</p>",
            "jobDescription": "<p>Build reports &amp; models.</p>",
            "jobDescriptionFooter": None,
        },
        "hasVirtualLocation": False,
        "postingLocations": [
            {
                "formattedAddress": "Stoke-on-Trent ST1 5PU, UK",
                "isoCountryCode": "GB",
                "stateCode": "England",
                "cityName": "Stoke-on-Trent",
            }
        ],
        "postingType": 0,
        "postingStatus": 1,
    }
    posting.update(changes)
    return posting


def _page(posting: dict[str, Any] | None) -> str:
    page_props: dict[str, Any] = {"_nextI18Next": {}}
    if posting is not None:
        page_props["jobData"] = posting
    data = {"props": {"pageProps": page_props}, "page": "/[clientNamespace]/[careerSiteXRefCode]/jobs/[id]"}
    return (
        '<html><body><div id="__next"></div>'
        f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(data)}</script>'
        "</body></html>"
    )


def _job(url: str = PAGE_URL, ats_id: str | None = "nvsgroup:CANDIDATEPORTAL:1272", **extra: Any) -> Job:
    """A job as a caller rebuilds it from a stored row: no raw, no description."""
    return Job(
        url=url,
        title="Apprentice (listed)",
        company="NVS Group",
        ats_type=ATSType.DAYFORCE,
        ats_id=ats_id,
        **extra,
    )


def _scraper() -> DayforceScraper:
    return DayforceScraper("nvsgroup/CANDIDATEPORTAL")


def test_live_posting_returns_a_filled_copy(httpx_mock) -> None:
    httpx_mock.add_response(url=PAGE_URL, text=_page(_posting()))
    job = _job()
    before = job.model_dump()

    read = _scraper().get_details(job)

    assert job.model_dump() == before
    assert read is not job
    assert read.title == "Business Intelligence Apprentice"
    assert read.description == "<p>About us</p>\n<p>Build reports & models.</p>"
    assert read.location == "Stoke-on-Trent, England, GB"
    assert read.country_iso == "GB"
    assert read.region == "Europe"
    assert read.locations is not None
    assert read.locations[0].city == "Stoke-on-Trent"
    assert read.posted_at == datetime(2026, 11, 12, 6, tzinfo=UTC)
    assert read.ats_id == job.ats_id
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.parametrize("virtual", [False, True])
def test_virtual_flag_sets_remote_either_way(httpx_mock, virtual: bool) -> None:
    httpx_mock.add_response(url=PAGE_URL, text=_page(_posting(hasVirtualLocation=virtual)))

    read = _scraper().get_details(_job(is_remote=not virtual))

    assert read.is_remote is virtual


@pytest.mark.parametrize(("virtual", "stored"), [(True, "onsite"), (False, "remote")])
def test_virtual_flag_drops_an_attendance_it_contradicts(httpx_mock, virtual: bool, stored: str) -> None:
    httpx_mock.add_response(url=PAGE_URL, text=_page(_posting(hasVirtualLocation=virtual)))

    read = _scraper().get_details(_job(is_remote=not virtual, workplace_type=stored))

    assert (read.is_remote, read.workplace_type) == (virtual, None)


def test_virtual_flag_keeps_hybrid(httpx_mock) -> None:
    httpx_mock.add_response(url=PAGE_URL, text=_page(_posting(hasVirtualLocation=False)))

    read = _scraper().get_details(_job(workplace_type="hybrid"))

    assert (read.is_remote, read.workplace_type) == (False, "hybrid")


def test_page_naming_another_location_without_the_flag_drops_the_old_attendance(httpx_mock) -> None:
    posting = _posting()
    del posting["hasVirtualLocation"]
    httpx_mock.add_response(url=PAGE_URL, text=_page(posting))

    read = _scraper().get_details(_job(location="Remote, GB", is_remote=True, workplace_type="remote"))

    assert (read.is_remote, read.workplace_type) == (None, None)


def test_page_naming_another_location_drops_the_old_places(httpx_mock) -> None:
    httpx_mock.add_response(url=PAGE_URL, text=_page(_posting()))
    job = _job(location="Leeds, England, GB", lat=53.8, lon=-1.55, country_iso="GB")

    read = _scraper().get_details(job)

    assert read.location == "Stoke-on-Trent, England, GB"
    assert (read.lat, read.lon) == (None, None)


def test_page_naming_the_same_location_keeps_its_coordinates(httpx_mock) -> None:
    httpx_mock.add_response(url=PAGE_URL, text=_page(_posting()))
    job = _job(location="Stoke-on-Trent, England, GB", lat=53.03, lon=-2.2)

    read = _scraper().get_details(job)

    assert (read.lat, read.lon) == (53.03, -2.2)


def test_two_letter_tenant_without_a_locale_is_not_taken_for_one(httpx_mock) -> None:
    url = "https://jobs.dayforcehcm.com/fi/CANDIDATEPORTAL/jobs/123"
    httpx_mock.add_response(url=url, text=_page(_posting(jobPostingId=123)))

    read = _scraper().get_details(_job(url=url, ats_id="fi:CANDIDATEPORTAL:123"))

    assert read.title == "Business Intelligence Apprentice"
    assert [str(request.url) for request in httpx_mock.get_requests()] == [url]


@pytest.mark.parametrize(
    ("status", "word"), [(2, "expired"), (4, "deleted"), (5, "closed"), (6, "inactive")]
)
def test_status_the_site_shows_as_deleted_is_closed(httpx_mock, status: int, word: str) -> None:
    httpx_mock.add_response(url=PAGE_URL, text=_page(_posting(postingStatus=status)))

    with pytest.raises(PostingClosedError, match=f"is {word}"):
        _scraper().get_details(_job())


def test_posting_past_its_expiry_is_closed(httpx_mock) -> None:
    expiry = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    httpx_mock.add_response(
        url=PAGE_URL, text=_page(_posting(postingExpiryTimestampUTC=expiry))
    )

    with pytest.raises(PostingClosedError, match="expired on"):
        _scraper().get_details(_job())


def test_posting_before_its_expiry_is_live(httpx_mock) -> None:
    expiry = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    httpx_mock.add_response(
        url=PAGE_URL, text=_page(_posting(postingExpiryTimestampUTC=expiry))
    )

    assert _scraper().get_details(_job()).title == "Business Intelligence Apprentice"


@pytest.mark.parametrize("status", [0, 3])
def test_unknown_or_pending_status_is_a_failed_read(httpx_mock, status: int) -> None:
    httpx_mock.add_response(url=PAGE_URL, text=_page(_posting(postingStatus=status)))

    with pytest.raises(DetailFetchError, match=f"status {status}") as caught:
        _scraper().get_details(_job())

    assert caught.value.status_code == 200


def test_preview_posting_is_a_failed_read(httpx_mock) -> None:
    httpx_mock.add_response(url=PAGE_URL, text=_page(_posting(postingType=1)))

    with pytest.raises(DetailFetchError, match="type 1"):
        _scraper().get_details(_job())


def test_disabled_career_site_is_a_failed_read(httpx_mock) -> None:
    disabled = "https://jobs.dayforcehcm.com/en-GB/nvsgroup/CANDIDATEPORTAL/disabledSite"
    httpx_mock.add_response(url=PAGE_URL, status_code=307, headers={"Location": disabled})
    httpx_mock.add_response(url=disabled, text="<html>Site disabled</html>")

    with pytest.raises(DetailFetchError, match="disabled career site") as caught:
        _scraper().get_details(_job())

    assert caught.value.status_code == 200
    assert caught.value.url == PAGE_URL


def test_redirect_to_the_posting_locale_is_followed(httpx_mock) -> None:
    asked = PAGE_URL.replace("/en-GB/", "/en-US/")
    httpx_mock.add_response(url=asked, status_code=307, headers={"Location": PAGE_URL})
    httpx_mock.add_response(url=PAGE_URL, text=_page(_posting()))

    read = _scraper().get_details(_job(url=asked))

    assert read.title == "Business Intelligence Apprentice"


def test_timeout_after_locale_redirect_has_no_status(httpx_mock: HTTPXMock) -> None:
    asked = PAGE_URL.replace("/en-GB/", "/en-US/")
    httpx_mock.add_response(url=asked, status_code=307, headers={"Location": PAGE_URL})
    timeout = httpx.ReadTimeout("timed out")
    httpx_mock.add_exception(timeout, url=PAGE_URL)

    with pytest.raises(DetailFetchError) as caught:
        _scraper().get_details(_job(url=asked))

    assert caught.value.status_code is None
    assert caught.value.url == asked
    assert caught.value.__cause__ is timeout


def test_not_found_page_is_a_failed_read(httpx_mock) -> None:
    httpx_mock.add_response(url=PAGE_URL, status_code=404, text=_page(None))

    with pytest.raises(DetailFetchError) as caught:
        _scraper().get_details(_job())

    assert caught.value.status_code == 404


def test_page_of_another_posting_is_a_failed_read(httpx_mock) -> None:
    httpx_mock.add_response(url=PAGE_URL, text=_page(_posting(jobPostingId=1, postingStatus=4)))

    with pytest.raises(DetailFetchError, match="does not name the posting"):
        _scraper().get_details(_job())


def test_page_without_next_data_is_a_failed_read(httpx_mock) -> None:
    httpx_mock.add_response(url=PAGE_URL, text="<html>Just a moment...</html>")

    with pytest.raises(DetailFetchError, match="does not name the posting"):
        _scraper().get_details(_job())


def test_challenge_is_not_retried(httpx_mock) -> None:
    httpx_mock.add_response(
        url=PAGE_URL, status_code=403, headers={"cf-mitigated": "challenge"}, text="Just a moment..."
    )

    with pytest.raises(DetailFetchError) as caught:
        _scraper().get_details(_job())

    assert caught.value.status_code == 403
    assert len(httpx_mock.get_requests()) == 1


def test_transport_failure_has_no_status(httpx_mock) -> None:
    httpx_mock.add_exception(httpx.ConnectTimeout("timed out"), url=PAGE_URL)

    with pytest.raises(DetailFetchError) as caught:
        _scraper().get_details(_job())

    assert caught.value.status_code is None
    assert isinstance(caught.value.__cause__, httpx.ConnectTimeout)


def test_job_without_a_page_url_is_read_on_this_board(httpx_mock) -> None:
    built = "https://jobs.dayforcehcm.com/en-US/nvsgroup/CANDIDATEPORTAL/jobs/1272"
    httpx_mock.add_response(url=built, text=_page(_posting()))

    read = _scraper().get_details(_job(url="https://example.com/jobs/1272"))

    assert read.title == "Business Intelligence Apprentice"


def test_job_without_a_reference_sends_nothing(httpx_mock) -> None:
    with pytest.raises(DetailFetchError) as caught:
        _scraper().get_details(_job(url="https://example.com/", ats_id=None))

    assert caught.value.status_code is None
    assert httpx_mock.get_requests() == []


def test_get_description_reads_the_page(httpx_mock) -> None:
    httpx_mock.add_response(url=PAGE_URL, text=_page(_posting()))

    assert _scraper().get_description(_job()) == (
        "<p>About us</p>\n<p>Build reports & models.</p>"
    )


def test_get_description_is_none_for_a_closed_posting(httpx_mock) -> None:
    httpx_mock.add_response(url=PAGE_URL, text=_page(_posting(postingStatus=4)))

    assert _scraper().get_description(_job()) is None


def test_get_description_keeps_a_listed_description(httpx_mock) -> None:
    assert _scraper().get_description(_job(description="Listed.")) == "Listed."
    assert httpx_mock.get_requests() == []


def _text(httpx_mock: HTTPXMock, **content: str) -> str | None:
    httpx_mock.add_response(url=PAGE_URL, text=_page(_posting(jobPostingContent=content)))
    return _scraper().get_description(_job())


def test_an_image_given_as_data_leaves_room_for_the_text(httpx_mock) -> None:
    logo = f"<p><img alt='' style=\"width:9px\" src=\"data:image/png;base64,{'iVBO' * 20_000}\" /></p>"

    assert _text(httpx_mock, jobDescriptionHeader=logo, jobDescription="<p>Care for residents.</p>") == (
        "<p></p>\n<p>Care for residents.</p>"
    )


def test_styles_do_not_count_as_text(httpx_mock) -> None:
    style = "font-family:&quot;Open Sans&quot;;mso-list:l0 level1 lfo1;" * 20
    words = "".join(f'<li class="a" style="{style}">Duty {n}</li>' for n in range(200))

    text = _text(httpx_mock, jobDescription=f"<style>li {{color: red}}</style><!-- note --><ul>{words}</ul>")

    assert text == "<ul>" + "".join(f"<li>Duty {n}</li>" for n in range(200)) + "</ul>"


def test_links_pictures_and_list_numbers_stay(httpx_mock) -> None:
    text = _text(
        httpx_mock,
        jobDescription=(
            '<ol type="1" start="3" class="x"><li>See <a target="_blank" href="https://x.example/?a=1&amp;b=2">us</a>'
            '<br/></li></ol><img width="5" src="https://x.example/a.png" alt="Team"><p>5 < 6 and 7 > 2</p>'
        ),
    )

    assert text == (
        '<ol start="3"><li>See <a href="https://x.example/?a=1&b=2">us</a>'
        '<br></li></ol><img src="https://x.example/a.png" alt="Team"><p>5 < 6 and 7 > 2</p>'
    )


def test_a_text_of_pictures_given_as_data_alone_is_none(httpx_mock) -> None:
    encoded = f'<p><img src="data&#58;image/png;base64,{"iVBO" * 20_000}"></p><p>&nbsp;</p>'

    assert _text(httpx_mock, jobDescription=encoded) is None


def test_a_data_attribute_is_no_link(httpx_mock) -> None:
    text = _text(httpx_mock, jobDescription='<a data-href="https://x.example">us</a>')

    assert text == "<a>us</a>"


SITE = "https://jobs.dayforcehcm.com"
POSTING_URL = f"{SITE}/api/geo/nvsgroup/jobposting/nvsgroup/en-GB/88/1272"


def _listed(httpx_mock: HTTPXMock) -> tuple[DayforceScraper, Job]:
    """A scraper that has listed its board, and the job it lists."""
    httpx_mock.add_response(
        url=f"{SITE}/api/geo/nvsgroup/sitecontext/nvsgroup/CANDIDATEPORTAL/en-US",
        json={"isoCultureCodes": ["en-GB"], "jobBoardId": 88},
    )
    httpx_mock.add_response(url=f"{SITE}/api/auth/csrf", json={"csrfToken": "tok"})
    httpx_mock.add_response(
        url=f"{SITE}/api/geo/nvsgroup/jobposting/search",
        method="POST",
        json={"jobPostings": [_posting()], "maxCount": 1, "offset": 0},
    )
    scraper = _scraper()
    [job] = scraper.fetch()
    assert str(job.url) == PAGE_URL
    return scraper, job


def test_a_listed_posting_is_read_from_its_json_as_from_its_page(httpx_mock) -> None:
    scraper, job = _listed(httpx_mock)
    httpx_mock.add_response(url=POSTING_URL, json=_posting())
    httpx_mock.add_response(url=PAGE_URL, text=_page(_posting()))

    read = scraper.get_details(job)

    assert read.description == "<p>About us</p>\n<p>Build reports & models.</p>"
    assert [str(request.url) for request in httpx_mock.get_requests()][3:] == [POSTING_URL]
    page = _scraper().get_details(job)
    assert read.model_dump(exclude={"fetched_at"}) == page.model_dump(exclude={"fetched_at"})


@pytest.mark.parametrize(
    "answer",
    [
        {"status_code": 404, "json": {"title": "Not Found"}},
        {"status_code": 500},
        {"text": "<html></html>"},
        {"json": None},
        {"json": _posting(jobPostingId=1273)},
        {"json": _posting(jobTitle=" ")},
        {"json": _posting(postingType=1)},
        {"json": _posting(postingStatus=4)},
        {"json": _posting(postingStatus=3)},
        {"json": _posting(postingExpiryTimestampUTC="2026-01-01T00:00:00+00:00")},
    ],
)
def test_any_other_json_leaves_the_answer_to_the_page(httpx_mock, answer: dict[str, Any]) -> None:
    scraper, job = _listed(httpx_mock)
    httpx_mock.add_response(url=POSTING_URL, **answer)
    httpx_mock.add_response(url=PAGE_URL, status_code=404)

    with pytest.raises(DetailFetchError) as failed:
        scraper.get_details(job)

    assert failed.value.status_code == 404
    assert failed.value.url == PAGE_URL


def test_a_lost_json_answer_leaves_the_answer_to_the_page(httpx_mock) -> None:
    scraper, job = _listed(httpx_mock)
    httpx_mock.add_exception(httpx.ReadTimeout("slow"), url=POSTING_URL)
    httpx_mock.add_response(url=PAGE_URL, text=_page(_posting(postingStatus=5)))

    with pytest.raises(PostingClosedError):
        scraper.get_details(job)


def test_a_job_of_another_board_is_read_from_its_page(httpx_mock) -> None:
    scraper, _ = _listed(httpx_mock)
    url = f"{SITE}/en-GB/nvsgroup/OTHERPORTAL/jobs/1272"
    httpx_mock.add_response(url=url, text=_page(_posting()))

    assert scraper.get_details(_job(url)).title == "Business Intelligence Apprentice"


def test_a_site_turned_off_since_is_read_from_its_page(httpx_mock) -> None:
    scraper, job = _listed(httpx_mock)
    httpx_mock.add_response(
        url=f"{SITE}/api/geo/nvsgroup/sitecontext/nvsgroup/CANDIDATEPORTAL/en-US",
        json={"isoCultureCodes": ["en-GB"], "jobBoardId": 88, "isDisabled": True},
    )
    assert scraper.fetch() == []
    httpx_mock.add_response(url=PAGE_URL, status_code=302, headers={"Location": f"{SITE}/disabledSite"})
    httpx_mock.add_response(url=f"{SITE}/disabledSite", text="<html></html>")

    with pytest.raises(DetailFetchError, match="a disabled career site"):
        scraper.get_details(job)
