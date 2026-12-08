from __future__ import annotations

import json
import logging
import re
import socket
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from ats_scrapers.exceptions import (
    CompanyNotFoundError,
    DetailFetchError,
    PostingClosedError,
    ScraperError,
)
from ats_scrapers.models import ATSType, JobLocation
from ats_scrapers.resolve import resolve_careers_url
from ats_scrapers.scrapers import RexxScraper, rexx
from ats_scrapers.scrapers.base import ScraperRegistry

FIXTURES = Path(__file__).parent / "fixtures" / "rexx"
SITE = "https://karriere.example-gmbh.de"
LIST = f"{SITE}/vacancies/ajax/xml_http_vacancy_load_requests.php?f=load_vacancy_xhr&p0=100"
JOB_PAGE = f"{SITE}/Controller-mwd-InsurTech-de-j14380.html"


def _item(job_id: str, title: str, *, slug: str | None = None, **fields: object) -> dict[str, object]:
    slug = slug or re.sub(r"[^A-Za-z0-9]+", "-", title).strip("-")
    item: dict[str, object] = {
        "stellen_id": job_id,
        "job_kategorie": "Finanzwesen",
        "stellenbezeichnung": title,
        "sprache": "de",
        "stellenbezeichnungen": title,
        "abteilung": "Finanzen",
        "location_ids": "82",
        "country_str": "Frankfurt",
        "land_string": "Deutschland",
        "region_string": "Hessen",
        "valid_until": "2027-06-30",
        "valid_from": "2026-11-02",
        "Kennziffer": "",
        "job_location_type": "hybrid",
        "publish_date": "2026-11-02 09:14:00",
        "url": job_id,
        "job_plh": (
            f"<article class=\"joboffer_container\" onclick=\"window.location.href='{SITE}/{slug}-de-j{job_id}.html'\">"
            f'<a target="_self" href="{SITE}/{slug}-de-j{job_id}.html?sid=3acaa110968bb74ca8e6b3ab6d353818">'
            f"{title}</a></article>"
        ),
    }
    item.update(fields)
    return item


def _list(items: list[dict[str, object]], count: int | None = None) -> str:
    return json.dumps({
        "items": items,
        "countitems": len(items) if count is None else count,
        "next_page": 101,
    })


def _posting(**fields: object) -> str:
    posting = {
        "@context": "http://schema.org",
        "@type": "JobPosting",
        "title": "Controller (m/w/d), InsurTech",
        "description": "<h2></h2><p>Du arbeitest gerne mit Zahlen.</p>",
        "responsibilities": "<ul><li>Umsatzreporting</li></ul>",
        "qualifications": "<ul><li>Studium mit Schwerpunkt Finance</li></ul>",
        "jobBenefits": "<ul><li>Office in Frankfurt</li></ul>",
        "datePosted": "2026-11-02",
        "validThrough": "2027-06-01",
        "employmentType": "FULL_TIME",
        "hiringOrganization": {"@type": "Organization", "name": "Nordwerk GmbH Jobportal"},
        "jobLocation": {
            "@type": "Place",
            "address": {
                "@type": "PostalAddress", "streetAddress": "Speicherstraße 55",
                "addressLocality": "Frankfurt", "addressRegion": "Hessen",
                "postalCode": "60327", "addressCountry": "DE",
            },
        },
        **fields,
    }
    return (
        '<html><head><script type="application/ld+json">'
        f"{json.dumps(posting)}</script></head><body></body></html>"
    )


def test_registry_and_address_resolve_rexx() -> None:
    assert ScraperRegistry.get(ATSType.REXX) is RexxScraper
    resolved = resolve_careers_url("https://acme-portal.rexx-systems.com/Controller-mwd-de-j12.html")
    assert resolved is not None
    assert (resolved.ats, resolved.slug) == (ATSType.REXX, "https://acme-portal.rexx-systems.com")
    assert resolve_careers_url("https://www.rexx-systems.com/") is None
    assert resolve_careers_url("https://a.b.rexx-systems.com/") is None


