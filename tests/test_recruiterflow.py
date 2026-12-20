from __future__ import annotations

import json
from datetime import UTC, datetime

import httpx
import pytest

from ats_scrapers import scraper_for
from ats_scrapers.exceptions import (
    CompanyNotFoundError,
    DetailFetchError,
    PostingClosedError,
    ScraperError,
)
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers import RecruiterflowScraper
from ats_scrapers.scrapers.base import ScraperRegistry

BOARD = "https://recruiterflow.com/acme/jobs"
META = (
    '<meta property="og:description" content="Other Brand is hiring!">'
    '<meta name="twitter:label2" content="Company"/>'
    '<meta name="twitter:data2" content="  Acme &amp; Co  "/>'
)


def _groups() -> dict:
    engineer = {
        "job_id": 7, "job_name": "  Software \n Engineer ", "details": "  Saint   Louis, MO ",
        "employment_type": " Full time ", "last_opened": "2026-12-20T03:45:03+0000",
        "remote_type": "Hybrid", "apply_link": "Acme/jobs/7",
    }
    writer = {
        "job_id": "8", "job_name": "Writer", "details": " REMOTE ", "remote_type": None,
        "last_opened": "2026-12-19T23:30:00-0500",
    }
    planner = {
        "job_id": 9, "job_name": "Planner", "details": "San Francisco, CA, USA",
        "employment_type": "Contract", "remote_type": "Remote",
    }
    return {
        "group": [["Openings", [engineer, writer, planner]]],
        "department": [["Editorial", [writer]], ["IT", [engineer]], ["  ", [planner]]],
        "location": [["Remote", [writer]], ["Saint Louis", [engineer]], ["San Francisco", [planner]]],
    }


def _board(groups: dict | None = None, *, meta: str = META) -> str:
    data = json.dumps(_groups() if groups is None else groups)
    return (
        f"<html><head><title>Careers at Braven Tech</title>{meta}</head>"
        f"<script>window.jobsList = {data}; window.filters = {{}};</script></html>"
    )


def _job_page(**fields: object) -> str:
    posting = {
        "@context": "https://schema.org", "@type": "JobPosting",
        "title": "Different title", "description": "<p>Build <b>tools</b> &amp; apps.</p>",
        "hiringOrganization": {"name": "Other Brand"}, "datePosted": "2026-12-18",
        "employmentType": "CONTRACTOR", "identifier": {"value": "internal-123"},
        "jobLocationType": "TELECOMMUTE",
        "jobLocation": {"address": {
            "addressLocality": "saint louis", "addressRegion": "mo", "addressCountry": "USA",
        }},
        "baseSalary": {
            "currency": "USD", "value": {"minValue": 85000, "maxValue": 98000, "unitText": "YEAR"},
        },
        **fields,
    }
    return f'<script type="application/ld+json">{json.dumps(posting)}</script>'


def _listing(url: str = f"{BOARD}/7") -> Job:
    return Job(
        url=url, title="Software Engineer", company="Acme", ats_id="7",
        ats_type=ATSType.RECRUITERFLOW, location="Saint Louis, MO", workplace_type="hybrid",
    )


def test_registry() -> None:
    assert ScraperRegistry.get(ATSType.RECRUITERFLOW) is RecruiterflowScraper


@pytest.mark.parametrize(("address", "slug"), [
    ("  Pink-Tile  ", "pink-tile"),
    ("DB_6797d629532d51b0dc488f5c90df1347", "db_6797d629532d51b0dc488f5c90df1347"),
    ("https://recruiterflow.com/TheGiantBullseye/jobs/", "thegiantbullseye"),
    ("https://www.recruiterflow.com/Acme/jobs/42/apply?ref=web#form", "acme"),
    ("AptTalent.co.uk", "apttalent.co.uk"),
    ("https://recruiterflow.com/www.theheadhunter.eu/jobs", "www.theheadhunter.eu"),
])
def test_board_name(address: str, slug: str) -> None:
    assert RecruiterflowScraper(address).company_slug == slug


@pytest.mark.parametrize("slug", [
    "", " ", "a b", ".a", "..", "a/b", "a?b", "café", "http://recruiterflow.com/acme/jobs",
    "https://example.com/acme/jobs", "https://recruiterflow.com/pricing",
    "https://recruiterflow.com/acme/jobs-extra", "https://recruiterflow.com/../jobs",
])
def test_rejects_invalid_boards(slug: str) -> None:
    with pytest.raises(ScraperError):
        RecruiterflowScraper(slug)


