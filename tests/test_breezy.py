"""Tests for the BreezyHR scraper."""

from __future__ import annotations

import asyncio
import re

import httpx
import pytest

from ats_scrapers.exceptions import CompanyNotFoundError, ScraperError
from ats_scrapers.models import ATSType
from ats_scrapers.scrapers import BreezyScraper, ScraperRegistry

# Retry pacing is zeroed suite-wide by the `_no_retry_delays` fixture
# in conftest.py — the shared fetch layer replaced per-scraper retry
# constants.


@pytest.fixture(autouse=True)
def _detail_pages(httpx_mock) -> None:
    httpx_mock.add_response(
        url=re.compile(r"^https://acme\.breezy\.hr/p/"),
        text="<html><body><div class='description'>Build useful products.</div></body></html>",
        is_reusable=True,
        is_optional=True,
    )


URL = "https://acme.breezy.hr/json"


def _position(
    *,
    pos_id: str = "abc123",
    name: str = "Senior Engineer",
    location_name: str = "Berlin, Germany",
    is_remote: bool = False,
    department: str = "Engineering",
    salary: str = "$100k - $150k",
    type_id: str = "fullTime",
    company_name: str = "Acme",
) -> dict:
    return {
        "id": pos_id,
        "name": name,
        "url": f"https://acme.breezy.hr/p/{pos_id}",
        "published_date": "2026-04-01T10:00:00Z",
        "type": {"id": type_id, "name": "Full-Time"},
        "location": {
            "name": location_name,
            "city": "Berlin",
            "country": {"name": "Germany", "id": "DE"},
            "is_remote": is_remote,
        },
        "department": department,
        "salary": salary,
        "company": {"name": company_name},
    }


# --- Registry ---------------------------------------------------------------


def test_registry_resolves_breezy() -> None:
    assert ScraperRegistry.get(ATSType.BREEZY) is BreezyScraper


# --- Happy path -------------------------------------------------------------


def test_parses_basic_position(httpx_mock) -> None:
    httpx_mock.add_response(url=URL, json=[_position()])
    jobs = BreezyScraper("acme").fetch()
    assert len(jobs) == 1
    job = jobs[0]
    assert job.ats_id == "abc123"
    assert job.title == "Senior Engineer"
    assert job.location == "Berlin, Germany"
    assert job.company == "Acme"
    assert job.ats_type is ATSType.BREEZY
    assert job.is_remote is False
    assert job.department == "Engineering"
    assert job.salary_summary == "$100k - $150k"
    assert job.employment_type == "FULL_TIME"
    assert job.description == "Build useful products."
    assert job.posted_at is not None and job.posted_at.year == 2026


def test_returns_empty_for_empty_array(httpx_mock) -> None:
    """Tenant has a Breezy site but no open positions."""
    httpx_mock.add_response(url=URL, json=[])
    assert BreezyScraper("acme").fetch() == []


def test_dedupes_by_id(httpx_mock) -> None:
    httpx_mock.add_response(url=URL, json=[
        _position(pos_id="X"), _position(pos_id="X", name="dup"),
    ])
    jobs = BreezyScraper("acme").fetch()
    assert len(jobs) == 1


def test_skips_position_without_id_or_name(httpx_mock) -> None:
    httpx_mock.add_response(url=URL, json=[
        {"id": "", "name": "No id", "url": "https://x"},
        {"id": "Y", "name": "", "url": "https://x"},
        _position(pos_id="OK"),
    ])
    jobs = BreezyScraper("acme").fetch()
    assert [j.ats_id for j in jobs] == ["OK"]


# --- Field extraction -------------------------------------------------------


def test_remote_flag_propagates(httpx_mock) -> None:
    httpx_mock.add_response(url=URL, json=[_position(is_remote=True)])
    jobs = BreezyScraper("acme").fetch()
    assert jobs[0].is_remote is True


@pytest.mark.parametrize(
    ("label", "flag", "expected"),
    [
        ("hybrid", True, None),
        ("remote", False, True),
        ("Remote", False, True),
        (None, True, True),
        (None, False, False),
        ("something_else", True, True),
    ],
)
def test_remote_details_label_outranks_flag(httpx_mock, label, flag, expected) -> None:
    """``location.remote_details.value`` says remote vs hybrid; the older
    ``is_remote`` flag can disagree with it."""
    p = _position(is_remote=flag)
    if label is not None:
        p["location"]["remote_details"] = {"value": label, "label": label.title()}
    httpx_mock.add_response(url=URL, json=[p])
    jobs = BreezyScraper("acme").fetch()
    assert jobs[0].is_remote is expected


