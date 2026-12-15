"""Tests for the Job Bank Canada scraper.

The scraper parses server-rendered HTML — no JSON API. Fixtures here
mirror the live ``jobsearch?searchstring=&sort=D&page=N`` markup so
parsing regressions surface immediately.
"""

from __future__ import annotations

import asyncio
import re
from collections import Counter

import httpx
import pytest

from ats_scrapers.exceptions import ScraperError
from ats_scrapers.models import ATSType
from ats_scrapers.scrapers import JobBankCAScraper, ScraperRegistry
from ats_scrapers.scrapers.jobbankca import (
    SEARCH_URL,
    _infer_country_iso,
    _infer_is_remote,
    _parse_date,
)

_SEARCH_RE = re.compile(r"^https://www\.jobbank\.gc\.ca/jobsearch/jobsearch")


@pytest.fixture(autouse=True)
def _fast_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    import ats_scrapers.scrapers.jobbankca as jb
    monkeypatch.setattr(jb, "MAX_RETRIES", 2)
    monkeypatch.setattr(jb, "RETRY_BASE_DELAY", 0.0)


def _article(
    *,
    job_id: str = "49482951",
    title: str = "electrician, industrial",
    business: str = "Kristian Electric Ltd",
    location: str = "Calgary, AB",
    date: str = "May 08, 2026",
    salary: str = "$42.00 to $50.00 hourly (to be negotiated)",
    telework: str | None = None,
    appmethod: str = "Direct Apply",
    new_flag: bool = True,
    posted_on_jb: bool = True,
    job_number: str | None = "3571211",
    posting_path: str = "jobposting",
) -> str:
    flags = []
    if new_flag:
        flags.append('<span class="new">New</span>')
    if telework:
        flags.append(f'<span class="telework">{telework}</span>')
    flags.append(f'<span class="appmethod">{appmethod}</span>')
    if posted_on_jb:
        flags.append(
            '<span class="postedonJB">Posted on Job Bank'
            '<span class="description">info</span></span>'
        )
    flag_block = (
        f'<span class="flag">{"".join(flags)}</span>'
        if flags else ""
    )
    source_li = ""
    if job_number is not None:
        source_li = (
            '<li class="source">'
            '<span class="job-source job-source-icon-16">'
            '<span class="wb-inv">Job Bank</span></span>'
            '<span class="wb-inv">Job number:</span>'
            f'<span class="fa fa-hashtag"></span>{job_number}</li>'
        )
    return (
        f'<article id="article-{job_id}" class="action-buttons">'
        f'<a href="/jobsearch/{posting_path}/{job_id};jsessionid=ABC?source=searchresults"'
        ' class="resultJobItem">'
        f'<h3 class="title">{flag_block}'
        '<span class="job-source job-source-icon-16">'
        '<span class="wb-inv">Job Bank</span></span>'
        f'<span class="noctitle">{title}</span></h3>'
        '<ul class="list-unstyled">'
        f'<li class="date">{date}</li>'
        f'<li class="business">{business}</li>'
        '<li class="location">'
        '<span class="fas fa-map-marker-alt"></span> '
        '<span class="wb-inv">Location</span>'
        f'{location}</li>'
        f'<li class="salary"><span class="fa fa-dollar"></span>Salary {salary}</li>'
        f'{source_li}'
        '</ul></a></article>'
    )


def _page(articles: list[str], *, total: str = "62,139") -> str:
    body = "\n".join(articles)
    return (
        '<!DOCTYPE html><html><body>'
        f'<span class="found" id="results-count">{total}</span>'
        f'{body}'
        '</body></html>'
    )


# --- registry / wiring -------------------------------------------------------


def test_registry_resolves_jobbankca() -> None:
    assert ScraperRegistry.get(ATSType.JOBBANKCA) is JobBankCAScraper


def test_ats_enum_value() -> None:
    assert ATSType.JOBBANKCA.value == "jobbankca"


# --- parse_job: full happy-path ---------------------------------------------


def test_parses_full_article() -> None:
    """Every field on a typical article block round-trips into a Job."""
    chunk = _article(telework="On site")
    job = JobBankCAScraper("any")._parse_job(chunk)
    assert job is not None
    assert job.ats_type is ATSType.JOBBANKCA
    assert job.ats_id == "49482951"
    assert job.title == "electrician, industrial"
    assert job.company == "Kristian Electric Ltd"
    assert job.location == "Calgary, AB"
    assert str(job.url) == "https://www.jobbank.gc.ca/jobsearch/jobposting/49482951"
    assert job.country_iso == "CA"
    assert job.region == "North America"
    assert job.language == "en"
    assert job.salary_summary == "$42.00 to $50.00 hourly (to be negotiated)"
    assert job.salary_currency == "CAD"
    assert job.salary_period == "HOUR"
    assert job.is_remote is False  # "On site" → explicit no
    assert job.commitment == "On site"
    assert job.requisition_id == "3571211"  # Job number, distinct from ats_id
    assert job.posted_at is not None
    assert job.posted_at.year == 2026
    assert job.posted_at.month == 5
    assert job.posted_at.day == 8
    assert job.raw is not None
    assert job.raw.get("application_method") == "Direct Apply"
    assert job.raw.get("posted_on_job_bank") is True
    assert job.raw.get("new_flag") is True
    assert job.raw.get("jobbank_number") == "3571211"


def test_global_id_uses_jobbankca_prefix() -> None:
    job = JobBankCAScraper("any")._parse_job(_article(job_id="123"))
    assert job is not None
    assert job.global_id == "jobbankca:123"


