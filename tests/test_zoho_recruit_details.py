"""Zoho Recruit responses from 2026-12-17, trimmed to the job and notices.

AgileEngine 248544000267261101 supplied the head and embedded record at
both public URLs. The same id on 1ddn gave the notice from AgileEngine
248544000267106185. A missing AgileEngine portal gave the page title.
The French notice is from ABna 397323000021239148. Quality Maintenance
listed six jobs. Five served the same apology page.
"""

from __future__ import annotations

import html
import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from pytest_httpx import HTTPXMock

from ats_scrapers.exceptions import CompanyNotFoundError, DetailFetchError, PostingClosedError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers.zoho_recruit import ZohoRecruitScraper

FIXTURES = Path(__file__).parent / "fixtures" / "zoho_recruit_details"
PORTAL = "https://agileengine.zohorecruit.com/jobs/Careers"
LIVE_ID = "248544000267261101"
PAGE = f"{PORTAL}/{LIVE_ID}"
PUBLIC = f"{PAGE}/Full-Stack-Engineer-ID105577?source=CareerSite"
QUALITY = "https://qualitymaintenance.zohorecruit.com/jobs/Careers"
QUALITY_LIVE = "22356000004435001"
QUALITY_CLOSED = (
    "22356000001649156", "22356000000516215", "22356000000985153",
    "22356000000516236", "22356000000717032",
)
UUID = "0190b3a0-1c2d-7e3f-8a4b-5c6d7e8f9a0b"


def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _listing() -> str:
    data = [{"id": LIVE_ID, "Posting_Title": "Full Stack Engineer ID105577"}]
    return f'<input type="hidden" id="jobs" value="{html.escape(json.dumps(data))}">'


def _job(url: str = PAGE, ats_id: str | None = LIVE_ID, **extra: object) -> Job:
    return Job(
        url=url,
        ats_type=ATSType.ZOHO_RECRUIT,
        ats_id=ats_id,
        uuid=UUID,
        company="AgileEngine",
        title="Engineer",
        **extra,
    )


@pytest.mark.parametrize("url", [PAGE, PUBLIC])
def test_live_posting_returns_a_filled_copy(httpx_mock, url: str) -> None:
    httpx_mock.add_response(url=url, text=_fixture("live_head.html") + _fixture("live.html"))
    job = _job(url, description="Listed.", location="Accra", country_iso="GH")
    before = job.model_dump()

    result = ZohoRecruitScraper(PORTAL, include_descriptions=False).get_details(job)

    assert job.model_dump() == before
    assert result.uuid == UUID
    assert result.ats_id == LIVE_ID
    assert result.title == "Full Stack Engineer ID105577"
    assert result.company == "AgileEngine"
    assert result.location == "Viña del Mar, Valparaíso, Chile"
    assert result.country_iso is None
    assert result.description.startswith("AgileEngine is an Inc. 5000 company")
    assert result.posted_at == datetime(2026, 12, 11, tzinfo=UTC)
    assert result.employment_type == "FULL_TIME"
    assert result.raw == {"industry": "IT Services"}
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.parametrize("remote", [False, True])
def test_remote_flag_replaces_attendance_at_the_same_place(httpx_mock, remote: bool) -> None:
    page = _fixture("live.html").replace(":false", f":{str(remote).lower()}")
    httpx_mock.add_response(url=PAGE, text=page)
    job = _job(location="Viña del Mar, Valparaíso, Chile", is_remote=not remote, workplace_type="remote")

    result = ZohoRecruitScraper(PORTAL).get_details(job)

    assert result.is_remote is remote
    assert result.workplace_type is None


def test_full_time_replaces_an_internship(httpx_mock) -> None:
    httpx_mock.add_response(url=PAGE, text=_fixture("live.html"))
    job = _job(employment_type="INTERN", engagement_type="internship", commitment="Internship")

    result = ZohoRecruitScraper(PORTAL).get_details(job)

    assert result.employment_type == "FULL_TIME"
    assert result.commitment == "Full time"
    assert result.engagement_type is None
    assert job.engagement_type == "internship"


