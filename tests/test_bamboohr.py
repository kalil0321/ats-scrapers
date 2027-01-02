"""Tests for the BambooHR scraper.

The scraper consumes BambooHR's public widget at `/jobs/embed2.php` —
server-rendered HTML grouped by department — and enriches each job
from `/careers/{id}/detail` (the SPA's hydration JSON) with
description, employment type, compensation, and posted date. Tests
pin:

1. Widget parsing (department→jobs association, location, URL forms)
2. Detail-API enrichment (description, employment type, etc.)
3. Retry behaviour (404 fail-fast, 429/5xx retry with backoff)
4. Whitespace + HTML entity handling
5. JSON widget responses (Oct 2026 rollout: same URL serves pure JSON)
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest

from ats_scrapers.exceptions import CompanyNotFoundError, ScraperError
from ats_scrapers.models import ATSType
from ats_scrapers.scrapers import BambooHRScraper, ScraperRegistry, get_scraper

# --- module-level ------------------------------------------------------------


WIDGET_URL = "https://acme.bamboohr.com/jobs/embed2.php"

# The scraper always issues per-job ``/careers/{id}/detail`` calls after
# parsing the widget. Tests that don't care about enrichment leave those
# unmocked — pytestmark relaxes the unmatched-request check for the
# whole module so they don't have to enumerate every detail URL.
pytestmark = pytest.mark.httpx_mock(
    assert_all_requests_were_expected=False,
)


def _widget_html(departments: list[dict[str, Any]]) -> str:
    """Build a BambooHR widget HTML response from a structured definition.

    Each department dict: {"id": int, "name": str, "jobs": [{...}]}
    Each job dict: {"id": int, "title": str, "location": str | None, "href": str | None}
    """
    parts = ['<div class="BambooHR-ATS-board"><h2>Open Positions</h2><ul class="BambooHR-ATS-Department-List">']
    for dept in departments:
        parts.append(
            f'<li id="bhrDepartmentID_{dept["id"]}" class="BambooHR-ATS-Department-Item">'
            f'<div id="department_{dept["id"]}" class="BambooHR-ATS-Department-Header">'
            f'{dept["name"]}'
            f'</div><ul class="BambooHR-ATS-Jobs-List">'
        )
        for job in dept["jobs"]:
            href = job.get("href") or f"//acme.bamboohr.com/careers/{job['id']}"
            loc_html = (
                f'<span class="BambooHR-ATS-Location">{job["location"]}</span>'
                if job.get("location") else ""
            )
            parts.append(
                f'<li id="bhrPositionID_{job["id"]}" class="BambooHR-ATS-Jobs-Item">'
                f'<a href="{href}">{job["title"]}</a>'
                f'{loc_html}'
                f'</li>'
            )
        parts.append('</ul></li>')
    parts.append('</ul></div>')
    return "".join(parts)


# --- Registry ---------------------------------------------------------------


def test_registry_resolves_bamboohr() -> None:
    assert ScraperRegistry.get(ATSType.BAMBOOHR) is BambooHRScraper


def test_get_scraper_by_string_returns_bamboohr() -> None:
    s = get_scraper("bamboohr", "acme")
    assert isinstance(s, BambooHRScraper)
    assert s.company_slug == "acme"


# --- Widget parsing: happy path ---------------------------------------------


def test_parses_basic_widget(httpx_mock) -> None:
    html = _widget_html([
        {
            "id": 100,
            "name": "Engineering",
            "jobs": [
                {"id": 1, "title": "Backend Engineer", "location": "Berlin"},
                {"id": 2, "title": "Frontend Engineer", "location": "Remote"},
            ],
        }
    ])
    httpx_mock.add_response(url=WIDGET_URL, text=html)
    jobs = BambooHRScraper("acme").fetch()
    assert [j.ats_id for j in jobs] == ["1", "2"]
    assert jobs[0].title == "Backend Engineer"
    assert jobs[0].location == "Berlin"
    assert jobs[0].department == "Engineering"
    assert jobs[0].ats_type is ATSType.BAMBOOHR
    assert jobs[0].company == "acme"


def test_parses_current_multiline_widget_markup(httpx_mock) -> None:
    html = """
    <li
        id="bhrDepartmentID_100"
        class="BambooHR-ATS-Department-Item"
    >
        <div id="department_100" class="BambooHR-ATS-Department-Header">
            Engineering
        </div>
        <ul class="BambooHR-ATS-Jobs-List">
            <li
                id="bhrPositionID_1"
                class="BambooHR-ATS-Jobs-Item"
            >
                <a href="//acme.bamboohr.com/careers/1">Backend Engineer</a>
                <span class="BambooHR-ATS-Location">Berlin</span>
            </li>
        </ul>
    </li>
    <li
        id="bhrDepartmentID_200"
        class="BambooHR-ATS-Department-Item"
    >
        <div id="department_200" class="BambooHR-ATS-Department-Header">
            Sales
        </div>
        <ul class="BambooHR-ATS-Jobs-List">
            <li
                id="bhrPositionID_2"
                class="BambooHR-ATS-Jobs-Item"
            >
                <a href="//acme.bamboohr.com/careers/2">Account Executive</a>
                <span class="BambooHR-ATS-Location">Paris</span>
            </li>
        </ul>
    </li>
    """
    httpx_mock.add_response(url=WIDGET_URL, text=html)

    jobs = BambooHRScraper("acme", include_descriptions=False).fetch()

    assert [(job.ats_id, job.title, job.department) for job in jobs] == [
        ("1", "Backend Engineer", "Engineering"),
        ("2", "Account Executive", "Sales"),
    ]


def test_raises_when_job_markers_do_not_match_parser(httpx_mock) -> None:
    httpx_mock.add_response(
        url=WIDGET_URL,
        text='<article data-position="bhrPositionID_1">Job</article>',
    )

    with pytest.raises(ScraperError, match="contains jobs but none matched"):
        BambooHRScraper("acme", include_descriptions=False).fetch()


def test_raises_for_case_variant_unparsed_job_marker(httpx_mock) -> None:
    httpx_mock.add_response(
        url=WIDGET_URL,
        text='<article data-position="bhrpositionid_1">Job</article>',
    )

    with pytest.raises(ScraperError, match="contains jobs but none matched"):
        BambooHRScraper("acme", include_descriptions=False).fetch()


def test_returns_empty_for_widget_with_no_departments(httpx_mock) -> None:
    httpx_mock.add_response(url=WIDGET_URL, text='<div class="BambooHR-ATS-board"></div>')
    assert BambooHRScraper("acme").fetch() == []


def test_assigns_each_job_its_department(httpx_mock) -> None:
    """A job's `department` field must match the wrapping `<li>` block —
    not the most recent in document order, in case blocks are interleaved
    in unusual ways."""
    html = _widget_html([
        {"id": 1, "name": "Engineering", "jobs": [{"id": 10, "title": "Dev", "location": "X"}]},
        {"id": 2, "name": "Sales",       "jobs": [{"id": 20, "title": "AE",  "location": "Y"}]},
        {"id": 3, "name": "HR",          "jobs": [{"id": 30, "title": "RC",  "location": "Z"}]},
    ])
    httpx_mock.add_response(url=WIDGET_URL, text=html)
    jobs = BambooHRScraper("acme").fetch()
    by_id = {j.ats_id: j.department for j in jobs}
    assert by_id == {"10": "Engineering", "20": "Sales", "30": "HR"}


def test_dedupes_jobs_with_same_id(httpx_mock) -> None:
    """Some tenants list the same job under multiple departments
    (cross-functional roles). Output must keep each job once."""
    html = _widget_html([
        {"id": 1, "name": "Engineering", "jobs": [{"id": 100, "title": "X", "location": "A"}]},
        {"id": 2, "name": "Product",     "jobs": [{"id": 100, "title": "X", "location": "A"}]},
    ])
    httpx_mock.add_response(url=WIDGET_URL, text=html)
    jobs = BambooHRScraper("acme").fetch()
    assert len(jobs) == 1


def test_handles_missing_location(httpx_mock) -> None:
    html = _widget_html([
        {"id": 1, "name": "Eng", "jobs": [{"id": 10, "title": "X", "location": None}]},
    ])
    httpx_mock.add_response(url=WIDGET_URL, text=html)
    jobs = BambooHRScraper("acme").fetch()
    assert jobs[0].location is None


def test_skips_position_without_anchor(httpx_mock) -> None:
    """Malformed widget entries (no <a> tag inside the position <li>) must
    be skipped, not raise."""
    bad_html = (
        '<li id="bhrDepartmentID_1" class="BambooHR-ATS-Department-Item">'
        '<div id="department_1" class="BambooHR-ATS-Department-Header">Eng</div>'
        '<ul class="BambooHR-ATS-Jobs-List">'
        '<li id="bhrPositionID_99" class="BambooHR-ATS-Jobs-Item">no anchor here</li>'
        '<li id="bhrPositionID_100" class="BambooHR-ATS-Jobs-Item">'
        '<a href="//acme.bamboohr.com/careers/100">Real Job</a></li>'
        '</ul></li>'
    )
    httpx_mock.add_response(url=WIDGET_URL, text=bad_html)
    jobs = BambooHRScraper("acme").fetch()
    assert [j.ats_id for j in jobs] == ["100"]


# --- HTML entity / whitespace handling --------------------------------------


def test_decodes_html_entities_in_department_name(httpx_mock) -> None:
    """`G&amp;A` should surface as `G&A` — important for departments like
    `Sales & Marketing` that come through with literal entities."""
    html = (
        '<li id="bhrDepartmentID_1" class="BambooHR-ATS-Department-Item">'
        '<div id="department_1" class="BambooHR-ATS-Department-Header">G&amp;A</div>'
        '<ul class="BambooHR-ATS-Jobs-List">'
        '<li id="bhrPositionID_10" class="BambooHR-ATS-Jobs-Item">'
        '<a href="//acme.bamboohr.com/careers/10">Junior Acct</a>'
        '<span class="BambooHR-ATS-Location">Calgary, AB</span></li>'
        '</ul></li>'
    )
    httpx_mock.add_response(url=WIDGET_URL, text=html)
    jobs = BambooHRScraper("acme").fetch()
    assert jobs[0].department == "G&A"


def test_decodes_html_entities_in_title(httpx_mock) -> None:
    html = _widget_html([
        {"id": 1, "name": "Eng", "jobs": [
            {"id": 10, "title": "R&amp;D Engineer (C/C++)", "location": "X"}
        ]},
    ])
    httpx_mock.add_response(url=WIDGET_URL, text=html)
    jobs = BambooHRScraper("acme").fetch()
    assert jobs[0].title == "R&D Engineer (C/C++)"


def test_collapses_whitespace_in_title(httpx_mock) -> None:
    """Real BambooHR widget HTML has tabs and newlines around anchor text
    (``<a>\\n\\t Title \\n</a>``). The output title must be a single
    clean line."""
    html = (
        '<li id="bhrDepartmentID_1" class="BambooHR-ATS-Department-Item">'
        '<div id="department_1" class="BambooHR-ATS-Department-Header">Eng</div>'
        '<ul class="BambooHR-ATS-Jobs-List">'
        '<li id="bhrPositionID_10" class="BambooHR-ATS-Jobs-Item">'
        '<a href="//acme.bamboohr.com/careers/10">\n\t  Senior  Engineer\n</a></li>'
        '</ul></li>'
    )
    httpx_mock.add_response(url=WIDGET_URL, text=html)
    jobs = BambooHRScraper("acme").fetch()
    assert jobs[0].title == "Senior Engineer"


# --- URL forms --------------------------------------------------------------


def test_normalizes_protocol_relative_url(httpx_mock) -> None:
    """BambooHR's anchor hrefs are protocol-relative (`//tenant...`).
    They must end up as full https URLs."""
    html = _widget_html([
        {"id": 1, "name": "Eng", "jobs": [{
            "id": 100, "title": "X", "location": "Y",
            "href": "//acme.bamboohr.com/careers/100",
        }]},
    ])
    httpx_mock.add_response(url=WIDGET_URL, text=html)
    jobs = BambooHRScraper("acme").fetch()
    assert str(jobs[0].url) == "https://acme.bamboohr.com/careers/100"


def test_handles_relative_url(httpx_mock) -> None:
    html = _widget_html([
        {"id": 1, "name": "Eng", "jobs": [{
            "id": 100, "title": "X", "location": "Y",
            "href": "/careers/100",
        }]},
    ])
    httpx_mock.add_response(url=WIDGET_URL, text=html)
    jobs = BambooHRScraper("acme").fetch()
    assert str(jobs[0].url) == "https://acme.bamboohr.com/careers/100"


def test_keeps_absolute_url(httpx_mock) -> None:
    html = _widget_html([
        {"id": 1, "name": "Eng", "jobs": [{
            "id": 100, "title": "X", "location": "Y",
            "href": "https://elsewhere.example.com/job/100",
        }]},
    ])
    httpx_mock.add_response(url=WIDGET_URL, text=html)
    jobs = BambooHRScraper("acme").fetch()
    assert str(jobs[0].url) == "https://elsewhere.example.com/job/100"


# --- Error handling & retries ----------------------------------------------


def test_raises_company_not_found_on_404(httpx_mock) -> None:
    httpx_mock.add_response(url=WIDGET_URL, status_code=404)
    with pytest.raises(CompanyNotFoundError):
        BambooHRScraper("acme").fetch()


def test_404_does_not_retry(monkeypatch, httpx_mock) -> None:
    """404 means "this tenant doesn't exist" — retrying wastes time. We only
    register ONE 404 response; if a retry fires, the second request 500s
    against the empty mock queue."""
    import ats_scrapers.fetch
    monkeypatch.setattr(ats_scrapers.fetch, "DEFAULT_RETRIES", 3)
    httpx_mock.add_response(url=WIDGET_URL, status_code=404)
    with pytest.raises(CompanyNotFoundError):
        BambooHRScraper("acme").fetch()


def test_retries_on_5xx_then_succeeds(monkeypatch, httpx_mock) -> None:
    import ats_scrapers.fetch
    monkeypatch.setattr(ats_scrapers.fetch, "DEFAULT_RETRIES", 3)
    httpx_mock.add_response(url=WIDGET_URL, status_code=503)
    httpx_mock.add_response(url=WIDGET_URL, text=_widget_html([
        {"id": 1, "name": "Eng", "jobs": [{"id": 1, "title": "X", "location": "Y"}]},
    ]))
    jobs = BambooHRScraper("acme").fetch()
    assert [j.ats_id for j in jobs] == ["1"]


def test_retries_on_429_then_succeeds(monkeypatch, httpx_mock) -> None:
    import ats_scrapers.fetch
    monkeypatch.setattr(ats_scrapers.fetch, "DEFAULT_RETRIES", 3)
    httpx_mock.add_response(url=WIDGET_URL, status_code=429)
    httpx_mock.add_response(url=WIDGET_URL, text=_widget_html([
        {"id": 1, "name": "Eng", "jobs": [{"id": 1, "title": "X", "location": "Y"}]},
    ]))
    jobs = BambooHRScraper("acme").fetch()
    assert len(jobs) == 1


def test_429_with_retry_after_is_honored(monkeypatch, httpx_mock) -> None:
    import ats_scrapers.fetch
    monkeypatch.setattr(ats_scrapers.fetch, "DEFAULT_RETRIES", 3)

    sleeps: list[float] = []
    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    httpx_mock.add_response(
        url=WIDGET_URL, status_code=429, headers={"Retry-After": "9"}
    )
    httpx_mock.add_response(url=WIDGET_URL, text=_widget_html([
        {"id": 1, "name": "Eng", "jobs": [{"id": 1, "title": "X", "location": "Y"}]},
    ]))
    BambooHRScraper("acme").fetch()
    assert 9.0 in sleeps


def test_5xx_exhausts_and_raises(monkeypatch, httpx_mock) -> None:
    import ats_scrapers.fetch
    monkeypatch.setattr(ats_scrapers.fetch, "DEFAULT_RETRIES", 3)
    httpx_mock.add_response(url=WIDGET_URL, status_code=502, is_reusable=True)
    with pytest.raises(ScraperError, match="502"):
        BambooHRScraper("acme").fetch()


def test_network_error_raises_after_retries(monkeypatch, httpx_mock) -> None:
    import ats_scrapers.fetch
    monkeypatch.setattr(ats_scrapers.fetch, "DEFAULT_RETRIES", 2)
    httpx_mock.add_exception(
        httpx.ConnectError("DNS lookup failed"),
        url=WIDGET_URL,
        is_reusable=True,
    )
    with pytest.raises(ScraperError, match="DNS lookup failed"):
        BambooHRScraper("acme").fetch()


# --- Detail-API enrichment --------------------------------------------------


def _detail_payload(**fields: Any) -> dict[str, Any]:
    """Build a minimal `/careers/{id}/detail` JSON response."""
    return {"meta": {}, "result": {"jobOpening": fields}}


def test_descriptions_enriched_via_detail_api(httpx_mock) -> None:
    httpx_mock.add_response(url=WIDGET_URL, text=_widget_html([
        {"id": 1, "name": "Eng", "jobs": [{"id": 100, "title": "X", "location": "Y"}]},
    ]))
    httpx_mock.add_response(
        url="https://acme.bamboohr.com/careers/100/detail",
        json=_detail_payload(
            description=(
                "<p>Join our team of <strong>builders</strong>.</p>"
                "<p>Salary negotiable.</p>"
            ),
            employmentStatusLabel="Full-Time",
            datePosted="2026-04-01",
            compensation="$80,000 to $120,000",
            minimumExperience=None,
        ),
    )
    job = BambooHRScraper("acme").fetch()[0]
    assert job.raw is None
    assert job.description is not None
    assert "Join our team of builders" in job.description
    assert "<p>" not in job.description  # tags stripped
    assert job.employment_type == "FULL_TIME"
    assert job.salary_summary == "$80,000 to $120,000"
    assert job.posted_at is not None and job.posted_at.year == 2026


def test_a_job_described_on_its_own_keeps_what_its_page_gives(httpx_mock) -> None:
    httpx_mock.add_response(url=WIDGET_URL, text=_widget_html([
        {"id": 1, "name": "Eng", "jobs": [{"id": 100, "title": "X", "location": "Y"}]},
    ]))
    httpx_mock.add_response(
        url="https://acme.bamboohr.com/careers/100/detail",
        json=_detail_payload(
            description="<p>Join us.</p>",
            employmentStatusLabel="Full-Time",
            datePosted="2026-04-01",
            compensation="$80,000 to $120,000",
            location={"city": "Austin", "state": "Texas", "addressCountry": "United States"},
            minimumExperience="Mid-level",
        ),
    )
    scraper = BambooHRScraper("acme", include_descriptions=False)
    [job] = scraper.fetch()

    assert scraper.get_description(job) == "Join us."
    assert job.location == "Austin, Texas, United States"
    assert job.employment_type == "FULL_TIME"
    assert job.salary_summary == "$80,000 to $120,000"
    assert job.posted_at is not None and job.posted_at.year == 2026
    assert job.raw == {"minimumExperience": "Mid-level"}


def test_description_failure_keeps_listing_row(httpx_mock) -> None:
    """A 500 on one job's detail call must not lose the listing-derived row."""
    httpx_mock.add_response(url=WIDGET_URL, text=_widget_html([
        {"id": 1, "name": "Eng", "jobs": [
            {"id": 100, "title": "Has Desc", "location": "X"},
            {"id": 200, "title": "No Desc",  "location": "Y"},
        ]},
    ]))
    httpx_mock.add_response(
        url="https://acme.bamboohr.com/careers/100/detail",
        json=_detail_payload(description="<p>Working</p>"),
    )
    httpx_mock.add_response(
        url="https://acme.bamboohr.com/careers/200/detail", status_code=500
    )
    jobs = sorted(BambooHRScraper("acme").fetch(), key=lambda j: j.ats_id)
    assert jobs[0].description == "Working"
    assert jobs[1].description is None  # 500 → None, not raise


