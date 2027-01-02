"""Workday boards read only up to their recent postings."""

from __future__ import annotations

import asyncio
import json
import time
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


OLD = ["Posted 10 Days Ago"] * 20


def _ids(*numbers: int) -> set[str]:
    return {f"acme.wd1.myworkdayjobs.com/job/X/Job_R{n}" for n in numbers}


@pytest.mark.parametrize(
    ("known", "whole"),
    [
        (_ids(*range(60)), False),
        # A closed posting; one closed as another opened; one the caller misses.
        (_ids(*range(60), 99), True),
        (_ids(*range(1, 60), 99), True),
        (_ids(*range(59)), False),
        (set(), False),
    ],
)
def test_a_board_that_lost_a_known_posting_is_read_whole(httpx_mock, known, whole) -> None:
    offsets = _serve(httpx_mock, [["Posted Today"] * 2 + OLD[2:], OLD, OLD], total=60)
    scraper = WorkdayScraper(
        URL, include_descriptions=False, changed_since=datetime.now(UTC), known_ids=known,
    )

    jobs = scraper.fetch()

    assert scraper.listing_whole is whole
    assert offsets == ([0, 20, 40] if whole else [0, 20])
    assert len(jobs) == (60 if whole else 40)


def test_a_board_whose_pages_hold_fewer_postings_than_announced_is_not_whole(httpx_mock) -> None:
    _serve(httpx_mock, [OLD, OLD[:10], OLD], total=60)
    scraper = WorkdayScraper(
        URL, include_descriptions=False, changed_since=datetime.now(UTC), known_ids=_ids(*range(70)),
    )

    assert len(scraper.fetch()) == 50
    assert scraper.listing_whole is False


def test_a_board_whose_recent_pages_are_all_of_it_is_whole(httpx_mock) -> None:
    offsets = _serve(httpx_mock, [["Posted Today"] * 7], total=7)
    scraper = WorkdayScraper(
        URL, include_descriptions=False, changed_since=datetime.now(UTC), known_ids=_ids(*range(9)),
    )

    assert len(scraper.fetch()) == 7
    assert scraper.listing_whole is True
    assert offsets == [0]


def test_an_empty_answer_closes_no_known_posting(httpx_mock) -> None:
    _serve(httpx_mock, [[]], total=0)
    scraper = WorkdayScraper(
        URL, include_descriptions=False, changed_since=datetime.now(UTC), known_ids=_ids(1, 2),
    )

    assert scraper.fetch() == []
    assert scraper.listing_whole is False


@pytest.mark.parametrize(
    ("days_back", "label", "offsets"),
    [
        (60, "Posted 30+ Days Ago", [0, 20, 40]),
        (10, "Posted 30+ Days Ago", [0]),
        (0, None, [0, 20, 40]),
    ],
)
def test_a_label_that_may_be_recent_does_not_end_the_read(httpx_mock, days_back, label, offsets) -> None:
    served = _serve(httpx_mock, [[label] * 20] * 3, total=60)
    since = datetime.now(UTC) - timedelta(days=days_back)

    WorkdayScraper(URL, include_descriptions=False, changed_since=since).fetch()

    assert served == offsets


def test_a_board_over_2000_postings_is_read_to_its_end(httpx_mock) -> None:
    offsets = _serve(httpx_mock, [["Posted Today"] * 20] * 102, total=2040)

    jobs = WorkdayScraper(URL, include_descriptions=False, changed_since=datetime.now(UTC)).fetch()

    assert offsets == list(range(0, 2040, 20))
    assert len(jobs) == 2040


def test_a_capped_board_recent_to_its_last_page_is_read_whole(httpx_mock) -> None:
    offsets = _serve(httpx_mock, [["Posted Today"] * 20] * 100, total=2000)

    jobs = WorkdayScraper(URL, include_descriptions=False, changed_since=datetime.now(UTC)).fetch()

    assert sorted(offsets) == list(range(0, 2000, 20))
    assert len(jobs) == 2000


