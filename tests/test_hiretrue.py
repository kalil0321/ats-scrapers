from __future__ import annotations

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
from ats_scrapers.scrapers import HireTrueScraper, hiretrue
from ats_scrapers.scrapers.base import ScraperRegistry

SLUG = "e64590f9-2bf7-449a-83a5-2e87b4bbf959"
JOB_ID = "11111111-2222-4333-8444-555555555555"
BOARD = f"https://hiretrue-prod.com/hiretrue/ce3/job-board/{SLUG}"
API = "https://hiretrue-prod.com/hiretrue/api/ce3/job-board"
BOARD_API = f"{API}?externalId={SLUG}"
LIST_API = f"{API}/requisitions?jobBoardPrimaryKey=1053"
DETAIL_API = f"{API}/requisitions/42"
CLOSED = {"statusCode": 3, "errorMessages": ["Incorrect result size: expected 1, actual 0"]}


def _item(**fields: object) -> dict:
    return {
        "externalId": JOB_ID,
        "primaryKey": 42,
        "title": "  Math  \n Teacher  ",
        "requisitionNumber": " 00123 ",
        "subdivision": " Marengo Co ",
        "location": " ** County School System",
        "positionType": " Full Time ",
        "openTimestamp": 1_770_122_096_123,
        "lastPostedTimestamp": 1_775_779_200_000,
        "closeTimestamp": 0,
        "descriptionPreview": '<p>Preview<img src="data:image/png;base64,AA=="></p>',
        **fields,
    }


def _board(httpx_mock, items: list[dict], **fields: object) -> None:
    httpx_mock.add_response(
        url=BOARD_API,
        json={
            "primaryKey": 1053,
            "name": " Public Board ",
            "companyName": " Department of Education ",
            "country": "us",
            **fields,
        },
    )
    httpx_mock.add_response(url=LIST_API, json=items)


def _job(**fields: object) -> Job:
    return Job(**{
        "ats_type": ATSType.HIRETRUE,
        "ats_id": JOB_ID,
        "url": f"{BOARD}/{JOB_ID}",
        "company": "Marengo Co",
        "title": "Math Teacher",
        "country_iso": "US",
        "raw": {"primary_key": 42},
        **fields,
    })


def test_registry() -> None:
    assert ScraperRegistry.get(ATSType.HIRETRUE) is HireTrueScraper


@pytest.mark.parametrize("slug", [
    SLUG, f" {SLUG.upper()} ", BOARD, f"{BOARD}/{JOB_ID}?ref=site",
    f"https://alsde.hiretrue-prod.com/hiretrue/ce3/job-board/{SLUG.upper()}/",
])
def test_recognizes_a_board_or_job_address(slug: str) -> None:
    assert HireTrueScraper(slug).company_slug == SLUG


@pytest.mark.parametrize("slug", [
    "", "acme", SLUG.replace("-", ""), f"{SLUG}/jobs", f"{BOARD}x",
    BOARD.replace("hiretrue-prod.com", "hiretrue.co"),
    BOARD.replace("hiretrue-prod.com", "hiretrue-prod.com.example.org"),
    BOARD.replace("hiretrue-prod.com", "a.b.hiretrue-prod.com"),
    BOARD.replace("https://", "ftp://"),
    BOARD.replace("https://", "https://user@"),
    BOARD.replace("job-board", "other"),
    f"{BOARD.replace('job-board', 'job-application')}/{JOB_ID}",
])
def test_rejects_other_inputs(slug: str) -> None:
    with pytest.raises(ScraperError):
        HireTrueScraper(slug)


def test_requests_carry_a_browser_user_agent(httpx_mock) -> None:
    _board(httpx_mock, [_item()])

    HireTrueScraper(SLUG, include_descriptions=False).fetch()

    agents = {r.headers["user-agent"] for r in httpx_mock.get_requests()}
    assert len(agents) == 1 and "Chrome/" in agents.pop()