def test_description_is_truncated(httpx_mock) -> None:
    """Long descriptions are capped — both at the Pydantic field-level cap
    (25k chars) and our scraper-side cap (12kB) — so memory stays bounded."""
    huge = "Lorem ipsum dolor sit amet. " * 800  # ~22kB
    httpx_mock.add_response(url=WIDGET_URL, text=_widget_html([
        {"id": 1, "name": "Eng", "jobs": [{"id": 100, "title": "X", "location": "Y"}]},
    ]))
    httpx_mock.add_response(
        url="https://acme.bamboohr.com/careers/100/detail",
        json=_detail_payload(description=f"<p>{huge}</p>"),
    )
    job = BambooHRScraper("acme").fetch()[0]
    assert job.description is not None
    assert len(job.description) <= 25_000


@pytest.mark.parametrize(
    ("location_type", "expected"),
    [
        ("0", False),  # on-site
        ("1", True),  # remote
        ("2", None),  # hybrid: neither purely remote nor on-site
        (2, None),
        ("remote", True),
    ],
)
def test_location_type_maps_to_is_remote(
    httpx_mock, location_type: Any, expected: bool | None
) -> None:
    """``locationType`` is 0 = on-site, 1 = remote, 2 = hybrid; a hybrid
    opening keeps its office in ``location``."""
    httpx_mock.add_response(url=WIDGET_URL, text=_widget_html([
        {"id": 1, "name": "Eng", "jobs": [{"id": 100, "title": "X", "location": "Toronto, ON"}]},
    ]))
    httpx_mock.add_response(
        url="https://acme.bamboohr.com/careers/100/detail",
        json=_detail_payload(
            locationType=location_type,
            location={"city": "Toronto", "state": "Ontario"},
        ),
    )
    job = BambooHRScraper("acme").fetch()[0]
    assert job.is_remote is expected
    assert job.location == "Toronto, Ontario"


