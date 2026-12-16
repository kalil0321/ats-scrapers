"""Jibe ``get_details`` and ``get_description`` on posting pages of
careers.costco.com recorded on 2026-12-15 and trimmed to what the reader
reads: ``live.html`` keeps the page's ``window.jobDescriptionConfig`` (its
description and ``meta_data`` shortened) and a custom script that reads it,
``removed_404.html`` the head of the "not found" page a removed posting
answered. The other answers are synthesized.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from ats_scrapers.exceptions import DetailFetchError, PostingClosedError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers.jibe import JibeScraper

FIXTURES = Path(__file__).parent / "fixtures" / "jibe_details"
HOST = "careers.costco.com"
PAGE = f"https://{HOST}/jobs/59475?lang=en-us"
API = re.compile(rf"^https://{re.escape(HOST)}/api/jobs\?")
UUID = "0190b3a0-1c2d-7e3f-8a4b-5c6d7e8f9a0b"


def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _job(url: str = PAGE, ats_id: str | None = f"{HOST}:59475", **fields: object) -> Job:
    return Job(
        url=url,
        title="Maintenance Clerk",
        company="Costco Wholesale",
        ats_type=ATSType.JIBE,
        ats_id=ats_id,
        uuid=UUID,
        **fields,
    )


def _page_posting() -> dict:
    page = _fixture("live.html")
    start = page.index("window.jobDescriptionConfig = ") + len("window.jobDescriptionConfig = ")
    config, _ = json.JSONDecoder().raw_decode(page, start)
    return config["job"]


def test_live_posting_is_read_as_the_listing_reads_it(httpx_mock) -> None:
    httpx_mock.add_response(url=PAGE, text=_fixture("live.html"))
    httpx_mock.add_response(url=f"https://{HOST}/robots.txt", text="User-agent: *\nAllow: /\n")
    httpx_mock.add_response(url=API, json={"jobs": [{"data": _page_posting()}], "totalCount": 1})
    job = _job()
    before = job.model_dump()

    result = JibeScraper(HOST).get_details(job)
    listed = JibeScraper(HOST).fetch()[0]

    assert job.model_dump() == before
    assert result.model_dump(exclude={"fetched_at", "uuid"}) == listed.model_dump(
        exclude={"fetched_at", "uuid"}
    )
    assert result.uuid == UUID
    assert result.url == listed.url
    assert result.title == "Maintenance Clerk"
    assert result.company == "Costco Wholesale Corporation"
    assert result.location == "WINTER PARK, Florida, United States"
    assert result.posted_at == datetime(2026, 7, 28, 21, 27, tzinfo=UTC)
    assert result.description == (
        "Under general supervision, performs maintenance clerical duties.\n\n"
        "- Orders parts\n- Keeps records"
    )


def test_details_carry_the_description_when_listings_skip_it(httpx_mock) -> None:
    httpx_mock.add_response(url=PAGE, text=_fixture("live.html"))

    result = JibeScraper(HOST, include_descriptions=False).get_details(_job())

    assert result.description is not None


def test_posting_the_site_sends_to_its_own_path_is_read(httpx_mock) -> None:
    moved = f"https://{HOST}/careers-home/jobs/59475?lang=en-us"
    httpx_mock.add_response(url=PAGE, status_code=302, headers={"Location": moved})
    httpx_mock.add_response(url=moved, text=_fixture("live.html"))

    result = JibeScraper(HOST).get_details(_job())

    assert result.title == "Maintenance Clerk"


def test_removed_posting_is_closed(httpx_mock) -> None:
    httpx_mock.add_response(url=PAGE, status_code=404, text=_fixture("removed_404.html"))

    with pytest.raises(PostingClosedError, match="not found"):
        JibeScraper(HOST).get_details(_job())

    assert len(httpx_mock.get_requests()) == 1


def test_removed_posting_of_a_site_that_moved_is_closed(httpx_mock) -> None:
    moved = "https://careers.example.com/jobs/59475?lang=en-us"
    httpx_mock.add_response(url=PAGE, status_code=301, headers={"Location": moved})
    httpx_mock.add_response(url=moved, status_code=404, text=_fixture("removed_404.html"))

    with pytest.raises(PostingClosedError, match=re.escape(f"at {moved}")):
        JibeScraper(HOST).get_details(_job())


def test_404_without_the_not_found_page_is_a_failure(httpx_mock) -> None:
    httpx_mock.add_response(url=PAGE, status_code=404, text="<html>Page Not Found</html>")

    with pytest.raises(DetailFetchError) as caught:
        JibeScraper(HOST).get_details(_job())

    assert caught.value.status_code == 404
    assert caught.value.body == "<html>Page Not Found</html>"


def test_site_that_sends_postings_to_its_home_page_is_a_failure(httpx_mock) -> None:
    home = f"https://{HOST}/careers-home?lang=en-us"
    httpx_mock.add_response(url=PAGE, status_code=302, headers={"Location": home})
    httpx_mock.add_response(url=home, text="<html><title>Careers Home</title></html>")

    with pytest.raises(DetailFetchError, match="without the posting at") as caught:
        JibeScraper(HOST).get_details(_job())

    assert caught.value.status_code == 200


def test_page_of_another_posting_is_a_failure(httpx_mock) -> None:
    other = f"https://{HOST}/jobs/59476?lang=en-us"
    httpx_mock.add_response(url=other, text=_fixture("live.html"))

    with pytest.raises(DetailFetchError, match="without the posting"):
        JibeScraper(HOST).get_details(_job(other, ats_id=f"{HOST}:59476"))


@pytest.mark.parametrize("status", [403, 429, 503])
def test_refused_read_is_sent_once(httpx_mock, status: int) -> None:
    httpx_mock.add_response(url=PAGE, status_code=status, text="Refused")

    with pytest.raises(DetailFetchError) as caught:
        JibeScraper(HOST).get_details(_job())

    assert caught.value.status_code == status
    assert caught.value.body == "Refused"
    assert len(httpx_mock.get_requests()) == 1


def test_transport_failure_has_no_status(httpx_mock) -> None:
    httpx_mock.add_exception(httpx.ConnectTimeout("timed out"), url=PAGE)

    with pytest.raises(DetailFetchError) as caught:
        JibeScraper(HOST).get_details(_job())

    assert caught.value.status_code is None
    assert isinstance(caught.value.__cause__, httpx.ConnectTimeout)


@pytest.mark.parametrize(
    ("url", "ats_id"),
    [
        ("https://careers.example.com/jobs/59475?lang=en-us", f"{HOST}:59475"),
        (f"https://{HOST}/careers-home?lang=en-us", f"{HOST}:59475"),
        (PAGE, f"{HOST}:59476"),
    ],
)
def test_url_that_is_not_a_posting_of_the_site_sends_nothing(httpx_mock, url, ats_id) -> None:
    with pytest.raises(DetailFetchError) as caught:
        JibeScraper(HOST).get_details(_job(url, ats_id=ats_id))

    assert caught.value.status_code is None
    assert httpx_mock.get_requests() == []


def test_get_description_keeps_a_listed_description(httpx_mock) -> None:
    assert JibeScraper(HOST).get_description(_job(description="Listed.")) == "Listed."
    assert httpx_mock.get_requests() == []


def test_get_description_reads_the_page_when_the_listing_had_none(httpx_mock) -> None:
    httpx_mock.add_response(url=PAGE, text=_fixture("live.html"))

    description = JibeScraper(HOST).get_description(_job())

    assert description is not None
    assert description.startswith("Under general supervision")


def test_get_description_of_a_removed_posting_is_none(httpx_mock) -> None:
    httpx_mock.add_response(url=PAGE, status_code=404, text=_fixture("removed_404.html"))

    assert JibeScraper(HOST).get_description(_job()) is None
