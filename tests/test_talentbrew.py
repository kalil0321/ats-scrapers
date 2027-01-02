"""Tests for the Radancy TalentBrew career-site scraper."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from ats_scrapers.exceptions import ScraperError
from ats_scrapers.models import ATSType
from ats_scrapers.scrapers.base import ScraperRegistry
from ats_scrapers.scrapers.talentbrew import (
    PAGE_SIZE,
    RESULT_CAP,
    TalentBrewScraper,
    _identifier,
    _job_posting,
    _normalize_host,
    _posting_location,
)

HOST = "jobs.example.com"
SEARCH = re.compile(r"^https://jobs\.example\.com/search-jobs/results\?")
DETAIL = re.compile(r"^https://jobs\.example\.com/job/")
ROBOTS = f"https://{HOST}/robots.txt"
SITE = re.compile(r"^https://jobs\.example\.com/(?!robots\.txt)")


@pytest.fixture(autouse=True)
def _robots(request, httpx_mock) -> None:
    # Tests about robots.txt serve their own.
    if "robots" not in request.node.name and "sitemap" not in request.node.name:
        httpx_mock.add_response(url=ROBOTS, text="User-agent: *\nAllow: /\n", is_optional=True, is_reusable=True)


def _row(job_id: str, title: str = "Security Officer", location: str = "Archbald, PA") -> str:
    return (
        f"<li><button data-job-id=\"{job_id}\" data-org-id=\"22950\">Save</button>"
        f"<a href=\"/job/archbald/security-officer/22950/{job_id}\" data-job-id=\"{job_id}\">"
        f"<h2>{title}</h2><span class=\"job-location\">{location}</span></a></li>"
    )


def _fragment(rows: list[str], total: int, pages: int = 1) -> dict:
    return {
        "filters": "",
        "hasJobs": bool(rows),
        "results": (
            f'<section id="search-results" data-total-results="{total}" '
            f'data-total-pages="{pages}"><ul>{"".join(rows)}</ul></section>'
        ),
    }


def _detail(**overrides) -> str:
    posting = {
        "@context": "http://schema.org",
        "@type": "JobPosting",
        "title": "Security Officer",
        "description": "&lt;p&gt;Protect the site.&lt;/p&gt;&lt;ul&gt;&lt;li&gt;Patrol&lt;/li&gt;&lt;li&gt;Report&lt;/li&gt;&lt;/ul&gt;",
        "datePosted": "2026-11-12",
        "employmentType": "Full Time",
        "identifier": {"@type": "PropertyValue", "name": "Job ID", "value": "2026-1747835"},
        "hiringOrganization": {"@type": "Organization", "name": "Example Security"},
        "jobLocation": [
            {
                "@type": "Place",
                "address": {
                    "@type": "PostalAddress",
                    "addressLocality": "Archbald",
                    "addressRegion": "Pennsylvania",
                    "addressCountry": "US",
                },
            },
        ],
    }
    posting.update(overrides)
    return (
        "<html><head><script type=\"application/ld+json\">"
        + json.dumps({"@type": "WebSite"})
        + "</script><script type=\"application/ld+json\">"
        + json.dumps(posting)
        + "</script></head><body></body></html>"
    )


def test_is_registered() -> None:
    assert ScraperRegistry.get(ATSType.TALENTBREW) is TalentBrewScraper


def test_listing_only(httpx_mock) -> None:
    httpx_mock.add_response(url=SEARCH, json=_fragment([_row("103")], 1))

    jobs = TalentBrewScraper(HOST, company_name="Example", include_descriptions=False).fetch()

    assert len(jobs) == 1
    job = jobs[0]
    assert str(job.url) == "https://jobs.example.com/job/archbald/security-officer/22950/103"
    assert job.ats_type is ATSType.TALENTBREW
    assert job.ats_id == "jobs.example.com:103"
    assert job.title == "Security Officer"
    assert job.company == "Example"
    assert job.location == "Archbald, PA"
    assert job.description is None
    request = httpx_mock.get_requests(url=SITE)[0]
    query = parse_qs(urlparse(str(request.url)).query, keep_blank_values=True)
    assert query["CurrentPage"] == ["1"]
    assert query["RecordsPerPage"] == [str(PAGE_SIZE)]
    assert query["SearchResultsModuleName"] == ["Search Results"]


@pytest.mark.parametrize("card", [
    pytest.param(
        '<span class="search-results--link-jobtitle">Security Officer </span>'
        '<span class="job-location">Archbald, PA</span><span class="sr-only">Archbald, PA</span>'
        '<span class="job-categories">SECURITY</span><span class="search-results--link-job-type">Permanent</span>',
        id="classed-jobtitle",
    ),
    pytest.param(
        '<span class="visually-hidden">View job</span><span class="job-list__title">&#xA; Security Officer</span>'
        '<ul><li><span class="job-list__location">Archbald, PA</span></li></ul>',
        id="classed-title-after-a-hidden-label",
    ),
    pytest.param(
        '<span class="job-location">Archbald, PA</span>'
        '<span class="job-title">Security Officer <span class="job-Id">Job ID: 10628248</span></span>',
        id="requisition-number-inside-the-title",
    ),
    pytest.param(
        '<div><p>Security Officer</p><span class="job-location">Archbald, PA</span></div>'
        '<span class="job-view-more-btn btn">View Job</span>',
        id="paragraph",
    ),
    pytest.param("Security Officer", id="link-text"),
])
def test_a_card_without_a_heading_gives_its_title_alone(httpx_mock, card: str) -> None:
    row = f'<li><a href="/job/archbald/security-officer/22950/103" data-job-id="103">{card}</a></li>'
    httpx_mock.add_response(url=SEARCH, json=_fragment([row], 1))

    jobs = TalentBrewScraper(HOST, company_name="Example", include_descriptions=False).fetch()

    assert [job.title for job in jobs] == ["Security Officer"]


def test_details_fill_the_posting(httpx_mock) -> None:
    httpx_mock.add_response(url=SEARCH, json=_fragment([_row("103")], 1))
    httpx_mock.add_response(url=DETAIL, text=_detail())

    job = TalentBrewScraper(HOST).fetch()[0]

    assert job.company == "Example Security"
    assert job.description == "Protect the site.\n\n- Patrol\n- Report"
    assert job.posted_at == datetime(2026, 11, 12, tzinfo=UTC)
    assert job.location == "Archbald, Pennsylvania, US"
    assert job.country_iso == "US"
    assert job.commitment == "Full Time"
    assert job.employment_type == "FULL_TIME"
    assert job.requisition_id == "2026-1747835"


def test_seed_name_beats_the_page(httpx_mock) -> None:
    httpx_mock.add_response(url=SEARCH, json=_fragment([_row("103")], 1))
    httpx_mock.add_response(url=DETAIL, text=_detail())

    job = TalentBrewScraper(HOST, company_name="Example").fetch()[0]

    assert job.company == "Example"


def test_unreadable_detail_keeps_the_listing_row(httpx_mock) -> None:
    httpx_mock.add_response(url=SEARCH, json=_fragment([_row("103"), _row("104")], 2))
    httpx_mock.add_response(url=re.compile(r".*/22950/103$"), text="<html>no data</html>")
    httpx_mock.add_response(url=re.compile(r".*/22950/104$"), status_code=404)

    jobs = TalentBrewScraper(HOST).fetch()

    assert sorted(job.ats_id for job in jobs) == ["jobs.example.com:103", "jobs.example.com:104"]
    assert all(job.description is None for job in jobs)


# A site without a JobPosting block, as served: the facts on the left, the
# text the ATS sent on the right.
_PAGE_WITHOUT_JSON_LD = """<html><head><title>Production Lead</title></head><body>
<section class="job-description" data-selector-name="jobdetails" data-job-id="103">
  <div class="job-description-left">
    <h2>Production Associate Lead - 1st Shift</h2>
    <span class="job-info job-location">Milford, Delaware, United States</span>
    <div class="top-jd-buttons">
      <a class="button job-apply top" href="https://apply.example.com/82311">Apply</a>
      <button type="button" class="btn-outline js-save-job-btn">Save</button>
    </div>
    <span class="job-id job-info"><b>Job ID</b> 82311</span>
  </div>
  <div class="job-description-right">
    <div class="ats-description"><p>We make food.</p><p></p><br>
      <p><strong>Summary</strong></p><ul><li>Lead the line</li><li>Train the crew</li></ul>
    </div>
  </div>
