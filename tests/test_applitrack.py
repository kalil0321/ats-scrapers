from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import httpx
import pytest

from ats_scrapers.exceptions import CompanyNotFoundError, ScraperError
from ats_scrapers.models import ATSType
from ats_scrapers.scrapers import AppliTrackScraper
from ats_scrapers.scrapers.base import ScraperRegistry

TENANT = "leander"
LISTING_URL = (
    "https://www.applitrack.com/leander/onlineapp/"
    "JobPostings/Output.asp?all=1"
)


def _posting(
    *,
    job_id: str = "10217",
    district_id: str = "",
    title: str = "Elementary Teacher",
    district: str | None = None,
    board: str | None = "Leander Independent School District",
    description: str = "<p>Teach &amp; support students.</p>",
) -> str:
    district_html = (
        "<li><span class='label'>District:</span><br/>"
        f"<span class='normal'>{district}</span></li>"
        if district
        else ""
    )
    email_html = (
        "I thought you would be interested in an employment "
        "opportunity I found at "
        f"{board}. The position is {title}."
        if board
        else ""
    )
    return (
        f"<ul class='postingsList' id='p{job_id}_{district_id}'>"
        "<table class='title'><tr>"
        f"<td id='wrapword'>{title}</td>"
        f"<td>JobID: {job_id}</td>"
        "</tr></table>"
        "<li><span class='label'>Position Type:</span><br/>"
        "<span class='normal'>Teaching / Elementary</span></li>"
        "<li><span class='label'>Date Posted:</span><br/>"
        "<span class='normal'>7/29/2026</span></li>"
        "<li><span class='label'>Location:</span><br/>"
        "<span class='normal'>Leander High School</span></li>"
        "<li><span class='label'>Date Available:</span><br/>"
        "<span class='normal'>8/10/2026</span></li>"
        "<li><span class='label'>Closing Date:</span><br/>"
        "<span class='normal'>Open until filled</span></li>"
        f"{district_html}"
        "<table><tr>"
        "<td class='label'>Salary Range:</td>"
        "<td class='label'>Full/Part-Time:</td>"
        "<td class='label'>Work Days/Year:</td>"
        "</tr><tr>"
        "<td><span class='normal'>$65,000</span></td>"
        "<td><span class='normal'>Full-Time</span></td>"
        "<td><span class='normal'>187 days</span></td>"
        "</tr></table>"
        f"<span id='DescriptionText{job_id}_{district_id}'>"
        f"<span class='normal'>{description}</span>"
        "<br/><img src='https://www.applitrack.com/clear.gif'>"
        f"{email_html}"
        "</ul>"
    )


def _payload(*postings: str, advertised: int | None = None) -> str:
    count = len(postings) if advertised is None else advertised
    return (
        "var VacanciesAreOnThisPage = true;"
        "document.write('<div id=\"AppliTrackOutput\">"
        f"Viewing All Types&nbsp;(<b>{count}</b> openings)"
        f"{''.join(postings)}</div>');"
    )


def test_registry_resolves_applitrack() -> None:
    assert ScraperRegistry.get(ATSType.APPLITRACK) is AppliTrackScraper


def test_a_changed_commitment_does_not_keep_the_old_employment_type(httpx_mock) -> None:
    scraper = AppliTrackScraper(TENANT)
    [job] = scraper._parse_payload(_payload(_posting()))
    changed = _posting().replace("Full-Time", "Full-Time or Part-Time").replace("'", r"\'")
    httpx_mock.add_response(
        url=str(job.url).replace("/view.asp?", "/Output.asp?"),
        text=f"document.write('{changed}');",
    )

    read = scraper.get_details(job)
    assert read.commitment == "Full-Time or Part-Time"
    assert read.employment_type is None
    assert job.employment_type == "FULL_TIME"


