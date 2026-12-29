"""Tests for the Pinpoint scraper."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import pytest

from ats_scrapers.exceptions import CompanyNotFoundError, ScraperError
from ats_scrapers.models import ATSType
from ats_scrapers.scrapers import PinpointScraper, ScraperRegistry
from ats_scrapers.scrapers.pinpoint import MAX_DESCRIPTION_LEN

URL = "https://acme.pinpointhq.com/postings.json"
FEED = "https://acme.pinpointhq.com/en/jobs.xml"


def _posting(
    *,
    pid: str = "p1",
    title: str = "Senior Engineer",
    workplace: str = "remote",
    employment: str = "full_time",
    comp_visible: bool = False,
    comp_min: int | None = 100_000,
    comp_max: int | None = 150_000,
    comp_currency: str = "USD",
    comp_period: str = "yearly",
    department: str = "Engineering",
    location_name: str = "Remote",
) -> dict:
    return {
        "id": pid,
        "title": title,
        "url": f"https://acme.pinpointhq.com/en/postings/{pid}",
        "workplace_type": workplace,
        "employment_type": employment,
        "compensation_visible": comp_visible,
        "compensation_minimum": comp_min,
        "compensation_maximum": comp_max,
        "compensation_currency": comp_currency,
        "compensation_frequency": comp_period,
        "description": "<p>Build great <strong>things</strong>.</p>",
        "first_published_at": "2026-04-15T08:00:00Z",
        "job": {"department": {"id": "1", "name": department}},
        "location": {"city": "London", "name": location_name, "province": "London"},
    }


# --- Registry ---------------------------------------------------------------


def test_registry_resolves_pinpoint() -> None:
    assert ScraperRegistry.get(ATSType.PINPOINT) is PinpointScraper


# --- Happy path -------------------------------------------------------------


def test_parses_basic_posting(httpx_mock) -> None:
    httpx_mock.add_response(url=URL, json={"data": [_posting(comp_visible=True)]})
    jobs = PinpointScraper("acme").fetch()
    assert len(jobs) == 1
    job = jobs[0]
    assert job.ats_id == "p1"
    assert job.title == "Senior Engineer"
    assert job.location == "Remote"
    assert job.is_remote is True
    assert job.department == "Engineering"
    assert job.employment_type == "FULL_TIME"
    assert job.salary_min == 100_000
    assert job.salary_max == 150_000
    assert job.salary_currency == "USD"
    assert job.salary_period == "YEAR"
    assert job.description and "Build great" in job.description
    assert job.posted_at is not None and job.posted_at.year == 2026


def _undated(pid: str, job_id: str) -> dict:
    posting = _posting(pid=pid)
    del posting["first_published_at"]
    posting["job"]["id"] = job_id
    return posting


def _feed(**published: str) -> str:
    items = "".join(
        f"<item><title>Role</title><link>https://acme.pinpointhq.com/jobs/{job_id[1:]}</link>"
        f"<pubDate>{day}</pubDate>"
        f'<guid isPermaLink="false">https://acme.pinpointhq.com/en/jobs/{job_id[1:]}</guid></item>'
        for job_id, day in published.items()
    )
    return f'<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel>{items}</channel></rss>'


def test_the_feed_dates_the_postings(httpx_mock) -> None:
    postings = [_undated("p1", "11"), _undated("p2", "12"), _undated("p3", "12"),
                _undated("p4", "13"), _undated("p5", "14"), _undated("p6", "15"),
                _undated("p7", "16"), {**_undated("p8", "16"), "title": ""}]
    httpx_mock.add_response(url=URL, json={"data": postings})
    httpx_mock.add_response(
        url=FEED,
        text=_feed(
            j11="Wed, 26 Aug 2026 19:23:04 +0100", j12="Tue, 03 Nov 2026 15:04:33 +0000", j13="soon",
            j16="Tue, 03 Nov 2026 15:04:33 +0000",
            j15="Tue, 03 Nov 99999999999999999999 15:04:33 +0000",
        ),
    )

    dates = {job.ats_id: job.posted_at for job in PinpointScraper("acme").fetch()}

    # p2 and p3 are postings of one job, as are p7 and one without a title,
    # p4 and p6 have no readable day, p5 is not in the feed.
    assert dates == {
        "p1": datetime(2026, 8, 26, 18, 23, 4, tzinfo=UTC), "p2": None, "p3": None, "p4": None, "p5": None,
        "p6": None,
        "p7": None,
    }
    assert dates["p1"].utcoffset() == timedelta(0)


@pytest.mark.parametrize("answer", [{"status_code": 404}, {"text": "<html><p>Not a feed"}])
def test_a_feed_that_fails_keeps_the_postings(httpx_mock, answer) -> None:
    httpx_mock.add_response(url=URL, json={"data": [_undated("p1", "11")]})
    httpx_mock.add_response(url=FEED, **answer)

    (job,) = PinpointScraper("acme").fetch()

    assert job.posted_at is None


def test_a_repeated_posting_keeps_no_other_job_s_day(httpx_mock) -> None:
    repeated = {**_undated("p1", "12"), "title": ""}
    httpx_mock.add_response(url=URL, json={"data": [_undated("p1", "11"), repeated]})
    httpx_mock.add_response(
        url=FEED,
        text=_feed(j11="Fri, 31 Dec 9999 23:59:59 -0500", j12="Tue, 03 Nov 2026 15:04:33 +0000"),
    )

    (job,) = PinpointScraper("acme").fetch()

    assert job.posted_at is None


def test_a_job_the_feed_dates_twice_has_a_day_only_when_they_agree(httpx_mock) -> None:
    httpx_mock.add_response(url=URL, json={"data": [_undated("p1", "11"), _undated("p2", "12")]})
    first, second = "Tue, 03 Nov 2026 15:04:33 +0000", "Wed, 04 Nov 2026 15:04:33 +0000"
    again = _feed(j11=second, j12="Tue, 03 Nov 2026 16:04:33 +0100")
    items = again[again.index("<item>"):again.index("</channel>")]
    httpx_mock.add_response(url=FEED, text=_feed(j11=first, j12=first).replace("</channel>", f"{items}</channel>"))

    dates = {job.ats_id: job.posted_at for job in PinpointScraper("acme").fetch()}

    assert dates == {"p1": None, "p2": datetime(2026, 11, 3, 15, 4, 33, tzinfo=UTC)}


def test_the_feed_is_not_read_when_it_cannot_date_a_posting(httpx_mock) -> None:
    postings = [_undated("p1", ""), _undated("p2", "12"), _undated("p3", "12")]
    httpx_mock.add_response(url=URL, json={"data": postings})

    assert len(PinpointScraper("acme").fetch()) == 3


def test_returns_empty_for_empty_data(httpx_mock) -> None:
    httpx_mock.add_response(url=URL, json={"data": []})
    assert PinpointScraper("acme").fetch() == []


def test_dedupes_by_id(httpx_mock) -> None:
    httpx_mock.add_response(
        url=URL,
        json={"data": [_posting(pid="X"), _posting(pid="X", title="dup")]},
    )
    assert len(PinpointScraper("acme").fetch()) == 1


def test_skips_posting_without_id_or_title(httpx_mock) -> None:
    httpx_mock.add_response(
        url=URL,
        json={"data": [
            {"id": "", "title": "No id", "url": "https://x"},
            {"id": "Y", "title": "", "url": "https://x"},
            _posting(pid="OK"),
        ]},
    )
    jobs = PinpointScraper("acme").fetch()
    assert [j.ats_id for j in jobs] == ["OK"]


# --- Field extraction -------------------------------------------------------


def test_compensation_hidden_when_not_visible(httpx_mock) -> None:
    """Pinpoint surfaces compensation only when explicitly marked visible —
    we must respect that flag and NOT leak internal band data."""
    httpx_mock.add_response(
        url=URL,
        json={"data": [_posting(comp_visible=False)]},
    )
    job = PinpointScraper("acme").fetch()[0]
    assert job.salary_min is None
    assert job.salary_max is None
    assert job.salary_currency is None
    assert job.salary_period is None


def test_workplace_type_remote_maps_to_is_remote(httpx_mock) -> None:
    httpx_mock.add_response(
        url=URL,
        json={"data": [
            _posting(pid="r", workplace="remote"),
            _posting(pid="o", workplace="onsite"),
            _posting(pid="h", workplace="hybrid"),
        ]},
    )
    jobs = PinpointScraper("acme").fetch()
    by_id = {j.ats_id: j for j in jobs}
    assert by_id["r"].is_remote is True
    assert by_id["o"].is_remote is False
    assert by_id["h"].is_remote is None  # hybrid: ambiguous
    assert [by_id[k].workplace_type for k in "roh"] == ["remote", "onsite", "hybrid"]


def test_html_description_preserved(httpx_mock) -> None:
    """Description now keeps HTML tags intact for downstream
    markdownification; only entities are decoded at scrape time."""
    p = _posting()
    p["description"] = "<div><p>Hello&nbsp;<b>world</b></p></div>"
    httpx_mock.add_response(url=URL, json={"data": [p]})
    job = PinpointScraper("acme").fetch()[0]
    assert "<b>world</b>" in job.description
    assert "&nbsp;" not in job.description  # entity decoded


def test_description_assembles_all_sections(httpx_mock) -> None:
    """``postings.json`` splits the advert into ``description`` plus
    ``key_responsibilities``, ``skills_knowledge_expertise`` and
    ``benefits``, each with its own ``<field>_header``."""
    p = _posting()
    p["key_responsibilities"] = "<ul><li>Own the pipelines</li></ul>"
    p["key_responsibilities_header"] = "What you will do"
    p["skills_knowledge_expertise"] = "<p>Python and SQL.</p>"
    p["skills_knowledge_expertise_header"] = "What you bring"
    p["benefits"] = "<p>Flexible hours.</p>"
    p["benefits_header"] = ""
    httpx_mock.add_response(url=URL, json={"data": [p]})
    desc = PinpointScraper("acme").fetch()[0].description
    assert desc is not None
    pieces = [
        "Build great <strong>things</strong>.",
        "<h3>What you will do</h3>",
        "<li>Own the pipelines</li>",
        "<h3>What you bring</h3>",
        "<p>Python and SQL.</p>",
        "<p>Flexible hours.</p>",
    ]
    for piece in pieces:
        assert piece in desc
    positions = [desc.index(piece) for piece in pieces]
    assert positions == sorted(positions)
    assert "<h3></h3>" not in desc  # a section without a header keeps its body only


def test_description_without_extra_sections_is_unchanged(httpx_mock) -> None:
    p = _posting()
    p["key_responsibilities"] = None
    p["key_responsibilities_header"] = "What you will do"
    p["skills_knowledge_expertise"] = ""
    p["benefits"] = "   "
    p["benefits_header"] = "Benefits"
    httpx_mock.add_response(url=URL, json={"data": [p]})
    job = PinpointScraper("acme").fetch()[0]
    assert job.description == "<p>Build great <strong>things</strong>.</p>"


def test_assembled_description_is_capped(httpx_mock) -> None:
    p = _posting()
    p["key_responsibilities"] = "<p>" + "x" * MAX_DESCRIPTION_LEN + "</p>"
    p["key_responsibilities_header"] = "What you will do"
    httpx_mock.add_response(url=URL, json={"data": [p]})
    job = PinpointScraper("acme").fetch()[0]
    assert job.description is not None
    assert job.description.startswith("<p>Build great")
    assert len(job.description) == MAX_DESCRIPTION_LEN


def test_location_falls_back_to_city_when_name_missing(httpx_mock) -> None:
    p = _posting(location_name="")
    p["location"]["name"] = ""
    httpx_mock.add_response(url=URL, json={"data": [p]})
    jobs = PinpointScraper("acme").fetch()
    assert jobs[0].location == "London, London"


# --- Errors ----------------------------------------------------------------


def test_404_raises_company_not_found(httpx_mock) -> None:
    httpx_mock.add_response(url="https://missing.pinpointhq.com/postings.json",
                            status_code=404)
    with pytest.raises(CompanyNotFoundError):
        PinpointScraper("missing").fetch()


def test_redirect_treated_as_not_found(httpx_mock) -> None:
    """Tenants without an active careers site sometimes redirect."""
    httpx_mock.add_response(
        url="https://inactive.pinpointhq.com/postings.json",
        status_code=302,
        headers={"Location": "https://www.pinpointhq.com/"},
    )
    with pytest.raises(CompanyNotFoundError):
        PinpointScraper("inactive").fetch()


def test_5xx_retries(monkeypatch, httpx_mock) -> None:
    import ats_scrapers.fetch
    monkeypatch.setattr(ats_scrapers.fetch, "DEFAULT_RETRIES", 3)
    httpx_mock.add_response(url=URL, status_code=503)
    httpx_mock.add_response(url=URL, json={"data": [_posting()]})
    assert len(PinpointScraper("acme").fetch()) == 1


def test_unexpected_payload_raises(httpx_mock) -> None:
    httpx_mock.add_response(url=URL, json={"err": "x"})
    with pytest.raises(ScraperError, match="unexpected payload"):
        PinpointScraper("acme").fetch()


def test_malformed_json_raises(httpx_mock) -> None:
    httpx_mock.add_response(url=URL, text="not json")
    with pytest.raises(ScraperError, match="malformed JSON"):
        PinpointScraper("acme").fetch()


@pytest.mark.parametrize(("code", "expected"), [
    ("fixed_term_full_time", "fixed_term"), ("permanent_part_time", "permanent"),
    ("full_time", None), ("contract", None),
])
def test_engagement_from_combined_code(code, expected):
    job = PinpointScraper("acme")._parse_posting(_posting(employment=code))
    assert job.engagement_type == expected
    assert job.raw["employment_type"] == code


POSTING = "https://acme.pinpointhq.com/en/postings/12345678-1234-1234-1234-012345678901"


def test_website_lookup_is_opt_in_even_for_a_posting_on_this_board(httpx_mock):
    httpx_mock.add_response(url=URL, json={"data": [{**_posting(), "url": POSTING}]})
    [job] = PinpointScraper("acme").fetch()
    assert job.company_website is None
    assert [str(r.url) for r in httpx_mock.get_requests()] == [URL]


def test_only_the_requested_posting_supplies_the_boards_website(httpx_mock):
    rows = [{**_posting(pid="1"), "url": POSTING + "?source=test"},
            {**_posting(pid="2"), "url": POSTING[:-1] + "2"}]
    httpx_mock.add_response(url=URL, json={"data": rows})
    html = """<script type="application/ld+json">{"@graph":[
        {"@type":"Organization","url":"https://publisher.com"},
        {"@type":"JobPosting","identifier":{"@type":"PropertyValue","value":"12345678-1234-1234-1234-012345678902"},
         "hiringOrganization":{"url":"https://other.org"}},
        {"@type":"JobPosting","identifier":{"@type":"PropertyValue","value":"12345678-1234-1234-1234-012345678901"},
         "hiringOrganization":{"url":"https://acme.co.uk"}}
    ]}</script>"""
    httpx_mock.add_response(url=POSTING, text=html, match_headers={"Accept": "text/html"})

    jobs = PinpointScraper("acme", fetch_company_website=True).fetch()

    assert [str(r.url) for r in httpx_mock.get_requests()] == [URL, POSTING]
    assert [str(job.company_website) for job in jobs] == ["https://acme.co.uk/"] * 2


@pytest.mark.parametrize("answer", [
    {"status_code": 404}, {"status_code": 429}, {"status_code": 503},
    {"status_code": 302, "headers": {"Location": "https://elsewhere.com/"}},
    {"text": '<script type="application/ld+json">{"@type":"Organization","url":"other.org"}</script>'},
    {"text": '<script type="application/ld+json">{"@type":"JobPosting","hiringOrganization":{"url":"other.org"}}</script>'},
    {"text": """<script type="application/ld+json">{"@type":"JobPosting",
        "identifier":{"@type":"PropertyValue","value":"12345678-1234-1234-1234-012345678902"},
        "hiringOrganization":{"url":"other.org"}}</script>"""},
    {"text": '<script type="application/ld+json">{broken</script>'},
])
def test_a_failed_posting_keeps_the_listing_and_never_tries_another(httpx_mock, answer):
    rows = [{**_posting(pid=str(i)), "url": POSTING[:-1] + str(i)} for i in (1, 2)]
    httpx_mock.add_response(url=URL, json={"data": rows})
    httpx_mock.add_response(url=POSTING, **answer)
    jobs = PinpointScraper("acme", fetch_company_website=True).fetch()
    assert [job.company_website for job in jobs] == [None, None]
    assert [str(r.url) for r in httpx_mock.get_requests()] == [URL, POSTING]


def test_no_website_request_off_the_current_tenant_or_outside_a_posting(httpx_mock):
    rows = [{**_posting(pid="1"), "url": POSTING.replace("acme.", "other.")},
            {**_posting(pid="2"), "url": POSTING.replace("/postings/", "/jobs/")}]
    httpx_mock.add_response(url=URL, json={"data": rows})
    assert len(PinpointScraper("acme", fetch_company_website=True).fetch()) == 2
    assert [str(r.url) for r in httpx_mock.get_requests()] == [URL]


def test_optional_website_timeout_is_not_retried(httpx_mock):
    httpx_mock.add_response(url=URL, json={"data": [{**_posting(), "url": POSTING}]})
    httpx_mock.add_exception(httpx.ReadTimeout("timed out"), url=POSTING, is_reusable=True)

    [job] = PinpointScraper("acme", fetch_company_website=True).fetch()

    assert job.company_website is None
    assert [str(r.url) for r in httpx_mock.get_requests()] == [URL, POSTING]
