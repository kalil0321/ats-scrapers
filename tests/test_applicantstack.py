from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from ats_scrapers.exceptions import CompanyNotFoundError, ScraperError
from ats_scrapers.fetch import HostPacer
from ats_scrapers.models import ATSType, Job
from ats_scrapers.resolve import resolve_careers_url
from ats_scrapers.scrapers import ApplicantStackScraper
from ats_scrapers.scrapers.base import ScraperRegistry

BOARD = "https://kckcc.applicantstack.com"
ROBOTS = f"{BOARD}/robots.txt"
OPENINGS = f"{BOARD}/x/openings"
JOB_ID = "a2s0rr3p2n6q"
DETAIL = f"{BOARD}/x/detail/{JOB_ID}"
HEAD = (
    "<title>Job Openings - Community College</title>"
    '<meta property="og:title" content="College - Arts &amp; Sciences - Job Openings">'
)
COLUMNS = ("Location&nbsp;&#x25B4;", "Department", "TYPE&#x25BE;", "Posting", "Salary Range")
VALUES = ("Kansas City, KS", "Enrollment", "Full-Time", "12/19/2026", "$40,000   -  $50,000")


def _row(
    job_id: str = JOB_ID, values: tuple[str, ...] = VALUES, *, even: bool = False, link: str = "",
) -> str:
    cells = "".join(f"<td>{value}</td>" for value in values)
    style = "evenrow" if even else "oddrow"
    return (
        f'<tr class="{style}"><td><a href="{link or f"{BOARD}/x/detail/{job_id}"}">'
        f" Administrative&nbsp;   Assistant </a></td>{cells}</tr>"
    )


def _board(
    rows: str, *, columns: tuple[str, ...] = COLUMNS, pager: str = "", head: str = HEAD,
) -> str:
    headers = "".join(f"<th>{name}</th>" for name in ("Title", *columns))
    return (
        f'<html><head>{head}</head><body><div class="tablepager">{pager}</div>'
        '<table id="data-table" class="sortable displaytable">'
        f"<thead><tr>{headers}</tr></thead><tbody>{rows}</tbody></table></body></html>"
    )


def _listing(httpx_mock, board: str, rules: str = "Disallow: /x/attachment/") -> None:
    httpx_mock.add_response(url=ROBOTS, text=f"User-agent: *\n{rules}\n")
    httpx_mock.add_response(url=OPENINGS, text=board)


def _job_page(country: str = "US", **fields: object) -> str:
    posting = {
        "@context": "https://schema.org",
        "@type": "JobPosting",
        "title": "Administrative Assistant",
        "description": "<p><strong>About the job</strong></p><p>Help students.</p>",
        "datePosted": "2026-12-19T20:26:01-06:00",
        "hiringOrganization": {"@type": "Organization", "name": "Kansas City Kansas Community College"},
        "identifier": {"@type": "PropertyValue", "value": JOB_ID},
        "jobLocation": {
            "@type": "Place",
            "address": {
                "@type": "PostalAddress",
                "addressLocality": "Kansas City",
                "addressRegion": "KS",
                "postalCode": "66112",
                "addressCountry": country,
            },
        },
        **fields,
    }
    if posting["hiringOrganization"] is None:
        del posting["hiringOrganization"]
    return f'<script type="application/ld+json">{json.dumps(posting)}</script>'


def test_registry_and_board_address() -> None:
    assert ScraperRegistry.get(ATSType.APPLICANTSTACK) is ApplicantStackScraper
    assert resolve_careers_url(OPENINGS) == (ATSType.APPLICANTSTACK, "kckcc")
    scraper = ApplicantStackScraper("https://KCKCC.applicantstack.com/x/detail/a2s0rr3p2n6q")
    assert scraper.company_slug == "kckcc"
    assert scraper.host == "kckcc.applicantstack.com"
    assert scraper.list_url == OPENINGS


@pytest.mark.parametrize("label", ["www", "www2", "public"])
def test_platform_hosts_are_not_boards(label: str) -> None:
    with pytest.raises(ScraperError):
        ApplicantStackScraper(label.upper())
    with pytest.raises(ScraperError):
        ApplicantStackScraper(f"https://{label}.applicantstack.com/x/openings")


@pytest.mark.parametrize("slug", [
    "", "kckcc.example", "-bad", "bad_slug", "https://example.com/x/openings",
    "https://applicantstack.com", "https://jobs.kckcc.applicantstack.com/x/openings",
])
def test_rejects_invalid_board_names(slug: str) -> None:
    with pytest.raises(ScraperError):
        ApplicantStackScraper(slug)


