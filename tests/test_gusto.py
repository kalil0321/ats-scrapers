from __future__ import annotations

import json
import logging
from datetime import UTC, datetime

import httpx
import pytest

from ats_scrapers.exceptions import (
    CompanyNotFoundError,
    DetailFetchError,
    PostingClosedError,
    ScraperError,
)
from ats_scrapers.fetch import HostPacer
from ats_scrapers.models import ATSType
from ats_scrapers.scrapers import GustoScraper, gusto
from ats_scrapers.scrapers.base import ScraperRegistry
from ats_scrapers.scrapers.gusto import board_slug

HOST = "https://jobs.gusto.com"
ROBOTS = f"{HOST}/robots.txt"
SLUG = "acme-inc-972cfb58-f6e1-4783-b168-0b57bb4702ae"
BOARD = f"{HOST}/boards/{SLUG}"
COOK = "/postings/acme-inc-cook-360acae7-6e57-4aa2-bd03-83c9dafb7bbc"
WRITER = "/postings/acme-inc-writer-9418540c-f20f-422b-9094-c507c8ea60c2"
SETUP = (
    '<title>Careers</title><div class="finishSetup">This account is still being set up. '
    "Once this account has been set-up, jobs will be automatically posted.</div>"
)


@pytest.fixture(autouse=True)
def _httpx(monkeypatch) -> None:
    monkeypatch.setattr(GustoScraper, "fetch_engine", "httpx")


def _card(path: str, title: str, places: str, pay_and_type: str) -> str:
    return (
        f'<li><a class="board-hover" href="{path}"><div><h3>{title}</h3>'
        f"<p>{places}</p><p>{pay_and_type}</p></div></a></li>"
    )


KITCHEN = _card(
    COOK, "Cook", "Austin, TX </br> Dallas, TX </br> Austin, TX </br>",
    "$17 - $20 per hour &middot; Full time",
)
REMOTE = _card(WRITER, "Writer", "Remote </br>", "Contractor")


def _board(cards: str = KITCHEN + REMOTE) -> str:
    return (
        '<h1 class="board-text">Acme &amp; Co</h1><h1 class="board-text">Open Positions</h1>'
        f'<ul class="divide-y board-divider">{cards}</ul>'
    )


def _serve(httpx_mock, cards: str = KITCHEN + REMOTE) -> None:
    httpx_mock.add_response(url=ROBOTS, text="User-Agent: *\nAllow: /login\nDisallow: /login/*\n")
    httpx_mock.add_response(url=BOARD, text=_board(cards))


def _schema(**fields: object) -> str:
    posting = {
        "@context": "https://schema.org/",
        "@type": "JobPosting",
        "title": "Cook / Line Cook",
        "description": "<ul><li>Prepare food.</li><li>Cook.</li></ul>",
        "datePosted": "2026-12-09T15:43:12.143-08:00",
        "validThrough": "2027-01-08T15:43:12.000-08:00",
        "hiringOrganization": {"name": "Acme Kitchen"},
        "employmentType": "PART_TIME",
        "baseSalary": {
            "currency": "USD", "value": {"unitText": "HOUR", "minValue": "16.0", "maxValue": "17.0"},
        },
        "jobLocation": {
            "address": {
                "streetAddress": "241 Easy Street", "postalCode": "27834",
                "addressRegion": "NC", "addressLocality": "Greenville", "addressCountry": "US",
            },
        },
        **fields,
    }
    return f'<script type="application/ld+json">{json.dumps(posting)}</script>'


def _html(meta: str = "Houston, TX · Remote · Contractor", description: str = "Write &amp; edit.") -> str:
    return (
        f"<h1><span>Acme</span><span>Writer</span><span>{meta}</span></h1>"
        '<div class="mt-8 text-xl text-gray-800 leading-8"><p>Join us.</p></div>'
        '<div><h3>About Acme</h3><div data-controller="rich-text">'
        '<div class="rich-text-container"><p>Our history.</p></div></div></div>'
        '<div><h3>Description</h3><div data-controller="rich-text">'
        f'<div class="rich-text-container"><p>{description}</p></div></div></div>'
        "<div><h4>Salary</h4><p>$17 - $20 per hour</p></div>"
    )


