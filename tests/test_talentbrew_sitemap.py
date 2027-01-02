"""TalentBrew sites whose robots.txt keeps the search closed: listed from the sitemap."""

from __future__ import annotations

import json
import logging
import re
from itertools import pairwise

import httpx
import pytest

from ats_scrapers.exceptions import ScraperError
from ats_scrapers.scrapers import talentbrew
from ats_scrapers.scrapers.talentbrew import TalentBrewScraper

HOST = "jobs.example.com"
BASE = f"https://{HOST}"
ROBOTS = f"{BASE}/robots.txt"
CLOSED_SEARCH = "User-agent: *\nDisallow:/search-jobs/\n"
SITEMAP = f"{BASE}/sitemap.xml"
US = f"{BASE}/location/united-states-jobs/4594/6252001/2"
TEXAS = f"{BASE}/location/texas-united-states-jobs/4594/6252001-4736286/3"
OHIO = f"{BASE}/location/ohio-united-states-jobs/4594/6252001-5165418/3"
SEARCH = re.compile(r"^https://jobs\.example\.com/search-jobs/")


def _posting_url(job_id: int) -> str:
    return f"{BASE}/job/austin/stylist/4594/{job_id}"


def _sitemap(*locs: str, root: str = "urlset") -> str:
    entries = "".join(f"<url><loc>{loc}</loc><lastmod>2026-12-15T19:46:30Z</lastmod></url>" for loc in locs)
    return f'<?xml version="1.0" encoding="utf-8"?><{root} xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{entries}</{root}>'


def _page(job_id: int, title: str = "Stylist", *, ld: bool = True, place: str = "Austin~Texas~United States") -> str:
    meta = (
        f'<meta name="search-analytics-currentJobId" content="{job_id}">'
        f'<meta name="job-tbcn-job-title" content="{title} &amp; Co">'
        f'<meta name="gtm_tbcn_location" data-content="x" content="{place}">'
    )
    posting = {
        "@type": "JobPosting",
        "title": title,
        "description": "&lt;p&gt;Cut hair.&lt;/p&gt;",
        "datePosted": "2026-12-01",
        "jobLocation": {"address": {"addressLocality": "Austin", "addressRegion": "TX", "addressCountry": "US"}},
    }
    block = f'<script type="application/ld+json">{json.dumps(posting)}</script>' if ld else ""
    return f"<html><head>{meta}{block}</head><body><div class=\"ats-description\">Cut hair.</div></body></html>"


def _location_page(job_ids: list[int], total: int, pages: int = 1) -> str:
    rows = "".join(
        f'<li><a href="/job/austin/stylist/4594/{job_id}" data-job-id="{job_id}"><h2>Row {job_id}</h2>'
        f'<span class="job-location">Austin, TX</span></a></li>'
        for job_id in job_ids
    )
    return (
        f'<html><body><section id="search-results" data-total-job-results="{total}" '
        f'data-total-results="{total}" data-total-pages="{pages}"><ul>{rows}</ul></section></body></html>'
    )


def _serve_pages(httpx_mock, job_ids: list[int], **kwargs) -> None:
    for job_id in job_ids:
        httpx_mock.add_response(url=_posting_url(job_id), text=_page(job_id, f"Stylist {job_id}", **kwargs))


