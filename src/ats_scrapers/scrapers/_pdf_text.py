"""Readable text of a PDF document, for postings whose text is an attachment.

pypdf is an optional extra (``ats-scrapers[scrapers]``), imported when a PDF
is read. A document gives no text when it has no text layer (a scan), cannot
be parsed, or reads as something other than prose: a font without a usable
character map gives letters that form no words, and a salary schedule gives
a grid of numbers. Wrong text is worse than none, so the checks lean towards
none.
"""

from __future__ import annotations

import io
import math
import re
import unicodedata
from collections import Counter

from ats_scrapers.exceptions import ScraperError

# A posting's document runs to a few pages; a longer one is a handbook, a
# guide or a contract.
MAX_PDF_BYTES = 15_000_000
MAX_PAGES = 12

_SPACES = re.compile(r"[ \t\f\v\u00a0\u2000-\u200b\u202f\u205f\u3000]+")
_PAGE_NUMBER = re.compile(r"(?:page\s*)?\d{1,3}(?:\s*(?:of|/)\s*\d{1,3})?", re.IGNORECASE)
# ``S P R I N G   H I L L``: letters one space apart, words further apart.
_LETTER_SPACED = re.compile(r"[^\W\d_](?: [^\W\d_]){3,}(?: {2,}[^\W\d_](?: [^\W\d_])*)*")
# ``DEADLINE:DEADLINE:``: a line drawn two or three times over, to look bold.
_DRAWN_OVER = re.compile(r"(.{4,}?)\1{1,2}")
_DRAWN_OVER_MAX_CHARS = 200
_SENTENCE_END = re.compile(r"[.:;!?]$")
# ``a) ...`` or ``b. ...`` starts a list item, not a sentence's next line.
_LETTERED_ITEM = re.compile(r"[a-z][.)]\s")
_WORD = re.compile(r"[^\W\d_]+")
# ``From: Name <name@example.org>``: a header of a printed e-mail.
_EMAIL_HEADER = re.compile(r"^(?:from|to|cc):\s.*\S@\S", re.IGNORECASE | re.MULTILINE)
_VOWELS = frozenset("aeiouyàáâãäåèéêëìíîïòóôõöùúûüýÿ")
# Words common in any English, Spanish or French prose; a text that has
# almost none of them is not prose.
_COMMON_WORDS = frozenset({
    "a", "all", "an", "and", "are", "as", "at", "be", "by", "for", "from", "in",
    "is", "of", "on", "or", "the", "to", "will", "with",
    "con", "de", "del", "el", "en", "la", "las", "los", "para", "por", "que", "un",
    "una", "y",
    "au", "des", "du", "et", "le", "les", "pour", "une",
})
_LIGATURES = {chr(code): unicodedata.normalize("NFKC", chr(code)) for code in range(0xFB00, 0xFB07)}


