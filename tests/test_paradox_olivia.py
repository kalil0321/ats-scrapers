from __future__ import annotations

import csv
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ats_scrapers import ATSType, resolve_careers_url, scraper_for
from ats_scrapers.exceptions import CompanyNotFoundError, ScraperError
from ats_scrapers.scrapers import ParadoxOliviaScraper, ScraperRegistry

FIXTURES = Path(__file__).parent / "fixtures" / "paradox_olivia"
SLUG = "OleTimesCountryBuffet"
SITE = f"https://olivia.paradox.ai/co/{SLUG}"
ROBOTS = "https://api.paradox.ai/robots.txt"
SEARCH = "https://api.paradox.ai/api/v1/job-list-site/search-job"


def _search(slug: str = SLUG, page: int = 1) -> str:
    return f"{SEARCH}?compsite_slug={slug}&language_code=en&keyword=*&location=*&limit=100&page={page}"


def _posting(number: int, **overrides: object) -> dict[str, object]:
    return {
        "job_title": f"Job {number}",
        "original_apply_url": f"{SITE}/Job?job_id=P1-{number}",
        **overrides,
    }


def _listing(httpx_mock, rows, *, slug: str = SLUG) -> None:
    httpx_mock.add_response(url=ROBOTS, status_code=404)
    httpx_mock.add_response(url=_search(slug), json={"jobs": rows, "total_jobs": len(rows)})


def test_reads_pages_in_order_and_stops_at_the_first_count(httpx_mock) -> None:
    first = [_posting(n) for n in range(100)]
    second = [_posting(99, job_id="other", job_title="Repeated posting")]
    second.extend(_posting(n) for n in range(100, 199))
    httpx_mock.add_response(url=ROBOTS, status_code=404)
    httpx_mock.add_response(url=_search(), json={"jobs": first, "total_jobs": 199})
    httpx_mock.add_response(url=_search(page=2), json={"jobs": second, "total_jobs": 201})

    jobs = ParadoxOliviaScraper(SLUG).fetch()

    assert [job.ats_id for job in jobs] == [f"P1-{n}" for n in range(199)]
    assert jobs[99].title == "Job 99"
    requests = httpx_mock.get_requests()[1:]
    assert [request.url.params["page"] for request in requests] == ["1", "2"]
    assert all(request.method == "GET" and request.extensions["timeout"]["read"] == 60 for request in requests)


def test_short_page_with_duplicate_cannot_hide_a_missing_posting(httpx_mock) -> None:
    httpx_mock.add_response(url=ROBOTS, status_code=404)
    httpx_mock.add_response(url=_search(), json={"jobs": [_posting(n) for n in range(100)], "total_jobs": 102})
    httpx_mock.add_response(
        url=_search(page=2), json={"jobs": [_posting(99), _posting(100)], "total_jobs": 101}
    )

    with pytest.raises(ScraperError, match="counts 102 jobs but lists 101"):
        ParadoxOliviaScraper(SLUG).fetch()


def test_repeating_a_full_page_fails_the_read(httpx_mock) -> None:
    rows = [_posting(n) for n in range(100)]
    httpx_mock.add_response(url=ROBOTS, status_code=404)
    for page in (1, 2):
        httpx_mock.add_response(url=_search(page=page), json={"jobs": rows, "total_jobs": 200})

    with pytest.raises(ScraperError, match="counts 200 jobs but lists 100"):
        ParadoxOliviaScraper(SLUG).fetch()


def test_empty_site(httpx_mock) -> None:
    _listing(httpx_mock, [])

    assert ParadoxOliviaScraper(SLUG).fetch() == []


def test_unknown_site(httpx_mock) -> None:
    httpx_mock.add_response(url=ROBOTS, status_code=404)
    httpx_mock.add_response(
        url=_search("Missing"),
        status_code=404,
        json={"errors": [{"code": 1005, "message": "Site Missing is not found.", "field": ""}]},
    )

    with pytest.raises(CompanyNotFoundError):
        ParadoxOliviaScraper("Missing").fetch()


@pytest.mark.parametrize("status", [201, 302, 404, 500])
def test_other_status_is_a_failed_read(httpx_mock, status: int) -> None:
    httpx_mock.add_response(url=ROBOTS, status_code=404)
    httpx_mock.add_response(
        url=_search(), status_code=status, json={"errors": [{"code": 1001}]}, is_reusable=True
    )

    with pytest.raises(ScraperError) as error:
        ParadoxOliviaScraper(SLUG).fetch()

    assert not isinstance(error.value, CompanyNotFoundError)


