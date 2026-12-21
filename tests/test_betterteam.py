from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from pydantic import HttpUrl
from pytest_httpx import HTTPXMock

from ats_scrapers.exceptions import PostingClosedError, ScraperError
from ats_scrapers.models import ATSType, Job, JobLocation
from ats_scrapers.scrapers import BetterteamScraper
from ats_scrapers.scrapers.base import ScraperRegistry

SITE = "https://app.betterteam.com"
ROBOTS = f"{SITE}/robots.txt"
SITEMAP = f"{SITE}/feed-static/sitemap.22ee0382-a989-462d-aa95-9f34df44ee3e.xml"
BOARD_A = "https://zipstaff.betterteam.com"
BOARD_B = "https://north-1.betterteam.com"
PAGE_A = f"{BOARD_A}/net-developer"
PAGE_B = f"{BOARD_B}/armed-security-o%EF%AC%83cer-ccw-required"
LASTMOD = "2026-12-20T03:10:15Z"


@pytest.fixture(autouse=True)
def _httpx(monkeypatch: pytest.MonkeyPatch, httpx_mock: HTTPXMock) -> None:
    monkeypatch.setattr(BetterteamScraper, "fetch_engine", "httpx")
    for board in (BOARD_A, BOARD_B):
        httpx_mock.add_response(
            url=f"{board}/robots.txt", text=f"User-agent: *\nDisallow: /private\nSitemap: {SITEMAP}\n",
            is_optional=True, is_reusable=True,
        )


def _urlset(*urls: str, lastmod: str = LASTMOD) -> str:
    entries = "".join(f"<url><loc>{url}</loc><lastmod>{lastmod}</lastmod></url>" for url in urls)
    return f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{entries}</urlset>'


def _index(*urls: str) -> str:
    entries = "".join(f"<sitemap><loc>{url}</loc></sitemap>" for url in urls)
    return f"<sitemapindex>{entries}</sitemapindex>"


def _site(httpx_mock: HTTPXMock, *pages: str) -> None:
    httpx_mock.add_response(url=ROBOTS, text=f"User-agent: *\nAllow: /\nSitemap: {SITEMAP}\n")
    httpx_mock.add_response(url=SITEMAP, text=_urlset(*pages))


def _page(**fields: object) -> str:
    posting = {
        "@context": "https://schema.org/",
        "@type": "JobPosting",
        "title": ".Net Developer",
        "description": "<div><strong>Title:</strong> .Net Developer</div>",
        "identifier": {"@type": "PropertyValue", "name": "ZipStaff Inc.", "value": "net-developer"},
        "datePosted": "2026-12-20T02:11:57.505593Z",
        "employmentType": "CONTRACTOR",
        "hiringOrganization": {"@type": "Organization", "name": "ZipStaff Inc.", "sameAs": "https://zipstaff.com/"},
        "jobLocation": {
            "@type": "Place",
            "address": {"addressLocality": "Cary", "addressRegion": "North Carolina", "addressCountry": "US"},
        },
        "baseSalary": {
            "@type": "MonetaryAmount", "currency": "USD",
            "value": {"@type": "QuantitativeValue", "unitText": "HOUR", "minValue": 30, "maxValue": 32},
        },
        "jobLocationType": "TELECOMMUTE",
        "applicantLocationRequirements": {"@type": "Country", "name": "US"},
        **fields,
    }
    return f'<html><head><script type="application/ld+json">{json.dumps(posting)}</script></head></html>'


def test_registry_has_betterteam() -> None:
    assert ScraperRegistry.get(ATSType.BETTERTEAM) is BetterteamScraper