def test_preserves_temporary_foreign_worker_posting_path() -> None:
    job = JobBankCAScraper("any")._parse_job(
        _article(job_id="123", posting_path="jobpostingtfw")
    )
    assert job is not None
    assert str(job.url) == (
        "https://www.jobbank.gc.ca/jobsearch/jobpostingtfw/123"
    )


# --- parse_job: variations --------------------------------------------------


def test_strips_location_wb_inv_label() -> None:
    """The wb-inv 'Location' label collapses next to the city after
    tag-stripping. Make sure the leading prefix gets cut."""
    job = JobBankCAScraper("any")._parse_job(
        _article(location="Burlington (ON)")
    )
    assert job is not None
    assert job.location == "Burlington (ON)"
    assert job.country_iso == "CA"


def test_telework_remote_marks_is_remote_true() -> None:
    job = JobBankCAScraper("any")._parse_job(_article(telework="Remote"))
    assert job is not None
    assert job.is_remote is True
    assert job.commitment == "Remote"


def test_hybrid_telework_leaves_is_remote_none() -> None:
    job = JobBankCAScraper("any")._parse_job(_article(telework="Hybrid"))
    assert job is not None
    assert job.is_remote is None  # Hybrid: noncommittal.


def test_missing_telework_falls_back_to_title_keyword() -> None:
    job = JobBankCAScraper("any")._parse_job(
        _article(title="Senior Engineer (Remote)", telework=None)
    )
    assert job is not None
    assert job.is_remote is True


def test_non_dollar_salary_keeps_summary_drops_currency() -> None:
    """A salary string without a ``$`` shouldn't claim CAD."""
    chunk = _article(salary="To be negotiated")
    job = JobBankCAScraper("any")._parse_job(chunk)
    assert job is not None
    assert job.salary_summary == "To be negotiated"
    assert job.salary_currency is None


@pytest.mark.parametrize(
    ("salary", "period"),
    [
        ("$200 daily", "DAY"),
        ("$1,200 weekly", "WEEK"),
        ("$5,000 monthly", "MONTH"),
        ("$80,000 annually", "YEAR"),
        ("$25 par heure", "HOUR"),
    ],
)
def test_salary_period_preserves_source_cadence(salary, period) -> None:
    job = JobBankCAScraper("any")._parse_job(_article(salary=salary))
    assert job is not None
    assert job.salary_currency == "CAD"
    assert job.salary_period == period


def test_unknown_salary_cadence_does_not_emit_structured_currency() -> None:
    job = JobBankCAScraper("any")._parse_job(_article(salary="$42 negotiable"))
    assert job is not None
    assert job.salary_summary == "$42 negotiable"
    assert job.salary_currency is None
    assert job.salary_period is None


def test_job_number_omitted_when_same_as_ats_id() -> None:
    job = JobBankCAScraper("any")._parse_job(
        _article(job_id="3571211", job_number="3571211")
    )
    assert job is not None
    assert job.requisition_id == "3571211"
    # Don't duplicate the same id into raw — only when the two differ.
    assert (job.raw or {}).get("jobbank_number") is None


def test_missing_required_fields_returns_none() -> None:
    """Articles without a title are dropped silently."""
    chunk = '<article id="article-123" class="x"><div>broken</div></article>'
    assert JobBankCAScraper("any")._parse_job(chunk) is None


def test_french_language_constructor() -> None:
    """A scraper instantiated with ``language='fr'`` tags rows accordingly."""
    scraper = JobBankCAScraper("any", language="fr")
    job = scraper._parse_job(_article())
    assert job is not None
    assert job.language == "fr"


# --- _parse_page ------------------------------------------------------------


def test_parse_page_extracts_all_articles() -> None:
    html_text = _page([
        _article(job_id="111", title="Welder"),
        _article(job_id="222", title="Carpenter", business="Acme Co"),
        _article(job_id="333", title="Plumber"),
    ])
    jobs = JobBankCAScraper("any")._parse_page(html_text)
    assert [j.ats_id for j in jobs] == ["111", "222", "333"]
    assert [j.title for j in jobs] == ["Welder", "Carpenter", "Plumber"]


def test_parse_page_empty_returns_empty_list() -> None:
    """A search page past the last result has zero ``<article>`` blocks."""
    html_text = '<html><body><p>No results.</p></body></html>'
    assert JobBankCAScraper("any")._parse_page(html_text) == []


# --- pagination via fetch (httpx_mock) --------------------------------------


@pytest.fixture
def _two_per_page(monkeypatch: pytest.MonkeyPatch) -> None:
    import ats_scrapers.scrapers.jobbankca as jb
    monkeypatch.setattr(jb, "PAGE_SIZE", 2)


def _serve_pages(httpx_mock, pages: dict[int, list[str]]) -> Counter[int]:
    """Answer each page with its versions in turn, repeating the last one.

    A page with several versions stands for the index replicas that order
    postings differently. Returns how often each page was requested.
    """
    served: Counter[int] = Counter()

    def serve(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["page"])
        versions = pages[page]
        served[page] += 1
        return httpx.Response(
            200, text=versions[min(served[page], len(versions)) - 1]
        )

    httpx_mock.add_callback(serve, url=_SEARCH_RE, is_reusable=True)
    return served


def _ids(*ids: str, total: str) -> str:
    return _page([_article(job_id=job_id) for job_id in ids], total=total)


def test_fetch_orders_results_by_posting_date(httpx_mock) -> None:
    httpx_mock.add_response(
        url=SEARCH_URL,
        match_params={"searchstring": "", "sort": "D", "page": "1"},
        html=_ids("1", total="1"),
    )

    assert [job.ats_id for job in JobBankCAScraper("any").fetch()] == ["1"]


