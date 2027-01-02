"""Tests for the generic Eightfold scraper and its tenant subclasses
(Microsoft, Nvidia).

These tests pin four contracts:

1. Construction defaults — what `EightfoldScraper("foo")` resolves to with no
   extra args.
2. Subclass identity — Microsoft and Nvidia keep their stable `ATSType` even
   though the implementation is shared.
3. Parser robustness — Eightfold's response shape varies between tenants
   (string vs dict locations, ms vs sec timestamps, missing fields).
4. Concurrency + WAF behavior — pagination fans out using `data.count`,
   and 403s trigger an automatic httpcloak fallback in the default
   ``client_kind="auto"`` mode.
"""

from __future__ import annotations

import asyncio
import itertools
import re
import sys
import time
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from ats_scrapers.exceptions import CompanyNotFoundError, ScraperError
from ats_scrapers.models import ATSType
from ats_scrapers.scrapers import (
    EightfoldScraper,
    ScraperRegistry,
    get_scraper,
)
from ats_scrapers.scrapers.eightfold import (
    PAGE_SIZE,
    _detail_retry_delay,
    _extract_remote,
    _format_location,
    _is_retryable_status,
    _parse_ts,
    _retry_after_seconds,
)

# Detail enrichment fires per-job ``position_details`` GET calls after
# the search pass; tests that don't care about description ignore them.
pytestmark = pytest.mark.httpx_mock(
    assert_all_requests_were_expected=False,
)


# --- module-level fixtures --------------------------------------------------


@pytest.fixture(autouse=True)
def _fast_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    """Retries default to 3 with 1.5s base delay → up to 9s per failing test.
    Tests don't need that. Knock retries down to 1 and skip sleeps."""
    import ats_scrapers.scrapers.eightfold as ef
    monkeypatch.setattr(ef, "MAX_RETRIES", 1)
    monkeypatch.setattr(ef, "RETRY_BASE_DELAY", 0.0)
    # Most boards here announce more jobs than their pages give.
    monkeypatch.setattr(ef, "MOVED_WHILE_READ", 1_000)


# --- helpers ----------------------------------------------------------------

URL = "https://dolby.eightfold.ai/api/pcsx/search"


def _position(
    *,
    job_id: str = "100",
    title: str = "Engineer",
    location: str | None = "Remote",
    posted: int | str | None = None,
    position_url: str | None = "/careers/job/100",
) -> dict[str, Any]:
    p: dict[str, Any] = {"displayJobId": job_id, "name": title}
    if location is not None:
        p["locations"] = [location]
    if posted is not None:
        p["postedTs"] = posted
    if position_url is not None:
        p["positionUrl"] = position_url
    return p


def _page(positions: list[dict[str, Any]], *, count: int | None = None) -> dict[str, Any]:
    """Wrap positions in the canonical Eightfold response envelope.

    `count` is the **total job count** that drives fan-out. If omitted, we
    set it to len(positions) so the scraper believes the listing fits in
    one page and stops.
    """
    return {"data": {"positions": positions, "count": count if count is not None else len(positions)}}


def _mock_url(start: int, *, base: str = URL, domain: str = "dolby.com") -> str:
    return (
        f"{base}?domain={domain}&query=&location=&start={start}&sort_by=timestamp"
    )


def _smartapply_url(
    start: int,
    *,
    base: str = "https://frontier.eightfold.ai/api/apply/v2/jobs",
    domain: str = "frontier.com",
) -> str:
    return (
        f"{base}?domain={domain}&query=&location=&start={start}&sort_by=timestamp"
    )


# --- Construction & defaults -------------------------------------------------


def test_default_base_url_is_eightfold_subdomain() -> None:
    s = EightfoldScraper("dolby")
    assert s.base_url == "https://dolby.eightfold.ai"


def test_default_domain_is_dotcom() -> None:
    s = EightfoldScraper("dolby")
    assert s.domain == "dolby.com"


def test_default_company_name_is_titlecased_slug() -> None:
    s = EightfoldScraper("dolby")
    assert s.company_name == "Dolby"


def test_default_company_name_handles_dashed_slug() -> None:
    s = EightfoldScraper("palo-alto-networks")
    assert s.company_name == "Palo Alto Networks"


def test_default_job_url_host_falls_back_to_base_url() -> None:
    s = EightfoldScraper("dolby")
    assert s.job_url_host == s.base_url


def test_overrides_take_precedence() -> None:
    s = EightfoldScraper(
        "x",
        base_url="https://api.example.com",
        domain="example.io",
        company_name="Example Co",
        job_url_host="https://jobs.example.com",
    )
    assert s.base_url == "https://api.example.com"
    assert s.domain == "example.io"
    assert s.company_name == "Example Co"
    assert s.job_url_host == "https://jobs.example.com"


def test_trailing_slash_stripped_from_urls() -> None:
    s = EightfoldScraper(
        "x",
        base_url="https://api.example.com/",
        job_url_host="https://jobs.example.com/",
    )
    assert s.base_url == "https://api.example.com"
    assert s.job_url_host == "https://jobs.example.com"


def test_company_slug_and_timeout_propagated_to_base() -> None:
    s = EightfoldScraper("dolby", timeout=7.5)
    assert s.company_slug == "dolby"
    assert s.timeout == 7.5


def test_default_client_kind_is_auto() -> None:
    """Default behavior must probe httpx first and fall back to httpcloak
    only on 403. Changing this default would alter the cost profile."""
    assert EightfoldScraper("x").client_kind == "auto"


def test_client_kind_is_settable() -> None:
    assert EightfoldScraper("x", client_kind="httpx").client_kind == "httpx"
    assert EightfoldScraper("x", client_kind="httpcloak").client_kind == "httpcloak"


# --- Custom-domain tenants (e.g. Microsoft) ---------------------------------


def test_microsoft_via_eightfold_with_custom_domain() -> None:
    """Microsoft fronts Eightfold on a custom domain. Library users instantiate
    `EightfoldScraper` with the four overrides — there is no dedicated
    MicrosoftScraper class anymore (kept the dataset on `ats_type=eightfold`)."""
    s = EightfoldScraper(
        "microsoft",
        base_url="https://apply.careers.microsoft.com",
        domain="microsoft.com",
        company_name="Microsoft",
        job_url_host="https://jobs.careers.microsoft.com",
    )
    assert s.base_url == "https://apply.careers.microsoft.com"
    assert s.domain == "microsoft.com"
    assert s.company_name == "Microsoft"
    assert s.job_url_host == "https://jobs.careers.microsoft.com"
    assert s.ats is ATSType.EIGHTFOLD


# --- Registry ----------------------------------------------------------------


def test_registry_has_eightfold() -> None:
    assert ScraperRegistry.get(ATSType.EIGHTFOLD) is EightfoldScraper


def test_get_scraper_by_string_eightfold() -> None:
    s = get_scraper("eightfold", "dolby")
    assert isinstance(s, EightfoldScraper)
    assert s.company_slug == "dolby"


# --- fetch() via httpx: happy path & fan-out --------------------------------


def test_fetch_single_page_when_count_le_page_size(httpx_mock) -> None:
    """count <= 10 → no fan-out, only the start=0 request fires."""
    httpx_mock.add_response(
        url=_mock_url(0),
        json=_page([_position(job_id="A"), _position(job_id="B")], count=2),
    )
    jobs = EightfoldScraper("dolby").fetch()
    assert [j.ats_id for j in jobs] == ["A", "B"]
    assert jobs[0].title == "Engineer"
    assert jobs[0].company == "Dolby"
    assert jobs[0].ats_type is ATSType.EIGHTFOLD


def test_fetch_fans_out_using_count(httpx_mock) -> None:
    """count=25 → first page (start=0) returns 10, plus offsets 10 and 20."""
    httpx_mock.add_response(
        url=_mock_url(0),
        json=_page(
            [_position(job_id=f"P{i}") for i in range(10)],
            count=25,
        ),
    )
    httpx_mock.add_response(
        url=_mock_url(10),
        json=_page(
            [_position(job_id=f"P{i}") for i in range(10, 20)],
            count=25,
        ),
    )
    httpx_mock.add_response(
        url=_mock_url(20),
        json=_page(
            [_position(job_id=f"P{i}") for i in range(20, 25)],
            count=25,
        ),
    )
    jobs = EightfoldScraper("dolby").fetch()
    assert len(jobs) == 25
    # Order isn't guaranteed (concurrent fan-out), but the set must match.
    assert {j.ats_id for j in jobs} == {f"P{i}" for i in range(25)}


def _by_relevance(start: int) -> str:
    return _mock_url(start).replace("timestamp", "relevance")


def _numbered(*numbers: int) -> list[dict[str, Any]]:
    return [_position(job_id=f"P{i}") | {"id": i + 1} for i in numbers]


@pytest.fixture
def second_order(monkeypatch):
    monkeypatch.setattr("ats_scrapers.scrapers.eightfold.MOVED_WHILE_READ", 3)


def test_a_listing_short_of_its_count_is_read_in_another_order(httpx_mock, second_order) -> None:
    """Jobs 10 to 14 are on no page: the second one repeats some of the first."""
    httpx_mock.add_response(url=_mock_url(0), json=_page(_numbered(*range(10)), count=20))
    httpx_mock.add_response(url=_mock_url(10), json=_page(_numbered(*range(5), *range(15, 20)), count=20))
    httpx_mock.add_response(url=_by_relevance(0), json=_page(_numbered(*range(19, 9, -1)), count=20))
    httpx_mock.add_response(url=_by_relevance(10), json=_page(_numbered(*range(9, -1, -1)), count=20), is_optional=True)
    jobs = EightfoldScraper("dolby").fetch()
    assert sorted(j.ats_id for j in jobs) == sorted(f"P{i}" for i in range(20))