@pytest.mark.parametrize(
    "slug", ["karriere.example-gmbh.de", "https://karriere.example-gmbh.de/", "https://Karriere.Example-GmbH.de/stellenangebote.html"],
)
def test_a_portal_is_named_by_its_address_or_host(slug: str) -> None:
    scraper = RexxScraper(slug)

    assert scraper.host == "karriere.example-gmbh.de"
    assert scraper.company_slug == SITE


@pytest.mark.parametrize(
    "slug",
    [
        "",
        "https://localhost/",
        "https://10.0.0.1/",
        "https://8.8.8.8/",
        "https://[2606:4700:4700::1111]/",
        "https://user:secret@karriere.example-gmbh.de/",
        "ftp://karriere.example-gmbh.de/",
        "http://karriere.example-gmbh.de/",
        "https://karriere.example-gmbh.de:8443/",
        "https://www.rexx-systems.com/",
    ],
)
def test_a_portal_address_must_be_a_public_https_host(slug: str) -> None:
    with pytest.raises(ScraperError):
        RexxScraper(slug)


def test_reads_the_list(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=_list([
        _item("14380", "Controller (m/w/d), InsurTech", slug="Controller-mwd-InsurTech", Kennziffer="FIN-12"),
        _item("14321", "Fullstack Developer (m/w/d)", country_str="München", region_string="Bayern",
              job_location_type="remote", valid_until="0000-00-00"),
    ]))

    first, second = RexxScraper(SITE, company_name="Example GmbH", include_descriptions=False).fetch()

    assert first.global_id == "rexx:karriere.example-gmbh.de/14380"
    assert str(first.url) == JOB_PAGE
    assert (first.title, first.company, first.location) == (
        "Controller (m/w/d), InsurTech", "Example GmbH", "Frankfurt",
    )
    assert first.locations == [
        JobLocation(label="Frankfurt", city="Frankfurt", region="Hessen", country_iso="DE"),
    ]
    assert first.country_iso == "DE"
    assert (first.department, first.job_category, first.requisition_id) == ("Finanzen", "Finanzwesen", "FIN-12")
    assert first.workplace_type == "hybrid"
    assert first.posted_at == datetime(2026, 11, 2, tzinfo=UTC)
    assert first.application_deadline == datetime(2027, 6, 30, tzinfo=UTC)
    assert first.language == "de"
    assert first.description is None
    assert second.ats_id == "karriere.example-gmbh.de/14321"
    assert (second.location, second.workplace_type, second.is_remote) == ("München", "remote", True)
    assert second.application_deadline is None
    assert second.requisition_id is None
    assert len(httpx_mock.get_requests()) == 1


def test_reads_a_recorded_list(httpx_mock) -> None:
    host = "jobs.example-ag.com"
    httpx_mock.add_response(
        url=f"https://{host}/vacancies/ajax/xml_http_vacancy_load_requests.php?f=load_vacancy_xhr&p0=100",
        text=(FIXTURES / "list.json").read_text(encoding="utf-8"),
    )

    jobs = RexxScraper(host, include_descriptions=False).fetch()

    assert [job.ats_id for job in jobs] == [f"{host}/1397", f"{host}/1307"]
    first = jobs[0]
    assert str(first.url) == f"https://{host}/Junior-Operations-Engineer-de-j1397.html"
    assert first.title == "(Junior) Operations Engineer"
    assert first.company == host
    assert (first.location, first.country_iso) == ("Graz", "AT")
    assert first.locations == [JobLocation(label="Graz", city="Graz", region="Steiermark", country_iso="AT")]
    assert first.posted_at == datetime(2026, 12, 3, tzinfo=UTC)
    assert jobs[1].requisition_id == "09/2026"
    assert jobs[1].country_iso == "DE"


def test_a_job_in_several_languages_has_no_single_language(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=_list([
        _item("1", "Data Scientist (m/w/d)", sprache="de*+#+*eng"),
        _item("2", "Patent Specialist (m/f/d)", sprache="eng"),
    ]))

    first, second = RexxScraper(SITE, include_descriptions=False).fetch()

    assert first.language is None
    assert second.language == "en"


