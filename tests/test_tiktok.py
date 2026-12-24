"""TikTok reads its list with ByteDance's loop, through its own endpoint."""

from __future__ import annotations

import json

import pytest

from ats_scrapers.exceptions import ScraperError
from ats_scrapers.models import ATSType
from ats_scrapers.scrapers.base import ScraperRegistry
from ats_scrapers.scrapers.bytedance import PAGE_SIZE
from ats_scrapers.scrapers.tiktok import API_URL, TikTokScraper


def _page(start: int, size: int, total: int) -> dict:
    jobs = [{"id": str(i), "title": f"Role {i}"} for i in range(start, start + size)]
    return {"code": 0, "data": {"job_post_list": jobs, "count": total}}


def test_registered_with_its_own_endpoint_and_headers(httpx_mock) -> None:
    httpx_mock.add_response(
        url=API_URL,
        match_headers={
            "website-path": "tiktok",
            "origin": "https://lifeattiktok.com",
            "referer": "https://lifeattiktok.com/",
        },
        json=_page(0, 2, 2),
    )

    jobs = TikTokScraper("tiktok").fetch()

    assert ScraperRegistry.get(ATSType.TIKTOK) is TikTokScraper
    assert [(j.ats_id, j.company, str(j.url)) for j in jobs] == [
        ("0", "TikTok", "https://lifeattiktok.com/search/0"),
        ("1", "TikTok", "https://lifeattiktok.com/search/1"),
    ]


def test_a_list_of_todays_size_is_read_in_one_request(httpx_mock) -> None:
    httpx_mock.add_response(url=API_URL, json=_page(0, 3600, 3600))

    jobs = TikTokScraper("tiktok").fetch()

    assert len({j.ats_id for j in jobs}) == 3600
    assert [json.loads(r.content)["limit"] for r in httpx_mock.get_requests()] == [PAGE_SIZE]


@pytest.mark.parametrize(
    "cut",
    [
        {"code": 0, "data": {"job_post_list": [], "count": 250}},
        {"code": 1, "message": "busy", "data": None},
    ],
    ids=["empty page", "refused page"],
)
def test_a_list_cut_after_a_page_is_read_again(httpx_mock, cut) -> None:
    total = PAGE_SIZE * 2 + 50
    for body in (_page(0, PAGE_SIZE, total), cut, _page(0, PAGE_SIZE, total),
                 _page(PAGE_SIZE, PAGE_SIZE, total), _page(PAGE_SIZE * 2, 50, total)):
        httpx_mock.add_response(url=API_URL, json=body)

    jobs = TikTokScraper("tiktok").fetch()

    assert len({j.ats_id for j in jobs}) == total
    offsets = [json.loads(r.content)["offset"] for r in httpx_mock.get_requests()]
    assert offsets == [0, PAGE_SIZE, 0, PAGE_SIZE, PAGE_SIZE * 2]


def test_an_empty_first_page_with_a_count_is_read_again(httpx_mock) -> None:
    httpx_mock.add_response(url=API_URL, json={"code": 0, "data": {"job_post_list": [], "count": 2}})
    httpx_mock.add_response(url=API_URL, json=_page(0, 2, 2))

    jobs = TikTokScraper("tiktok").fetch()

    assert [j.ats_id for j in jobs] == ["0", "1"]


def test_a_list_cut_twice_fails_the_run(httpx_mock) -> None:
    total = PAGE_SIZE * 2
    for _ in range(2):
        httpx_mock.add_response(url=API_URL, json=_page(0, PAGE_SIZE, total))
        httpx_mock.add_response(url=API_URL, json={"code": 0, "data": {"job_post_list": [], "count": total}})

    with pytest.raises(ScraperError, match=rf"TikTok returned an empty page before count was reached \({PAGE_SIZE}/{total}\)"):
        TikTokScraper("tiktok").fetch()


def test_a_refused_first_page_fails_without_reading_again(httpx_mock) -> None:
    httpx_mock.add_response(url=API_URL, json={"code": 400, "message": "bad request", "data": None})

    with pytest.raises(ScraperError, match="TikTok API error code 400: bad request"):
        TikTokScraper("tiktok").fetch()
