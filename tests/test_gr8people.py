from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from ats_scrapers.exceptions import CompanyNotFoundError, ScraperError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.resolve import resolve_careers_url
from ats_scrapers.scrapers import Gr8PeopleScraper
from ats_scrapers.scrapers.base import ScraperRegistry

SITE = "https://careers-rackroomshoes.gr8people.com"
SITEMAP = f"{SITE}/sitemap.xml"
PAGE = f"{SITE}/jobs/35792/team-lead"
OTHER = f"{SITE}/jobs/35793/associate"
LASTMOD = "2026-12-19"


@pytest.fixture(autouse=True)
def _robots(httpx_mock) -> None:
    httpx_mock.add_response(
        url=f"{SITE}/robots.txt", text="User-agent: *\nDisallow:\n", is_optional=True, is_reusable=True,
    )


def _site(httpx_mock, *urls: str, lastmod: str = LASTMOD) -> None:
    entries = "".join(f"<url><loc>{url}</loc><lastmod>{lastmod}</lastmod></url>" for url in urls)
    httpx_mock.add_response(
        url=SITEMAP, text=f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{entries}</urlset>',
    )


def _page(data: str | None = None, **fields: object) -> str:
    posting = {
        "@context": "https://schema.org",
        "@type": "JobPosting",
        "title": "Team Lead",
        "description": "<p>Lead the team.</p><p>Help customers.</p>",
        "identifier": "R-831",
        "datePosted": "2026-12-18",
        "hiringOrganization": {"name": "Rack Room Shoes"},
        "jobLocation": {"address": {
            "addressLocality": "St. Augustine", "addressRegion": "Florida",
            "postalCode": "32084", "addressCountry": "United States",
        }},
        **fields,
    }
    page = f'<script type="application/ld+json">{json.dumps(posting)}</script>'
    if data is not None:
        page += f'<script id="__NEXT_DATA__" type="application/json">{data}</script>'
    return f"<html><head>{page}</head></html>"


def _data(**fields: object) -> str:
    job = {
        "key": "35792", "status": "OPEN", "title": "Lead",
        "positionType": {"name": "Part Time"}, "workplaceType": "ON_SITE",
        "payTransparencyRequired": True, "payRangeType": "HOURLY", "currencyCode": "usd",
        "payRangeLow": 17.42, "payRangeMid": 20.03, "payRangeHigh": None,
        "applyUrlAsPath": "/jobs/35792/team-lead/apply", "applyOnExternalATS": False,
        "postedOn": "2026-12-19T22:22:44.573Z",
        **fields,
    }
    return json.dumps({"props": {"pageProps": {"job": job}}})


def _read(httpx_mock, page: str) -> Job:
    _site(httpx_mock, PAGE)
    httpx_mock.add_response(url=PAGE, text=page)
    (job,) = Gr8PeopleScraper(SITE).fetch()
    return job


def test_registry_and_resolve() -> None:
    assert ScraperRegistry.get(ATSType.GR8PEOPLE) is Gr8PeopleScraper
    assert resolve_careers_url(PAGE) == (ATSType.GR8PEOPLE, SITE)


@pytest.mark.parametrize(
    ("slug", "host"),
    [
        ("LambWeston.gr8people.com", "lambweston.gr8people.com"),
        (f"{PAGE}?ref=jobs", "careers-rackroomshoes.gr8people.com"),
        ("bristolhospice.workgr8.com", "bristolhospice.workgr8.com"),
        ("HTTPS://BristolHospice.workgr8.com/jobs", "bristolhospice.workgr8.com"),
    ],
)
def test_takes_a_site_address_or_host(slug: str, host: str) -> None:
    scraper = Gr8PeopleScraper(slug)
    assert scraper.host == host
    assert scraper.company_slug == f"https://{host}"


@pytest.mark.parametrize(
    "host",
    [
        "gr8people.com", "www.gr8people.com", "apps.gr8people.com", "careers.gr8people.com",
        "www-staging-wordpress.gr8people.com", "workgr8.com", "www.workgr8.com", "apps.workgr8.com",
        "www.acme.gr8people.com", "a.b.workgr8.com", "bad_label.gr8people.com", "-acme.workgr8.com",
        "acme-.gr8people.com", f"{'a' * 64}.workgr8.com", "gr8people.com.example.org", "example.org",
    ],
)
def test_refuses_hosts_that_are_not_career_sites(host: str) -> None:
    with pytest.raises(ScraperError):
        Gr8PeopleScraper(host)
    assert resolve_careers_url(f"https://{host}/jobs") is None