def test_a_job_in_several_places_has_each_town(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=_list([
        _item("1", "Monteur (m/w/d)", location_ids="42,43", country_str="Dresden, Halle",
              region_string="Sachsen, Sachsen-Anhalt", land_id="1"),
        _item("2", "Vertrieb (m/w/d)", location_ids="12,61", country_str="Graz, München",
              region_string="Steiermark, Bayern", land_string="Österreich, Deutschland", land_id="2,1"),
        _item("3", "Technik (m/w/d)", location_ids="12,14,15", country_str="Graz, Wien"),
    ]))

    first, second, third = RexxScraper(SITE, include_descriptions=False).fetch()

    assert first.location == "Dresden, Halle"
    assert first.locations == [
        JobLocation(label="Dresden", city="Dresden", country_iso="DE"),
        JobLocation(label="Halle", city="Halle", country_iso="DE"),
    ]
    assert first.country_iso == "DE"
    assert second.locations == [
        JobLocation(label="Graz", city="Graz"), JobLocation(label="München", city="München"),
    ]
    assert second.country_iso is None
    # Towns that do not match the places counted stay one label.
    assert third.locations == [JobLocation(label="Graz, Wien")]


def test_reads_more_pages_when_the_portal_answers_fewer_jobs_than_it_counts(httpx_mock) -> None:
    items = [_item(str(n), f"Job {n}") for n in range(1, 6)]
    httpx_mock.add_response(url=LIST, text=_list(items[:2], count=5))
    httpx_mock.add_response(
        url=LIST.replace("p0=100", "p0=251"), text=_list(items, count=5),
    )

    jobs = RexxScraper(SITE, include_descriptions=False).fetch()

    assert [job.ats_id.rsplit("/", 1)[1] for job in jobs if job.ats_id] == ["1", "2", "3", "4", "5"]


def test_a_list_cut_short_fails(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=_list([_item("1", "A")], count=3))
    httpx_mock.add_response(url=LIST.replace("p0=100", "p0=301"), text=_list([_item("1", "A")], count=3))

    with pytest.raises(ScraperError, match="lists 3 jobs and answers fewer"):
        RexxScraper(SITE).fetch()


def test_leaves_out_open_applications_and_unreadable_entries(httpx_mock, caplog) -> None:
    httpx_mock.add_response(url=LIST, text=_list([
        _item("1", "Initiativbewerbung (m/w/d)"),
        _item("2", "Elektriker (m/w/d)"),
        _item("3", "Ohne Seite", job_plh="<article>Ohne Seite</article>"),
        _item("4", "Andere Nummer", job_plh=f'<a href="{SITE}/Andere-Nummer-de-j5.html">x</a>'),
        _item("6", "Kein Job", job_plh=f'<a href="{SITE}/Initiativstelle-de-f6.html">x</a>'),
        _item("x7", "Keine Nummer"),
        _item("8", "   "),
        "not an item",
    ]))

    with caplog.at_level(logging.WARNING, logger="ats_scrapers.scrapers.rexx"):
        jobs = RexxScraper(SITE, include_descriptions=False).fetch()

    assert [job.ats_id for job in jobs] == ["karriere.example-gmbh.de/2"]
    assert "lists 6 jobs that cannot be read" in caplog.text


def test_a_portal_shown_on_the_employers_site_is_read_on_its_own_host(httpx_mock) -> None:
    # The list links the job on the employer's site; the portal serves the same page.
    httpx_mock.add_response(url=LIST, text=_list([
        _item("616", "Account Manager (m/w/d)", job_plh=(
            '<a href="https://www.example-gmbh.de/jobs/Account-Manager-mwd-de-j616.html">Account Manager</a>'
        )),
    ]))
    httpx_mock.add_response(url=f"{SITE}/Account-Manager-mwd-de-j616.html", text=_posting())

    [job] = RexxScraper(SITE).fetch()

    assert str(job.url) == f"{SITE}/Account-Manager-mwd-de-j616.html"
    assert job.description is not None
    assert {request.url.host for request in httpx_mock.get_requests()} == {"karriere.example-gmbh.de"}


