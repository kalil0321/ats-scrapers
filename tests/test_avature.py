"""Tests for the Avature scraper.

Avature pages are server-rendered HTML and the markup varies significantly
between tenants — Bloomberg uses ``article.article--result``, IBM uses
``div.job-item``, Astellas uses table rows. The scraper handles this by
finding `/JobDetail/` anchors and walking up to the wrapping container,
then extracting siblings.

These tests pin:

1. Pagination via ``jobOffset/jobRecordsPerPage`` (the working scheme;
   the old ``pageNumber=N`` was broken on most tenants).
2. Multi-tenant HTML support (Bloomberg, IBM, Astellas, anchor-only).
3. Pseudo-anchor filtering ("Apply", "Save", "Learn More").
4. Retry behaviour and 404 fail-fast.
5. Locale path support (``careers.ibm.com/en_US/...``).
"""

from __future__ import annotations

import asyncio
import html
import itertools
import json
import logging
import socket
import sys
import time
from datetime import datetime
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlencode

import httpx
import pytest

from ats_scrapers import CloudBrowser, RenderedPage, get_scraper_for_url
from ats_scrapers.cloud_browser import PageStatusError
from ats_scrapers.exceptions import CompanyNotFoundError, ScraperError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers import AvatureScraper, ScraperRegistry, get_scraper
from ats_scrapers.scrapers.avature import (
    BROWSER_RETRY_WAITS,
    _apply_detail_to_job,
    _Detail,
    _paginated_search_url,
)


@pytest.fixture(autouse=True)
def _fast_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    import ats_scrapers.scrapers.avature as av
    monkeypatch.setattr(av, "MAX_RETRIES", 1)
    monkeypatch.setattr(av, "RETRY_BASE_DELAY", 0.0)
    monkeypatch.setattr(av, "RATE_LIMIT_WAITS", (0.0, 0.0))
    monkeypatch.setattr(av, "BROWSER_RETRY_WAITS", ())
    monkeypatch.setattr(av, "BROWSER_PAGE_INTERVAL", 0.0)
    monkeypatch.setattr(av, "_BROWSER_PACES", {})


# Avature now enriches each job with a per-job ``/careers/JobDetail/...``
# fetch (best-effort). Tests that don't care about description/metadata
# leave those calls unmocked — relax the unmatched-request check at the
# module level so they don't have to enumerate every detail URL.
pytestmark = pytest.mark.httpx_mock(
    assert_all_requests_were_expected=False,
)


def _url(slug: str, offset: int) -> str:
    return (
        f"https://{slug}.avature.net/careers/SearchJobs/"
        f"?jobOffset={offset}&jobRecordsPerPage=12"
    )


# A listing page past the last job.
EMPTY_LISTING = (
    '<html><head><meta name="avature.portal.id" content="1"></head>'
    "<body><p>0 results</p></body></html>"
)


# --- Registry ---------------------------------------------------------------


def test_registry_resolves_avature() -> None:
    assert ScraperRegistry.get(ATSType.AVATURE) is AvatureScraper


def test_get_scraper_returns_avature() -> None:
    s = get_scraper("avature", "bloomberg")
    assert isinstance(s, AvatureScraper)


# --- Pagination URL form ----------------------------------------------------


def test_uses_joboffset_pagination_not_pagenumber(httpx_mock) -> None:
    """Pagination MUST be ``jobOffset/jobRecordsPerPage`` — the legacy
    ``pageNumber=N`` query was broken on most real tenants."""
    httpx_mock.add_response(
        url=_url("acme", 0),
        text='<a href="/careers/JobDetail/Engineer/1">Engineer</a>',
    )
    scraper = AvatureScraper("acme")
    jobs = scraper.fetch()
    assert len(jobs) == 1
    assert not scraper.reads_in_browser


# --- Tenant-specific markup -------------------------------------------------


BLOOMBERG_PAGE = """
<html><body>
<article class="article article--result" id="article--1">
  <div class="article__header">
    <div class="article__header__text">
      <h3 class="article__header__text__title title">
        <a class="link" href="https://acme.avature.net/careers/JobDetail/Streaming-Operator/19445">
          Streaming Transmissions Operator - Contract
        </a>
      </h3>
      <div class="article__header__text__subtitle">
        <span class="list-item-location">New York, NY, United States</span>
      </div>
    </div>
  </div>
  <div class="article__footer">
    <a class="button button--primary" href="https://acme.avature.net/careers/JobDetail/Streaming-Operator/19445">
      Apply
    </a>
  </div>
</article>
</body></html>
"""

IBM_PAGE = """
<html><body>
<div class="job-item" data-job-id="42">
  <h2 class="job-title">
    <a href="/careers/JobDetail/Senior-Engineer/9001">Senior Engineer</a>
  </h2>
  <span class="job-location">Armonk, NY</span>
  <span class="department">Cloud Platform</span>
</div>
</body></html>
"""

ANCHOR_ONLY_PAGE = """
<html><body>
  <a href="/careers/JobDetail/Designer/2">Product Designer</a>
  <a href="/careers/JobDetail/PM/3">Product Manager</a>
</body></html>
"""


def test_parses_bloomberg_style_article(httpx_mock) -> None:
    """Bloomberg markup uses ``article.article--result`` with title in
    ``.article__header__text__title`` and location in
    ``.list-item-location``. Extracting all three is essential for
    Bloomberg-scale tenants (~500 jobs)."""
    httpx_mock.add_response(url=_url("acme", 0), text=BLOOMBERG_PAGE)
    jobs = AvatureScraper("acme").fetch()
    assert len(jobs) == 1
    assert jobs[0].title == "Streaming Transmissions Operator - Contract"
    assert jobs[0].location == "New York, NY, United States"
    assert jobs[0].ats_id == "19445"
    assert str(jobs[0].url) == "https://acme.avature.net/careers/JobDetail/Streaming-Operator/19445"


@pytest.mark.parametrize(("listed", "company"), [("DHL Group", "DHL Group"), (" ", "Acme"), (None, "Acme")])
def test_jobs_take_the_listed_name_else_the_address(httpx_mock, listed, company) -> None:
    httpx_mock.add_response(url=_url("acme", 0), text=BLOOMBERG_PAGE)
    jobs = AvatureScraper("acme", company_name=listed).fetch()
    assert [j.company for j in jobs] == [company]


def test_parses_ibm_style_div_with_data_job_id(httpx_mock) -> None:
    httpx_mock.add_response(url=_url("acme", 0), text=IBM_PAGE)
    jobs = AvatureScraper("acme").fetch()
    assert jobs[0].title == "Senior Engineer"
    assert jobs[0].location == "Armonk, NY"
    assert jobs[0].department == "Cloud Platform"
    assert jobs[0].ats_id == "9001"


def test_parses_anchor_only_fallback_markup(httpx_mock) -> None:
    """If the page has no recognized wrapper element (very old tenants),
    just the anchors must still produce jobs."""
    httpx_mock.add_response(url=_url("acme", 0), text=ANCHOR_ONLY_PAGE)
    jobs = AvatureScraper("acme").fetch()
    assert {j.title for j in jobs} == {"Product Designer", "Product Manager"}
    assert {j.location for j in jobs} == {None}
    assert {j.ats_id for j in jobs} == {"2", "3"}


# --- Pseudo-anchor filtering ------------------------------------------------


def test_skips_apply_button_anchor(httpx_mock) -> None:
    """Bloomberg's ``article__footer`` has TWO ``/JobDetail/`` anchors per
    job: the title link and an "Apply" button. We must dedupe, NOT emit the
    job twice and NOT use "Apply" as a title."""
    httpx_mock.add_response(url=_url("acme", 0), text=BLOOMBERG_PAGE)
    jobs = AvatureScraper("acme").fetch()
    assert len(jobs) == 1
    assert jobs[0].title != "Apply"


def test_pseudo_only_anchors_are_filtered(httpx_mock) -> None:
    """A pseudo-anchor with no real title context should be dropped."""
    page = """
    <html><body>
      <a href="/careers/JobDetail/Apply/123">Apply</a>
      <a href="/careers/JobDetail/Real/456">Real Engineer</a>
    </body></html>
    """
    httpx_mock.add_response(url=_url("acme", 0), text=page)
    jobs = AvatureScraper("acme").fetch()
    assert [j.title for j in jobs] == ["Real Engineer"]


def test_parses_job_detail_links_keyed_by_job_id_query(httpx_mock) -> None:
    """Booz Allen links jobs as ``JobDetail?jobId=N``."""
    page = """
    <html><body>
    <article class="article article--result">
      <h3 class="article__header__text__title">
        <a href="https://acme.avature.net/careers/JobDetail?jobId=132998">Data Scientist</a>
      </h3>
      <a href="https://acme.avature.net/careers/ApplicationMethods?jobId=132998">Apply</a>
    </article>
    </body></html>
    """
    httpx_mock.add_response(url=_url("acme", 0), text=page)

    [job] = AvatureScraper("acme").fetch()

    assert job.ats_id == "132998"
    assert job.title == "Data Scientist"
    assert str(job.url) == "https://acme.avature.net/careers/JobDetail?jobId=132998"


def test_parses_folder_detail_links_and_pages_by_folder_offset(httpx_mock) -> None:
    """Epic, Rosewood and others link jobs as ``FolderDetail`` pages."""
    def page(start: int, count: int, link: str = "") -> str:
        anchors = "".join(
            f'<article class="article article--result"><h3><a href='
            f'"https://acme.avature.net/careers/FolderDetail/Job-{i}/{i}">Job {i}</a>'
            f"</h3></article>"
            for i in range(start, start + count)
        )
        return f"<html><body>{anchors}{link}</body></html>"

    httpx_mock.add_response(
        url=_url("acme", 0),
        text=page(
            0, 10,
            '<a class="paginationNextLink" href="https://acme.avature.net/careers/'
            'SearchJobs/?folderRecordsPerPage=10&amp;folderOffset=10">Next</a>',
        ),
    )
    httpx_mock.add_response(
        url="https://acme.avature.net/careers/SearchJobs/?folderRecordsPerPage=10&folderOffset=10",
        text=page(10, 3),
    )

    jobs = AvatureScraper("acme").fetch()

    assert [j.ats_id for j in jobs] == [str(i) for i in range(13)]
    assert jobs[0].title == "Job 0"


def test_parses_a_renamed_detail_page(httpx_mock) -> None:
    page = """
    <html><body><article class="article article--result">
      <h3><a class="link" href="https://acme.avature.net/careers/Job-Description/Analyst-Albany-NY/44970">Analyst</a></h3>
    </article></body></html>
    """
    httpx_mock.add_response(url=_url("acme", 0), text=page)

    [job] = AvatureScraper("acme").fetch()

    assert (job.ats_id, job.title) == ("44970", "Analyst")


def test_share_links_are_not_jobs(httpx_mock) -> None:
    page = """
    <html><body><article class="article article--result">
      <h3><a href="https://acme.avature.net/careers/JobDetail/Crew/21590">Crew</a></h3>
      <a href="mailto:?body=https://acme.avature.net/careers/JobDetail/Crew/21590">Share</a>
      <a href="https://twitter.com/intent/tweet?url=https://acme.avature.net/careers/JobDetail/Crew/21590">Tweet</a>
    </article></body></html>
    """
    httpx_mock.add_response(url=_url("acme", 0), text=page)

    jobs = AvatureScraper("acme").fetch()

    assert [j.ats_id for j in jobs] == ["21590"]


# --- Pages without job links ------------------------------------------------


def test_board_that_says_it_has_no_jobs_is_empty(httpx_mock) -> None:
    page = """
    <html><head><link href="/ASSET/portal/avature.css" rel="stylesheet"></head><body>
      <div class="list-controls__text__legend" aria-label="0 results"></div>
      <h3 class="article__header__text__title">No jobs found</h3>
    </body></html>
    """
    httpx_mock.add_response(url=_url("acme", 0), text=page)

    assert AvatureScraper("acme").fetch() == []


@pytest.mark.parametrize(
    "count",
    [
        '<div class="list-controls__text__legend" aria-label="432 results"></div>',
        '<div aria-label="432 results" class="list-controls__text__legend"></div>',
        '<span class="jobPaginationLegend">1-20 of 169 results</span>',
    ],
)
def test_listing_with_results_but_no_readable_job_raises(httpx_mock, count: str) -> None:
    page = f"""
    <html><body><p>Powered by Avature</p>{count}
      <a href="https://acme.avature.net/careers/Unknown-Page/Analyst/44970">Analyst</a>
    </body></html>
    """
    httpx_mock.add_response(url=_url("acme", 0), text=page)

    with pytest.raises(ScraperError, match="no job link could be read"):
        AvatureScraper("acme").fetch()


def test_board_that_redirects_off_avature_is_not_found(httpx_mock) -> None:
    httpx_mock.add_response(
        url=_url("acme", 0), status_code=301, headers={"Location": "https://careers.acme.example/en"},
    )
    httpx_mock.add_response(
        url="https://careers.acme.example/en", text="<html><body>Search jobs</body></html>",
    )

    with pytest.raises(CompanyNotFoundError, match=r"careers\.acme\.example"):
        AvatureScraper("acme").fetch()


def test_page_that_is_not_an_avature_listing_raises(httpx_mock) -> None:
    httpx_mock.add_response(url=_url("acme", 0), text="<html><body>Maintenance</body></html>")

    with pytest.raises(ScraperError, match="not an Avature listing") as excinfo:
        AvatureScraper("acme").fetch()
    assert not isinstance(excinfo.value, CompanyNotFoundError)


# --- Pagination & termination ----------------------------------------------


def test_paginates_through_full_set(httpx_mock) -> None:
    """Three pages: 12 jobs, 12 jobs, 5 jobs (short — terminates)."""
    def mkpage(start: int, count: int) -> str:
        anchors = [
            f'<a href="/careers/JobDetail/Job/{i}">Job {i}</a>'
            for i in range(start, start + count)
        ]
        return f"<html><body>{''.join(anchors)}</body></html>"

    httpx_mock.add_response(url=_url("acme", 0), text=mkpage(0, 12))
    httpx_mock.add_response(url=_url("acme", 12), text=mkpage(12, 12))
    httpx_mock.add_response(url=_url("acme", 24), text=mkpage(24, 5))
    jobs = AvatureScraper("acme").fetch()
    assert len(jobs) == 29
    assert {j.ats_id for j in jobs} == {str(i) for i in range(29)}


def test_pagination_dedupes_overlapping_pages(httpx_mock) -> None:
    """If a tenant returns the same job in two consecutive pages (rare —
    listing shifts mid-scrape), output keeps each job once. Page 1 must be
    a full 12 to actually trigger the page-2 fetch."""
    page_1 = "".join(
        f'<a href="/careers/JobDetail/Job/{i}">Job {i}</a>' for i in range(12)
    )
    # Page 2 has 11 entries: 8 dupes from page 1 + 3 new jobs (12-15).
    page_2 = "".join(
        f'<a href="/careers/JobDetail/Job/{i}">Job {i}</a>' for i in [4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14]
    )
    httpx_mock.add_response(url=_url("acme", 0), text=page_1)
    httpx_mock.add_response(url=_url("acme", 12), text=page_2)
    jobs = AvatureScraper("acme").fetch()
    assert {j.ats_id for j in jobs} == {str(i) for i in range(15)}


def test_full_page_followed_by_empty_terminates(httpx_mock) -> None:
    """A full page-1 + empty page-2 must terminate. Without this, the
    bounded MAX_PAGES is the only safety net — too easy to runaway."""
    page_1 = "".join(
        f'<a href="/careers/JobDetail/Job/{i}">Job {i}</a>' for i in range(12)
    )
    httpx_mock.add_response(url=_url("acme", 0), text=page_1)
    httpx_mock.add_response(url=_url("acme", 12), text=EMPTY_LISTING)
    jobs = AvatureScraper("acme").fetch()
    assert len(jobs) == 12


def test_page_without_jobs_that_is_not_a_listing_fails_the_board(httpx_mock) -> None:
    httpx_mock.add_response(url=_url("acme", 0), text=_rows(range(12)))
    # Not a portal page, though it names the site.
    httpx_mock.add_response(
        url=_url("acme", 12), text="<html><body>Could not reach acme.avature.net</body></html>",
    )

    with pytest.raises(ScraperError, match=r"not an Avature listing at offset=12 after 12 jobs"):
        AvatureScraper("acme").fetch()


def _linked_pages(httpx_mock, first_url: str, page_url: str, per_page: int, total: int) -> None:
    """Pages of ``per_page`` jobs, each linking to the next at ``page_url``
    (formatted with the offset) and echoing its own offset in a language
    link, as Avature portals do."""
    for offset in range(0, total, per_page):
        anchors = "".join(
            f'<a href="/careers/JobDetail/Job/{i}">Job {i}</a>'
            for i in range(offset, min(offset + per_page, total))
        )
        own = page_url.format(offset=offset).replace("&", "&amp;")
        nxt = ""
        if offset + per_page < total:
            link = page_url.format(offset=offset + per_page).replace("&", "&amp;")
            nxt = f'<a class="paginationNextLink" href="{link}">Next</a>'
        httpx_mock.add_response(
            url=first_url if offset == 0 else page_url.format(offset=offset),
            text=f'<html><body><a href="{own}">FR</a>{anchors}{nxt}</body></html>',
        )


def test_portal_serving_fewer_rows_than_asked_is_read_to_the_end(httpx_mock) -> None:
    """careers.avature.net answers ``jobRecordsPerPage=12`` with 6 rows and
    links to the next page at ``jobOffset=6``."""
    _linked_pages(
        httpx_mock,
        _url("acme", 0),
        "https://acme.avature.net/careers/SearchJobs/?jobRecordsPerPage=6&jobOffset={offset}",
        per_page=6,
        total=19,
    )

    jobs = AvatureScraper("acme").fetch()

    assert {j.ats_id for j in jobs} == {str(i) for i in range(19)}


def test_portal_paging_by_project_offset_is_read_to_the_end(httpx_mock) -> None:
    _linked_pages(
        httpx_mock,
        _url("acme", 0),
        "https://acme.avature.net/careers/SearchJobs/?projectRecordsPerPage=10&projectOffset={offset}",
        per_page=10,
        total=25,
    )

    jobs = AvatureScraper("acme").fetch()

    assert len(jobs) == 25


def test_pages_follow_the_host_a_portal_redirects_to(httpx_mock) -> None:
    """The redirect drops ``jobOffset``; the page's links carry it."""
    _linked_pages(
        httpx_mock,
        _url("acme", 0),
        "https://jobs.acme.example/en_US/SearchJobs/?jobRecordsPerPage=10&jobOffset={offset}",
        per_page=10,
        total=25,
    )

    jobs = AvatureScraper("acme").fetch()

    assert len(jobs) == 25


def test_page_guard_raises_instead_of_truncating(httpx_mock, monkeypatch) -> None:
    import ats_scrapers.scrapers.avature as av

    monkeypatch.setattr(av, "MAX_PAGES", 2)
    for offset in (0, 12):
        anchors = "".join(
            f'<a href="/careers/JobDetail/Job/{i}">Job {i}</a>'
            for i in range(offset, offset + 12)
        )
        httpx_mock.add_response(url=_url("acme", offset), text=f"<html><body>{anchors}</body></html>")

    with pytest.raises(ScraperError, match="after 2 pages"):
        AvatureScraper("acme").fetch()


def test_relative_page_links_follow_the_host_that_served_the_page(httpx_mock) -> None:
    """After the redirect, a relative link names a path on the new host."""
    new_search = "https://jobs.acme.example/en_US/SearchJobs/"

    def page(start: int, count: int, link: str = "") -> str:
        anchors = "".join(
            f'<a href="https://jobs.acme.example/en_US/JobDetail/Job/{i}">Job {i}</a>'
            for i in range(start, start + count)
        )
        return f"<html><body>{anchors}{link}</body></html>"

    httpx_mock.add_response(
        url=_url("acme", 0), status_code=302, headers={"Location": new_search},
    )
    httpx_mock.add_response(
        url=new_search,
        text=page(0, 10, '<a href="/en_US/SearchJobs/?jobRecordsPerPage=10&amp;jobOffset=10">2</a>'),
    )
    httpx_mock.add_response(
        url=f"{new_search}?jobRecordsPerPage=10&jobOffset=10", text=page(10, 5),
    )

    jobs = AvatureScraper("acme").fetch()

    assert len(jobs) == 15