def test_board_only(httpx_mock) -> None:
    assert ScraperRegistry.get(ATSType.GUSTO) is GustoScraper
    _serve(httpx_mock)

    cook, writer = GustoScraper(BOARD, include_descriptions=False).fetch()

    assert cook.ats_id == "360acae7-6e57-4aa2-bd03-83c9dafb7bbc"
    assert cook.global_id == f"gusto:{cook.ats_id}"
    assert str(cook.url) == str(cook.apply_url) == HOST + COOK
    assert (cook.company, cook.title) == ("Acme & Co", "Cook")
    assert cook.location == "Austin, TX; Dallas, TX"
    assert [(p.city, p.region, p.country_iso) for p in cook.locations] == [
        ("Austin", "TX", "US"), ("Dallas", "TX", "US"),
    ]
    assert (cook.country_iso, cook.is_remote) == ("US", None)
    assert (cook.salary_min, cook.salary_max, cook.salary_currency, cook.salary_period) == (17, 20, "USD", "HOUR")
    assert cook.salary_summary == "$17 - $20 per hour"
    assert cook.employment_type == "FULL_TIME"
    assert writer.is_remote is True
    assert writer.locations is writer.location is writer.country_iso is None
    assert writer.salary_summary is writer.salary_min is writer.salary_max is None
    assert writer.employment_type == "CONTRACT"
    assert cook.description is writer.description is None


def test_posting_pages_with_and_without_schema(httpx_mock) -> None:
    _serve(httpx_mock)
    httpx_mock.add_response(url=HOST + COOK, text=_schema())
    httpx_mock.add_response(url=HOST + WRITER, text=_html())

    cook, writer = GustoScraper(SLUG, company_name="Acme Bakery").fetch()

    assert cook.company == writer.company == "Acme Bakery"
    assert cook.title == "Cook"
    assert cook.description == "Prepare food.\nCook."
    assert cook.posted_at == datetime(2026, 12, 9, 23, 43, 12, 143000, tzinfo=UTC)
    assert cook.application_deadline == datetime(2027, 1, 8, 23, 43, 12, tzinfo=UTC)
    assert cook.locations[0].city == "Greenville"
    assert (cook.salary_min, cook.salary_max, cook.salary_period) == (16, 17, "HOUR")
    assert cook.employment_type == "PART_TIME"
    assert writer.description == "Write & edit."
    assert (writer.location, writer.country_iso, writer.is_remote) == ("Houston, TX", "US", True)
    assert writer.employment_type == "CONTRACT"


@pytest.mark.parametrize(("salary", "expected"), [
    ({"currency": "USD", "value": {"minValue": 60000, "unitText": "YEAR"}}, (60000, None, "USD", "YEAR", None)),
    ({"currency": "CAD", "value": {"maxValue": 20}}, (None, 20, "CAD", None, None)),
    (None, (17, 20, "USD", "HOUR", "$17 - $20 per hour")),
])
def test_schema_pay_replaces_listing_pay_as_a_group(httpx_mock, salary, expected) -> None:
    _serve(httpx_mock, KITCHEN)
    httpx_mock.add_response(url=HOST + COOK, text=_schema(baseSalary=salary))

    job, = GustoScraper(SLUG).fetch()

    assert (job.salary_min, job.salary_max, job.salary_currency, job.salary_period, job.salary_summary) == expected


def test_missing_schema_fields_keep_the_listing(httpx_mock) -> None:
    _serve(httpx_mock, KITCHEN)
    page = _schema(jobLocation=None, employmentType=None, baseSalary=None)
    httpx_mock.add_response(url=HOST + COOK, text=page)

    job, = GustoScraper(SLUG).fetch()

    assert job.company == "Acme & Co"
    assert job.location == "Austin, TX; Dallas, TX"
    assert job.country_iso == "US"
    assert job.employment_type == "FULL_TIME"
    assert (job.salary_min, job.salary_max, job.salary_period) == (17, 20, "HOUR")


