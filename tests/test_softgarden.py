from __future__ import annotations

import json

import pytest

from ats_scrapers.exceptions import CompanyNotFoundError, ScraperError
from ats_scrapers.models import ATSType
from ats_scrapers.scrapers import SoftgardenScraper
from ats_scrapers.scrapers.base import ScraperRegistry
from ats_scrapers.scrapers.softgarden import _normalize_tenant

TENANT = "abeking"
FEED_URL = f"https://{TENANT}.career.softgarden.de/jobs.feed.json"


def _job(
    job_id: int,
    *,
    title: str = "Fertigungskoordinator (m/w/d)",
) -> dict[str, object]:
    return {
        "@type": "JobPosting",
        "title": title,
        "url": (
            f"https://{TENANT}.career.softgarden.de/jobs/{job_id}/"
            "Fertigungskoordinator-m-w-d/"
        ),
        "datePosted": "2026-07-20T16:37:48.875+02:00",
        "identifier": {
            "@type": "PropertyValue",
            "name": "ABEKING & RASMUSSEN",
            "value": job_id,
        },
        "description": "<p>Build ships with an experienced team.</p>",
        "employmentType": "FULL_TIME",
        "hiringOrganization": {
            "@type": "Organization",
            "name": "ABEKING & RASMUSSEN",
            "url": f"https://{TENANT}.career.softgarden.de",
            "industry": "Shipbuilding",
        },
        "jobLocation": {
            "@type": "Place",
            "address": {
                "@type": "PostalAddress",
                "streetAddress": "Schiffbauerdamm 4",
                "postalCode": "26725",
                "addressLocality": "Emden",
                "addressRegion": "Niedersachsen",
                "addressCountry": "Deutschland",
            },
        },
    }


def _feed(rows: list[dict[str, object]], *, count: int | None = None) -> dict[str, object]:
    return {
        "@context": "https://schema.org",
        "@type": "DataFeed",
        "numberOfItems": len(rows) if count is None else count,
        "dataFeedElement": [
            {
                "@type": "DataFeedItem",
                "dateModified": "2026-07-29T06:11:31.000Z",
                "item": row,
            }
            for row in rows
        ],
    }


def test_registry_resolves_softgarden() -> None:
    assert ScraperRegistry.get(ATSType.SOFTGARDEN) is SoftgardenScraper


def test_fetches_complete_schema_org_feed(httpx_mock) -> None:
    httpx_mock.add_response(url=FEED_URL, json=_feed([_job(60111660)]))

    job = SoftgardenScraper(TENANT).fetch()[0]

    assert job.ats_type is ATSType.SOFTGARDEN
    assert job.ats_id == "60111660"
    assert job.title == "Fertigungskoordinator (m/w/d)"
    assert job.company == "ABEKING & RASMUSSEN"
    assert job.location == (
        "Schiffbauerdamm 4, 26725 Emden, Niedersachsen, Deutschland"
    )
    assert job.country_iso == "DE"
    assert job.region == "Europe"
    assert job.description == "<p>Build ships with an experienced team.</p>"
    assert job.employment_type == "FULL_TIME"
    assert job.commitment == "FULL_TIME"
    assert job.posted_at.isoformat() == "2026-07-20T16:37:48.875000+02:00"
    assert str(job.apply_url) == (
        f"https://{TENANT}.career.softgarden.de/jobs/60111660/"
        "Fertigungskoordinator-m-w-d/"
    )
    assert job.raw == {
        "feed_modified_at": "2026-07-29T06:11:31.000Z",
        "industry": "Shipbuilding",
        "organization_url": f"https://{TENANT}.career.softgarden.de",
    }


def test_listing_only_mode_omits_description(httpx_mock) -> None:
    httpx_mock.add_response(url=FEED_URL, json=_feed([_job(1)]))

    job = SoftgardenScraper(TENANT, include_descriptions=False).fetch()[0]

    assert job.description is None
    assert job.ats_id == "1"


