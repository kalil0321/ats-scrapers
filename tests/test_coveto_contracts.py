from __future__ import annotations

import csv
import re
from pathlib import Path


def test_coveto_catalog_names_each_portal_by_its_job_list() -> None:
    with Path("ats-companies/coveto.csv").open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))

    assert len(rows) >= 50
    assert len({row["slug"] for row in rows}) == len(rows)
    assert all(row["name"].strip() == row["name"] != "" for row in rows)
    names = [row["name"] for row in rows]
    assert names == sorted(names)
    for row in rows:
        assert re.fullmatch(r"k\d{3,7}", row["slug"])
        assert row["url"] == f"https://{row['slug']}.coveto.de/public/jobs/"