def test_reads_every_board_from_the_sitemap_named_in_robots_txt(httpx_mock: HTTPXMock) -> None:
    _site(httpx_mock, PAGE_A, PAGE_B)
    httpx_mock.add_response(url=PAGE_A, text=_page())
    employer = {"name": "North Security", "sameAs": BOARD_B, "url": "https://northsecurity.com/"}
    httpx_mock.add_response(url=PAGE_B, text=_page(title="Security Officer", hiringOrganization=employer))

    first, second = BetterteamScraper("ignored").fetch()

    assert [str(r.url) for r in httpx_mock.get_requests()][:2] == [ROBOTS, SITEMAP]
    assert (str(first.url), first.ats_id) == (PAGE_A, "zipstaff.betterteam.com:net-developer")
    assert first.requisition_id is None
    assert (first.title, first.company) == (".Net Developer", "ZipStaff Inc.")
    assert str(first.company_website) == "https://zipstaff.com/"
    assert first.description == "Title: .Net Developer"
    assert first.posted_at == datetime(2026, 12, 20, 2, 11, 57, 505593, tzinfo=UTC)
    assert first.source_updated_at == datetime(2026, 12, 20, 3, 10, 15, tzinfo=UTC)
    assert (first.employment_type, first.is_remote, first.country_iso) == ("CONTRACT", True, "US")
    assert first.locations == [
        JobLocation(label="Cary, North Carolina, US", city="Cary", region="North Carolina", country_iso="US"),
    ]
    assert (first.salary_min, first.salary_max, first.salary_currency, first.salary_period) == (30, 32, "USD", "HOUR")
    assert (second.title, second.company) == ("Security Officer", "North Security")
    assert str(second.company_website) == "https://northsecurity.com/"
    assert str(second.url) == PAGE_B
    assert second.ats_id == "north-1.betterteam.com:armed-security-oﬃcer-ccw-required"


