from __future__ import annotations

import csv
import re
from pathlib import Path
from urllib.parse import urlsplit

from ats_scrapers.scrapers.jobtoolz import site_host


def test_jobtoolz_catalog_names_each_site_once() -> None:
    with Path("ats-companies/jobtoolz.csv").open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))

    assert len(rows) >= 100
    assert len({row["slug"] for row in rows}) == len(rows)
    assert len({row["url"] for row in rows}) == len(rows)
    assert all(row["name"].strip() == row["name"] != "" for row in rows)
    names = [row["name"] for row in rows]
    assert names == sorted(names, key=str.casefold)
    for row in rows:
        # A site on its own domain goes by its host, a {tenant}.jobtoolz.com
        # site by its tenant name.
        assert re.fullmatch(r"[a-z0-9.-]+", row["slug"])
        assert not row["slug"].endswith(".jobtoolz.com")
        assert row["url"] == f"https://{site_host(row['slug'])}"
        assert urlsplit(row["url"]).path == ""
        assert not re.search(r"(^|[.-])(demo|test)([.-]|\d|$)", row["slug"])
