"""Bending Spoons careers, read from a trimmed copy of the live page (December 2026)."""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any

import pytest

from ats_scrapers.exceptions import ScraperError
from ats_scrapers.models import ATSType, JobLocation
from ats_scrapers.scrapers import BendingSpoonsScraper
from ats_scrapers.scrapers.base import ScraperRegistry
from ats_scrapers.source_kind import is_headline, source_kind

PAGE = (Path(__file__).parent / "fixtures" / "bending_spoons" / "jobs.html").read_text()
JOBS = "https://jobs.bendingspoons.com/"
_DATA = re.compile(r'(<script id="__NEXT_DATA__" type="application/json">)(.*?)(</script>)', re.S)
SECURITY_ID = "67c6dc18c70c531d6db8bc3e"
COUNSEL_ID = "6a7997d9b72fd0b9be016bca"
INTERN_ID = "6a9fe83cfb005a18091bd1f1"


def _rows() -> list[dict[str, Any]]:
    match = _DATA.search(PAGE)
    assert match is not None
    return json.loads(match.group(2))["props"]["pageProps"]["list"]


def _page(rows: list[dict[str, Any]]) -> str:
    match = _DATA.search(PAGE)
    assert match is not None
    data = json.loads(match.group(2))
    data["props"]["pageProps"]["list"] = rows
    return PAGE[: match.start(2)] + json.dumps(data) + PAGE[match.end(2) :]


def _fetch(httpx_mock, page: str = PAGE, **options: Any) -> dict[str, Any]:
    httpx_mock.add_response(url=JOBS, text=page)
    return {job.ats_id: job for job in BendingSpoonsScraper("bending_spoons", **options).fetch()}


def test_registry_and_kind() -> None:
    assert ScraperRegistry.get(ATSType.BENDING_SPOONS) is BendingSpoonsScraper
    assert source_kind("bending_spoons") == "company_site"
    assert is_headline("bending_spoons")


def test_reads_a_position_from_the_front_page(httpx_mock) -> None:
    jobs = _fetch(httpx_mock)

    assert list(jobs) == [SECURITY_ID, COUNSEL_ID, INTERN_ID]
    job = jobs[SECURITY_ID]
    assert str(job.url) == f"https://jobs.bendingspoons.com/positions/{SECURITY_ID}"
    assert (job.title, job.company) == ("Security engineer, Milan", "Bending Spoons")
    assert job.ats_type is ATSType.BENDING_SPOONS
    assert job.location == "Milan (Italy)"
    assert job.locations == [
        JobLocation(label="Milan (Italy)", city="Milan", country_iso="IT")
    ]
    assert job.country_iso == "IT"
    assert (job.is_remote, job.workplace_type) == (None, None)
    assert job.department == "AI & Engineering"
    assert job.commitment == "Permanent or fixed-term"
    # Offered full-time and part-time, permanent or fixed-term: no one type.
    assert (job.employment_type, job.engagement_type) == (None, None)
    assert job.raw == {
        "types_of_contract": ["permanent", "fixed_term"],
        "work_schedule": "full_time_and_part_time",
        "suitable_for_students_and_new_graduates": False,
    }
    assert job.posted_at is None


def test_the_text_follows_the_sections_of_the_position_page(httpx_mock) -> None:
    text = _fetch(httpx_mock)[SECURITY_ID].description

    assert text is not None
    assert text.startswith("At Bending Spoons, we’re striving to build one of the all-time")
    assert (
        "A few examples of your responsibilities\n"
        "Assess and strengthen security. Identify security loopholes"
    ) in text
    assert "What we look for\nReasoning ability. You can solve complex problems" in text
    assert "What we offer\nIncredibly talented, entrepreneurial teams. You’ll work" in text
    assert "The selection process\nIn our screening process" in text
    assert "\nSome people hold back because" in text, "paragraphs stay apart"
    assert text.endswith("please let us know through this form.")


