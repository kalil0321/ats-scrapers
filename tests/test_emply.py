from __future__ import annotations

import csv
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ats_scrapers.exceptions import CompanyNotFoundError, ScraperError
from ats_scrapers.models import ATSType
from ats_scrapers.resolve import resolve_careers_url
from ats_scrapers.scrapers import EmplyScraper
from ats_scrapers.scrapers.base import ScraperRegistry
from ats_scrapers.scrapers.emply import PAGE_SIZE, site_tenant

HOST = "acme.career.emply.com"
LIST = f"https://{HOST}/api/integration/vacancy/get-page"
ROBOTS = f"https://{HOST}/robots.txt"


def _vacancy(short_id: str = "qhm7cd", title: str = "Coordinator til vores Café", **fields: object) -> dict[str, object]:
    vacancy: dict[str, object] = {
        "id": "d9739a27-9768-483b-92cf-25d00b57d306",
        "title": f" {title} ",
        "titleAsUrl": "coordinator-til-vores-cafe",
        "talentPool": False,
        "created": "2026-10-02T09:03:23.2606269Z",
        "published": "2026-10-09T08:47:48.9121579Z",
        "deadline": None,
        "department": "ØRESUNDSLINJEN",
        "location": "Færgevej, 8, 3000, Helsingør",
        "shortId": short_id,
        "translations": [{
            "title": title,
            "content": "<p>Ombord i <strong>caféen</strong>.</p><ul><li>Planlægning</li></ul>",
            "languageKey": "da-DK",
            "factDatas": [
                {"factId": "5bc70e9f", "type": 3, "title": "Kontaktperson", "text": "Jane Doe"},
            ],
        }],
    }
    vacancy.update(fields)
    return vacancy


def _page(httpx_mock, vacancies: list[dict[str, object]], *, total: int | None = None, offset: int = 0) -> None:
    httpx_mock.add_response(
        method="POST",
        url=LIST,
        match_json={
            "count": PAGE_SIZE, "offset": offset, "filters": [], "langCode": None, "searchText": "",
            "sectionId": None, "sortByProjectDataId": "", "sortAscending": False, "light": False,
            "isJobAgent": False, "siteId": None,
        },
        json={"vacancies": vacancies, "count": len(vacancies) if total is None else total},
    )


def _robots(httpx_mock, text: str = "User-agent: *\nAllow: /\n") -> None:
    httpx_mock.add_response(url=ROBOTS, text=text)


def test_registry_resolves_emply() -> None:
    assert ScraperRegistry.get(ATSType.EMPLY) is EmplyScraper


def test_reads_public_vacancy_fields_and_leaves_out_contact_people(httpx_mock) -> None:
    _robots(httpx_mock)
    _page(httpx_mock, [_vacancy()])

    job = EmplyScraper("acme", company_name="Molslinjen").fetch()[0]

    assert job.title == "Coordinator til vores Café"
    assert job.company == "Molslinjen"
    assert job.department == "ØRESUNDSLINJEN"
    assert job.ats_id == "acme/qhm7cd"
    assert str(job.url) == f"https://{HOST}/da/ad/coordinator-til-vores-cafe/qhm7cd"
    assert str(job.apply_url) == f"https://{HOST}/da/apply/coordinator-til-vores-cafe/qhm7cd"
    assert job.location == "Færgevej, 8, 3000, Helsingør"
    assert job.language == "da"
    assert job.posted_at == datetime(2026, 10, 9, 8, 47, 48, tzinfo=UTC)
    assert job.source_created_at == datetime(2026, 10, 2, 9, 3, 23, tzinfo=UTC)
    assert job.description == "Ombord i caféen.\nPlanlægning"
    assert "Jane Doe" not in job.model_dump_json()


def test_open_applications_are_left_out(httpx_mock) -> None:
    _robots(httpx_mock)
    _page(httpx_mock, [_vacancy("aaaa11", "Uopfordret ansøgning", talentPool=True), _vacancy()])

    jobs = EmplyScraper("acme").fetch()

    assert [job.ats_id for job in jobs] == ["acme/qhm7cd"]
    assert jobs[0].company == "acme"


def test_reads_every_page_of_a_long_list(httpx_mock) -> None:
    first = [_vacancy(f"job{n:03d}") for n in range(PAGE_SIZE)]
    _robots(httpx_mock)
    _page(httpx_mock, first, total=PAGE_SIZE + 1)
    _page(httpx_mock, [_vacancy("last01")], total=PAGE_SIZE + 1, offset=PAGE_SIZE)

    jobs = EmplyScraper("acme", include_descriptions=False).fetch()

    assert len(jobs) == PAGE_SIZE + 1
    assert all(job.description is None for job in jobs)


def test_a_list_shorter_than_its_count_fails_closed(httpx_mock) -> None:
    _robots(httpx_mock)
    _page(httpx_mock, [_vacancy()], total=3)
    _page(httpx_mock, [], total=3, offset=1)

    with pytest.raises(ScraperError, match="counts 3 jobs but lists 1"):
        EmplyScraper("acme").fetch()


def test_closed_robots_stops_before_the_list(httpx_mock) -> None:
    _robots(httpx_mock, "User-agent: *\nDisallow: /api/\n")

    with pytest.raises(ScraperError, match=r"robots\.txt"):
        EmplyScraper("acme").fetch()


def test_a_site_without_a_list_is_not_found(httpx_mock) -> None:
    _robots(httpx_mock)
    httpx_mock.add_response(method="POST", url=LIST, status_code=302, headers={"Location": "https://www.paychex.eu/"})

    with pytest.raises(CompanyNotFoundError):
        EmplyScraper("acme").fetch()


@pytest.mark.parametrize(
    "value", ["acme", "ACME.career.emply.com", "https://acme.career.emply.com/da/ledige-stillinger"]
)
def test_takes_a_tenant_host_or_address(value: str) -> None:
    assert site_tenant(value) == "acme"


@pytest.mark.parametrize("value", ["", "acme.example.com", "https://emply.com/", "https://a.b.career.emply.com/"])
def test_rejects_other_hosts(value: str) -> None:
    with pytest.raises(ScraperError):
        site_tenant(value)


def test_resolves_a_career_site_address() -> None:
    resolved = resolve_careers_url("https://molslinjen.career.emply.com/da/ledige-stillinger")

    assert resolved is not None
    assert (resolved.ats, resolved.slug) == (ATSType.EMPLY, "molslinjen")


def test_catalogue_rows_use_the_tenant_and_its_site() -> None:
    with Path("ats-companies/emply.csv").open(newline="") as handle:
        rows = list(csv.DictReader(handle))

    assert rows
    assert [row["name"] for row in rows] == sorted((row["name"] for row in rows), key=str.casefold)
    assert all(row["url"] == f"https://{row['slug']}.career.emply.com" for row in rows)