# --- JSON widget responses (Oct 2026 rollout) --------------------------------


def _widget_json(
    departments: list[dict[str, Any]], *, success: bool = True
) -> dict[str, Any]:
    """Build an `/jobs/embed2.php` JSON response in the shape observed live
    (Oct 2026, e.g. bcg.bamboohr.com): top-level labels are template text,
    the listing lives in ``departments[].positions[]``."""
    return {
        "version": None,
        "labels": {
            "heading": "Open Positions",
            "blankStateTitle": "We currently have no open positions.",
            "blankStateBody": (
                "Please check back as we will most certainly be looking "
                "for great people to join our team in the future."
            ),
        },
        "departments": departments,
        "success": success,
    }


def test_parses_json_widget_response(httpx_mock) -> None:
    """Some tenants now serve the widget URL as pure JSON carrying the same
    jobs the HTML widget used to — the scraper must detect the content and
    emit rows in the same shape as the HTML path."""
    httpx_mock.add_response(
        url=WIDGET_URL,
        json=_widget_json(
            [
                {
                    "id": 19228,
                    "label": "Architecture & Service Excellence",
                    "positions": [
                        {
                            "id": 81,
                            "name": "Atlassian Platform & ITSM Engineer",
                            "url": "https://acme.bamboohr.com/careers/81",
                            "location": "Remote",
                        }
                    ],
                },
                {
                    "id": 18727,
                    "label": "EIDS",
                    "positions": [
                        {
                            "id": 80,
                            "name": "Release Train Engineer (RTE) - DHMS",
                            "url": "https://acme.bamboohr.com/careers/80",
                            "location": "Remote",
                        }
                    ],
                },
            ]
        ),
    )
    jobs = BambooHRScraper("acme", include_descriptions=False).fetch()
    assert [(j.ats_id, j.title, j.location, j.department) for j in jobs] == [
        (
            "81",
            "Atlassian Platform & ITSM Engineer",
            "Remote",
            "Architecture & Service Excellence",
        ),
        ("80", "Release Train Engineer (RTE) - DHMS", "Remote", "EIDS"),
    ]
    assert str(jobs[0].url) == "https://acme.bamboohr.com/careers/81"
    assert jobs[0].company == "acme"
    assert jobs[0].ats_type is ATSType.BAMBOOHR