def test_each_place_of_the_posting_is_kept(httpx_mock) -> None:
    _serve(httpx_mock, KITCHEN)
    addresses = [
        {"addressLocality": "Austin", "addressRegion": "TX", "addressCountry": "US"},
        {"addressLocality": "Dallas", "addressRegion": "TX", "addressCountry": "US"},
    ]
    page = _schema(jobLocation=[{"address": address} for address in addresses])
    httpx_mock.add_response(url=HOST + COOK, text=page)

    job, = GustoScraper(SLUG).fetch()

    assert [place.city for place in job.locations] == ["Austin", "Dallas"]


def test_html_falls_back_to_summary_and_meta_line(httpx_mock) -> None:
    _serve(httpx_mock, _card(WRITER, "Writer", "", ""))
    httpx_mock.add_response(
        url=HOST + WRITER, text=_html("Chaplin, CT · Ledyard, CT · Remote · Part time", ""),
    )

    job, = GustoScraper(SLUG).fetch()

    assert job.description == "Join us."
    assert job.location == "Chaplin, CT; Ledyard, CT"
    assert job.is_remote is True
    assert job.employment_type == "PART_TIME"


@pytest.mark.parametrize("status", [404, 410])
def test_closed_and_setup_pages_are_left_out(httpx_mock, caplog, status: int) -> None:
    _serve(httpx_mock)
    httpx_mock.add_response(url=HOST + COOK, status_code=status)
    httpx_mock.add_response(url=HOST + WRITER, text=SETUP)

    with caplog.at_level(logging.INFO):
        assert GustoScraper(SLUG).fetch() == []
    assert "left out 2" in caplog.text


def test_an_unreadable_posting_stops_the_read(httpx_mock) -> None:
    _serve(httpx_mock)
    httpx_mock.add_response(url=HOST + COOK, text="<h1>Sign in</h1>")

    with pytest.raises(DetailFetchError):
        GustoScraper(SLUG).fetch()
    assert len(httpx_mock.get_requests()) == 3


@pytest.mark.parametrize("cards", ["", None])
def test_an_empty_board_has_no_jobs(httpx_mock, cards: str | None) -> None:
    if cards is None:
        httpx_mock.add_response(url=ROBOTS)
        httpx_mock.add_response(
            url=BOARD, text='<h1>Acme</h1><div><h3 class="text-lg">There are no open positions currently</h3></div>',
        )
    else:
        _serve(httpx_mock, cards)
    assert GustoScraper(SLUG).fetch() == []


def _pages(previous: int | None, following: int | None) -> str:
    links = "".join(
        f'<a href="/boards/{SLUG}?page={number}">{label}</a>'
        for number, label in ((previous, "&laquo; Previous"), (following, "Next &raquo;")) if number
    )
    return f'<li><div class="px-4 py-4 sm:px-6">{links}<p>Page</p></div></li>'


def test_reads_every_page_of_a_board(httpx_mock) -> None:
    httpx_mock.add_response(url=ROBOTS)
    httpx_mock.add_response(url=BOARD, text=_board(KITCHEN + _pages(None, 2)))
    httpx_mock.add_response(url=f"{BOARD}?page=2", text=_board(REMOTE + KITCHEN + _pages(1, None)))

    jobs = GustoScraper(SLUG, include_descriptions=False).fetch()

    assert [job.title for job in jobs] == ["Cook", "Writer"]


def test_a_missing_page_fails_the_read(httpx_mock) -> None:
    httpx_mock.add_response(url=ROBOTS)
    httpx_mock.add_response(url=BOARD, text=_board(KITCHEN + _pages(None, 2)))
    httpx_mock.add_response(url=f"{BOARD}?page=2", status_code=404)

    with pytest.raises(ScraperError, match="page 2 answered 404"):
        GustoScraper(SLUG, include_descriptions=False).fetch()