def test_lists_open_requisitions_for_their_school_systems(httpx_mock) -> None:
    _board(
        httpx_mock,
        [
            _item(division="South", thirddivision="West", facility="Academy", department=" Math "),
            _item(primaryKey=43, externalId="22222222-2222-4333-8444-555555555555", closeTimestamp=1),
            _item(
                primaryKey=44, externalId="33333333-2222-4333-8444-555555555555", title="Assistant",
                requisitionNumber=" ", subdivision=" ", location=" Mobile, AL ", positionType="PART-TIME",
                openTimestamp=0, lastPostedTimestamp=-1, closeTimestamp=4_070_908_800_000,
            ),
        ],
        subdivisionLabel=" SCHOOL system ",
    )
    before = datetime.now(UTC)
    teacher, assistant = HireTrueScraper(SLUG, include_descriptions=False).fetch()

    assert teacher.ats_id == JOB_ID
    assert teacher.global_id == f"hiretrue:{JOB_ID}"
    assert str(teacher.url) == str(teacher.apply_url) == f"{BOARD}/{JOB_ID}"
    assert (teacher.title, teacher.requisition_id) == ("Math Teacher", "00123")
    assert (teacher.company, teacher.department) == ("Marengo Co", "Math")
    assert (teacher.location, teacher.country_iso) == ("Marengo Co", "US")
    assert (teacher.commitment, teacher.employment_type) == ("Full Time", "FULL_TIME")
    assert teacher.posted_at == datetime(2026, 2, 3, 12, 34, 56, 123000, tzinfo=UTC)
    assert teacher.source_updated_at == datetime(2026, 4, 10, tzinfo=UTC)
    assert teacher.application_deadline is None
    assert before <= teacher.fetched_at <= datetime.now(UTC)
    assert teacher.description is None
    assert teacher.raw == {
        "primary_key": 42, "board": "Public Board", "division": "South",
        "subdivision": "Marengo Co", "thirddivision": "West", "facility": "Academy",
    }
    assert assistant.title == "Assistant"
    assert assistant.company == "Department of Education"
    assert assistant.location == "Mobile, AL"
    assert assistant.employment_type == "PART_TIME"
    assert assistant.requisition_id is assistant.posted_at is assistant.source_updated_at is None
    assert assistant.application_deadline == datetime(2099, 1, 1, tzinfo=UTC)
    assert assistant.raw == {"primary_key": 44, "board": "Public Board"}
    assert all(r.headers["Accept"] == "application/json" for r in httpx_mock.get_requests())


def test_skips_untitled_and_duplicate_requisitions(httpx_mock) -> None:
    _board(httpx_mock, [_item(title=" "), _item(), _item(title="Duplicate")])
    job, = HireTrueScraper(SLUG, include_descriptions=False).fetch()
    assert job.title == "Math Teacher"


def test_placeholder_location_off_school_boards(httpx_mock) -> None:
    _board(httpx_mock, [_item(location="** Statewide", subdivision="State Parks")], subdivisionLabel="Division")
    job, = HireTrueScraper(SLUG, include_descriptions=False).fetch()
    assert (job.company, job.location, job.is_remote) == ("Department of Education", None, None)


def test_remote_placeholder(httpx_mock) -> None:
    _board(httpx_mock, [_item(location="** Remote / Telecommute")], subdivisionLabel="Division")
    job, = HireTrueScraper(SLUG, include_descriptions=False).fetch()
    assert (job.location, job.is_remote) == (None, True)


@pytest.mark.parametrize(("company", "catalogue", "expected"), [
    (" State of Missouri ", "Catalogue", "State of Missouri"),
    (" ", "Catalogue", "Catalogue"),
    (None, "", "Public Board"),
])
def test_company_on_other_boards(httpx_mock, company, catalogue, expected) -> None:
    _board(httpx_mock, [_item()], companyName=company, subdivisionLabel="Agency")
    scraper = scraper_for({"name": catalogue, "slug": SLUG}, ats="hiretrue", include_descriptions=False)

    assert scraper.fetch()[0].company == expected


@pytest.mark.parametrize(("label", "employment"), [
    ("Full Time Intern", "INTERN"), ("Seasonal", "TEMPORARY"), ("Temporary", "TEMPORARY"),
    ("contractor", "CONTRACT"), ("Other", None), (None, None),
])
def test_employment_types(httpx_mock, label, employment) -> None:
    _board(httpx_mock, [_item(positionType=label)])
    assert HireTrueScraper(SLUG, include_descriptions=False).fetch()[0].employment_type == employment


