"""Tests for the 11 ported scrapers.

Each scraper gets a happy-path test plus a 404 / not-found test where the
ATS protocol supports it. We mock httpx so no network traffic.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime

import httpx
import pytest

from ats_scrapers.exceptions import CompanyNotFoundError, ScraperError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers import (
    GemScraper,
    OracleScraper,
    PersonioScraper,
    RipplingScraper,
    SmartRecruitersScraper,
    WorkableScraper,
    WorkdayScraper,
)

# Several scrapers now fan out per-job detail fetches after the listing
# pass (Gem batched GraphQL, etc.). Tests below mock
# only the listing call and rely on this module-level relax-mark to
# tolerate the unmatched detail requests.
pytestmark = pytest.mark.httpx_mock(
    assert_all_requests_were_expected=False,
)

# --- SmartRecruiters ---------------------------------------------------------

def test_smartrecruiters_happy_path(httpx_mock) -> None:
    httpx_mock.add_response(
        url="https://api.smartrecruiters.com/v1/companies/acme/postings?limit=100&offset=0",
        json={
            "content": [
                {
                    "id": "abc-1",
                    "name": "Senior Engineer",
                    "location": {"city": "Berlin", "country": "DE"},
                    "releasedDate": "2026-04-01T10:00:00Z",
                }
            ]
        },
    )
    jobs = SmartRecruitersScraper("acme").fetch()
    assert len(jobs) == 1
    assert jobs[0].title == "Senior Engineer"
    assert jobs[0].location == "Berlin, DE"
    assert jobs[0].ats_id == "abc-1"


def test_smartrecruiters_paginates(httpx_mock) -> None:
    page_one = [{"id": str(i), "name": "T", "location": {"city": "X"}} for i in range(100)]
    httpx_mock.add_response(
        url="https://api.smartrecruiters.com/v1/companies/big/postings?limit=100&offset=0",
        json={"content": page_one},
        is_reusable=True,
    )
    httpx_mock.add_response(
        url="https://api.smartrecruiters.com/v1/companies/big/postings?limit=100&offset=100",
        json={"content": [{"id": "100", "name": "T", "location": {"city": "X"}}]},
    )
    jobs = SmartRecruitersScraper("big").fetch()
    assert len(jobs) == 101


def test_smartrecruiters_404(httpx_mock) -> None:
    httpx_mock.add_response(
        url="https://api.smartrecruiters.com/v1/companies/missing/postings?limit=100&offset=0",
        status_code=404,
    )
    with pytest.raises(CompanyNotFoundError):
        SmartRecruitersScraper("missing").fetch()


# --- Workable ----------------------------------------------------------------

def test_workable_happy_path(httpx_mock) -> None:
    httpx_mock.add_response(
        url="https://apply.workable.com/api/v1/widget/accounts/acme?details=true",
        json={
            "name": "Acme Corporation",
            "jobs": [
                {
                    "shortcode": "ABC123",
                    "title": "Backend Dev",
                    "url": "https://apply.workable.com/acme/j/ABC123",
                    "location": {"city": "Paris", "country": "France"},
                    "description": "<p>Build APIs.</p><p>Test releases.</p>",
                    "published_on": "2026-03-15T10:00:00Z",
                }
            ]
        },
    )
    jobs = WorkableScraper("acme").fetch()
    assert jobs[0].title == "Backend Dev"
    assert jobs[0].company == "Acme Corporation"
    assert jobs[0].location == "Paris, France"
    assert jobs[0].ats_id == "ABC123"
    assert jobs[0].description == "Build APIs.\nTest releases."
    assert len(httpx_mock.get_requests()) == 1


def test_workable_falls_back_to_slug_without_company_name(httpx_mock) -> None:
    httpx_mock.add_response(
        url="https://apply.workable.com/api/v1/widget/accounts/acme",
        json={
            "jobs": [
                {
                    "shortcode": "ABC123",
                    "title": "Backend Dev",
                    "url": "https://apply.workable.com/acme/j/ABC123",
                }
            ]
        },
    )

    jobs = WorkableScraper("acme", include_descriptions=False).fetch()

    assert jobs[0].company == "acme"


def test_workable_combines_locations_for_duplicate_shortcodes(httpx_mock) -> None:
    httpx_mock.add_response(
        url="https://apply.workable.com/api/v1/widget/accounts/acme",
        json={
            "name": "Acme Corporation",
            "jobs": [
                {
                    "shortcode": "ABC123",
                    "title": "Backend Dev",
                    "url": "https://apply.workable.com/j/ABC123",
                    "location": {"city": "Paris", "country": "France"},
                },
                {
                    "shortcode": "ABC123",
                    "title": "Backend Dev",
                    "url": "https://apply.workable.com/j/ABC123",
                    "location": {"city": "Berlin", "country": "Germany"},
                },
                {
                    "shortcode": "ABC123",
                    "title": "Backend Dev",
                    "url": "https://apply.workable.com/j/ABC123",
                    "location": {"city": "Paris", "country": "France"},
                },
            ],
        },
    )

    jobs = WorkableScraper("acme", include_descriptions=False).fetch()

    assert len(jobs) == 1
    assert jobs[0].location == "Paris, France | Berlin, Germany"


def test_workable_404(httpx_mock) -> None:
    httpx_mock.add_response(
        url="https://apply.workable.com/api/v1/widget/accounts/missing?details=true",
        status_code=404,
    )
    with pytest.raises(CompanyNotFoundError):
        WorkableScraper("missing").fetch()


# --- Rippling ----------------------------------------------------------------

def test_rippling_happy_path_with_items_envelope(httpx_mock) -> None:
    httpx_mock.add_response(
        url="https://api.rippling.com/platform/api/ats/v1/board/acme/jobs",
        json={
            "items": [
                {
                    "id": "xyz",
                    "name": "Engineer",
                    "url": "https://ats.rippling.com/acme/jobs/xyz",
                    "workLocation": {"displayName": "Remote"},
                    "createdAt": "2026-04-01T00:00:00Z",
                }
            ]
        },
    )
    jobs = RipplingScraper("acme").fetch()
    assert jobs[0].title == "Engineer"
    assert jobs[0].location == "Remote"


def test_rippling_handles_bare_list(httpx_mock) -> None:
    httpx_mock.add_response(
        url="https://api.rippling.com/platform/api/ats/v1/board/acme/jobs",
        json=[
            {
                "id": "xyz",
                "title": "Engineer",
                "url": "https://ats.rippling.com/acme/jobs/xyz",
                "location": "Remote",
            }
        ],
    )
    jobs = RipplingScraper("acme").fetch()
    assert len(jobs) == 1


def test_rippling_detail_pay_ranges_kept_in_raw(httpx_mock) -> None:
    httpx_mock.add_response(
        url="https://api.rippling.com/platform/api/ats/v1/board/acme/jobs",
        json=[
            {
                "id": "xyz",
                "name": "Engineer",
                "url": "https://ats.rippling.com/acme/jobs/xyz",
                "workLocation": {"displayName": "Remote"},
                "department": {"id": "eng", "label": "Engineering"},
            },
            {
                "id": "abc",
                "name": "Designer",
                "url": "https://ats.rippling.com/acme/jobs/abc",
            },
        ],
    )
    # Row shape is illustrative; the scraper keeps the list as-is.
    pay = [
        {
            "location": "Springfield",
            "currency": "USD",
            "rangeStart": 1000,
            "rangeEnd": 2000,
            "frequency": "YEAR",
        }
    ]
    httpx_mock.add_response(
        url="https://api.rippling.com/platform/api/ats/v1/board/acme/jobs/xyz",
        json={"description": {"role": "<p>Build things.</p>"}, "payRangeDetails": pay},
    )
    httpx_mock.add_response(
        url="https://api.rippling.com/platform/api/ats/v1/board/acme/jobs/abc",
        json={"description": {"role": "<p>Draw things.</p>"}, "payRangeDetails": []},
    )
    jobs = {j.ats_id: j for j in RipplingScraper("acme").fetch()}
    assert jobs["xyz"].description == "Build things."
    assert jobs["xyz"].raw == {
        "department": {"id": "eng", "label": "Engineering"},
        "workLocation": {"displayName": "Remote"},
        "payRangeDetails": pay,
    }
    assert jobs["abc"].raw is None


def test_rippling_404(httpx_mock) -> None:
    httpx_mock.add_response(
        url="https://api.rippling.com/platform/api/ats/v1/board/missing/jobs",
        status_code=404,
    )
    with pytest.raises(CompanyNotFoundError):
        RipplingScraper("missing").fetch()


# --- Personio ----------------------------------------------------------------

def test_personio_search_endpoint_first(httpx_mock) -> None:
    httpx_mock.add_response(
        url="https://acme.jobs.personio.com/search.json",
        json=[
            {"id": 1, "name": "Designer", "office": "Munich"},
            {"id": 2, "name": "PM", "office": "Berlin"},
        ],
    )
    jobs = PersonioScraper("acme").fetch()
    assert {j.title for j in jobs} == {"Designer", "PM"}


def test_personio_falls_back_to_careers_api(httpx_mock) -> None:
    httpx_mock.add_response(
        url="https://acme.jobs.personio.com/search.json",
        status_code=404,
    )
    httpx_mock.add_response(
        url="https://acme.jobs.personio.com/api/careers/jobs/list/",
        json={"data": [{"id": "abc", "title": "Backend", "location": {"name": "Berlin"}}]},
    )
    jobs = PersonioScraper("acme").fetch()
    assert jobs[0].title == "Backend"
    assert jobs[0].location == "Berlin"


def test_personio_board_without_openings_is_empty(httpx_mock) -> None:
    httpx_mock.add_response(url="https://acme.jobs.personio.com/search.json", json=[])
    httpx_mock.add_response(
        url="https://acme.jobs.personio.com/api/careers/jobs/list/", status_code=404
    )
    assert PersonioScraper("acme").fetch() == []


def test_personio_missing_site_is_not_found(httpx_mock) -> None:
    for path in ("search.json", "api/careers/jobs/list/"):
        httpx_mock.add_response(
            url=f"https://gone.jobs.personio.com/{path}", status_code=404
        )
    with pytest.raises(CompanyNotFoundError, match="no careers site"):
        PersonioScraper("gone").fetch()


@pytest.mark.parametrize("status", [403, 429])
def test_personio_blocked_board_is_an_error(httpx_mock, status) -> None:
    httpx_mock.add_response(
        url="https://acme.jobs.personio.com/search.json",
        status_code=status,
        is_reusable=True,
    )
    httpx_mock.add_response(
        url="https://acme.jobs.personio.com/api/careers/jobs/list/", status_code=404
    )
    with pytest.raises(ScraperError, match=str(status)) as exc_info:
        PersonioScraper("acme").fetch()
    assert not isinstance(exc_info.value, CompanyNotFoundError)


def test_personio_html_instead_of_json_is_an_error(httpx_mock) -> None:
    httpx_mock.add_response(
        url="https://acme.jobs.personio.com/search.json", text="<html>challenge</html>"
    )
    httpx_mock.add_response(
        url="https://acme.jobs.personio.com/api/careers/jobs/list/", status_code=404
    )
    with pytest.raises(ScraperError, match="not JSON") as exc_info:
        PersonioScraper("acme").fetch()
    assert not isinstance(exc_info.value, CompanyNotFoundError)


_NO_JOB_LIST = [
    None,
    {"success": False, "error": {"code": 403, "message": "Forbidden"}},
    {"error": "Too many requests"},
    {"data": None},
    ["blocked"],
]


@pytest.mark.parametrize("body", _NO_JOB_LIST)
def test_personio_json_without_job_list_is_an_error(httpx_mock, body) -> None:
    httpx_mock.add_response(
        url="https://acme.jobs.personio.com/search.json", text=json.dumps(body)
    )
    httpx_mock.add_response(
        url="https://acme.jobs.personio.com/api/careers/jobs/list/", status_code=404
    )
    with pytest.raises(ScraperError, match="no job list") as exc_info:
        PersonioScraper("acme").fetch()
    assert not isinstance(exc_info.value, CompanyNotFoundError)


@pytest.mark.parametrize("body", _NO_JOB_LIST)
@pytest.mark.parametrize("status", [403, 429])
def test_personio_blocked_board_with_unusable_fallback_is_an_error(
    httpx_mock, status, body
) -> None:
    httpx_mock.add_response(
        url="https://acme.jobs.personio.com/search.json",
        status_code=status,
        is_reusable=True,
    )
    httpx_mock.add_response(
        url="https://acme.jobs.personio.com/api/careers/jobs/list/",
        text=json.dumps(body),
    )
    with pytest.raises(ScraperError, match=str(status)) as exc_info:
        PersonioScraper("acme").fetch()
    assert not isinstance(exc_info.value, CompanyNotFoundError)


@pytest.mark.parametrize("status", [403, 429])
def test_personio_empty_list_beside_a_blocked_path_is_an_error(
    httpx_mock, status
) -> None:
    httpx_mock.add_response(url="https://acme.jobs.personio.com/search.json", json=[])
    httpx_mock.add_response(
        url="https://acme.jobs.personio.com/api/careers/jobs/list/",
        status_code=status,
        is_reusable=True,
    )
    with pytest.raises(ScraperError, match=str(status)) as exc_info:
        PersonioScraper("acme").fetch()
    assert not isinstance(exc_info.value, CompanyNotFoundError)


def test_personio_empty_careers_api_envelope_is_empty(httpx_mock) -> None:
    httpx_mock.add_response(
        url="https://acme.jobs.personio.com/search.json", status_code=404
    )
    httpx_mock.add_response(
        url="https://acme.jobs.personio.com/api/careers/jobs/list/",
        json={"success": True, "data": []},
    )
    assert PersonioScraper("acme").fetch() == []


_PERSONIO_FEED = """<?xml version="1.0" encoding="UTF-8"?>
<workzag-jobs>
<position>
  <id>1</id>
  <name>Designer</name>
  <createdAt>2026-09-22T09:54:27+02:00</createdAt>
  <jobDescriptions>
    <jobDescription>
      <name>Your mission</name>
      <value><![CDATA[<p>Design things.</p>]]></value>
    </jobDescription>
    <jobDescription>
      <name>Your profile</name>
      <value><![CDATA[<ul><li>Taste</li><li>Craft</li></ul>]]></value>
    </jobDescription>
  </jobDescriptions>
