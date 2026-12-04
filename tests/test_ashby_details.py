"""Tests for ``AshbyScraper.get_details``.

Fixtures are real posting pages recorded on 2 Dec 2026, trimmed to the
``window.__appData`` object: a live 1Password posting and a January 2026
OpenAI posting that now answers 404.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from ats_scrapers.exceptions import DetailFetchError
from ats_scrapers.models import ATSType, Job, JobLocation
from ats_scrapers.scrapers import AshbyScraper

FIXTURES = Path(__file__).parent / "fixtures" / "ashby_details"
LIVE_ID = "4d30b4e9-c586-458c-a982-70a6ca3289a1"
LIVE_URL = f"https://jobs.ashbyhq.com/1password/{LIVE_ID}"
CLOSED_ID = "09d97355-0437-4054-8604-73920c0beb1a"
CLOSED_URL = f"https://jobs.ashbyhq.com/openai/{CLOSED_ID}"
RAW = {"department": "GTM", "team": "Account Executive", "workplace_type": "Hybrid"}


def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text()


def _job(url: str = LIVE_URL, ats_id: str = LIVE_ID, **extra: object) -> Job:
    return Job(
        url=url,
        title="Account Executive",
        company="1password",
        ats_type=ATSType.ASHBY,
        ats_id=ats_id,
        location="Austin",
        fetched_at=datetime(2026, 11, 1, tzinfo=UTC),
        **extra,
    )


def test_live_posting_returns_a_filled_copy(httpx_mock) -> None:
    httpx_mock.add_response(url=f"{LIVE_URL}?embed=js", text=_fixture("live_posting.html"))
    job = _job()
    before = job.model_dump()

    read = AshbyScraper("1password").get_details(job)

    assert job.model_dump() == before
    assert read is not job
    assert read.title == "Account Executive, SMB - Austin"
    assert read.company == "1password"
    assert read.ats_id == LIVE_ID
    assert str(read.url) == LIVE_URL
    assert str(read.apply_url) == f"{LIVE_URL}/application"
    assert read.location == "Austin, TX"
    assert [place.label for place in read.locations or []] == ["Austin, TX"]
    assert read.workplace_type == "hybrid"
    assert read.employment_type == "FULL_TIME"
    assert read.department == "GTM"
    assert read.team == "Account Executive"
    assert read.description is not None
    assert read.description.startswith('<p style="min-height:1.5em"><em><strong>1Password')
    assert read.raw == RAW
    assert read.fetched_at is not None and read.fetched_at > job.fetched_at  # type: ignore[operator]
    assert len(httpx_mock.get_requests()) == 1


def test_fields_the_page_lacks_keep_the_known_values(httpx_mock) -> None:
    httpx_mock.add_response(url=f"{LIVE_URL}?embed=js", text=_fixture("live_posting.html"))
    posted = datetime(2026, 11, 20, tzinfo=UTC)

    read = AshbyScraper("1password").get_details(_job(posted_at=posted, salary_currency="USD"))

    assert read.posted_at == posted
    assert read.salary_currency == "USD"


def test_a_job_linked_to_the_embed_view_keeps_that_link(httpx_mock) -> None:
    httpx_mock.add_response(url=f"{LIVE_URL}?embed=js", text=_fixture("live_posting.html"))

    read = AshbyScraper("1password").get_details(_job(url=f"{LIVE_URL}?embed=js"))

    assert str(read.url) == f"{LIVE_URL}?embed=js"
    assert str(read.apply_url) == f"{LIVE_URL}/application?embed=js"
    assert read.raw == {**RAW, "hosted_pages": "closed"}


def test_unlisted_posting_is_live_and_marked(httpx_mock) -> None:
    page = _fixture("live_posting.html").replace('"isListed": true', '"isListed": false')
    httpx_mock.add_response(url=f"{LIVE_URL}?embed=js", text=page)

    read = AshbyScraper("1password").get_details(_job())

    assert read.raw == {**RAW, "is_listed": False}


def test_closed_posting_is_a_404(httpx_mock) -> None:
    """Ashby answers this same 404 page for a wrong board name, so the
    status stays on a DetailFetchError rather than a PostingClosedError."""
    httpx_mock.add_response(
        url=f"{CLOSED_URL}?embed=js", status_code=404, text=_fixture("closed_posting.html")
    )

    with pytest.raises(DetailFetchError) as excinfo:
        AshbyScraper("openai").get_details(_job(url=CLOSED_URL, ats_id=CLOSED_ID))

    assert excinfo.value.status_code == 404
    assert excinfo.value.url == f"{CLOSED_URL}?embed=js"
    assert excinfo.value.body is not None and '"posting": null' in excinfo.value.body


@pytest.mark.parametrize("status", [403, 429, 503])
def test_failure_carries_status_and_body_without_retry(httpx_mock, status: int) -> None:
    # Synthesized: these statuses could not be recorded.
    httpx_mock.add_response(
        url=f"{LIVE_URL}?embed=js", status_code=status, text="Too many requests, slow down"
    )

    with pytest.raises(DetailFetchError) as excinfo:
        AshbyScraper("1password").get_details(_job())

    assert excinfo.value.status_code == status
    assert excinfo.value.body == "Too many requests, slow down"
    assert len(httpx_mock.get_requests()) == 1


def test_transport_error_has_no_status(httpx_mock) -> None:
    httpx_mock.add_exception(httpx.ConnectError("connection refused"))

    with pytest.raises(DetailFetchError) as excinfo:
        AshbyScraper("1password").get_details(_job())

    assert excinfo.value.status_code is None
    assert excinfo.value.__cause__ is not None
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.parametrize(
    "page",
    [
        '<script>window.__appData = {"posting": null};</script>',
        "<html><body>Jobs</body></html>",
    ],
)
def test_200_without_a_posting_is_a_failed_read(httpx_mock, page: str) -> None:
    httpx_mock.add_response(url=f"{LIVE_URL}?embed=js", text=page)

    with pytest.raises(DetailFetchError) as excinfo:
        AshbyScraper("1password").get_details(_job())

    assert excinfo.value.status_code == 200


def _page_with_posting(posting: dict[str, object]) -> str:
    page = _fixture("live_posting.html")
    start = page.index("{", page.index("window.__appData"))
    data, end = json.JSONDecoder().raw_decode(page, start)
    return page[:start] + json.dumps({**data, "posting": posting}) + page[end:]


@pytest.mark.parametrize(
    "posting",
    [{}, {"id": "09d97355-0437-4054-8604-73920c0beb1a", "title": "Other"}, {"id": LIVE_ID}],
)
def test_a_posting_that_does_not_name_the_job_is_not_live(httpx_mock, posting) -> None:
    httpx_mock.add_response(url=f"{LIVE_URL}?embed=js", text=_page_with_posting(posting))

    with pytest.raises(DetailFetchError, match="does not name") as caught:
        AshbyScraper("1password").get_details(_job())

    assert caught.value.status_code == 200
    assert caught.value.body is not None


def test_a_not_modified_answer_keeps_its_status_and_body(httpx_mock) -> None:
    httpx_mock.add_response(url=f"{LIVE_URL}?embed=js", status_code=304, text="not modified")

    with pytest.raises(DetailFetchError) as caught:
        AshbyScraper("1password").get_details(_job())

    assert caught.value.status_code == 304
    assert caught.value.body == "not modified"


def test_the_pages_pay_tiers_are_kept(httpx_mock) -> None:
    page = _fixture("live_posting.html")
    start = page.index("{", page.index("window.__appData"))
    data, _ = json.JSONDecoder().raw_decode(page, start)
    # The tier shape a posting page gives (seen on jobs.ashbyhq.com/linear).
    tiers = [{"id": "t1", "title": "US Remote", "tierSummary": "$240K - $320K"}]
    posting = {
        **data["posting"],
        "compensationTiers": tiers,
        "compensationTierSummary": "$240K - $320K",
    }
    httpx_mock.add_response(url=f"{LIVE_URL}?embed=js", text=_page_with_posting(posting))

    read = AshbyScraper("1password").get_details(_job())

    assert read.raw is not None
    assert read.raw["compensation_tiers"] == tiers
    assert read.salary_summary == "$240K - $320K"


def test_get_details_needs_an_ats_id(httpx_mock) -> None:
    job = _job().model_copy(update={"ats_id": None})

    with pytest.raises(DetailFetchError) as excinfo:
        AshbyScraper("1password").get_details(job)

    assert excinfo.value.status_code is None
    assert httpx_mock.get_requests() == []


def test_known_addresses_and_raw_keys_are_kept(httpx_mock) -> None:
    httpx_mock.add_response(url=f"{LIVE_URL}?embed=js", text=_fixture("live_posting.html"))
    austin = JobLocation(label="Austin, TX", city="Austin", region="Texas", country_iso="US")
    job = _job(locations=[austin], raw={"source": "api"})

    read = AshbyScraper("1password").get_details(job)

    assert read.locations is not None
    assert [(p.label, p.city, p.country_iso) for p in read.locations] == [
        ("Austin, TX", "Austin", "US")
    ]
    assert read.raw is not None
    assert read.raw["source"] == "api"
    assert read.raw["department"] == "GTM"


def test_a_relisted_posting_drops_the_unlisted_marker(httpx_mock) -> None:
    httpx_mock.add_response(url=f"{LIVE_URL}?embed=js", text=_fixture("live_posting.html"))
    job = _job(raw={"is_listed": False, "source": "api"})

    read = AshbyScraper("1password").get_details(job)

    assert read.raw is not None
    assert "is_listed" not in read.raw
    assert read.raw["source"] == "api"


def _hosted_job(**extra: object) -> Job:
    return _job(raw={"source": "hosted_board"}, **extra)


def test_get_description_reads_the_same_page(httpx_mock) -> None:
    httpx_mock.add_response(url=f"{LIVE_URL}?embed=js", text=_fixture("live_posting.html"))

    description = AshbyScraper("1password").get_description(_hosted_job())

    assert description is not None and "1Password is growing." in description


def test_get_description_returns_none_on_a_closed_posting(httpx_mock) -> None:
    httpx_mock.add_response(
        url=f"{CLOSED_URL}?embed=js", status_code=404, text=_fixture("closed_posting.html")
    )

    job = _hosted_job(url=CLOSED_URL, ats_id=CLOSED_ID)

    assert AshbyScraper("openai").get_description(job) is None


def test_get_description_retries_a_transient_status(httpx_mock) -> None:
    httpx_mock.add_response(url=f"{LIVE_URL}?embed=js", status_code=503)
    httpx_mock.add_response(url=f"{LIVE_URL}?embed=js", text=_fixture("live_posting.html"))

    description = AshbyScraper("1password").get_description(_hosted_job())

    assert description is not None and "1Password is growing." in description
    assert len(httpx_mock.get_requests()) == 2


@pytest.mark.parametrize("value", ["$240K - $320K", {"title": "US"}, []])
def test_tiers_that_are_not_a_list_keep_the_callers(httpx_mock, value) -> None:
    page = _fixture("live_posting.html")
    start = page.index("{", page.index("window.__appData"))
    data, _ = json.JSONDecoder().raw_decode(page, start)
    posting = {
        **data["posting"],
        "compensationTiers": value,
        "compensationTierSummary": "$240K - $320K",
    }
    httpx_mock.add_response(url=f"{LIVE_URL}?embed=js", text=_page_with_posting(posting))
    known = [{"id": "t1", "title": "US Remote", "tierSummary": "$240K - $320K"}]

    read = AshbyScraper("1password").get_details(_job(raw={"compensation_tiers": known}))

    assert read.raw is not None
    assert read.raw["compensation_tiers"] == known
