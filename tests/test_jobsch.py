"""Tests for the jobs.ch scraper.

Pin the parsing contract, the offset-based pagination plan
(``total_hits / per_page``), and the ``_links.detail_*`` URL
preference (we want the localized URL when present, fall back to a
constructed canonical English URL otherwise).
"""

from __future__ import annotations

import asyncio
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from ats_scrapers.exceptions import ScraperError
from ats_scrapers.models import ATSType, WorkloadPercentages
from ats_scrapers.scrapers import JobsChScraper, ScraperRegistry

_API_RE = re.compile(r"^https://www\.jobs\.ch/api/v1/public/search(?:\?|$)")


# Retry pacing is zeroed suite-wide by the `_no_retry_delays` fixture
# in conftest.py — the shared fetch layer replaced the per-scraper
# retry constants.
@pytest.fixture(autouse=True)
def _detail_page_stub(httpx_mock) -> None:
    def default_detail(request):
        return httpx.Response(200, json={
            "job_id": request.url.path.split("/")[-1],
            "template_text": "<div>Build Swiss products.</div>",
        })

    httpx_mock.add_callback(default_detail, url=re.compile(
        r"^https://www\.jobs\.ch/api/v1/public/search/job/(?!meta-1$|detail-test$|gone$|block-)"
    ), is_reusable=True, is_optional=True)


def _doc(
    *,
    job_id: str,
    title: str,
    company: str = "Acme AG",
    place: str = "Zürich",
    grades: list[int] | None = None,
    languages: list[str] | None = None,
    detail_de: str | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "job_id": job_id,
        "title": title,
        "company_name": company,
        "company_id": 1234,
        "place": place,
        "is_active": True,
        "is_paid": True,
        "publication_date": "2026-05-07T10:57:08+02:00",
        "employment_grades": grades if grades is not None else [100],
        "language_skills": [
            {"language": lang, "level": 1} for lang in (languages or ["de"])
        ],
        "company_segmentation": "gu",
    }
    if detail_de:
        out["_links"] = {"detail_de": {"href": detail_de, "templated": False}}
    return out


def _page(docs: list[dict], total_hits: int) -> dict:
    return {"documents": docs, "total_hits": total_hits, "start": 0, "rows": 20}


# --- registry ---------------------------------------------------------------


def test_registry_resolves_jobsch() -> None:
    assert ScraperRegistry.get(ATSType.JOBSCH) is JobsChScraper


# --- happy path -------------------------------------------------------------


def test_parses_full_doc(httpx_mock) -> None:
    httpx_mock.add_response(
        url=_API_RE,
        json=_page([_doc(
            job_id="abc-123",
            title="Senior Software Engineer",
            company="Acme AG",
            place="Zürich",
            grades=[100],
            languages=["de", "en"],
            detail_de="https://www.jobs.ch/de/stellenangebote/detail/abc-123/",
        )], total_hits=1),
    )
    jobs = JobsChScraper("any", query_seeds=()).fetch()
    assert len(jobs) == 1
    j = jobs[0]
    assert j.ats_type is ATSType.JOBSCH
    assert j.ats_id == "abc-123"
    assert j.title == "Senior Software Engineer"
    assert j.company == "Acme AG"
    assert j.location == "Zürich, Switzerland"
    assert j.country_iso == "CH"
    assert j.employment_type == "FULL_TIME"
    assert j.posted_at is not None
    assert j.raw is not None
    assert j.raw["languages"] == ["de", "en"]
    assert j.raw["employment_grades"] == [100]
    assert j.description == "Build Swiss products."
    # _links.detail_de is preferred over the constructed fallback URL.
    assert str(j.url) == "https://www.jobs.ch/de/stellenangebote/detail/abc-123/"


def test_skips_publication_notice_when_api_and_page_have_no_body(httpx_mock) -> None:
    httpx_mock.add_response(
        url=_API_RE,
        json=_page([
            _doc(
                job_id="meta-1",
                title="Engineer",
                detail_de="https://example.com/jobs/meta-1/",
            )
        ], total_hits=1),
    )
    httpx_mock.add_response(url="https://www.jobs.ch/api/v1/public/search/job/meta-1", json={})
    httpx_mock.add_response(
        url="https://example.com/jobs/meta-1/",
        text=(
            "<html><head><meta content='Apply now for this job!' "
            "name='description'></head></html>"
        ),
    )

    jobs = JobsChScraper("any", query_seeds=()).fetch()

    assert jobs[0].description is None


def test_falls_back_to_canonical_url_when_no_links(httpx_mock) -> None:
    """Some rows ship without ``_links``; build a canonical URL from the
    job_id rather than emit a half-broken row."""
    httpx_mock.add_response(
        url=_API_RE,
        json=_page([_doc(job_id="xyz-7", title="Engineer")], total_hits=1),
    )
    j = JobsChScraper("any", query_seeds=()).fetch()[0]
    assert str(j.url) == "https://www.jobs.ch/en/vacancies/detail/xyz-7/"


def test_part_time_employment_type(httpx_mock) -> None:
    """All grades < 100 → PART_TIME."""
    httpx_mock.add_response(
        url=_API_RE,
        json=_page([_doc(job_id="p1", title="X", grades=[50])], total_hits=1),
    )
    assert JobsChScraper("any", query_seeds=()).fetch()[0].employment_type == "PART_TIME"


def test_mixed_grades_no_employment_type(httpx_mock) -> None:
    """[80, 100] is 'flexible' — leave employment_type None rather than
    pick one arbitrarily."""
    httpx_mock.add_response(
        url=_API_RE,
        json=_page([_doc(job_id="p1", title="X", grades=[80, 100])], total_hits=1),
    )
    assert JobsChScraper("any", query_seeds=()).fetch()[0].employment_type is None


# --- pagination -------------------------------------------------------------


def test_paginates_total_hits_into_offsets(httpx_mock) -> None:
    """First request reads ``total_hits``; subsequent fan-out requests
    cover ``[20, 40, 60, …]`` until the total is consumed."""
    # 50 total → 3 pages of 20 (last page short).
    httpx_mock.add_response(
        url=_API_RE,
        json=_page([_doc(job_id=f"a{i}", title=f"Job {i}") for i in range(20)],
                   total_hits=50),
    )
    httpx_mock.add_response(
        url=_API_RE,
        json=_page([_doc(job_id=f"b{i}", title=f"Job {i}") for i in range(20)],
                   total_hits=50),
    )
    httpx_mock.add_response(
        url=_API_RE,
        json=_page([_doc(job_id=f"c{i}", title=f"Job {i}") for i in range(10)],
                   total_hits=50),
    )
    jobs = JobsChScraper("any", query_seeds=()).fetch()
    assert len(jobs) == 50


