"""robots.txt rules as RFC 9309 reads them.

``urllib.robotparser`` takes the first rule that matches and knows no
wildcards; RFC 9309 takes the longest match, ``*`` matching any run of
characters and a final ``$`` the end of the path. Rules and paths are
compared in one percent-encoding: characters outside ASCII encoded, encoded
unreserved characters decoded.
"""

from __future__ import annotations

import re
from urllib.parse import quote, urlsplit

Rule = tuple[bool, int, str]  # (allow, length of the pattern, pattern)

# Every rule of a site that answers robots.txt with a server error.
CLOSED: list[Rule] = [(False, 1, "/")]

_ENCODED = re.compile(r"%([0-9A-Fa-f]{2})")
_UNRESERVED = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")


def rules(text: str, token: str) -> list[Rule]:
    """The rules of the groups naming ``token`` (a product token such as
    ``ats-scrapers``), else of the ``*`` groups."""
    groups: list[tuple[set[str], list[Rule]]] = []
    agents: set[str] | None = None
    for line in text.splitlines():
        field, _, value = line.split("#", 1)[0].partition(":")
        field, value = field.strip().lower(), value.strip()
        if field == "user-agent":
            if agents is None:
                agents = set()
                groups.append((agents, []))
            agents.add(value.lower())
        elif field in ("allow", "disallow"):
            # An empty Disallow allows everything: no rule.
            if groups and value:
                pattern = canonical(value)
                groups[-1][1].append((field == "allow", len(pattern), pattern))
            agents = None
    token = token.lower()
    mine = [group for names, group in groups if token in names]
    chosen = mine or [group for names, group in groups if "*" in names]
    return [rule for group in chosen for rule in group]


def allowed(found: list[Rule], url: str) -> bool:
    """The longest matching rule decides, Allow winning a tie; no match allows."""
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