@pytest.mark.usefixtures("_two_per_page")
def test_fetch_reads_every_announced_page(httpx_mock) -> None:
    served = _serve_pages(
        httpx_mock,
        {
            1: [_ids("1001", "1002", total="5")],
            2: [_ids("2001", "2002", total="5")],
            3: [_ids("3001", total="5")],
        },
    )

    jobs = JobBankCAScraper("any").fetch()

    assert [job.ats_id for job in jobs] == ["1001", "1002", "2001", "2002", "3001"]
    assert served == {1: 1, 2: 1, 3: 1}


@pytest.mark.usefixtures("_two_per_page")
def test_fetch_rereads_pages_until_the_announced_count_is_reached(
    httpx_mock,
) -> None:
    """Page 2 first comes from a replica that orders 12 after 13 and repeats
    12, so 14 is skipped until the pages are read again."""
    served = _serve_pages(
        httpx_mock,
        {
            1: [_ids("11", "12", total="4")],
            2: [_ids("12", "13", total="4"), _ids("13", "14", total="4")],
        },
    )

    jobs = JobBankCAScraper("any").fetch()

    assert sorted(job.ats_id for job in jobs) == ["11", "12", "13", "14"]
    assert served == {1: 2, 2: 2}


@pytest.mark.usefixtures("_two_per_page")
def test_fetch_fails_when_every_pass_stays_short(httpx_mock) -> None:
    _serve_pages(
        httpx_mock,
        {1: [_ids("11", "12", total="4")], 2: [_ids("12", "13", total="4")]},
    )

    with pytest.raises(
        ScraperError,
        match="collected 3 of the 4 announced results after 4 passes",
    ):
        JobBankCAScraper("any").fetch()


