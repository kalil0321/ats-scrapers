import csv
from collections import namedtuple
from itertools import islice
from pathlib import Path

import pandas as pd
import pytest

from ats_scrapers import scraper_for
from ats_scrapers.catalogue import scraper_input
from ats_scrapers.scrapers.base import ScraperRegistry

CATALOGUE = Path(__file__).resolve().parents[1] / "ats-companies"


class _Recorder:
    def __init__(self, company_slug, *, company_name=None, region=None, locale=None, country=None):
        self.company_slug = company_slug
        self.options = {
            "company_name": company_name,
            "region": region,
            "locale": locale,
            "country": country,
        }


@pytest.fixture
def recorded(monkeypatch):
    monkeypatch.setattr(ScraperRegistry, "get", classmethod(lambda cls, ats: _Recorder))


def test_oracle_row_reads_the_pod_and_site_of_its_address():
    row = {
        "ats": "oracle",
        "name": "Abdulla-Fouad",
        "slug": "hdgp",
        "url": "https://hdgp.fa.em3.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1",
    }

    scraper = scraper_for(row)

    assert type(scraper).__name__ == "OracleScraper"
    assert scraper.company_slug == "https://hdgp.fa.em3.oraclecloud.com?site_number=CX_1"


def test_successfactors_row_reads_its_careers_host():
    row = {"name": "Adamed Pharma", "slug": "adamed", "url": "https://jobs.adamed.com/"}

    assert scraper_input("successfactors", row) == "https://jobs.adamed.com"


def test_workday_row_reads_its_board_address():
    row = {
        "name": "23andMe",
        "slug": "23andme/23",
        "url": "https://23andme.wd5.myworkdayjobs.com/23",
    }

    assert scraper_input("workday", row) == "https://23andme.wd5.myworkdayjobs.com/23"


def test_lever_board_in_the_eu_region():
    row = {"ats": "lever", "name": "Acme", "slug": "https://jobs.eu.lever.co/acme", "url": ""}

    scraper = scraper_for(row)

    assert scraper.company_slug == "acme"
    assert scraper.region == "eu"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://careers-acme.icims.com/jobs/search", "acme"),
        ("https://uscareers-acme.icims.com/jobs/search?ss=1", "https://uscareers-acme.icims.com"),
    ],
)
def test_icims_slug_only_for_a_careers_host(url, expected):
    assert scraper_input("icims", {"name": "Acme", "slug": "acme", "url": url}) == expected


@pytest.mark.usefixtures("recorded")
@pytest.mark.parametrize(("name", "expected"), [("laporteusa", None), ("MongoDB", "MongoDB")])
def test_greenhouse_name_that_is_only_the_slug_is_not_a_company_name(name, expected):
    row = {"ats": "greenhouse", "name": name, "slug": name.lower(), "url": ""}

    assert scraper_for(row).options["company_name"] == expected


@pytest.mark.usefixtures("recorded")
def test_phenom_row_passes_its_locale_and_country():
    row = {
        "ats": "phenom",
        "name": "Arla Foods",
        "url": "https://jobs.arla.com",
        "locale": "en_gb",
        "country": "gb",
    }

    scraper = scraper_for(row)

    assert scraper.company_slug == "https://jobs.arla.com"
    assert (scraper.options["locale"], scraper.options["country"]) == ("en_gb", "gb")


@pytest.mark.usefixtures("recorded")
def test_caller_options_win_over_the_row():
    row = {"ats": "oracle", "name": "Row Name", "slug": "hdgp", "url": "hdgp"}

    assert scraper_for(row, company_name="Mine").options["company_name"] == "Mine"


@pytest.mark.usefixtures("recorded")
def test_options_the_scraper_does_not_take_are_left_out():
    row = {
        "ats": "eightfold",
        "name": "Acme",
        "slug": "acme",
        "url": "https://jobs.acme.com/careers",
    }

    scraper = scraper_for(row)

    assert scraper.company_slug == "acme"
    assert scraper.options["company_name"] == "Acme"


def test_pandas_row_with_missing_values():
    row = pd.Series({"ats": "ashby", "name": float("nan"), "slug": "openai", "url": None})

    scraper = scraper_for(row)

    assert type(scraper).__name__ == "AshbyScraper"
    assert scraper.company_slug == "openai"


def test_named_tuple_row_with_ats_given_apart():
    Row = namedtuple("Row", "name slug url")

    scraper = scraper_for(Row("OpenAI", "", "https://jobs.ashbyhq.com/OpenAI"), ats="ashby")

    assert scraper.company_slug == "openai"


def test_row_without_an_ats_is_refused():
    with pytest.raises(ValueError, match="ats"):
        scraper_for({"name": "Acme", "slug": "acme", "url": ""})


@pytest.mark.parametrize("path", sorted(CATALOGUE.glob("*.csv")), ids=lambda p: p.stem)
def test_catalogue_rows_build_a_scraper(path):
    with path.open(encoding="utf-8") as handle:
        rows = list(islice(csv.DictReader(handle), 25))

    for row in rows:
        assert scraper_for(row, ats=path.stem).company_slug


def test_a_hosted_directory_row_passes_its_options():
    row = pd.Series(
        {
            "ats": "eightfold",
            "name": "AARP",
            "slug": "aarp",
            "url": "https://aarp.eightfold.ai/careers",
            "options": '{"domain": "aarp.org"}',
        }
    )

    assert scraper_for(row).domain == "aarp.org"


@pytest.mark.usefixtures("recorded")
def test_a_hosted_phenom_row_keeps_its_locale_and_a_row_without_options_its_defaults():
    hosted = {"ats": "phenom", "name": "Arla Foods", "slug": "", "url": "https://jobs.arla.com"}

    with_options = scraper_for({**hosted, "options": '{"country": "gb", "locale": "en_gb"}'})
    without = scraper_for({**hosted, "options": ""})

    assert (with_options.options["locale"], with_options.options["country"]) == ("en_gb", "gb")
    assert (without.options["locale"], without.options["country"]) == ("en_us", "us")