def _fake_clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    from ats_scrapers import fetch as fetch_module

    now = [100.0]

    async def sleep(seconds: float) -> None:
        now[0] += seconds

    monkeypatch.setattr(fetch_module.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(fetch_module.asyncio, "sleep", sleep)
    return now


def test_a_site_closing_its_search_is_listed_from_its_sitemap(httpx_mock) -> None:
    httpx_mock.add_response(url=ROBOTS, text=CLOSED_SEARCH)
    httpx_mock.add_response(
        url=SITEMAP,
        text=_sitemap(
            BASE, _posting_url(900101), f"http://{HOST}/job/dallas/stylist/4594/900102", f"{BASE}/category/stylist-jobs/4594/9188752/1",
            f"{BASE}/business/custom_fields.multicity/whiteland/4594/5", "https://other.example.com/job/a/b/1/103", US,
        ),
    )
    httpx_mock.add_response(url=US, text=_location_page([900101, 900102], 2))
    httpx_mock.add_response(url=_posting_url(900101), text=_page(900101, "Stylist"))
    httpx_mock.add_response(
        url=f"{BASE}/job/dallas/stylist/4594/900102", text=_page(900102, "Manager", ld=False, place="Dallas~Texas~United States"),
    )
    scraper = TalentBrewScraper(HOST, company_name="Example")

    jobs = {job.ats_id: job for job in scraper.fetch()}

    assert set(jobs) == {f"{HOST}:900101", f"{HOST}:900102"}
    first, second = jobs[f"{HOST}:900101"], jobs[f"{HOST}:900102"]
    assert (first.title, first.location, first.country_iso, first.description) == ("Stylist", "Austin, TX, US", "US", "Cut hair.")
    assert first.posted_at is not None
    assert str(second.url) == f"{BASE}/job/dallas/stylist/4594/900102"
    assert (second.title, second.location, second.description) == ("Manager & Co", "Dallas, Texas, United States", "Cut hair.")
    assert first.company == "Example"
    assert httpx_mock.get_requests(url=SEARCH) == []
    # robots.txt, the sitemap, the country page and two postings.
    assert scraper.requests == 5


def test_sitemap_postings_that_are_gone_or_not_postings_are_left_out(httpx_mock) -> None:
    httpx_mock.add_response(url=ROBOTS, text=CLOSED_SEARCH)
    httpx_mock.add_response(url=SITEMAP, text=_sitemap(*(_posting_url(job_id) for job_id in (900101, 900102, 900103))))
    httpx_mock.add_response(url=_posting_url(900101), text=_page(900101))
    httpx_mock.add_response(
        url=_posting_url(900102), status_code=404, text='<meta name="career-site-page-type" content="JobNotFound">',
    )
    httpx_mock.add_response(url=_posting_url(900103), text="<html><head><title>Search jobs</title></head></html>")

    jobs = TalentBrewScraper(HOST).fetch()

    assert [job.ats_id for job in jobs] == [f"{HOST}:900101"]


def test_a_sitemap_cut_short_is_completed_from_the_country_pages(httpx_mock) -> None:
    httpx_mock.add_response(url=ROBOTS, text=CLOSED_SEARCH)
    httpx_mock.add_response(url=SITEMAP, text=_sitemap(_posting_url(900101), _posting_url(900102), US))
    httpx_mock.add_response(url=US, text=_location_page([900101, 900103], 4, pages=2))
    httpx_mock.add_response(url=f"{US}/2", text=_location_page([900104, 900102], 4, pages=2))
    _serve_pages(httpx_mock, [900101, 900102, 900103], ld=False)
    httpx_mock.add_response(url=_posting_url(900104), text="<html>no meta</html>")

    jobs = {job.ats_id: job for job in TalentBrewScraper(HOST).fetch()}

    assert set(jobs) == {f"{HOST}:{job_id}" for job_id in (900101, 900102, 900103)}
    assert jobs[f"{HOST}:900103"].title == "Stylist 900103 & Co"


def test_a_country_page_repeating_postings_of_earlier_pages_is_walked_on(httpx_mock) -> None:
    httpx_mock.add_response(url=ROBOTS, text=CLOSED_SEARCH)
    httpx_mock.add_response(url=SITEMAP, text=_sitemap(_posting_url(900101), US))
    httpx_mock.add_response(url=US, text=_location_page([900101, 900102], 5, pages=3))
    httpx_mock.add_response(url=f"{US}/2", text=_location_page([900102, 900101], 5, pages=3))
    httpx_mock.add_response(url=f"{US}/3", text=_location_page([900103, 900101], 5, pages=3))
    _serve_pages(httpx_mock, [900101, 900102, 900103])

    jobs = TalentBrewScraper(HOST).fetch()

    assert sorted(job.ats_id for job in jobs) == [f"{HOST}:{job_id}" for job_id in (900101, 900102, 900103)]


def test_a_location_page_is_read_from_its_results_beside_the_filter_list(httpx_mock) -> None:
    filters = '<section class="filters"><ul>' + "<li><input value='Austin'></li>" * 50 + "</ul></section>"
    results = _location_page([900101, 900102], 2).replace("<ul>", "<section class='header'></section><ul>", 1)
    httpx_mock.add_response(url=ROBOTS, text=CLOSED_SEARCH)
    httpx_mock.add_response(url=SITEMAP, text=_sitemap(US))
    httpx_mock.add_response(url=US, text=results.replace("<body>", f"<body>{filters}"))
    _serve_pages(httpx_mock, [900101, 900102])

    assert len(TalentBrewScraper(HOST).fetch()) == 2


def test_a_country_past_the_cap_is_read_through_its_regions(httpx_mock, monkeypatch) -> None:
    monkeypatch.setattr(talentbrew, "RESULT_CAP", 2)
    httpx_mock.add_response(url=ROBOTS, text=CLOSED_SEARCH)
    httpx_mock.add_response(url=SITEMAP, text=_sitemap(_posting_url(900101), US, TEXAS, OHIO))
    httpx_mock.add_response(url=US, text=_location_page([900101, 900102], 3, pages=2))
    httpx_mock.add_response(url=TEXAS, text=_location_page([900101, 900102], 2))
    httpx_mock.add_response(url=OHIO, text=_location_page([900103], 1))
    _serve_pages(httpx_mock, [900101, 900102, 900103])

    jobs = TalentBrewScraper(HOST).fetch()

    assert sorted(job.ats_id for job in jobs) == [f"{HOST}:{job_id}" for job_id in (900101, 900102, 900103)]
    assert httpx_mock.get_requests(url=f"{US}/2") == []


def test_location_pages_short_of_their_total_fail_the_read(httpx_mock) -> None:
    httpx_mock.add_response(url=ROBOTS, text=CLOSED_SEARCH)
    httpx_mock.add_response(url=SITEMAP, text=_sitemap(_posting_url(900101), US))
    httpx_mock.add_response(url=US, text=_location_page([900101], 30))

    with pytest.raises(ScraperError, match="sitemap and location pages gave 1 of 30"):
        TalentBrewScraper(HOST).fetch()


def test_postings_newer_than_the_sitemap_are_found_on_the_country_pages(httpx_mock) -> None:
    httpx_mock.add_response(url=ROBOTS, text=CLOSED_SEARCH)
    httpx_mock.add_response(url=SITEMAP, text=_sitemap(_posting_url(900101), _posting_url(900102), US))
    httpx_mock.add_response(url=US, text=_location_page([900101, 900105, 900106], 3))
    httpx_mock.add_response(url=_posting_url(900102), status_code=404)
    _serve_pages(httpx_mock, [900101, 900105, 900106])

    jobs = TalentBrewScraper(HOST).fetch()

    assert sorted(job.ats_id for job in jobs) == [f"{HOST}:{job_id}" for job_id in (900101, 900105, 900106)]


def test_a_complete_sitemap_leaves_the_country_pages_unwalked(httpx_mock) -> None:
    httpx_mock.add_response(url=ROBOTS, text=CLOSED_SEARCH)
    httpx_mock.add_response(url=SITEMAP, text=_sitemap(_posting_url(900101), _posting_url(900102), US))
    httpx_mock.add_response(url=US, text=_location_page([900101], 2, pages=2))
    _serve_pages(httpx_mock, [900101, 900102])

    assert len(TalentBrewScraper(HOST).fetch()) == 2
    assert httpx_mock.get_requests(url=f"{US}/2") == []


def test_pages_that_cannot_be_read_fail_the_read_past_a_small_share(httpx_mock, monkeypatch, caplog) -> None:
    _fake_clock(monkeypatch)
    ids = list(range(900101, 900201))
    httpx_mock.add_response(url=ROBOTS, text=CLOSED_SEARCH, is_reusable=True)
    httpx_mock.add_response(url=SITEMAP, text=_sitemap(*(_posting_url(job_id) for job_id in ids)), is_reusable=True)
    for job_id in ids:
        status = 503 if job_id in (900101, 900102) else 200
        httpx_mock.add_response(url=_posting_url(job_id), status_code=status, text=_page(job_id), is_reusable=True)

    with caplog.at_level(logging.WARNING):
        assert len(TalentBrewScraper(HOST).fetch()) == 98
    assert "left out 2 posting pages" in caplog.text

    httpx_mock.add_response(url=_posting_url(900103), status_code=503, is_reusable=True)
    with pytest.raises(ScraperError, match="could not read 3 of 100"):
        TalentBrewScraper(HOST).fetch()


def test_robots_crawl_delay_spaces_the_sitemap_read(httpx_mock, monkeypatch) -> None:
    now = _fake_clock(monkeypatch)
    starts: list[float] = []

    def answer(text: str):
        def reply(request: httpx.Request) -> httpx.Response:
            starts.append(now[0])
            return httpx.Response(200, text=text)
        return reply

    httpx_mock.add_callback(answer(CLOSED_SEARCH + "Crawl-delay: 3\n"), url=ROBOTS)
    httpx_mock.add_callback(answer(_sitemap(_posting_url(900101), _posting_url(900102))), url=SITEMAP)
    for job_id in (900101, 900102):
        httpx_mock.add_callback(answer(_page(job_id)), url=_posting_url(job_id))

    assert len(TalentBrewScraper(HOST).fetch()) == 2
    assert [later - earlier for earlier, later in pairwise(starts)] == [3.0, 3.0, 3.0]


def test_robots_txt_closing_a_posting_page_leaves_it_unasked(httpx_mock) -> None:
    httpx_mock.add_response(url=ROBOTS, text=CLOSED_SEARCH + "Disallow: /job/austin/stylist/4594/900102\n")
    httpx_mock.add_response(url=SITEMAP, text=_sitemap(_posting_url(900101), _posting_url(900102)))
    httpx_mock.add_response(url=_posting_url(900101), text=_page(900101))

    assert [job.ats_id for job in TalentBrewScraper(HOST).fetch()] == [f"{HOST}:900101"]
    assert httpx_mock.get_requests(url=_posting_url(900102)) == []


def test_robots_txt_closing_the_whole_site_fails_the_read_unasked(httpx_mock) -> None:
    httpx_mock.add_response(url=ROBOTS, text="User-agent: ats-scrapers\nDisallow: /\n")

    with pytest.raises(ScraperError, match=r"robots\.txt keeps https://jobs\.example\.com/sitemap\.xml closed"):
        TalentBrewScraper(HOST).fetch()


def test_the_sitemap_robots_txt_names_and_an_index_are_followed(httpx_mock) -> None:
    named = f"{BASE}/sitemaps/index.xml"
    child = f"{BASE}/sitemaps/jobs.xml"
    httpx_mock.add_response(url=ROBOTS, text=CLOSED_SEARCH + f"Sitemap: {named}\nSitemap: https://cdn.example.net/x.xml\n")
    httpx_mock.add_response(url=named, text=_sitemap(child, root="sitemapindex").replace("<url>", "<sitemap>").replace("</url>", "</sitemap>"))
    httpx_mock.add_response(url=child, text=_sitemap(_posting_url(900101)))
    httpx_mock.add_response(url=_posting_url(900101), text=_page(900101))

    assert [job.ats_id for job in TalentBrewScraper(HOST).fetch()] == [f"{HOST}:900101"]


def test_a_site_without_a_sitemap_fails_the_read(httpx_mock) -> None:
    httpx_mock.add_response(url=ROBOTS, text=CLOSED_SEARCH)
    httpx_mock.add_response(url=SITEMAP, status_code=404)

    with pytest.raises(ScraperError, match="has no sitemap"):
        TalentBrewScraper(HOST).fetch()


def test_descriptions_left_out_on_request_keep_the_page_fields(httpx_mock) -> None:
    httpx_mock.add_response(url=ROBOTS, text=CLOSED_SEARCH)
    httpx_mock.add_response(url=SITEMAP, text=_sitemap(_posting_url(900101)))
    httpx_mock.add_response(url=_posting_url(900101), text=_page(900101))

    (job,) = TalentBrewScraper(HOST, include_descriptions=False).fetch()

    assert (job.title, job.location, job.description) == ("Stylist", "Austin, TX, US", None)


def test_a_site_is_listed_without_reading_its_postings_on_request(httpx_mock) -> None:
    named, closed = (f"{BASE}/job/austin/hair-stylist/4594/{job_id}" for job_id in (900101, 900102))
    httpx_mock.add_response(url=ROBOTS, text=f"{CLOSED_SEARCH}Disallow: {closed.removeprefix(BASE)}\n")
    httpx_mock.add_response(url=SITEMAP, text=_sitemap(named, closed, US))
    httpx_mock.add_response(url=US, text=_location_page([900103], 3))
    scraper = TalentBrewScraper(HOST, include_descriptions=False, read_postings=False)

    jobs = {job.ats_id: job for job in scraper.fetch()}

    assert {ats_id: job.title for ats_id, job in jobs.items()} == {f"{HOST}:900101": "Hair stylist", f"{HOST}:900103": "Stylist"}
    assert scraper.requests == 3

    httpx_mock.add_response(url=named, text=_page(900101, "Hair Stylist II", ld=False))
    listed = jobs[f"{HOST}:900101"]
    read = scraper.get_details(listed)
    assert (read.title, read.location, read.description) == ("Hair Stylist II & Co", "Austin, Texas, United States", "Cut hair.")
    assert (listed.title, listed.location, listed.description) == ("Hair stylist", None, None)


def test_a_listed_title_stands_when_the_page_is_read(httpx_mock) -> None:
    httpx_mock.add_response(url=_posting_url(900103), text=_page(900103, "Another title"))
    row = TalentBrewScraper(HOST)._job(_posting_url(900103), f"{HOST}:900103", "Row 900103")
    assert TalentBrewScraper(HOST).get_details(row).title == "Row 900103"


def test_a_code_in_place_of_the_city_leaves_the_place_to_the_page(httpx_mock) -> None:
    page = _page(900103).replace('"addressLocality": "Austin", "addressRegion": "TX", "addressCountry": "US"', '"addressLocality": "--00001-0"')
    httpx_mock.add_response(url=_posting_url(900103), text=page)
    row = TalentBrewScraper(HOST)._job(_posting_url(900103), f"{HOST}:900103", "Stylist")
    assert TalentBrewScraper(HOST).get_details(row).location == "Austin, Texas, United States"


def test_a_country_page_that_is_gone_is_left_out_of_the_check(httpx_mock) -> None:
    canada = f"{BASE}/location/canada-jobs/4594/6251999/2"
    httpx_mock.add_response(url=ROBOTS, text=CLOSED_SEARCH)
    httpx_mock.add_response(url=SITEMAP, text=_sitemap(_posting_url(900101), canada, US))
    httpx_mock.add_response(url=canada, status_code=404)
    httpx_mock.add_response(url=US, text=_location_page([900101], 1))
    httpx_mock.add_response(url=_posting_url(900101), text=_page(900101))

    assert [job.ats_id for job in TalentBrewScraper(HOST).fetch()] == [f"{HOST}:900101"]
