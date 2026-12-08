from __future__ import annotations

import csv
from pathlib import Path

from ats_scrapers.scrapers.bite import site_host


def test_bite_catalog_lists_each_site_once_by_its_address() -> None:
    with Path("ats-companies/bite.csv").open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))

    assert len(rows) >= 100
    assert len({row["slug"] for row in rows}) == len(rows)
    assert len({row["name"].casefold() for row in rows}) == len(rows)
    assert all(row["name"].strip() == row["name"] != "" for row in rows)
    names = [row["name"] for row in rows]
    assert names == sorted(names, key=str.casefold)
    for row in rows:
        assert row["slug"] == row["url"] == f"https://{site_host(row['slug'])}"