@pytest.mark.parametrize("charset", ["windows-1252", "utf-8"])
def test_a_page_that_names_no_charset_keeps_its_accents_and_dashes(httpx_mock, charset) -> None:
    text = "January 6 – send your résumé to the district’s office."
    page = _payload(_posting(title="Café Aide – Lunch", description=f"<p>{text}</p>"))
    httpx_mock.add_response(
        url=LISTING_URL, content=page.encode(charset), headers={"content-type": "text/html"},
    )
    scraper = AppliTrackScraper(TENANT)
    [job] = scraper.fetch()
    assert job.title == "Café Aide – Lunch"
    assert text in (job.description or "")

    posting = _posting(title="Café Aide – Lunch", description=f"<p>{text}</p>").replace("'", r"\'")
    httpx_mock.add_response(
        url=str(job.url).replace("/view.asp?", "/Output.asp?"),
        content=f"document.write('{posting}');".encode(charset), headers={"content-type": "text/html"},
    )
    read = scraper.get_details(job)
    assert read.title == job.title
    assert text in (read.description or "")


def test_fetches_structured_public_jobs(httpx_mock) -> None:
    httpx_mock.add_response(url=LISTING_URL, text=_payload(_posting()))

    job = AppliTrackScraper(TENANT, country_iso="us").fetch()[0]

    assert job.ats_type is ATSType.APPLITRACK
    assert job.ats_id == "leander:10217"
    assert job.title == "Elementary Teacher"
    assert job.company == "Leander Independent School District"
    assert str(job.url) == (
        "https://www.applitrack.com/leander/onlineapp/"
        "JobPostings/view.asp?AppliTrackJobId=10217"
        "&AppliTrackLayoutMode=detail&AppliTrackViewPosting=1"
    )
    assert str(job.apply_url) == str(job.url)
    assert job.location == "Leander High School"
    assert job.country_iso == "US"
    assert job.region == "North America"
    assert job.salary_summary == "$65,000"
    assert job.employment_type == "FULL_TIME"
    assert job.commitment == "Full-Time"
    assert job.department == "Teaching / Elementary"
    assert job.description == "Teach & support students."
    assert job.posted_at == datetime(2026, 7, 29, tzinfo=UTC)
    assert job.raw == {
        "source_tenant": "leander",
        "position_type": "Teaching / Elementary",
        "date_available": "8/10/2026",
        "closing_date": "Open until filled",
        "work_days_per_year": "187 days",
    }


def test_consortium_ids_include_district_and_preserve_employer(
    httpx_mock,
) -> None:
    httpx_mock.add_response(
        url=LISTING_URL,
        text=_payload(
            _posting(
                job_id="474",
                district_id="142",
                title="Track Coach",
                district="South Redford School District",
            ),
            _posting(
                job_id="474",
                district_id="55177",
                title="Elementary Teacher",
                district="Hamtramck Public Schools",
            ),
        ),
    )

    jobs = AppliTrackScraper(TENANT).fetch()

    assert [job.ats_id for job in jobs] == ["142:474", "55177:474"]
    assert [job.company for job in jobs] == [
        "South Redford School District",
        "Hamtramck Public Schools",
    ]
    assert "AppliTrackJobId=474_142" in str(jobs[0].url)
    assert "AppliTrackJobId=474_55177" in str(jobs[1].url)


def test_same_content_under_two_district_ids_is_two_postings(
    httpx_mock,
) -> None:
    httpx_mock.add_response(
        url=LISTING_URL,
        text=_payload(
            _posting(job_id="474", district_id="142"),
            _posting(job_id="474", district_id="143"),
        ),
    )

    jobs = AppliTrackScraper(TENANT).fetch()

    assert [job.ats_id for job in jobs] == ["142:474", "143:474"]
    assert jobs[0].title == jobs[1].title
    assert jobs[0].company == jobs[1].company
    assert jobs[0].description == jobs[1].description
    assert str(jobs[0].url) != str(jobs[1].url)