def test_reads_sections_without_sending_inline_images_to_the_parser(httpx_mock, monkeypatch) -> None:
    _board(httpx_mock, [_item()])
    httpx_mock.add_response(
        url=DETAIL_API, match_headers={"Accept": "application/json"},
        json={
            "descriptionSection1": '<p>Teach &amp; plan.</p><img alt="1 > 0" src="data:image/png;base64,AA==">',
            "descriptionSection2": "<IMG SRC = 'DATA:image/png;base64,AA=='/>",
            "descriptionSection3": "<p>Degree</p><p>License</p>",
            "descriptionSection4": None,
            "descriptionSection5": "Apply today.",
            "salary": " $52,488.00-$65,016.00 ", "salaryType": "perYear",
        },
    )
    parse = hiretrue.body_text
    sections = []

    def record_section(value):
        sections.append(value)
        return parse(value)

    monkeypatch.setattr(hiretrue, "body_text", record_section)
    job, = HireTrueScraper(SLUG).fetch()

    assert all("base64" not in section for section in sections)
    assert job.description == "Teach & plan.\nDegree\nLicense\nApply today."
    assert job.salary_summary == "$52,488.00-$65,016.00"
    assert (job.salary_min, job.salary_max) == (52488, 65016)
    assert (job.salary_period, job.salary_currency) == ("YEAR", "USD")


@pytest.mark.parametrize(("salary", "unit", "country", "low", "high", "period", "currency"), [
    ("36,679.68", "perYear", "US", 36679.68, 36679.68, "YEAR", "USD"),
    ("$17.50", "perHour", None, 17.50, 17.50, "HOUR", "USD"),
    ("$52,488-$65,016", "perYear", "US", 52488, 65016, "YEAR", "USD"),
    ("0-200", "perDay", "GB", 200, 200, "DAY", None),
    ("750", "perWeek", "US", 750, 750, "WEEK", "USD"),
    ("2,000", "perMonth", "US", 2000, 2000, "MONTH", "USD"),
    ("$50k-$65k", "perYear", "US", 50000, 65000, "YEAR", "USD"),
    ("$52,488-$65,016 (10 months)", "perYear", "US", 52488, 65016, "YEAR", "USD"),
    ("$22/hr", "perHour", "US", 22, 22, "HOUR", "USD"),
    ("$22/hr (10 months)", "perHour", "US", 22, 22, "HOUR", "USD"),
    ("", "perHour", "US", None, None, None, None),
    ("$0.00", "perHour", "US", None, None, None, None),
])
def test_salary(httpx_mock, salary, unit, country, low, high, period, currency) -> None:
    httpx_mock.add_response(url=DETAIL_API, json={"salary": salary, "salaryType": unit})

    job = HireTrueScraper(SLUG).get_details(_job(country_iso=country))

    assert (job.salary_min, job.salary_max) == (low, high)
    assert (job.salary_period, job.salary_currency) == (period, currency)
    assert job.salary_summary == (salary if low else None)


@pytest.mark.parametrize("salary", ["Commensurate with experience", "Grade 2", "10 months"])
def test_salary_without_a_clear_amount_keeps_the_summary(httpx_mock, salary: str) -> None:
    httpx_mock.add_response(url=DETAIL_API, json={"salary": f" {salary} ", "salaryType": "perYear"})
    job = HireTrueScraper(SLUG).get_details(_job())
    assert job.salary_summary == salary
    assert job.salary_min is job.salary_max is None
    assert job.salary_period is job.salary_currency is None


@pytest.mark.parametrize("body", ["", "{}", "null"])
def test_unknown_board(httpx_mock, body: str) -> None:
    httpx_mock.add_response(url=BOARD_API, text=body)
    with pytest.raises(CompanyNotFoundError):
        HireTrueScraper(SLUG).fetch()


@pytest.mark.parametrize("flag", ["internal", "permissioned", "requiresInvitation"])
def test_private_board(httpx_mock, flag: str) -> None:
    httpx_mock.add_response(url=BOARD_API, json={"primaryKey": 1053, flag: True})
    with pytest.raises(CompanyNotFoundError, match="not a public board"):
        HireTrueScraper(SLUG).fetch()


