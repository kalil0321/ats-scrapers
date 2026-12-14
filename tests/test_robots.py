from __future__ import annotations

import time

import pytest

from ats_scrapers.scrapers._robots import allowed, canonical, matches, rules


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
