"""Phenom ``get_details`` on recorded job pages of www.jobs-ups.com: a live
posting, a removed one (410) and failures. The bot challenge and the closed
``postingStatus`` are synthesized: neither was seen live. ``ups_removed_410.html``
is the page a removed posting answered on 2026-12-15, trimmed: its page data
keeps the order and size that put ``jobDetail`` past the start of the body a
``DetailFetchError`` keeps."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from ats_scrapers.exceptions import DETAIL_BODY_LIMIT, DetailFetchError, PostingClosedError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers import PhenomScraper
from ats_scrapers.scrapers.phenom import NO_JOB

FIXTURES = Path(__file__).parent / "fixtures" / "phenom_details"

UPS = "https://www.jobs-ups.com"
LIVE_ID = "R26030511"
LIVE_PAGE = f"{UPS}/us/en/job/{LIVE_ID}"
CLOSED_ID = "R24036417"
CLOSED_PAGE = f"{UPS}/us/en/job/{CLOSED_ID}"
LIVE_TITLE = "Americas Region Marketing Strategy Summer 2027 Intern (Evergreen)"


def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text()


def _job(url: str = LIVE_PAGE, ats_id: str | None = LIVE_ID, own_link: str | None = None) -> Job:
    """A job as a caller holds it from an earlier listing: ``own_link`` is
    the link its listing row gave, when it gave one."""
    return Job(
        url=url,
        title="Marketing Intern",
        company="UPS",
        ats_type=ATSType.PHENOM,
        ats_id=ats_id,
        location="Atlanta",
        raw={"jobUrl": own_link} if own_link else None,
    )


@pytest.mark.parametrize(
    ("known", "expected"),
    [
        (datetime(2018, 9, 1, tzinfo=UTC), None),
        (datetime(2026, 8, 30, tzinfo=UTC), datetime(2026, 8, 30, tzinfo=UTC)),
    ],
)
def test_a_page_clears_only_the_date_it_refutes(httpx_mock, known, expected) -> None:
    page = _fixture("ups_live.html").replace('"postedDate":"2026-', '"postedDate":"2018-')
    httpx_mock.add_response(url=LIVE_PAGE, text=page)
    job = _job().model_copy(update={"posted_at": known})

    assert PhenomScraper(UPS).get_details(job).posted_at == expected


def test_live_posting_is_returned_filled(httpx_mock) -> None:
    httpx_mock.add_response(url=LIVE_PAGE, text=_fixture("ups_live.html"))
    job = _job()
    before = job.model_copy(deep=True)

    result = PhenomScraper(UPS).get_details(job)

    assert result.title == LIVE_TITLE
    assert result.location == "ATLANTA, Georgia, United States of America"
    assert result.department == "Marketing"
    assert result.requisition_id == "UPBUPSGLOBALR26030511EXTERNALENUS"
    assert result.posted_at == datetime(2026, 9, 1, tzinfo=UTC)
    assert result.raw == {
        "category": "Marketing",
        "jobFamily": "MKT - Default",
        "jobSeqNo": "UPBUPSGLOBALR26030511EXTERNALENUS",
    }
    assert result.description is not None
    assert result.description.startswith("**Before you apply to a job, select your language")
    assert "**Job Description:**\n\nThis position provides direct support" in result.description
    assert "<p" not in result.description
    assert result.fetched_at is not None
    assert (str(result.url), result.company, result.ats_id) == (LIVE_PAGE, "UPS", LIVE_ID)
    assert result.global_id == job.global_id
    assert job == before
    [request] = httpx_mock.get_requests()
    assert request.method == "GET"
    assert "ats-scrapers" in request.headers["user-agent"]


def test_the_page_path_comes_from_the_job_link(httpx_mock) -> None:
    """The scraper was not told the site's locale: the link carries it."""
    httpx_mock.add_response(url=f"{UPS}/global/en/job/{LIVE_ID}", text=_fixture("ups_live.html"))
    job = _job(url=f"{UPS}/global/en/job/{LIVE_ID}/Americas-Region-Marketing-Strategy-Intern")

    assert PhenomScraper(UPS).get_details(job).title == LIVE_TITLE


