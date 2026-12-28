"""Paragraphs, lists and headings kept by ``job_text``, and the line ``one_line`` gives back."""

from __future__ import annotations

import html
import re

import pytest

from ats_scrapers.scrapers._job_text import job_text, one_line


@pytest.mark.parametrize(("markup", "text"), [
    ("<p>One.</p><p>Two.</p>", "One.\n\nTwo."),
    ("<div>One.</div><div>Two.</div>", "One.\nTwo."),
    ("One.<br>Two.", "One.\nTwo."),
    ("One.<br/><br/><br/>Two.", "One.\n\nTwo."),
    ("<h2>Tasks</h2><p>Cook.</p>", "## Tasks\n\nCook."),
    ("<p><strong>Tasks</strong></p><p>Cook.</p>", "**Tasks**\n\nCook."),
    ("<p>You <strong>cook</strong> daily.</p>", "You cook daily."),
    ("<h3><b>Tasks</b></h3>", "### Tasks"),
    ("<p>Tasks</p><ul><li>Cook</li><li><p>Clean</p></li></ul><p>Apply.</p>", "Tasks\n\n* Cook\n* Clean\n\nApply."),
    ("<ul><li>Cook<ul><li>Soups</li></ul></li><li>Clean</li></ul>", "* Cook\n  * Soups\n* Clean"),
    ("<ul><li>• Cook</li><li>- Clean</li></ul>", "• Cook\n- Clean"),
    ("<ul><li></li><li>Cook</li></ul>", "* Cook"),
    ("<p>Cook &amp; clean&nbsp;daily</p>", "Cook & clean daily"),
    ("<p>One\n  line</p>", "One line"),
    ("One.\nTwo.\r\n\r\nThree.", "One.\nTwo.\n\nThree."),
    ("<style>p { color: red }</style><p>One.</p><script>x()</script>", "One."),
    ("<p>One</p>, two", "One , two"),
    ("", ""),
    ("<p> </p>", ""),
])
def test_structure(markup: str, text: str) -> None:
    assert job_text(markup) == text


def test_character_references_already_read_are_left() -> None:
    assert job_text("<p>Write &amp;lt; as text</p>", decode=False) == "Write &amp;lt; as text"


def test_a_tag_in_a_word_can_leave_no_space() -> None:
    assert job_text("<p>W<b>ord</b></p>", inline="") == "Word"
    assert job_text("<p>W<b>ord</b></p>") == "W ord"


@pytest.mark.parametrize("markup", [
    "<h2>Tasks</h2><p>Cook.</p><ul><li>Soups<ul><li>Hot</li></ul></li><li><b>Salads</b></li></ul>",
    "<p><b>Pay: 10 * 2</b></p><p>- one<br>- two</p>",
    "<div>One<div>two</div></div>, three",
    "<ol><li>1. One</li><li>Two</li></ol><hr>End",
    "One\n\n  two\nthree",
])
def test_one_line_gives_the_text_without_the_marks(markup: str) -> None:
    flat = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", markup)).split())
    assert one_line(job_text(markup)) == flat
