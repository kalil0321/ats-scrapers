from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from ats_scrapers.exceptions import DetailFetchError, PostingClosedError, ScraperError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers import CareerSiteScraper, _sitemap_postings
from ats_scrapers.scrapers.base import ScraperRegistry

HOST = "https://careers.example.com"
PREFIX = f"{HOST}/global/en/job/"
SITEMAP = f"{HOST}/vacanciessitemap.xml"
ROBOTS = f"{HOST}/robots.txt"
PAGE_A = f"{PREFIX}commis-de-cuisine-berlin-jid-179"
PAGE_B = f"{PREFIX}haustechniker-hamburg-jid-637"
OTHER_LANGUAGE = f"{HOST}/global/de/job/commis-de-cuisine-berlin-jid-179"
LASTMOD = "2026-12-03T19:59:10Z"


@pytest.fixture(autouse=True)
def _robots(request, httpx_mock) -> None:
    # Tests about robots.txt serve their own.
    if "robots" not in request.node.name:
        httpx_mock.add_response(url=ROBOTS, text="User-agent: *\nDisallow: /jobs?q*\n", is_optional=True, is_reusable=True)


def _urlset(*urls: str, lastmod: str | None = LASTMOD) -> str:
    changed = f"<lastmod>{lastmod}</lastmod>" if lastmod else ""
    entries = "".join(f"<url><loc>{url}</loc>{changed}</url>" for url in urls)
    return f'<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{entries}</urlset>'


def _index(*sitemaps: str) -> str:
    entries = "".join(f"<sitemap><loc>{url}</loc></sitemap>" for url in sitemaps)
    return f'<?xml version="1.0"?><sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{entries}</sitemapindex>'


def _page(title: str = "Commis de cuisine (m/f/d)", **fields: object) -> str:
    posting = {
        "@context": "https://schema.org",
        "@type": "JobPosting",
        "title": title,
        "description": "<p>Join our kitchen team.</p>",
        "datePosted": "2026-10-22",
        "validThrough": (datetime.now(UTC) + timedelta(days=30)).date().isoformat(),
        "employmentType": "FULL_TIME",
        "hiringOrganization": {"@type": "Organization", "name": "25hours Hotel Bikini Berlin"},
        "identifier": {"@type": "PropertyValue", "value": "JR-179"},
        "jobLocation": {
            "@type": "Place",
            "address": {"@type": "PostalAddress", "addressLocality": "Berlin", "addressCountry": {"@type": "Country", "name": "Germany"}},
        },
        "baseSalary": {
            "@type": "MonetaryAmount", "currency": "EUR",
            "value": {"@type": "QuantitativeValue", "minValue": 2400, "maxValue": 2800, "unitText": "MONTH"},
        },
        **fields,
    }
    return f'<html><head><script type="application/ld+json">{json.dumps(posting)}</script></head><body></body></html>'


def test_registry_has_career_sites() -> None:
    assert ScraperRegistry.get(ATSType.CAREER_SITE) is CareerSiteScraper


def test_reads_the_job_pages_its_sitemap_lists_under_the_prefix(httpx_mock) -> None:
    httpx_mock.add_response(url=SITEMAP, text=_urlset(PAGE_A, OTHER_LANGUAGE, PREFIX, f"{HOST}/global/en/hotels"))
    httpx_mock.add_response(url=PAGE_A, text=_page())

    (job,) = CareerSiteScraper(PREFIX, sitemap=SITEMAP, company_name="Accor").fetch()

    assert (str(job.url), job.title, job.company) == (PAGE_A, "Commis de cuisine (m/f/d)", "Accor")
    assert job.ats_id == "careers.example.com:/global/en/job/commis-de-cuisine-berlin-jid-179"
    assert (job.location, job.country_iso, job.employment_type) == ("Berlin, Germany", "DE", "FULL_TIME")
    assert (job.salary_min, job.salary_max, job.salary_currency, job.salary_period) == (2400, 2800, "EUR", "MONTH")
    assert job.requisition_id == "JR-179"
    assert job.description == "Join our kitchen team."
    assert job.source_updated_at == datetime(2026, 12, 3, 19, 59, 10, tzinfo=UTC)


