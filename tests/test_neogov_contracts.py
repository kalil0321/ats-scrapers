"""Catalogue contract tests for NEOGOV / GovernmentJobs."""

from __future__ import annotations

import csv
import re
from pathlib import Path

from ats_scrapers.scrapers import NeogovScraper

EXPECTED_ROWS = 1586


def test_neogov_catalogue_is_well_formed() -> None:
    with Path("ats-companies/neogov.csv").open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))

    assert len(rows) == EXPECTED_ROWS
    slugs = [row["slug"] for row in rows]
    assert len(set(slugs)) == len(slugs)
    order = [(row["name"].casefold(), row["slug"]) for row in rows]
    assert order == sorted(order)
    for row in rows:
        assert row["name"].strip() == row["name"] != ""
        assert re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", row["slug"])
        assert row["url"] == f"https://www.governmentjobs.com/careers/{row['slug']}"
        assert NeogovScraper(row["slug"]).agency == row["slug"]
