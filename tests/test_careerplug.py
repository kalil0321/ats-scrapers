from __future__ import annotations

import asyncio
import json
import re
from datetime import UTC, datetime

import httpx
import pytest

from ats_scrapers.exceptions import CompanyNotFoundError, ScraperError
from ats_scrapers.models import ATSType
from ats_scrapers.resolve import resolve_careers_url
from ats_scrapers.scrapers import CareerPlugScraper, careerplug
from ats_scrapers.scrapers.base import ScraperRegistry

LIST_URL = "https://acme.careerplug.com/jobs"


def _row(job_id: int, title: str, place: str, posted: str | None = None) -> str:
    date = (
        "<div class=\"job-post-date col-md-2\"><div>"
        "<span class='job-row-title hidden-md hidden-lg'>Post Date:</span>"
        f" {posted} </div></div>"
        if posted
        else ""
    )
    return (
        f'<div><a aria-label="{title}" href="/jobs/{job_id}"><div class="row">'
        f'<div class="job-title col-sm-7"><span class="name">{title}</span></div>'
        '<div class="job-location col-md-3"><div>'
        "<span class='job-row-title hidden-md hidden-lg'>Location:</span>"
        f" {place} </div></div>{date}</div></a></div>"
    )


def _page(
    rows: list[str], *, title: str = "Acme", pager: str = "", embedded: list[dict] | None = None,
) -> str:
    data = ""
    if embedded is not None:
        block = {
            "@context": "https://schema.org",
            "@type": "ItemList",
            "itemListElement": [
                {"@type": "ListItem", "position": index + 1, "item": item}
                for index, item in enumerate(embedded)
            ],
        }
        data = f'<script type="application/ld+json">{json.dumps(block)}</script>'
    table = f'<div id="job_table">{"".join(rows)}</div>' if rows else "<p>Nothing open.</p>"
    return (
        f"<html><head><title>{title}</title>{data}</head><body>"
        f'<div id="job_filters"><form></form></div>{table}{pager}</body></html>'
    )


def _posting(job_id: int, **fields: object) -> dict[str, object]:
    return {
        "@type": "JobPosting",
        "title": "Store Manager",
        "description": "Lead the store.\nHire the team.",
        "datePosted": "2026-11-12T21:40:58+00:00",
        "employmentType": "FULL_TIME",
        "identifier": {"@type": "PropertyValue", "name": "CareerPlug Job ID", "value": str(job_id)},
        "hiringOrganization": {"@type": "Organization", "name": "Acme of Del Mar"},
        "industry": "Retail",
        "jobLocation": {
            "@type": "Place",
            "address": {
                "@type": "PostalAddress",
                "addressLocality": "Del Mar",
                "addressRegion": "CA",
                "postalCode": "92014",
                "addressCountry": "US",
            },
        },
        "baseSalary": {
            "@type": "MonetaryAmount",
            "currency": "USD",
            "value": {
                "@type": "QuantitativeValue",
                "unitText": "HOUR",
                "minValue": "30.00",
                "maxValue": "35.00",
            },
        },
        **fields,
    }


PAGER = (
    '<div class="pagination"><em class="current">1</em> '
    '<a rel="next" href="/jobs?page=2">2</a> '
    '<a class="next_page" rel="next" href="/jobs?page=2">next</a></div>'
)
LAST_PAGER = (
    '<div class="pagination"><a href="/jobs?page=1">1</a> <em class="current">2</em> '
    '<span class="next_page disabled">next</span></div>'
)


def test_registry_and_address_resolve_careerplug() -> None:
    assert ScraperRegistry.get(ATSType.CAREERPLUG) is CareerPlugScraper
    assert resolve_careers_url("https://app.careerplug.com/jobs/7") is None


def test_reads_an_employer_site_from_its_list(httpx_mock) -> None:
    httpx_mock.add_response(
        url=LIST_URL,
        text=_page([_row(7, "Store Manager", "CA-Del Mar-92014")], embedded=[_posting(7)]),
    )

    job = CareerPlugScraper("acme").fetch()[0]

    assert job.global_id == "careerplug:7"
    assert str(job.url) == "https://acme.careerplug.com/jobs/7"
    assert str(job.apply_url) == str(job.url)
    assert job.title == "Store Manager"
    assert job.company == "Acme of Del Mar"
    assert job.location == "Del Mar, CA"
    assert job.country_iso == "US"
    assert job.employment_type == "FULL_TIME"
    assert job.description == "Lead the store.\nHire the team."
    assert job.posted_at == datetime(2026, 11, 12, 21, 40, 58, tzinfo=UTC)
    assert (job.salary_currency, job.salary_period) == ("USD", "HOUR")
    assert (job.salary_min, job.salary_max) == (30.0, 35.0)
    assert job.salary_summary == "30 - 35 per hour"
    assert job.raw == {"industry": "Retail", "postal_code": "92014"}


