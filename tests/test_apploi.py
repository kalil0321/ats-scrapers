from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock, call

import httpx
import pytest
from pydantic import HttpUrl
from pytest_httpx import HTTPXMock

from ats_scrapers.exceptions import PostingClosedError, ScraperError
from ats_scrapers.fetch import HostPacer, RetryExhaustedError
from ats_scrapers.models import ATSType, Job, JobLocation
from ats_scrapers.scrapers import ApploiScraper, _sitemap_postings
from ats_scrapers.scrapers.base import ScraperRegistry

SITE = "https://apply-jobs.apploi.com"
ROBOTS = f"{SITE}/robots.txt"
INDEX = f"{SITE}/sitemap.xml"
JOBS_A = f"{SITE}/sitemap/1.xml"
JOBS_B = f"{SITE}/sitemap/2.xml"
PAGE_A = f"{SITE}/job/1100479"
PAGE_B = f"{SITE}/job/1868753"
PAGE_C = f"{SITE}/job/2045501"
LASTMOD = "2026-12-19"
PROXY = "http://proxy.example:8080"


@pytest.fixture(autouse=True)
def _robots(request: pytest.FixtureRequest, httpx_mock: HTTPXMock) -> None:
    if "robots" not in request.node.name:
        httpx_mock.add_response(
            url=ROBOTS, text=f"User-agent: *\nDisallow: /internal\nAllow: /\nSitemap: {INDEX}\n",
            is_optional=True, is_reusable=True,
        )


def _index(*sitemaps: str) -> str:
    entries = "".join(f"<sitemap><loc>{url}</loc></sitemap>" for url in sitemaps)
    return f'<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{entries}</sitemapindex>'


def _urlset(*pages: str, lastmod: str = LASTMOD) -> str:
    entries = "".join(f"<url><loc>{url}</loc><lastmod>{lastmod}</lastmod></url>" for url in pages)
    return f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{entries}</urlset>'


def _site(httpx_mock: HTTPXMock, *pages: str, lastmod: str = LASTMOD) -> None:
    httpx_mock.add_response(url=INDEX, text=_index(JOBS_A))
    httpx_mock.add_response(url=JOBS_A, text=_urlset(*pages, lastmod=lastmod))


def _page(*, script: str = "", **fields: object) -> str:
    posting = {
        "@context": "https://schema.org/",
        "@type": "JobPosting",
        "title": "Dining Room Server",
        "hiringOrganization": {"@type": "Organization", "name": "Merrill Gardens"},
        "datePosted": LASTMOD,
        "employmentType": "PART_TIME",
        "description": "<p>Serve meals in the dining room.</p>",
        "jobLocation": {
            "@type": "Place",
            "address": {
                "@type": "PostalAddress", "addressLocality": "San Jose",
                "addressRegion": "California", "addressCountry": "US",
            },
        },
        "baseSalary": {
            "@type": "MonetaryAmount", "currency": "USD", "minValue": 18.45, "maxValue": 22.25,
            "value": {"@type": "QuantitativeValue", "unitText": "HOUR"},
        },
        **fields,
    }
    return (
        f'<html><head><script type="application/ld+json">{json.dumps(posting)}</script></head>'
        f"<body><script>{script}</script></body></html>"
    )


def _listed() -> Job:
    return Job(
        url=HttpUrl(PAGE_A), title="Server", company="Merrill Gardens",
        ats_type=ATSType.APPLOI, ats_id="apply-jobs.apploi.com:1100479",
    )


def test_registry_has_apploi() -> None:
    assert ScraperRegistry.get("apploi") is ApploiScraper