def test_without_a_name_the_posting_names_the_employer(httpx_mock) -> None:
    httpx_mock.add_response(url=SITEMAP, text=_urlset(PAGE_A))
    httpx_mock.add_response(url=PAGE_A, text=_page())

    (job,) = CareerSiteScraper(PREFIX, sitemap=SITEMAP).fetch()

    assert job.company == "25hours Hotel Bikini Berlin"


def test_reads_a_posting_whose_script_type_writes_its_plus_as_a_reference(httpx_mock) -> None:
    httpx_mock.add_response(url=SITEMAP, text=_urlset(PAGE_A))
    httpx_mock.add_response(url=PAGE_A, text=_page().replace("ld+json", "ld&#x2B;json"))

    (job,) = CareerSiteScraper(PREFIX, sitemap=SITEMAP, company_name="Yard House").fetch()

    assert (job.title, job.company, job.country_iso) == ("Commis de cuisine (m/f/d)", "Yard House", "DE")


def _epam_page(fields: dict[str, object]) -> str:
    # The schema.org data of a careers.epam.com vacancy, read 2026-12-15.
    posting = {
        "@context": "http://schema.org/",
        "@type": "JobPosting",
        "datePosted": "2026-11-26",
        "hiringOrganization": {"@type": "Organization", "name": "EPAM Systems", "sameAs": "https://careers.epam.com/"},
        "validThrough": (datetime.now(UTC) + timedelta(days=300)).strftime("%Y-%m-%dT%H:%M"),
        "jobLocationType": "TELECOMMUTE",
        **fields,
    }
    return f'<html><head><script type="application/ld+json">{json.dumps(posting)}</script></head><body></body></html>'


def test_a_remote_posting_without_a_place_is_placed_where_its_applicants_must_live(httpx_mock) -> None:
    countries = ["Georgia", "Armenia", "Kazakhstan", "Kyrgyzstan", "Uzbekistan"]
    httpx_mock.add_response(url=SITEMAP, text=_urlset(PAGE_A, PAGE_B))
    httpx_mock.add_response(url=PAGE_A, text=_epam_page({
        "title": "Senior Data Engineer, AI",
        "applicantLocationRequirements": [{"@type": "Country", "name": name} for name in countries],
    }))
    httpx_mock.add_response(url=PAGE_B, text=_epam_page({
        "title": "Dynamics 365 CE Lead Functional Consultant with Copilot",
        "applicantLocationRequirements": [{"@type": "Country", "name": "Hungary"}],
        "jobLocation": [{"@type": "Place", "address": {"@type": "PostalAddress", "addressCountry": "Hungary"}}],
    }))

    first, second = CareerSiteScraper(PREFIX, sitemap=SITEMAP).fetch()

    assert (first.location, first.country_iso, first.is_remote) == ("; ".join(countries), "GE", True)
    assert [place.country_iso for place in first.locations or []] == ["GE", "AM", "KZ", "KG", "UZ"]
    assert (second.location, second.country_iso, second.is_remote) == ("Hungary", "HU", True)


def test_a_country_written_uk_is_great_britain(httpx_mock) -> None:
    httpx_mock.add_response(url=SITEMAP, text=_urlset(PAGE_A, PAGE_B))
    uk = [{"@type": "Country", "name": "UK"}]
    httpx_mock.add_response(url=PAGE_A, text=_epam_page({
        "title": "Delivery Director for Retail & CPG Industry",
        "applicantLocationRequirements": uk,
        "jobLocation": [{"@type": "Place", "address": {"@type": "PostalAddress", "addressCountry": "UK"}}],
    }))
    httpx_mock.add_response(url=PAGE_B, text=_epam_page({"title": "Lead Business Analyst", "applicantLocationRequirements": uk}))

    placed, remote = CareerSiteScraper(PREFIX, sitemap=SITEMAP).fetch()

    assert (placed.location, placed.country_iso) == ("GB", "GB")
    assert (remote.location, remote.country_iso) == ("GB", "GB")