def pdf_text(data: bytes, *, max_chars: int = 25_000) -> str | None:
    """The readable text of the PDF ``data``, at most ``max_chars`` long, or
    ``None`` when it gives none. Raises :class:`ScraperError` when pypdf is
    not installed."""
    if len(data) > MAX_PDF_BYTES or b"%PDF-" not in data[:1024]:
        return None
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise ScraperError(
            "reading PDF attachments requires pypdf; install `ats-scrapers[scrapers]`"
        ) from exc
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            # Most encrypted postings only restrict editing: the user
            # password is empty.
            reader.decrypt("")
        if len(reader.pages) > MAX_PAGES:
            return None
        pages = [page.extract_text() or "" for page in reader.pages]
    except Exception:  # pypdf raises many types on a malformed file
        return None
    raw = "\n".join(pages)
    if _unreadable_characters(raw):
        return None
    text = _join_lines(_drop_running_lines([_page_lines(page) for page in pages]))
    if not _reads_as_prose(text):
        return None
    if len(text) > max_chars:
        cut = text.rfind("\n", 0, max_chars + 1)
        text = text[: cut if cut > max_chars // 2 else max_chars].rstrip()
    return text


def _unreadable_characters(text: str) -> bool:
    """Whether more than 1% of the visible characters sit in words with
    private-use, unassigned or control characters, or a symbol between two
    letters where a space belongs: the font maps no real characters. Such a
    character standing alone is a symbol font's bullet."""
    visible = sum(not char.isspace() for char in text)
    odd = sum(
        len(word)
        for word in text.split()
        if len(word) > 1 and any(_odd(word, index) for index in range(len(word)))
    )
    return odd > visible / 100


def _odd(word: str, index: int) -> bool:
    char = word[index]
    category = unicodedata.category(char)
    if category in ("Co", "Cn", "Cc", "Cs") or char == "\ufffd":
        return True
    return (
        category == "So"
        and 0 < index < len(word) - 1
        and word[index - 1].isalpha()
        and word[index + 1].isalpha()
    )


def _page_lines(page: str) -> list[str]:
    lines: list[str] = []
    for line in page.splitlines():
        line = "".join(_clean_char(char) for char in line)
        if _LETTER_SPACED.fullmatch(line.strip()):
            line = " ".join(word.replace(" ", "") for word in re.split(r" {2,}", line.strip()))
        line = _SPACES.sub(" ", line).strip()
        if _PAGE_NUMBER.fullmatch(line):
            continue
        if len(line) <= _DRAWN_OVER_MAX_CHARS and (drawn := _DRAWN_OVER.fullmatch(line)):
            line = drawn.group(1)
        lines.append(line)
    return lines


def _clean_char(char: str) -> str:
    if char in _LIGATURES:
        return _LIGATURES[char]
    category = unicodedata.category(char)
    if category == "Co":
        # Symbol fonts draw bullets with private-use characters.
        return "•"
    if category in ("Cc", "Cf", "Cn", "Cs") or char == "\ufffd":
        return " "
    return char


def _drop_running_lines(pages: list[list[str]]) -> list[str]:
    """The lines of every page, without the headers and footers repeated at
    the top or bottom of most pages (the first page keeps its own)."""
    if len(pages) < 2:
        return [line for page in pages for line in page]

    def edges(page: list[str]) -> list[int]:
        filled = [index for index, line in enumerate(page) if line]
        return filled[:3] + filled[-3:]

    def key(line: str) -> str:
        return re.sub(r"\d+", "#", line.casefold())

    seen: Counter[str] = Counter()
    for page in pages:
        seen.update({key(page[index]) for index in edges(page)})
    needed = max(2, math.ceil(0.6 * len(pages)))
    running = {line for line, count in seen.items() if count >= needed}
    kept = list(pages[0])
    for page in pages[1:]:
        dropped = {index for index in edges(page) if key(page[index]) in running}
        kept.extend(line for index, line in enumerate(page) if index not in dropped)
    return kept


def _join_lines(lines: list[str]) -> str:
    """One text, with a sentence that runs on to the next line joined again
    and at most one blank line in a row."""
    out: list[str] = []
    for line in lines:
        previous = out[-1] if out else ""
        if (
            line
            and previous
            and line[0].islower()
            and not _LETTERED_ITEM.match(line)
            and not _SENTENCE_END.search(previous)
        ):
            out[-1] = previous + line if previous.endswith("-") else f"{previous} {line}"
        elif line or (out and out[-1]):
            out.append(line)
    return "\n".join(out).strip()


def _reads_as_prose(text: str) -> bool:
    visible = [char for char in text if not char.isspace()]
    letters = sum(char.isalpha() for char in visible)
    digits = sum(char.isdigit() for char in visible)
    words = _WORD.findall(text)
    if len(text) < 100 or len(words) < 20 or letters < len(visible) / 2:
        return False
    # A table of figures, such as a salary schedule.
    if digits > (letters + digits) * 0.3:
        return False
    longer = [word.casefold() for word in words if len(word) >= 3]
    no_vowel = sum(not (_VOWELS & set(word)) for word in longer)
    if longer and no_vowel > len(longer) / 4:
        return False
    if sum(len(word) == 1 for word in words) > len(words) * 0.3:
        return False
    if sum(word.casefold() in _COMMON_WORDS for word in words) < len(words) * 0.03:
        return False
    # A printed e-mail thread: a message, not a posting.
    return len(_EMAIL_HEADER.findall(text)) < 3