def test_max_pages_truncates(httpx_mock) -> None:
    """Even if ``total_hits`` says 1000, ``max_pages=2`` must cap the
    fan-out at 1 follow-up page (probe = 1, total page-fetches = 2)."""
    # Probe page (start=0) → 20 unique ids a0..a19
    httpx_mock.add_response(
        url=_API_RE,
        json=_page([_doc(job_id=f"a{i}", title="X") for i in range(20)],
                   total_hits=1000),
    )
    # Fan-out page (start=20) → 20 different ids b0..b19. After
    # max_pages=2 cap we must NOT issue a 3rd request — if we do,
    # httpx_mock errors with 'no response' for the un-stubbed call.
    httpx_mock.add_response(
        url=_API_RE,
        json=_page([_doc(job_id=f"b{i}", title="X") for i in range(20)],
                   total_hits=1000),
    )
    jobs = JobsChScraper("any", max_pages=2, query_seeds=()).fetch()
    assert len(jobs) == 40


def test_no_fanout_when_total_under_per_page(httpx_mock) -> None:
    """If total_hits ≤ 20, just keep the first response and stop."""
    httpx_mock.add_response(
        url=_API_RE,
        json=_page([_doc(job_id="solo", title="Only")], total_hits=1),
    )
    jobs = JobsChScraper("any", query_seeds=()).fetch()
    assert len(jobs) == 1


def test_enriches_after_cross_seed_dedupe(httpx_mock) -> None:
    httpx_mock.add_response(
        url=_API_RE,
        json=_page([_doc(job_id="dupe", title="Engineer")], total_hits=1),
    )
    httpx_mock.add_response(
        url=_API_RE,
        json=_page([_doc(job_id="dupe", title="Engineer")], total_hits=1),
    )

    jobs = JobsChScraper("any", query_seeds=("engineer",)).fetch()

    assert [j.ats_id for j in jobs] == ["dupe"]
    detail_requests = httpx_mock.get_requests(
        url=re.compile(r"^https://www\.jobs\.ch/api/v1/public/search/job/dupe$")
    )
    assert len(detail_requests) == 1


def _fake_search(docs: list[dict[str, Any]]):
    """Serve ``docs`` with the API's date filter and 2,000-row window.

    Each doc's ``_published`` is the local ``Y-m-d H:i:s`` time the
    ``publication-date-from`` (inclusive) / ``-to`` (exclusive) pair filters on.
    """

    def respond(request: httpx.Request) -> httpx.Response:
        params = {k: v[0] for k, v in parse_qs(urlsplit(str(request.url)).query).items()}
        start = int(params.get("start", 0))
        if start >= 2000:
            return httpx.Response(422, json={"errors": []})
        lo = params.get("publication-date-from")
        hi = params.get("publication-date-to")
        matches = [
            d for d in docs
            if lo is None or lo <= d["_published"] < hi
        ]
        return httpx.Response(200, json=_page(matches[start:start + 20], len(matches)))

    return respond


def _dated_docs(count: int) -> list[dict[str, Any]]:
    """``count`` postings first published one minute apart from 2026-01-01."""
    first = datetime(2026, 1, 1)
    docs = []
    for i in range(count):
        doc = _doc(job_id=f"j{i}", title=f"Job {i}")
        doc["_published"] = (first + timedelta(minutes=i)).strftime("%Y-%m-%d %H:%M:%S")
        docs.append(doc)
    return docs


def test_splits_publication_dates_past_the_row_window(httpx_mock) -> None:
    httpx_mock.add_callback(_fake_search(_dated_docs(4_500)), url=_API_RE, is_reusable=True)

    jobs = JobsChScraper("any", include_descriptions=False).fetch()

    assert len(jobs) == 4_500


# --- 403 blocks -------------------------------------------------------------


@pytest.fixture(autouse=True)
def _no_block_pauses(monkeypatch) -> None:
    from ats_scrapers.scrapers import jobsch

    monkeypatch.setattr(jobsch, "BLOCK_PAUSES", (0.0,) * 5)
    monkeypatch.setattr(jobsch, "PACED_RATES", (1e6,))
    monkeypatch.setattr(jobsch, "SPREAD_RATE", 1e6)
    monkeypatch.delenv("ATS_SCRAPERS_PROXY", raising=False)
    monkeypatch.delenv("PROXY", raising=False)


@pytest.fixture
def _proxy_env(monkeypatch) -> None:
    monkeypatch.setenv("PROXY", "http://proxy.example:8080:user:secret")


def _blocking(serve, refuse):
    """Answer 403 when ``refuse(params, index, repeat)`` holds, else ``serve``.

    ``index`` counts every earlier request, ``repeat`` the earlier ones with
    the same query string.
    """
    asked: dict[str, int] = {}
    count = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal count
        params = {k: v[0] for k, v in parse_qs(urlsplit(str(request.url)).query).items()}
        key = str(request.url.query)
        index, repeat = count, asked.get(key, 0)
        count += 1
        asked[key] = repeat + 1
        if refuse(params, index, repeat):
            return httpx.Response(403, text="<html>blocked</html>")
        return serve(request)

    return respond


def test_window_refused_through_the_proxy_is_retried(httpx_mock, _proxy_env) -> None:
    """The direct probe is refused, then two asks for each newer window's
    first page: the windows that hold most of the board are read anyway."""

    def refuse(params: dict[str, str], index: int, repeat: int) -> bool:
        newer_window = "2026-01-02" <= params.get("publication-date-from", "") < "2026-02"
        return index == 0 or (newer_window and params["start"] == "0" and repeat < 2)

    respond = _blocking(_fake_search(_dated_docs(4_500)), refuse)
    httpx_mock.add_callback(respond, url=_API_RE, is_reusable=True)

    jobs = JobsChScraper("any", include_descriptions=False).fetch()

    assert len(jobs) == 4_500


def test_page_refused_through_the_proxy_is_retried(httpx_mock, _proxy_env) -> None:
    def refuse(params: dict[str, str], index: int, repeat: int) -> bool:
        return index == 0 or (params["start"] == "40" and repeat == 0)

    respond = _blocking(_fake_search(_dated_docs(4_500)), refuse)
    httpx_mock.add_callback(respond, url=_API_RE, is_reusable=True)

    jobs = JobsChScraper("any", include_descriptions=False).fetch()

    assert len(jobs) == 4_500


def test_block_that_outlasts_every_pause_fails_the_fetch(httpx_mock, _proxy_env) -> None:
    from ats_scrapers.scrapers import jobsch

    def refuse(params: dict[str, str], index: int, repeat: int) -> bool:
        return index == 0 or "publication-date-from" in params

    respond = _blocking(_fake_search(_dated_docs(4_500)), refuse)
    httpx_mock.add_callback(respond, url=_API_RE, is_reusable=True)

    with pytest.raises(ScraperError, match="for the block to lift"):
        JobsChScraper("any", include_descriptions=False).fetch()

    dated = [
        r for r in httpx_mock.get_requests(url=_API_RE)
        if b"publication-date-from" in r.url.query
    ]
    assert len(dated) == len(jobsch.BLOCK_PAUSES) + 1