def test_applicant_countries_place_only_a_remote_posting(httpx_mock) -> None:
    httpx_mock.add_response(url=SITEMAP, text=_urlset(PAGE_A, PAGE_B))
    httpx_mock.add_response(url=PAGE_A, text=_page(jobLocation=None, applicantLocationRequirements={"@type": "Country", "name": "Turkiye"}))
    httpx_mock.add_response(url=PAGE_B, text=_page(
        "Haustechniker (m/w/d)", jobLocation=None, jobLocationType="TELECOMMUTE",
        applicantLocationRequirements={"@type": "Country", "name": "Turkiye"},
    ))

    on_site, remote = CareerSiteScraper(PREFIX, sitemap=SITEMAP).fetch()

    assert (on_site.location, on_site.country_iso, on_site.locations) == (None, None, None)
    assert (remote.location, remote.country_iso) == ("Turkiye", "TR")


def test_follows_a_sitemap_index_one_level_on_its_own_hosts(httpx_mock) -> None:
    jobs_map = f"{HOST}/sitemap-jobs.xml"
    httpx_mock.add_response(url=f"{HOST}/sitemap.xml", text=_index(jobs_map, "https://cdn.elsewhere.example/sitemap.xml"))
    httpx_mock.add_response(url=jobs_map, text=_urlset(PAGE_A, PAGE_B))
    httpx_mock.add_response(url=PAGE_A, text=_page())
    httpx_mock.add_response(url=PAGE_B, text=_page("Haustechniker (m/w/d)"))

    jobs = CareerSiteScraper(PREFIX).fetch()

    assert [job.title for job in jobs] == ["Commis de cuisine (m/f/d)", "Haustechniker (m/w/d)"]


def test_an_index_naming_too_many_sitemaps_must_be_narrowed(httpx_mock) -> None:
    httpx_mock.add_response(url=SITEMAP, text=_index(*(f"{HOST}/sitemap-{n}.xml" for n in range(51))))

    with pytest.raises(ScraperError, match="give the one that lists the job pages"):
        CareerSiteScraper(PREFIX, sitemap=SITEMAP).fetch()


def test_a_posting_past_its_last_day_is_left_out(httpx_mock) -> None:
    httpx_mock.add_response(url=SITEMAP, text=_urlset(PAGE_A, PAGE_B))
    httpx_mock.add_response(url=PAGE_A, text=_page(validThrough="2020-01-31"))
    httpx_mock.add_response(url=PAGE_B, text=_page("Haustechniker (m/w/d)", validThrough=datetime.now(UTC).date().isoformat()))

    (job,) = CareerSiteScraper(PREFIX, sitemap=SITEMAP).fetch()

    assert job.title == "Haustechniker (m/w/d)"


def test_an_open_application_is_left_out(httpx_mock) -> None:
    httpx_mock.add_response(url=SITEMAP, text=_urlset(PAGE_A, PAGE_B))
    httpx_mock.add_response(url=PAGE_A, text=_page("Initiativbewerbung Business Services (Hamburg)"))
    httpx_mock.add_response(url=PAGE_B, text=_page("Haustechniker (m/w/d)"))
    known: dict[str, Job] = {}

    (job,) = CareerSiteScraper(PREFIX, sitemap=SITEMAP, known=known).fetch()

    assert job.title == "Haustechniker (m/w/d)"
    # Kept as read, so an unchanged page is not read again.
    assert known[PAGE_A].raw == {"left_out": "is an open application"}


def test_a_page_without_a_posting_or_gone_is_left_out(httpx_mock) -> None:
    httpx_mock.add_response(url=SITEMAP, text=_urlset(PAGE_A, PAGE_B))
    httpx_mock.add_response(url=PAGE_A, text="<html><body>Job search</body></html>")
    httpx_mock.add_response(url=PAGE_B, status_code=404)

    assert CareerSiteScraper(PREFIX, sitemap=SITEMAP).fetch() == []


def test_a_page_answered_with_a_bot_challenge_fails_the_read(httpx_mock) -> None:
    httpx_mock.add_response(url=SITEMAP, text=_urlset(PAGE_A, PAGE_B))
    httpx_mock.add_response(url=PAGE_A, text=_page(), is_optional=True)
    httpx_mock.add_response(url=PAGE_B, status_code=202, headers={"x-amzn-waf-action": "challenge"}, text="<html></html>")

    with pytest.raises(ScraperError, match=r"answered 202, not its page"):
        CareerSiteScraper(PREFIX, sitemap=SITEMAP).fetch()


