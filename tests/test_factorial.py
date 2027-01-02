"""Unit tests for FactorialScraper ({slug}.factorial.com/sitemap.xml)."""

from __future__ import annotations

import httpx
import pytest

from ats_scrapers.exceptions import (
    CompanyNotFoundError,
    DetailFetchError,
    PostingClosedError,
    ScraperError,
)
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers.factorial import FactorialScraper, parse_factorial_slug

SITEMAP_XML = """<?xml version="1.0" encoding="utf-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url>
    <loc>https://4rooks.factorial.com</loc>
  </url>
  <url>
    <loc>https://4rooks.factorial.com/job_posting/inside-sales-executive-295763</loc>
    <lastmod>2026-12-14</lastmod>
  </url>
  <url>
    <loc>https://4rooks.factorial.com/job_posting/closed-role-999999</loc>
  </url>
</urlset>
"""

JOB_HTML = """<!DOCTYPE html>
<html>
<body>
  <h1>Inside Sales Executive</h1>
  <ul>
    <li class="flex items-center border-b border-gray-50 py-4 text-gray-350"><span>Part-time</span></li>
    <li class="flex items-center border-b border-gray-50 py-4 text-gray-350"><span>Remote</span></li>
    <li class="flex items-center border-b border-gray-50 py-4 text-gray-350"><span>Palma, Spain</span></li>
    <li class="flex items-center border-b border-gray-50 py-4 text-gray-350"><span>Sales</span></li>
  </ul>
  <div class="styledText">
    <p>Build outreach for connected device manufacturers.</p>
    <p>At least 20 hours per week.</p>
  </div>
</body>
</html>
"""


def _mock_transport(*, sitemap_status: int = 200) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://4rooks.factorial.com/sitemap.xml":
            return httpx.Response(sitemap_status, text=SITEMAP_XML, request=request)
        if url == "https://4rooks.factorial.com/job_posting/inside-sales-executive-295763":
            return httpx.Response(200, text=JOB_HTML, request=request)
        if url == "https://4rooks.factorial.com/job_posting/closed-role-999999":
            return httpx.Response(301, headers={"location": "https://4rooks.factorial.com/#jobs"}, request=request)
        return httpx.Response(404, text="Not Found", request=request)

    return httpx.MockTransport(handler)


def test_parse_factorial_slug() -> None:
    assert parse_factorial_slug("4Rooks") == "4rooks"
    assert parse_factorial_slug("https://4rooks.factorial.com/job_posting/inside-sales-executive-295763") == "4rooks"
    assert parse_factorial_slug("https://aebgroup.eu4.factorialhr.com/job_posting/role-123") == "aebgroup"
    for bad in ("www", "api", "https://example.com/job_posting/role-1"):
        with pytest.raises(ScraperError):
            parse_factorial_slug(bad)


@pytest.mark.asyncio
async def test_afetch_reads_sitemap_and_parses_posting() -> None:
    scraper = FactorialScraper("4rooks", company_name="4Rooks GmbH")
    scraper.transport = _mock_transport()
    jobs = await scraper.afetch()

    assert len(jobs) == 1
    job = jobs[0]
    assert job.ats_type == ATSType.FACTORIAL
    assert job.ats_id == "295763"
    assert job.title == "Inside Sales Executive"
    assert job.company == "4Rooks GmbH"
    assert job.location == "Palma, Spain"
    assert job.country_iso == "ES"
    assert job.workplace_type == "remote"
    assert job.is_remote is True
    assert job.employment_type == "PART_TIME"
    assert job.department == "Sales"
    assert job.posted_at is None  # never derived from sitemap lastmod
    assert job.description == "Build outreach for connected device manufacturers.\nAt least 20 hours per week."


@pytest.mark.asyncio
async def test_afetch_404_raises_company_not_found() -> None:
    scraper = FactorialScraper("4rooks")
    scraper.transport = _mock_transport(sitemap_status=404)
    with pytest.raises(CompanyNotFoundError):
        await scraper.afetch()


