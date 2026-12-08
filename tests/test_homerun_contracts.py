from __future__ import annotations

import csv
import re
from pathlib import Path
from urllib.parse import urlsplit

from ats_scrapers.scrapers.homerun import PLATFORM_LABELS


def test_homerun_catalog_names_each_company_once_by_its_career_site() -> None:
    with Path("ats-companies/homerun.csv").open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))

    assert len(rows) >= 150
    assert len({row["slug"] for row in rows}) == len(rows)
    assert len({urlsplit(row["url"]).hostname for row in rows}) == len(rows)
    assert all(row["name"].strip() == row["name"] != "" for row in rows)
    names = [row["name"] for row in rows]
    assert names == sorted(names, key=str.casefold)
    for row in rows:
        assert re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", row["slug"])
        assert row["slug"] not in PLATFORM_LABELS
        parts = urlsplit(row["url"])
        assert parts.scheme == "https" and parts.path == "" and parts.hostname
        assert not row["name"].casefold().startswith(("werken bij", "vacatures"))