def test_missing_job_type_keeps_the_known_engagement(httpx_mock) -> None:
    page = _fixture("live.html").replace(r'\x22Job_Type\x22:\x22Full time\x22,', "")
    httpx_mock.add_response(url=PAGE, text=page)
    job = _job(engagement_type="internship", commitment="Internship")

    result = ZohoRecruitScraper(PORTAL).get_details(job)

    assert result.engagement_type == "internship"
    assert result.commitment == "Internship"


def test_posting_on_an_employers_domain_is_read_by_url(httpx_mock) -> None:
    portal = "https://careers.example.com/jobs/Vacancies"
    url = f"{portal}/{LIVE_ID}"
    httpx_mock.add_response(url=url, text=_fixture("live.html"))

    result = ZohoRecruitScraper(portal).get_details(_job(url, ats_id=None))

    assert str(result.url) == url
    assert result.ats_id == LIVE_ID


@pytest.mark.parametrize("original", [PORTAL, QUALITY.replace("Careers", "Vacancies")])
def test_redirected_listing_uses_the_serving_portal_for_every_job(httpx_mock, original: str) -> None:
    target = f"{QUALITY}/?lang=en"
    httpx_mock.add_response(url=original, status_code=302, headers={"Location": target})
    httpx_mock.add_response(url=target, text=_fixture("quality_listing.html"))
    scraper = ZohoRecruitScraper(original, include_descriptions=False)

    jobs = scraper.fetch()

    assert [str(job.url) for job in jobs] == [f"{QUALITY}/{key}" for key in (QUALITY_LIVE, *QUALITY_CLOSED)]
    with pytest.raises(DetailFetchError):
        scraper.get_details(jobs[0])
    assert [str(r.url) for r in httpx_mock.get_requests()] == [original, target]


def test_stored_job_can_only_be_closed_on_the_serving_portal(httpx_mock) -> None:
    httpx_mock.add_response(url=PORTAL, status_code=302, headers={"Location": QUALITY})
    httpx_mock.add_response(url=QUALITY, text=_fixture("quality_listing.html"))
    listed = ZohoRecruitScraper(PORTAL, include_descriptions=False).fetch()[1]
    job = Job(
        url=listed.url, title=listed.title, company=listed.company,
        ats_type=listed.ats_type, ats_id=listed.ats_id, location=listed.location,
    )

    with pytest.raises(DetailFetchError) as caught:
        ZohoRecruitScraper(PORTAL).get_details(job)

    assert caught.value.status_code is None
    assert [str(r.url) for r in httpx_mock.get_requests()] == [PORTAL, QUALITY]
    url = f"{QUALITY}/{QUALITY_CLOSED[0]}"
    httpx_mock.add_response(url=url, text=_fixture("quality_closed.html"))
    with pytest.raises(PostingClosedError):
        ZohoRecruitScraper(QUALITY).get_details(job)
    assert [str(r.url) for r in httpx_mock.get_requests()] == [PORTAL, QUALITY, url]


def test_redirected_listing_reads_missing_descriptions_on_the_serving_portal(httpx_mock) -> None:
    original = PORTAL.replace("Careers", "Vacancies")
    httpx_mock.add_response(url=original, status_code=302, headers={"Location": PORTAL})
    httpx_mock.add_response(url=PORTAL, text=_listing())
    httpx_mock.add_response(url=PAGE, text=_fixture("live.html"))

    [job] = ZohoRecruitScraper(original).fetch()

    assert str(job.url) == PAGE
    assert job.description and job.description.startswith("AgileEngine is an Inc.")
    assert [str(r.url) for r in httpx_mock.get_requests()] == [original, PORTAL, PAGE]