def test_the_pay_spans_every_amount_stated(httpx_mock) -> None:
    job = _fetch(httpx_mock)[SECURITY_ID]

    assert job.salary_summary == (
        "Typical annual salary offers range from €100,800 to €168,000. The lower end of"
        " this range applies to candidates with little or no relevant experience, while"
        " exceptionally experienced candidates may receive offers of up to €378,000."
    )
    assert (job.salary_min, job.salary_max) == (100_800, 378_000)
    assert (job.salary_currency, job.salary_period) == ("EUR", "YEAR")


def test_a_starting_figure_and_a_range_make_one_span(httpx_mock) -> None:
    job = _fetch(httpx_mock)[COUNSEL_ID]

    assert job.salary_summary == (
        "Typically, we offer individuals with limited experience an annual salary of"
        " $204,281 in the United States. For candidates we assess as possessing"
        " exceptional competence and highly unusual achievement, compensation typically"
        " ranges $257,642 to $522,120."
    )
    assert (job.salary_min, job.salary_max) == (204_281, 522_120)
    assert (job.salary_currency, job.salary_period) == ("USD", "YEAR")


RANGE = "Typical annual salary offers range from €84,000 to €176,400."


@pytest.mark.parametrize(
    ("perk", "summary", "bounds"),
    [
        pytest.param(
            "Typical annual salary offers range from 270,000 zł to 567,000 zł.",
            None, (270_000, 567_000, "PLN"), id="zloty",
        ),
        pytest.param(
            "Typical annual salary offers range from £80,000 to £130,000.",
            None, (80_000, 130_000, "GBP"), id="pound",
        ),
        pytest.param(
            "Typical annual salary offers range from €90,000 to £130,000.",
            None, (None, None, None), id="mixed currencies",
        ),
        pytest.param(
            "Exceptional candidates may receive offers of up to €378,000.",
            None, (None, 378_000, "EUR"), id="a ceiling alone",
        ),
        pytest.param(
            "We offer an annual salary starting at $500,000.",
            None, (500_000, None, "USD"), id="a floor alone",
        ),
        pytest.param(
            f"{RANGE} We also offer relocation support of up to €10,000.",
            RANGE, (84_000, 176_400, "EUR"), id="relocation is no pay",
        ),
        pytest.param(
            "Experienced candidates may receive offers of up to €300,000 in Milan"
            " or €250,000 elsewhere.",
            None, (None, 300_000, "EUR"), id="ceilings in two places",
        ),
    ],
)
def test_pay_floor_and_ceiling(
    httpx_mock, perk: str, summary: str | None, bounds: tuple
) -> None:
    rows = _rows()[:1]
    pay = next(point for point in rows[0]["sellingPoints"] if point["isPay"])
    pay["description"] = f"<span>{perk} The lower end applies to new graduates.</span>"

    job = _fetch(httpx_mock, _page(rows))[SECURITY_ID]

    assert job.salary_summary == (summary or perk)
    assert (job.salary_min, job.salary_max, job.salary_currency) == bounds


def test_pay_in_a_perk_not_marked_as_pay(httpx_mock) -> None:
    """The summer internships state pay in a perk the site does not mark."""
    job = _fetch(httpx_mock)[INTERN_ID]

    assert job.salary_summary == (
        "Typical annual salary offers range from £85,797 to £151,436 in London and from"
        " €66,065 to €107,837 elsewhere in Europe. The lower end of these ranges applies"
        " to candidates with little or no relevant experience, while exceptionally"
        " experienced candidates may receive offers of up to £316,052 in London or"
        " €240,330 elsewhere in Europe."
    )
    assert job.salary_period == "YEAR"
    # Pounds and euros: no one range.
    assert (job.salary_min, job.salary_max, job.salary_currency) == (None, None, None)