def test_a_site_whose_pages_all_carry_no_posting_fails(httpx_mock) -> None:
    httpx_mock.add_response(url=SITEMAP, text=_urlset(PAGE_A, PAGE_B))
    httpx_mock.add_response(url=PAGE_A, text="<html><body>Down for maintenance</body></html>")
    httpx_mock.add_response(url=PAGE_B, text="<html><body>Down for maintenance</body></html>")

    with pytest.raises(ScraperError, match="2 of 2 posting pages carry no posting"):
        CareerSiteScraper(PREFIX, sitemap=SITEMAP).fetch()


def test_reads_a_sitemap_whose_tags_carry_a_namespace_prefix(httpx_mock) -> None:
    sitemap = (
        '<?xml version="1.0"?><sm:urlset xmlns:sm="http://www.sitemaps.org/schemas/sitemap/0.9">'
        f"<sm:url><sm:loc>{PAGE_A}</sm:loc><sm:lastmod>{LASTMOD}</sm:lastmod></sm:url></sm:urlset>"
    )
    httpx_mock.add_response(url=SITEMAP, text=sitemap)
    httpx_mock.add_response(url=PAGE_A, text=_page())

    (job,) = CareerSiteScraper(PREFIX, sitemap=SITEMAP).fetch()

    assert job.source_updated_at == datetime(2026, 12, 3, 19, 59, 10, tzinfo=UTC)


def test_reads_entries_that_declare_their_namespace(httpx_mock) -> None:
    ns = 'xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"'
    index = f'<?xml version="1.0"?><sitemapindex {ns}><sitemap {ns}><loc>{SITEMAP}</loc></sitemap></sitemapindex>'
    sitemap = f'<?xml version="1.0"?><urlset {ns}><url {ns}>\n<loc {ns}>{PAGE_A}</loc></url></urlset>'
    httpx_mock.add_response(url=f"{HOST}/sitemap.xml", text=index)
    httpx_mock.add_response(url=SITEMAP, text=sitemap)
    httpx_mock.add_response(url=PAGE_A, text=_page())

    assert [str(job.url) for job in CareerSiteScraper(PREFIX).fetch()] == [PAGE_A]


def test_reads_a_sitemap_signed_in_a_comment(httpx_mock) -> None:
    signed = f"{_urlset(PAGE_A)}\n<!-- XML Sitemap generated by a plugin -->\n<!-- 3 queries -->"
    httpx_mock.add_response(url=SITEMAP, text=signed)
    httpx_mock.add_response(url=PAGE_A, text=_page())

    assert [str(job.url) for job in CareerSiteScraper(PREFIX, sitemap=SITEMAP).fetch()] == [PAGE_A]


def test_a_sitemap_cut_before_its_last_tag_fails(httpx_mock) -> None:
    cut = _urlset(PAGE_A).removesuffix("</urlset>") + "<!-- </urlset> -->"
    httpx_mock.add_response(url=SITEMAP, text=cut)

    with pytest.raises(ScraperError, match="not a complete sitemap"):
        CareerSiteScraper(PREFIX, sitemap=SITEMAP).fetch()


def test_a_sitemap_with_entries_in_a_form_not_read_fails(httpx_mock) -> None:
    sitemap = f'<?xml version="1.0"?><urlset><url><loc>{PAGE_A}</loc></url><url><loc>{PAGE_B}</loc></URL></urlset>'
    httpx_mock.add_response(url=SITEMAP, text=sitemap)

    with pytest.raises(ScraperError, match="entries in a form not read"):
        CareerSiteScraper(PREFIX, sitemap=SITEMAP).fetch()


def test_a_known_posting_whose_lastmod_date_changes_is_read_again(httpx_mock) -> None:
    known: dict[str, Job] = {}
    httpx_mock.add_response(url=SITEMAP, text=_urlset(PAGE_A, lastmod="2026-12-03"))
    httpx_mock.add_response(url=SITEMAP, text=_urlset(PAGE_A, lastmod="2026-12-04"))
    httpx_mock.add_response(url=PAGE_A, text=_page(), is_reusable=True)

    (first,) = CareerSiteScraper(PREFIX, sitemap=SITEMAP, known=known).fetch()
    (again,) = CareerSiteScraper(PREFIX, sitemap=SITEMAP, known=known).fetch()

    assert (first.source_updated_at, again.source_updated_at) == (
        datetime(2026, 12, 3, tzinfo=UTC), datetime(2026, 12, 4, tzinfo=UTC),
    )
    assert [str(r.url) for r in httpx_mock.get_requests()].count(PAGE_A) == 2