def test_posting_code_is_encoded_in_the_job_url(httpx_mock) -> None:
    httpx_mock.add_response(
        url=LISTING_URL,
        text=_payload(_posting(job_id="474", district_id="14&x=1#y")),
    )

    job = AppliTrackScraper(TENANT).fetch()[0]

    assert job.ats_id == "14&x=1#y:474"
    assert str(job.url) == (
        "https://www.applitrack.com/leander/onlineapp/"
        "JobPostings/view.asp?AppliTrackJobId=474_14%26x%3D1%23y"
        "&AppliTrackLayoutMode=detail&AppliTrackViewPosting=1"
    )


def test_escaped_angle_brackets_stay_in_the_description(httpx_mock) -> None:
    httpx_mock.add_response(
        url=LISTING_URL,
        text=_payload(
            _posting(
                description="<p>Email &lt;hr@example.org&gt; to apply.</p>"
            )
        ),
    )

    job = AppliTrackScraper(TENANT).fetch()[0]

    assert job.description == "Email <hr@example.org> to apply."


def test_explicit_company_is_used_when_job_omits_employer(httpx_mock) -> None:
    httpx_mock.add_response(
        url=LISTING_URL,
        text=_payload(_posting(board=None)),
    )

    job = AppliTrackScraper(
        TENANT,
        company_name="Leander ISD",
    ).fetch()[0]

    assert job.company == "Leander ISD"


def test_listing_only_mode_keeps_the_listing_text(httpx_mock) -> None:
    httpx_mock.add_response(url=LISTING_URL, text=_payload(_posting()))

    job = AppliTrackScraper(
        TENANT,
        include_descriptions=False,
    ).fetch()[0]

    assert job.description == "Teach & support students."


# As the listing writes it, cut short.
PAGE_BREAKS = (
    "');\nfunction setUpPageBreaks(){h = 0; try{AppliTrack_$('p10217_h').className = "
    "'noprint'; if (h + AppliTrack_$('p10217_').clientHeight > 775){h = 0; } "
    "h = h + AppliTrack_$('p10217_').clientHeight; }catch(ex){}}\nvar h = 0\n"
    'setTimeout("setUpPageBreaks()",100)\ndocument.write(\''
)


@pytest.mark.parametrize("include_descriptions", [True, False])
def test_the_page_break_script_is_not_part_of_a_description(
    httpx_mock, include_descriptions: bool
) -> None:
    httpx_mock.add_response(
        url=LISTING_URL,
        text=_payload(_posting(description=f"<p>Teach &amp; support{PAGE_BREAKS} students.</p>")),
    )

    job = AppliTrackScraper(TENANT, include_descriptions=include_descriptions).fetch()[0]

    assert job.description == "Teach & support students."


def test_empty_board_returns_no_jobs(httpx_mock) -> None:
    httpx_mock.add_response(
        url=LISTING_URL,
        text=(
            "var VacanciesAreOnThisPage = true;"
            "document.write('<div id=\"AppliTrackOutput\">"
            "&nbsp;(no results)</div>');"
        ),
    )

    assert AppliTrackScraper(TENANT).fetch() == []


def test_board_announcing_zero_openings_returns_no_jobs(httpx_mock) -> None:
    httpx_mock.add_response(url=LISTING_URL, text=_payload())

    assert AppliTrackScraper(TENANT).fetch() == []


def test_empty_marker_with_a_nonzero_count_fails_closed(httpx_mock) -> None:
    httpx_mock.add_response(
        url=LISTING_URL,
        text=(
            "var VacanciesAreOnThisPage = true;"
            "document.write('<div id=\"AppliTrackOutput\">"
            "Viewing All Types&nbsp;(<b>3</b> openings)"
            "&nbsp;(no results)</div>');"
        ),
    )

    with pytest.raises(ScraperError, match="advertised 3 openings but exposed 0"):
        AppliTrackScraper(TENANT).fetch()


def test_advertised_count_mismatch_fails_closed(httpx_mock) -> None:
    httpx_mock.add_response(
        url=LISTING_URL,
        text=_payload(_posting(), advertised=2),
    )

    with pytest.raises(ScraperError, match="advertised 2 openings"):
        AppliTrackScraper(TENANT).fetch()


