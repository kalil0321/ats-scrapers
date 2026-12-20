from __future__ import annotations

import csv
from pathlib import Path

from ats_scrapers.scrapers.gusto import board_slug


def test_gusto_catalog_names_each_board_by_its_slug() -> None:
    with Path("ats-companies/gusto.csv").open(newline="") as handle:
        rows = list(csv.DictReader(handle))

    assert len({row["slug"] for row in rows}) == len(rows)
    assert all(row["name"].strip() for row in rows)
    for row in rows:
        slug = row["slug"]
        assert board_slug(slug) == slug
        assert row["url"] == f"https://jobs.gusto.com/boards/{slug}"
    assert len(rows) >= 300