def test_location_falls_back_to_city_country_when_name_missing(httpx_mock) -> None:
    """Some tenants don't pre-build the ``location.name`` — compose from
    structured city/country fields."""
    p = _position()
    del p["location"]["name"]
    httpx_mock.add_response(url=URL, json=[p])
    jobs = BreezyScraper("acme").fetch()
    assert jobs[0].location == "Berlin, Germany"


@pytest.mark.parametrize(
    ("type_id", "expected"),
    [
        ("fullTime", "FULL_TIME"),
        ("partTime", "PART_TIME"),
        ("contract", "CONTRACT"),
        ("internship", "INTERN"),
        ("intern", "INTERN"),
        ("temporary", "TEMPORARY"),
        ("freelance", None),  # unmapped
    ],
)
def test_employment_type_mapping(httpx_mock, type_id: str, expected: str | None) -> None:
    httpx_mock.add_response(url=URL, json=[_position(type_id=type_id)])
    jobs = BreezyScraper("acme").fetch()
    assert jobs[0].employment_type == expected


def test_company_name_falls_back_to_slug(httpx_mock) -> None:
    p = _position()
    del p["company"]
    httpx_mock.add_response(url=URL, json=[p])
    jobs = BreezyScraper("acme").fetch()
    assert jobs[0].company == "acme"


# --- 302 redirect = no active careers site ----------------------------------


def test_302_redirect_raises_company_not_found(httpx_mock) -> None:
    """Tenants without an active Breezy careers site are 302'd to the
    marketing page. We treat that as ``CompanyNotFoundError`` rather than
    return an empty list."""
    httpx_mock.add_response(
        url="https://inactive.breezy.hr/json",
        status_code=302,
        headers={"Location": "https://breezy.hr/"},
    )
    with pytest.raises(CompanyNotFoundError, match="no active careers site"):
        BreezyScraper("inactive").fetch()


def test_404_raises_company_not_found(httpx_mock) -> None:
    httpx_mock.add_response(url="https://missing.breezy.hr/json", status_code=404)
    with pytest.raises(CompanyNotFoundError):
        BreezyScraper("missing").fetch()


# --- Retry / errors --------------------------------------------------------


def test_5xx_retries(httpx_mock) -> None:
    httpx_mock.add_response(url=URL, status_code=503)
    httpx_mock.add_response(url=URL, json=[_position()])
    jobs = BreezyScraper("acme").fetch()
    assert len(jobs) == 1


def test_5xx_exhausts_retries(monkeypatch, httpx_mock) -> None:
    from ats_scrapers import fetch as fetch_module
    monkeypatch.setattr(fetch_module, "DEFAULT_RETRIES", 2)
    httpx_mock.add_response(url=URL, status_code=502, is_reusable=True)
    with pytest.raises(ScraperError, match="502"):
        BreezyScraper("acme").fetch()


