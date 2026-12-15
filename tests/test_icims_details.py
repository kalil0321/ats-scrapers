"""iCIMS ``get_details`` and ``get_description`` on recorded posting pages.

The fixtures are answers recorded on 2026-12-15, trimmed of scripts, styles,
meta tags and search forms: ``live.html`` (careers-davidsonhospitality, 200),
``removed_410.html`` (careers-aspireindiana, the board's search under an error)
and ``not_found_410.html`` (empleos-condadocollection, the "no jobs" page in
Spanish). The password, throttle and login answers are synthesized.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from ats_scrapers.exceptions import DetailFetchError, PostingClosedError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers import iCIMSScraper

FIXTURES = Path(__file__).parent / "fixtures" / "icims_details"

LIVE = "https://careers-davidsonhospitality.icims.com/jobs/35505/stable-teamster/job?in_iframe=1"
REMOVED = (
    "https://careers-aspireindiana.icims.com/jobs/3534/life-skills-coach---full-time/job?in_iframe=1"
)
NOT_FOUND = (
    "https://empleos-condadocollection.icims.com/jobs/2576/"
    "director-of-membership---the-condado-collection/job?in_iframe=1"
)
UUID = "0190b3a0-1c2d-7e3f-8a4b-5c6d7e8f9a0b"


def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _job(url: str = LIVE, ats_id: str | None = "35505", **fields: object) -> Job:
    return Job(
        url=url,
        title="Stable Teamster",
        company="careers-davidsonhospitality",
        ats_type=ATSType.ICIMS,
        ats_id=ats_id,
        uuid=UUID,
        **fields,
    )


def test_live_posting_is_returned_filled(httpx_mock) -> None:
    httpx_mock.add_response(url=LIVE, text=_fixture("live.html"))
    job = _job()
    before = job.model_dump()

    result = iCIMSScraper("https://careers-davidsonhospitality.icims.com").get_details(job)

    assert job.model_dump() == before
    assert result is not job
    assert result.uuid == UUID
    assert result.title == "Stable Teamster"
    assert result.company == "Grand Hotel"
    assert str(result.company_website) == "https://www.davidsonhospitality.com/"
    assert result.employment_type == "FULL_TIME"
    assert result.department == "Spa/Golf/Recreation & Activities"
    assert result.posted_at == datetime(2026, 12, 7, 5, tzinfo=UTC)
    assert result.location == "Mackinac Island, MI, US"
    assert result.description is not None
    assert result.description.startswith("Property Description")
    assert len(httpx_mock.get_requests()) == 1


def test_listing_fields_win_over_the_page(httpx_mock) -> None:
    httpx_mock.add_response(url=LIVE, text=_fixture("live.html"))
    job = _job(location="Mackinac Island, MI", department="Stables")

    result = iCIMSScraper("davidsonhospitality", company_name="Grand Hotel").get_details(job)

    assert (result.location, result.department) == ("Mackinac Island, MI", "Stables")


@pytest.mark.parametrize(
    ("url", "fixture"),
    [(REMOVED, "removed_410.html"), (NOT_FOUND, "not_found_410.html")],
)
def test_removed_posting_is_closed(httpx_mock, url: str, fixture: str) -> None:
    httpx_mock.add_response(url=url, status_code=410, text=_fixture(fixture))
    host = url.split("/")[2]
    job = _job(url, ats_id=url.split("/")[4])

    with pytest.raises(PostingClosedError, match="could not be found"):
        iCIMSScraper(f"https://{host}").get_details(job)


def test_another_410_is_a_failure(httpx_mock) -> None:
    httpx_mock.add_response(url=LIVE, status_code=410, text="<html><body>Gone</body></html>")

    with pytest.raises(DetailFetchError) as caught:
        iCIMSScraper("davidsonhospitality").get_details(_job())

    assert caught.value.status_code == 410
    assert caught.value.body == "<html><body>Gone</body></html>"


def test_removed_page_under_another_status_is_a_failure(httpx_mock) -> None:
    httpx_mock.add_response(url=REMOVED, status_code=503, text=_fixture("removed_410.html"))

    with pytest.raises(DetailFetchError) as caught:
        iCIMSScraper("aspireindiana").get_details(_job(REMOVED, ats_id="3534"))

    assert caught.value.status_code == 503


def test_portal_behind_a_password_is_a_failure(httpx_mock) -> None:
    page = '<form><input type="password" name="loginToAccessPortalPassword"></form>'
    httpx_mock.add_response(url=LIVE, status_code=403, text=page)

    with pytest.raises(DetailFetchError, match="password") as caught:
        iCIMSScraper("davidsonhospitality").get_details(_job())

    assert caught.value.status_code == 403


def test_throttled_read_is_sent_once(httpx_mock) -> None:
    httpx_mock.add_response(url=LIVE, status_code=429, text="Too Many Requests")

    with pytest.raises(DetailFetchError) as caught:
        iCIMSScraper("davidsonhospitality").get_details(_job())

    assert caught.value.status_code == 429
    assert caught.value.body == "Too Many Requests"
    assert len(httpx_mock.get_requests()) == 1


def test_transport_failure_has_no_status(httpx_mock) -> None:
    httpx_mock.add_exception(httpx.ConnectTimeout("timed out"), url=LIVE)

    with pytest.raises(DetailFetchError) as caught:
        iCIMSScraper("davidsonhospitality").get_details(_job())

    assert caught.value.status_code is None
    assert isinstance(caught.value.__cause__, httpx.ConnectTimeout)


def test_page_without_a_posting_is_a_failure(httpx_mock) -> None:
    httpx_mock.add_response(url=LIVE, text="<html><body>Log back in!</body></html>")

    with pytest.raises(DetailFetchError, match="without the posting") as caught:
        iCIMSScraper("davidsonhospitality").get_details(_job())

    assert caught.value.status_code == 200


@pytest.mark.parametrize(
    ("url", "ats_id"),
    [
        ("https://careers-other.icims.com/jobs/35505/stable-teamster/job?in_iframe=1", "35505"),
        ("https://careers-davidsonhospitality.icims.com/jobs/search?in_iframe=1", "35505"),
        (LIVE, "35506"),
    ],
)
def test_url_that_is_not_a_posting_of_the_board_sends_nothing(httpx_mock, url, ats_id) -> None:
    with pytest.raises(DetailFetchError) as caught:
        iCIMSScraper("davidsonhospitality").get_details(_job(url, ats_id=ats_id))

    assert caught.value.status_code is None
    assert httpx_mock.get_requests() == []


def test_posting_link_is_read_as_its_iframe_page(httpx_mock) -> None:
    httpx_mock.add_response(url=LIVE, text=_fixture("live.html"))

    result = iCIMSScraper("davidsonhospitality").get_details(_job(LIVE.split("?")[0]))

    assert result.title == "Stable Teamster"


def test_get_description_fills_the_job(httpx_mock) -> None:
    httpx_mock.add_response(url=LIVE, text=_fixture("live.html"))
    job = _job()

    description = iCIMSScraper("davidsonhospitality").get_description(job)

    assert description is not None
    assert description.startswith("Property Description")
    assert job.employment_type == "FULL_TIME"
    assert job.company == "Grand Hotel"


def test_get_description_of_a_removed_posting_is_none(httpx_mock) -> None:
    httpx_mock.add_response(url=REMOVED, status_code=410, text=_fixture("removed_410.html"))
    job = _job(REMOVED, ats_id="3534")

    assert iCIMSScraper("aspireindiana").get_description(job) is None
    assert job.description is None


def test_get_description_keeps_a_listed_description(httpx_mock) -> None:
    job = _job(description="Listed.")

    assert iCIMSScraper("davidsonhospitality").get_description(job) == "Listed."
    assert httpx_mock.get_requests() == []
