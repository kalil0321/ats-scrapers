from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import HttpUrl
from pytest_httpx import HTTPXMock

from ats_scrapers.exceptions import DetailFetchError, PostingClosedError, ScraperError
from ats_scrapers.models import ATSType, Job, JobLocation
from ats_scrapers.scrapers import EdJoinScraper
from ats_scrapers.scrapers.base import ScraperRegistry
from ats_scrapers.scrapers.edjoin import LISTING, LISTING_ROWS
from ats_scrapers.source_kind import source_kind

SITE = "https://www.edjoin.org"
ROBOTS = f"{SITE}/robots.txt"
INDEX = f"{SITE}/sitemap.xml"
JOBS = f"{SITE}/sitemap/jobs/1"
PAGE_A = f"{SITE}/Home/JobPosting/2305105"
PAGE_B = f"{SITE}/Home/JobPosting/2305106"
PAGE_C = f"{SITE}/Home/JobPosting/2305107"
SCHOOL = "Santa Margarita Catholic High School"


@pytest.fixture(autouse=True)
def _robots(request: pytest.FixtureRequest, httpx_mock: HTTPXMock) -> None:
    if "robots" not in request.node.name:
        httpx_mock.add_response(
            url=ROBOTS, text=f"User-agent: *\nAllow: /\nSitemap: {INDEX}\n", is_optional=True, is_reusable=True,
        )


def _index(*maps: str) -> str:
    entries = "".join(f"<sitemap><loc>{url}</loc></sitemap>" for url in maps)
    return f'<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{entries}</sitemapindex>'


def _urlset(*urls: str, lastmod: str = "2026-12-18") -> str:
    entries = "".join(f"<url><loc>{url}</loc><lastmod>{lastmod}</lastmod></url>" for url in urls)
    return f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{entries}</urlset>'


def _listing_page(page: int) -> str:
    return LISTING.format(rows=LISTING_ROWS, page=page)


def _row(url: str, *, title: str = "On-Call Nurse", until: str | None = None, created: str = "2026-12-18") -> dict[str, object]:
    def stamp(day: str) -> str:
        return f"/Date({int(datetime.fromisoformat(day).replace(tzinfo=UTC).timestamp() * 1000)})/"

    return {
        "postingID": int(url.rsplit("/", 1)[1]),
        "positionTitle": f"{title}  ",
        "displayUntil": stamp(until) if until else "/Date(-62135568000000)/",
        "CreationDate": stamp(f"{created}T17:05:13"),
    }


def _listing(httpx_mock: HTTPXMock, *rows: dict[str, object], total: int | None = None, reusable: bool = False) -> None:
    count = len(rows) if total is None else total
    httpx_mock.add_response(
        url=_listing_page(1), json={"totalRecords": count, "data": list(rows)}, is_reusable=reusable,
    )
    httpx_mock.add_response(url=_listing_page(2), json={"totalRecords": count, "data": []}, is_reusable=reusable)


def _site(httpx_mock: HTTPXMock, *pages: str, title: str = "On-Call Nurse") -> None:
    httpx_mock.add_response(url=INDEX, text=_index(JOBS))
    httpx_mock.add_response(url=JOBS, text=_urlset(*pages))
    _listing(httpx_mock, *(_row(page, title=title) for page in pages))


def _place(city: str) -> dict[str, object]:
    return {
        "@type": "Place",
        "address": {
            "@type": "PostalAddress", "addressLocality": city, "addressRegion": "California", "addressCountry": "US",
        },
    }


def _page(**fields: object) -> str:
    posting = {
        "@context": "https://schema.org/",
        "@type": "JobPosting",
        "title": "On-Call Nurse",
        "description": "<p><strong>Job Summary</strong></p><p>Care for students.</p>",
        "identifier": {"@type": "PropertyValue", "name": SCHOOL, "value": 2305105},
        "hiringOrganization": {"@type": "Organization", "name": f"{SCHOOL}  ", "sameAs": f"{SITE}/smhs"},
        "jobLocation": [_place("Rancho Santa Margarita")],
        "datePosted": "2026-12-15T08:00:00Z",
        "employmentType": ["PART_TIME"],
        "baseSalary": {
            "@type": "MonetaryAmount", "currency": "USD",
            "value": {"@type": "QuantitativeValue", "minValue": 30.0, "maxValue": 32.0, "unitText": "HOUR"},
        },
        **fields,
    }
    return f'<html><head><script type="application/ld+json">\n\n{json.dumps(posting, indent=2)}\n\n</script></head></html>'


