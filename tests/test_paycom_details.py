"""Tests for ``PaycomScraper.get_details`` and ``get_description``.

The closed answer, 404 ``["Active job posting not found"]``, and the 401 of a
request without a valid session were recorded from Paycom on 15 Dec 2026.
"""

from __future__ import annotations

import base64
import json
import time

import httpx
import pytest

from ats_scrapers.exceptions import DetailFetchError, PostingClosedError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers import PaycomScraper

TOKEN = "0" * 32
CLIENT_CODE = "0TS15"
JOB_ID = 466263
PORTAL_URL = f"https://www.paycomonline.net/v4/ats/web.php/portal/{TOKEN}/career-page"
JOB_URL = f"https://www.paycomonline.net/v4/ats/web.php/portal/{TOKEN}/jobs/{JOB_ID}"
SERVICE = "https://portal-applicant-tracking.us-cent.paycomonline.net"
DETAIL_URL = f"{SERVICE}/api/ats/job-postings/{JOB_ID}"
CLOSED_BODY = '["Active job posting not found"]'


def _jwt(client_code: str = CLIENT_CODE, *, expires_in: float | None = 7200) -> str:
    claims: dict[str, object] = {"clientcode": client_code}
    if expires_in is not None:
        claims["exp"] = time.time() + expires_in
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"header.{payload}.signature"


def _portal(**jwt: object) -> str:
    config = {
        "sessionJWT": _jwt(**jwt),  # type: ignore[arg-type]
        "libConfig": json.dumps(
            {"atsPortalMantleServiceUrl": f"{SERVICE}/", "locale": "en-US"}
        ),
    }
    return (
        "<html><script>var configsFromHost = "
        + json.dumps(config)
        + "; var Mountable = {};</script></html>"
    )


def _detail(job_id: int = JOB_ID) -> dict[str, object]:
    google_job = {
        "@type": "JobPosting",
        "identifier": f"J{CLIENT_CODE}{job_id}",
        "datePosted": "2026-11-21",
        "hiringOrganization": {"@type": "Organization", "name": "YMCA OF THE ROCKIES"},
        "jobLocation": {"@type": "Place", "address": {"addressCountry": "USA"}},
    }
    return {
        "jobPosting": {
            "jobId": job_id,
            "clientCode": CLIENT_CODE,
            "jobTitle": "Grounds Maintenance Staff",
            "location": "Estes Park Center - Estes Park, CO 80511",
            "salaryRange": "$15.16 - $18.50 Hourly",
            "positionType": "Seasonal Jobs",
            "description": "<p>Maintain and improve landscaped areas.</p>",
            "descriptionTitle": "Description",
            "googleJobJson": json.dumps(google_job),
        }
    }


def _job(ats_id: str | None = f"{CLIENT_CODE}:{JOB_ID}", **extra: object) -> Job:
    """A job as a caller rebuilds it from a stored row: no raw, no description."""
    return Job(
        url=JOB_URL,
        title="Groundskeeper",
        company="YMCA",
        ats_type=ATSType.PAYCOM,
        ats_id=ats_id,
        location="Estes Park, CO 80511",
        **extra,
    )


def test_live_posting_returns_a_filled_copy(httpx_mock) -> None:
    httpx_mock.add_response(url=PORTAL_URL, text=_portal())
    httpx_mock.add_response(url=DETAIL_URL, json=_detail())
    job = _job()
    before = job.model_dump()

    read = PaycomScraper(TOKEN).get_details(job)

    assert job.model_dump() == before
    assert read is not job
    assert read.title == "Grounds Maintenance Staff"
    assert read.company == "YMCA OF THE ROCKIES"
    assert read.location == "Estes Park Center - Estes Park, CO 80511"
    assert read.country_iso == "US"
    assert read.description == (
        "<h2>Description</h2><p>Maintain and improve landscaped areas.</p>"
    )
    assert read.salary_summary == "$15.16 - $18.50 Hourly"
    assert read.requisition_id == f"J{CLIENT_CODE}{JOB_ID}"
    detail = httpx_mock.get_requests(url=DETAIL_URL)[0]
    assert detail.headers["Authorization"].startswith("header.")
    assert detail.headers["Portal-Host-Referrer"] == PORTAL_URL


def test_closed_posting_raises_posting_closed(httpx_mock) -> None:
    httpx_mock.add_response(url=PORTAL_URL, text=_portal())
    httpx_mock.add_response(url=DETAIL_URL, status_code=404, text=CLOSED_BODY)

    with pytest.raises(PostingClosedError, match="no active posting 466263"):
        PaycomScraper(TOKEN).get_details(_job())


def test_other_404_is_a_failed_read(httpx_mock) -> None:
    httpx_mock.add_response(url=PORTAL_URL, text=_portal())
    httpx_mock.add_response(url=DETAIL_URL, status_code=404, text="<html>Not Found</html>")

    with pytest.raises(DetailFetchError) as caught:
        PaycomScraper(TOKEN).get_details(_job())

    assert caught.value.status_code == 404
    assert caught.value.url == DETAIL_URL
    assert caught.value.body == "<html>Not Found</html>"