def test_a_link_without_a_site_path_uses_the_scrapers(httpx_mock) -> None:
    httpx_mock.add_response(url=f"{UPS}/ca/en/job/{LIVE_ID}", text=_fixture("ups_live.html"))
    scraper = PhenomScraper(UPS, locale="en_ca", country="ca")

    assert scraper.get_details(_job(url=f"{UPS}/job/{LIVE_ID}")).title == LIVE_TITLE


def test_the_posting_id_comes_from_the_link_when_the_job_has_none(httpx_mock) -> None:
    httpx_mock.add_response(url=LIVE_PAGE, text=_fixture("ups_live.html"))

    result = PhenomScraper(UPS).get_details(_job(url=f"{LIVE_PAGE}/slug", ats_id=None))

    assert result.title == LIVE_TITLE


def test_the_links_posting_id_wins_over_a_stale_ats_id(httpx_mock) -> None:
    httpx_mock.add_response(url=LIVE_PAGE, text=_fixture("ups_live.html"))

    result = PhenomScraper(UPS).get_details(_job(ats_id="R00000000"))

    assert result.title == LIVE_TITLE


def test_the_callers_raw_fields_are_kept(httpx_mock) -> None:
    httpx_mock.add_response(url=LIVE_PAGE, text=_fixture("ups_live.html"))
    job = _job().model_copy(update={"raw": {"from_listing": "kept"}})

    result = PhenomScraper(UPS).get_details(job)

    assert result.raw is not None
    assert result.raw["from_listing"] == "kept"
    assert "jobSeqNo" in result.raw


def test_a_job_without_a_posting_id_is_not_requested(httpx_mock) -> None:
    with pytest.raises(DetailFetchError) as excinfo:
        PhenomScraper(UPS).get_details(_job(url=f"{UPS}/us/en/search-results", ats_id=None))

    assert excinfo.value.status_code is None
    assert httpx_mock.get_requests() == []


@pytest.mark.parametrize("own_link", [f"/us/en/job/{CLOSED_ID}", f"{CLOSED_PAGE}/Driver-Helper"])
def test_a_removed_postings_410_page_at_its_own_link_is_a_closed_posting(httpx_mock, own_link) -> None:
    page = _fixture("ups_removed_410.html")
    assert page.index('"hits":0') > DETAIL_BODY_LIMIT
    httpx_mock.add_response(url=CLOSED_PAGE, status_code=410, text=page)

    with pytest.raises(PostingClosedError, match="410"):
        PhenomScraper(UPS).get_details(_job(url=CLOSED_PAGE, ats_id=CLOSED_ID, own_link=own_link))


def test_a_410_at_a_link_built_from_the_scrapers_site_path_is_not_taken_for_closed(httpx_mock) -> None:
    """A row without a link of its own gets one under the scraper's
    /{country}/{lang}, where a live posting can be missing."""
    httpx_mock.add_response(
        url=f"{UPS}/us/en/search-results",
        text='<html><script>window.config = {"csrfToken":"tok"};</script></html>',
    )
    httpx_mock.add_response(
        url=f"{UPS}/widgets",
        json={"refineSearch": {"data": {"jobs": [{"jobId": CLOSED_ID, "title": "Driver Helper"}], "totalHits": 1}}},
    )
    scraper = PhenomScraper(UPS, include_descriptions=False)
    [listed] = scraper.fetch()
    assert str(listed.url) == CLOSED_PAGE
    httpx_mock.add_response(url=CLOSED_PAGE, status_code=410, text=_fixture("ups_removed_410.html"))

    with pytest.raises(DetailFetchError) as excinfo:
        scraper.get_details(listed)

    assert excinfo.value.status_code == 410
    assert excinfo.value.error_code == NO_JOB


def test_a_redirected_410_with_no_job_carries_no_code(httpx_mock) -> None:
    moved = f"{UPS}/gb/en/job/{CLOSED_ID}"
    httpx_mock.add_response(url=CLOSED_PAGE, status_code=301, headers={"Location": moved})
    httpx_mock.add_response(url=moved, status_code=410, text=_fixture("ups_removed_410.html"))

    with pytest.raises(DetailFetchError) as excinfo:
        PhenomScraper(UPS).get_details(_job(url=CLOSED_PAGE, ats_id=CLOSED_ID))

    assert excinfo.value.status_code == 410
    assert excinfo.value.error_code is None