def test_listing_combines_all_three_groupings(httpx_mock) -> None:
    httpx_mock.add_response(url=BOARD, text=_board())

    engineer, writer, planner = RecruiterflowScraper(
        "Acme", company_name="Catalogue name", include_descriptions=False,
    ).fetch()

    assert [job.ats_id for job in (engineer, writer, planner)] == ["7", "8", "9"]
    assert engineer.ats_type == ATSType.RECRUITERFLOW
    assert str(engineer.url) == str(engineer.apply_url) == f"{BOARD}/7"
    assert engineer.title == "Software Engineer"
    assert engineer.company == "Acme & Co"
    assert engineer.department == "IT"
    assert (engineer.location, engineer.country_iso) == ("Saint Louis, MO", None)
    assert (engineer.is_remote, engineer.workplace_type) == (None, "hybrid")
    assert (engineer.commitment, engineer.employment_type) == ("Full time", "FULL_TIME")
    assert engineer.posted_at == datetime(2026, 12, 20, 3, 45, 3, tzinfo=UTC)
    assert engineer.fetched_at.tzinfo == UTC
    assert engineer.description is None
    assert writer.department == "Editorial"
    assert (writer.is_remote, writer.location) == (True, None)
    assert writer.posted_at == datetime(2026, 12, 20, 4, 30, tzinfo=UTC)
    assert planner.department is None
    assert (planner.location, planner.country_iso) == ("San Francisco, CA, USA", "US")
    assert (planner.is_remote, planner.workplace_type) == (True, "remote")
    assert planner.employment_type == "CONTRACT"


def test_jobs_can_appear_in_just_one_grouping(httpx_mock) -> None:
    groups = {
        "department": [["Engineering", [{"job_id": 7, "job_name": "Engineer"}]]],
        "location": [["Remote", [{"job_id": 8, "job_name": "Writer"}]]],
        "group": [["Other", [
            {"job_id": "x", "job_name": "Writer"}, {"job_id": 9, "job_name": "  "},
            {"job_id": 1.5, "job_name": "Analyst"}, {"job_name": "No number"},
        ]]],
    }
    httpx_mock.add_response(url=BOARD, text=_board(groups))
    jobs = RecruiterflowScraper("acme", include_descriptions=False).fetch()
    assert [(job.ats_id, job.department) for job in jobs] == [("7", "Engineering"), ("8", None)]


@pytest.mark.parametrize(("label", "expected"), [
    ("Part Time", "PART_TIME"), ("FREELANCE", "CONTRACT"), ("Internship", "INTERN"),
    ("Temporary", "TEMPORARY"), ("Other", None),
])
def test_employment_labels(httpx_mock, label: str, expected: str | None) -> None:
    item = {"job_id": 1, "job_name": "Clerk", "employment_type": label}
    httpx_mock.add_response(url=BOARD, text=_board({"group": [["", [item]]]}))
    job, = RecruiterflowScraper("acme", include_descriptions=False).fetch()
    assert (job.commitment, job.employment_type) == (label, expected)


@pytest.mark.parametrize("mode", ["On-site", "Onsite", "On site"])
def test_onsite_job_without_a_location(httpx_mock, mode: str) -> None:
    item = {"job_id": 1, "job_name": "Clerk", "remote_type": mode, "details": "   "}
    httpx_mock.add_response(url=BOARD, text=_board({"location": [["", [item]]]}))
    job, = RecruiterflowScraper("acme", include_descriptions=False).fetch()
    assert (job.location, job.workplace_type) == (None, "onsite")


@pytest.mark.parametrize(("meta", "name", "expected"), [
    ('<meta property="og:description" content="Smith &amp; Co is hiring!">', "Other", "Smith & Co"),
    ("", "Catalogue name", "Catalogue name"),
    ("", None, "acme"),
])
def test_company_fallbacks(httpx_mock, meta: str, name: str | None, expected: str) -> None:
    httpx_mock.add_response(url=BOARD, text=_board(meta=meta))
    scraper = scraper_for(
        {"slug": "acme", "name": name}, ats="recruiterflow", include_descriptions=False,
    )
    assert {job.company for job in scraper.fetch()} == {expected}


def test_job_pages_add_details_and_preserve_listing_fields(httpx_mock) -> None:
    httpx_mock.add_response(url=BOARD, text=_board())
    httpx_mock.add_response(url=f"{BOARD}/7", text=_job_page())
    httpx_mock.add_response(url=f"{BOARD}/8", text=_job_page(description="Write.", baseSalary=None))
    httpx_mock.add_response(url=f"{BOARD}/9", status_code=404)

    engineer, writer, planner = RecruiterflowScraper("acme").fetch()

    assert engineer.description == "Build tools & apps."
    assert (engineer.salary_min, engineer.salary_max) == (85000, 98000)
    assert (engineer.salary_currency, engineer.salary_period) == ("USD", "YEAR")
    assert engineer.country_iso == "US"
    assert engineer.locations and engineer.locations[0].city == "saint louis"
    assert (engineer.title, engineer.company, engineer.location) == ("Software Engineer", "Acme & Co", "Saint Louis, MO")
    assert engineer.posted_at == datetime(2026, 12, 20, 3, 45, 3, tzinfo=UTC)
    assert (engineer.is_remote, engineer.workplace_type) == (None, "hybrid")
    assert engineer.employment_type == "FULL_TIME"
    assert engineer.requisition_id is None
    assert (writer.description, writer.employment_type, writer.salary_min) == ("Write.", "CONTRACT", None)
    assert (writer.is_remote, writer.location) == (True, None)
    assert (planner.ats_id, planner.description) == ("9", None)


