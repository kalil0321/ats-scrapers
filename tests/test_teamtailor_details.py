"""Tests for ``TeamtailorScraper.get_details`` and ``get_description``.

Fixtures are real posting pages recorded on 15 Dec 2026, trimmed: a live
posting with its JobPosting, a live posting on a site that gives none, a
closed posting (410, "no longer active") and the generic 404 page of a
posting that was deleted. The closed posting that answers 200 was recorded on
25 Dec 2026.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from ats_scrapers.exceptions import DetailFetchError, PostingClosedError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers import TeamtailorScraper

FIXTURES = Path(__file__).parent / "fixtures" / "teamtailor_details"
LIVE = "https://ssa.teamtailor.com/jobs/8870967-ledare-djungelgympa-sprid-rorelsegladje-for-barn-2-6-ar-vt27"
CLOSED = "https://ssa.teamtailor.com/jobs/8798308-ledare-for-fotbollskul-barn-2-6-ar-vt27"
CLOSED_200 = "https://jakobsdals.teamtailor.com/jobs/8364183-operator-jakobsdals-julen-2026"
OTHER = "https://jakobsdals.teamtailor.com/jobs/8364184-operator"
NO_JOBPOSTING = "https://career.hiq.se/jobs/8644052-software-engineer-c-net"
DELETED = "https://jobs.cromology.com/jobs/8691815-vendeur-h-f"
UUID = "0190b3a0-1c2d-7e3f-8a4b-5c6d7e8f9a0b"


def _page(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _job(url: str = LIVE, *, description: str | None = None) -> Job:
    """A job as the caller builds it from a stored row."""
    return Job(
        url=url,
        title="Listed title",
        company="ssa",
        ats_type=ATSType.TEAMTAILOR,
        ats_id=url.rsplit("/", 1)[1].split("-", 1)[0],
        location="Karlskoga, Sweden",
        department="Fotboll",
        description=description,
        uuid=UUID,
    )


def test_live_posting_is_read_from_its_jobposting(httpx_mock) -> None:
    httpx_mock.add_response(url=LIVE, text=_page("live.html"))
    job = _job()
    before = job.model_dump()

    result = TeamtailorScraper("ssa").get_details(job)

    assert job.model_dump() == before
    assert result is not job
    assert result.title == "Ledare Djungelgympa - Sprid rörelseglädje för barn 2-6 år VT27"
    assert result.description is not None
    assert result.description.startswith("**⭐Världens roligaste extrajobb")
    assert "Vad är Djungelgympa?" in result.description
    assert "<" not in result.description
    assert result.posted_at == datetime(2026, 12, 11, tzinfo=timezone(timedelta(hours=1)))
    assert result.fetched_at is not None
    # Fields the page does not give stay as the caller had them.
    assert result.uuid == UUID
    assert result.location == "Karlskoga, Sweden"
    assert result.department == "Fotboll"
    request = httpx_mock.get_requests()[0]
    assert request.headers["Accept"] == "text/html"


def test_live_posting_without_jobposting_is_live(httpx_mock) -> None:
    httpx_mock.add_response(url=NO_JOBPOSTING, text=_page("live_without_jobposting.html"))
    job = _job(NO_JOBPOSTING, description="From the feed.")

    result = TeamtailorScraper("https://career.hiq.se").get_details(job)

    assert result.title == "Listed title"
    assert result.description == "From the feed."
    assert result.fetched_at is not None


def test_closed_posting_answers_410(httpx_mock) -> None:
    httpx_mock.add_response(url=CLOSED, status_code=410, text=_page("closed_410.html"))

    with pytest.raises(PostingClosedError, match="8798308"):
        TeamtailorScraper("ssa").get_details(_job(CLOSED))


@pytest.mark.parametrize("more", [
    "", f'<a href="{OTHER}/applications/new">Another job</a>', f'<!-- <a href="{CLOSED_200}/applications/new"></a> -->',
])
def test_closed_notice_on_a_200_is_a_closure(httpx_mock, more: str) -> None:
    httpx_mock.add_response(url=CLOSED_200, text=_page("closed_200.html").replace("</main>", f"</main>{more}"))

    with pytest.raises(PostingClosedError, match="8364183"):
        TeamtailorScraper("ssa").get_details(_job(CLOSED_200))


def test_410_of_another_posting_is_not_a_closure(httpx_mock) -> None:
    other = CLOSED.replace("8798308", "8798309")
    httpx_mock.add_response(url=other, status_code=410, text=_page("closed_410.html"))

    with pytest.raises(DetailFetchError) as caught:
        TeamtailorScraper("ssa").get_details(_job(other))

    assert caught.value.status_code == 410
    assert "without this posting" in str(caught.value)


@pytest.mark.parametrize(("old", "new"), [
    ("</main>", f"<a href='{CLOSED_200}/applications/new'>Apply</a></main>"),
    ("</main>", f'<form action="{CLOSED_200}/applications" method="post"></form></main>'),
    ("</main>", '<form action="./8364183-operator/applications" method="post"></form></main>'),
    ("</main>", f'<a class="hidden md:block" href="{CLOSED_200}/applications/new">Apply</a></main>'),
    ("</main>", f"&#{'9' * 5000};</main>"),
    ("noindex", "index"),
    ("</h1>", "</h1><p>Stockholm</p>"),
    ("<section", "<section hidden"),
    ('<p class="text-lg"', '<p class="text-lg" hidden'),
    ("Jobbannonsen är inte längre aktiv", "<span hidden>Jobbannonsen är inte längre aktiv</span>"),
    ("Jobbannonsen är inte längre aktiv", ""),
])
def test_a_page_short_of_the_closed_notice_is_live(httpx_mock, old: str, new: str) -> None:
    page = _page("closed_200.html")
    assert old in page
    httpx_mock.add_response(url=CLOSED_200, text=page.replace(old, new, 1))

    assert TeamtailorScraper("ssa").get_details(_job(CLOSED_200)).fetched_at is not None


def test_closed_notice_of_another_posting_is_not_a_closure(httpx_mock) -> None:
    httpx_mock.add_response(url=OTHER, text=_page("closed_200.html"))

    with pytest.raises(DetailFetchError) as caught:
        TeamtailorScraper("ssa").get_details(_job(OTHER))

    assert caught.value.status_code == 200


def test_page_of_another_posting_is_not_live(httpx_mock) -> None:
    other = LIVE.replace("8870967", "8870968")
    httpx_mock.add_response(url=other, text=_page("live.html"))

    with pytest.raises(DetailFetchError) as caught:
        TeamtailorScraper("ssa").get_details(_job(other))

    assert caught.value.status_code == 200


def test_deleted_posting_404_carries_status_and_body(httpx_mock) -> None:
    httpx_mock.add_response(url=DELETED, status_code=404, text=_page("not_found_404.html"))

    with pytest.raises(DetailFetchError) as caught:
        TeamtailorScraper("https://jobs.cromology.com").get_details(_job(DELETED))

    assert caught.value.status_code == 404
    assert caught.value.url == DELETED
    assert caught.value.body is not None
    assert "La page n&#39;a pas été trouvée" in caught.value.body


def test_redirect_to_the_sites_own_domain_is_followed(httpx_mock) -> None:
    moved = LIVE.replace("ssa.teamtailor.com", "jobs.example.com")
    httpx_mock.add_response(url=LIVE, status_code=301, headers={"Location": moved})
    httpx_mock.add_response(url=moved, text=_page("live.html"))

    result = TeamtailorScraper("ssa").get_details(_job())

    assert result.title.startswith("Ledare Djungelgympa")


def test_throttled_read_carries_status(httpx_mock) -> None:
    httpx_mock.add_response(url=LIVE, status_code=429, text="Too Many Requests")

    with pytest.raises(DetailFetchError) as caught:
        TeamtailorScraper("ssa").get_details(_job())

    assert caught.value.status_code == 429
    assert caught.value.body == "Too Many Requests"
    assert len(httpx_mock.get_requests()) == 1


def test_transport_failure_has_no_status(httpx_mock) -> None:
    httpx_mock.add_exception(httpx.ConnectTimeout("timed out"), url=LIVE)

    with pytest.raises(DetailFetchError) as caught:
        TeamtailorScraper("ssa").get_details(_job())

    assert caught.value.status_code is None
    assert isinstance(caught.value.__cause__, httpx.ConnectTimeout)


def test_url_naming_another_id_sends_nothing(httpx_mock) -> None:
    job = _job().model_copy(update={"ats_id": "123"})

    with pytest.raises(DetailFetchError) as caught:
        TeamtailorScraper("ssa").get_details(job)

    assert caught.value.status_code is None
    assert httpx_mock.get_requests() == []


def test_get_description_keeps_a_listed_description(httpx_mock) -> None:
    assert TeamtailorScraper("ssa").get_description(_job(description="Listed.")) == "Listed."
    assert httpx_mock.get_requests() == []


def test_get_description_reads_the_page(httpx_mock) -> None:
    httpx_mock.add_response(url=LIVE, text=_page("live.html"))

    description = TeamtailorScraper("ssa").get_description(_job())

    assert description is not None
    assert description.startswith("**⭐Världens roligaste extrajobb")


def test_get_description_of_a_closed_posting_is_none(httpx_mock) -> None:
    httpx_mock.add_response(url=CLOSED, status_code=410, text=_page("closed_410.html"))

    assert TeamtailorScraper("ssa").get_description(_job(CLOSED)) is None


def test_description_read_keeps_page_date_over_feed_and_records_both(httpx_mock) -> None:
    httpx_mock.add_response(url=LIVE, text=_page("live.html"))
    job = _job()
    job.posted_at = datetime(2026, 12, 4, tzinfo=UTC)
    job.raw = {"existing": "kept"}

    assert TeamtailorScraper("ssa").get_description(job)
    assert job.posted_at == datetime(2026, 12, 11, tzinfo=timezone(timedelta(hours=1)))
    assert job.raw == {
        "existing": "kept",
        "pubDate": "2026-12-04T00:00:00+00:00",
        "datePosted": "2026-12-11T00:00:00+01:00",
    }
    assert len(httpx_mock.get_requests()) == 1


def test_missing_page_date_leaves_feed_without_marking_it_confirmed(httpx_mock) -> None:
    httpx_mock.add_response(url=LIVE, text=_page("live.html").replace("datePosted", "unknown"))
    job = _job()
    job.posted_at = datetime(2026, 12, 4, tzinfo=UTC)

    assert TeamtailorScraper("ssa").get_description(job)
    assert job.posted_at == datetime(2026, 12, 4, tzinfo=UTC)
    assert "datePosted" not in (job.raw or {})


def test_repeated_description_read_preserves_feed_date(httpx_mock) -> None:
    scraper = TeamtailorScraper("ssa")
    job = _job()
    job.posted_at = datetime(2026, 12, 4, tzinfo=UTC)

    for _ in range(2):
        httpx_mock.add_response(url=LIVE, text=_page("live.html"))
        assert scraper.get_description(job)
        assert job.raw == {
            "pubDate": "2026-12-04T00:00:00+00:00",
            "datePosted": "2026-12-11T00:00:00+01:00",
        }


@pytest.mark.parametrize("feed_date", [datetime(2026, 12, 4, tzinfo=UTC), None])
def test_undated_reread_clears_page_date(httpx_mock, feed_date: datetime | None) -> None:
    scraper = TeamtailorScraper("ssa")
    job = _job()
    job.posted_at = feed_date
    job.raw = {"existing": "kept"}
    httpx_mock.add_response(url=LIVE, text=_page("live.html"))
    assert scraper.get_description(job)
    assert job.raw and "datePosted" in job.raw

    assert job.ats_id
    undated = _page("live_without_jobposting.html").replace("8644052", job.ats_id)
    httpx_mock.add_response(url=LIVE, text=undated)
    assert scraper.get_description(job) is None
    assert job.posted_at == feed_date
    assert "datePosted" not in job.raw
    assert job.raw["existing"] == "kept"
