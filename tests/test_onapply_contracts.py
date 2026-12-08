from __future__ import annotations

import csv
import re
from pathlib import Path

# The platform's own hosts are no company's site.
PLATFORM = {"www", "jobboard", "api-jobboard", "jobad", "cdn"}


def test_onapply_catalog_names_each_company_by_its_site() -> None:
    with Path("ats-companies/onapply.csv").open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))

    assert len(rows) >= 350
    assert len({row["slug"] for row in rows}) == len(rows)
    assert all(row["name"].strip() == row["name"] != "" and "  " not in row["name"] for row in rows)
    names = [row["name"] for row in rows]
    assert names == sorted(names)
    for row in rows:
        assert re.fullmatch(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?", row["slug"])
        assert row["slug"] not in PLATFORM
        assert row["url"] == f"https://{row['slug']}.onapply.de"
