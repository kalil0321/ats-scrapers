from __future__ import annotations

import csv
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ats_scrapers.exceptions import CompanyNotFoundError, ScraperError
from ats_scrapers.models import ATSType, JobLocation
from ats_scrapers.resolve import resolve_careers_url
from ats_scrapers.scrapers import DvinciScraper
from ats_scrapers.scrapers.base import ScraperRegistry

HOST = "acme.dvinci-hr.com"
LIST = f"https://{HOST}/jobPublication/list.json"
ROBOTS = f"https://{HOST}/robots.txt"


def _publication(number: int = 41, title: str = "Industriemechaniker (m/w/d)", **fields: object) -> dict[str, object]:
    publication: dict[str, object] = {
        "id": 900 + number,
        "language": "de",
        "position": f" {title} ",
        "jobPublicationURL": f"https://{HOST}/de/jobs/{900 + number}/industriemechaniker",
        "applicationFormURL": f"https://{HOST}/de/jobs/{900 + number}/apply",
        "startDate": "2026-11-22T23:00Z",
        "endDate": "2027-03-31T21:59:59.999Z",
        "introduction": "<p>Old text</p>",
        "renderedContent": {
            "introduction": {"body": "<p>Wir bauen <b>Maschinen</b>.</p>", "headline": None},
            "tasks": {"body": "<ul><li>Montage</li></ul>", "headline": "Aufgaben"},
            "profile": {"body": "", "headline": "Profil"},
            "contact": {"body": "<address>Ms Jane Doe, +49 1</address>", "headline": "Apply now!"},
        },
        "jobOpening": {
            "id": number,
            "reference": "1051670",
            "department": "Produktion",
            "categories": [{"id": 23, "name": "Ausbildung"}],
            "workingTimes": [{"id": 1, "internalName": "FULL_TIME", "name": "Full-time"}],
            "locations": [{
                "id": "BOPPARD", "name": "Headquarter (Boppard)", "country": {"name": "Germany", "isoA2": "DE"},
                "address": {"city": "Boppard", "zipCode": "56154", "country": {"name": "Germany", "isoA2": "DE"}},
            }],
            "createdDate": "2026-03-17T13:43:55.171Z",
            "company": {"id": 2, "name": "Acme GmbH"},
            "salaryRange": "3.000,00 bis 3.400,00 EUR brutto pro Monat",
            "salary": {"currency": "EUR", "value": {"minValue": 3000.0, "maxValue": 3400.0, "unitText": "MONTH"}},
            "responsibleUser": {"firstName": "Jane", "lastName": "Doe", "email": "jane@acme.example"},
        },
    }
    publication.update(fields)
    return publication


def _site(httpx_mock, *publications: dict[str, object], robots: str = "User-agent: *\nAllow: /\n") -> None:
    httpx_mock.add_response(url=ROBOTS, text=robots)
    httpx_mock.add_response(url=LIST, json=list(publications))


def test_registry_and_addresses_resolve_dvinci() -> None:
    assert ScraperRegistry.get(ATSType.DVINCI) is DvinciScraper
    for url, host in (
        (f"https://{HOST}/de/jobs/941/industriemechaniker", HOST),
        ("https://bomag.dvinci.de/en/jobs", "bomag.dvinci.de"),
    ):
        resolved = resolve_careers_url(url)
        assert resolved is not None
        assert (resolved.ats, resolved.slug) == (ATSType.DVINCI, host)
    for url in ("https://www.dvinci.de/", "https://dvinci-hr.com/", "https://a.b.dvinci-hr.com/"):
        assert resolve_careers_url(url) is None


@pytest.mark.parametrize("slug", [HOST, f" {HOST.upper()} ", f"https://{HOST}/de/jobs", f"{HOST}/de/jobs/941/x"])
def test_reads_the_host_from_a_slug(slug: str) -> None:
    scraper = DvinciScraper(slug)
    assert scraper.company_slug == HOST
    assert scraper.list_url == LIST


@pytest.mark.parametrize(
    "slug", ["", "acme", "dvinci.de", "www.dvinci.de", "https://127.0.0.1/x", "https://user@acme.dvinci.de", "localhost"],
)
def test_rejects_a_slug_that_names_no_site(slug: str) -> None:
    with pytest.raises(ScraperError):
        DvinciScraper(slug)


