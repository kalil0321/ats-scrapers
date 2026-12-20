from __future__ import annotations

import csv
import re
from pathlib import Path


def test_applicantstack_catalog_names_each_board_by_its_label() -> None:
    with Path("ats-companies/applicantstack.csv").open(newline="") as handle:
        rows = list(csv.DictReader(handle))

    assert len(rows) >= 60
    assert len({row["slug"] for row in rows}) == len(rows)
    assert all(row["name"].strip() for row in rows)
    for row in rows:
        slug = row["slug"]
        assert re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", slug)
        assert row["url"] == f"https://{slug}.applicantstack.com/x/openings"