def test_robots_txt_without_a_feed_sitemap_fails_the_read(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(
        url=ROBOTS, text=f"Sitemap: {SITE}/sitemap.xml\nSitemap: {BOARD_A}/feed-static/jobs.xml\n",
    )

    with pytest.raises(ScraperError, match=r"robots\.txt"):
        BetterteamScraper().fetch()


def test_reads_each_feed_and_only_children_on_the_app_host_once(httpx_mock: HTTPXMock) -> None:
    child, other = f"{SITE}/jobs.xml", f"{SITE}/feed-static/other.xml"
    httpx_mock.add_response(url=ROBOTS, text=f"Sitemap: {SITEMAP}\nSitemap: {other}\n")
    httpx_mock.add_response(url=SITEMAP, text=_index(child, f"{BOARD_A}/jobs.xml"))
    httpx_mock.add_response(url=child, text=_urlset(PAGE_A))
    httpx_mock.add_response(url=other, text=_urlset(PAGE_A, f"{BOARD_B}/net-developer", lastmod="2026-12-19"))
    httpx_mock.add_response(url=PAGE_A, text=_page())
    httpx_mock.add_response(url=f"{BOARD_B}/net-developer", text=_page())

    first, second = BetterteamScraper().fetch()

    assert first.ats_id != second.ats_id
    assert first.source_updated_at == datetime(2026, 12, 20, 3, 10, 15, tzinfo=UTC)


def test_an_index_naming_too_many_sitemaps_fails_the_read(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(url=ROBOTS, text=f"Sitemap: {SITEMAP}\n")
    httpx_mock.add_response(url=SITEMAP, text=_index(*(f"{SITE}/{n}.xml" for n in range(51))))

    with pytest.raises(ScraperError, match="51 sitemaps"):
        BetterteamScraper().fetch()


def test_only_posting_pages_are_read(httpx_mock: HTTPXMock) -> None:
    _site(
        httpx_mock, f"{SITE}/posting", "https://www.betterteam.com/news", "https://a.b.betterteam.com/x",
        "https://-bad.betterteam.com/x", "https://other.com/x", "http://zipstaff.betterteam.com/x",
        f"{BOARD_A}:8443/x", f"{BOARD_A}/", f"{BOARD_A}/x/y", f"{BOARD_A}/x/apply", f"{BOARD_A}/apply",
        f"{BOARD_A}/resumes", f"{BOARD_A}/cdn-cgi", f"{BOARD_A}/x?q=1", f"{BOARD_A}/x#top",
        f"{BOARD_A}:443/net-developer", f"{BOARD_A}/.net-developer", f"{BOARD_A}/%2Enet-developer",
    )
    httpx_mock.add_response(url=PAGE_A, text=_page())

    assert [str(job.url) for job in BetterteamScraper().fetch()] == [PAGE_A]


def test_a_posting_is_left_out_after_its_last_day(httpx_mock: HTTPXMock) -> None:
    _site(httpx_mock, PAGE_A, PAGE_B)
    httpx_mock.add_response(url=PAGE_A, text=_page(validThrough="2020-01-31"))
    httpx_mock.add_response(url=PAGE_B, text=_page(validThrough=datetime.now(UTC).date().isoformat()))
    known: dict[str, Job] = {}

    (job,) = BetterteamScraper(known=known).fetch()

    assert str(job.url) == PAGE_B
    assert known[PAGE_A].raw == {"left_out": "is past its last day"}


def test_unchanged_pages_are_not_requested_again_even_when_they_expire(httpx_mock: HTTPXMock) -> None:
    known: dict[str, Job] = {}
    _site(httpx_mock, PAGE_A, PAGE_B)
    httpx_mock.add_response(url=PAGE_A, text=_page())
    httpx_mock.add_response(url=PAGE_B, text=_page())
    BetterteamScraper(known=known).fetch()
    known[PAGE_B].application_deadline = datetime(2020, 1, 31, tzinfo=UTC)
    _site(httpx_mock, PAGE_A, PAGE_B)

    (again,) = BetterteamScraper(known=known).fetch()

    assert str(again.url) == PAGE_A
    assert len(httpx_mock.get_requests(url=PAGE_A)) == len(httpx_mock.get_requests(url=PAGE_B)) == 1


def test_a_bot_wall_on_most_pages_fails_the_read(httpx_mock: HTTPXMock) -> None:
    _site(httpx_mock, PAGE_A, PAGE_B, f"{BOARD_A}/analyst")
    httpx_mock.add_response(url=PAGE_A, text=_page())
    for url in (PAGE_B, f"{BOARD_A}/analyst"):
        httpx_mock.add_response(url=url, text="<html>Quick security check</html>")

    with pytest.raises(ScraperError, match="2 of 3 posting pages carry no posting"):
        BetterteamScraper().fetch()


def test_a_board_whose_robots_txt_keeps_a_posting_closed_fails_the_read(httpx_mock: HTTPXMock) -> None:
    _site(httpx_mock, f"{BOARD_A}/private")

    with pytest.raises(ScraperError, match=r"robots\.txt keeps"):
        BetterteamScraper().fetch()


def _listed() -> Job:
    return Job(
        url=HttpUrl(PAGE_A), title="Developer", company="ZipStaff", ats_type=ATSType.BETTERTEAM,
        ats_id="zipstaff.betterteam.com:net-developer",
    )


def test_get_details_reads_one_posting(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(url=PAGE_A, text=_page())
    job = _listed()

    detail = BetterteamScraper().get_details(job)

    assert (detail.title, detail.company, detail.description) == (".Net Developer", "ZipStaff Inc.", "Title: .Net Developer")
    assert detail.requisition_id is job.description is None


def test_get_details_reports_a_gone_posting_closed(httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(url=PAGE_A, status_code=404)

    with pytest.raises(PostingClosedError):
        BetterteamScraper().get_details(_listed())


def test_get_description_sends_both_requests_through_httpcloak(monkeypatch: pytest.MonkeyPatch) -> None:
    request = Mock(side_effect=[httpx.Response(200, text="User-agent: *\nAllow: /"), httpx.Response(200, text=_page())])
    monkeypatch.setitem(sys.modules, "httpcloak", SimpleNamespace(request=request))
    monkeypatch.setattr(BetterteamScraper, "fetch_engine", "cloak")

    assert BetterteamScraper().get_description(_listed()) == "Title: .Net Developer"
    assert [call.args for call in request.call_args_list] == [("GET", f"{BOARD_A}/robots.txt"), ("GET", PAGE_A)]
    for call in request.call_args_list:
        assert call.kwargs["allow_redirects"] is False
        assert call.kwargs["retry"] == 0


def test_a_local_address_is_bound_on_the_httpcloak_session(monkeypatch: pytest.MonkeyPatch) -> None:
    session = Mock()
    session.return_value.request.return_value = httpx.Response(200, text=_page())
    monkeypatch.setitem(sys.modules, "httpcloak", SimpleNamespace(Session=session))
    monkeypatch.setattr(BetterteamScraper, "fetch_engine", "cloak")

    assert BetterteamScraper(proxy="local:192.0.2.10")._get_sync(PAGE_A).status_code == 200
    session.assert_called_once_with(local_address="192.0.2.10", allow_redirects=False, retry=0)
    session.return_value.close.assert_called_once_with()


def test_a_supplied_transport_carries_detail_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(BetterteamScraper, "fetch_engine", "cloak")
    scraper = BetterteamScraper()
    scraper.transport = httpx.MockTransport(lambda request: httpx.Response(200, text=_page()))

    assert scraper._get_sync(PAGE_A).text == _page()
