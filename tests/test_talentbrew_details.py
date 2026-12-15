"""TalentBrew ``get_details`` and ``get_description`` on posting pages
recorded on 2026-12-15, trimmed of scripts, styles, navigation and the
meta tags the reader does not read: ``live.html`` (careers.maximhealthcare.com,
200, cut after the job section) and ``removed_404.html`` (jobs.ikea.com, the
"job not found" page a removed posting answered). The other answers are
synthesized.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from ats_scrapers.exceptions import DetailFetchError, PostingClosedError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers.talentbrew import TalentBrewScraper

FIXTURES = Path(__file__).parent / "fixtures" / "talentbrew_details"
HOST = "careers.maximhealthcare.com"
JOB_ID = "103385794512"
PAGE = f"https://{HOST}/job/sugar-land/rn-skilled-nursing-sugar-land-tx/49382/{JOB_ID}"
IKEA = "jobs.ikea.com"
REMOVED = f"https://{IKEA}/en/job/grancia/unit-facility-manager-100/24107/102269061264"
UUID = "0190b3a0-1c2d-7e3f-8a4b-5c6d7e8f9a0b"


def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _job(url: str = PAGE, ats_id: str | None = f"{HOST}:{JOB_ID}", **fields: object) -> Job:
    return Job(
        url=url,
        title="RN - Skilled Nursing - Sugar Land, TX",
        company=HOST,
        ats_type=ATSType.TALENTBREW,
        ats_id=ats_id,
        location="Sugar Land, Texas",
        uuid=UUID,
        **fields,
    )


def test_live_posting_is_returned_filled(httpx_mock) -> None:
    httpx_mock.add_response(url=PAGE, text=_fixture("live.html"))
    job = _job()
    before = job.model_dump()

    result = TalentBrewScraper(HOST).get_details(job)

    assert job.model_dump() == before
    assert result is not job
    assert result.uuid == UUID
    assert result.company == "Maxim Healthcare Services"
    assert result.location == "Sugar Land, TX, US"
    assert result.country_iso == "US"
    assert result.posted_at == datetime(2026, 12, 15, tzinfo=UTC)
    assert result.requisition_id == "595250"
    assert result.description is not None
    assert result.description.startswith("Pay: $34-$42/hr")
    assert len(httpx_mock.get_requests()) == 1


def test_details_fill_as_a_full_read_does(httpx_mock) -> None:
    httpx_mock.add_response(url=PAGE, text=_fixture("live.html"), is_reusable=True)
    scraper = TalentBrewScraper(HOST)
    job = _job()
    read = job.model_copy(deep=True)

    result = scraper.get_details(job)
    scraper.get_description(read)

    assert result.model_dump() == read.model_dump()


def test_removed_posting_is_closed(httpx_mock) -> None:
    httpx_mock.add_response(url=REMOVED, status_code=404, text=_fixture("removed_404.html"))

    with pytest.raises(PostingClosedError, match="not found"):
        TalentBrewScraper(IKEA).get_details(_job(REMOVED, ats_id=f"{IKEA}:102269061264"))

    assert len(httpx_mock.get_requests()) == 1


def test_404_without_the_job_not_found_page_is_a_failure(httpx_mock) -> None:
    page = "<html><head><title>Page Not Found | Careers</title></head><body>404</body></html>"
    httpx_mock.add_response(url=PAGE, status_code=404, text=page)

    with pytest.raises(DetailFetchError) as caught:
        TalentBrewScraper(HOST).get_details(_job())

    assert caught.value.status_code == 404
    assert caught.value.body == page


def test_job_not_found_page_under_another_status_is_a_failure(httpx_mock) -> None:
    httpx_mock.add_response(url=REMOVED, status_code=503, text=_fixture("removed_404.html"))

    with pytest.raises(DetailFetchError) as caught:
        TalentBrewScraper(IKEA).get_details(_job(REMOVED, ats_id=f"{IKEA}:102269061264"))

    assert caught.value.status_code == 503


def test_job_not_found_page_on_another_site_is_a_failure(httpx_mock) -> None:
    moved = "https://careers.example.com/job/x/y/1/2"
    httpx_mock.add_response(url=PAGE, status_code=301, headers={"Location": moved})
    httpx_mock.add_response(url=moved, status_code=404, text=_fixture("removed_404.html"))

    with pytest.raises(DetailFetchError, match=r"at https://careers\.example\.com/") as caught:
        TalentBrewScraper(HOST).get_details(_job())

    assert caught.value.status_code == 404


def test_page_that_does_not_name_the_posting_is_a_failure(httpx_mock) -> None:
    search = "<html><head><meta name=\"career-site-page-type\" content=\"KeywordSearchPage\"></head></html>"
    httpx_mock.add_response(url=PAGE, text=search)

    with pytest.raises(DetailFetchError, match="without the posting") as caught:
        TalentBrewScraper(HOST).get_details(_job())

    assert caught.value.status_code == 200


def test_search_page_listing_the_posting_is_a_failure(httpx_mock) -> None:
    search = f"https://{HOST}/search-jobs"
    results = (
        '<html><head><meta name="career-site-page-type" content="KeywordSearchPage">'
        f'<meta name="search-analytics-jobIds" content="{JOB_ID}"></head><body>'
        f'<section id="search-results" data-job-id="{JOB_ID}"><ul><li>'
        f'<a href="/job/sugar-land/rn/49382/{JOB_ID}" data-job-id="{JOB_ID}">RN</a>'
        f'<button data-job-id="{JOB_ID}">Save</button></li></ul></section></body></html>'
    )
    httpx_mock.add_response(url=PAGE, status_code=302, headers={"Location": search})
    httpx_mock.add_response(url=search, text=results)

    with pytest.raises(DetailFetchError, match="without the posting") as caught:
        TalentBrewScraper(HOST).get_details(_job())

    assert caught.value.status_code == 200


@pytest.mark.parametrize("status", [403, 429, 500])
def test_refused_read_is_sent_once(httpx_mock, status: int) -> None:
    httpx_mock.add_response(url=PAGE, status_code=status, text="Refused")

    with pytest.raises(DetailFetchError) as caught:
        TalentBrewScraper(HOST).get_details(_job())

    assert caught.value.status_code == status
    assert caught.value.body == "Refused"
    assert len(httpx_mock.get_requests()) == 1


def test_transport_failure_has_no_status(httpx_mock) -> None:
    httpx_mock.add_exception(httpx.ConnectTimeout("timed out"), url=PAGE)

    with pytest.raises(DetailFetchError) as caught:
        TalentBrewScraper(HOST).get_details(_job())

    assert caught.value.status_code is None
    assert isinstance(caught.value.__cause__, httpx.ConnectTimeout)


@pytest.mark.parametrize(
    ("url", "ats_id"),
    [
        (f"https://jobs.example.com/job/a/b/49382/{JOB_ID}", f"{HOST}:{JOB_ID}"),
        (f"https://{HOST}/search-jobs/results", f"{HOST}:{JOB_ID}"),
        (PAGE, f"{HOST}:1"),
    ],
)
def test_url_that_is_not_a_posting_of_the_site_sends_nothing(httpx_mock, url, ats_id) -> None:
    with pytest.raises(DetailFetchError) as caught:
        TalentBrewScraper(HOST).get_details(_job(url, ats_id=ats_id))

    assert caught.value.status_code is None
    assert httpx_mock.get_requests() == []


def test_get_description_of_a_removed_posting_is_none(httpx_mock) -> None:
    httpx_mock.add_response(url=REMOVED, status_code=404, text=_fixture("removed_404.html"))
    job = _job(REMOVED, ats_id=f"{IKEA}:102269061264")

    assert TalentBrewScraper(IKEA).get_description(job) is None
    assert job.description is None


def test_get_description_keeps_a_listed_description(httpx_mock) -> None:
    assert TalentBrewScraper(HOST).get_description(_job(description="Listed.")) == "Listed."
    assert httpx_mock.get_requests() == []
