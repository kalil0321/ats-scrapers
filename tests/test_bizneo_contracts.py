from __future__ import annotations

import csv
from pathlib import Path
from urllib.parse import urlsplit

from ats_scrapers.scrapers import BizneoScraper


def test_bizneo_catalog_lists_each_site_once_by_its_job_list() -> None:
    with Path("ats-companies/bizneo.csv").open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))

    assert len(rows) >= 550
    assert all(row["name"].strip() == row["name"] != "" for row in rows)
    names = [row["name"] for row in rows]
    assert names == sorted(names, key=str.casefold)
    hosts = [BizneoScraper(row["slug"]).host for row in rows]
    assert len(set(hosts)) == len(rows)
    for row, host in zip(rows, hosts, strict=True):
        assert row["slug"] == f"https://{host}"
        assert row["url"] == f"https://{host}/jobs"
        assert not {"demo", "pruebas", "prueba", "test", "staging"} & set(urlsplit(row["url"]).hostname.split("."))
