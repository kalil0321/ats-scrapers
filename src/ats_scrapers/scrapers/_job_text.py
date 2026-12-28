"""A job's text from its HTML, with the paragraphs, lists and headings the page shows.

The words and the spaces between them are those of the text on one line that
these scrapers gave before: ``one_line(job_text(html))`` is that text. What is
kept by a hash of the text (the fields a model read from it) is found again
that way, so only line breaks and the marks at the start or around a line may
be added here, and ``SECTIONS`` stays between texts the source keeps apart.
"""

from __future__ import annotations

import html
import re
from html.parser import HTMLParser

from ats_scrapers.scrapers._htmltree import _HIDDEN_TAGS

# Between two texts of one job. ``job_text`` never leaves two empty lines, so the texts can be told apart again.
SECTIONS = "\n\n\n"

_TOKEN = re.compile(r"<[^>]+>")
_NAME = re.compile(r"</?\s*([A-Za-z][A-Za-z0-9]*)")
_UNSEEN = re.compile(r"<(style|script)\b[^>]*>.*?</\1\s*>", re.IGNORECASE | re.DOTALL)
_HEADINGS = {f"h{level}": level for level in range(1, 7)}
# Blocks with space around them, and blocks that only start a line. Editors
# write each line of a paragraph in a ``div``.
_SPACED = frozenset({"p", "ul", "ol", "dl", "table", "blockquote", "pre", "hr", *_HEADINGS})
_LINES = frozenset({
    "address", "article", "aside", "dd", "div", "dt", "footer", "header", "li", "main", "section", "tr",
})
_BOLD = frozenset({"b", "strong"})
_LISTS = frozenset({"ul", "ol"})
_CELLS = frozenset({"td", "th"})
_DEEPEST = 3
# A line that starts with one of these goes on the line before it.
_CLOSING = frozenset(",.;:!?)")
_BULLET = re.compile(r"(?:[-*+•·▪●◦‣■➤➢►✓✔–—\uf0b7\uf0a7]|\d+[.)])(?:\s|$)")
# Not the dash that editors type before an item: a text holds both, and ``one_line`` tells them apart.
_ITEM = "* "
_ADDED = re.compile(r"^ *(?:\* |#{1,6} )", re.MULTILINE)
_BOLD_LINE = re.compile(r"^( *(?:\* )?)\*\*(.+)\*\*$", re.MULTILINE)


class _Text:
    """Lines as they are read, each with the breaks before it (1: a line, 2: a paragraph)."""

    def __init__(self, *, decode: bool) -> None:
        self.decode = decode
        self.lines: list[tuple[int, str, str, bool]] = []
        self.pieces: list[tuple[str, bool]] = []
        self.gap = 0
        self.heading = 0
        self.depth = 0
        self.bold = 0
        self.item = False
        self.in_item = False

    def close(self, gap: int) -> None:
        """Ends the line being read; the next one comes after ``gap`` breaks at least."""
        pieces, self.pieces = self.pieces, []
        read = [(html.unescape(text) if self.decode else text, bold) for text, bold in pieces]
        line = " ".join("".join(text for text, _ in read).split())
        if not line:
            self.gap = max(self.gap, gap)
            return
        if self.lines and line[0] in _CLOSING:
            before, mark, text, _ = self.lines[-1]
            self.lines[-1] = (before, mark, f"{text} {line}", False)
            self.gap = gap
            return
        indent = "  " * min(max(self.depth - 1, 0), _DEEPEST)
        if self.heading:
            mark = "#" * self.heading + " "
        elif self.item:
            mark = indent if _BULLET.match(line) else f"{indent}{_ITEM}"
        else:
            mark = f"{indent}  " if self.in_item else ""
        bold = not self.heading and "*" not in line and all(b for text, b in read if text.strip())
        self.lines.append((self.gap, mark, line, bold))
        self.item, self.gap = False, gap

    def tag(self, token: str, glue: str) -> None:
        name = match[1].lower() if (match := _NAME.match(token)) else ""
        closing = token.startswith("</")
        if name == "br":
            # A second break in a row leaves an empty line.
            empty = not any(text.strip() for text, _ in self.pieces)
            self.close(min(self.gap + 1, 2) if empty else 1)
            return
        if name in _BOLD:
            self.bold = max(self.bold + (-1 if closing else 1), 0)
        if name not in _SPACED and name not in _LINES:
            self.pieces.append((glue, bool(self.bold)))
            return
        # A list inside a list, and what an item holds, stay together.
        inside = self.in_item or (name in _LISTS and self.depth > (1 if closing else 0))
        self.close(1 if name in _LINES or inside else 2)
        if name in _HEADINGS:
            self.heading = 0 if closing else _HEADINGS[name]
        elif name in _LISTS:
            self.depth = max(self.depth + (-1 if closing else 1), 0)
            self.item, self.in_item = False, closing and self.depth > 0
        elif name == "li":
            self.item = self.in_item = not closing

    def __str__(self) -> str:
        out: list[str] = []
        for number, (gap, mark, line, bold) in enumerate(self.lines):
            if number:
                out.append("\n" * max(gap, 1))
            out.append(f"{mark}**{line}**" if bold else f"{mark}{line}")
        return "".join(out).strip()