@pytest.mark.parametrize("second_page", [
    _numbered(*range(10, 17)),  # Three closed while it was read.
    [_position(job_id="P9") | {"id": i + 1} for i in range(10, 20)],  # One requisition, several positions.
])
def test_a_whole_listing_is_read_once(httpx_mock, second_order, second_page) -> None:
    httpx_mock.add_response(url=_mock_url(0), json=_page(_numbered(*range(10)), count=20))
    httpx_mock.add_response(url=_mock_url(10), json=_page(second_page, count=20))
    EightfoldScraper("dolby", include_descriptions=False).fetch()
    assert len(httpx_mock.get_requests()) == 2


def test_a_long_listing_is_not_read_twice(httpx_mock, second_order, monkeypatch) -> None:
    monkeypatch.setattr("ats_scrapers.scrapers.eightfold.MAX_READ_TWICE", 19)
    httpx_mock.add_response(url=_mock_url(0), json=_page(_numbered(*range(10)), count=20))
    httpx_mock.add_response(url=_mock_url(10), json=_page(_numbered(*range(10)), count=20))
    assert len(EightfoldScraper("dolby").fetch()) == 10


@pytest.mark.parametrize("status", [403, 404, 500])
def test_a_refused_second_order_keeps_the_first(httpx_mock, second_order, status: int) -> None:
    httpx_mock.add_response(url=_mock_url(0), json=_page(_numbered(*range(10)), count=20))
    httpx_mock.add_response(url=_mock_url(10), json=_page(_numbered(*range(10)), count=20))
    httpx_mock.add_response(url=_by_relevance(0), status_code=status, is_optional=True)
    httpx_mock.add_response(url=_by_relevance(10), status_code=status, is_optional=True)
    assert len(EightfoldScraper("dolby").fetch()) == 10


def test_fetch_falls_back_to_smartapply_when_pcsx_is_disabled(httpx_mock) -> None:
    """Some Eightfold tenants expose jobs through SmartApply instead of PCSX."""
    api = "https://frontier.eightfold.ai/api/pcsx/search"
    httpx_mock.add_response(
        url=_mock_url(0, base=api, domain="frontier.com"),
        status_code=403,
        json={"message": "PCSX is not enabled for this user."},
    )
    httpx_mock.add_response(
        url=_smartapply_url(0),
        json={
            "positions": [
                {
                    "id": 42030927,
                    "name": "Sales Advisor",
                    "location": "Dallas,TX,United States",
                    "locations": ["Dallas,TX,United States"],
                    "department": "Sales",
                    "business_unit": "Sales",
                    "t_update": 1779491393,
                    "ats_job_id": "ats-1",
                    "display_job_id": "REQ-1",
                    "job_description": "<p>Sell things</p>",
                    "work_location_option": "hybrid",
                    "canonicalPositionUrl": (
                        "https://careers.frontier.com/careers/job/42030927"
                    ),
                }
            ],
            "count": 11,
        },
    )
    httpx_mock.add_response(
        url=_smartapply_url(10),
        json={
            "positions": [
                {
                    "id": 42030928,
                    "posting_name": "Network Engineer",
                    "locations": ["Remote,United States"],
                    "t_create": 1779491394,
                    "display_job_id": "REQ-2",
                    "canonicalPositionUrl": (
                        "https://careers.frontier.com/careers/job/42030928"
                    ),
                }
            ],
            "count": 11,
        },
    )

    jobs = EightfoldScraper(
        "frontier",
        base_url="https://frontier.eightfold.ai",
        domain="frontier.com",
        company_name="Frontier",
    ).fetch()

    assert [j.title for j in jobs] == ["Sales Advisor", "Network Engineer"]
    assert str(jobs[0].url) == "https://careers.frontier.com/careers/job/42030927"
    assert jobs[0].ats_id == "REQ-1"
    assert jobs[0].requisition_id == "ats-1"
    assert jobs[0].company == "Frontier"
    assert jobs[0].department == "Sales"
    assert jobs[0].description == "Sell things"
    assert jobs[0].is_remote is None
    assert jobs[0].raw == {
        "work_location_option": "hybrid",
        "business_unit": "Sales",
    }
    assert jobs[1].location == "Remote,United States"


def test_departments_given_as_a_list_are_joined(httpx_mock) -> None:
    httpx_mock.add_response(url=_mock_url(0, base="https://fluor.eightfold.ai/api/pcsx/search", domain="fluor.com"),
                            status_code=403, json={"message": "PCSX is not enabled for this user."})
    positions = [
        {"id": 1, "name": "HSE Advisor", "department": ["HSE"], "canonicalPositionUrl": "/careers/job/1"},
        {"id": 2, "name": "Estimator", "department": ["Project Controls", "Estimating", "Estimating"],
         "canonicalPositionUrl": "/careers/job/2"},
        {"id": 3, "name": "Buyer", "department": [], "canonicalPositionUrl": "/careers/job/3"},
    ]
    httpx_mock.add_response(
        url=_smartapply_url(0, base="https://fluor.eightfold.ai/api/apply/v2/jobs", domain="fluor.com"),
        json={"positions": positions, "count": 3},
    )

    jobs = EightfoldScraper("fluor", domain="fluor.com").fetch()

    assert [j.department for j in jobs] == ["HSE", "Project Controls, Estimating", None]


@pytest.mark.parametrize(
    ("careers_status", "error"),
    [(404, CompanyNotFoundError), (200, ScraperError)],
)
def test_smartapply_refusal_is_not_found_only_without_a_careers_page(
    httpx_mock, careers_status, error
) -> None:
    httpx_mock.add_response(
        url=_mock_url(0, base="https://frontier.eightfold.ai/api/pcsx/search", domain="frontier.com"),
        status_code=403,
        json={"message": "PCSX is not enabled for this user."},
    )
    httpx_mock.add_response(
        url=_smartapply_url(0), status_code=403, json={"message": "Not authorized for PCSX"}
    )
    httpx_mock.add_response(
        url="https://frontier.eightfold.ai/careers", status_code=careers_status
    )
    with pytest.raises(error) as excinfo:
        EightfoldScraper("frontier", domain="frontier.com").fetch()
    if error is ScraperError:
        assert not isinstance(excinfo.value, CompanyNotFoundError)
        assert "returned 403" in str(excinfo.value)


def test_fetch_returns_empty_when_first_page_empty(httpx_mock) -> None:
    httpx_mock.add_response(url=_mock_url(0), json=_page([], count=0))
    assert EightfoldScraper("dolby").fetch() == []


def test_preserves_requisition_id_equal_to_ats_id(httpx_mock) -> None:
    httpx_mock.add_response(
        url=_mock_url(0),
        json=_page([_position(job_id="R-123")]),
    )

    job = EightfoldScraper("dolby", include_descriptions=False).fetch()[0]

    assert job.ats_id == "R-123"
    assert job.requisition_id == "R-123"


def test_fetch_dedupes_jobs_with_same_ats_id(httpx_mock) -> None:
    """If concurrent pages return the same `displayJobId` (the listing can
    shift between requests), the final list must contain each id once."""
    httpx_mock.add_response(
        url=_mock_url(0),
        json=_page(
            [_position(job_id=f"P{i}") for i in range(10)],
            count=15,
        ),
    )
    # Second page repeats the last 5 of page one
    httpx_mock.add_response(
        url=_mock_url(10),
        json=_page(
            [_position(job_id=f"P{i}") for i in range(5, 15)],
            count=15,
        ),
    )
    jobs = EightfoldScraper("dolby").fetch()
    assert len({j.ats_id for j in jobs}) == len(jobs)
    assert {j.ats_id for j in jobs} == {f"P{i}" for i in range(15)}


def test_fetch_handles_missing_data_envelope(httpx_mock) -> None:
    httpx_mock.add_response(url=_mock_url(0), json={})
    assert EightfoldScraper("dolby").fetch() == []


def test_fetch_handles_zero_count_on_first_page(httpx_mock) -> None:
    """count=0 with empty positions — early-exit short-circuit."""
    httpx_mock.add_response(url=_mock_url(0), json=_page([], count=0))
    assert EightfoldScraper("dolby").fetch() == []


def test_fetch_handles_count_exactly_at_page_size_boundary(httpx_mock) -> None:
    """count == PAGE_SIZE (10) means exactly one page. No fan-out should fire
    — if it did, the test would error on a missing mock for start=10."""
    httpx_mock.add_response(
        url=_mock_url(0),
        json=_page([_position(job_id=f"P{i}") for i in range(10)], count=10),
    )
    jobs = EightfoldScraper("dolby").fetch()
    assert len(jobs) == 10


# --- fetch(): custom-domain tenants emit the right URL host -----------------


def test_microsoft_via_custom_domain_keeps_eightfold_ats_type(httpx_mock) -> None:
    """Microsoft jobs are tagged `eightfold` (the underlying ATS) and use
    the public job-rendering host, not the API host."""
    api = "https://apply.careers.microsoft.com/api/pcsx/search"
    httpx_mock.add_response(
        url=_mock_url(0, base=api, domain="microsoft.com"),
        json=_page([_position(job_id="MS-1")], count=1),
    )
    jobs = EightfoldScraper(
        "microsoft",
        base_url="https://apply.careers.microsoft.com",
        domain="microsoft.com",
        company_name="Microsoft",
        job_url_host="https://jobs.careers.microsoft.com",
    ).fetch()
    assert jobs[0].ats_type is ATSType.EIGHTFOLD
    assert jobs[0].company == "Microsoft"
    assert str(jobs[0].url).startswith("https://jobs.careers.microsoft.com")


# --- the employer's website ---------------------------------------------------


def test_jobs_carry_the_domain_the_board_answered_for(httpx_mock) -> None:
    """A board asked with a domain other than its own lists no job, so a
    listing confirms the domain the scraper sent."""
    httpx_mock.add_response(
        url=_mock_url(0, base="https://apply.careers.microsoft.com/api/pcsx/search", domain="microsoft.com"),
        json=_page([_position(job_id="MS-1"), _position(job_id="MS-2")], count=2),
    )

    jobs = EightfoldScraper(
        "microsoft", base_url="https://apply.careers.microsoft.com", domain="microsoft.com"
    ).fetch()

    assert [str(j.company_website) for j in jobs] == ["https://microsoft.com/"] * 2


