"""Tests for the Dayforce career-site scraper.

The site context and search shapes were recorded from jobs.dayforcehcm.com on
15 Dec 2026.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from ats_scrapers.exceptions import ScraperError
from ats_scrapers.models import ATSType
from ats_scrapers.scrapers.base import ScraperRegistry
from ats_scrapers.scrapers.dayforce import (
    DayforceScraper,
    _normalize_tenant_board,
)

SITE = "https://jobs.dayforcehcm.com"
CONTEXT_URL = f"{SITE}/api/geo/mayfair/sitecontext/mayfair/CANDIDATEPORTAL/en-US"
CSRF_URL = f"{SITE}/api/auth/csrf"
SEARCH_URL = f"{SITE}/api/geo/mayfair/jobposting/search"
CALGARY = {"cityName": "Calgary", "stateCode": "AB", "isoCountryCode": "CA"}
EDMONTON = {"cityName": "Edmonton", "stateCode": "AB", "isoCountryCode": "CA"}


def _posting(posting_id: int, *locations: dict[str, object], **changes: object) -> dict[str, object]:
    return {
        "clientNamespace": "mayfair",
        "jobPostingId": posting_id,
        "jobTitle": f"Technologist {posting_id}",
        "jobDescription": "Read scans &amp; reports.",
        "hasVirtualLocation": False,
        "postingStartTimestampUTC": "2026-11-24T08:00:00+00:00",
        "postingLocations": list(locations),
        **changes,
    }


def _context(httpx_mock, cultures: object = ("en-US",), company: str | None = "Mayfair Diagnostics",
             **more: object) -> None:
    context: dict[str, Any] = {"cultureCode": "en-US", "candidateCorrespondenceClientName": company, **more}
    if cultures is not None:
        context["isoCultureCodes"] = list(cultures) if isinstance(cultures, tuple) else cultures
    httpx_mock.add_response(url=CONTEXT_URL, json=context)


def _site(httpx_mock, *postings: dict[str, object], culture: str = "en-US", **context: Any) -> None:
    """A board whose search lists ``postings`` on one page in ``culture``."""
    _context(httpx_mock, **context)
    httpx_mock.add_response(url=CSRF_URL, json={"csrfToken": "tok"})
    _search(httpx_mock, list(postings), culture=culture)


def _search(httpx_mock, postings: list[dict[str, object]], *, culture: str = "en-US", offset: int = 0,
            total: object = None) -> None:
    httpx_mock.add_response(
        url=SEARCH_URL,
        method="POST",
        match_headers={"X-CSRF-TOKEN": "tok"},
        match_json={
            "clientNamespace": "mayfair",
            "jobBoardCode": "CANDIDATEPORTAL",
            "cultureCode": culture,
            "paginationStart": offset,
        },
        json={"jobPostings": postings, "maxCount": len(postings) if total is None else total, "offset": offset},
    )


def test_reads_the_board_from_its_career_site(httpx_mock) -> None:
    _context(httpx_mock)
    httpx_mock.add_response(url=CSRF_URL, json={"csrfToken": "tok"})
    first = [_posting(3612, CALGARY, EDMONTON)] + [_posting(4000 + index, CALGARY) for index in range(24)]
    _search(httpx_mock, first, total=26)
    _search(httpx_mock, [_posting(5000)], offset=25, total=26)

    jobs = DayforceScraper("mayfair/CANDIDATEPORTAL").fetch()

    assert len(jobs) == 26
    job = next(job for job in jobs if job.requisition_id == "3612")
    assert job.ats_type is ATSType.DAYFORCE
    assert job.ats_id == "mayfair:CANDIDATEPORTAL:3612"
    assert job.global_id == "dayforce:mayfair:CANDIDATEPORTAL:3612"
    assert job.title == "Technologist 3612"
    assert job.company == "Mayfair Diagnostics"
    assert str(job.url) == f"{SITE}/en-US/mayfair/CANDIDATEPORTAL/jobs/3612"
    assert str(job.apply_url) == f"{SITE}/en-US/mayfair/CANDIDATEPORTAL/jobs/3612/apply"
    assert job.location == "Calgary, AB, CA; Edmonton, AB, CA"
    assert [place.label for place in job.locations or []] == ["Calgary, AB, CA", "Edmonton, AB, CA"]
    assert (job.country_iso, job.region) == ("CA", "North America")
    assert job.is_remote is False
    assert job.description is None
    assert job.posted_at is not None and job.posted_at.isoformat() == "2026-11-24T08:00:00+00:00"
    assert job.language == "en"
    assert job.raw == {"CultureCode": "en-US", "AllLocations": ["Calgary, AB, CA", "Edmonton, AB, CA"]}
    assert next(job for job in jobs if job.requisition_id == "5000").location is None


def test_seed_company_name_overrides_the_sites(httpx_mock) -> None:
    _site(httpx_mock, _posting(3612, CALGARY))

    [job] = DayforceScraper("mayfair/CANDIDATEPORTAL", company_name="Canonical Mayfair").fetch()

    assert job.company == "Canonical Mayfair"


def test_site_without_a_name_falls_back_to_the_tenant(httpx_mock) -> None:
    _site(httpx_mock, _posting(3612, CALGARY), company=None)

    assert DayforceScraper("mayfair/CANDIDATEPORTAL").fetch()[0].company == "mayfair"


def test_a_listed_job_carries_no_part_of_its_text(httpx_mock) -> None:
    # The search gives the main text without the header and footer of the page.
    _site(httpx_mock, _posting(3612, CALGARY, jobDescription="Read scans and reports."))

    [job] = DayforceScraper("mayfair/CANDIDATEPORTAL").fetch()

    assert job.description is None
    assert "Read scans" not in str(job.raw)


def _refused(httpx_mock, culture: str) -> None:
    httpx_mock.add_response(
        url=SEARCH_URL, method="POST", status_code=400, json={"title": "Bad Request", "status": 400},
        match_json={"clientNamespace": "mayfair", "jobBoardCode": "CANDIDATEPORTAL", "cultureCode": culture, "paginationStart": 0},
    )


def test_a_language_the_search_refuses_does_not_hide_the_others(httpx_mock) -> None:
    _site(httpx_mock, _posting(3612, CALGARY), cultures=("fr-CA", "en-US"))
    _refused(httpx_mock, "fr-CA")

    assert [job.requisition_id for job in DayforceScraper("mayfair/CANDIDATEPORTAL").fetch()] == ["3612"]


def test_a_site_without_american_english(httpx_mock) -> None:
    for language in ("en-US", "en-CA"):
        httpx_mock.add_response(url=CONTEXT_URL.replace("en-US", language), status_code=400)
    httpx_mock.add_response(url=CONTEXT_URL.replace("en-US", "en-GB"), json={"isoCultureCodes": ["en-GB"]})
    httpx_mock.add_response(url=CSRF_URL, json={"csrfToken": "tok"})
    _search(httpx_mock, [_posting(3612, CALGARY)], culture="en-GB")

    [job] = DayforceScraper("mayfair/CANDIDATEPORTAL").fetch()

    assert str(job.url) == f"{SITE}/en-GB/mayfair/CANDIDATEPORTAL/jobs/3612"


def test_a_site_that_refuses_each_of_its_languages_fails(httpx_mock) -> None:
    _context(httpx_mock, cultures=("fr-CA", "en-US"))
    httpx_mock.add_response(url=CSRF_URL, json={"csrfToken": "tok"})
    _refused(httpx_mock, "fr-CA")
    _refused(httpx_mock, "en-US")

    with pytest.raises(ScraperError, match="refused the search"):
        DayforceScraper("mayfair/CANDIDATEPORTAL").fetch()


@pytest.mark.parametrize("off", [True, False])
def test_a_turned_off_site_lists_no_job(httpx_mock, off: bool) -> None:
    # Its search still answers, and each of its pages opens ``disabledSite``.
    if off:
        _context(httpx_mock, isDisabled=True)
    else:
        _site(httpx_mock, _posting(3612, CALGARY), isDisabled=False)
    scraper = DayforceScraper("mayfair/CANDIDATEPORTAL")

    assert len(scraper.fetch()) == (0 if off else 1)
    assert scraper.site_off is off


def test_a_listed_jobs_text_is_read_from_its_page(httpx_mock) -> None:
    _site(httpx_mock, _posting(3612, CALGARY, jobDescription="Read scans."))
    scraper = DayforceScraper("mayfair/CANDIDATEPORTAL")
    [job] = scraper.fetch()
    content = {
        "jobDescriptionHeader": "<p>About Mayfair</p>",
        "jobDescription": "<p>Read scans.</p>",
        "jobDescriptionFooter": "<p>Equal opportunity employer.</p>",
    }
    data = {"props": {"pageProps": {"jobData": {
        "jobPostingId": 3612, "jobTitle": "Technologist 3612", "postingStatus": 1, "jobPostingContent": content,
    }}}}
    httpx_mock.add_response(
        url=str(job.url),
        text=f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(data)}</script>',
    )

    [enriched] = scraper.enrich_descriptions([job])

    assert enriched.description == (
        "<p>About Mayfair</p>\n<p>Read scans.</p>\n<p>Equal opportunity employer.</p>"
    )
    assert [str(request.url) for request in httpx_mock.get_requests()][-1] == str(job.url)


def test_virtual_location_sets_remote(httpx_mock) -> None:
    _site(httpx_mock, _posting(3612, hasVirtualLocation=True))

    assert DayforceScraper("mayfair/CANDIDATEPORTAL").fetch()[0].is_remote is True


def test_empty_board(httpx_mock) -> None:
    _site(httpx_mock)

    assert DayforceScraper("mayfair/CANDIDATEPORTAL").fetch() == []


def test_every_language_of_the_board_is_searched(httpx_mock) -> None:
    _context(httpx_mock, cultures=("fr-CA", "en-CA"))
    httpx_mock.add_response(url=CSRF_URL, json={"csrfToken": "tok"})
    _search(httpx_mock, [_posting(3612, CALGARY, jobTitle="Technologue"), _posting(3700, CALGARY)], culture="fr-CA")
    _search(httpx_mock, [_posting(3612, CALGARY, jobTitle="Technologist")], culture="en-CA")

    jobs = {job.requisition_id: job for job in DayforceScraper("mayfair/CANDIDATEPORTAL").fetch()}

    assert jobs["3612"].title == "Technologist"
    assert jobs["3612"].language == "en"
    assert str(jobs["3612"].url) == f"{SITE}/en-CA/mayfair/CANDIDATEPORTAL/jobs/3612"
    assert jobs["3612"].raw is not None
    assert jobs["3612"].raw["AvailableCultures"] == ["en-CA", "fr-CA"]
    assert jobs["3700"].language == "fr"
    assert str(jobs["3700"].url) == f"{SITE}/fr-CA/mayfair/CANDIDATEPORTAL/jobs/3700"


def test_a_posting_in_a_language_with_a_script_links_to_it(httpx_mock) -> None:
    """Its page under ``en-US`` answers 404."""
    _context(httpx_mock, cultures=("zh-Hans",))
    httpx_mock.add_response(url=CSRF_URL, json={"csrfToken": "tok"})
    _search(httpx_mock, [_posting(5217, CALGARY)], culture="zh-Hans")

    (job,) = DayforceScraper("mayfair/CANDIDATEPORTAL").fetch()

    assert str(job.url) == f"{SITE}/zh-Hans/mayfair/CANDIDATEPORTAL/jobs/5217"
    assert job.language == "zh"


@pytest.mark.parametrize("cultures", [None, [], [""], ["en-US", 7], "en-US"])
def test_site_without_its_languages_fails(httpx_mock, cultures: object) -> None:
    _context(httpx_mock, cultures=cultures)

    with pytest.raises(ScraperError, match="named no languages"):
        DayforceScraper("mayfair/CANDIDATEPORTAL").fetch()


def test_search_that_stops_short_fails(httpx_mock) -> None:
    _context(httpx_mock)
    httpx_mock.add_response(url=CSRF_URL, json={"csrfToken": "tok"})
    _search(httpx_mock, [_posting(4000 + index, CALGARY) for index in range(25)], total=50)
    _search(httpx_mock, [], offset=25, total=50)

    with pytest.raises(ScraperError, match="stopped at 25 of 50"):
        DayforceScraper("mayfair/CANDIDATEPORTAL").fetch()


@pytest.mark.parametrize("count", ["26", 26.0, True, -1])
def test_search_without_a_count_fails(httpx_mock, count: object) -> None:
    _context(httpx_mock)
    httpx_mock.add_response(url=CSRF_URL, json={"csrfToken": "tok"})
    _search(httpx_mock, [_posting(3612, CALGARY)], total=count)

    with pytest.raises(ScraperError, match="no posting count"):
        DayforceScraper("mayfair/CANDIDATEPORTAL").fetch()


def test_search_without_a_token_fails(httpx_mock) -> None:
    _context(httpx_mock)
    httpx_mock.add_response(url=CSRF_URL, json={})

    with pytest.raises(ScraperError, match="no anti-forgery token"):
        DayforceScraper("mayfair/CANDIDATEPORTAL").fetch()


def test_posting_that_is_not_an_object_fails(httpx_mock) -> None:
    _site(httpx_mock, _posting(3612, CALGARY), "bad")  # type: ignore[arg-type]

    with pytest.raises(ScraperError, match="not an object"):
        DayforceScraper("mayfair/CANDIDATEPORTAL").fetch()


@pytest.mark.parametrize(("field", "name"), [("jobTitle", "Title"), ("jobPostingId", "ReferenceNumber")])
def test_required_fields_fail_closed(httpx_mock, field: str, name: str) -> None:
    posting = _posting(3612, CALGARY)
    del posting[field]
    _site(httpx_mock, posting)

    with pytest.raises(ScraperError, match=f"omitted {name}"):
        DayforceScraper("mayfair/CANDIDATEPORTAL").fetch()


def test_job_id_that_is_not_a_number_fails(httpx_mock) -> None:
    _site(httpx_mock, _posting(3612, CALGARY, jobPostingId="../3612"))

    with pytest.raises(ScraperError, match="not a number"):
        DayforceScraper("mayfair/CANDIDATEPORTAL").fetch()


def test_one_id_with_two_titles_in_one_language_fails(httpx_mock) -> None:
    _site(httpx_mock, _posting(3612, CALGARY), _posting(3612, CALGARY, jobTitle="Another title"))

    with pytest.raises(ScraperError, match="duplicate job id"):
        DayforceScraper("mayfair/CANDIDATEPORTAL").fetch()


def test_a_posting_listed_twice_is_kept_once(httpx_mock) -> None:
    _site(httpx_mock, _posting(3612, CALGARY), _posting(3612, CALGARY))

    [job] = DayforceScraper("mayfair/CANDIDATEPORTAL").fetch()

    assert job.location == "Calgary, AB, CA"


def test_scraper_is_registered() -> None:
    assert ScraperRegistry.get(ATSType.DAYFORCE) is DayforceScraper


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("mayfair/CANDIDATEPORTAL", ("mayfair", "CANDIDATEPORTAL")),
        ("fi/CANDIDATEPORTAL", ("fi", "CANDIDATEPORTAL")),
        ("gm/CANDIDATEPORTAL", ("gm", "CANDIDATEPORTAL")),
        (
            "https://jobs.dayforcehcm.com/en-CA/mayfair/"
            "CANDIDATEPORTAL/jobs/3612",
            ("mayfair", "CANDIDATEPORTAL"),
        ),
        (
            "https://jobs.dayforcehcm.com/mayfair/CANDIDATEPORTAL",
            ("mayfair", "CANDIDATEPORTAL"),
        ),
        (
            "https://jobs.dayforcehcm.com/fi/CANDIDATEPORTAL/jobs/123",
            ("fi", "CANDIDATEPORTAL"),
        ),
        (
            "https://jobs.dayforcehcm.com/gm/CANDIDATEPORTAL/jobs",
            ("gm", "CANDIDATEPORTAL"),
        ),
    ],
)
def test_normalizes_tenant_board(
    value: str,
    expected: tuple[str, str],
) -> None:
    assert _normalize_tenant_board(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "",
        "mayfair",
        "../mayfair/CANDIDATEPORTAL",
        "mayfair/CANDIDATEPORTAL/other",
        "http://jobs.dayforcehcm.com/mayfair/CANDIDATEPORTAL",
        "https://evil.example/mayfair/CANDIDATEPORTAL",
        "https://jobs.dayforcehcm.com/mayfair/CANDIDATEPORTAL?x=1",
    ],
)
def test_rejects_invalid_tenant_board(value: str) -> None:
    with pytest.raises(ValueError):
        _normalize_tenant_board(value)
