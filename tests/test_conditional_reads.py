"""Conditional listing reads of Greenhouse, Ashby and Lever."""

from __future__ import annotations

import pytest

from ats_scrapers import NotModifiedError
from ats_scrapers.scrapers import AshbyScraper, GreenhouseScraper, LeverScraper
from ats_scrapers.scrapers._conditional import conditional_headers

GREENHOUSE = "https://boards-api.greenhouse.io/v1/boards/acme/jobs?content=true"
ASHBY = "https://api.ashbyhq.com/posting-api/job-board/acme?includeCompensation=true"
ASHBY_BOARD = "https://jobs.ashbyhq.com/acme"
LEVER = "https://api.lever.co/v0/postings/acme?mode=json"
LEVER_BOARD = "https://jobs.lever.co/acme"
ETAG = 'W/"89b04eb508d24248f831fdedce5166d5"'
LAST_MODIFIED = "Mon, 14 Dec 2026 10:00:00 GMT"

GREENHOUSE_JOB = {
    "id": 1,
    "title": "Engineer",
    "location": {"name": "Remote"},
    "absolute_url": "https://job-boards.greenhouse.io/acme/jobs/1",
    "updated_at": "2026-12-14T08:00:00Z",
}
ASHBY_JOB = {
    "id": "a1",
    "title": "Engineer",
    "location": "Remote",
    "jobUrl": "https://jobs.ashbyhq.com/acme/a1",
    "publishedAt": "2026-12-14T08:00:00Z",
}
LEVER_JOB = {
    "id": "l1",
    "text": "Engineer",
    "hostedUrl": "https://jobs.lever.co/acme/l1",
    "categories": {"location": "Remote"},
    "createdAt": 1765699200000,
}

pytestmark = pytest.mark.httpx_mock(assert_all_requests_were_expected=False)


def test_conditional_headers():
    assert conditional_headers(None) == {}
    assert conditional_headers({"etag": ETAG, "last_modified": LAST_MODIFIED}) == {
        "If-None-Match": ETAG, "If-Modified-Since": LAST_MODIFIED,
    }


@pytest.mark.parametrize("scraper", [GreenhouseScraper, AshbyScraper, LeverScraper])
def test_conditional_reads_are_declared(scraper):
    assert scraper.conditional_reads


def test_greenhouse_unchanged_board_answers_not_modified(httpx_mock):
    httpx_mock.add_response(url=GREENHOUSE, status_code=304, match_headers={"If-None-Match": ETAG})
    scraper = GreenhouseScraper("acme", company_name="Acme", validators={"etag": ETAG})
    with pytest.raises(NotModifiedError):
        scraper.fetch()
    assert len(httpx_mock.get_requests()) == 1


def test_greenhouse_full_read_keeps_the_new_validators(httpx_mock):
    httpx_mock.add_response(url=GREENHOUSE, json={"jobs": [GREENHOUSE_JOB]},
                            headers={"ETag": ETAG, "Last-Modified": LAST_MODIFIED})
    scraper = GreenhouseScraper("acme", company_name="Acme", validators={"etag": 'W/"old"'})
    jobs = scraper.fetch()
    assert [job.ats_id for job in jobs] == ["1"]
    assert scraper.validators == {"etag": ETAG, "last_modified": LAST_MODIFIED}
    assert httpx_mock.get_requests()[0].headers["If-None-Match"] == 'W/"old"'


def test_a_read_without_validators_is_unconditional(httpx_mock):
    httpx_mock.add_response(url=GREENHOUSE, json={"jobs": []})
    scraper = GreenhouseScraper("acme", company_name="Acme")
    assert scraper.fetch() == []
    request = httpx_mock.get_requests()[0]
    assert "If-None-Match" not in request.headers and "If-Modified-Since" not in request.headers
    assert scraper.validators is None


def test_ashby_unchanged_board_skips_its_page_check(httpx_mock):
    httpx_mock.add_response(url=ASHBY, status_code=304, match_headers={"If-None-Match": ETAG})
    scraper = AshbyScraper("acme", validators={"etag": ETAG})
    with pytest.raises(NotModifiedError):
        scraper.fetch()
    assert [str(r.url) for r in httpx_mock.get_requests()] == [ASHBY]


def test_ashby_full_read_keeps_the_new_validators(httpx_mock):
    httpx_mock.add_response(url=ASHBY, json={"jobs": [ASHBY_JOB]}, headers={"ETag": ETAG})
    httpx_mock.add_response(url=ASHBY_BOARD, text="<html></html>")
    scraper = AshbyScraper("acme", validators={"etag": 'W/"old"'})
    scraper.fetch()
    assert scraper.validators == {"etag": ETAG}


def test_lever_unchanged_board_skips_its_page_check(httpx_mock):
    httpx_mock.add_response(url=LEVER, status_code=304, match_headers={"If-None-Match": ETAG})
    scraper = LeverScraper("acme", validators={"etag": ETAG})
    with pytest.raises(NotModifiedError):
        scraper.fetch()
    assert [str(r.url) for r in httpx_mock.get_requests()] == [LEVER]


def test_lever_full_read_keeps_the_new_validators(httpx_mock):
    httpx_mock.add_response(url=LEVER, json=[LEVER_JOB], headers={"ETag": ETAG})
    httpx_mock.add_response(url=LEVER_BOARD, text="<html>Acme jobs</html>")
    scraper = LeverScraper("acme", validators={"etag": 'W/"old"'})
    jobs = scraper.fetch()
    assert [job.ats_id for job in jobs] == ["l1"]
    assert scraper.validators == {"etag": ETAG}