def test_block_after_the_first_answer_is_waited_out_without_a_proxy(httpx_mock) -> None:
    def refuse(params: dict[str, str], index: int, repeat: int) -> bool:
        return 150 <= index < 155

    respond = _blocking(_fake_search(_dated_docs(4_500)), refuse)
    httpx_mock.add_callback(respond, url=_API_RE, is_reusable=True)

    jobs = JobsChScraper("any", include_descriptions=False).fetch()

    assert len(jobs) == 4_500


def test_request_in_flight_at_a_403_is_not_resent_during_the_pause(
    httpx_mock, monkeypatch,
) -> None:
    """Pages 20 to 80 go out together: 20 is refused while 40 still waits for
    its answer. Nothing may reach the site until the pause is over."""
    from ats_scrapers import fetch as fetch_module
    from ats_scrapers.scrapers import jobsch

    monkeypatch.setattr(jobsch, "BLOCK_PAUSES", (0.5,))
    waiting: set[asyncio.Future[None]] = set()
    real_aclose = fetch_module.Fetcher.aclose

    async def aclose(self) -> None:
        # Closing the pool drops every connection still waiting for an answer.
        for answer in waiting:
            if not answer.done():
                answer.set_exception(httpx.ReadError("connection closed"))
        await real_aclose(self)

    monkeypatch.setattr(fetch_module.Fetcher, "aclose", aclose)
    serve = _fake_search(_dated_docs(100))
    sent: list[float] = []
    refused_at: list[float] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        loop = asyncio.get_running_loop()
        sent.append(loop.time())
        start = parse_qs(urlsplit(str(request.url)).query)["start"][0]
        if start == "20" and not refused_at:
            await asyncio.sleep(0.05)
            refused_at.append(loop.time())
            return httpx.Response(403, text="<html>blocked</html>")
        if start == "40" and len(sent) <= 5:
            answer = loop.create_future()
            waiting.add(answer)
            loop.call_later(0.2, lambda: answer.done() or answer.set_result(None))
            try:
                await answer
            finally:
                waiting.discard(answer)
        return serve(request)

    httpx_mock.add_callback(respond, url=_API_RE, is_reusable=True)

    jobs = JobsChScraper("any", include_descriptions=False).fetch()

    assert len(jobs) == 100
    during_pause = [t for t in sent if refused_at[0] < t < refused_at[0] + 0.4]
    assert during_pause == []


def test_refused_first_request_without_a_proxy_raises_at_once(httpx_mock) -> None:
    httpx_mock.add_response(url=_API_RE, status_code=403, is_reusable=True)

    with pytest.raises(ScraperError, match="no PROXY env var is set"):
        JobsChScraper("any", include_descriptions=False).fetch()

    assert len(httpx_mock.get_requests(url=_API_RE)) == 1


async def test_pauses_grow_until_a_request_sent_after_one_is_answered(monkeypatch) -> None:
    from ats_scrapers.scrapers import jobsch

    monkeypatch.setattr(jobsch, "BLOCK_PAUSES", (1.0, 2.0, 3.0))
    monkeypatch.setattr(jobsch, "PACED_RATES", (2.0, 1.0))
    now = asyncio.get_running_loop().time
    throttle = jobsch._Throttle()

    assert throttle.pause() == 1.0
    assert throttle.paused_since(-1.0)
    throttle.passed(sent_at=-1.0)
    assert throttle.pause() == 2.0
    assert throttle.interval == 0.5

    throttle.passed(sent_at=now())
    assert throttle.pause() == 1.0
    assert throttle.interval == 1.0
    assert (throttle.pause(), throttle.pause()) == (2.0, 3.0)
    assert throttle.spent


def _undated_board(date_status: int = 200):
    """A 5,000-posting board whose search ignores, or rejects, the date filter."""
    docs = [_doc(job_id=f"j{i}", title=f"Job {i}") for i in range(5_000)]

    def respond(request: httpx.Request) -> httpx.Response:
        params = {k: v[0] for k, v in parse_qs(urlsplit(str(request.url)).query).items()}
        start = int(params.get("start", 0))
        if start >= 2000 or ("publication-date-from" in params and date_status != 200):
            return httpx.Response(422, json={"errors": []})
        return httpx.Response(200, json=_page(docs[start:start + 20], len(docs)))

    return respond


def test_search_that_ignores_the_date_filter_raises(httpx_mock) -> None:
    httpx_mock.add_callback(_undated_board(), url=_API_RE, is_reusable=True)

    with pytest.raises(ScraperError, match="no longer filters by publication date"):
        JobsChScraper("any", include_descriptions=False).fetch()

    assert len(httpx_mock.get_requests()) < 200


def test_search_that_rejects_a_date_window_raises(httpx_mock) -> None:
    httpx_mock.add_callback(_undated_board(date_status=422), url=_API_RE, is_reusable=True)

    with pytest.raises(ScraperError, match="rejected the search"):
        JobsChScraper("any", include_descriptions=False).fetch()


def test_date_walk_stops_at_its_window_ceiling(httpx_mock, monkeypatch) -> None:
    from ats_scrapers.scrapers import jobsch

    monkeypatch.setattr(jobsch, "MAX_DATE_WINDOWS", 3)
    httpx_mock.add_callback(_fake_search(_dated_docs(4_500)), url=_API_RE, is_reusable=True)

    with pytest.raises(ScraperError, match="passed 3 windows"):
        JobsChScraper("any", include_descriptions=False).fetch()


# --- defensive --------------------------------------------------------------


def test_skips_doc_missing_id_or_title(httpx_mock) -> None:
    httpx_mock.add_response(
        url=_API_RE,
        json=_page([
            _doc(job_id="ok", title="Good"),
            {"job_id": "no-title"},
            {"title": "no-id"},
        ], total_hits=3),
    )
    jobs = JobsChScraper("any", query_seeds=()).fetch()
    assert [j.ats_id for j in jobs] == ["ok"]


def test_persistent_500_raises(httpx_mock) -> None:
    httpx_mock.add_response(url=_API_RE, status_code=500, is_reusable=True)
    with pytest.raises(ScraperError):
        JobsChScraper("any", query_seeds=()).fetch()


@pytest.mark.parametrize("defer", [True, False])
def test_detail_returns_original_sections(httpx_mock, defer) -> None:
    doc = _doc(job_id="detail-test", title="Mitarbeiter")
    doc.update(preview="SEO teaser...")
    httpx_mock.add_response(url=_API_RE, json=_page([doc], 1))
    httpx_mock.add_response(url="https://www.jobs.ch/api/v1/public/search/job/detail-test", json={
        "job_id": "detail-test", "template_text": "<h2>Aufgaben</h2><p>C++ &amp; C#.</p>",
        "template_lead_text": "Unser Team", "template_contact_address": "<p>Kontakt</p>",
    })
    scraper = JobsChScraper("any", include_descriptions=not defer)
    job, = scraper.fetch()
    if defer:
        assert job.description is None and len(httpx_mock.get_requests()) == 1
    assert scraper.get_description(job) == "Unser Team\n\nAufgaben\nC++ & C#.\n\nKontakt"
    assert len(httpx_mock.get_requests()) == 2