def test_a_canonical_link_does_not_trigger_a_second_request(httpx_mock) -> None:
    httpx_mock.add_response(url=PAGE, text=_fixture("live_head.html"))

    with pytest.raises(DetailFetchError) as caught:
        ZohoRecruitScraper(PORTAL).get_details(_job())

    assert caught.value.status_code == 200
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.parametrize(
    ("url", "fixture"),
    [
        (f"{PORTAL}/248544000267106185", "closed.html"),
        ("https://abnaconseils.zohorecruit.com/jobs/Postes-disponibles-chez-ABna/397323000021239148",
         "closed_fr.html"),
    ],
)
def test_job_unavailable_notice_is_closed(httpx_mock, url: str, fixture: str) -> None:
    httpx_mock.add_response(url=url, text=_fixture(fixture))
    portal, job_id = url.rsplit("/", 1)

    with pytest.raises(PostingClosedError, match="no longer available"):
        ZohoRecruitScraper(portal).get_details(_job(url, job_id, description="Listed."))


@pytest.fixture(params=[
    "",
    '<style media="print">.primarybtn { display: none }</style>',
    "<style>@media (max-width: 600px) { .primarybtn { visibility: hidden } }</style>",
], ids=["original", "print", "small-screen"])
def quality_closed(request: pytest.FixtureRequest) -> str:
    return _fixture("quality_closed.html").replace("</head>", f"{request.param}</head>")


def test_quality_maintenance_listing_keeps_only_the_live_posting(
    httpx_mock: HTTPXMock, quality_closed: str,
) -> None:
    httpx_mock.add_response(url=QUALITY, text=_fixture("quality_listing.html"))
    httpx_mock.add_response(url=f"{QUALITY}/{QUALITY_LIVE}", text=_fixture("quality_live.html"))
    for job_id in QUALITY_CLOSED:
        httpx_mock.add_response(url=f"{QUALITY}/{job_id}", text=quality_closed)

    [job] = ZohoRecruitScraper(QUALITY).fetch()

    assert job.ats_id == QUALITY_LIVE
    assert job.description and "cleaning crew" in job.description
    assert job.raw == {"industry": "Janitor"}
    assert len(httpx_mock.get_requests()) == 7


def test_quality_maintenance_description_reports_the_closed_postings(
    httpx_mock: HTTPXMock, quality_closed: str,
) -> None:
    httpx_mock.add_response(url=QUALITY, text=_fixture("quality_listing.html"))
    scraper = ZohoRecruitScraper(QUALITY, include_descriptions=False)
    jobs = scraper.fetch()
    assert [job.ats_id for job in jobs] == [QUALITY_LIVE, *QUALITY_CLOSED]
    assert len(httpx_mock.get_requests()) == 1
    for job in jobs[1:]:
        httpx_mock.add_response(url=str(job.url), text=quality_closed)
        with pytest.raises(PostingClosedError):
            scraper.get_description(job)


@pytest.mark.parametrize("title", ["Quality Maintenance", "Scheduled Maintenance", "Apply Services"])
def test_employer_title_cannot_veto_a_closed_posting(httpx_mock, title: str) -> None:
    url = f"{QUALITY}/{QUALITY_CLOSED[0]}"
    page = _fixture("quality_closed.html").replace("Quality Maintenance", title)
    httpx_mock.add_response(url=url, text=page)

    with pytest.raises(PostingClosedError):
        ZohoRecruitScraper(QUALITY).get_details(_job(url, QUALITY_CLOSED[0]))


def test_employer_name_is_not_a_platform_status(httpx_mock) -> None:
    notice = '<p role="status">Quality Maintenance</p>'
    page = _fixture("quality_closed.html").replace("</div>", notice + "</div>")
    httpx_mock.add_response(url=PAGE, text=page)

    with pytest.raises(PostingClosedError):
        ZohoRecruitScraper(PORTAL).get_details(_job())


@pytest.mark.parametrize(
    "notice",
    [
        "<p>Zoho Recruit is undergoing scheduled maintenance.</p>",
        '<p role="status">Maintenance in progress.</p>',
    ],
)
def test_platform_maintenance_status_vetoes_a_closed_posting(httpx_mock, notice: str) -> None:
    page = _fixture("quality_closed.html").replace("</div>", notice + "</div>")
    httpx_mock.add_response(url=PAGE, text=page)

    with pytest.raises(DetailFetchError) as caught:
        ZohoRecruitScraper(PORTAL).get_details(_job())

    assert caught.value.status_code == 200