def test_the_default_domain_is_kept_once_the_board_lists_jobs(httpx_mock) -> None:
    httpx_mock.add_response(url=_mock_url(0), json=_page([_position(job_id="A")], count=1))

    (job,) = EightfoldScraper("dolby").fetch()

    assert str(job.company_website) == "https://dolby.com/"


# --- _parse_job: URL resolution ----------------------------------------------


def test_parse_job_relative_position_url_uses_job_url_host(httpx_mock) -> None:
    httpx_mock.add_response(
        url=_mock_url(0),
        json=_page(
            [_position(job_id="X", position_url="/careers/job/X")],
            count=1,
        ),
    )
    jobs = EightfoldScraper("dolby").fetch()
    assert str(jobs[0].url) == "https://dolby.eightfold.ai/careers/job/X"


def test_parse_job_absolute_position_url_used_as_is(httpx_mock) -> None:
    httpx_mock.add_response(
        url=_mock_url(0),
        json=_page(
            [
                _position(
                    job_id="X",
                    position_url="https://elsewhere.example.com/job/X",
                )
            ],
            count=1,
        ),
    )
    jobs = EightfoldScraper("dolby").fetch()
    assert str(jobs[0].url) == "https://elsewhere.example.com/job/X"


def test_parse_job_prefers_canonical_position_url(httpx_mock) -> None:
    """When both are present, the canonical URL wins over the raw
    ``positionUrl`` to avoid non-canonical job links."""
    httpx_mock.add_response(
        url=_mock_url(0),
        json=_page(
            [
                {
                    "displayJobId": "X",
                    "name": "X",
                    "positionUrl": "/careers/job/X?utm=noise",
                    "canonicalPositionUrl": "/careers/job/X",
                }
            ],
            count=1,
        ),
    )
    jobs = EightfoldScraper("dolby").fetch()
    assert str(jobs[0].url) == "https://dolby.eightfold.ai/careers/job/X"


def test_parse_job_posted_at_prefers_creation_over_update(httpx_mock) -> None:
    """For SmartApply jobs carrying both, ``posted_at`` must reflect the
    creation time (``t_create``), not the last-edit time (``t_update``)."""
    httpx_mock.add_response(
        url=_mock_url(0),
        json=_page(
            [
                {
                    "displayJobId": "X",
                    "name": "X",
                    "positionUrl": "/job/x",
                    "t_create": "2024-01-01T00:00:00Z",
                    "t_update": "2025-12-31T00:00:00Z",
                }
            ],
            count=1,
        ),
    )
    jobs = EightfoldScraper("dolby").fetch()
    assert jobs[0].posted_at == _parse_ts("2024-01-01T00:00:00Z")


def test_parse_job_missing_position_url_falls_back_to_synthetic(httpx_mock) -> None:
    httpx_mock.add_response(
        url=_mock_url(0),
        json=_page(
            [_position(job_id="X", position_url=None)],
            count=1,
        ),
    )
    jobs = EightfoldScraper("dolby").fetch()
    assert str(jobs[0].url) == "https://dolby.eightfold.ai/careers/job/X"


def test_custom_domain_uses_separate_jobs_host(httpx_mock) -> None:
    """When `job_url_host` differs from `base_url` (Microsoft's setup),
    relative `positionUrl`s must be prepended with the job host, not the
    API host."""
    api = "https://apply.careers.microsoft.com/api/pcsx/search"
    httpx_mock.add_response(
        url=_mock_url(0, base=api, domain="microsoft.com"),
        json=_page(
            [{"displayJobId": "X", "name": "X", "positionUrl": "/careers/job/X"}],
            count=1,
        ),
    )
    jobs = EightfoldScraper(
        "microsoft",
        base_url="https://apply.careers.microsoft.com",
        domain="microsoft.com",
        company_name="Microsoft",
        job_url_host="https://jobs.careers.microsoft.com",
    ).fetch()
    assert str(jobs[0].url) == "https://jobs.careers.microsoft.com/careers/job/X"


# --- _parse_job: ats_id fallback chain ---------------------------------------


@pytest.mark.parametrize(
    ("payload", "expected_id"),
    [
        ({"displayJobId": "DJ", "id": "I", "atsJobId": "A"}, "DJ"),
        ({"id": "I", "atsJobId": "A"}, "I"),
        ({"atsJobId": "A"}, "A"),
        ({}, ""),
    ],
)
def test_parse_job_ats_id_fallback_chain(
    httpx_mock, payload: dict[str, Any], expected_id: str
) -> None:
    payload = {**payload, "name": "X", "positionUrl": "/job/x"}
    httpx_mock.add_response(url=_mock_url(0), json=_page([payload], count=1))
    jobs = EightfoldScraper("dolby").fetch()
    assert jobs[0].ats_id == expected_id


def test_parse_job_title_fallback_to_untitled(httpx_mock) -> None:
    httpx_mock.add_response(
        url=_mock_url(0),
        json=_page(
            [{"displayJobId": "X", "positionUrl": "/job/x"}],
            count=1,
        ),
    )
    jobs = EightfoldScraper("dolby").fetch()
    assert jobs[0].title == "Untitled"


def test_parse_job_prefers_name_over_title_field(httpx_mock) -> None:
    httpx_mock.add_response(
        url=_mock_url(0),
        json=_page(
            [
                {
                    "displayJobId": "X",
                    "name": "From name",
                    "title": "From title",
                    "positionUrl": "/job/x",
                }
            ],
            count=1,
        ),
    )
    jobs = EightfoldScraper("dolby").fetch()
    assert jobs[0].title == "From name"


# --- _format_location: helper unit tests -------------------------------------


def test_format_location_prefers_standardized_over_locations() -> None:
    assert _format_location(
        {"standardizedLocations": ["Standardized City"], "locations": ["Raw City"]}
    ) == "Standardized City"


def test_format_location_string_list_strips_entries() -> None:
    assert _format_location({"locations": ["  Berlin  "]}) == "Berlin"


def test_format_location_dict_list_uses_city_and_country() -> None:
    assert _format_location({"locations": [{"city": "Paris", "country": "FR"}]}) == "Paris, FR"
    assert _format_location({"locations": [{"city": "Paris"}]}) == "Paris"


def test_format_location_dict_list_falls_back_to_country() -> None:
    assert _format_location({"locations": [{"country": "FR"}]}) == "FR"


def test_format_location_dict_list_falls_back_to_name() -> None:
    assert _format_location({"locations": [{"name": "Some Region"}]}) == "Some Region"


def test_format_location_primary_location_dict() -> None:
    assert _format_location({"primaryLocation": {"city": "Tokyo"}}) == "Tokyo"


def test_format_location_primary_location_string() -> None:
    assert _format_location({"primaryLocation": "Singapore"}) == "Singapore"


def test_format_location_snake_case_key_alias() -> None:
    assert _format_location({"primary_location": {"city": "Madrid"}}) == "Madrid"


def test_format_location_returns_none_when_all_missing() -> None:
    assert _format_location({}) is None


def test_format_location_skips_empty_string_in_list() -> None:
    assert _format_location(
        {"standardizedLocations": ["   "], "locations": ["Berlin"]}
    ) == "Berlin"


def test_format_location_empty_list_falls_through() -> None:
    assert _format_location(
        {"standardizedLocations": [], "locations": ["Berlin"]}
    ) == "Berlin"


def test_format_location_keeps_every_listed_location() -> None:
    """Multi-location postings list each office; entries already carry
    commas, so they are joined with "; "."""
    assert _format_location(
        {"locations": ["Toronto, ON, Canada", "Berlin, Germany", "Toronto, ON, Canada"]}
    ) == "Toronto, ON, Canada; Berlin, Germany"


def test_format_location_dict_list_keeps_every_location() -> None:
    assert _format_location(
        {"locations": [{"city": "Paris", "country": "FR"}, {"city": "Lyon"}, {}]}
    ) == "Paris, FR; Lyon"


def test_format_location_dict_list_keeps_same_named_cities_apart() -> None:
    """Deduping on the city alone would drop one of two offices."""
    assert _format_location(
        {"locations": [
            {"city": "London", "country": "CA"},
            {"city": "London", "country": "GB"},
            {"city": "London", "country": "GB"},
        ]}
    ) == "London, CA; London, GB"


def test_format_location_dict_blank_fields_do_not_block_the_fallback() -> None:
    assert _format_location({"locations": [{"city": " ", "country": "FR"}]}) == "FR"
    assert _format_location(
        {"locations": [{"city": "", "country": None, "name": " EMEA "}]}
    ) == "EMEA"
    assert _format_location(
        {"locations": [{"city": 7, "country": ["FR"]}], "primaryLocation": "Lyon"}
    ) == "Lyon"


def test_format_location_skips_blank_entries_in_list() -> None:
    assert _format_location(
        {"standardizedLocations": ["  ", "Austin, TX, US"], "locations": ["Austin"]}
    ) == "Austin, TX, US"


def test_multi_location_posting_keeps_all_locations(httpx_mock) -> None:
    httpx_mock.add_response(
        url=_mock_url(0),
        json=_page(
            [
                {
                    "displayJobId": "M1",
                    "name": "Engineer",
                    "positionUrl": "/careers/job/M1",
                    "locations": ["Berlin, Germany", "Munich, Germany"],
                }
            ],
            count=1,
        ),
    )
    jobs = EightfoldScraper("dolby", include_descriptions=False).fetch()
    assert jobs[0].location == "Berlin, Germany; Munich, Germany"


# --- _parse_ts: timestamp helper ---------------------------------------------


def test_parse_ts_iso_string_with_z_suffix() -> None:
    result = _parse_ts("2026-04-01T12:00:00Z")
    assert result is not None
    assert result.replace(tzinfo=None) == datetime(2026, 4, 1, 12, 0, 0)
    assert result.tzinfo is not None


def test_parse_ts_iso_string_with_offset() -> None:
    result = _parse_ts("2026-04-01T12:00:00+02:00")
    assert result is not None
    assert result.astimezone(UTC).replace(tzinfo=None) == datetime(
        2026, 4, 1, 10, 0, 0
    )


