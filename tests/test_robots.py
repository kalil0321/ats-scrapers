from __future__ import annotations

import time

import httpx
import pytest

from ats_scrapers.fetch import Fetcher, RetryExhaustedError
from ats_scrapers.scrapers._robots import (
    CLOSED,
    allowed,
    canonical,
    crawl_delay,
    matches,
    read_site,
    rules,
    sitemaps,
)


@pytest.mark.parametrize(("text", "expected"), [
    ("/jobs/café/", "/jobs/caf%C3%A9/"), ("/%7Ejoe", "/~joe"), ("/a%2fb", "/a%2Fb"), ("/x?q=%41", "/x?q=A"),
])
def test_compares_paths_in_one_percent_encoding(text: str, expected: str) -> None:
    assert canonical(text) == expected


@pytest.mark.parametrize(("rule", "url"), [
    ("/jobs/café/", "https://x.example.com/jobs/caf%C3%A9/123"),
    ("/jobs/caf%C3%A9/", "https://x.example.com/jobs/café/123"),
    ("/~joe/", "https://x.example.com/%7ejoe/cv"),
])
def test_a_rule_matches_its_path_however_either_is_encoded(rule: str, url: str) -> None:
    assert not allowed(rules(f"User-agent: *\nDisallow: {rule}\n", "ats-scrapers"), url)


@pytest.mark.parametrize(("pattern", "path", "expected"), [
    ("/fish", "/fish.html", True), ("/fish", "/Fish", False), ("/fish$", "/fish", True), ("/fish$", "/fish/", False),
    ("/*.php$", "/a/b.php", True), ("/*.php$", "/a.php?x=1", False), ("/*.php", "/a.php?x=1", True),
    ("/*a*b$", "/xaxb", True), ("/*a*b$", "/xbxa", False), ("/a*", "/a", True), ("*", "/anything", True),
])
def test_wildcards_match_as_rfc_9309_says(pattern: str, path: str, expected: bool) -> None:
    assert matches(pattern, path) is expected


def test_a_pattern_of_many_wildcards_is_matched_in_linear_time() -> None:
    pattern, path = "/" + "*a" * 60 + "*b$", "/" + "a" * 50_000
    started = time.monotonic()

    assert not matches(pattern, path)
    assert time.monotonic() - started < 0.5


def test_the_longest_rule_wins_and_allow_wins_a_tie() -> None:
    found = rules("User-agent: *\nDisallow: /jobs/\nAllow: /jobs/open/\nDisallow: /x\nAllow: /x\n", "ats-scrapers")

    assert allowed(found, "https://x.example.com/jobs/open/1")
    assert not allowed(found, "https://x.example.com/jobs/closed/1")
    assert allowed(found, "https://x.example.com/x")


@pytest.mark.parametrize(("text", "expected"), [
    ("User-agent: *\nAllow: /\ncrawl-delay: 5\n", 5.0),
    ("User-agent: *\nCrawl-delay: 10\nUser-agent: ats-scrapers\nCrawl-delay: 2\nDisallow: /x\n", 2.0),
    ("User-agent: ats-scrapers\nDisallow: /x\nUser-agent: *\nCrawl-delay: 10\n", None),
    ("User-agent: *\nCrawl-delay: 1\nDisallow: /a\nUser-agent: *\nCrawl-delay: 3\n", 3.0),
    ("User-agent: *\nCrawl-delay: soon\nCrawl-delay: 0\n", None),
    ("User-agent: bingbot\nCrawl-delay: 9\n", None),
    ("Crawl-delay: 9\nUser-agent: *\nDisallow: /x\n", None),
])
def test_crawl_delay_comes_from_the_groups_whose_rules_apply(text: str, expected: float | None) -> None:
    assert crawl_delay(text, "ats-scrapers") == expected