def test_html_fallback_prefers_original_and_preserves_nested_sections(httpx_mock) -> None:
    scraper = JobsChScraper("any")
    job = scraper._parse(_doc(job_id="detail-test", title="Engineer"))
    httpx_mock.add_response(url="https://www.jobs.ch/api/v1/public/search/job/detail-test",
                            json={"job_id": "detail-test", "preview": "Teaser"})
    httpx_mock.add_response(url=str(job.url), text="""
      <script type="application/ld+json">{"@type":"JobPosting","description":"Translation"}</script>
      <section data-cy="vacancy-description"><div data-cy="info-block">Summary</div>
      <h4>About the job</h4><div>Original <b>text</b>.</div><p>Last paragraph.</p></section>""")
    assert scraper.get_description(job) == "Original text.\nLast paragraph."


def test_an_outage_notice_kept_as_the_posting_is_no_description(httpx_mock) -> None:
    notice = "<p>Due to maintenance, our service is currently suspended.</p><p>Request ID: aysy6S copy</p>"
    scraper = JobsChScraper("any")
    job = scraper._parse(_doc(job_id="detail-test", title="Analyst"))
    httpx_mock.add_response(json={"job_id": "detail-test", "template_text": notice, "template": f"<body>{notice}</body>"})
    httpx_mock.add_response(html=f'<div data-cy="vacancy-description">{notice}</div>')
    assert scraper.get_description(job) is None


def test_listing_body_needs_no_detail_request(httpx_mock) -> None:
    doc = _doc(job_id="inline", title="Tester")
    doc.update(template_text="<p>Test it.</p>")
    httpx_mock.add_response(url=_API_RE, json=_page([doc], 1))
    job, = JobsChScraper("any").fetch()
    assert job.description == "Test it."
    assert len(httpx_mock.get_requests()) == 1


def test_complete_template_in_api_avoids_page_fetch(httpx_mock) -> None:
    scraper = JobsChScraper("any")
    job = scraper._parse(_doc(job_id="detail-test", title="Tester"))
    httpx_mock.add_response(url="https://www.jobs.ch/api/v1/public/search/job/detail-test", json={
        "job_id": "detail-test", "template": "<html><head><title>SEO</title></head>"
        "<body><p>Test systems.</p><ul><li>Collaborate.</li></ul></body></html>",
    })
    assert scraper.get_description(job) == "Test systems.\nCollaborate."
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.parametrize(("grades", "ids", "percentages", "engagement"), [
    ([80, 85, 90, 95, 100], ["5"], [80, 85, 90, 95, 100], "permanent"),
    ([80, 100], ["1"], [80, 100], "temporary"),
    ([62.5, 0, 62.5], [2], [62.5, 0], "independent_contractor"),
    ([100], ["3"], [100], "internship"),
    ([60], ["6"], [60], "apprenticeship"),
    ("80–100%", ["4"], None, None),
    ([20, True], ["5", "1"], None, None),
    ([101], ["5", "unknown"], None, None),
    ([-1], [], None, None),
])
def test_jobsch_normalizes_explicit_choices_only(grades, ids, percentages, engagement):
    item = {**_doc(job_id="a", title="Engineer"), "employment_grades": grades,
            "employment_type_ids": ids}
    job = JobsChScraper("any")._parse(item)
    assert job is not None
    expected = WorkloadPercentages(values=percentages) if percentages else None
    assert job.workload_percentages == expected
    assert job.engagement_type == engagement
    assert job.raw["employment_grades"] == grades
    if ids:
        assert job.raw["employment_type_ids"] == ids


def test_jobsch_reads_detail_only_fields_in_existing_request(httpx_mock):
    scraper = JobsChScraper("any")
    job = scraper._parse(_doc(job_id="detail-test", title="Engineer"))
    httpx_mock.add_response(json={"job_id": "detail-test", "template_text": "Build systems.",
                                  "employment_type_ids": ["5"], "employment_grades": [60, 80]})
    assert scraper.get_description(job) == "Build systems."
    assert (job.engagement_type, job.employment_type) == ("permanent", "PART_TIME")
    assert job.workload_percentages == WorkloadPercentages(values=[60, 80])
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.parametrize(("grades", "display", "expected"), [
    ([], "80 – 100%", WorkloadPercentages(minimum=80, maximum=100)),
    ([], "62,5%", WorkloadPercentages(values=[62.5])),
    ([60, 80], "60 – 80%", WorkloadPercentages(values=[60, 80])),
    ([], "100–80%", None),
    ([], "120%", None),
    ([], "Part-time", None),
])
def test_explicit_workload_on_existing_page_fallback(httpx_mock, grades, display, expected):
    scraper = JobsChScraper("any")
    job = scraper._parse(_doc(job_id="detail-test", title="Engineer 50–90%", grades=grades))
    httpx_mock.add_response(url="https://www.jobs.ch/api/v1/public/search/job/detail-test",
                            json={"job_id": "detail-test"})
    httpx_mock.add_response(url=str(job.url), text=(
        '<article data-cy="vacancy-description">Travel 25%.</article>'
        f'<li data-cy="info-workload"><div><span>{display}</span></div></li>'
    ))
    assert scraper.get_description(job) == "Travel 25%."
    assert job.workload_percentages == expected
    assert len(httpx_mock.get_requests()) == 2


# --- detail routes ----------------------------------------------------------

_DETAIL = "https://www.jobs.ch/api/v1/public/search/job/detail-test"
_DETAIL_BODY = {"job_id": "detail-test", "template_text": "<p>Read it.</p>"}


@pytest.fixture
def _routes(monkeypatch) -> None:
    """Tag each detail request with the route its client takes."""
    from ats_scrapers.scrapers import jobsch

    class Tagged(httpx.AsyncClient):
        def __init__(self, *, proxy: str | None = None, **kwargs: Any) -> None:
            super().__init__(proxy=proxy, **kwargs)
            self.headers["X-Route"] = "proxy" if proxy else "direct"

    monkeypatch.setattr(jobsch, "httpx", SimpleNamespace(**{**vars(httpx), "AsyncClient": Tagged}))


def _detail_routes(httpx_mock) -> list[str]:
    return [r.headers["X-Route"] for r in httpx_mock.get_requests() if "/job/" in r.url.path]


def test_detail_refused_directly_is_read_through_the_proxy(httpx_mock, _proxy_env, _routes) -> None:
    scraper = JobsChScraper("any")
    one, two = (scraper._parse(_doc(job_id="detail-test", title=t)) for t in ("One", "Two"))
    httpx_mock.add_response(url=_DETAIL, match_headers={"X-Route": "direct"}, status_code=403)
    httpx_mock.add_response(
        url=_DETAIL, match_headers={"X-Route": "proxy"}, json=_DETAIL_BODY, is_reusable=True,
    )

    assert scraper.get_description(one) == "Read it."
    # The route that answered is asked first for the next posting.
    assert scraper.get_description(two) == "Read it."
    assert _detail_routes(httpx_mock) == ["direct", "proxy", "proxy"]


