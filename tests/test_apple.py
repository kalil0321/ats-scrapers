"""Apple: the whole list in the ``newest`` order, one job per position, and the JSON of a posting."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from ats_scrapers.exceptions import DetailFetchError, PostingClosedError, ScraperError
from ats_scrapers.fetch import DEFAULT_RETRIES
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers import AppleScraper, ScraperRegistry

CSRF_URL = "https://jobs.apple.com/api/v1/CSRFToken"
SEARCH_URL = "https://jobs.apple.com/api/v1/search"
US = {"countryName": "United States of America", "countryID": "iso-country-USA"}
PAY = (
    "<p>At Apple, base pay is one part of our total compensation package. The base pay range for this role is between "
    "{} and {}, and your base pay will depend on your skills.</p>"
)


@pytest.fixture(autouse=True)
def token(httpx_mock) -> None:
    httpx_mock.add_response(url=CSRF_URL, headers={"x-apple-csrf-token": "tok-123"}, json={}, is_optional=True)


def place(name: str = "Cupertino", level: int = 5, **country: str) -> dict[str, Any]:
    return {"name": name, "city": "", "stateProvince": "", "level": level, **(country or US)}


def row(position: str = "200", code: str = "0836", **fields: Any) -> dict[str, Any]:
    return {
        "id": f"{position}-{code}", "reqId": f"{position}-{code}", "positionId": position,
        "postingTitle": "Software Engineer", "transformedPostingTitle": "software-engineer", "jobSummary": "Build things.",
        "postDateInGMT": "2026-12-01T10:00:00.000Z", "standardWeeklyHours": 40, "homeOffice": False,
        "managedPipelineRole": False, "team": {"teamName": "Hardware", "teamCode": "HDW"}, "locations": [place()], **fields,
    }


def serve(httpx_mock, rows: list[dict[str, Any]], total: int | None = None) -> list[dict[str, Any]]:
    asked: list[dict[str, Any]] = []

    def reply(request: httpx.Request) -> httpx.Response:
        asked.append(json.loads(request.content) | {"token": request.headers["X-Apple-CSRF-Token"]})
        start = (asked[-1]["page"] - 1) * 20
        count = len(rows) if total is None else total
        return httpx.Response(200, json={"res": {"searchResults": rows[start:start + 20], "totalRecords": count}})

    httpx_mock.add_callback(reply, url=SEARCH_URL, is_reusable=True)
    return asked


def read(**options: Any) -> list[Job]:
    return AppleScraper("apple", include_descriptions=False, **options).fetch()


def posting(position: str = "200", **fields: Any) -> dict[str, Any]:
    return {"res": {
        "jobNumber": position, "jobSummary": "Build things.", "description": "Write code.", "minimumQualifications": "A degree.",
        "locations": [{"name": "Cupertino", "city": "Cupertino", "stateProvince": "California", "level": 5, **US}], **fields,
    }}


def footer(low: str, high: str) -> dict[str, Any]:
    return {"localizations": {"en_US": [
        {"name": "Pay & Benefits", "content": PAY.format(low, high)},
        {"name": "EEO Statement", "content": "<p>Apple is an equal opportunity employer.</p>"},
    ]}}


def test_registry_resolves_apple() -> None:
    assert ScraperRegistry.get(ATSType.APPLE) is AppleScraper


def test_every_page_is_read_in_the_order_that_lists_them_all(httpx_mock) -> None:
    asked = serve(httpx_mock, [row(str(i)) for i in range(45)])

    jobs = read()

    assert sorted(call["page"] for call in asked) == [1, 2, 3]
    assert {(call["sort"], call["token"]) for call in asked} == {("newest", "tok-123")}
    assert {job.ats_id for job in jobs} == {str(i) for i in range(45)}


def test_the_places_of_a_position_make_one_job(httpx_mock) -> None:
    india = {"countryName": "India", "countryID": "iso-country-IND"}
    rows = [
        row(code="7046", locations=[place("Delhi NCR Metro", 4, **india)], postDateInGMT="2026-12-03T00:00:00.000Z"),
        row(code="0321", locations=[place("Bengaluru", **india)]),
    ]
    serve(httpx_mock, rows)
    job, = read()
    httpx_mock.reset()
    httpx_mock.add_response(url=CSRF_URL, headers={"x-apple-csrf-token": "tok-123"}, json={})
    serve(httpx_mock, rows[::-1])
    again, = read()

    assert (job.ats_id, job.requisition_id, job.location) == ("200", "200-0321", "Bengaluru; Delhi NCR Metro")
    assert [(p.label, p.city, p.country_iso) for p in job.locations] == [
        ("Bengaluru", "Bengaluru", "IN"), ("Delhi NCR Metro", None, "IN"),
    ]
    assert job.country_iso == "IN"
    assert job.posted_at == datetime(2026, 12, 1, 10, tzinfo=UTC)
    assert job.description is None
    assert again.model_dump(exclude={"fetched_at", "uuid"}) == job.model_dump(exclude={"fetched_at", "uuid"})


def test_an_evergreen_role_has_no_date_in_the_list(httpx_mock) -> None:
    serve(httpx_mock, [row(managedPipelineRole=True)])

    assert read()[0].posted_at is None


@pytest.mark.parametrize("failure", [httpx.ReadTimeout("slow"), 503, 429])
def test_a_passing_failure_is_tried_again(httpx_mock, failure) -> None:
    if isinstance(failure, int):
        httpx_mock.add_response(url=SEARCH_URL, status_code=failure)
    else:
        httpx_mock.add_exception(failure, url=SEARCH_URL)
    serve(httpx_mock, [row()])

    assert len(read()) == 1


def test_a_page_that_stays_down_fails_the_read(httpx_mock) -> None:
    """A list without one of its pages would close 20 jobs."""
    httpx_mock.add_response(
        url=SEARCH_URL, json={"res": {"searchResults": [row(str(i)) for i in range(20)], "totalRecords": 40}},
    )
    for _ in range(DEFAULT_RETRIES):
        httpx_mock.add_exception(httpx.ReadTimeout("down"), url=SEARCH_URL)

    with pytest.raises(ScraperError, match="page 2 failed"):
        read()


def test_a_list_short_of_a_page_fails_the_read(httpx_mock) -> None:
    serve(httpx_mock, [row(str(i)) for i in range(60)], total=80)

    with pytest.raises(ScraperError, match="listed 60 of 80"):
        read()


def test_a_position_closed_during_the_read_does_not_fail_it(httpx_mock) -> None:
    serve(httpx_mock, [row(str(i)) for i in range(59)], total=60)

    assert len(read()) == 59


def test_a_refused_search_is_not_tried_again(httpx_mock) -> None:
    httpx_mock.add_response(url=SEARCH_URL, status_code=401, text="stale")

    with pytest.raises(ScraperError, match="401"):
        read()


@pytest.mark.parametrize("answer", [{"status_code": 500}, {"json": None}], ids=["server error", "no posting"])
def test_descriptions_come_from_the_posting(httpx_mock, answer) -> None:
    serve(httpx_mock, [row("200"), row("201")])
    httpx_mock.add_response(url="https://jobs.apple.com/api/v1/jobDetails/200?locale=en-us", json=posting())
    httpx_mock.add_response(url="https://jobs.apple.com/api/v1/jobDetails/201?locale=en-us", **answer)

    jobs = {job.ats_id: job for job in AppleScraper("apple").fetch()}

    assert jobs["200"].description == (
        "Build things.\n\n## Description\n\nWrite code.\n\n## Minimum qualifications\n\nA degree."
    )
    assert jobs["201"].description == "Build things."


def test_the_postings_go_through_the_transport_of_the_scraper() -> None:
    asked = []

    def reply(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        if request.url.path.endswith("CSRFToken"):
            return httpx.Response(200, headers={"x-apple-csrf-token": "t"})
        if request.url.path.endswith("search"):
            return httpx.Response(200, json={"res": {"searchResults": [row("200")], "totalRecords": 1}})
        return httpx.Response(200, json=posting())

    [job] = AppleScraper("apple", transport=httpx.MockTransport(reply)).fetch()

    assert asked[-1] == "/api/v1/jobDetails/200"
    assert "Write code." in job.description


def test_a_section_may_come_only_among_the_localized_texts(httpx_mock) -> None:
    localized = {"en_US": {"posting": {"description": "Other.", "preferredQualifications": "Ten years."}}}

    job = detail(httpx_mock, responsibilities="Ship it.\nFix it.", localizations=localized)

    assert job.description == (
        "Build things.\n\n## Description\n\nWrite code.\n\n## Responsibilities\n\nShip it.\nFix it."
        "\n\n## Minimum qualifications\n\nA degree.\n\n## Preferred qualifications\n\nTen years."
    )


def detail(httpx_mock, *, job_id: str = "200", status: int = 200, **fields: Any) -> Job:
    body = posting(**fields) if status == 200 else {"error": "jobsite.general.serviceError"}
    httpx_mock.add_response(url=f"https://jobs.apple.com/api/v1/jobDetails/{job_id}?locale=en-us", json=body, status_code=status)
    job = Job(url=f"https://jobs.apple.com/en-us/details/{job_id}/x", title="Software Engineer", company="Apple",
              ats_type=ATSType.APPLE, ats_id=job_id, location="Cupertino")
    return AppleScraper("apple").get_details(job)


@pytest.mark.parametrize(
    ("ranges", "expected"),
    [
        ([("$122,700", "$214,300")], (122_700, 214_300, "YEAR", "$122,700 - $214,300 per year")),
        ([("$23.00", "$30.59/hr")], (23, 30.59, "HOUR", "$23.00 - $30.59 per hour")),
        ([("$100,000", "$150,000"), ("$120,000", "$180,000")], (100_000, 180_000, "YEAR", "$100,000 - $180,000 per year")),
        ([("$100,000", "$150,000"), ("$23.00", "$30.59/hr")], (None, None, None, None)),
        ([], (None, None, None, None)),
    ],
)
def test_the_pay_of_the_places(httpx_mock, ranges, expected) -> None:
    job = detail(httpx_mock, postingFooters=[footer(*pay) for pay in ranges])

    assert (job.salary_min, job.salary_max, job.salary_period, job.salary_summary) == expected
    assert job.salary_currency == ("USD" if expected[0] else None)
    assert job.description.count("## Pay & Benefits") == len(ranges)
    assert "equal opportunity" not in job.description


def test_the_posting_names_the_state_and_keeps_the_place(httpx_mock) -> None:
    job = detail(httpx_mock)

    assert job.location == "Cupertino"
    assert [(p.label, p.city, p.region, p.country_iso) for p in job.locations] == [("Cupertino", "Cupertino", "California", "US")]


def test_a_moved_position_keeps_nothing_of_its_old_place(httpx_mock) -> None:
    httpx_mock.add_response(json=posting())
    job = Job(url="https://jobs.apple.com/en-us/details/200/x", title="Engineer", company="Apple", ats_type=ATSType.APPLE,
              ats_id="200", location="Paris", country_iso="FR", region="Ile-de-France", lat=48.8, lon=2.3)

    moved = AppleScraper("apple").get_details(job)

    assert (moved.location, moved.country_iso, moved.region, moved.lat, moved.lon) == ("Cupertino", "US", None, None, None)


def test_an_evergreen_role_is_dated_by_its_first_place(httpx_mock) -> None:
    job = detail(httpx_mock, postingPostLocationData={"en_US": {
        "a": {"postingDate": "2026-12-16T00:49:01.391+00:00"}, "b": {"postingDate": "2026-12-20T00:00:00+00:00"},
    }})

    assert job.posted_at == datetime(2026, 12, 16, 0, 49, 1, 391_000, tzinfo=UTC)


def test_a_closed_position_is_told_from_a_failed_read(httpx_mock) -> None:
    with pytest.raises(PostingClosedError):
        detail(httpx_mock, status=404)

    with pytest.raises(DetailFetchError) as failure:
        detail(httpx_mock, status=503)
    assert failure.value.status_code == 503


@pytest.mark.parametrize("fields", [{"position": "201"}, {"jobSummary": "", "description": None, "minimumQualifications": ""}])
def test_another_posting_or_one_without_text_is_refused(httpx_mock, fields) -> None:
    with pytest.raises(DetailFetchError):
        detail(httpx_mock, **fields)