@pytest.mark.usefixtures("_two_per_page")
def test_fetch_accepts_postings_closed_during_the_scrape(
    httpx_mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ats_scrapers.scrapers.jobbankca as jb

    monkeypatch.setattr(jb, "MIN_COVERAGE", 0.75)
    _serve_pages(
        httpx_mock,
        {1: [_ids("11", "12", total="4")], 2: [_ids("13", total="4")]},
    )

    assert len(JobBankCAScraper("any").fetch()) == 3


@pytest.mark.usefixtures("_two_per_page")
def test_fetch_follows_a_count_that_grows_during_a_pass(httpx_mock) -> None:
    served = _serve_pages(
        httpx_mock,
        {
            1: [_ids("11", "12", total="4"), _ids("11", "12", total="5")],
            2: [_ids("12", "13", total="5"), _ids("13", "14", total="5")],
            3: [_ids("15", total="5")],
        },
    )

    jobs = JobBankCAScraper("any").fetch()

    assert sorted(job.ats_id for job in jobs) == ["11", "12", "13", "14", "15"]
    assert served == {1: 2, 2: 2, 3: 2}


@pytest.mark.usefixtures("_two_per_page")
def test_fetch_measures_a_pass_against_its_highest_count(httpx_mock) -> None:
    """The last page comes from a replica announcing 6 of the 8 results the
    other pages announce. The 7 collected meet 6 but not 8, so the pages
    are read again and the replica that skipped 14 is not trusted."""
    served = _serve_pages(
        httpx_mock,
        {
            1: [_ids("11", "12", total="8")],
            2: [_ids("12", "13", total="8"), _ids("13", "14", total="8")],
            3: [_ids("15", "16", total="8")],
            4: [_ids("17", "18", total="6")],
        },
    )

    jobs = JobBankCAScraper("any").fetch()

    assert sorted(job.ats_id for job in jobs) == [str(n) for n in range(11, 19)]
    assert served == {1: 2, 2: 2, 3: 2, 4: 2}


def test_fetch_reads_the_page_a_small_growth_adds(
    httpx_mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """200 results grow to 201 while page 2 is read. The 200 collected
    already meet the coverage threshold, but the new last page must still
    be read."""
    import ats_scrapers.scrapers.jobbankca as jb

    monkeypatch.setattr(jb, "PAGE_SIZE", 100)
    served = _serve_pages(
        httpx_mock,
        {
            1: [_ids(*(str(1000 + i) for i in range(100)), total="200")],
            2: [_ids(*(str(2000 + i) for i in range(100)), total="201")],
            3: [_ids("3000", total="201")],
        },
    )

    jobs = JobBankCAScraper("any").fetch()

    assert len(jobs) == 201
    assert "3000" in {job.ats_id for job in jobs}
    assert served == {1: 1, 2: 1, 3: 1}


@pytest.mark.usefixtures("_two_per_page")
def test_failed_page_fails_the_scrape(httpx_mock) -> None:
    def serve(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["page"])
        if page == 2:
            return httpx.Response(500)
        return httpx.Response(200, text=_ids(f"{page}1", f"{page}2", total="8"))

    httpx_mock.add_callback(serve, url=_SEARCH_RE, is_reusable=True)

    with pytest.raises(ScraperError, match="returned 500 on page=2"):
        JobBankCAScraper("any").fetch()


def _hundred_pages(httpx_mock, failing: dict[int, int], pages: int = 100) -> Counter[int]:
    """``pages`` pages of two results; page ``p`` times out its first
    ``failing[p]`` requests. Returns how often each page was requested."""
    served: Counter[int] = Counter()

    def serve(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["page"])
        served[page] += 1
        if served[page] <= failing.get(page, 0):
            raise httpx.ReadTimeout("timed out", request=request)
        return httpx.Response(200, text=_ids(str(page * 1000 + 1), str(page * 1000 + 2), total=str(2 * pages)))

    httpx_mock.add_callback(serve, url=_SEARCH_RE, is_reusable=True)
    return served


@pytest.mark.usefixtures("_two_per_page")
def test_a_page_failing_its_retries_is_read_again_at_the_end_of_the_pass(httpx_mock) -> None:
    served = _hundred_pages(httpx_mock, {7: 2, 40: 2})

    jobs = JobBankCAScraper("any").fetch()

    assert len(jobs) == 200
    assert served[7] == served[40] == 3
    assert sum(served.values()) == 100 + 4


@pytest.mark.usefixtures("_two_per_page")
def test_a_page_no_pass_reads_fails_the_scrape(httpx_mock) -> None:
    """Its two postings are within the coverage the scrape needs, but they
    would read as closed."""
    _hundred_pages(httpx_mock, {7: 99}, pages=500)

    with pytest.raises(ScraperError, match=r"result pages never read: \[7\]"):
        JobBankCAScraper("any").fetch()


@pytest.mark.usefixtures("_two_per_page")
def test_a_page_read_again_can_add_pages_to_the_pass(httpx_mock) -> None:
    """Page 50 recovers announcing one more result than coverage needs."""
    served: Counter[int] = Counter()
    total = {"now": 1000}

    def serve(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["page"])
        served[page] += 1
        if page == 50 and served[page] <= 2:
            raise httpx.ReadTimeout("timed out", request=request)
        if page == 50:
            total["now"] = 1001
        ids = [str(page * 1000 + 1), str(page * 1000 + 2)][: max(0, total["now"] - (page - 1) * 2)]
        return httpx.Response(200, text=_ids(*ids, total=str(total["now"])))

    httpx_mock.add_callback(serve, url=_SEARCH_RE, is_reusable=True)

    jobs = JobBankCAScraper("any").fetch()

    assert served[501] == 1
    assert len(jobs) == 1001


@pytest.mark.usefixtures("_two_per_page")
def test_a_page_read_in_an_earlier_pass_is_not_unread(httpx_mock) -> None:
    """The first pass misses a posting on pages 30 and 31; page 7 fails in the
    second."""
    served: Counter[int] = Counter()

    def serve(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["page"])
        served[page] += 1
        if page == 7 and served[page] > 1:
            raise httpx.ReadTimeout("timed out", request=request)
        ids = [str(page * 1000 + 1), str(page * 1000 + 2)]
        if page in (30, 31) and served[page] == 1:
            ids = ids[:1]
        return httpx.Response(200, text=_ids(*ids, total="200"))

    httpx_mock.add_callback(serve, url=_SEARCH_RE, is_reusable=True)

    jobs = JobBankCAScraper("any").fetch()

    assert served[1] == 2
    assert served[7] == 1 + 2 + 2
    assert len(jobs) == 200


@pytest.mark.usefixtures("_two_per_page")
def test_more_failing_pages_than_a_pass_allows_fail_the_scrape(httpx_mock) -> None:
    _hundred_pages(httpx_mock, {5: 99, 6: 99, 7: 99})

    with pytest.raises(ScraperError, match=r"exhausted retries on page=\d+: ReadTimeout"):
        JobBankCAScraper("any").fetch()


@pytest.mark.usefixtures("_two_per_page")
def test_a_bounded_scrape_fails_on_its_first_failing_page(httpx_mock) -> None:
    _hundred_pages(httpx_mock, {3: 99})

    with pytest.raises(ScraperError, match="exhausted retries on page=3"):
        JobBankCAScraper("any", max_pages=10).fetch()


def test_fetch_respects_max_pages_cap(httpx_mock) -> None:
    """``max_pages=1`` stops after a single page even if more remain."""
    served = _serve_pages(httpx_mock, {1: [_ids("42", total="62,139")]})

    jobs = JobBankCAScraper("any", max_pages=1).fetch()

    assert [j.ats_id for j in jobs] == ["42"]
    assert served == {1: 1}


@pytest.mark.usefixtures("_two_per_page")
def test_bounded_fetch_reads_its_pages_once(httpx_mock) -> None:
    served = _serve_pages(
        httpx_mock,
        {1: [_ids("11", "12", total="40")], 2: [_ids("12", "13", total="40")]},
    )

    jobs = JobBankCAScraper("any", max_pages=2).fetch()

    assert sorted(job.ats_id for job in jobs) == ["11", "12", "13"]
    assert served == {1: 1, 2: 1}


def test_default_full_run_fails_at_safety_limit(
    httpx_mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ats_scrapers.scrapers.jobbankca as jobbank

    monkeypatch.setattr(jobbank, "MAX_PAGES", 1)
    httpx_mock.add_response(url=_SEARCH_RE, html=_page([_article(job_id="42")]))
    with pytest.raises(ScraperError, match="safety limit"):
        JobBankCAScraper("any").fetch()


def test_count_crossing_the_safety_limit_during_a_pass_fails(
    httpx_mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """200 results fill the 2-page limit; 201 announced on page 2 would need
    a third page. The 200 collected meet the coverage threshold, but the
    catalogue no longer fits and the scrape must not pass as complete."""
    import ats_scrapers.scrapers.jobbankca as jobbank

    monkeypatch.setattr(jobbank, "MAX_PAGES", 2)
    monkeypatch.setattr(jobbank, "PAGE_SIZE", 100)
    _serve_pages(
        httpx_mock,
        {
            1: [_ids(*(str(1000 + i) for i in range(100)), total="200")],
            2: [_ids(*(str(2000 + i) for i in range(100)), total="201")],
        },
    )

    with pytest.raises(ScraperError, match="201 results, beyond its 2-page"):
        JobBankCAScraper("any").fetch()


def test_page_without_an_announced_count_raises(httpx_mock) -> None:
    html_text = _page([_article(job_id="1")]).replace(
        '>62,139<', '><'
    )
    httpx_mock.add_response(url=_SEARCH_RE, html=html_text)

    with pytest.raises(ScraperError, match="announced no result count"):
        JobBankCAScraper("any").fetch()


@pytest.mark.parametrize(
    ("markup", "expected"),
    [
        ('<span class="found" id="results-count">68,763</span> results', 68763),
        ('<span class="found" id="results-count"> 68 763 </span>', 68763),
        ('<span id="results-count">0</span>', 0),
        ('<span id="results-count"></span>', None),
        ("<html></html>", None),
    ],
)
def test_announced_total(markup: str, expected: int | None) -> None:
    from ats_scrapers.scrapers.jobbankca import _announced_total

    assert _announced_total(markup) == expected


def test_unparseable_articles_raise_instead_of_ending(httpx_mock) -> None:
    malformed = (
        '<span class="found" id="results-count">1</span>'
        '<article id="article-42"><div>changed markup</div></article>'
    )
    httpx_mock.add_response(url=_SEARCH_RE, html=malformed)
    with pytest.raises(ScraperError, match="1 articles but parsed 0"):
        JobBankCAScraper("any").fetch()


def test_mixed_valid_and_unparseable_articles_raise(httpx_mock) -> None:
    html_text = _page([_article(job_id="1")]).replace(
        "</body>",
        '<article id="article-2"><div>changed markup</div></article></body>',
    )
    httpx_mock.add_response(url=_SEARCH_RE, html=html_text)

    with pytest.raises(ScraperError, match="2 articles but parsed 1"):
        JobBankCAScraper("any").fetch()


def test_full_catalogue_rejects_empty_first_page(httpx_mock) -> None:
    httpx_mock.add_response(url=_SEARCH_RE, html=_page([]))

    with pytest.raises(ScraperError, match="returned no jobs"):
        JobBankCAScraper("any").fetch()


def test_persistent_500_raises(httpx_mock) -> None:
    httpx_mock.add_response(url=_SEARCH_RE, status_code=500, is_reusable=True)
    with pytest.raises(ScraperError):
        JobBankCAScraper("any").fetch()


def test_block_page_with_no_result_marker_raises(httpx_mock) -> None:
    httpx_mock.add_response(url=_SEARCH_RE, html="<html>blocked</html>")
    with pytest.raises(ScraperError, match="lacked result markup"):
        JobBankCAScraper("any").fetch()


# The notice Job Bank serves, with HTTP 200, on every page while it is down for
# maintenance.
_OUTAGE_PAGE = """<!DOCTYPE html><html lang="en"><head><title>Outage / Interruption des
services</title></head><body><main><h1>Outage / Interruption des services</h1>
<p>Job Bank’s website will be unavailable due to system maintenance from 12:00 a.m.
to 7:00 a.m., Eastern Time (ET).</p><p>We apologize for any inconvenience this may
cause.</p><p>**********************************************************************</p>
<p>Le site Web du Guichet-Emplois ne sera pas disponible en raison de la maintenance du
système de 12h à 7h du matin, heure de l’Est (HE).</p><p>Nous sommes
désolés pour tout inconvénient que cette situation pourrait causer.</p>
</main></body></html>"""


def test_the_maintenance_notice_is_named(httpx_mock) -> None:
    httpx_mock.add_response(url=_SEARCH_RE, html=_OUTAGE_PAGE)
    with pytest.raises(ScraperError, match="down for maintenance: page=1"):
        JobBankCAScraper("any").fetch()


def test_postings_are_not_read_while_the_site_is_down(httpx_mock) -> None:
    scraper = JobBankCAScraper("jobbankca")
    first, second = (scraper._parse_job(_article(job_id=i)) for i in "12")
    assert first is not None and second is not None
    httpx_mock.add_response(url=str(first.url), text=_OUTAGE_PAGE)

    scraper.enrich_descriptions([first, second])

    assert (first.description, second.description) == (None, None)
    assert [str(r.url) for r in httpx_mock.get_requests()] == [str(first.url)]


def test_a_new_scrape_reads_postings_again(httpx_mock) -> None:
    scraper = JobBankCAScraper("any", max_pages=1)
    job = scraper._parse_job(_article(job_id="1"))
    assert job is not None
    httpx_mock.add_response(url=str(job.url), text=_OUTAGE_PAGE)
    scraper.enrich_descriptions([job])
    httpx_mock.add_response(url=_SEARCH_RE, html=_page([_article(job_id="2")]))
    [listed] = scraper.fetch()
    httpx_mock.add_response(url=str(listed.url), text=(
        '<div class="job-posting-details-body">'
        '<span property="description">Weld frames.</span></div>'
    ))

    assert scraper.get_description(listed) == "Weld frames."


# --- module-level helpers ---------------------------------------------------


@pytest.mark.parametrize("text,expected", [
    ("May 08, 2026", (2026, 5, 8)),
    ("January 1, 2026", (2026, 1, 1)),
    ("Dec 31, 2025", (2025, 12, 31)),
    ("May 08, 2026 Expires May 22, 2026", (2026, 5, 8)),
])
def test_parse_date_handles_english_formats(
    text: str, expected: tuple[int, int, int]
) -> None:
    d = _parse_date(text)
    assert d is not None
    assert (d.year, d.month, d.day) == expected


@pytest.mark.parametrize("text", [
    None, "", "garbage",
])
def test_parse_date_returns_none_for_unparseable(text: str | None) -> None:
    assert _parse_date(text) is None


def test_parse_date_handles_french_format() -> None:
    parsed = _parse_date("08 mai 2026")
    assert parsed is not None
    assert (parsed.year, parsed.month, parsed.day) == (2026, 5, 8)
    assert parsed.tzinfo is not None


def test_infer_is_remote_explicit_telework() -> None:
    assert _infer_is_remote("Remote", "x") is True
    assert _infer_is_remote("Telework", "x") is True
    assert _infer_is_remote("On site", "x") is False
    assert _infer_is_remote("Hybrid", "x") is None
    assert _infer_is_remote("Hybrid", "Remote Support Engineer") is None
    assert _infer_is_remote(None, "Senior Engineer") is None
    assert _infer_is_remote(None, "Senior Engineer (Remote)") is True


@pytest.mark.parametrize("location,expected", [
    ("Calgary, AB", "CA"),
    ("Burlington (ON)", "CA"),
    ("Toronto, Canada", "CA"),
    (None, "CA"),  # Job Bank is Canada-only.
    ("Whitehorse, YT", "CA"),
])
def test_infer_country_iso(location: str | None, expected: str) -> None:
    assert _infer_country_iso(location) == expected


def test_native_detail_uses_visible_sections_in_order(httpx_mock) -> None:
    scraper = JobBankCAScraper("jobbankca")
    job = scraper._parse_job(_article())
    assert job is not None
    httpx_mock.add_response(url=str(job.url), text="""
        <div class="job-posting-details-body">
          <span property="description">Short summary</span>
          <div class="main-job-posting-detail"><h3>Overview</h3><p>English</p>
            <h3>Responsibilities</h3><ul><li>Train staff</li></ul>
            <h3>Benefits</h3><p>Dental plan</p></div>
          <div id="employmentGroup"><p>Mentorship</p></div>
          <div class="job-audience"><p>Temporary residents can apply.</p></div>
          <aside>Similar jobs</aside></div>""")
    description = scraper.get_description(job)
    assert description is not None
    assert " ".join(description.split()) == (
        "Overview English Responsibilities Train staff Benefits Dental plan "
        "Mentorship Temporary residents can apply."
    )
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.parametrize(("markup", "expected"), [
    ('<span property="description">Repair &amp; calibrate instruments.</span>',
     "Repair & calibrate instruments."),
    ('<span property="description"></span><a href="https://example.com">View full posting</a>',
     None),
    ('<meta name="description" content="Look at this job opportunity">', None),
])
def test_partner_detail_uses_only_its_supplied_body(httpx_mock, markup, expected) -> None:
    scraper = JobBankCAScraper("jobbankca")
    job = scraper._parse_job(_article())
    assert job is not None
    httpx_mock.add_response(url=str(job.url), text=f'<div class="job-posting-details-body">{markup}</div>')
    assert scraper.get_description(job) == expected
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.parametrize(("language", "posting_path", "detail_url"), [
    ("en", "jobpostingtfw", "https://www.jobbank.gc.ca/jobsearch/jobpostingtfw/123"),
    ("fr", "jobposting", "https://www.guichetemplois.gc.ca/rechercheemplois/offredemploi/123"),
    ("fr", "jobpostingtfw", "https://www.guichetemplois.gc.ca/jobsearch/offredemploietet/123"),
])
def test_detail_fetch_preserves_route_and_language(httpx_mock, language, posting_path, detail_url):
    scraper = JobBankCAScraper("jobbankca", language=language)
    job = scraper._parse_job(_article(job_id="123", posting_path=posting_path))
    httpx_mock.add_response(url=detail_url, status_code=410)
    assert job is not None
    assert scraper.get_description(job) is None


@pytest.mark.parametrize(("term", "hours", "engagement", "labels", "status"), [
    ("Permanent employment", "Part time", "permanent",
     ["Bachelor's degree", "or equivalent experience"], "required"),
    ("Permanent", "Temps plein", "permanent", ["Diplôme collégial"], "required"),
    ("", "Full time", None, ["No degree, certificate or diploma"], None),
    ("", "Part time", None, ["Diploma preferred"], "preferred"),
    ("", "Part time", None, ["Diploma (optional)"], "optional"),
    ("", "Temps partiel", None, ["Diplôme facultatif"], "optional"),
    ("Term or contract", "Full time", None, ["College/CEGEP"], "required"),
    ("Temporaire", "Temps partiel", "temporary", ["Aucun certificat, diplôme ou grade"], None),
])
def test_jobbank_detail_classifies_only_role_properties(httpx_mock, term, hours, engagement, labels, status):
    scraper = JobBankCAScraper("any")
    job = scraper._parse_job(_article(job_id="123"))
    assert job is not None
    education = "".join(f"<li>{label}</li>" for label in labels)
    httpx_mock.add_response(text=f"""
        <div class="job-posting-details-body">
        <span property="employmentType">{term}<span>{hours}</span></span>
        <ul property="educationRequirements qualification">{education}</ul>
        <p property="experienceRequirements qualification">Two years</p>
        </div>""")
    assert scraper.get_description(job) is None
    assert job.engagement_type == engagement
    assert job.workload_percentages is None
    assert job.raw["employment_terms"] == job.commitment == f"{term} {hours}".strip()
    assert job.raw["education_requirements"] == [" ".join(labels)]
    if status is None:
        assert job.education_requirements is None
    else:
        assert [(r.label, r.requirement) for r in job.education_requirements] == [
            (" ".join(labels), status)
        ]
    assert len(httpx_mock.get_requests()) == 1


def test_unavailable_postings_leave_the_rest_of_the_batch_described(httpx_mock) -> None:
    scraper = JobBankCAScraper("jobbankca")
    timed_out, refused, served = (scraper._parse_job(_article(job_id=i)) for i in "123")
    assert timed_out is not None and refused is not None and served is not None
    httpx_mock.add_exception(
        httpx.ReadTimeout("timed out"), url=str(timed_out.url), is_reusable=True,
    )
    httpx_mock.add_response(url=str(refused.url), status_code=503, is_reusable=True)
    httpx_mock.add_response(url=str(served.url), text=(
        '<div class="job-posting-details-body">'
        '<span property="description">Weld frames.</span></div>'
    ))

    scraper.enrich_descriptions([timed_out, refused, served])

    assert (timed_out.description, refused.description) == (None, None)
    assert served.description == "Weld frames."
    # Each failed read was tried once more.
    asked = Counter(str(request.url) for request in httpx_mock.get_requests())
    assert asked == {str(timed_out.url): 2, str(refused.url): 2, str(served.url): 1}


def test_a_partner_posting_without_text_keeps_its_link(httpx_mock) -> None:
    scraper = JobBankCAScraper("jobbankca")
    partner, native = (scraper._parse_job(_article(job_id=i)) for i in "12")
    assert partner is not None and native is not None
    link = '<a id="externalJobLink" href="https://ca.indeed.com/viewjob?jk=7a">View the full job posting</a>'
    httpx_mock.add_response(url=str(partner.url), text=(
        f'<div class="job-posting-details-body"><span property="description"></span>{link}</div>'
    ))
    httpx_mock.add_response(url=str(native.url), text=(
        '<div class="job-posting-details-body">'
        f'<span property="description">Weld frames.</span>{link}</div>'
    ))

    assert scraper.get_description(partner) is None
    assert partner.raw["external_posting"] == "https://ca.indeed.com/viewjob?jk=7a"
    # A posting with its own text needs no link.
    assert scraper.get_description(native) == "Weld frames."
    assert "external_posting" not in native.raw


def test_postings_and_pages_are_spread_over_the_routes(monkeypatch) -> None:
    import ats_scrapers.scrapers.jobbankca as jb

    used: Counter[str | None] = Counter()

    class Client:
        def __init__(self, *, proxy=None, **_kw) -> None:
            self.proxy = proxy

        def close(self) -> None:
            return None

        def get(self, url, **_kw):
            used[self.proxy] += 1
            if self.proxy == "http://down":
                raise httpx.ConnectError("refused")
            return httpx.Response(200, text=(
                '<div class="job-posting-details-body">'
                '<span property="description">Weld frames.</span></div>'
            ), request=httpx.Request("GET", url))

    monkeypatch.setattr(jb.httpx, "Client", Client)
    scraper = JobBankCAScraper("jobbankca", proxies=[None, "http://down"])
    jobs = [scraper._parse_job(_article(job_id=str(i))) for i in range(4)]

    assert [scraper.get_description(job) for job in jobs] == ["Weld frames."] * 4
    # The route that refused each read passed it to the other.
    assert used[None] == 4 and used["http://down"] >= 1


@pytest.mark.usefixtures("_two_per_page")
def test_result_pages_move_off_a_failing_route(monkeypatch) -> None:
    import ats_scrapers.scrapers.jobbankca as jb

    pages = {1: _ids("1001", "1002", total="4"), 2: _ids("2001", "2002", total="4")}
    used: Counter[str | None] = Counter()

    class AsyncClient:
        def __init__(self, *, proxy=None, **_kw) -> None:
            self.proxy = proxy

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc) -> None:
            return None

        async def get(self, url, *, params, **_kw):
            used[self.proxy] += 1
            if self.proxy == "http://down":
                raise httpx.ConnectError("refused")
            return httpx.Response(200, text=pages[params["page"]])

    monkeypatch.setattr(jb.httpx, "AsyncClient", AsyncClient)
    jobs = JobBankCAScraper("any", proxies=[None, "http://down"]).fetch()

    assert sorted(job.ats_id for job in jobs) == ["1001", "1002", "2001", "2002"]
    assert used[None] == 2 and used["http://down"] >= 1


@pytest.mark.usefixtures("_two_per_page")
def test_a_long_retry_after_moves_the_page_to_another_route(monkeypatch) -> None:
    import time

    import ats_scrapers.scrapers.jobbankca as jb

    pages = {1: _ids("1001", "1002", total="4"), 2: _ids("2001", "2002", total="4")}
    used: Counter[str | None] = Counter()

    class AsyncClient:
        def __init__(self, *, proxy=None, **_kw) -> None:
            self.proxy = proxy

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc) -> None:
            return None

        async def get(self, url, *, params, **_kw):
            used[self.proxy] += 1
            if self.proxy == "http://busy":
                return httpx.Response(429, headers={"Retry-After": "600"})
            return httpx.Response(200, text=pages[params["page"]])

    monkeypatch.setattr(jb.httpx, "AsyncClient", AsyncClient)
    started = time.monotonic()
    jobs = JobBankCAScraper("any", proxies=[None, "http://busy"]).fetch()

    assert sorted(job.ats_id for job in jobs) == ["1001", "1002", "2001", "2002"]
    assert used["http://busy"] >= 1
    assert time.monotonic() - started < 5


@pytest.mark.usefixtures("_two_per_page")
def test_a_long_retry_after_on_the_only_route_fails_the_page(httpx_mock) -> None:
    def serve(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["page"])
        if page == 2:
            return httpx.Response(429, headers={"Retry-After": "600"})
        return httpx.Response(200, text=_ids(f"{page}1", f"{page}2", total="8"))

    httpx_mock.add_callback(serve, url=_SEARCH_RE, is_reusable=True)

    with pytest.raises(ScraperError, match="page=2 and asked to retry after 600s"):
        JobBankCAScraper("any", max_pages=3).fetch()


def test_a_failed_posting_read_is_tried_on_another_route(monkeypatch) -> None:
    import ats_scrapers.scrapers.jobbankca as jb

    tried: list[tuple[str, str | None]] = []

    class Client:
        def __init__(self, *, proxy=None, **_kw) -> None:
            self.proxy = proxy

        def close(self) -> None:
            return None

        def get(self, url, **_kw):
            tried.append((url, self.proxy))
            if self.proxy == "http://down":
                return httpx.Response(503, request=httpx.Request("GET", url))
            return httpx.Response(200, text=(
                '<div class="job-posting-details-body">'
                '<span property="description">Weld frames.</span></div>'
            ), request=httpx.Request("GET", url))

    monkeypatch.setattr(jb.httpx, "Client", Client)
    scraper = JobBankCAScraper("jobbankca", proxies=["http://down", "http://up"])
    jobs = [scraper._parse_job(_article(job_id=str(i))) for i in range(6)]

    assert [scraper.get_description(job) for job in jobs] == ["Weld frames."] * 6
    # A read refused on one route went to the other.
    by_url: dict[str, list[str | None]] = {}
    for url, proxy in tried:
        by_url.setdefault(url, []).append(proxy)
    assert set(map(tuple, by_url.values())) <= {("http://down", "http://up"), ("http://up",)}


def test_least_busy_route_goes_round_and_avoids_the_failed_one() -> None:
    import ats_scrapers.scrapers.jobbankca as jb

    assert [jb._least_busy([0, 0, 0], turn, None) for turn in range(4)] == [0, 1, 2, 0]
    assert jb._least_busy([0, 0, 0], 0, 0) == 1
    assert jb._least_busy([2, 1, 0], 0, 2) == 1
    # The one route is used even when it failed.
    assert jb._least_busy([0], 0, 0) == 0


def test_close_releases_the_posting_clients(httpx_mock) -> None:
    scraper = JobBankCAScraper("jobbankca")
    job = scraper._parse_job(_article(job_id="1"))
    assert job is not None
    httpx_mock.add_response(url=str(job.url), text=(
        '<div class="job-posting-details-body">'
        '<span property="description">Weld frames.</span></div>'
    ))
    scraper.get_description(job)
    [client] = scraper._detail_clients.values()

    scraper.close()

    assert client.is_closed and not scraper._detail_clients


@pytest.mark.parametrize(
    ("proxies", "expected"),
    [([None, "http://p"], [False, True]), (None, [True])],
)
def test_a_listed_direct_route_ignores_the_environment_s_proxy(
    monkeypatch, proxies, expected,
) -> None:
    import ats_scrapers.scrapers.jobbankca as jb

    seen: list[bool] = []

    class Client:
        def __init__(self, *, trust_env=True, **_kw) -> None:
            seen.append(trust_env)

        def close(self) -> None:
            return None

        def get(self, url, **_kw):
            return httpx.Response(404, request=httpx.Request("GET", url))

    monkeypatch.setattr(jb.httpx, "Client", Client)
    scraper = JobBankCAScraper("jobbankca", proxies=proxies)
    for i in range(len(expected)):
        job = scraper._parse_job(_article(job_id=str(i)))
        assert job is not None
        scraper.get_description(job)

    assert seen == expected


def test_each_route_carries_two_posting_reads_at_once() -> None:
    import threading
    from concurrent.futures import ThreadPoolExecutor

    import ats_scrapers.scrapers.jobbankca as jb

    lock = threading.Lock()
    in_flight: dict[str | None, int] = {}
    most: dict[str | None, int] = {}
    release = threading.Event()

    class Client:
        def __init__(self, *, proxy=None, **_kw) -> None:
            self.proxy = proxy

        def close(self) -> None:
            return None

        def get(self, url, **_kw):
            with lock:
                in_flight[self.proxy] = in_flight.get(self.proxy, 0) + 1
                most[self.proxy] = max(most.get(self.proxy, 0), in_flight[self.proxy])
                if sum(in_flight.values()) == 4:
                    release.set()
            release.wait(5)
            with lock:
                in_flight[self.proxy] -= 1
            return httpx.Response(200, text=(
                '<div class="job-posting-details-body">'
                '<span property="description">Weld frames.</span></div>'
            ), request=httpx.Request("GET", url))

    original = jb.httpx.Client
    jb.httpx.Client = Client
    try:
        scraper = JobBankCAScraper("jobbankca", proxies=[None, "http://b"])
        jobs = [scraper._parse_job(_article(job_id=str(i))) for i in range(8)]
        with ThreadPoolExecutor(8) as pool:
            texts = list(pool.map(scraper.get_description, jobs))
    finally:
        jb.httpx.Client = original

    assert texts == ["Weld frames."] * 8
    assert most == {None: 2, "http://b": 2}


@pytest.mark.usefixtures("_two_per_page")
def test_each_route_carries_two_result_pages_at_once(monkeypatch) -> None:
    import ats_scrapers.scrapers.jobbankca as jb

    pages = {n: _ids(f"{n}001", f"{n}002", total="20") for n in range(1, 11)}
    in_flight: dict[str | None, int] = {}
    most: dict[str | None, int] = {}

    class AsyncClient:
        def __init__(self, *, proxy=None, **_kw) -> None:
            self.proxy = proxy

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc) -> None:
            return None

        async def get(self, url, *, params, **_kw):
            in_flight[self.proxy] = in_flight.get(self.proxy, 0) + 1
            most[self.proxy] = max(most.get(self.proxy, 0), in_flight[self.proxy])
            await asyncio.sleep(0.01)
            in_flight[self.proxy] -= 1
            return httpx.Response(200, text=pages[params["page"]])

    monkeypatch.setattr(jb.httpx, "AsyncClient", AsyncClient)
    jobs = JobBankCAScraper("any", proxies=[None, "http://b"]).fetch()

    assert len(jobs) == 20
    assert most == {None: 2, "http://b": 2}
