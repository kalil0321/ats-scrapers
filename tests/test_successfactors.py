"""Tests for the SAP SuccessFactors scraper.

The scraper fetches public RSS 2.0 and legacy Recruiting Management XML feeds.
These tests pin URL resolution, XML parsing, field extraction, and retry.
"""

from __future__ import annotations

import csv
import re
import tracemalloc
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from pytest_httpx import IteratorStream

from ats_scrapers.exceptions import CompanyNotFoundError, ScraperError
from ats_scrapers.models import ATSType
from ats_scrapers.scrapers import ScraperRegistry, SuccessFactorsScraper

# Retry pacing is zeroed suite-wide by the `_no_retry_delays` fixture in
# conftest.py — the shared fetch layer replaced per-scraper retry constants.

FEED_URL = "https://job.acme.com/sitemal.xml"
LEGACY_CAREER_URL = "https://career8.successfactors.com/career?company=amkor"
LEGACY_FEED_URL = (
    "https://career8.successfactors.com/career"
    "?company=amkor&career_ns=job_listing_summary&resultType=XML"
)
FIXTURES = Path(__file__).parent / "fixtures" / "successfactors_feeds"


def _rss(items: list[str], company: str = "Acme") -> str:
    return f"""<?xml version="1.0" encoding="UTF-8" ?>
<rss version="2.0" xmlns:g="http://base.google.com/ns/1.0">
<channel>
<title>{company}</title>
<description>Search jobs at {company}</description>
{''.join(items)}
</channel>
</rss>"""


def _item(
    *,
    title: str = "Project Manager (Dallas, TX, US)",
    link: str = "https://job.acme.com/job/dallas-tx/project-manager/86101/",
    pubdate: str = "Fri, 20 Mar 2026 09:30:04 +0100",
    description: str = "<![CDATA[<p>Manage things.</p>]]>",
    gid: str | None = "86101",
    expiration: str | None = None,
    employer: str | None = None,
) -> str:
    g_id = f"<g:id>{gid}</g:id>" if gid else ""
    g_employer = f"<g:employer>{employer}</g:employer>" if employer else ""
    g_expiration = (
        f"<g:expiration_date>{expiration}</g:expiration_date>"
        if expiration is not None
        else ""
    )
    return f"""<item>
<title>{title}</title>
<link>{link}</link>
<pubDate>{pubdate}</pubDate>
<description>{description}</description>
{g_id}
{g_expiration}
{g_employer}
</item>"""


def _legacy_feed(items: list[str]) -> str:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<Job-Listing>
{''.join(items)}
</Job-Listing>"""


def _legacy_item(
    *,
    title: str = "Account Manager",
    requisition_id: str = "29023",
    description: str = "<![CDATA[<p>Manage customer accounts.</p>]]>",
    filters: str = "",
    posted_date: str = "",
    location: str = "",
    department: str = "",
) -> str:
    return f"""<Job>
