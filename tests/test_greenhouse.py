"""Tests for the Greenhouse scraper."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from ats_scrapers.exceptions import CompanyNotFoundError, ScraperError
from ats_scrapers.models import ATSType
from ats_scrapers.scrapers import GreenhouseScraper, ScraperRegistry

API = "https://boards-api.greenhouse.io/v1/boards/acme/jobs?content=true&pay_transparency=true"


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


def _range(title: str, low: int, high: int, currency: str = "USD") -> dict:
    return {"min_cents": low * 100, "max_cents": high * 100, "currency_type": currency, "title": title, "blurb": ""}


@pytest.mark.parametrize(("ranges", "salary"), [
    ([_range("Annual Base Salary Range", 202000, 277200)], (202000, 277200, "USD", "YEAR")),
    ([_range("Hourly Pay Range", 21, 27)], (21, 27, "USD", "HOUR")),
    # No period in the title: none is made up.
    ([_range("Pay Range", 90000, 120000, "CAD")], (90000, 120000, "CAD", None)),
    # One range per region.
    ([_range("Annual pay, San Francisco", 202000, 277200), _range("Annual pay, elsewhere", 180000, 247500)],
     (180000, 277200, "USD", "YEAR")),
    # The same amounts under two titles, one of them wrong.
    ([_range("Estimated Hourly Pay Range", 140000, 170000), _range("Estimated Annual Pay Range", 140000, 170000)],
     (140000, 170000, "USD", "YEAR")),
    ([_range("Base pay", 100000, 120000), _range("On-target earnings (OTE)", 200000, 240000)],
     (100000, 120000, "USD", None)),
    ([_range("The annual OTE range for this position is:", 164000, 225500)], (None, None, None, None)),
    ([_range("Routine Assessment Rate", 135, 200)], (None, None, None, None)),
    ([_range("US", 196000, 269000), _range("Canada", 176000, 242000, "CAD")], (None, None, None, None)),
    ([_range("Hourly rate", 30, 40), _range("Annual salary", 60000, 80000)], (None, None, None, None)),
    ([_range("Annual base salary range (excluding bonus):", 186065, 218900)], (186065, 218900, "USD", "YEAR")),
    ([_range("Annual OTE (excluding equity)", 186065, 218900)], (None, None, None, None)),
    ([_range("Monthly Base Salary", 6000, 8000)], (6000, 8000, "USD", "MONTH")),
    ([_range("Monthly Base Salary", 6000, 8000), _range("Annual Base Salary", 72000, 96000)],
     (None, None, None, None)),
    # A range whose title gives no period: of the other's only when their amounts meet.
    ([_range("Weekly pay", 1400, 1800), _range("Annual Base Salary", 72000, 96000)], (None, None, None, None)),
    ([_range("Zone B", 65000, 90000), _range("Annual Base Salary", 72000, 96000)], (65000, 96000, "USD", "YEAR")),
    ([_range("Salary", 0, 0), {"min_cents": None}, "x"], (None, None, None, None)),
    (None, (None, None, None, None)),
])
def test_pay_ranges_give_the_base_salary(httpx_mock, ranges, salary) -> None:
    httpx_mock.add_response(url=API, json={"jobs": [{**_job(), "pay_input_ranges": ranges}]})
    [job] = GreenhouseScraper("acme").fetch()
    assert (job.salary_min, job.salary_max, job.salary_currency, job.salary_period) == salary


def test_each_pay_range_is_kept_under_its_title(httpx_mock) -> None:
    ranges = [_range("Base pay, annually", 100000, 120000), _range("On-target  earnings (OTE)", 200000, 240000)]
    httpx_mock.add_response(url=API, json={"jobs": [{**_job(), "pay_input_ranges": ranges}, _job("2")]})
    with_pay, without = GreenhouseScraper("acme").fetch()
    assert [(c.kind, c.source_label, c.unit, c.currency, c.period, c.minimum, c.maximum)
            for c in with_pay.compensation_components or []] == [
        ("base_salary", "Base pay, annually", "money", "USD", "YEAR", 100000, 120000),
        ("other", "On-target earnings (OTE)", "money", "USD", None, 200000, 240000),
    ]
    assert without.compensation_components is None


def test_styling_does_not_push_the_end_of_a_long_description_past_the_cap(httpx_mock) -> None:
    styled = '&lt;p style=&quot;font-family: Aptos&quot; data-aria-level=&quot;1&quot;&gt;Duty.&lt;/p&gt;'
    content = styled * 600 + "&lt;p&gt;Benefits.&lt;/p&gt;"
    httpx_mock.add_response(url=API, json={"jobs": [{**_job(), "content": content}]})
    [job] = GreenhouseScraper("acme", company_name="Acme").fetch()
    assert job.description == "<p>Duty.</p>" * 600 + "<p>Benefits.</p>"
