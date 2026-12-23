"""Catalogue contract tests for Kallidus Recruit."""

from __future__ import annotations

import csv
import re
from pathlib import Path

from ats_scrapers.scrapers import KallidusScraper

EXPECTED_ROWS = 20


def test_kallidus_catalogue_is_well_formed() -> None:
    with Path("ats-companies/kallidus.csv").open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))

    assert len(rows) == EXPECTED_ROWS
    slugs = [row["slug"] for row in rows]
    assert len(set(slugs)) == len(slugs)
    order = [(row["name"].casefold(), row["slug"]) for row in rows]
    assert order == sorted(order)
    for row in rows:
        assert row["name"].strip() == row["name"] != ""
        assert re.fullmatch(r"[a-z0-9][a-z0-9-]{1,62}", row["slug"])
        assert row["url"] == f"https://{row['slug']}.kallidusrecruit.com"
        assert KallidusScraper(row["slug"]).tenant == row["slug"]
