"""Workday boards read only up to their recent postings."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from ats_scrapers.scrapers.workday import WorkdayScraper

URL = "https://acme.wd1.myworkdayjobs.com/External"
API = "https://acme.wd1.myworkdayjobs.com/wday/cxs/acme/External/jobs"


def _serve(httpx_mock, pages: list[list[str]], total: int) -> list[int]:
    """Serve ``pages`` of ``postedOn`` labels; returns the offsets asked."""
    offsets: list[int] = []

    def reply(request: httpx.Request) -> httpx.Response:
        offset = json.loads(request.content)["offset"]
        offsets.append(offset)
        labels = pages[offset // 20] if offset // 20 < len(pages) else []
        postings = [
            {"title": f"Job {offset + i}", "externalPath": f"/job/X/Job_R{offset + i}",
             "postedOn": label}
            for i, label in enumerate(labels)
        ]
        return httpx.Response(200, json={"total": total if offset == 0 else 0, "jobPostings": postings})

    httpx_mock.add_callback(reply, url=API, is_reusable=True)
    return offsets


def test_pages_are_read_until_one_lists_no_recent_posting(httpx_mock) -> None:
    # Two groups, each newest first: the second starts on page 2.
    pages = [
        ["Posted Today"] * 5 + ["Posted 30+ Days Ago"] * 15,
        ["Posted Yesterday"] * 3 + ["Posted 10 Days Ago"] * 17,
        ["Posted 10 Days Ago"] * 20,
        ["Posted 12 Days Ago"] * 20,
    ]
    offsets = _serve(httpx_mock, pages, total=80)
    since = datetime.now(UTC) - timedelta(hours=4)

    jobs = WorkdayScraper(URL, include_descriptions=False, changed_since=since).fetch()

    assert offsets == [0, 20, 40]
    assert len(jobs) == 60


def test_a_small_board_takes_one_request(httpx_mock) -> None:
    offsets = _serve(httpx_mock, [["Posted Today"] * 7], total=7)

    jobs = WorkdayScraper(
        URL, include_descriptions=False, changed_since=datetime.now(UTC),
    ).fetch()

    assert offsets == [0]
    assert len(jobs) == 7


def test_postings_of_the_day_before_count_as_recent(httpx_mock) -> None:
    # Labels count days in the board's time zone: a day of margin.
    pages = [["Posted Yesterday"] * 20, ["Posted 2 Days Ago"] * 20, ["Posted Today"] * 20]
    offsets = _serve(httpx_mock, pages, total=60)

    WorkdayScraper(URL, include_descriptions=False, changed_since=datetime.now(UTC)).fetch()

    assert offsets == [0, 20]


def test_changed_since_needs_a_time_zone() -> None:
    with pytest.raises(ValueError, match="time zone"):
        WorkdayScraper(URL, changed_since=datetime(2026, 12, 11, 12))
