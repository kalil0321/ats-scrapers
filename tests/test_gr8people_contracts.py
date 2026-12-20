from __future__ import annotations

import csv
import re
from pathlib import Path

from ats_scrapers.scrapers.gr8people import site_host


def test_gr8people_catalog_lists_each_site_once_by_its_address() -> None:
    with Path("ats-companies/gr8people.csv").open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))

    assert len(rows) >= 15
    assert len({row["slug"] for row in rows}) == len(rows)
    assert all(row["name"].strip() == row["name"] != "" for row in rows)
    for row in rows:
        assert row["slug"] == row["url"] == f"https://{site_host(row['slug'])}"
        assert re.fullmatch(r"https://[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.(?:gr8people|workgr8)\.com", row["slug"])
