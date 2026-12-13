"""Shopify careers, read from trimmed copies of the live pages (December 2026)."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ats_scrapers.exceptions import ScraperError
from ats_scrapers.models import ATSType, JobLocation
from ats_scrapers.scrapers import ShopifyScraper
from ats_scrapers.scrapers.base import ScraperRegistry
from ats_scrapers.source_kind import is_headline, source_kind

FIXTURES = Path(__file__).parent / "fixtures" / "shopify"
CAREERS = "https://www.shopify.com/careers"
POSTING = re.compile(r"^https://www\.shopify\.com/careers/[a-z0-9-]+_[0-9a-f-]{36}$")
MANAGER_ID = "62d779d3-51c8-4b0a-ab2e-1a440276bb37"
MANAGER_URL = (
    "https://www.shopify.com/careers/"
    f"applied-machine-learning-engineering-managers_{MANAGER_ID}"
)
LONDON_URL = (
    "https://www.shopify.com/careers/"
    "senior-event-producer-london-uk_7c0f377f-6a8c-4dea-ad22-8a83c75c521e"
)


def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text()


def _listed(httpx_mock) -> dict[str, object]:
    httpx_mock.add_response(url=CAREERS, text=_fixture("careers.html"))
    jobs = ShopifyScraper("shopify", include_descriptions=False).fetch()
    return {job.title: job for job in jobs}


def test_registry_and_kind() -> None:
    assert ScraperRegistry.get(ATSType.SHOPIFY) is ShopifyScraper
    assert source_kind("shopify") == "company_site"
    assert is_headline("shopify")


def test_reads_every_role_of_the_careers_page(httpx_mock) -> None:
    jobs = _listed(httpx_mock)

    assert len(jobs) == 6
    job = jobs["Applied Machine Learning Engineering Managers"]
    assert str(job.url) == MANAGER_URL
    assert (job.company, job.ats_type, job.ats_id) == ("Shopify", ATSType.SHOPIFY, MANAGER_ID)
    assert job.location == "Remote - Americas"
    assert job.locations == [JobLocation(label="Remote - Americas")]
    assert job.country_iso is None
    assert (job.is_remote, job.workplace_type) == (True, "remote")
    assert job.department == "Engineering"
    assert job.raw == {"quests": ["product"]}
    assert job.description is None and job.posted_at is None


def test_each_place_is_an_entry_with_its_country(httpx_mock) -> None:
    job = _listed(httpx_mock)["Senior Account Executive, German speaking"]

    assert job.location == (
        "Remote - Spain; Remote - United Kingdom; Remote - Ireland; Remote - Poland"
    )
    assert [(place.label, place.country_iso) for place in job.locations or []] == [
        ("Remote - Spain", "ES"),
        ("Remote - United Kingdom", "GB"),
        ("Remote - Ireland", "IE"),
        ("Remote - Poland", "PL"),
    ]
    assert job.country_iso == "ES"


def test_the_first_place_gives_the_country(httpx_mock) -> None:
    job = _listed(httpx_mock)["Site Reliability Engineer"]

    assert job.location == "Remote - Americas; Remote - Singapore"
    assert [place.country_iso for place in job.locations or []] == [None, "SG"]
    assert job.country_iso is None


def test_a_place_without_remote_says_nothing_of_remote_work(httpx_mock) -> None:
    jobs = _listed(httpx_mock)
    china = jobs["Partner Co-Marketing Lead, Commercial"]
    london = jobs["Senior Event Producer (London, UK)"]

    assert (china.location, china.country_iso) == ("China", "CN")
    assert london.locations == [JobLocation(label="London")]
    assert london.country_iso is None
    for job in (china, london):
        assert (job.is_remote, job.workplace_type) == (None, None)


def test_the_general_discipline_is_no_department(httpx_mock) -> None:
    job = _listed(httpx_mock)["Product Partnerships Lead, Agentic Commerce"]

    assert job.department is None
    assert job.raw == {"quests": ["company", "product", "business"]}


def test_reads_the_text_date_and_type_from_each_page(httpx_mock) -> None:
    httpx_mock.add_response(url=CAREERS, text=_fixture("careers.html"))
    httpx_mock.add_response(url=MANAGER_URL, text=_fixture("posting.html"))
    httpx_mock.add_response(url=LONDON_URL, status_code=410)
    # A page about another role leaves a job as the list gives it.
    httpx_mock.add_response(url=POSTING, text=_fixture("posting.html"), is_reusable=True)

    jobs = {job.ats_id: job for job in ShopifyScraper("shopify").fetch()}

    assert len(jobs) == 5, "a role whose page is gone is left out"
    job = jobs[MANAGER_ID]
    assert job.description is not None
    assert job.description.startswith("Welcome to Shopify's engine room of innovation.")
    assert "Key Responsibilities\nLead teams to design" in job.description
    assert job.description.endswith("This role may require on-call work.")
    assert job.posted_at == datetime(2026, 3, 26, tzinfo=UTC)
    assert job.employment_type == "FULL_TIME"
    other = jobs["1090583e-8a0e-48e0-bc18-f1d638b321e1"]
    assert (other.description, other.posted_at, other.employment_type) == (None, None, None)


def test_get_description_reads_one_page(httpx_mock) -> None:
    jobs = _listed(httpx_mock)
    job = jobs["Applied Machine Learning Engineering Managers"]
    httpx_mock.add_response(url=MANAGER_URL, text=_fixture("posting.html"))

    text = ShopifyScraper("shopify").get_description(job)

    assert text is not None and text.startswith("Welcome to Shopify's engine room")


def test_get_description_of_a_closed_role_is_none(httpx_mock) -> None:
    job = _listed(httpx_mock)["Senior Event Producer (London, UK)"]
    httpx_mock.add_response(url=LONDON_URL, status_code=410)

    assert ShopifyScraper("shopify").get_description(job) is None


def test_a_page_without_the_role_list_is_refused(httpx_mock) -> None:
    httpx_mock.add_response(url=CAREERS, text="<html><body>Careers</body></html>")

    with pytest.raises(ScraperError, match="no role list"):
        ShopifyScraper("shopify").fetch()


def test_a_role_without_its_page_is_refused(httpx_mock) -> None:
    page = _fixture("careers.html").replace(
        f'"href":"/careers/applied-machine-learning-engineering-managers_{MANAGER_ID}"',
        '"href":""',
    )
    httpx_mock.add_response(url=CAREERS, text=page)

    with pytest.raises(ScraperError, match=MANAGER_ID):
        ShopifyScraper("shopify", include_descriptions=False).fetch()