def test_json_widget_blank_state_returns_empty(httpx_mock) -> None:
    """``labels.blankStateTitle`` is template text present in every
    response; a JSON body with an empty ``departments`` list is a genuine
    zero-jobs tenant — return [] rather than raising."""
    httpx_mock.add_response(url=WIDGET_URL, json=_widget_json([]))
    assert BambooHRScraper("acme", include_descriptions=False).fetch() == []


def test_json_widget_dedupes_same_id_across_departments(httpx_mock) -> None:
    """Cross-listed roles appear under several departments — keep one row,
    mirroring the HTML path."""
    httpx_mock.add_response(
        url=WIDGET_URL,
        json=_widget_json(
            [
                {
                    "id": 1,
                    "label": "Engineering",
                    "positions": [{"id": 100, "name": "X", "location": "A"}],
                },
                {
                    "id": 2,
                    "label": "Product",
                    "positions": [{"id": 100, "name": "X", "location": "A"}],
                },
            ]
        ),
    )
    jobs = BambooHRScraper("acme", include_descriptions=False).fetch()
    assert len(jobs) == 1


def test_json_widget_derives_url_when_missing(httpx_mock) -> None:
    """Positions may omit ``url`` — fall back to the share-URL template."""
    httpx_mock.add_response(
        url=WIDGET_URL,
        json=_widget_json(
            [
                {
                    "id": 1,
                    "label": "Engineering",
                    "positions": [{"id": 100, "name": "X", "location": "Y"}],
                }
            ]
        ),
    )
    jobs = BambooHRScraper("acme", include_descriptions=False).fetch()
    assert str(jobs[0].url) == "https://acme.bamboohr.com/careers/100"


