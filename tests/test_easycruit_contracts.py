"""Catalogue contract tests for Visma EasyCruit."""

from __future__ import annotations

import csv
import re
from pathlib import Path

from ats_scrapers.scrapers import EasyCruitScraper

EXPECTED_ROWS = 264


def test_easycruit_catalogue_is_well_formed() -> None:
    with Path("ats-companies/easycruit.csv").open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))

    assert len(rows) == EXPECTED_ROWS
    slugs = [row["slug"] for row in rows]
    assert len(set(slugs)) == len(slugs)
    order = [(row["name"].casefold(), row["slug"]) for row in rows]
    assert order == sorted(order)
    for row in rows:
        assert row["name"].strip() == row["name"] != ""
        assert re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", row["slug"])
        assert row["url"] == f"https://{row['slug']}.easycruit.com"
        assert EasyCruitScraper(row["slug"]).tenant == row["slug"]