def test_reads_each_posting_once_across_numbered_sitemaps(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(url=INDEX, text=_index(
        JOBS_A, f"{SITE}/sitemap/content.xml", "https://other.example.com/sitemap/1.xml", JOBS_B,
    ))
    httpx_mock.add_response(url=JOBS_A, text=_urlset(f"{PAGE_A}/", f"{SITE}/about"))
    httpx_mock.add_response(url=JOBS_B, text=_urlset(PAGE_A, PAGE_B, lastmod="2026-11-05"))
    httpx_mock.add_response(url=PAGE_A, text=_page(script=(
        'window.dataLayer.push({"teamId":48086,"teamName":"Merrill Gardens  at Willow Glen",'
        '"parentTeamId":47083,"parentTeamName":" Merrill Gardens Corporate Office ","jobId":"1100479"});'
    )))
    httpx_mock.add_response(url=PAGE_B, text=_page(
        title="Caregiver", hiringOrganization={"@type": "Organization"}, datePosted="2026-11-05",
        script='window.dataLayer.push(\n{"teamName":"  Care &amp;  Support ","parentTeamName":null}\n);',
    ))

    first, second = ApploiScraper("ignored").fetch()

    assert first.global_id == "apploi:apply-jobs.apploi.com:1100479"
    assert str(first.url) == PAGE_A
    assert len(httpx_mock.get_requests(url=PAGE_A)) == 1
    assert (first.title, first.company) == ("Dining Room Server", "Merrill Gardens")
    assert (first.location, first.country_iso) == ("San Jose, California, US", "US")
    assert first.locations == [JobLocation(
        label="San Jose, California, US", city="San Jose", region="California", country_iso="US",
    )]
    assert first.posted_at == first.source_updated_at == datetime(2026, 12, 19, tzinfo=UTC)
    assert (first.salary_min, first.salary_max, first.salary_currency, first.salary_period) == (18.45, 22.25, "USD", "HOUR")
    assert first.employment_type == "PART_TIME"
    assert first.description == "Serve meals in the dining room."
    assert first.raw == {
        "team_id": 48086, "team": "Merrill Gardens at Willow Glen", "parent_team": "Merrill Gardens Corporate Office",
    }
    assert (str(second.url), second.title, second.company) == (PAGE_B, "Caregiver", "Care & Support")
    assert second.raw == {"team": "Care & Support"}


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ({"unitText": "HOUR"}, (18, 22, "HOUR")),
        ({"@type": "QuantitativeValue"}, (18, 22, "DAY")),
        ({"minValue": 20, "unitText": "HOUR"}, (20, None, "HOUR")),
        ({"maxValue": 24}, (None, 24, "DAY")),
        ({"value": 21}, (21, 21, "DAY")),
    ],
)
def test_salary_uses_outer_amounts_only_when_value_has_none(
    httpx_mock: HTTPXMock, value: dict[str, object], expected: tuple[int | None, int | None, str],
) -> None:
    salary = {"currency": "USD", "minValue": 18, "maxValue": 22, "unitText": "DAY", "value": value}
    httpx_mock.add_response(url=PAGE_A, text=_page(baseSalary=salary))

    job = ApploiScraper().get_details(_listed())

    assert (job.salary_min, job.salary_max, job.salary_period) == expected


@pytest.mark.parametrize("script", ["", "window.dataLayer.push({bad json});"])
def test_team_data_is_optional(httpx_mock: HTTPXMock, script: str) -> None:
    _site(httpx_mock, PAGE_A)
    httpx_mock.add_response(url=PAGE_A, text=_page(hiringOrganization=None, script=script))

    (job,) = ApploiScraper().fetch()

    assert job.company == "apply-jobs.apploi.com"
    assert job.raw is None


def test_ignores_other_addresses_in_the_sitemap(httpx_mock: HTTPXMock) -> None:
    _site(
        httpx_mock, "http://apply-jobs.apploi.com/job/1", "https://other.example.com/job/2",
        f"{SITE}/job/abc", f"{PAGE_A}/apply", f"{PAGE_A}?x=1", f"{PAGE_A}#apply",
        f"{SITE}:8443/job/3", f"{SITE}/job/4//",
    )

    assert ApploiScraper().fetch() == []