<JobTitle>{title}</JobTitle>
<Job-Description>{description}</Job-Description>
<ReqId>{requisition_id}</ReqId>
<Posted-Date>{posted_date}</Posted-Date>
<Location>{location}</Location>
<Department>{department}</Department>
{filters}
</Job>"""


# --- Registry ---------------------------------------------------------------


def test_registry_resolves_successfactors() -> None:
    assert ScraperRegistry.get(ATSType.SUCCESSFACTORS) is SuccessFactorsScraper


# --- URL resolution ---------------------------------------------------------


def test_full_host_accepted() -> None:
    s = SuccessFactorsScraper("job.acme.com")
    assert s._resolve_feed_url() == "https://job.acme.com/sitemal.xml"


def test_full_url_accepted() -> None:
    s = SuccessFactorsScraper("https://job.acme.com")
    assert s._resolve_feed_url() == "https://job.acme.com/sitemal.xml"


def test_bare_slug_assumes_job_dot_slug_dot_com() -> None:
    s = SuccessFactorsScraper("acme")
    assert s._resolve_feed_url() == "https://job.acme.com/sitemal.xml"


def test_legacy_url_resolves_xml_feed() -> None:
    scraper = SuccessFactorsScraper(LEGACY_CAREER_URL)
    assert scraper._resolve_feed_target() == (LEGACY_FEED_URL, "amkor")


def test_legacy_url_preserves_locale() -> None:
    scraper = SuccessFactorsScraper(
        f"{LEGACY_CAREER_URL}&rcm_site_locale=de_DE&career_ns=job_listing"
    )
    assert scraper._resolve_feed_target() == (
        f"{LEGACY_FEED_URL}&rcm_site_locale=de_DE",
        "amkor",
    )


def test_china_legacy_host_resolves_xml_feed() -> None:
    scraper = SuccessFactorsScraper(
        "https://career15.sapsf.cn/career?company=volkswag09"
    )
    assert scraper._resolve_feed_target() == (
        "https://career15.sapsf.cn/career"
        "?company=volkswag09&career_ns=job_listing_summary&resultType=XML",
        "volkswag09",
    )


def test_legacy_url_discards_userinfo_and_port() -> None:
    scraper = SuccessFactorsScraper(
        "https://ignored@career8.successfactors.com:8443/career?company=amkor"
    )
    assert scraper._resolve_feed_target() == (LEGACY_FEED_URL, "amkor")


def test_successfactors_catalog_urls_are_unique() -> None:
    catalog = Path("ats-companies/successfactors.csv")
    with catalog.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    urls = [row["url"].rstrip("/") for row in rows]
    assert len(urls) == len(set(urls))


def test_legacy_catalog_urls_use_production_hosts() -> None:
    catalog = Path("ats-companies/successfactors.csv")
    with catalog.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    legacy_rows = [
        row
        for row in rows
        if (urlparse(row["url"]).hostname or "").endswith(
            (
                ".successfactors.com",
                ".successfactors.eu",
                ".sapsf.com",
                ".sapsf.eu",
                ".sapsf.cn",
            )
        )
    ]
    assert legacy_rows
    for row in legacy_rows:
        parsed = urlparse(row["url"])
        assert parsed.scheme == "https"
        assert parsed.path == "/career"
        assert len(parse_qs(parsed.query).get("company", [])) == 1
        assert not any(
            marker in (parsed.hostname or "")
            for marker in ("preview", "salesdemo", "stage")
        )


# --- Happy path -------------------------------------------------------------


def test_parses_basic_rss(httpx_mock) -> None:
    httpx_mock.add_response(url=FEED_URL, text=_rss([_item()]))
    jobs = SuccessFactorsScraper("job.acme.com").fetch()
    assert len(jobs) == 1
    job = jobs[0]
    assert job.ats_id == "86101"
    assert job.title == "Project Manager"  # location stripped from parens
    assert job.location == "Dallas, TX, US"
    # A title's parens are no country field.
    assert job.country_iso is None
    assert job.company == "Acme"  # from channel/title
    assert job.ats_type is ATSType.SUCCESSFACTORS
    assert str(job.url).startswith("https://job.acme.com")
    assert job.posted_at is not None and job.posted_at.year == 2026


def test_employer_tag_names_the_company(httpx_mock) -> None:
    httpx_mock.add_response(url=FEED_URL, text=_rss([_item(employer="Acme Robotics GmbH")]))
    jobs = SuccessFactorsScraper("job.acme.com", company_name="Acme careers").fetch()
    assert [j.company for j in jobs] == ["Acme Robotics GmbH"]


ALBERTA_FEED = "https://jobpostings.alberta.ca/sitemal.xml"
ALBERTA_JOB = "https://jobpostings.alberta.ca/job/Edmonton-Intake-Officer/608728417/"


def test_site_whose_employer_tag_names_its_vendor_keeps_the_listed_name(httpx_mock) -> None:
    feed = _rss([_item(link=ALBERTA_JOB, employer="Accenture Inc.")], company="")
    httpx_mock.add_response(url=ALBERTA_FEED, text=feed)
    jobs = SuccessFactorsScraper(
        "https://jobpostings.alberta.ca", company_name="Government of Alberta"
    ).fetch()
    assert [j.company for j in jobs] == ["Government of Alberta"]


BUSCH_FEED = "https://jobs.buschvacuum.com/sitemal.xml"
BUSCH_JOB = "https://jobs.buschvacuum.com/job/Asslar-Servicetechniker-%28mwd%29/1374000000/"


def test_group_site_whose_employer_tag_names_one_subsidiary_keeps_the_listed_name(
    httpx_mock,
) -> None:
    # Every job on Busch Group's site, Pfeiffer Vacuum's included, carries this tag.
    feed = _rss([_item(link=BUSCH_JOB, employer="Busch Dienste GmbH")], company="")
    httpx_mock.add_response(url=BUSCH_FEED, text=feed)
    jobs = SuccessFactorsScraper("https://jobs.buschvacuum.com", company_name="Busch Group").fetch()
    assert [j.company for j in jobs] == ["Busch Group"]


@pytest.mark.parametrize("listed", [None, "", "  "])
def test_site_whose_employer_tag_names_its_vendor_falls_back_to_the_channel(
    httpx_mock, listed
) -> None:
    feed = _rss([_item(link=ALBERTA_JOB, employer="Accenture Inc.")], company="Alberta jobs")
    httpx_mock.add_response(url=ALBERTA_FEED, text=feed)
    jobs = SuccessFactorsScraper("jobpostings.alberta.ca", company_name=listed).fetch()
    assert [j.company for j in jobs] == ["Alberta jobs"]


def test_expiration_date_present_date_only(httpx_mock) -> None:
    """g:expiration_date shipped as YYYY-MM-DD maps to application_deadline."""
    httpx_mock.add_response(url=FEED_URL, text=_rss([_item(expiration="2026-09-14")]))
    job = SuccessFactorsScraper("job.acme.com").fetch()[0]
    assert job.application_deadline is not None
    assert job.application_deadline.isoformat() == "2026-09-14T00:00:00"


def test_expiration_date_absent_is_none(httpx_mock) -> None:
    """No g:expiration_date -> application_deadline is None (never fabricated)."""
    httpx_mock.add_response(url=FEED_URL, text=_rss([_item()]))
    job = SuccessFactorsScraper("job.acme.com").fetch()[0]
    assert job.application_deadline is None


def test_expiration_date_invalid_is_none(httpx_mock) -> None:
    """Malformed g:expiration_date degrades gracefully to None."""
    httpx_mock.add_response(url=FEED_URL, text=_rss([_item(expiration="not-a-date")]))
    job = SuccessFactorsScraper("job.acme.com").fetch()[0]
    assert job.application_deadline is None


def test_expiration_date_iso_with_z(httpx_mock) -> None:
    """Full ISO 8601 with trailing Z is parsed as UTC-aware."""
    httpx_mock.add_response(
        url=FEED_URL, text=_rss([_item(expiration="2026-09-14T23:59:59Z")]),
    )
    job = SuccessFactorsScraper("job.acme.com").fetch()[0]
    assert job.application_deadline is not None
    assert job.application_deadline.isoformat() == "2026-09-14T23:59:59+00:00"


def test_posted_at_not_used_as_deadline(httpx_mock) -> None:
    """A real pubDate populates posted_at but NOT application_deadline."""
    httpx_mock.add_response(
        url=FEED_URL, text=_rss([_item(expiration=None)]),
    )
    job = SuccessFactorsScraper("job.acme.com").fetch()[0]
    assert job.posted_at is not None and job.posted_at.year == 2026
    assert job.application_deadline is None


def test_dedupes_by_ats_id(httpx_mock) -> None:
    httpx_mock.add_response(url=FEED_URL, text=_rss([
        _item(gid="X", link="https://job.acme.com/x"),
        _item(gid="X", link="https://job.acme.com/x-dup"),
    ]))
    jobs = SuccessFactorsScraper("job.acme.com").fetch()
    assert len(jobs) == 1


def test_uses_url_tail_when_gid_missing(httpx_mock) -> None:
    """Some tenants don't emit the Google namespace; fall back to URL tail."""
    httpx_mock.add_response(url=FEED_URL, text=_rss([
        _item(gid=None, link="https://job.acme.com/job/abc/123"),
    ]))
    jobs = SuccessFactorsScraper("job.acme.com").fetch()
    assert jobs[0].ats_id == "123"


