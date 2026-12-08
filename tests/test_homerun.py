from __future__ import annotations

import json
from datetime import UTC, datetime
from html import escape

import pytest

from ats_scrapers import resolve
from ats_scrapers.exceptions import (
    CompanyNotFoundError,
    DetailFetchError,
    PostingClosedError,
    ScraperError,
)
from ats_scrapers.models import ATSType, JobLocation
from ats_scrapers.resolve import resolve_careers_url
from ats_scrapers.scrapers import HomerunScraper, homerun
from ats_scrapers.scrapers.base import ScraperRegistry

FEED = "https://feed.homerun.co/volkshotel"
SITE = "https://jobs.volkshotel.nl"
JOB_PAGE = f"{SITE}/room-attendant-volks"


def _entry(
    job_id: str = "job_swrcC0uX0UwqS5a9k5OQ",
    title: str = "Room Attendant",
    *,
    link: str = JOB_PAGE,
    location: str = "Amsterdam",
    department: str = "Housekeeping",
    kind: str = "Full-time",
    updated: str = "2026-03-17 09:14:28",
    description: str = "<p>Wij zoeken een <strong>Room Attendant</strong>.</p><ul><li>Schoonmaak</li></ul>",
) -> str:
    return f"""
      <entry>
      <author><name>Volkshotel</name></author>
      <title type="text">{escape(title)}</title>
      <link rel="alternate" type="text/html" href="{link}"></link>
      <id>{job_id}</id>
      <summary type="html"><![CDATA[Kom ons team versterken.]]></summary>
      <content type="html"><![CDATA[Kom ons team versterken.]]></content>
      <description type="html"><![CDATA[{description}]]></description>
      <department><name>{escape(department)}</name></department>
      <location><name>{escape(location)}</name></location>
      <type><name>{escape(kind)}</name></type>
      <salary_indication>N/A</salary_indication>
      <updated>{updated}</updated>
    </entry>"""


def _feed(*entries: str, title: str = "Volkshotel") -> str:
    return f"""<?xml version="1.0" encoding="UTF-8" ?>

<feed xmlns="http://www.w3.org/2005/Atom">
  <title type="text">{escape(title)}</title>
  <subtitle type="html"><![CDATA[Een hotel in Amsterdam.]]></subtitle>
  <link href="https://feed.homerun.co/volkshotel_atom_0a1b2c.xml"></link>
  <id>{SITE}/</id>
  <link rel="self" type="application/atom+xml" href="{SITE}/" ></link>
  <updated>2026-12-07T13:07:01+00:00</updated>
  {"".join(entries)}
</feed>"""


def _posting(**fields: object) -> str:
    posting = {
        "@context": "https://schema.org/",
        "@type": "JobPosting",
        "@id": JOB_PAGE,
        "title": "Room Attendant",
        "description": "<p>Wij zoeken een <strong>Room Attendant</strong>.</p>",
        "identifier": {"@type": "PropertyValue", "name": "Volkshotel", "value": "job_swrcC0uX0UwqS5a9k5OQ"},
        "datePosted": "2026-03-17",
        "employmentType": "FULL_TIME",
        "hiringOrganization": {
            "@type": "Organization", "name": "Volkshotel", "sameAs": "http://www.volkshotel.nl/",
        },
        "jobLocation": {
            "@type": "Place",
            "address": {
                "@type": "PostalAddress", "streetAddress": "Wibautstraat 150", "addressLocality": "Amsterdam",
                "addressRegion": "Noord Holland", "postalCode": "1091 GR", "addressCountry": "NL",
            },
        },
        **fields,
    }
    return (
        '<html><head><meta name="homerun:job_id" content="job_swrcC0uX0UwqS5a9k5OQ">'
        f'<script type="application/ld+json">{json.dumps(posting)}</script></head><body></body></html>'
    )


def _bare_page(job_id: str = "job_swrcC0uX0UwqS5a9k5OQ") -> str:
    return (
        f'<html><head><meta name="homerun:job_id" content="{job_id}">'
        '<script type="application/ld+json">{}</script></head><body><h1>Room Attendant</h1></body></html>'
    )


