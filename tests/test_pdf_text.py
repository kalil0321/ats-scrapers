from __future__ import annotations

import pytest

from ats_scrapers.scrapers._pdf_text import MAX_PAGES, pdf_text
from tests._pdf import pdf

DUTIES = [
    "Night Custodian",
    "The custodian keeps the school building clean and",
    "safe for students and staff.",
    "Duties include sweeping floors, emptying trash and cleaning",
    "restrooms every day.",
    "The position reports to the head custodian.",
]


def _shifted(line: str) -> str:
    """``line`` with each letter moved three places on: the text a font
    without a character map gives."""
    return "".join(
        chr((ord(char) - base + 3) % 26 + base)
        if char.isascii() and char.isalpha() and (base := 97 if char.islower() else 65)
        else char
        for char in line
    )


def test_reads_the_text_and_joins_sentences_broken_over_lines() -> None:
    assert pdf_text(pdf(DUTIES)) == (
        "Night Custodian\n"
        "The custodian keeps the school building clean and safe for students and staff.\n"
        "Duties include sweeping floors, emptying trash and cleaning restrooms every day.\n"
        "The position reports to the head custodian."
    )


def test_keeps_the_first_header_and_drops_running_lines_and_page_numbers() -> None:
    pages = [
        ["Lincoln School District", *DUTIES[:3], "Revised 2024", "Page 1 of 3"],
        ["Lincoln School District", *DUTIES[3:5], "Revised 2024", "Page 2 of 3"],
        ["Lincoln School District", DUTIES[5], "Revised 2024", "3"],
    ]

    text = pdf_text(pdf(*pages))

    assert text is not None
    assert text.count("Lincoln School District") == 1
    assert text.count("Revised 2024") == 1
    assert "Page" not in text
    assert text.endswith("The position reports to the head custodian.")


def test_a_line_drawn_over_to_look_bold_is_read_once() -> None:
    text = pdf_text(pdf(["DEADLINE:DEADLINE:DEADLINE:", *DUTIES, "--------"]))

    assert text is not None
    assert text.startswith("DEADLINE:\nNight Custodian")
    assert text.endswith("custodian.\n----")


def test_a_character_the_font_could_not_map_is_left_out() -> None:
    text = pdf_text(pdf(["Night Custodian \ufffd Evening Shift", *DUTIES[1:]]))

    assert text is not None
    assert text.startswith("Night Custodian Evening Shift\n")


def test_a_symbol_drawn_for_every_space_gives_no_text() -> None:
    assert pdf_text(pdf([line.replace(" ", "\u25a1") for line in DUTIES])) is None


def test_joins_a_letter_spaced_heading() -> None:
    text = pdf_text(pdf(["S P R I N G   H I L L   S C H O O L S", *DUTIES]))

    assert text is not None
    assert text.startswith("SPRING HILL SCHOOLS\nNight Custodian")


def test_a_scan_gives_no_text() -> None:
    assert pdf_text(pdf([], [])) is None


@pytest.mark.parametrize(
    "data",
    [
        b"Unable to log into your application. Error code 100.",
        b"%PDF-1.4\nnot a document",
    ],
)
def test_what_is_not_a_readable_pdf_gives_no_text(data: bytes) -> None:
    assert pdf_text(data) is None


def test_a_document_longer_than_a_posting_gives_no_text() -> None:
    assert pdf_text(pdf(*[DUTIES] * (MAX_PAGES + 1))) is None


def test_a_salary_schedule_gives_no_text() -> None:
    rows = [
        f"{grade} " + " ".join(f"{40_000 + 950 * step + 1_200 * grade:,}.00" for step in range(10))
        for grade in range(1, 15)
    ]

    assert pdf_text(pdf(["Salary Schedule 2026-2027", "Grade Step", *rows])) is None


def test_letters_that_form_no_words_give_no_text() -> None:
    assert pdf_text(pdf([_shifted(line) for line in DUTIES])) is None


def test_a_printed_email_thread_gives_no_text() -> None:
    thread = [
        "From: Pat Doe <pdoe@district.example>",
        "To: Sam Roe <sroe@district.example>",
        "Cc: Lee Poe <lpoe@district.example>",
        "Subject: Re: Art Teacher",
        *DUTIES,
    ]

    assert pdf_text(pdf(thread)) is None


def test_a_memo_addressed_to_staff_is_read() -> None:
    memo = ["TO: All Employees", "FROM: Superintendent", "SUBJECT: Job Posting", *DUTIES]

    text = pdf_text(pdf(memo))

    assert text is not None
    assert text.startswith(
        "TO: All Employees\nFROM: Superintendent\nSUBJECT: Job Posting\nNight Custodian\n"
    )


def test_a_long_text_is_cut_at_a_line_end() -> None:
    text = pdf_text(pdf(DUTIES), max_chars=120)

    assert text == (
        "Night Custodian\n"
        "The custodian keeps the school building clean and safe for students and staff."
    )