def test_a_refused_listing_goes_out_again_at_once_through_the_next_route(
    httpx_mock, monkeypatch,
) -> None:
    sleeps: list[float] = []

    async def record(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", record)
    scraper = BreezyScraper("acme", proxy="http://a.test:1", include_descriptions=False)
    scraper.retry_routes = ["http://b.test:1"]
    fetchers = []
    make = scraper.make_fetcher

    def keep(**overrides):
        fetchers.append(make(**overrides))
        return fetchers[-1]

    monkeypatch.setattr(scraper, "make_fetcher", keep)
    sent: list[str | None] = []

    def listing(request: httpx.Request) -> httpx.Response:
        sent.append(fetchers[-1].proxy)
        if len(sent) == 1:
            return httpx.Response(403)
        return httpx.Response(200, json=[_position()])

    httpx_mock.add_callback(listing, url=URL, is_reusable=True)

    assert len(scraper.fetch()) == 1
    assert sent == ["http://a.test:1", "http://b.test:1"]
    assert sleeps == []


def test_malformed_json_raises_clean_error(httpx_mock) -> None:
    httpx_mock.add_response(url=URL, text="not json")
    with pytest.raises(ScraperError, match="malformed JSON"):
        BreezyScraper("acme").fetch()


def test_non_list_response_raises(httpx_mock) -> None:
    httpx_mock.add_response(url=URL, json={"error": "auth required"})
    with pytest.raises(ScraperError, match="non-list JSON"):
        BreezyScraper("acme").fetch()


def test_jobposting_description_is_used_when_visible_block_is_empty() -> None:
    from ats_scrapers.scrapers.breezy import _extract_description

    page = """<div class="description"> </div>
      <script type="application/ld+json">{"@type":"JobPosting",
      "description":"<p>Write C#.</p><p>Run tests.</p>"}</script>"""
    assert _extract_description(page) == "Write C#.\nRun tests."


def test_multisite_remote_location_preserves_each_structured_address() -> None:
    primary = {"name": "Cambridge office", "city": "Cambridge", "primary": True,
               "state": {"name": "Massachusetts"}, "country": {"id": "us"},
               "remote_details": {"value": "remote-location"}}
    secondary = {"name": "Cambridge office", "city": "Cambridge", "primary": False,
                 "country": {"id": "gb"}, "remote_details": {"value": "remote-location"}}
    item = {**_position(), "location": primary, "locations": [secondary, primary, primary]}
    scraper = BreezyScraper("acme")
    job = scraper._parse_position(item)
    assert job.workplace_type == "remote"
    assert [(p.label, p.city, p.region, p.country_iso, p.is_primary) for p in job.locations] == [
        ("Cambridge office", "Cambridge", None, "GB", False),
        ("Cambridge office", "Cambridge", "Massachusetts", "US", True),
    ]
    secondary["remote_details"] = {"value": "hybrid"}
    assert scraper._parse_position(item).workplace_type is None


def test_breezy_legacy_remote_flag_does_not_imply_a_workplace_type() -> None:
    scraper = BreezyScraper("acme")
    item = _position(is_remote=True)
    job = scraper._parse_position(item)
    assert job.is_remote is True and job.workplace_type is None
    item["location"]["remote_details"] = {"value": "hybrid"}
    assert scraper._parse_position(item).workplace_type == "hybrid"


# --- The employer's website -------------------------------------------------

BOARD = "https://apption.breezy.hr"


def _position_page(website: str) -> str:
    """A position page's header, as Breezy serves it: the website button's
    label is a placeholder translated in the browser."""
    return (
        '<html><body><div class="header headerStyle"><ul class="links">'
        '<li class="link misc company">'
        f'<a href="{website}" class="bzyButtonColor">'
        '<span class="polygot">%HEADER_COMPANY_WEBSITE%</span></a></li>'
        '<li class="link misc social">'
        '<a href="https://www.glassdoor.com/Overview/1-EI_IE2251811.htm" aria-label="Glassdoor">'
        '<i class="fa fa-glassdoor"></i></a></li>'
        "</ul></div><div class='description'>Build things.</div></body></html>"
    )


def _apption(httpx_mock, website: str) -> None:
    position = {**_position(pos_id="p1"), "url": f"{BOARD}/p/p1"}
    httpx_mock.add_response(url=f"{BOARD}/json", json=[position])
    httpx_mock.add_response(url=f"{BOARD}/p/p1", text=_position_page(website))


def test_position_page_names_the_employers_website(httpx_mock) -> None:
    _apption(httpx_mock, "https://www.apption.com")

    (job,) = BreezyScraper("apption").fetch()

    assert str(job.company_website) == "https://www.apption.com/"
    assert job.description == "Build things."


def test_a_website_button_back_to_the_board_names_none(httpx_mock) -> None:
    _apption(httpx_mock, "https://apption.breezy.hr/")

    (job,) = BreezyScraper("apption").fetch()

    assert job.company_website is None


def test_a_page_without_a_website_button_names_none(httpx_mock) -> None:
    httpx_mock.add_response(url=URL, json=[_position()])

    (job,) = BreezyScraper("acme").fetch()

    assert job.company_website is None


def test_a_job_described_later_takes_the_website_too(httpx_mock) -> None:
    _apption(httpx_mock, "https://www.apption.com")
    scraper = BreezyScraper("apption", include_descriptions=False)
    (job,) = scraper.fetch()
    assert job.company_website is None

    assert scraper.get_description(job) == "Build things."
    assert str(job.company_website) == "https://www.apption.com/"