def test_skips_item_without_link(httpx_mock) -> None:
    httpx_mock.add_response(url=FEED_URL, text=_rss(["""<item>
<title>No link</title>
<link></link>
</item>"""]))
    assert SuccessFactorsScraper("job.acme.com").fetch() == []


def test_parses_legacy_xml_feed(httpx_mock) -> None:
    httpx_mock.add_response(
        url=LEGACY_FEED_URL,
        text=_legacy_feed([
            _legacy_item(
                title="R&amp;D Manager",
                posted_date="07/26/2026",
                description=(
                    "<![CDATA[<p>Manage [[id]] in [[filter2]] "
                    "for [[missing]].</p>]]>"
                ),
                filters="<filter2>Paris</filter2>",
                location="Paris, France",
                department="Sales",
            )
        ]),
    )
    jobs = SuccessFactorsScraper(
        LEGACY_CAREER_URL,
        company_name="Amkor Technology",
    ).fetch()
    assert len(jobs) == 1
    job = jobs[0]
    assert job.ats_id == "amkor:29023"
    assert job.requisition_id == "29023"
    assert job.title == "R&D Manager"
    assert job.company == "Amkor Technology"
    assert job.description == "Manage 29023 in Paris for ."
    assert job.location == "Paris, France"
    assert job.department == "Sales"
    assert job.posted_at is not None
    assert job.posted_at.isoformat() == "2026-07-26T00:00:00+00:00"
    assert str(job.url) == (
        "https://career8.successfactors.com/sfcareer/jobreqcareer"
        "?jobId=29023&company=amkor"
    )


INTRODUCTION = "a company that has much to say of itself before it comes to the job, " * 10
LEGACY_JOB_URL = "https://career8.successfactors.com/sfcareer/jobreqcareer?jobId={}&company=amkor"


def test_a_legacy_feed_without_places_takes_them_from_the_site_of_its_job_pages(httpx_mock) -> None:
    def text(name: str) -> str:
        return f"<![CDATA[<p>Text of {name}.</p>]]>"

    httpx_mock.add_response(url=LEGACY_FEED_URL, text=_legacy_feed([
        _legacy_item(title="Buyer", requisition_id="1", description=text("buyer")),
        _legacy_item(title="Analyst", requisition_id="2", description=text("analyst")),
        _legacy_item(title="Developer", requisition_id="3", description=text("developer")),
        _legacy_item(title="Lawyer", requisition_id="4", description=text("lawyer")),
        _legacy_item(title="Clerk", requisition_id="5", description=text("clerk")),
        _legacy_item(title="Clerk", requisition_id="6", description=text("another clerk")),
        _legacy_item(title="Driver", requisition_id="7", description=text("driver")),
        _legacy_item(title="Cook", requisition_id="10", description=text("cook"), location="Lima, PE"),
        _legacy_item(title="Cook", requisition_id="11", description=text("another cook")),
        _legacy_item(title="C++ Developer", requisition_id="12", description=text("C++")),
        _legacy_item(title="Tester", requisition_id="8", description=text(INTRODUCTION + "phones")),
        _legacy_item(title="Tester", requisition_id="9", description=text(INTRODUCTION + "cars")),
    ]))
    httpx_mock.add_response(
        url=LEGACY_JOB_URL.format(1), status_code=302,
        headers={"Location": "https://jobs.amkor.com/job-invite/1/?locale=en_US"},
    )
    postings = [
        ("Buyer", "buyer", "Porto, PT"),
        ("Analyst", "analyst", "Pune, MH, IN"), ("Analyst", "analyst", "Chennai, TN, IN"),
        ("Developer", "developer", "Pune, MH, IN"), ("Developer", "developer", "Dallas, TX, US"),
        ("Lawyer", "lawyer, as the site words it", "Seoul, KR"),
        ("Clerk", "a third clerk", "Tianjin, CN"),
        ("Cook", "cook", "Lima, PE"), ("C# Developer", "C#", "Rome, IT"),
        ("Tester", INTRODUCTION + "phones", "Oslo, NO"),
    ]
    httpx_mock.add_response(url="https://jobs.amkor.com/sitemal.xml", text=_rss([
        f"""<item><title>{title}</title><link>https://jobs.amkor.com/job/x/{n}/</link>
        <description>{text(body)}</description><g:id>{n}</g:id><g:location>{place}</g:location></item>"""
        for n, (title, body, place) in enumerate(postings)
    ]))
    jobs = SuccessFactorsScraper(LEGACY_CAREER_URL).fetch()
    assert [(job.title, job.location, job.country_iso) for job in jobs] == [
        ("Buyer", "Porto, PT", "PT"),
        ("Analyst", None, "IN"),  # Two places in one country.
        ("Developer", None, None),
        ("Lawyer", "Seoul, KR", "KR"),
        ("Clerk", None, None), ("Clerk", None, None),
        ("Driver", None, None),
        ("Cook", "Lima, PE", None), ("Cook", None, None), ("C++ Developer", None, None),
        ("Tester", "Oslo, NO", "NO"), ("Tester", None, None),
    ]
    assert jobs[0].ats_id == "amkor:1"