@pytest.mark.parametrize("refusal", [
    "403", httpx.ProxyError("402 Payment Required"), httpx.ConnectError("refused"),
    httpx.ConnectTimeout("timed out"),
])
def test_detail_the_proxy_refuses_after_the_search_fell_back_is_read_directly(
    httpx_mock, _proxy_env, _routes, refusal,
) -> None:
    httpx_mock.add_response(url=_API_RE, status_code=403)
    httpx_mock.add_response(url=_API_RE, json=_page([_doc(job_id="detail-test", title="One")], 1))
    if refusal == "403":
        httpx_mock.add_response(url=_DETAIL, match_headers={"X-Route": "proxy"}, status_code=403)
    else:
        httpx_mock.add_exception(refusal, url=_DETAIL, match_headers={"X-Route": "proxy"})
    httpx_mock.add_response(url=_DETAIL, match_headers={"X-Route": "direct"}, json=_DETAIL_BODY)

    job, = JobsChScraper("any").fetch()

    assert job.description == "Read it."
    assert _detail_routes(httpx_mock) == ["proxy", "direct"]


def test_job_page_refused_directly_is_read_through_the_proxy(httpx_mock, _proxy_env, _routes) -> None:
    scraper = JobsChScraper("any")
    job = scraper._parse(_doc(job_id="detail-test", title="One"))
    httpx_mock.add_response(url=_DETAIL, json={"job_id": "detail-test"}, is_reusable=True)
    httpx_mock.add_response(url=str(job.url), match_headers={"X-Route": "direct"}, status_code=403)
    httpx_mock.add_response(url=str(job.url), match_headers={"X-Route": "proxy"}, text="""
      <section data-cy="vacancy-description"><h4>About the job</h4>
      <div>Original <b>text</b>.</div></section>""")

    assert scraper.get_description(job) == "Original text."
    assert _detail_routes(httpx_mock) == ["direct", "proxy"]


def test_detail_refused_on_every_route_is_asked_once_on_each(httpx_mock, _proxy_env, _routes) -> None:
    scraper = JobsChScraper("any")
    job = scraper._parse(_doc(job_id="detail-test", title="One"))
    httpx_mock.add_response(url=_DETAIL, status_code=403, is_reusable=True)

    assert scraper.get_description(job) is None
    assert _detail_routes(httpx_mock) == ["direct", "proxy"]


def test_detail_refused_without_a_proxy_is_asked_once(httpx_mock, _routes) -> None:
    scraper = JobsChScraper("any")
    job = scraper._parse(_doc(job_id="detail-test", title="One"))
    httpx_mock.add_response(url=_DETAIL, status_code=403)

    assert scraper.get_description(job) is None
    assert _detail_routes(httpx_mock) == ["direct"]


# --- detail blocks ----------------------------------------------------------

_BLOCK_DETAIL = re.compile(r"^https://www\.jobs\.ch/api/v1/public/search/job/block-\d+$")


def _block_board(httpx_mock, count: int) -> list:
    """Jobs whose search answered, read without descriptions."""
    docs = [_doc(job_id=f"block-{i}", title=f"Job {i}") for i in range(count)]
    httpx_mock.add_response(url=_API_RE, json=_page(docs, count))
    return docs


def test_detail_block_is_waited_out_by_every_reading_thread(httpx_mock, monkeypatch) -> None:
    """A caller reads descriptions one job at a time from three threads. A block
    partway through holds them all, and every job is read once it lifts."""
    from ats_scrapers.scrapers import jobsch

    monkeypatch.setattr(jobsch, "BLOCK_PAUSES", (0.05,) * 5)
    _block_board(httpx_mock, 12)
    asked = 0
    lock = threading.Lock()

    def detail(request: httpx.Request) -> httpx.Response:
        nonlocal asked
        with lock:
            asked += 1
            refuse = 4 <= asked < 8
        if refuse:
            return httpx.Response(403, text="<html>blocked</html>")
        return httpx.Response(200, json={
            "job_id": request.url.path.split("/")[-1], "template_text": "<p>Full posting.</p>",
        })

    httpx_mock.add_callback(detail, url=_BLOCK_DETAIL, is_reusable=True)
    scraper = JobsChScraper("any", include_descriptions=False)
    jobs = scraper.fetch()

    with ThreadPoolExecutor(3) as pool:
        texts = list(pool.map(scraper.get_description, jobs))

    assert texts == ["Full posting."] * 12


def test_detail_block_that_outlasts_every_pause_ends_detail_requests(httpx_mock) -> None:
    from ats_scrapers.scrapers import jobsch

    _block_board(httpx_mock, 2)
    httpx_mock.add_response(url=_BLOCK_DETAIL, status_code=403, is_reusable=True)
    scraper = JobsChScraper("any", include_descriptions=False)
    one, two = scraper.fetch()

    assert scraper.get_description(one) is None
    assert scraper.get_description(two) is None
    assert len(httpx_mock.get_requests(url=_BLOCK_DETAIL)) == len(jobsch.BLOCK_PAUSES) + 1


def test_a_new_fetch_reopens_a_route_a_detail_block_closed(httpx_mock) -> None:
    _block_board(httpx_mock, 1)
    _block_board(httpx_mock, 1)
    refusing = True

    def detail(request: httpx.Request) -> httpx.Response:
        if refusing:
            return httpx.Response(403, text="<html>blocked</html>")
        return httpx.Response(200, json={"job_id": "block-0", "template_text": "<p>Full posting.</p>"})

    httpx_mock.add_callback(detail, url=_BLOCK_DETAIL, is_reusable=True)
    scraper = JobsChScraper("any", include_descriptions=False)
    job, = scraper.fetch()
    assert scraper.get_description(job) is None

    refusing = False
    job, = scraper.fetch()

    assert scraper.get_description(job) == "Full posting."


def test_no_detail_request_goes_over_a_route_once_it_closes(httpx_mock, monkeypatch) -> None:
    """Callers waiting for their paced turn when a block closes the route send nothing."""
    from ats_scrapers.scrapers import jobsch

    monkeypatch.setattr(jobsch, "PACED_RATES", (10.0,))
    _block_board(httpx_mock, 9)
    scraper = JobsChScraper("any", include_descriptions=False)
    jobs = scraper.fetch()
    closed_when_asked: list[bool] = []

    def detail(request: httpx.Request) -> httpx.Response:
        closed_when_asked.append(scraper._throttle(None).closed)
        return httpx.Response(403, text="<html>blocked</html>")

    httpx_mock.add_callback(detail, url=_BLOCK_DETAIL, is_reusable=True)

    with ThreadPoolExecutor(3) as pool:
        texts = list(pool.map(scraper.get_description, jobs))

    assert texts == [None] * 9
    assert closed_when_asked and not any(closed_when_asked)