@pytest.mark.parametrize(
    "slug",
    [
        "", "http://acme.gr8people.com", "https://user@acme.workgr8.com", "https://acme.gr8people.com:8443",
        "acme.workgr8.com/jobs", "https://[acme.gr8people.com",
    ],
)
def test_refuses_an_invalid_address(slug: str) -> None:
    with pytest.raises(ScraperError):
        Gr8PeopleScraper(slug)


def test_only_reads_the_first_page_of_each_posting_on_this_site(httpx_mock) -> None:
    _site(
        httpx_mock, f"{SITE}/", f"{SITE}/jobs", f"{SITE}/jobs/search/lead", f"{PAGE}/apply",
        "https://other.workgr8.com/jobs/35792/lead", PAGE.replace("https:", "http:"),
        PAGE, f"{SITE}/jobs/35792/another-title", f"{SITE}/jobs/2", f"{SITE}/jobs/3/associé/",
    )
    encoded = f"{SITE}/jobs/3/associ%C3%A9/"
    for url in (PAGE, f"{SITE}/jobs/2", encoded):
        httpx_mock.add_response(url=url, text=_page())

    jobs = Gr8PeopleScraper(SITE).fetch()

    assert [str(job.url) for job in jobs] == [PAGE, f"{SITE}/jobs/2", encoded]
    assert jobs[0].global_id == "gr8people:careers-rackroomshoes.gr8people.com:35792"
    assert jobs[0].source_updated_at == datetime(2026, 12, 19, tzinfo=UTC)


@pytest.mark.parametrize("identifier", ["R-831", 74241])
def test_reads_a_posting_without_page_data(httpx_mock, identifier: str | int) -> None:
    job = _read(httpx_mock, _page(identifier=identifier))

    assert job.title == "Team Lead"
    assert job.description == "Lead the team.\nHelp customers."
    assert job.posted_at == datetime(2026, 12, 18, tzinfo=UTC)
    assert job.company == "Rack Room Shoes"
    assert job.country_iso == "US"
    assert job.locations and job.locations[0].region == "Florida"
    assert job.requisition_id == str(identifier)
    assert job.apply_url is None


def test_page_data_adds_to_the_posting(httpx_mock) -> None:
    job = _read(httpx_mock, _page(_data()))

    assert job.title == "Team Lead"
    assert job.posted_at == datetime(2026, 12, 18, tzinfo=UTC)
    assert job.requisition_id == "R-831"
    assert job.employment_type == "PART_TIME"
    assert (job.workplace_type, job.is_remote) == ("onsite", None)
    assert (job.salary_min, job.salary_max) == (17.42, 20.03)
    assert (job.salary_period, job.salary_currency) == ("HOUR", "USD")
    assert str(job.apply_url) == f"{PAGE}/apply"


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("FULL time", "FULL_TIME"), ("Temporary", "TEMPORARY"), ("Seasonal", "TEMPORARY"),
        ("Fixed Contract", "CONTRACT"), ("Internship", "INTERN"), ("Per Diem", "PART_TIME"), ("PRN", "PART_TIME"),
    ],
)
def test_recognized_position_types_set_employment(httpx_mock, name: str, expected: str) -> None:
    job = _read(httpx_mock, _page(_data(positionType={"name": name}), employmentType="PART_TIME"))

    assert job.employment_type == expected


@pytest.mark.parametrize(("workplace", "remote"), [("HYBRID", None), ("REMOTE", True)])
def test_workplace_and_fallback_date(httpx_mock, workplace: str, remote: bool | None) -> None:
    job = _read(httpx_mock, _page(_data(workplaceType=workplace), datePosted=None))

    assert job.workplace_type == workplace.lower()
    assert job.is_remote is remote
    assert job.posted_at == datetime(2026, 12, 19, 22, 22, 44, 573000, tzinfo=UTC)


@pytest.mark.parametrize(
    ("low", "mid", "high", "expected"),
    [
        (50000, None, 80000, (50000, 80000)),
        (50000, 65000, 80000, (50000, 80000)),
        (0, 65000, -1, (65000, 65000)),
        (80000, 50000, 65000, (50000, 80000)),
    ],
)
def test_reads_the_range_of_positive_amounts(httpx_mock, low, mid, high, expected) -> None:
    data = _data(payRangeType="ANNUAL", payRangeLow=low, payRangeMid=mid, payRangeHigh=high)
    job = _read(httpx_mock, _page(data))

    assert (job.salary_min, job.salary_max) == expected
    assert (job.salary_period, job.salary_currency) == ("YEAR", "USD")


