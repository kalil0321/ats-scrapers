from __future__ import annotations

import csv
from pathlib import Path

from ats_scrapers.resolve import resolve_careers_url
from ats_scrapers.scrapers.comeet import PAGE_URL


def test_comeet_catalog_names_each_company_once_by_its_page() -> None:
    with Path("ats-companies/comeet.csv").open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))

    assert len(rows) >= 150
    assert len({row["slug"] for row in rows}) == len(rows)
    # One company can answer under two names; its uid is listed once.
    assert len({row["slug"].split("/")[1] for row in rows}) == len(rows)
    assert all(row["name"].strip() == row["name"] != "" for row in rows)
    names = [row["name"] for row in rows]
    assert names == sorted(names, key=str.casefold)
    for row in rows:
        company, uid = row["slug"].split("/")
        assert row["url"] == PAGE_URL.format(company=company, uid=uid)
        resolved = resolve_careers_url(row["url"])
        assert resolved is not None and resolved.slug == row["slug"]
