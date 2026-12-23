"""Catalogue contract tests for Crelate."""

from __future__ import annotations

import csv
import re
from pathlib import Path

from ats_scrapers.scrapers import CrelateScraper

EXPECTED_ROWS = 125


def test_crelate_catalogue_is_well_formed() -> None:
    with Path("ats-companies/crelate.csv").open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))

    assert len(rows) == EXPECTED_ROWS
    slugs = [row["slug"] for row in rows]
    assert len(set(slugs)) == len(slugs)
    order = [(row["name"].casefold(), row["slug"]) for row in rows]
    assert order == sorted(order)
    for row in rows:
        assert row["name"].strip() == row["name"] != ""
        assert re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", row["slug"])
        assert row["url"] == f"https://jobs.crelate.com/portal/{row['slug']}"
        assert CrelateScraper(row["slug"]).org == row["slug"]
