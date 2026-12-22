"""Catalogue contract tests for Sólides Vagas."""

from __future__ import annotations

import csv
import re
from pathlib import Path

from ats_scrapers.scrapers import SolidesScraper

EXPECTED_ROWS = 1012


def test_solides_catalogue_is_well_formed() -> None:
    with Path("ats-companies/solides.csv").open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))

    assert len(rows) == EXPECTED_ROWS
    slugs = [row["slug"] for row in rows]
    assert len(set(slugs)) == len(slugs)
    order = [(row["name"].casefold(), row["slug"]) for row in rows]
    assert order == sorted(order)
    for row in rows:
        assert row["name"].strip() == row["name"] != ""
        assert re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", row["slug"])
        assert row["url"] == f"https://{row['slug']}.vagas.solides.com.br"
        assert SolidesScraper(row["slug"]).slug == row["slug"]