@pytest.mark.parametrize("status", [200, 404])
def test_an_answer_without_json_is_a_failed_read(httpx_mock, status: int) -> None:
    httpx_mock.add_response(url=ROBOTS, status_code=404)
    httpx_mock.add_response(url=_search(), status_code=status, text="<html>Unavailable</html>")

    with pytest.raises(ScraperError) as error:
        ParadoxOliviaScraper(SLUG).fetch()

    assert not isinstance(error.value, CompanyNotFoundError)


@pytest.mark.parametrize(
    "body",
    [
        "<html>Unavailable</html>", "[]", "{}", '{"jobs": []}', '{"jobs": [], "total_jobs": true}',
        '{"jobs": [], "total_jobs": -1}', '{"jobs": {}, "total_jobs": 0}',
        '{"jobs": [null], "total_jobs": 1}', '{"jobs": [{}], "total_jobs": 1}',
    ],
)
def test_malformed_response_is_a_failed_read(httpx_mock, body: str) -> None:
    httpx_mock.add_response(url=ROBOTS, status_code=404)
    httpx_mock.add_response(url=_search(), text=body)

    with pytest.raises(ScraperError):
        ParadoxOliviaScraper(SLUG).fetch()


def test_closed_robots_stops_before_the_list(httpx_mock) -> None:
    httpx_mock.add_response(url=ROBOTS, text="User-agent: *\nDisallow: /api/\n")

    with pytest.raises(ScraperError, match=r"robots\.txt"):
        ParadoxOliviaScraper(SLUG).fetch()


def test_catalogue_name_and_requisition_link(httpx_mock) -> None:
    with Path("ats-companies/paradox_olivia.csv").open(newline="") as handle:
        row = next(row for row in csv.DictReader(handle) if row["slug"] == SLUG)
    httpx_mock.add_response(url=ROBOTS, status_code=404)
    httpx_mock.add_response(url=_search(), content=(FIXTURES / "search_page.json").read_bytes())

    scraper = scraper_for(row, ats="paradox_olivia")
    assert isinstance(scraper, ParadoxOliviaScraper)
    assert scraper.company_slug == SLUG
    start = datetime.now(UTC)
    jobs = scraper.fetch()

    assert len(jobs) == 3
    assert all(job.company == "Ole Times Country Buffet" and job.ats_type == ATSType.PARADOX_OLIVIA for job in jobs)
    job = jobs[0]
    assert job.ats_id == job.requisition_id == "P1-1838049-1"
    assert str(job.url) == f"{SITE}/Job?job_id=P1-1838049-1"
    assert job.title == "Assistant Manager"
    assert job.location == "Valdosta, GA, United States"
    assert job.locations and len(job.locations) == 1
    place = job.locations[0]
    assert (place.city, place.region, place.country_iso) == ("Valdosta", "GA", "US")
    assert job.country_iso == "US"
    assert job.employment_type is job.description is job.posted_at is None
    assert start <= job.fetched_at <= datetime.now(UTC)


def test_posting_link_and_postal_codes(httpx_mock) -> None:
    variants = json.loads((FIXTURES / "search_variants.json").read_text())["jobs"]
    _listing(httpx_mock, variants[1:], slug="ISS13")

    ottawa, kansas = ParadoxOliviaScraper("ISS13").fetch()

    assert ottawa.ats_id == variants[1]["job_id"]
    assert ottawa.requisition_id == variants[1]["requisition_id"]
    assert str(ottawa.url) == variants[1]["original_apply_url"]
    assert ottawa.location == "OTTAWA, ON, Canada"
    assert ottawa.locations and (ottawa.locations[0].city, ottawa.locations[0].region) == ("OTTAWA", "ON")
    assert ottawa.locations[0].country_iso == ottawa.country_iso == "CA"
    assert kansas.location == "KANSAS CITY, MO, United States"
    assert kansas.locations and (kansas.locations[0].city, kansas.locations[0].region) == ("KANSAS CITY", "MO")
    assert kansas.country_iso == "US"


@pytest.mark.parametrize("include", [True, False])
def test_pay_has_no_unit_and_the_preview_is_omitted(httpx_mock, include: bool) -> None:
    variants = json.loads((FIXTURES / "search_variants.json").read_text())["jobs"]
    _listing(httpx_mock, variants[:1], slug="Wonder4")

    job = ParadoxOliviaScraper("Wonder4", include_descriptions=include).fetch()[0]

    assert job.company == "Wonder4"
    assert job.salary_summary == "$21.00"
    assert job.salary_min is job.salary_max is job.salary_period is job.salary_currency is None
    assert job.description is None