def test_reads_a_site_that_lists_many_locations(httpx_mock) -> None:
    httpx_mock.add_response(
        url=LIST_URL,
        text=_page(
            [
                _row(11, "Stylist", "NC-Winston-Salem-27101", "11-18-26"),
                _row(12, "Coach", "ON-Ottawa-K1A 0B1", "11-17-26"),
                _row(13, "Driver", "Anywhere"),
            ],
            title="Acme &amp; Sons Careers",
        ),
    )

    stylist, coach, driver = CareerPlugScraper("acme", include_descriptions=False).fetch()

    assert stylist.company == "Acme & Sons"
    assert stylist.location == "Winston-Salem, NC"
    assert stylist.country_iso == "US"
    assert stylist.raw == {"postal_code": "27101"}
    assert stylist.posted_at == datetime(2026, 11, 18, tzinfo=UTC)
    assert stylist.description is None
    assert (coach.location, coach.country_iso) == ("Ottawa, ON", "CA")
    assert coach.raw == {"postal_code": "K1A 0B1"}
    assert (driver.location, driver.country_iso, driver.posted_at) == ("Anywhere", None, None)


def test_turns_every_page_and_keeps_a_job_once(httpx_mock) -> None:
    httpx_mock.add_response(
        url=LIST_URL,
        text=_page([_row(1, "Cook", "TX-Austin-78701"), _row(2, "Host", "TX-Austin-78701")], pager=PAGER),
    )
    httpx_mock.add_response(
        url=f"{LIST_URL}?page=2",
        text=_page(
            [_row(2, "Host", "TX-Austin-78701"), _row(3, "Baker", "TX-Austin-78701")],
            pager=LAST_PAGER,
        ),
    )

    jobs = CareerPlugScraper("acme", include_descriptions=False).fetch()

    assert [job.ats_id for job in jobs] == ["1", "2", "3"]


def test_keeps_turning_when_the_pager_names_no_last_page(httpx_mock) -> None:
    only_next = '<div class="pagination"><a class="next_page" href="/jobs?later=1">next</a></div>'
    httpx_mock.add_response(
        url=LIST_URL, text=_page([_row(1, "Cook", "TX-Austin-78701")], pager=only_next),
    )
    httpx_mock.add_response(
        url=f"{LIST_URL}?page=2", text=_page([_row(2, "Host", "TX-Austin-78701")]),
    )

    jobs = CareerPlugScraper("acme", include_descriptions=False).fetch()

    assert [job.ats_id for job in jobs] == ["1", "2"]


def test_a_list_longer_than_the_page_limit_is_an_error(httpx_mock, monkeypatch) -> None:
    monkeypatch.setattr(careerplug, "MAX_PAGES", 1)
    httpx_mock.add_response(
        url=LIST_URL, text=_page([_row(1, "Cook", "TX-Austin-78701")], pager=PAGER),
    )

    with pytest.raises(ScraperError, match="more than 1 pages"):
        CareerPlugScraper("acme", include_descriptions=False).fetch()


def test_a_list_still_turning_at_the_page_limit_is_an_error(httpx_mock, monkeypatch) -> None:
    monkeypatch.setattr(careerplug, "MAX_PAGES", 2)
    only_next = '<div class="pagination"><a class="next_page" href="/jobs?later=1">next</a></div>'
    for url, job_id in ((LIST_URL, 1), (f"{LIST_URL}?page=2", 2)):
        httpx_mock.add_response(
            url=url, text=_page([_row(job_id, "Cook", "TX-Austin-78701")], pager=only_next),
        )

    with pytest.raises(ScraperError, match="more than 2 pages"):
        CareerPlugScraper("acme", include_descriptions=False).fetch()