@pytest.fixture
def no_site(httpx_mock) -> None:
    """The employer has no recruiting-marketing site: job pages answer themselves."""
    httpx_mock.add_response(url=re.compile(r".*/jobreqcareer\?"), text="<html></html>")


@pytest.mark.parametrize("answer", [
    {"status_code": 200, "text": "<html></html>"},
    {"status_code": 302, "headers": {"Location": "https://jobs.amkor.com/errorpage/"}},
    {"status_code": 404},
])
def test_a_legacy_feed_without_places_or_a_site_is_kept_as_it_is(httpx_mock, answer) -> None:
    httpx_mock.add_response(url=LEGACY_FEED_URL, text=_legacy_feed([_legacy_item()]))
    httpx_mock.add_response(url=LEGACY_JOB_URL.format(29023), **answer)
    [job] = SuccessFactorsScraper(LEGACY_CAREER_URL).fetch()
    assert (job.location, job.country_iso) == (None, None)


def test_a_site_that_cannot_be_read_leaves_the_legacy_jobs(httpx_mock) -> None:
    httpx_mock.add_response(url=LEGACY_FEED_URL, text=_legacy_feed([_legacy_item()]))
    httpx_mock.add_response(
        url=LEGACY_JOB_URL.format(29023), status_code=302,
        headers={"Location": "https://jobs.amkor.com/job-invite/29023/"},
    )
    httpx_mock.add_response(
        url="https://jobs.amkor.com/sitemal.xml", status_code=302,
        headers={"Location": "https://www.amkor.com/careers"},
    )
    [job] = SuccessFactorsScraper(LEGACY_CAREER_URL).fetch()
    assert job.location is None


def test_parses_legacy_labeled_location_and_template_value(httpx_mock) -> None:
    httpx_mock.add_response(
        url=LEGACY_FEED_URL,
        text=_legacy_feed([
            _legacy_item(
                description="Work in [[filter2]].",
                filters="""<filter2>
<label>Posting Country</label>
<value>United Arab Emirates</value>
</filter2>
<mfield3>
<label>State/Province</label>
<value>Abu Dhabi</value>
</mfield3>""",
            )
        ]),
    )
    job = SuccessFactorsScraper(LEGACY_CAREER_URL).fetch()[0]
    assert job.location == "Abu Dhabi, United Arab Emirates"
    assert job.country_iso == "AE"
    assert job.description == "Work in United Arab Emirates."


def test_prefers_specific_legacy_work_location(httpx_mock) -> None:
    httpx_mock.add_response(
        url=LEGACY_FEED_URL,
        text=_legacy_feed([
            _legacy_item(
                filters="""<filter2>
<label>Posting Country</label>
<value>United States</value>
</filter2>
<filter8>
<label>Work Location</label>
<value>US-Lake Oswego</value>
</filter8>""",
            )
        ]),
    )
    job = SuccessFactorsScraper(LEGACY_CAREER_URL).fetch()[0]
    assert job.location == "US-Lake Oswego"
    assert job.country_iso == "US"


def test_legacy_title_location_is_a_fallback(httpx_mock) -> None:
    httpx_mock.add_response(
        url=LEGACY_FEED_URL,
        text=_legacy_feed([
            _legacy_item(
                title="Account Manager (Dallas, TX, US)",
                location="N/A",
            )
        ]),
    )
    job = SuccessFactorsScraper(LEGACY_CAREER_URL).fetch()[0]
    assert job.title == "Account Manager"
    assert job.location == "Dallas, TX, US"
    assert job.country_iso == "US"


@pytest.mark.parametrize(
    "title",
    [
        "Manager (IT Security)",
        "Director (HR Operations)",
        "Lead (Sales, Enterprise)",
    ],
)
@pytest.mark.usefixtures("no_site")
def test_legacy_title_preserves_non_location_suffixes(
    httpx_mock,
    title: str,
) -> None:
    httpx_mock.add_response(
        url=LEGACY_FEED_URL,
        text=_legacy_feed([_legacy_item(title=title)]),
    )
    job = SuccessFactorsScraper(LEGACY_CAREER_URL).fetch()[0]
    assert job.title == title
    assert job.location is None


def test_legacy_location_ignores_not_applicable_component(httpx_mock) -> None:
    httpx_mock.add_response(
        url=LEGACY_FEED_URL,
        text=_legacy_feed([
            _legacy_item(
                filters="""<filter2>
<label>Posting Country</label>
<value>Poland</value>
</filter2>
<filter8>
<label>Location</label>
<value>Other/Not Applicable</value>
</filter8>""",
            )
        ]),
    )
    job = SuccessFactorsScraper(LEGACY_CAREER_URL).fetch()[0]
    assert job.location == "Poland"
    assert job.country_iso == "PL"


def test_legacy_location_prefers_composite_value(httpx_mock) -> None:
    httpx_mock.add_response(
        url=LEGACY_FEED_URL,
        text=_legacy_feed([
            _legacy_item(
                filters="""<filter2>
<label>Country</label>
<value>France</value>
</filter2>
<filter3>
<label>City</label>
<value>Paris</value>
</filter3>
<filter8>
<label>Location</label>
<value>Paris, France</value>
</filter8>""",
            )
        ]),
    )
    job = SuccessFactorsScraper(LEGACY_CAREER_URL).fetch()[0]
    assert job.location == "Paris, France"


