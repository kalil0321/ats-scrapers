"""Tests for the country names shared by place-reading scrapers."""

from __future__ import annotations

import pytest

from ats_scrapers.models import JobLocation
from ats_scrapers.scrapers._job_places import (
    country_from_name,
    job_location,
    label_country,
    places_text,
)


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


@pytest.mark.parametrize(
    ("text", "labels", "expected"),
    [
        # The source's text first, then each place it does not name yet.
        ("Montréal, QC", ["Paris, France", "Montréal, QC"], "Montréal, QC; Paris, France"),
        ("Remote", ["New York, NY", "London"], "Remote; New York, NY; London"),
        # One place: the source's text stays, even when the label differs.
        ("Remote", ["US"], "Remote"),
        # A rollup gives way to the places; without places it stays.
        ("3 Locations", ["Berlin", "Munich"], "Berlin; Munich"),
        ("Mehrere Standorte", ["Hamburg", "Zürich"], "Hamburg; Zürich"),
        ("3 Locations", [], "3 Locations"),
        # Text joined with " | " keeps that separator; case does not make a new place.
        ("Berlin | Munich", ["berlin", "Hamburg"], "Berlin | Munich | Hamburg"),
        (None, ["Berlin", "Berlin", "Munich"], "Berlin; Munich"),
        (None, [], None),
    ],
)
def test_places_text_names_every_place(text, labels, expected) -> None:
    places = [JobLocation(label=label) for label in labels]
    assert places_text(text, places) == expected


def test_places_text_reads_primary_rollup_and_country_labels() -> None:
    def place(label: str, **fields: object) -> JobLocation:
        return JobLocation(label=label, **fields)

    # The text names a place it only completes; a part inside another is a place of its own.
    assert places_text("Berlin", [place("Berlin, Germany"), place("Paris")]) == "Berlin; Paris"
    assert places_text("Kansas City, MO, United States", [place("Kansas City, MO, United States"),
                       place("MO, United States")]) == "Kansas City, MO, United States; MO, United States"
    # A dropped "Remote" primary leaves one other place: it is named.
    assert places_text("Remote", [place("London", is_primary=False)]) == "Remote; London"
    # A country-only primary made from "Remote" stays out of a text naming the mode;
    # countries the posting lists besides are named.
    assert places_text("Remote", [place("US", country_iso="US", is_primary=True),
                                  place("London", is_primary=False)]) == "Remote; London"
    assert places_text("Remote", [place("US", country_iso="US", is_primary=True),
                                  place("United States", country_iso="US", is_primary=False),
                                  place("Canada", country_iso="CA", is_primary=False)]) == "Remote; United States; Canada"
    # Once a source marks a place primary, an unmarked first place is not.
    assert places_text("Remote", [place("Germany", country_iso="DE"),
                                  place("Paris, France", country_iso="FR", is_primary=True)]) == "Remote; Germany; Paris, France"
    assert places_text("Remote", [place("Germany", country_iso="DE"), place("Paris")]) == "Remote; Paris"
    # A rollup is never a place.
    assert places_text("Berlin", [place("Berlin"), place("3 Locations"), place("Munich")]) == "Berlin; Munich"
