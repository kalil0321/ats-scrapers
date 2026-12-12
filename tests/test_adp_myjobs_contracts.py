from __future__ import annotations

import csv
import re
from pathlib import Path

from ats_scrapers.scrapers.adp_myjobs import site_domain, site_url


def test_adp_myjobs_catalog_names_each_site_once() -> None:
    with Path("ats-companies/adp_myjobs.csv").open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))

    assert len(rows) >= 50
    assert len({row["slug"] for row in rows}) == len(rows)
    assert all(row["name"].strip() == row["name"] != "" for row in rows)
    names = [row["name"] for row in rows]
    assert names == sorted(names, key=str.casefold)
    for row in rows:
        assert site_domain(row["slug"]) == row["slug"]
        assert row["url"] == site_url(row["slug"])
        # Sites named only for the career page ("External Career Site") or
        # ADP sandboxes ("Test", "Demo", "UAT") are not employer names.
        assert not re.search(r"\b(career|careers|external|test|demo|uat)\b", row["name"], re.IGNORECASE)