def test_posting_goes_on_over_the_other_route_once_a_blocked_one_closes(
    httpx_mock, _proxy_env, _routes,
) -> None:
    from ats_scrapers.fetch import proxy_url_from_env
    from ats_scrapers.scrapers import jobsch

    scraper = JobsChScraper("any")
    for route in (None, proxy_url_from_env()):
        scraper._throttle(route).answered = True
    job = scraper._parse(_doc(job_id="detail-test", title="One"))
    httpx_mock.add_response(
        url=_DETAIL, match_headers={"X-Route": "direct"}, status_code=403, is_reusable=True,
    )
    asked = 0

    def proxy(request: httpx.Request) -> httpx.Response:
        nonlocal asked
        asked += 1
        # Refused until the direct route has spent its pauses and closed.
        if asked <= len(jobsch.BLOCK_PAUSES) + 1:
            return httpx.Response(403, text="<html>blocked</html>")
        return httpx.Response(200, json=_DETAIL_BODY)

    httpx_mock.add_callback(proxy, url=_DETAIL, match_headers={"X-Route": "proxy"}, is_reusable=True)

    assert scraper.get_description(job) == "Read it."


def test_job_page_waits_its_turn_after_the_api_request(httpx_mock) -> None:
    scraper = JobsChScraper("any")
    job = scraper._parse(_doc(job_id="detail-test", title="One"))
    scraper._throttle(None).interval = 0.3
    sent: list[float] = []

    def api(request: httpx.Request) -> httpx.Response:
        sent.append(time.monotonic())
        return httpx.Response(200, json={"job_id": "detail-test"})

    def page(request: httpx.Request) -> httpx.Response:
        sent.append(time.monotonic())
        return httpx.Response(200, text="""
          <section data-cy="vacancy-description"><div>Original text.</div></section>""")

    httpx_mock.add_callback(api, url=_DETAIL)
    httpx_mock.add_callback(page, url=str(job.url))

    assert scraper.get_description(job) == "Original text."
    assert sent[1] - sent[0] >= 0.25


def test_a_later_fetch_refused_directly_falls_back_to_the_proxy_at_once(
    httpx_mock, _proxy_env, monkeypatch,
) -> None:
    """The direct route answered an earlier fetch; refused at the next one's first
    request, it is refused outright, not blocked."""
    make_fetcher = JobsChScraper.make_fetcher

    def tagged(self, **overrides: Any):
        route = "proxy" if overrides.get("proxy") else "direct"
        return make_fetcher(self, headers={**JobsChScraper.default_headers, "X-Route": route}, **overrides)

    monkeypatch.setattr(JobsChScraper, "make_fetcher", tagged)
    board = _page([_doc(job_id="j1", title="One")], 1)
    httpx_mock.add_response(url=_API_RE, match_headers={"X-Route": "direct"}, json=board)
    scraper = JobsChScraper("any", include_descriptions=False)
    scraper.fetch()
    httpx_mock.add_response(
        url=_API_RE, match_headers={"X-Route": "direct"}, status_code=403, is_reusable=True,
    )
    httpx_mock.add_response(url=_API_RE, match_headers={"X-Route": "proxy"}, json=board)

    assert len(scraper.fetch()) == 1
    routes = [r.headers["X-Route"] for r in httpx_mock.get_requests(url=_API_RE)]
    assert routes == ["direct", "direct", "proxy"]


# --- routes spread over proxies ---------------------------------------------

_SPREAD = ("http://a.example:1", "http://b.example:1", "http://c.example:1")


@pytest.fixture
def _tagged_routes(monkeypatch) -> None:
    """Tag each search and detail request with the route it takes."""
    from ats_scrapers.scrapers import jobsch

    make_fetcher = JobsChScraper.make_fetcher

    def tagged(self, **overrides: Any):
        headers = {**JobsChScraper.default_headers, "X-Route": overrides.get("proxy") or "direct"}
        return make_fetcher(self, headers=headers, **overrides)

    class Tagged(httpx.AsyncClient):
        def __init__(self, *, proxy: str | None = None, **kwargs: Any) -> None:
            super().__init__(proxy=proxy, **kwargs)
            self.headers["X-Route"] = proxy or "direct"

    monkeypatch.setattr(JobsChScraper, "make_fetcher", tagged)
    monkeypatch.setattr(jobsch, "httpx", SimpleNamespace(**{**vars(httpx), "AsyncClient": Tagged}))


def _search_routes(httpx_mock) -> list[str]:
    return [r.headers["X-Route"] for r in httpx_mock.get_requests(url=_API_RE)]


def _by_route(serve, refuse):
    """Answer 403 when ``refuse(route, count)`` holds, ``count`` being the
    requests that route was sent before, else ``serve``."""
    asked: dict[str, int] = {}
    lock = threading.Lock()

    def respond(request: httpx.Request) -> httpx.Response:
        route = request.headers["X-Route"]
        with lock:
            count = asked.get(route, 0)
            asked[route] = count + 1
        if refuse(route, count):
            return httpx.Response(403, text="<html>blocked</html>")
        return serve(request)

    return respond


def test_search_is_spread_over_every_route(httpx_mock, _tagged_routes) -> None:
    httpx_mock.add_callback(_fake_search(_dated_docs(4_500)), url=_API_RE, is_reusable=True)

    jobs = JobsChScraper("any", include_descriptions=False, proxies=_SPREAD).fetch()

    assert len(jobs) == 4_500
    routes = _search_routes(httpx_mock)
    assert {route: routes.count(route) > 20 for route in _SPREAD} == dict.fromkeys(_SPREAD, True)


def test_route_refused_at_its_first_search_request_leaves_the_search(
    httpx_mock, _tagged_routes,
) -> None:
    refused = _SPREAD[1]
    respond = _by_route(_fake_search(_dated_docs(4_500)), lambda route, _: route == refused)
    httpx_mock.add_callback(respond, url=_API_RE, is_reusable=True)

    jobs = JobsChScraper("any", include_descriptions=False, proxies=_SPREAD).fetch()

    assert len(jobs) == 4_500
    assert _search_routes(httpx_mock).count(refused) == 1


def test_block_on_one_route_holds_only_that_route(httpx_mock, _tagged_routes, monkeypatch) -> None:
    from ats_scrapers.scrapers import jobsch

    monkeypatch.setattr(jobsch, "BLOCK_PAUSES", (0.5,))
    blocked = _SPREAD[0]
    serve = _fake_search(_dated_docs(4_500))
    sent: list[tuple[str, float]] = []
    refused_at: list[float] = []

    def respond(request: httpx.Request) -> httpx.Response:
        route = request.headers["X-Route"]
        sent.append((route, time.monotonic()))
        dated = "publication-date-from" in str(request.url)
        if route == blocked and dated and not refused_at and len(sent) > 20:
            refused_at.append(time.monotonic())
            return httpx.Response(403, text="<html>blocked</html>")
        return serve(request)

    httpx_mock.add_callback(respond, url=_API_RE, is_reusable=True)

    jobs = JobsChScraper("any", include_descriptions=False, proxies=_SPREAD).fetch()

    assert len(jobs) == 4_500
    during = [route for route, at in sent if refused_at[0] < at < refused_at[0] + 0.4]
    assert during
    assert blocked not in during