def test_unreadable_job_pages_leave_the_listing_intact(httpx_mock) -> None:
    httpx_mock.add_response(url=BOARD, text=_board())
    httpx_mock.add_response(url=f"{BOARD}/7", status_code=500)
    httpx_mock.add_response(url=f"{BOARD}/8", text="Sign in")
    httpx_mock.add_response(url=f"{BOARD}/9", text=_job_page(jobLocation=None))
    engineer, writer, planner = RecruiterflowScraper("acme").fetch()
    assert engineer.description is writer.description is None
    assert (planner.description, planner.country_iso) == ("Build tools & apps.", "US")


def test_empty_board(httpx_mock) -> None:
    httpx_mock.add_response(url=BOARD, text=_board({"department": [], "group": [], "location": []}))
    assert RecruiterflowScraper("acme").fetch() == []


@pytest.mark.parametrize("status", [404, 302])
def test_unknown_board(httpx_mock, status: int) -> None:
    httpx_mock.add_response(url=BOARD, status_code=status, headers={"Location": "https://recruiterflow.com/"})
    with pytest.raises(CompanyNotFoundError):
        RecruiterflowScraper("acme").fetch()


@pytest.mark.parametrize("page", ["<html>Sign in</html>", "<script>window.jobsList = {broken};</script>"])
def test_unrecognized_board(httpx_mock, page: str) -> None:
    httpx_mock.add_response(url=BOARD, text=page)
    with pytest.raises(ScraperError):
        RecruiterflowScraper("acme").fetch()


def test_get_details_fills_a_copy(httpx_mock) -> None:
    job = _listing()
    before = job.model_copy(deep=True)
    httpx_mock.add_response(url=str(job.url), text=_job_page())
    read = RecruiterflowScraper("acme").get_details(job)
    assert job == before
    assert read is not job
    assert read.description == "Build tools & apps."
    assert read.salary_min == 85000
    assert read.country_iso == "US"
    assert read.employment_type == "CONTRACT"
    assert (read.location, read.company, read.title) == (job.location, job.company, job.title)
    assert read.posted_at is None


def test_get_details_closed(httpx_mock) -> None:
    httpx_mock.add_response(url=f"{BOARD}/7", status_code=404)
    with pytest.raises(PostingClosedError):
        RecruiterflowScraper("acme").get_details(_listing())


@pytest.mark.parametrize("status", [200, 302, 500])
def test_get_details_reports_failed_responses_once(httpx_mock, status: int) -> None:
    httpx_mock.add_response(
        url=f"{BOARD}/7", status_code=status, text="No job", headers={"Location": BOARD},
    )
    with pytest.raises(DetailFetchError) as error:
        RecruiterflowScraper("acme").get_details(_listing())
    assert error.value.status_code == status
    assert error.value.body == "No job"
    assert error.value.url == f"{BOARD}/7"
    assert len(httpx_mock.get_requests()) == 1


def test_get_details_transport_error(httpx_mock) -> None:
    httpx_mock.add_exception(httpx.ReadTimeout("timeout"), url=f"{BOARD}/7")
    with pytest.raises(DetailFetchError) as error:
        RecruiterflowScraper("acme").get_details(_listing())
    assert error.value.status_code is None
    assert isinstance(error.value.__cause__, httpx.ReadTimeout)
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.parametrize("url", [
    "https://recruiterflow.com/other/jobs/7", "https://example.com/acme/jobs/7",
    BOARD, f"{BOARD}/7/apply", f"{BOARD}/8",
])
def test_get_details_rejects_a_different_job_before_requesting(httpx_mock, url: str) -> None:
    with pytest.raises(DetailFetchError):
        RecruiterflowScraper("acme").get_details(_listing(url))
    assert not httpx_mock.get_requests()


def test_get_description_adopts_the_other_fields(httpx_mock) -> None:
    job = _listing()
    httpx_mock.add_response(url=str(job.url), text=_job_page())
    assert RecruiterflowScraper("acme").get_description(job) == "Build tools & apps."
    assert job.description is None
    assert (job.salary_max, job.country_iso, job.employment_type) == (98000, "US", "CONTRACT")
    assert job.locations and job.locations[0].region == "mo"


@pytest.mark.parametrize("status", [404, 500])
def test_get_description_returns_none_on_failure(httpx_mock, status: int) -> None:
    job = _listing()
    before = job.model_copy(deep=True)
    httpx_mock.add_response(url=str(job.url), status_code=status)
    assert RecruiterflowScraper("acme").get_description(job) is None
    assert job == before