def test_empty_board(httpx_mock) -> None:
    _board(httpx_mock, [])
    assert HireTrueScraper(SLUG).fetch() == []


@pytest.mark.parametrize("status", [400, 403, 503])
def test_detail_failure_keeps_the_listing(httpx_mock, status: int) -> None:
    _board(httpx_mock, [_item()])
    httpx_mock.add_response(url=DETAIL_API, status_code=status, json=CLOSED, is_reusable=True)

    job, = HireTrueScraper(SLUG).fetch()

    assert (job.ats_id, job.description, job.salary_summary) == (JOB_ID, None, None)


def test_get_details_returns_a_filled_copy_in_one_request(httpx_mock) -> None:
    _board(httpx_mock, [_item()])
    scraper = HireTrueScraper(SLUG, include_descriptions=False)
    job, = scraper.fetch()
    original = job.model_copy(deep=True)
    httpx_mock.add_response(
        url=DETAIL_API, match_headers={"Accept": "application/json"},
        json={"descriptionSection1": "<p>Teach.</p>", "salary": "$17.50", "salaryType": "perHour"},
    )

    detail = scraper.get_details(job)

    assert detail is not job
    assert job == original
    assert detail.description == "Teach."
    assert (detail.salary_min, detail.salary_max, detail.salary_period) == (17.5, 17.5, "HOUR")
    assert detail.raw == job.raw
    assert len(httpx_mock.get_requests()) == 3


def test_get_description_caps_the_text(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL_API, json={"descriptionSection1": "a" * 30_000})
    assert HireTrueScraper(SLUG).get_description(_job()) == "a" * 25_000


def test_closed_detail(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL_API, status_code=400, json=CLOSED, is_reusable=True)
    scraper = HireTrueScraper(SLUG)
    with pytest.raises(PostingClosedError):
        scraper.get_details(_job())
    assert scraper.get_description(_job()) is None


def test_unrelated_bad_request_preserves_the_source_code(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL_API, status_code=400, json={"statusCode": 3, "errorMessages": ["Invalid"]})
    with pytest.raises(DetailFetchError) as error:
        HireTrueScraper(SLUG).get_details(_job())
    assert (error.value.status_code, error.value.error_code) == (400, "3")


@pytest.mark.parametrize(("status", "body"), [
    (400, "Bad request"), (404, "Not found"), (503, "expected 1, actual 0"), (200, "<html>"),
])
def test_detail_error_keeps_the_answer(httpx_mock, status: int, body: str) -> None:
    httpx_mock.add_response(url=DETAIL_API, status_code=status, text=body, is_reusable=True)
    scraper = HireTrueScraper(SLUG)

    with pytest.raises(DetailFetchError) as error:
        scraper.get_details(_job())

    assert error.value.status_code == status
    assert error.value.url == DETAIL_API
    assert error.value.body == body
    assert len(httpx_mock.get_requests()) == 1
    assert scraper.get_description(_job()) is None


def test_detail_without_an_answer(httpx_mock) -> None:
    httpx_mock.add_exception(httpx.ReadTimeout("timeout"), url=DETAIL_API)
    with pytest.raises(DetailFetchError) as error:
        HireTrueScraper(SLUG).get_details(_job())

    assert error.value.status_code is None
    assert isinstance(error.value.__cause__, httpx.ReadTimeout)


@pytest.mark.parametrize("fields", [
    {"raw": None}, {"raw": {"primary_key": True}}, {"url": BOARD},
    {"url": f"{BOARD.replace(SLUG, '5effe9b2-4b89-494b-ac76-c45e25190768')}/{JOB_ID}"},
    {"url": f"{BOARD.replace('hiretrue-prod.com', 'example.org')}/{JOB_ID}"},
])
def test_invalid_detail_target_sends_no_request(httpx_mock, fields: dict) -> None:
    with pytest.raises(DetailFetchError) as error:
        HireTrueScraper(SLUG).get_details(_job(**fields))
    assert error.value.status_code is None
    assert not httpx_mock.get_requests()