def test_keeps_a_job_listed_twice_once(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=_list([_item("1", "A"), _item("1", "A"), _item("2", "B")]))

    jobs = RexxScraper(SITE, include_descriptions=False).fetch()

    assert [job.ats_id for job in jobs] == ["karriere.example-gmbh.de/1", "karriere.example-gmbh.de/2"]


def test_an_empty_portal_has_no_jobs(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=_list([]))

    assert RexxScraper(SITE).fetch() == []


def test_a_list_whose_jobs_cannot_be_read_fails(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=_list([_item("1", "A", job_plh="<article>A</article>")]))

    with pytest.raises(ScraperError, match="none could be read"):
        RexxScraper(SITE).fetch()


def test_a_portal_without_the_list_is_not_found(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, status_code=404, text="<title>404 Not Found</title>")

    with pytest.raises(CompanyNotFoundError):
        RexxScraper(SITE).fetch()


@pytest.mark.parametrize(
    "body",
    ["<html>Wartungsarbeiten</html>", "[]", '{"items": {}, "countitems": 1}', '{"items": [], "countitems": "x"}'],
)
def test_an_answer_that_is_not_a_list_fails(httpx_mock, body: str) -> None:
    httpx_mock.add_response(url=LIST, text=body)

    with pytest.raises(ScraperError):
        RexxScraper(SITE).fetch()


def test_a_portal_host_that_does_not_resolve_is_not_found(httpx_mock) -> None:
    try:
        raise httpx.ConnectError("connect failed") from socket.gaierror(
            socket.EAI_NONAME, "Name or service not known"
        )
    except httpx.ConnectError as exc:
        httpx_mock.add_exception(exc, url=LIST, is_reusable=True)

    with pytest.raises(CompanyNotFoundError, match="does not resolve"):
        RexxScraper(SITE).fetch()


def test_follows_a_redirect_on_the_portal_host(httpx_mock) -> None:
    target = f"{SITE}/de/vacancies/ajax/xml_http_vacancy_load_requests.php?f=load_vacancy_xhr&p0=100"
    httpx_mock.add_response(url=LIST, status_code=301, headers={"Location": target})
    httpx_mock.add_response(url=target, text=_list([_item("1", "A")]))

    [job] = RexxScraper(SITE, include_descriptions=False).fetch()

    assert job.ats_id == "karriere.example-gmbh.de/1"


@pytest.mark.parametrize(
    "location",
    ["https://www.other-company.de/karriere", "http://169.254.169.254/latest/meta-data", "http://karriere.example-gmbh.de/", ""],
)
def test_a_redirect_off_the_portal_host_is_a_portal_that_moved(httpx_mock, location: str) -> None:
    httpx_mock.add_response(url=LIST, status_code=302, headers={"Location": location} if location else {})

    with pytest.raises(CompanyNotFoundError, match="redirects to"):
        RexxScraper(SITE).fetch()


def test_reads_the_posting_from_the_job_page(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=_list([_item("14380", "Controller (m/w/d), InsurTech", slug="Controller-mwd-InsurTech")]))
    httpx_mock.add_response(url=JOB_PAGE, text=_posting())

    [job] = RexxScraper(SITE).fetch()

    assert job.description == (
        "Du arbeitest gerne mit Zahlen.\nUmsatzreporting\nStudium mit Schwerpunkt Finance\nOffice in Frankfurt"
    )
    assert job.company == "Nordwerk GmbH"
    assert job.employment_type == "FULL_TIME"
    assert job.posted_at == datetime(2026, 11, 2, tzinfo=UTC)
    # The page cuts the publication's end to a few months ahead; the list has it whole.
    assert job.application_deadline == datetime(2027, 6, 30, tzinfo=UTC)
    assert job.location == "Frankfurt"
    assert job.locations == [JobLocation(label="Frankfurt", city="Frankfurt", region="Hessen", country_iso="DE")]
    assert job.raw == {"postal_code": "60327"}


