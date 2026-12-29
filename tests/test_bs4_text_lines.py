from __future__ import annotations

import pytest
from bs4 import BeautifulSoup

from ats_scrapers.scrapers._bs4 import text_lines
from ats_scrapers.scrapers.avature import _parse_detail
from ats_scrapers.scrapers.google import _extract_full_description


@pytest.mark.parametrize(
    ("html", "text"),
    [
        ("<p>Our values: <strong>B</strong>etter together, <b>O</b>wn it.</p>", "Our values:\nBetter together,\nOwn it."),
        ('<p><span>We help. </span>T<span style="color: red">he Specialist</span> works.</p>', "We help.\nThe Specialist\nworks."),
        ("<p>Skills:</p><p><span>A</span>bility to multitask</p>", "Skills:\nAbility to multitask"),
        ("<p>Experi<em>ence</em> required</p>", "Experience\nrequired"),
        ("<p>H<!-- note -->ello</p>", "Hello"),
        ('<span style="display:inline">B</span>etter', "Better"),
    ],
)
def test_a_word_inline_tags_split_is_kept_whole(html: str, text: str) -> None:
    assert text_lines(BeautifulSoup(html, "html.parser")) == text


@pytest.mark.parametrize(
    "html",
    [
        "<p>A</p><p>bc</p>",
        "<div>A<p>bc</p></div>",
        '<span style="display:block">Salary</span><span>negotiable</span>',
        '<span>Salary</span><span style="color: red; DISPLAY: block !important">negotiable</span>',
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


def test_avature_keeps_a_description_at_the_length_cutoff() -> None:
    text = "Better together. Join our team to welcome visitors, answer phone calls and staff the reception desk."
    assert len(text) == 100
    page = f'<article class="article--details"><b>B</b>{text[1:]}</article>'
    assert _parse_detail(page).description == text


def test_google_joins_a_word_across_section_siblings() -> None:
    page = "<h3>About the job</h3><b>B</b>etter<h3>Benefits</h3>"
    assert _extract_full_description(page) == "Better"