def test_a_prefix_outside_ascii_matches_its_pages_however_encoded(httpx_mock) -> None:
    encoded, plain = f"{HOST}/carri%C3%A8res/cuisinier-123", f"{HOST}/carrières/plongeur-456"
    httpx_mock.add_response(url=SITEMAP, text=_urlset(encoded, plain))
    httpx_mock.add_response(url=encoded, text=_page())
    httpx_mock.add_response(url=f"{HOST}/carri%C3%A8res/plongeur-456", text=_page("Plongeur"), is_reusable=True)
    scraper = CareerSiteScraper(f"{HOST}/carrières/", sitemap=SITEMAP)

    jobs = scraper.fetch()

    assert [job.title for job in jobs] == ["Commis de cuisine (m/f/d)", "Plongeur"]
    assert scraper.get_details(jobs[1]).title == "Plongeur"


@pytest.mark.parametrize("listed_host", ["bücher.example", "xn--bcher-kva.example"])
def test_an_international_host_matches_its_pages_however_spelled(httpx_mock, listed_host: str) -> None:
    ascii_page = "https://xn--bcher-kva.example/jobs/lektor-12"
    httpx_mock.add_response(url="https://xn--bcher-kva.example/robots.txt", status_code=404)
    httpx_mock.add_response(url="https://xn--bcher-kva.example/sitemap.xml", text=_urlset(f"https://{listed_host}/jobs/lektor-12"))
    httpx_mock.add_response(url=ascii_page, text=_page("Lektor"), is_reusable=True)
    scraper = CareerSiteScraper("https://bücher.example/jobs/")

    (job,) = scraper.fetch()

    assert (str(job.url), scraper.get_details(job).title) == (ascii_page, "Lektor")


def test_reads_pages_listed_with_the_default_port(httpx_mock) -> None:
    listed = PAGE_A.replace("careers.example.com", "careers.example.com:443")
    httpx_mock.add_response(url=SITEMAP, text=_urlset(listed))
    httpx_mock.add_response(url=PAGE_A, text=_page())

    (job,) = CareerSiteScraper(PREFIX.replace("example.com", "example.com:443"), sitemap=SITEMAP).fetch()

    assert str(job.url) == PAGE_A


def test_known_postings_without_lastmod_are_not_read_again(httpx_mock) -> None:
    known: dict[str, Job] = {}
    httpx_mock.add_response(url=SITEMAP, text=_urlset(PAGE_A, lastmod=None), is_reusable=True)
    httpx_mock.add_response(url=PAGE_A, text=_page())

    first = CareerSiteScraper(PREFIX, sitemap=SITEMAP, known=known).fetch()
    again = CareerSiteScraper(PREFIX, sitemap=SITEMAP, known=known).fetch()

    assert [job.title for job in again] == [job.title for job in first]
    assert [str(r.url) for r in httpx_mock.get_requests()].count(PAGE_A) == 1


def test_robots_txt_keeping_the_pages_closed_fails_the_read(httpx_mock) -> None:
    httpx_mock.add_response(url=ROBOTS, text="User-agent: *\nAllow: /\nDisallow: /global/*/job/\n")
    httpx_mock.add_response(url=SITEMAP, text=_urlset(PAGE_A))

    with pytest.raises(ScraperError, match=r"robots\.txt keeps"):
        CareerSiteScraper(PREFIX, sitemap=SITEMAP).fetch()


def test_robots_txt_naming_the_reader_wins_over_the_star_group(httpx_mock) -> None:
    httpx_mock.add_response(url=ROBOTS, text="User-agent: *\nDisallow: /\n\nUser-agent: ats-scrapers\nDisallow: /private/\n")
    httpx_mock.add_response(url=SITEMAP, text=_urlset(PAGE_A))
    httpx_mock.add_response(url=PAGE_A, text=_page())

    assert len(CareerSiteScraper(PREFIX, sitemap=SITEMAP).fetch()) == 1


