from __future__ import annotations

import csv
import re
from pathlib import Path


def test_recruiterflow_catalog_names_each_board_by_its_slug() -> None:
    with Path("ats-companies/recruiterflow.csv").open(newline="") as handle:
        rows = list(csv.DictReader(handle))

    assert rows
    assert len({row["slug"] for row in rows}) == len(rows)
    for row in rows:
        slug = row["slug"]
        assert row["name"].strip()
        assert re.fullmatch(r"[a-z0-9_-][a-z0-9_.-]*", slug)
        assert row["url"] == f"https://recruiterflow.com/{slug}/jobs"