def test_parse_ts_unix_seconds() -> None:
    result = _parse_ts(1767225600)
    assert result is not None
    assert result.year == 2026


def test_parse_ts_unix_milliseconds() -> None:
    """Values > 1e10 are treated as milliseconds (Eightfold's default)."""
    result = _parse_ts(1767225600000)
    assert result is not None
    assert result.year == 2026


@pytest.mark.parametrize("value", [1767225600, 1767225600000])
def test_parse_ts_epoch_is_utc_aware(value: int) -> None:
    """Epoch values are UTC instants; the result must not depend on the
    host's local timezone, and must compare with the ISO-string path."""
    result = _parse_ts(value)
    assert result is not None
    assert result.tzinfo is UTC
    assert result == datetime(2026, 1, 1, tzinfo=UTC)
    assert result == _parse_ts("2026-01-01T00:00:00Z")


def test_parse_ts_none_returns_none() -> None:
    assert _parse_ts(None) is None


def test_parse_ts_invalid_string_returns_none() -> None:
    assert _parse_ts("not a date") is None


def test_parse_ts_creation_ts_used_when_posted_ts_missing(httpx_mock) -> None:
    httpx_mock.add_response(
        url=_mock_url(0),
        json=_page(
            [
                {
                    "displayJobId": "X",
                    "name": "X",
                    "positionUrl": "/job/x",
                    "creationTs": 1767225600000,
                }
            ],
            count=1,
        ),
    )
    jobs = EightfoldScraper("dolby").fetch()
    assert jobs[0].posted_at is not None
    assert jobs[0].posted_at.year == 2026


# --- HTTP error handling -----------------------------------------------------


def test_fetch_raises_on_404(httpx_mock) -> None:
    """404 is non-retryable (the tenant doesn't exist) — fail fast."""
    httpx_mock.add_response(url=_mock_url(0), status_code=404)
    with pytest.raises(ScraperError, match="404"):
        EightfoldScraper("dolby").fetch()


def test_fetch_raises_on_5xx(httpx_mock) -> None:
    httpx_mock.add_response(url=_mock_url(0), status_code=503, is_reusable=True)
    with pytest.raises(ScraperError, match="503"):
        EightfoldScraper("dolby").fetch()


def test_fetch_raises_on_network_failure(httpx_mock) -> None:
    httpx_mock.add_exception(
        httpx.ConnectError("DNS lookup failed"),
        url=_mock_url(0),
        is_reusable=True,
    )
    with pytest.raises(ScraperError, match="DNS lookup failed"):
        EightfoldScraper("dolby").fetch()


def test_fetch_error_message_includes_company_name(httpx_mock) -> None:
    """When debugging across many tenants, the error must say WHICH tenant
    failed."""
    httpx_mock.add_response(url=_mock_url(0), status_code=500, is_reusable=True)
    with pytest.raises(ScraperError, match="Dolby"):
        EightfoldScraper("dolby").fetch()


def test_fetch_error_on_paginated_page_includes_offset(httpx_mock) -> None:
    """A failure mid-pagination should mention the start offset for triage."""
    httpx_mock.add_response(
        url=_mock_url(0),
        json=_page(
            [_position(job_id=f"P{i}") for i in range(10)],
            count=20,
        ),
    )
    httpx_mock.add_response(url=_mock_url(10), status_code=500, is_reusable=True)
    with pytest.raises(ScraperError, match="start=10"):
        EightfoldScraper("dolby").fetch()


# --- Retry behavior (ported from legacy Microsoft scraper) ------------------


def test_retries_on_500_then_succeeds(monkeypatch, httpx_mock) -> None:
    """Transient 500 → retry → succeed. The legacy Microsoft scraper hits
    this path on ~1% of requests; without retries the whole scrape fails."""
    import ats_scrapers.scrapers.eightfold as ef
    monkeypatch.setattr(ef, "MAX_RETRIES", 3)

    httpx_mock.add_response(url=_mock_url(0), status_code=500)
    httpx_mock.add_response(
        url=_mock_url(0),
        json=_page([_position(job_id="OK")], count=1),
    )

    jobs = EightfoldScraper("dolby").fetch()
    assert [j.ats_id for j in jobs] == ["OK"]


def test_retries_on_429_then_succeeds(monkeypatch, httpx_mock) -> None:
    """Rate limits should back off and retry, not crash the run."""
    import ats_scrapers.scrapers.eightfold as ef
    monkeypatch.setattr(ef, "MAX_RETRIES", 3)

    httpx_mock.add_response(url=_mock_url(0), status_code=429)
    httpx_mock.add_response(
        url=_mock_url(0),
        json=_page([_position(job_id="OK")], count=1),
    )

    jobs = EightfoldScraper("dolby").fetch()
    assert [j.ats_id for j in jobs] == ["OK"]


def test_429_with_retry_after_header_is_honored(monkeypatch, httpx_mock) -> None:
    """When the server tells us how long to wait, we should honour it
    rather than apply our own backoff."""
    import ats_scrapers.scrapers.eightfold as ef
    monkeypatch.setattr(ef, "MAX_RETRIES", 3)

    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    httpx_mock.add_response(
        url=_mock_url(0),
        status_code=429,
        headers={"Retry-After": "7"},
    )
    httpx_mock.add_response(
        url=_mock_url(0),
        json=_page([_position(job_id="OK")], count=1),
    )

    EightfoldScraper("dolby").fetch()
    assert 7.0 in sleeps  # we honoured the server hint


def test_retries_exhausted_raises(monkeypatch, httpx_mock) -> None:
    """All 3 attempts return 500 → final ScraperError mentions retries."""
    import ats_scrapers.scrapers.eightfold as ef
    monkeypatch.setattr(ef, "MAX_RETRIES", 3)

    httpx_mock.add_response(url=_mock_url(0), status_code=500, is_reusable=True)

    with pytest.raises(ScraperError, match="retries"):
        EightfoldScraper("dolby").fetch()


def test_company_group_that_no_longer_exists_is_not_found(httpx_mock) -> None:
    httpx_mock.add_response(
        url=_mock_url(0),
        status_code=404,
        text="<html><body>&nbsp;Eightfold Group ID not found: dolby.com</body></html>",
    )
    with pytest.raises(CompanyNotFoundError, match=r"dolby\.com"):
        EightfoldScraper("dolby").fetch()


def test_404_does_not_trigger_retries(monkeypatch, httpx_mock) -> None:
    """404 means "this tenant doesn't exist" — retrying is wasted time."""
    import ats_scrapers.scrapers.eightfold as ef
    monkeypatch.setattr(ef, "MAX_RETRIES", 3)

    # Only ONE 404 mock — if we retry, the second request has no mock and the
    # test fails with a different (much louder) error.
    httpx_mock.add_response(url=_mock_url(0), status_code=404)

    with pytest.raises(ScraperError, match="404"):
        EightfoldScraper("dolby").fetch()


# --- Edge block (405) on the listing ----------------------------------------


def test_listing_405_waits_out_the_block_then_lists(monkeypatch, httpx_mock) -> None:
    import ats_scrapers.scrapers.eightfold as ef
    sleeps = _record_sleeps(monkeypatch)
    httpx_mock.add_response(url=_mock_url(0), status_code=405)
    httpx_mock.add_response(url=_mock_url(0), json=_page([_position(job_id="OK")]))

    jobs = EightfoldScraper("dolby").fetch()

    assert [j.ats_id for j in jobs] == ["OK"]
    assert sleeps == [ef.BLOCK_COOLOFF_DELAYS[0]]


def test_listing_405_mid_pagination_waits_and_keeps_going(
    monkeypatch, httpx_mock
) -> None:
    _record_sleeps(monkeypatch)
    httpx_mock.add_response(
        url=_mock_url(0),
        json=_page([_position(job_id=f"A{i}") for i in range(10)], count=20),
    )
    httpx_mock.add_response(url=_mock_url(10), status_code=405)
    httpx_mock.add_response(
        url=_mock_url(10),
        json=_page([_position(job_id=f"B{i}") for i in range(10)], count=20),
    )

    jobs = EightfoldScraper("dolby", include_descriptions=False).fetch()

    assert len(jobs) == 20


def test_listing_405_that_persists_raises_blocked(monkeypatch, httpx_mock) -> None:
    import ats_scrapers.scrapers.eightfold as ef
    sleeps = _record_sleeps(monkeypatch)
    httpx_mock.add_response(url=_mock_url(0), status_code=405, is_reusable=True)

    with pytest.raises(ScraperError, match=r"blocked \(405\) at start=0 after 2 attempts"):
        EightfoldScraper("dolby").fetch()

    # The next delay (90 s) is past MAX_RETRY_AFTER: no wait, the board fails.
    assert sleeps == [ef.BLOCK_COOLOFF_DELAYS[0]]
    assert len(httpx_mock.get_requests()) == 2


def test_smartapply_405_waits_out_the_block(monkeypatch, httpx_mock) -> None:
    _record_sleeps(monkeypatch)
    api = "https://frontier.eightfold.ai/api/pcsx/search"
    httpx_mock.add_response(
        url=_mock_url(0, base=api, domain="frontier.com"),
        status_code=403,
        json={"message": "PCSX is not enabled for this user."},
    )
    httpx_mock.add_response(url=_smartapply_url(0), status_code=405)
    httpx_mock.add_response(
        url=_smartapply_url(0),
        json={"positions": [{"id": 1, "name": "Sales Advisor"}], "count": 1},
    )

    jobs = EightfoldScraper("frontier", domain="frontier.com").fetch()

    assert [j.title for j in jobs] == ["Sales Advisor"]


# --- Rate limit (429) on the listing ----------------------------------------
# ``asyncio.sleep`` is faked in these tests, so the clock stands still and a
# recorded sleep is the distance from the pause start to the request's slot.


def _two_page_board(httpx_mock, *, second: list[dict[str, Any]] | None = None) -> None:
    httpx_mock.add_response(
        url=_mock_url(0),
        json=_page([_position(job_id=f"A{i}") for i in range(10)], count=20),
    )
    for response in second or []:
        httpx_mock.add_response(url=_mock_url(10), **response)


