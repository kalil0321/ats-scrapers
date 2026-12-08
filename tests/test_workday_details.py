"""Workday ``get_details`` on recorded answers: a live posting, an unposted
one (403 S22), a removed one (404) and a rate-limit page."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ats_scrapers.exceptions import DetailFetchError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers.workday import WorkdayScraper

FIXTURES = Path(__file__).parent / "fixtures" / "workday_details"

NVIDIA = "https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite"
NVIDIA_PATH = "/job/Israel-Yokneam/Signal-Processing-Communication-Student_JR2030553-1"
NVIDIA_DETAIL = (
    "https://nvidia.wd5.myworkdayjobs.com/wday/cxs/nvidia/NVIDIAExternalCareerSite" + NVIDIA_PATH
)
AMARILLO = "https://amarillo.wd5.myworkdayjobs.com/Amarillo_External_Career_Site"
AMARILLO_PATH = (
    "/job/Animal-Management--Welfare/ANIMAL-MANAGEMENT---WELFARE-FIELD-SUPERVISOR_JR3431"
)
AMARILLO_DETAIL = (
    "https://amarillo.wd5.myworkdayjobs.com/wday/cxs/amarillo/Amarillo_External_Career_Site"
    + AMARILLO_PATH
)
MANULIFE = "https://manulife.wd3.myworkdayjobs.com/mfcjh_jobs"
MANULIFE_PATH = (
    "/job/Boston-Massachusetts/Product---Business-Development-Analyst--Private-Wealth_JR26091463"
)
MANULIFE_DETAIL = "https://manulife.wd3.myworkdayjobs.com/wday/cxs/manulife/mfcjh_jobs" + MANULIFE_PATH


def _job(site: str, path: str) -> Job:
    """A job as a caller holds it from an earlier listing: no raw payload."""
    return Job(
        url=site + path,
        title="Engineer",
        company="Acme",
        ats_type=ATSType.WORKDAY,
        location="2 Locations",
        fetched_at=datetime.now(UTC),
    )


def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text()


def test_live_posting_is_returned_filled_from_its_url_alone(httpx_mock) -> None:
    httpx_mock.add_response(url=NVIDIA_DETAIL, json=json.loads(_fixture("live.json")))
    job = _job(NVIDIA, NVIDIA_PATH)

    result = WorkdayScraper(NVIDIA).get_details(job)

    assert result.description is not None
    assert result.description.startswith("We are looking for a student engineer")
    assert result.location == "Israel, Yokneam"
    assert result.company == "IL00 Mellanox Technologies, Ltd."
    assert result.posted_at is not None
    assert result.posted_at.date().isoformat() == "2026-12-02"
    assert job.description is None
    assert job.location == "2 Locations"
    assert len(httpx_mock.get_requests()) == 1


def test_unposted_posting_carries_status_body_and_error_code(httpx_mock) -> None:
    httpx_mock.add_response(
        url=AMARILLO_DETAIL,
        status_code=403,
        text=_fixture("unposted_s22.json"),
        headers={"Content-Type": "application/json;charset=ISO-8859-1"},
    )

    with pytest.raises(DetailFetchError) as excinfo:
        WorkdayScraper(AMARILLO).get_details(_job(AMARILLO, AMARILLO_PATH))

    error = excinfo.value
    assert error.status_code == 403
    assert error.error_code == "S22"
    assert error.body is not None and '"errorCode":"S22"' in error.body
    assert error.url == AMARILLO_DETAIL
    assert "403 S22" in str(error)
    assert len(httpx_mock.get_requests()) == 1


def test_removed_posting_is_a_404(httpx_mock) -> None:
    httpx_mock.add_response(
        url=MANULIFE_DETAIL,
        status_code=404,
        text=_fixture("removed_404.json"),
        headers={"Content-Type": "application/json;charset=ISO-8859-1"},
    )

    with pytest.raises(DetailFetchError) as excinfo:
        WorkdayScraper(MANULIFE).get_details(_job(MANULIFE, MANULIFE_PATH))

    assert excinfo.value.status_code == 404
    assert excinfo.value.error_code == "HTTP_404"
    assert len(httpx_mock.get_requests()) == 1


def test_rate_limit_page_is_a_failure_without_error_code(httpx_mock) -> None:
    httpx_mock.add_response(
        url=NVIDIA_DETAIL,
        status_code=429,
        text=_fixture("security_check_429.html"),
        headers={"Content-Type": "text/html; charset=UTF-8"},
    )

    with pytest.raises(DetailFetchError) as excinfo:
        WorkdayScraper(NVIDIA).get_details(_job(NVIDIA, NVIDIA_PATH))

    error = excinfo.value
    assert error.status_code == 429
    assert error.error_code is None
    assert error.body is not None and "Security Check" in error.body


def test_get_description_returns_none_for_an_unposted_posting(httpx_mock) -> None:
    httpx_mock.add_response(url=AMARILLO_DETAIL, status_code=403, text=_fixture("unposted_s22.json"))

    assert WorkdayScraper(AMARILLO).get_description(_job(AMARILLO, AMARILLO_PATH)) is None