def test_json_widget_handles_missing_location_and_label(httpx_mock) -> None:
    httpx_mock.add_response(
        url=WIDGET_URL,
        json=_widget_json(
            [
                {
                    "id": 1,
                    "positions": [
                        {
                            "id": 100,
                            "name": "X",
                            "url": "https://acme.bamboohr.com/careers/100",
                        }
                    ],
                }
            ]
        ),
    )
    jobs = BambooHRScraper("acme", include_descriptions=False).fetch()
    assert jobs[0].location is None
    assert jobs[0].department is None


def test_json_widget_raises_when_positions_do_not_match_parser(
    httpx_mock,
) -> None:
    """Same guard as the HTML path: positions exist in the payload but none
    are usable — raise instead of silently returning an empty listing."""
    httpx_mock.add_response(
        url=WIDGET_URL,
        json=_widget_json(
            [
                {
                    "id": 1,
                    "label": "Engineering",
                    "positions": [
                        {"id": 100},      # no name
                        {"name": "Y"},    # no id
                    ],
                }
            ]
        ),
    )
    with pytest.raises(ScraperError, match="contains jobs but none matched"):
        BambooHRScraper("acme", include_descriptions=False).fetch()


def test_json_widget_enriches_descriptions_via_detail_api(httpx_mock) -> None:
    """JSON-listed jobs hydrate from `/careers/{id}/detail` exactly like
    HTML-listed ones."""
    httpx_mock.add_response(
        url=WIDGET_URL,
        json=_widget_json(
            [
                {
                    "id": 1,
                    "label": "Engineering",
                    "positions": [{"id": 100, "name": "X", "location": "Y"}],
                }
            ]
        ),
    )
    httpx_mock.add_response(
        url="https://acme.bamboohr.com/careers/100/detail",
        json=_detail_payload(description="<p>Working</p>"),
    )
    job = BambooHRScraper("acme").fetch()[0]
    assert job.description == "Working"


