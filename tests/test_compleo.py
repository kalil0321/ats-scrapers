"""Unit tests for the Compleo sitemap + JSON-LD scraper."""

from __future__ import annotations

import json

import httpx
import pytest

from ats_scrapers.exceptions import CompanyNotFoundError, PostingClosedError, ScraperError
from ats_scrapers.models import ATSType
from ats_scrapers.scrapers.compleo import CompleoScraper, parse_compleo_slug

ROBOTS_TXT = "User-agent: *\nDisallow:\n"

SITEMAP_XML = """<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url>
    <loc>https://eneva.compleo.com.br/Visualizar/223885</loc>
    <lastmod>2026-12-22</lastmod>
  </url>
  <url>
    <loc>https://eneva.compleo.com.br/Visualizar/223843</loc>
  </url>
</urlset>
"""

JOB_LD = {
    "@context": "http://schema.org",
    "@type": "JobPosting",
    "title": "Técnico de Meio Ambiente III",
    "hiringOrganization": {
        "@type": "Organization",
        "name": "Eneva",
        "sameAs": "https://www.eneva.com.br",
    },
    "datePosted": "2026-12-22",
    "employmentType": "Efetivo - CLT",
    "description": "<p>Atuar em licenciamento ambiental.</p><ul><li>Relatórios técnicos</li></ul>",
    "jobLocation": {
        "@type": "Place",
        "address": {
            "@type": "PostalAddress",
            "addressLocality": "Caucaia",
            "addressRegion": "CE",
            "addressCountry": "BR",
        },
    },
}

JOB_HTML = (
    '<!DOCTYPE html><html lang="pt-BR"><head>'
    f'<script type="application/ld+json">{json.dumps(JOB_LD)}</script>'
    "</head><body><h1>Técnico de Meio Ambiente III</h1></body></html>"
)


def _mock_transport(*, sitemap_status: int = 200) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://eneva.compleo.com.br/robots.txt":
            return httpx.Response(200, text=ROBOTS_TXT, request=request)
        if url == "https://eneva.compleo.com.br/sitemap.xml":
            return httpx.Response(sitemap_status, text=SITEMAP_XML, request=request)
        if url == "https://eneva.compleo.com.br/Visualizar/223885":
            return httpx.Response(200, text=JOB_HTML, request=request)
        if url == "https://eneva.compleo.com.br/Visualizar/223843":
            return httpx.Response(404, text="Not Found", request=request)
        return httpx.Response(404, text="Not Found", request=request)

    return httpx.MockTransport(handler)


def test_parse_compleo_slug() -> None:
    assert parse_compleo_slug("eneva") == "eneva"
    assert parse_compleo_slug("https://eneva.compleo.com.br") == "eneva"
    assert parse_compleo_slug("https://Eneva.compleo.com.br/Visualizar/223885") == "eneva"

    for bad in ("www", "ats", "https://www.compleo.com.br", "https://example.com", ""):
        with pytest.raises(ScraperError):
            parse_compleo_slug(bad)


def test_fetch_reads_sitemap_and_jsonld() -> None:
    scraper = CompleoScraper("eneva")
    scraper.transport = _mock_transport()
    jobs = scraper.fetch()

    assert len(jobs) == 1
    job = jobs[0]
    assert job.ats_type is ATSType.COMPLEO
    assert job.ats_id == "eneva.compleo.com.br:223885"
    assert job.title == "Técnico de Meio Ambiente III"
    assert job.company == "Eneva"
    assert str(job.company_website) == "https://www.eneva.com.br/"
    assert job.country_iso == "BR"
    assert job.employment_type == "FULL_TIME"
    assert job.description is not None and "licenciamento ambiental" in job.description


def test_fetch_404_raises_company_not_found() -> None:
    scraper = CompleoScraper("eneva")
    scraper.transport = _mock_transport(sitemap_status=404)
    with pytest.raises(CompanyNotFoundError):
        scraper.fetch()


def test_get_details_and_closed_posting() -> None:
    scraper = CompleoScraper("eneva", include_descriptions=False)
    scraper.transport = _mock_transport()
    listed = scraper.fetch()[0]
    assert listed.description is None

    filled = scraper.get_details(listed)
    assert filled.description is not None and "Relatórios técnicos" in filled.description

    closed = listed.model_copy(update={"url": "https://eneva.compleo.com.br/Visualizar/223843", "ats_id": "223843"})
    with pytest.raises(PostingClosedError):
        scraper.get_details(closed)
