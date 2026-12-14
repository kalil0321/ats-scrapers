from __future__ import annotations

import csv
from pathlib import Path

from ats_scrapers.scrapers.career_site import CareerSiteScraper


def test_career_site_catalog_lists_each_site_once_with_its_sitemap() -> None:
    with Path("ats-companies/career_site.csv").open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))

    assert rows
    assert len({row["slug"] for row in rows}) == len(rows)
    assert len({row["name"].casefold() for row in rows}) == len(rows)
    assert all(row["name"].strip() == row["name"] != "" for row in rows)
    names = [row["name"] for row in rows]
    assert names == sorted(names, key=str.casefold)
    for row in rows:
        scraper = CareerSiteScraper(row["slug"], sitemap=row["url"])
        assert scraper.prefix == row["slug"]
        assert scraper.sitemap == row["url"]
