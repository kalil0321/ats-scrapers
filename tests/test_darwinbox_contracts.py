from __future__ import annotations

import csv
from pathlib import Path
from urllib.parse import urlsplit

from ats_scrapers.scrapers import DarwinboxScraper


def test_darwinbox_catalog_rows_name_the_board_their_url_shows() -> None:
    with Path("ats-companies/darwinbox.csv").open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))

    boards = [DarwinboxScraper(row["slug"])._resolve_board() for row in rows]
    assert len(set(boards)) == len(rows)
    for row, (tenant, tld, portal) in zip(rows, boards, strict=True):
        parts = urlsplit(row["url"])
        assert parts.hostname == f"{tenant}.darwinbox.{tld}", row
        if portal == "main":
            assert parts.path == "/ms/candidate/careers", row
        else:
            assert parts.path == f"/ms/candidatev2/{portal}/careers/allJobs", row