def test_unavailable_is_relative_to_the_configured_board(httpx_mock) -> None:
    other = "https://1ddn.zohorecruit.com/jobs/Careers"
    url = f"{other}/{LIVE_ID}"
    httpx_mock.add_response(url=PAGE, text=_fixture("live.html"))
    httpx_mock.add_response(url=url, text=_fixture("closed.html"))

    assert ZohoRecruitScraper(PORTAL).get_details(_job()).ats_id == LIVE_ID
    with pytest.raises(DetailFetchError):
        ZohoRecruitScraper(other).get_details(_job())
    with pytest.raises(PostingClosedError):
        ZohoRecruitScraper(other).get_details(_job(url))
    assert [str(r.url) for r in httpx_mock.get_requests()] == [PAGE, url]


@pytest.mark.parametrize(
    "wrapper",
    [
        "<template>{}</template>",
        "<noscript>{}</noscript>",
        "<!-- {} -->",
        "<script>{}</script>",
        "<head>{}</head>",
        "<dialog>{}</dialog>",
        "<style>.sorry-block {{display: none}}</style>{}",
        "<style>.panel {{visibility:hidden}}</style><div class='panel'>{}</div>",
        "<div hidden>{}</div>",
        '<div class="hidden">{}</div>',
        '<div aria-hidden="true">{}</div>',
        '<div style="display: none !important">{}</div>',
        '<div style="visibility:hidden">{}</div>',
    ],
)
def test_hidden_notice_cannot_close_a_posting(httpx_mock, wrapper: str) -> None:
    hidden = wrapper.format(_fixture("closed.html"))
    httpx_mock.add_response(url=PAGE, text=hidden)
    httpx_mock.add_response(url=PAGE, text=_fixture("live_head.html") + hidden)
    httpx_mock.add_response(url=PAGE, text=_fixture("live.html") + hidden)
    scraper = ZohoRecruitScraper(PORTAL)

    for _ in range(2):
        with pytest.raises(DetailFetchError) as caught:
            scraper.get_details(_job())
        assert caught.value.status_code == 200
    assert scraper.get_details(_job()).ats_id == LIVE_ID


@pytest.mark.parametrize(
    "page",
    [
        "<dialog>" + _fixture("closed.html") + "</dialog>",
        "<style>.sorry-block { display: none !important }</style>" + _fixture("closed.html"),
        "<template><title>Page does not exist</title></template>",
        "<div hidden><title>Page does not exist</title></div>",
        _fixture("closed.html") + "<p>Applications are currently on hold.</p>",
        _fixture("closed.html").replace("</div>", "<p>Applications on hold</p></div>"),
        "<h1>Maintenance in progress</h1>" + _fixture("closed.html"),
        "<title>Just a moment...</title>" + _fixture("closed.html"),
        '<form id="challenge-form"></form>' + _fixture("closed.html"),
        '<div class="cf-turnstile"></div>' + _fixture("closed.html"),
        '<div id="cf-chl-widget"></div>' + _fixture("closed.html"),
        "<h1>Checking your browser</h1>" + _fixture("closed.html"),
        "<h1>Full Stack Engineer</h1>" + _fixture("closed.html"),
        _fixture("closed.html") + "<a href='/apply'>Apply now</a>",
    ],
)
def test_an_ambiguous_page_is_dropped_from_the_listing_but_inconclusive_for_details(
    httpx_mock: HTTPXMock, page: str,
) -> None:
    httpx_mock.add_response(url=PORTAL, text=_listing())
    httpx_mock.add_response(url=PAGE, text=page, is_reusable=True)
    scraper = ZohoRecruitScraper(PORTAL)

    assert scraper.fetch() == []
    error = CompanyNotFoundError if "Page does not exist" in page else PostingClosedError
    with pytest.raises(error):
        scraper.get_description(_job())
    with pytest.raises(DetailFetchError) as caught:
        scraper.get_details(_job())

    assert caught.value.status_code == 200