def test_legacy_country_is_the_first_one_listed(httpx_mock) -> None:
    """Trimmed postings of Ericsson, Atlas Copco, Boehringer Ingelheim and
    Terma (Dec 2026)."""
    httpx_mock.add_response(
        url=LEGACY_FEED_URL, text=(FIXTURES / "legacy_places.xml").read_text()
    )
    jobs = SuccessFactorsScraper(LEGACY_CAREER_URL).fetch()
    assert {job.requisition_id: (job.location, job.country_iso) for job in jobs} == {
        "793975": ("Jorvas, Kirkkonummi|Stockholm, Finland|Sweden", "FI"),
        "175643": ("Denmark|Sweden|UK - United Kingdom", "DK"),
        "178250": ("UK - United Kingdom", "GB"),
        "39709": ("United Kingdom|Ireland", "GB"),
        "1562": ("Lystrup, Denmark", "DK"),
    }


def test_legacy_country_field_may_hold_a_code(httpx_mock) -> None:
    httpx_mock.add_response(
        url=LEGACY_FEED_URL,
        text=_legacy_feed([
            _legacy_item(
                filters="""<filter2>
<label>Country</label>
<value>DE</value>
</filter2>
<filter3>
<label>City</label>
<value>Munich</value>
</filter3>""",
            )
        ]),
    )
    job = SuccessFactorsScraper(LEGACY_CAREER_URL).fetch()[0]
    assert job.location == "Munich, DE"
    assert job.country_iso == "DE"


@pytest.mark.usefixtures("no_site")
def test_legacy_department_skips_placeholder_for_division(httpx_mock) -> None:
    httpx_mock.add_response(
        url=LEGACY_FEED_URL,
        text=_legacy_feed([
            _legacy_item(
                department="Not Applicable",
                filters="<Division>Engineering</Division>",
            )
        ]),
    )
    job = SuccessFactorsScraper(LEGACY_CAREER_URL).fetch()[0]
    assert job.department == "Engineering"


@pytest.mark.usefixtures("no_site")
def test_legacy_feed_uses_company_id_as_fallback_name(httpx_mock) -> None:
    httpx_mock.add_response(
        url=LEGACY_FEED_URL,
        text=_legacy_feed([_legacy_item()]),
    )
    jobs = SuccessFactorsScraper(LEGACY_CAREER_URL).fetch()
    assert jobs[0].company == "amkor"


@pytest.mark.usefixtures("no_site")
def test_legacy_feed_dedupes_and_skips_incomplete_jobs(httpx_mock) -> None:
    httpx_mock.add_response(
        url=LEGACY_FEED_URL,
        text=_legacy_feed([
            _legacy_item(),
            _legacy_item(title="Duplicate"),
            "<Job><JobTitle>No requisition</JobTitle></Job>",
            "<Job><ReqId>123</ReqId></Job>",
        ]),
    )
    jobs = SuccessFactorsScraper(LEGACY_CAREER_URL).fetch()
    assert [job.title for job in jobs] == ["Account Manager"]


@pytest.mark.usefixtures("no_site")
def test_legacy_feed_can_omit_descriptions(httpx_mock) -> None:
    httpx_mock.add_response(
        url=LEGACY_FEED_URL,
        text=_legacy_feed([_legacy_item()]),
    )
    jobs = SuccessFactorsScraper(
        LEGACY_CAREER_URL,
        include_descriptions=False,
    ).fetch()
    assert jobs[0].description is None


@pytest.mark.usefixtures("no_site")
def test_legacy_feed_ignores_invalid_posted_date(httpx_mock) -> None:
    httpx_mock.add_response(
        url=LEGACY_FEED_URL,
        text=_legacy_feed([_legacy_item(posted_date="not-a-date")]),
    )
    jobs = SuccessFactorsScraper(LEGACY_CAREER_URL).fetch()
    assert jobs[0].posted_at is None


@pytest.mark.usefixtures("no_site")
def test_legacy_feed_infers_day_first_dates(httpx_mock) -> None:
    httpx_mock.add_response(
        url=LEGACY_FEED_URL,
        text=_legacy_feed([
            _legacy_item(
                requisition_id="day-first-signal",
                posted_date="27/07/2026",
            ),
            _legacy_item(
                requisition_id="ambiguous",
                posted_date="08/07/2026",
            ),
        ]),
    )
    jobs = SuccessFactorsScraper(LEGACY_CAREER_URL).fetch()
    assert [job.posted_at.isoformat() for job in jobs if job.posted_at] == [
        "2026-07-27T00:00:00+00:00",
        "2026-07-08T00:00:00+00:00",
    ]


@pytest.mark.usefixtures("no_site")
def test_legacy_feed_keeps_month_first_dates(httpx_mock) -> None:
    httpx_mock.add_response(
        url=LEGACY_FEED_URL,
        text=_legacy_feed([
            _legacy_item(
                requisition_id="month-first-signal",
                posted_date="07/27/2026",
            ),
            _legacy_item(
                requisition_id="ambiguous",
                posted_date="07/08/2026",
            ),
        ]),
    )
    jobs = SuccessFactorsScraper(LEGACY_CAREER_URL).fetch()
    assert [job.posted_at.isoformat() for job in jobs if job.posted_at] == [
        "2026-07-27T00:00:00+00:00",
        "2026-07-08T00:00:00+00:00",
    ]


@pytest.mark.usefixtures("no_site")
def test_legacy_feed_removes_invalid_empty_name_elements(httpx_mock) -> None:
    httpx_mock.add_response(
        url=LEGACY_FEED_URL,
        text=_legacy_feed([
            _legacy_item().replace("</Job>", "<>250</></Job>")
        ]),
    )
    jobs = SuccessFactorsScraper(LEGACY_CAREER_URL).fetch()
    assert [job.ats_id for job in jobs] == ["amkor:29023"]


# --- Title / location extraction --------------------------------------------