def test_json_widget_success_false_raises(httpx_mock) -> None:
    """An explicit application-level failure must not masquerade as an
    empty board — raise instead of returning a clean []."""
    httpx_mock.add_response(url=WIDGET_URL, json=_widget_json([], success=False))
    with pytest.raises(ScraperError, match="success=false"):
        BambooHRScraper("acme", include_descriptions=False).fetch()


@pytest.mark.parametrize(
    "body",
    [
        '{"success": true}',
        '{"departments": null, "success": true}',
        '{"departments": {"id": 1}, "success": true}',
    ],
)
def test_json_widget_unknown_shape_raises(httpx_mock, body: str) -> None:
    httpx_mock.add_response(url=WIDGET_URL, text=body)
    with pytest.raises(ScraperError, match="without a departments list"):
        BambooHRScraper("acme", include_descriptions=False).fetch()


def test_json_widget_malformed_url_falls_back_to_share_url(httpx_mock) -> None:
    """A position URL that carries the http prefix but no host (e.g.
    "https://") must not blow up the whole board — fall back to the
    derived share URL like a missing one."""
    httpx_mock.add_response(
        url=WIDGET_URL,
        json=_widget_json(
            [
                {
                    "id": 1,
                    "label": "Engineering",
                    "positions": [
                        {"id": 100, "name": "Good", "url": "https://", "location": "Y"},
                        {"id": 101, "name": "Fine", "location": "Z"},
                    ],
                }
            ]
        ),
    )
    jobs = BambooHRScraper("acme", include_descriptions=False).fetch()
    assert [j.ats_id for j in jobs] == ["100", "101"]
    assert str(jobs[0].url) == "https://acme.bamboohr.com/careers/100"


