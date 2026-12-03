"""Seed catalogue contracts for Oracle Recruiting Cloud."""

from __future__ import annotations

import csv
import re
from pathlib import Path

import pytest

# A row's name becomes each job's company, so a careers site's own title
# ("Emerson Career Site", "Careers at Marriott", "Home Page") must not stand in
# for the employer.
_SITE_LABEL = re.compile(
    r"career\s*s?\s*(site|section|page|portal)|careersite|candidate\s*(experience|site)"
    r"|external\s*(career|site|candidate)|\bsites?\b|\bminimal\b|supplier portal"
    r"|\b(careers?|jobs?|job openings|job opportunities|vacancies|recruitment|recruiting"
    r"|hiring|talent acquisition|home ?page)\b",
    re.IGNORECASE,
)
# Its one posting names no employer.
_UNNAMED = {"BE Careers"}


def test_oracle_names_are_employers_not_site_labels() -> None:
    with Path("ats-companies/oracle.csv").open(newline="") as handle:
        rows = list(csv.DictReader(handle))

    assert rows
    assert all(row["name"].strip() for row in rows)
    assert [
        row["name"] for row in rows
        if _SITE_LABEL.search(row["name"]) and row["name"] not in _UNNAMED
    ] == []


def test_one_employer_has_one_spelling() -> None:
    with Path("ats-companies/oracle.csv").open(newline="") as handle:
        names = {row["name"] for row in csv.DictReader(handle)}

    spellings: dict[str, set[str]] = {}
    for name in names:
        spellings.setdefault(name.casefold(), set()).add(name)
    assert [sorted(group) for group in spellings.values() if len(group) > 1] == []


@pytest.mark.parametrize(
    "label",
    [
        "Tamer Group Site", "Emerson Career Site", "McLeod Careers Section",
        "Candidate Experience site (CX)", "Careers at Marriott", "Fortive Careers",
        "Global Careers", "Home Page", "Talent Acquisition", "UoE Student jobs",
        "ESM Vacancies", "Goldman Sachs Lateral Hiring", "Mycronic Job Openings",
    ],
)
def test_site_labels_are_caught(label: str) -> None:
    assert _SITE_LABEL.search(label)


@pytest.mark.parametrize(
    "name",
    ["Goldman Sachs", "Blue Cross Blue Shield of Michigan", "Children's Nebraska", "B S R & Co. LLP"],
)
def test_employer_names_pass(name: str) -> None:
    assert not _SITE_LABEL.search(name)