def _listed(url: str = PAGE_A) -> Job:
    return Job(
        url=HttpUrl(url), title="Nurse", company=SCHOOL, ats_type=ATSType.EDJOIN, ats_id="www.edjoin.org:2305105",
    )


def test_registry_and_source_kind() -> None:
    assert ScraperRegistry.get("edjoin") is EdJoinScraper
    assert source_kind("edjoin") == "gov_board"


def test_reads_the_posting_and_its_employer(httpx_mock: HTTPXMock) -> None:
    _site(httpx_mock, PAGE_A)
    httpx_mock.add_response(url=PAGE_A, text=_page(validThrough="2099-06-18T07:00:00Z"))

    (job,) = EdJoinScraper("ignored").fetch()

    assert job.global_id == "edjoin:www.edjoin.org:2305105"
    assert str(job.url) == PAGE_A
    assert (job.title, job.company) == ("On-Call Nurse", SCHOOL)
    assert job.raw == {"employer_page": f"{SITE}/smhs"}
    assert job.requisition_id == "2305105"
    assert job.description == "Job Summary\nCare for students."
    assert job.posted_at == datetime(2026, 12, 15, 8, tzinfo=UTC)
    assert job.source_updated_at == datetime(2026, 12, 18, tzinfo=UTC)
    assert job.application_deadline == datetime(2099, 6, 18, 7, tzinfo=UTC)
    assert job.employment_type == "PART_TIME"
    assert (job.salary_min, job.salary_max, job.salary_currency, job.salary_period) == (30, 32, "USD", "HOUR")
    assert (job.location, job.country_iso) == ("Rancho Santa Margarita, California, US", "US")
    assert job.locations == [JobLocation(
        label="Rancho Santa Margarita, California, US", city="Rancho Santa Margarita", region="California", country_iso="US",
    )]


def test_normalizes_places_and_keeps_an_ambiguous_schedule_unset(httpx_mock: HTTPXMock) -> None:
    _site(httpx_mock, PAGE_A)
    httpx_mock.add_response(url=PAGE_A, text=_page(
        jobLocation=[_place("Manteca, CA"), _place("COALINGA")],
        employmentType=["FULL_TIME", "PART_TIME", "TEMPORARY"], identifier={"value": "0012"}, baseSalary=None,
    ))

    (job,) = EdJoinScraper().fetch()

    assert job.location == "Manteca, California, US; Coalinga, California, US"
    assert job.employment_type is None
    assert job.requisition_id == "0012"
    assert job.application_deadline is None
    assert job.salary_min is job.salary_max is None


def test_only_removes_state_codes_when_the_region_is_given(httpx_mock: HTTPXMock) -> None:
    _site(httpx_mock, PAGE_A)
    places = [_place("Manteca, XX"), {"address": {"addressLocality": "Manteca, CA", "addressCountry": "US"}}]
    httpx_mock.add_response(url=PAGE_A, text=_page(jobLocation=places))

    (job,) = EdJoinScraper().fetch()

    assert job.location == "Manteca, XX, California, US; Manteca, CA, US"


def test_reads_each_id_once_at_its_canonical_url(httpx_mock: HTTPXMock) -> None:
    second = f"{SITE}/sitemap/jobs/2.xml"
    httpx_mock.add_response(url=INDEX, text=_index(
        JOBS, second, f"{SITE}/sitemap/jobs/other", "https://example.org/sitemap/jobs/3", "http://www.edjoin.org/sitemap/jobs/4",
    ))
    httpx_mock.add_response(url=JOBS, text=_urlset(
        "https://edjoin.org/home/jobposting/2305105", f"{SITE}/smhs", f"{PAGE_A}/apply",
        "https://example.org/Home/JobPosting/1", "http://www.edjoin.org/Home/JobPosting/2", f"{PAGE_A}x",
    ))
    httpx_mock.add_response(url=second, text=_urlset(PAGE_A, PAGE_B, PAGE_B, lastmod="2026-12-19"))
    _listing(httpx_mock, _row(PAGE_A), _row(PAGE_B))
    httpx_mock.add_response(url=PAGE_A, text=_page())
    httpx_mock.add_response(url=PAGE_B, text=_page(
        hiringOrganization={"name": "County Office of Education"}, identifier={"value": 2305106},
        baseSalary={"currency": "USD", "value": {"value": 40, "unitText": "HOUR"}},
    ))

    first, second_job = EdJoinScraper().fetch()

    assert [str(first.url), str(second_job.url)] == [PAGE_A, PAGE_B]
    assert first.source_updated_at == datetime(2026, 12, 18, tzinfo=UTC)
    assert second_job.company == "County Office of Education"
    assert second_job.raw is None
    assert second_job.salary_min == second_job.salary_max == 40


