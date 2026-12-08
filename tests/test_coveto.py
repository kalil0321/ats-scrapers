from __future__ import annotations

import asyncio
import json
import logging
import socket
from datetime import UTC, datetime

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
from ats_scrapers.scrapers import CovetoScraper, coveto
from ats_scrapers.scrapers.base import ScraperRegistry

SITE = "https://k33854.coveto.de"
LIST = f"{SITE}/public/jobs/"
OWN = "https://jobs.hebup.de"


def _card(job_id: str, title: str, place: str = "München", *, host: str = OWN, slug: str = "anlagenmechaniker-m-w-d-muenchen") -> str:
    return (
        f'<div class="coveto_job kategorie6 coveto_job_id_{job_id}" role="listitem">'
        f'<a href="{host}/job-{slug}-{job_id}.html">'
        f'<span class="coveto_job_stellenname"> {title} </span>'
        '<span class="coveto_job_einsatzort"><span class="coveto_job_einsatzort_label"> Arbeitsort: </span>'
        f" {place} </span>"
        f'<span class="coveto_job_id"> Referenznummer: #{job_id} </span></a></div>'
    )


def _list(cards: list[str], *, pages: int = 1) -> str:
    pager = "".join(
        f'<a href="{SITE}/public/jobs/?page={n}" class="coveto_jobs__pager__item">{n}</a>'
        for n in range(2, pages + 1)
    )
    return (
        "<html><head><title>Jobs: Karriereportal von hebUP GmbH</title></head><body>"
        f'<div class="coveto_jobs_liste" role="list">{"".join(cards)}</div>'
        f'<nav class="coveto_jobs__pager">{pager}</nav></body></html>'
    )


def _posting(**fields: object) -> str:
    posting = {
        "@context": "http://schema.org",
        "@type": "JobPosting",
        "datePosted": "2026-08-05",
        "description": "<h1>Wir suchen aktuell</h1><p>Anlagenmechaniker</p><ul><li>Wartung</li></ul>",
        "hiringOrganization": {"@type": "Organization", "name": "hebUP GmbH"},
        "identifier": {"@type": "PropertyValue", "name": "hebUP GmbH", "value": "2008"},
        "jobLocation": {
            "@type": "Place",
            "address": {
                "@type": "PostalAddress", "streetAddress": "Tal 13", "addressLocality": "München",
                "addressRegion": "Bayern", "postalCode": "80331", "addressCountry": "DE",
            },
            "geo": {"type": "GeoCoordinates", "latitude": "48.1374", "longitude": "11.5755"},
        },
        "url": f"{OWN}/job-anlagenmechaniker-m-w-d-muenchen-2008.html",
        "title": "Anlagenmechaniker (m/w/d)",
        "validThrough": "2027-04-02",
        "employmentType": "FULL_TIME",
        **fields,
    }
    return (
        '<html><head><script type="application/ld+json">'
        f"{json.dumps(posting)}</script></head><body></body></html>"
    )


JOB_PAGE = f"{SITE}/job-anlagenmechaniker-m-w-d-muenchen-2008.html"


def test_registry_and_address_resolve_coveto() -> None:
    assert ScraperRegistry.get(ATSType.COVETO) is CovetoScraper
    assert resolve_careers_url("https://app.coveto.de/login") is None
    resolved = resolve_careers_url(f"{SITE}/public/jobs/?page=2")
    assert resolved is not None
    assert (resolved.ats, resolved.slug) == (ATSType.COVETO, "k33854")


@pytest.mark.parametrize("slug", ["evil.com/x", "www", "app", ""])
def test_rejects_a_slug_that_is_not_a_portal(slug: str) -> None:
    with pytest.raises(ScraperError):
        CovetoScraper(slug)


