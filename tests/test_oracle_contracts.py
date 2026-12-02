"""Seed catalogue contracts for Oracle Recruiting Cloud."""

from __future__ import annotations

import csv
import re
from pathlib import Path

# A row's name becomes each job's company, so a careers site's own title
# ("Emerson Career Site") must not stand in for the employer.
_SITE_LABEL = re.compile(
    r"career\s*s?\s*(site|section|page|portal)|careersite|candidate\s*(experience|site)"
    r"|external\s*(career|site|candidate)|experience\s*site|\bminimal\b|supplier portal",
    re.IGNORECASE,
)


def test_oracle_names_are_employers_not_site_labels() -> None:
    with Path("ats-companies/oracle.csv").open(newline="") as handle:
        rows = list(csv.DictReader(handle))

    assert rows
    assert all(row["name"].strip() for row in rows)
    assert [row["name"] for row in rows if _SITE_LABEL.search(row["name"])] == []
