"""Conditional listing reads of the sources whose listing is one file or a few pages."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any, NamedTuple

import pytest

from ats_scrapers import NotModifiedError
from ats_scrapers.scrapers import (
    BreezyScraper,
    CrelateScraper,
    FactorialScraper,
    GupyScraper,
    HireologyScraper,
    JobScoreScraper,
    PersonioScraper,
    PinpointScraper,
    QuickinScraper,
    SmartRecruitersScraper,
    TeamtailorScraper,
)
from ats_scrapers.scrapers._conditional import content_validators

NEW = {"etag": 'W/"new"', "last_modified": "Fri, 01 Jan 2027 10:00:00 GMT"}
OLD = {"etag": 'W/"old"', "last_modified": "Thu, 31 Dec 2026 10:00:00 GMT"}
HEADERS = {"ETag": NEW["etag"], "Last-Modified": NEW["last_modified"]}
ASKED = {"If-None-Match": OLD["etag"], "If-Modified-Since": OLD["last_modified"]}

pytestmark = pytest.mark.httpx_mock(assert_all_requests_were_expected=False)


def _gupy(*ids: int) -> str:
    props = {"careerPage": {"name": "Acme"}, "jobs": [{"id": i, "title": "Engineer"} for i in ids]}
    return f'<script id="__NEXT_DATA__" type="application/json">{json.dumps({"props": {"pageProps": props}})}</script>'


def _hireology(*ids: int, count: int | None = None, page: int = 1) -> dict[str, Any]:
    return {
        "data": [
            {"id": i, "name": "Engineer", "status": "Open", "organization": {"id": 1, "name": "Acme"},
             "career_site_url": f"https://careers.hireology.com/acme/{i}/description"}
            for i in ids
        ],
        "count": len(ids) if count is None else count, "page": page, "page_size": 1000,
    }


def _rss(*ids: int) -> str:
    items = "".join(
        f"<item><title>Engineer</title><link>https://acme.teamtailor.com/jobs/{i}-engineer</link><guid>{i}</guid></item>"
        for i in ids
    )
    return f'<rss version="2.0"><channel><title>Acme</title>{items}</channel></rss>'


def _crelate() -> str:
    link = "https://jobs.crelate.com/portal/acme/job/4cnqkiagjmnggg65eume93pqmw"
    return (
        '<rss version="2.0"><channel><title>Acme Jobs Feed</title><item>'
        f"<guid>{link}</guid><link>{link}</link><title>Engineer</title></item></channel></rss>"
    )


def _sitemap() -> str:
    return (
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url>'
        "<loc>https://acme.factorial.com/job_posting/engineer-295763</loc></url></urlset>"
    )


def _quickin(page: int = 1, pages: int = 1) -> dict[str, Any]:
    job = {"_id": f"{page:024x}", "publicate": "published", "title": "Engineer",
           "career_url": f"https://jobs.quickin.io/acme/jobs/{page:024x}"}
    return {"docs": [job], "total": pages, "limit": 100, "page": page, "pages": pages}


def _feed(*ids: int) -> str:
    return "<workzag-jobs>" + "".join(f"<position><id>{i}</id></position>" for i in ids) + "</workzag-jobs>"


PERSONIO = "https://acme.jobs.personio.com"
QUICKIN = "https://api.quickin.io/public/a1/jobs?page={}&limit=100"
HIREOLOGY = "https://api.hireology.com/v2/public/careers/acme?page={}&page_size=1000"
SMARTRECRUITERS = "https://api.smartrecruiters.com/v1/companies/acme/postings?limit=100&offset={}"
TEAMTAILOR = "https://acme.teamtailor.com/jobs.rss"


class Source(NamedTuple):
    scraper: type
    url: str
    answer: dict[str, Any]
    others: tuple[tuple[str, dict[str, Any]], ...] = ()


SOURCES = {
    "breezy": Source(BreezyScraper, "https://acme.breezy.hr/json", {"json": [
        {"id": "abc", "name": "Engineer", "url": "https://acme.breezy.hr/p/abc-engineer"}]}),
    "crelate": Source(CrelateScraper, "https://jobs.crelate.com/portal/acme/rss", {"text": _crelate()}),
    "factorial": Source(
        FactorialScraper, "https://acme.factorial.com/sitemap.xml", {"text": _sitemap()},
        (("https://acme.factorial.com/job_posting/engineer-295763", {"text": '<h1>Engineer</h1><div class="styledText"><p>Build.</p></div>'}),)),
    "gupy": Source(GupyScraper, "https://acme.gupy.io/", {"text": _gupy(1)}),
    "hireology": Source(HireologyScraper, HIREOLOGY.format(1), {"json": _hireology(1)}),
    "jobscore": Source(JobScoreScraper, "https://careers.jobscore.com/jobs/acme/feed.json", {"json": {"jobs": [
        {"id": "a1", "title": "Engineer", "detail_url": "https://careers.jobscore.com/careers/acme/jobs/engineer-a1"}]}}),
    "pinpoint": Source(PinpointScraper, "https://acme.pinpointhq.com/postings.json", {"json": {"data": [
        {"id": "p1", "title": "Engineer", "url": "https://acme.pinpointhq.com/en/postings/p1"}]}}),
    "quickin": Source(
        QuickinScraper, QUICKIN.format(1), {"json": _quickin()},
        (("https://api.quickin.io/public/accounts/acme", {"json": {"_id": "a1", "name": "Acme"}}),)),
    "smartrecruiters": Source(
        SmartRecruitersScraper, SMARTRECRUITERS.format(0), {"json": {"content": [{"id": "1", "name": "Engineer"}]}}),
    "teamtailor": Source(TeamtailorScraper, TEAMTAILOR, {"text": _rss(1)}),
}


@pytest.fixture(params=SOURCES)
def source(request) -> Source:
    return SOURCES[request.param]


def _read(source: Source, **kwargs: Any) -> Any:
    return source.scraper("acme", include_descriptions=False, **kwargs)


def _others(httpx_mock, source: Source) -> None:
    for url, answer in source.others:
        httpx_mock.add_response(url=url, **answer, is_optional=True)


def test_an_unchanged_listing_is_not_modified(httpx_mock, source):
    _others(httpx_mock, source)
    httpx_mock.add_response(url=source.url, status_code=304, match_headers=ASKED)
    scraper = _read(source, validators=OLD)
    assert scraper.conditional_reads
    with pytest.raises(NotModifiedError):
        scraper.fetch()
    assert scraper.validators == OLD


@pytest.mark.parametrize("validators", [None, OLD])
def test_a_full_read_keeps_the_new_validators(httpx_mock, source, validators):
    _others(httpx_mock, source)
    httpx_mock.add_response(url=source.url, headers=HEADERS, **source.answer)
    scraper = _read(source, validators=validators)
    assert len(scraper.fetch()) == 1
    assert scraper.validators == NEW
    asked = [r for r in httpx_mock.get_requests() if str(r.url) == source.url]
    assert len(asked) == 1
    assert asked[0].headers.get("If-None-Match") == (validators or {}).get("etag")


def test_a_listing_without_validators_drops_the_old_ones(httpx_mock, source):
    _others(httpx_mock, source)
    httpx_mock.add_response(url=source.url, **source.answer)
    scraper = _read(source, validators=OLD)
    assert len(scraper.fetch()) == 1
    assert scraper.validators is None


def test_a_listing_of_several_pages_keeps_no_validators(httpx_mock):
    account = SOURCES["quickin"].others[0]
    httpx_mock.add_response(url=account[0], **account[1])
    for page in (1, 2):
        httpx_mock.add_response(url=QUICKIN.format(page), json=_quickin(page, 2), headers=HEADERS)
        httpx_mock.add_response(
            url=HIREOLOGY.format(page), json=_hireology(page, count=2, page=page), headers=HEADERS)
    httpx_mock.add_response(url=TEAMTAILOR, text=_rss(*range(1, 101)), headers=HEADERS)
    httpx_mock.add_response(url=f"{TEAMTAILOR}?offset=100", text=_rss(101), headers=HEADERS)
    for offset, ids in ((0, range(100)), (100, (100,))):
        httpx_mock.add_response(url=SMARTRECRUITERS.format(offset), headers=HEADERS, is_reusable=True, json={
            "content": [{"id": str(i), "name": "Engineer"} for i in ids]})
    for name, jobs in (("quickin", 2), ("hireology", 2), ("teamtailor", 101), ("smartrecruiters", 101)):
        scraper = _read(SOURCES[name], validators=OLD)
        assert len(scraper.fetch()) == jobs
        assert scraper.validators is None
    conditional = [str(r.url) for r in httpx_mock.get_requests() if "If-None-Match" in r.headers]
    assert conditional == [QUICKIN.format(1), HIREOLOGY.format(1), TEAMTAILOR, SMARTRECRUITERS.format(0)]


def _personio(httpx_mock, *ids: int, **feed: Any) -> None:
    httpx_mock.add_response(url=f"{PERSONIO}/search.json", json=[{"id": i, "name": "Engineer"} for i in ids])
    httpx_mock.add_response(url=f"{PERSONIO}/xml", **(feed or {"text": _feed(*ids)}), is_optional=True)


@pytest.mark.parametrize("feed", [{}, {"status_code": 404}])
def test_personio_compares_the_listing_itself(httpx_mock, feed):
    read = [PersonioScraper("acme", include_descriptions=False)]
    _personio(httpx_mock, 1, 2, **feed)
    assert len(read[0].fetch()) == 2
    found = read[0].validators
    assert found

    _personio(httpx_mock, 1, 2, **feed)
    again = PersonioScraper("acme", include_descriptions=False, validators=found)
    with pytest.raises(NotModifiedError):
        again.fetch()
    assert again.validators == found
    assert str(httpx_mock.get_requests()[-1].url) == f"{PERSONIO}/search.json"

    _personio(httpx_mock, 1, 3, **feed)
    changed = PersonioScraper("acme", include_descriptions=False, validators=found)
    assert {job.ats_id for job in changed.fetch()} == {"1", "3"}
    assert changed.validators not in (None, found)


def test_content_validators_take_any_json():
    broken = json.loads('{"b": "\\ud83d", "a": "é"}')
    assert content_validators(broken) == content_validators(dict(reversed(broken.items())))
    assert content_validators(broken) != content_validators({**broken, "a": "e"})


def test_an_empty_personio_site_keeps_no_validators(httpx_mock):
    _personio(httpx_mock)
    httpx_mock.add_response(url=f"{PERSONIO}/api/careers/jobs/list/", json=[])
    scraper = PersonioScraper("acme", validators=OLD)
    assert scraper.fetch() == []
    assert scraper.validators is None


def test_a_smartrecruiters_read_since_a_date_is_unconditional(httpx_mock):
    source = SOURCES["smartrecruiters"]
    httpx_mock.add_response(url=source.url, headers=HEADERS, **source.answer)
    scraper = _read(source, validators=OLD, changed_since=datetime(2026, 12, 31, tzinfo=UTC))
    assert len(scraper.fetch()) == 1
    assert scraper.validators is None
    (asked,) = httpx_mock.get_requests()
    assert "If-None-Match" not in asked.headers and "If-Modified-Since" not in asked.headers