@pytest.mark.parametrize("own_link", [f"/ca/en/job/{CLOSED_ID}", f"/us/en/job/{LIVE_ID}", "/job/R24036417"])
def test_a_410_away_from_the_rows_own_link_is_not_taken_for_closed(httpx_mock, own_link) -> None:
    httpx_mock.add_response(url=CLOSED_PAGE, status_code=410, text=_fixture("ups_removed_410.html"))

    with pytest.raises(DetailFetchError) as excinfo:
        PhenomScraper(UPS).get_details(_job(url=CLOSED_PAGE, ats_id=CLOSED_ID, own_link=own_link))

    assert excinfo.value.status_code == 410


def test_a_410_under_the_scrapers_own_path_is_not_taken_for_closed(httpx_mock) -> None:
    """The link names no site path: a live posting not published under the
    scraper's answers the same page."""
    httpx_mock.add_response(
        url=f"{UPS}/ca/en/job/{CLOSED_ID}", status_code=410, text=_fixture("ups_removed_410.html")
    )
    scraper = PhenomScraper(UPS, locale="en_ca", country="ca")

    with pytest.raises(DetailFetchError) as excinfo:
        scraper.get_details(_job(url=f"{UPS}/job/{CLOSED_ID}", ats_id=CLOSED_ID, own_link=f"/job/{CLOSED_ID}"))

    assert excinfo.value.status_code == 410
    assert excinfo.value.url == f"{UPS}/ca/en/job/{CLOSED_ID}"
    assert excinfo.value.error_code is None


@pytest.mark.parametrize(
    "page",
    ["Gone", _fixture("ups_live.html"), _fixture("incapsula_challenge.html")],
    ids=["no-page-data", "a-job", "challenge"],
)
def test_a_410_whose_page_holds_no_empty_job_detail_is_a_failure(httpx_mock, page) -> None:
    httpx_mock.add_response(url=CLOSED_PAGE, status_code=410, text=page)

    with pytest.raises(DetailFetchError) as excinfo:
        PhenomScraper(UPS).get_details(_job(url=CLOSED_PAGE, ats_id=CLOSED_ID, own_link=CLOSED_PAGE))

    assert excinfo.value.status_code == 410
    assert excinfo.value.error_code is None


def test_a_closed_posting_status_is_a_closed_posting(httpx_mock) -> None:
    page = _fixture("ups_live.html").replace('"postingStatus":"OPEN"', '"postingStatus":"CLOSED"')
    httpx_mock.add_response(url=LIVE_PAGE, text=page)

    with pytest.raises(PostingClosedError, match="CLOSED"):
        PhenomScraper(UPS).get_details(_job())


def test_a_closed_posting_status_without_a_title_is_still_closed(httpx_mock) -> None:
    page = (
        _fixture("ups_live.html")
        .replace('"postingStatus":"OPEN"', '"postingStatus":"EXPIRED"')
        .replace(f'"title":"{LIVE_TITLE}"', '"title":""', 1)
    )
    httpx_mock.add_response(url=LIVE_PAGE, text=page)

    with pytest.raises(PostingClosedError, match="EXPIRED"):
        PhenomScraper(UPS).get_details(_job())


def test_the_filled_notice_alone_is_not_a_closed_posting(httpx_mock) -> None:
    """Every job page carries the notice in its markup, the live one included."""
    page = _fixture("ups_live.html")
    assert "the job you are trying to apply for has been filled" in page
    httpx_mock.add_response(url=LIVE_PAGE, text=page)

    assert PhenomScraper(UPS).get_details(_job()).title == LIVE_TITLE


@pytest.mark.parametrize(
    "page",
    [
        _fixture("ups_closed.html"),
        _fixture("ups_live.html").replace(f'"jobId":"{LIVE_ID}"', '"jobId":"R1"'),
        "<html><body>Maintenance</body></html>",
    ],
    ids=["no-job", "another-job", "no-page-data"],
)
def test_a_200_without_the_posting_is_not_taken_for_closed(httpx_mock, page) -> None:
    httpx_mock.add_response(url=LIVE_PAGE, text=page)

    with pytest.raises(DetailFetchError, match="without the posting") as excinfo:
        PhenomScraper(UPS).get_details(_job())

    assert excinfo.value.status_code == 200