def test_reads_a_portal_list(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=_list([
        _card("2008", "Anlagenmechaniker (m/w/d)"),
        _card("1887", "2-Schicht Elektroniker (m/w/d)", "Gilching", slug="2-schicht-elektroniker-m-w-d-gilching"),
    ]))

    first, second = CovetoScraper("K33854", company_name="hebUP GmbH", include_descriptions=False).fetch()

    assert first.global_id == "coveto:k33854/2008"
    assert str(first.url) == JOB_PAGE
    assert str(first.apply_url) == f"{SITE}/public/bewerbung/?id=2008"
    assert (first.title, first.company, first.location) == ("Anlagenmechaniker (m/w/d)", "hebUP GmbH", "München")
    assert first.requisition_id == "2008"
    assert first.description is None
    assert str(second.url) == f"{SITE}/job-2-schicht-elektroniker-m-w-d-gilching-1887.html"
    assert len(httpx_mock.get_requests()) == 1


def _table(rows: list[tuple[str, str, str, str]]) -> str:
    body = "".join(
        "<tr>"
        f'<td class="stellenname"><a href="{SITE}/job-{slug}-{job_id}.html" class="coveto_jobs_table__link">{title}</a></td>'
        f'<td class="einsatzort" data-col-title="Arbeitsort"> {place}</td>'
        '<td class="kategorie" data-col-title="Kategorie"> Gewerblich</td>'
        f'<td class="ctalink"><a href="{SITE}/job-{slug}-{job_id}.html" aria-hidden="true">Jetzt bewerben</a></td>'
        "</tr>"
        for job_id, title, place, slug in rows
    )
    return (
        '<html><body><div class="coveto_jobs" role="main"><table class="coveto_jobs_table">'
        '<thead><tr><th class="stellenname">Stellenname</th><th class="einsatzort">Arbeitsort</th>'
        f"<th>Bewerben</th></tr></thead><tbody>{body}</tbody></table></div></body></html>"
    )


def test_reads_a_portal_listed_as_a_table(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=_table([
        ("1029", "Ausbildung Anlagenmechaniker für 2027 (m/w/d)", "Gummersbach", "ausbildung-anlagenmechaniker-fuer-2027-m-w-d-gummersbach"),
        ("1028", "Ausbildung Elektroanlagenmonteur (m/w/d)", "Gummersbach", "ausbildung-elektroanlagenmonteur-m-w-d-gummersbach"),
    ]))

    first, second = CovetoScraper("k33854", include_descriptions=False).fetch()

    assert first.ats_id == "k33854/1029"
    assert str(first.url) == f"{SITE}/job-ausbildung-anlagenmechaniker-fuer-2027-m-w-d-gummersbach-1029.html"
    assert (first.title, first.location, first.job_category) == (
        "Ausbildung Anlagenmechaniker für 2027 (m/w/d)", "Gummersbach", "Gewerblich",
    )
    assert str(first.apply_url) == f"{SITE}/public/bewerbung/?id=1029"
    assert first.requisition_id is None
    assert second.ats_id == "k33854/1028"


def test_turns_every_page_and_keeps_a_job_once(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=_list([_card("1", "A"), _card("2", "B")], pages=3))
    httpx_mock.add_response(url=f"{LIST}?page=2", text=_list([_card("2", "B"), _card("3", "C")], pages=3))
    httpx_mock.add_response(url=f"{LIST}?page=3", text=_list([_card("4", "D")], pages=3))

    jobs = CovetoScraper("k33854", include_descriptions=False).fetch()

    assert [job.ats_id for job in jobs] == ["k33854/1", "k33854/2", "k33854/3", "k33854/4"]
    assert {job.company for job in jobs} == {"k33854"}


def test_reads_the_page_count_from_the_pager_only(httpx_mock) -> None:
    page = _list([_card("1", "A")]).replace(
        "</body>", f'<a href="{SITE}/public/news/?page=9">Archiv</a></body>'
    )
    httpx_mock.add_response(url=LIST, text=page)

    assert [job.ats_id for job in CovetoScraper("k33854", include_descriptions=False).fetch()] == ["k33854/1"]


def test_a_list_with_too_many_pages_fails(httpx_mock, monkeypatch) -> None:
    monkeypatch.setattr(coveto, "MAX_PAGES", 2)
    httpx_mock.add_response(url=LIST, text=_list([_card("1", "A")], pages=3))

    with pytest.raises(ScraperError, match="more than 2 pages"):
        CovetoScraper("k33854").fetch()


