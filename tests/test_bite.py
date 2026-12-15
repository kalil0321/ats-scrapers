from __future__ import annotations

import asyncio
import json
import re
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
from ats_scrapers.fetch import RetryExhaustedError
from ats_scrapers.models import ATSType, JobLocation
from ats_scrapers.resolve import resolve_careers_url
from ats_scrapers.scrapers import BiteScraper, bite
from ats_scrapers.scrapers.base import ScraperRegistry

SITE = "https://bewerbung.bg-verkehr.de"
SITEMAP = f"{SITE}/sitemap.xml.gz"
HASH_A = "26bcff838285b4e192f6f0a80b6ed76ed3eed8cd"
HASH_B = "b5eb834c880e33d49db3b588647bf32c6d744438"
PAGE_A = f"{SITE}/jobposting/{HASH_A}"
PAGE_B = f"{SITE}/jobposting/{HASH_B}"
GONE = '{"code":410,"message":"Gone"}'


def _sitemap(*urls: str, lastmod: str | None = "2026-11-19T13:28:24+00:00") -> str:
    changed = f"<lastmod>{lastmod}</lastmod>" if lastmod else ""
    entries = "".join(
        f"<url><loc>{url}</loc>{changed}<changefreq>daily</changefreq><priority>0.5</priority></url>"
        for url in urls
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{entries}</urlset>'
    )


def _posting(posting_hash: str = HASH_A, **fields: object) -> str:
    posting = {
        "@context": "https://schema.org/",
        "@type": "JobPosting",
        "title": "Sachbearbeitung im  mittleren Dienst (m/w/d)",
        "description": (
            '<div class="__bjp-jobofferWrapper"><img class="__bjp-banner" alt="Image" src="https://jobs-cdn.b-ite.com/x.jpeg">'
            "<p>Die BG Verkehr ist die gesetzliche Unfallversicherung.</p><h2>Ihre Aufgaben:</h2>"
            "<ul><li>Prüfen von Rechnungen</li></ul></div>"
        ),
        "identifier": {"@type": "PropertyValue", "name": "Bite JobPosting", "value": posting_hash},
        "datePosted": "2026-11-19",
        "validThrough": "2026-12-10T22:59:00+00:00",
        "hiringOrganization": {
            "@type": "Organization",
            "identifier": {"@type": "PropertyValue", "name": "BiteOrganization", "value": "df1c4b4e-5400-4ef6-bb7e-dffffb77a44b"},
            "name": "Berufsgenossenschaft Verkehrswirtschaft  Post-Logistik Telekommunikation",
            "url": "https://www.bg-verkehr.de/karriere/stellenangebote",
        },
        "baseSalary": {
            "@type": "MonetaryAmount", "currency": "EUR", "value": None, "minValue": None,
            "maxValue": None, "unitText": "YEAR",
        },
        "employmentType": ["FULL_TIME", "PART_TIME"],
        "jobLocation": {
            "@type": "Place",
            "address": {
                "@type": "PostalAddress", "streetAddress": "Deisenhofener Str. 74", "addressLocality": "München",
                "addressCountry": "de", "postalCode": "81539", "addressRegion": "BY",
            },
            "geo": {"@type": "GeoCoordinates", "latitude": 48.1113032, "longitude": 11.5903987},
        },
        **fields,
    }
    return (
        "<!DOCTYPE html><html><head><title>Sachbearbeitung | BG Verkehr | 1157</title>"
        f'<script type="application/ld+json">\n{json.dumps(posting)}\n</script></head><body></body></html>'
    )


def test_registry_has_bite_and_no_address_resolves_to_it() -> None:
    assert ScraperRegistry.get(ATSType.BITE) is BiteScraper
    # A site on an employer's own host cannot be told from its address.
    assert resolve_careers_url(PAGE_A) is None


@pytest.mark.parametrize("slug", [SITE, "bewerbung.bg-verkehr.de", f"{PAGE_A}?x=1", "HTTPS://Bewerbung.BG-Verkehr.de/"])
def test_takes_a_site_address_or_host(slug: str) -> None:
    scraper = BiteScraper(slug)

    assert scraper.host == "bewerbung.bg-verkehr.de"
    assert scraper.company_slug == SITE


@pytest.mark.parametrize(
    "slug",
    [
        "", "http://bewerbung.bg-verkehr.de", "ftp://bewerbung.bg-verkehr.de", "https://bewerbung.bg-verkehr.de:8443",
        "https://user:pass@bewerbung.bg-verkehr.de", "https://127.0.0.1", "https://169.254.169.254", "https://[::1]",
        "https://8.8.8.8", "localhost", "intranet", "https://jobs.b-ite.com", "cs-balancers-1.b-ite.com",
    ],
)
def test_refuses_an_address_that_is_not_an_employer_site(slug: str) -> None:
    with pytest.raises(ScraperError):
        BiteScraper(slug)