def test_crawl_delay_paces_the_openings_and_job_pages(httpx_mock, monkeypatch) -> None:
    from ats_scrapers import fetch

    now = 100.0
    waits = []

    async def sleep(seconds: float) -> None:
        nonlocal now
        waits.append(seconds)
        now += seconds

    monkeypatch.setattr(fetch.time, "monotonic", lambda: now)
    monkeypatch.setattr(fetch.asyncio, "sleep", sleep)
    _listing(httpx_mock, _board(_row()), "Crawl-delay: 5\nDisallow: /o/x/")
    httpx_mock.add_response(url=DETAIL, text=_job_page())

    job = ApplicantStackScraper("kckcc").fetch()[0]

    assert job.description
    assert [str(r.url) for r in httpx_mock.get_requests()] == [ROBOTS, OPENINGS, DETAIL]
    assert waits == [5, 5]


def test_robots_can_close_the_openings_page(httpx_mock) -> None:
    httpx_mock.add_response(url=ROBOTS, text="User-agent: *\nDisallow: /x/openings\n")
    with pytest.raises(ScraperError, match=r"robots\.txt"):
        ApplicantStackScraper("kckcc").fetch()
    assert not httpx_mock.get_requests(url=OPENINGS)


def test_robots_can_leave_only_the_listings_open(httpx_mock) -> None:
    _listing(httpx_mock, _board(_row()), "Disallow: /x/detail/")
    job = ApplicantStackScraper("kckcc").fetch()[0]
    assert job.ats_id == JOB_ID
    assert job.description is None
    assert not httpx_mock.get_requests(url=DETAIL)


def test_reads_two_pages_without_reading_job_pages(httpx_mock) -> None:
    rows = _row() + "".join(_row(f"a{i}", even=i % 2 == 1) for i in range(1, 100))
    _listing(httpx_mock, _board(rows, pager="Showing 1 - 100 of 101 | Next"))
    httpx_mock.add_response(
        url=f"{OPENINGS}?pge=2",
        text=_board(
            _row(link="https://KCKCC.applicantstack.com/x/detail/a100?pge=2"),
            pager="Showing 101 - 101 of 101",
        ),
    )

    jobs = ApplicantStackScraper("KCKCC", include_descriptions=False).fetch()

    assert [job.ats_id for job in jobs] == [JOB_ID, *(f"a{i}" for i in range(1, 101))]
    assert [str(r.url) for r in httpx_mock.get_requests()] == [ROBOTS, OPENINGS, f"{OPENINGS}?pge=2"]
    first = jobs[0]
    assert first.global_id == f"applicantstack:{JOB_ID}"
    assert str(first.url) == str(first.apply_url) == DETAIL
    assert first.title == "Administrative Assistant"
    assert first.company == "College - Arts & Sciences"
    assert first.location == "Kansas City, KS"
    assert first.department == "Enrollment"
    assert first.employment_type == "FULL_TIME"
    assert first.posted_at == datetime(2026, 12, 19, tzinfo=UTC)
    assert first.salary_summary == "$40,000 - $50,000"
    assert first.description is first.raw is None


def test_uses_the_employers_columns_and_the_page_title(httpx_mock) -> None:
    columns = (
        "City", "State", "Country", "Locations", "Address", "Division/Section", "Job Type",
        "Starting Salary", "Hourly Pay", "Job Posting Start Date", "Nursing", "Company",
    )
    values = ("Salina", "KS", "US", "", "", "Arts", "Part time", "", "$25/hr", "01/03/2026", "A", "B")
    rows = _row(values=values) + _row("b2", ("", "", "", "Campus", "West"), even=True)
    _listing(httpx_mock, _board(rows, columns=columns, head="<title>Job Openings - KCKCC - East</title>"))

    first, second = ApplicantStackScraper("kckcc", company_name=" ", include_descriptions=False).fetch()

    assert first.company == "KCKCC - East"
    assert first.location == "Salina, KS, US"
    assert first.department == "Arts"
    assert first.employment_type == "PART_TIME"
    assert first.salary_summary == "$25/hr"
    assert first.posted_at == datetime(2026, 1, 3, tzinfo=UTC)
    assert first.raw is None
    assert second.location == "Campus"


@pytest.mark.parametrize(("column", "value", "expected"), [
    ("Full-Time/Part-Time", "Part-Time", "PART_TIME"),
    ("Job Status", "Temporary", "TEMPORARY"),
    ("Status", "Seasonal", "TEMPORARY"),
    ("Job Type", "Contractor", "CONTRACT"),
    ("Type", "Internship", "INTERN"),
    ("Status", "Open", None),
])
def test_employment_and_invalid_date(httpx_mock, column, value, expected) -> None:
    _listing(httpx_mock, _board(_row(values=(value, "02/30/2026")), columns=(column, "Date Posted"), head=""))
    job = ApplicantStackScraper("kckcc", include_descriptions=False).fetch()[0]
    assert job.company == "kckcc.applicantstack.com"
    assert job.employment_type == expected
    assert job.posted_at is None