def test_feed_country_comes_from_the_feed_place(httpx_mock) -> None:
    """Trimmed postings of Swiss Re, BIC and Metallus (Dec 2026)."""
    httpx_mock.add_response(url=FEED_URL, text=(FIXTURES / "feed_places.xml").read_text())
    jobs = SuccessFactorsScraper("job.acme.com").fetch()
    assert {job.ats_id: (job.location, job.country_iso) for job in jobs} == {
        "1463300833": ("Zurich, Zurich, CH", "CH"),
        "1378077655": ("Mexico City, MX, CP 53390", "MX"),
        "1380120255": ("Remote, OR, US 97458", "US"),
        "1380257555": ("FR", "FR"),
        "1427667200": ("Canton, OH, Canton Corporate Offices (USA_CAN GN OFC), 44706", None),
    }


@pytest.mark.parametrize(("place", "country"), [
    ("Zurich, Zurich, CH", "CH"),
    ("Bratislava, SK", "SK"),
    ("Clichy, FR, 92611", "FR"),
    ("Mexico City, MX, CP 53390", "MX"),
    ("Remote, OR, US 97458", "US"),
    ("Canton, OH, United States, 44706", "US"),
    ("Berlin, Berlin, DE", "DE"),
    # A lone code is a country, even one a US state shares.
    ("DE", "DE"),
    ("CA", "CA"),
    ("IN", "IN"),
    ("TN", "TN"),
    # A postcode never names the country.
    ("Amsterdam, NH, NL, 1012 CH", "NL"),
    # US states that share a code or a name with a country.
    ("Indianapolis, IN", None),
    ("Indianapolis, IN 46204", None),
    ("Atlanta, GA", None),
    ("Denver, CO", None),
    ("Atlanta, Georgia", None),
])
def test_feed_place_country(place: str, country: str | None) -> None:
    from ats_scrapers.scrapers.successfactors import _site_country

    assert _site_country(place) == country


def test_keeps_title_intact_when_parens_arent_a_location(httpx_mock) -> None:
    """``(Remote)`` is not a location format we recognize — leave the title
    alone rather than misinterpret it."""
    httpx_mock.add_response(url=FEED_URL, text=_rss([
        _item(title="Senior Engineer (Remote)"),
    ]))
    jobs = SuccessFactorsScraper("job.acme.com").fetch()
    # Title stays whole; location is None
    assert jobs[0].title == "Senior Engineer (Remote)"
    assert jobs[0].location is None


def test_extracts_two_letter_state_location(httpx_mock) -> None:
    httpx_mock.add_response(url=FEED_URL, text=_rss([
        _item(title="Sales Rep (NY)"),
    ]))
    jobs = SuccessFactorsScraper("job.acme.com").fetch()
    assert jobs[0].title == "Sales Rep"
    assert jobs[0].location == "NY"


# --- Description ------------------------------------------------------------


def test_description_strips_tags_and_decodes_entities(httpx_mock) -> None:
    desc = "&lt;p&gt;Senior &amp; Lead role&lt;/p&gt;"
    httpx_mock.add_response(url=FEED_URL, text=_rss([_item(description=desc)]))
    jobs = SuccessFactorsScraper("job.acme.com").fetch()
    assert jobs[0].description == "Senior & Lead role"


def test_description_truncated_to_10kb(httpx_mock) -> None:
    huge_desc = "&lt;p&gt;" + "Lorem. " * 3000 + "&lt;/p&gt;"
    httpx_mock.add_response(url=FEED_URL, text=_rss([_item(description=huge_desc)]))
    jobs = SuccessFactorsScraper("job.acme.com").fetch()
    assert jobs[0].description is not None
    assert len(jobs[0].description) <= 25_000



def test_feed_is_parsed_without_holding_it_whole(httpx_mock) -> None:
    """A large employer's feed runs to hundreds of MB: neither the body nor
    the parsed tree may sit in memory whole."""
    body = "<p>" + "Responsibilities and requirements. " * 400 + "</p>"
    item = _item(gid="1", description=f"<![CDATA[{body}]]>")
    chunks = [_rss([]).split("</channel>")[0].encode()]
    chunks += [item.encode()] * 800
    chunks.append(b"</channel></rss>")
    feed_size = sum(map(len, chunks))
    httpx_mock.add_response(url=FEED_URL, stream=IteratorStream(chunks))
    tracemalloc.start()
    try:
        jobs = SuccessFactorsScraper("job.acme.com").fetch()
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert len(jobs) == 1
    assert feed_size > 10_000_000
    assert peak < feed_size / 10


def test_channel_title_after_the_items_still_names_the_company(httpx_mock) -> None:
    feed = _rss([_item()]).replace("<title>Acme</title>", "")
    feed = feed.replace("</channel>", "<title>Acme</title></channel>")
    httpx_mock.add_response(url=FEED_URL, text=feed)
    job, = SuccessFactorsScraper("job.acme.com").fetch()
    assert job.company == "Acme"


def test_channel_title_after_the_items_leaves_an_employer_alone(httpx_mock) -> None:
    item = _item().replace("</item>", "<g:employer>Acme Robotics</g:employer></item>")
    feed = _rss([item], company="Acme Group").replace("<title>Acme Group</title>", "")
    feed = feed.replace("</channel>", "<title>Acme Group</title></channel>")
    httpx_mock.add_response(url=FEED_URL, text=feed)
    job, = SuccessFactorsScraper("acme").fetch()
    assert job.company == "Acme Robotics"


@pytest.mark.parametrize("tag", ["lidlstiftup2", "novonord", "jobs.citeo"])
def test_employer_tag_holding_the_account_id_gives_the_listed_name(httpx_mock, tag) -> None:
    httpx_mock.add_response(url=FEED_URL, text=_rss([_item(employer=tag)], company="Jobs at Acme"))
    jobs = SuccessFactorsScraper("job.acme.com", company_name="Acme").fetch()
    assert [j.company for j in jobs] == ["Acme"]