def test_sitemaps_are_listed_outside_any_group() -> None:
    text = "Sitemap: https://x.example.com/a.xml\nUser-agent: *\nDisallow: /x\nsitemap:https://x.example.com/b.xml # b\n"

    assert sitemaps(text) == ("https://x.example.com/a.xml", "https://x.example.com/b.xml")


async def test_a_site_s_robots_txt_is_read_once_with_its_rules_and_delay(httpx_mock) -> None:
    httpx_mock.add_response(
        url="https://x.example.com/robots.txt",
        text="User-agent: *\nDisallow: /search/\nCrawl-delay: 5\nSitemap: https://x.example.com/s.xml\n",
    )
    async with Fetcher(label="x") as fetch:
        site = await read_site(fetch, "https://x.example.com")

    assert site.delay == 5.0
    assert site.sitemaps == ("https://x.example.com/s.xml",)
    assert not site.allows("https://x.example.com/search/results")
    assert site.allows("https://x.example.com/job/1")


@pytest.mark.parametrize(("status", "closed"), [(404, False), (403, False), (500, True)])
async def test_a_robots_txt_that_is_not_there_allows_all_and_a_broken_one_closes(
    httpx_mock, status: int, closed: bool,
) -> None:
    httpx_mock.add_response(url="https://x.example.com/robots.txt", status_code=status, is_reusable=True)
    async with Fetcher(label="x", retries=2, retry_base_delay=0) as fetch:
        site = await read_site(fetch, "https://x.example.com")

    assert (site.rules == CLOSED) is closed
    assert site.delay is None


@pytest.mark.parametrize("raise_unanswered", [False, True])
async def test_a_robots_txt_that_never_answers_closes_the_site_or_raises(
    httpx_mock, raise_unanswered: bool,
) -> None:
    httpx_mock.add_exception(httpx.ConnectTimeout(""), url="https://x.example.com/robots.txt", is_reusable=True)
    async with Fetcher(label="x", retries=2, retry_base_delay=0) as fetch:
        if raise_unanswered:
            with pytest.raises(RetryExhaustedError, match="ConnectTimeout"):
                await read_site(fetch, "https://x.example.com", raise_unanswered=True)
        else:
            assert (await read_site(fetch, "https://x.example.com")).rules == CLOSED


async def test_a_robots_txt_answering_a_server_error_closes_the_site_even_if_unanswered_raises(httpx_mock) -> None:
    httpx_mock.add_response(url="https://x.example.com/robots.txt", status_code=503, is_reusable=True)
    async with Fetcher(label="x", retries=2, retry_base_delay=0) as fetch:
        site = await read_site(fetch, "https://x.example.com", raise_unanswered=True)

    assert site.rules == CLOSED


async def test_with_rules_off_robots_txt_only_paces(httpx_mock, monkeypatch) -> None:
    import ats_scrapers.scrapers._robots as robots

    monkeypatch.setattr(robots, "OBEY_RULES", False)
    httpx_mock.add_response(url="https://x.example.com/robots.txt", text="User-agent: *\nDisallow: /\nCrawl-delay: 5\n")
    httpx_mock.add_response(url="https://y.example.com/robots.txt", status_code=503, is_reusable=True)
    async with Fetcher(label="x", retries=2, retry_base_delay=0) as fetch:
        site = await read_site(fetch, "https://x.example.com")
        broken = await read_site(fetch, "https://y.example.com")

    assert site.delay == 5.0
    assert site.allows("https://x.example.com/job/1")
    assert allowed(CLOSED, "https://x.example.com/job/1")
    assert broken.rules == []


def test_a_crawl_delay_line_ends_the_user_agents_of_its_group() -> None:
    text = "User-agent: *\nCrawl-delay: 10\n\nUser-agent: Googlebot\nDisallow: /x\n"

    assert allowed(rules(text, "ats-scrapers"), "https://x.example.com/x")
    assert crawl_delay(text, "ats-scrapers") == 10.0
    assert crawl_delay(text, "googlebot") is None