def test_no_current_openings_is_an_empty_board(httpx_mock) -> None:
    empty = (
        '<tr><td colspan="6" style="font-style:italic">'
        "Sorry, but there are no current job openings at this time.</td></tr>"
    )
    _listing(httpx_mock, _board(empty))
    assert ApplicantStackScraper("kckcc").fetch() == []


@pytest.mark.parametrize(("status", "target"), [
    (301, f"{BOARD}/x/not_found/jobboard"),
    (302, "http://www.applicantstack.com/job-not-found/"),
])
def test_an_openings_redirect_means_no_board(httpx_mock, status, target) -> None:
    httpx_mock.add_response(url=ROBOTS, status_code=404)
    httpx_mock.add_response(url=OPENINGS, status_code=status, headers={"location": target})
    with pytest.raises(CompanyNotFoundError):
        ApplicantStackScraper("kckcc").fetch()


def test_an_unrecognized_page_fails_the_read(httpx_mock) -> None:
    _listing(httpx_mock, "<html><body>Sign in</body></html>")
    with pytest.raises(ScraperError, match="unrecognized"):
        ApplicantStackScraper("kckcc").fetch()


def test_a_repeated_page_leaves_the_read_short(httpx_mock) -> None:
    page = _board(_row(), pager="Showing 1 - 100 of 101")
    _listing(httpx_mock, page)
    httpx_mock.add_response(url=f"{OPENINGS}?pge=2", text=page)
    with pytest.raises(ScraperError, match="returned 1 of 101 announced rows"):
        ApplicantStackScraper("kckcc").fetch()


def test_the_read_stops_at_sixty_pages_even_if_each_adds_a_job(httpx_mock) -> None:
    _listing(httpx_mock, _board(_row("a1"), pager="Showing 1 - 100 of 6,001"))
    for page in range(2, 61):
        httpx_mock.add_response(url=f"{OPENINGS}?pge={page}", text=_board(_row(f"a{page}")))
    with pytest.raises(ScraperError, match="returned 60 of 6001 announced rows"):
        ApplicantStackScraper("kckcc").fetch()


@pytest.mark.parametrize("country", ["US", "USA", "U.S.A.", "United States"])
def test_job_page_fills_the_listing(httpx_mock, country: str) -> None:
    _listing(httpx_mock, _board(_row()))
    httpx_mock.add_response(url=DETAIL, text=_job_page(country))

    job = ApplicantStackScraper("kckcc").fetch()[0]

    assert job.description == "About the job\nHelp students."
    assert job.posted_at == datetime(2026, 12, 20, 2, 26, 1, tzinfo=UTC)
    assert job.company == "Kansas City Kansas Community College"
    assert job.requisition_id == JOB_ID
    assert job.country_iso == "US"
    assert job.locations and (job.locations[0].city, job.locations[0].region) == ("Kansas City", "KS")
    assert job.raw == {"postal_code": "66112"}
    assert job.employment_type == "FULL_TIME"
    assert job.department == "Enrollment"
    assert job.salary_summary == "$40,000 - $50,000"


@pytest.mark.parametrize(("organization", "expected"), [
    (None, "College - Arts & Sciences"),
    ({}, "College - Arts & Sciences"),
    ({"name": None}, "College - Arts & Sciences"),
    ({"name": "   "}, "College - Arts & Sciences"),
    ({"name": "  College of Music  "}, "College of Music"),
])
def test_job_page_uses_the_detail_employer_or_the_listing(httpx_mock, organization, expected) -> None:
    _listing(httpx_mock, _board(_row()))
    httpx_mock.add_response(url=DETAIL, text=_job_page(hiringOrganization=organization))

    job = ApplicantStackScraper("kckcc").fetch()[0]

    assert job.company == expected
    assert job.description == "About the job\nHelp students."


def test_a_job_page_with_missing_fields_keeps_the_listing(httpx_mock) -> None:
    _listing(httpx_mock, _board(_row()))
    httpx_mock.add_response(
        url=DETAIL, text=_job_page(title=None, datePosted=None, jobLocation=None, employmentType="PART_TIME"),
    )
    job = ApplicantStackScraper("kckcc", company_name="  KCKCC  ").fetch()[0]
    assert job.company == "KCKCC"
    assert job.title == "Administrative Assistant"
    assert job.location == "Kansas City, KS"
    assert job.posted_at == datetime(2026, 12, 19, tzinfo=UTC)
    assert job.employment_type == "PART_TIME"
    assert job.description == "About the job\nHelp students."