def test_an_index_without_posting_sitemaps_fails(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(url=INDEX, text=_index(f"{SITE}/sitemap/news.xml", "https://other.example.com/sitemap/1.xml"))

    with pytest.raises(ScraperError, match="no posting sitemap"):
        ApploiScraper().fetch()


def test_too_many_sitemaps_fail_before_reading_them(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(url=INDEX, text=_index(*(f"{SITE}/sitemap/{n}.xml" for n in range(1, 52))))

    with pytest.raises(ScraperError, match="51 posting sitemaps"):
        ApploiScraper().fetch()


def test_closed_or_moved_postings_are_left_out(httpx_mock: HTTPXMock) -> None:
    _site(httpx_mock, PAGE_A, PAGE_B)
    httpx_mock.add_response(url=PAGE_A, status_code=404)
    httpx_mock.add_response(url=PAGE_B, status_code=302, headers={"Location": SITE})

    assert ApploiScraper().fetch() == []


def test_known_posting_is_read_again_only_when_lastmod_changes(httpx_mock: HTTPXMock) -> None:
    known: dict[str, Job] = {}
    _site(httpx_mock, PAGE_A)
    httpx_mock.add_response(url=PAGE_A, text=_page())
    (first,) = ApploiScraper(known=known).fetch()

    _site(httpx_mock, f"{PAGE_A}/")
    (again,) = ApploiScraper(known=known, include_descriptions=False).fetch()
    assert again.title == first.title
    assert again.description is None
    assert known[PAGE_A].description == first.description
    assert len(httpx_mock.get_requests(url=PAGE_A)) == 1

    _site(httpx_mock, PAGE_A, lastmod="2026-12-20")
    httpx_mock.add_response(url=PAGE_A, text=_page(title="Lead Server"))
    (changed,) = ApploiScraper(known=known).fetch()
    assert changed.title == "Lead Server"
    assert known[PAGE_A].source_updated_at == datetime(2026, 12, 20, tzinfo=UTC)


def test_robots_closing_the_site_fails_the_read(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(url=ROBOTS, text="User-agent: *\nDisallow: /\n")

    with pytest.raises(ScraperError, match=r"robots\.txt keeps"):
        ApploiScraper().fetch()


def test_more_than_half_the_pages_without_postings_fails_the_read(httpx_mock: HTTPXMock) -> None:
    _site(httpx_mock, PAGE_A, PAGE_B, PAGE_C)
    httpx_mock.add_response(url=PAGE_A, text=_page())
    httpx_mock.add_response(url=PAGE_B, text="<html>Just a moment</html>")
    httpx_mock.add_response(url=PAGE_C, text="<html>Just a moment</html>")

    with pytest.raises(ScraperError, match="2 of 3 posting pages carry no posting"):
        ApploiScraper().fetch()


def test_get_details_and_get_description_read_the_posting(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(url=PAGE_A, text=_page(), is_reusable=True)
    scraper = ApploiScraper()
    job = _listed()

    detail = scraper.get_details(job)

    assert detail.title == "Dining Room Server"
    assert job.description is None
    assert scraper.get_description(job) == detail.description == "Serve meals in the dining room."
    assert job.title == detail.title


def test_get_details_reports_a_gone_posting_closed(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(url=PAGE_A, status_code=410)

    with pytest.raises(PostingClosedError):
        ApploiScraper().get_details(_listed())


def _pacer(wait: float = 0.0) -> Mock:
    pacer = Mock(spec=HostPacer)
    pacer.expected_wait.return_value = wait
    return pacer


def test_only_posting_pages_take_turns_over_routes(httpx_mock: HTTPXMock) -> None:
    first, other = _pacer(), _pacer()
    scraper = ApploiScraper(proxies=[None, PROXY], pacers=[first, other])
    _site(httpx_mock, PAGE_A, PAGE_B, PAGE_C)
    for url in (PAGE_A, PAGE_B, PAGE_C):
        httpx_mock.add_response(url=url, text=_page())
    httpx_mock.add_response(url=PAGE_B, text=_page())

    jobs = scraper.fetch()
    assert [str(job.url) for job in jobs] == [PAGE_A, PAGE_B, PAGE_C]
    scraper.get_details(jobs[1])

    assert first.wait.await_args_list == [call(url) for url in (ROBOTS, INDEX, JOBS_A, PAGE_A, PAGE_C)]
    assert other.wait.await_args_list == [call(PAGE_B)]
    first.wait_sync.assert_called_once_with(PAGE_B)
    assert [str(r.url) for r in httpx_mock.get_requests(proxy_url=f"{PROXY}/")] == [PAGE_B]


def test_routes_sharing_a_pacer_take_turns(httpx_mock: HTTPXMock) -> None:
    pacer = _pacer()
    pacer.expected_wait.side_effect = [1.0, 0.9, 0.8, 0.7]
    _site(httpx_mock, PAGE_A, PAGE_B)
    httpx_mock.add_response(url=PAGE_A, text=_page())
    httpx_mock.add_response(url=PAGE_B, text=_page(), proxy_url=f"{PROXY}/")

    assert len(ApploiScraper(proxies=[None, PROXY], pacer=pacer).fetch()) == 2
    assert pacer.wait.await_args_list == [call(url) for url in (ROBOTS, INDEX, JOBS_A, PAGE_A, PAGE_B)]
    assert len(httpx_mock.get_requests(proxy_url=f"{PROXY}/")) == 1


def test_robots_crawl_delay_is_shared_across_routes_and_retries(
    httpx_mock: HTTPXMock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 100.0

    async def sleep(seconds: float) -> None:
        nonlocal now
        now += seconds

    monkeypatch.setattr(_sitemap_postings.time, "monotonic", lambda: now)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    httpx_mock.add_response(url=ROBOTS, text="User-agent: *\nCrawl-delay: 5\n")
    _site(httpx_mock, PAGE_A, PAGE_B)
    httpx_mock.add_response(url=PAGE_A, status_code=429)
    for url in (PAGE_A, PAGE_B):
        httpx_mock.add_response(url=url, text=_page(), proxy_url=f"{PROXY}/")

    assert len(ApploiScraper(proxies=[None, PROXY]).fetch()) == 2
    assert now == 125.0


def test_faster_route_takes_pages_up_to_its_limit(httpx_mock: HTTPXMock) -> None:
    first, faster = _pacer(5), _pacer()
    _site(httpx_mock, PAGE_A, PAGE_B, PAGE_C)

    async def answer(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0)
        return httpx.Response(200, text=_page())

    for url in (PAGE_A, PAGE_B, PAGE_C):
        httpx_mock.add_callback(answer, url=url)

    assert len(ApploiScraper(proxies=[None, PROXY], pacers=[first, faster]).fetch()) == 3

    assert faster.wait.await_args_list == [call(PAGE_A), call(PAGE_B)]
    first.wait.assert_awaited_with(PAGE_C)


def test_page_waiting_for_a_pacer_skips_a_route_refused_meanwhile(httpx_mock: HTTPXMock) -> None:
    first, other = _pacer(), _pacer(5)
    _site(httpx_mock, PAGE_A, PAGE_B)

    async def refuse(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0)
        return httpx.Response(429)

    async def wait(url: str) -> None:
        if url == PAGE_B:
            await asyncio.sleep(0)

    first.wait.side_effect = wait
    httpx_mock.add_callback(refuse, url=PAGE_A)
    for url in (PAGE_A, PAGE_B):
        httpx_mock.add_response(url=url, text=_page(), proxy_url=f"{PROXY}/")

    assert len(ApploiScraper(proxies=[None, PROXY], pacers=[first, other]).fetch()) == 2
    first.wait.assert_awaited_with(PAGE_B)
    other.wait.assert_awaited_with(PAGE_B)


@pytest.mark.parametrize("status", [429, 503, None])
def test_failed_route_rests_and_another_retries_at_once(
    httpx_mock: HTTPXMock, monkeypatch: pytest.MonkeyPatch, status: int | None,
) -> None:
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)
    first, other = _pacer(), _pacer()
    _site(httpx_mock, PAGE_A, PAGE_B)
    if status is None:
        httpx_mock.add_exception(httpx.ReadTimeout("timed out"), url=PAGE_A)
    else:
        httpx_mock.add_response(url=PAGE_A, status_code=status, headers={"Retry-After": "30"})
    for url in (PAGE_A, PAGE_B):
        httpx_mock.add_response(url=url, text=_page(), proxy_url=f"{PROXY}/")

    assert len(ApploiScraper(proxies=[None, PROXY], pacers=[first, other]).fetch()) == 2

    assert other.wait.await_args_list == [call(PAGE_A), call(PAGE_B)]
    for pacer in (first, other):
        pacer.hold.assert_not_called()
        pacer.slow.assert_not_called()
    sleep.assert_not_awaited()


def test_every_route_refused_bounds_the_tries(httpx_mock: HTTPXMock) -> None:
    first, other = _pacer(), _pacer()
    _site(httpx_mock, PAGE_A)
    httpx_mock.add_response(url=PAGE_A, status_code=429, is_reusable=True)
    attempts = _sitemap_postings.PACED_ATTEMPTS + 2

    with pytest.raises(RetryExhaustedError, match=f"429 after {attempts} attempts"):
        ApploiScraper(proxies=[None, PROXY], pacers=[first, other]).fetch()

    assert len(httpx_mock.get_requests(url=PAGE_A)) == attempts
    assert first.hold.call_count + other.hold.call_count == attempts - 1
    assert first.slow.call_count + other.slow.call_count == attempts - 1


def test_pacers_need_one_entry_per_route() -> None:
    with pytest.raises(ValueError, match="one pacer for each route"):
        ApploiScraper(proxies=[None, PROXY], pacers=[None])