def test_filters_postings_and_rebuilds_the_link(httpx_mock) -> None:
    _listing(httpx_mock, [
        _posting(1, original_apply_url="https://olivia.paradox.ai/co/Other/Job?job_id=P1-1"),
        _posting(2, original_apply_url=f"https://other.paradox.ai/co/{SLUG}/Job?job_id=P1-2"),
        _posting(3, original_apply_url=f"{SITE}/jobs?job_id=P1-3"),
        _posting(4, job_title="\ufeff \xa0"),
        _posting(5, is_disabled_application=True),
        _posting(6, original_apply_url=f"{SITE}/Job?other=P1-6", job_id="P1-6"),
        _posting(
            7, job_title="\ufeff  Shift\xa0 Leader \ufeff", job_req_id="Req7",
            original_apply_url=f"{SITE.lower()}/JOB?extra=yes&job_id=P1-7%26a#top",
        ),
    ])

    job, = ParadoxOliviaScraper(SLUG).fetch()

    assert (job.title, job.requisition_id, job.ats_id) == ("Shift Leader", "Req7", "P1-7&a")
    assert str(job.url) == f"{SITE}/Job?job_id=P1-7%26a"


def test_location_fallback_and_distinct_places(httpx_mock) -> None:
    addresses = ["One Ave, New York NY 10001, United States", "Elsewhere, Canada"]
    _listing(httpx_mock, [_posting(1, job_full_location=[], location_name=[*addresses, addresses[0]])])

    job = ParadoxOliviaScraper(SLUG).fetch()[0]

    assert job.location == "New York, NY, United States; Elsewhere, Canada"
    assert job.country_iso == "US"
    assert job.locations and [(p.city, p.region, p.country_iso) for p in job.locations] == [
        ("New York", "NY", "US"), (None, None, "CA"),
    ]


def test_remote_label_has_no_geographic_place(httpx_mock) -> None:
    _listing(httpx_mock, [_posting(1, job_full_location=["Remote"])])

    job = ParadoxOliviaScraper(SLUG).fetch()[0]

    assert job.location == "Remote"
    assert job.workplace_type == "remote"
    assert job.locations is job.country_iso is None


def test_only_single_employment_types_are_mapped(httpx_mock) -> None:
    labels = [
        "Full Time", "Part Time", "Contract", "Temporary", "Internship", "Full Time, Part Time", "Other",
        ["Part Time"], ["Full Time"], ["Part Time", "Full Time"], [],
    ]
    _listing(httpx_mock, [_posting(n, employment_types=label) for n, label in enumerate(labels)])

    jobs = ParadoxOliviaScraper(SLUG).fetch()

    assert [job.employment_type for job in jobs] == [
        "FULL_TIME", "PART_TIME", "CONTRACT", "TEMPORARY", "INTERN", None, None,
        "PART_TIME", "FULL_TIME", None, None,
    ]


@pytest.mark.parametrize("address", [SITE, f"{SITE}/jobs", f"{SITE}/Job?job_id=P1-1838049-1"])
def test_resolves_and_accepts_site_addresses(address: str) -> None:
    assert resolve_careers_url(address) == (ATSType.PARADOX_OLIVIA, SLUG)
    assert ParadoxOliviaScraper(address).company_slug == ParadoxOliviaScraper(SLUG).company_slug == SLUG


def test_registered_scraper_keeps_slug_case_and_separators() -> None:
    assert ScraperRegistry.get(ATSType.PARADOX_OLIVIA) is ParadoxOliviaScraper
    assert ParadoxOliviaScraper("Shop_A-2").company_slug == "Shop_A-2"
    assert ParadoxOliviaScraper("/co/Shop_A-2").company_slug == "Shop_A-2"
    assert ParadoxOliviaScraper("/co/Shop_A-2/Job?job_id=1").company_slug == "Shop_A-2"


@pytest.mark.parametrize(
    "value",
    [
        "", "a b", "a/b", "a.b", "bad?slug", "é", "https://olivia.paradox.ai/co/bad%2Fslug/jobs",
        "https://olivia.paradox.ai/co/bad\nslug/jobs", "https://olivia.paradox.ai/co/bad;slug",
        "https://other.paradox.ai/co/Test/jobs", "https://www.olivia.paradox.ai/co/Test/jobs",
        "https://olivia.paradox.ai/co/Test/other", "https://olivia.paradox.ai/jobs",
    ],
)
def test_rejects_invalid_inputs(value: str) -> None:
    assert resolve_careers_url(value) is None
    with pytest.raises(ScraperError):
        ParadoxOliviaScraper(value)


def test_catalogue_sites_are_unique_and_sorted_by_name() -> None:
    with Path("ats-companies/paradox_olivia.csv").open(newline="") as handle:
        rows = list(csv.DictReader(handle))

    assert rows
    assert [row["name"] for row in rows] == sorted((row["name"] for row in rows), key=str.casefold)
    assert len({row["slug"].casefold() for row in rows}) == len(rows)
    for row in rows:
        assert row["url"] == f"https://olivia.paradox.ai/co/{row['slug']}/jobs"
        assert resolve_careers_url(row["url"]) == (ATSType.PARADOX_OLIVIA, row["slug"])