def test_reads_a_missing_description_from_the_posting_page(httpx_mock) -> None:
    httpx_mock.add_response(
        url=LIST_URL,
        text=_page(
            [_row(7, "Store Manager", "CA-Del Mar-92014"), _row(8, "Cashier", "BC-Surrey-V3T 1V8")],
            title="Acme Careers",
            embedded=[_posting(7)],
        ),
    )
    httpx_mock.add_response(
        url="https://acme.careerplug.com/jobs/8",
        status_code=302,
        headers={"location": "https://acme.careerplug.com/jobs/8/apps/new"},
    )
    escaped = "&lt;p&gt;Greet guests.&lt;/p&gt;&lt;ul&gt;&lt;li&gt;Run the till&lt;/li&gt;&lt;/ul&gt;"
    detail = _posting(
        8,
        description=escaped,
        employmentType="PART_TIME",
        hiringOrganization={"@type": "Organization", "name": "Acme Surrey"},
        jobLocation={"@type": "Place", "address": {"addressCountry": "CA", "postalCode": "V3T 1V8"}},
        baseSalary={"currency": "CAD", "value": {"unitText": "HOUR", "value": "18.50"}},
    )
    httpx_mock.add_response(
        url="https://acme.careerplug.com/jobs/8/apps/new",
        text=f'<html><script type="application/ld+json">{json.dumps(detail)}</script></html>',
    )

    manager, cashier = CareerPlugScraper("acme").fetch()

    assert manager.description == "Lead the store.\nHire the team."
    assert cashier.description == "Greet guests.\nRun the till"
    assert cashier.company == "Acme Surrey"
    assert cashier.country_iso == "CA"
    assert cashier.employment_type == "PART_TIME"
    assert (cashier.salary_currency, cashier.salary_min, cashier.salary_max) == ("CAD", 18.5, 18.5)
    assert cashier.salary_summary == "18.5 per hour"
    assert cashier.raw == {"postal_code": "V3T 1V8", "industry": "Retail"}


class _Pacer:
    """Records each start it gives, with the requests already sent for that URL."""

    def __init__(self, httpx_mock) -> None:
        self.httpx_mock = httpx_mock
        self.asked: list[tuple[str, int]] = []
        self.held: list[tuple[str, float]] = []

    async def wait(self, url: str, *, timeout: float | None = None) -> None:
        self.asked.append((url, len(self.httpx_mock.get_requests(url=url))))

    def hold(self, url: str, seconds: float) -> None:
        self.held.append((url, seconds))


def _posting_html(job_id: int) -> str:
    return f'<html><script type="application/ld+json">{json.dumps(_posting(job_id))}</script></html>'


def test_a_pacer_spaces_the_posting_pages_and_not_the_list(httpx_mock) -> None:
    httpx_mock.add_response(
        url=LIST_URL,
        text=_page(
            [_row(7, "Store Manager", "CA-Del Mar-92014"), _row(8, "Cashier", "CA-Del Mar-92014")],
            embedded=[_posting(7)],
        ),
    )
    httpx_mock.add_response(url="https://acme.careerplug.com/jobs/8", text=_posting_html(8))
    pacer = _Pacer(httpx_mock)

    CareerPlugScraper("acme", pacer=pacer).fetch()

    # Asked before the page was requested.
    assert pacer.asked == [("https://acme.careerplug.com/jobs/8", 0)]


def test_a_pacer_spaces_the_posting_page_of_a_single_job_site(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST_URL, status_code=302, headers={"location": "/jobs/7"})
    httpx_mock.add_response(url="https://acme.careerplug.com/jobs/7", text=_posting_html(7))
    pacer = _Pacer(httpx_mock)

    CareerPlugScraper("acme", pacer=pacer).fetch()

    assert pacer.asked == [("https://acme.careerplug.com/jobs/7", 0)]


def test_a_paced_posting_page_read_again_is_paced_again(httpx_mock) -> None:
    url = "https://acme.careerplug.com/jobs/7"
    httpx_mock.add_response(url=LIST_URL, status_code=302, headers={"location": "/jobs/7"})
    httpx_mock.add_response(url=url, status_code=503)
    httpx_mock.add_response(url=url, status_code=429, headers={"Retry-After": "45"})
    httpx_mock.add_response(url=url, text=_posting_html(7))
    pacer = _Pacer(httpx_mock)

    (job,) = CareerPlugScraper("acme", pacer=pacer).fetch()

    assert job.ats_id == "7"
    assert pacer.asked == [(url, 0), (url, 1), (url, 2)]
    # Every page behind the same pacer waits as long as the site asked.
    assert pacer.held == [(url, 45.0)]


def test_a_paced_posting_page_asked_to_wait_long_fails_at_once(httpx_mock) -> None:
    url = "https://acme.careerplug.com/jobs/7"
    httpx_mock.add_response(url=LIST_URL, status_code=302, headers={"location": "/jobs/7"})
    httpx_mock.add_response(url=url, status_code=429, headers={"Retry-After": "1800"})
    pacer = _Pacer(httpx_mock)

    with pytest.raises(ScraperError, match="asked to retry after 1,800s"):
        CareerPlugScraper("acme", pacer=pacer).fetch()
    assert pacer.asked == [(url, 0)]
    # The other pages behind the pacer wait no longer than the cap.
    assert pacer.held == [(url, 60.0)]