def test_a_pay_perk_without_an_amount_states_no_pay(httpx_mock) -> None:
    rows = _rows()[:1]
    pay = next(point for point in rows[0]["sellingPoints"] if point["isPay"])
    pay["description"] = "<span>Pay that grows quickly with your contribution.</span>"

    job = _fetch(httpx_mock, _page(rows))[SECURITY_ID]

    assert (job.salary_summary, job.salary_min, job.salary_max) == (None, None, None)


def test_offices_and_remote_countries_are_places(httpx_mock) -> None:
    job = _fetch(httpx_mock)[COUNSEL_ID]

    assert job.location == (
        "New York (NY); Boston (MA); Miami (FL); Atlanta (GA); Remote - United States"
    )
    assert [(p.label, p.city, p.region, p.country_iso) for p in job.locations or []] == [
        ("New York (NY)", "New York", "NY", "US"),
        ("Boston (MA)", "Boston", "MA", "US"),
        ("Miami (FL)", "Miami", "FL", "US"),
        ("Atlanta (GA)", "Atlanta", "GA", "US"),
        ("Remote - United States", None, None, "US"),
    ]
    assert job.country_iso == "US"
    assert (job.is_remote, job.workplace_type) == (True, "onsite_or_remote")
    assert (job.commitment, job.employment_type) == ("Permanent or fixed-term", "FULL_TIME")


def test_an_internship_in_four_offices(httpx_mock) -> None:
    job = _fetch(httpx_mock)[INTERN_ID]

    assert job.location == "Milan (Italy); London (UK); Madrid (Spain); Warsaw (Poland)"
    assert [place.country_iso for place in job.locations or []] == ["IT", "GB", "ES", "PL"]
    assert job.country_iso == "IT"
    assert job.commitment == "Internship"
    assert (job.employment_type, job.engagement_type) == ("INTERN", "internship")


def test_fully_remote_from_the_eligible_countries(httpx_mock) -> None:
    rows = _rows()[:1]
    rows[0].update(officeLocations=[], availableAsRemoteInDefaultCountries=True)

    job = _fetch(httpx_mock, _page(rows))[SECURITY_ID]

    assert job.location == "Fully remote from eligible countries"
    assert (job.locations, job.country_iso) == (None, None)
    assert (job.is_remote, job.workplace_type) == (True, "remote")


def test_descriptions_can_be_left_out(httpx_mock) -> None:
    jobs = _fetch(httpx_mock, include_descriptions=False)

    assert all(job.description is None for job in jobs.values())
    assert jobs[SECURITY_ID].salary_max == 378_000


def test_events_and_closed_positions_are_left_out(httpx_mock) -> None:
    rows = _rows()
    rows[0]["isEvent"] = True
    rows[1]["status"] = "closed"

    assert list(_fetch(httpx_mock, _page(rows))) == [INTERN_ID]


def test_a_list_without_an_active_position_is_refused(httpx_mock) -> None:
    rows = [{**row, "status": "archived"} for row in _rows()]
    httpx_mock.add_response(url=JOBS, text=_page(rows))

    with pytest.raises(ScraperError, match="no active position"):
        BendingSpoonsScraper("bending_spoons").fetch()


def test_an_empty_list_gives_no_job(httpx_mock) -> None:
    assert _fetch(httpx_mock, _page([])) == {}


def test_a_page_without_the_list_is_refused(httpx_mock) -> None:
    httpx_mock.add_response(url=JOBS, text="<html><body>Jobs</body></html>")

    with pytest.raises(ScraperError, match="no position list"):
        BendingSpoonsScraper("bending_spoons").fetch()


def test_a_position_without_an_id_is_refused(httpx_mock) -> None:
    rows = copy.deepcopy(_rows())
    rows[1]["id"] = "../apply"
    httpx_mock.add_response(url=JOBS, text=_page(rows))

    with pytest.raises(ScraperError, match="without an id or title"):
        BendingSpoonsScraper("bending_spoons").fetch()