def test_get_details_preserves_uuid_and_handles_closed_and_errors() -> None:
    scraper = FactorialScraper("4rooks", company_name="4Rooks GmbH", include_descriptions=False)
    scraper.transport = _mock_transport()
    listed = scraper.fetch()[0].model_copy(
        update={"uuid": "0194f9d7-c1e0-7000-8000-000000000001"}
    )
    assert listed.description is None

    filled = scraper.get_details(listed)
    assert filled.uuid == listed.uuid
    assert filled.description and "connected device manufacturers" in filled.description

    closed = listed.model_copy(
        update={"url": "https://4rooks.factorial.com/job_posting/closed-role-999999", "ats_id": "999999"}
    )
    with pytest.raises(PostingClosedError):
        scraper.get_details(closed)

    scraper.transport = httpx.MockTransport(lambda req: httpx.Response(503, text="down", request=req))
    with pytest.raises(DetailFetchError) as raised:
        scraper.get_details(listed)
    assert raised.value.status_code == 503
    assert scraper.get_description(listed) is None


ICONS = {
    "contract": "M10.21 1.43l3.025 3.025a.5", "hours": "M8 0a8 8 0 108 8 8.01 8.0", "pay": "M15.239 5.063L11.612 7.48",
    "place": "M16 4.678a1 1 0 00-.437-.8", "team": "M6.335 7.665a2.667 2.667 0",
}


def _posting(**pills: str) -> str:
    items = "".join(
        f"<li class='flex border-b py-4'><span><svg><path d='{ICONS[kind]}'/></svg></span><span>{text}</span></li>"
        for kind, text in pills.items())
    return f"<html><body><h1>Mecánico/a</h1><ul>{items}</ul><ul>{items}</ul><div class='styledText'>Taller.</div></body></html>"


def _read(page: str, host: str = "ontime.factorial.es") -> Job:
    sitemap = SITEMAP_XML.replace("4rooks.factorial.com", host)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sitemap.xml":
            return httpx.Response(200, text=sitemap, request=request)
        if "closed" in request.url.path:
            return httpx.Response(404, request=request)
        return httpx.Response(200, text=page, request=request)

    scraper = FactorialScraper("ontime", company_name="Ontime")
    scraper.transport = httpx.MockTransport(handler)
    [job] = scraper.fetch()
    return job


@pytest.mark.parametrize("host", [
    "ontime.factorial.es", "ontime.eu4.factorial.es", "ontime.factorialhr.com.br",
    "ontime.factorial.fr", "ontime.eu4.factorial.it", "ontime.factorial.mx",
])
def test_a_portal_on_a_country_domain_is_read(host: str) -> None:
    job = _read(_posting(contract="Indefinido", hours="Jornada completa", place="Reus, Cataluña, España"), host)
    assert str(job.url) == f"https://{host}/job_posting/inside-sales-executive-295763"
    assert (job.location, job.employment_type, job.department) == ("Reus, Cataluña, España", "FULL_TIME", None)


def test_a_sitemap_on_an_unknown_host_is_no_empty_board() -> None:
    with pytest.raises(ScraperError, match="unknown host"):
        _read(_posting(place="Reus"), "ontime.example.com")