def test_throttled_read_is_not_retried(httpx_mock) -> None:
    httpx_mock.add_response(url=PORTAL_URL, text=_portal())
    httpx_mock.add_response(url=DETAIL_URL, status_code=429, text="Too Many Requests")

    with pytest.raises(DetailFetchError) as caught:
        PaycomScraper(TOKEN).get_details(_job())

    assert caught.value.status_code == 429
    assert len(httpx_mock.get_requests(url=DETAIL_URL)) == 1


def test_session_is_kept_while_valid(httpx_mock) -> None:
    httpx_mock.add_response(url=PORTAL_URL, text=_portal())
    httpx_mock.add_response(url=DETAIL_URL, json=_detail(), is_reusable=True)
    scraper = PaycomScraper(TOKEN)

    scraper.get_details(_job())
    scraper.get_details(_job())

    assert len(httpx_mock.get_requests(url=PORTAL_URL)) == 1
    assert len(httpx_mock.get_requests(url=DETAIL_URL)) == 2


@pytest.mark.parametrize("expires_in", [60, None])
def test_session_near_its_end_or_without_one_is_read_again(httpx_mock, expires_in) -> None:
    httpx_mock.add_response(url=PORTAL_URL, text=_portal(expires_in=expires_in), is_reusable=True)
    httpx_mock.add_response(url=DETAIL_URL, json=_detail(), is_reusable=True)
    scraper = PaycomScraper(TOKEN)

    scraper.get_details(_job())
    scraper.get_details(_job())

    assert len(httpx_mock.get_requests(url=PORTAL_URL)) == 2


def test_refused_session_is_dropped(httpx_mock) -> None:
    httpx_mock.add_response(url=PORTAL_URL, text=_portal(), is_reusable=True)
    httpx_mock.add_response(url=DETAIL_URL, status_code=401, text="")
    httpx_mock.add_response(url=DETAIL_URL, json=_detail())
    scraper = PaycomScraper(TOKEN)

    with pytest.raises(DetailFetchError) as caught:
        scraper.get_details(_job())
    scraper.get_details(_job())

    assert caught.value.status_code == 401
    assert len(httpx_mock.get_requests(url=PORTAL_URL)) == 2


def test_session_of_another_client_sends_no_detail_request(httpx_mock) -> None:
    httpx_mock.add_response(url=PORTAL_URL, text=_portal(client_code="9ZZ99"))

    with pytest.raises(DetailFetchError, match="belongs to client 9ZZ99") as caught:
        PaycomScraper(TOKEN).get_details(_job())

    assert caught.value.status_code is None
    assert httpx_mock.get_requests(url=DETAIL_URL) == []


def test_retired_portal_is_a_failed_read(httpx_mock) -> None:
    missing = "https://www.paycomonline.net/v4/ats/web.php/Jobs/JobsNotExist/jobsNotExist"
    httpx_mock.add_response(
        url=PORTAL_URL, status_code=302, headers={"Location": missing}
    )
    httpx_mock.add_response(url=missing, text="<p>Job board does not exist.</p>")

    with pytest.raises(DetailFetchError, match="job board does not exist") as caught:
        PaycomScraper(TOKEN).get_details(_job())

    assert caught.value.status_code == 200
    assert caught.value.url == PORTAL_URL
    assert httpx_mock.get_requests(url=DETAIL_URL) == []


def test_transport_failure_has_no_status(httpx_mock) -> None:
    httpx_mock.add_response(url=PORTAL_URL, text=_portal())
    httpx_mock.add_exception(httpx.ConnectTimeout("timed out"), url=DETAIL_URL)

    with pytest.raises(DetailFetchError) as caught:
        PaycomScraper(TOKEN).get_details(_job())

    assert caught.value.status_code is None
    assert isinstance(caught.value.__cause__, httpx.ConnectTimeout)


def test_answer_for_another_posting_is_a_failed_read(httpx_mock) -> None:
    httpx_mock.add_response(url=PORTAL_URL, text=_portal())
    httpx_mock.add_response(url=DETAIL_URL, json=_detail(job_id=1))

    with pytest.raises(DetailFetchError, match="does not name the posting") as caught:
        PaycomScraper(TOKEN).get_details(_job())

    assert caught.value.status_code == 200


def test_job_id_is_read_from_the_url_without_ats_id(httpx_mock) -> None:
    httpx_mock.add_response(url=PORTAL_URL, text=_portal())
    httpx_mock.add_response(url=DETAIL_URL, json=_detail())

    read = PaycomScraper(TOKEN).get_details(_job(ats_id=None))

    assert read.title == "Grounds Maintenance Staff"


def test_job_without_an_id_sends_nothing(httpx_mock) -> None:
    job = _job(ats_id=None).model_copy(update={"url": "https://www.paycomonline.net/"})

    with pytest.raises(DetailFetchError) as caught:
        PaycomScraper(TOKEN).get_details(job)

    assert caught.value.status_code is None
    assert httpx_mock.get_requests() == []


def test_get_description_is_none_for_a_closed_posting(httpx_mock) -> None:
    httpx_mock.add_response(url=PORTAL_URL, text=_portal())
    httpx_mock.add_response(url=DETAIL_URL, status_code=404, text=CLOSED_BODY)

    assert PaycomScraper(TOKEN).get_description(_job()) is None


def test_get_description_keeps_a_listed_description(httpx_mock) -> None:
    job = _job(description="Listed.")

    assert PaycomScraper(TOKEN).get_description(job) == "Listed."
    assert httpx_mock.get_requests() == []