# --- URL forms --------------------------------------------------------------


def test_full_base_url_is_supported_for_custom_domain_tenants(httpx_mock) -> None:
    """IBM and similar custom-domain tenants pass the full base URL as
    ``company_slug``. The scraper must use it as-is rather than guessing
    `careers.ibm.com.avature.net`."""
    base = "https://careers.example.com/en_US"
    url = (
        f"{base}/careers/SearchJobs/?jobOffset=0&jobRecordsPerPage=12"
    )
    httpx_mock.add_response(
        url=url, text='<a href="/careers/JobDetail/Eng/1">Eng</a>',
    )
    jobs = AvatureScraper(base).fetch()
    assert len(jobs) == 1
    assert str(jobs[0].url) == "https://careers.example.com/en_US/careers/JobDetail/Eng/1"


def test_full_base_url_with_custom_search_path_is_supported(httpx_mock) -> None:
    """Some custom-domain tenants use `/jobs/SearchJobs` or other portal
    prefixes instead of the default `/careers/SearchJobs`."""
    base = "https://jobs.example.com/jobs"
    httpx_mock.add_response(
        url=f"{base}/SearchJobs/?jobOffset=0&jobRecordsPerPage=12",
        text='<a href="/jobs/ProjectDetail/Eng/1">Eng</a>',
    )

    jobs = AvatureScraper(base).fetch()

    assert len(jobs) == 1
    assert str(jobs[0].url) == "https://jobs.example.com/jobs/ProjectDetail/Eng/1"


def test_full_searchjobs_url_is_supported(httpx_mock) -> None:
    base = "https://company.example.com/custom/SearchJobs"
    httpx_mock.add_response(
        url=f"{base}/?jobOffset=0&jobRecordsPerPage=12",
        text='<a href="/custom/JobDetail/Eng/1">Eng</a>',
    )

    jobs = AvatureScraper(base).fetch()

    assert len(jobs) == 1
    assert str(jobs[0].url) == "https://company.example.com/custom/JobDetail/Eng/1"


def test_searchjobs_maps_pipeline_variant_is_supported(httpx_mock) -> None:
    base = "https://company.example.com/en_US/jobs/SearchJobsMaps"
    httpx_mock.add_response(
        url=f"{base}/?pipelineOffset=0",
        text=(
            '<li class="list__item">'
            '<div class="list__item__text__title">'
            '<a href="https://company.example.com/en_US/jobs/'
            'PipelineDetail?pipelineId=123">Retail Specialist</a>'
            "</div>"
            '<div class="list__item__text__subtitle">'
            "<span>Chicago, Illinois, United States</span>"
            "</div>"
            "</li>"
        ),
    )

    jobs = AvatureScraper(base).fetch()

    assert len(jobs) == 1
    assert jobs[0].ats_id == "123"
    assert jobs[0].title == "Retail Specialist"
    assert str(jobs[0].url) == (
        "https://company.example.com/en_US/jobs/PipelineDetail?pipelineId=123"
    )


def test_searchjobs_maps_direct_pagination_uses_pipeline_offsets(httpx_mock) -> None:
    base = "https://company.example.com/en_US/jobs/SearchJobsMaps"

    def mkpage(start: int, count: int) -> str:
        return "".join(
            "<li class='list__item'>"
            "<div class='list__item__text__title'>"
            f"<a href='/en_US/jobs/PipelineDetail?pipelineId={i}'>Job {i}</a>"
            "</div>"
            "<div class='list__item__text__subtitle'><span>Remote</span></div>"
            "</li>"
            for i in range(start, start + count)
        )

    httpx_mock.add_response(url=f"{base}/?pipelineOffset=0", text=mkpage(0, 30))
    httpx_mock.add_response(url=f"{base}/?pipelineOffset=30", text=mkpage(30, 1))

    jobs = AvatureScraper(base).fetch()

    assert len(jobs) == 31
    assert jobs[-1].ats_id == "30"
    assert str(jobs[0].url) == (
        "https://company.example.com/en_US/jobs/PipelineDetail?pipelineId=0"
    )


def test_searchjobs_maps_query_params_are_preserved(httpx_mock) -> None:
    base = "https://company.example.com/en_US/jobs/SearchJobsMaps?folderId=abc&lang=en"
    expected_url = (
        "https://company.example.com/en_US/jobs/SearchJobsMaps/"
        "?folderId=abc&lang=en&pipelineOffset=0"
    )
    httpx_mock.add_response(
        url=expected_url,
        text=(
            "<li class='list__item'>"
            "<div class='list__item__text__title'>"
            "<a href='/en_US/jobs/PipelineDetail?pipelineId=123'>Retail Specialist</a>"
            "</div>"
            "</li>"
        ),
    )

    jobs = AvatureScraper(base).fetch()

    assert len(jobs) == 1
    assert str(jobs[0].url) == (
        "https://company.example.com/en_US/jobs/PipelineDetail?pipelineId=123"
    )


def test_paginated_search_url_preserves_searchjobs_maps_query_params() -> None:
    base = "https://company.example.com/en_US/jobs/SearchJobsMaps?folderId=abc&lang=en"

    url = _paginated_search_url(base, 30)

    assert url == (
        "https://company.example.com/en_US/jobs/SearchJobsMaps/"
        "?folderId=abc&lang=en&pipelineOffset=30"
    )


# --- Error handling --------------------------------------------------------


def test_404_raises_company_not_found(httpx_mock) -> None:
    httpx_mock.add_response(url=_url("missing", 0), status_code=404)
    with pytest.raises(CompanyNotFoundError):
        AvatureScraper("missing").fetch()


def test_404_does_not_retry(monkeypatch, httpx_mock) -> None:
    import ats_scrapers.scrapers.avature as av
    monkeypatch.setattr(av, "MAX_RETRIES", 3)
    httpx_mock.add_response(url=_url("missing", 0), status_code=404)
    with pytest.raises(CompanyNotFoundError):
        AvatureScraper("missing").fetch()


def _dns_error(errno: int) -> httpx.ConnectError:
    exc = httpx.ConnectError(f"[Errno {errno}] DNS lookup failed")
    exc.__cause__ = socket.gaierror(errno, "DNS lookup failed")
    return exc


@pytest.mark.parametrize(
    "errno", [socket.EAI_NONAME, getattr(socket, "EAI_NODATA", socket.EAI_NONAME)],
)
def test_unresolvable_host_raises_company_not_found(
    monkeypatch, httpx_mock, errno,
) -> None:
    import ats_scrapers.scrapers.avature as av
    monkeypatch.setattr(av, "MAX_RETRIES", 3)
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    httpx_mock.add_exception(_dns_error(errno), url=_url("gone", 0))
    with pytest.raises(CompanyNotFoundError, match="does not resolve"):
        AvatureScraper("gone").fetch()


def _dns(monkeypatch, missing: tuple[str, ...] = (), errno: int = socket.EAI_NONAME) -> list[str]:
    """Answer lookups without the network: hosts in ``missing`` have no address."""
    import ats_scrapers.scrapers.avature as av
    asked: list[str] = []

    def getaddrinfo(host, port, *args, **kwargs):
        asked.append(host)
        if host in missing or "*" in missing:
            raise socket.gaierror(errno, "no address")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.1", port))]

    monkeypatch.setattr(av.socket, "getaddrinfo", getaddrinfo)
    return asked


