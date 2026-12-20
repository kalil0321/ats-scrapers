from __future__ import annotations

import csv
from pathlib import Path
from uuid import UUID


def test_hiretrue_catalog_names_each_board_by_its_uuid() -> None:
    with Path("ats-companies/hiretrue.csv").open(newline="") as handle:
        rows = list(csv.DictReader(handle))

    assert rows
    assert len({row["slug"] for row in rows}) == len(rows)
    for row in rows:
        assert row["name"].strip()
        slug = row["slug"]
        assert slug == str(UUID(slug))
        assert row["url"] == f"https://hiretrue-prod.com/hiretrue/ce3/job-board/{slug}"