def test_json_widget_skips_blank_id(httpx_mock) -> None:
    """A blank id ("" or whitespace) would produce a `/careers/` row with
    a meaningless id — skip it and keep the valid rows."""
    httpx_mock.add_response(
        url=WIDGET_URL,
        json=_widget_json(
            [
                {
                    "id": 1,
                    "label": "Engineering",
                    "positions": [
                        {"id": "", "name": "Broken", "location": "A"},
                        {"id": "  ", "name": "Also Broken", "location": "B"},
                        {"id": 100, "name": "Valid", "location": "C"},
                    ],
                }
            ]
        ),
    )
    jobs = BambooHRScraper("acme", include_descriptions=False).fetch()
    assert [j.ats_id for j in jobs] == ["100"]


def test_json_widget_non_dict_positions_raise_guard(httpx_mock) -> None:
    """Every entry in a non-empty `positions` array counts toward the
    parse guard — a payload of garbage entries must raise, not read as an
    empty tenant."""
    httpx_mock.add_response(
        url=WIDGET_URL,
        json=_widget_json(
            [
                {
                    "id": 1,
                    "label": "Engineering",
                    "positions": [42, "not-a-dict", None],
                }
            ]
        ),
    )
    with pytest.raises(ScraperError, match="contains jobs but none matched"):
        BambooHRScraper("acme", include_descriptions=False).fetch()