def test_reads_every_posting_the_sitemap_lists(httpx_mock) -> None:
    httpx_mock.add_response(url=SITEMAP, text=_sitemap(PAGE_A, PAGE_B))
    httpx_mock.add_response(url=PAGE_A, text=_posting())
    httpx_mock.add_response(url=PAGE_B, text=_posting(HASH_B, title="Referent (m/w/d)", employmentType=["PART_TIME"]))

    first, second = BiteScraper(SITE).fetch()

    assert first.global_id == f"bite:{HASH_A}"
    assert str(first.url) == PAGE_A
    assert first.title == "Sachbearbeitung im mittleren Dienst (m/w/d)"
    assert first.company == "Berufsgenossenschaft Verkehrswirtschaft Post-Logistik Telekommunikation"
    assert first.description == (
        "Die BG Verkehr ist die gesetzliche Unfallversicherung.\nIhre Aufgaben:\nPrüfen von Rechnungen"
    )
    assert first.posted_at == datetime(2026, 11, 19, tzinfo=UTC)
    assert first.application_deadline == datetime(2026, 12, 10, 22, 59, tzinfo=UTC)
    assert first.employment_type is None
    assert (first.location, first.country_iso) == ("München, BY, DE", "DE")
    assert first.locations == [JobLocation(label="München, BY, DE", city="München", region="BY", country_iso="DE")]
    assert (first.lat, first.lon) == (48.1113032, 11.5903987)
    assert first.raw == {"postal_code": "81539"}
    assert (first.salary_min, first.salary_max, first.salary_currency) == (None, None, None)
    assert (second.ats_id, second.title, second.employment_type) == (HASH_B, "Referent (m/w/d)", "PART_TIME")


def test_reads_the_pages_without_descriptions_too(httpx_mock) -> None:
    httpx_mock.add_response(url=SITEMAP, text=_sitemap(PAGE_A))
    httpx_mock.add_response(url=PAGE_A, text=_posting())

    (job,) = BiteScraper(SITE, include_descriptions=False).fetch()

    # The sitemap names no titles: the page is read in any case.
    assert job.title == "Sachbearbeitung im mittleren Dienst (m/w/d)"
    assert job.description is None
    assert len(httpx_mock.get_requests()) == 2


class _CountingPacer:
    def __init__(self) -> None:
        self.urls: list[str] = []
        self.held: list[tuple[str, float]] = []

    def hold(self, url: str, seconds: float) -> None:
        self.held.append((url, seconds))

    async def wait(self, url: str, *, timeout: float | None = None) -> None:
        self.urls.append(url)

    def wait_sync(self, url: str, *, timeout: float | None = None) -> None:
        self.urls.append(url)


def test_a_pacer_spaces_every_request(httpx_mock) -> None:
    httpx_mock.add_response(url=SITEMAP, text=_sitemap(PAGE_A, PAGE_B))
    httpx_mock.add_response(url=PAGE_A, text=_posting())
    httpx_mock.add_response(url=PAGE_B, status_code=301, headers={"Location": f"{PAGE_B}/"})
    httpx_mock.add_response(url=f"{PAGE_B}/", text=_posting(HASH_B))
    pacer = _CountingPacer()
    scraper = BiteScraper(SITE, pacer=pacer)  # type: ignore[arg-type]

    (first, _second) = scraper.fetch()
    httpx_mock.add_response(url=PAGE_A, text=_posting())
    scraper.get_details(first)

    assert sorted(pacer.urls) == sorted([SITEMAP, PAGE_A, PAGE_B, f"{PAGE_B}/", PAGE_A])


def test_a_pacer_spaces_every_try(httpx_mock) -> None:
    httpx_mock.add_response(url=SITEMAP, text=_sitemap(PAGE_A))
    httpx_mock.add_response(url=PAGE_A, status_code=503)
    httpx_mock.add_exception(httpx.ConnectError("refused"), url=PAGE_A)
    httpx_mock.add_response(url=PAGE_A, text=_posting())
    pacer = _CountingPacer()

    (job,) = BiteScraper(SITE, pacer=pacer).fetch()  # type: ignore[arg-type]

    assert job.ats_id == HASH_A
    assert pacer.urls == [SITEMAP, PAGE_A, PAGE_A, PAGE_A]


