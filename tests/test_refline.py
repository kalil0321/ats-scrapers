"""Unit tests for the Refline Swiss/DACH sitemap + JSON-LD scraper."""

from __future__ import annotations

import json

import httpx
import pytest

from ats_scrapers.exceptions import DetailFetchError, PostingClosedError
from ats_scrapers.models import ATSType
from ats_scrapers.scrapers.refline import ReflineScraper

ROBOTS_TXT = """User-Agent: *
Allow: /
Disallow: /rec01/1/

Sitemap: https://apply.refline.ch/rec01/0/sitemap.xml
Sitemap: https://apply.refline.ch/rec01/1/sitemap.xml
"""

SITEMAP_0 = """<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url>
    <loc>https://apply.refline.ch/107192/0153/pub/1/index.html</loc>
    <lastmod>2026-12-20</lastmod>
  </url>
  <url>
    <loc>https://apply.refline.ch/107192/0153/pub/de/index.html</loc>
    <lastmod>2026-12-20</lastmod>
  </url>
  <url>
    <loc>https://apply.refline.ch/236070/9999/pub/de/index.html</loc>
  </url>
</urlset>
"""

JOB_LD = {
    "@context": "http://schema.org",
    "@type": "JobPosting",
    "title": "Mitarbeiter/in Werkhof 100%",
    "hiringOrganization": {
        "@type": "Organization",
        "name": "Gemeindeverwaltung Urdorf",
        "sameAs": "https://www.urdorf.ch",
    },
    "identifier": {"@type": "PropertyValue", "name": "Refline", "value": "0153"},
    "datePosted": "2026-12-20",
    "employmentType": "FULL_TIME",
    "description": "<p>Strassenunterhalt in Urdorf.</p><ul><li>Winterdienst</li></ul>",
    "jobLocation": {
        "@type": "Place",
        "address": {
            "@type": "PostalAddress",
            "addressLocality": "Urdorf",
            "addressRegion": "ZH",
            "addressCountry": "CH",
        },
    },
}

JOB_HTML = (
    '<!DOCTYPE html><html lang="de"><head>'
    f'<script type="application/ld+json">{json.dumps(JOB_LD)}</script>'
    "</head><body><h1>Mitarbeiter/in Werkhof 100%</h1></body></html>"
)

MISSING_HTML = (
    '<!DOCTYPE html><html lang="de"><body><div id="content">'
    '<div id="missing" class="row page"><div class="title">Die Stelle ist nicht verfügbar.</div></div>'
    "</div></body></html>"
)


def _mock_transport() -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://apply.refline.ch/robots.txt":
            return httpx.Response(200, text=ROBOTS_TXT, request=request)
        if url == "https://apply.refline.ch/rec01/0/sitemap.xml":
            return httpx.Response(200, text=SITEMAP_0, request=request)
        if url == "https://apply.refline.ch/107192/0153/pub/de/index.html":
            return httpx.Response(200, text=JOB_HTML, request=request)
        if url == "https://apply.refline.ch/236070/9999/pub/de/index.html":
            return httpx.Response(200, text=MISSING_HTML, request=request)
        raise AssertionError(f"Unexpected request: {url}")

    return httpx.MockTransport(handler)


def test_fetch_deduplicates_variants_skips_disallowed_and_missing() -> None:
    scraper = ReflineScraper()
    scraper.transport = _mock_transport()
    jobs = scraper.fetch()

    assert len(jobs) == 1
    job = jobs[0]
    assert job.ats_type is ATSType.REFLINE
    assert job.ats_id == "apply.refline.ch:107192/0153"
    assert str(job.url) == "https://apply.refline.ch/107192/0153/pub/de/index.html"
    assert job.title == "Mitarbeiter/in Werkhof 100%"
    assert job.company == "Gemeindeverwaltung Urdorf"
    assert str(job.company_website) == "https://www.urdorf.ch/"
    assert job.country_iso == "CH"
    assert job.employment_type == "FULL_TIME"
    assert job.requisition_id == "0153"
    assert job.description is not None and "Strassenunterhalt" in job.description


def test_get_details_detects_missing_html_and_rejects_bad_url() -> None:
    scraper = ReflineScraper(include_descriptions=False)
    scraper.transport = _mock_transport()
    listed = scraper.fetch()[0]
    assert listed.description is None

    filled = scraper.get_details(listed)
    assert filled.description is not None and "Winterdienst" in filled.description

    closed = listed.model_copy(
        update={"url": "https://apply.refline.ch/236070/9999/pub/de/index.html"}
    )
    with pytest.raises(PostingClosedError):
        scraper.get_details(closed)

    bad = listed.model_copy(update={"url": "https://example.com/107192/0153/pub/de/index.html"})
    with pytest.raises(DetailFetchError):
        scraper.get_details(bad)


def test_fetch_tolerates_isolated_malformed_posting() -> None:
    malformed_ld = {"@context": "http://schema.org", "@type": "JobPosting", "title": "   "}
    malformed_html = (
        f'<html><head><script type="application/ld+json">{json.dumps(malformed_ld)}</script></head></html>'
    )
    sitemap = """<?xml version="1.0" encoding="UTF-8"?>
    <urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
      <url><loc>https://apply.refline.ch/107192/0153/pub/de/index.html</loc></url>
      <url><loc>https://apply.refline.ch/107192/0154/pub/de/index.html</loc></url>
      <url><loc>https://apply.refline.ch/107192/0155/pub/de/index.html</loc></url>
    </urlset>
    """

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://apply.refline.ch/robots.txt":
            return httpx.Response(200, text=ROBOTS_TXT, request=request)
        if url == "https://apply.refline.ch/rec01/0/sitemap.xml":
            return httpx.Response(200, text=sitemap, request=request)
        if url.endswith("/0154/pub/de/index.html"):
            return httpx.Response(200, text=malformed_html, request=request)
        return httpx.Response(200, text=JOB_HTML, request=request)

    scraper = ReflineScraper()
    scraper.transport = httpx.MockTransport(handler)
    jobs = scraper.fetch()
    assert len(jobs) == 2
