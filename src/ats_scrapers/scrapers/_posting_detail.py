"""Read the job body from an ordinary HTTP posting, without a browser."""

from __future__ import annotations

import asyncio
import html
import json
import re
from typing import TYPE_CHECKING, Any

from ats_scrapers.models import normalize_compensation_period
from ats_scrapers.scrapers._htmltree import parse_html

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from ats_scrapers.models import Job
    from ats_scrapers.scrapers._htmltree import Node

# The type is an attribute value, so its "+" may be written as a character
# reference (``ld&#x2B;json``).
_LD_SCRIPT = re.compile(
    r"""<script\b[^>]*\stype\s*=\s*["']application/ld(?:\+|&#x2B;|&#43;|&plus;)json["'][^>]*>(.*?)</script\s*>""",
    re.IGNORECASE | re.DOTALL,
)

_CONFLICT = re.compile(
    r"\bon[ -]hold\b|\bpaused\b|maintenance|temporarily unavailable|service unavailable|"
    r"just a moment|access denied|checking your browser|verify (?:that )?you|"
    r"captcha|challenge|security check|apply (?:now|for this)|submit application|"
    r"(?:position|job) is (?:still )?open|(?:now|still) accepting applications",
    re.IGNORECASE,
)


def closure_conflict(root: Node) -> bool:
    """A hold, a block or a live application makes a closure notice inconclusive."""
    if _CONFLICT.search(root.text()):
        return True
    for node in root.walk():
        labels = {node.attrs.get("id", ""), *node.classes}
        if labels & {"description", "job-description", "job_description", "job-title", "job_title"}:
            return True
        if any("challenge" in label or "captcha" in label for label in labels):
            return True
        if node.tag == "form" or (node.tag == "h1" and node.text() != "Position Closed"):
            return True
        if node.tag == "h2" and "company-name" not in labels:
            return True
        if node.tag in {"a", "button"} and node.text().lower().startswith("apply"):
            return True
    return False


def fill_pay_units(job: Job, posting: dict[str, Any]) -> None:
    """A posting can state new pay units without giving an amount."""
    salary = posting.get("baseSalary")
    if not isinstance(salary, dict):
        return
    currency = salary.get("currency")
    if job.salary_currency is None and isinstance(currency, str) and len(currency.strip()) == 3:
        job.salary_currency = currency.strip().upper()
    amount = salary.get("value")
    if job.salary_period is None and isinstance(amount, dict):
        job.salary_period = normalize_compensation_period(amount.get("unitText"))


def job_posting(page: str) -> dict[str, Any]:
    for block in _LD_SCRIPT.finditer(page):
        # Some templates leave raw line breaks inside strings (Paradox).
        try:
            data = json.loads(block[1], strict=False)
        except ValueError:
            # Some posting templates also entity-encode the JSON quotes.
            try:
                data = json.loads(html.unescape(block[1]), strict=False)
            except ValueError:
                continue
        entries = data if isinstance(data, list) else [data]
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            kind = entry.get("@type")
            if kind == "JobPosting" or (isinstance(kind, list) and "JobPosting" in kind):
                return entry
            graph = entry.get("@graph")
            if isinstance(graph, list):
                entries.extend(graph)
    return {}


_ENCODED_TAG = re.compile(r"&lt;\s*/?\s*[A-Za-z][A-Za-z0-9:-]*(?:\s[^<>]*?)?\s*/?\s*&gt;")


def decode_encoded_tags(value: str) -> str:
    """Decode markup sent entity-encoded (``&lt;p&gt;``) so it is cleaned as
    HTML. Real markup, whose encoded tags are literal text, and plain text
    with a lone ``&lt;`` are returned as they are."""
    if "<" in value or not _ENCODED_TAG.search(value):
        return value
    return html.unescape(value)


_REFERENCE = re.compile(r"&(?:#[0-9]+;|#[xX][0-9A-Fa-f]+;|[A-Za-z][A-Za-z0-9]*;|nbsp\b)")


def decode_references(value: str) -> str:
    """Decode character references in text sent HTML-escaped. Only complete
    ones: ``html.unescape`` alone turns "Research &not applicable" into "¬"."""
    return _REFERENCE.sub(lambda match: html.unescape(match.group()), value)


def body_text(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        return ""
    value = decode_encoded_tags(value)
    if "<" in value:
        return parse_html(value).lines()
    return html.unescape(value).strip()


async def fill_missing(
    jobs: list[Job], enrich: Callable[[Job], Awaitable[None]], concurrency: int,
) -> None:
    """Use a fixed pool even when a board has tens of thousands of postings."""
    pending = (job for job in jobs if not job.description)

    async def worker() -> None:
        for job in pending:
            await enrich(job)

    workers = [asyncio.ensure_future(worker()) for _ in range(min(concurrency, len(jobs)))]
    try:
        await asyncio.gather(*workers)
    finally:
        # One failure ends the pass: no worker may go on reading through a
        # client its caller is about to close.
        for task in workers:
            task.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
