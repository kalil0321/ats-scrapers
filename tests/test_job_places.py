"""Tests for the country names shared by place-reading scrapers."""

from __future__ import annotations

import pytest

from ats_scrapers.scrapers._job_places import country_from_name, job_location, label_country


@pytest.mark.parametrize(
    ("label", "country"),
    [
        ("Budapest, Hungary", "HU"),
        ("Seoul, Korea, Republic of", "KR"),
        ("Kinshasa, Congo, the Democratic Republic of the", "CD"),
        ("Kralendijk, Bonaire, Sint Eustatius and Saba", "BQ"),
        ("Port of Spain, Trinidad and Tobago", "TT"),
        ("London, UK", "GB"),
        # Alpha-3 codes count only where a source writes them.
        ("Toronto, CAN", None),
        ("Indianapolis, IND", None),
        ("Hong Kong", "HK"),
        # A leading city or region may share a country's name.
        ("Hong Kong, China", "CN"),
        ("Lebanon, Ohio, United States", "US"),
        ("Peru, Indiana, United States", "US"),
        # Several places, or none that names a country.
        ("New York, United States, London, United Kingdom", None),
        ("Paris, France and Madrid, Spain", None),
        ("Paris, France & Madrid, Spain", None),
        ("Paris, France; Madrid, Spain", None),
        ("NYC, US or London, UK", None),
        ("NYC, US OR London, UK", None),
        ("Paris, France AND Madrid, Spain", None),
        ("Atlanta, Georgia", None),
        ("Remote", None),
    ],
)
def test_label_country(label: str, country: str | None) -> None:
    assert label_country(label) == country


@pytest.mark.parametrize(
    ("value", "country"),
    [
        ("Georgia", "GE"),
        ("United Kingdom", "GB"),
        ("Great Britain", "GB"),
        ("UK", "GB"),
        ("USA", "US"),
        ("UAE", "AE"),
        ("Holland", "NL"),
        ("Burma", "MM"),
        ("Swaziland", "SZ"),
        ("East Timor", "TL"),
        ("Macedonia", "MK"),
        ("DEU", "DE"),
        ("deu", "DE"),
        ("  United   Kingdom ", "GB"),
        ("European Union", None),
    ],
)
def test_country_from_name(value: str, country: str | None) -> None:
    assert country_from_name(value) == country


def test_alpha3_label_endings_are_read_when_asked() -> None:
    assert label_country("Zürich, CHE", alpha3=True) == "CH"
    assert label_country("Boise, ID, USA", alpha3=True) == "US"


def test_a_structured_country_field_reads_aliases() -> None:
    place = job_location("London office", city="London", country="UK")
    assert place is not None and place.country_iso == "GB"
