"""The employer's website as a board links it."""

from __future__ import annotations

import json

import pytest

from ats_scrapers.scrapers._company_website import (
    company_website,
    jsonld_organization_url,
    organization_link,
)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("https://linear.app/", "https://linear.app/"),
        ("http://www.mcaconnect.com", "http://www.mcaconnect.com/"),
        # The board's value is kept as given, careers path included.
        ("https://mubi.com/jobs", "https://mubi.com/jobs"),
        ("https://www.careers.peraton.com/", "https://www.careers.peraton.com/"),
        ("www.ringpower.com", "https://www.ringpower.com/"),
        ("//acme.com", "https://acme.com/"),
        ("  https://acme.com/about?lang=en  ", "https://acme.com/about?lang=en"),
        ("https://www.24hassistance.com/#/", "https://www.24hassistance.com/"),
        ("HTTPS://Acme.COM", "https://acme.com/"),
    ],
)
def test_a_website_is_kept(value: str, expected: str) -> None:
    assert str(company_website(value)) == expected


@pytest.mark.parametrize(
    "value",
    [
        None,
        42,
        "",
        "   ",
        "not a url",
        "localhost",
        "http://10.0.0.1/",
        "http://[::1]/",
        "http://127.1/",
        "http://10.0.0.1.:8080/",
        "https://portal.acme.internal/",
        "http://printer.local/",
        "http://app.localhost/",
        "ftp://acme.com/",
        "mailto:jobs@acme.com",
        "javascript:void(0)",
        "https://https://acme.com",
        # An ATS, its hosted career sites, job boards, profiles and shorteners.
        "https://recruiter.careerstructure.com/profile/demo",
        "https://recruiter.cwjobs.co.uk/profile/demo",
        "https://recruiter.jobsite.co.uk/profile/demo",
        "https://recruiter.retailchoice.com/profile/demo",
        "https://cadent.icims.com",
        "https://jobs.ashbyhq.com/acme",
        "https://boards.greenhouse.io/acme",
        "https://acme.breezy.hr/",
        "https://www.linkedin.com/company/acme",
        "https://bit.ly/acme",
        "https://www.glassdoor.com/Overview/1-EI_IE2251811.htm",
        "https://recruiter.caterer.com/",
        "https://www.totaljobs.com/company/acme",
        "https://www.cv-library.co.uk/company/acme",
        "https://www.reed.co.uk/jobs/acme",
        "https://www.jobs.ac.uk/employer/acme",
    ],
)
def test_a_value_that_cannot_be_the_employers_site_is_dropped(value: object) -> None:
    assert company_website(value) is None


def test_a_domain_that_only_ends_like_an_ats_is_kept() -> None:
    assert str(company_website("https://notlever.co/")) == "https://notlever.co/"


def _ld(*blocks: object) -> str:
    return "".join(
        f'<script type="application/ld+json">{json.dumps(block)}</script>' for block in blocks
    )


def test_jsonld_organization_url_reads_an_organization() -> None:
    page = _ld({"@type": "Organization", "url": "https://acme.com/"})
    assert jsonld_organization_url(page) == "https://acme.com/"


def test_jsonld_organization_url_reads_a_postings_hiring_organization() -> None:
    page = _ld(
        {"@type": "WebSite", "url": "https://jobs.acme.com/"},
        {"@graph": [{"@type": "JobPosting", "hiringOrganization": {"sameAs": ["", "acme.com"]}}]},
    )
    assert jsonld_organization_url(page, key="sameAs") == "acme.com"


def test_jsonld_organization_url_skips_unreadable_blocks() -> None:
    page = '<script type="application/ld+json">{broken</script>' + _ld(
        {"@type": ["Organization", "Corporation"], "url": " https://acme.com "}
    )
    assert jsonld_organization_url(page) == "https://acme.com"


def test_jsonld_organization_url_passes_over_an_ats_link() -> None:
    page = _ld(
        {"@type": "Organization", "url": "https://acme.applytojob.com/apply"},
        {"@type": "JobPosting", "hiringOrganization": {"url": "https://acme.com"}},
    )
    assert jsonld_organization_url(page) == "https://acme.com"


def test_jsonld_organization_url_reads_scripts_written_loosely() -> None:
    page = '<script type = application/ld+json>{"@type": "Organization", "url": "https://acme.com"}</script>'
    assert jsonld_organization_url(page) == "https://acme.com"


def test_jsonld_organization_url_without_one_is_none() -> None:
    assert jsonld_organization_url("<html></html>") is None
    assert jsonld_organization_url(_ld({"@type": "Organization", "name": "Acme"})) is None


@pytest.mark.parametrize(
    ("organization", "expected"),
    [
        ({"sameAs": "https://acme.com"}, "https://acme.com"),
        ({"sameAs": [None, " ", "https://acme.com"]}, "https://acme.com"),
        ({"sameAs": ["https://www.linkedin.com/company/acme", " acme.com "]}, "acme.com"),
        ({"sameAs": "https://cadent.icims.com"}, None),
        ({"sameAs": []}, None),
        ({"name": "Acme"}, None),
        ("Acme", None),
        (None, None),
    ],
)
def test_organization_link(organization: object, expected: str | None) -> None:
    assert organization_link(organization, "sameAs") == expected