def test_robots_txt_redirected_is_followed(httpx_mock) -> None:
    httpx_mock.add_response(url=ROBOTS, status_code=301, headers={"Location": "https://www.example.com/robots.txt"})
    httpx_mock.add_response(url="https://www.example.com/robots.txt", text="User-agent: *\nDisallow: /\n")

    with pytest.raises(ScraperError, match=r"robots\.txt keeps"):
        CareerSiteScraper(PREFIX, sitemap=SITEMAP).fetch()


@pytest.mark.parametrize(
    "target", ["https://other.example.net/robots.txt", "https://169.254.169.254/robots.txt", "http://www.example.com/robots.txt"],
)
def test_robots_txt_redirected_off_the_site_closes_it(httpx_mock, target: str) -> None:
    httpx_mock.add_response(url=ROBOTS, status_code=301, headers={"Location": target})

    with pytest.raises(ScraperError, match=r"robots\.txt keeps"):
        CareerSiteScraper(PREFIX, sitemap=SITEMAP).fetch()


def test_a_missing_robots_txt_allows_everything(httpx_mock) -> None:
    httpx_mock.add_response(url=ROBOTS, status_code=404)
    httpx_mock.add_response(url=SITEMAP, text=_urlset(PAGE_A))
    httpx_mock.add_response(url=PAGE_A, text=_page())

    assert len(CareerSiteScraper(PREFIX, sitemap=SITEMAP).fetch()) == 1


@pytest.mark.parametrize(
    "slug",
    [
        HOST, f"{HOST}/", "http://careers.example.com/jobs/", f"{PREFIX}#top", "https://127.0.0.1/jobs/",
        "https://localhost/jobs/", f"{HOST}/jobs",
    ],
)
def test_refuses_anything_but_an_https_prefix_of_job_pages(slug: str) -> None:
    with pytest.raises(ScraperError):
        CareerSiteScraper(slug)


def _listed() -> Job:
    return Job(url=PAGE_A, title="Commis", company="Accor", ats_type=ATSType.CAREER_SITE, ats_id="x")


class _Pacer:
    def __init__(self) -> None:
        self.held: list[tuple[str, float]] = []
        self.slowed: list[str] = []

    def hold(self, url: str, seconds: float) -> None:
        self.held.append((url, seconds))

    def slow(self, url: str) -> None:
        self.slowed.append(url)

    async def wait(self, url: str, *, timeout: float | None = None) -> None:
        return None

    def wait_sync(self, url: str, *, timeout: float | None = None) -> None:
        return None


def test_a_site_refusing_a_page_without_a_wait_is_left_alone_and_slowed(httpx_mock) -> None:
    httpx_mock.add_response(url=SITEMAP, text=_urlset(PAGE_A))
    httpx_mock.add_response(url=PAGE_A, status_code=429)
    httpx_mock.add_response(url=PAGE_A, status_code=429)
    httpx_mock.add_response(url=PAGE_A, text=_page())
    pacer = _Pacer()

    (job,) = CareerSiteScraper(PREFIX, sitemap=SITEMAP, pacer=pacer).fetch()  # type: ignore[arg-type]

    assert job.title == "Commis de cuisine (m/f/d)"
    assert pacer.held == [(PAGE_A, 30.0), (PAGE_A, 60.0)]
    assert pacer.slowed == [PAGE_A, PAGE_A]


def test_a_site_naming_its_wait_is_held_that_long(httpx_mock) -> None:
    httpx_mock.add_response(url=SITEMAP, text=_urlset(PAGE_A))
    httpx_mock.add_response(url=PAGE_A, status_code=429, headers={"Retry-After": "7"})
    httpx_mock.add_response(url=PAGE_A, text=_page())
    pacer = _Pacer()

    CareerSiteScraper(PREFIX, sitemap=SITEMAP, pacer=pacer).fetch()  # type: ignore[arg-type]

    assert pacer.held == [(PAGE_A, 7.0)]


