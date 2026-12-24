"""robots.txt rules as RFC 9309 reads them.

``urllib.robotparser`` takes the first rule that matches and knows no
wildcards; RFC 9309 takes the longest match, ``*`` matching any run of
characters and a final ``$`` the end of the path. Rules and paths are
compared in one percent-encoding: characters outside ASCII encoded, encoded
unreserved characters decoded.

``Crawl-delay`` is outside RFC 9309, but sites set it: :func:`crawl_delay`
reads it from the same groups as the rules, and :func:`read_site` reads a
site's robots.txt once for a run.

A caller that reads robots.txt only for its ``Crawl-delay`` sets
:data:`OBEY_RULES` to ``False``: no rule, and no unreadable robots.txt, then
closes a page.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from urllib.parse import quote, urlsplit

import httpx

from ats_scrapers.fetch import RetryExhaustedError

if TYPE_CHECKING:
    from ats_scrapers.fetch import Fetcher

Rule = tuple[bool, int, str]  # (allow, length of the pattern, pattern)

# The product token of the library's User-Agent.
TOKEN = "ats-scrapers"
# Every rule of a site that answers robots.txt with a server error.
CLOSED: list[Rule] = [(False, 1, "/")]
# Whether the rules close pages. Off, robots.txt only paces the requests.
OBEY_RULES = True
# Answers to a robots.txt request returned as they are: 429 and server errors
# are tried again first.
_ANSWERS = frozenset(range(300, 500)) - {429}

_ENCODED = re.compile(r"%([0-9A-Fa-f]{2})")
_UNRESERVED = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")


@dataclass
class _Group:
    agents: set[str]
    rules: list[Rule] = field(default_factory=list)
    delays: list[float] = field(default_factory=list)


@dataclass(frozen=True)
class SiteRobots:
    """A site's robots.txt as read for a run."""

    rules: list[Rule]
    # Seconds asked between two requests, None when the site asks for none.
    delay: float | None = None
    sitemaps: tuple[str, ...] = ()

    def allows(self, url: str) -> bool:
        return allowed(self.rules, url)


def rules(text: str, token: str) -> list[Rule]:
    """The rules of the groups naming ``token`` (a product token such as
    ``ats-scrapers``), else of the ``*`` groups."""
    return [rule for group in _chosen(text, token) for rule in group.rules]


def crawl_delay(text: str, token: str, *, leading_delay: bool = False) -> float | None:
    """The longest ``Crawl-delay`` of the groups :func:`rules` reads, in
    seconds; None without one."""
    groups = _chosen(text, token, leading_delay=leading_delay)
    delays = [delay for group in groups for delay in group.delays]
    return max(delays) if delays and max(delays) > 0 else None


def sitemaps(text: str) -> tuple[str, ...]:
    """The ``Sitemap`` URLs, which belong to no group."""
    found = []
    for line in text.splitlines():
        name, _, value = line.split("#", 1)[0].partition(":")
        if name.strip().lower() == "sitemap" and value.strip():
            found.append(value.strip())
    return tuple(found)


async def read_site(
    fetch: Fetcher, origin: str, token: str = TOKEN, *, raise_unanswered: bool = False,
    leading_delay: bool = False,
) -> SiteRobots:
    """``origin``'s robots.txt, redirects followed. A 4xx answer allows
    everything; a server error, or no answer, closes the site.

    With ``raise_unanswered``, a request that got no answer at all raises its
    network error instead, so a site that is down fails its read as down.
    With ``leading_delay``, a crawl delay before the first user-agent belongs
    to the wildcard group.
    """
    try:
        response = await fetch.request("GET", f"{origin}/robots.txt", handled=_ANSWERS)
    except RetryExhaustedError as exc:
        if raise_unanswered and isinstance(exc.__cause__, httpx.TransportError):
            raise
        return SiteRobots(CLOSED if OBEY_RULES else [])
    if 200 <= response.status_code < 300:
        text = response.text
        delay = crawl_delay(text, token, leading_delay=leading_delay)
        return SiteRobots(rules(text, token), delay, sitemaps(text))
    if 400 <= response.status_code < 500 or not OBEY_RULES:
        return SiteRobots([])
    return SiteRobots(CLOSED)


def _chosen(text: str, token: str, *, leading_delay: bool = False) -> list[_Group]:
    groups = [_Group({"*"})] if leading_delay else []
    agents: set[str] | None = None
    for line in text.splitlines():
        name, _, value = line.split("#", 1)[0].partition(":")
        name, value = name.strip().lower(), value.strip()
        if name == "user-agent":
            if agents is None:
                agents = set()
                groups.append(_Group(agents))
            agents.add(value.lower())
        elif name in ("allow", "disallow"):
            # An empty Disallow allows everything: no rule.
            if groups and value:
                pattern = canonical(value)
                groups[-1].rules.append((name == "allow", len(pattern), pattern))
            agents = None
        elif name == "crawl-delay" and groups:
            # A member of the group, like a rule: a user-agent line after it
            # starts the next group.
            agents = None
            try:
                delay = float(value)
            except ValueError:
                continue
            if math.isfinite(delay):
                groups[-1].delays.append(delay)
    token = token.lower()
    mine = [group for group in groups if token in group.agents]
    return mine or [group for group in groups if "*" in group.agents]


def allowed(found: list[Rule], url: str) -> bool:
    """The longest matching rule decides, Allow winning a tie; no match allows.
    Everything is allowed while :data:`OBEY_RULES` is off."""
    if not OBEY_RULES:
        return True
    parts = urlsplit(url)
    path = canonical((parts.path or "/") + (f"?{parts.query}" if parts.query else ""))
    best: tuple[int, bool] | None = None
    for allow, length, pattern in found:
        if (best is None or (length, allow) > best) and matches(pattern, path):
            best = (length, allow)
    return best is None or best[1]


def canonical(text: str) -> str:
    """``text`` with non-ASCII characters percent-encoded and encoded
    unreserved characters decoded, as RFC 9309 compares them."""

    def decode(match: re.Match[str]) -> str:
        char = chr(int(match.group(1), 16))
        return char if char in _UNRESERVED else f"%{match.group(1).upper()}"

    return "".join(char if char.isascii() else quote(char, safe="") for char in _ENCODED.sub(decode, text))


def matches(pattern: str, path: str) -> bool:
    """Whether ``pattern`` matches the start of ``path``, ``*`` matching any
    run of characters and a final ``$`` the end. Each piece between the stars
    is found once, left to right, so no pattern takes more than linear time."""
    anchored = pattern.endswith("$")
    pieces = (pattern[:-1] if anchored else pattern).split("*")
    if not path.startswith(pieces[0]):
        return False
    if len(pieces) == 1:
        return not anchored or len(path) == len(pieces[0])
    at = len(pieces[0])
    for piece in pieces[1:-1]:
        found = path.find(piece, at)
        if found < 0:
            return False
        at = found + len(piece)
    last = pieces[-1]
    if anchored:
        return len(path) - len(last) >= at and path.endswith(last)
    return path.find(last, at) >= 0
