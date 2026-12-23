"""Catalogue contract tests for JobScore."""

from __future__ import annotations

import csv
import re
from pathlib import Path

from ats_scrapers.scrapers import JobScoreScraper

EXPECTED_ROWS = 238


def test_jobscore_catalogue_is_well_formed() -> None:
    with Path("ats-companies/jobscore.csv").open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))

    assert len(rows) == EXPECTED_ROWS
    slugs = [row["slug"] for row in rows]
    assert len(set(slugs)) == len(slugs)
    order = [(row["name"].casefold(), row["slug"]) for row in rows]
    assert order == sorted(order)
    for row in rows:
        assert row["name"].strip() == row["name"] != ""
        assert re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", row["slug"])
        assert row["url"] == f"https://careers.jobscore.com/careers/{row['slug']}"
        assert JobScoreScraper(row["slug"]).slug == row["slug"]
