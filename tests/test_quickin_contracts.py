"""Catalogue contract tests for Quickin."""

from __future__ import annotations

import csv
import re
from pathlib import Path

from ats_scrapers.scrapers import QuickinScraper

EXPECTED_ROWS = 263


def test_quickin_catalogue_is_well_formed() -> None:
    with Path("ats-companies/quickin.csv").open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))

    assert len(rows) == EXPECTED_ROWS
    slugs = [row["slug"] for row in rows]
    assert len(set(slugs)) == len(slugs)
    order = [(row["name"].casefold(), row["slug"]) for row in rows]
    assert order == sorted(order)
    for row in rows:
        assert row["name"].strip() == row["name"] != ""
        assert re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", row["slug"])
        assert row["url"] == f"https://jobs.quickin.io/{row['slug']}"
        assert QuickinScraper(row["slug"]).slug == row["slug"]