def test_failed_lookup_behind_an_environment_proxy_is_not_not_found(
    monkeypatch, httpx_mock,
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:8080")
    _dns(monkeypatch)
    httpx_mock.add_exception(_dns_error(socket.EAI_NONAME), url=_url("acme", 0), is_reusable=True)
    with pytest.raises(ScraperError) as excinfo:
        AvatureScraper("acme").fetch()
    assert not isinstance(excinfo.value, CompanyNotFoundError)


def test_transient_dns_failure_stays_a_scraper_error(httpx_mock) -> None:
    httpx_mock.add_exception(_dns_error(socket.EAI_AGAIN), url=_url("acme", 0))
    with pytest.raises(ScraperError) as excinfo:
        AvatureScraper("acme").fetch()
    assert not isinstance(excinfo.value, CompanyNotFoundError)


def test_aws_waf_challenge_is_reported_without_retrying(
    monkeypatch, httpx_mock,
) -> None:
    import ats_scrapers.scrapers.avature as av
    monkeypatch.setattr(av, "MAX_RETRIES", 3)
    httpx_mock.add_response(
        url=_url("acme", 0),
        status_code=202,
        headers={"x-amzn-waf-action": "challenge"},
        text="<html><script>window.gokuProps = {};</script></html>",
    )
    with pytest.raises(ScraperError, match=r"AWS WAF.*cloud_browser"):
        AvatureScraper("acme").fetch()


@pytest.fixture
def refused_to_httpcloak(monkeypatch: pytest.MonkeyPatch, httpx_mock) -> None:
    """The listing answers 406 to httpx and to httpcloak."""
    import ats_scrapers.scrapers.avature as av

    async def refused(self, base: str, company: str) -> list:
        raise av._BlockedTenantError(base)

    monkeypatch.setattr(av.AvatureScraper, "_fetch_via_httpcloak", refused)
    httpx_mock.add_response(url=_url("acme", 0), status_code=406)


class FakeBrowser(CloudBrowser):
    """Serves ``pages`` by URL and raises for any other address."""

    def __init__(self, pages: dict[str, RenderedPage]) -> None:
        self.pages = pages
        self.requested: list[str] = []

    async def render(self, url: str) -> RenderedPage:
        self.requested.append(url)
        if url not in self.pages:
            raise RuntimeError(f"no page at {url}")
        return self.pages[url]


def _detail_page(text: str) -> str:
    return (
        '<div class="article--details"><div class="article__content__view__field">'
        f'<div class="article__content__view__field__value">{text}</div>'
        "</div></div>"
    )


def test_refused_board_without_a_cloud_browser_raises(refused_to_httpcloak) -> None:
    with pytest.raises(ScraperError, match=r"refused the listing \(406\).*cloud_browser"):
        AvatureScraper("acme").fetch()


def test_refused_board_is_read_through_the_cloud_browser(refused_to_httpcloak) -> None:
    jobs_url = "https://acme.avature.net/en_US/careers"
    browser = FakeBrowser({
        # Redirected: the next-page link is relative to the address that answered.
        _url("acme", 0): RenderedPage(
            html=(
                f'<a href="{jobs_url}/JobDetail/Engineer/1">Engineer</a>'
                f'<a href="{jobs_url}/JobDetail/Designer/2">Designer</a>'
                '<a href="?jobOffset=12&amp;jobRecordsPerPage=12">Next</a>'
            ),
            url=f"{jobs_url}/SearchJobs/?jobOffset=0",
        ),
        f"{jobs_url}/SearchJobs/?jobOffset=12&jobRecordsPerPage=12": RenderedPage(
            html=f'<a href="{jobs_url}/JobDetail/Analyst/3">Analyst</a>',
            url=f"{jobs_url}/SearchJobs/?jobOffset=12&jobRecordsPerPage=12",
        ),
        f"{jobs_url}/JobDetail/Engineer/1": RenderedPage(
            html=_detail_page("Build the scraper."), url=f"{jobs_url}/JobDetail/Engineer/1",
        ),
    })

    jobs = AvatureScraper("acme", cloud_browser=browser).fetch()

    assert [(j.ats_id, j.description) for j in jobs] == [
        ("1", "Build the scraper."), ("2", None), ("3", None),
    ]


def test_aws_waf_challenge_is_read_through_the_cloud_browser(
    monkeypatch: pytest.MonkeyPatch, httpx_mock,
) -> None:
    import ats_scrapers.scrapers.avature as av

    async def never(self, base: str, company: str) -> list:
        raise AssertionError("httpcloak cannot pass a JavaScript challenge")

    monkeypatch.setattr(av.AvatureScraper, "_fetch_via_httpcloak", never)
    httpx_mock.add_response(
        url=_url("acme", 0),
        status_code=202,
        headers={"x-amzn-waf-action": "challenge"},
        text="<html><script>window.gokuProps = {};</script></html>",
    )
    jobs_url = "https://acme.avature.net/en_US/careers"
    browser = FakeBrowser({
        _url("acme", 0): RenderedPage(
            html=f'<a href="{jobs_url}/JobDetail/Engineer/1">Engineer</a>', url=_url("acme", 0),
        ),
    })

    jobs = AvatureScraper("acme", cloud_browser=browser).fetch()

    assert [j.ats_id for j in jobs] == ["1"]
    assert browser.requested[0] == _url("acme", 0)


_UNVERIFIED = (
    "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: "
    "unable to get local issuer certificate (_ssl.c:1001)"
)


def test_board_whose_certificate_cannot_be_verified_is_read_in_the_cloud_browser(
    monkeypatch, httpx_mock,
) -> None:
    import ats_scrapers.scrapers.avature as av

    async def never(self, base: str, company: str) -> list:
        raise AssertionError("httpcloak verifies the certificate as well")

    monkeypatch.setattr(av.AvatureScraper, "_fetch_via_httpcloak", never)
    httpx_mock.add_exception(httpx.ConnectError(_UNVERIFIED), url=_url("acme", 0))
    browser = FakeBrowser({
        _url("acme", 0): RenderedPage(html=_rows(range(3)), url=_url("acme", 0)),
    })

    jobs = AvatureScraper("acme", cloud_browser=browser, include_descriptions=False).fetch()

    assert _ids(jobs) == {"0", "1", "2"}


def test_board_whose_certificate_cannot_be_verified_without_a_browser_raises(httpx_mock) -> None:
    httpx_mock.add_exception(httpx.ConnectError(_UNVERIFIED), url=_url("acme", 0))

    with pytest.raises(ScraperError, match="certificate that could not be verified"):
        AvatureScraper("acme").fetch()


def test_refused_board_whose_cloud_browser_fails_raises(refused_to_httpcloak) -> None:
    browser = FakeBrowser({})

    with pytest.raises(ScraperError, match=r"cloud browser failed: no page at"):
        AvatureScraper("acme", cloud_browser=browser).fetch()
    assert browser.requested == [_url("acme", 0)]


class FlakyBrowser(FakeBrowser):
    """:class:`FakeBrowser` failing the first ``failures`` renders of ``url``."""

    def __init__(self, pages: dict[str, RenderedPage], url: str, failures: int) -> None:
        super().__init__(pages)
        self.url, self.failures = url, failures

    async def render(self, url: str) -> RenderedPage:
        if url == self.url and self.failures:
            self.failures -= 1
            self.requested.append(url)
            raise RuntimeError("Target page, context or browser has been closed")
        return await super().render(url)


@pytest.fixture
def challenged(httpx_mock) -> None:
    """The listing answers httpx with an AWS WAF challenge."""
    httpx_mock.add_response(
        url=_url("acme", 0), status_code=202, headers={"x-amzn-waf-action": "challenge"},
    )


def _listing_pages(total: int) -> dict[str, RenderedPage]:
    """Pages of 12 jobs, each linking to the next."""
    pages = {}
    for offset in range(0, total, 12):
        following = offset + 12
        link = (
            f'<a href="?jobOffset={following}&amp;jobRecordsPerPage=12">Next</a>'
            if following < total else ""
        )
        pages[_url("acme", offset)] = RenderedPage(
            html=_rows(range(offset, min(following, total))) + link, url=_url("acme", offset),
        )
    return pages


def test_a_listing_page_the_browser_failed_to_load_is_rendered_again(
    challenged, monkeypatch,
) -> None:
    import ats_scrapers.scrapers.avature as av
    monkeypatch.setattr(av, "BROWSER_RETRY_WAITS", (0.0, 0.0, 0.0, 0.0))
    browser = FlakyBrowser(_listing_pages(15), _url("acme", 12), failures=4)

    jobs = AvatureScraper("acme", cloud_browser=browser, include_descriptions=False).fetch()

    assert _ids(jobs) == {str(i) for i in range(15)}
    assert browser.requested.count(_url("acme", 12)) == 5


_WAF_CHALLENGE_PAGE = (
    '<html><head><script src="https://x.token.awswaf.com/x/challenge.js"></script>'
    "<script>window.awsWafCookieDomainList = []; window.gokuProps = {};</script></head></html>"
)


class ChallengedBrowser(FakeBrowser):
    """:class:`FakeBrowser` returning the AWS WAF challenge page for the first
    ``challenges`` renders of ``url``."""

    def __init__(self, pages: dict[str, RenderedPage], url: str, challenges: int) -> None:
        super().__init__(pages)
        self.url, self.challenges = url, challenges

    async def render(self, url: str) -> RenderedPage:
        if url == self.url and self.challenges:
            self.challenges -= 1
            self.requested.append(url)
            return RenderedPage(html=_WAF_CHALLENGE_PAGE, url=url)
        return await super().render(url)


@pytest.mark.parametrize("offset", [0, 12])
def test_a_challenge_page_the_browser_returned_is_rendered_again(
    challenged, monkeypatch, offset,
) -> None:
    import ats_scrapers.scrapers.avature as av
    monkeypatch.setattr(av, "BROWSER_RETRY_WAITS", (0.0,))
    browser = ChallengedBrowser(_listing_pages(15), _url("acme", offset), challenges=1)

    jobs = AvatureScraper("acme", cloud_browser=browser, include_descriptions=False).fetch()

    assert _ids(jobs) == {str(i) for i in range(15)}
    assert browser.requested.count(_url("acme", offset)) == 2


def test_a_board_whose_challenge_does_not_pass_in_the_browser_fails(
    challenged, monkeypatch,
) -> None:
    import ats_scrapers.scrapers.avature as av
    monkeypatch.setattr(av, "BROWSER_RETRY_WAITS", (0.0,))
    browser = ChallengedBrowser(_listing_pages(15), _url("acme", 12), challenges=2)

    with pytest.raises(
        ScraperError, match=r"offset=12 could not be loaded after 12 jobs: .*challenge did not pass",
    ):
        AvatureScraper("acme", cloud_browser=browser, include_descriptions=False).fetch()


def test_a_portal_page_that_loads_the_challenge_script_is_read_once(challenged) -> None:
    script = "<script>window.gokuProps = {};</script>"
    pages = {
        url: RenderedPage(
            html=f'<meta name="avature.portal.id" content="1">{script}{page.html}', url=page.url,
        )
        for url, page in _listing_pages(15).items()
    }
    browser = FakeBrowser(pages)

    jobs = AvatureScraper("acme", cloud_browser=browser, include_descriptions=False).fetch()

    assert _ids(jobs) == {str(i) for i in range(15)}
    assert browser.requested.count(_url("acme", 12)) == 1


class RefusingBrowser(FakeBrowser):
    """:class:`FakeBrowser` refusing (``status``) the first ``refusals`` renders of ``url``."""

    def __init__(
        self, pages: dict[str, RenderedPage], url: str, refusals: int, status: int = 406,
    ) -> None:
        super().__init__(pages)
        self.url, self.refusals, self.status = url, refusals, status
        self.starts: list[tuple[str, float]] = []

    async def render(self, url: str) -> RenderedPage:
        self.starts.append((url, time.monotonic()))
        if url == self.url and self.refusals:
            self.refusals -= 1
            self.requested.append(url)
            raise PageStatusError(f"Browser: answered {self.status} for {url}", status=self.status)
        return await super().render(url)


@pytest.mark.parametrize("status", [406, 405], ids=["refused", "captcha"])
def test_a_refused_page_is_loaded_again_once_the_board_has_rested(
    challenged, monkeypatch, status: int,
) -> None:
    import ats_scrapers.scrapers.avature as av
    monkeypatch.setattr(av, "BROWSER_RETRY_WAITS", (0.0,))
    monkeypatch.setattr(av, "ROUTE_REST_SECONDS", 0.3)
    browser = RefusingBrowser(_listing_pages(15), _url("acme", 12), refusals=1, status=status)

    jobs = AvatureScraper("acme", cloud_browser=browser, include_descriptions=False).fetch()

    assert _ids(jobs) == {str(i) for i in range(15)}
    refused, again = [at for url, at in browser.starts if url == _url("acme", 12)]
    assert again - refused >= 0.3


@pytest.mark.parametrize(("offset", "rests"), [(12, 1), (24, 0)])
def test_only_a_refusal_under_the_cap_rests_the_board(
    challenged, monkeypatch, offset_cap, offset, rests,
) -> None:
    import ats_scrapers.scrapers.avature as av
    monkeypatch.setattr(av, "MAX_RETRIES", 3)
    monkeypatch.setattr(av, "BROWSER_RETRY_WAITS", (0.0,))
    monkeypatch.setattr(av, "ROUTE_REST_SECONDS", 0.0)
    calls = []
    rest = av._BrowserPace.rest

    def counted(self) -> None:
        calls.append(self)
        rest(self)

    monkeypatch.setattr(av._BrowserPace, "rest", counted)
    browser = RefusingBrowser(_listing_pages(30), _url("acme", offset), refusals=1)

    jobs = AvatureScraper("acme", cloud_browser=browser, include_descriptions=False).fetch()

    assert _ids(jobs) == {str(i) for i in range(30)}
    assert len(calls) == rests


def test_pages_of_a_board_start_the_interval_apart(monkeypatch) -> None:
    import ats_scrapers.scrapers.avature as av
    monkeypatch.setattr(av, "BROWSER_PAGE_INTERVAL", 0.05)
    pace = av._BrowserPace()
    starts: list[float] = []

    async def take() -> None:
        await pace.turn()
        starts.append(time.monotonic())

    async def main() -> None:
        await asyncio.gather(*(take() for _ in range(4)))

    asyncio.run(main())

    assert min(later - earlier for earlier, later in itertools.pairwise(starts)) >= 0.04


def test_browsers_share_a_pace_by_proxy_or_else_by_provider() -> None:
    import ats_scrapers.scrapers.avature as av

    class Proxied(FakeBrowser):
        def __init__(self, proxy: str) -> None:
            super().__init__({})
            self.proxy = proxy

    hosted = av._browser_pace(FakeBrowser({}))
    first = av._browser_pace(Proxied("http://route-1"))
    first.rest()

    async def turn(pace: object) -> None:
        await asyncio.wait_for(pace.turn(), 1)  # type: ignore[attr-defined]

    asyncio.run(turn(av._browser_pace(Proxied("http://route-2"))))
    asyncio.run(turn(hosted))

    assert av._browser_pace(FakeBrowser({})) is hosted
    assert av._browser_pace(Proxied("http://route-1")) is first
    assert av._browser_pace(Proxied("http://route-2")) not in (first, hosted)


def test_a_refusal_holds_a_page_already_waiting_for_its_turn(monkeypatch) -> None:
    import ats_scrapers.scrapers.avature as av
    monkeypatch.setattr(av, "BROWSER_PAGE_INTERVAL", 0.1)
    monkeypatch.setattr(av, "ROUTE_REST_SECONDS", 0.3)
    pace = av._BrowserPace()

    async def main() -> float:
        await pace.turn()
        start = time.monotonic()
        waiting = asyncio.ensure_future(pace.turn())
        await asyncio.sleep(0.02)
        pace.rest()
        await waiting
        return time.monotonic() - start

    assert asyncio.run(main()) >= 0.3


def test_a_browser_failure_at_the_cap_is_rendered_again_before_it_counts_as_the_cap(
    challenged, monkeypatch, offset_cap,
) -> None:
    import ats_scrapers.scrapers.avature as av
    monkeypatch.setattr(av, "MAX_RETRIES", 3)
    browser = FlakyBrowser(_listing_pages(30), _url("acme", offset_cap), failures=1)

    jobs = AvatureScraper("acme", cloud_browser=browser, include_descriptions=False).fetch()

    assert _ids(jobs) == {str(i) for i in range(30)}


def test_a_board_whose_browser_listing_stops_partway_fails(challenged, monkeypatch) -> None:
    import ats_scrapers.scrapers.avature as av
    monkeypatch.setattr(av, "BROWSER_RETRY_WAITS", (0.0, 0.0))
    browser = FlakyBrowser(_listing_pages(15), _url("acme", 12), failures=3)

    # Its first page alone would pass for all of its jobs.
    with pytest.raises(
        ScraperError, match=r"offset=12 could not be loaded after 12 jobs: .*browser has been closed",
    ):
        AvatureScraper("acme", cloud_browser=browser, include_descriptions=False).fetch()


def test_cloud_browser_is_left_alone_when_httpx_reads_the_board(httpx_mock) -> None:
    httpx_mock.add_response(url=_url("acme", 0), text=ANCHOR_ONLY_PAGE)
    browser = FakeBrowser({})

    jobs = AvatureScraper("acme", cloud_browser=browser).fetch()

    assert len(jobs) == 2
    assert browser.requested == []


def test_get_description_falls_back_to_the_cloud_browser(monkeypatch, httpx_mock) -> None:
    import ats_scrapers.scrapers.avature as av
    url = "https://acme.avature.net/careers/JobDetail/Engineer/1"
    httpx_mock.add_response(url=url, status_code=406)
    monkeypatch.setattr(av.AvatureScraper, "_http_get_via_httpcloak_sync", lambda self, u: None)
    browser = FakeBrowser({url: RenderedPage(html=_detail_page("Build the scraper."), url=url)})
    scraper = AvatureScraper("acme", cloud_browser=browser)
    [job] = scraper._parse_page(
        '<a href="/careers/JobDetail/Engineer/1">Engineer</a>', "https://acme.avature.net", "acme",
    )

    assert scraper.get_description(job) == "Build the scraper."


class _OneAtATimeBrowser(FakeBrowser):
    """Fails a page that starts while another one is loading, as Avature refuses
    the browser's address when its pages overlap."""

    def __init__(self, pages: dict[str, RenderedPage]) -> None:
        super().__init__(pages)
        self.loading = 0

    async def render(self, url: str) -> RenderedPage:
        import asyncio

        self.loading += 1
        try:
            await asyncio.sleep(0.02)
            if self.loading > 1:
                raise RuntimeError(f"{url} answered 406")
            return await super().render(url)
        finally:
            self.loading -= 1


def test_job_pages_in_the_cloud_browser_go_one_at_a_time_up_to_a_cap(monkeypatch) -> None:
    from concurrent.futures import ThreadPoolExecutor

    import ats_scrapers.scrapers.avature as av

    monkeypatch.setattr(av, "BROWSER_DETAIL_PAGES", 6)
    urls = [f"https://acme.avature.net/careers/JobDetail/Engineer/{i}" for i in range(8)]
    browser = _OneAtATimeBrowser({
        url: RenderedPage(html=_detail_page(f"Posting {i}."), url=url) for i, url in enumerate(urls)
    })
    scraper = AvatureScraper("acme", cloud_browser=browser)
    scraper._reader = "browser"
    jobs = scraper._parse_page(
        "".join(f'<a href="{url}">Engineer {i}</a>' for i, url in enumerate(urls)),
        "https://acme.avature.net", "acme",
    )

    def describe(job):
        try:
            return scraper.get_description(job)
        except ScraperError as exc:
            return exc

    with ThreadPoolExecutor(4) as pool:
        texts = list(pool.map(describe, jobs))

    read = [text for text in texts if isinstance(text, str)]
    assert len(read) == len(browser.requested) == 6
    assert all(text.startswith("Posting ") for text in read)
    # Past the cap a read fails, so the caller keeps any cached text.
    assert sum(isinstance(text, ScraperError) for text in texts) == 2


def test_a_board_read_in_the_browser_reads_its_job_pages_one_at_a_time_up_to_a_cap(
    refused_to_httpcloak, monkeypatch,
) -> None:
    import ats_scrapers.scrapers.avature as av

    monkeypatch.setattr(av, "BROWSER_DETAIL_PAGES", 5)
    listing = "https://acme.avature.net/careers/SearchJobs/?jobOffset=0&jobRecordsPerPage=12"
    urls = [f"https://acme.avature.net/careers/JobDetail/Engineer/{i}" for i in range(8)]
    browser = _OneAtATimeBrowser({
        listing: RenderedPage(
            html="".join(f'<a href="{url}">Engineer {i}</a>' for i, url in enumerate(urls)),
            url=listing,
        ),
        **{url: RenderedPage(html=_detail_page(f"Posting {i}."), url=url) for i, url in enumerate(urls)},
    })

    read = AvatureScraper("acme", cloud_browser=browser).fetch()

    assert len(read) == 8
    described = [job for job in read if job.description]
    assert len(described) == 5
    assert all(job.description.startswith("Posting ") for job in described)


def _widget_pages(count: int) -> tuple[list[str], dict[str, RenderedPage]]:
    """Job pages that each load their body from a widget, and the widgets."""
    urls = [f"https://acme.avature.net/careers/JobDetail/Engineer/{i}" for i in range(count)]
    pages: dict[str, RenderedPage] = {}
    for i, url in enumerate(urls):
        widget = f"https://acme.avature.net/careers/JobDetailWidget?jobId={i}"
        pages[url] = RenderedPage(
            html='<div id="jobDetailWidget"></div><script>var widgets = {"jobDetailWidget": '
            f'{{"jobDetailWidgetEnable": 1, "url": "{widget}"}}}};</script>',
            url=url,
        )
        pages[widget] = RenderedPage(html=_detail_page(f"Posting {i}."), url=widget)
    return urls, pages


def test_every_browser_render_of_a_job_counts_against_the_cap(monkeypatch) -> None:
    """A job page and the widget it loads are two renders."""
    import ats_scrapers.scrapers.avature as av

    monkeypatch.setattr(av, "BROWSER_DETAIL_PAGES", 5)
    urls, pages = _widget_pages(4)
    browser = FakeBrowser(pages)
    scraper = AvatureScraper("acme", cloud_browser=browser)
    scraper._reader = "browser"
    jobs = scraper._parse_page(
        "".join(f'<a href="{url}">Engineer {i}</a>' for i, url in enumerate(urls)),
        "https://acme.avature.net", "acme",
    )

    texts = []
    for job in jobs:
        try:
            texts.append(scraper.get_description(job))
        except ScraperError:
            texts.append("refused")

    assert len(browser.requested) == 5
    assert texts[:2] == ["Posting 0.", "Posting 1."]
    assert texts[3] == "refused"


def test_a_browser_fetch_counts_widget_renders_against_the_cap(
    refused_to_httpcloak, monkeypatch,
) -> None:
    import ats_scrapers.scrapers.avature as av

    monkeypatch.setattr(av, "BROWSER_DETAIL_PAGES", 5)
    urls, pages = _widget_pages(4)
    listing = "https://acme.avature.net/careers/SearchJobs/?jobOffset=0&jobRecordsPerPage=12"
    pages[listing] = RenderedPage(
        html="".join(f'<a href="{url}">Engineer {i}</a>' for i, url in enumerate(urls)), url=listing,
    )

    class SlowBrowser(FakeBrowser):
        """Yields while a page loads, as a remote browser does."""

        async def render(self, url: str) -> RenderedPage:
            import asyncio

            await asyncio.sleep(0.01)
            return await super().render(url)

    browser = SlowBrowser(pages)

    read = AvatureScraper("acme", cloud_browser=browser).fetch()

    assert len(read) == 4
    assert len([url for url in browser.requested if url != listing]) == 5
    assert sum(1 for job in read if job.description) == 2


class _SharedLoad:
    """Pages loading at once across several browsers."""

    def __init__(self) -> None:
        self.now = 0
        self.most = 0


class _CountedBrowser(_OneAtATimeBrowser):
    """One page at a time, counting with the other browsers of ``load``."""

    def __init__(self, pages: dict[str, RenderedPage], load: _SharedLoad) -> None:
        super().__init__(pages)
        self.load = load

    async def render(self, url: str) -> RenderedPage:
        self.load.now += 1
        self.load.most = max(self.load.most, self.load.now)
        try:
            return await super().render(url)
        finally:
            self.load.now -= 1


def test_job_pages_spread_over_the_detail_sessions_one_at_a_time_each() -> None:
    from concurrent.futures import ThreadPoolExecutor

    urls = [f"https://acme.avature.net/careers/JobDetail/Engineer/{i}" for i in range(9)]
    pages = {url: RenderedPage(html=_detail_page(f"Posting {i}."), url=url) for i, url in enumerate(urls)}
    load = _SharedLoad()
    main, *extra = [_CountedBrowser(pages, load) for _ in range(3)]
    scraper = AvatureScraper("acme", cloud_browser=main, detail_browsers=extra)
    scraper._reader = "browser"
    jobs = scraper._parse_page(
        "".join(f'<a href="{url}">Engineer {i}</a>' for i, url in enumerate(urls)),
        "https://acme.avature.net", "acme",
    )

    with ThreadPoolExecutor(3) as pool:
        texts = list(pool.map(scraper.get_description, jobs))

    assert texts == [f"Posting {i}." for i in range(9)]
    assert load.most > 1
    assert all(browser.requested for browser in (main, *extra))


def test_a_job_page_loads_in_a_detail_session_before_the_boards_own() -> None:
    url = "https://acme.avature.net/careers/JobDetail/Engineer/1"
    pages = {
        "https://acme.avature.net/careers/SearchJobs": RenderedPage(html="<html>board</html>", url=url),
        url: RenderedPage(html=_detail_page("Posting 1."), url=url),
    }
    main, first, second = FakeBrowser(pages), FakeBrowser(pages), FakeBrowser(pages)
    scraper = AvatureScraper("acme", cloud_browser=main, detail_browsers=[first, second])
    scraper._reader = "browser"
    scraper._board_url = "https://acme.avature.net/careers/SearchJobs"
    [job] = scraper._parse_page(f'<a href="{url}">Engineer</a>', "https://acme.avature.net", "acme")

    assert scraper.get_description(job) == "Posting 1."
    assert main.requested == [] and second.requested == []
    assert first.requested == ["https://acme.avature.net/careers/SearchJobs", url]


def test_a_detail_session_that_cannot_load_the_board_leaves_the_pool() -> None:
    from concurrent.futures import ThreadPoolExecutor

    urls = [f"https://acme.avature.net/careers/JobDetail/Engineer/{i}" for i in range(4)]
    main = _OneAtATimeBrowser(
        {url: RenderedPage(html=_detail_page(f"Posting {i}."), url=url) for i, url in enumerate(urls)}
    )
    broken = FakeBrowser({})
    scraper = AvatureScraper("acme", cloud_browser=main, detail_browsers=[broken])
    scraper._reader = "browser"
    jobs = scraper._parse_page(
        "".join(f'<a href="{url}">Engineer {i}</a>' for i, url in enumerate(urls)),
        "https://acme.avature.net", "acme",
    )

    with ThreadPoolExecutor(2) as pool:
        texts = list(pool.map(scraper.get_description, jobs))

    assert texts == [f"Posting {i}." for i in range(4)]
    assert len(broken.requested) == 1


def test_a_detail_session_left_on_the_challenge_leaves_the_pool() -> None:
    from concurrent.futures import ThreadPoolExecutor

    urls = [f"https://acme.avature.net/careers/JobDetail/Engineer/{i}" for i in range(4)]
    pages = {url: RenderedPage(html=_detail_page(f"Posting {i}."), url=url) for i, url in enumerate(urls)}
    main = _OneAtATimeBrowser(pages)

    class Challenged(FakeBrowser):
        async def render(self, url: str) -> RenderedPage:
            self.requested.append(url)
            return RenderedPage(html=_WAF_CHALLENGE_PAGE, url=url)

    challenged = Challenged({})
    scraper = AvatureScraper("acme", cloud_browser=main, detail_browsers=[challenged])
    scraper._reader = "browser"
    jobs = scraper._parse_page(
        "".join(f'<a href="{url}">Engineer {i}</a>' for i, url in enumerate(urls)),
        "https://acme.avature.net", "acme",
    )

    with ThreadPoolExecutor(2) as pool:
        texts = list(pool.map(scraper.get_description, jobs))

    assert texts == [f"Posting {i}." for i in range(4)]
    # Loaded twice to let the challenge pass, then left out.
    assert len(challenged.requested) == 2


_BOARD = "https://acme.avature.net/careers/SearchJobs"
_BOARD_PAGE = {_BOARD: RenderedPage(html="<html>board</html>", url=_BOARD)}


def _jobs_in_pool(scraper: AvatureScraper, urls: list[str]) -> list:
    scraper._reader = "browser"
    scraper._board_url = _BOARD
    return scraper._parse_page(
        "".join(f'<a href="{url}">Engineer {i}</a>' for i, url in enumerate(urls)),
        "https://acme.avature.net", "acme",
    )


def test_a_job_page_that_fails_in_a_session_is_read_in_another() -> None:
    urls = [f"https://acme.avature.net/careers/JobDetail/Engineer/{i}" for i in range(3)]
    pages = {url: RenderedPage(html=_detail_page(f"Posting {i}."), url=url) for i, url in enumerate(urls)}
    main = FakeBrowser(pages)
    # Loads the board but no job page, as when its proxy address stops connecting.
    failing = FakeBrowser(_BOARD_PAGE)
    scraper = AvatureScraper("acme", cloud_browser=main, detail_browsers=[failing])

    texts = [scraper.get_description(job) for job in _jobs_in_pool(scraper, urls)]

    assert texts == [f"Posting {i}." for i in range(3)]
    # Taken last once a page failed in it.
    assert failing.requested == [_BOARD, urls[0]]


def test_a_job_page_whose_body_does_not_load_is_read_in_another_session() -> None:
    [url], pages = _widget_pages(1)
    main = FakeBrowser(pages)
    failing = FakeBrowser({**_BOARD_PAGE, url: pages[url]})
    scraper = AvatureScraper("acme", cloud_browser=main, detail_browsers=[failing])

    [job] = _jobs_in_pool(scraper, [url])

    assert scraper.get_description(job) == "Posting 0."
    assert len(failing.requested) == 3


def test_a_session_whose_job_page_came_back_as_the_challenge_loads_the_board_again() -> None:
    urls = [f"https://acme.avature.net/careers/JobDetail/Engineer/{i}" for i in range(2)]

    class ChallengedOnce(FakeBrowser):
        async def render(self, url: str) -> RenderedPage:
            if url == urls[0] and url not in self.requested:
                self.requested.append(url)
                return RenderedPage(html=_WAF_CHALLENGE_PAGE, url=url)
            return await super().render(url)

    main = ChallengedOnce({
        **_BOARD_PAGE,
        **{url: RenderedPage(html=_detail_page(f"Posting {i}."), url=url) for i, url in enumerate(urls)},
    })
    scraper = AvatureScraper("acme", cloud_browser=main)

    texts = [scraper.get_description(job) for job in _jobs_in_pool(scraper, urls)]

    # No other session to read the first page in.
    assert texts == [None, "Posting 1."]
    assert main.requested == [urls[0], _BOARD, urls[1]]


def test_a_job_page_that_loads_nowhere_is_tried_in_a_few_sessions() -> None:
    import ats_scrapers.scrapers.avature as av

    url = "https://acme.avature.net/careers/JobDetail/Engineer/0"
    main, *extra = sessions = [FakeBrowser(_BOARD_PAGE) for _ in range(5)]
    scraper = AvatureScraper("acme", cloud_browser=main, detail_browsers=extra)
    [job] = _jobs_in_pool(scraper, [url])

    assert scraper.get_description(job) is None
    assert sum(url in session.requested for session in sessions) == av.DETAIL_PAGE_SESSIONS


def test_job_pages_read_at_once_are_not_lost_to_a_failing_session() -> None:
    from concurrent.futures import ThreadPoolExecutor

    urls = [f"https://acme.avature.net/careers/JobDetail/Engineer/{i}" for i in range(8)]
    pages = {url: RenderedPage(html=_detail_page(f"Posting {i}."), url=url) for i, url in enumerate(urls)}
    load = _SharedLoad()
    main, good = (_CountedBrowser({**_BOARD_PAGE, **pages}, load) for _ in range(2))
    failing = _CountedBrowser(_BOARD_PAGE, load)
    scraper = AvatureScraper("acme", cloud_browser=main, detail_browsers=[failing, good])
    jobs = _jobs_in_pool(scraper, urls)

    with ThreadPoolExecutor(3) as pool:
        texts = list(pool.map(scraper.get_description, jobs))

    assert texts == [f"Posting {i}." for i in range(8)]
    # The first session taken.
    assert any(url in failing.requested for url in urls)


def test_a_board_read_in_the_browser_reads_its_job_pages_in_every_detail_session(
    refused_to_httpcloak,
) -> None:
    listing = "https://acme.avature.net/careers/SearchJobs/?jobOffset=0&jobRecordsPerPage=12"
    urls = [f"https://acme.avature.net/careers/JobDetail/Engineer/{i}" for i in range(8)]
    pages = {
        listing: RenderedPage(
            html="".join(f'<a href="{url}">Engineer {i}</a>' for i, url in enumerate(urls)),
            url=listing,
        ),
        **{url: RenderedPage(html=_detail_page(f"Posting {i}."), url=url) for i, url in enumerate(urls)},
    }
    load = _SharedLoad()
    main, *extra = [_CountedBrowser(pages, load) for _ in range(3)]

    scraper = AvatureScraper("acme", cloud_browser=main, detail_browsers=extra)
    assert not scraper.reads_in_browser

    read = scraper.fetch()

    assert scraper.reads_in_browser
    assert sorted(job.description for job in read) == sorted(f"Posting {i}." for i in range(8))
    assert load.most > 1
    # A detail session loads the board before its first job page.
    assert all(browser.requested[0] == listing for browser in extra)


def test_job_pages_take_turns_with_every_browser_page(monkeypatch) -> None:
    import time
    from concurrent.futures import ThreadPoolExecutor

    import ats_scrapers.scrapers.avature as av

    monkeypatch.setattr(av, "BROWSER_PAGE_INTERVAL", 0.1)
    starts: list[float] = []

    class TimedBrowser(FakeBrowser):
        async def render(self, url: str) -> RenderedPage:
            starts.append(time.monotonic())
            return await super().render(url)

    urls = [f"https://acme.avature.net/careers/JobDetail/Engineer/{i}" for i in range(6)]
    pages = {url: RenderedPage(html=_detail_page(f"Posting {i}."), url=url) for i, url in enumerate(urls)}
    main, *extra = [TimedBrowser(pages) for _ in range(3)]
    scraper = AvatureScraper("acme", cloud_browser=main, detail_browsers=extra)
    scraper._reader = "browser"
    jobs = scraper._parse_page(
        "".join(f'<a href="{url}">Engineer {i}</a>' for i, url in enumerate(urls)),
        "https://acme.avature.net", "acme",
    )

    with ThreadPoolExecutor(3) as pool:
        texts = list(pool.map(scraper.get_description, jobs))

    assert texts == [f"Posting {i}." for i in range(6)]
    starts.sort()
    # Half the interval: a thread can wake late from its turn.
    assert all(later - earlier >= 0.05 for earlier, later in itertools.pairwise(starts))


def test_a_job_page_refused_with_406_rests_every_browser_page(monkeypatch) -> None:
    import time

    import ats_scrapers.scrapers.avature as av
    from ats_scrapers.cloud_browser import PageStatusError

    monkeypatch.setattr(av, "ROUTE_REST_SECONDS", 60.0)

    class RefusingBrowser(FakeBrowser):
        async def render(self, url: str) -> RenderedPage:
            raise PageStatusError(f"answered 406 for {url}", status=406)

    scraper = AvatureScraper("acme", cloud_browser=RefusingBrowser({}))
    scraper._reader = "browser"
    [job] = scraper._parse_page(
        '<a href="/careers/JobDetail/Engineer/1">Engineer</a>', "https://acme.avature.net", "acme",
    )

    assert scraper.get_description(job) is None
    assert av._browser_pace(RefusingBrowser({}))._rest_until > time.monotonic() + 30


class _RecordingPacer:
    def __init__(self) -> None:
        self.waits: list[str] = []
        self.holds: list[tuple[str, float]] = []

    async def wait(self, url: str, **_: object) -> None:
        self.waits.append(url)

    def wait_sync(self, url: str, **_: object) -> None:
        self.waits.append(url)

    def hold(self, url: str, seconds: float) -> None:
        self.holds.append((url, seconds))

    def expected_wait(self, url: str) -> float:
        return 0.0


def test_a_browser_on_a_route_of_the_board_paces_and_rests_with_its_requests(monkeypatch) -> None:
    import time
    from concurrent.futures import ThreadPoolExecutor

    import ats_scrapers.scrapers.avature as av
    from ats_scrapers.cloud_browser import PageStatusError

    monkeypatch.setattr(av, "ROUTE_REST_SECONDS", 60.0)
    urls = [f"https://acme.avature.net/careers/JobDetail/Engineer/{i}" for i in range(2)]
    pages = {url: RenderedPage(html=_detail_page(f"Posting {i}."), url=url) for i, url in enumerate(urls)}

    class Proxied(_OneAtATimeBrowser):
        proxy = "http://route-1"

    class Refused(FakeBrowser):
        proxy = "http://route-2"

        async def render(self, url: str) -> RenderedPage:
            raise PageStatusError(f"answered 406 for {url}", status=406)

    first, second = _RecordingPacer(), _RecordingPacer()
    scraper = AvatureScraper(
        "acme", cloud_browser=Proxied(pages), proxies=["http://route-1", "http://route-2"],
        pacers=[first, second],
    )
    scraper._reader = "browser"
    jobs = scraper._parse_page(
        "".join(f'<a href="{url}">Engineer {i}</a>' for i, url in enumerate(urls)),
        "https://acme.avature.net", "acme",
    )

    with ThreadPoolExecutor(2) as pool:
        texts = list(pool.map(scraper.get_description, jobs))
    refused = AvatureScraper(
        "acme", cloud_browser=Refused({}), proxies=["http://route-1", "http://route-2"],
        pacers=[first, second],
    )
    refused._reader = "browser"
    assert refused.get_description(jobs[0].model_copy(update={"description": None})) is None

    assert texts == ["Posting 0.", "Posting 1."]
    assert sorted(first.waits) == urls
    assert second.waits == [urls[0]]
    assert second.holds == [(urls[0], 60.0)]
    rested = {route.proxy: route.rested_until > time.monotonic() + 30 for route in refused._routes}
    assert rested == {"http://route-1": False, "http://route-2": True}
    # Neither browser took the turns of the pace of browsers without a route.
    assert av._BROWSER_PACES == {}


class _RoutedBrowser(FakeBrowser):
    def __init__(self, pages: dict[str, RenderedPage], proxy: str) -> None:
        super().__init__(pages)
        self.proxy = proxy


def test_a_local_route_has_no_browser_pacer(monkeypatch) -> None:
    import ats_scrapers.scrapers.avature as av

    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.test:8080")
    address = "local:2001:db8::1"
    browser = _RoutedBrowser({}, address)
    scraper = AvatureScraper("acme", proxy=address, pacer=_RecordingPacer())

    assert not scraper._routes[0].proxied
    assert scraper._route_of(browser) is None
    assert av._browser_pace(browser) is av._browser_pace(_RoutedBrowser({}, ""))


class _BusyPacer(_RecordingPacer):
    """A route whose next turn is a second away: a free browser goes first."""

    def expected_wait(self, url: str) -> float:
        return 1.0


def test_listing_pages_spread_over_the_browsers_on_the_board_routes(challenged) -> None:
    pages = _listing_pages(55)
    board = FakeBrowser(pages)
    first, second = _RoutedBrowser(pages, "http://route-1"), _RoutedBrowser(pages, "http://route-2")
    elsewhere = _RoutedBrowser(pages, "http://elsewhere")
    scraper = AvatureScraper(
        "acme", cloud_browser=board, include_descriptions=False,
        proxies=["http://route-1", "http://route-2"],
        pacers=[_RecordingPacer(), _RecordingPacer()],
        detail_browsers=[first, first, second, elsewhere],
    )

    jobs = scraper.fetch()

    assert _ids(jobs) == {str(i) for i in range(55)}
    assert board.requested and first.requested and second.requested
    assert not elsewhere.requested
    assert set(pages) <= {*board.requested, *first.requested, *second.requested}


@pytest.mark.parametrize("status", [406, 405], ids=["refused", "captcha"])
def test_a_page_refused_in_one_browser_loads_at_once_in_one_on_another_route(
    challenged, monkeypatch, status: int,
) -> None:
    import ats_scrapers.scrapers.avature as av
    monkeypatch.setattr(av, "BROWSER_RETRY_WAITS", (30.0,))
    pages = _listing_pages(30)
    board = RefusingBrowser(pages, _url("acme", 12), refusals=1, status=status)
    routed = _RoutedBrowser(pages, "http://route-1")
    started = time.monotonic()

    jobs = AvatureScraper(
        "acme", cloud_browser=board, include_descriptions=False,
        proxies=["http://route-1"], pacers=[_BusyPacer()], detail_browsers=[routed],
    ).fetch()

    assert _ids(jobs) == {str(i) for i in range(30)}
    assert board.requested.count(_url("acme", 12)) == 1
    assert _url("acme", 12) in routed.requested
    assert time.monotonic() - started < 10
    resting, _ = av._browser_pace(board).next_turn()
    assert resting


def test_detail_browsers_must_be_cloud_browsers() -> None:
    with pytest.raises(TypeError, match="CloudBrowser"):
        AvatureScraper("acme", detail_browsers=["wss://browser.example"])  # type: ignore[list-item]


def test_cloud_browser_must_be_a_cloud_browser() -> None:
    with pytest.raises(TypeError, match="CloudBrowser"):
        AvatureScraper("acme", cloud_browser="wss://browser.example")  # type: ignore[arg-type]


def test_cloud_browser_passes_through_the_factories() -> None:
    browser = FakeBrowser({})

    by_ats = get_scraper("avature", "acme", cloud_browser=browser)
    by_url = get_scraper_for_url("https://acme.avature.net/careers", cloud_browser=browser)

    assert by_ats.cloud_browser is browser
    assert by_url.cloud_browser is browser


# --- proxy ------------------------------------------------------------------


def test_listing_goes_through_the_proxy_argument(monkeypatch, httpx_mock) -> None:
    import ats_scrapers.scrapers.avature as av
    proxies: list[object] = []
    real_client = httpx.AsyncClient

    def client(*args, **kwargs):
        proxies.append(kwargs.get("proxy"))
        return real_client(*args, **kwargs)

    monkeypatch.setattr(av.httpx, "AsyncClient", client)
    httpx_mock.add_response(url=_url("acme", 0), text=ANCHOR_ONLY_PAGE)

    AvatureScraper("acme", proxy="http://proxy.example:8080").fetch()

    assert proxies == ["http://proxy.example:8080"]


def test_httpcloak_goes_through_the_proxy_argument(monkeypatch) -> None:
    calls: list[dict] = []

    def get(url: str, **kwargs):
        calls.append(kwargs)
        return SimpleNamespace(status_code=200, text=ANCHOR_ONLY_PAGE, url=url)

    class Session:
        def __init__(self, **kwargs) -> None:
            calls.append(kwargs)

        def get(self, url: str, **kwargs):
            return SimpleNamespace(status_code=200, text=ANCHOR_ONLY_PAGE, url=url)

        def close(self) -> None:
            pass

    monkeypatch.setitem(
        sys.modules, "httpcloak", SimpleNamespace(get=get, post=get, Session=Session),
    )
    scraper = AvatureScraper("acme", proxy="http://proxy.example:8080")

    scraper._fetch_page_via_httpcloak_sync("https://acme.avature.net", 0)
    scraper._http_get_via_httpcloak_sync("https://acme.avature.net/careers/JobDetail/A/1")
    scraper._post_json_via_httpcloak_sync("https://acme.avature.net/careers/_api", {})

    assert [c.get("proxy") for c in calls] == ["http://proxy.example:8080"] * 3


def test_failed_lookup_through_a_proxy_is_not_not_found(monkeypatch, httpx_mock) -> None:
    _dns(monkeypatch)
    httpx_mock.add_exception(_dns_error(socket.EAI_NONAME), url=_url("acme", 0), is_reusable=True)
    with pytest.raises(ScraperError) as excinfo:
        AvatureScraper("acme", proxy="http://proxy.invalid:8080").fetch()
    assert not isinstance(excinfo.value, CompanyNotFoundError)


def test_host_without_an_address_behind_a_proxy_is_not_found(monkeypatch, httpx_mock) -> None:
    asked = _dns(monkeypatch, missing=("gone.avature.net",))
    httpx_mock.add_exception(
        httpx.ProxyError("500 Internal Server Error"), url=_url("gone", 0), is_reusable=True,
    )
    with pytest.raises(CompanyNotFoundError, match="does not resolve"):
        AvatureScraper("gone", proxy="http://proxy.example:8080").fetch()
    assert asked == ["gone.avature.net", "avature.net"]


@pytest.mark.parametrize(
    ("missing", "errno"),
    [((), socket.EAI_NONAME), (("*",), socket.EAI_NONAME), (("*",), socket.EAI_AGAIN)],
    ids=["host-resolves", "resolver-answers-nothing", "resolver-down"],
)
def test_proxy_failure_without_proof_the_host_is_gone_is_not_not_found(
    monkeypatch, httpx_mock, missing, errno,
) -> None:
    _dns(monkeypatch, missing=missing, errno=errno)
    httpx_mock.add_exception(
        httpx.ProxyError("500 Internal Server Error"), url=_url("acme", 0), is_reusable=True,
    )
    with pytest.raises(ScraperError, match="500 Internal Server Error") as excinfo:
        AvatureScraper("acme", proxy="http://proxy.example:8080").fetch()
    assert not isinstance(excinfo.value, CompanyNotFoundError)


def test_retries_on_5xx_then_succeeds(monkeypatch, httpx_mock) -> None:
    import ats_scrapers.scrapers.avature as av
    monkeypatch.setattr(av, "MAX_RETRIES", 3)
    httpx_mock.add_response(url=_url("acme", 0), status_code=503)
    httpx_mock.add_response(
        url=_url("acme", 0),
        text='<a href="/careers/JobDetail/A/1">A</a>',
    )
    jobs = AvatureScraper("acme").fetch()
    assert len(jobs) == 1


def test_5xx_exhausts_retries(monkeypatch, httpx_mock) -> None:
    import ats_scrapers.scrapers.avature as av
    monkeypatch.setattr(av, "MAX_RETRIES", 3)
    httpx_mock.add_response(url=_url("acme", 0), status_code=502, is_reusable=True)
    with pytest.raises(ScraperError, match="502"):
        AvatureScraper("acme").fetch()


# --- Offset cap ---------------------------------------------------------------


# The page an offset past the cap gets with a 500 (NVA, 2026-11-25).
AVATURE_ERROR_PAGE = (
    '<html><head><title> </title></head><body>'
    '<img src="/jscore/images/http/fatal.png" class="errorImage" alt="">'
    '<div class="title">Oops\u2026 Something went wrong</div>'
    '<div class="description">There was an error while processing your request. '
    "Please try again.</div></body></html>"
)


class CappedBoard:
    """A board that answers ``status`` from offset ``cap`` on and filters by
    the params its search form names. It ignores the values in ``ignored``.
    The first ``transient`` searches past the cap get a gateway's 503. A
    ``sortable`` board's form offers to sort it by posting date: a job's
    ``day``, else its place in ``jobs``. Jobs of one day keep their order
    both ways. One that ``ignores_order`` lists it the same way whatever the
    order asked. A ``linked`` board's pages link to the next one, and only
    that link reaches the page at ``cap``."""

    def __init__(
        self,
        jobs: list[dict[str, str]],
        filters: dict[str, list[str]],
        *,
        cap: int,
        typed: tuple[str, ...] = (),
        ignored: tuple[str, ...] = (),
        status: int = 406,
        refusal: str | None = None,
        transient: int = 0,
        sortable: bool = False,
        ignores_order: bool = False,
        linked: bool = False,
    ) -> None:
        self.sortable = sortable
        self.linked = linked
        self.ignores_order = ignores_order
        self.status = status
        self.refusal = refusal if refusal is not None else (
            AVATURE_ERROR_PAGE if status == 500 else "<title>Request not processed</title>"
        )
        self.transient = transient
        self.jobs = jobs
        self.filters = filters
        # Filters whose values the form loads from the values API.
        self.typed = typed
        self.ignored = ignored
        self.cap = cap
        self.searches: list[tuple[dict[str, str], int]] = []
        self.value_requests: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        import ats_scrapers.scrapers.avature as av

        if request.url.path.endswith(av._OPTIONS_API):
            field_id = json.loads(request.content)["fieldId"]
            self.value_requests.append(field_id)
            values = self.filters[f"{field_id}[]"]
            return httpx.Response(200, json={
                "results": [{"id": int(v), "name": f"Value {v}"} for v in values],
                "more": False,
            })
        if "/JobDetail/" in request.url.path:
            return httpx.Response(404)
        params = dict(parse_qsl(request.url.query.decode()))
        offset = int(params.pop("jobOffset"))
        params.pop("jobRecordsPerPage", None)
        order = (params.pop("jobSort", None), params.pop("jobSortDirection", None))
        via_link = params.pop("via", None) == "link"
        self.searches.append((params, offset))
        if offset >= self.cap and self.transient:
            self.transient -= 1
            return httpx.Response(503, text="<h1>503 Service Temporarily Unavailable</h1>")
        if offset >= self.cap and self.status != 200 and not (via_link and offset == self.cap):
            return httpx.Response(self.status, text=self.refusal)
        applied = {
            k: v for k, v in params.items()
            if v in self.filters.get(k, ()) and v not in self.ignored
        }
        rows = [j for j in self.jobs if all(j.get(k) == v for k, v in applied.items())]
        def day(row: dict[str, str]) -> int:
            return int(row.get("day", self.jobs.index(row)))

        if not self.sortable or self.ignores_order:
            pass
        elif order == ("postedDate", "ASC"):
            rows.sort(key=day)
        elif order == ("postedDate", "DESC"):
            rows.sort(key=lambda row: -day(row))
        else:
            # Newest first by default, ties broken another way.
            rows = rows[::2][::-1] + rows[1::2]
        link = ""
        if self.linked and offset + 12 < len(rows):
            query = html.escape(urlencode({**params, "jobOffset": offset + 12, "via": "link"}))
            link = f'<a href="/careers/SearchJobs?{query}">Next</a>'
        return httpx.Response(200, text=self.page(rows[offset:offset + 12]) + link)

    def page(self, rows: list[dict[str, str]]) -> str:
        selects = "".join(
            f'<select name="{name}"><option value="">Select an option</option>'
            + "".join(
                f'<option value="{v}">{v}</option>' for v in values if name not in self.typed
            )
            + "</select>"
            for name, values in self.filters.items()
        )
        registrars = [{"wizardId": 18, "fields": [
            {"fieldId": name.removesuffix("[]"), "registrars": [{
                "type": "ValuesDatasource",
                "name": "DatasetSingleColumnFieldOptionsDatasource",
                "settings": {"portalUrlPath": "/careers", "datasetSchemaFieldId": "x"},
            }]}
            for name in self.typed
        ]}]
        anchors = "".join(
            f'<a href="/careers/JobDetail/Job/{j["id"]}">Job {j["id"]}</a>' for j in rows
        )
        return (
            '<html><head><meta name="avature.wizard.registrars" '
            f'content="{html.escape(json.dumps(registrars))}"></head><body>'
            '<form action="https://acme.avature.net/careers/SearchJobs" role="search">'
            + ('<input type="hidden" name="jobSort" value="">' if self.sortable else "")
            + f"{selects}</form>{anchors}</body></html>"
        )


@pytest.fixture
def offset_cap(monkeypatch: pytest.MonkeyPatch) -> int:
    import ats_scrapers.scrapers.avature as av

    monkeypatch.setattr(av, "OFFSET_CAP", 24)
    return 24


def _ids(jobs) -> set[str]:
    return {j.ats_id for j in jobs}


@pytest.mark.parametrize("status", [406, 500])
def test_board_past_the_offset_cap_is_read_one_filter_value_at_a_time(
    httpx_mock, offset_cap, status, monkeypatch, caplog,
) -> None:
    import ats_scrapers.scrapers.avature as av
    monkeypatch.setattr(av, "MAX_RETRIES", 3)
    jobs = [{"id": str(i), "732": "A" if i % 2 else "B"} for i in range(40)]
    board = CappedBoard(jobs, {"732": ["A", "B"]}, cap=offset_cap, status=status)
    httpx_mock.add_callback(board, is_reusable=True)

    with caplog.at_level(logging.INFO):
        read = AvatureScraper("acme").fetch()

    assert "refuses offsets past 24 after 24 jobs" in caplog.text
    # A 406 is the cap at once; the error page is the cap once retries get it too.
    assert board.searches.count(({}, 24)) == (1 if status == 406 else 3)

    assert len(read) == 40
    assert _ids(read) == {str(i) for i in range(40)}
    assert ({}, 24) in board.searches
    assert sorted((p["732"], offset) for p, offset in board.searches if p) == [
        ("A", 0), ("A", 12), ("B", 0), ("B", 12),
    ]


def test_temporary_failure_past_the_cap_is_retried_not_taken_for_the_cap(
    httpx_mock, offset_cap, monkeypatch, caplog,
) -> None:
    import ats_scrapers.scrapers.avature as av
    monkeypatch.setattr(av, "MAX_RETRIES", 3)
    jobs = [{"id": str(i), "732": "A" if i % 2 else "B"} for i in range(40)]
    board = CappedBoard(jobs, {"732": ["A", "B"]}, cap=offset_cap, status=200, transient=2)
    httpx_mock.add_callback(board, is_reusable=True)

    with caplog.at_level(logging.INFO):
        read = AvatureScraper("acme").fetch()

    assert _ids(read) == {str(i) for i in range(40)}
    assert "refuses offsets past" not in caplog.text
    assert not [p for p, _ in board.searches if p]


@pytest.mark.parametrize(
    ("status", "refusal"),
    [
        (503, "<h1>503 Service Temporarily Unavailable</h1>"),
        (502, AVATURE_ERROR_PAGE),
        (500, "<h1>500 Internal Server Error</h1>"),
    ],
    ids=["gateway-503", "502-with-the-error-page", "500-from-elsewhere"],
)
def test_lasting_failure_past_the_cap_fails_the_board(
    httpx_mock, offset_cap, monkeypatch, status, refusal,
) -> None:
    import ats_scrapers.scrapers.avature as av
    monkeypatch.setattr(av, "MAX_RETRIES", 3)
    jobs = [{"id": str(i), "732": "A" if i % 2 else "B"} for i in range(40)]
    board = CappedBoard(
        jobs, {"732": ["A", "B"]}, cap=offset_cap, status=status, refusal=refusal,
    )
    httpx_mock.add_callback(board, is_reusable=True)

    with pytest.raises(ScraperError, match=f"returned {status} at offset=24 after 3 retries"):
        AvatureScraper("acme").fetch()
    assert board.searches.count(({}, 24)) == 3
    assert not [p for p, _ in board.searches if p]


def test_slice_still_at_the_cap_is_split_by_values_from_the_values_api(
    httpx_mock, offset_cap,
) -> None:
    jobs = [
        {"id": str(i), "732": "A" if i % 3 else "B", "731[]": "6040" if i % 2 else "6041"}
        for i in range(60)
    ]
    board = CappedBoard(
        jobs, {"732": ["A", "B"], "731[]": ["6040", "6041"]}, cap=offset_cap, typed=("731[]",),
    )
    httpx_mock.add_callback(board, is_reusable=True)

    read = AvatureScraper("acme").fetch()

    assert _ids(read) == {str(i) for i in range(60)}
    assert board.value_requests == ["731"]
    assert ({"732": "A"}, 24) in board.searches
    assert ({"732": "A", "731[]": "6040"}, 0) in board.searches


@pytest.mark.parametrize("linked", [False, True])
def test_filter_value_the_search_ignores_is_not_walked_to_the_cap(
    httpx_mock, monkeypatch, linked,
) -> None:
    import ats_scrapers.scrapers.avature as av

    monkeypatch.setattr(av, "OFFSET_CAP", 36)
    countries = {3: "37", 7: "39"}
    jobs = [
        {"id": str(i), "953[]": countries.get(i % 10, "38"), "732": "ABCD"[i % 4]}
        for i in range(60)
    ]
    board = CappedBoard(
        jobs,
        {"953[]": ["37", "38", "39"], "732": ["A", "B", "C", "D"]},
        cap=36,
        ignored=("38",),
        linked=linked,
    )
    httpx_mock.add_callback(board, is_reusable=True)

    read = AvatureScraper("acme").fetch()

    assert _ids(read) == {str(i) for i in range(60)}
    # Its first two pages and the board's last page before the cap are the
    # board's: the walk stops there.
    assert [s for s in board.searches if s[0] == {"953[]": "38"}] == [
        ({"953[]": "38"}, 0), ({"953[]": "38"}, 12), ({"953[]": "38"}, 24),
    ]
    # The other countries leave most jobs out: the company filter is read too.
    assert ({"732": "D"}, 0) in board.searches


def test_two_value_filters_are_tried_last(httpx_mock, offset_cap) -> None:
    jobs = [{"id": str(i), "730": "37" if i % 2 else "38", "732": "ABC"[i % 3]} for i in range(40)]
    board = CappedBoard(jobs, {"730": ["37", "38"], "732": ["A", "B", "C"]}, cap=offset_cap)
    httpx_mock.add_callback(board, is_reusable=True)

    read = AvatureScraper("acme").fetch()

    assert len(read) == 40
    assert not [s for s in board.searches if "730" in s[0]]


def test_capped_board_without_filters_keeps_what_it_read_and_warns(
    httpx_mock, offset_cap, caplog,
) -> None:
    board = CappedBoard([{"id": str(i)} for i in range(40)], {}, cap=offset_cap)
    httpx_mock.add_callback(board, is_reusable=True)

    with caplog.at_level(logging.WARNING):
        read = AvatureScraper("acme").fetch()

    assert len(read) == 24
    assert "no filter splits it" in caplog.text


def test_capped_search_no_filter_splits_is_read_oldest_and_newest_first(
    httpx_mock, offset_cap, caplog,
) -> None:
    board = CappedBoard([{"id": str(i)} for i in range(40)], {}, cap=offset_cap, sortable=True)
    httpx_mock.add_callback(board, is_reusable=True)

    with caplog.at_level(logging.WARNING):
        read = AvatureScraper("acme", include_descriptions=False).fetch()

    assert _ids(read) == {str(i) for i in range(40)}
    assert "no filter splits it" not in caplog.text


def test_capped_search_past_twice_the_cap_still_warns(httpx_mock, offset_cap, caplog) -> None:
    board = CappedBoard([{"id": str(i)} for i in range(60)], {}, cap=offset_cap, sortable=True)
    httpx_mock.add_callback(board, is_reusable=True)

    with caplog.at_level(logging.WARNING):
        read = AvatureScraper("acme", include_descriptions=False).fetch()

    assert {str(i) for i in range(24)} | {str(i) for i in range(36, 60)} <= _ids(read)
    assert "no filter splits it" in caplog.text


def test_jobs_of_one_day_across_the_cap_are_read_to_the_end(httpx_mock, offset_cap, caplog) -> None:
    jobs = [{"id": str(i), "day": "0" if i < 12 else "1"} for i in range(32)]
    board = CappedBoard(jobs, {}, cap=offset_cap, sortable=True)
    httpx_mock.add_callback(board, is_reusable=True)

    with caplog.at_level(logging.WARNING):
        read = AvatureScraper("acme", include_descriptions=False).fetch()

    assert _ids(read) == {str(i) for i in range(32)}
    assert "no filter splits it" not in caplog.text


def test_walks_that_meet_inside_one_day_are_not_taken_for_read(
    httpx_mock, offset_cap, caplog,
) -> None:
    jobs = [{"id": str(i), "day": str(min(i // 6, 1) + (i >= 30))} for i in range(36)]
    board = CappedBoard(jobs, {}, cap=offset_cap, sortable=True)
    httpx_mock.add_callback(board, is_reusable=True)

    with caplog.at_level(logging.WARNING):
        AvatureScraper("acme", include_descriptions=False).fetch()

    assert "no filter splits it" in caplog.text


def test_oldest_first_walk_cut_short_fails_the_board(
    refused_to_httpcloak, offset_cap,
) -> None:
    board = CappedBoard([{"id": str(i)} for i in range(40)], {}, cap=offset_cap, sortable=True)

    class BoardBrowser(CloudBrowser):
        async def render(self, url: str) -> RenderedPage:
            query = dict(parse_qsl(url.split("?", 1)[1]))
            if query.get("jobSortDirection") == "ASC" and query["jobOffset"] != "0":
                raise ScraperError("browser: the page did not load")
            response = board(httpx.Request("GET", url))
            if response.status_code >= 400:
                raise ScraperError(f"browser: {url} answered {response.status_code}")
            return RenderedPage(html=response.text, url=url)

    with pytest.raises(ScraperError, match=r"offset=12 could not be loaded after 12 jobs"):
        AvatureScraper("acme", cloud_browser=BoardBrowser(), include_descriptions=False).fetch()


def test_search_that_ignores_the_order_is_not_taken_for_read(
    httpx_mock, offset_cap, caplog,
) -> None:
    board = CappedBoard(
        [{"id": str(i)} for i in range(40)], {}, cap=offset_cap, sortable=True, ignores_order=True,
    )
    httpx_mock.add_callback(board, is_reusable=True)

    with caplog.at_level(logging.WARNING):
        read = AvatureScraper("acme", include_descriptions=False).fetch()

    assert len(read) == 24
    assert "no filter splits it" in caplog.text


class RedirectedBoard(CappedBoard):
    """A ``CappedBoard`` served on a portal of its own: its avature.net search
    redirects there and drops the query on the way. Its pages link the next
    one, filters kept."""

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "acme.avature.net" and "SearchJobs" in request.url.path:
            return httpx.Response(302, headers={"Location": "https://careers.acme.com/en_US/jobs/SearchJobs"})
        params = dict(parse_qsl(request.url.query.decode()))
        params.setdefault("jobOffset", "0")
        response = super().__call__(httpx.Request("GET", request.url.copy_with(params=params)))
        offset = int(params["jobOffset"])
        if response.status_code == 200 and response.text.count("/JobDetail/") == 12:
            following = {**params, "jobOffset": str(offset + 12)}
            link = "?" + "&amp;".join(f"{k}={v}" for k, v in following.items())
            response = httpx.Response(200, text=response.text.replace(
                "</body>", f'<a href="{link}">next</a></body>'
            ))
        return response


def test_capped_board_on_a_portal_that_drops_the_query_is_split_there(
    httpx_mock, offset_cap,
) -> None:
    jobs = [{"id": str(i), "732": "A" if i % 2 else "B"} for i in range(40)]
    board = RedirectedBoard(jobs, {"732": ["A", "B"]}, cap=offset_cap)
    httpx_mock.add_callback(board, is_reusable=True)

    read = AvatureScraper("acme").fetch()

    assert _ids(read) == {str(i) for i in range(40)}
    # Each slice is read once, on the portal, where its filter holds.
    assert sorted((p["732"], offset) for p, offset in board.searches if p.get("732")) == [
        ("A", 0), ("A", 12), ("B", 0), ("B", 12),
    ]


def test_long_board_is_read_pages_ahead_and_no_further_than_that_past_its_end(httpx_mock) -> None:
    import asyncio

    import ats_scrapers.scrapers.avature as av

    board = CappedBoard([{"id": str(i)} for i in range(100)], {}, cap=10_000)
    in_flight = 0
    most = 0

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal in_flight, most
        in_flight += 1
        most = max(most, in_flight)
        await asyncio.sleep(0.01)
        in_flight -= 1
        return board(request)

    httpx_mock.add_callback(respond, is_reusable=True)

    read = AvatureScraper("acme", include_descriptions=False).fetch()

    assert _ids(read) == {str(i) for i in range(100)}
    assert most == av.PAGES_AHEAD + 1
    offsets = sorted(offset for _, offset in board.searches)
    # Every page once; the last one holds 4 jobs, and at most the pages asked
    # for ahead of it go past the end.
    assert offsets[:9] == list(range(0, 108, 12))
    assert len(offsets) == len(set(offsets)) <= 9 + av.PAGES_AHEAD


def test_no_page_is_asked_for_ahead_at_or_past_the_offset_cap(httpx_mock, offset_cap) -> None:
    jobs = [{"id": str(i), "732": "A" if i % 2 else "B"} for i in range(40)]
    board = CappedBoard(jobs, {"732": ["A", "B"]}, cap=offset_cap)
    httpx_mock.add_callback(board, is_reusable=True)

    read = AvatureScraper("acme", include_descriptions=False).fetch()

    assert len(read) == 40
    assert max(offset for _, offset in board.searches) == offset_cap


def test_a_page_ahead_keeps_the_links_own_separators() -> None:
    import ats_scrapers.scrapers.avature as av

    url = "https://acme.avature.net/careers/SearchJobs/?732=A;jobOffset=24;jobRecordsPerPage=12"

    later = av._at_offset(url, 24, 36)

    assert later == "https://acme.avature.net/careers/SearchJobs/?732=A;jobOffset=36;jobRecordsPerPage=12"
    assert av._page_key(later, 36) == av._page_key(
        "https://acme.avature.net/careers/SearchJobs/?jobRecordsPerPage=12&jobOffset=36&732=A", 36,
    )
    assert av._at_offset(url, 12, 36) is None


def test_a_board_read_through_httpcloak_asks_for_no_page_ahead(monkeypatch) -> None:
    import threading
    import time

    import ats_scrapers.scrapers.avature as av

    rows = [f'<a href="/careers/JobDetail/Job/{i}">Job {i}</a>' for i in range(100)]
    lock = threading.Lock()
    loading = most = 0

    def page(self, base, offset, url=None, *, first=True):
        nonlocal loading, most
        with lock:
            loading += 1
            most = max(most, loading)
        time.sleep(0.01)
        with lock:
            loading -= 1
        return "<html><body>" + "".join(rows[offset:offset + 12]) + "</body></html>", base

    monkeypatch.setattr(av.AvatureScraper, "_fetch_direct", _raise_blocked)
    monkeypatch.setattr(av.AvatureScraper, "_fetch_page_via_httpcloak_sync", page)

    read = AvatureScraper("acme", include_descriptions=False).fetch()

    assert len(read) == 100
    assert most == 1


async def _raise_blocked(self, base, company):
    import ats_scrapers.scrapers.avature as av

    raise av._BlockedTenantError(base)


def test_board_under_the_offset_cap_is_read_in_one_pass(httpx_mock, offset_cap) -> None:
    jobs = [{"id": str(i), "731[]": "6040"} for i in range(20)]
    board = CappedBoard(jobs, {"731[]": ["6040", "6041"]}, cap=offset_cap, typed=("731[]",))
    httpx_mock.add_callback(board, is_reusable=True)

    read = AvatureScraper("acme").fetch()

    assert len(read) == 20
    assert board.searches == [({}, 0), ({}, 12)]
    assert board.value_requests == []


def _rows(ids: range) -> str:
    return "".join(f'<a href="/careers/JobDetail/Job/{i}">Job {i}</a>' for i in ids)


def test_406_below_the_offset_cap_is_still_a_refusal(httpx_mock) -> None:
    httpx_mock.add_response(url=_url("acme", 0), text=_rows(range(12)))
    httpx_mock.add_response(url=_url("acme", 12), status_code=406)

    with pytest.raises(ScraperError, match=r"406 at offset=12"):
        AvatureScraper("acme").fetch()


def test_page_refused_partway_is_read_once_the_rate_limit_lets_it_through(
    httpx_mock, monkeypatch,
) -> None:
    import ats_scrapers.scrapers.avature as av
    monkeypatch.setattr(av, "MAX_RETRIES", 3)
    monkeypatch.setattr(av, "RATE_LIMIT_WAITS", (60.0, 240.0))
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(av.asyncio, "sleep", sleep)
    httpx_mock.add_response(url=_url("acme", 0), text=_rows(range(12)))
    httpx_mock.add_response(url=_url("acme", 12), status_code=406)
    httpx_mock.add_response(url=_url("acme", 12), text=_rows(range(12, 20)))

    read = AvatureScraper("acme").fetch()

    assert _ids(read) == {str(i) for i in range(20)}
    assert waits == [60.0]


def test_page_refused_partway_on_the_only_route_fails_rather_than_wait_past_the_cap(
    httpx_mock, monkeypatch,
) -> None:
    import ats_scrapers.scrapers.avature as av
    monkeypatch.setattr(av, "MAX_RETRIES", 3)
    monkeypatch.setattr(av, "RATE_LIMIT_WAITS", (60.0, 240.0))
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(av.asyncio, "sleep", sleep)
    httpx_mock.add_response(url=_url("acme", 0), text=_rows(range(12)))
    httpx_mock.add_response(url=_url("acme", 12), status_code=406, is_reusable=True)

    with pytest.raises(ScraperError, match="the next try would wait 240s"):
        AvatureScraper("acme", include_descriptions=False).fetch()

    assert waits == [60.0]
    assert len(httpx_mock.get_requests(url=_url("acme", 12))) == 2


def test_slice_refused_at_its_start_waits_instead_of_changing_client(
    httpx_mock, offset_cap, monkeypatch,
) -> None:
    import ats_scrapers.scrapers.avature as av
    monkeypatch.setattr(av, "MAX_RETRIES", 3)

    async def no_httpcloak(self, base: str, company: str) -> list:
        raise AssertionError("the board was read again through httpcloak")

    monkeypatch.setattr(av.AvatureScraper, "_fetch_via_httpcloak", no_httpcloak)
    jobs = [{"id": str(i), "732": "A" if i % 2 else "B"} for i in range(40)]
    board = CappedBoard(jobs, {"732": ["A", "B"]}, cap=offset_cap)
    refused: list[str] = []

    def rate_limited(request: httpx.Request) -> httpx.Response:
        if "732=A" in str(request.url) and not refused:
            refused.append(str(request.url))
            return httpx.Response(406)
        return board(request)

    httpx_mock.add_callback(rate_limited, is_reusable=True)

    read = AvatureScraper("acme").fetch()

    assert _ids(read) == {str(i) for i in range(40)}
    assert refused


class RecordingPacer:
    def __init__(self) -> None:
        self.urls: list[str] = []

    async def wait(self, url: str, *, timeout: float | None = None) -> None:
        self.urls.append(url)

    def wait_sync(self, url: str, *, timeout: float | None = None) -> None:
        self.urls.append(url)


def test_pacer_spaces_listing_values_and_job_requests(httpx_mock, offset_cap) -> None:
    import ats_scrapers.scrapers.avature as av
    jobs = [{"id": str(i), "731[]": "6040" if i % 2 else "6041"} for i in range(30)]
    board = CappedBoard(jobs, {"731[]": ["6040", "6041"]}, cap=offset_cap, typed=("731[]",))
    httpx_mock.add_callback(board, is_reusable=True)
    pacer = RecordingPacer()

    read = AvatureScraper("acme", pacer=pacer).fetch()

    assert len(read) == 30
    sent = [str(request.url) for request in httpx_mock.get_requests()]
    assert sorted(pacer.urls) == sorted(sent)
    assert any(url.endswith(av._OPTIONS_API) for url in pacer.urls)
    assert sum("/JobDetail/" in url for url in pacer.urls) == 30


def test_pacer_spaces_httpcloak_requests(monkeypatch) -> None:
    def get(url: str, **kwargs):
        return SimpleNamespace(status_code=200, text=ANCHOR_ONLY_PAGE, url=url)

    monkeypatch.setitem(sys.modules, "httpcloak", SimpleNamespace(get=get, post=get))
    pacer = RecordingPacer()
    scraper = AvatureScraper("acme", pacer=pacer)

    scraper._fetch_page_via_httpcloak_sync("https://acme.avature.net", 0)
    scraper._http_get_via_httpcloak_sync("https://acme.avature.net/careers/JobDetail/A/1")
    scraper._post_json_via_httpcloak_sync("https://acme.avature.net/careers/_api", {})

    assert pacer.urls == [
        "https://acme.avature.net/careers/SearchJobs/",
        "https://acme.avature.net/careers/JobDetail/A/1",
        "https://acme.avature.net/careers/_api",
    ]


def _httpcloak_answers(monkeypatch, *answers: tuple[int, str]) -> list[str]:
    """Stands in for httpcloak: one answer per request, the last one repeated."""
    queue = list(answers)
    sent: list[str] = []

    def get(url: str, **kwargs):
        sent.append(url)
        status, text = queue.pop(0) if len(queue) > 1 else queue[0]
        return SimpleNamespace(status_code=status, text=text, url=url)

    monkeypatch.setitem(sys.modules, "httpcloak", SimpleNamespace(get=get, post=get))
    return sent


def test_httpcloak_takes_the_error_page_past_the_cap_for_the_cap(monkeypatch) -> None:
    import ats_scrapers.scrapers.avature as av
    monkeypatch.setattr(av, "MAX_RETRIES", 3)
    sent = _httpcloak_answers(monkeypatch, (500, AVATURE_ERROR_PAGE))
    scraper = AvatureScraper("acme")

    with pytest.raises(av._OffsetCapError):
        scraper._fetch_page_via_httpcloak_sync("https://acme.avature.net", av.OFFSET_CAP + 10)
    assert len(sent) == 3
    with pytest.raises(ScraperError, match="returned 500 at offset=12"):
        scraper._fetch_page_via_httpcloak_sync("https://acme.avature.net", 12)


@pytest.mark.parametrize(
    ("status", "text"),
    [(503, "<h1>Service Unavailable</h1>"), (502, AVATURE_ERROR_PAGE), (500, "")],
)
def test_httpcloak_lasting_other_failure_past_the_cap_fails(monkeypatch, status, text) -> None:
    import ats_scrapers.scrapers.avature as av
    monkeypatch.setattr(av, "MAX_RETRIES", 3)
    sent = _httpcloak_answers(monkeypatch, (status, text))

    with pytest.raises(ScraperError, match=f"httpcloak returned {status}") as excinfo:
        AvatureScraper("acme")._fetch_page_via_httpcloak_sync(
            "https://acme.avature.net", av.OFFSET_CAP + 10,
        )
    assert not isinstance(excinfo.value, av._OffsetCapError)
    assert len(sent) == 3


def test_httpcloak_retries_a_temporary_failure_past_the_cap(monkeypatch) -> None:
    import ats_scrapers.scrapers.avature as av
    monkeypatch.setattr(av, "MAX_RETRIES", 3)
    sent = _httpcloak_answers(
        monkeypatch, (503, "<h1>Service Unavailable</h1>"), (200, "<html>page</html>"),
    )

    text, _ = AvatureScraper("acme")._fetch_page_via_httpcloak_sync(
        "https://acme.avature.net", av.OFFSET_CAP + 10,
    )
    assert text == "<html>page</html>"
    assert len(sent) == 2


class PageBrowser(CloudBrowser):
    """Renders ``board`` and runs page code the way a hosted browser does:
    ``evaluate`` posts to the board."""

    def __init__(self, board: CappedBoard, *, challenge: bool = False) -> None:
        self.board = board
        self.challenge = challenge
        self.opened: list[str] = []

    async def render(self, url: str) -> RenderedPage:
        response = self.board(httpx.Request("GET", url))
        if response.status_code >= 400:
            raise ScraperError(f"browser: {url} answered {response.status_code}")
        return RenderedPage(html=response.text, url=url)

    async def run_page(self, action):
        browser = self

        class Page:
            async def goto(self, url: str, **kwargs):
                browser.opened.append(url)
                waf = {"x-amzn-waf-action": "challenge"} if browser.challenge else {}
                return SimpleNamespace(headers=waf)

            async def wait_for_load_state(self, state: str, **kwargs):
                # A page that keeps loading after its challenge.
                raise TimeoutError(f"{state} not reached")

            async def evaluate(self, script: str, arg):
                endpoint, body, _ = arg
                response = browser.board(httpx.Request("POST", endpoint, json=body))
                return {"status": response.status_code, "text": response.text}

        return await action(Page())


@pytest.mark.parametrize("challenge", [False, True], ids=["page", "challenged-page"])
def test_browser_splits_a_capped_board_by_values_it_asks_the_board_for(
    challenged, offset_cap, challenge: bool,
) -> None:
    jobs = [{"id": str(i), "731[]": "6040" if i % 2 else "6041"} for i in range(40)]
    board = CappedBoard(jobs, {"731[]": ["6040", "6041"]}, cap=offset_cap, typed=("731[]",))
    browser = PageBrowser(board, challenge=challenge)

    read = AvatureScraper("acme", cloud_browser=browser, include_descriptions=False).fetch()

    assert _ids(read) == {str(i) for i in range(40)}
    assert board.value_requests == ["731"]
    # Asked from a page of the board, which holds the challenge's cookies.
    assert browser.opened == [_url("acme", 0)]


@pytest.mark.parametrize("refused", ["page", "api"])
def test_a_values_call_refused_in_the_browser_is_asked_again_after_the_rest(
    challenged, offset_cap, monkeypatch, refused: str,
) -> None:
    import ats_scrapers.scrapers.avature as av
    monkeypatch.setattr(av, "BROWSER_RETRY_WAITS", (0.0,))
    monkeypatch.setattr(av, "ROUTE_REST_SECONDS", 0.0)
    rests = []
    rest = av._BrowserPace.rest

    def counted(self) -> None:
        rests.append(self)
        rest(self)

    monkeypatch.setattr(av._BrowserPace, "rest", counted)
    jobs = [{"id": str(i), "731[]": "6040" if i % 2 else "6041"} for i in range(40)]
    board = CappedBoard(jobs, {"731[]": ["6040", "6041"]}, cap=offset_cap, typed=("731[]",))

    class RefusedOnce(PageBrowser):
        refusals = 1

        async def run_page(self, action):
            if not self.refusals:
                return await super().run_page(action)
            self.refusals -= 1

            class Refused:
                async def goto(self, url: str, **kwargs):
                    return SimpleNamespace(status=406 if refused == "page" else 200, headers={})

                async def evaluate(self, script: str, arg):
                    return {"status": 406, "text": ""}

            return await action(Refused())

    read = AvatureScraper(
        "acme", cloud_browser=RefusedOnce(board), include_descriptions=False,
    ).fetch()

    assert _ids(read) == {str(i) for i in range(40)}
    assert board.value_requests == ["731"]
    assert len(rests) == 1


@pytest.mark.parametrize("status", [406, 405], ids=["refused", "captcha"])
def test_a_values_call_refused_in_one_browser_is_asked_at_once_in_another(
    challenged, offset_cap, monkeypatch, status: int,
) -> None:
    import ats_scrapers.scrapers.avature as av
    monkeypatch.setattr(av, "BROWSER_RETRY_WAITS", (30.0,))
    jobs = [{"id": str(i), "731[]": "6040" if i % 2 else "6041"} for i in range(40)]
    board = CappedBoard(jobs, {"731[]": ["6040", "6041"]}, cap=offset_cap, typed=("731[]",))

    class Refusing(PageBrowser):
        async def run_page(self, action):
            class Refused:
                async def goto(self, url: str, **kwargs):
                    return SimpleNamespace(status=status, headers={})

            return await action(Refused())

    class Routed(PageBrowser):
        proxy = "http://route-1"

    routed = Routed(board)
    started = time.monotonic()

    read = AvatureScraper(
        "acme", cloud_browser=Refusing(board), include_descriptions=False,
        proxies=["http://route-1"], pacers=[_BusyPacer()], detail_browsers=[routed],
    ).fetch()

    assert _ids(read) == {str(i) for i in range(40)}
    assert board.value_requests == ["731"]
    assert routed.opened == [_url("acme", 0)]
    assert time.monotonic() - started < 10


@pytest.mark.parametrize("failure", ["timeout", "error"])
def test_a_values_call_that_fails_in_one_browser_is_asked_in_another(
    challenged, offset_cap, failure: str,
) -> None:
    jobs = [{"id": str(i), "731[]": "6040" if i % 2 else "6041"} for i in range(40)]
    board = CappedBoard(jobs, {"731[]": ["6040", "6041"]}, cap=offset_cap, typed=("731[]",))

    class Failing(PageBrowser):
        async def run_page(self, action):
            if failure == "timeout":
                raise TimeoutError("page timed out")

            class Broken:
                async def goto(self, url: str, **kwargs):
                    return SimpleNamespace(status=200, headers={})

                async def evaluate(self, script: str, arg):
                    return {"status": 500, "text": ""}

            return await action(Broken())

    class Routed(PageBrowser):
        proxy = "http://route-1"

    routed = Routed(board)

    read = AvatureScraper(
        "acme", cloud_browser=Failing(board), include_descriptions=False,
        proxies=["http://route-1"], pacers=[_BusyPacer()], detail_browsers=[routed],
    ).fetch()

    assert _ids(read) == {str(i) for i in range(40)}
    assert board.value_requests == ["731"]
    assert routed.opened == [_url("acme", 0)]


def test_a_page_at_the_cap_that_fails_in_one_browser_loads_in_another(
    challenged, offset_cap,
) -> None:
    board = CappedBoard([{"id": str(i)} for i in range(30)], {}, cap=10_000)

    class OnRoute(PageBrowser):
        proxy = "http://route-1"

    class Stalling(PageBrowser):
        proxy = "http://route-2"

        async def render(self, url: str) -> RenderedPage:
            if f"jobOffset={offset_cap}&" in url:
                raise TimeoutError("page timed out")
            return await super().render(url)

    read = AvatureScraper(
        "acme", cloud_browser=OnRoute(board), include_descriptions=False,
        proxies=["http://route-1", "http://route-2"],
        pacers=[_BusyPacer(), _RecordingPacer()], detail_browsers=[Stalling(board)],
    ).fetch()

    assert _ids(read) == {str(i) for i in range(30)}


def test_a_resting_browser_counts_its_rest_in_its_next_turn() -> None:
    import ats_scrapers.scrapers.avature as av

    class FreeInASecond:
        def next_turn(self) -> tuple[bool, float]:
            return True, 1.0

    hosted = av._BrowserPace()
    hosted.rest()

    assert hosted.next_turn()[1] > av.ROUTE_REST_SECONDS - 5
    assert av._first_turn([hosted, FreeInASecond()], set(), 0) == 1


def test_browser_that_runs_no_page_code_keeps_to_the_values_the_form_lists(
    challenged, offset_cap, caplog,
) -> None:
    jobs = [{"id": str(i), "731[]": "6040" if i % 2 else "6041"} for i in range(40)]
    board = CappedBoard(jobs, {"731[]": ["6040", "6041"]}, cap=offset_cap, typed=("731[]",))

    class RenderOnly(CloudBrowser):
        async def render(self, url: str) -> RenderedPage:
            return await PageBrowser(board).render(url)

    with caplog.at_level(logging.WARNING):
        AvatureScraper("acme", cloud_browser=RenderOnly(), include_descriptions=False).fetch()

    assert board.value_requests == []
    assert "no filter splits it" in caplog.text


@pytest.mark.parametrize("raises", [True, False], ids=["raises-on-406", "renders-406"])
def test_browser_reads_a_capped_board_by_the_filters_its_form_lists(
    refused_to_httpcloak, offset_cap, raises: bool,
) -> None:
    jobs = [{"id": str(i), "732": "A" if i % 2 else "B"} for i in range(40)]
    board = CappedBoard(jobs, {"732": ["A", "B"]}, cap=offset_cap)

    class BoardBrowser(CloudBrowser):
        async def render(self, url: str) -> RenderedPage:
            response = board(httpx.Request("GET", url))
            if raises and response.status_code >= 400:
                raise ScraperError(f"browser: {url} answered {response.status_code}")
            return RenderedPage(html=response.text, url=url)

    read = AvatureScraper("acme", cloud_browser=BoardBrowser()).fetch()

    assert _ids(read) == {str(i) for i in range(40)}
    assert ({"732": "B"}, 12) in board.searches


def test_slice_that_starts_like_the_board_is_still_read(httpx_mock, monkeypatch) -> None:
    import ats_scrapers.scrapers.avature as av

    monkeypatch.setattr(av, "OFFSET_CAP", 36)
    # Company A holds the board's first 24 jobs, then jobs past the cap.
    jobs = [{"id": str(i), "732": "A" if i < 24 or 36 <= i < 48 else "B"} for i in range(64)]
    board = CappedBoard(jobs, {"732": ["A", "B"]}, cap=36)
    httpx_mock.add_callback(board, is_reusable=True)

    read = AvatureScraper("acme").fetch()

    assert _ids(read) == {str(i) for i in range(64)}


def test_filter_set_by_the_board_url_is_kept(httpx_mock, offset_cap) -> None:
    jobs = [
        {"id": str(i), "732": "A" if i < 40 else "B", "731[]": "6040" if i % 2 else "6041"}
        for i in range(60)
    ]
    board = CappedBoard(jobs, {"732": ["A", "B"], "731[]": ["6040", "6041"]}, cap=offset_cap)
    httpx_mock.add_callback(board, is_reusable=True)

    read = AvatureScraper("https://acme.avature.net/careers/SearchJobs/?732=A").fetch()

    assert _ids(read) == {str(i) for i in range(40)}
    assert all(params.get("732") == "A" for params, _ in board.searches)


# --- Job pages ----------------------------------------------------------------


def _field(label: str, value: str, classes: str = "") -> str:
    head = f'<div class="article__content__view__field__label">{label}</div>' if label else ""
    return (
        f'<div class="article__content__view__field {classes}">{head}'
        f'<div class="article__content__view__field__value">{value}</div></div>'
    )


def _block(*fields: str) -> str:
    return (
        '<article class="article article--details"><div class="article__content">'
        f'<div class="article__content__view">{"".join(fields)}</div></div></article>'
    )


FACTS = _block(
    _field("Job Name", "Receptionist"),
    _field("Ref #", "374"),
    _field("Date posted", "25-Nov-2026"),
    _field("Location", "Taipa Showroom"),
)
LONG = "Answer phone calls, receive visitors and handle the front desk. " * 3


def _read(page: str, url: str = "https://acme.avature.net/careers/JobDetail/A/1"):
    from ats_scrapers.scrapers.avature import _apply_detail_to_job, _parse_detail

    [job] = AvatureScraper("acme")._parse_page(
        f'<a href="{url}">Receptionist</a>', "https://acme.avature.net", "acme",
    )
    _apply_detail_to_job(job, _parse_detail(page, url))
    return job


def test_job_body_in_labelled_fields_is_read() -> None:
    job = _read(FACTS + _block(
        _field("Job Description", LONG),
        _field("Job Requirements", "Form 6<br>Two years of experience"),
        _field("Qualification", "Secondary school"),
    ))

    assert job.description == (
        f"Job Description\n{LONG.strip()}\n\n"
        "Job Requirements\nForm 6\nTwo years of experience\n\n"
        "Qualification\nSecondary school"
    )
    assert job.posted_at == datetime(2026, 11, 25)
    assert job.location == "Taipa Showroom"


def test_job_body_in_one_labelled_field_is_read() -> None:
    job = _read(FACTS + _block(_field("Position Description", f"<p>{LONG}</p>")))

    assert job.description == f"Position Description\n{LONG.strip()}"


def test_field_label_the_page_hides_is_left_out() -> None:
    job = _read(_block(_field("Description", f"<p>{LONG}</p>", "regular-field-label--hidden")))

    assert job.description == LONG.strip()


def test_facts_and_hidden_fields_stay_out_of_the_body() -> None:
    job = _read(
        _block(
            _field("Location", "Aurora Health Center"),
            _field("", "4448 W Loomis Rd"),
            _field("Compensation", "$300,000"),
        )
        + _block(
            _field("CareerArc Code", "CA-SB", "visibility--hidden"),
            _field("", "Hybrid: #LI-Hybrid", "visibility--hidden"),
            _field("", f"<div>{LONG}</div>"),
            _field("Min salary", "2,130,750", "visibility--hidden"),
            _field("Max salary", "3,551,250", "visibility--hidden"),
        )
    )

    assert job.description == LONG.strip()


def test_rows_pasted_inside_a_field_are_read_once() -> None:
    pasted = _field("Duties", "<ul><li>Design services</li></ul>")
    job = _read(FACTS + _block(_field("Responsibilities", f"<div>{pasted}</div>")))

    assert job.description == "Responsibilities\nDuties\nDesign services"


def test_blocks_wrapped_in_one_more_block_are_read_once() -> None:
    facts = _block(_field("Job Number:", "R0250531"), _field("Location:", "Schriever AFB,CO,US"))
    body = _block(_field("", f"<p>{LONG}</p>"))
    job = _read(f'<article class="article article--details">{facts}{body}</article>')

    assert job.description == LONG.strip()
    assert job.location == "Schriever AFB,CO,US"


def test_facts_above_the_body_in_its_block_stay_out_of_it() -> None:
    job = _read(_block(
        _field("Remote Work:", "No"),
        _field("Job Number:", "R0250531"),
        _field("", f"<p>{LONG}</p>"),
        _field("Clearance", "Secret"),
    ))

    assert job.description == f"{LONG.strip()}\n\nClearance\nSecret"


@pytest.mark.parametrize("section", ["jobDescription", "detailDescription"])
def test_other_description_sections_are_read(section: str) -> None:
    page = f'<h2>Salesforce Developer</h2><div class="{section}"><p>Build flows.</p></div>'

    assert _read(page).description == "Salesforce Developer\nBuild flows."


def test_older_career_site_template_is_read() -> None:
    page = """
    <div class="fieldSet"><p class="fieldSetLabel">Location:</p>
      <div class="fieldSetValue" itemprop="jobLocation"><div>Boulder, Colorado</div></div></div>
    <div class="fieldSet"><p class="fieldSetLabel">Date Posted:</p>
      <div class="fieldSetValue"> 24-Nov-2026 </div></div>
    <div class="fieldSet"><p class="fieldSetLabel">Posting Close Date:</p>
      <div class="fieldSetValue"> 05-Jan-2027 </div></div>
    <div class="js-accordion__panel"><h3>Job Summary</h3>
      <div itemprop="description" class="jobDetailDescription"><p>Build sets.</p></div></div>
    <div class="js-accordion__panel"><h3>Special Instructions</h3>
      <div itemprop="description" class="jobDetailDescription"><p>Send a resume.</p></div></div>
    """
    job = _read(page)

    assert job.description == "Job Summary\nBuild sets.\n\nSpecial Instructions\nSend a resume."
    assert job.location == "Boulder, Colorado"
    assert job.posted_at == datetime(2026, 11, 24)
    assert job.application_deadline == datetime(2027, 1, 5)


def test_info_sections_are_read() -> None:
    page = """
    <div class="moreDetails"><div class="infoSection">
      <div class="infoTitle">Key Tasks</div><div class="infoDes"><ul><li>Meet customers</li></ul></div>
    </div></div>
    """

    assert _read(page).description == "Key Tasks\nMeet customers"


def test_job_posting_data_fills_what_the_page_leaves_out() -> None:
    posting = {
        "@context": "https://schema.org/", "@type": "JobPosting",
        "description": "<p>Support the leadership team.</p>",
        "datePosted": "2026-11-20", "employmentType": "FULL_TIME",
        "jobLocation": {"@type": "Place", "address": {
            "addressLocality": "Helena", "addressRegion": "MT", "addressCountry": "USA",
        }},
    }
    page = f'<script type="application/ld+json">{json.dumps(posting)}</script>'
    job = _read(page)

    assert job.description == "Support the leadership team."
    assert job.posted_at == datetime(2026, 11, 20)
    assert job.location == "Helena, MT, USA"
    assert job.employment_type == "FULL_TIME"


def test_place_given_in_parts_is_joined() -> None:
    job = _read(_block(_field("City:", "San Diego"), _field("State:", "California")))

    assert job.location == "San Diego, California"


def test_job_body_loaded_from_the_detail_widget_is_read(httpx_mock) -> None:
    detail = "https://acme.avature.net/careers/JobDetail/Engineer/1"
    widget = "https://acme.avature.net/careers/JobDetailWidget?jobId=1"
    httpx_mock.add_response(
        url=_url("acme", 0), text='<a href="/careers/JobDetail/Engineer/1">Engineer</a>',
    )
    httpx_mock.add_response(
        url=detail,
        text='<div id="jobDetailWidget"></div><script>var widgets = {"jobDetailWidget": '
        '{"jobDetailWidgetEnable": 1, "url": "https://acme.avature.net/careers/'
        'JobDetailWidget?jobId=1", "selector": "#jobDetailWidget"}};</script>',
    )
    httpx_mock.add_response(url=widget, text=FACTS + _block(_field("", f"<p>{LONG}</p>")))

    [job] = AvatureScraper("acme").fetch()

    assert job.description == LONG.strip()
    assert job.location == "Taipa Showroom"


@pytest.mark.parametrize(
    "base",
    [
        "https://careers.example.org/careersmarketplace/AllJobs",
        "https://careers.example.org/careers/OpenRoles",
        "https://careers.example.org/en_US/careers/JobOpenings",
        "https://careers.example.org/en_US/jobs/Jobs",
    ],
)
def test_board_listed_on_an_all_jobs_page_is_read(httpx_mock, base: str) -> None:
    httpx_mock.add_response(
        url=f"{base}/?jobOffset=0&jobRecordsPerPage=12",
        text=f'<a href="{base.rsplit("/", 1)[0]}/PipelineDetail/Nurse/7">Nurse</a>',
    )

    [job] = AvatureScraper(base, include_descriptions=False).fetch()

    assert job.ats_id == "7"


def test_board_read_without_descriptions_requests_no_job_page(httpx_mock) -> None:
    httpx_mock.add_response(url=_url("acme", 0), text=ANCHOR_ONLY_PAGE)

    jobs = AvatureScraper("acme", include_descriptions=False).fetch()

    assert len(jobs) == 2
    assert [str(r.url) for r in httpx_mock.get_requests()] == [_url("acme", 0)]


def test_get_description_fills_the_job_from_its_page(httpx_mock) -> None:
    url = "https://acme.avature.net/careers/JobDetail/Engineer/1"
    httpx_mock.add_response(url=url, text=FACTS + _block(_field("", f"<p>{LONG}</p>")))
    scraper = AvatureScraper("acme")
    [job] = scraper._parse_page(
        f'<a href="{url}">Engineer</a>', "https://acme.avature.net", "acme",
    )

    assert scraper.get_description(job) == LONG.strip()
    assert job.description == LONG.strip()
    assert job.posted_at == datetime(2026, 11, 25)
    assert job.location == "Taipa Showroom"


def test_get_description_reads_the_way_the_board_was_read(monkeypatch, httpx_mock) -> None:
    import ats_scrapers.scrapers.avature as av
    url = "https://acme.avature.net/careers/JobDetail/Engineer/1"
    read: list[str] = []

    def cloak(self, u: str):
        read.append(u)
        return SimpleNamespace(status_code=200, text=_block(_field("", f"<p>{LONG}</p>")))

    monkeypatch.setattr(av.AvatureScraper, "_http_get_via_httpcloak_sync", cloak)
    scraper = AvatureScraper("acme")
    scraper._reader = "httpcloak"
    [job] = scraper._parse_page(
        f'<a href="{url}">Engineer</a>', "https://acme.avature.net", "acme",
    )

    assert scraper.get_description(job) == LONG.strip()
    assert read == [url]
    assert httpx_mock.get_requests() == []


def test_get_description_tries_the_next_client_when_a_page_gives_no_body(
    monkeypatch, httpx_mock,
) -> None:
    import ats_scrapers.scrapers.avature as av
    url = "https://acme.avature.net/careers/JobDetail/Engineer/1"
    widget = "https://acme.avature.net/careers/JobDetailWidget?jobId=1"
    httpx_mock.add_response(
        url=url, text=f'<script>var w = {{"jobDetailWidget": {{"url": "{widget}"}}}};</script>',
    )
    httpx_mock.add_response(url=widget, status_code=406)
    monkeypatch.setattr(
        av.AvatureScraper, "_http_get_via_httpcloak_sync",
        lambda self, u: SimpleNamespace(status_code=200, text=_block(_field("", f"<p>{LONG}</p>"))),
    )
    scraper = AvatureScraper("acme")
    scraper._reader = "httpx"
    [job] = scraper._parse_page(
        f'<a href="{url}">Engineer</a>', "https://acme.avature.net", "acme",
    )

    assert scraper.get_description(job) == LONG.strip()


def test_board_read_over_http_does_not_send_its_job_pages_to_the_browser(
    monkeypatch, httpx_mock,
) -> None:
    import ats_scrapers.scrapers.avature as av
    url = "https://acme.avature.net/careers/JobDetail/Engineer/1"
    httpx_mock.add_response(url=url, status_code=404)
    monkeypatch.setattr(av.AvatureScraper, "_http_get_via_httpcloak_sync", lambda self, u: None)
    browser = FakeBrowser({url: RenderedPage(html=_detail_page("Build the scraper."), url=url)})
    scraper = AvatureScraper("acme", cloud_browser=browser)
    scraper._reader = "httpx"
    [job] = scraper._parse_page(
        f'<a href="{url}">Engineer</a>', "https://acme.avature.net", "acme",
    )

    assert scraper.get_description(job) is None
    assert browser.requested == []


# --- routes -------------------------------------------------------------------


class WaitingPacer(RecordingPacer):
    """A pacer that tells how long a request would wait for its start."""

    def __init__(self, wait: float) -> None:
        super().__init__()
        self.wait_for = wait

    def expected_wait(self, url: str) -> float:
        return self.wait_for


def test_a_board_is_read_through_every_route(httpx_mock, offset_cap) -> None:
    jobs = [{"id": str(i), "731[]": "6040" if i % 2 else "6041"} for i in range(30)]
    board = CappedBoard(jobs, {"731[]": ["6040", "6041"]}, cap=offset_cap, typed=("731[]",))
    httpx_mock.add_callback(board, is_reusable=True)
    pacers = [RecordingPacer() for _ in range(3)]

    read = AvatureScraper(
        "acme", proxies=["http://a.example", None, "http://c.example"], pacers=pacers,
    ).fetch()

    assert len(read) == 30
    sent = [str(request.url) for request in httpx_mock.get_requests()]
    assert sorted(url for pacer in pacers for url in pacer.urls) == sorted(sent)
    # Free routes take turns.
    counts = [len(pacer.urls) for pacer in pacers]
    assert max(counts) - min(counts) <= 1
    assert all(sum("/JobDetail/" in url for url in pacer.urls) for pacer in pacers)


def test_a_request_goes_through_the_route_that_starts_it_first(httpx_mock) -> None:
    httpx_mock.add_response(url=_url("acme", 0), text=ANCHOR_ONLY_PAGE)
    slow, quick = WaitingPacer(5.0), WaitingPacer(0.5)

    AvatureScraper(
        "acme", proxies=["http://a.example", "http://b.example"], pacers=[slow, quick],
        include_descriptions=False,
    ).fetch()

    assert slow.urls == []
    assert quick.urls == [_url("acme", 0)]


def test_page_refused_partway_is_sent_again_through_another_route(
    httpx_mock, monkeypatch,
) -> None:
    import ats_scrapers.scrapers.avature as av
    monkeypatch.setattr(av, "MAX_RETRIES", 3)
    monkeypatch.setattr(av, "RATE_LIMIT_WAITS", (60.0, 240.0))
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(av.asyncio, "sleep", sleep)
    httpx_mock.add_response(url=_url("acme", 0), text=_rows(range(12)))
    httpx_mock.add_response(url=_url("acme", 12), status_code=406)
    httpx_mock.add_response(url=_url("acme", 12), text=_rows(range(12, 24)))
    httpx_mock.add_response(url=_url("acme", 24), text=_rows(range(24, 30)))
    first, second = WaitingPacer(0.0), WaitingPacer(1.0)

    read = AvatureScraper(
        "acme", proxies=["http://a.example", "http://b.example"], pacers=[first, second],
        include_descriptions=False,
    ).fetch()

    assert _ids(read) == {str(i) for i in range(30)}
    assert waits == []
    # The refused route rests: the pages after go through the other one.
    assert first.urls == [_url("acme", 0), _url("acme", 12)]
    assert second.urls == [_url("acme", 12), _url("acme", 24)]


def test_page_asked_to_wait_long_is_sent_again_through_another_route(
    httpx_mock, monkeypatch,
) -> None:
    import ats_scrapers.scrapers.avature as av
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(av.asyncio, "sleep", sleep)
    httpx_mock.add_response(url=_url("acme", 0), text=_rows(range(12)))
    httpx_mock.add_response(url=_url("acme", 12), status_code=503, headers={"Retry-After": "1800"})
    httpx_mock.add_response(url=_url("acme", 12), text=_rows(range(12, 24)))
    httpx_mock.add_response(url=_url("acme", 24), text=_rows(range(24, 30)))

    class HoldingPacer(WaitingPacer):
        def __init__(self, wait: float) -> None:
            super().__init__(wait)
            self.held: list[tuple[str, float]] = []

        def hold(self, url: str, seconds: float) -> None:
            self.held.append((url, seconds))

    first, second = HoldingPacer(0.0), HoldingPacer(1.0)

    read = AvatureScraper(
        "acme", proxies=["http://a.example", "http://b.example"], pacers=[first, second],
        include_descriptions=False,
    ).fetch()

    assert _ids(read) == {str(i) for i in range(30)}
    assert waits == []
    assert first.urls == [_url("acme", 0), _url("acme", 12)]
    assert second.urls == [_url("acme", 12), _url("acme", 24)]
    # The route that asked rests no longer than the cap.
    assert first.held == [(_url("acme", 12), av.MAX_RETRY_AFTER)]
    assert second.held == []


def test_page_asked_to_wait_long_on_the_only_route_fails_at_once(
    httpx_mock, monkeypatch,
) -> None:
    import ats_scrapers.scrapers.avature as av
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(av.asyncio, "sleep", sleep)
    httpx_mock.add_response(url=_url("acme", 0), text=_rows(range(12)))
    httpx_mock.add_response(url=_url("acme", 12), status_code=503, headers={"Retry-After": "1800"})

    with pytest.raises(ScraperError, match="asked to retry after 1,800s"):
        AvatureScraper("acme", include_descriptions=False).fetch()
    assert all(wait <= av.MAX_RETRY_AFTER for wait in waits)
    assert len(httpx_mock.get_requests(url=_url("acme", 12))) == 1


def test_page_refused_through_every_route_waits_for_the_rate_limit(
    httpx_mock, monkeypatch,
) -> None:
    import ats_scrapers.scrapers.avature as av
    monkeypatch.setattr(av, "MAX_RETRIES", 3)
    monkeypatch.setattr(av, "RATE_LIMIT_WAITS", (60.0, 240.0))
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(av.asyncio, "sleep", sleep)
    httpx_mock.add_response(url=_url("acme", 0), text=_rows(range(12)))
    for _ in range(2):
        httpx_mock.add_response(url=_url("acme", 12), status_code=406)
    httpx_mock.add_response(url=_url("acme", 12), text=_rows(range(12, 20)))

    read = AvatureScraper(
        "acme", proxies=["http://a.example", "http://b.example"], include_descriptions=False,
    ).fetch()

    assert _ids(read) == {str(i) for i in range(20)}
    assert waits == [60.0]


def test_job_pages_are_read_through_every_route(monkeypatch, httpx_mock) -> None:
    import ats_scrapers.scrapers.avature as av
    opened: list[str | None] = []
    real_client = httpx.Client

    def client(*args, **kwargs):
        opened.append(kwargs.get("proxy"))
        return real_client(*args, **kwargs)

    monkeypatch.setattr(av.httpx, "Client", client)
    urls = [f"https://acme.avature.net/careers/JobDetail/Engineer/{i}" for i in range(4)]
    for url in urls:
        httpx_mock.add_response(url=url, text=_block(_field("", f"<p>{LONG}</p>")))
    pacers = [RecordingPacer(), RecordingPacer()]
    scraper = AvatureScraper("acme", proxies=["http://a.example", None], pacers=pacers)
    scraper._reader = "httpx"
    jobs = scraper._parse_page(
        "".join(f'<a href="{url}">Engineer</a>' for url in urls),
        "https://acme.avature.net", "acme",
    )

    assert all(scraper.get_description(job) == LONG.strip() for job in jobs)
    # One kept client a route.
    assert len(opened) == 2 and set(opened) == {"http://a.example", None}
    assert sorted(pacers[0].urls + pacers[1].urls) == sorted(urls)
    assert len(pacers[0].urls) == len(pacers[1].urls) == 2
    scraper.close()


def test_httpcloak_requests_are_spread_over_the_routes(monkeypatch) -> None:
    proxies: list[str | None] = []

    def get(url: str, **kwargs):
        proxies.append(kwargs.get("proxy"))
        return SimpleNamespace(status_code=200, text=ANCHOR_ONLY_PAGE, url=url)

    monkeypatch.setitem(sys.modules, "httpcloak", SimpleNamespace(get=get, post=get))
    scraper = AvatureScraper("acme", proxies=["http://a.example", "http://b.example"])

    for offset in (0, 12):
        scraper._fetch_page_via_httpcloak_sync("https://acme.avature.net", offset)
    scraper._post_json_via_httpcloak_sync("https://acme.avature.net/careers/_api", {})

    assert proxies == ["http://a.example", "http://b.example", "http://a.example"]


def test_each_route_needs_a_pacer() -> None:
    with pytest.raises(ValueError, match="one pacer for each route"):
        AvatureScraper("acme", proxies=["http://a.example", None], pacers=[None])


def test_a_single_proxy_is_the_only_route(httpx_mock) -> None:
    scraper = AvatureScraper("acme", proxy="http://a.example")

    assert scraper.proxy == "http://a.example"
    assert [route.proxy for route in scraper._routes] == ["http://a.example"]
    assert AvatureScraper("acme", proxies=["http://b.example", None]).proxy == "http://b.example"


def test_a_direct_route_leaves_the_environment_proxy_out(monkeypatch, httpx_mock) -> None:
    import ats_scrapers.scrapers.avature as av
    monkeypatch.setenv("HTTPS_PROXY", "http://environment.example:8080")
    trusted: dict[object, bool] = {}
    real_async, real_sync = httpx.AsyncClient, httpx.Client

    def async_client(*args, **kwargs):
        trusted[("listing", kwargs.get("proxy"))] = kwargs.get("trust_env", True)
        return real_async(*args, **kwargs)

    def sync_client(*args, **kwargs):
        trusted[("job", kwargs.get("proxy"))] = kwargs.get("trust_env", True)
        return real_sync(*args, **kwargs)

    monkeypatch.setattr(av.httpx, "AsyncClient", async_client)
    monkeypatch.setattr(av.httpx, "Client", sync_client)
    httpx_mock.add_response(url=_url("acme", 0), text=_rows(range(12)), is_reusable=True)
    httpx_mock.add_response(url=_url("acme", 12), text=EMPTY_LISTING, is_reusable=True)
    httpx_mock.add_response(status_code=404, is_reusable=True)
    scraper = AvatureScraper("acme", proxies=[None, "http://a.example"], include_descriptions=False)

    jobs = scraper.fetch()
    scraper._reader = "httpx"
    for job in jobs[:2]:
        scraper._read_detail_sync(job, scraper._get_page_sync)

    assert trusted == {
        ("listing", None): False, ("listing", "http://a.example"): True,
        ("job", None): False, ("job", "http://a.example"): True,
    }
    # A scraper given no routes keeps the environment's proxy.
    assert AvatureScraper("acme")._routes[0].proxied


def _cloak_answers(monkeypatch, *statuses: int) -> list[str | None]:
    """httpcloak answering ``statuses`` in turn, recording each request's proxy."""
    queue, proxies = list(statuses), []

    def get(url: str, **kwargs):
        proxies.append(kwargs.get("proxy"))
        status = queue.pop(0) if len(queue) > 1 else queue[0]
        return SimpleNamespace(status_code=status, text=ANCHOR_ONLY_PAGE, url=url)

    monkeypatch.setitem(sys.modules, "httpcloak", SimpleNamespace(get=get, post=get))
    return proxies


def test_httpcloak_slice_refused_at_its_start_goes_through_another_route(monkeypatch) -> None:
    proxies = _cloak_answers(monkeypatch, 406, 200)
    scraper = AvatureScraper("acme", proxies=["http://a.example", "http://b.example"])

    scraper._fetch_page_via_httpcloak_sync(
        "https://acme.avature.net", 0, "https://acme.avature.net/careers/SearchJobs/?731=1",
        first=False,
    )

    assert proxies == ["http://a.example", "http://b.example"]


def test_httpcloak_page_refused_through_every_route_waits_for_the_rate_limit(
    monkeypatch,
) -> None:
    import ats_scrapers.scrapers.avature as av
    monkeypatch.setattr(av, "MAX_RETRIES", 3)
    monkeypatch.setattr(av, "RATE_LIMIT_WAITS", (60.0, 240.0))
    waits: list[float] = []
    monkeypatch.setattr(av.time, "sleep", waits.append)
    proxies = _cloak_answers(monkeypatch, 406, 406, 200)
    scraper = AvatureScraper("acme", proxies=["http://a.example", "http://b.example"])

    html_text, _ = scraper._fetch_page_via_httpcloak_sync("https://acme.avature.net", 12)

    assert html_text == ANCHOR_ONLY_PAGE
    assert waits == [60.0]
    assert len(proxies) == 3


def _cloak_board(monkeypatch, board: CappedBoard, refused: str) -> None:
    """httpcloak serving ``board``, and 406 to every search URL holding ``refused``."""

    def get(url: str, params=None, **kwargs):
        request = httpx.Request("GET", url, params=params)
        if refused in str(request.url):
            return SimpleNamespace(status_code=406, text="", url=str(request.url))
        answer = board(request)
        return SimpleNamespace(status_code=answer.status_code, text=answer.text, url=str(request.url))

    monkeypatch.setitem(sys.modules, "httpcloak", SimpleNamespace(get=get, post=get))


def test_httpcloak_page_refused_for_good_partway_fails_the_board(
    httpx_mock, monkeypatch, offset_cap,
) -> None:
    import ats_scrapers.scrapers.avature as av
    monkeypatch.setattr(av.time, "sleep", lambda seconds: None)
    jobs = [{"id": str(i)} for i in range(20)]
    _cloak_board(monkeypatch, CappedBoard(jobs, {}, cap=offset_cap), "jobOffset=12")
    httpx_mock.add_response(url=_url("acme", 0), status_code=406)

    with pytest.raises(ScraperError, match=r"offset=12 could not be loaded after 12 jobs: refused"):
        AvatureScraper("acme", include_descriptions=False).fetch()


def test_httpcloak_slice_refused_at_its_start_fails_the_board(
    httpx_mock, monkeypatch, offset_cap,
) -> None:
    jobs = [{"id": str(i), "732": "A" if i % 2 else "B"} for i in range(40)]
    _cloak_board(monkeypatch, CappedBoard(jobs, {"732": ["A", "B"]}, cap=offset_cap), "732=A")
    httpx_mock.add_response(url=_url("acme", 0), status_code=406)

    # Not read without the slice: refused, so the caller keeps what it had.
    with pytest.raises(ScraperError, match=r"refused the listing \(406\) to httpx and httpcloak"):
        AvatureScraper("acme", include_descriptions=False).fetch()


def test_httpcloak_slice_refused_at_its_start_goes_to_the_cloud_browser(
    httpx_mock, monkeypatch, offset_cap,
) -> None:
    jobs = [{"id": str(i), "732": "A" if i % 2 else "B"} for i in range(40)]
    _cloak_board(monkeypatch, CappedBoard(jobs, {"732": ["A", "B"]}, cap=offset_cap), "732=A")
    httpx_mock.add_response(url=_url("acme", 0), status_code=406)
    browser = FakeBrowser({})

    with pytest.raises(ScraperError, match="the cloud browser failed"):
        AvatureScraper("acme", include_descriptions=False, cloud_browser=browser).fetch()

    assert browser.requested[:1] == [_url("acme", 0)]


def test_a_route_refused_partway_rests_for_every_board_on_its_pacer(httpx_mock) -> None:
    import ats_scrapers.scrapers.avature as av
    from ats_scrapers.fetch import HostPacer

    pacers = [HostPacer(1_000.0, key=lambda _host: "") for _ in range(2)]
    routes = ["http://a.example", "http://b.example"]
    httpx_mock.add_response(url=_url("acme", 0), text=_rows(range(12)))
    httpx_mock.add_response(url=_url("acme", 12), status_code=406)
    httpx_mock.add_response(url=_url("acme", 12), text=_rows(range(12, 20)))

    read = AvatureScraper("acme", proxies=routes, pacers=pacers, include_descriptions=False).fetch()

    assert _ids(read) == {str(i) for i in range(20)}
    other = "https://other.avature.net/careers/SearchJobs/"
    held, free = sorted(pacers, key=lambda pacer: -pacer.expected_wait(other))
    assert held.expected_wait(other) > av.ROUTE_REST_SECONDS - 5
    assert free.expected_wait(other) < 1
    # Another board on the same pacers stays off the refused address.
    board = AvatureScraper("other", proxies=routes, pacers=pacers)
    assert {board._route_for(other).pacer for _ in range(4)} == {free}


class HoldingPacer(RecordingPacer):
    """A pacer that records the holds asked of it."""

    def __init__(self) -> None:
        super().__init__()
        self.holds: list[float] = []

    def expected_wait(self, url: str) -> float:
        return 0.0

    def hold(self, url: str, seconds: float) -> None:
        self.holds.append(seconds)


def test_a_page_refused_through_every_route_rests_each_one(httpx_mock, monkeypatch) -> None:
    import ats_scrapers.scrapers.avature as av
    monkeypatch.setattr(av, "MAX_RETRIES", 3)
    monkeypatch.setattr(av, "RATE_LIMIT_WAITS", (60.0, 240.0))
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(av.asyncio, "sleep", sleep)
    pacers = [HoldingPacer(), HoldingPacer()]
    httpx_mock.add_response(url=_url("acme", 0), text=_rows(range(12)))
    for _ in range(2):
        httpx_mock.add_response(url=_url("acme", 12), status_code=406)
    httpx_mock.add_response(url=_url("acme", 12), text=_rows(range(12, 20)))

    read = AvatureScraper(
        "acme", proxies=["http://a.example", "http://b.example"], pacers=pacers,
        include_descriptions=False,
    ).fetch()

    assert _ids(read) == {str(i) for i in range(20)}
    # The last route refused is held too, for the boards sharing its pacer.
    assert [pacer.holds for pacer in pacers] == [[av.ROUTE_REST_SECONDS]] * 2
    assert waits == [60.0]


def test_an_httpcloak_page_refused_through_every_route_rests_each_one(monkeypatch) -> None:
    import ats_scrapers.scrapers.avature as av
    monkeypatch.setattr(av, "MAX_RETRIES", 3)
    monkeypatch.setattr(av, "RATE_LIMIT_WAITS", (60.0, 240.0))
    waits: list[float] = []
    monkeypatch.setattr(av.time, "sleep", waits.append)
    _cloak_answers(monkeypatch, 406, 406, 200)
    pacers = [HoldingPacer(), HoldingPacer()]
    scraper = AvatureScraper(
        "acme", proxies=["http://a.example", "http://b.example"], pacers=pacers,
    )

    html_text, _ = scraper._fetch_page_via_httpcloak_sync("https://acme.avature.net", 12)

    assert html_text == ANCHOR_ONLY_PAGE
    assert [pacer.holds for pacer in pacers] == [[av.ROUTE_REST_SECONDS]] * 2
    assert waits == [60.0]


def test_a_single_route_refused_is_not_held(httpx_mock, monkeypatch) -> None:
    import ats_scrapers.scrapers.avature as av
    monkeypatch.setattr(av, "MAX_RETRIES", 3)
    monkeypatch.setattr(av, "RATE_LIMIT_WAITS", (60.0, 240.0))
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(av.asyncio, "sleep", sleep)
    pacer = HoldingPacer()
    httpx_mock.add_response(url=_url("acme", 0), text=_rows(range(12)))
    httpx_mock.add_response(url=_url("acme", 12), status_code=406)
    httpx_mock.add_response(url=_url("acme", 12), text=_rows(range(12, 20)))

    read = AvatureScraper("acme", pacer=pacer, include_descriptions=False).fetch()

    assert _ids(read) == {str(i) for i in range(20)}
    assert pacer.holds == []
    assert waits == [60.0]


def test_a_job_page_refused_rests_its_route_for_this_board_only(httpx_mock) -> None:
    from ats_scrapers.fetch import HostPacer

    pacers = [HostPacer(1_000.0, key=lambda _host: "") for _ in range(2)]
    url = "https://acme.avature.net/careers/JobDetail/Engineer/1"
    httpx_mock.add_response(url=url, status_code=406)
    scraper = AvatureScraper("acme", proxies=["http://a.example", None], pacers=pacers)

    assert scraper._get_page_sync(url) is None

    # A job page refused with 406 may be the client refused, not the address.
    assert all(pacer.expected_wait(url) < 1 for pacer in pacers)
    scraper.close()


# --- Retry routes and wait cap ----------------------------------------------


def _sleeps(monkeypatch) -> list[float]:
    import ats_scrapers.scrapers.avature as av
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(av.asyncio, "sleep", sleep)
    return waits


def _routes_taken(monkeypatch) -> list[str | None]:
    """The proxy of the route each request of a scraper goes out through."""
    import ats_scrapers.scrapers.avature as av
    taken: list[str | None] = []
    route_for = av.AvatureScraper._route_for

    def recorded(self, url: str):
        route = route_for(self, url)
        taken.append(route.proxy)
        return route

    monkeypatch.setattr(av.AvatureScraper, "_route_for", recorded)
    return taken


class SlowHoldingPacer(HoldingPacer):
    """A holding pacer whose next start is ``wait`` seconds off."""

    def __init__(self, wait: float) -> None:
        super().__init__()
        self.wait_for = wait

    def expected_wait(self, url: str) -> float:
        return self.wait_for


def test_a_board_with_one_route_takes_its_retry_routes_as_spares() -> None:
    pacer = HoldingPacer()
    scraper = AvatureScraper("acme", proxy="http://a.example", pacer=pacer)
    scraper.retry_routes = ["http://b.example", "", "http://a.example", "http://b.example"]

    assert [(route.proxy, route.direct, route.spare) for route in scraper._routes] == [
        ("http://a.example", False, False),
        ("http://b.example", False, True),
        (None, True, True),
    ]
    assert all(route.pacer is pacer for route in scraper._routes)
    # A board spread over routes of its own takes none.
    spread = AvatureScraper("acme", proxies=["http://a.example", "http://b.example"])
    spread.retry_routes = ["http://c.example"]
    assert [route.proxy for route in spread._routes] == ["http://a.example", "http://b.example"]


def test_a_page_refused_partway_goes_out_through_a_spare_at_once_and_stays_there(
    httpx_mock, monkeypatch,
) -> None:
    import ats_scrapers.scrapers.avature as av
    monkeypatch.setattr(av, "MAX_RETRIES", 3)
    monkeypatch.setattr(av, "RATE_LIMIT_WAITS", (60.0, 240.0))
    waits = _sleeps(monkeypatch)
    taken = _routes_taken(monkeypatch)
    httpx_mock.add_response(url=_url("acme", 0), text=_rows(range(12)))
    httpx_mock.add_response(url=_url("acme", 12), status_code=406)
    httpx_mock.add_response(url=_url("acme", 12), text=_rows(range(12, 24)))
    httpx_mock.add_response(url=_url("acme", 24), text=_rows(range(24, 30)))
    pacer = HoldingPacer()
    scraper = AvatureScraper(
        "acme", proxy="http://a.example", pacer=pacer, include_descriptions=False,
    )
    scraper.retry_routes = ["http://b.example"]

    read = scraper.fetch()

    assert _ids(read) == {str(i) for i in range(30)}
    assert waits == []
    assert taken == ["http://a.example", "http://a.example", "http://b.example", "http://b.example"]
    # The spare is paced by the same pacer: a hold would stop it too.
    assert pacer.holds == []
    assert len(pacer.urls) == 4


@pytest.mark.parametrize("failure", ["503", "network"])
def test_a_page_failed_partway_goes_out_through_another_route_at_once(
    httpx_mock, monkeypatch, failure,
) -> None:
    import ats_scrapers.scrapers.avature as av
    monkeypatch.setattr(av, "MAX_RETRIES", 3)
    waits = _sleeps(monkeypatch)
    httpx_mock.add_response(url=_url("acme", 0), text=_rows(range(12)))
    if failure == "503":
        httpx_mock.add_response(url=_url("acme", 12), status_code=503)
    else:
        httpx_mock.add_exception(httpx.ConnectError("connection refused"), url=_url("acme", 12))
    httpx_mock.add_response(url=_url("acme", 12), text=_rows(range(12, 24)))
    httpx_mock.add_response(url=_url("acme", 24), text=_rows(range(24, 30)))
    first, second = SlowHoldingPacer(0.0), SlowHoldingPacer(1.0)

    read = AvatureScraper(
        "acme", proxies=["http://a.example", "http://b.example"], pacers=[first, second],
        include_descriptions=False,
    ).fetch()

    assert _ids(read) == {str(i) for i in range(30)}
    assert waits == []
    # The route that failed rests: the page after goes through the other one.
    assert first.urls == [_url("acme", 0), _url("acme", 12)]
    assert second.urls == [_url("acme", 12), _url("acme", 24)]
    # No rate limit: the pacers, shared with other boards, are not held.
    assert first.holds == second.holds == []


def test_an_httpcloak_page_refused_goes_out_through_a_spare_at_once(monkeypatch) -> None:
    import ats_scrapers.scrapers.avature as av
    monkeypatch.setattr(av, "MAX_RETRIES", 3)
    waits: list[float] = []
    monkeypatch.setattr(av.time, "sleep", waits.append)
    proxies = _cloak_answers(monkeypatch, 406, 200)
    scraper = AvatureScraper("acme", proxy="http://a.example")
    scraper.retry_routes = ["http://b.example"]

    for offset in (12, 24):
        scraper._fetch_page_via_httpcloak_sync("https://acme.avature.net", offset)

    assert proxies == ["http://a.example", "http://b.example", "http://b.example"]
    assert waits == []


def test_an_httpcloak_page_refused_on_the_only_route_fails_rather_than_wait_past_the_cap(
    monkeypatch,
) -> None:
    import ats_scrapers.scrapers.avature as av
    monkeypatch.setattr(av, "MAX_RETRIES", 3)
    monkeypatch.setattr(av, "RATE_LIMIT_WAITS", (60.0, 240.0))
    waits: list[float] = []
    monkeypatch.setattr(av.time, "sleep", waits.append)
    proxies = _cloak_answers(monkeypatch, 406)
    scraper = AvatureScraper("acme")

    with pytest.raises(av._BlockedTenantError):
        scraper._fetch_page_via_httpcloak_sync("https://acme.avature.net", 12)

    assert waits == [60.0]
    assert len(proxies) == 2


def test_a_browser_page_that_would_wait_past_the_cap_fails_at_once(
    challenged, monkeypatch,
) -> None:
    import ats_scrapers.scrapers.avature as av
    monkeypatch.setattr(av, "BROWSER_RETRY_WAITS", (0.0, 240.0))
    waits = _sleeps(monkeypatch)
    browser = FlakyBrowser(_listing_pages(15), _url("acme", 12), failures=4)

    with pytest.raises(ScraperError, match="offset=12 could not be loaded"):
        AvatureScraper("acme", cloud_browser=browser, include_descriptions=False).fetch()

    assert max(waits, default=0.0) <= av.MAX_RETRY_AFTER
    assert browser.requested.count(_url("acme", 12)) == 2


def test_no_rest_hold_or_browser_wait_outlasts_the_wait_cap() -> None:
    import ats_scrapers.scrapers.avature as av
    pacers = [HoldingPacer(), HoldingPacer()]
    scraper = AvatureScraper(
        "acme", proxies=["http://a.example", "http://b.example"], pacers=pacers,
    )
    route = scraper._routes[0]

    scraper._rest(route, _url("acme", 12))

    cap = av.MAX_RETRY_AFTER
    assert route.rested_until - time.monotonic() <= cap
    assert pacers[0].holds and max(pacers[0].holds) <= cap
    pace = av._BrowserPace()
    pace.rest()
    assert pace.next_turn()[1] <= cap
    assert max(BROWSER_RETRY_WAITS) <= cap


def test_a_direct_retry_route_stays_beside_an_unset_proxy() -> None:
    unset = AvatureScraper("acme")
    unset.retry_routes = [""]
    direct = AvatureScraper("acme", proxies=[None])
    direct.retry_routes = [""]

    assert [route.spare for route in unset._routes] == [False, True]
    assert [route.spare for route in direct._routes] == [False]


@pytest.mark.parametrize(("facts", "location", "country"), [
    ('<div class="article__header__text__subtitle"><span> Mexico · Guanajuato · LEÓN GTO </span></div>',
     "Mexico · Guanajuato · LEÓN GTO", "MX"),
    ('<div class="article__header__text__subtitle"><span>Woodstock, Virginia, United States</span> · '
     '<span>Posted 15-Dec-2026</span></div>', "Woodstock, Virginia, United States", "US"),
    ('<ul class="list article__header__text__subtitle"><li class="list-item-jobCreationDate">25-12-2026</li>'
     '<li class="list-item-jobCountry">Cambodia</li>'
     '<li class="list-item-jobEmployerCompany">Marketing (Cambodia) Co., Ltd.</li></ul>', "Cambodia", "KH"),
    ('<div class="list__item__text__subtitle"><span>00390666,</span> <span>07-Nov-2026,</span> '
     '<span>Mauritius</span></div>', "Mauritius", "MU"),
    ('<div class="list__item__text__subtitle"><span>Country: USA.</span><span>State: Michigan. </span>'
     '<span>City: Grand Rapids. </span></div>', "Grand Rapids, Michigan, USA", "US"),
    ('<div class="list__item__text__subtitle">Air Traffic Management | Slovakia | Bratislava | '
     'Solutions s.r.o.</div>', "Slovakia", "SK"),
    ('<p class="tPad05">Acme | Glasgow, United Kingdom of Great Britain and Northern Ireland | '
     'Ref#: 147986</p>', "Glasgow, United Kingdom of Great Britain and Northern Ireland", "GB"),
    ('<div class="article__header__text__subtitle"><span>Irvine, CA</span></div>', "Irvine, CA", None),
    ('<span class="job-location">Jamaica, New York</span>', "Jamaica, New York", None),
    ('<div class="article__header__text__subtitle"><span>Contrato Fijo</span>'
     '<span class="list-item-town">Palma</span></div>', "Palma", None),
    ('<div class="article__content__field__label">Location:</div>'
     '<div class="article__content__field__value">Zhuhai, Guangdong</div>', "Zhuhai, Guangdong", None),
    ('<img class="icon" src="/icon-location.svg" alt="Office Location:"><p>Seoul Office</p>', "Seoul Office", None),
    ('<div class="article__header__text__subtitle"><span class="list-item-location">Remote</span>'
     '<span>United States</span></div>', "Remote", "US"),
    ('<div class="article__header__text__subtitle"><span>勤務地</span><span>東京都 日本橋</span></div>',
     "東京都 日本橋", None),
    # Facts that name no place, or two.
    ('<div class="article__header__text__subtitle"><span>Building Services</span><span>Experienced</span></div>',
     None, None),
    ('<div class="article__header__text__subtitle"><span>Georgia</span></div>', None, None),
    ('<div class="article__header__text__subtitle"><span>France</span><span>Spain</span></div>', None, None),
    ('<div class="article__header__text__subtitle"><span>Country: France</span><span>Country: Spain</span></div>',
     None, None),
    ('<div class="article__header__text__subtitle"><span class="list-item-jobCountry">France</span>'
     '<span class="list-item-jobCountry">Spain</span></div>', None, None),
])
def test_listing_facts_give_the_place(facts: str, location: str | None, country: str | None) -> None:
    html = (f'<article class="article article--result"><h3><a href="/careers/JobDetail/Analyst/1">Analyst</a></h3>'
            f'{facts}</article>')
    [job] = AvatureScraper("acme")._parse_page(html, "https://acme.avature.net/careers", "Acme")
    assert (job.location, job.country_iso) == (location, country)


def test_listing_table_gives_the_place_under_its_heading() -> None:
    html = """<table><thead><tr><th>Name</th><th>Location(s)</th><th>Attendance</th></tr></thead><tbody><tr>
      <th><a href="/careers/JobDetail/Advisor/2">Senior Advisor</a></th><td>Montreal, Quebec</td><td>Hybrid</td>
    </tr></tbody></table>"""
    [job] = AvatureScraper("acme")._parse_page(html, "https://acme.avature.net/careers", "Acme")
    assert job.location == "Montreal, Quebec"


@pytest.mark.parametrize(("listed", "fields", "location", "country"), [
    (None, {"Country/Region": "United Kingdom", "Province/City": "London"}, "London, United Kingdom", "GB"),
    (None, {"Ciudad": "Villavicencio"}, "Villavicencio", None),
    ("High Point, North Carolina", {"Location": "Acme Health Network"},
     "High Point, North Carolina", None),
    ("Phnom Penh", {"City": "Phnom Penh", "Country": "Cambodia"}, "Phnom Penh, Cambodia", "KH"),
])
def test_job_page_gives_the_place(
    listed: str | None, fields: dict[str, str], location: str, country: str | None,
) -> None:
    job = Job(url="https://acme.avature.net/careers/JobDetail/1", title="Analyst", company="Acme",
              ats_type=ATSType.AVATURE, ats_id="1", location=listed)
    _apply_detail_to_job(job, _Detail(fields, None, {}, None))
    assert (job.location, job.country_iso) == (location, country)


@pytest.mark.parametrize(("listed", "place", "country"), [
    ("Paris, France", "London, United Kingdom", "GB"), ("Paris, France", "Austin, Texas, North Campus", "FR"),
    ("Paris", "Paris, Île-de-France", "FR"), ("Oslo", "Austin, Texas", None),
])
def test_the_country_follows_a_place_taken_from_the_job_page(listed: str, place: str, country: str | None) -> None:
    job = Job(url="https://acme.avature.net/careers/JobDetail/1", title="Analyst", company="Acme",
              ats_type=ATSType.AVATURE, ats_id="1", location=listed, country_iso="FR")
    _apply_detail_to_job(job, _Detail({"Location": place}, None, {}, None))
    assert job.country_iso == country