def test_employer_tag_holding_the_account_id_falls_back_to_the_channel(httpx_mock) -> None:
    item = _item().replace("</item>", "<g:employer>acmeprod1</g:employer></item>")
    feed = _rss([item], company="Acme Group").replace("<title>Acme Group</title>", "")
    feed = feed.replace("</channel>", "<title>Acme Group</title></channel>")
    httpx_mock.add_response(url=FEED_URL, text=feed)
    job, = SuccessFactorsScraper("acme").fetch()
    assert job.company == "Acme Group"


def test_truncated_feed_raises_clean_error(httpx_mock) -> None:
    httpx_mock.add_response(url=FEED_URL, text=_rss([_item()])[:-40])
    with pytest.raises(ScraperError, match="malformed XML"):
        SuccessFactorsScraper("job.acme.com").fetch()


# --- Error handling ---------------------------------------------------------


def test_raises_company_not_found_on_404(httpx_mock) -> None:
    httpx_mock.add_response(url=FEED_URL, status_code=404)
    with pytest.raises(CompanyNotFoundError):
        SuccessFactorsScraper("job.acme.com").fetch()


def test_5xx_retries(httpx_mock) -> None:
    httpx_mock.add_response(url=FEED_URL, status_code=503)
    httpx_mock.add_response(url=FEED_URL, text=_rss([_item()]))
    jobs = SuccessFactorsScraper("job.acme.com").fetch()
    assert len(jobs) == 1


def test_5xx_exhausts_retries(monkeypatch, httpx_mock) -> None:
    import ats_scrapers.fetch
    monkeypatch.setattr(ats_scrapers.fetch, "DEFAULT_RETRIES", 2)
    httpx_mock.add_response(url=FEED_URL, status_code=502, is_reusable=True)
    with pytest.raises(ScraperError, match="502"):
        SuccessFactorsScraper("job.acme.com").fetch()


def test_malformed_xml_raises_clean_error(httpx_mock) -> None:
    httpx_mock.add_response(url=FEED_URL, text="not <xml>")
    with pytest.raises(ScraperError, match="malformed XML"):
        SuccessFactorsScraper("job.acme.com").fetch()


def test_html_response_treated_as_non_rss(httpx_mock) -> None:
    """A CDN error page that's valid XML but not RSS — surface a clean
    error rather than return an empty list silently."""
    httpx_mock.add_response(url=FEED_URL, text="<html><body>nope</body></html>")
    with pytest.raises(ScraperError, match="non-RSS"):
        SuccessFactorsScraper("job.acme.com").fetch()


def test_non_job_listing_legacy_xml_raises_clean_error(httpx_mock) -> None:
    httpx_mock.add_response(url=LEGACY_FEED_URL, text="<rss></rss>")
    with pytest.raises(ScraperError, match="non-job-listing"):
        SuccessFactorsScraper(LEGACY_CAREER_URL).fetch()


# --- Retired sites ----------------------------------------------------------


def test_follows_redirect_to_another_feed(httpx_mock) -> None:
    httpx_mock.add_response(
        url=FEED_URL,
        status_code=301,
        headers={"Location": "https://careers.acme.com/sitemal.xml"},
    )
    httpx_mock.add_response(
        url="https://careers.acme.com/sitemal.xml", text=_rss([_item()])
    )
    jobs = SuccessFactorsScraper("job.acme.com").fetch()
    assert [job.ats_id for job in jobs] == ["86101"]


@pytest.mark.parametrize(
    "location",
    [
        "/deactivated-site/",
        "https://acme.wd5.myworkdayjobs.com/acme",
        "https://www.acme.com/careers/",
    ],
)
def test_redirect_away_from_the_feed_is_not_found(httpx_mock, location) -> None:
    httpx_mock.add_response(
        url=FEED_URL, status_code=302, headers={"Location": location}
    )
    with pytest.raises(CompanyNotFoundError, match="redirects"):
        SuccessFactorsScraper("job.acme.com").fetch()


def test_gone_status_is_not_found(httpx_mock) -> None:
    httpx_mock.add_response(url=FEED_URL, status_code=410)
    with pytest.raises(CompanyNotFoundError, match="deactivated"):
        SuccessFactorsScraper("job.acme.com").fetch()


def test_unresolvable_host_is_not_found(httpx_mock) -> None:
    import socket

    import httpx

    try:
        raise httpx.ConnectError("connect failed") from socket.gaierror(
            socket.EAI_NONAME, "Name or service not known"
        )
    except httpx.ConnectError as exc:
        httpx_mock.add_exception(exc, url=FEED_URL, is_reusable=True)
    with pytest.raises(CompanyNotFoundError, match="does not resolve"):
        SuccessFactorsScraper("job.acme.com").fetch()


CUSTOM_FEED_URL = "https://careers.acme.com/sitemal.xml"
SAP_FEED_URL = "https://rmk12.jobs2web.com/sitemal.xml"


def _certificate_failure(verify_code: int):
    import ssl

    import httpx

    error = ssl.SSLCertVerificationError(1, "certificate verify failed")
    error.verify_code = verify_code
    try:
        raise httpx.ConnectError("certificate verify failed") from error
    except httpx.ConnectError as exc:
        return exc


@pytest.fixture
def sap_alias(monkeypatch):
    """careers.acme.com is a DNS alias of SAP's rmk12.jobs2web.com."""
    from ats_scrapers.scrapers import successfactors

    names = {"careers.acme.com": "rmk12.jobs2web.com"}

    async def canonical_name(host: str) -> str | None:
        return names.get(host)

    monkeypatch.setattr(successfactors, "_canonical_name", canonical_name)
    return names


