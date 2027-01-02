"""SmartRecruiters listings read only up to their recent postings."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from ats_scrapers.scrapers import SmartRecruitersScraper

API = "https://api.smartrecruiters.com/v1/companies/acme/postings"
SINCE = datetime(2026, 12, 11, 8, 0, tzinfo=UTC)


def _serve(httpx_mock, pages: list[list[datetime | None]]) -> list[int]:
    """Serve ``pages`` of release times, None for an undated posting; returns
    the offsets asked."""
    offsets: list[int] = []

    def reply(request: httpx.Request) -> httpx.Response:
        offset = int(request.url.params["offset"])
        offsets.append(offset)
        released = pages[offset // 100] if offset // 100 < len(pages) else []
        content = [
            {"id": str(offset + i), "name": f"Job {offset + i}",
             "releasedDate": when.isoformat().replace("+00:00", "Z") if when else None}
            for i, when in enumerate(released)
        ]
        return httpx.Response(200, json={"offset": offset, "limit": 100, "totalFound": 0, "content": content})

    httpx_mock.add_callback(reply, url=re.compile(rf"{re.escape(API)}\?.*"), is_reusable=True)
    return offsets


def _hours(*hours: float) -> list[datetime]:
    return [SINCE + timedelta(hours=h) for h in hours]


def test_pages_are_read_until_one_lists_no_recent_posting(httpx_mock) -> None:
    pages = [_hours(3) * 60 + _hours(-1) * 40, _hours(-2) * 100, _hours(-5) * 100]
    offsets = _serve(httpx_mock, pages)

    jobs = SmartRecruitersScraper("acme", include_descriptions=False, changed_since=SINCE).fetch()

    assert offsets == [0, 100]
    assert len(jobs) == 60


def test_an_undated_posting_does_not_end_the_read(httpx_mock) -> None:
    offsets = _serve(httpx_mock, [_hours(-1) * 99 + [None], _hours(-2) * 100])

    jobs = SmartRecruitersScraper("acme", include_descriptions=False, changed_since=SINCE).fetch()

    assert offsets == [0, 100]
    assert len(jobs) == 1


def test_a_posting_released_at_the_time_counts_as_recent(httpx_mock) -> None:
    offsets = _serve(httpx_mock, [_hours(0) * 100, _hours(-1) * 100])

    SmartRecruitersScraper("acme", include_descriptions=False, changed_since=SINCE).fetch()

    assert offsets == [0, 100]


def test_without_changed_since_every_page_is_read(httpx_mock) -> None:
    offsets = _serve(httpx_mock, [_hours(-1) * 100, _hours(-2) * 100, _hours(-3) * 5])

    jobs = SmartRecruitersScraper("acme", include_descriptions=False).fetch()

    assert offsets == [0, 100, 200, 0]
    assert len(jobs) == 205


def test_a_naive_time_is_refused() -> None:
    with pytest.raises(ValueError, match="time zone"):
        SmartRecruitersScraper("acme", changed_since=datetime(2026, 12, 11, 8, 0))