def test_reads_a_site(httpx_mock) -> None:
    _site(httpx_mock, _publication(), _publication(
        42, "Werkstudent IT", language="en",
        jobOpening={
            "id": 42, "workingTimes": [{"internalName": "FULL_TIME"}, {"internalName": "PART_TIME"}],
            "locations": [
                {"name": "Berlin", "country": {"isoA2": "DE"}, "address": {"city": "Berlin"}},
                {"name": "Wien", "address": {"city": "Wien", "country": {"isoA2": "AT"}}},
            ],
        },
        renderedContent=None, tasks="<p>Code</p>", startDate="2026-11-22",
    ))

    first, second = DvinciScraper(HOST).fetch()

    assert (first.global_id, first.title, first.company) == ("dvinci:acme.dvinci-hr.com/41", "Industriemechaniker (m/w/d)", "Acme GmbH")
    assert str(first.url) == f"https://{HOST}/de/jobs/941/industriemechaniker"
    assert str(first.apply_url) == f"https://{HOST}/de/jobs/941/apply"
    assert (first.location, first.country_iso) == ("Headquarter (Boppard)", "DE")
    assert first.locations == [JobLocation(label="Headquarter (Boppard)", city="Boppard", country_iso="DE")]
    assert (first.department, first.requisition_id, first.job_category, first.employment_type) == (
        "Produktion", "1051670", "Ausbildung", "FULL_TIME",
    )
    assert (first.salary_min, first.salary_max, first.salary_currency, first.salary_period) == (3000.0, 3400.0, "EUR", "MONTH")
    assert first.salary_summary == "3.000,00 bis 3.400,00 EUR brutto pro Monat"
    assert first.posted_at == datetime(2026, 11, 22, 23, 0, tzinfo=UTC)
    assert first.source_created_at == datetime(2026, 3, 17, 13, 43, 55, 171000, tzinfo=UTC)
    assert first.language == "de"
    assert first.description == "Wir bauen Maschinen.\n\nAufgaben\nMontage"
    assert "Doe" not in first.model_dump_json()
    assert second.locations == [
        JobLocation(label="Berlin", city="Berlin", country_iso="DE"), JobLocation(label="Wien", city="Wien", country_iso="AT"),
    ]
    assert (second.location, second.employment_type) == ("Berlin; Wien", None)
    assert (second.description, second.posted_at, second.language) == ("Old text\n\nCode", None, "en")
    assert (second.company, second.salary_min) == (HOST, None)
    assert len(httpx_mock.get_requests()) == 2


def test_the_catalog_name_comes_first_and_descriptions_can_be_left_out(httpx_mock) -> None:
    _site(httpx_mock, _publication())

    (job,) = DvinciScraper(HOST, company_name=" Acme  Group ", include_descriptions=False).fetch()

    assert (job.company, job.description) == ("Acme Group", None)


def test_a_job_published_in_two_languages_is_one_job(httpx_mock) -> None:
    english = _publication(title="Industrial mechanic", language="en", id=1999)
    english["jobPublicationURL"] = f"https://{HOST}/en/jobs/1999/industrial-mechanic"
    _site(httpx_mock, _publication(), english)

    (job,) = DvinciScraper(HOST).fetch()

    assert job.title == "Industriemechaniker (m/w/d)"


def test_leaves_out_jobs_that_cannot_be_read(httpx_mock) -> None:
    _site(
        httpx_mock,
        _publication(),
        _publication(43, title=" "),
        _publication(44, jobPublicationURL="https://elsewhere.example/de/jobs/944/x"),
        _publication(45, jobPublicationURL="http://acme.dvinci-hr.com/de/jobs/945/x"),
        "not a job",
    )

    assert [job.ats_id for job in DvinciScraper(HOST).fetch()] == ["acme.dvinci-hr.com/41"]


def test_a_site_whose_robots_txt_closes_the_list_is_not_read(httpx_mock) -> None:
    httpx_mock.add_response(url=ROBOTS, text="User-agent: *\nDisallow: /\n")

    with pytest.raises(ScraperError, match=r"robots\.txt"):
        DvinciScraper(HOST).fetch()
    (request,) = httpx_mock.get_requests()
    assert "text/plain" in request.headers["Accept"]


@pytest.mark.parametrize("answer", [{"status_code": 404}, {"status_code": 302, "headers": {"Location": "https://www.dvinci.de/"}}])
def test_a_host_without_a_job_list_is_not_found(httpx_mock, answer: dict[str, object]) -> None:
    httpx_mock.add_response(url=ROBOTS, status_code=404)
    httpx_mock.add_response(url=LIST, **answer)

    with pytest.raises(CompanyNotFoundError):
        DvinciScraper(HOST).fetch()


def test_a_site_without_jobs_has_none(httpx_mock) -> None:
    _site(httpx_mock)

    assert DvinciScraper(HOST).fetch() == []


@pytest.mark.parametrize("body", ["<html>Wartung</html>", '{"jobs": []}'])
def test_a_list_that_is_not_a_job_list_fails(httpx_mock, body: str) -> None:
    httpx_mock.add_response(url=ROBOTS, status_code=404)
    httpx_mock.add_response(url=LIST, text=body)

    with pytest.raises(ScraperError, match=r"d\.vinci job list"):
        DvinciScraper(HOST).fetch()


def test_a_list_whose_jobs_cannot_be_read_fails(httpx_mock) -> None:
    _site(httpx_mock, _publication(title=""), _publication(43, jobPublicationURL=None))

    with pytest.raises(ScraperError, match="none could be read"):
        DvinciScraper(HOST).fetch()


def test_catalog_lists_each_site_once_by_its_host() -> None:
    with Path("ats-companies/dvinci.csv").open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))

    assert rows
    assert len({row["slug"] for row in rows}) == len(rows)
    names = [row["name"] for row in rows]
    assert names == sorted(names, key=str.casefold)
    for row in rows:
        assert row["name"].strip() == row["name"] != ""
        assert row["url"] == f"https://{row['slug']}"
        assert DvinciScraper(row["url"]).company_slug == row["slug"]
