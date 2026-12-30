"""Manatal scraper."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from ats_scrapers.exceptions import CompanyNotFoundError, ScraperError
from ats_scrapers.fetch import MAX_RETRY_AFTER, Fetcher
from ats_scrapers.models import ATSType
from ats_scrapers.scrapers import ManatalScraper, ScraperRegistry
from ats_scrapers.scrapers import manatal as manatal_module

API = "https://www.careers-page.com/api/v1.0/c/acme"
ORG = f"{API}/"
JOBS = f"{API}/jobs/?page_size=20"
REFUSAL_WAIT_SECONDS = manatal_module.REFUSAL_WAIT_SECONDS


@pytest.fixture(autouse=True)
def _no_pauses(monkeypatch) -> None:
    monkeypatch.setattr(manatal_module, "PAGE_PAUSE_SECONDS", 0)
    monkeypatch.setattr(manatal_module, "REFUSAL_WAIT_SECONDS", 0)


def _job(job_hash: str = "939W9Y76", **fields: object) -> dict:
    job: dict = {
        "id": 3194995,
        "hash": job_hash,
        "position_name": "Site Engineer",
        "description": "<p><strong>Role:</strong> run the site.</p><ul><li>Safety</li></ul>",
        "country": "Kenya",
        "state": "",
        "city": "Nairobi",
        "location_display": "Nairobi, Kenya",
    }
    job.update(fields)
    return job


def _page(jobs: list, next_url: str | None = None) -> dict:
    return {"count": len(jobs), "next": next_url, "previous": None, "results": jobs}


def test_registry_resolves_manatal() -> None:
    assert ScraperRegistry.get(ATSType.MANATAL) is ManatalScraper


def test_parses_a_job(httpx_mock) -> None:
    httpx_mock.add_response(url=ORG, json={"name": "Acme Builders"})
    httpx_mock.add_response(url=JOBS, json=_page([_job()]))

    [job] = ManatalScraper("acme").fetch()

    assert str(job.url) == "https://www.careers-page.com/acme/job/939W9Y76"
    assert job.title == "Site Engineer"
    assert job.company == "Acme Builders"
    assert job.ats_type is ATSType.MANATAL
    assert job.ats_id == "939W9Y76"
    assert job.requisition_id == "3194995"
    assert job.location == "Nairobi, Kenya"
    assert job.description == "Role: run the site.\nSafety"


def test_the_catalogue_name_saves_the_organisation_call(httpx_mock) -> None:
    httpx_mock.add_response(url=JOBS, json=_page([_job()]))

    [job] = ManatalScraper("acme", company_name="Acme Group").fetch()

    assert job.company == "Acme Group"
    assert [str(r.url) for r in httpx_mock.get_requests()] == [JOBS]


def test_company_falls_back_to_the_slug(httpx_mock) -> None:
    httpx_mock.add_response(url=ORG, json={"name": " "})
    httpx_mock.add_response(url=JOBS, json=_page([_job()]))

    [job] = ManatalScraper("acme").fetch()

    assert job.company == "acme"


def test_reads_every_page_and_keeps_a_job_once(httpx_mock) -> None:
    second = f"{API}/jobs/?page=2&page_size=20"
    httpx_mock.add_response(url=JOBS, json=_page([_job("A"), _job("B")], next_url=second))
    httpx_mock.add_response(url=second, json=_page([_job("B"), _job("C")]))

    jobs = ManatalScraper("acme", company_name="Acme").fetch()

    assert [job.ats_id for job in jobs] == ["A", "B", "C"]


def test_a_read_that_skipped_jobs_is_reported(httpx_mock) -> None:
    page = _page([_job("A")])
    page["count"] = 40
    httpx_mock.add_response(url=JOBS, json=page)

    with pytest.raises(ScraperError, match="returned 1 of 40 jobs"):
        ManatalScraper("acme", company_name="Acme").fetch()


def test_a_few_jobs_closed_during_the_read_are_tolerated(httpx_mock) -> None:
    page = _page([_job("A")])
    page["count"] = 3
    httpx_mock.add_response(url=JOBS, json=page)

    assert len(ManatalScraper("acme", company_name="Acme").fetch()) == 1


def test_a_next_page_on_another_host_is_not_followed(httpx_mock) -> None:
    httpx_mock.add_response(
        url=JOBS, json=_page([_job()], next_url="https://elsewhere.example/jobs/?page=2")
    )

    assert len(ManatalScraper("acme", company_name="Acme").fetch()) == 1


def test_a_temporary_refusal_is_waited_out(httpx_mock) -> None:
    httpx_mock.add_response(url=JOBS, status_code=403)
    httpx_mock.add_response(url=JOBS, json=_page([_job()]))

    assert len(ManatalScraper("acme", company_name="Acme").fetch()) == 1


def test_a_lasting_refusal_is_reported(httpx_mock) -> None:
    for _ in range(manatal_module.MAX_REFUSALS):
        httpx_mock.add_response(url=JOBS, status_code=403)

    with pytest.raises(ScraperError, match="kept refusing requests"):
        ManatalScraper("acme", company_name="Acme").fetch()


def _waits(monkeypatch) -> list[float]:
    waits: list[float] = []

    async def record(delay: float) -> None:
        waits.append(delay)

    monkeypatch.setattr(asyncio, "sleep", record)
    return waits


def _routed(scraper: ManatalScraper, monkeypatch) -> list[Fetcher]:
    """The fetchers ``scraper`` makes, so a test reads the address each of
    its requests goes out through."""
    fetchers: list[Fetcher] = []
    make = scraper.make_fetcher

    def recorded(**overrides):
        fetchers.append(make(**overrides))
        return fetchers[-1]

    monkeypatch.setattr(scraper, "make_fetcher", recorded)
    return fetchers


def test_a_refusal_is_waited_out_then_goes_out_through_the_next_address(
    httpx_mock, monkeypatch,
) -> None:
    waits = _waits(monkeypatch)
    monkeypatch.setattr(manatal_module, "REFUSAL_WAIT_SECONDS", REFUSAL_WAIT_SECONDS)
    monkeypatch.setattr(manatal_module, "PAGE_PAUSE_SECONDS", 0.5)
    scraper = ManatalScraper("acme", proxy="http://a.test:1")
    scraper.retry_routes = ["http://b.test:1", ""]
    fetchers = _routed(scraper, monkeypatch)
    sent: list[str | None] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(fetchers[-1].proxy)
        if len(sent) == 1:
            return httpx.Response(403)
        if str(request.url) == ORG:
            return httpx.Response(200, json={"name": "Acme"})
        return httpx.Response(200, json=_page([_job()]))

    httpx_mock.add_callback(answer, is_reusable=True)

    assert len(scraper.fetch()) == 1
    # The request after stays on the address that answered.
    assert sent == ["http://a.test:1", "http://b.test:1", "http://b.test:1"]
    assert waits == [REFUSAL_WAIT_SECONDS, 0.5]


def test_refusals_take_the_addresses_in_turn_until_they_run_out(
    httpx_mock, monkeypatch,
) -> None:
    waits = _waits(monkeypatch)
    monkeypatch.setattr(manatal_module, "REFUSAL_WAIT_SECONDS", REFUSAL_WAIT_SECONDS)
    scraper = ManatalScraper("acme", proxy="http://a.test:1", company_name="Acme")
    scraper.retry_routes = ["http://b.test:1"]
    fetchers = _routed(scraper, monkeypatch)
    sent: list[str | None] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(fetchers[-1].proxy)
        return httpx.Response(403)

    httpx_mock.add_callback(answer, url=JOBS, is_reusable=True)

    with pytest.raises(ScraperError, match="kept refusing requests"):
        scraper.fetch()

    assert sent == ["http://a.test:1", "http://b.test:1"] * 2
    assert waits == [REFUSAL_WAIT_SECONDS] * 3


def test_a_refusal_on_the_only_address_is_waited_out_within_the_cap(
    httpx_mock, monkeypatch,
) -> None:
    waits = _waits(monkeypatch)
    monkeypatch.setattr(manatal_module, "REFUSAL_WAIT_SECONDS", REFUSAL_WAIT_SECONDS)
    httpx_mock.add_response(url=JOBS, status_code=403)
    httpx_mock.add_response(url=JOBS, json=_page([_job()]))

    assert len(ManatalScraper("acme", company_name="Acme").fetch()) == 1
    assert waits == [REFUSAL_WAIT_SECONDS]
    assert REFUSAL_WAIT_SECONDS <= MAX_RETRY_AFTER


def test_descriptions_can_be_left_out(httpx_mock) -> None:
    httpx_mock.add_response(url=JOBS, json=_page([_job()]))

    [job] = ManatalScraper("acme", company_name="Acme", include_descriptions=False).fetch()

    assert job.description is None


def test_place_is_built_from_its_parts_when_needed(httpx_mock) -> None:
    httpx_mock.add_response(
        url=JOBS, json=_page([_job(location_display="", state="Nairobi County")])
    )

    [job] = ManatalScraper("acme", company_name="Acme").fetch()

    assert job.location == "Nairobi, Nairobi County, Kenya"


def test_rows_without_a_hash_or_a_title_are_dropped(httpx_mock) -> None:
    rows = [_job(""), _job("B", position_name=" "), "junk", _job("C", id="x")]
    httpx_mock.add_response(url=JOBS, json=_page(rows))

    [job] = ManatalScraper("acme", company_name="Acme").fetch()

    assert job.ats_id == "C"
    assert job.requisition_id is None


def test_no_jobs(httpx_mock) -> None:
    httpx_mock.add_response(url=JOBS, json=_page([]))

    assert ManatalScraper("acme", company_name="Acme").fetch() == []


def test_an_unknown_page_is_not_found(httpx_mock) -> None:
    httpx_mock.add_response(url=JOBS, status_code=404)

    with pytest.raises(CompanyNotFoundError):
        ManatalScraper("acme", company_name="Acme").fetch()


def test_a_response_without_a_list_is_reported(httpx_mock) -> None:
    httpx_mock.add_response(url=JOBS, json={"detail": "oops"})

    with pytest.raises(ScraperError, match="returned no list of jobs"):
        ManatalScraper("acme", company_name="Acme").fetch()


@pytest.mark.parametrize(
    ("slug", "expected"),
    [
        ("acme", "acme"),
        ("-black-pen-recruitment", "-black-pen-recruitment"),
        ("https://www.careers-page.com/acme", "acme"),
        ("https://careers-page.com/acme/job/939W9Y76", "acme"),
    ],
)
def test_slug_forms(slug: str, expected: str) -> None:
    scraper = ManatalScraper(slug)

    assert scraper.company_slug == expected
    assert scraper.board_url == f"https://www.careers-page.com/{expected}"


@pytest.mark.parametrize(
    "slug", ["", "a/b", "https://www.careers-page.com/", "https://example.com/acme"]
)
def test_an_unusable_slug_is_refused(slug: str) -> None:
    with pytest.raises(ScraperError, match=r"needs a careers-page\.com page"):
        ManatalScraper(slug)


@pytest.mark.parametrize("fetch_site", [True, False])
def test_an_organisation_already_read_supplies_the_website(httpx_mock, monkeypatch, fetch_site):
    waits = _waits(monkeypatch)
    monkeypatch.setattr(manatal_module, "PAGE_PAUSE_SECONDS", 0.5)
    httpx_mock.add_response(url=ORG, json={"name": "Acme", "website": "acme.co.uk"})
    httpx_mock.add_response(url=JOBS, json=_page([_job("A"), _job("B")]))

    jobs = ManatalScraper("acme", fetch_company_website=fetch_site).fetch()

    assert [str(r.url) for r in httpx_mock.get_requests()] == [ORG, JOBS]
    assert waits == [0.5]
    assert [str(j.company_website) for j in jobs] == ["https://acme.co.uk/"] * 2


def test_website_lookup_once_after_the_last_page_keeps_the_catalogue_name(httpx_mock, monkeypatch):
    waits = _waits(monkeypatch)
    monkeypatch.setattr(manatal_module, "PAGE_PAUSE_SECONDS", 0.5)
    second = f"{API}/jobs/?page=2&page_size=20"
    httpx_mock.add_response(url=JOBS, json=_page([_job("A")], second))
    httpx_mock.add_response(url=second, json=_page([_job("B")]))
    httpx_mock.add_response(url=ORG, json={"name": "Old Name", "website": "https://acme.com"})

    jobs = ManatalScraper("acme", company_name="Acme", fetch_company_website=True).fetch()

    assert [str(r.url) for r in httpx_mock.get_requests()] == [JOBS, second, ORG]
    assert waits == [0.5, 0.5]
    assert [(j.company, str(j.company_website)) for j in jobs] == [("Acme", "https://acme.com/")] * 2


@pytest.mark.parametrize("answer", [
    {"json": {"website": "https://www.careers-page.com/acme"}}, {"json": {"website": ""}},
    {"json": []}, {"text": "not JSON"}, {"status_code": 403}, {"status_code": 429}, {"status_code": 500},
])
def test_an_unavailable_website_keeps_the_jobs_without_retrying(httpx_mock, answer):
    httpx_mock.add_response(url=JOBS, json=_page([_job()]))
    httpx_mock.add_response(url=ORG, **answer)
    [job] = ManatalScraper("acme", company_name="Acme", fetch_company_website=True).fetch()
    assert job.company_website is None
    assert [str(r.url) for r in httpx_mock.get_requests()] == [JOBS, ORG]


def test_an_empty_catalogue_board_needs_no_website(httpx_mock):
    httpx_mock.add_response(url=JOBS, json=_page([]))
    assert not ManatalScraper("acme", company_name="Acme", fetch_company_website=True).fetch()


@pytest.mark.parametrize("company_name", ["Acme", None])
def test_another_organisation_cannot_supply_the_website(httpx_mock, company_name):
    other = ORG.replace("/acme/", "/other/")
    httpx_mock.add_response(url=ORG, status_code=302, headers={"Location": other})
    httpx_mock.add_response(url=other, json={"name": "Other", "website": "other.org"}, is_optional=True)
    httpx_mock.add_response(url=JOBS, json=_page([_job()]))

    [job] = ManatalScraper("acme", company_name=company_name, fetch_company_website=True).fetch()

    assert job.company_website is None
    assert job.company == (company_name or "acme")
    if company_name:
        assert [str(r.url) for r in httpx_mock.get_requests()] == [JOBS, ORG]


def test_optional_website_timeout_is_not_retried(httpx_mock):
    httpx_mock.add_response(url=JOBS, json=_page([_job()]))
    httpx_mock.add_exception(httpx.ReadTimeout("timed out"), url=ORG, is_reusable=True)

    [job] = ManatalScraper("acme", company_name="Acme", fetch_company_website=True).fetch()

    assert job.company_website is None
    assert [str(r.url) for r in httpx_mock.get_requests()] == [JOBS, ORG]


@pytest.mark.parametrize(("fields", "salary"), [
    ({"is_salary_visible": True, "salary_min": "65000.00", "salary_max": "75000.00", "currency_code": "USD"},
     (65000, 75000, "USD")),
    ({"is_salary_visible": True, "salary_min": None, "salary_max": "2100.00", "currency_code": "AED"},
     (None, 2100, "AED")),
    ({"is_salary_visible": True, "salary_min": "0.00", "salary_max": "0.00", "currency_code": "USD"},
     (None, None, None)),
    ({"is_salary_visible": True, "salary_min": "90", "salary_max": "20", "currency_code": "USD"}, (None, None, None)),
    ({"is_salary_visible": True, "salary_min": "NaN", "salary_max": "soon", "currency_code": "USD"},
     (None, None, None)),
    ({"is_salary_visible": True, "salary_min": "20.00", "salary_max": "25.00", "currency_code": None},
     (None, None, None)),
    # Hidden by the employer.
    ({"is_salary_visible": False, "salary_min": "20.00", "salary_max": "25.00", "currency_code": "USD"},
     (None, None, None)),
])
def test_the_pay_an_employer_shows(httpx_mock, fields, salary) -> None:
    httpx_mock.add_response(url=ORG, json={"name": "Acme Builders"})
    httpx_mock.add_response(url=JOBS, json=_page([_job(**fields)]))

    [job] = ManatalScraper("acme").fetch()

    assert (job.salary_min, job.salary_max, job.salary_currency) == salary
    # The API gives no period.
    assert job.salary_period is None
