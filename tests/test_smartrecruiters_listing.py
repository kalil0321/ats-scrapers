"""SmartRecruiters listings that move while their pages are read."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

import httpx
import pytest

from ats_scrapers.scrapers import SmartRecruitersScraper

if TYPE_CHECKING:
    from collections.abc import Callable

API = "https://api.smartrecruiters.com/v1/companies/acme/postings"


def _read(httpx_mock, listing: Callable[[int], list[int]], total: object) -> tuple[SmartRecruitersScraper, list[int], list[int]]:
    """Read a board whose ids are ``listing(n)`` at request ``n``: the scraper, the ids read and the offsets asked."""
    offsets: list[int] = []

    def reply(request: httpx.Request) -> httpx.Response:
        offset = int(request.url.params["offset"])
        ids = listing(len(offsets))[offset : offset + 100]
        offsets.append(offset)
        return httpx.Response(200, json={
            "totalFound": total, "content": [{"id": str(i), "name": f"Job {i}"} for i in ids]})

    httpx_mock.add_callback(reply, url=re.compile(rf"{re.escape(API)}\?.*"), is_reusable=True)
    scraper = SmartRecruitersScraper("acme", include_descriptions=False)
    return scraper, [int(job.ats_id or 0) for job in scraper.fetch()], offsets


def test_a_posting_renewed_during_the_read_is_found(httpx_mock) -> None:
    before = list(range(250))
    # After the first page, the posting at 180 goes back to the top.
    after = [180, *(i for i in before if i != 180)]

    scraper, ids, offsets = _read(httpx_mock, lambda n: after if n else before, 250)

    assert sorted(ids) == before
    assert offsets == [0, 100, 200, 0, 100]
    assert scraper.listing_whole is True


def test_a_hundred_postings_renewed_are_read_page_after_page(httpx_mock) -> None:
    before = list(range(420))
    after = [*range(200, 350), *range(200), *range(350, 420)]

    _, ids, offsets = _read(httpx_mock, lambda n: after if n > 1 else before, 420)

    assert sorted(ids) == before
    assert offsets == [0, 100, 200, 300, 400, 0, 100, 200]


def test_fewer_postings_than_the_listing_states_is_not_whole(httpx_mock) -> None:
    scraper, ids, _ = _read(httpx_mock, lambda _: list(range(119)), 120)

    assert len(ids) == 119
    assert scraper.listing_whole is False


@pytest.mark.parametrize(("total", "whole"), [(30, True), (31, False), ("30", True), ("31", False), (None, None)])
def test_one_page_is_not_read_again(httpx_mock, total: int | str | None, whole: bool | None) -> None:
    scraper, ids, offsets = _read(httpx_mock, lambda _: list(range(30)), total)

    assert len(ids) == 30 and offsets == [0]
    assert scraper.listing_whole is whole


@pytest.mark.parametrize(("total", "asked"), [(250, [0, 100, 200, 300, 0]), (None, [0, 100, 0])])
def test_a_server_that_repeats_a_page_is_left(httpx_mock, total: int | None, asked: list[int]) -> None:
    class Same(list):
        def __getitem__(self, _):
            return list(range(100))

    scraper, ids, offsets = _read(httpx_mock, lambda _: Same(), total)

    assert len(ids) == 100 and offsets == asked
    assert scraper.listing_whole is (None if total is None else False)