def test_unrecognized_response_fails_closed(httpx_mock) -> None:
    httpx_mock.add_response(url=LISTING_URL, text="<html>maintenance</html>")

    with pytest.raises(ScraperError, match="omitted AppliTrackOutput"):
        AppliTrackScraper(TENANT).fetch()


def test_missing_title_fails_closed(httpx_mock) -> None:
    posting = _posting().replace(
        "<td id='wrapword'>Elementary Teacher</td>",
        "",
    )
    httpx_mock.add_response(url=LISTING_URL, text=_payload(posting))

    with pytest.raises(ScraperError, match="omitted its title"):
        AppliTrackScraper(TENANT).fetch()


def test_identical_duplicate_composite_ids_are_collapsed(httpx_mock) -> None:
    posting = _posting(job_id="123", district_id="456")
    httpx_mock.add_response(
        url=LISTING_URL,
        text=_payload(posting, posting),
    )

    jobs = AppliTrackScraper(TENANT).fetch()

    assert len(jobs) == 1
    assert jobs[0].ats_id == "456:123"


def test_duplicate_id_keeps_available_position_type(httpx_mock) -> None:
    posting = _posting(job_id="123", district_id="456")
    uncategorized = posting.replace(
        "<span class='normal'>Teaching / Elementary</span>",
        "<span class='normal'></span>",
    )
    httpx_mock.add_response(
        url=LISTING_URL,
        text=_payload(uncategorized, posting),
    )

    job = AppliTrackScraper(TENANT).fetch()[0]

    assert job.department == "Teaching / Elementary"
    assert job.raw is not None
    assert job.raw["position_type"] == "Teaching / Elementary"


def test_duplicate_id_merges_three_position_types(httpx_mock) -> None:
    posting = _posting(job_id="123", district_id="456")
    second = posting.replace(
        "Teaching / Elementary",
        "Student Support",
    )
    third = posting.replace(
        "Teaching / Elementary",
        "Special Education",
    )
    httpx_mock.add_response(
        url=LISTING_URL,
        text=_payload(posting, second, third),
    )

    job = AppliTrackScraper(TENANT).fetch()[0]

    assert job.department == "Teaching / Elementary"
    assert job.raw is not None
    assert job.raw["position_types"] == [
        "Teaching / Elementary",
        "Student Support",
        "Special Education",
    ]


def test_conflicting_duplicate_id_fails_closed(httpx_mock) -> None:
    posting = _posting(job_id="123", district_id="456")
    conflict = _posting(
        job_id="123",
        district_id="456",
        title="Different Job",
    )
    httpx_mock.add_response(
        url=LISTING_URL,
        text=_payload(posting, conflict),
    )

    with pytest.raises(ScraperError, match="conflicting duplicate"):
        AppliTrackScraper(TENANT).fetch()


def test_decodes_javascript_surrogate_pairs(httpx_mock) -> None:
    httpx_mock.add_response(
        url=LISTING_URL,
        text=_payload(_posting(title=r"Teacher \uD83D\uDE00")),
    )

    job = AppliTrackScraper(TENANT).fetch()[0]

    assert job.title == "Teacher 😀"
    job.title.encode("utf-8")


def test_lone_javascript_surrogate_becomes_a_replacement_character(
    httpx_mock,
) -> None:
    httpx_mock.add_response(
        url=LISTING_URL,
        text=_payload(_posting(title=r"Teacher \uD800")),
    )

    job = AppliTrackScraper(TENANT).fetch()[0]

    assert job.title == "Teacher \ufffd"
    job.title.encode("utf-8")


def test_mixed_full_and_part_time_is_unclassified(httpx_mock) -> None:
    posting = _posting().replace(
        "<span class='normal'>Full-Time</span>",
        "<span class='normal'>Full-Time/Part-Time</span>",
    )
    httpx_mock.add_response(url=LISTING_URL, text=_payload(posting))

    job = AppliTrackScraper(TENANT).fetch()[0]

    assert job.commitment == "Full-Time/Part-Time"
    assert job.employment_type is None


