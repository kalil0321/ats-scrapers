"""beautifulsoup4 is an optional extra (``ats-scrapers[scrapers]``).

Scraper modules are all imported by ``ats_scrapers.scrapers``, so none of
them may import ``bs4`` at module level: the package would then fail to
import without the extra. They parse through :func:`bs4_soup` instead.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from ats_scrapers.exceptions import ScraperError

if TYPE_CHECKING:
    from collections.abc import Iterable

    from bs4 import BeautifulSoup
    from bs4.element import NavigableString, PageElement, Tag


def bs4_soup(html: str, *, scraper: str) -> BeautifulSoup:
    """``BeautifulSoup(html, "html.parser")``, or a ``ScraperError`` naming
    the missing extra when beautifulsoup4 is not installed."""
    try:
        from bs4 import BeautifulSoup
    except ImportError as exc:
        raise ScraperError(
            f"{scraper} scraper requires beautifulsoup4; "
            "install `ats-scrapers[scrapers]`"
        ) from exc
    return BeautifulSoup(html, "html.parser")


# Tags a browser renders within a line: a word split across them shows as one word.
_INLINE = frozenset({
    "a", "abbr", "b", "bdi", "bdo", "big", "cite", "code", "data", "del", "dfn", "em", "font", "i", "ins", "kbd",
    "mark", "nobr", "q", "s", "samp", "small", "span", "strike", "strong", "sub", "sup", "time", "tt", "u", "var",
})
_DISPLAY_BLOCK = re.compile(r"(?:^|;)\s*display\s*:\s*block\b", re.I)


def _is_inline(tag: Tag) -> bool:
    return tag.name in _INLINE and not _DISPLAY_BLOCK.search(str(tag.get("style", "")))


def text_lines(node: Tag) -> str:
    """``node.get_text("\\n", strip=True)``, with a word that inline tags split
    kept whole: ``<strong>B</strong>etter`` is ``Better``, not ``B`` and
    ``etter`` on two lines."""
    return join_text_lines(node.strings)


def join_text_lines(strings: Iterable[NavigableString]) -> str:
    """Join consecutive text nodes in document order, including across siblings."""
    lines: list[str] = []
    previous: PageElement | None = None
    for string in strings:
        if previous is not None and lines and lines[-1][-1:].isalpha() and string[:1].islower() and _inline_between(previous, string):
            lines[-1] += string
        else:
            lines.append(string)
        previous = string
    return "\n".join(part for line in lines if (part := line.strip()))


def _inline_between(first: PageElement, second: PageElement) -> bool:
    """Whether only inline tags open or close between two strings, in document order."""
    from bs4 import Tag

    around_second = {id(parent) for parent in second.parents}
    for parent in first.parents:
        if id(parent) in around_second:
            break
        if not _is_inline(parent):
            return False
    for element in first.next_elements:
        if element is second:
            return True
        if isinstance(element, Tag) and not _is_inline(element):
            return False
    return False