def test_reads_a_recorded_job_page(httpx_mock) -> None:
    host = "jobs.example-ag.com"
    url = f"https://{host}/Junior-Operations-Engineer-de-j1397.html"
    httpx_mock.add_response(
        url=f"https://{host}/vacancies/ajax/xml_http_vacancy_load_requests.php?f=load_vacancy_xhr&p0=100",
        text=(FIXTURES / "list.json").read_text(encoding="utf-8"),
    )
    httpx_mock.add_response(url=url, text=(FIXTURES / "job.html").read_text(encoding="utf-8"))
    httpx_mock.add_response(url=f"https://{host}/Key-Account-Manager-mwd-de-j1307.html", status_code=410)

    # The second job's page answers 410: the job is closed.
    [first] = RexxScraper(host, company_name="Example AG").fetch()

    assert first.description is not None
    assert first.description.startswith("(Junior) Operations Engineer (m/w/d)\nAls einer der führenden")
    # The description holds the other sections already: none is added twice.
    assert first.description.count("Abgeschlossene IT-Ausbildung") == 1
    assert first.description.count("verantwortungsvolle Tätigkeit") == 1
    assert first.employment_type == "FULL_TIME"
    assert first.raw == {"postal_code": "8055"}
    assert first.posted_at == datetime(2026, 12, 3, tzinfo=UTC)
    # A company's legal name on the posting names the employer of that job.
    assert first.company == "ACP Group AG"


@pytest.mark.parametrize(
    ("posted", "expected"),
    [
        ("Nordwerk Logistik GmbH", "Nordwerk Logistik GmbH"),
        ("Nordwerk Gruppe Jobportal", "Nordwerk Gruppe"),
        ("Muster", "Nordwerk Gruppe"),
        ("RH Stellenangebote", "Nordwerk Gruppe"),
    ],
)
def test_the_callers_name_gives_way_only_to_a_legal_name(httpx_mock, posted: str, expected: str) -> None:
    httpx_mock.add_response(url=LIST, text=_list([_item("1", "A")]))
    httpx_mock.add_response(url=f"{SITE}/A-de-j1.html", text=_posting(
        hiringOrganization={"@type": "Organization", "name": posted},
    ))

    [job] = RexxScraper(SITE, company_name="Nordwerk Gruppe").fetch()

    assert job.company == expected


def test_the_portal_names_the_employer_when_the_caller_does_not(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=_list([_item("1", "A"), _item("2", "B")]))
    httpx_mock.add_response(url=f"{SITE}/A-de-j1.html", text=_posting())
    httpx_mock.add_response(url=f"{SITE}/B-de-j2.html", text=_posting(hiringOrganization={
        "@type": "Organization",
        "name": "Die Example GmbH ist ein namhafter Hersteller von Verbindungstechnik für Elektrotechnik und Heizung.",
    }))

    first, second = RexxScraper(SITE).fetch()

    assert first.company == "Nordwerk GmbH"
    assert second.company == "karriere.example-gmbh.de"


def test_adds_a_section_the_description_does_not_hold(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=_list([_item("1", "A")]))
    httpx_mock.add_response(url=f"{SITE}/A-de-j1.html", text=_posting())

    [job] = RexxScraper(SITE).fetch()

    assert job.description == (
        "Du arbeitest gerne mit Zahlen.\nUmsatzreporting\nStudium mit Schwerpunkt Finance\nOffice in Frankfurt"
    )


def test_keeps_a_section_whose_text_is_only_part_of_a_line(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=_list([_item("1", "A")]))
    httpx_mock.add_response(url=f"{SITE}/A-de-j1.html", text=_posting(
        description="<p>Du arbeitest im Vertrieb mit Kunden.</p>", responsibilities="<p>Vertrieb</p>",
        qualifications="<p>Du arbeitest im Vertrieb mit Kunden.</p>", jobBenefits=None,
    ))

    [job] = RexxScraper(SITE).fetch()

    assert job.description == "Du arbeitest im Vertrieb mit Kunden.\nVertrieb"


def test_reads_a_country_given_by_its_name(httpx_mock) -> None:
    places = [
        {"@type": "Place", "address": {"addressLocality": "Berlin", "addressCountry": "Germany"}},
        {"@type": "Place", "address": {"addressLocality": "Wien", "addressCountry": {"@type": "Country", "name": "Österreich"}}},
    ]
    httpx_mock.add_response(url=LIST, text=_list([_item("1", "A")]))
    httpx_mock.add_response(url=f"{SITE}/A-de-j1.html", text=_posting(jobLocation=places))

    [job] = RexxScraper(SITE).fetch()

    assert [(place.city, place.country_iso) for place in job.locations or []] == [("Berlin", "DE"), ("Wien", "AT")]
    # The list gave Germany; the page's places are in two countries.
    assert job.country_iso is None