def test_registry_and_addresses_resolve_homerun() -> None:
    assert ScraperRegistry.get(ATSType.HOMERUN) is HomerunScraper
    resolved = resolve_careers_url("https://werkenbijbosveld.homerun.co/medewerker-incasso/en")
    assert resolved is not None
    assert (resolved.ats, resolved.slug) == (ATSType.HOMERUN, "werkenbijbosveld")
    resolved = resolve_careers_url(FEED)
    assert resolved is not None
    assert (resolved.ats, resolved.slug) == (ATSType.HOMERUN, "volkshotel")
    assert resolve_careers_url("https://app.homerun.co/") is None


def test_the_resolver_knows_homeruns_own_hosts() -> None:
    for label in homerun.PLATFORM_LABELS:
        assert f"{label}.homerun.co" in resolve._PLATFORM_HOSTS
        assert resolve_careers_url(f"https://feed.homerun.co/{label}") is None


@pytest.mark.parametrize(
    ("slug", "name"),
    [
        ("volkshotel", "volkshotel"),
        (" Volkshotel ", "volkshotel"),
        ("https://werkenbijbosveld.homerun.co/medewerker-incasso", "werkenbijbosveld"),
        ("feed.homerun.co/volkshotel", "volkshotel"),
        ("https://feed.homerun.co/volkshotel", "volkshotel"),
    ],
)
def test_reads_the_company_name_from_a_slug(slug: str, name: str) -> None:
    scraper = HomerunScraper(slug)
    assert scraper.company_slug == name
    assert scraper.feed_url == f"https://feed.homerun.co/{name}"


@pytest.mark.parametrize(
    "slug",
    ["", "www", "app", "feed", "proxy", "404", "evil.com/x", "https://jobs.volkshotel.nl",
     "a.b.homerun.co", "bad_name", "https://feed.homerun.co/"],
)
def test_rejects_a_slug_that_names_no_company(slug: str) -> None:
    with pytest.raises(ScraperError):
        HomerunScraper(slug)


def test_reads_a_feed(httpx_mock) -> None:
    httpx_mock.add_response(url=FEED, text=_feed(
        _entry(),
        _entry(
            "job_fRuFeOQ1QUvoYiUpCCkx", "Driver / Cargo Assistant",
            link=f"{SITE}/driver-cargo-assistant-2", location="Georgetown, Guyana",
            department="Other", kind="Full-time / Part-time", updated="2026-11-19 00:08:43",
        ),
    ))

    first, second = HomerunScraper("volkshotel").fetch()

    assert first.global_id == "homerun:job_swrcC0uX0UwqS5a9k5OQ"
    assert str(first.url) == JOB_PAGE
    assert (first.title, first.company, first.location) == ("Room Attendant", "Volkshotel", "Amsterdam")
    assert first.locations == [JobLocation(label="Amsterdam")]
    assert (first.department, first.employment_type, first.commitment) == ("Housekeeping", "FULL_TIME", "Full-time")
    assert first.posted_at == datetime(2026, 3, 17, tzinfo=UTC)
    assert first.description == "Wij zoeken een Room Attendant.\nSchoonmaak"
    assert first.fetched_at is not None
    assert (second.title, second.location, second.country_iso) == ("Driver / Cargo Assistant", "Georgetown, Guyana", "GY")
    assert second.department is None
    assert (second.employment_type, second.commitment) == (None, "Full-time / Part-time")
    assert len(httpx_mock.get_requests()) == 1


def test_the_catalog_name_comes_before_the_feed_title(httpx_mock) -> None:
    httpx_mock.add_response(url=FEED, text=_feed(_entry(), title="Vacatures - Werken bij Volkshotel"))

    (job,) = HomerunScraper("volkshotel", company_name=" Volkshotel  B.V. ").fetch()

    assert job.company == "Volkshotel B.V."


@pytest.mark.parametrize(
    ("title", "company"),
    [
        ("Volkshotel", "Volkshotel"),
        ("Vacatures - Werken bij Volkshotel", "volkshotel"),
        ("Volkshotel | Vacatures", "volkshotel"),
        ("Work at Volkshotel.", "volkshotel"),
    ],
)
def test_a_feed_title_that_is_a_page_title_does_not_name_the_company(httpx_mock, title, company) -> None:
    httpx_mock.add_response(url=FEED, text=_feed(_entry(), title=title))

    (job,) = HomerunScraper("volkshotel").fetch()

    assert job.company == company