def test_inactive_markup_is_ignored_when_reading_a_visible_notice(httpx_mock) -> None:
    hidden = "<script>var msg = 'Apply now';</script><template><h1>Maintenance</h1></template>"
    httpx_mock.add_response(url=PAGE, text=hidden + _fixture("closed.html"))

    with pytest.raises(PostingClosedError):
        ZohoRecruitScraper(PORTAL).get_details(_job())


@pytest.mark.parametrize(
    "page",
    [
        _fixture("missing_portal.html"),
        '<div class="sorry-block"><h4>This page is temporarily unavailable.</h4></div>',
        "<p>This job posting is no longer available.</p>",
        _fixture("closed.html").replace("<h4>", "<h4 hidden>"),
        _fixture("closed.html").replace("<h4>", "<h4><span hidden>").replace("</h4>", "</span></h4>"),
        _fixture("closed.html") + '<div class="sorry-block"><h4>Try later</h4></div>',
        _fixture("live_head.html") + _fixture("closed.html"),
        _fixture("live.html").replace(LIVE_ID, "9002"),
        _fixture("live.html").replace("Full Stack Engineer ID105577", ""),
        _fixture("live.html").replace("true", "false"),
        _fixture("live.html").replace("true", "null"),
        _fixture("live.html").replace("[{", r"[{\x22error\x22:true,"),
        _fixture("live.html").replace("}]", "},{}]"),
        "<script>var jobs = JSON.parse('broken');</script>",
    ],
)
def test_page_without_a_clear_answer_is_a_failed_read(httpx_mock, page: str) -> None:
    httpx_mock.add_response(url=PAGE, text=page)

    with pytest.raises(DetailFetchError) as caught:
        ZohoRecruitScraper(PORTAL).get_details(_job())

    assert caught.value.status_code == 200
    assert caught.value.url == PAGE
    assert caught.value.body == page


@pytest.mark.parametrize("status", [302, 403, 404, 410, 429, 503])
def test_failed_read_is_sent_once(httpx_mock, status: int) -> None:
    httpx_mock.add_response(
        url=PAGE, status_code=status, headers={"Location": f"{PAGE}?lang=en"}, text=_fixture("closed.html")
    )

    with pytest.raises(DetailFetchError) as caught:
        ZohoRecruitScraper(PORTAL).get_details(_job())

    assert caught.value.status_code == status
    assert caught.value.body == _fixture("closed.html")
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.parametrize(
    "error", [httpx.ReadTimeout("timed out"), httpx.InvalidURL("bad URL"), ValueError("proxy")]
)
def test_transport_failure_has_no_status(httpx_mock, error: Exception) -> None:
    httpx_mock.add_exception(error, url=PAGE)

    with pytest.raises(DetailFetchError) as caught:
        ZohoRecruitScraper(PORTAL).get_details(_job())

    assert caught.value.status_code is None
    assert caught.value.__cause__ is error


def test_corrupt_page_cannot_close_a_posting(httpx_mock) -> None:
    httpx_mock.add_response(url=PAGE, content=b"\xff" + _fixture("closed.html").encode())

    with pytest.raises(DetailFetchError) as caught:
        ZohoRecruitScraper(PORTAL).get_details(_job())

    assert caught.value.status_code == 200


def test_body_failure_preserves_the_status_and_uses_the_configured_transport() -> None:
    seen = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(503, headers={"Content-Encoding": "gzip"}, stream=httpx.ByteStream(b"broken"))

    scraper = ZohoRecruitScraper(PORTAL)
    scraper.transport = httpx.MockTransport(answer)
    with pytest.raises(DetailFetchError) as caught:
        scraper.get_details(_job())

    assert seen == [PAGE]
    assert caught.value.status_code == 503
    assert caught.value.url == PAGE
    assert isinstance(caught.value.__cause__, httpx.DecodingError)


def test_transport_status_error_keeps_the_response() -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, request=request, text="Slow down").raise_for_status()

    scraper = ZohoRecruitScraper(PORTAL)
    scraper.transport = httpx.MockTransport(answer)
    with pytest.raises(DetailFetchError) as caught:
        scraper.get_details(_job())

    assert caught.value.status_code == 429
    assert caught.value.body == "Slow down"
    assert isinstance(caught.value.__cause__, httpx.HTTPStatusError)