@pytest.mark.parametrize(("pills", "expected"), [
    ({"contract": "Indefinido", "hours": "Jornada parcial", "pay": "17.000 € - 19.000 € Anual",
      "place": "Híbrido (PINTO, MADRID, España)", "team": "FP Madrid Pinto"},
     {"employment_type": "PART_TIME", "location": "PINTO, MADRID, España", "workplace_type": "hybrid",
      "salary_min": 17000, "salary_max": 19000, "salary_currency": "EUR", "salary_period": "YEAR",
      "department": "FP Madrid Pinto", "is_remote": None}),
    ({"contract": "Indefinit", "hours": "Temps complet", "place": "A distància", "team": "Iconika"},
     {"employment_type": "FULL_TIME", "location": None, "workplace_type": "remote", "is_remote": True,
      "department": "Iconika", "salary_summary": None}),
    ({"contract": "Altres", "hours": "Temps complet", "place": "Híbrid (Barcelona, Barcelona, Espanya)"},
     {"employment_type": "FULL_TIME", "location": "Barcelona, Barcelona, Espanya", "workplace_type": "hybrid"}),
    ({"contract": "Becari", "hours": "Temps complet", "place": "GAVÀ, BARCELONA, Espanya"},
     {"employment_type": "INTERN", "location": "GAVÀ, BARCELONA, Espanya", "workplace_type": None}),
    ({"contract": "Autónomo", "hours": "Tiempo completo", "pay": "1,800 S/ Mensual", "place": "Moquegua, Moquegua, Perú"},
     {"employment_type": "CONTRACT", "salary_min": 1800, "salary_max": 1800, "salary_currency": "PEN",
      "salary_period": "MONTH"}),
    ({"contract": "Clt", "hours": "Tempo integral", "pay": "R$2.000 - R$3.500 Mensal", "place": "São Paulo, SP, Brasil"},
     {"employment_type": "FULL_TIME", "salary_min": 2000, "salary_max": 3500, "salary_currency": "BRL"}),
    ({"contract": "Permanent", "hours": "Full-time", "pay": "€30,000 - €45,000 Annual", "place": "Hybrid (Madrid, Madrid, Spain)"},
     {"salary_min": 30000, "salary_max": 45000, "country_iso": "ES", "workplace_type": "hybrid"}),
    ({"contract": "Beca", "hours": "Fulltime", "pay": "1.789,50 € Mensual", "place": "Presencial"},
     {"employment_type": "INTERN", "salary_min": 1789.5, "salary_period": "MONTH", "location": None,
      "workplace_type": "onsite"}),
    ({"contract": "Unbefristet", "hours": "Parttime", "pay": "2 500 € Mensuel", "place": "100% remoto"},
     {"employment_type": "PART_TIME", "salary_min": 2500, "is_remote": True, "location": None}),
    ({"pay": "€35K - €45K Annual", "place": "Porto, Portugal"},
     {"salary_min": None, "salary_summary": "€35K - €45K Annual", "location": "Porto, Portugal"}),
    ({"pay": "R$2.000,00 - R$3.500,00 Mensal"}, {"salary_min": 2000, "salary_max": 3500, "location": None}),
    ({"contract": "Indefinido", "hours": "Jornada completa", "pay": "0 € - 1 € Anual", "place": "Sevilla, SEVILLA, España"},
     {"salary_min": None, "salary_max": None, "salary_summary": None}),
])
def test_a_pill_states_what_its_icon_says(pills: dict[str, str], expected: dict[str, object]) -> None:
    job = _read(_posting(**pills))
    assert {name: getattr(job, name) for name in expected} == expected


def test_pills_without_a_known_icon_fill_what_the_others_leave_out() -> None:
    page = JOB_HTML.replace("<span>Part-time</span>", f"<svg><path d='{ICONS['hours']}'/></svg><span>Part-time</span>")
    job = _read(page)
    assert (job.employment_type, job.workplace_type, job.location, job.department) == (
        "PART_TIME", "remote", "Palma, Spain", "Sales")

    page = JOB_HTML.replace("<span>Palma", f"<svg><path d='{ICONS['place']}'/></svg><span>Palma")
    job = _read(page)
    assert (job.location, job.department) == ("Palma, Spain", "Sales")


def test_a_page_read_again_settles_what_it_no_longer_states() -> None:
    page = _posting(contract="Indefinido", hours="Jornada completa", place="Madrid, Madrid, España")
    scraper = FactorialScraper("ontime")
    scraper.transport = httpx.MockTransport(lambda request: httpx.Response(200, text=page, request=request))
    before = _read(_posting(place="Híbrido (Madrid, Madrid, España)", pay="20.000 € - 22.000 € Anual", team="Taller"))
    now = scraper.get_details(before)
    assert (now.location, now.workplace_type, now.salary_min, now.salary_summary, now.department) == (
        "Madrid, Madrid, España", None, None, None, None)