def test_listing_429_past_the_first_page_pauses_then_reads_on(
    monkeypatch, httpx_mock
) -> None:
    import ats_scrapers.scrapers.eightfold as ef
    sleeps = _record_sleeps(monkeypatch)
    _two_page_board(httpx_mock, second=[
        {"status_code": 429},
        {"json": _page([_position(job_id=f"B{i}") for i in range(10)], count=20)},
    ])

    jobs = EightfoldScraper("dolby", include_descriptions=False).fetch()

    assert len(jobs) == 20
    assert sleeps == [pytest.approx(ef.RATE_LIMIT_COOLOFF_DELAYS[0], abs=0.1)]


def test_listing_429_that_persists_fails_at_a_pause_past_the_cap(monkeypatch, httpx_mock) -> None:
    sleeps = _record_sleeps(monkeypatch)
    _two_page_board(httpx_mock, second=[{"status_code": 429, "is_reusable": True}])

    with pytest.raises(
        ScraperError, match=r"rate-limited \(429\) at start=10 after 4 refusals in a row"
    ):
        EightfoldScraper("dolby", include_descriptions=False).fetch()

    # The fourth pause (120 s) is past MAX_RETRY_AFTER.
    assert sleeps == [pytest.approx(d, abs=0.1) for d in (15.0, 30.0, 60.0)]
    assert len(httpx_mock.get_requests(url=_mock_url(10))) == 4


def test_listing_429_with_a_long_retry_after_is_a_refusal(monkeypatch, httpx_mock) -> None:
    sleeps = _record_sleeps(monkeypatch)
    _two_page_board(httpx_mock, second=[{"status_code": 429, "headers": {"Retry-After": "3600"}}])

    with pytest.raises(ScraperError, match=r"start=10, Retry-After 3600s"):
        EightfoldScraper("dolby", include_descriptions=False).fetch()

    assert sleeps == []


def test_listing_429_with_a_retry_after_past_the_cap_is_a_refusal(
    monkeypatch, httpx_mock
) -> None:
    sleeps = _record_sleeps(monkeypatch)
    _two_page_board(httpx_mock, second=[{"status_code": 429, "headers": {"Retry-After": "90"}}])

    with pytest.raises(ScraperError, match=r"start=10, Retry-After 90s"):
        EightfoldScraper("dolby", include_descriptions=False).fetch()

    assert sleeps == []


def test_listing_429_waits_at_least_the_retry_after(monkeypatch, httpx_mock) -> None:
    sleeps = _record_sleeps(monkeypatch)
    _two_page_board(httpx_mock, second=[
        {"status_code": 429, "headers": {"Retry-After": "40"}},
        {"json": _page([_position(job_id="B")], count=20)},
    ])

    jobs = EightfoldScraper("dolby", include_descriptions=False).fetch()

    assert len(jobs) == 11
    assert sleeps == [pytest.approx(40.0, abs=0.1)]


def test_first_page_429_with_a_retry_after_past_the_cap_fails_at_once(
    monkeypatch, httpx_mock
) -> None:
    import ats_scrapers.scrapers.eightfold as ef
    monkeypatch.setattr(ef, "MAX_RETRIES", 3)
    sleeps = _record_sleeps(monkeypatch)
    httpx_mock.add_response(
        url=_mock_url(0), status_code=429, headers={"Retry-After": "3600"}, is_reusable=True
    )

    with pytest.raises(ScraperError, match=r"rate-limited \(429\) at start=0, Retry-After 3600s"):
        EightfoldScraper("dolby").fetch()

    assert len(httpx_mock.get_requests()) == 1
    assert sleeps == []


def test_listing_429_on_the_first_page_fails_after_the_retries(
    monkeypatch, httpx_mock
) -> None:
    import ats_scrapers.scrapers.eightfold as ef
    monkeypatch.setattr(ef, "MAX_RETRIES", 3)
    sleeps = _record_sleeps(monkeypatch)
    httpx_mock.add_response(url=_mock_url(0), status_code=429, is_reusable=True)

    with pytest.raises(ScraperError, match=r"rate-limited \(429\) at start=0 after 3 retries"):
        EightfoldScraper("dolby").fetch()

    assert len(httpx_mock.get_requests()) == 3
    assert all(s < ef.RATE_LIMIT_COOLOFF_DELAYS[0] for s in sleeps)


def test_smartapply_429_past_the_first_page_pauses_then_reads_on(
    monkeypatch, httpx_mock
) -> None:
    _record_sleeps(monkeypatch)
    api = "https://frontier.eightfold.ai/api/pcsx/search"
    httpx_mock.add_response(
        url=_mock_url(0, base=api, domain="frontier.com"),
        status_code=403,
        json={"message": "PCSX is not enabled for this user."},
    )
    httpx_mock.add_response(
        url=_smartapply_url(0),
        json={"positions": [{"id": 1, "name": "A"}], "count": 11},
    )
    httpx_mock.add_response(url=_smartapply_url(10), status_code=429)
    httpx_mock.add_response(
        url=_smartapply_url(10),
        json={"positions": [{"id": 2, "name": "B"}], "count": 11},
    )

    jobs = EightfoldScraper("frontier", domain="frontier.com").fetch()

    assert [j.title for j in jobs] == ["A", "B"]


def test_listing_pace_pauses_once_per_burst_then_spaces_requests(monkeypatch) -> None:
    import ats_scrapers.scrapers.eightfold as ef
    sleeps = _record_sleeps(monkeypatch)

    async def run() -> None:
        pace = ef._ListingPace("Dolby")
        first, second = await pace.wait(), await pace.wait()
        pace.back_off(generation=first, retry_after=None, start=10)
        # Sent before the pause began: the same pause covers it.
        pace.back_off(generation=second, retry_after=None, start=20)
        for _ in range(3):
            await pace.wait()

    asyncio.run(run())

    assert sleeps == pytest.approx([15.0, 15.5, 16.0], abs=0.1)


def test_listing_pace_moves_a_waiting_request_behind_a_new_pause(monkeypatch) -> None:
    import ats_scrapers.scrapers.eightfold as ef
    sleeps: list[float] = []

    async def run() -> None:
        pace = ef._ListingPace("Dolby")
        pace.back_off(generation=0, retry_after=None, start=10)

        async def fake_sleep(seconds: float) -> None:
            sleeps.append(seconds)
            if len(sleeps) == 1:
                # Another page meets a 429 while this one waits for its slot.
                pace.back_off(generation=1, retry_after=None, start=20)

        monkeypatch.setattr(asyncio, "sleep", fake_sleep)
        assert await pace.wait() == 2

    asyncio.run(run())

    # No page was served between the two pauses, so the second one is longer.
    assert sleeps == pytest.approx([15.0, 30.0], abs=0.1)


def test_listing_pace_served_page_resets_the_pause_length(monkeypatch) -> None:
    import ats_scrapers.scrapers.eightfold as ef
    sleeps = _record_sleeps(monkeypatch)

    async def run() -> None:
        pace = ef._ListingPace("Dolby")
        pace.back_off(generation=0, retry_after=None, start=10)
        pace.note_served(await pace.wait())
        pace.back_off(generation=1, retry_after=None, start=20)
        await pace.wait()
        assert pace.interval == 2 * ef.RATE_LIMITED_INTERVAL

    asyncio.run(run())

    assert sleeps == pytest.approx([15.0, 15.0], abs=0.1)


def test_listing_pace_429_before_any_page_is_served_keeps_the_interval(
    monkeypatch,
) -> None:
    import ats_scrapers.scrapers.eightfold as ef
    _record_sleeps(monkeypatch)

    async def run() -> None:
        pace = ef._ListingPace("Dolby")
        pace.back_off(generation=0, retry_after=None, start=10)
        pace.back_off(generation=await pace.wait(), retry_after=None, start=10)
        assert pace.interval == ef.RATE_LIMITED_INTERVAL

    asyncio.run(run())


def test_listing_pace_page_sent_before_the_pause_keeps_the_pause_length(
    monkeypatch,
) -> None:
    import ats_scrapers.scrapers.eightfold as ef
    sleeps = _record_sleeps(monkeypatch)

    async def run() -> None:
        pace = ef._ListingPace("Dolby")
        first, second = await pace.wait(), await pace.wait()
        pace.back_off(generation=first, retry_after=None, start=10)
        pace.note_served(second)
        await pace.wait()
        pace.back_off(generation=1, retry_after=None, start=10)
        await pace.wait()

    asyncio.run(run())

    assert sleeps == pytest.approx([15.0, 30.0], abs=0.1)


def test_listing_pace_holds_concurrent_requests_through_a_new_pause(monkeypatch) -> None:
    # Real sleeps, scaled down. Only lower bounds are checked: a sleep never
    # ends early, but a busy machine can end it late.
    import ats_scrapers.scrapers.eightfold as ef
    monkeypatch.setattr(ef, "RATE_LIMIT_COOLOFF_DELAYS", (0.1, 0.2, 0.4, 0.8))
    monkeypatch.setattr(ef, "RATE_LIMITED_INTERVAL", 0.02)

    async def run() -> tuple[float, list[float]]:
        loop = asyncio.get_running_loop()
        pace = ef._ListingPace("Dolby")
        pace.back_off(generation=await pace.wait(), retry_after=None, start=10)
        starts: list[float] = []

        async def request() -> None:
            await pace.wait()
            starts.append(loop.time())

        tasks = [asyncio.create_task(request()) for _ in range(4)]
        await asyncio.sleep(0)  # each task takes its slot and sleeps
        # Another page meets a 429 while the four wait for their slots.
        second_pause = loop.time()
        pace.back_off(generation=1, retry_after=None, start=20)
        await asyncio.gather(*tasks)
        return second_pause, sorted(starts)

    second_pause, starts = asyncio.run(run())

    for k, start in enumerate(starts):
        assert start >= second_pause + 0.2 + k * 0.02 - 0.005


