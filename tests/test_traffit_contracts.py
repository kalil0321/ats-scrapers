"""Catalogue contract tests for Traffit."""

from __future__ import annotations

import csv
import re
from pathlib import Path

from ats_scrapers.scrapers import TraffitScraper

EXPECTED_ROWS = 195


def test_traffit_catalogue_is_well_formed() -> None:
    with Path("ats-companies/traffit.csv").open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))

    assert len(rows) == EXPECTED_ROWS
    slugs = [row["slug"] for row in rows]
    assert len(set(slugs)) == len(slugs)
    order = [(row["name"].casefold(), row["slug"]) for row in rows]
    assert order == sorted(order)
    for row in rows:
        assert row["name"].strip() == row["name"] != ""
        assert re.fullmatch(r"[a-z0-9][a-z0-9-]*", row["slug"])
        assert row["url"] == f"https://{row['slug']}.traffit.com"
        assert TraffitScraper(row["slug"]).company_slug == row["slug"]
