from __future__ import annotations

import csv
from pathlib import Path

from ats_scrapers.resolve import resolve_careers_url
from ats_scrapers.scrapers.brassring import HOME_URL


def test_brassring_catalog_lists_each_site_once_by_its_search_page() -> None:
    with Path("ats-companies/brassring.csv").open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))

    assert rows
    assert len({row["slug"] for row in rows}) == len(rows)
    assert all(row["name"].strip() == row["name"] != "" for row in rows)
    names = [row["name"] for row in rows]
    assert names == sorted(names, key=str.casefold)
    for row in rows:
        partner, site = row["slug"].split("/")
        assert row["url"] == HOME_URL.format(partner=partner, site=site)
        resolved = resolve_careers_url(row["url"])
        assert resolved is not None and resolved.slug == row["slug"]