def test_too_many_pages_fail_the_read(httpx_mock, monkeypatch) -> None:
    monkeypatch.setattr(gusto, "MAX_PAGES", 1)
    httpx_mock.add_response(url=ROBOTS)
    httpx_mock.add_response(url=BOARD, text=_board(KITCHEN + _pages(None, 2)))

    with pytest.raises(ScraperError, match="more than 1 pages"):
        GustoScraper(SLUG, include_descriptions=False).fetch()


@pytest.mark.parametrize("status", [404, 301, 302])
def test_an_unknown_board_is_not_found(httpx_mock, status: int) -> None:
    httpx_mock.add_response(url=ROBOTS)
    httpx_mock.add_response(url=BOARD, status_code=status, headers={"Location": HOST})

    with pytest.raises(CompanyNotFoundError):
        GustoScraper(SLUG).fetch()


@pytest.mark.parametrize("page", [
    "<h1>Sign in</h1><ul></ul>",
    f'<h1>Open Positions</h1><div><a href="{COOK}"><h3>Cook</h3></a></div>',
])
def test_unrecognized_board(httpx_mock, page: str) -> None:
    httpx_mock.add_response(url=ROBOTS)
    httpx_mock.add_response(url=BOARD, text=page)
    with pytest.raises(ScraperError, match="unrecognized page"):
        GustoScraper(SLUG).fetch()


@pytest.mark.parametrize("path", ["/boards/", "/postings/"])
def test_robots_can_close_the_board_or_a_posting(httpx_mock, path: str) -> None:
    httpx_mock.add_response(url=ROBOTS, text=f"User-Agent: *\nDisallow: {path}\n")
    if path == "/postings/":
        httpx_mock.add_response(url=BOARD, text=_board())
    with pytest.raises(ScraperError, match=r"robots\.txt"):
        GustoScraper(SLUG).fetch()


def test_standalone_details_respect_a_closed_path(httpx_mock) -> None:
    scraper = GustoScraper(SLUG)
    job, = scraper._parse_board(_board(KITCHEN))
    httpx_mock.add_response(url=ROBOTS, text=f"User-Agent: *\nDisallow: {COOK}\n")

    with pytest.raises(DetailFetchError, match=r"robots\.txt"):
        scraper.get_details(job)
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.parametrize(("rate", "expected"), [(None, 1), (5, 1), (0.5, 2)])
def test_crawl_delay_spaces_the_board_and_postings(httpx_mock, monkeypatch, rate, expected) -> None:
    waits = []

    async def wait(pacer: HostPacer, url: str) -> None:
        waits.append((url, pacer, pacer._intervals.get("jobs.gusto.com", pacer._interval)))

    monkeypatch.setattr(HostPacer, "wait", wait)
    httpx_mock.add_response(url=ROBOTS, text="Crawl-delay: 1\n\nUser-Agent: *\nDisallow: /login/*\n")
    httpx_mock.add_response(url=BOARD, text=_board(KITCHEN))
    httpx_mock.add_response(url=HOST + COOK, text=_schema())
    shared = HostPacer(rate) if rate else None
    scraper = GustoScraper(SLUG, pacer=shared)
    scraper.fetch()

    pacer = shared or scraper.pacer
    assert waits[-2:] == [(BOARD, pacer, expected), (HOST + COOK, pacer, expected)]


def test_board_slug_accepts_the_address_and_lowers_capitals() -> None:
    assert board_slug(SLUG.upper()) == SLUG
    assert GustoScraper(f"{HOST}/boards/{SLUG.upper()}").company_slug == SLUG


@pytest.mark.parametrize("value", [
    "", "acme", SLUG[:-1], f"-{SLUG}", f"foo--{SLUG}", f"{BOARD}/extra", HOST + COOK,
    f"https://other.example/boards/{SLUG}", f"http://jobs.gusto.com/boards/{SLUG}",
])
def test_bad_board_slug(value: str) -> None:
    with pytest.raises(ScraperError):
        GustoScraper(value)