# --- Routes: a refused or failed request moves to the next address ----------


A = "http://a.test:1"
B = "http://b.test:1"


@pytest.fixture
def sent_routes(monkeypatch: pytest.MonkeyPatch) -> list[str | None]:
    """The route of each request sent: the proxy its client was opened with,
    ``""`` for a direct client."""
    sent: list[str | None] = []
    real = httpx.AsyncClient

    def client(**options: Any) -> httpx.AsyncClient:
        route = options.get("proxy") or ("" if options.get("trust_env") is False else None)

        async def note(request: httpx.Request) -> None:
            sent.append(route)

        return real(**options, event_hooks={"request": [note]})

    monkeypatch.setattr(httpx, "AsyncClient", client)
    return sent


def _scraper_with_routes(*others: str, **kwargs: Any) -> EightfoldScraper:
    scraper = EightfoldScraper("dolby", proxy=A, **kwargs)
    scraper.retry_routes = list(others)
    return scraper


def test_a_refused_page_moves_to_the_next_route_at_once_and_stays(
    monkeypatch, httpx_mock, sent_routes
) -> None:
    import ats_scrapers.scrapers.eightfold as ef
    monkeypatch.setattr(ef, "MAX_RETRIES", 3)
    sleeps = _record_sleeps(monkeypatch)
    httpx_mock.add_response(url=_mock_url(0), status_code=429, headers={"Retry-After": "1800"})
    _two_page_board(httpx_mock, second=[{"json": _page([_position(job_id="B")], count=20)}])

    jobs = _scraper_with_routes("", B, include_descriptions=False).fetch()

    assert len(jobs) == 11
    assert sent_routes == [A, "", ""]
    assert sleeps == []


@pytest.mark.parametrize(
    "failure",
    [{"status_code": 503}, {"status_code": 405}, {"exception": httpx.ConnectError("boom")}],
)
def test_a_failed_page_moves_to_the_next_route_at_once(
    monkeypatch, httpx_mock, sent_routes, failure: dict[str, Any]
) -> None:
    import ats_scrapers.scrapers.eightfold as ef
    monkeypatch.setattr(ef, "MAX_RETRIES", 3)
    sleeps = _record_sleeps(monkeypatch)
    if "exception" in failure:
        httpx_mock.add_exception(failure["exception"], url=_mock_url(0))
    else:
        httpx_mock.add_response(url=_mock_url(0), **failure)
    httpx_mock.add_response(url=_mock_url(0), json=_page([_position(job_id="OK")]))

    jobs = _scraper_with_routes(B).fetch()

    assert [j.ats_id for j in jobs] == ["OK"]
    assert sent_routes == [A, B]
    assert sleeps == []


@pytest.mark.parametrize(("headers", "rest"), [({}, 15.0), ({"Retry-After": "3600"}, 60.0)])
def test_a_paced_429_rests_only_the_refused_route_at_most_the_cap(
    monkeypatch, httpx_mock, sent_routes, headers: dict[str, str], rest: float
) -> None:
    import ats_scrapers.scrapers.eightfold as ef
    sleeps = _record_sleeps(monkeypatch)
    _two_page_board(httpx_mock, second=[
        {"status_code": 429, "headers": headers},
        {"status_code": 429, "headers": headers},
        {"json": _page([_position(job_id="B")], count=20)},
    ])

    jobs = _scraper_with_routes(B, include_descriptions=False).fetch()

    assert len(jobs) == 11
    # A refused, B took the page at once and was refused too: the page waits
    # for the end of A's rest, the shorter one, then for its paced slot.
    assert sent_routes == [A, A, B, A]
    assert sleeps == pytest.approx([rest, ef.RATE_LIMITED_INTERVAL], abs=0.1)


@pytest.mark.parametrize(
    "refusal", [{"status_code": 405}, {"status_code": 429, "headers": {"Retry-After": "3600"}}]
)
def test_a_refused_detail_moves_to_the_next_route_at_once(
    detail_retries, monkeypatch, httpx_mock, sent_routes, refusal: dict[str, Any]
) -> None:
    sleeps = _record_sleeps(monkeypatch)
    _search_with_jobs(httpx_mock, ["100"])
    httpx_mock.add_response(url=DETAIL_URL, **refusal)
    httpx_mock.add_response(url=DETAIL_URL, json=_detail_ok())

    scraper = _scraper_with_routes(B)
    jobs = scraper.fetch()

    assert jobs[0].description == "<p>Desc</p>"
    assert sent_routes == [A, A, A, B]
    assert sleeps == []
    assert scraper._detail_blocked is False


def test_a_wait_for_a_rest_also_waits_out_the_route_moved_to_meanwhile(monkeypatch) -> None:
    import ats_scrapers.scrapers.eightfold as ef

    async def run() -> list[float]:
        loop = asyncio.get_running_loop()
        waits: list[float] = []
        async with ef._Routes(A, [B]) as routes:
            now = loop.time()
            routes._resting_until = {0: now + 60.0, 1: now + 30.0}
            routes._current = 1

            async def sleep(seconds: float) -> None:
                waits.append(seconds)
                if len(waits) == 1:
                    # A sibling, refused on B meanwhile, moved the routes to A.
                    routes._current = 0

            monkeypatch.setattr(ef.asyncio, "sleep", sleep)
            await routes.ready()
        return waits

    waits = asyncio.run(run())

    assert waits == [pytest.approx(30.0, abs=0.5), pytest.approx(60.0, abs=0.5)]


def test_listing_requests_freed_by_a_rest_go_out_at_the_pace(monkeypatch) -> None:
    import ats_scrapers.scrapers.eightfold as ef

    real_sleep = asyncio.sleep

    async def run() -> list[float]:
        loop = asyncio.get_running_loop()
        real_time = loop.time
        # The time each request goes out as scheduled: the last time it read,
        # or the end of the wait it slept after that read. A loaded runner
        # wakes the tasks late, by different amounts, so their wake-up times
        # say nothing of the pace.
        read: dict[asyncio.Task[Any], float] = {}
        scheduled: dict[asyncio.Task[Any], float] = {}

        def time() -> float:
            now = real_time()
            if (task := asyncio.current_task()) is not None:
                read[task] = scheduled[task] = now
            return now

        async def sleep(seconds: float) -> None:
            task = asyncio.current_task()
            assert task is not None
            due = read[task] + seconds
            await real_sleep(seconds)
            scheduled[task] = due

        monkeypatch.setattr(loop, "time", time)
        monkeypatch.setattr(ef.asyncio, "sleep", sleep)
        pace = ef._ListingPace("acme")
        pace.interval = 0.02
        sent: list[float] = []
        async with ef._Routes(A, [B]) as routes:
            now = loop.time()
            routes._resting_until = {0: now + 0.15, 1: now + 0.3}

            async def one() -> None:
                await ef._listing_slot(routes, pace)
                task = asyncio.current_task()
                assert task is not None
                sent.append(scheduled[task])

            await asyncio.gather(*(one() for _ in range(6)))
        return sorted(sent)

    sent = asyncio.run(run())

    assert len(sent) == 6
    assert min(later - earlier for earlier, later in itertools.pairwise(sent)) >= 0.02 - 1e-9


def test_requests_in_flight_on_a_failed_route_move_it_once() -> None:
    import ats_scrapers.scrapers.eightfold as ef

    async def run() -> list[str | None]:
        async with ef._Routes(A, [B, "", A]) as routes:
            seen = [routes.current]
            sent_on = routes.moves
            assert routes.move(sent_on)
            assert routes.move(sent_on)
            seen.append(routes.current)
            assert routes.move(routes.moves)
            seen.append(routes.current)
            return seen

    assert asyncio.run(run()) == [A, B, ""]


def test_a_direct_route_ignores_the_proxy_environment() -> None:
    import ats_scrapers.scrapers.eightfold as ef

    async def run() -> list[bool]:
        async with ef._Routes(None, [A]) as default, ef._Routes(A, [""]) as routes:
            trust = [default.client().trust_env, routes.client().trust_env]
            routes.move(routes.moves)
            return [*trust, routes.client().trust_env]

    assert asyncio.run(run()) == [True, True, False]


def test_a_single_route_never_moves() -> None:
    import ats_scrapers.scrapers.eightfold as ef

    async def run() -> bool:
        async with ef._Routes(A, [A]) as routes:
            return routes.move(routes.moves, rest=30.0)

    assert asyncio.run(run()) is False


# --- Extra fields extraction (department, is_remote) -----------------------


def test_parses_department_field(httpx_mock) -> None:
    httpx_mock.add_response(
        url=_mock_url(0),
        json=_page(
            [
                {
                    "displayJobId": "X",
                    "name": "X",
                    "positionUrl": "/job/x",
                    "department": "Engineering",
                }
            ],
            count=1,
        ),
    )
    jobs = EightfoldScraper("dolby").fetch()
    assert jobs[0].department == "Engineering"


@pytest.mark.parametrize(
    ("field", "value", "expected"),
    [
        ("workLocationOption", "Remote", True),
        ("workLocationOption", "Up to 100% work from home", True),
        ("workLocationOption", "Hybrid", None),  # ambiguous on purpose
        ("workLocationOption", "Onsite", False),
        ("workLocationOption", "On-site", False),
        ("locationFlexibility", "Fully remote", True),
        ("locationFlexibility", "In office", False),
        ("work_location_option", "Remote", True),
        ("location_flexibility", "In office", False),
        ("workLocationOption", "", None),
        ("workLocationOption", "Flexible", None),  # unknown value
    ],
)
def test_extract_remote_normalizes_eightfold_strings(
    field: str, value: str, expected: bool | None
) -> None:
    assert _extract_remote({field: value}) is expected


def test_extract_remote_returns_none_on_missing() -> None:
    assert _extract_remote({}) is None
    assert _extract_remote({"workLocationOption": None}) is None
    assert _extract_remote({"workLocationOption": 42}) is None  # type: ignore[dict-item]