def test_skips_cards_that_are_not_jobs(httpx_mock) -> None:
    cards = [
        _card("1", "A"),
        _card("1234567890", "Zu lange Nummer"),
        _card("2", "  "),
        _card("3", "C").replace("coveto_job_id_3", "coveto_job_id_9"),
        '<div class="coveto_job coveto_job_id_4"><a href="/public/bewerbung/?id=4">'
        '<span class="coveto_job_stellenname">D</span></a></div>',
    ]
    httpx_mock.add_response(url=LIST, text=_list(cards))

    jobs = CovetoScraper("k33854", include_descriptions=False).fetch()

    assert [job.ats_id for job in jobs] == ["k33854/1"]


def test_leaves_out_open_applications(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=_list([
        _card("1", "Initiativbewerbung (m/w/d)"), _card("2", "Elektriker (m/w/d)"),
        _card("3", "Referent Bürgerinitiativen (m/w/d)"),
    ]))

    jobs = CovetoScraper("k33854", include_descriptions=False).fetch()

    assert [job.ats_id for job in jobs] == ["k33854/2", "k33854/3"]


def test_a_portal_with_only_an_open_application_has_no_jobs(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=_list([_card("1", "Initiativbewerbung")]))

    assert CovetoScraper("k33854").fetch() == []


def test_an_empty_portal_has_no_jobs(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=_list([]))

    assert CovetoScraper("k33854").fetch() == []


def test_a_list_whose_jobs_cannot_be_read_fails(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=_list([_card("1", "  ")]))

    with pytest.raises(ScraperError, match="none could be read"):
        CovetoScraper("k33854").fetch()


def test_a_failed_page_ends_the_read_with_no_page_read_left_running(monkeypatch) -> None:
    started: list[int] = []
    finished: list[int] = []

    async def page(self, fetch, number: int) -> str:
        started.append(number)
        if number == 1:
            return _list([_card("1", "A")], pages=6)
        if number == 2:
            raise ScraperError("page 2 failed")
        await asyncio.sleep(0.05)
        finished.append(number)
        return _list([_card(str(number), "B")])

    monkeypatch.setattr(CovetoScraper, "_page", page)

    async def read_then_wait() -> None:
        with pytest.raises(ScraperError, match="page 2 failed"):
            await CovetoScraper("k33854", include_descriptions=False).afetch()
        # Page reads left running would finish while the caller goes on.
        await asyncio.sleep(0.2)

    asyncio.run(read_then_wait())

    assert started[:2] == [1, 2]
    assert finished == []


def test_a_missing_later_page_is_an_error_not_a_gone_portal(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=_list([_card("1", "A")], pages=2))
    httpx_mock.add_response(url=f"{LIST}?page=2", status_code=404, text="Not Found")

    with pytest.raises(ScraperError) as raised:
        CovetoScraper("k33854").fetch()

    assert not isinstance(raised.value, CompanyNotFoundError)


def test_an_unknown_portal_is_not_found(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, status_code=404, text="Not Found")

    with pytest.raises(CompanyNotFoundError):
        CovetoScraper("k33854").fetch()


def test_a_portal_name_that_does_not_resolve_is_not_found(httpx_mock) -> None:
    try:
        raise httpx.ConnectError("connect failed") from socket.gaierror(
            socket.EAI_NONAME, "Name or service not known"
        )
    except httpx.ConnectError as exc:
        httpx_mock.add_exception(exc, url=LIST, is_reusable=True)

    with pytest.raises(CompanyNotFoundError, match="does not resolve"):
        CovetoScraper("k33854").fetch()


@pytest.mark.parametrize(
    ("status", "headers", "body"),
    [
        (302, {"location": "https://app.coveto.de/login"}, ""),
        (200, {}, "<html><title>Anmeldung</title></html>"),
    ],
)
def test_a_page_that_is_not_a_job_list_fails(httpx_mock, status: int, headers: dict[str, str], body: str) -> None:
    httpx_mock.add_response(url=LIST, status_code=status, headers=headers, text=body)

    with pytest.raises(ScraperError, match="not a job list"):
        CovetoScraper("k33854").fetch()