@pytest.mark.parametrize(
    "fields",
    [
        {"payTransparencyRequired": False}, {"payRangeType": "ON_TARGET_EARNINGS"},
        {"payRangeType": "WEEKLY"}, {"payRangeType": None}, {"currencyCode": None},
        {"currencyCode": "US1"}, {"payRangeLow": 0, "payRangeMid": -2},
    ],
)
def test_leaves_out_undisclosed_or_unsupported_pay(httpx_mock, fields: dict[str, object]) -> None:
    job = _read(httpx_mock, _page(_data(**fields)))

    assert (job.salary_min, job.salary_max, job.salary_period, job.salary_currency) == (None, None, None, None)


@pytest.mark.parametrize("fields", [{"applyOnExternalATS": True}, {"applyUrlAsPath": "//example.org/jobs/apply"}])
def test_only_links_to_an_application_on_the_site(httpx_mock, fields: dict[str, object]) -> None:
    assert _read(httpx_mock, _page(_data(**fields))).apply_url is None


@pytest.mark.parametrize("data", ["{broken", '{"props":null}', '{"props":{"pageProps":{"job":[]}}}'])
def test_malformed_page_data_leaves_the_posting_readable(httpx_mock, data: str) -> None:
    job = _read(httpx_mock, _page(data))

    assert (job.title, job.requisition_id) == ("Team Lead", "R-831")


def test_details_clear_fields_the_page_no_longer_gives(httpx_mock) -> None:
    job = _read(httpx_mock, _page(_data(workplaceType="REMOTE")))
    httpx_mock.add_response(url=PAGE, text=_page(title="Shift Lead"))

    detail = Gr8PeopleScraper(SITE).get_details(job)

    assert detail.title == "Shift Lead"
    assert (detail.workplace_type, detail.is_remote, detail.apply_url, detail.salary_min) == (None, None, None, None)
    assert (job.workplace_type, job.is_remote, job.salary_min) == ("remote", True, 17.42)


def test_page_data_without_a_status_keeps_the_posting(httpx_mock) -> None:
    data = json.loads(_data())
    del data["props"]["pageProps"]["job"]["status"]
    job = _read(httpx_mock, _page(json.dumps(data)))
    assert job.employment_type == "PART_TIME"


def test_closed_and_missing_postings_are_left_out(httpx_mock) -> None:
    _site(httpx_mock, PAGE, OTHER)
    httpx_mock.add_response(url=PAGE, text=_page(_data(status="CLOSED")))
    httpx_mock.add_response(url=OTHER, status_code=404)
    known: dict[str, Job] = {}

    assert Gr8PeopleScraper(SITE, known=known).fetch() == []
    assert known[PAGE].raw == {"left_out": "is not open"}


def test_a_missing_sitemap_means_an_unknown_site(httpx_mock) -> None:
    httpx_mock.add_response(url=SITEMAP, status_code=404)

    with pytest.raises(CompanyNotFoundError):
        Gr8PeopleScraper(SITE).fetch()


def test_known_postings_are_not_read_again_until_they_change(httpx_mock) -> None:
    known: dict[str, Job] = {}
    _site(httpx_mock, PAGE)
    httpx_mock.add_response(url=PAGE, text=_page())
    (first,) = Gr8PeopleScraper(SITE, known=known).fetch()

    _site(httpx_mock, PAGE)
    (again,) = Gr8PeopleScraper(SITE, known=known).fetch()
    assert again.title == first.title
    assert len(httpx_mock.get_requests(url=PAGE)) == 1

    _site(httpx_mock, PAGE, lastmod="2026-12-20")
    httpx_mock.add_response(url=PAGE, text=_page(title="Shift Lead"))
    (changed,) = Gr8PeopleScraper(SITE, known=known).fetch()
    assert changed.title == "Shift Lead"


def test_a_name_given_by_the_caller_names_every_posting(httpx_mock) -> None:
    _site(httpx_mock, PAGE, OTHER)
    httpx_mock.add_response(url=PAGE, text=_page())
    httpx_mock.add_response(url=OTHER, text=_page(_data(), hiringOrganization={"name": "Another name"}))

    jobs = Gr8PeopleScraper(SITE, company_name="Rack  Room Shoes Inc.").fetch()

    assert [job.company for job in jobs] == ["Rack Room Shoes Inc.", "Rack Room Shoes Inc."]


def test_without_descriptions_the_pages_are_still_read(httpx_mock) -> None:
    _site(httpx_mock, PAGE)
    httpx_mock.add_response(url=PAGE, text=_page(_data()))

    (job,) = Gr8PeopleScraper(SITE, include_descriptions=False).fetch()

    assert (job.title, job.description, job.employment_type) == ("Team Lead", None, "PART_TIME")
