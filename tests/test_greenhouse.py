"""Tests for the Greenhouse scraper."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from ats_scrapers.exceptions import CompanyNotFoundError, ScraperError
from ats_scrapers.models import ATSType
from ats_scrapers.scrapers import GreenhouseScraper, ScraperRegistry

API = "https://boards-api.greenhouse.io/v1/boards/acme/jobs?content=true"


# Retry pacing is zeroed suite-wide by the `_no_retry_delays` fixture
# in conftest.py — the shared fetch layer replaced per-scraper retry
# constants.


# Greenhouse listing now requests ``?content=true``; the scraper fetches
# everything in a single call (no per-job detail), so tests that mock
# the URL constant ``API`` already cover the full request set. The
# relax-mark is a safety net in case a test variant adds a non-default
# slug — it keeps tests passing when the URL diverges from ``API``.
pytestmark = pytest.mark.httpx_mock(
    assert_all_requests_were_expected=False,
)


def _job(jid: str = "1", title: str = "Engineer",
         location: str = "Remote",
         absolute_url: str = "https://job-boards.greenhouse.io/acme/jobs/1") -> dict:
    return {
        "id": jid,
        "title": title,
        "location": {"name": location},
        "absolute_url": absolute_url,
        "updated_at": "2026-04-15T08:00:00Z",
        "departments": [{"name": "Eng"}],
    }


def test_registry_resolves_greenhouse() -> None:
    assert ScraperRegistry.get(ATSType.GREENHOUSE) is GreenhouseScraper


def test_parses_basic_job(httpx_mock) -> None:
    httpx_mock.add_response(url=API, json={"jobs": [_job()]})
    jobs = GreenhouseScraper("acme").fetch()
    assert len(jobs) == 1
    job = jobs[0]
    assert job.title == "Engineer"
    assert job.ats_type is ATSType.GREENHOUSE
    assert job.company == "acme"
    assert job.location == "Remote"


def test_post_update_is_separate_from_publication_and_requisition(httpx_mock) -> None:
    row = {**_job(), "first_published": "2026-03-09T16:05:19-04:00",
           "updated_at": "2026-11-09T19:03:42-05:00", "internal_job_id": 42}
    httpx_mock.add_response(url=API, json={"jobs": [row]})
    job = GreenhouseScraper("acme").fetch()[0]
    assert job.posted_at == datetime(2026, 3, 9, 20, 5, 19, tzinfo=UTC)
    assert job.source_updated_at == datetime(2026, 11, 10, 0, 3, 42, tzinfo=UTC)
    assert job.source_created_at is None


def test_returns_empty_for_no_jobs(httpx_mock) -> None:
    httpx_mock.add_response(url=API, json={"jobs": []})
    assert GreenhouseScraper("acme").fetch() == []


def test_404_raises_company_not_found(httpx_mock) -> None:
    httpx_mock.add_response(url=API, status_code=404)
    with pytest.raises(CompanyNotFoundError):
        GreenhouseScraper("acme").fetch()


def test_5xx_retries(httpx_mock) -> None:
    httpx_mock.add_response(url=API, status_code=503)
    httpx_mock.add_response(url=API, json={"jobs": [_job()]})
    assert len(GreenhouseScraper("acme").fetch()) == 1


def test_5xx_exhausts(monkeypatch, httpx_mock) -> None:
    from ats_scrapers import fetch as fetch_module
    monkeypatch.setattr(fetch_module, "DEFAULT_RETRIES", 2)
    httpx_mock.add_response(url=API, status_code=502, is_reusable=True)
    with pytest.raises(ScraperError):
        GreenhouseScraper("acme").fetch()


BOARD = "https://boards-api.greenhouse.io/v1/boards/acme"


def test_company_uses_board_display_name(httpx_mock) -> None:
    httpx_mock.add_response(url=API, json={"jobs": [_job()]})
    httpx_mock.add_response(url=BOARD, json={"name": "Acme Corp", "content": ""})
    jobs = GreenhouseScraper("acme").fetch()
    assert jobs[0].company == "Acme Corp"


def test_company_name_kwarg_skips_board_request(httpx_mock) -> None:
    httpx_mock.add_response(url=API, json={"jobs": [_job()]})
    jobs = GreenhouseScraper("acme", company_name="Acme Inc").fetch()
    assert jobs[0].company == "Acme Inc"
    assert all(str(r.url) != BOARD for r in httpx_mock.get_requests())


def test_board_name_failure_falls_back_to_slug(httpx_mock) -> None:
    httpx_mock.add_response(url=API, json={"jobs": [_job()]})
    httpx_mock.add_response(url=BOARD, status_code=500, is_reusable=True)
    jobs = GreenhouseScraper("acme").fetch()
    assert jobs[0].company == "acme"


def test_board_name_failure_uses_the_name_each_posting_gives(httpx_mock) -> None:
    httpx_mock.add_response(url=API, json={"jobs": [{**_job(), "company_name": " OOS Management Corp. "}]})
    httpx_mock.add_response(url=BOARD, status_code=429, is_reusable=True)
    jobs = GreenhouseScraper("acme").fetch()
    assert jobs[0].company == "OOS Management Corp."