def test_reads_the_posting_from_the_job_page(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=_list([_card("2008", "Anlagenmechaniker (m/w/d)")]))
    httpx_mock.add_response(url=JOB_PAGE, text=_posting())

    (job,) = CovetoScraper("k33854").fetch()

    assert job.description == "Wir suchen aktuell\nAnlagenmechaniker\nWartung"
    assert job.posted_at == datetime(2026, 8, 5, tzinfo=UTC)
    assert job.application_deadline == datetime(2027, 4, 2, tzinfo=UTC)
    assert job.company == "hebUP GmbH"
    assert job.employment_type == "FULL_TIME"
    assert (job.location, job.region, job.country_iso) == ("München", None, "DE")
    assert job.locations == [JobLocation(label="München", city="München", region="Bayern", country_iso="DE")]
    assert (job.lat, job.lon) == (48.1374, 11.5755)
    assert job.raw == {"postal_code": "80331"}


@pytest.mark.parametrize(
    ("kind", "expected"),
    [(["FULL_TIME", "PART_TIME"], None), (["PART_TIME"], "PART_TIME"), ("OTHER", None), (None, None)],
)
def test_reads_one_kind_of_work(httpx_mock, kind: object, expected: str | None) -> None:
    httpx_mock.add_response(url=LIST, text=_list([_card("2008", "Anlagenmechaniker (m/w/d)")]))
    httpx_mock.add_response(url=JOB_PAGE, text=_posting(employmentType=kind))

    (job,) = CovetoScraper("k33854").fetch()

    assert job.employment_type == expected


def test_a_page_without_coordinates_in_range_keeps_none(httpx_mock) -> None:
    location = {"@type": "Place", "address": {"addressLocality": "Ulm", "addressCountry": "DE"},
                "geo": {"latitude": "999", "longitude": "11"}}
    httpx_mock.add_response(url=LIST, text=_list([_card("2008", "Anlagenmechaniker (m/w/d)", "Ulm")]))
    httpx_mock.add_response(url=JOB_PAGE, text=_posting(jobLocation=location))

    (job,) = CovetoScraper("k33854").fetch()

    assert (job.lat, job.lon, job.country_iso) == (None, None, "DE")


def test_reads_every_place_of_a_posting(httpx_mock) -> None:
    places = [
        {"@type": "Place", "address": {"addressLocality": "Ulm", "addressRegion": "Baden-Württemberg", "addressCountry": "DE",
                                        "postalCode": "89073"},
         "geo": {"latitude": "48.4", "longitude": "9.99"}},
        {"@type": "Place", "address": {"addressLocality": "Wien", "addressCountry": {"@type": "Country", "name": "AT"}}},
    ]
    httpx_mock.add_response(url=LIST, text=_table([("2008", "Monteur (m/w/d)", "", "anlagenmechaniker-m-w-d-muenchen")]))
    httpx_mock.add_response(url=JOB_PAGE, text=_posting(jobLocation=places))

    (job,) = CovetoScraper("k33854").fetch()

    assert [(place.city, place.region, place.country_iso) for place in job.locations or []] == [
        ("Ulm", "Baden-Württemberg", "DE"), ("Wien", None, "AT"),
    ]
    assert (job.location, job.country_iso, job.lat, job.lon) == ("Ulm, Baden-Württemberg, DE; Wien, AT", None, None, None)
    # One of two places has a postal code: it is not the posting's.
    assert "postal_code" not in (job.raw or {})


def test_reads_a_country_given_as_a_schema_org_country(httpx_mock) -> None:
    location = {"@type": "Place", "address": {"addressLocality": "Wien", "addressCountry": {"@type": "Country", "name": "AT"}}}
    httpx_mock.add_response(url=LIST, text=_list([_card("2008", "Anlagenmechaniker (m/w/d)", "Wien")]))
    httpx_mock.add_response(url=JOB_PAGE, text=_posting(jobLocation=location))

    (job,) = CovetoScraper("k33854").fetch()

    assert (job.location, job.country_iso) == ("Wien", "AT")