def test_full_public_url_is_normalized() -> None:
    scraper = AppliTrackScraper(
        "https://phl.applitrack.com/RESA/onlineapp/"
        "JobPostings/view.asp"
    )

    assert scraper.host == "phl.applitrack.com"
    assert scraper.tenant == "resa"
    assert scraper.listing_url == (
        "https://phl.applitrack.com/resa/onlineapp/"
        "JobPostings/Output.asp?all=1"
    )


def test_404_maps_to_company_not_found(httpx_mock) -> None:
    httpx_mock.add_response(url=LISTING_URL, status_code=404)

    with pytest.raises(CompanyNotFoundError):
        AppliTrackScraper(TENANT).fetch()


def test_connection_is_given_less_time_than_the_answer(httpx_mock) -> None:
    timeouts = []

    def answer(request: httpx.Request) -> httpx.Response:
        timeouts.append(request.extensions["timeout"])
        return httpx.Response(200, text=_payload(_posting()))

    httpx_mock.add_callback(answer, url=LISTING_URL)

    AppliTrackScraper(TENANT, timeout=120.0).fetch()

    assert timeouts == [{"connect": 15.0, "read": 120.0, "write": 120.0, "pool": 120.0}]


def test_site_that_drops_connections_names_the_timeout(httpx_mock) -> None:
    httpx_mock.add_exception(httpx.ConnectTimeout(""), url=LISTING_URL, is_reusable=True)

    with pytest.raises(ScraperError, match=r"failed after 3 attempts: ConnectTimeout$"):
        AppliTrackScraper(TENANT).fetch()


async def _slow_answer(request: httpx.Request) -> httpx.Response:
    await asyncio.sleep(5)
    return httpx.Response(200, text=_payload(_posting()))


def test_listing_slower_than_max_fetch_seconds_fails(httpx_mock) -> None:
    httpx_mock.add_callback(_slow_answer, url=LISTING_URL)

    with pytest.raises(ScraperError, match=r"listing not read within max_fetch_seconds=0\.2"):
        AppliTrackScraper(TENANT, max_fetch_seconds=0.2).fetch()


def test_max_fetch_seconds_counts_the_retries(httpx_mock) -> None:
    httpx_mock.add_exception(httpx.ConnectError("refused"), url=LISTING_URL)
    httpx_mock.add_callback(_slow_answer, url=LISTING_URL)

    with pytest.raises(ScraperError, match=r"listing not read within max_fetch_seconds=0\.2"):
        AppliTrackScraper(TENANT, max_fetch_seconds=0.2).fetch()

    assert len(httpx_mock.get_requests()) == 2


@pytest.mark.parametrize("seconds", [None, 0])
def test_no_max_fetch_seconds_sets_no_bound(httpx_mock, seconds: float | None) -> None:
    httpx_mock.add_response(url=LISTING_URL, text=_payload(_posting()))

    assert len(AppliTrackScraper(TENANT, max_fetch_seconds=seconds).fetch()) == 1


@pytest.mark.parametrize(
    "slug",
    [
        "",
        "bad_tenant",
        "-leading",
        "trailing-",
        "https://evil.example/leander/onlineapp",
        "http://www.applitrack.com/leander/onlineapp",
        "https://www.applitrack.com/leander/onlineapp?next=evil",
        "https://www.applitrack.com/leander/jobs",
        "https://www.applitrack.com.evil.example/leander/onlineapp",
        "https://[www.applitrack.com/leander/onlineapp",
    ],
)
def test_rejects_untrusted_tenants(slug: str) -> None:
    with pytest.raises(ScraperError, match="AppliTrackScraper"):
        AppliTrackScraper(slug)


def test_rejects_invalid_country_code() -> None:
    with pytest.raises(ScraperError, match="invalid country code"):
        AppliTrackScraper(TENANT, country_iso="USA")
