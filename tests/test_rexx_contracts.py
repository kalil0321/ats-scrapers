from __future__ import annotations

import csv
from pathlib import Path

from ats_scrapers.scrapers.rexx import portal_host


def test_rexx_catalog_names_each_portal_by_its_host() -> None:
    with Path("ats-companies/rexx.csv").open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))

    assert len(rows) >= 571
    assert len({row["slug"] for row in rows}) == len(rows)
    assert all(row["name"].strip() == row["name"] != "" for row in rows)
    names = [row["name"] for row in rows]
    assert names == sorted(names, key=str.casefold)
    for row in rows:
        host = portal_host(row["slug"])
        assert row["slug"] == f"https://{host}"
        assert row["url"] == f"https://{host}/"