@pytest.mark.parametrize(
    ("place", "location", "mode"),
    [("Other", None, None), ("Remote", "Remote", "remote"), ("Hybrid", "Hybrid", "hybrid")],
)
def test_reads_a_placeholder_or_an_arrangement_as_no_place(httpx_mock, place, location, mode) -> None:
    httpx_mock.add_response(url=FEED, text=_feed(_entry(location=place)))

    (job,) = HomerunScraper("volkshotel").fetch()

    assert (job.location, job.locations, job.workplace_type) == (location, None, mode)


def test_leaves_out_open_applications(httpx_mock) -> None:
    httpx_mock.add_response(url=FEED, text=_feed(
        _entry("job_efCr0zfgEXt62U3CWcV1", "Open sollicitatie", department="Open sollicitatie"),
        _entry("job_6itB6DiSYVgRj6eIstnR", "Stage - Open sollicitatie", department="Stage"),
        _entry("job_A1", "All roles - open application", department="General"),
        _entry("job_A3", "Open job application"),
        _entry("job_A4", "Spontaneous Application"),
        _entry("job_A5", "Expressions of Interest - Amsterdam"),
        _entry("job_A6", "Sollicitatieformulier"),
        _entry("job_A7", "Solliciteer direct!"),
        _entry("job_A8", "Initiativbewerbung (m/w/d)"),
        _entry("job_A2", "Werkstudent Leiden", department="Open sollicitatie"),
        _entry("job_A9", "IT & Business Application Manager"),
        _entry(),
    ))

    jobs = HomerunScraper("volkshotel").fetch()

    assert [job.ats_id for job in jobs] == ["job_A2", "job_A9", "job_swrcC0uX0UwqS5a9k5OQ"]


def test_a_feed_of_open_applications_only_is_empty(httpx_mock) -> None:
    httpx_mock.add_response(url=FEED, text=_feed(_entry("job_A1", "Open sollicitatie")))

    assert HomerunScraper("volkshotel").fetch() == []


def test_an_empty_feed_is_an_empty_site(httpx_mock) -> None:
    httpx_mock.add_response(url=FEED, text=_feed())

    assert HomerunScraper("volkshotel").fetch() == []


def test_skips_entries_that_are_not_jobs_and_keeps_a_job_once(httpx_mock) -> None:
    httpx_mock.add_response(url=FEED, text=_feed(
        _entry(),
        _entry(),
        _entry("not-a-job-id", "A"),
        _entry("job_B", "   "),
        _entry("job_C", "C", link="mailto:jobs@volkshotel.nl"),
        _entry("job_D", "D", link=f"{SITE}/d"),
    ))

    jobs = HomerunScraper("volkshotel").fetch()

    assert [job.ats_id for job in jobs] == ["job_swrcC0uX0UwqS5a9k5OQ", "job_D"]


def test_a_feed_whose_jobs_cannot_be_read_fails(httpx_mock) -> None:
    httpx_mock.add_response(url=FEED, text=_feed(
        _entry("not-a-job-id", "A"), _entry("job_B", " "), _entry("job_C", "Open sollicitatie"),
    ))

    with pytest.raises(ScraperError, match="none could be read"):
        HomerunScraper("volkshotel").fetch()


def test_without_descriptions_leaves_the_texts_out(httpx_mock) -> None:
    httpx_mock.add_response(url=FEED, text=_feed(_entry()))

    (job,) = HomerunScraper("volkshotel", include_descriptions=False).fetch()

    assert job.description is None
    assert job.title == "Room Attendant"


def test_an_unknown_company_is_not_found(httpx_mock) -> None:
    httpx_mock.add_response(
        url="https://feed.homerun.co/nobody", status_code=302,
        headers={"Location": "https://404.homerun.co/feeds/nobody"},
    )

    with pytest.raises(CompanyNotFoundError):
        HomerunScraper("nobody").fetch()
    assert len(httpx_mock.get_requests()) == 1


def test_a_feed_sent_elsewhere_fails(httpx_mock) -> None:
    httpx_mock.add_response(url=FEED, status_code=302, headers={"Location": "https://example.com/feed"})

    with pytest.raises(ScraperError, match=r"redirects to https://example\.com/feed"):
        HomerunScraper("volkshotel").fetch()
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.parametrize(
    "body",
    ["<html><body>Maintenance</body></html", '<?xml version="1.0"?><rss><channel></channel></rss>'],
)
def test_an_answer_that_is_not_a_feed_fails(httpx_mock, body: str) -> None:
    httpx_mock.add_response(url=FEED, text=body)

    with pytest.raises(ScraperError):
        HomerunScraper("volkshotel").fetch()


