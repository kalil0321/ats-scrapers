"""Tests for ``WorkableFeedScraper.get_details`` and ``get_description``.

``live_job.json`` (descriptions trimmed) is the job API's answer for a live
posting, recorded on 15 Dec 2026. The redirects are those Workable sent the
same day: a live or closed posting's page to its account, a closed one's
account page to ``?not_found=true``, a shortcode no longer published to
``/oops``, and an account with its own careers domain on to that domain.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from ats_scrapers.exceptions import DetailFetchError, PostingClosedError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers import WorkableFeedScraper

FIXTURES = Path(__file__).parent / "fixtures" / "workable_details"
CODE = "9D0582CD96"
POSTING = f"https://apply.workable.com/j/{CODE}"
ACCOUNT_PAGE = f"https://apply.workable.com/apex-network-1/j/{CODE}"
API = f"https://apply.workable.com/api/v2/accounts/apex-network-1/jobs/{CODE}"
UUID = "0190b3a0-1c2d-7e3f-8a4b-5c6d7e8f9a0b"


def _item() -> dict[str, Any]:
    item: dict[str, Any] = json.loads((FIXTURES / "live_job.json").read_text(encoding="utf-8"))
    return item


def _job(code: str = CODE, *, description: str | None = None) -> Job:
    """A job as the feed gives it."""
    return Job(
        url=f"https://apply.workable.com/j/{code}",
        title="Listed title",
        company="Apex Network",
        ats_type=ATSType.WORKABLE,
        ats_id=code,
        location="Lagos, NG",
        commitment="Full-time",
        description=description,
        uuid=UUID,
    )


def _redirect(httpx_mock, url: str, location: str, status: int = 301) -> None:
    httpx_mock.add_response(
        url=url,
        status_code=status,
        headers={"Location": location},
        text=f"Redirecting to {location}.",
    )


def _live(httpx_mock) -> None:
    _redirect(httpx_mock, POSTING, f"/apex-network-1/j/{CODE}")
    httpx_mock.add_response(url=ACCOUNT_PAGE, text="<!doctype html><html></html>")
    httpx_mock.add_response(url=API, json=_item())


def test_live_posting_is_read_from_its_account(httpx_mock) -> None:
    _live(httpx_mock)
    job = _job()
    before = job.model_dump()

    result = WorkableFeedScraper().get_details(job)

    assert job.model_dump() == before
    assert result is not job
    assert result.title == "Brand Designer"
    assert result.ats_id == CODE
    assert str(result.url) == POSTING
    assert result.company == "Apex Network"
    assert result.location == "Lekki, Lagos, Nigeria"
    assert result.locations is not None
    assert [place.country_iso for place in result.locations] == ["NG"]
    assert result.country_iso == "NG"
    assert result.is_remote is False
    assert result.workplace_type == "hybrid"
    assert result.posted_at == datetime(2026, 12, 15, tzinfo=UTC)
    assert result.description is not None
    assert result.description.startswith("Apex Network is a virtual asset services provider")
    assert "Must-have" in result.description
    assert "What We Offer" in result.description
    # Fields the posting does not give stay as the feed gave them.
    assert result.commitment == "Full-time"
    assert result.uuid == UUID
    requests = httpx_mock.get_requests()
    assert [str(r.url) for r in requests] == [POSTING, ACCOUNT_PAGE, API]


def test_closed_posting_redirects_to_its_account_not_found_page(httpx_mock) -> None:
    _redirect(httpx_mock, POSTING, f"/apex-network-1/j/{CODE}")
    _redirect(httpx_mock, ACCOUNT_PAGE, "/apex-network-1/?not_found=true", status=302)

    with pytest.raises(PostingClosedError, match="not_found=true"):
        WorkableFeedScraper().get_details(_job())

    assert len(httpx_mock.get_requests()) == 2


def test_closed_posting_on_the_accounts_own_domain(httpx_mock) -> None:
    own = f"https://careers.apna.co/_/j/{CODE}"
    _redirect(httpx_mock, POSTING, f"/apna/j/{CODE}")
    _redirect(httpx_mock, f"https://apply.workable.com/apna/j/{CODE}", own, status=302)
    _redirect(httpx_mock, own, "https://careers.apna.co/?not_found=true", status=302)

    with pytest.raises(PostingClosedError):
        WorkableFeedScraper().get_details(_job())


def test_live_posting_on_the_accounts_own_domain_reads_the_account_api(httpx_mock) -> None:
    own = f"https://careers.apna.co/_/j/{CODE}"
    _redirect(httpx_mock, POSTING, f"/apna/j/{CODE}")
    _redirect(httpx_mock, f"https://apply.workable.com/apna/j/{CODE}", own, status=302)
    httpx_mock.add_response(url=own, text="<!doctype html><html></html>")
    httpx_mock.add_response(
        url=f"https://apply.workable.com/api/v2/accounts/apna/jobs/{CODE}", json=_item()
    )

    assert WorkableFeedScraper().get_details(_job()).title == "Brand Designer"


def test_shortcode_no_longer_published_redirects_to_oops(httpx_mock) -> None:
    _redirect(httpx_mock, POSTING, "/oops", status=302)

    with pytest.raises(PostingClosedError, match="no longer publishes"):
        WorkableFeedScraper().get_details(_job())

    assert len(httpx_mock.get_requests()) == 1


def test_redirect_elsewhere_is_not_a_closure(httpx_mock) -> None:
    _redirect(httpx_mock, POSTING, "/apex-network-1/", status=302)

    with pytest.raises(DetailFetchError) as caught:
        WorkableFeedScraper().get_details(_job())

    assert caught.value.status_code == 302
    assert "a redirect to https://apply.workable.com/apex-network-1/" in str(caught.value)


def test_page_answering_without_a_redirect_is_not_live(httpx_mock) -> None:
    httpx_mock.add_response(url=POSTING, text="<!doctype html><html></html>")

    with pytest.raises(DetailFetchError) as caught:
        WorkableFeedScraper().get_details(_job())

    assert caught.value.status_code == 200


def test_throttled_job_api_carries_status_and_body(httpx_mock) -> None:
    _redirect(httpx_mock, POSTING, f"/apex-network-1/j/{CODE}")
    httpx_mock.add_response(url=ACCOUNT_PAGE, text="<!doctype html><html></html>")
    body = (
        "Too many requests for resources that do not exist (404). "
        "You are temporarily throttled."
    )
    httpx_mock.add_response(url=API, status_code=429, text=body)

    with pytest.raises(DetailFetchError) as caught:
        WorkableFeedScraper().get_details(_job())

    assert caught.value.status_code == 429
    assert caught.value.url == API
    assert caught.value.body == body
    assert len(httpx_mock.get_requests()) == 3


def test_job_api_naming_another_posting_is_not_live(httpx_mock) -> None:
    _redirect(httpx_mock, POSTING, f"/apex-network-1/j/{CODE}")
    httpx_mock.add_response(url=ACCOUNT_PAGE, text="<!doctype html><html></html>")
    httpx_mock.add_response(url=API, json={**_item(), "shortcode": "0000000000"})

    with pytest.raises(DetailFetchError, match="does not name the posting"):
        WorkableFeedScraper().get_details(_job())


def test_transport_failure_has_no_status(httpx_mock) -> None:
    httpx_mock.add_exception(httpx.ConnectTimeout("timed out"), url=POSTING)

    with pytest.raises(DetailFetchError) as caught:
        WorkableFeedScraper().get_details(_job())

    assert caught.value.status_code is None
    assert isinstance(caught.value.__cause__, httpx.ConnectTimeout)


def test_job_without_shortcode_sends_nothing(httpx_mock) -> None:
    with pytest.raises(DetailFetchError) as caught:
        WorkableFeedScraper().get_details(_job("not a code"))

    assert caught.value.status_code is None
    assert httpx_mock.get_requests() == []


def test_get_description_keeps_the_feeds_description(httpx_mock) -> None:
    assert WorkableFeedScraper().get_description(_job(description="From the feed.")) == "From the feed."
    assert httpx_mock.get_requests() == []


def test_get_description_reads_the_posting(httpx_mock) -> None:
    _live(httpx_mock)

    description = WorkableFeedScraper().get_description(_job())

    assert description is not None
    assert description.startswith("Apex Network is a virtual asset services provider")


def test_get_description_of_a_closed_posting_is_none(httpx_mock) -> None:
    _redirect(httpx_mock, POSTING, "/oops", status=302)

    assert WorkableFeedScraper().get_description(_job()) is None