def _serve_capped(httpx_mock, *, recent_ops: int = 1) -> dict[tuple[str, ...], list[int]]:
    def postings(group: str, count: int, recent: int) -> list[dict]:
        return [
            {
                "title": f"Job {group}{i}",
                "externalPath": f"/job/X/Job_{group}{i}",
                "postedOn": "Posted Today" if i < recent else "Posted 10 Days Ago",
            }
            for i in range(count)
        ]

    eng = postings("eng", 1200, 53)
    ops = postings("ops", 1000, recent_ops)
    board = ops + eng[200:]
    searches = {(): board, ("eng",): eng, ("ops",): ops, ("eng", "ops"): board}
    facets = [{
        "facetParameter": "jobFamilyGroup",
        "values": [{"id": "eng", "count": len(eng)}, {"id": "ops", "count": len(ops)}],
    }]
    offsets: dict[tuple[str, ...], list[int]] = {}

    def reply(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        groups = tuple(body["appliedFacets"].get("jobFamilyGroup", []))
        offset = body["offset"]
        offsets.setdefault(groups, []).append(offset)
        hits = searches[groups]
        return httpx.Response(200, json={
            "total": len(hits) if offset == 0 else 0,
            "jobPostings": hits[offset:offset + 20],
            "facets": facets,
        })

    httpx_mock.add_callback(reply, url=API, is_reusable=True)
    return offsets


def test_a_capped_board_is_read_until_each_value_lists_no_recent_posting(httpx_mock) -> None:
    offsets = _serve_capped(httpx_mock)

    jobs = WorkdayScraper(URL, include_descriptions=False, changed_since=datetime.now(UTC)).fetch()

    assert offsets == {
        (): [0],
        ("eng",): [0, 20, 40, 60],
        ("ops",): [0, 20],
        ("eng", "ops"): [0],
    }
    assert len(jobs) == 120
    assert {job.title for job in jobs if job.raw["postedOn"] == "Posted Today"} == (
        {f"Job eng{i}" for i in range(53)} | {"Job ops0"}
    )


def test_a_value_without_recent_postings_takes_one_request(httpx_mock) -> None:
    offsets = _serve_capped(httpx_mock, recent_ops=0)

    jobs = WorkdayScraper(URL, include_descriptions=False, changed_since=datetime.now(UTC)).fetch()

    assert offsets[("ops",)] == [0]
    assert "Job eng52" in {job.title for job in jobs}


def test_a_capped_board_without_changed_since_reads_every_page_of_each_value(httpx_mock) -> None:
    offsets = _serve_capped(httpx_mock)

    jobs = WorkdayScraper(URL, include_descriptions=False).fetch()

    assert offsets[()] == [0]
    assert sorted(offsets[("eng",)]) == list(range(0, 1200, 20))
    assert sorted(offsets[("ops",)]) == list(range(0, 1000, 20))
    assert offsets[("eng", "ops")] == [0]
    assert len(jobs) == 2200


def test_each_page_read_adds_its_postings_time(httpx_mock) -> None:
    pages = [["Posted Today"] * 20, ["Posted 10 Days Ago"] * 20]
    _serve(httpx_mock, pages, total=500)
    scraper = WorkdayScraper(
        URL, include_descriptions=False, changed_since=datetime.now(UTC),
        max_fetch_seconds=60, seconds_per_job=0.5,
    )
    start = time.monotonic() + 100
    scraper._deadline = start

    async def run() -> None:
        async with httpx.AsyncClient() as client:
            await scraper._exhaust_query(
                client, API, asyncio.Semaphore(1),
                applied_facets={}, absorb=lambda _postings: None, depth=0,
                recent=scraper._recent_cutoff(),
            )

    asyncio.run(run())

    assert scraper._deadline == pytest.approx(start + 20)


def test_changed_since_needs_a_time_zone() -> None:
    with pytest.raises(ValueError, match="time zone"):
        WorkdayScraper(URL, changed_since=datetime(2026, 12, 11, 12))