def test_a_redirect_away_from_the_posting_is_not_taken_for_closed(httpx_mock) -> None:
    search = f"{UPS}/us/en/search-results"
    httpx_mock.add_response(url=LIVE_PAGE, status_code=302, headers={"Location": search})
    httpx_mock.add_response(url=search, text="<html><script>phApp.ddo = {};</script></html>")

    with pytest.raises(DetailFetchError, match=f"at {search}") as excinfo:
        PhenomScraper(UPS).get_details(_job())

    assert excinfo.value.status_code == 200


def test_a_bot_challenge_is_a_failure(httpx_mock) -> None:
    httpx_mock.add_response(url=LIVE_PAGE, text=_fixture("incapsula_challenge.html"))

    with pytest.raises(DetailFetchError, match="Incapsula") as excinfo:
        PhenomScraper(UPS).get_details(_job())

    assert excinfo.value.status_code == 200
    assert excinfo.value.body is not None
    assert "_Incapsula_Resource" in excinfo.value.body


@pytest.mark.parametrize(
    ("status", "body"),
    [(429, "Too Many Requests"), (503, "Service Unavailable"), (403, "Access Denied")],
)
def test_a_failed_answer_carries_status_and_body(httpx_mock, status, body) -> None:
    httpx_mock.add_response(url=LIVE_PAGE, status_code=status, text=body)

    with pytest.raises(DetailFetchError) as excinfo:
        PhenomScraper(UPS).get_details(_job())

    assert excinfo.value.status_code == status
    assert excinfo.value.body == body
    assert len(httpx_mock.get_requests()) == 1


def test_a_transport_error_has_no_status(httpx_mock) -> None:
    httpx_mock.add_exception(httpx.ConnectTimeout("timed out"), url=LIVE_PAGE)

    with pytest.raises(DetailFetchError) as excinfo:
        PhenomScraper(UPS).get_details(_job())

    assert excinfo.value.status_code is None
    assert isinstance(excinfo.value.__cause__, httpx.ConnectTimeout)


def test_requests_go_through_the_scrapers_transport() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, text=_fixture("ups_live.html"))

    scraper = PhenomScraper(UPS)
    scraper.transport = httpx.MockTransport(handler)

    assert scraper.get_details(_job()).title == LIVE_TITLE
    assert seen == [LIVE_PAGE]


def test_an_async_only_transport_is_left_to_its_loop(httpx_mock) -> None:
    class AsyncOnly(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            raise AssertionError("a synchronous detail read must not drive it")

    httpx_mock.add_response(url=LIVE_PAGE, text=_fixture("ups_live.html"))
    scraper = PhenomScraper(UPS)
    scraper.transport = AsyncOnly()

    assert scraper.get_details(_job()).title == LIVE_TITLE


def test_a_posting_without_a_title_is_not_live(httpx_mock) -> None:
    page = _fixture("ups_live.html").replace(f'"title":"{LIVE_TITLE}"', '"title":""', 1)
    httpx_mock.add_response(url=LIVE_PAGE, text=page)

    with pytest.raises(DetailFetchError) as caught:
        PhenomScraper(UPS).get_details(_job())

    assert caught.value.status_code == 200
    assert not isinstance(caught.value, PostingClosedError)


def test_a_posting_the_parser_cannot_read_is_a_failure(httpx_mock, monkeypatch) -> None:
    httpx_mock.add_response(url=LIVE_PAGE, text=_fixture("ups_live.html"))

    def broken(self: PhenomScraper, item: object) -> None:
        raise AttributeError("'list' object has no attribute 'get'")

    monkeypatch.setattr(PhenomScraper, "_parse_job", broken)

    with pytest.raises(DetailFetchError, match="malformed") as caught:
        PhenomScraper(UPS).get_details(_job())

    assert caught.value.status_code == 200


def test_get_description_still_reads_the_posting_widget(httpx_mock) -> None:
    httpx_mock.add_response(url=f"{UPS}/us/en/search-results", text="<html></html>")
    httpx_mock.add_response(
        url=f"{UPS}/widgets",
        match_json={
            "lang": "en_us",
            "deviceType": "desktop",
            "country": "us",
            "pageName": "job",
            "ddoKey": "jobDetail",
            "jobId": LIVE_ID,
        },
        json={"jobDetail": {"status": 200, "hits": 1, "data": {"job": {
            "jobId": LIVE_ID, "description": "<p>Build &amp; ship.</p>",
        }}}},
    )

    assert PhenomScraper(UPS).get_description(_job()) == "Build & ship."