def test_multiple_locations_are_preserved(httpx_mock) -> None:
    row = _job(1)
    row["jobLocation"] = [
        {
            "address": {
                "addressLocality": "Berlin",
                "addressCountry": "Deutschland",
            }
        },
        {
            "address": {
                "addressLocality": "Paris",
                "addressCountry": "France",
            }
        },
    ]
    httpx_mock.add_response(url=FEED_URL, json=_feed([row]))

    job = SoftgardenScraper(TENANT).fetch()[0]

    assert job.location == "Berlin, Deutschland; Paris, France"
    assert job.country_iso is None
    assert job.region is None


def test_unresolved_location_clears_country_for_multi_location_job(
    httpx_mock,
) -> None:
    row = _job(1)
    row["jobLocation"] = [
        {
            "address": {
                "addressLocality": "Berlin",
                "addressCountry": "Deutschland",
            }
        },
        {
            "address": {
                "addressLocality": "Sydney",
                "addressCountry": "Australia",
            }
        },
    ]
    httpx_mock.add_response(url=FEED_URL, json=_feed([row]))

    job = SoftgardenScraper(TENANT).fetch()[0]

    assert job.location == "Berlin, Deutschland; Sydney, Australia"
    assert job.country_iso is None
    assert job.region is None


def test_description_prose_does_not_infer_remote_status(httpx_mock) -> None:
    row = _job(1)
    row["description"] = "<p>Remote work is not possible for this role.</p>"
    httpx_mock.add_response(url=FEED_URL, json=_feed([row]))

    job = SoftgardenScraper(TENANT).fetch()[0]

    assert job.is_remote is None


def test_count_mismatch_fails_closed(httpx_mock) -> None:
    httpx_mock.add_response(url=FEED_URL, json=_feed([_job(1)], count=2))

    with pytest.raises(ScraperError, match="expected 2 jobs"):
        SoftgardenScraper(TENANT).fetch()


@pytest.mark.parametrize(
    "message",
    [
        f"No such client for domain {TENANT}.career.softgarden.de",
        "Cannot read properties of null (reading 'companyId')",
    ],
)
def test_retired_site_is_not_found(httpx_mock, message: str) -> None:
    httpx_mock.add_response(
        url=FEED_URL,
        status_code=400,
        json={"success": False, "errorMessage": message, "errorId": "x"},
    )

    with pytest.raises(CompanyNotFoundError):
        SoftgardenScraper(TENANT).fetch()


def test_other_bad_request_is_an_error(httpx_mock) -> None:
    httpx_mock.add_response(
        url=FEED_URL,
        status_code=400,
        json={"success": False, "errorMessage": "Invalid locale"},
    )

    with pytest.raises(ScraperError, match="400") as raised:
        SoftgardenScraper(TENANT).fetch()
    assert not isinstance(raised.value, CompanyNotFoundError)


def test_duplicate_job_ids_fail_closed(httpx_mock) -> None:
    httpx_mock.add_response(url=FEED_URL, json=_feed([_job(1), _job(1)]))

    with pytest.raises(ScraperError, match="duplicate job ID"):
        SoftgardenScraper(TENANT).fetch()


def test_a_job_without_url_is_read_from_its_page_id(httpx_mock) -> None:
    row = _job(1)
    del row["url"]
    row["@id"] = "https://abeking.softgarden.io/job/7/Title/?jobDbPVId=9#jobposting"
    httpx_mock.add_response(url=FEED_URL, json=_feed([row, _job(2)]))

    jobs = SoftgardenScraper(TENANT).fetch()

    assert [(job.ats_id, str(job.url)) for job in jobs] == [
        ("7", "https://abeking.softgarden.io/job/7/Title/"),
        ("2", f"https://{TENANT}.career.softgarden.de/jobs/2/Fertigungskoordinator-m-w-d/"),
    ]