@pytest.mark.parametrize("status", [403, 429, 503])
def test_a_job_page_refused_or_down_leaves_the_job_as_listed(httpx_mock, caplog, status: int) -> None:
    httpx_mock.add_response(url=LIST, text=_list([_card("2008", "Anlagenmechaniker (m/w/d)")]))
    httpx_mock.add_response(url=JOB_PAGE, status_code=status, is_reusable=True)

    with caplog.at_level(logging.WARNING, logger="ats_scrapers.scrapers.coveto"):
        (job,) = CovetoScraper("k33854", company_name="hebUP").fetch()

    assert (job.description, job.company) == (None, "hebUP")
    assert JOB_PAGE in caplog.text


def test_get_description_is_none_when_the_page_cannot_be_read(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=_list([_card("2008", "Anlagenmechaniker (m/w/d)")]))
    scraper = CovetoScraper("k33854", include_descriptions=False)
    (job,) = scraper.fetch()
    httpx_mock.add_response(url=JOB_PAGE, status_code=503, is_reusable=True)

    assert scraper.get_description(job) is None


def test_a_closed_job_page_leaves_the_job_as_listed(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=_list([_card("2008", "Anlagenmechaniker (m/w/d)")]))
    httpx_mock.add_response(url=JOB_PAGE, status_code=404, text="<title>Stelle nicht gefunden</title>")

    (job,) = CovetoScraper("k33854", company_name="hebUP").fetch()

    assert (job.description, job.posted_at, job.company) == (None, None, "hebUP")


def test_get_description_fills_the_job_from_its_page(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=_list([_card("2008", "Anlagenmechaniker (m/w/d)")]))
    scraper = CovetoScraper("k33854", include_descriptions=False)
    (job,) = scraper.fetch()
    httpx_mock.add_response(url=JOB_PAGE, text=_posting())

    assert scraper.get_description(job) == "Wir suchen aktuell\nAnlagenmechaniker\nWartung"
    assert job.posted_at == datetime(2026, 8, 5, tzinfo=UTC)


def test_get_details_returns_a_filled_copy(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=_list([_card("2008", "Anlagenmechaniker (m/w/d)")]))
    scraper = CovetoScraper("k33854", include_descriptions=False)
    (job,) = scraper.fetch()
    httpx_mock.add_response(url=JOB_PAGE, text=_posting())

    detail = scraper.get_details(job)

    assert detail is not job
    assert job.description is None
    assert detail.description == "Wir suchen aktuell\nAnlagenmechaniker\nWartung"
    assert detail.company == "hebUP GmbH"


def test_get_details_reports_a_closed_posting(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=_list([_card("2008", "Anlagenmechaniker (m/w/d)")]))
    scraper = CovetoScraper("k33854", include_descriptions=False)
    (job,) = scraper.fetch()
    httpx_mock.add_response(url=JOB_PAGE, status_code=404, text="<title>Stelle nicht gefunden</title>")

    with pytest.raises(PostingClosedError):
        scraper.get_details(job)


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (404, "Not Found", 404), (429, "Too Many Requests", 429), (500, "Error", 500),
        (200, "<html>Wartung</html>", 200),
    ],
)
def test_get_details_reports_an_answer_that_is_not_the_posting(
    httpx_mock, status: int, body: str, expected: int,
) -> None:
    httpx_mock.add_response(url=LIST, text=_list([_card("2008", "Anlagenmechaniker (m/w/d)")]))
    scraper = CovetoScraper("k33854", include_descriptions=False)
    (job,) = scraper.fetch()
    httpx_mock.add_response(url=JOB_PAGE, status_code=status, text=body)

    with pytest.raises(DetailFetchError) as raised:
        scraper.get_details(job)

    assert raised.value.status_code == expected


def test_get_details_reads_no_page_of_another_portal(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST, text=_list([_card("2008", "Anlagenmechaniker (m/w/d)")]))
    scraper = CovetoScraper("k33854", include_descriptions=False)
    (job,) = scraper.fetch()
    other = job.model_copy(update={"url": f"{OWN}/job-anlagenmechaniker-m-w-d-muenchen-2008.html"})

    with pytest.raises(DetailFetchError):
        scraper.get_details(other)

    assert len(httpx_mock.get_requests()) == 1