def test_search_over_routes_fails_once_every_route_outlasts_its_pauses(
    httpx_mock, _tagged_routes,
) -> None:
    respond = _by_route(_fake_search(_dated_docs(4_500)), lambda _, count: count >= 2)
    httpx_mock.add_callback(respond, url=_API_RE, is_reusable=True)

    with pytest.raises(ScraperError, match="for the block to lift"):
        JobsChScraper("any", include_descriptions=False, proxies=_SPREAD).fetch()


def test_last_route_refused_at_its_first_request_waits_the_block_out(
    httpx_mock, _tagged_routes,
) -> None:
    """Every route refused at first: the last one open waits out its block."""
    respond = _by_route(_fake_search(_dated_docs(100)), lambda route, count: count < 2)
    httpx_mock.add_callback(respond, url=_API_RE, is_reusable=True)

    jobs = JobsChScraper("any", include_descriptions=False, proxies=_SPREAD).fetch()

    assert len(jobs) == 100


def test_a_direct_route_never_takes_the_environment_proxy(
    httpx_mock, _tagged_routes, _proxy_env,
) -> None:
    httpx_mock.add_callback(_fake_search(_dated_docs(4_500)), url=_API_RE, is_reusable=True)

    jobs = JobsChScraper("any", include_descriptions=False, proxies=[None, _SPREAD[0]]).fetch()

    assert len(jobs) == 4_500
    assert set(_search_routes(httpx_mock)) == {"direct", _SPREAD[0]}


def test_details_are_spread_over_the_routes_not_refused(httpx_mock, _tagged_routes) -> None:
    docs = [_doc(job_id=f"block-{i}", title=f"Job {i}") for i in range(30)]
    refused = _SPREAD[2]
    httpx_mock.add_response(url=_API_RE, json=_page(docs, 30), is_reusable=True)

    def detail(request: httpx.Request) -> httpx.Response:
        if request.headers["X-Route"] == refused:
            return httpx.Response(403, text="<html>blocked</html>")
        return httpx.Response(200, json={
            "job_id": request.url.path.split("/")[-1], "template_text": "<p>Full posting.</p>",
        })

    httpx_mock.add_callback(detail, url=_BLOCK_DETAIL, is_reusable=True)
    scraper = JobsChScraper("any", include_descriptions=False, proxies=_SPREAD)
    jobs = scraper.fetch()

    with ThreadPoolExecutor(3) as pool:
        texts = list(pool.map(scraper.get_description, jobs))

    assert texts == ["Full posting."] * 30
    routes = _detail_routes(httpx_mock)
    # A route refused before it answered goes last from then on.
    assert routes.count(refused) <= 3
    assert min(routes.count(route) for route in _SPREAD[:2]) >= 10


def test_detail_refused_on_one_spread_route_is_read_on_another(httpx_mock, _tagged_routes) -> None:
    docs = [_doc(job_id="block-0", title="Job 0")]
    httpx_mock.add_response(url=_API_RE, json=_page(docs, 1), is_reusable=True)
    scraper = JobsChScraper("any", include_descriptions=False, proxies=_SPREAD)
    job, = scraper.fetch()
    for route in _SPREAD:
        scraper._throttle(route).answered = True

    def detail(request: httpx.Request) -> httpx.Response:
        if request.headers["X-Route"] != _SPREAD[1]:
            return httpx.Response(403, text="<html>blocked</html>")
        return httpx.Response(200, json={"job_id": "block-0", "template_text": "<p>Read.</p>"})

    httpx_mock.add_callback(detail, url=_BLOCK_DETAIL, is_reusable=True)

    assert scraper.get_description(job) == "Read."


def test_pages_of_one_search_go_through_the_route_of_its_first_page(
    httpx_mock, _tagged_routes,
) -> None:
    """Two routes can list one search in different orders: paging it over both
    would skip postings and repeat others."""
    httpx_mock.add_callback(_fake_search(_dated_docs(4_500)), url=_API_RE, is_reusable=True)

    JobsChScraper("any", include_descriptions=False, proxies=_SPREAD).fetch()

    routes: dict[str, set[str]] = {}
    for request in httpx_mock.get_requests(url=_API_RE):
        params = {k: v for k, v in request.url.params.items() if k not in ("start", "rows")}
        routes.setdefault(str(sorted(params.items())), set()).add(request.headers["X-Route"])
    assert len(routes) > 3
    assert all(len(used) == 1 for used in routes.values())
    assert len(set().union(*routes.values())) == len(_SPREAD)


def test_spread_routes_start_paced_and_a_block_never_speeds_them_up(monkeypatch) -> None:
    from ats_scrapers.scrapers import jobsch

    monkeypatch.setattr(jobsch, "SPREAD_RATE", 1.0)
    monkeypatch.setattr(jobsch, "PACED_RATES", (2.0, 0.5))
    spread = JobsChScraper("any", proxies=_SPREAD)._throttle(_SPREAD[0])
    alone = JobsChScraper("any")._throttle(None)

    assert (spread.interval, alone.interval) == (1.0, 0.0)
    spread.pause()
    assert spread.interval == 1.0
    spread.passed(sent_at=float("inf"))
    spread.pause()
    assert spread.interval == 2.0


def _ordered_by_route(docs: list[dict[str, Any]], ascending: str):
    """``_fake_search`` that lists every search backwards except through ``ascending``."""
    forward, backward = _fake_search(docs), _fake_search(docs[::-1])

    def respond(request: httpx.Request) -> httpx.Response:
        serve = forward if request.headers["X-Route"] == ascending else backward
        return serve(request)

    return respond


def test_a_search_is_read_again_through_one_route_when_its_route_leaves(
    httpx_mock, _tagged_routes,
) -> None:
    """Routes list a search in opposite orders: pages of one search taken from
    two of them would repeat some postings and skip others."""
    serve = _ordered_by_route(_dated_docs(600), ascending=_SPREAD[0])
    # The first route answers its first 6 requests, then refuses everything.
    respond = _by_route(serve, lambda route, count: route == _SPREAD[0] and count >= 6)
    httpx_mock.add_callback(respond, url=_API_RE, is_reusable=True)

    jobs = JobsChScraper("any", include_descriptions=False, proxies=_SPREAD).fetch()

    assert len(jobs) == 600


async def test_a_refusal_from_a_route_that_left_goes_on_over_another(monkeypatch) -> None:
    from ats_scrapers.fetch import FetchResponse
    from ats_scrapers.scrapers import jobsch

    gone, open_ = (
        jobsch._Lane(SimpleNamespace(), jobsch._Throttle(), index) for index in range(2)
    )
    for _ in jobsch.BLOCK_PAUSES:
        gone.throttle.pause()
    gone.dropped = gone.answered = True
    search = jobsch._Search([gone, open_], via_proxy=True)
    answers = iter([(gone, 403), (open_, 200)])

    async def send(query, *, prefer=None):
        lane, status = next(answers)
        # Sent after the route's last pause, which it outlasted.
        return lane, 1e12, FetchResponse(status, '{"documents": [], "total_hits": 0}', {})

    monkeypatch.setattr(search, "send", send)

    page = await JobsChScraper("any", proxies=_SPREAD[:2])._fetch_page(search, start=0)

    assert page == {"documents": [], "total_hits": 0}


