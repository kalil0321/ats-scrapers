"""Catalogue contract tests for Paycor Recruiting."""

from __future__ import annotations

import csv
import re
from pathlib import Path

from ats_scrapers.scrapers import PaycorScraper

EXPECTED_ROWS = 2079


def test_paycor_catalogue_is_well_formed() -> None:
    with Path("ats-companies/paycor.csv").open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))

    assert len(rows) == EXPECTED_ROWS
    slugs = [row["slug"] for row in rows]
    assert len(set(slugs)) == len(slugs)
    order = [(row["name"].casefold(), row["slug"]) for row in rows]
    assert order == sorted(order)
    for row in rows:
        assert row["name"].strip() == row["name"] != ""
        assert re.fullmatch(r"[A-Za-z0-9]{16,40}", row["slug"])
        assert row["url"] == f"https://recruitingbypaycor.com/career/CareerHome.action?clientId={row['slug']}"
        assert PaycorScraper(row["slug"]).client_id == row["slug"]