def test_a_job_without_url_or_page_id_fails_closed(httpx_mock) -> None:
    row = _job(1)
    del row["url"]
    httpx_mock.add_response(url=FEED_URL, json=_feed([row]))

    with pytest.raises(ScraperError, match="omitted its canonical URL"):
        SoftgardenScraper(TENANT).fetch()


@pytest.mark.parametrize("page_id", [
    "https://abeking.softgarden.io/#organization",
    "https://abeking.softgarden.io/about/7/#jobposting",
    "https://127.0.0.1/jobs/7/title/#jobposting",
])
def test_a_page_id_that_names_no_public_job_fails_closed(httpx_mock, page_id: str) -> None:
    row = _job(1)
    del row["url"]
    row["@id"] = page_id
    httpx_mock.add_response(url=FEED_URL, json=_feed([row]))

    with pytest.raises(ScraperError):
        SoftgardenScraper(TENANT).fetch()


def test_untrusted_job_url_fails_closed(httpx_mock) -> None:
    row = _job(1)
    row["url"] = "https://127.0.0.1/jobs/1/title"
    httpx_mock.add_response(url=FEED_URL, json=_feed([row]))

    with pytest.raises(ScraperError, match="not publicly routable"):
        SoftgardenScraper(TENANT).fetch()


def test_trusted_vanity_feed_can_link_to_canonical_softgarden_host(
    httpx_mock,
) -> None:
    row = _job(1)
    row["url"] = "https://canonical.career.softgarden.de/jobs/1/title/"
    httpx_mock.add_response(url=FEED_URL, json=_feed([row]))

    job = SoftgardenScraper(TENANT).fetch()[0]

    assert str(job.url) == (
        "https://canonical.career.softgarden.de/jobs/1/title/"
    )


def test_migrated_feed_can_link_to_stable_legacy_softgarden_job(
    httpx_mock,
) -> None:
    row = _job(1)
    row["url"] = (
        "https://abeking.softgarden.io/job/1/title/"
        "?jobDbPVId=123"
    )
    httpx_mock.add_response(url=FEED_URL, json=_feed([row]))

    job = SoftgardenScraper(TENANT).fetch()[0]

    assert str(job.url) == "https://abeking.softgarden.io/job/1/title/"


def test_feed_can_link_to_public_employer_custom_domain(httpx_mock) -> None:
    row = _job(1)
    row["url"] = (
        "https://karriere.example.com/jobs/1/title/?tracking=123"
    )
    httpx_mock.add_response(url=FEED_URL, json=_feed([row]))

    job = SoftgardenScraper(TENANT).fetch()[0]

    assert str(job.url) == "https://karriere.example.com/jobs/1/title/"


@pytest.mark.parametrize(
    "value",
    [
        "",
        "bad_slug",
        "career.softgarden.de",
        "https://career.softgarden.de/",
        "https://evil.example/",
        "https://abeking.career.softgarden.de/?preview=true",
        "https://user@abeking.career.softgarden.de/",
        "https://abeking.career.softgarden.de:invalid/",
    ],
)
def test_rejects_untrusted_tenant_identifiers(value: str) -> None:
    with pytest.raises(ScraperError):
        SoftgardenScraper(value)


def test_normalizes_trusted_host_and_url() -> None:
    assert _normalize_tenant("ABEKING.career.softgarden.de") == TENANT
    assert (
        _normalize_tenant("https://abeking.career.softgarden.de/jobs/1/title/")
        == TENANT
    )


BOARD = "grohe.softgarden.io"
BOARD_LIST = "https://grohe.softgarden.io/vacancies"
BOARD_PAGE = "https://grohe.softgarden.io/de/vacancies"