def test_unexpected_decoder_error_keeps_the_response_status(httpx_mock, monkeypatch) -> None:
    def decode(response):
        raise AssertionError("decoder failed")

    httpx_mock.add_response(url=PAGE, text=_fixture("live.html"))
    monkeypatch.setattr(httpx.Response, "text", property(decode))

    with pytest.raises(DetailFetchError) as caught:
        ZohoRecruitScraper(PORTAL).get_details(_job())

    assert caught.value.status_code == 200
    assert caught.value.body is None
    assert isinstance(caught.value.__cause__, AssertionError)


def test_get_description_keeps_a_listed_description(httpx_mock) -> None:
    assert ZohoRecruitScraper(PORTAL).get_description(_job(description="Listed.")) == "Listed."
    assert httpx_mock.get_requests() == []


@pytest.mark.parametrize("redirect", [False, True])
def test_public_description_and_opening_date(httpx_mock, redirect: bool) -> None:
    url = PUBLIC
    if redirect:
        url = f"{PUBLIC}&lang=en"
        httpx_mock.add_response(url=PUBLIC, status_code=302, headers={"Location": url})
    httpx_mock.add_response(url=url, text=_fixture("live.html"))
    job = _job(PUBLIC)

    assert ZohoRecruitScraper(PORTAL).get_description(job).startswith("AgileEngine is an Inc.")
    assert job.posted_at == datetime(2026, 12, 11, tzinfo=UTC)


@pytest.mark.parametrize("include", [False, True])
def test_a_template_cannot_remove_a_listed_job(httpx_mock, include: bool) -> None:
    httpx_mock.add_response(url=PORTAL, text=_listing())
    hidden = "<template><title>Page does not exist</title></template>"
    page = _fixture("live.html") + hidden + _fixture("closed.html")
    httpx_mock.add_response(url=PAGE, text=page)
    scraper = ZohoRecruitScraper(PORTAL, include_descriptions=include)

    [job] = scraper.fetch()

    assert bool(job.description) is include
    assert scraper.get_description(job).startswith("AgileEngine is an Inc.")
    assert job.posted_at == datetime(2026, 12, 11, tzinfo=UTC)
    assert len(httpx_mock.get_requests()) == 2


def test_description_uses_the_fetchers_retry_routes(httpx_mock) -> None:
    scraper = ZohoRecruitScraper(PORTAL, proxy="http://first.test:8080")
    scraper.retry_routes = [""]
    httpx_mock.add_exception(httpx.ReadTimeout("timeout"), url=PAGE)
    httpx_mock.add_response(url=PAGE, text=_fixture("live.html"))

    assert scraper.get_description(_job()).startswith("AgileEngine is an Inc.")
    assert scraper.shared_routes().current() == (1, "")


def test_missing_description_page_preserves_the_fetch_error(httpx_mock) -> None:
    httpx_mock.add_response(url=PAGE, status_code=404)

    with pytest.raises(CompanyNotFoundError):
        ZohoRecruitScraper(PORTAL).get_description(_job())


@pytest.mark.parametrize("target", [PORTAL, f"{PORTAL}/123", PAGE.replace("agileengine", "1ddn")])
def test_details_never_follow_a_redirect_away_from_this_posting(httpx_mock, target: str) -> None:
    httpx_mock.add_response(url=PAGE, status_code=302, headers={"Location": target})

    with pytest.raises(DetailFetchError):
        ZohoRecruitScraper(PORTAL).get_details(_job())
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.parametrize(
    "url",
    [
        PORTAL,
        f"{PORTAL}/9002",
        f"{PORTAL}/jobs",
        f"{PAGE}/a/b",
        PAGE.replace("Careers", "Vacancies"),
        PAGE.replace("agileengine", "1ddn"),
    ],
)
def test_url_outside_the_posting_sends_nothing(httpx_mock, url: str) -> None:
    with pytest.raises(DetailFetchError) as caught:
        ZohoRecruitScraper(PORTAL).get_details(_job(url))

    assert caught.value.status_code is None
    assert httpx_mock.get_requests() == []
