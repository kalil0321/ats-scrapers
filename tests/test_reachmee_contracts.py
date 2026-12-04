from __future__ import annotations

import csv
from pathlib import Path

from ats_scrapers.scrapers.reachmee import Board


def test_reachmee_catalog_names_each_site_by_its_job_list() -> None:
    with Path("ats-companies/reachmee.csv").open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))

    assert len(rows) >= 100
    assert len({row["slug"] for row in rows}) == len(rows)
    assert all(row["name"].strip() == row["name"] != "" for row in rows)
    names = [row["name"] for row in rows]
    assert names == sorted(names)
    for row in rows:
        assert row["url"] == row["slug"] == Board(row["slug"]).list_url