@pytest.mark.parametrize(("status", "text"), [(410, ""), (404, ""), (200, SETUP)])
def test_get_details_reports_a_closed_posting(httpx_mock, status: int, text: str) -> None:
    _serve(httpx_mock, KITCHEN)
    scraper = GustoScraper(SLUG, include_descriptions=False)
    job, = scraper.fetch()
    httpx_mock.add_response(url=HOST + COOK, status_code=status, text=text)

    with pytest.raises(PostingClosedError):
        scraper.get_details(job)


@pytest.mark.parametrize("status", [200, 302, 429, 503])
def test_get_details_reports_other_failures_without_retry(httpx_mock, status: int) -> None:
    _serve(httpx_mock, KITCHEN)
    scraper = GustoScraper(SLUG, include_descriptions=False)
    job, = scraper.fetch()
    httpx_mock.add_response(url=HOST + COOK, status_code=status, text="Unavailable")

    with pytest.raises(DetailFetchError) as caught:
        scraper.get_details(job)
    assert caught.value.status_code == status
    assert caught.value.body == "Unavailable"
    assert len(httpx_mock.get_requests()) == 3


def test_details_return_a_copy_and_description_fills_the_job(httpx_mock) -> None:
    _serve(httpx_mock, KITCHEN)
    scraper = GustoScraper(SLUG, include_descriptions=False)
    job, = scraper.fetch()
    original = job.model_copy(deep=True)
    httpx_mock.add_response(url=HOST + COOK, text=_schema(), is_reusable=True)

    read = scraper.get_details(job)

    assert job == original
    assert read.description == "Prepare food.\nCook."
    assert scraper.get_description(job) == read.description
    assert job.posted_at == read.posted_at
    assert scraper.get_description(job) == read.description
    assert len(httpx_mock.get_requests()) == 4


def test_detail_uses_cloak_unless_given_a_transport(httpx_mock, monkeypatch) -> None:
    _serve(httpx_mock, KITCHEN)
    scraper = GustoScraper(SLUG, include_descriptions=False)
    job, = scraper.fetch()

    def send(method, url, proxy, **options) -> httpx.Response:
        assert (method, url) == ("GET", HOST + COOK)
        assert options["follow_redirects"] is False
        assert options["retry"] == 0
        return httpx.Response(200, text=_schema())

    monkeypatch.setattr(GustoScraper, "fetch_engine", "cloak")
    monkeypatch.setattr("ats_scrapers.scrapers.gusto.cloak_request", send)
    assert scraper.get_details(job).description == "Prepare food.\nCook."
    scraper.transport = httpx.MockTransport(lambda request: httpx.Response(410))
    assert scraper.get_description(job) is None


@pytest.mark.parametrize(("label", "kind"), [
    ("Full time", "FULL_TIME"), ("Part time", "PART_TIME"), ("Contractor", "CONTRACT"),
    ("Temporary", "TEMPORARY"), ("Seasonal", "TEMPORARY"), ("Intern", "INTERN"),
    ("Internship", "INTERN"), ("Other", None),
])
def test_employment_type(label: str, kind: str | None) -> None:
    card = _card(WRITER, "Writer", "Toronto, ON </br>", label)
    job, = GustoScraper(SLUG)._parse_board(_board(card))
    assert job.employment_type == kind
    assert job.country_iso is None


@pytest.mark.parametrize(("salary", "low", "high", "period"), [
    ("$17 - $20 per hour", 17, 20, "HOUR"),
    ("$25 - $25 per hour", 25, 25, "HOUR"),
    ("$100.50 - $200 per day", 100.5, 200, "DAY"),
    ("$800 - $900 per week", 800, 900, "WEEK"),
    ("$4,000 - $5,000 per month", 4000, 5000, "MONTH"),
    ("$60,000 - $70,000 per year", 60000, 70000, "YEAR"),
])
def test_salary(salary: str, low: float, high: float, period: str) -> None:
    card = _card(COOK, "Cook", "", f"{salary} &middot; Full time")
    job, = GustoScraper(SLUG)._parse_board(_board(card))
    assert (job.salary_min, job.salary_max, job.salary_period) == (low, high, period)
    assert job.salary_currency == "USD"
    assert job.salary_summary == salary