def _board(rows: list[tuple[int, str, list[str]]], *, listed: list[int] | None = None) -> str:
    ids = [job_id for job_id, _, _ in rows] if listed is None else listed
    elements = "".join(
        f'<div class="matchElement" id="job_id_{job_id}">'
        f'<div class="matchValue title"><a href="../job/{job_id}/T?jobDbPVId=9&amp;l=de">'
        f"{title}</a></div>"
        '<div class="matchValue jobcategory">Finance</div>'
        '<div class="matchValue ProjectGeoLocationCity">'
        + "".join(f'<span class="location-view-item">{place}</span>' for place in places)
        + "</div></div>"
        for job_id, title, places in rows
    )
    return (
        "<html><head><title>Karriere Board | GROHE</title></head><body>"
        f"<script>var complete_job_id_list = jobs_selected = [{', '.join(map(str, ids))}];</script>"
        '<div class="matchElement matchHeadline"><div class="matchValue title">'
        '<a href="#">Vacancy</a></div></div>'
        f'<div class="outputContainer">{elements}</div></body></html>'
    )


def _posting_page(job_id: int) -> str:
    posting = _job(job_id)
    posting.pop("url")
    posting["employmentType"] = ["PART_TIME"]
    posting["jobLocation"]["address"]["streetAddress"] = "-"
    return (
        '<html><head><script type="application/ld+json">'
        f"{json.dumps(posting)}</script></head><body></body></html>"
    )


def test_board_lists_jobs_and_reads_each_job_page(httpx_mock) -> None:
    httpx_mock.add_response(
        url=BOARD_LIST, status_code=302, headers={"Location": BOARD_PAGE}
    )
    httpx_mock.add_response(
        url=BOARD_PAGE,
        text=_board([(7, "Controller (m/w/d)", ["Düsseldorf,", "Hemer"]), (8, "Monteur", ["Lahr"])]),
    )
    httpx_mock.add_response(url="https://grohe.softgarden.io/job/7?l=de", text=_posting_page(7))
    httpx_mock.add_response(
        url="https://grohe.softgarden.io/job/8?l=de",
        text=(
            '<html><body><ul><li class="job-location">77933 Lahr, Deutschland</li></ul>'
            '<div class="free-text"><p>Montage</p><p>Schichtarbeit</p></div></body></html>'
        ),
    )

    jobs = SoftgardenScraper(BOARD, company_name="Grohe").fetch()

    assert [(j.ats_id, j.title, j.company) for j in jobs] == [
        ("7", "Controller (m/w/d)", "Grohe"),
        ("8", "Monteur", "Grohe"),
    ]
    first, second = jobs
    assert str(first.url) == "https://grohe.softgarden.io/job/7"
    assert first.description == "<p>Build ships with an experienced team.</p>"
    assert first.location == "26725 Emden, Niedersachsen, Deutschland"
    assert first.country_iso == "DE"
    assert first.commitment == "PART_TIME"
    assert first.job_category == "Finance"
    assert second.description == "Montage\nSchichtarbeit"
    assert second.location == "77933 Lahr, Deutschland"
    assert second.country_iso == "DE"


def test_board_without_descriptions_keeps_listed_places_and_title_name(httpx_mock) -> None:
    httpx_mock.add_response(url=BOARD_LIST, text=_board([(7, "Controller", ["Düsseldorf,", "Hemer"])]))

    job = SoftgardenScraper(f"https://{BOARD}/", include_descriptions=False).fetch()[0]

    assert job.company == "GROHE"
    assert job.location == "Düsseldorf; Hemer"
    assert job.description is None


def test_board_that_shows_fewer_jobs_than_it_lists_fails_closed(httpx_mock) -> None:
    httpx_mock.add_response(url=BOARD_LIST, text=_board([(7, "Controller", [])], listed=[7, 9]))

    with pytest.raises(ScraperError, match="lists 2 jobs but shows 1"):
        SoftgardenScraper(BOARD, include_descriptions=False).fetch()


NO_JOBS = (
    '<html><body><div class="job-search-panel"><div class="no-jobs">'
    "<h2>Keine Stellenanzeigen gefunden</h2></div></div></body></html>"
)