def test_a_site_asking_a_long_wait_fails_the_page_at_once(httpx_mock) -> None:
    httpx_mock.add_response(url=SITEMAP, text=_urlset(PAGE_A))
    httpx_mock.add_response(url=PAGE_A, status_code=429, headers={"Retry-After": "3600"})
    pacer = _Pacer()

    with pytest.raises(ScraperError, match="asked to retry after 3,600s"):
        CareerSiteScraper(PREFIX, sitemap=SITEMAP, pacer=pacer).fetch()  # type: ignore[arg-type]

    # The other pages behind the pacer wait no longer than a minute.
    assert pacer.held == [(PAGE_A, 60.0)]


def _clock(monkeypatch) -> list[float]:
    from ats_scrapers import fetch as fetch_module

    now = [100.0]

    async def sleep(seconds: float) -> None:
        now[0] += seconds

    def sleep_sync(seconds: float) -> None:
        now[0] += seconds

    monkeypatch.setattr(fetch_module.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(fetch_module.time, "sleep", sleep_sync)
    monkeypatch.setattr(fetch_module.asyncio, "sleep", sleep)
    return now


def _timed(httpx_mock, now: list[float], starts: list[float], url: str, text: str) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        starts.append(now[0])
        return httpx.Response(200, text=text)

    httpx_mock.add_callback(answer, url=url)


def test_robots_txt_crawl_delay_spaces_the_pages_without_a_pacer(httpx_mock, monkeypatch) -> None:
    now, starts = _clock(monkeypatch), []
    _timed(httpx_mock, now, starts, ROBOTS, "User-agent: *\nCrawl-delay: 5\n")
    _timed(httpx_mock, now, starts, SITEMAP, _urlset(PAGE_A, PAGE_B))
    _timed(httpx_mock, now, starts, PAGE_A, _page())
    _timed(httpx_mock, now, starts, PAGE_B, _page())

    assert len(CareerSiteScraper(PREFIX, sitemap=SITEMAP).fetch()) == 2
    assert starts == [100.0, 105.0, 110.0, 115.0]


def test_robots_txt_crawl_delay_spaces_the_pages_but_not_the_pacer_given(httpx_mock, monkeypatch) -> None:
    from ats_scrapers.fetch import HostPacer

    now, starts = _clock(monkeypatch), []
    _timed(httpx_mock, now, starts, ROBOTS, "User-agent: *\nCrawl-delay: 5\n")
    _timed(httpx_mock, now, starts, SITEMAP, _urlset(PAGE_A, PAGE_B))
    _timed(httpx_mock, now, starts, PAGE_A, _page())
    _timed(httpx_mock, now, starts, PAGE_B, _page())
    # One group for every host, as a pacer per egress address is.
    pacer = HostPacer(1.0, key=lambda _host: "")

    assert len(CareerSiteScraper(PREFIX, sitemap=SITEMAP, pacer=pacer).fetch()) == 2
    assert starts == [100.0, 105.0, 110.0, 115.0]
    # Other sites behind the same pacer keep its pace.
    assert pacer.expected_wait("https://jobs.example.org/") == 1.0


def test_get_details_keeps_to_the_robots_txt_crawl_delay(httpx_mock, monkeypatch) -> None:
    now, starts = _clock(monkeypatch), []
    _timed(httpx_mock, now, starts, ROBOTS, "User-agent: *\nCrawl-delay: 5\n")
    _timed(httpx_mock, now, starts, PAGE_A, _page())
    _timed(httpx_mock, now, starts, PAGE_B, _page())
    scraper = CareerSiteScraper(PREFIX)

    scraper.get_details(_listed())
    scraper.get_details(_listed().model_copy(update={"url": PAGE_B}))

    assert starts == [100.0, 105.0, 110.0]


def test_a_refused_try_goes_out_again_at_once_through_the_next_route(httpx_mock, monkeypatch) -> None:
    monkeypatch.setattr(_sitemap_postings, "DETAIL_CONCURRENCY", 1)
    pacer = _Pacer()
    scraper = CareerSiteScraper(PREFIX, sitemap=SITEMAP, proxy="http://a.test:1", pacer=pacer)  # type: ignore[arg-type]
    scraper.retry_routes = ["http://b.test:1"]
    fetchers = []
    make = scraper.make_fetcher

    def keep(**overrides):
        fetchers.append(make(**overrides))
        return fetchers[-1]

    monkeypatch.setattr(scraper, "make_fetcher", keep)
    sent: list[tuple[str, str | None]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        sent.append((url, fetchers[-1].proxy))
        if url == SITEMAP:
            return httpx.Response(200, text=_urlset(PAGE_A, PAGE_B))
        if len(sent) == 2:
            return httpx.Response(429)
        return httpx.Response(200, text=_page())

    for url in (SITEMAP, PAGE_A, PAGE_B):
        httpx_mock.add_callback(answer, url=url, is_reusable=True)
    sleeps: list[float] = []

    async def record(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", record)

    assert len(scraper.fetch()) == 2
    # The next page stays on the route that answered.
    assert sent == [
        (SITEMAP, "http://a.test:1"),
        (PAGE_A, "http://a.test:1"),
        (PAGE_A, "http://b.test:1"),
        (PAGE_B, "http://b.test:1"),
    ]
    assert sleeps == []
    # The route left behind refused: the pacer is neither held nor slowed.
    assert (pacer.held, pacer.slowed) == ([], [])


def test_get_details_reads_the_page(httpx_mock) -> None:
    httpx_mock.add_response(url=PAGE_A, text=_page("Commis de cuisine"))

    detail = CareerSiteScraper(PREFIX, company_name="Accor").get_details(_listed())

    assert (detail.title, detail.company, detail.description) == ("Commis de cuisine", "Accor", "Join our kitchen team.")


def test_get_details_reports_a_posting_past_its_last_day_closed(httpx_mock) -> None:
    httpx_mock.add_response(url=PAGE_A, text=_page(validThrough="2020-01-31"))

    with pytest.raises(PostingClosedError):
        CareerSiteScraper(PREFIX).get_details(_listed())


def test_get_details_reports_an_open_application_closed(httpx_mock) -> None:
    httpx_mock.add_response(url=PAGE_A, text=_page("Open application"))

    with pytest.raises(PostingClosedError, match="is an open application"):
        CareerSiteScraper(PREFIX).get_details(_listed())


def test_get_details_refuses_a_page_robots_txt_keeps_closed(httpx_mock) -> None:
    httpx_mock.add_response(url=ROBOTS, text="User-agent: *\nDisallow: /global/\n")

    with pytest.raises(DetailFetchError, match=r"robots\.txt keeps"):
        CareerSiteScraper(PREFIX).get_details(_listed())


def test_get_details_refuses_a_page_outside_the_prefix() -> None:
    job = _listed().model_copy(update={"url": OTHER_LANGUAGE})

    with pytest.raises(DetailFetchError):
        CareerSiteScraper(PREFIX).get_details(job)


def test_reads_pages_listed_without_www_at_the_prefix_host(httpx_mock) -> None:
    prefix = "https://www.example.com/careers/"
    httpx_mock.add_response(url="https://www.example.com/robots.txt", text="User-agent: *\nAllow: /\n")
    httpx_mock.add_response(url="https://www.example.com/sitemap.xml", text=_urlset("https://example.com/careers/welder-1315893100/"))
    httpx_mock.add_response(url="https://www.example.com/careers/welder-1315893100/", text=_page("Welder"))

    (job,) = CareerSiteScraper(prefix).fetch()

    assert (str(job.url), job.title) == ("https://www.example.com/careers/welder-1315893100/", "Welder")


def test_a_prefix_may_end_in_a_query(httpx_mock) -> None:
    prefix = f"{HOST}/index.php?ac=jobad&id="
    httpx_mock.add_response(
        url=SITEMAP,
        text=_urlset(f"{HOST}/index.php?ac=jobad&amp;id=58361", f"{HOST}/index.php?ac=search_result", f"{HOST}/index.php?ac=jobad&amp;id="),
    )
    httpx_mock.add_response(url=f"{HOST}/index.php?ac=jobad&id=58361", text=_page("Flight Attendant"))

    (job,) = CareerSiteScraper(prefix, sitemap=SITEMAP).fetch()

    assert (str(job.url), job.ats_id) == (f"{HOST}/index.php?ac=jobad&id=58361", "careers.example.com:/index.php?ac=jobad&id=58361")