</position>
</workzag-jobs>"""


def test_personio_reads_descriptions_from_the_feed(httpx_mock) -> None:
    httpx_mock.add_response(
        url="https://acme.jobs.personio.com/search.json",
        json=[{"id": 1, "name": "Designer"}, {"id": 2, "name": "PM"}],
    )
    httpx_mock.add_response(url="https://acme.jobs.personio.com/xml", text=_PERSONIO_FEED)
    httpx_mock.add_response(
        url="https://acme.jobs.personio.com/job/2",
        text='<div class="page_jobDescription_x1"><p>Plan the roadmap.</p></div>',
    )

    jobs = {job.ats_id: job for job in PersonioScraper("acme").fetch()}

    assert jobs["1"].description == "Your mission\nDesign things.\n\nYour profile\nTaste\nCraft"
    assert jobs["1"].posted_at == datetime(2026, 9, 22, 7, 54, 27, tzinfo=UTC)
    assert jobs["1"].posted_at.tzinfo is UTC
    # Missing from the feed: read from its page.
    assert jobs["2"].description == "Plan the roadmap."
    assert jobs["2"].posted_at is None
    assert [r.url.path for r in httpx_mock.get_requests() if r.url.path.startswith("/job/")] == ["/job/2"]


def test_personio_keeps_the_level_a_job_states(httpx_mock) -> None:
    """The feed's code, the same in every language, comes before the listing's label."""
    httpx_mock.add_response(
        url="https://acme.jobs.personio.com/search.json",
        json=[
            {"id": 1, "name": "Designer", "seniority": "Berufseinstieg"},
            {"id": 2, "name": "PM", "seniority": "Berufserfahren"},
            {"id": 3, "name": "Cook", "seniority": ""},
        ],
    )
    stated = "<seniority>entry-level</seniority><yearsOfExperience>lt-1</yearsOfExperience></position>"
    httpx_mock.add_response(
        url="https://acme.jobs.personio.com/xml", text=_PERSONIO_FEED.replace("</position>", stated)
    )

    jobs = {job.ats_id: job for job in PersonioScraper("acme", include_descriptions=False).fetch()}

    assert jobs["1"].raw == {"seniority": "entry-level", "yearsOfExperience": "lt-1"}
    assert jobs["2"].raw == {"seniority": "Berufserfahren"}
    assert jobs["3"].raw is None


def test_personio_reads_dates_from_the_feed_without_descriptions(httpx_mock, monkeypatch) -> None:
    def parsed(fragment: str) -> str:
        raise AssertionError("descriptions are not read")

    monkeypatch.setattr("ats_scrapers.scrapers.personio._html_text", parsed)
    httpx_mock.add_response(
        url="https://acme.jobs.personio.com/search.json", json=[{"id": 1, "name": "Designer"}]
    )
    httpx_mock.add_response(url="https://acme.jobs.personio.com/xml", text=_PERSONIO_FEED)

    [job] = PersonioScraper("acme", include_descriptions=False).fetch()

    assert job.posted_at == datetime(2026, 9, 22, 7, 54, 27, tzinfo=UTC)
    assert job.description is None


@pytest.mark.parametrize(
    "feed", [{"status_code": 404}, {"text": "<html>not a feed"}], ids=["missing", "broken"]
)
def test_personio_without_a_usable_feed_reads_each_page(httpx_mock, feed) -> None:
    httpx_mock.add_response(
        url="https://acme.jobs.personio.com/search.json", json=[{"id": 1, "name": "Designer"}]
    )
    httpx_mock.add_response(url="https://acme.jobs.personio.com/xml", **feed)
    httpx_mock.add_response(
        url="https://acme.jobs.personio.com/job/1",
        text='<div class="page_jobDescription_x1"><p>Design things.</p></div>',
    )

    [job] = PersonioScraper("acme").fetch()

    assert job.description == "Design things."


def test_personio_accepts_full_url(httpx_mock) -> None:
    httpx_mock.add_response(
        url="https://custom.example.com/search.json",
        json=[{"id": 1, "name": "Engineer"}],
    )
    jobs = PersonioScraper("https://custom.example.com").fetch()
    assert len(jobs) == 1


# --- Mercor: covered in test_mercor.py --------------------------------------

# --- Gem ---------------------------------------------------------------------

def test_gem_parses_jobpostings(httpx_mock) -> None:
    # The scraper hits the GraphQL endpoint twice: once for the list
    # (``JobBoardList``) and once for the batched detail enrichment
    # (``ExternalJobPostingQuery``). The list mock below is the only one
    # that matters for this test; the detail call is tolerated by the
    # module-level ``assert_all_requests_were_expected=False`` mark.
    httpx_mock.add_response(
        url="https://jobs.gem.com/api/public/graphql/batch",
        json=[
            {
                "data": {
                    "oatsExternalJobPostings": {
                        "jobPostings": [
                            {
                                "id": "internal-id",
                                "extId": "ext-1",
                                "title": "ML Engineer",
                                "locations": [
                                    {"city": "San Francisco", "isoCountry": "USA"}
                                ],
                            }
                        ]
                    }
                }
            }
        ],
    )
    httpx_mock.add_response(method="HEAD", url="https://jobs.gem.com/acme")
    jobs = GemScraper("acme").fetch()
    assert jobs[0].title == "ML Engineer"
    assert jobs[0].location == "San Francisco, USA"
    assert str(jobs[0].url) == "https://jobs.gem.com/acme/ext-1"


def test_gem_company_not_found(httpx_mock) -> None:
    httpx_mock.add_response(
        url="https://jobs.gem.com/api/public/graphql/batch",
        json=[{"errors": [{"message": "Board not found"}], "data": None}],
    )
    with pytest.raises(CompanyNotFoundError):
        GemScraper("ghost").fetch()


def test_gem_empty_response(httpx_mock) -> None:
    httpx_mock.add_response(
        url="https://jobs.gem.com/api/public/graphql/batch",
        json=[{"data": {"oatsExternalJobPostings": {"jobPostings": []}}}],
    )
    assert GemScraper("empty").fetch() == []


# --- Workday -----------------------------------------------------------------

def test_workday_parses_url_and_paginates(httpx_mock) -> None:
    api = "https://accenture.wd103.myworkdayjobs.com/wday/cxs/accenture/accenturecareers/jobs"
    page_one_postings = [
        {
            "title": f"Job {i}",
            "externalPath": f"/job/{i}",
            "locationsText": "Worldwide",
            "bulletFields": [f"R{i}"],
            "postedOn": "Posted Yesterday",
        }
        for i in range(20)
    ]
    # First response carries `total` so the async planner knows how many
    # extra pages to fan out.
    httpx_mock.add_response(
        url=api, json={"jobPostings": page_one_postings, "total": 21}
    )
    httpx_mock.add_response(
        url=api,
        json={
            "jobPostings": [
                {
                    "title": "Last One",
                    "externalPath": "/job/99",
                    "locationsText": "NYC",
                    "bulletFields": ["R99"],
                }
            ],
            "total": 21,
        },
    )
    jobs = WorkdayScraper(
        "https://accenture.wd103.myworkdayjobs.com/accenturecareers"
    ).fetch()
    assert len(jobs) == 21
    titles = {j.title for j in jobs}
    assert "Last One" in titles
    assert jobs[0].ats_id == (
        "accenture.wd103.myworkdayjobs.com/job/0"
    )


@pytest.mark.parametrize(
    ("label", "day"),
    [
        ("Posted Today", "2026-11-28"),
        ("Posted Yesterday", "2026-11-27"),
        ("Posted 1 Day Ago", "2026-11-27"),
        ("Posted 12 Days Ago", "2026-11-16"),
        ("Posted 30+ Days Ago", None),
        ("", None),
        (None, None),
    ],
)
def test_workday_listing_date_counts_back_from_the_utc_day(label, day) -> None:
    from datetime import datetime, timedelta, timezone

    from ats_scrapers.scrapers.workday import _listing_posted_day

    # 00:30 in Zurich is still the 28th in UTC.
    now = datetime(2026, 11, 29, 0, 30, tzinfo=timezone(timedelta(hours=1)))
    posted = _listing_posted_day(label, now)
    assert (posted.isoformat() if posted else None) == (f"{day}T00:00:00+00:00" if day else None)


def test_workday_listing_sets_an_approximate_posting_date(httpx_mock) -> None:
    from datetime import UTC, datetime, timedelta

    api = "https://acme.wd1.myworkdayjobs.com/wday/cxs/acme/External/jobs"
    postings = [
        {"title": "New", "externalPath": "/job/New_R1", "bulletFields": ["R1"], "postedOn": "Posted 3 Days Ago"},
        {"title": "Old", "externalPath": "/job/Old_R2", "bulletFields": ["R2"], "postedOn": "Posted 30+ Days Ago"},
    ]
    httpx_mock.add_response(url=api, json={"jobPostings": postings, "total": 2})

    jobs = {
        job.title: job
        for job in WorkdayScraper(
            "https://acme.wd1.myworkdayjobs.com/External", include_descriptions=False,
        ).fetch()
    }

    day = jobs["New"].fetched_at.date() - timedelta(days=3)
    assert jobs["New"].posted_at == datetime(day.year, day.month, day.day, tzinfo=UTC)
    assert jobs["New"].raw["postedOn"] == "Posted 3 Days Ago"
    assert jobs["Old"].posted_at is None
    assert jobs["Old"].raw["postedOn"] == "Posted 30+ Days Ago"


def test_workday_detail_date_replaces_the_listing_date(httpx_mock) -> None:
    from datetime import UTC, datetime

    base = "https://acme.wd1.myworkdayjobs.com/wday/cxs/acme/External"
    httpx_mock.add_response(url=f"{base}/jobs", json={"total": 1, "jobPostings": [
        {"title": "New", "externalPath": "/job/New_R1", "bulletFields": ["R1"], "postedOn": "Posted 3 Days Ago"},
    ]})
    httpx_mock.add_response(url=f"{base}/job/New_R1", json={"jobPostingInfo": {
        "jobDescription": "Build.", "startDate": "2026-01-05",
    }})

    (job,) = WorkdayScraper("https://acme.wd1.myworkdayjobs.com/External").fetch()

    assert job.posted_at == datetime(2026, 1, 5, tzinfo=UTC)
    assert job.raw["postedOn"] == "Posted 3 Days Ago"
    assert job.raw["startDate"] == "2026-01-05"


def test_workday_dedupes_overlapping_pages(httpx_mock) -> None:
    """Concurrent paginated fetches can return the same job twice when the
    underlying listing shifts. Dedup must collapse them to a single Job."""
    api = "https://acme.wd1.myworkdayjobs.com/wday/cxs/acme/External/jobs"
    page_one = [
        {"title": f"Job {i}", "externalPath": f"/job/{i}", "bulletFields": [f"R{i}"]}
        for i in range(20)
    ]
    # Second page repeats the last 5 of page one (R15..R19) and adds 5 new
    page_two = [
        {"title": f"Job {i}", "externalPath": f"/job/{i}", "bulletFields": [f"R{i}"]}
        for i in range(15, 25)
    ]
    httpx_mock.add_response(url=api, json={"jobPostings": page_one, "total": 25})
    httpx_mock.add_response(url=api, json={"jobPostings": page_two, "total": 25})

    jobs = WorkdayScraper("https://acme.wd1.myworkdayjobs.com/External").fetch()
    ats_ids = [j.ats_id for j in jobs]
    assert len(jobs) == 25
    assert len(set(ats_ids)) == 25  # no duplicates
    assert ats_ids == sorted(
        ats_ids,
        key=lambda value: int(value.rsplit("/", 1)[-1]),
    )


def test_workday_short_response_returns_only_first_page(httpx_mock) -> None:
    api = "https://acme.wd1.myworkdayjobs.com/wday/cxs/acme/External/jobs"
    httpx_mock.add_response(
        url=api,
        json={
            "jobPostings": [
                {"title": "Only", "externalPath": "/job/1", "bulletFields": ["R1"]}
            ],
            "total": 1,
        },
    )
    jobs = WorkdayScraper("https://acme.wd1.myworkdayjobs.com/External").fetch()
    assert len(jobs) == 1
    assert jobs[0].title == "Only"


def test_workday_uses_configured_company_name(httpx_mock) -> None:
    api = "https://acme.wd1.myworkdayjobs.com/wday/cxs/acme/External/jobs"
    httpx_mock.add_response(
        url=api,
        json={
            "jobPostings": [
                {"title": "Only", "externalPath": "/job/1", "bulletFields": ["R1"]}
            ],
            "total": 1,
        },
    )

    jobs = WorkdayScraper(
        "https://acme.wd1.myworkdayjobs.com/External",
        company_name="Acme Health",
    ).fetch()

    assert jobs[0].company == "Acme Health"
    assert jobs[0].ats_id == "acme.wd1.myworkdayjobs.com/job/1"


def test_workday_uses_external_path_when_bullet_fields_start_with_location(
    httpx_mock,
) -> None:
    api = "https://minor.wd102.myworkdayjobs.com/wday/cxs/minor/careers/jobs"
    httpx_mock.add_response(
        url=api,
        json={
            "jobPostings": [
                {
                    "title": "Complex F&B Manager",
                    "externalPath": (
                        "/job/Bnh-nh-Vietnam/"
                        "Complex-F-B-Manager_JR109533"
                    ),
                    "locationsText": "Bình Định, Vietnam",
                    "bulletFields": [
                        "Bình Định, Vietnam",
                        "JR109533",
                        "Anantara Quy Nhon Villas",
                    ],
                },
                {
                    "title": "Restaurant Manager",
                    "externalPath": (
                        "/job/Bnh-nh-Vietnam/"
                        "Restaurant-Manager_JR109534"
                    ),
                    "locationsText": "Bình Định, Vietnam",
                    "bulletFields": [
                        "Bình Định, Vietnam",
                        "JR109534",
                        "Anantara Quy Nhon Villas",
                    ],
                },
            ],
            "total": 2,
        },
    )

    jobs = WorkdayScraper(
        "https://minor.wd102.myworkdayjobs.com/careers",
        include_descriptions=False,
    ).fetch()

    assert [job.ats_id for job in jobs] == [
        (
            "minor.wd102.myworkdayjobs.com/job/Bnh-nh-Vietnam/"
            "Complex-F-B-Manager_JR109533"
        ),
        (
            "minor.wd102.myworkdayjobs.com/job/Bnh-nh-Vietnam/"
            "Restaurant-Manager_JR109534"
        ),
    ]
    assert [job.requisition_id for job in jobs] == [
        "JR109533",
        "JR109534",
    ]


def test_workday_scopes_job_ids_to_tenant(httpx_mock) -> None:
    first_api = (
        "https://first.wd1.myworkdayjobs.com/"
        "wday/cxs/first/external/jobs"
    )
    second_api = (
        "https://second.wd1.myworkdayjobs.com/"
        "wday/cxs/second/external/jobs"
    )
    posting = {
        "title": "Engineer",
        "externalPath": "/job/USA/Engineer_R-1",
        "bulletFields": ["R-1"],
    }
    httpx_mock.add_response(
        url=first_api,
        json={"jobPostings": [posting], "total": 1},
    )
    httpx_mock.add_response(
        url=second_api,
        json={"jobPostings": [posting], "total": 1},
    )

    first = WorkdayScraper(
        "https://first.wd1.myworkdayjobs.com/external",
        include_descriptions=False,
    ).fetch()[0]
    second = WorkdayScraper(
        "https://second.wd1.myworkdayjobs.com/external",
        include_descriptions=False,
    ).fetch()[0]

    assert first.ats_id == "first.wd1.myworkdayjobs.com/job/USA/Engineer_R-1"
    assert second.ats_id == "second.wd1.myworkdayjobs.com/job/USA/Engineer_R-1"
    assert first.global_id != second.global_id


def test_workday_scopes_job_ids_to_instance(httpx_mock) -> None:
    posting = {
        "title": "Engineer",
        "externalPath": "/job/USA/Engineer_R-1",
        "bulletFields": ["R-1"],
    }
    for instance in ("wd1", "wd5"):
        httpx_mock.add_response(
            url=(
                f"https://acme.{instance}.myworkdayjobs.com/"
                "wday/cxs/acme/external/jobs"
            ),
            json={"jobPostings": [posting], "total": 1},
        )

    first = WorkdayScraper(
        "https://acme.wd1.myworkdayjobs.com/external",
        include_descriptions=False,
    ).fetch()[0]
    second = WorkdayScraper(
        "https://acme.wd5.myworkdayjobs.com/external",
        include_descriptions=False,
    ).fetch()[0]

    assert first.ats_id != second.ats_id
    assert first.global_id != second.global_id


def test_workday_gives_one_id_to_a_posting_listed_on_two_sites(
    httpx_mock,
) -> None:
    """The second career site adds a counter to the path of the same posting."""
    httpx_mock.add_response(
        url="https://acme.wd1.myworkdayjobs.com/wday/cxs/acme/External/jobs",
        json={
            "jobPostings": [
                {
                    "title": "Engineer",
                    "externalPath": "/job/USA/Engineer_R2613747",
                    "bulletFields": ["R2613747"],
                }
            ],
            "total": 1,
        },
    )
    httpx_mock.add_response(
        url="https://acme.wd1.myworkdayjobs.com/wday/cxs/acme/Campus/jobs",
        json={
            "jobPostings": [
                {
                    "title": "Engineer",
                    "externalPath": "/job/USA/Engineer_R2613747-1",
                    "bulletFields": ["USA", "R2613747"],
                }
            ],
            "total": 1,
        },
    )

    first = WorkdayScraper(
        "https://acme.wd1.myworkdayjobs.com/External",
        include_descriptions=False,
    ).fetch()[0]
    second = WorkdayScraper(
        "https://acme.wd1.myworkdayjobs.com/Campus",
        include_descriptions=False,
    ).fetch()[0]

    assert first.ats_id == "acme.wd1.myworkdayjobs.com/job/USA/Engineer_R2613747"
    assert second.ats_id == first.ats_id
    assert second.requisition_id == first.requisition_id == "R2613747"
    # The link stays the one the site serves, counter included.
    assert str(second.url) == (
        "https://acme.wd1.myworkdayjobs.com/Campus/job/USA/Engineer_R2613747-1"
    )


def test_workday_keeps_a_path_suffix_no_bullet_field_explains(
    httpx_mock,
) -> None:
    api = "https://acme.wd1.myworkdayjobs.com/wday/cxs/acme/External/jobs"
    httpx_mock.add_response(
        url=api,
        json={
            "jobPostings": [
                {
                    # The bullet field is a place, so nothing says that
                    # ``-1`` is a counter and not part of the id.
                    "title": "Nurse",
                    "externalPath": "/job/Troy-MI/Nurse_R123-1",
                    "bulletFields": ["Troy, MI"],
                },
                {
                    # The bullet field is the whole token: no counter here.
                    "title": "Analyst",
                    "externalPath": "/job/USA/Analyst_R-2026-12",
                    "bulletFields": ["R-2026-12"],
                },
                {
                    "title": "Clerk",
                    "externalPath": "/job/USA/Clerk_R-7",
                },
            ],
            "total": 3,
        },
    )

    jobs = WorkdayScraper(
        "https://acme.wd1.myworkdayjobs.com/External",
        include_descriptions=False,
    ).fetch()

    assert [(job.ats_id, job.requisition_id) for job in jobs] == [
        ("acme.wd1.myworkdayjobs.com/job/Troy-MI/Nurse_R123-1", None),
        ("acme.wd1.myworkdayjobs.com/job/USA/Analyst_R-2026-12", "R-2026-12"),
        ("acme.wd1.myworkdayjobs.com/job/USA/Clerk_R-7", None),
    ]


def test_workday_requisition_id_ignores_embedded_title_metadata(
    httpx_mock,
) -> None:
    api = "https://acme.wd1.myworkdayjobs.com/wday/cxs/acme/External/jobs"
    httpx_mock.add_response(
        url=api,
        json={
            "jobPostings": [
                {
                    "title": "Senior Software Engineer",
                    "externalPath": (
                        "/job/USA/Senior_Software_Engineer_"
                        "Acme_Corporation_REQ-2026-0042"
                    ),
                    "bulletFields": [
                        (
                            "Senior_Software_Engineer_"
                            "Acme_Corporation_REQ-2026-0042"
                        ),
                        "Senior_Software_Engineer",
                        "Acme_Corporation",
                        "REQ-2026-0042",
                    ],
                },
            ],
            "total": 1,
        },
    )

    job = WorkdayScraper(
        "https://acme.wd1.myworkdayjobs.com/External",
        include_descriptions=False,
    ).fetch()[0]

    assert job.requisition_id == "REQ-2026-0042"


def test_workday_skips_only_rows_without_a_valid_external_path(
    httpx_mock,
) -> None:
    api = "https://acme.wd1.myworkdayjobs.com/wday/cxs/acme/External/jobs"
    httpx_mock.add_response(
        url=api,
        json={
            "jobPostings": [
                {"title": "Missing", "bulletFields": ["R-0"]},
                {
                    "title": "Valid",
                    "externalPath": "/job/USA/Valid_R-1",
                    "bulletFields": ["R-1"],
                },
                {
                    "title": "Malformed",
                    "externalPath": "/not-a-job/R-2",
                    "bulletFields": ["R-2"],
                },
            ],
            "total": 3,
        },
    )

    jobs = WorkdayScraper(
        "https://acme.wd1.myworkdayjobs.com/External",
        include_descriptions=False,
    ).fetch()

    assert [job.title for job in jobs] == ["Valid"]


def test_workday_invalid_url_raises() -> None:
    with pytest.raises(ScraperError, match="Workday URL"):
        WorkdayScraper("https://example.com").fetch()


def test_workday_resolves_n_locations_rollup(httpx_mock) -> None:
    """When ``locationsText`` is the 'N Locations' rollup, the search API
    doesn't include the actual list — we have to fetch the per-job detail
    endpoint to get them. This was the bug behind 31k Workday rows
    collapsing to placeholder strings like '2 Locations'."""
    api = "https://acme.wd1.myworkdayjobs.com/wday/cxs/acme/External/jobs"
    httpx_mock.add_response(
        url=api,
        json={
            "jobPostings": [
                {
                    "title": "Engineer",
                    "externalPath": "/job/USA-NY-NYC/Engineer_R-1",
                    "locationsText": "2 Locations",
                    "bulletFields": ["R-1"],
                },
                # A regular single-location job — must be left alone.
                {
                    "title": "Manager",
                    "externalPath": "/job/USA-CA-SF/Manager_R-2",
                    "locationsText": "San Francisco, CA",
                    "bulletFields": ["R-2"],
                },
            ],
            "total": 2,
        },
    )
    # Detail endpoint for the rollup job — primary + additionalLocations.
    detail_url = (
        "https://acme.wd1.myworkdayjobs.com/wday/cxs/acme/External"
        "/job/USA-NY-NYC/Engineer_R-1"
    )
    httpx_mock.add_response(
        url=detail_url,
        json={
            "jobPostingInfo": {
                "jobDescription": "<p>Build internal platforms.</p>",
                "location": "USA - NY - New York",
                "additionalLocations": ["USA - CA - San Francisco"],
            }
        },
    )

    jobs = WorkdayScraper("https://acme.wd1.myworkdayjobs.com/External").fetch()
    by_title = {j.title: j.location for j in jobs}
    assert by_title["Engineer"] == "USA - NY - New York | USA - CA - San Francisco"
    engineer = next(j for j in jobs if j.title == "Engineer")
    assert [place.label for place in engineer.locations or []] == [
        "USA - NY - New York", "USA - CA - San Francisco",
    ]
    by_desc = {j.title: j.description for j in jobs}
    assert by_desc["Engineer"] == "Build internal platforms."
    # Single-location job location stays untouched even though the detail
    # enrichment now also attempts to hydrate descriptions for every row.
    assert by_title["Manager"] == "San Francisco, CA"
    assert by_desc["Manager"] is None


def test_workday_enriches_description_from_detail_endpoint(httpx_mock) -> None:
    api = "https://acme.wd1.myworkdayjobs.com/wday/cxs/acme/External/jobs"
    httpx_mock.add_response(
        url=api,
        json={
            "jobPostings": [
                {
                    "title": "Engineer",
                    "externalPath": "/job/USA/Engineer_R-1",
                    "locationsText": "New York, NY",
                    "bulletFields": ["R-1"],
                },
            ],
            "total": 1,
        },
    )
    httpx_mock.add_response(
        url="https://acme.wd1.myworkdayjobs.com/wday/cxs/acme/External/job/USA/Engineer_R-1",
        json={
            "jobPostingInfo": {
                "jobDescription": "<div><p>Build <strong>search</strong>.</p></div>",
                "startDate": "2026-08-23",
                "endDate": "2026-09-30",
            }
        },
    )

    jobs = WorkdayScraper("https://acme.wd1.myworkdayjobs.com/External").fetch()

    assert len(jobs) == 1
    assert jobs[0].description == "Build search."
    assert jobs[0].raw == {
        "bullet_fields": ["R-1"],
        "externalPath": "/job/USA/Engineer_R-1",
        "startDate": "2026-08-23",
        "endDate": "2026-09-30",
    }


def test_workday_rollup_resolution_failure_is_silent(httpx_mock) -> None:
    """If the detail fetch 404s or returns malformed JSON, listing fields
    are kept rather than crashing the whole scrape."""
    api = "https://acme.wd1.myworkdayjobs.com/wday/cxs/acme/External/jobs"
    httpx_mock.add_response(
        url=api,
        json={
            "jobPostings": [
                {
                    "title": "Engineer",
                    "externalPath": "/job/USA/Engineer_R-1",
                    "locationsText": "3 Locations",
                    "bulletFields": ["R-1"],
                },
            ],
            "total": 1,
        },
    )
    httpx_mock.add_response(
        url="https://acme.wd1.myworkdayjobs.com/wday/cxs/acme/External/job/USA/Engineer_R-1",
        status_code=404,
    )
    jobs = WorkdayScraper("https://acme.wd1.myworkdayjobs.com/External").fetch()
    assert len(jobs) == 1
    assert jobs[0].location == "3 Locations"  # original rollup kept
    assert jobs[0].locations is None
    assert jobs[0].country_iso is None
    assert jobs[0].description is None


# --- Avature: covered in test_avature.py ------------------------------------

# --- Phenom: covered in test_phenom.py --------------------------------------

# --- Oracle ------------------------------------------------------------------

def test_oracle_with_default_site(httpx_mock) -> None:
    """Oracle's response wraps jobs in `items[0].requisitionList`. The
    pagination params live INSIDE the `finder` string (not at the top level),
    and `expand=requisitionList` is required to get any actual postings."""
    base = "https://eeho.fa.us2.oraclecloud.com"
    api = f"{base}/hcmRestApi/resources/latest/recruitingCEJobRequisitions"
    httpx_mock.add_response(
        url=(
            f"{api}?onlyData=true"
            f"&finder=findReqs%3BsiteNumber%3DCX_1%2Climit%3D200%2Coffset%3D0"
            f"&expand=requisitionList.secondaryLocations"
        ),
        json={
            "items": [{
                "TotalJobsCount": 1,
                "requisitionList": [{
                    "Id": "001",
                    "Title": "DBA",
                    "PrimaryLocation": "Redwood Shores",
                    "PostedDate": "2026-03-01T00:00:00Z",
                }],
            }]
        },
    )
    jobs = OracleScraper(
        base,
        company_name="Oracle Test Tenant",
        include_descriptions=False,
    ).fetch()
    assert jobs[0].title == "DBA"
    assert jobs[0].location == "Redwood Shores"
    assert jobs[0].company == "Oracle Test Tenant"
    assert jobs[0].ats_id == "eeho.fa.us2.oraclecloud.com:001"
    assert jobs[0].global_id == "oracle:eeho.fa.us2.oraclecloud.com:001"
    assert jobs[0].raw is not None
    assert jobs[0].raw["oracle_id"] == "001"


def test_oracle_scopes_job_ids_to_tenant_not_site() -> None:
    item = {"Id": "1071", "Title": "Finance Manager"}
    acme = OracleScraper(
        "https://acme.fa.em2.oraclecloud.com",
        include_descriptions=False,
    )
    other = OracleScraper(
        "https://other.fa.em2.oraclecloud.com",
        include_descriptions=False,
    )

    acme_english = acme._parse_job(
        item,
        "https://acme.fa.em2.oraclecloud.com",
        "CX_1",
    )
    acme_french = acme._parse_job(
        item,
        "https://acme.fa.em2.oraclecloud.com",
        "CX_2",
    )
    other_job = other._parse_job(
        item,
        "https://other.fa.em2.oraclecloud.com",
        "CX_1",
    )

    assert acme_english.ats_id == acme_french.ats_id
    assert acme_english.ats_id != other_job.ats_id


def test_oracle_enriches_single_page_job_with_raw_source_id(httpx_mock) -> None:
    base = "https://eeho.fa.us2.oraclecloud.com"
    listing_api = (
        f"{base}/hcmRestApi/resources/latest/recruitingCEJobRequisitions"
    )
    detail_api = (
        f"{base}/hcmRestApi/resources/latest/"
        "recruitingCEJobRequisitionDetails"
    )
    httpx_mock.add_response(
        url=(
            f"{listing_api}?onlyData=true"
            f"&finder=findReqs%3BsiteNumber%3DCX_1%2Climit%3D200%2Coffset%3D0"
            f"&expand=requisitionList.secondaryLocations"
        ),
        json={
            "items": [{
                "TotalJobsCount": 1,
                "requisitionList": [{"Id": "001", "Title": "DBA"}],
            }]
        },
    )
    httpx_mock.add_response(
        url=f"{detail_api}?finder=ById%3BId%3D001&onlyData=true",
        json={
            "items": [{
                "ExternalDescriptionStr": "<p>Maintain databases.</p>",
                "ContractType": "Fixed term",
                "ExternalResponsibilitiesStr": "<p>Ship backups.</p>",
            }]
        },
    )

    [job] = OracleScraper(base).fetch()

    assert job.description == "Maintain databases.\n\n\nShip backups."
    assert job.engagement_type == "fixed_term" and job.raw["ContractType"] == "Fixed term"


def test_oracle_detail_replaces_listing_short_description(httpx_mock) -> None:
    """``ShortDescriptionStr`` is a teaser; the detail record carries
    the advert and must replace it when enrichment is on."""
    base = "https://acme.fa.us2.oraclecloud.com"
    listing_api = (
        f"{base}/hcmRestApi/resources/latest/recruitingCEJobRequisitions"
    )
    detail_api = (
        f"{base}/hcmRestApi/resources/latest/"
        "recruitingCEJobRequisitionDetails"
    )
    httpx_mock.add_response(
        url=(
            f"{listing_api}?onlyData=true"
            f"&finder=findReqs%3BsiteNumber%3DCX_1%2Climit%3D200%2Coffset%3D0"
            f"&expand=requisitionList.secondaryLocations"
        ),
        json={
            "items": [{
                "TotalJobsCount": 2,
                "requisitionList": [
                    {
                        "Id": "001",
                        "Title": "DBA",
                        "ShortDescriptionStr": "<p>One-line summary.</p>",
                    },
                    {
                        "Id": "002",
                        "Title": "Analyst",
                        "ShortDescriptionStr": "<p>Another summary.</p>",
                    },
                ],
            }]
        },
    )
    httpx_mock.add_response(
        url=f"{detail_api}?finder=ById%3BId%3D001&onlyData=true",
        json={
            "items": [{
                "ShortDescriptionStr": "<p>One-line summary.</p>",
                "ExternalDescriptionStr": "<p>Maintain databases.</p>",
                "ExternalResponsibilitiesStr": "<p>Ship backups.</p>",
            }]
        },
    )
    # A detail record with no external sections keeps the listing text.
    httpx_mock.add_response(
        url=f"{detail_api}?finder=ById%3BId%3D002&onlyData=true",
        json={"items": [{"ShortDescriptionStr": "<p>Another summary.</p>"}]},
    )

    jobs = OracleScraper(base).fetch()

    assert [job.description for job in jobs] == [
        "Maintain databases.\n\n\nShip backups.",
        "Another summary.",
    ]


@pytest.mark.parametrize(
    "detail",
    [
        {"status_code": 404},
        {"text": "<html>not json</html>"},
        {"json": {"items": []}},
        {"json": {"items": [{
            "ExternalDescriptionStr": "<p></p>",
            "ExternalResponsibilitiesStr": " &nbsp; ",
            "ExternalQualificationsStr": None,
        }]}},
    ],
    ids=["detail-404", "detail-not-json", "detail-no-item", "detail-empty-html"],
)
def test_oracle_listing_summary_survives_an_unusable_detail(
    httpx_mock, detail: dict
) -> None:
    """The listing ``ShortDescriptionStr`` stays when the detail request
    fails or holds no text, including markup that strips to nothing."""
    base = "https://acme.fa.us2.oraclecloud.com"
    listing_api = (
        f"{base}/hcmRestApi/resources/latest/recruitingCEJobRequisitions"
    )
    detail_api = (
        f"{base}/hcmRestApi/resources/latest/"
        "recruitingCEJobRequisitionDetails"
    )
    httpx_mock.add_response(
        url=(
            f"{listing_api}?onlyData=true"
            f"&finder=findReqs%3BsiteNumber%3DCX_1%2Climit%3D200%2Coffset%3D0"
            f"&expand=requisitionList.secondaryLocations"
        ),
        json={
            "items": [{
                "TotalJobsCount": 1,
                "requisitionList": [{
                    "Id": "001",
                    "Title": "DBA",
                    "ShortDescriptionStr": "<p>One-line summary.</p>",
                }],
            }]
        },
    )
    httpx_mock.add_response(
        url=f"{detail_api}?finder=ById%3BId%3D001&onlyData=true", **detail
    )

    [job] = OracleScraper(base).fetch()

    assert job.description == "One-line summary."


def _oracle_single_job(httpx_mock, listing_item: dict, detail_item: dict) -> None:
    base = "https://acme.fa.us2.oraclecloud.com/hcmRestApi/resources/latest"
    httpx_mock.add_response(
        url=(
            f"{base}/recruitingCEJobRequisitions?onlyData=true"
            f"&finder=findReqs%3BsiteNumber%3DCX_1%2Climit%3D200%2Coffset%3D0"
            f"&expand=requisitionList.secondaryLocations"
        ),
        json={"items": [{"TotalJobsCount": 1, "requisitionList": [listing_item]}]},
    )
    httpx_mock.add_response(
        url=f"{base}/recruitingCEJobRequisitionDetails?finder=ById%3BId%3D001&onlyData=true",
        json={"items": [detail_item]},
    )


# A detail record as served for a posting whose page shows only the
# employer's "About us" and "About the team" sections.
_EMPLOYER_ONLY_DETAIL = {
    "Id": "001",
    "Title": "Consultant",
    "ExternalDescriptionStr": "",
    "ExternalResponsibilitiesStr": "",
    "ExternalQualificationsStr": "",
    "ShortDescriptionStr": "",
    "CorporateDescriptionStr": "<p>Acme runs 13 hospitals.</p>",
    "OrganizationDescriptionStr": "<p>The clinical team.</p>",
}


def test_oracle_posting_without_text_of_its_own_gives_the_employer_sections(
    httpx_mock,
) -> None:
    _oracle_single_job(httpx_mock, {"Id": "001", "Title": "Consultant"}, _EMPLOYER_ONLY_DETAIL)

    [job] = OracleScraper("https://acme.fa.us2.oraclecloud.com").fetch()

    assert job.description == "Acme runs 13 hospitals.\n\n\nThe clinical team."


def test_oracle_employer_sections_do_not_replace_the_postings_own_text(httpx_mock) -> None:
    detail = {**_EMPLOYER_ONLY_DETAIL, "ExternalDescriptionStr": "<p>See patients.</p>"}
    _oracle_single_job(httpx_mock, {"Id": "001", "Title": "Consultant"}, detail)

    [job] = OracleScraper("https://acme.fa.us2.oraclecloud.com").fetch()

    assert job.description == "See patients."


def test_oracle_employer_sections_do_not_replace_the_listing_summary(httpx_mock) -> None:
    listing = {"Id": "001", "Title": "Consultant", "ShortDescriptionStr": "<p>Clinic role.</p>"}
    _oracle_single_job(httpx_mock, listing, _EMPLOYER_ONLY_DETAIL)

    [job] = OracleScraper("https://acme.fa.us2.oraclecloud.com").fetch()

    assert job.description == "Clinic role."


def test_oracle_same_text_in_both_employer_sections_is_kept_once(httpx_mock) -> None:
    detail = {**_EMPLOYER_ONLY_DETAIL, "OrganizationDescriptionStr": "<p>Acme runs 13 hospitals.</p>"}
    _oracle_single_job(httpx_mock, {"Id": "001", "Title": "Consultant"}, detail)

    [job] = OracleScraper("https://acme.fa.us2.oraclecloud.com").fetch()

    assert job.description == "Acme runs 13 hospitals."


_ORACLE_DETAIL_URL = (
    "https://acme.fa.us2.oraclecloud.com/hcmRestApi/resources/latest/"
    "recruitingCEJobRequisitionDetails?finder=ById%3BId%3D{id}&onlyData=true"
)


def _oracle_listed(source_id: str = "001") -> Job:
    return Job(
        url=f"https://acme.fa.us2.oraclecloud.com/job/{source_id}",
        title="Consultant",
        company="Acme",
        ats_type=ATSType.ORACLE,
        ats_id=f"acme.fa.us2.oraclecloud.com:{source_id}",
        raw={"oracle_id": source_id},
    )


def test_oracle_get_description_reads_the_posting_and_its_fields(httpx_mock) -> None:
    httpx_mock.add_response(
        url=_ORACLE_DETAIL_URL.format(id="001"),
        json={"items": [{
            "ExternalDescriptionStr": "<p>Run the ward.</p>",
            "ContractType": "Fixed term",
        }]},
    )
    job = _oracle_listed()

    text = OracleScraper("https://acme.fa.us2.oraclecloud.com").get_description(job)

    assert text == "Run the ward."
    assert job.description is None
    assert job.raw["ContractType"] == "Fixed term"


def test_oracle_get_description_gives_the_employer_sections(httpx_mock) -> None:
    httpx_mock.add_response(
        url=_ORACLE_DETAIL_URL.format(id="001"), json={"items": [_EMPLOYER_ONLY_DETAIL]}
    )

    text = OracleScraper("https://acme.fa.us2.oraclecloud.com").get_description(_oracle_listed())

    assert text == "Acme runs 13 hospitals.\n\n\nThe clinical team."


@pytest.mark.parametrize(
    "payload",
    [
        {"items": [{"ExternalDescriptionStr": "<p></p>", "CorporateDescriptionStr": ""}]},
        {"items": []},
    ],
    ids=["without-text", "no-longer-posted"],
)
def test_oracle_get_description_without_text_is_none(httpx_mock, payload) -> None:
    httpx_mock.add_response(url=_ORACLE_DETAIL_URL.format(id="001"), json=payload)

    scraper = OracleScraper("https://acme.fa.us2.oraclecloud.com")

    assert scraper.get_description(_oracle_listed()) is None


def test_oracle_get_description_raises_when_the_detail_cannot_be_read(
    httpx_mock, monkeypatch
) -> None:
    """A failed read is not a posting without text: the caller must be able
    to tell them apart."""
    sleeps: list[float] = []
    monkeypatch.setattr("ats_scrapers.scrapers.oracle.time.sleep", sleeps.append)
    httpx_mock.add_response(
        url=_ORACLE_DETAIL_URL.format(id="001"), status_code=503, headers={"Retry-After": "4"}
    )
    httpx_mock.add_response(url=_ORACLE_DETAIL_URL.format(id="001"), status_code=429)
    httpx_mock.add_exception(httpx.ConnectError("refused"), url=_ORACLE_DETAIL_URL.format(id="001"))

    with pytest.raises(ScraperError, match="3 attempts"):
        OracleScraper("https://acme.fa.us2.oraclecloud.com").get_description(_oracle_listed())
    assert sleeps == [4.0, 3.0]


def test_oracle_get_description_waits_at_most_30_seconds(httpx_mock, monkeypatch) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr("ats_scrapers.scrapers.oracle.time.sleep", sleeps.append)
    httpx_mock.add_response(
        url=_ORACLE_DETAIL_URL.format(id="001"), status_code=429, headers={"Retry-After": "45"}
    )
    httpx_mock.add_response(url=_ORACLE_DETAIL_URL.format(id="001"), json={"items": []})

    OracleScraper("https://acme.fa.us2.oraclecloud.com").get_description(_oracle_listed())

    assert sleeps == [30.0]


def test_oracle_get_description_asked_to_wait_past_a_minute_fails_at_once(
    httpx_mock, monkeypatch
) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr("ats_scrapers.scrapers.oracle.time.sleep", sleeps.append)
    httpx_mock.add_response(
        url=_ORACLE_DETAIL_URL.format(id="001"), status_code=429, headers={"Retry-After": "61"}
    )

    with pytest.raises(ScraperError, match="retry after 61s"):
        OracleScraper("https://acme.fa.us2.oraclecloud.com").get_description(_oracle_listed())
    assert sleeps == []
    assert len(httpx_mock.get_requests()) == 1


def _oracle_routes(monkeypatch, answers: dict[str | None, list[object]]) -> list[str | None]:
    """Detail clients that answer per route from ``answers``; the routes used,
    in order. ``""`` is a direct connection, which leaves the environment aside."""
    used: list[str | None] = []

    class Client:
        def __init__(self, proxy: str | None, trust_env: bool = True, **kwargs: object) -> None:
            self.proxy = proxy or ("" if not trust_env else None)

        def get(self, url: str) -> httpx.Response:
            used.append(self.proxy)
            answer = answers[self.proxy].pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer  # type: ignore[return-value]

        def close(self) -> None:
            pass

    monkeypatch.setattr("ats_scrapers.scrapers.oracle.httpx.Client", Client)
    return used


@pytest.mark.parametrize(
    "refusal",
    [
        httpx.Response(429, headers={"Retry-After": "3600"}),
        httpx.Response(503),
        httpx.ConnectError("proxy refused the connection"),
    ],
    ids=["rate-limit", "server-error", "network"],
)
def test_oracle_get_description_moves_a_refused_detail_to_the_next_route(
    monkeypatch, refusal
) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr("ats_scrapers.scrapers.oracle.time.sleep", sleeps.append)
    detail = {"items": [{"ExternalDescriptionStr": "Run the ward."}]}
    used = _oracle_routes(monkeypatch, {
        "http://a.test:1": [refusal],
        "http://b.test:1": [httpx.Response(200, json=detail), httpx.Response(200, json=detail)],
    })
    scraper = OracleScraper("https://acme.fa.us2.oraclecloud.com", proxy="http://a.test:1")
    scraper.retry_routes = ["http://b.test:1", ""]

    assert scraper.get_description(_oracle_listed("001")) == "Run the ward."
    assert scraper.get_description(_oracle_listed("002")) == "Run the ward."

    # The next detail stays on the route that answered.
    assert used == ["http://a.test:1", "http://b.test:1", "http://b.test:1"]
    assert sleeps == []


def test_oracle_detail_reads_take_the_routes_in_turn(monkeypatch) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr("ats_scrapers.scrapers.oracle.time.sleep", sleeps.append)
    used = _oracle_routes(monkeypatch, {
        "http://a.test:1": [httpx.Response(503)],
        "": [httpx.Response(503)],
        "http://b.test:1": [httpx.Response(503)],
    })
    scraper = OracleScraper("https://acme.fa.us2.oraclecloud.com", proxy="http://a.test:1")
    scraper.retry_routes = ["", "http://a.test:1", "http://b.test:1"]

    with pytest.raises(ScraperError, match="3 attempts"):
        scraper.get_description(_oracle_listed())

    assert used == ["http://a.test:1", "", "http://b.test:1"]
    assert sleeps == []


def test_oracle_get_description_retries_a_transient_failure(httpx_mock, monkeypatch) -> None:
    monkeypatch.setattr("ats_scrapers.scrapers.oracle.time.sleep", lambda _: None)
    httpx_mock.add_exception(httpx.ReadTimeout("slow"), url=_ORACLE_DETAIL_URL.format(id="001"))
    httpx_mock.add_response(
        url=_ORACLE_DETAIL_URL.format(id="001"),
        json={"items": [{"ExternalDescriptionStr": "Run the ward."}]},
    )

    text = OracleScraper("https://acme.fa.us2.oraclecloud.com").get_description(_oracle_listed())

    assert text == "Run the ward."


@pytest.mark.parametrize("status", [400, 403])
def test_oracle_get_description_raises_on_a_refused_detail(httpx_mock, status) -> None:
    httpx_mock.add_response(url=_ORACLE_DETAIL_URL.format(id="001"), status_code=status)

    with pytest.raises(ScraperError, match=f"returned {status}"):
        OracleScraper("https://acme.fa.us2.oraclecloud.com").get_description(_oracle_listed())
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.parametrize(
    "body",
    [{"text": "<html>Maintenance</html>"}, {"json": {"title": "Error"}}, {"json": {"items": [None]}}],
    ids=["not-json", "no-items", "no-requisition"],
)
def test_oracle_get_description_raises_on_an_unreadable_answer(httpx_mock, body) -> None:
    httpx_mock.add_response(url=_ORACLE_DETAIL_URL.format(id="001"), **body)

    with pytest.raises(ScraperError, match="unreadable body"):
        OracleScraper("https://acme.fa.us2.oraclecloud.com").get_description(_oracle_listed())


@pytest.mark.parametrize(
    "error",
    [httpx.DecodingError("bad gzip"), httpx.TooManyRedirects("loop")],
    ids=["undecodable", "redirect-loop"],
)
def test_oracle_get_description_raises_on_a_request_error(httpx_mock, error) -> None:
    httpx_mock.add_exception(error, url=_ORACLE_DETAIL_URL.format(id="001"))

    with pytest.raises(ScraperError, match=type(error).__name__):
        OracleScraper("https://acme.fa.us2.oraclecloud.com").get_description(_oracle_listed())
    assert len(httpx_mock.get_requests()) == 1


def _oracle_detail_answer(request: httpx.Request) -> httpx.Response:
    assert request.url.params["finder"] == "ById;Id=001"
    return httpx.Response(200, json={"items": [{"ExternalDescriptionStr": "Through the route."}]})


def test_oracle_get_description_sends_through_the_callers_transport() -> None:
    transport = httpx.MockTransport(_oracle_detail_answer)
    scraper = OracleScraper("https://acme.fa.us2.oraclecloud.com")
    scraper.transport = transport

    assert scraper.get_description(_oracle_listed()) == "Through the route."
    scraper.close()
    # The caller's transport outlives the scraper's client.
    assert transport.handle_request(
        httpx.Request("GET", _ORACLE_DETAIL_URL.format(id="001"))
    ).status_code == 200


class _AsyncOnlyTransport(httpx.AsyncBaseTransport):
    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return _oracle_detail_answer(request)


def test_oracle_get_description_refuses_an_async_only_transport() -> None:
    scraper = OracleScraper("https://acme.fa.us2.oraclecloud.com")
    scraper.transport = _AsyncOnlyTransport()

    with pytest.raises(TypeError, match="synchronous"):
        scraper.get_description(_oracle_listed())


def test_oracle_details_share_a_kept_connection(httpx_mock) -> None:
    for source_id in ("001", "002"):
        httpx_mock.add_response(
            url=_ORACLE_DETAIL_URL.format(id=source_id),
            json={"items": [{"ExternalDescriptionStr": "Text."}]},
        )
    scraper = OracleScraper("https://acme.fa.us2.oraclecloud.com")

    scraper.get_description(_oracle_listed("001"))
    client = scraper._detail_client()
    scraper.get_description(_oracle_listed("002"))

    assert scraper._detail_client() is client
    scraper.close()
    assert client.is_closed


def test_oracle_direct_detail_route_ignores_the_environment_proxy(monkeypatch) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://env.example:3128")
    scraper = OracleScraper("https://acme.fa.us2.oraclecloud.com", proxy="")
    url = httpx.URL("https://acme.fa.us2.oraclecloud.com/hcmRestApi/resources/latest/x")

    client = scraper._detail_client()

    assert client._transport_for_url(url) is client._transport
    scraper.close()


def test_oracle_retired_pod_is_not_found(httpx_mock) -> None:
    """A retired pod still resolves to Akamai, which can no longer find the
    origin and answers 503 "DNS failure"."""
    base = "https://acme.fa.us2.oraclecloud.com"
    httpx_mock.add_response(
        status_code=503,
        text="<H1>Service Unavailable - DNS failure</H1>",
        is_reusable=True,
    )
    with pytest.raises(CompanyNotFoundError, match="DNS failure"):
        OracleScraper(base, include_descriptions=False).fetch()


def test_oracle_suspended_subscription_is_not_found(httpx_mock) -> None:
    base = "https://fa-euxw-saasfaprod1.fa.ocs.oraclecloud.com"
    httpx_mock.add_response(
        status_code=503,
        headers={"x-oracle-rats-data": "suspension-in-progress"},
        text=(
            "<html><head><title>Subscription Suspension Outage</title></head>"
            "<body>The Oracle Cloud Fusion Applications service you are trying "
            "to access is currently unavailable because the subscription renewal "
            "does not come in after the expiration grace period.</body></html>"
        ),
    )
    with pytest.raises(CompanyNotFoundError, match="subscription is suspended"):
        OracleScraper(
            f"{base}?site_number=CX_1", include_descriptions=False
        ).fetch()
    assert len(httpx_mock.get_requests()) == 1


def test_oracle_other_503_waits_its_retry_after(httpx_mock, monkeypatch) -> None:
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    base = "https://acme.fa.us2.oraclecloud.com"
    httpx_mock.add_response(
        status_code=503, headers={"Retry-After": "7"}, text="<h1>Service Unavailable</h1>",
    )
    httpx_mock.add_response(status_code=503, text="<h1>Service Unavailable</h1>")
    httpx_mock.add_response(json={
        "items": [{
            "TotalJobsCount": 1,
            "requisitionList": [{"Id": "001", "Title": "DBA"}],
        }]
    })
    [job] = OracleScraper(base, include_descriptions=False).fetch()
    assert job.title == "DBA"
    assert sleeps[0] == 7.0
    assert len(httpx_mock.get_requests()) == 3


def test_oracle_other_503_keeps_the_attempt_budget(httpx_mock) -> None:
    base = "https://acme.fa.us2.oraclecloud.com"
    for _ in range(3):
        httpx_mock.add_response(status_code=503, text="<h1>Service Unavailable</h1>")
    with pytest.raises(ScraperError, match="503 after 3 attempts") as exc_info:
        OracleScraper(base, include_descriptions=False).fetch()
    assert not isinstance(exc_info.value, CompanyNotFoundError)
    assert len(httpx_mock.get_requests()) == 3


def test_oracle_keeps_short_description_without_enrichment(httpx_mock) -> None:
    base = "https://acme.fa.us2.oraclecloud.com"
    api = f"{base}/hcmRestApi/resources/latest/recruitingCEJobRequisitions"
    httpx_mock.add_response(
        url=(
            f"{api}?onlyData=true"
            f"&finder=findReqs%3BsiteNumber%3DCX_1%2Climit%3D200%2Coffset%3D0"
            f"&expand=requisitionList.secondaryLocations"
        ),
        json={
            "items": [{
                "TotalJobsCount": 1,
                "requisitionList": [{
                    "Id": "001",
                    "Title": "DBA",
                    "ShortDescriptionStr": "<p>One-line summary.</p>",
                }],
            }]
        },
    )

    [job] = OracleScraper(base, include_descriptions=False).fetch()

    assert job.description == "One-line summary."


def test_oracle_job_url_is_the_job_page(httpx_mock) -> None:
    base = "https://acme.fa.us2.oraclecloud.com"
    api = f"{base}/hcmRestApi/resources/latest/recruitingCEJobRequisitions"
    httpx_mock.add_response(
        url=(
            f"{api}?onlyData=true"
            f"&finder=findReqs%3BsiteNumber%3DCX_45002%2Climit%3D200%2Coffset%3D0"
            f"&expand=requisitionList.secondaryLocations"
        ),
        json={
            "items": [{
                "TotalJobsCount": 2,
                "requisitionList": [
                    {"Id": "001", "Title": "DBA"},
                    {
                        "Id": "002",
                        "Title": "SRE",
                        "ExternalURL": "https://careers.acme.example/jobs/002",
                    },
                ],
            }]
        },
    )

    jobs = OracleScraper(
        f"{base}?site_number=CX_45002", include_descriptions=False
    ).fetch()

    assert [str(job.url) for job in jobs] == [
        f"{base}/hcmUI/CandidateExperience/en/sites/CX_45002/job/001",
        "https://careers.acme.example/jobs/002",
    ]


def test_oracle_extracts_site_number_from_query(httpx_mock) -> None:
    base = "https://eeho.fa.us2.oraclecloud.com"
    api = f"{base}/hcmRestApi/resources/latest/recruitingCEJobRequisitions"
    httpx_mock.add_response(
        url=(
            f"{api}?onlyData=true"
            f"&finder=findReqs%3BsiteNumber%3DCX_45002%2Climit%3D200%2Coffset%3D0"
            f"&expand=requisitionList.secondaryLocations"
        ),
        json={"items": [{"TotalJobsCount": 0, "requisitionList": []}]},
    )
    OracleScraper(f"{base}?site_number=CX_45002").fetch()


def test_oracle_accepts_candidate_experience_site_url(httpx_mock) -> None:
    base = "https://eeho.fa.us2.oraclecloud.com"
    api = f"{base}/hcmRestApi/resources/latest/recruitingCEJobRequisitions"
    httpx_mock.add_response(
        url=(
            f"{api}?onlyData=true"
            f"&finder=findReqs%3BsiteNumber%3DCX_45002%2Climit%3D200%2Coffset%3D0"
            f"&expand=requisitionList.secondaryLocations"
        ),
        json={"items": [{"TotalJobsCount": 0, "requisitionList": []}]},
    )
    OracleScraper(
        f"{base}/hcmUI/CandidateExperience/en/sites/CX_45002"
    ).fetch()


def test_oracle_requires_full_url() -> None:
    with pytest.raises(ScraperError, match="full URL"):
        OracleScraper("eeho").fetch()


def _oracle_index(httpx_mock, monkeypatch, recent: int, older: int, window: int) -> None:
    """Serve ``recent + older`` jobs like Oracle: no rows past ``window``,
    and the posting-date facet splits them."""
    import re

    import httpx

    from ats_scrapers.scrapers import oracle

    monkeypatch.setattr(oracle, "PAGE_LIMIT", 2)
    monkeypatch.setattr(oracle, "RESULT_WINDOW", window)
    ids = [f"r{i}" for i in range(recent)] + [f"o{i}" for i in range(older)]

    def reply(request: httpx.Request) -> httpx.Response:
        finder = request.url.params["finder"]
        offset = int(re.search(r"offset=(\d+)", finder).group(1))
        limit = int(re.search(r"limit=(\d+)", finder).group(1))
        part = re.search(r"selectedPostingDatesFacet=(\d+)", finder)
        hits = ids
        if part:
            hits = [i for i in ids if i.startswith("r" if part.group(1) == "30" else "o")]
        rows = hits[offset:offset + limit] if offset + limit <= window else []
        return httpx.Response(200, json={"items": [{
            "TotalJobsCount": len(hits),
            "requisitionList": [{"Id": i, "Title": "T"} for i in rows],
        }]})

    httpx_mock.add_callback(reply, is_reusable=True)


def test_oracle_site_past_the_result_window_is_split_by_posting_date(
    httpx_mock, monkeypatch
) -> None:
    _oracle_index(httpx_mock, monkeypatch, recent=3, older=4, window=4)

    jobs = OracleScraper(
        "https://acme.fa.us2.oraclecloud.com", include_descriptions=False
    ).fetch()

    assert len(jobs) == 7


def test_oracle_shortfall_is_logged(httpx_mock, monkeypatch, caplog) -> None:
    _oracle_index(httpx_mock, monkeypatch, recent=1, older=7, window=4)

    with caplog.at_level("WARNING", logger="ats_scrapers.scrapers.oracle"):
        jobs = OracleScraper(
            "https://acme.fa.us2.oraclecloud.com", include_descriptions=False
        ).fetch()

    assert len(jobs) == 5
    assert "announced 8 jobs, collected 5" in caplog.text


def _oracle_places_index(httpx_mock, monkeypatch, places: list[str], window: int, listed: int = 1):
    """Serve one job per entry of ``places`` (``"City, ST, Country"``), older
    than 30 days, like Oracle: no rows past ``window``, a location facet that
    lists its ``listed`` largest values, and a facet search by name."""
    import re
    from collections import Counter

    import httpx

    from ats_scrapers.scrapers import oracle

    monkeypatch.setattr(oracle, "PAGE_LIMIT", 2)
    monkeypatch.setattr(oracle, "RESULT_WINDOW", window)
    jobs = [(f"j{n}", place) for n, place in enumerate(places)]
    names = {
        ", ".join(place.split(", ")[-level:])
        for place in places for level in (1, 2, 3)
    }
    ids = {name: f"{len(name.split(', '))}{n}" for n, name in enumerate(sorted(names))}
    requests: list[str] = []

    def reply(request: httpx.Request) -> httpx.Response:
        finder = request.url.params["finder"]
        requests.append(finder)
        offset = int(re.search(r"offset=(\d+)", finder).group(1))
        limit = int(re.search(r"limit=(\d+)", finder).group(1))
        hits = [] if "selectedPostingDatesFacet=30" in finder else jobs
        for place_id in re.findall(r"selectedLocationsFacet=(\w+)", finder):
            name = next(n for n, i in ids.items() if i == place_id)
            hits = [(i, p) for i, p in hits if p == name or p.endswith(f", {name}")]
        counts = Counter(
            name for _, place in hits for name in names
            if place == name or place.endswith(f", {name}")
        )
        facet = [{"Id": ids[n], "Name": n, "TotalCount": c} for n, c in counts.most_common(listed)]
        if term := re.search(r"userTargetFacetInputTerm=([^,]+)", finder):
            facet = [
                {"Id": ids[n], "Name": n, "TotalCount": c}
                for n, c in counts.items() if n.split(", ")[0] == term.group(1)
            ]
        rows = hits[offset:offset + limit] if offset + limit <= window else []
        return httpx.Response(200, json={"items": [{
            "TotalJobsCount": len(hits),
            "locationsFacet": facet,
            "requisitionList": [{"Id": i, "Title": "T", "PrimaryLocation": p} for i, p in rows],
        }]})

    httpx_mock.add_callback(reply, is_reusable=True)
    return requests


def _oracle_read():
    return OracleScraper("https://acme.fa.us2.oraclecloud.com", include_descriptions=False).fetch()


def test_oracle_older_jobs_past_the_window_are_read_by_region(httpx_mock, monkeypatch) -> None:
    places = ["Austin, TX, US", "Tulsa, OK, US", "Mobile, AL, US"] * 4
    requests = _oracle_places_index(httpx_mock, monkeypatch, places, window=6)

    jobs = _oracle_read()

    assert len(jobs) == 12
    # The regions the facet does not list are found by searching it.
    assert any("userTargetFacetInputTerm=OK" in finder for finder in requests)


def test_oracle_a_region_only_past_the_window_is_read_from_the_facet(
    httpx_mock, monkeypatch
) -> None:
    places = ["Austin, TX, US"] * 3 + ["Tulsa, OK, US"] * 3 + ["Mobile, AL, US"] * 4
    _oracle_places_index(httpx_mock, monkeypatch, places, window=6, listed=2)

    jobs = _oracle_read()

    assert len(jobs) == 10


def test_oracle_a_region_past_the_window_is_read_by_city(httpx_mock, monkeypatch) -> None:
    places = ["Austin, TX, US", "Dallas, TX, US", "Waco, TX, US", "Tulsa, OK, US"] * 3
    requests = _oracle_places_index(httpx_mock, monkeypatch, places, window=6)

    jobs = _oracle_read()

    assert len(jobs) == 12
    assert {job.location for job in jobs} == set(places)
    located = [finder for finder in requests if "selectedLocationsFacet=" in finder]
    # A city part (ids from 3 in the index) sends its city alone, with the
    # posting-date facet kept.
    assert any("selectedLocationsFacet=3" in finder for finder in located)
    assert all(finder.count("selectedLocationsFacet=") == 1 for finder in located)
    assert all("selectedPostingDatesFacet=31" in finder for finder in located)


def test_oracle_split_keeps_the_ids_and_urls_of_a_plain_read(httpx_mock, monkeypatch) -> None:
    places = ["Austin, TX, US", "Tulsa, OK, US"] * 4
    _oracle_places_index(httpx_mock, monkeypatch, places, window=4)

    jobs = _oracle_read()

    assert sorted(job.ats_id for job in jobs) == sorted(
        f"acme.fa.us2.oraclecloud.com:j{n}" for n in range(8)
    )
    assert {str(job.url) for job in jobs} == {
        f"https://acme.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/job/j{n}"
        for n in range(8)
    }


def test_oracle_a_place_without_a_facet_is_a_logged_shortfall(
    httpx_mock, monkeypatch, caplog
) -> None:
    places = ["Austin, TX, US", "Tulsa, OK, US"] * 4
    _oracle_places_index(httpx_mock, monkeypatch, places, window=4)
    from ats_scrapers.scrapers import oracle

    monkeypatch.setattr(oracle, "_child_locations", lambda places, location: {"Nowhere, US"})

    with caplog.at_level("WARNING", logger="ats_scrapers.scrapers.oracle"):
        jobs = _oracle_read()

    assert len(jobs) == 4
    assert "no location facet for 'Nowhere, US'" in caplog.text
    assert "announced 8 jobs, collected 4" in caplog.text


def test_oracle_facet_names_with_loose_spacing_still_split(httpx_mock, monkeypatch) -> None:
    import httpx

    from ats_scrapers.scrapers import oracle

    monkeypatch.setattr(oracle, "PAGE_LIMIT", 2)
    monkeypatch.setattr(oracle, "RESULT_WINDOW", 2)

    def reply(request: httpx.Request) -> httpx.Response:
        finder = request.url.params["finder"]
        rows = {"selectedLocationsFacet=tx": ["a", "b"], "selectedLocationsFacet=ok": ["c"]}
        hits = next((ids for key, ids in rows.items() if key in finder), ["a", "b", "c"])
        if "selectedPostingDatesFacet=30" in finder:
            hits = []
        rows_out = hits[:2] if "offset=0" in finder else []
        return httpx.Response(200, json={"items": [{
            "TotalJobsCount": len(hits),
            "locationsFacet": [
                {"Id": "tx", "Name": " TX ,US", "TotalCount": 2},
                {"Id": "ok", "Name": "OK,  US", "TotalCount": 1},
            ],
            "requisitionList": [{"Id": i, "Title": "T", "PrimaryLocation": "US"} for i in rows_out],
        }]})

    httpx_mock.add_callback(reply, is_reusable=True)

    assert len(_oracle_read()) == 3


def test_oracle_child_locations_take_the_first_level_that_splits() -> None:
    from ats_scrapers.scrapers.oracle import _child_locations

    places = {"Austin, TX, US", "Waco, TX, US", "Tulsa, OK, US", "US"}

    assert _child_locations(places, None) == {"TX, US", "OK, US"}
    assert _child_locations(places, "TX, US") == {"Austin, TX, US", "Waco, TX, US"}
    assert _child_locations({"Austin, TX, US"}, "TX, US") == set()


def test_smartrecruiters_job_function_requires_an_explicit_label() -> None:
    scraper = SmartRecruitersScraper("acme")
    posting = {"id": "123", "name": "Education Manager", "department": {"label": "Education"}}
    job = scraper._parse_job({**posting, "function": {"id": "management", "label": "Management"}})
    assert job.job_category == "Management"
    for value in (None, {}, {"id": "other", "label": "Autre"}, {"id": "engineering"}):
        missing = scraper._parse_job({**posting, "function": value})
        assert missing.department == "Education"
        assert missing.job_category is None and missing.education_requirements is None


def test_smartrecruiters_detail_apply_link_is_a_checked_url() -> None:
    import warnings

    from ats_scrapers.scrapers.smartrecruiters import _apply_detail_to_job

    scraper = SmartRecruitersScraper("acme")
    posting = {"id": "123", "name": "Nurse"}
    link = "https://jobs.smartrecruiters.com/acme/123-nurse?oga=true"

    job = scraper._parse_job(posting)
    _apply_detail_to_job(job, {"applyUrl": f" {link} "})
    assert str(job.apply_url) == link
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert job.model_dump()["apply_url"] == job.apply_url

    unreadable = scraper._parse_job(posting)
    _apply_detail_to_job(unreadable, {"applyUrl": "not a link"})
    assert unreadable.apply_url is None


def test_workable_widget_maps_function_and_education_separately_from_department() -> None:
    scraper = WorkableScraper("example")
    posting = {"url": "https://apply.workable.com/j/EXAMPLE123", "shortcode": "EXAMPLE123",
               "title": "Office Assistant", "department": "Sales",
               "description": "<p>Support the team.</p>", "benefits": "<p>Flexible hours.</p>"}
    job = scraper._parse_job({**posting, "function": "Administrative",
                              "education": "High School or equivalent"}, "Example")
    assert job.job_category == "Administrative"
    assert job.department == "Sales"
    assert job.description == "Support the team.\n\nFlexible hours."
    assert [(q.label, q.requirement) for q in job.education_requirements] == [
        ("High School or equivalent", "unspecified"),
    ]
    missing = scraper._parse_job({**posting, "function": "Other", "education": "Unspecified",
                                  "industry": "Higher Education", "experience": "Associate"}, "Example")
    assert missing.job_category is None and missing.education_requirements is None


def test_personio_schedule_cannot_hide_employment_contract():
    job = PersonioScraper("acme")._parse_job(
        {"id": "1", "name": "Tester", "employmentType": "Permanent employee", "schedule": "part-time"},
        "https://acme.jobs.personio.com",
    )
    assert job.engagement_type == "permanent" and job.commitment == "part-time"
    assert job.raw["employmentType"] == "Permanent employee"


def test_oracle_contract_is_independent_of_worker_type():
    base = "https://example.fa.oraclecloud.com"
    job = OracleScraper(base)._parse_job(
        {"Id": "1", "Title": "Engineer", "WorkerType": "Employee", "ContractType": "Fixed term"},
        base, "CX_1",
    )
    assert job.engagement_type == "fixed_term" and job.raw["ContractType"] == "Fixed term"


@pytest.mark.parametrize(("flags", "expected"), [
    ({"remote": True, "hybrid": False}, "remote"), ({"hybrid": True}, "hybrid"),
    ({"remote": False, "hybrid": False}, "onsite"), ({"remote": False}, None),
    ({"remote": True, "hybrid": True}, None),
])
def test_smartrecruiters_workplace_uses_the_explicit_location_flags(flags, expected) -> None:
    job = SmartRecruitersScraper("acme")._parse_job({
        "id": "test", "name": "Analyst",
        "location": {"fullLocation": "Paris, Île-de-France, France", "city": "Paris",
                     "region": "Île-de-France", "country": "fr", **flags},
    })
    assert job.workplace_type == expected
    [place] = job.locations
    assert (place.label, place.city, place.region, place.country_iso, place.is_primary) == (
        "Paris, Île-de-France, France", "Paris", "Île-de-France", "FR", None,
    )


def test_workable_keeps_all_visible_places_across_duplicate_jobs(httpx_mock) -> None:
    item = {"shortcode": "sample", "title": "Analyst", "url": "https://example.org/a",
            "telecommuting": False}
    a = {"city": "Washington, D.C.", "country": "United States", "countryCode": "us"}
    b = {"city": "Ottawa", "region": "Ontario", "country": "Canada", "countryCode": "CA"}
    httpx_mock.add_response(url="https://apply.workable.com/api/v1/widget/accounts/acme",
                            json={"jobs": [{**item, "locations": [a]},
                                           {**item, "locations": [b, a, {"city": "Secret", "hidden": True}]}]})
    [job] = WorkableScraper("acme", include_descriptions=False).fetch()
    assert job.workplace_type is None and job.is_remote is False
    assert [(p.city, p.region, p.country_iso, p.is_primary) for p in job.locations] == [
        ("Washington, D.C.", None, "US", None), ("Ottawa", "Ontario", "CA", None),
    ]
    assert len(httpx_mock.get_requests()) == 1


def test_workable_existing_detail_request_can_supply_workplace_and_locations(httpx_mock) -> None:
    scraper = WorkableScraper("acme", include_descriptions=False)
    job = scraper._parse_job({"title": "Analyst", "url": "https://example.org/a",
                               "shortcode": "sample"}, "Acme")
    httpx_mock.add_response(url="https://apply.workable.com/api/v2/accounts/acme/jobs/sample",
                            json={"description": "Work here.", "workplace": "on_site",
                                  "location": {"city": "Lille", "countryCode": "fr"}})
    assert scraper.get_description(job) == "Work here."
    assert job.workplace_type == "onsite"
    assert [(p.city, p.country_iso) for p in job.locations] == [("Lille", "FR")]
    assert len(httpx_mock.get_requests()) == 1


def test_smartrecruiters_existing_detail_call_updates_places_on_the_original_job(httpx_mock) -> None:
    scraper = SmartRecruitersScraper("acme")
    job = scraper._parse_job({"id": "sample", "name": "Analyst",
                              "location": {"fullLocation": "Paris, France", "city": "Paris"}})
    httpx_mock.add_response(
        url="https://api.smartrecruiters.com/v1/companies/acme/postings/sample",
        json={"id": "sample", "name": "Analyst",
              "location": {"country": "fr", "fullLocation": "Paris, France", "hybrid": True},
              "jobAd": {"sections": {"jobDescription": {"text": "Review reports."}}}},
    )
    assert scraper.get_description(job) == "Review reports."
    assert job.workplace_type == "hybrid"
    assert [(p.label, p.city, p.country_iso) for p in job.locations] == [("Paris, France", "Paris", "FR")]


def test_workable_conflicting_modes_on_duplicate_rows_stay_unknown(httpx_mock) -> None:
    item = {"shortcode": "sample", "title": "Analyst", "url": "https://example.org/a"}
    httpx_mock.add_response(url="https://apply.workable.com/api/v1/widget/accounts/acme",
                            json={"jobs": [{**item, "workplace": mode} for mode in
                                           ("remote", "hybrid", "hybrid")]})
    [job] = WorkableScraper("acme", include_descriptions=False).fetch()
    assert job.workplace_type is None