def test_a_paced_posting_page_refused_on_every_try_is_an_error(httpx_mock) -> None:
    url = "https://acme.careerplug.com/jobs/7"
    httpx_mock.add_response(url=LIST_URL, status_code=302, headers={"location": "/jobs/7"})
    for _ in range(3):
        httpx_mock.add_response(url=url, status_code=503)
    pacer = _Pacer(httpx_mock)

    with pytest.raises(ScraperError, match="503"):
        CareerPlugScraper("acme", pacer=pacer).fetch()
    assert [count for _, count in pacer.asked] == [0, 1, 2]


def test_a_429_on_the_last_paced_try_holds_the_pacer(httpx_mock) -> None:
    url = "https://acme.careerplug.com/jobs/7"
    httpx_mock.add_response(url=LIST_URL, status_code=302, headers={"location": "/jobs/7"})
    httpx_mock.add_response(url=url, status_code=503)
    httpx_mock.add_response(url=url, status_code=503)
    httpx_mock.add_response(url=url, status_code=429, headers={"Retry-After": "50"})
    pacer = _Pacer(httpx_mock)

    with pytest.raises(ScraperError, match="returned 429 after 3 attempts"):
        CareerPlugScraper("acme", pacer=pacer).fetch()
    assert pacer.held == [(url, 50.0)]


def test_a_paced_posting_page_waits_the_retry_after_of_a_5xx(httpx_mock, monkeypatch) -> None:
    url = "https://acme.careerplug.com/jobs/7"
    httpx_mock.add_response(url=LIST_URL, status_code=302, headers={"location": "/jobs/7"})
    httpx_mock.add_response(url=url, status_code=503, headers={"Retry-After": "40"})
    httpx_mock.add_response(url=url, text=_posting_html(7))
    pacer = _Pacer(httpx_mock)
    # Each pacer start and each sleep, with the requests already sent.
    events: list[tuple[str, int]] = []
    paced = pacer.wait

    async def wait(url: str, *, timeout: float | None = None) -> None:
        events.append(("wait", len(httpx_mock.get_requests(url=url))))
        await paced(url, timeout=timeout)

    async def sleep(seconds: float) -> None:
        events.append((f"sleep {seconds:g}", len(httpx_mock.get_requests(url=url))))

    pacer.wait = wait  # type: ignore[method-assign]
    monkeypatch.setattr(careerplug.asyncio, "sleep", sleep)

    (job,) = CareerPlugScraper("acme", pacer=pacer).fetch()

    assert job.ats_id == "7"
    assert events == [("wait", 0), ("sleep 40", 1), ("wait", 1)]
    # The other pages of the pacer were not asked to wait.
    assert pacer.held == []


