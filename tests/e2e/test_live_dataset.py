"""Live end-to-end tests for the hosted-dataset client.

Opt in with ``ATS_SCRAPERS_LIVE_E2E=1``. Each download is for a single
source. The main branch smoke check uses a small slice.
"""

from __future__ import annotations

import os

import pytest

from ats_scrapers import Client, list_ats

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        not os.getenv("ATS_SCRAPERS_LIVE_E2E"),
        reason="set ATS_SCRAPERS_LIVE_E2E=1 to hit the hosted dataset",
    ),
]


def test_live_manifest_lists_sources() -> None:
    sources = list(list_ats())
    assert "greenhouse" in sources
    assert len(sources) >= 40


def test_live_small_published_slice() -> None:
    with Client(prefer_parquet=True) as client:
        # Pick a populated source by size so the check survives catalogue changes.
        candidates = [
            (entry.size_bytes, name)
            for name, entry in client.manifest.by_ats.items()
            if entry.rows >= 100 and 0 < entry.size_bytes <= 5_000_000 and entry.parquet
        ]
        assert candidates, "No small published slice with at least 100 jobs"
        _, source = min(candidates)
        url = client.manifest.url_for_ats(source)
        assert url.startswith("https://storage.stapply.ai/jobs/v1/") and url.endswith(".parquet")
        jobs = client.load(ats=source)

    assert not jobs.empty, source
    valid = jobs["url"].str.startswith(("https://", "http://"), na=False)
    for column in ("global_id", "title"):
        valid &= jobs[column].fillna("").str.strip().ne("")
    assert valid.any(), f"No job has a usable ID, title and URL for {source}"


def test_live_slice_search_returns_jobs() -> None:
    with Client() as client:
        df = client.search(query="engineer", ats="greenhouse", limit=5)
    assert not df.empty
    row = df.iloc[0]
    assert row["title"] and str(row["url"]).startswith("http")
    assert "global_id" in df.columns