def test_is_remote_propagates_to_job(httpx_mock) -> None:
    httpx_mock.add_response(
        url=_mock_url(0),
        json=_page(
            [
                {
                    "displayJobId": "X",
                    "name": "X",
                    "positionUrl": "/job/x",
                    "workLocationOption": "Remote",
                }
            ],
            count=1,
        ),
    )
    jobs = EightfoldScraper("dolby").fetch()
    assert jobs[0].is_remote is True


# --- WAF (403) behavior: pinned vs auto -------------------------------------


def test_client_kind_httpx_raises_explicit_error_on_403(httpx_mock) -> None:
    """If the user pins to httpx, they want the 403 surfaced — not silently
    swallowed by a fallback they didn't ask for."""
    httpx_mock.add_response(url=_mock_url(0), status_code=403)
    with pytest.raises(ScraperError, match="WAF"):
        EightfoldScraper("dolby", client_kind="httpx").fetch()


def test_auto_falls_back_to_httpcloak_on_403(monkeypatch, httpx_mock) -> None:
    """auto mode + httpx 403 → must invoke the httpcloak path. We stub
    httpcloak with a fake module that returns a normal response; if the
    fallback works, fetch() succeeds with jobs from the stub."""
    httpx_mock.add_response(url=_mock_url(0), status_code=403)

    fake_httpcloak = SimpleNamespace(
        get=lambda url, params, headers, timeout: SimpleNamespace(
            status_code=200,
            json=lambda: _page([_position(job_id="HC-1")], count=1),
        )
    )
    monkeypatch.setitem(sys.modules, "httpcloak", fake_httpcloak)

    jobs = EightfoldScraper("dolby").fetch()  # client_kind="auto" by default
    assert len(jobs) == 1
    assert jobs[0].ats_id == "HC-1"


def test_client_kind_httpcloak_skips_httpx_probe(monkeypatch) -> None:
    """When pinned to httpcloak, the scraper must NOT call httpx — even once.
    We replace httpx.AsyncClient with a sentinel that would fail the test
    if instantiated, and stub httpcloak with a normal response."""
    import ats_scrapers.scrapers.eightfold as ef_mod

    def boom(*args: object, **kwargs: object) -> object:
        raise AssertionError("httpx must not be called when client_kind=httpcloak")

    monkeypatch.setattr(ef_mod.httpx, "AsyncClient", boom)
    fake_httpcloak = SimpleNamespace(
        get=lambda url, params, headers, timeout: SimpleNamespace(
            status_code=200,
            json=lambda: _page([_position(job_id="HC-2")], count=1),
        )
    )
    monkeypatch.setitem(sys.modules, "httpcloak", fake_httpcloak)

    jobs = EightfoldScraper("dolby", client_kind="httpcloak").fetch()
    assert [j.ats_id for j in jobs] == ["HC-2"]


def test_httpcloak_fan_out_paginates_sequentially(monkeypatch) -> None:
    """httpcloak path is sync — verify it walks through all offsets and
    aggregates. count=22, so we expect requests at start=0, 10, 20."""
    calls: list[int] = []

    def fake_get(url: str, params: dict[str, Any], headers: dict[str, Any], timeout: float) -> Any:
        start = int(params["start"])
        calls.append(start)
        positions = [
            _position(job_id=f"P{start + i}") for i in range(min(10, 22 - start))
        ]
        return SimpleNamespace(
            status_code=200,
            json=lambda: _page(positions, count=22),
        )

    monkeypatch.setitem(sys.modules, "httpcloak", SimpleNamespace(get=fake_get))

    jobs = EightfoldScraper("dolby", client_kind="httpcloak").fetch()
    assert sorted(calls) == [0, 10, 20]
    assert len(jobs) == 22


def test_httpcloak_raises_when_module_missing(monkeypatch) -> None:
    """If `pip install httpcloak` was skipped, the error must explain how
    to fix it — not just `ModuleNotFoundError`."""
    # Simulate import-time failure: poison sys.modules so import fails
    monkeypatch.setitem(sys.modules, "httpcloak", None)
    with pytest.raises(ScraperError, match="httpcloak"):
        EightfoldScraper("dolby", client_kind="httpcloak").fetch()


def test_httpcloak_non_200_raises(monkeypatch) -> None:
    """An httpcloak response that's not 200 must surface as a ScraperError
    that names the tenant + offset."""
    fake_httpcloak = SimpleNamespace(
        get=lambda url, params, headers, timeout: SimpleNamespace(
            status_code=503,
            json=lambda: {},
        )
    )
    monkeypatch.setitem(sys.modules, "httpcloak", fake_httpcloak)
    with pytest.raises(ScraperError, match=r"Dolby.*503"):
        EightfoldScraper("dolby", client_kind="httpcloak").fetch()


def test_httpcloak_company_group_that_no_longer_exists_is_not_found(
    monkeypatch,
) -> None:
    fake_httpcloak = SimpleNamespace(
        get=lambda url, params, headers, timeout: SimpleNamespace(
            status_code=404,
            text="<html><body>&nbsp;Eightfold Group ID not found: dolby.com</body></html>",
            json=lambda: {},
        )
    )
    monkeypatch.setitem(sys.modules, "httpcloak", fake_httpcloak)
    with pytest.raises(CompanyNotFoundError, match=r"dolby\.com"):
        EightfoldScraper("dolby", client_kind="httpcloak").fetch()


# --- Detail enrichment: backoff and block handling --------------------------

DETAIL_URL = re.compile(r"https://dolby\.eightfold\.ai/api/pcsx/position_details\?.*")


def _detail_requests(httpx_mock) -> list[httpx.Request]:
    return [r for r in httpx_mock.get_requests() if r.url.path.endswith("/position_details")]


def _search_with_jobs(httpx_mock, ids: list[str]) -> None:
    """Mock a two-page listing (count=11). Detail enrichment only runs on the
    multi-page path, so a single-page mock would never reach it."""
    httpx_mock.add_response(
        url=_mock_url(0),
        json=_page(
            [
                _position(job_id=i, position_url=f"/careers/job/{i}", location=None)
                for i in ids
            ],
            count=PAGE_SIZE + 1,
        ),
    )
    httpx_mock.add_response(url=_mock_url(PAGE_SIZE), json=_page([], count=PAGE_SIZE + 1))


def _detail_ok(description: str = "<p>Desc</p>") -> dict[str, Any]:
    return {"data": {"jobDescription": description}}


@pytest.fixture
def detail_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    import ats_scrapers.scrapers.eightfold as ef
    monkeypatch.setattr(ef, "MAX_RETRIES", 3)
    monkeypatch.setattr(ef, "RETRY_BASE_DELAY", 0)


def test_detail_retries_on_429_then_succeeds(detail_retries, httpx_mock) -> None:
    _search_with_jobs(httpx_mock, ["100"])
    httpx_mock.add_response(
        url=DETAIL_URL, status_code=429, headers={"Retry-After": "0"}
    )
    httpx_mock.add_response(url=DETAIL_URL, json=_detail_ok())

    jobs = EightfoldScraper("dolby").fetch()
    assert jobs[0].description == "<p>Desc</p>"
    assert len(_detail_requests(httpx_mock)) == 2


def test_detail_gives_up_after_max_retries_on_429(detail_retries, httpx_mock) -> None:
    import ats_scrapers.scrapers.eightfold as ef

    _search_with_jobs(httpx_mock, ["100"])
    httpx_mock.add_response(
        url=DETAIL_URL,
        status_code=429,
        headers={"Retry-After": "0"},
        is_reusable=True,
    )

    jobs = EightfoldScraper("dolby").fetch()
    assert jobs[0].description is None
    assert len(_detail_requests(httpx_mock)) == ef.MAX_RETRIES


def test_detail_retries_on_5xx(detail_retries, httpx_mock) -> None:
    _search_with_jobs(httpx_mock, ["100"])
    httpx_mock.add_response(url=DETAIL_URL, status_code=502)
    httpx_mock.add_response(url=DETAIL_URL, json=_detail_ok())

    jobs = EightfoldScraper("dolby").fetch()
    assert jobs[0].description == "<p>Desc</p>"
    assert len(_detail_requests(httpx_mock)) == 2


@pytest.mark.parametrize("status", [403, 405])
def test_detail_stops_swarm_on_block(
    detail_retries, httpx_mock, monkeypatch, status: int
) -> None:
    import ats_scrapers.scrapers.eightfold as ef

    # Serialise the swarm so the outcome doesn't depend on task scheduling.
    monkeypatch.setattr(ef, "DETAIL_CONCURRENCY", 1)
    _search_with_jobs(httpx_mock, ["100", "101", "102"])
    httpx_mock.add_response(url=DETAIL_URL, status_code=status, is_reusable=True)

    jobs = EightfoldScraper("dolby").fetch()
    assert [j.description for j in jobs] == [None, None, None]
    assert len(_detail_requests(httpx_mock)) == 1


def test_detail_stops_swarm_on_a_long_retry_after(
    detail_retries, httpx_mock, monkeypatch
) -> None:
    """A 429 asking for an hour is not slept out once per job: the detail
    calls stop for the run, and nothing sleeps."""
    import ats_scrapers.scrapers.eightfold as ef

    monkeypatch.setattr(ef, "DETAIL_CONCURRENCY", 1)
    sleeps = _record_sleeps(monkeypatch)
    _search_with_jobs(httpx_mock, ["100", "101", "102"])
    httpx_mock.add_response(
        url=DETAIL_URL,
        status_code=429,
        headers={"Retry-After": "3600"},
        is_reusable=True,
    )

    jobs = EightfoldScraper("dolby").fetch()

    assert [j.description for j in jobs] == [None, None, None]
    assert len(_detail_requests(httpx_mock)) == 1
    assert sleeps == []