</section>
<footer>Privacy policy</footer>
</body></html>"""

# Rich text that leaves its own elements open, so the buttons after the
# block are inside it.
_PAGE_WITH_OPEN_ELEMENTS = """<html><body>
<section class="job-description" data-job-id="103">
  <h2 class="job-sub-hl">Opportunity</h2>
  <div class="ats-description">
    <br><div class="ck-content"><div class="ck-content"><span><span>
    <div class="job-description"><p>Join the salon team.</p>
    <ul><li>Hourly wage plus tips</li></ul></div></span></span>
    <span class="job-id job-info"><strong>Job Ref #:</strong> 2025-41475</span>
  </div>
  <span class="jd-btn-wrap">
    <a class="button job-apply bottom" href="https://apply.example.com/41475">Apply</a>
    <button type="button" class="js-save-job-btn"><svg><path d="M0 0"/></svg>Saved</button>
  </span>
</section>
<footer>Privacy policy</footer>
</body></html>"""


def test_page_without_a_posting_block_gives_its_description(httpx_mock) -> None:
    httpx_mock.add_response(url=SEARCH, json=_fragment([_row("103")], 1))
    httpx_mock.add_response(url=DETAIL, text=_PAGE_WITHOUT_JSON_LD)

    job = TalentBrewScraper(HOST, company_name="Example").fetch()[0]

    assert job.description == "We make food.\nSummary\nLead the line\nTrain the crew"
    assert job.location == "Archbald, PA"
    assert job.company == "Example"


def test_buttons_left_inside_the_description_are_dropped(httpx_mock) -> None:
    httpx_mock.add_response(url=SEARCH, json=_fragment([_row("103")], 1))
    httpx_mock.add_response(url=DETAIL, text=_PAGE_WITH_OPEN_ELEMENTS)

    job = TalentBrewScraper(HOST).fetch()[0]

    assert job.description == (
        "Join the salon team.\nHourly wage plus tips\nJob Ref #: 2025-41475"
    )


def test_controls_directly_inside_the_description_are_dropped(httpx_mock) -> None:
    page = (
        '<html><body><div class="ats-description"><p>Join the team.</p>'
        '<a class="button job-apply" href="https://apply.example.com/1">Apply</a>'
        "<button>Save</button></div></body></html>"
    )
    httpx_mock.add_response(url=SEARCH, json=_fragment([_row("103")], 1))
    httpx_mock.add_response(url=DETAIL, text=page)

    job = TalentBrewScraper(HOST).fetch()[0]

    assert job.description == "Join the team."


def test_posting_block_without_a_description_reads_the_page(httpx_mock) -> None:
    detail = _detail(description="").replace(
        "<body></body>", '<body><div class="ats-description"><p>Protect the site.</p></div></body>',
    )
    httpx_mock.add_response(url=SEARCH, json=_fragment([_row("103")], 1))
    httpx_mock.add_response(url=DETAIL, text=detail)

    job = TalentBrewScraper(HOST).fetch()[0]

    assert job.description == "Protect the site."
    assert job.posted_at == datetime(2026, 11, 12, tzinfo=UTC)
    assert job.requisition_id == "2026-1747835"


def test_get_description_fetches_one_page(httpx_mock) -> None:
    httpx_mock.add_response(url=SEARCH, json=_fragment([_row("103")], 1))
    scraper = TalentBrewScraper(HOST, include_descriptions=False)
    job = scraper.fetch()[0]
    httpx_mock.add_response(url=DETAIL, text=_detail())

    assert scraper.get_description(job) == "Protect the site.\n\n- Patrol\n- Report"
    # The detail fields land on the posting itself, not on a copy.
    assert job.description == "Protect the site.\n\n- Patrol\n- Report"
    assert job.posted_at == datetime(2026, 11, 12, tzinfo=UTC)
    assert job.country_iso == "US"
    assert job.employment_type == "FULL_TIME"
    assert job.requisition_id == "2026-1747835"


def test_walks_every_page(httpx_mock) -> None:
    total = PAGE_SIZE + 3

    def reply(request: httpx.Request) -> httpx.Response:
        page = int(parse_qs(urlparse(str(request.url)).query)["CurrentPage"][0])
        first = (page - 1) * PAGE_SIZE
        rows = [_row(str(1000 + i)) for i in range(first, min(first + PAGE_SIZE, total))]
        return httpx.Response(200, json=_fragment(rows, total, pages=2))

    httpx_mock.add_callback(reply, url=SEARCH, is_reusable=True)

    jobs = TalentBrewScraper(HOST, include_descriptions=False).fetch()

    assert len(jobs) == total
    assert len(httpx_mock.get_requests(url=SITE)) == 2


def _sorted_site(total: int):
    """A site whose search sorts by posting date and stops at RESULT_CAP rows."""

    def reply(request: httpx.Request) -> httpx.Response:
        query = parse_qs(urlparse(str(request.url)).query, keep_blank_values=True)
        page = int(query["CurrentPage"][0])
        ids = list(range(1000, 1000 + total))
        if query["SortCriteria"] == ["1"] and query["SortDirection"] == ["1"]:
            ids.reverse()
        first = (page - 1) * PAGE_SIZE
        end = min(first + PAGE_SIZE, total, RESULT_CAP)
        rows = [_row(str(i)) for i in ids[first:end]]
        return httpx.Response(200, json=_fragment(rows, total, pages=-(-total // PAGE_SIZE)))

    return reply


def test_site_above_the_result_cap_is_read_from_both_ends(httpx_mock) -> None:
    """Above 10,000 postings a search returns nothing, in either sort order."""
    total = RESULT_CAP + 857
    httpx_mock.add_callback(_sorted_site(total), url=SEARCH, is_reusable=True)

    jobs = TalentBrewScraper(HOST, include_descriptions=False).fetch()

    assert len(jobs) == total
    sorts = [
        parse_qs(urlparse(str(r.url)).query, keep_blank_values=True)["SortDirection"][0]
        for r in httpx_mock.get_requests(url=SITE)
    ]
    # The first page, the newest postings up to the cap, then the oldest
    # postings until the walks meet.
    last = RESULT_CAP // PAGE_SIZE
    oldest = -(-(total - RESULT_CAP) // PAGE_SIZE) + 1
    assert sorts == ["0"] + ["1"] * last + ["0"] * oldest


@pytest.mark.parametrize("total", [RESULT_CAP + 857, 17_000, 2 * RESULT_CAP + 1])
def test_site_that_ignores_the_sort_stops_at_the_result_cap(httpx_mock, caplog, total) -> None:
    def reply(request: httpx.Request) -> httpx.Response:
        page = int(parse_qs(urlparse(str(request.url)).query)["CurrentPage"][0])
        first = (page - 1) * PAGE_SIZE
        rows = [_row(str(1000 + i)) for i in range(first, min(first + PAGE_SIZE, RESULT_CAP))]
        return httpx.Response(200, json=_fragment(rows, total, pages=last + 2))

    last = RESULT_CAP // PAGE_SIZE
    httpx_mock.add_callback(reply, url=SEARCH, is_reusable=True)

    with caplog.at_level("WARNING", logger="ats_scrapers.scrapers.talentbrew"):
        jobs = TalentBrewScraper(HOST, include_descriptions=False).fetch()

    assert len(jobs) == RESULT_CAP
    # The second walk ends on its first page: nothing it lists is new.
    assert len(httpx_mock.get_requests(url=SITE)) == 1 + last + 1
    assert f"announces {total} postings" in caplog.text


def test_site_with_its_own_page_size_is_walked_to_the_end(httpx_mock) -> None:
    """A site that ignores RecordsPerPage reports more, smaller pages."""
    total, size = 45, 15

    def reply(request: httpx.Request) -> httpx.Response:
        page = int(parse_qs(urlparse(str(request.url)).query)["CurrentPage"][0])
        rows = [_row(str(1000 + i)) for i in range((page - 1) * size, min(page * size, total))]
        return httpx.Response(200, json=_fragment(rows, total, pages=3))

    httpx_mock.add_callback(reply, url=SEARCH, is_reusable=True)

    jobs = TalentBrewScraper(HOST, include_descriptions=False).fetch()

    assert len(jobs) == total
    assert len(httpx_mock.get_requests(url=SITE)) == 3


def test_empty_page_ends_the_walk_and_coverage_decides(httpx_mock) -> None:
    # Three pages announced, the list runs out after the first: one of
    # three postings is below the 60% floor.
    httpx_mock.add_response(url=SEARCH, json=_fragment([_row("103")], 3, pages=3))
    httpx_mock.add_response(url=SEARCH, json=_fragment([], 3, pages=3))

    with pytest.raises(ScraperError, match="returned 1 of 3"):
        TalentBrewScraper(HOST, include_descriptions=False).fetch()
    assert len(httpx_mock.get_requests(url=SITE)) == 2


def test_list_that_runs_out_early_is_complete_above_the_floor(httpx_mock) -> None:
    # The announced total counts a posting once per location, so the page
    # count can overshoot: 4 distinct postings for 5 announced is enough.
    rows = [_row(str(400 + i)) for i in range(4)]
    httpx_mock.add_response(url=SEARCH, json=_fragment(rows, 5, pages=2))
    httpx_mock.add_response(url=SEARCH, json=_fragment([], 5, pages=2))

    assert len(TalentBrewScraper(HOST, include_descriptions=False).fetch()) == 4


def test_repeated_page_raises(httpx_mock) -> None:
    rows = [_row(str(500 + i)) for i in range(3)]
    httpx_mock.add_response(url=SEARCH, json=_fragment(rows, 6, pages=2))
    httpx_mock.add_response(url=SEARCH, json=_fragment(rows, 6, pages=2))

    with pytest.raises(ScraperError, match="page 2 of 2 repeated postings"):
        TalentBrewScraper(HOST, include_descriptions=False).fetch()


def test_coverage_counts_distinct_postings_not_rows(httpx_mock) -> None:
    # Page 2 brings one new posting among repeats: 4 distinct of 10
    # announced is below the floor even though 6 rows were read.
    first = [_row(str(600 + i)) for i in range(3)]
    second = [*first[:2], _row("699")]
    httpx_mock.add_response(url=SEARCH, json=_fragment(first, 10, pages=2))
    httpx_mock.add_response(url=SEARCH, json=_fragment(second, 10, pages=2))

    with pytest.raises(ScraperError, match="returned 4 of 10"):
        TalentBrewScraper(HOST, include_descriptions=False).fetch()


def test_locale_prefixed_job_links_are_read(httpx_mock) -> None:
    row = '<li><a href="/en/job/norfolk/engineer/4832/100" data-job-id="100"><h2>Engineer</h2></a></li>'
    httpx_mock.add_response(url=SEARCH, json=_fragment([row], 1))

    job = TalentBrewScraper(HOST, include_descriptions=False).fetch()[0]

    assert str(job.url) == "https://jobs.example.com/en/job/norfolk/engineer/4832/100"


def test_job_links_named_in_another_language_are_read(httpx_mock) -> None:
    rows = [
        '<li><a href="/emploi/alma/associe/37255/100" data-job-id="100"><h2>Associé</h2></a></li>',
        '<li><a href="/fr/emploi/laval/commis/37255/101" data-job-id="101"><h2>Commis</h2></a></li>',
    ]
    httpx_mock.add_response(url=SEARCH, json=_fragment(rows, 2))

    jobs = TalentBrewScraper(HOST, include_descriptions=False).fetch()

    assert [str(job.url) for job in jobs] == [
        "https://jobs.example.com/emploi/alma/associe/37255/100",
        "https://jobs.example.com/fr/emploi/laval/commis/37255/101",
    ]


def test_job_links_without_an_id_attribute_are_read(httpx_mock) -> None:
    rows = [
        '<li><a href="/job/camden/nurse/338/100"><h2>Nurse</h2></a>'
        '<span class="job-location">Camden, NJ</span>'
        '<button data-job-id="100">Save</button></li>',
        '<li><a href="/about-us">About us</a></li>',
    ]
    httpx_mock.add_response(url=SEARCH, json=_fragment(rows, 1))

    jobs = TalentBrewScraper(HOST, include_descriptions=False).fetch()

    assert [(job.ats_id, job.title, job.location) for job in jobs] == [
        (f"{HOST}:100", "Nurse", "Camden, NJ"),
    ]


def test_the_expected_total_counts_postings_only(httpx_mock) -> None:
    fragment = _fragment([_row("100"), _row("101")], 40)
    fragment["results"] = fragment["results"].replace(
        'data-total-results="40"', 'data-total-results="40" data-total-job-results="2"'
    )
    httpx_mock.add_response(url=SEARCH, json=fragment)

    jobs = TalentBrewScraper(HOST, include_descriptions=False).fetch()

    assert len(jobs) == 2


def test_empty_site_returns_no_jobs(httpx_mock) -> None:
    httpx_mock.add_response(url=SEARCH, json=_fragment([], 0, pages=0))

    assert TalentBrewScraper(HOST).fetch() == []


def test_fails_closed_on_a_short_walk(httpx_mock) -> None:
    httpx_mock.add_response(url=SEARCH, json=_fragment([_row("103")], 40))

    with pytest.raises(ScraperError, match="returned 1 of 40"):
        TalentBrewScraper(HOST, include_descriptions=False).fetch()


@pytest.mark.parametrize(
    "payload",
    [
        [],
        {"results": None},
        {"results": "<ul></ul>"},
        {"results": '<section data-total-results="many"></section>'},
        {"results": '<section data-total-results="-1"></section>'},
    ],
)
def test_rejects_unexpected_payloads(httpx_mock, payload) -> None:
    httpx_mock.add_response(url=SEARCH, json=payload)

    with pytest.raises(ScraperError):
        TalentBrewScraper(HOST).fetch()


def test_rows_with_mismatched_ids_or_foreign_links_are_ignored(httpx_mock) -> None:
    rows = [
        _row("103"),
        '<li><a href="/job/a/b/22950/999" data-job-id="104"><h2>Wrong id</h2></a></li>',
        '<li><a href="https://evil.example/job/a/b/1/105" data-job-id="105"><h2>Foreign</h2></a></li>',
        '<li><a href="/job/a/b/22950/106" data-job-id="106"><h2> </h2></a></li>',
    ]
    httpx_mock.add_response(url=SEARCH, json=_fragment(rows, 1))

    jobs = TalentBrewScraper(HOST, include_descriptions=False).fetch()

    assert [job.ats_id for job in jobs] == ["jobs.example.com:103"]


def test_location_next_to_the_link_is_found(httpx_mock) -> None:
    row = (
        '<li><span class="sr-job-location">Toronto, Canada</span>'
        '<h3><a class="sr-job-item__link" href="/job/toronto/director/287/998" '
        'data-job-id="998">Director</a></h3></li>'
    )
    httpx_mock.add_response(url=SEARCH, json=_fragment([row], 1))

    job = TalentBrewScraper(HOST, include_descriptions=False).fetch()[0]

    assert job.title == "Director"
    assert job.location == "Toronto, Canada"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("jobs.example.com", "jobs.example.com"),
        ("https://Jobs.Example.com/search-jobs", "jobs.example.com"),
    ],
)
def test_normalize_host(value: str, expected: str) -> None:
    assert _normalize_host(value) == expected


@pytest.mark.parametrize(
    "value",
    ["", "localhost", "http://jobs.example.com", "https://u@jobs.example.com", "https://jobs.example.com:8443"],
)
def test_normalize_host_rejects(value: str) -> None:
    with pytest.raises(ValueError):
        _normalize_host(value)


def test_job_posting_skips_broken_and_unrelated_blocks() -> None:
    page = (
        '<script type="application/ld+json">{broken</script>'
        '<script type="application/ld+json">[{"@type": "BreadcrumbList"}]</script>'
        '<script type="application/ld+json">{"@type": "JobPosting", "title": "X"}</script>'
    )

    assert _job_posting(page) == {"@type": "JobPosting", "title": "X"}
    assert _job_posting("<html></html>") is None


def test_posting_location_handles_several_places() -> None:
    posting = {
        "jobLocation": [
            {"address": {"addressLocality": "Toronto", "addressRegion": "Ontario", "addressCountry": "CA"}},
            {"address": {"addressLocality": "Buffalo", "addressRegion": "New York", "addressCountry": {"name": "US"}}},
            {"address": "unstructured"},
        ],
    }

    assert _posting_location(posting) == ("Toronto, Ontario, CA | Buffalo, New York, US", None)
    assert _posting_location({"jobLocation": {"address": {"addressCountry": "de"}}}) == ("de", "DE")
    coded = {"addressLocality": "59273", "addressRegion": "Nord", "addressCountry": "FR"}
    assert _posting_location({"jobLocation": {"address": coded}}) == ("Nord, FR", "FR")
    assert _posting_location({}) == (None, None)


def test_job_posting_reads_type_lists_and_graphs() -> None:
    typed = '<script type="application/ld+json">{"@type": ["Thing", "JobPosting"], "title": "A"}</script>'
    graph = (
        '<script type="application/ld+json">'
        '{"@context": "https://schema.org", "@graph": [{"@type": "WebSite"}, {"@type": "JobPosting", "title": "B"}]}'
        "</script>"
    )

    assert _job_posting(typed) == {"@type": ["Thing", "JobPosting"], "title": "A"}
    assert _job_posting(graph) == {"@type": "JobPosting", "title": "B"}


@pytest.mark.parametrize(
    "value",
    [
        "10.0.0.1",
        "https://192.168.1.5",
        "https://169.254.169.254",
        "127.0.0.1",
        "jobs.internal",
        "https://printer.local",
        "app.localhost",
    ],
)
def test_normalize_host_rejects_internal_targets(value: str) -> None:
    with pytest.raises(ValueError):
        _normalize_host(value)
    with pytest.raises(ValueError):
        TalentBrewScraper(value)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ({"@type": "PropertyValue", "value": " R-12 "}, "R-12"),
        ({"value": 4711}, "4711"),
        ("REQ 9", "REQ 9"),
        (4711, "4711"),
        ({"name": "Job ID"}, None),
        (True, None),
        (None, None),
    ],
)
def test_identifier_accepts_text_numbers_and_property_values(value, expected) -> None:
    assert _identifier(value) == expected


def test_rows_without_a_title_do_not_count_as_postings(httpx_mock) -> None:
    untitled = [_row(str(i), title="") for i in range(200, 240)]
    httpx_mock.add_response(url=SEARCH, json=_fragment(untitled, 40))

    with pytest.raises(ScraperError, match="returned 0 of 40"):
        TalentBrewScraper(HOST, include_descriptions=False).fetch()


@pytest.mark.parametrize(("returned", "raises"), [(5, True), (6, False)])
def test_coverage_floor_rounds_up(httpx_mock, returned: int, raises: bool) -> None:
    # 60% of 9 announced postings is 5.4, so 6 are needed.
    rows = [_row(str(300 + i)) for i in range(returned)]
    httpx_mock.add_response(url=SEARCH, json=_fragment(rows, 9))
    scraper = TalentBrewScraper(HOST, include_descriptions=False)

    if raises:
        with pytest.raises(ScraperError, match="returned 5 of 9"):
            scraper.fetch()
    else:
        assert len(scraper.fetch()) == 6


def test_site_above_both_walks_logs_the_announced_total(httpx_mock, caplog) -> None:
    httpx_mock.add_callback(_sorted_site(25_000), url=SEARCH, is_reusable=True)

    with caplog.at_level("WARNING"):
        jobs = TalentBrewScraper(HOST, include_descriptions=False).fetch()

    assert len(jobs) == 2 * RESULT_CAP
    assert "announces 25000 postings" in caplog.text