def test_get_details_reads_the_job_page(httpx_mock) -> None:
    httpx_mock.add_response(url=FEED, text=_feed(_entry()))
    httpx_mock.add_response(url=JOB_PAGE, text=_posting())
    scraper = HomerunScraper("volkshotel", include_descriptions=False)
    (job,) = scraper.fetch()

    detail = scraper.get_details(job)

    assert job.description is None and job.country_iso is None
    assert detail.description == "Wij zoeken een Room Attendant."
    assert detail.locations == [
        JobLocation(label="Amsterdam", city="Amsterdam", region="Noord Holland", country_iso="NL"),
    ]
    # A job's region is its continent; the province stays on its place.
    assert (detail.country_iso, detail.region, detail.location) == ("NL", None, "Amsterdam")
    assert str(detail.company_website) == "http://www.volkshotel.nl/"
    assert detail.raw == {"postal_code": "1091 GR"}
    assert detail.posted_at == datetime(2026, 3, 17, tzinfo=UTC)
    assert detail.ats_id == job.ats_id
    request = httpx_mock.get_requests()[-1]
    assert request.headers["User-Agent"] == "Mozilla/5.0"


def test_get_details_reports_a_closed_job(httpx_mock) -> None:
    httpx_mock.add_response(url=FEED, text=_feed(_entry()))
    httpx_mock.add_response(
        url=JOB_PAGE, status_code=302,
        headers={"Location": "https://404.homerun.co/vacancies/volkshotel/room-attendant-volks"},
    )
    scraper = HomerunScraper("volkshotel")
    (job,) = scraper.fetch()

    with pytest.raises(PostingClosedError):
        scraper.get_details(job)
    assert len(httpx_mock.get_requests()) == 2


@pytest.mark.parametrize(
    ("country", "code"),
    [("Netherlands", "NL"), ({"@type": "Country", "name": "Netherlands"}, "NL"), ("nl", "NL"), ("UK", "GB")],
)
def test_get_details_reads_a_country_by_its_code_or_name(httpx_mock, country, code) -> None:
    httpx_mock.add_response(url=FEED, text=_feed(_entry()))
    address = {"@type": "PostalAddress", "addressLocality": "Amsterdam", "addressCountry": country}
    httpx_mock.add_response(url=JOB_PAGE, text=_posting(jobLocation={"@type": "Place", "address": address}))
    scraper = HomerunScraper("volkshotel")
    (job,) = scraper.fetch()

    detail = scraper.get_details(job)

    assert detail.country_iso == code
    assert detail.locations == [JobLocation(label="Amsterdam", city="Amsterdam", country_iso=code)]


def test_get_details_gives_no_single_country_for_places_in_several(httpx_mock) -> None:
    httpx_mock.add_response(url=FEED, text=_feed(_entry(location="Amsterdam, Netherlands")))
    places = [
        {"@type": "Place", "address": {"addressLocality": "Amsterdam", "addressCountry": "NL"}},
        {"@type": "Place", "address": {"addressLocality": "Antwerpen", "addressCountry": "BE"}},
    ]
    httpx_mock.add_response(url=JOB_PAGE, text=_posting(jobLocation=places))
    httpx_mock.add_response(url=JOB_PAGE, text=_posting(jobLocation=[places[0], {"@type": "Place", "address": {
        "addressLocality": "Atlantis", "addressCountry": "Atlantis",
    }}]))
    scraper = HomerunScraper("volkshotel")
    (job,) = scraper.fetch()

    # Two countries, then a known one and one that is not.
    assert scraper.get_details(job).country_iso is None
    assert scraper.get_details(job).country_iso is None
    assert job.country_iso == "NL"


def test_get_details_takes_the_pages_types_over_the_feeds(httpx_mock) -> None:
    httpx_mock.add_response(url=FEED, text=_feed(_entry()))
    httpx_mock.add_response(url=JOB_PAGE, text=_posting(employmentType=["FULL_TIME", "PART_TIME"]))
    httpx_mock.add_response(url=JOB_PAGE, text=_posting(employmentType="VOLUNTEER"))
    scraper = HomerunScraper("volkshotel")
    (job,) = scraper.fetch()

    assert scraper.get_details(job).employment_type is None
    # A type the page gives that names none of ours leaves the feed's.
    assert scraper.get_details(job).employment_type == "FULL_TIME"