@pytest.mark.parametrize(("country", "code"), [("UK", "GB"), ("Atlantis", None)])
def test_a_known_and_another_country_make_no_single_country(httpx_mock, country, code) -> None:
    places = [
        {"@type": "Place", "address": {"addressLocality": "Berlin", "addressCountry": "DE"}},
        {"@type": "Place", "address": {"addressLocality": "London", "addressCountry": country}},
    ]
    httpx_mock.add_response(url=LIST, text=_list([_item("1", "A")]))
    httpx_mock.add_response(url=f"{SITE}/A-de-j1.html", text=_posting(jobLocation=places))

    [job] = RexxScraper(SITE).fetch()

    assert [place.country_iso for place in job.locations or []] == ["DE", code]
    assert job.country_iso is None


def test_get_details_keeps_no_type_the_posting_no_longer_gives_alone(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=_list([_item("1", "A")]))
    httpx_mock.add_response(url=f"{SITE}/A-de-j1.html", text=_posting(employmentType=["FULL_TIME", "PART_TIME"]))
    scraper = RexxScraper(SITE, include_descriptions=False)
    [job] = scraper.fetch()

    detail = scraper.get_details(job.model_copy(update={"employment_type": "FULL_TIME"}))

    assert detail.employment_type is None


def test_a_job_whose_page_answers_410_is_closed(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=_list([_item("1", "A"), _item("2", "B")]))
    httpx_mock.add_response(url=f"{SITE}/A-de-j1.html", text=_posting())
    httpx_mock.add_response(url=f"{SITE}/B-de-j2.html", status_code=410)

    assert [job.ats_id for job in RexxScraper(SITE).fetch()] == ["karriere.example-gmbh.de/1"]


def test_a_redirect_with_a_bad_port_is_not_followed(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=_list([_item("1", "A")]))
    httpx_mock.add_response(url=f"{SITE}/A-de-j1.html", status_code=302, headers={"Location": f"{SITE}:99999/x"})

    [job] = RexxScraper(SITE).fetch()

    assert job.description is None


def test_get_description_reads_no_page_of_another_host(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=_list([_item("1", "A")]))
    scraper = RexxScraper(SITE, include_descriptions=False)
    [job] = scraper.fetch()

    for url in ("http://169.254.169.254/latest/meta-data/", "https://evil.example/A-de-j1.html"):
        assert scraper.get_description(job.model_copy(update={"url": url})) is None
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.parametrize("status", [404, 500])
def test_a_job_page_that_cannot_be_read_leaves_the_job_as_listed(httpx_mock, caplog, status: int, monkeypatch) -> None:
    monkeypatch.setattr("ats_scrapers.fetch.DEFAULT_RETRIES", 1)
    httpx_mock.add_response(url=LIST, text=_list([_item("14380", "Controller (m/w/d), InsurTech", slug="Controller-mwd-InsurTech")]))
    httpx_mock.add_response(url=JOB_PAGE, status_code=status)

    with caplog.at_level(logging.WARNING, logger="ats_scrapers.scrapers.rexx"):
        [job] = RexxScraper(SITE).fetch()

    assert job.description is None
    assert job.title == "Controller (m/w/d), InsurTech"
    assert "rexx job page" in caplog.text


def test_a_job_page_moved_off_the_host_is_not_followed(httpx_mock, caplog) -> None:
    httpx_mock.add_response(url=LIST, text=_list([_item("14380", "Controller (m/w/d), InsurTech", slug="Controller-mwd-InsurTech")]))
    httpx_mock.add_response(url=JOB_PAGE, status_code=302, headers={"Location": "https://www.example.com/"})

    with caplog.at_level(logging.WARNING, logger="ats_scrapers.scrapers.rexx"):
        [job] = RexxScraper(SITE).fetch()

    assert job.description is None
    assert len(httpx_mock.get_requests()) == 2


