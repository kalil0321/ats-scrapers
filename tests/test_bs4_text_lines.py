from __future__ import annotations

import pytest
from bs4 import BeautifulSoup

from ats_scrapers.scrapers._bs4 import text_lines


@pytest.mark.parametrize(
    ("html", "text"),
    [
        ("<p>Our values: <strong>B</strong>etter together, <b>O</b>wn it.</p>", "Our values:\nBetter together,\nOwn it."),
        ('<p><span>We help. </span>T<span style="color: red">he Specialist</span> works.</p>', "We help.\nThe Specialist\nworks."),
        ("<p>Skills:</p><p><span>A</span>bility to multitask</p>", "Skills:\nAbility to multitask"),
        ("<p>Experi<em>ence</em> required</p>", "Experience\nrequired"),
        ("<p>H<!-- note -->ello</p>", "Hello"),
    ],
)
def test_a_word_inline_tags_split_is_kept_whole(html: str, text: str) -> None:
    assert text_lines(BeautifulSoup(html, "html.parser")) == text


@pytest.mark.parametrize(
    "html",
    [
        "<p>A</p><p>bc</p>",
        "<div>A<p>bc</p></div>",
        "<p>Klasse<br>B<br>erforderlich</p>",
        "<p>A<img src='x.png'>bc</p>",
        "<p><b>B</b> etter</p>",
        "<p><b>Location</b>Dallas</p>",
        "<ul><li>Team</li><li>work</li></ul>",
        "<p><b>北</b>京</p>",
    ],
)
def test_text_across_blocks_breaks_or_spaces_stays_apart(html: str) -> None:
    soup = BeautifulSoup(html, "html.parser")
    assert text_lines(soup) == soup.get_text("\n", strip=True)


def test_the_tree_is_left_as_it_is() -> None:
    soup = BeautifulSoup("<p><b>B</b>etter</p>", "html.parser")
    text_lines(soup)
    assert str(soup) == "<p><b>B</b>etter</p>"