def test_get_details_reads_the_job_id_whatever_the_order_of_its_tag(httpx_mock) -> None:
    httpx_mock.add_response(url=FEED, text=_feed(_entry()))
    page = _bare_page().replace(
        '<meta name="homerun:job_id" content="job_swrcC0uX0UwqS5a9k5OQ">',
        '<meta content="job_swrcC0uX0UwqS5a9k5OQ" data-x="1" name="homerun:job_id">',
    )
    httpx_mock.add_response(url=JOB_PAGE, text=page)
    scraper = HomerunScraper("volkshotel")
    (job,) = scraper.fetch()

    assert scraper.get_details(job).ats_id == job.ats_id


def test_get_details_keeps_the_feed_fields_when_the_page_has_an_empty_posting(httpx_mock) -> None:
    httpx_mock.add_response(url=FEED, text=_feed(_entry()))
    httpx_mock.add_response(url=JOB_PAGE, text=_bare_page())
    scraper = HomerunScraper("volkshotel")
    (job,) = scraper.fetch()

    detail = scraper.get_details(job)

    assert detail.model_dump(exclude={"fetched_at"}) == job.model_dump(exclude={"fetched_at"})


@pytest.mark.parametrize(
    ("status", "headers", "body"),
    [
        (302, {"Location": "https://jobs.volkshotel.nl/"}, ""),
        (302, {"Location": "https://404.homerun.co/working_at/volkshotel"}, ""),
        (500, {}, "Server error"),
        (200, {}, "<html><body>No posting</body></html>"),
        (200, {}, _posting(identifier={"value": "job_other"})),
        (200, {}, _posting(identifier=None)),
        (200, {}, _bare_page("job_other")),
        (200, {}, _bare_page().replace("homerun:job_id", "homerun:company_id")),
    ],
)
def test_get_details_refuses_an_answer_that_is_not_the_job(httpx_mock, status, headers, body) -> None:
    httpx_mock.add_response(url=FEED, text=_feed(_entry()))
    httpx_mock.add_response(url=JOB_PAGE, status_code=status, headers=headers, text=body)
    scraper = HomerunScraper("volkshotel")
    (job,) = scraper.fetch()

    with pytest.raises(DetailFetchError):
        scraper.get_details(job)


@pytest.mark.parametrize(
    "link",
    ["http://jobs.volkshotel.nl/a", "https://10.0.0.1/a", "https://8.8.8.8/a",
     "https://jobs.volkshotel.nl:8443/a", "https://localhost.localhost/a"],
)
def test_get_details_reads_only_https_pages_on_a_public_host_name(httpx_mock, link) -> None:
    httpx_mock.add_response(url=FEED, text=_feed(_entry(link=link)))
    scraper = HomerunScraper("volkshotel")
    (job,) = scraper.fetch()

    with pytest.raises(DetailFetchError):
        scraper.get_details(job)
    assert len(httpx_mock.get_requests()) == 1


def test_get_description_returns_the_feed_text_without_a_request(httpx_mock) -> None:
    httpx_mock.add_response(url=FEED, text=_feed(_entry()))
    scraper = HomerunScraper("volkshotel")
    (job,) = scraper.fetch()

    assert scraper.get_description(job) == "Wij zoeken een Room Attendant.\nSchoonmaak"
    assert len(httpx_mock.get_requests()) == 1


def test_get_description_fills_a_job_from_its_page(httpx_mock) -> None:
    httpx_mock.add_response(url=FEED, text=_feed(_entry()))
    httpx_mock.add_response(url=JOB_PAGE, text=_posting())
    scraper = HomerunScraper("volkshotel", include_descriptions=False)
    (job,) = scraper.fetch()

    assert scraper.get_description(job) == "Wij zoeken een Room Attendant."
    assert job.description is None
    assert job.country_iso == "NL"


def test_get_description_of_a_closed_job_is_none(httpx_mock) -> None:
    httpx_mock.add_response(url=FEED, text=_feed(_entry()))
    httpx_mock.add_response(
        url=JOB_PAGE, status_code=302,
        headers={"Location": "https://404.homerun.co/vacancies/volkshotel/room-attendant-volks"},
    )
    scraper = HomerunScraper("volkshotel", include_descriptions=False)
    (job,) = scraper.fetch()

    assert scraper.get_description(job) is None