@pytest.mark.parametrize("verify_code", [10, 62])
def test_lapsed_certificate_reads_the_feed_from_sap(
    httpx_mock, sap_alias, verify_code
) -> None:
    httpx_mock.add_exception(
        _certificate_failure(verify_code), url=CUSTOM_FEED_URL, is_reusable=True
    )
    httpx_mock.add_response(
        url=SAP_FEED_URL,
        match_headers={"Host": "careers.acme.com"},
        text=_rss([_item()]),
    )
    jobs = SuccessFactorsScraper("careers.acme.com").fetch()
    assert [job.ats_id for job in jobs] == ["86101"]


def test_redirect_on_a_lapsed_domain_goes_through_sap(httpx_mock, sap_alias) -> None:
    httpx_mock.add_exception(
        _certificate_failure(10), url=CUSTOM_FEED_URL, is_reusable=True
    )
    httpx_mock.add_response(
        url=SAP_FEED_URL,
        match_headers={"Host": "careers.acme.com"},
        status_code=301,
        headers={"Location": "/en/sitemal.xml"},
    )
    httpx_mock.add_response(
        url="https://rmk12.jobs2web.com/en/sitemal.xml",
        match_headers={"Host": "careers.acme.com"},
        text=_rss([_item()]),
    )
    assert len(SuccessFactorsScraper("careers.acme.com").fetch()) == 1
    # Only the first request tries the domain itself.
    custom = [r for r in httpx_mock.get_requests() if r.url.host == "careers.acme.com"]
    assert len(custom) == 3


def test_lapsed_certificate_after_a_redirect_to_another_domain(
    httpx_mock, sap_alias
) -> None:
    httpx_mock.add_response(
        url=FEED_URL,
        status_code=301,
        headers={"Location": CUSTOM_FEED_URL},
    )
    httpx_mock.add_exception(
        _certificate_failure(10), url=CUSTOM_FEED_URL, is_reusable=True
    )
    httpx_mock.add_response(
        url=SAP_FEED_URL,
        match_headers={"Host": "careers.acme.com"},
        text=_rss([_item()]),
    )
    jobs = SuccessFactorsScraper("job.acme.com").fetch()
    assert [job.ats_id for job in jobs] == ["86101"]


def test_lapsed_certificate_on_a_deactivated_site_is_not_found(
    httpx_mock, sap_alias
) -> None:
    httpx_mock.add_exception(
        _certificate_failure(10), url=CUSTOM_FEED_URL, is_reusable=True
    )
    httpx_mock.add_response(
        url=SAP_FEED_URL,
        status_code=302,
        headers={"Location": "https://rmk12.jobs2web.com/deactivated-site/"},
    )
    with pytest.raises(CompanyNotFoundError, match="redirects"):
        SuccessFactorsScraper("careers.acme.com").fetch()


def test_lapsed_certificate_off_sap_still_fails(httpx_mock, sap_alias) -> None:
    from ats_scrapers.fetch import RetryExhaustedError

    sap_alias["careers.acme.com"] = "careers.acme.com"
    httpx_mock.add_exception(
        _certificate_failure(10), url=CUSTOM_FEED_URL, is_reusable=True
    )
    with pytest.raises(RetryExhaustedError):
        SuccessFactorsScraper("careers.acme.com").fetch()


def test_blocked_feed_is_read_through_httpcloak(httpx_mock, monkeypatch) -> None:
    import sys
    import types

    calls: list[dict] = []

    def get(url: str, **kwargs):
        calls.append({"url": url, **kwargs})
        return types.SimpleNamespace(
            status_code=200, text=_rss([_item()]), headers={}, url=url
        )

    monkeypatch.setitem(
        sys.modules, "httpcloak", types.SimpleNamespace(get=get)
    )
    httpx_mock.add_response(url=FEED_URL, status_code=403)
    jobs = SuccessFactorsScraper("job.acme.com").fetch()
    assert len(jobs) == 1
    assert "User-Agent" not in calls[0]["headers"]
    assert calls[0]["allow_redirects"] is False


def test_host_serving_workday_is_not_found(httpx_mock) -> None:
    httpx_mock.add_response(
        url=FEED_URL,
        text=(
            '<wml:Application_Error xmlns:wml="http://www.workday.com/ns/model/1.0"'
            ' Type="Validation"><wml:Message>Requested page not found'
            " /sitemal.xml</wml:Message></wml:Application_Error>"
        ),
    )
    with pytest.raises(CompanyNotFoundError, match="Workday"):
        SuccessFactorsScraper("job.acme.com").fetch()


def test_legacy_error_page_is_not_found(httpx_mock) -> None:
    httpx_mock.add_response(
        url=LEGACY_FEED_URL,
        text=(
            "<html>\n<script>var a = b && c;</script>\n<body>"
            '<div class="round sysmsg error"><div class="bd">'
            "An error occurred while processing your request.</div></div>"
            "</body></html>"
        ),
    )
    with pytest.raises(CompanyNotFoundError, match="amkor"):
        SuccessFactorsScraper(LEGACY_CAREER_URL).fetch()


def test_legacy_feed_waits_for_a_slow_first_byte(httpx_mock) -> None:
    httpx_mock.add_response(url=LEGACY_FEED_URL, text=_legacy_feed([]))
    SuccessFactorsScraper(LEGACY_CAREER_URL).fetch()
    request = httpx_mock.get_requests()[0]
    assert request.extensions["timeout"]["read"] >= 120


def test_rss_job_type_carries_contract():
    item = _item().replace("</item>", "<g:job_type>Freelance</g:job_type></item>")
    job, = SuccessFactorsScraper(FEED_URL)._parse_feed(_rss([item]))
    assert job.engagement_type == "independent_contractor" and job.commitment == "Freelance"