@pytest.mark.parametrize("status", [404, 410, 302])
def test_a_job_that_closed_keeps_its_listing(httpx_mock, status: int) -> None:
    _listing(httpx_mock, _board(_row()))
    httpx_mock.add_response(url=DETAIL, status_code=status, headers={"location": OPENINGS})
    job = ApplicantStackScraper("kckcc").fetch()[0]
    assert job.ats_id == JOB_ID
    assert job.company == "College - Arts & Sciences"
    assert job.description is None


def _read_once(httpx_mock, known: dict[str, Job], **kwargs: object) -> Job:
    _listing(httpx_mock, _board(_row()))
    httpx_mock.add_response(url=DETAIL, text=_job_page())
    (job,) = ApplicantStackScraper("kckcc", known=known, **kwargs).fetch()
    return job


def test_a_job_listed_as_before_is_taken_from_known(httpx_mock) -> None:
    known: dict[str, Job] = {}
    read = _read_once(httpx_mock, known)
    _listing(httpx_mock, _board(_row()))

    (again,) = ApplicantStackScraper("kckcc", known=known).fetch()

    assert [str(r.url) for r in httpx_mock.get_requests()].count(DETAIL) == 1
    assert again.model_dump(exclude={"fetched_at"}) == read.model_dump(exclude={"fetched_at"})
    assert again.raw == {"postal_code": "66112"}
    assert again.fetched_at >= read.fetched_at


@pytest.mark.parametrize("values", [
    ("Kansas City, KS", "Enrollment", "Full-Time", "12/19/2026", "$45,000"),
    ("Kansas City, KS", "Enrollment", "Full-Time", "12/22/2026", "$40,000   -  $50,000"),
])
def test_a_changed_listing_row_reads_the_job_page_again(httpx_mock, values) -> None:
    known: dict[str, Job] = {}
    _read_once(httpx_mock, known)
    _listing(httpx_mock, _board(_row(values=values)))
    httpx_mock.add_response(url=DETAIL, text=_job_page(title="Senior Administrative Assistant"))

    (again,) = ApplicantStackScraper("kckcc", known=known).fetch()

    assert again.title == known[DETAIL].title == "Senior Administrative Assistant"


def test_a_renamed_board_reads_its_job_pages_again(httpx_mock) -> None:
    known: dict[str, Job] = {}
    _read_once(httpx_mock, known, company_name="KCKCC")
    _listing(httpx_mock, _board(_row()))
    httpx_mock.add_response(url=DETAIL, text=_job_page())

    (again,) = ApplicantStackScraper("kckcc", company_name="Kansas City KCC", known=known).fetch()

    assert again.company == "Kansas City KCC"


PAGE_WITHOUT_DATA = (
    '<h4 class="sectionhead description_head">Description</h4>'
    '<div class="listing_description show_listing_description"><p>Help <b>students</b>.</p>'
    "<ul><li>Full-time</li></ul></div><div class='buttons'>Apply</div>"
)


def test_a_job_page_without_posting_data_gives_the_text_it_shows(httpx_mock) -> None:
    known: dict[str, Job] = {}
    _listing(httpx_mock, _board(_row()))
    httpx_mock.add_response(url=DETAIL, text=PAGE_WITHOUT_DATA)

    (job,) = ApplicantStackScraper("kckcc", known=known).fetch()

    assert job.description == known[DETAIL].description == "Help students.\nFull-time"
    assert (job.title, job.location) == ("Administrative Assistant", "Kansas City, KS")


def test_a_job_page_without_its_description_is_not_stored(httpx_mock) -> None:
    known: dict[str, Job] = {}
    _listing(httpx_mock, _board(_row()))
    httpx_mock.add_response(url=DETAIL, status_code=404)

    ApplicantStackScraper("kckcc", known=known).fetch()

    assert known == {}


def test_a_job_no_longer_listed_leaves_the_read(httpx_mock) -> None:
    known: dict[str, Job] = {}
    _read_once(httpx_mock, known)
    _listing(httpx_mock, _board(""))

    assert ApplicantStackScraper("kckcc", known=known).fetch() == []


def test_get_description_reads_robots_and_paces_a_separate_request(httpx_mock, monkeypatch) -> None:
    _listing(httpx_mock, _board(_row()))
    scraper = ApplicantStackScraper("kckcc", include_descriptions=False)
    job = scraper.fetch()[0]
    httpx_mock.add_response(url=ROBOTS, text="User-agent: *\nCrawl-delay: 5\n")
    httpx_mock.add_response(url=DETAIL, text=_job_page())
    paced = []

    async def wait(pacer: HostPacer, url: str) -> None:
        paced.append((url, pacer._interval))

    monkeypatch.setattr(HostPacer, "wait", wait)
    assert scraper.get_description(job) == "About the job\nHelp students."
    assert scraper.get_description(job) == job.description
    assert paced == [(DETAIL, 5)]
    assert [str(r.url) for r in httpx_mock.get_requests()] == [ROBOTS, OPENINGS, ROBOTS, DETAIL]