def test_an_index_without_a_job_sitemap_fails(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(url=INDEX, text=_index(f"{SITE}/sitemap/schools/1", "https://edjoin.org/sitemap/jobs/1"))

    with pytest.raises(ScraperError, match="no job sitemap"):
        EdJoinScraper().fetch()


def test_an_index_with_too_many_job_sitemaps_fails(httpx_mock: HTTPXMock) -> None:
    maps = [f"{SITE}/sitemap/jobs/{i}" for i in range(1, 52)]
    httpx_mock.add_response(url=INDEX, text=_index(*maps))

    with pytest.raises(ScraperError, match="51 job sitemaps"):
        EdJoinScraper().fetch()


def test_keeps_postings_through_the_closing_day(httpx_mock: HTTPXMock) -> None:
    _site(httpx_mock, PAGE_A, PAGE_B)
    httpx_mock.add_response(url=PAGE_A, text=_page(validThrough="2020-01-31T23:59:59Z"))
    httpx_mock.add_response(url=PAGE_B, text=_page(validThrough=datetime.now(UTC).date().isoformat()))
    known: dict[str, Job] = {}

    (job,) = EdJoinScraper(known=known).fetch()

    assert str(job.url) == PAGE_B
    assert (known[PAGE_A].raw or {}).get("left_out")


def test_leaves_out_gone_and_redirected_pages(httpx_mock: HTTPXMock) -> None:
    _site(httpx_mock, PAGE_A, PAGE_B)
    httpx_mock.add_response(url=PAGE_A, status_code=404)
    httpx_mock.add_response(url=PAGE_B, status_code=302, headers={"Location": SITE})

    assert EdJoinScraper().fetch() == []


def test_mostly_unreadable_pages_fail_the_read(httpx_mock: HTTPXMock) -> None:
    _site(httpx_mock, PAGE_A, PAGE_B, PAGE_C)
    httpx_mock.add_response(url=PAGE_A, text=_page())
    httpx_mock.add_response(url=PAGE_B, text="<html>Maintenance</html>")
    httpx_mock.add_response(url=PAGE_C, text="<html>Maintenance</html>")

    with pytest.raises(ScraperError, match="2 of 3 posting pages"):
        EdJoinScraper().fetch()


def test_known_postings_are_read_again_only_when_lastmod_changes(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(url=INDEX, text=_index(JOBS), is_reusable=True)
    for day in ("2026-12-18", "2026-12-18", "2026-12-19"):
        httpx_mock.add_response(url=JOBS, text=_urlset(PAGE_A, lastmod=day))
    _listing(httpx_mock, _row(PAGE_A), reusable=True)
    httpx_mock.add_response(url=PAGE_A, text=_page())
    httpx_mock.add_response(url=PAGE_A, text=_page(title="School Nurse"))
    scraper = EdJoinScraper(known={})

    (first,) = scraper.fetch()
    (again,) = scraper.fetch()
    (edited,) = scraper.fetch()

    assert first.title == again.title == "On-Call Nurse"
    assert edited.title == "School Nurse"
    assert edited.source_updated_at == datetime(2026, 12, 19, tzinfo=UTC)
    assert len(httpx_mock.get_requests(url=PAGE_A)) == 2


def test_a_known_posting_can_expire_without_an_edit(httpx_mock: HTTPXMock) -> None:
    today = datetime.now(UTC).date()
    httpx_mock.add_response(url=INDEX, text=_index(JOBS))
    httpx_mock.add_response(url=JOBS, text=_urlset(PAGE_A))
    # The listing still shows the posting, with its closing time a few hours later in UTC.
    _listing(httpx_mock, _row(PAGE_A, title="Nurse", until=f"{today.isoformat()}T05:00:00"))
    job = _listed()
    job.source_updated_at = datetime(2026, 12, 18, tzinfo=UTC)
    job.application_deadline = datetime(today.year, today.month, today.day, tzinfo=UTC) - timedelta(hours=1)
    job.description = "Care for students."

    assert EdJoinScraper(known={PAGE_A: job}).fetch() == []


def test_a_posting_only_the_listing_names_is_read_with_its_creation_day(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(url=INDEX, text=_index(JOBS))
    httpx_mock.add_response(url=JOBS, text=_urlset(PAGE_A))
    _listing(httpx_mock, _row(PAGE_B, created="2026-12-20"), _row(PAGE_A))
    httpx_mock.add_response(url=PAGE_A, text=_page())
    httpx_mock.add_response(url=PAGE_B, text=_page(identifier={"value": 2305106}))

    listed_only, in_sitemap = EdJoinScraper().fetch()

    assert str(listed_only.url) == PAGE_B
    assert listed_only.source_updated_at == datetime(2026, 12, 20, tzinfo=UTC)
    assert in_sitemap.source_updated_at == datetime(2026, 12, 18, tzinfo=UTC)


def test_a_posting_the_listing_leaves_out_is_closed(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(url=INDEX, text=_index(JOBS))
    httpx_mock.add_response(url=JOBS, text=_urlset(PAGE_A, PAGE_B))
    _listing(httpx_mock, _row(PAGE_A))
    httpx_mock.add_response(url=PAGE_A, text=_page())

    (job,) = EdJoinScraper().fetch()

    assert str(job.url) == PAGE_A


def test_a_posting_listed_past_its_closing_day_is_read_again_from_its_page(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(url=INDEX, text=_index(JOBS))
    httpx_mock.add_response(url=JOBS, text=_urlset(PAGE_A, PAGE_B))
    _listing(httpx_mock, _row(PAGE_A, until="2020-01-31T07:55:00"), _row(PAGE_B, until="2020-01-31T07:55:00"))
    httpx_mock.add_response(url=PAGE_A, status_code=410)
    # The employer kept this one open past the closing day it listed.
    httpx_mock.add_response(url=PAGE_B, text=_page(identifier={"value": 2305106}, validThrough="2099-06-18T07:00:00Z"))
    known = {url: _listed(url) for url in (PAGE_A, PAGE_B)}
    for job in known.values():
        job.title = "On-Call Nurse"
        job.source_updated_at = datetime(2026, 12, 18, tzinfo=UTC)
        job.application_deadline = datetime(2020, 1, 31, 7, 55, tzinfo=UTC)
        job.description = "Care for students."

    (job,) = EdJoinScraper(known=known).fetch()

    assert str(job.url) == PAGE_B
    assert job.application_deadline == datetime(2099, 6, 18, 7, tzinfo=UTC)


def test_a_listing_that_moves_while_read_is_read_again(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(url=INDEX, text=_index(JOBS))
    httpx_mock.add_response(url=JOBS, text=_urlset(PAGE_A, PAGE_B))
    # A posting added while the first pass read: its rows no longer add up.
    _listing(httpx_mock, _row(PAGE_A), _row(PAGE_B), total=3)
    _listing(httpx_mock, _row(PAGE_A), _row(PAGE_B))
    httpx_mock.add_response(url=PAGE_A, text=_page())
    httpx_mock.add_response(url=PAGE_B, text=_page(identifier={"value": 2305106}))

    assert [str(job.url) for job in EdJoinScraper().fetch()] == [PAGE_A, PAGE_B]
    assert len(httpx_mock.get_requests(url=_listing_page(1))) == 2


def test_a_listing_that_keeps_moving_fails_the_read(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(url=INDEX, text=_index(JOBS))
    httpx_mock.add_response(url=JOBS, text=_urlset(PAGE_A, PAGE_B))
    httpx_mock.add_response(url=_listing_page(1), json={"totalRecords": 2, "data": [_row(PAGE_A)]}, is_reusable=True)
    httpx_mock.add_response(url=_listing_page(2), json={"totalRecords": 2, "data": [_row(PAGE_A)]}, is_reusable=True)
    httpx_mock.add_response(url=_listing_page(3), json={"totalRecords": 2, "data": []}, is_reusable=True)

    with pytest.raises(ScraperError, match="changed while read: 1 postings in 2 rows"):
        EdJoinScraper().fetch()


@pytest.mark.parametrize("answer", [{"text": "<html>Maintenance</html>"}, {"json": {"totalRecords": 0, "data": []}},
                                    {"json": {"totalRecords": 1, "data": [{"postingID": "x"}]}}, {"status_code": 500}])
def test_a_page_that_is_not_a_listing_fails_the_read(httpx_mock: HTTPXMock, answer: dict[str, object]) -> None:
    httpx_mock.add_response(url=INDEX, text=_index(JOBS))
    httpx_mock.add_response(url=JOBS, text=_urlset(PAGE_A))
    httpx_mock.add_response(url=_listing_page(1), is_reusable=True, **answer)

    with pytest.raises(ScraperError, match=r"listing page 1|returned 500"):
        EdJoinScraper().fetch()


def test_a_stored_posting_is_read_again_when_its_listed_title_changes(httpx_mock: HTTPXMock) -> None:
    _site(httpx_mock, PAGE_A, title="School Nurse")
    httpx_mock.add_response(url=PAGE_A, text=_page(title="School Nurse"))
    stored = _listed()
    stored.title = "On-Call Nurse"
    stored.source_updated_at = datetime(2026, 12, 18, tzinfo=UTC)
    stored.description = "Care for students."
    known = {PAGE_A: stored}

    (job,) = EdJoinScraper(known=known).fetch()

    assert job.title == known[PAGE_A].title == "School Nurse"


def test_a_stored_posting_is_read_again_when_the_listing_drops_its_closing_day(httpx_mock: HTTPXMock) -> None:
    _site(httpx_mock, PAGE_A)
    httpx_mock.add_response(url=PAGE_A, text=_page())
    stored = _listed()
    stored.title = "On-Call Nurse"
    stored.source_updated_at = datetime(2026, 12, 18, tzinfo=UTC)
    stored.application_deadline = datetime(2026, 12, 20, tzinfo=UTC)
    stored.description = "Care for students."
    stored.raw = {"left_out": "is past its closing day"}

    # Dropping the closing day reopens the posting.
    (job,) = EdJoinScraper(known={PAGE_A: stored}).fetch()

    assert job.application_deadline is None
    assert len(httpx_mock.get_requests(url=PAGE_A)) == 1


def test_a_stored_posting_the_listing_agrees_with_is_not_read(httpx_mock: HTTPXMock) -> None:
    _site(httpx_mock, PAGE_A, title="on-call   NURSE")
    stored = _listed()
    stored.title = "On-Call Nurse"
    stored.source_updated_at = datetime(2026, 12, 18, tzinfo=UTC)
    stored.description = "Care for students."

    (job,) = EdJoinScraper(known={PAGE_A: stored}).fetch()

    assert job.title == "On-Call Nurse"
    assert not httpx_mock.get_requests(url=PAGE_A)


def test_robots_closing_the_site_fails_the_read(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(url=ROBOTS, text="User-agent: *\nDisallow: /\n")

    with pytest.raises(ScraperError, match=r"robots\.txt keeps"):
        EdJoinScraper().fetch()


@pytest.mark.parametrize(
    "profile", ["http://www.edjoin.org/smhs", "https://www.edjoin.org.example.org/smhs", f"{SITE}/"],
)
def test_get_details_clears_an_old_employer_page(httpx_mock: HTTPXMock, profile: str) -> None:
    httpx_mock.add_response(url=PAGE_A, text=_page(hiringOrganization={"name": SCHOOL, "sameAs": profile}))
    job = _listed()
    job.raw = {"employer_page": f"{SITE}/old"}

    detail = EdJoinScraper().get_details(job)

    assert (detail.title, detail.description, detail.raw) == ("On-Call Nurse", "Job Summary\nCare for students.", None)
    assert job.description is None
    assert job.raw == {"employer_page": f"{SITE}/old"}


def test_can_read_the_description_later(httpx_mock: HTTPXMock) -> None:
    _site(httpx_mock, PAGE_A)
    httpx_mock.add_response(url=PAGE_A, text=_page(), is_reusable=True)
    scraper = EdJoinScraper(include_descriptions=False)
    (job,) = scraper.fetch()

    assert job.description is None
    assert scraper.get_description(job) == "Job Summary\nCare for students."


@pytest.mark.parametrize("status", [404, 410])
def test_get_details_reports_a_gone_posting_closed(httpx_mock: HTTPXMock, status: int) -> None:
    httpx_mock.add_response(url=PAGE_A, status_code=status)

    with pytest.raises(PostingClosedError):
        EdJoinScraper().get_details(_listed())


def test_get_details_reports_an_expired_posting_closed(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(url=PAGE_A, text=_page(validThrough="2020-01-31"))

    with pytest.raises(PostingClosedError):
        EdJoinScraper().get_details(_listed())


@pytest.mark.parametrize("url", [f"{SITE}/smhs", f"{PAGE_A}x", "https://example.org/Home/JobPosting/2305105"])
def test_get_details_refuses_other_urls(url: str) -> None:
    with pytest.raises(DetailFetchError):
        EdJoinScraper().get_details(_listed(url))
