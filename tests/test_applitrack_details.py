"""AppliTrack posting responses recorded on 2026-12-17 and trimmed.

Adams 12 returned one posting or an empty result. Alaska Teacher
repeated the same posting twice, one copy kept in consortium_live.js.
With the display parameters it returned no_results.js for that job.
Kent returned kent.js for the same composite id without those parameters.
The setup code before and after the posting was recorded on 2026-12-25.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from ats_scrapers.exceptions import DetailFetchError, PostingClosedError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers import AppliTrackScraper

FIXTURES = Path(__file__).parent / "fixtures" / "applitrack_details"
BOARD = "https://www.applitrack.com/adams12/onlineapp"
PAGE = (
    f"{BOARD}/JobPostings/view.asp?AppliTrackJobId=15776"
    "&AppliTrackLayoutMode=detail&AppliTrackViewPosting=1"
)
DETAIL = PAGE.replace("view.asp", "Output.asp")
REMOVED = PAGE.replace("15776", "15997")
CONSORTIUM = PAGE.replace("/adams12/", "/alaskateacher/").replace("15776", "12769_1544")
DISTRICT_DETAIL = (
    "https://www.applitrack.com/alaskateacher/onlineapp/JobPostings/Output.asp?"
    "AppliTrackJobId=12769_1544"
)
UUID = "0190b3a0-1c2d-7e3f-8a4b-5c6d7e8f9a0b"


def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _job(url: str = PAGE, ats_id: str | None = "adams12:15776", **fields: object) -> Job:
    return Job(
        url=url,
        title="Listed title",
        company="School District",
        ats_type=ATSType.APPLITRACK,
        ats_id=ats_id,
        uuid=UUID,
        **fields,
    )


def test_one_posting_is_read_as_the_listing_reads_it(httpx_mock) -> None:
    block = _fixture("live.js")
    scraper = AppliTrackScraper(BOARD, connect_timeout=7, country_iso="US")
    httpx_mock.add_response(url=DETAIL, text=block)
    job = _job(description="Listed.")
    before = job.model_dump()

    read = scraper.get_details(job)
    [listed] = scraper._parse_payload(
        f'<div id="AppliTrackOutput">Viewing All Types&nbsp;(<b>1</b> opening){block}</div>'
    )

    assert read.model_dump(exclude={"fetched_at", "uuid"}) == listed.model_dump(
        exclude={"fetched_at", "uuid"}
    )
    assert read.uuid == UUID
    assert read.company == "Adams 12 Five Star Schools"
    assert read.title == "Band Teacher - Elementary"
    assert read.location == "Coyote Ridge Elementary"
    assert read.posted_at == datetime(2026, 9, 15, tzinfo=UTC)
    assert "FTE: 0.125" in read.description
    assert job.model_dump() == before
    [request] = httpx_mock.get_requests()
    assert request.extensions["timeout"]["connect"] == 7
    assert request.headers["Accept"] == scraper.default_headers["Accept"]


@pytest.mark.parametrize("fixture", ["removed.js", "removed_script.js"])
def test_no_result_for_a_single_district_posting_is_closed(httpx_mock, fixture) -> None:
    httpx_mock.add_response(
        url=REMOVED.replace("view.asp", "Output.asp"), text=_fixture(fixture)
    )

    with pytest.raises(PostingClosedError, match="15997"):
        AppliTrackScraper(BOARD).get_details(_job(REMOVED, "adams12:15997"))

    assert len(httpx_mock.get_requests()) == 1


def _with_setup(posting: str) -> str:
    return _fixture("setup_before.js") + posting + _fixture("setup_after.js")


def test_the_setup_code_around_a_posting_is_skipped(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL, text=_with_setup(_fixture("live.js")))
    assert AppliTrackScraper(BOARD).get_details(_job()).title == "Band Teacher - Elementary"

    httpx_mock.add_response(
        url=REMOVED.replace("view.asp", "Output.asp"), text=_with_setup(_fixture("removed.js"))
    )
    with pytest.raises(PostingClosedError, match="15997"):
        AppliTrackScraper(BOARD).get_details(_job(REMOVED, "adams12:15997"))


@pytest.mark.parametrize(
    "body",
    [
        "function shown() {" + _fixture("live.js") + "}",
        "function shown() { var s = '}';" + _fixture("removed.js") + "}",
        "function shown() {" + _fixture("live.js"),
    ],
    ids=["live", "removed", "unclosed"],
)
def test_a_write_inside_a_function_is_no_output(httpx_mock, body) -> None:
    httpx_mock.add_response(url=DETAIL, text=body)
    with pytest.raises(DetailFetchError):
        AppliTrackScraper(BOARD).get_details(_job())


def test_consortium_reads_only_the_composite_id_and_merges_the_copies(httpx_mock) -> None:
    first = _fixture("consortium_live.js")
    second = first.replace("Other/", "Support Staff/")
    httpx_mock.add_response(url=DISTRICT_DETAIL, text=first + second)

    read = AppliTrackScraper("alaskateacher").get_details(_job(CONSORTIUM, "1544:12769"))

    assert read.ats_id == "1544:12769"
    assert str(read.url) == CONSORTIUM
    assert read.company == "Matanuska-Susitna Borough School District"
    assert read.title == "Special Education Assistant-General Interest"
    assert read.department == "Other/"
    assert read.raw is not None
    assert read.raw.get("position_types") == ["Other/", "Support Staff/"]
    assert "Position FTE: .875" in read.description
    assert len(httpx_mock.get_requests()) == 1


def test_kent_empty_result_for_a_live_alaska_id_is_ambiguous(httpx_mock) -> None:
    url = DISTRICT_DETAIL.replace("/alaskateacher/", "/kent/")
    page = CONSORTIUM.replace("/alaskateacher/", "/kent/")
    httpx_mock.add_response(url=url, text=_fixture("kent.js"))

    with pytest.raises(DetailFetchError, match="/kent/") as caught:
        AppliTrackScraper("kent").get_details(_job(page, "1544:12769"))

    assert caught.value.status_code == 200
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.parametrize(
    ("board", "page", "raw"),
    [
        ("kent", CONSORTIUM, None),
        ("alaskateacher", CONSORTIUM.replace("/alaskateacher/", "/kent/"), None),
        ("alaskateacher", CONSORTIUM, {"source_tenant": "kent"}),
        ("alaskateacher", CONSORTIUM, {"district_id": "350"}),
        ("alaskateacher", CONSORTIUM.replace("_1544", ""), None),
        ("alaskateacher", CONSORTIUM.replace("www.", "phl."), None),
    ],
)
def test_a_consortium_id_is_bound_to_its_board(httpx_mock, board, page, raw) -> None:
    with pytest.raises(DetailFetchError) as caught:
        AppliTrackScraper(board).get_details(_job(page, "1544:12769", raw=raw))
    assert caught.value.status_code is None
    assert httpx_mock.get_requests() == []


def test_the_listing_host_is_used_without_a_fallback(httpx_mock) -> None:
    board = BOARD.replace("www.", "phl.")
    scraper = AppliTrackScraper(board)
    [job] = scraper._parse_payload(
        '<div id="AppliTrackOutput">Viewing All Types&nbsp;(<b>1</b> opening)'
        + _fixture("live.js") + "</div>"
    )
    httpx_mock.add_response(url=DETAIL.replace("www.", "phl."), text=_fixture("live.js"))

    assert scraper.get_details(job).url == job.url
    assert len(httpx_mock.get_requests()) == 1


def test_a_hidden_filter_cannot_prove_a_consortium_posting_is_closed(httpx_mock) -> None:
    url = DISTRICT_DETAIL.replace("12769_1544", "11741_350")
    httpx_mock.add_response(url=url, text=_fixture("consortium_removed.js"))
    page = CONSORTIUM.replace("12769_1544", "11741_350")

    with pytest.raises(DetailFetchError, match="11741_350") as caught:
        AppliTrackScraper("alaskateacher").get_details(_job(page, "350:11741"))
    assert caught.value.status_code == 200


@pytest.mark.parametrize(
    "body",
    [
        _fixture("no_results.js"),
        _fixture("no_results.js") + "<template>force display?False</template>",
        _fixture("removed.js"),
        _fixture("consortium_removed.js").replace(
            "UpdatingMultiJobBoard: False", "UpdatingMultiJobBoard: True"
        ),
        _fixture("kent.js") + "<!-- UpdatingMultiJobBoard: True -->",
        _fixture("kent.js") + "force display?True",
    ],
    ids=["default-view", "template-filter", "single-district", "updating", "update-conflict", "display-conflict"],
)
def test_ambiguous_empty_consortium_result_is_a_failed_read(httpx_mock, body) -> None:
    httpx_mock.add_response(url=DISTRICT_DETAIL, text=body)

    with pytest.raises(DetailFetchError) as caught:
        AppliTrackScraper("alaskateacher").get_details(_job(CONSORTIUM, "1544:12769"))

    assert caught.value.status_code == 200
    assert caught.value.body == body


def test_consortium_posting_must_name_its_district(httpx_mock) -> None:
    page = CONSORTIUM.replace("1544", "1545")
    httpx_mock.add_response(
        url=DISTRICT_DETAIL.replace("1544", "1545"), text=_fixture("consortium_live.js")
    )

    with pytest.raises(DetailFetchError) as caught:
        AppliTrackScraper("alaskateacher").get_details(_job(page, "1545:12769"))

    assert caught.value.status_code == 200


@pytest.mark.parametrize(
    "body",
    [
        "&nbsp;(no results)</td>",
        _fixture("no_results.js"),
        _fixture("removed.js").replace("AppliTrackListContent", "other"),
        _fixture("removed.js") + "Viewing All Types&nbsp;(<b>1</b> opening)",
        _fixture("removed.js") + _fixture("live.js").replace("15776", "15997"),
        _fixture("live.js").replace("Band Teacher - Elementary", ""),
        _fixture("live.js").replace("15776", "15997"),
        _fixture("live.js") + _fixture("live.js").replace("15776", "15997"),
    ],
    ids=["marker", "multi", "partial", "board", "conflict", "no-title", "other-id", "multiple"],
)
def test_an_ambiguous_answer_is_a_failed_read(httpx_mock, body) -> None:
    httpx_mock.add_response(url=DETAIL, text=body)

    with pytest.raises(DetailFetchError) as caught:
        AppliTrackScraper(BOARD).get_details(_job())

    assert caught.value.status_code == 200


@pytest.mark.parametrize(
    "body",
    [
        "document.write('<template>');" + _fixture("removed.js") + "document.write('</template>');",
        "document.write('<div hidden>');" + _fixture("removed.js") + "document.write('</div>');",
        "document.write('<template>');" + _fixture("live.js") + "document.write('</template>');",
        "document.write('<div hidden>');" + _fixture("live.js") + "document.write('</div>');",
        _fixture("live.js").replace("<td id=", "<td hidden id="),
        _fixture("removed.js").replace("\n<div id=", "\n<template><div id=") + "</template>",
        _fixture("removed.js") + _fixture("live.js"),
        _fixture("removed.js") + "<ul class='postingsList' id='broken'>",
    ],
    ids=[
        "empty-template", "empty-hidden", "live-template", "live-hidden",
        "hidden-title", "template-output", "mixed", "partial",
    ],
)
def test_hidden_or_conflicting_markup_is_ambiguous(httpx_mock, body) -> None:
    httpx_mock.add_response(url=DETAIL, text=body)
    with pytest.raises(DetailFetchError) as caught:
        AppliTrackScraper(BOARD).get_details(_job())
    assert caught.value.status_code == 200


@pytest.mark.parametrize(
    "body",
    [
        "/*\n" + _fixture("removed_script.js") + "\n*/",
        _fixture("removed.js").replace("AppliTrackOutput\\'", r'''AppliTrackOutput\' style=\"display:none\"'''),
        _fixture("removed.js").replace("<td ", "<td hidden "),
        _fixture("removed.js").replace("<td ", "<td aria-hidden=\"true\" "),
        *(
            _fixture("removed.js").replace("<td ", f"<{tag}><td ").replace("</td>", f"</td></{tag}>")
            for tag in ("template", "noscript", "script")
        ),
        _fixture("removed.js").replace("<td ", "<!-- <td ").replace("</td>", "</td> -->"),
    ],
    ids=["commented-script", "escaped-style", "hidden", "aria-hidden",
         "template", "noscript", "script", "html-comment"],
)
def test_inert_empty_results_cannot_close_a_posting(httpx_mock, body) -> None:
    httpx_mock.add_response(url=DETAIL, text=body)
    with pytest.raises(DetailFetchError) as caught:
        AppliTrackScraper(BOARD).get_details(_job())
    assert caught.value.status_code == 200


@pytest.mark.parametrize(
    "notice",
    [
        "The site is under maintenance.",
        "This position is on hold.",
        "Verify you are human",
        "This posting is temporarily unavailable",
        '<a href="/apply">Apply Now</a>',
        '<input type="submit" value="Apply">',
        '<td id="wrapword">Band Teacher</td>',
        "Viewing All Types&nbsp;(<b>1</b> opening)",
    ],
)
def test_a_visible_conflict_vetoes_an_empty_result(httpx_mock, notice) -> None:
    body = _fixture("removed.js").replace("</form>", notice + "</form>")
    httpx_mock.add_response(url=DETAIL, text=body)
    with pytest.raises(DetailFetchError) as caught:
        AppliTrackScraper(BOARD).get_details(_job())
    assert caught.value.status_code == 200


@pytest.mark.parametrize(
    "body",
    [
        "/*\n" + _fixture("live.js") + "\n*/",
        "/*\n" + _fixture("removed.js") + "\n*/",
        "// " + _fixture("live.js").replace("\n", ""),
        "// " + _fixture("removed.js").replace("\n", ""),
        "const example = `" + _fixture("live.js") + "`;",
        "const example = `" + _fixture("removed.js") + "`;",
        "if (false) { " + _fixture("live.js") + " }",
        _fixture("live.js").replace("document.write('", "").replace("');", ""),
    ],
    ids=[
        "live-block", "empty-block", "live-line", "empty-line",
        "live-string", "empty-string", "conditional", "bare-markup",
    ],
)
def test_only_a_top_level_write_can_establish_a_result(httpx_mock, body) -> None:
    httpx_mock.add_response(url=DETAIL, text=body)

    with pytest.raises(DetailFetchError) as caught:
        AppliTrackScraper(BOARD).get_details(_job())

    assert caught.value.status_code == 200
    assert caught.value.body == body


def test_only_written_markup_contributes_to_a_live_posting(httpx_mock) -> None:
    title = "Teacher's aide // Grades 1-3 /* part time */"
    live = _fixture("live.js").replace("Band Teacher - Elementary", title.replace("'", r"\'"))
    body = "/*\n" + _fixture("removed.js") + "\n*/\n" + live
    httpx_mock.add_response(url=DETAIL, text=body)

    assert AppliTrackScraper(BOARD).get_details(_job()).title == title


def test_a_commented_posting_does_not_override_a_written_empty_result(httpx_mock) -> None:
    body = "// " + _fixture("live.js").replace("\n", "") + "\n" + _fixture("removed_script.js")
    httpx_mock.add_response(url=DETAIL, text=body)

    with pytest.raises(PostingClosedError):
        AppliTrackScraper(BOARD).get_details(_job())


def test_a_challenge_header_vetoes_an_empty_result(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL, text=_fixture("removed.js"), headers={"cf-mitigated": "challenge"})
    with pytest.raises(DetailFetchError) as caught:
        AppliTrackScraper(BOARD).get_details(_job())
    assert caught.value.status_code == 200


def test_a_wrong_charset_on_a_posting_keeps_the_status(httpx_mock) -> None:
    httpx_mock.add_response(
        url=DETAIL,
        content=_fixture("live.js").encode(),
        headers={"Content-Type": "text/javascript; charset=utf-16"},
    )
    with pytest.raises(DetailFetchError) as caught:
        AppliTrackScraper(BOARD).get_details(_job())
    assert caught.value.status_code == 200
    assert caught.value.url == DETAIL
    assert isinstance(caught.value.__cause__, UnicodeError)


def test_a_posting_with_an_attachment_costs_one_request(httpx_mock) -> None:
    attachment = (
        '<div class="AppliTrackJobPostingAttachments">'
        f'<a href="{BOARD}/1BrowseFile.aspx?id=78">Job description.pdf</a></div>'
    )
    httpx_mock.add_response(url=DETAIL, text=_fixture("live.js") + f"document.write('{attachment}');")
    read = AppliTrackScraper(BOARD).get_details(_job())
    assert read.raw["attachments"][0]["url"].endswith("?id=78")
    assert len(httpx_mock.get_requests()) == 1


def test_a_posting_no_longer_showing_pay_drops_the_old_figures(httpx_mock) -> None:
    job = _job(salary_summary="$60,000", salary_min=60_000, salary_currency="USD")
    httpx_mock.add_response(url=DETAIL, text=_fixture("live.js"))

    read = AppliTrackScraper(BOARD).get_details(job)

    assert (read.salary_summary, read.salary_min, read.salary_currency) == (None, None, None)
    assert job.salary_min == 60_000


def test_a_changed_title_drops_remote_work_at_the_same_location(httpx_mock) -> None:
    job = _job(location="Coyote Ridge Elementary", workplace_type="remote", is_remote=True)
    job.title = "Band Teacher - Elementary (Remote)"
    httpx_mock.add_response(url=DETAIL, text=_fixture("live.js"))

    read = AppliTrackScraper(BOARD).get_details(job)

    assert read.location == job.location
    assert read.title == "Band Teacher - Elementary"
    assert (read.workplace_type, read.is_remote) == (None, None)
    assert job.is_remote is True


@pytest.mark.parametrize("status", [302, 403, 404, 410, 429, 500, 503])
def test_failed_request_is_sent_once(httpx_mock, status: int) -> None:
    body = _fixture("removed.js")
    httpx_mock.add_response(url=DETAIL, status_code=status, text=body, headers={"Location": BOARD})

    with pytest.raises(DetailFetchError) as caught:
        AppliTrackScraper(BOARD).get_details(_job())

    assert caught.value.status_code == status
    assert caught.value.url == DETAIL
    assert caught.value.body == body
    assert len(httpx_mock.get_requests()) == 1


def test_transport_failure_has_no_status(httpx_mock) -> None:
    httpx_mock.add_exception(httpx.ConnectTimeout("timed out"), url=DETAIL)

    with pytest.raises(DetailFetchError) as caught:
        AppliTrackScraper(BOARD).get_details(_job())

    assert caught.value.status_code is None
    assert isinstance(caught.value.__cause__, httpx.ConnectTimeout)
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.parametrize(
    ("url", "ats_id"),
    [
        (PAGE.replace("www.applitrack.com", "example.com"), "adams12:15776"),
        (PAGE.replace("/adams12/", "/other/"), "adams12:15776"),
        (f"{BOARD}/JobPostings/Output.asp?all=1", "adams12:15776"),
        (PAGE + "&AppliTrackJobId=123", "adams12:15776"),
        (PAGE, "adams12:123"),
        (PAGE, "synthetic:15776"),
        (PAGE, None),
        (PAGE.replace("15776", "1577"), "adams12:15776"),
        (PAGE.replace("15776", "0"), "adams12:0"),
        (PAGE.replace("15776", ""), "adams12:15776"),
        (PAGE.replace("15776", "15776_350"), "351:15776"),
    ],
)
def test_url_that_does_not_name_this_posting_sends_nothing(httpx_mock, url, ats_id) -> None:
    with pytest.raises(DetailFetchError) as caught:
        AppliTrackScraper(BOARD).get_details(_job(url, ats_id))

    assert caught.value.status_code is None
    assert httpx_mock.get_requests() == []


def test_a_conflicting_apply_url_is_ambiguous(httpx_mock) -> None:
    with pytest.raises(DetailFetchError) as caught:
        AppliTrackScraper(BOARD).get_details(_job(apply_url=REMOVED))
    assert caught.value.status_code is None
    assert httpx_mock.get_requests() == []


def test_get_description_keeps_a_listed_description(httpx_mock) -> None:
    assert AppliTrackScraper(BOARD).get_description(_job(description="Listed.")) == "Listed."
    assert httpx_mock.get_requests() == []


def test_get_description_without_attachments_sends_nothing(httpx_mock) -> None:
    assert AppliTrackScraper(BOARD).get_description(_job()) is None
    assert httpx_mock.get_requests() == []


@pytest.mark.parametrize("include", [True, False])
def test_listing_keeps_the_collapsed_description_and_posting_date(httpx_mock, include) -> None:
    scraper = AppliTrackScraper("alaskateacher", include_descriptions=include)
    httpx_mock.add_response(
        url=scraper.listing_url,
        text='<div id="AppliTrackOutput">Viewing All Types&nbsp;(<b>1</b> opening)'
        + _fixture("consortium_live.js") + "</div>",
    )
    [job] = scraper.fetch()
    assert str(job.url) == str(job.apply_url) == CONSORTIUM
    assert job.ats_id == "1544:12769"
    assert job.raw == {
        "source_tenant": "alaskateacher",
        "district_id": "1544",
        "position_type": "Other/",
        "closing_date": "Open until Filled",
    }
    assert job.posted_at == datetime(2026, 8, 19, tzinfo=UTC)
    assert "Position FTE: .875" in scraper.get_description(job)
    assert len(httpx_mock.get_requests()) == 1


class _Timeout(httpx.SyncByteStream):
    def __iter__(self):
        yield b"partial"
        raise httpx.ReadTimeout("timed out")


@pytest.mark.parametrize("status", [429, 503])
def test_body_failure_keeps_the_status_and_cause(status) -> None:
    scraper = AppliTrackScraper(BOARD)
    seen = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if status == 429:
            return httpx.Response(status, stream=_Timeout())
        return httpx.Response(
            status, headers={"Content-Encoding": "gzip"}, stream=httpx.ByteStream(b"broken")
        )

    scraper.transport = httpx.MockTransport(answer)
    scraper.proxy = "http://proxy.test:bad"
    with pytest.raises(DetailFetchError) as caught:
        scraper.get_details(_job())

    assert (caught.value.status_code, caught.value.url) == (status, DETAIL)
    assert isinstance(caught.value.__cause__, httpx.ReadTimeout if status == 429 else httpx.DecodingError)
    assert seen == [DETAIL]


@pytest.mark.parametrize(
    ("proxy", "cause"),
    [("http://proxy.test:bad", httpx.InvalidURL), ("unknown://proxy.test", ValueError)],
)
def test_bad_route_is_a_failed_detail_request(httpx_mock, proxy, cause) -> None:
    scraper = AppliTrackScraper(BOARD)
    scraper.proxy = proxy
    with pytest.raises(DetailFetchError) as caught:
        scraper.get_details(_job())
    assert (caught.value.status_code, caught.value.url) == (None, DETAIL)
    assert isinstance(caught.value.__cause__, cause)
    assert httpx_mock.get_requests() == []


def test_missing_socks_support_is_a_failed_detail_request(httpx_mock, monkeypatch) -> None:
    scraper = AppliTrackScraper(BOARD)
    scraper.proxy = "socks5://proxy.test:1080"
    monkeypatch.setitem(sys.modules, "socksio", None)
    with pytest.raises(DetailFetchError) as caught:
        scraper.get_details(_job())
    assert (caught.value.status_code, caught.value.url) == (None, DETAIL)
    assert isinstance(caught.value.__cause__, ImportError)
    assert httpx_mock.get_requests() == []


def test_malformed_redirect_keeps_the_received_status(httpx_mock) -> None:
    scraper = AppliTrackScraper(BOARD)
    httpx_mock.add_response(url=DETAIL, status_code=302, headers={"Location": "https://example.org:bad/"})
    with pytest.raises(DetailFetchError) as caught:
        scraper.get_details(_job())
    assert (caught.value.status_code, caught.value.url) == (302, DETAIL)
    assert isinstance(caught.value.__cause__, httpx.RemoteProtocolError)
    assert len(httpx_mock.get_requests()) == 1


def test_bad_text_decoder_keeps_the_received_status(httpx_mock) -> None:
    scraper = AppliTrackScraper(BOARD)
    httpx_mock.add_response(
        url=DETAIL,
        content=_fixture("live.js").encode(),
        headers={"Content-Type": "text/javascript; charset=base64"},
    )
    with pytest.raises(DetailFetchError) as caught:
        scraper.get_details(_job())
    assert (caught.value.status_code, caught.value.url) == (200, DETAIL)
    assert caught.value.__cause__ is not None


@pytest.mark.parametrize("error", [OverflowError, RuntimeError])
def test_parser_failure_keeps_the_status(httpx_mock, monkeypatch, error) -> None:
    scraper = AppliTrackScraper(BOARD)

    def fail(*args):
        raise error

    monkeypatch.setattr(scraper, "_page_posting", fail)
    httpx_mock.add_response(url=DETAIL, text="posting")
    with pytest.raises(DetailFetchError) as caught:
        scraper.get_details(_job())
    assert (caught.value.status_code, caught.value.url) == (200, DETAIL)
    assert isinstance(caught.value.__cause__, error)