def test_a_paced_site_that_keeps_refusing_fails_and_holds_the_pacer(httpx_mock) -> None:
    httpx_mock.add_response(url=SITEMAP, text=_sitemap(PAGE_A))
    for _ in range(3):
        httpx_mock.add_response(url=PAGE_A, status_code=429, headers={"Retry-After": "30"})
    pacer = _CountingPacer()

    with pytest.raises(RetryExhaustedError, match="returned 429 after 3 attempts"):
        BiteScraper(SITE, pacer=pacer).fetch()  # type: ignore[arg-type]

    assert pacer.held == [(PAGE_A, 30.0)] * 3


def test_a_paced_site_that_asks_a_long_wait_fails_at_once(httpx_mock) -> None:
    httpx_mock.add_response(url=SITEMAP, text=_sitemap(PAGE_A))
    httpx_mock.add_response(url=PAGE_A, status_code=429, headers={"Retry-After": "3600"})
    pacer = _CountingPacer()

    with pytest.raises(RetryExhaustedError, match="asked to retry after 3,600s"):
        BiteScraper(SITE, pacer=pacer).fetch()  # type: ignore[arg-type]

    # The other sites behind the pacer wait no longer than a minute.
    assert pacer.held == [(PAGE_A, 60.0)]


def test_a_refused_try_goes_out_again_at_once_through_the_next_route(httpx_mock, monkeypatch) -> None:
    monkeypatch.setattr(bite, "DETAIL_CONCURRENCY", 1)
    pacer = _CountingPacer()
    scraper = BiteScraper(SITE, proxy="http://a.test:1", pacer=pacer)  # type: ignore[arg-type]
    scraper.retry_routes = ["http://b.test:1"]
    fetchers = []
    make = scraper.make_fetcher

    def keep(**overrides):
        fetchers.append(make(**overrides))
        return fetchers[-1]

    monkeypatch.setattr(scraper, "make_fetcher", keep)
    sent: list[tuple[str, str | None]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        sent.append((url, fetchers[-1].proxy))
        if url == SITEMAP:
            return httpx.Response(200, text=_sitemap(PAGE_A, PAGE_B))
        if len(sent) == 2:
            return httpx.Response(429, headers={"Retry-After": "30"})
        return httpx.Response(200, text=_posting(HASH_A if url == PAGE_A else HASH_B))

    httpx_mock.add_callback(answer, url=re.compile(rf"^{re.escape(SITE)}/"), is_reusable=True)
    sleeps: list[float] = []

    async def record(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", record)

    assert len(scraper.fetch()) == 2
    # The next page stays on the route that answered.
    assert sent == [
        (SITEMAP, "http://a.test:1"),
        (PAGE_A, "http://a.test:1"),
        (PAGE_A, "http://b.test:1"),
        (PAGE_B, "http://b.test:1"),
    ]
    assert sleeps == []
    # The wait was asked of the route left behind: the pacer is not held.
    assert pacer.held == []


def test_lists_a_posting_once_and_only_on_its_own_host(httpx_mock) -> None:
    httpx_mock.add_response(url=SITEMAP, text=_sitemap(
        PAGE_A, PAGE_A, f"https://jobs.b-ite.com/jobposting/{HASH_B}", f"{SITE}/jobposting/{HASH_B}/apply",
        f"{SITE}/jobposting/XYZ",
    ))
    httpx_mock.add_response(url=PAGE_A, text=_posting())

    jobs = BiteScraper(SITE).fetch()

    assert [job.ats_id for job in jobs] == [HASH_A]


def test_an_empty_site_has_no_jobs(httpx_mock) -> None:
    httpx_mock.add_response(url=SITEMAP, text=_sitemap())

    assert BiteScraper(SITE).fetch() == []


def test_leaves_out_a_gone_posting_and_an_open_application(httpx_mock) -> None:
    httpx_mock.add_response(url=SITEMAP, text=_sitemap(PAGE_A, PAGE_B))
    httpx_mock.add_response(url=PAGE_A, status_code=410, text=GONE)
    httpx_mock.add_response(url=PAGE_B, text=_posting(HASH_B, title="Initiativbewerbung (m/w/d)"))

    assert BiteScraper(SITE).fetch() == []


@pytest.mark.parametrize(
    "title",
    [
        "Initiativbewerbung - Gestalte deine Zukunft mit uns!", "Initiativ (m/w/d)", "Sie möchten sich initiativ bewerben?",
        "Autocandidatura", "Candidatura espontánea",
    ],
)
def test_leaves_out_open_applications(httpx_mock, title: str) -> None:
    httpx_mock.add_response(url=SITEMAP, text=_sitemap(PAGE_A, PAGE_B))
    httpx_mock.add_response(url=PAGE_A, text=_posting(title=title))
    httpx_mock.add_response(url=PAGE_B, text=_posting(HASH_B, title="Referent Bürgerinitiativen (m/w/d)"))

    assert [job.ats_id for job in BiteScraper(SITE).fetch()] == [HASH_B]


def test_drops_soft_hyphens_and_zero_width_characters(httpx_mock) -> None:
    organization = {"name": "Stadtwerke Haldens\u00adleben GmbH"}
    httpx_mock.add_response(url=SITEMAP, text=_sitemap(PAGE_A))
    httpx_mock.add_response(url=PAGE_A, text=_posting(title="Verkäufer (m/w/d\u200b) Bäckerei", hiringOrganization=organization))

    (job,) = BiteScraper(SITE).fetch()

    assert (job.title, job.company) == ("Verkäufer (m/w/d) Bäckerei", "Stadtwerke Haldensleben GmbH")


def test_a_region_that_repeats_the_country_is_left_out(httpx_mock) -> None:
    place = {"@type": "Place", "address": {"addressLocality": "Bonn", "addressRegion": "DE", "addressCountry": "de"}}
    httpx_mock.add_response(url=SITEMAP, text=_sitemap(PAGE_A))
    httpx_mock.add_response(url=PAGE_A, text=_posting(jobLocation=place))

    (job,) = BiteScraper(SITE).fetch()

    assert (job.location, job.country_iso) == ("Bonn, DE", "DE")


def test_leaves_out_a_posting_that_belongs_to_another_site(httpx_mock) -> None:
    httpx_mock.add_response(url=SITEMAP, text=_sitemap(PAGE_A, PAGE_B))
    httpx_mock.add_response(url=PAGE_A, status_code=301, headers={"location": f"https://karriere.other.de/jobposting/{HASH_A}"})
    httpx_mock.add_response(url=PAGE_B, text=_posting(HASH_B))

    assert [job.ats_id for job in BiteScraper(SITE).fetch()] == [HASH_B]


def test_follows_a_redirect_within_the_site(httpx_mock) -> None:
    httpx_mock.add_response(url=SITEMAP, status_code=302, headers={"location": "/sitemap.xml.gz?v=2"})
    httpx_mock.add_response(url=f"{SITEMAP}?v=2", text=_sitemap(PAGE_A))
    httpx_mock.add_response(url=PAGE_A, text=_posting())

    assert [job.ats_id for job in BiteScraper(SITE).fetch()] == [HASH_A]


@pytest.mark.parametrize(
    "location",
    [
        "https://www.bg-verkehr.de/karriere", "http://bewerbung.bg-verkehr.de/sitemap.xml.gz",
        "https://bewerbung.bg-verkehr.de:8443/sitemap.xml.gz", "http://169.254.169.254/latest/meta-data", "",
        "https://bewerbung.bg-verkehr.de:99999/sitemap.xml.gz",
    ],
)
def test_a_site_that_redirects_elsewhere_is_not_found(httpx_mock, location: str) -> None:
    httpx_mock.add_response(url=SITEMAP, status_code=301, headers={"location": location} if location else {})

    with pytest.raises(CompanyNotFoundError, match="redirects to"):
        BiteScraper(SITE).fetch()

    assert len(httpx_mock.get_requests()) == 1


def test_a_redirect_loop_within_the_site_fails(httpx_mock) -> None:
    httpx_mock.add_response(url=SITEMAP, status_code=302, headers={"location": SITEMAP}, is_reusable=True)

    with pytest.raises(ScraperError, match="redirects more than"):
        BiteScraper(SITE).fetch()


def test_a_site_serving_another_sitemap_is_not_found(httpx_mock) -> None:
    httpx_mock.add_response(url=SITEMAP, text=_sitemap(f"{SITE}/", f"{SITE}/kontakt"))

    with pytest.raises(CompanyNotFoundError, match="no BITE posting"):
        BiteScraper(SITE).fetch()


def test_a_cut_off_sitemap_fails(httpx_mock) -> None:
    httpx_mock.add_response(url=SITEMAP, text=_sitemap(PAGE_A, PAGE_B).removesuffix("</urlset>"))

    with pytest.raises(ScraperError, match="has no sitemap"):
        BiteScraper(SITE).fetch()


def test_a_site_without_a_sitemap_fails(httpx_mock) -> None:
    httpx_mock.add_response(url=SITEMAP, text="<html><title>Wartung</title></html>")

    with pytest.raises(ScraperError, match="no sitemap"):
        BiteScraper(SITE).fetch()


def test_an_unknown_site_is_not_found(httpx_mock) -> None:
    httpx_mock.add_response(url=SITEMAP, status_code=404, text='{"code":404,"message":"Not Found"}')

    with pytest.raises(CompanyNotFoundError):
        BiteScraper(SITE).fetch()


def test_a_host_that_does_not_resolve_is_not_found(httpx_mock) -> None:
    try:
        raise httpx.ConnectError("connect failed") from socket.gaierror(socket.EAI_NONAME, "Name or service not known")
    except httpx.ConnectError as exc:
        httpx_mock.add_exception(exc, url=SITEMAP, is_reusable=True)

    with pytest.raises(CompanyNotFoundError, match="does not resolve"):
        BiteScraper(SITE).fetch()


def test_a_site_with_too_many_postings_fails(httpx_mock, monkeypatch) -> None:
    monkeypatch.setattr(bite, "MAX_POSTINGS", 1)
    httpx_mock.add_response(url=SITEMAP, text=_sitemap(PAGE_A, PAGE_B))

    with pytest.raises(ScraperError, match="more than 1 postings"):
        BiteScraper(SITE).fetch()


@pytest.mark.parametrize("status", [403, 503])
def test_a_posting_page_that_cannot_be_read_fails_the_read(httpx_mock, status: int) -> None:
    httpx_mock.add_response(url=SITEMAP, text=_sitemap(PAGE_A))
    httpx_mock.add_response(url=PAGE_A, status_code=status, is_reusable=True)

    # Leaving the posting out would report it closed.
    with pytest.raises(ScraperError):
        BiteScraper(SITE).fetch()


def test_a_page_without_posting_data_is_left_out(httpx_mock, caplog) -> None:
    httpx_mock.add_response(url=SITEMAP, text=_sitemap(PAGE_A, PAGE_B))
    httpx_mock.add_response(url=PAGE_A, text="<html><body>Stellenanzeige</body></html>")
    httpx_mock.add_response(url=PAGE_B, text=_posting(HASH_B))

    with caplog.at_level("WARNING", logger="ats_scrapers.scrapers.bite"):
        jobs = BiteScraper(SITE).fetch()

    assert [job.ats_id for job in jobs] == [HASH_B]
    assert PAGE_A in caplog.text


def test_a_site_whose_pages_all_lack_posting_data_fails(httpx_mock) -> None:
    httpx_mock.add_response(url=SITEMAP, text=_sitemap(PAGE_A, PAGE_B))
    httpx_mock.add_response(url=PAGE_A, text="<html></html>")
    httpx_mock.add_response(url=PAGE_B, text=_posting(HASH_B, title="  "))

    with pytest.raises(ScraperError, match="none could be read"):
        BiteScraper(SITE).fetch()


def test_a_site_whose_postings_are_all_gone_is_empty(httpx_mock) -> None:
    httpx_mock.add_response(url=SITEMAP, text=_sitemap(PAGE_A, PAGE_B))
    httpx_mock.add_response(url=PAGE_A, status_code=410, text=GONE)
    httpx_mock.add_response(url=PAGE_B, status_code=404, text='{"code":404,"message":"Not Found"}')

    assert BiteScraper(SITE).fetch() == []


def test_a_failed_page_ends_the_read_with_no_page_read_left_running(monkeypatch) -> None:
    hashes = [f"{n:040x}" for n in range(6)]
    started: list[str] = []
    finished: list[str] = []

    async def postings(self, fetch) -> list[tuple[str, None]]:
        return [(posting_hash, None) for posting_hash in hashes]

    async def job(self, fetch, posting_hash: str, changed):
        started.append(posting_hash)
        if posting_hash == hashes[1]:
            raise ScraperError("page failed")
        await asyncio.sleep(0.05)
        finished.append(posting_hash)

    monkeypatch.setattr(BiteScraper, "_postings", postings)
    monkeypatch.setattr(BiteScraper, "_job", job)

    async def read_then_wait() -> None:
        with pytest.raises(ScraperError, match="page failed"):
            await BiteScraper(SITE).afetch()
        await asyncio.sleep(0.2)

    asyncio.run(read_then_wait())

    assert started[:2] == hashes[:2]
    assert finished == []


def test_reads_every_place_and_a_country_given_as_a_country(httpx_mock) -> None:
    places = [
        {"@type": "Place", "address": {"addressLocality": "Ulm", "addressRegion": "Baden-Württemberg",
                                        "addressCountry": "DE", "postalCode": "89073"},
         "geo": {"latitude": 48.4, "longitude": 9.99}},
        {"@type": "Place", "address": {"addressLocality": "Wien", "addressCountry": {"@type": "Country", "name": "AT"}}},
    ]
    httpx_mock.add_response(url=SITEMAP, text=_sitemap(PAGE_A))
    httpx_mock.add_response(url=PAGE_A, text=_posting(jobLocation=places))

    (job,) = BiteScraper(SITE).fetch()

    assert [(p.city, p.region, p.country_iso) for p in job.locations or []] == [
        ("Ulm", "Baden-Württemberg", "DE"), ("Wien", None, "AT"),
    ]
    assert (job.location, job.country_iso, job.lat, job.lon) == ("Ulm, Baden-Württemberg, DE; Wien, AT", "DE", None, None)
    assert "postal_code" not in (job.raw or {})


def test_a_posting_without_a_place_keeps_none(httpx_mock) -> None:
    httpx_mock.add_response(url=SITEMAP, text=_sitemap(PAGE_A))
    httpx_mock.add_response(url=PAGE_A, text=_posting(jobLocation={"@type": "Place", "geo": {"latitude": 0, "longitude": 0}}))

    (job,) = BiteScraper(SITE).fetch()

    assert (job.location, job.locations, job.lat, job.lon) == (None, None, None, None)


@pytest.mark.parametrize(
    ("salary", "expected"),
    [
        ({"currency": "EUR", "minValue": 3500, "maxValue": 4200, "unitText": "MONTH"}, (3500, 4200, "EUR", "MONTH")),
        ({"currency": "eur", "value": {"@type": "QuantitativeValue", "minValue": "48000", "unitText": "YEAR"}},
         (48000, None, "EUR", "YEAR")),
        ({"currency": "EUR", "value": {"@type": "QuantitativeValue", "value": 21.5, "unitText": "HOUR"}},
         (21.5, 21.5, "EUR", "HOUR")),
        ({"currency": "EUR", "minValue": 5000, "maxValue": 4000}, (None, None, None, None)),
        ({"currency": "EUR", "minValue": 0, "maxValue": 0}, (None, None, None, None)),
        ({"currency": None, "minValue": 3500}, (None, None, None, None)),
        ("EUR 4000", (None, None, None, None)),
    ],
)
def test_reads_the_pay_when_the_posting_gives_amounts(httpx_mock, salary: object, expected: tuple[object, ...]) -> None:
    httpx_mock.add_response(url=SITEMAP, text=_sitemap(PAGE_A))
    httpx_mock.add_response(url=PAGE_A, text=_posting(baseSalary=salary))

    (job,) = BiteScraper(SITE).fetch()

    assert (job.salary_min, job.salary_max, job.salary_currency, job.salary_period) == expected


def test_falls_back_to_the_given_name_without_an_employer(httpx_mock) -> None:
    httpx_mock.add_response(url=SITEMAP, text=_sitemap(PAGE_A))
    httpx_mock.add_response(url=PAGE_A, text=_posting(hiringOrganization={"@type": "Organization", "name": " "}))

    (job,) = BiteScraper(SITE, company_name="BG  Verkehr").fetch()

    assert job.company == "BG Verkehr"


def _listed_job(httpx_mock):
    httpx_mock.add_response(url=SITEMAP, text=_sitemap(PAGE_A))
    httpx_mock.add_response(url=PAGE_A, text=_posting(description="<p>alt</p>"))
    scraper = BiteScraper(SITE)
    (job,) = scraper.fetch()
    return scraper, job.model_copy(update={"description": None, "posted_at": None})


def test_get_details_returns_a_filled_copy(httpx_mock) -> None:
    scraper, job = _listed_job(httpx_mock)
    httpx_mock.add_response(url=PAGE_A, text=_posting(title="Neuer Titel"))

    detail = scraper.get_details(job)

    assert detail is not job
    assert (job.description, job.posted_at) == (None, None)
    assert detail.title == "Neuer Titel"
    assert detail.description is not None and detail.description.startswith("Die BG Verkehr")
    assert detail.posted_at == datetime(2026, 11, 19, tzinfo=UTC)


def test_get_details_holds_the_pacer_when_refused(httpx_mock) -> None:
    _, job = _listed_job(httpx_mock)
    httpx_mock.add_response(url=PAGE_A, status_code=429, headers={"Retry-After": "30"})
    pacer = _CountingPacer()

    with pytest.raises(DetailFetchError):
        BiteScraper(SITE, pacer=pacer).get_details(job)  # type: ignore[arg-type]

    assert pacer.held == [(PAGE_A, 30.0)]


def test_get_details_keeps_nothing_of_a_previous_place(httpx_mock) -> None:
    scraper, job = _listed_job(httpx_mock)
    places = [
        {"@type": "Place", "address": {"addressLocality": "Ulm", "addressCountry": "DE"}},
        {"@type": "Place", "address": {"addressLocality": "Wien", "addressCountry": "AT"}},
    ]
    httpx_mock.add_response(url=PAGE_A, text=_posting(jobLocation=places))

    detail = scraper.get_details(job)

    assert (job.country_iso, job.raw) == ("DE", {"postal_code": "81539"})
    assert (detail.location, detail.country_iso, detail.lat, detail.lon, detail.raw) == (
        "Ulm, DE; Wien, AT", "DE", None, None, None,
    )


def test_get_details_keeps_nothing_the_page_no_longer_gives(httpx_mock) -> None:
    httpx_mock.add_response(url=SITEMAP, text=_sitemap(PAGE_A))
    pay = {"@type": "MonetaryAmount", "currency": "EUR", "minValue": 3000, "maxValue": 4000, "unitText": "MONTH"}
    httpx_mock.add_response(url=PAGE_A, text=_posting(baseSalary=pay))
    scraper = BiteScraper(SITE)
    (job,) = scraper.fetch()
    assert (job.salary_min, job.raw, job.description is not None) == (3000, {"postal_code": "81539"}, True)
    httpx_mock.add_response(
        url=PAGE_A,
        text=_posting(
            baseSalary=None, jobLocation=None, description="", datePosted=None, validThrough=None,
            hiringOrganization=None,
        ),
    )

    detail = scraper.get_details(job)

    assert (detail.salary_min, detail.salary_max, detail.salary_currency, detail.salary_period) == (None,) * 4
    assert (detail.location, detail.locations, detail.country_iso, detail.lat, detail.lon, detail.raw) == (None,) * 6
    assert (detail.description, detail.posted_at, detail.application_deadline) == (None, None, None)
    assert (job.company, detail.company) == (
        "Berufsgenossenschaft Verkehrswirtschaft Post-Logistik Telekommunikation", "bewerbung.bg-verkehr.de",
    )


@pytest.mark.parametrize(
    ("country", "code"),
    [("Germany", "DE"), ({"@type": "Country", "name": "Germany"}, "DE"), ("de", "DE"), ("UK", "GB")],
)
def test_reads_a_country_by_its_code_or_name(httpx_mock, country, code) -> None:
    scraper, job = _listed_job(httpx_mock)
    place = {"@type": "Place", "address": {"addressLocality": "Ulm", "addressCountry": country}}
    httpx_mock.add_response(url=PAGE_A, text=_posting(jobLocation=place))

    detail = scraper.get_details(job)

    assert detail.country_iso == code
    assert detail.locations == [JobLocation(label=f"Ulm, {code}", city="Ulm", country_iso=code)]


def test_get_details_keeps_no_type_the_posting_no_longer_gives_alone(httpx_mock) -> None:
    scraper, job = _listed_job(httpx_mock)
    httpx_mock.add_response(url=PAGE_A, text=_posting(employmentType=["FULL_TIME", "PART_TIME"]))

    assert scraper.get_details(job.model_copy(update={"employment_type": "FULL_TIME"})).employment_type is None


def test_get_description_fills_the_job_in_place(httpx_mock) -> None:
    scraper, job = _listed_job(httpx_mock)
    httpx_mock.add_response(url=PAGE_A, text=_posting())

    assert scraper.get_description(job) is not None
    assert job.posted_at == datetime(2026, 11, 19, tzinfo=UTC)


@pytest.mark.parametrize("status", [404, 410])
def test_get_details_reports_a_gone_posting(httpx_mock, status: int) -> None:
    scraper, job = _listed_job(httpx_mock)
    httpx_mock.add_response(url=PAGE_A, status_code=status, text=GONE, is_reusable=True)

    with pytest.raises(PostingClosedError):
        scraper.get_details(job)
    assert scraper.get_description(job) is None


@pytest.mark.parametrize(
    ("status", "headers", "body"),
    [
        (301, {"location": f"https://karriere.other.de/jobposting/{HASH_A}"}, ""),
        (429, {}, "Too Many Requests"), (500, {}, "Error"), (200, {}, "<html>Wartung</html>"),
    ],
)
def test_get_details_reports_an_answer_that_is_not_the_posting(
    httpx_mock, status: int, headers: dict[str, str], body: str,
) -> None:
    scraper, job = _listed_job(httpx_mock)
    httpx_mock.add_response(url=PAGE_A, status_code=status, headers=headers, text=body)

    with pytest.raises(DetailFetchError) as raised:
        scraper.get_details(job)

    assert raised.value.status_code == status


@pytest.mark.parametrize(
    "url",
    [
        f"https://karriere.other.de/jobposting/{HASH_A}", f"http://bewerbung.bg-verkehr.de/jobposting/{HASH_A}",
        f"{SITE}/jobposting/{HASH_A}/apply", f"{SITE}/kontakt",
    ],
)
def test_get_details_reads_no_page_but_a_posting_of_its_site(httpx_mock, url: str) -> None:
    scraper, job = _listed_job(httpx_mock)
    requests = len(httpx_mock.get_requests())

    with pytest.raises(DetailFetchError):
        scraper.get_details(job.model_copy(update={"url": url}))

    assert len(httpx_mock.get_requests()) == requests


LASTMOD = datetime(2026, 11, 19, 13, 28, 24, tzinfo=UTC)


def test_keeps_when_each_posting_last_changed(httpx_mock) -> None:
    httpx_mock.add_response(url=SITEMAP, text=_sitemap(PAGE_A))
    httpx_mock.add_response(url=PAGE_A, text=_posting())

    (job,) = BiteScraper(SITE).fetch()

    assert job.source_updated_at == LASTMOD


def test_an_unchanged_posting_is_taken_from_known_without_reading_its_page(httpx_mock) -> None:
    known: dict = {}
    httpx_mock.add_response(url=SITEMAP, text=_sitemap(PAGE_A))
    httpx_mock.add_response(url=PAGE_A, text=_posting())
    (first,) = BiteScraper(SITE, known=known).fetch()
    assert list(known) == [PAGE_A]

    httpx_mock.add_response(url=SITEMAP, text=_sitemap(PAGE_A))
    (again,) = BiteScraper(SITE, known=known).fetch()
    httpx_mock.add_response(url=SITEMAP, text=_sitemap(PAGE_A))
    (bare,) = BiteScraper(SITE, known=known, include_descriptions=False).fetch()

    assert [str(r.url) for r in httpx_mock.get_requests()] == [SITEMAP, PAGE_A, SITEMAP, SITEMAP]
    assert again.model_dump(exclude={"fetched_at"}) == first.model_dump(exclude={"fetched_at"})
    assert again.fetched_at is not None and first.fetched_at is not None and again.fetched_at >= first.fetched_at
    assert bare.description is None
    assert known[PAGE_A].description == first.description


@pytest.mark.parametrize("lastmod", ["2026-12-01T08:00:00+00:00", None])
def test_a_posting_changed_since_or_without_a_time_is_read_again(httpx_mock, lastmod) -> None:
    known: dict = {}
    httpx_mock.add_response(url=SITEMAP, text=_sitemap(PAGE_A))
    httpx_mock.add_response(url=PAGE_A, text=_posting())
    BiteScraper(SITE, known=known).fetch()

    httpx_mock.add_response(url=SITEMAP, text=_sitemap(PAGE_A, lastmod=lastmod))
    httpx_mock.add_response(url=PAGE_A, text=_posting(title="Neuer Titel"))
    (job,) = BiteScraper(SITE, known=known).fetch()

    assert job.title == "Neuer Titel"
    assert known[PAGE_A].title == "Neuer Titel"
    assert known[PAGE_A].source_updated_at == (datetime(2026, 12, 1, 8, tzinfo=UTC) if lastmod else None)


def test_a_posting_the_sitemap_no_longer_lists_is_closed_whatever_known_holds(httpx_mock) -> None:
    known: dict = {}
    httpx_mock.add_response(url=SITEMAP, text=_sitemap(PAGE_A, PAGE_B))
    httpx_mock.add_response(url=PAGE_A, text=_posting())
    httpx_mock.add_response(url=PAGE_B, text=_posting(HASH_B))
    assert len(BiteScraper(SITE, known=known).fetch()) == 2

    httpx_mock.add_response(url=SITEMAP, text=_sitemap(PAGE_B))

    assert [job.ats_id for job in BiteScraper(SITE, known=known).fetch()] == [HASH_B]


def test_a_posting_that_is_gone_is_not_stored(httpx_mock) -> None:
    known: dict = {}
    httpx_mock.add_response(url=SITEMAP, text=_sitemap(PAGE_A, PAGE_B))
    httpx_mock.add_response(url=PAGE_A, text=_posting())
    httpx_mock.add_response(url=PAGE_B, status_code=410)

    BiteScraper(SITE, known=known).fetch()

    assert list(known) == [PAGE_A]


def test_a_known_posting_without_its_text_is_read_again_for_it(httpx_mock) -> None:
    known: dict = {}
    httpx_mock.add_response(url=SITEMAP, text=_sitemap(PAGE_A))
    httpx_mock.add_response(url=PAGE_A, text=_posting())
    (first,) = BiteScraper(SITE, known=known).fetch()
    known[PAGE_A] = first.model_copy(update={"description": None})

    httpx_mock.add_response(url=SITEMAP, text=_sitemap(PAGE_A))
    httpx_mock.add_response(url=PAGE_A, text=_posting())
    (again,) = BiteScraper(SITE, known=known).fetch()

    assert again.description == first.description
    assert known[PAGE_A].description == first.description