def test_detail_stops_swarm_on_a_long_retry_after_on_the_last_attempt(
    detail_retries, httpx_mock, monkeypatch
) -> None:
    """Two 502s use up the earlier attempts; the hour-long cooldown then
    arrives on the final one and must still stop the other jobs."""
    import ats_scrapers.scrapers.eightfold as ef

    monkeypatch.setattr(ef, "DETAIL_CONCURRENCY", 1)
    _record_sleeps(monkeypatch)
    _search_with_jobs(httpx_mock, ["100", "101", "102"])
    httpx_mock.add_response(url=DETAIL_URL, status_code=502)
    httpx_mock.add_response(url=DETAIL_URL, status_code=502)
    httpx_mock.add_response(
        url=DETAIL_URL, status_code=429, headers={"Retry-After": "3600"}
    )

    scraper = EightfoldScraper("dolby")
    jobs = scraper.fetch()

    assert [j.description for j in jobs] == [None, None, None]
    assert len(_detail_requests(httpx_mock)) == ef.MAX_RETRIES
    assert scraper._detail_blocked is True


def test_detail_sleeps_a_retry_after_within_the_limit(
    detail_retries, httpx_mock, monkeypatch
) -> None:
    import ats_scrapers.scrapers.eightfold as ef

    sleeps = _record_sleeps(monkeypatch)
    _search_with_jobs(httpx_mock, ["100"])
    httpx_mock.add_response(
        url=DETAIL_URL,
        status_code=429,
        headers={"Retry-After": str(int(ef.DETAIL_MAX_RETRY_WAIT))},
    )
    httpx_mock.add_response(url=DETAIL_URL, json=_detail_ok())

    jobs = EightfoldScraper("dolby").fetch()

    assert jobs[0].description == "<p>Desc</p>"
    assert sleeps == [ef.DETAIL_MAX_RETRY_WAIT]


def test_detail_block_flag_resets_on_next_fetch(detail_retries, httpx_mock) -> None:
    scraper = EightfoldScraper("dolby")
    scraper._detail_blocked = True
    _search_with_jobs(httpx_mock, ["100"])
    httpx_mock.add_response(url=DETAIL_URL, json=_detail_ok())

    jobs = scraper.fetch()
    assert jobs[0].description == "<p>Desc</p>"


def test_detail_404_is_not_retried(detail_retries, httpx_mock) -> None:
    _search_with_jobs(httpx_mock, ["100"])
    httpx_mock.add_response(url=DETAIL_URL, status_code=404)

    jobs = EightfoldScraper("dolby").fetch()
    assert jobs[0].description is None
    assert len(_detail_requests(httpx_mock)) == 1


def test_get_description_retries_on_429(detail_retries, httpx_mock) -> None:
    from ats_scrapers.models import Job

    httpx_mock.add_response(
        url=DETAIL_URL, status_code=429, headers={"Retry-After": "0"}
    )
    httpx_mock.add_response(url=DETAIL_URL, json=_detail_ok("<p>Solo</p>"))

    job = Job(
        url="https://dolby.eightfold.ai/careers/job/100",
        title="Engineer",
        company="Dolby",
        ats_type=ATSType.EIGHTFOLD,
        ats_id="100",
        fetched_at=datetime.now(UTC),
    )
    assert EightfoldScraper("dolby").get_description(job) == "<p>Solo</p>"
    assert len(_detail_requests(httpx_mock)) == 2


# --- Retry helpers: delay shapes ---------------------------------------------


@pytest.fixture
def real_delay(monkeypatch: pytest.MonkeyPatch) -> float:
    """The autouse fixture zeroes RETRY_BASE_DELAY, which would make every
    delay assertion trivially 0. Restore the production value (1.5 s)."""
    import ats_scrapers.scrapers.eightfold as ef
    monkeypatch.setattr(ef, "RETRY_BASE_DELAY", 1.5)
    return 1.5


def test_retry_after_seconds_honours_numeric_header(real_delay) -> None:
    resp = httpx.Response(429, headers={"Retry-After": "7"})
    assert _retry_after_seconds(resp, 1) == 7.0


@pytest.mark.parametrize("attempt", [1, 2, 3])
def test_retry_after_seconds_falls_back_to_exponential(real_delay, attempt: int) -> None:
    resp = httpx.Response(429)
    assert _retry_after_seconds(resp, attempt) == real_delay * (2 ** attempt)


def test_retry_after_seconds_ignores_http_date(real_delay) -> None:
    """Only numeric Retry-After is parsed; an HTTP-date uses the fallback."""
    resp = httpx.Response(429, headers={"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"})
    assert _retry_after_seconds(resp, 1) == real_delay * 2


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (429, True),
        (500, True),
        (503, True),
        (599, True),
        (404, False),
        (403, False),
        (405, False),
        (200, False),
        (600, False),
    ],
)
def test_is_retryable_status(status: int, expected: bool) -> None:
    assert _is_retryable_status(status) is expected


def test_detail_retry_delay_shapes(real_delay) -> None:
    assert _detail_retry_delay(httpx.Response(429), 2) == real_delay * 4
    assert _detail_retry_delay(httpx.Response(502), 2) == real_delay * 2
    assert _detail_retry_delay(httpx.Response(429, headers={"Retry-After": "3"}), 2) == 3.0


def _record_sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Replace ``asyncio.sleep`` (the module does ``import asyncio``, so a
    global patch is what the code under test sees) with a recorder.

    The loops' clock stands still, as the recorded sleeps take no time: each
    wait is measured from the moment the code set its rest or slot, whatever
    time a loaded runner takes in between."""
    sleeps: list[float] = []
    now = time.monotonic()

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(asyncio.BaseEventLoop, "time", lambda _loop: now)
    return sleeps


def test_detail_429_backoff_is_exponential(
    real_delay, detail_retries, monkeypatch, httpx_mock
) -> None:
    """Two 429s without Retry-After: delays are base * 2**attempt."""
    import ats_scrapers.scrapers.eightfold as ef
    # ``detail_retries`` zeroes the delay; re-apply the production value.
    monkeypatch.setattr(ef, "RETRY_BASE_DELAY", real_delay)
    sleeps = _record_sleeps(monkeypatch)

    _search_with_jobs(httpx_mock, ["100"])
    httpx_mock.add_response(url=DETAIL_URL, status_code=429)
    httpx_mock.add_response(url=DETAIL_URL, status_code=429)
    httpx_mock.add_response(url=DETAIL_URL, json=_detail_ok())

    jobs = EightfoldScraper("dolby").fetch()
    assert jobs[0].description == "<p>Desc</p>"
    assert sleeps == [real_delay * 2, real_delay * 4]


def test_detail_5xx_backoff_is_linear(
    real_delay, detail_retries, monkeypatch, httpx_mock
) -> None:
    """502 then 503: delays are base * attempt."""
    import ats_scrapers.scrapers.eightfold as ef
    monkeypatch.setattr(ef, "RETRY_BASE_DELAY", real_delay)
    sleeps = _record_sleeps(monkeypatch)

    _search_with_jobs(httpx_mock, ["100"])
    httpx_mock.add_response(url=DETAIL_URL, status_code=502)
    httpx_mock.add_response(url=DETAIL_URL, status_code=503)
    httpx_mock.add_response(url=DETAIL_URL, json=_detail_ok())

    jobs = EightfoldScraper("dolby").fetch()
    assert jobs[0].description == "<p>Desc</p>"
    assert sleeps == [real_delay * 1, real_delay * 2]


def test_detail_retries_on_transport_error_then_succeeds(
    detail_retries, httpx_mock
) -> None:
    _search_with_jobs(httpx_mock, ["100"])
    httpx_mock.add_exception(httpx.ConnectError("boom"), url=DETAIL_URL)
    httpx_mock.add_response(url=DETAIL_URL, json=_detail_ok())

    jobs = EightfoldScraper("dolby").fetch()
    assert jobs[0].description == "<p>Desc</p>"
    assert len(_detail_requests(httpx_mock)) == 2


def test_get_description_runs_after_block_in_earlier_fetch(
    detail_retries, httpx_mock, monkeypatch
) -> None:
    """A 403/405 block seen during fetch() must not silence a later
    standalone get_description() call on the same instance."""
    import ats_scrapers.scrapers.eightfold as ef
    from ats_scrapers.models import Job

    monkeypatch.setattr(ef, "DETAIL_CONCURRENCY", 1)
    scraper = EightfoldScraper("dolby")

    _search_with_jobs(httpx_mock, ["100"])
    httpx_mock.add_response(url=DETAIL_URL, status_code=405)
    scraper.fetch()
    assert scraper._detail_blocked is True
    assert len(_detail_requests(httpx_mock)) == 1

    httpx_mock.add_response(url=DETAIL_URL, json=_detail_ok("<p>Later</p>"))
    job = Job(
        url="https://dolby.eightfold.ai/careers/job/200",
        title="Engineer",
        company="Dolby",
        ats_type=ATSType.EIGHTFOLD,
        ats_id="200",
        fetched_at=datetime.now(UTC),
    )
    assert scraper.get_description(job) == "<p>Later</p>"
    assert len(_detail_requests(httpx_mock)) == 2



def test_posting_keeps_structured_offices_and_workplace_type() -> None:
    raw = {
        "id": "100", "title": "Engineer", "workLocationOption": "Hybrid",
        "primaryLocation": {"city": "Berlin", "country": "Germany"},
        "locations": [
            {"city": "Berlin", "country": "Germany"},
            {"city": "Vienna", "country": "Austria"},
        ],
    }
    job = EightfoldScraper("example")._parse_job(raw)
    assert job.workplace_type == "hybrid"
    assert [(p.city, p.country_iso, p.is_primary) for p in job.locations] == [
        ("Berlin", "DE", True), ("Vienna", "AT", None),
    ]
    raw["standardizedLocations"] = ["Munich, Germany", "Berlin, Germany"]
    job = EightfoldScraper("example")._parse_job(raw)
    assert [p.label for p in job.locations] == ["Munich, Germany", "Berlin, Germany"]


def test_a_direct_retry_route_stays_beside_an_unset_proxy() -> None:
    from ats_scrapers.scrapers.eightfold import _Routes

    assert _Routes(None, ["", "http://b.test:1"])._routes == [None, "", "http://b.test:1"]
    assert _Routes("", ["", "http://b.test:1"])._routes == ["", "http://b.test:1"]