def test_a_refused_posting_page_goes_out_again_at_once_through_the_next_route(
    httpx_mock, monkeypatch,
) -> None:
    monkeypatch.setattr(careerplug, "DETAIL_CONCURRENCY", 1)
    httpx_mock.add_response(
        url=LIST_URL,
        text=_page([_row(7, "Store Manager", "CA-Del Mar-92014"), _row(8, "Cashier", "CA-Del Mar-92014")]),
    )
    pacer = _Pacer(httpx_mock)
    scraper = CareerPlugScraper("acme", proxy="http://a.test:1", pacer=pacer)
    scraper.retry_routes = ["http://b.test:1"]
    fetchers = []
    make = scraper.make_fetcher

    def keep(**overrides):
        fetchers.append(make(**overrides))
        return fetchers[-1]

    monkeypatch.setattr(scraper, "make_fetcher", keep)
    sent: list[tuple[str, str | None]] = []

    def posting(request: httpx.Request) -> httpx.Response:
        sent.append((request.url.path, fetchers[-1].proxy))
        if len(sent) == 1:
            return httpx.Response(429, headers={"Retry-After": "45"})
        return httpx.Response(200, text=_posting_html(int(request.url.path.rsplit("/", 1)[1])))

    httpx_mock.add_callback(posting, url=re.compile(r"^https://acme\.careerplug\.com/jobs/\d+$"), is_reusable=True)
    sleeps: list[float] = []

    async def record(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", record)

    assert len(scraper.fetch()) == 2
    # The next page stays on the route that answered.
    assert sent == [("/jobs/7", "http://a.test:1"), ("/jobs/7", "http://b.test:1"), ("/jobs/8", "http://b.test:1")]
    assert sleeps == []
    # The wait was asked of the route left behind: the pacer is not held.
    assert pacer.held == []


def test_without_descriptions_no_posting_page_is_read(httpx_mock) -> None:
    httpx_mock.add_response(
        url=LIST_URL,
        text=_page(
            [_row(7, "Store Manager", "CA-Del Mar-92014"), _row(8, "Cashier", "CA-Del Mar-92014")],
            embedded=[_posting(7)],
        ),
    )

    manager, cashier = CareerPlugScraper("acme", include_descriptions=False).fetch()

    assert manager.description == "Lead the store.\nHire the team."
    assert cashier.description is None


def test_keeps_a_job_whose_posting_page_shows_something_else(httpx_mock) -> None:
    httpx_mock.add_response(
        url=LIST_URL, text=_page([_row(8, "Cashier", "TX-Austin-78701")], title="Acme Careers"),
    )
    other = json.dumps(_posting(9))
    httpx_mock.add_response(
        url="https://acme.careerplug.com/jobs/8",
        text=f'<html><script type="application/ld+json">{other}</script></html>',
    )

    job = CareerPlugScraper("acme").fetch()[0]

    assert (job.ats_id, job.company, job.description) == ("8", "Acme", None)


# A posting page without schema.org data, as served: the posting's own text,
# then the account's blurb and disclaimer, then the application form.
_PAGE_WITHOUT_POSTING_DATA = """<html><head><title>Cashier | Acme Overland Park</title>
<link rel="canonical" href="https://acme-overland-park.careerplug.com/jobs/{canonical}/apps/new">
</head><body><div class="apply-page-main-content">
<div class="job-description-container">
  <div class="benefits"><h3>Benefits:</h3><ul><li>Free meals</li></ul></div>
  <div class="trix-content"><div>REPORTS TO: General Manager<br><br></div>
  <div><strong>Job Requirements:</strong></div><ul><li>Able to work fast.</li></ul></div>
  <div class="job-compensation">Compensation: $12.00 per hour</div>
  <br><br><br><div class="account_description"><p>About Acme.</p></div>
  <br><div class="disclaimer-v2"><p>Franchise disclaimer.</p></div>
</div>
<div class="app-form"><form class="single_submit formtastic app" id="new_app" action="{action}"
 accept-charset="UTF-8" method="post"></form></div>
</div></body></html>"""


def _posting_page(*, action: str = "/jobs/8/apps", canonical: str = "8") -> str:
    return _PAGE_WITHOUT_POSTING_DATA.format(action=action, canonical=canonical)


@pytest.mark.parametrize(
    ("action", "canonical"),
    [("/jobs/8/apps", "8"), ("/jobs/8/apps", "9"), ("/jobs/9/apps", "8")],
)
def test_reads_the_text_of_a_posting_page_without_posting_data(
    httpx_mock, action: str, canonical: str,
) -> None:
    httpx_mock.add_response(
        url=LIST_URL, text=_page([_row(8, "Cashier", "KS-Overland Park-66210")], title="Acme Careers"),
    )
    httpx_mock.add_response(
        url="https://acme.careerplug.com/jobs/8",
        text=_posting_page(action=action, canonical=canonical),
    )

    job = CareerPlugScraper("acme").fetch()[0]

    assert job.description == "REPORTS TO: General Manager\nJob Requirements:\nAble to work fast."
    assert job.location == "Overland Park, KS"


def test_reads_the_text_of_an_older_posting_page(httpx_mock) -> None:
    page = """<html><body class="microsite apps microsite-v1"><div id="main-apply-page-wrapper">
    <div class="col-md-7 col-md-height"><div id="job-description-wrapper" class="section">
    <div class="trix-content"><p>Admin assistant.<br><br>REQUIREMENTS:<br>Good math skills</p></div>
    <div class="disclaimer"><p>Independently owned.</p></div>
    <div class="company_info"><div class="account_description"><p>About Acme.</p></div></div>
    </div></div>
    <div class="col-md-4"><form class="single_submit formtastic app" action="/jobs/8/apps">
    <div class="trix-content"><p>Question for applicants.</p></div></form></div>
    </div></body></html>"""
    httpx_mock.add_response(
        url=LIST_URL, text=_page([_row(8, "Assistant", "TX-Prosper-75078")], title="Acme Careers"),
    )
    httpx_mock.add_response(url="https://acme.careerplug.com/jobs/8", text=page)

    job = CareerPlugScraper("acme").fetch()[0]

    assert job.description == "Admin assistant.\nREQUIREMENTS:\nGood math skills"


def test_a_page_without_posting_data_for_another_posting_gives_nothing(httpx_mock) -> None:
    httpx_mock.add_response(
        url=LIST_URL, text=_page([_row(8, "Cashier", "KS-Overland Park-66210")], title="Acme Careers"),
    )
    httpx_mock.add_response(
        url="https://acme.careerplug.com/jobs/8",
        text=_posting_page(action="/jobs/9/apps", canonical="9"),
    )

    job = CareerPlugScraper("acme").fetch()[0]

    assert job.description is None


def test_reads_place_and_date_beside_a_link_that_holds_only_the_title(httpx_mock) -> None:
    rows = (
        '<div><div class="row"><div class="job-title col-md-7">'
        '<a aria-label="Shift Leader in Mansfield, TX" href="/jobs/3701474">'
        '<span class="name">Shift Leader</span></a></div>'
        '<div class="job-location col-md-3">TX-Mansfield-76063</div>'
        '<div class="job-post-date col-md-2">11-20-26</div></div></div>'
    )
    httpx_mock.add_response(url=LIST_URL, text=_page([rows], title="Acme Careers"))

    job = CareerPlugScraper("acme", include_descriptions=False).fetch()[0]

    assert (job.ats_id, job.title) == ("3701474", "Shift Leader")
    assert (job.location, job.country_iso) == ("Mansfield, TX", "US")
    assert job.raw == {"postal_code": "76063"}
    assert job.posted_at == datetime(2026, 11, 20, tzinfo=UTC)


def _title_only_row(job_id: int, title: str, place: str, posted: str) -> str:
    return (
        f'<div class="row"><div class="job-title col-md-7">'
        f'<a href="/jobs/{job_id}"><span class="name">{title}</span></a></div>'
        f'<div class="job-location col-md-3">{place}</div>'
        f'<div class="job-post-date col-md-2">{posted}</div></div>'
    )


@pytest.mark.parametrize("title_only", [False, True])
def test_rows_inside_an_outer_row_keep_their_own_place(httpx_mock, title_only: bool) -> None:
    if title_only:
        rows = [
            _title_only_row(1, "Cook", "TX-Austin-78701", "11-20-26"),
            _title_only_row(2, "Host", "OR-Eugene-97401", "11-18-26"),
        ]
    else:
        rows = [
            _row(1, "Cook", "TX-Austin-78701", "11-20-26"),
            _row(2, "Host", "OR-Eugene-97401", "11-18-26"),
        ]
    httpx_mock.add_response(url=LIST_URL, text=_page([f'<div class="row">{"".join(rows)}</div>']))

    jobs = CareerPlugScraper("acme", include_descriptions=False).fetch()

    assert [job.location for job in jobs] == ["Austin, TX", "Eugene, OR"]
    assert [job.posted_at.day for job in jobs] == [20, 18]


def test_a_site_with_nothing_open_is_no_jobs(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST_URL, text=_page([]))

    assert CareerPlugScraper("acme").fetch() == []


@pytest.mark.parametrize("location", ["https://app.careerplug.com/", "https://www.careerplug.com/"])
def test_an_unknown_account_is_not_found(httpx_mock, location: str) -> None:
    httpx_mock.add_response(url=LIST_URL, status_code=302, headers={"location": location})

    with pytest.raises(CompanyNotFoundError):
        CareerPlugScraper("acme").fetch()


def _redirect_last_page(httpx_mock, location: str) -> None:
    httpx_mock.add_response(
        url=LIST_URL,
        text=_page([_row(1, "Cook", "TX-Austin-78701"), _row(2, "Host", "TX-Austin-78701")], pager=PAGER),
    )
    httpx_mock.add_response(
        url=f"{LIST_URL}?page=2", status_code=302, headers={"location": location},
    )


def test_reads_the_only_job_on_the_last_page_from_its_posting_page(httpx_mock) -> None:
    _redirect_last_page(httpx_mock, "/jobs/7")
    httpx_mock.add_response(url=f"{LIST_URL}/7", text=_posting_html(7))

    jobs = CareerPlugScraper("acme", include_descriptions=False).fetch()

    assert [job.ats_id for job in jobs] == ["1", "2", "7"]
    assert jobs[-1].title == "Store Manager"


def test_a_job_repeated_on_the_last_page_is_kept_once(httpx_mock) -> None:
    _redirect_last_page(httpx_mock, f"{LIST_URL}/2")
    httpx_mock.add_response(url=f"{LIST_URL}/2", text=_posting_html(2))

    jobs = CareerPlugScraper("acme", include_descriptions=False).fetch()

    assert [(job.ats_id, job.title) for job in jobs] == [("1", "Cook"), ("2", "Host")]


def test_a_job_closed_on_the_last_page_leaves_the_earlier_jobs(httpx_mock) -> None:
    _redirect_last_page(httpx_mock, "/jobs/7")
    httpx_mock.add_response(url=f"{LIST_URL}/7", status_code=404)

    jobs = CareerPlugScraper("acme", include_descriptions=False).fetch()

    assert [job.ats_id for job in jobs] == ["1", "2"]


@pytest.mark.parametrize(
    "location", ["https://www.careerplug.com/", "https://other.careerplug.com/jobs/7", "/jobs/7/apps/new"],
)
def test_a_later_page_sent_elsewhere_is_a_read_error(httpx_mock, location: str) -> None:
    _redirect_last_page(httpx_mock, location)

    with pytest.raises(ScraperError) as error:
        CareerPlugScraper("acme", include_descriptions=False).fetch()

    assert not isinstance(error.value, CompanyNotFoundError)


@pytest.mark.parametrize(
    "location", ["https://acme.careerplug.com/jobs/7", "/jobs/7", "jobs/7", "https://ACME.careerplug.com/jobs/7/"],
)
def test_a_site_with_one_job_is_read_from_its_posting_page(httpx_mock, location: str) -> None:
    httpx_mock.add_response(url=LIST_URL, status_code=302, headers={"location": location})
    httpx_mock.add_response(
        url="https://acme.careerplug.com/jobs/7",
        status_code=302,
        headers={"location": "https://acme.careerplug.com/jobs/7/apps/new"},
    )
    httpx_mock.add_response(
        url="https://acme.careerplug.com/jobs/7/apps/new",
        text=f'<html><script type="application/ld+json">{json.dumps(_posting(7))}</script></html>',
    )

    (job,) = CareerPlugScraper("acme").fetch()

    assert str(job.url) == "https://acme.careerplug.com/jobs/7"
    assert (job.ats_id, job.title, job.company) == ("7", "Store Manager", "Acme of Del Mar")
    assert (job.location, job.country_iso) == ("Del Mar, CA", "US")
    assert job.description == "Lead the store.\nHire the team."
    assert job.employment_type == "FULL_TIME"
    assert job.posted_at == datetime(2026, 11, 12, 21, 40, 58, tzinfo=UTC)
    assert (job.salary_min, job.salary_max, job.salary_period) == (30.0, 35.0, "HOUR")
    assert job.raw == {"industry": "Retail", "postal_code": "92014"}


HOME_URL = "https://acme.careerplug.com/account"


def test_without_descriptions_a_site_with_one_job_is_read_from_its_home_page(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST_URL, status_code=302, headers={"location": "/jobs/7"})
    httpx_mock.add_response(url=HOME_URL, text=_page([], embedded=[_posting(7)]))
    pacer = _Pacer(httpx_mock)

    (job,) = CareerPlugScraper("acme", include_descriptions=False, pacer=pacer).fetch()

    assert str(job.url) == "https://acme.careerplug.com/jobs/7"
    assert (job.ats_id, job.title, job.company) == ("7", "Store Manager", "Acme of Del Mar")
    assert (job.location, job.country_iso) == ("Del Mar, CA", "US")
    assert job.description is None
    assert job.employment_type == "FULL_TIME"
    assert job.posted_at == datetime(2026, 11, 12, 21, 40, 58, tzinfo=UTC)
    assert (job.salary_min, job.salary_max, job.salary_period) == (30.0, 35.0, "HOUR")
    assert job.raw == {"industry": "Retail", "postal_code": "92014"}
    assert pacer.asked == []


@pytest.mark.parametrize(
    "home",
    [
        {"status_code": 302, "headers": {"location": "https://acme.careerplug.com/"}},
        {"status_code": 404},
        {"text": _page([], embedded=[_posting(8)])},
        {"text": _page([], embedded=[_posting(7, title=" ")])},
        {"text": _page([], embedded=[_posting(7, jobLocation=None)])},
    ],
    ids=["elsewhere", "missing", "another_job", "no_title", "no_place"],
)
def test_a_home_page_without_the_job_leaves_it_to_the_posting_page(httpx_mock, home) -> None:
    httpx_mock.add_response(url=LIST_URL, status_code=302, headers={"location": "/jobs/7"})
    httpx_mock.add_response(url=HOME_URL, **home)
    httpx_mock.add_response(url="https://acme.careerplug.com/jobs/7", text=_posting_html(7))

    (job,) = CareerPlugScraper("acme", include_descriptions=False).fetch()

    assert (job.ats_id, job.title, job.location) == ("7", "Store Manager", "Del Mar, CA")
    assert job.description == "Lead the store.\nHire the team."


def test_the_posting_page_names_a_job_that_is_not_open_yet(httpx_mock) -> None:
    page = _posting_page().replace(
        '<div class="apply-page-main-content">',
        "<div class=\"apply-page-main-content\"><h1 class='headline'>Future Opening: Cashier</h1>",
    )
    httpx_mock.add_response(url=LIST_URL, text=_page([_row(8, "Cashier", "CA-Del Mar-92014")]))
    httpx_mock.add_response(url="https://acme.careerplug.com/jobs/8", text=page)

    (job,) = CareerPlugScraper("acme").fetch()

    assert job.title == "Future Opening: Cashier"


def test_a_single_job_page_without_posting_data_gives_its_headline_and_text(httpx_mock) -> None:
    page = _posting_page().replace(
        '<div class="apply-page-main-content">',
        "<div class=\"apply-page-main-content\"><h1>About Us</h1><h1 class='headline'>Cashier\n</h1>",
    )
    httpx_mock.add_response(url=LIST_URL, status_code=302, headers={"location": "/jobs/8"})
    httpx_mock.add_response(url="https://acme.careerplug.com/jobs/8", text=page)

    (job,) = CareerPlugScraper("acme").fetch()

    assert (job.title, job.company) == ("Cashier", "acme")
    assert job.description == "REPORTS TO: General Manager\nJob Requirements:\nAble to work fast."


def test_a_single_job_without_an_address_keeps_the_place_its_page_shows(httpx_mock) -> None:
    posting = _posting(7)
    del posting["jobLocation"]
    page = (
        f'<html><script type="application/ld+json">{json.dumps(posting)}</script><body>'
        '<div class="job-info"><span class="job-name">Store Manager</span>'
        '<span class="job-location"> Fully Remote - US </span></div></body></html>'
    )
    httpx_mock.add_response(url=LIST_URL, status_code=302, headers={"location": "/jobs/7"})
    httpx_mock.add_response(url="https://acme.careerplug.com/jobs/7", text=page)

    (job,) = CareerPlugScraper("acme").fetch()

    assert (job.location, job.country_iso) == ("Fully Remote - US", None)


def test_a_single_job_with_a_blank_posting_text_keeps_the_text_its_page_shows(httpx_mock) -> None:
    page = _posting_page(action="/jobs/8/apps").replace(
        "</head>",
        f'<script type="application/ld+json">{json.dumps(_posting(8, description=" "))}</script></head>',
    )
    httpx_mock.add_response(url=LIST_URL, status_code=302, headers={"location": "/jobs/8"})
    httpx_mock.add_response(url="https://acme.careerplug.com/jobs/8", text=page)

    (job,) = CareerPlugScraper("acme").fetch()

    assert job.title == "Store Manager"
    assert job.description == "REPORTS TO: General Manager\nJob Requirements:\nAble to work fast."


def test_a_single_job_whose_address_shows_another_page_is_no_jobs(httpx_mock) -> None:
    page = _posting_page(action="/jobs/9/apps", canonical="9").replace(
        '<div class="apply-page-main-content">',
        "<div class=\"apply-page-main-content\"><h1 class='headline'>Cook</h1>",
    )
    httpx_mock.add_response(url=LIST_URL, status_code=302, headers={"location": "/jobs/8"})
    httpx_mock.add_response(
        url="https://acme.careerplug.com/jobs/8",
        status_code=302,
        headers={"location": "https://acme.careerplug.com/"},
    )
    httpx_mock.add_response(url="https://acme.careerplug.com/", text=page)

    assert CareerPlugScraper("acme").fetch() == []


def test_a_single_job_page_without_a_title_is_an_error(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST_URL, status_code=302, headers={"location": "/jobs/8"})
    httpx_mock.add_response(url="https://acme.careerplug.com/jobs/8", text=_posting_page())

    with pytest.raises(ScraperError, match="shows no title"):
        CareerPlugScraper("acme").fetch()


def test_a_single_job_closed_meanwhile_is_no_jobs(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST_URL, status_code=302, headers={"location": "/jobs/8"})
    httpx_mock.add_response(url="https://acme.careerplug.com/jobs/8", status_code=404)

    assert CareerPlugScraper("acme").fetch() == []


@pytest.mark.parametrize(
    "location",
    ["https://other.careerplug.com/jobs/8", "https://app.careerplug.com/jobs", "/jobs/8/apps/new"],
)
def test_a_list_sent_elsewhere_is_not_found(httpx_mock, location: str) -> None:
    httpx_mock.add_response(url=LIST_URL, status_code=302, headers={"location": location})

    with pytest.raises(CompanyNotFoundError):
        CareerPlugScraper("acme").fetch()


def test_a_page_without_a_job_list_is_an_error(httpx_mock) -> None:
    httpx_mock.add_response(url=LIST_URL, text="<html><body>Sign in</body></html>")

    with pytest.raises(ScraperError, match="unrecognized"):
        CareerPlugScraper("acme").fetch()


@pytest.mark.parametrize("slug", ["app", "www", "acme.example", ""])
def test_rejects_what_is_not_an_account(slug: str) -> None:
    with pytest.raises(ScraperError):
        CareerPlugScraper(slug)