def test_board_that_keeps_showing_no_job_is_asked_on_six_connections(httpx_mock, monkeypatch) -> None:
    httpx_mock.add_response(url=BOARD_LIST, text=NO_JOBS, is_reusable=True)
    scraper = SoftgardenScraper(BOARD)
    opened: list[object] = []
    make_fetcher = scraper.make_fetcher
    monkeypatch.setattr(scraper, "make_fetcher", lambda **more: opened.append(more) or make_fetcher(**more))

    assert scraper.fetch() == []
    assert len(httpx_mock.get_requests()) == len(opened) == 6


def test_board_with_one_server_that_shows_no_job_is_read_from_another(httpx_mock) -> None:
    httpx_mock.add_response(url=BOARD_LIST, text=NO_JOBS)
    httpx_mock.add_response(url=BOARD_LIST, text=NO_JOBS)
    httpx_mock.add_response(url=BOARD_LIST, text=_board([(7, "Controller", ["Hemer"])]))

    assert [job.title for job in SoftgardenScraper(BOARD, include_descriptions=False).fetch()] == ["Controller"]


def test_board_with_neither_a_list_nor_the_notice_fails(httpx_mock) -> None:
    httpx_mock.add_response(url=BOARD_LIST, text='<html><body><div class="job-search-panel"></div></body></html>')

    with pytest.raises(ScraperError, match="did not list its jobs"):
        SoftgardenScraper(BOARD).fetch()


def test_board_redirecting_off_its_job_list_is_not_found(httpx_mock) -> None:
    httpx_mock.add_response(
        url=BOARD_LIST, status_code=302, headers={"Location": "https://example.com/de/vacancies"}
    )

    with pytest.raises(CompanyNotFoundError):
        SoftgardenScraper(BOARD).fetch()


def test_missing_board_is_not_found(httpx_mock) -> None:
    httpx_mock.add_response(url=BOARD_LIST, status_code=404, text="<html></html>")

    with pytest.raises(CompanyNotFoundError):
        SoftgardenScraper(BOARD).fetch()


def test_job_page_that_cannot_be_read_keeps_the_listed_job(httpx_mock) -> None:
    httpx_mock.add_response(url=BOARD_LIST, text=_board([(7, "Controller", ["Hemer"])]))
    httpx_mock.add_response(url="https://grohe.softgarden.io/job/7?l=de", status_code=404)

    job = SoftgardenScraper(BOARD).fetch()[0]

    assert job.location == "Hemer"
    assert job.description is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("GROHE.softgarden.io", BOARD),
        ("https://grohe.softgarden.io/de/vacancies", BOARD),
    ],
)
def test_normalizes_softgarden_io_board_hosts(value: str, expected: str) -> None:
    assert _normalize_tenant(value) == expected


@pytest.mark.parametrize(
    "value", ["app.softgarden.io", "softgarden.io", "https://a.b.softgarden.io/"]
)
def test_rejects_softgarden_io_hosts_that_are_no_board(value: str) -> None:
    with pytest.raises(ScraperError):
        SoftgardenScraper(value)


def test_catalogue_row_names_a_board_and_leaves_a_feed_to_name_its_jobs() -> None:
    from ats_scrapers.catalogue import scraper_for

    board = scraper_for(
        {"ats": "softgarden", "name": "Grohe", "slug": BOARD, "url": f"https://{BOARD}/"}
    )
    assert isinstance(board, SoftgardenScraper)
    assert board.company_name == "Grohe"
    assert board.board_host == BOARD
    feed = scraper_for(
        {"ats": "softgarden", "name": "Abeking", "slug": TENANT, "url": f"https://{TENANT}.career.softgarden.de/"}
    )
    assert feed.board_host is None


def test_feed_jobs_keep_their_own_employer_when_given_a_name(httpx_mock) -> None:
    httpx_mock.add_response(url=FEED_URL, json=_feed([_job(1)]))

    job = SoftgardenScraper(TENANT, company_name="Abeking").fetch()[0]

    assert job.company == "ABEKING & RASMUSSEN"