def test_get_description_fills_the_job_from_its_page(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=_list([_item("14380", "Controller (m/w/d), InsurTech", slug="Controller-mwd-InsurTech")]))
    httpx_mock.add_response(url=JOB_PAGE, text=_posting())
    scraper = RexxScraper(SITE, include_descriptions=False)
    [job] = scraper.fetch()

    assert scraper.get_description(job) is not None
    assert job.employment_type == "FULL_TIME"


def test_get_description_is_none_when_the_page_cannot_be_read(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=_list([_item("14380", "Controller (m/w/d), InsurTech", slug="Controller-mwd-InsurTech")]))
    httpx_mock.add_response(url=JOB_PAGE, status_code=410)
    scraper = RexxScraper(SITE, include_descriptions=False)
    [job] = scraper.fetch()

    assert scraper.get_description(job) is None


def test_get_details_returns_a_filled_copy(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=_list([_item("14380", "Controller (m/w/d), InsurTech", slug="Controller-mwd-InsurTech")]))
    httpx_mock.add_response(url=JOB_PAGE, text=_posting())
    scraper = RexxScraper(SITE, company_name="Example GmbH", include_descriptions=False)
    [job] = scraper.fetch()

    detail = scraper.get_details(job)

    assert job.description is None
    assert detail.description is not None
    assert detail.employment_type == "FULL_TIME"
    assert detail.ats_id == job.ats_id
    request = httpx_mock.get_requests()[-1]
    assert request.headers["User-Agent"] == "Mozilla/5.0"


def test_get_details_reports_a_closed_posting(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=_list([_item("14380", "Controller (m/w/d), InsurTech", slug="Controller-mwd-InsurTech")]))
    httpx_mock.add_response(url=JOB_PAGE, status_code=410, text="<title>Example</title>")
    scraper = RexxScraper(SITE, include_descriptions=False)
    [job] = scraper.fetch()

    with pytest.raises(PostingClosedError):
        scraper.get_details(job)


@pytest.mark.parametrize(
    ("status", "body", "headers"),
    [
        (500, "error", {}),
        (200, "<html>Kein Posting</html>", {}),
        (302, "", {"Location": "https://www.example.com/"}),
    ],
)
def test_get_details_reports_an_answer_that_is_not_the_posting(
    httpx_mock, status: int, body: str, headers: dict[str, str],
) -> None:
    httpx_mock.add_response(url=LIST, text=_list([_item("14380", "Controller (m/w/d), InsurTech", slug="Controller-mwd-InsurTech")]))
    httpx_mock.add_response(url=JOB_PAGE, status_code=status, text=body, headers=headers)
    scraper = RexxScraper(SITE, include_descriptions=False)
    [job] = scraper.fetch()

    with pytest.raises(DetailFetchError) as raised:
        scraper.get_details(job)

    assert raised.value.status_code == status


def test_get_details_reads_no_page_of_another_portal(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=_list([_item("14380", "Controller (m/w/d), InsurTech", slug="Controller-mwd-InsurTech")]))
    [job] = RexxScraper(SITE, include_descriptions=False).fetch()
    other = RexxScraper("https://jobs.other-gmbh.de")

    with pytest.raises(DetailFetchError, match=r"not a job page of jobs\.other-gmbh\.de"):
        other.get_details(job)
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("Amann Girrbach AG Jobportal", "Amann Girrbach AG"),
        ("Nikon SLM Solutions - Karriere", "Nikon SLM Solutions"),
        ("Jobs | Global Gruppe", "Global Gruppe"),
        ("a. hartrodt (GmbH & Co) KG", "a. hartrodt (GmbH & Co) KG"),
        ("Die HUMMEL AG ist ein namhafter Hersteller von Verbindungstechnik. Dazu zählen Komponenten.", None),
        ("Muster", None),
        ("Musterfirma GmbH", None),
        ("  ", None),
        (None, None),
    ],
)
def test_employer_name(value: object, expected: str | None) -> None:
    assert rexx.employer_name(value) == expected