@pytest.mark.parametrize(("place", "regions", "country"), [
    ("Zürich", [{"lvl_0": 2, "lvl_1": 7, "lvl_2": 19, "path": "/2/7/19"}], "CH"),
    ("Bayern Deutschland/ Österreich", [{"lvl_0": 5, "lvl_1": 0, "lvl_2": 0, "path": "/5"}], None),
    ("Vaduz", [
        {"lvl_0": 5, "lvl_1": 0, "lvl_2": 0, "path": "/5"},
        {"lvl_0": 2, "lvl_1": 11, "lvl_2": 23, "path": "/2/11/23"},
    ], None),
])
def test_country_is_switzerland_unless_the_posting_is_abroad(place, regions, country) -> None:
    item = {**_doc(job_id="abroad-1", title="Monteur", place=place), "regions": regions}
    job = JobsChScraper("any", query_seeds=())._parse(item)
    assert job is not None
    assert job.country_iso == country


# --- moving to another route instead of waiting ---------------------------


def _no_long_sleeps(monkeypatch) -> list[float]:
    """Record asyncio sleeps; one past a second fails the test at once."""
    real_sleep = asyncio.sleep
    slept: list[float] = []

    async def sleep(delay: float, *args: Any) -> Any:
        slept.append(delay)
        if delay > 1:
            raise AssertionError(f"slept {delay}s")
        return await real_sleep(delay, *args)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    return slept


def test_a_block_on_one_address_is_never_waited_out_past_the_cap(monkeypatch) -> None:
    from ats_scrapers.fetch import MAX_RETRY_AFTER
    from ats_scrapers.scrapers import jobsch

    # The real pauses, not the suite's zeroed ones.
    monkeypatch.undo()
    throttle = jobsch._Throttle()
    pauses = []
    while not throttle.spent:
        pauses.append(throttle.pause())

    assert pauses
    assert max(pauses) <= MAX_RETRY_AFTER


def test_a_page_refused_on_its_route_is_read_through_another_at_once(
    httpx_mock, _tagged_routes, monkeypatch,
) -> None:
    from ats_scrapers.scrapers import jobsch

    monkeypatch.setattr(jobsch, "BLOCK_PAUSES", (30.0, 60.0))
    _no_long_sleeps(monkeypatch)
    blocked, other = _SPREAD[:2]
    serve = _ordered_by_route(_dated_docs(100), ascending=blocked)
    # The route that answered the first page refuses one of its other pages.
    respond = _by_route(serve, lambda route, count: route == blocked and count == 2)
    httpx_mock.add_callback(respond, url=_API_RE, is_reusable=True)

    jobs = JobsChScraper("any", include_descriptions=False, proxies=[blocked, other]).fetch()

    assert len(jobs) == 100
    routes = _search_routes(httpx_mock)
    assert routes[0] == blocked
    assert blocked not in routes[routes.index(other):]


@pytest.mark.parametrize("refusal", [403, 503])
def test_without_proxies_the_search_fails_over_to_the_next_retry_route_and_stays(
    httpx_mock, _tagged_routes, monkeypatch, refusal,
) -> None:
    from ats_scrapers.scrapers import jobsch

    monkeypatch.setattr(jobsch, "BLOCK_PAUSES", (30.0, 60.0))
    _no_long_sleeps(monkeypatch)
    own, first, second = _SPREAD
    asked: list[str] = []
    serve = _fake_search(_dated_docs(100))

    def respond(request: httpx.Request) -> httpx.Response:
        route = request.headers["X-Route"]
        asked.append(route)
        if route == own and asked.count(own) > 1:
            return httpx.Response(refusal, text="<html>blocked</html>")
        return serve(request)

    httpx_mock.add_callback(respond, url=_API_RE, is_reusable=True)
    scraper = JobsChScraper("any", include_descriptions=False, proxy=own)
    scraper.retry_routes = [first, own, second]

    jobs = scraper.fetch()

    assert len(jobs) == 100
    assert asked[0] == own
    assert set(asked[asked.index(first):]) == {first}
    assert second not in asked


@pytest.mark.parametrize("failure", [503, httpx.ConnectError("proxy down")])
def test_a_search_request_that_fails_on_one_route_goes_out_through_another_at_once(
    httpx_mock, _tagged_routes, monkeypatch, failure,
) -> None:
    slept = _no_long_sleeps(monkeypatch)
    serve = _fake_search(_dated_docs(100))
    failed: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.headers["X-Route"] == _SPREAD[0] and not failed:
            failed.append(request.headers["X-Route"])
            if isinstance(failure, Exception):
                raise failure
            return httpx.Response(failure)
        return serve(request)

    httpx_mock.add_callback(respond, url=_API_RE, is_reusable=True)

    jobs = JobsChScraper("any", include_descriptions=False, proxies=_SPREAD[:2]).fetch()

    assert len(jobs) == 100
    assert _search_routes(httpx_mock)[:2] == list(_SPREAD[:2])
    assert all(delay < 0.01 for delay in slept)


def test_the_last_open_route_sends_a_failed_request_again_after_a_short_backoff(
    httpx_mock, _tagged_routes, monkeypatch,
) -> None:
    slept = _no_long_sleeps(monkeypatch)
    serve = _fake_search(_dated_docs(100))
    refused: list[str] = []
    failed: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        route = request.headers["X-Route"]
        if route == _SPREAD[0]:
            refused.append(route)
            return httpx.Response(403)
        if refused and not failed:
            failed.append(route)
            return httpx.Response(503)
        return serve(request)

    httpx_mock.add_callback(respond, url=_API_RE, is_reusable=True)

    jobs = JobsChScraper("any", include_descriptions=False, proxies=_SPREAD[:2]).fetch()

    assert len(jobs) == 100
    assert failed == [_SPREAD[1]]
    assert all(delay <= 30 for delay in slept)


def test_without_proxies_a_detail_refused_directly_is_read_through_a_retry_route(
    httpx_mock, _tagged_routes,
) -> None:
    scraper = JobsChScraper("any")
    scraper.retry_routes = ["", _SPREAD[0]]
    job = scraper._parse(_doc(job_id="detail-test", title="One"))
    httpx_mock.add_response(url=_DETAIL, match_headers={"X-Route": "direct"}, status_code=403)
    httpx_mock.add_response(url=_DETAIL, match_headers={"X-Route": _SPREAD[0]}, json=_DETAIL_BODY)

    assert scraper.get_description(job) == "Read it."
    assert _detail_routes(httpx_mock) == ["direct", _SPREAD[0]]