class _Tokens(HTMLParser):
    """The tags and the text of a page as ``_htmltree`` reads them, in order; a tag starts with ``<``."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.found: list[tuple[bool, str]] = []
        self.hidden = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.hidden += tag in _HIDDEN_TAGS
        self.found.append((True, f"<{tag}>"))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.found.append((True, f"<{tag}>"))

    def handle_endtag(self, tag: str) -> None:
        if tag in _HIDDEN_TAGS:
            self.hidden = max(self.hidden - 1, 0)
        self.found.append((True, f"</{tag}>"))

    def handle_data(self, data: str) -> None:
        if not self.hidden:
            self.found.append((False, data))


def _tokens(markup: str) -> list[tuple[bool, str]]:
    """The tags of ``markup``, marked, and the text between them."""
    markup = _UNSEEN.sub(" ", markup)
    found, at = [], 0
    for token in _TOKEN.finditer(markup):
        found += [(False, markup[at:token.start()]), (True, token[0])]
        at = token.end()
    return [*found, (False, markup[at:])]


def job_text(markup: str, *, decode: bool = True, parsed: bool = False) -> str:
    """The text of ``markup``: a blank line between paragraphs, ``* `` before
    an item, ``#`` before a heading and ``**`` around a line all in bold.

    ``decode`` is off for text whose character references are read already.
    ``parsed`` reads the markup as ``_htmltree.parse_html`` does, for the
    scrapers that read it so: a ``<`` that opens no tag is text, and a tag
    within a line parts no words but those of two table cells. Otherwise
    whatever stands between ``<`` and ``>`` is a tag, and a space."""
    if parsed:
        reader = _Tokens()
        reader.feed(markup)
        reader.close()
        tokens = reader.found
    else:
        tokens = _tokens(markup)
    text = _Text(decode=decode and not parsed)
    # Line breaks count only where no tag makes any, as in plain text.
    names = {match[1].lower() for is_tag, token in tokens if is_tag and (match := _NAME.match(token))}
    plain = not names & (_SPACED | _LINES | {"br"})
    for is_tag, token in tokens:
        if is_tag:
            text.tag(token, "" if parsed and token.strip("</>") not in _CELLS else " ")
            continue
        for number, line in enumerate(re.split(r"\r\n?|\n", token) if plain else [token]):
            if number:
                text.tag("<br>", "")
            text.pieces.append((line, bool(text.bold)))
    text.close(0)
    return str(text)


def one_line(text: str) -> str:
    """``text`` of :func:`job_text` without what it adds to the words.

    A ``* `` or ``# `` the employer typed at the start of a line goes too: the
    text then differs from the former one, and is read again."""
    return " ".join(_ADDED.sub("", _BOLD_LINE.sub(r"\1\2", text)).split())
