"""Tests for the jobs.cz (Czech Republic) scraper.

Pin:

1. The parsing contract — every field the scraper claims to extract from
   an ``article.SearchResultCard`` (id, title, company, location, salary,
   modality tags, employment_type when present) round-trips through
   ``_parse_listing``.
2. Pagination via ``?page=N``, including the silent-clamp behaviour
   (an entire page of duplicates → stop walking the seed).
3. The location-seed fan-out + cross-seed dedup contract.
4. Defensive parsing: malformed/incomplete cards are skipped, missing
   bs4 raises a clear ``ScraperError``.
"""

from __future__ import annotations

import os
import re
from datetime import UTC, datetime
from typing import ClassVar

import pytest

from ats_scrapers.exceptions import ScraperError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers import JobsCzScraper, ScraperRegistry, get_scraper

# Retry pacing is zeroed suite-wide by the `_no_retry_delays` fixture
# in conftest.py — the shared fetch layer replaced the per-scraper
# retry constants.


@pytest.fixture(autouse=True)
def _posting_page_stub(httpx_mock) -> None:
    """Posting pages without a text, except those of ``detail-`` ids."""
    httpx_mock.add_response(
        url=re.compile(r"^https://www\.jobs\.cz/rpd/(?!detail-)[^/]+/$"),
        text="<html><body></body></html>",
        is_reusable=True,
        is_optional=True,
    )


def _card(
    *,
    job_id: str,
    title: str,
    company: str = "Acme s.r.o.",
    location: str = "Praha",
    salary_tag: str | None = None,
    extra_tags: tuple[str, ...] = (),
    href: str | None = None,
) -> str:
    """Build one ``article.SearchResultCard`` matching the live HTML
    shape jobs.cz renders (2026-05-12 snapshot)."""
    href = href or f"https://www.jobs.cz/rpd/{job_id}/?searchId=abc&rps=99"
    tags_html: list[str] = []
    if salary_tag is not None:
        tags_html.append(
            f'<span class="Tag Tag--success Tag--small Tag--subtle">{salary_tag}</span>'
        )
    for t in extra_tags:
        tags_html.append(
            f'<span class="Tag Tag--neutral Tag--small Tag--subtle">{t}</span>'
        )
    tags_block = "".join(tags_html)
    return f"""
    <article class="SearchResultCard">
      <header class="SearchResultCard__header">
        <h2 data-test-ad-title="{title}" class="SearchResultCard__title">
          <a data-jobad-id="{job_id}" data-link="jd-detail"
             href="{href}" class="link-primary">{title}</a>
        </h2>
      </header>
      <div class="SearchResultCard__body">{tags_block}</div>
      <footer class="SearchResultCard__footer">
        <ul class="SearchResultCard__footerList">
          <li class="SearchResultCard__footerItem">
            <span translate="no">{company}</span>
          </li>
          <li data-test="serp-locality" class="SearchResultCard__footerItem">
            {location}
          </li>
        </ul>
      </footer>
    </article>
    """


def _page(cards: list[str]) -> str:
    body = "".join(cards)
    return (
        f"<!doctype html><html lang='cs'><body>"
        f"<main>{body}</main></body></html>"
    )


# --- registry ---------------------------------------------------------------


def test_registry_resolves_jobs_cz() -> None:
    assert ScraperRegistry.get(ATSType.JOBSCZ) is JobsCzScraper


def test_get_scraper_returns_jobs_cz() -> None:
    s = get_scraper("jobs_cz", "any")
    assert isinstance(s, JobsCzScraper)


def test_ats_type_value_is_jobs_cz() -> None:
    """The enum value is the snake-case identifier used in CSV columns
    and downstream filtering — don't let it drift to ``jobs.cz``,
    ``jobscz`` or similar."""
    assert ATSType.JOBSCZ.value == "jobs_cz"


def test_empty_location_seeds_disables_fetching() -> None:
    assert JobsCzScraper("any", location_seeds=()).fetch() == []


def test_max_pages_is_lower_bounded() -> None:
    assert JobsCzScraper("any", max_pages=0).max_pages == 1
    assert JobsCzScraper("any", max_pages=-10).max_pages == 1


# --- happy path -------------------------------------------------------------


def test_parses_full_card_with_salary_range(httpx_mock) -> None:
    httpx_mock.add_response(
        url=re.compile(r"^https://www\.jobs\.cz/prace/praha/$"),
        text=_page([
            _card(
                job_id="2001162227",
                title="Account Manager (Praha)",
                company="Alma Career Czechia s.r.o.",
                location="Praha – Libeň",
                salary_tag="55 000 ‍–‍ 60 000 Kč",
                extra_tags=(
                    "Odpověď do 2 týdnů",
                    "Možnost občasné práce z domova",
                ),
            ),
        ]),
    )
    httpx_mock.add_response(
        url=re.compile(r"^https://www\.jobs\.cz/prace/praha/\?page=2$"),
        text=_page([]),
    )
    jobs = JobsCzScraper("any", location_seeds=("praha",)).fetch()
    assert len(jobs) == 1
    j = jobs[0]
    assert j.ats_type is ATSType.JOBSCZ
    assert j.ats_id == "2001162227"
    assert j.title == "Account Manager (Praha)"
    assert j.company == "Alma Career Czechia s.r.o."
    assert j.location == "Praha – Libeň"
    assert j.country_iso == "CZ"
    assert j.language == "cs"
    # URL strips the volatile searchId/rps tracking query.
    assert str(j.url) == "https://www.jobs.cz/rpd/2001162227/"
    # Salary parsed out of the Czech "X 000 – Y 000 Kč" tag.
    assert j.salary_currency == "CZK"
    assert j.salary_period == "MONTH"
    assert j.salary_min == 55_000
    assert j.salary_max == 60_000
    assert j.salary_summary is not None
    assert "55 000" in j.salary_summary and "Kč" in j.salary_summary
    assert j.fetched_at.tzinfo is not None
    assert j.fetched_at.utcoffset() is not None
    # Modality tags come through verbatim in ``raw``.
    assert j.raw is not None
    assert "modality" in j.raw
    assert "Možnost občasné práce z domova" in j.raw["modality"]  # type: ignore[operator]


def test_parses_card_with_single_salary_value(httpx_mock) -> None:
    """Salary tags without a range (just "60 000 Kč") populate only
    ``salary_min`` and leave ``salary_max`` empty."""
    httpx_mock.add_response(
        url=re.compile(r"^https://www\.jobs\.cz/prace/praha/$"),
        text=_page([_card(
            job_id="2001119016", title="Junior konzultant", salary_tag="60 000 Kč",
        )]),
    )
    httpx_mock.add_response(
        url=re.compile(r"^https://www\.jobs\.cz/prace/praha/\?page=2$"),
        text=_page([]),
    )
    j = JobsCzScraper("any", location_seeds=("praha",)).fetch()[0]
    assert j.salary_min == 60_000
    assert j.salary_max is None
    assert j.salary_currency == "CZK"


def test_card_without_salary_leaves_compensation_blank(httpx_mock) -> None:
    httpx_mock.add_response(
        url=re.compile(r"^https://www\.jobs\.cz/prace/praha/$"),
        text=_page([_card(job_id="x1", title="Stavbyvedoucí")]),
    )
    httpx_mock.add_response(
        url=re.compile(r"^https://www\.jobs\.cz/prace/praha/\?page=2$"),
        text=_page([]),
    )
    j = JobsCzScraper("any", location_seeds=("praha",)).fetch()[0]
    assert j.salary_currency is None
    assert j.salary_min is None
    assert j.salary_summary is None


def test_employment_type_inferred_from_tags(httpx_mock) -> None:
    """When a card carries an employment-label Tag (rare on listing but
    happens), map it to the canonical ``EmploymentType``."""
    httpx_mock.add_response(
        url=re.compile(r"^https://www\.jobs\.cz/prace/praha/$"),
        text=_page([_card(
            job_id="brig1",
            title="Brigáda na léto",
            extra_tags=("Brigáda",),
        )]),
    )
    httpx_mock.add_response(
        url=re.compile(r"^https://www\.jobs\.cz/prace/praha/\?page=2$"),
        text=_page([]),
    )
    j = JobsCzScraper("any", location_seeds=("praha",)).fetch()[0]
    assert j.employment_type == "PART_TIME"


def test_employment_type_intern_maps_to_intern(httpx_mock) -> None:
    httpx_mock.add_response(
        url=re.compile(r"^https://www\.jobs\.cz/prace/praha/$"),
        text=_page([_card(
            job_id="stage1",
            title="Stáž v marketingu",
            extra_tags=("Stáž",),
        )]),
    )
    httpx_mock.add_response(
        url=re.compile(r"^https://www\.jobs\.cz/prace/praha/\?page=2$"),
        text=_page([]),
    )
    j = JobsCzScraper("any", location_seeds=("praha",)).fetch()[0]
    assert j.employment_type == "INTERN"


def test_employment_type_dohoda_maps_to_contract(httpx_mock) -> None:
    httpx_mock.add_response(
        url=re.compile(r"^https://www\.jobs\.cz/prace/praha/$"),
        text=_page([_card(
            job_id="dpp1",
            title="Asistent administrativy",
            extra_tags=("Dohoda o provedení práce",),
        )]),
    )
    httpx_mock.add_response(
        url=re.compile(r"^https://www\.jobs\.cz/prace/praha/\?page=2$"),
        text=_page([]),
    )
    j = JobsCzScraper("any", location_seeds=("praha",)).fetch()[0]
    assert j.employment_type == "CONTRACT"


# --- pagination -------------------------------------------------------------


def test_paginates_until_empty_page(httpx_mock) -> None:
    """Walk pages 1..N until the response renders no cards. Sequential
    walk because the silent pager clamp means fanned-out requests
    would waste round-trips."""
    httpx_mock.add_response(
        url=re.compile(r"^https://www\.jobs\.cz/prace/praha/$"),
        text=_page([_card(job_id=f"p1-{i}", title=f"Job {i}") for i in range(30)]),
    )
    httpx_mock.add_response(
        url=re.compile(r"^https://www\.jobs\.cz/prace/praha/\?page=2$"),
        text=_page([_card(job_id=f"p2-{i}", title=f"Job {i}") for i in range(30)]),
    )
    httpx_mock.add_response(
        url=re.compile(r"^https://www\.jobs\.cz/prace/praha/\?page=3$"),
        text=_page([]),  # empty page → stop walking the seed.
    )
    jobs = JobsCzScraper(
        "any", location_seeds=("praha",), max_pages=10,
    ).fetch()
    assert len(jobs) == 60


def test_asks_for_the_classic_listing(httpx_mock) -> None:
    """Bucket A of the site's beta test redirects to a page without cards."""
    httpx_mock.add_response(
        url=re.compile(r"^https://www\.jobs\.cz/prace/praha/$"),
        text=_page([_card(job_id="p1", title="Job")]),
    )
    httpx_mock.add_response(
        url=re.compile(r"^https://www\.jobs\.cz/prace/praha/\?page=2$"),
        text=_page([]),
    )

    JobsCzScraper("any", location_seeds=("praha",)).fetch()

    listing = [r for r in httpx_mock.get_requests() if r.url.path.startswith("/prace/")]
    assert len(listing) == 2
    for request in listing:
        assert "beta_bucket=6%3AB" in request.headers["Cookie"]


def test_a_listing_sent_to_the_redesign_fails_the_read(httpx_mock) -> None:
    """A cookie of an old round of the beta test is ignored: a page sent to the
    redesign has no cards, and reading it as the seed's end would cut the board."""
    httpx_mock.add_response(
        url=re.compile(r"^https://www\.jobs\.cz/prace/praha/$"),
        text=_page([_card(job_id="p1", title="Job")]),
    )
    httpx_mock.add_response(
        url=re.compile(r"^https://www\.jobs\.cz/prace/praha/\?page=2$"),
        status_code=302,
        headers={"Location": "https://beta.jobs.cz/prace/praha/?page=2"},
    )

    with pytest.raises(ScraperError, match="beta_bucket cookie is out of date"):
        JobsCzScraper("any", location_seeds=("praha", "brno")).fetch()
    assert all(request.url.host == "www.jobs.cz" for request in httpx_mock.get_requests())


def test_a_listing_sent_to_the_redesign_fails_the_read_on_its_first_page(httpx_mock) -> None:
    httpx_mock.add_response(
        url=re.compile(r"^https://www\.jobs\.cz/prace/praha/$"),
        status_code=302,
        headers={"Location": "https://beta.jobs.cz/prace/praha/"},
    )

    with pytest.raises(ScraperError, match="beta_bucket cookie is out of date"):
        JobsCzScraper("any", location_seeds=("praha",)).fetch()


def test_a_page_past_the_last_ends_the_seed_without_following_its_redirect(httpx_mock) -> None:
    """The pager sends a page past the last one back to the last, setting
    session cookies: followed, they would replace the bucket cookie and
    draw the visitor into the redesign."""
    httpx_mock.add_response(
        url=re.compile(r"^https://www\.jobs\.cz/prace/praha/$"),
        text=_page([_card(job_id=f"p1-{i}", title=f"Job {i}") for i in range(3)]),
    )
    httpx_mock.add_response(
        url=re.compile(r"^https://www\.jobs\.cz/prace/praha/\?page=2$"),
        status_code=302,
        headers={
            "Location": "/prace/praha/?page=1&locality%5Bcode%5D=R200000",
            "Set-Cookie": "JOBSSID=abc; path=/; domain=www.jobs.cz",
        },
    )

    jobs = JobsCzScraper("any", location_seeds=("praha",)).fetch()

    assert len(jobs) == 3
    listing = [r for r in httpx_mock.get_requests() if r.url.path.startswith("/prace/")]
    assert [r.url.params.get("page") for r in listing] == [None, "2"]


def test_a_redirect_within_the_board_is_followed_with_the_bucket_cookie(httpx_mock) -> None:
    httpx_mock.add_response(
        url=re.compile(r"^https://www\.jobs\.cz/prace/praha/$"),
        status_code=301,
        headers={
            "Location": "https://www.jobs.cz/prace/praha-mesto/",
            "Set-Cookie": "JOBSSID=abc; path=/; domain=www.jobs.cz",
        },
    )
    httpx_mock.add_response(
        url=re.compile(r"^https://www\.jobs\.cz/prace/praha-mesto/$"),
        text=_page([_card(job_id="p1", title="Job")]),
    )
    httpx_mock.add_response(
        url=re.compile(r"^https://www\.jobs\.cz/prace/praha/\?page=2$"),
        text=_page([]),
    )

    jobs = JobsCzScraper("any", location_seeds=("praha",)).fetch()

    assert [job.ats_id for job in jobs] == ["p1"]
    moved = next(r for r in httpx_mock.get_requests() if r.url.path == "/prace/praha-mesto/")
    assert "beta_bucket=6%3AB" in moved.headers["Cookie"]


def test_stops_when_page_is_all_duplicates(httpx_mock) -> None:
    """The pager silently clamps deep page numbers to the last available
    page. When the same ids reappear, we treat it as the end of the
    seed and move on."""
    cards = _page([_card(job_id=f"d{i}", title=f"X {i}") for i in range(30)])
    httpx_mock.add_response(
        url=re.compile(r"^https://www\.jobs\.cz/prace/praha/$"),
        text=cards,
    )
    # ``page=2`` repeats the same ids — clamp detected, walk halts.
    httpx_mock.add_response(
        url=re.compile(r"^https://www\.jobs\.cz/prace/praha/\?page=2$"),
        text=cards,
    )
    jobs = JobsCzScraper(
        "any", location_seeds=("praha",), max_pages=10,
    ).fetch()
    assert len(jobs) == 30


def test_max_pages_truncates(httpx_mock) -> None:
    """``max_pages=1`` must hit the seed exactly once even if results
    look unbounded — if it issues a 2nd request, httpx_mock raises on
    the un-stubbed URL."""
    httpx_mock.add_response(
        url=re.compile(r"^https://www\.jobs\.cz/prace/praha/$"),
        text=_page([_card(job_id=f"x{i}", title="X") for i in range(30)]),
    )
    jobs = JobsCzScraper(
        "any", location_seeds=("praha",), max_pages=1,
    ).fetch()
    assert len(jobs) == 30


# --- seed fan-out & dedup ---------------------------------------------------


def test_dedupes_across_location_seeds(httpx_mock) -> None:
    """Praha + Brno return overlapping rows for the same nationwide
    posting. Cross-seed dedup must keep exactly one copy per
    ``data-jobad-id``."""
    shared = _card(job_id="shared", title="Remote engineer")
    praha_only = _card(job_id="p-only", title="Praha-only")
    brno_only = _card(job_id="b-only", title="Brno-only")
    httpx_mock.add_response(
        url=re.compile(r"^https://www\.jobs\.cz/prace/praha/$"),
        text=_page([shared, praha_only]),
    )
    httpx_mock.add_response(
        url=re.compile(r"^https://www\.jobs\.cz/prace/praha/\?page=2$"),
        text=_page([]),
    )
    httpx_mock.add_response(
        url=re.compile(r"^https://www\.jobs\.cz/prace/brno/$"),
        text=_page([shared, brno_only]),
    )
    httpx_mock.add_response(
        url=re.compile(r"^https://www\.jobs\.cz/prace/brno/\?page=2$"),
        text=_page([]),
    )
    jobs = JobsCzScraper("any", location_seeds=("praha", "brno")).fetch()
    ats_ids = sorted(j.ats_id for j in jobs)
    assert ats_ids == ["b-only", "p-only", "shared"]


def test_seed_failure_is_skipped_not_fatal(httpx_mock) -> None:
    """A seed that errors out (e.g. persistent 500) must not blow up the
    whole run — subsequent seeds still contribute their rows."""
    httpx_mock.add_response(
        url=re.compile(r"^https://www\.jobs\.cz/prace/praha/"),
        status_code=500,
        is_reusable=True,
    )
    httpx_mock.add_response(
        url=re.compile(r"^https://www\.jobs\.cz/prace/brno/$"),
        text=_page([_card(job_id="b1", title="OK")]),
    )
    httpx_mock.add_response(
        url=re.compile(r"^https://www\.jobs\.cz/prace/brno/\?page=2$"),
        text=_page([]),
    )
    jobs = JobsCzScraper("any", location_seeds=("praha", "brno")).fetch()
    assert [j.ats_id for j in jobs] == ["b1"]


# --- defensive --------------------------------------------------------------


def test_skips_card_without_job_id(httpx_mock) -> None:
    """A card whose link is missing ``data-jobad-id`` is dropped rather
    than emitting a row with a UUID-fallback ``global_id``."""
    bad_card = """
    <article class="SearchResultCard">
      <header><h2><a class="link-primary" href="/rpd/x">No id</a></h2></header>
    </article>
    """
    httpx_mock.add_response(
        url=re.compile(r"^https://www\.jobs\.cz/prace/praha/$"),
        text=_page([bad_card, _card(job_id="good", title="Good")]),
    )
    httpx_mock.add_response(
        url=re.compile(r"^https://www\.jobs\.cz/prace/praha/\?page=2$"),
        text=_page([]),
    )
    jobs = JobsCzScraper("any", location_seeds=("praha",)).fetch()
    assert [j.ats_id for j in jobs] == ["good"]


def test_missing_company_falls_back_to_unknown(httpx_mock) -> None:
    """``Job.company`` is required — when a card has no employer node we
    emit ``"Unknown"`` rather than failing validation."""
    card_no_company = """
    <article class="SearchResultCard">
      <header>
        <h2 data-test-ad-title="Headless">
          <a data-jobad-id="nc1" href="/rpd/nc1/">Headless</a>
        </h2>
      </header>
      <footer>
        <ul><li data-test="serp-locality">Praha</li></ul>
      </footer>
    </article>
    """
    httpx_mock.add_response(
        url=re.compile(r"^https://www\.jobs\.cz/prace/praha/$"),
        text=_page([card_no_company]),
    )
    httpx_mock.add_response(
        url=re.compile(r"^https://www\.jobs\.cz/prace/praha/\?page=2$"),
        text=_page([]),
    )
    j = JobsCzScraper("any", location_seeds=("praha",)).fetch()[0]
    assert j.company == "Unknown"


def test_persistent_500_on_seed_does_not_yield_jobs(httpx_mock) -> None:
    httpx_mock.add_response(
        url=re.compile(r"^https://www\.jobs\.cz/prace/praha/"),
        status_code=500,
        is_reusable=True,
    )
    assert JobsCzScraper("any", location_seeds=("praha",)).fetch() == []


def test_404_returns_empty_silently(httpx_mock) -> None:
    """A seed slug that no longer exists 404s — treat as exhausted, not
    as a hard error. (Real-world: Czech cities reorganize occasionally
    and a slug may stop resolving.)"""
    httpx_mock.add_response(
        url=re.compile(r"^https://www\.jobs\.cz/prace/praha/$"),
        status_code=404,
    )
    assert JobsCzScraper("any", location_seeds=("praha",)).fetch() == []


def test_salary_unparseable_keeps_summary_only(httpx_mock) -> None:
    """If the Tag--success text doesn't match the Kč regex (e.g.
    "Konkurenční plat"), keep the user-facing string but leave
    min/max blank."""
    httpx_mock.add_response(
        url=re.compile(r"^https://www\.jobs\.cz/prace/praha/$"),
        text=_page([_card(
            job_id="ns1", title="X", salary_tag="Konkurenční plat",
        )]),
    )
    httpx_mock.add_response(
        url=re.compile(r"^https://www\.jobs\.cz/prace/praha/\?page=2$"),
        text=_page([]),
    )
    j = JobsCzScraper("any", location_seeds=("praha",)).fetch()[0]
    assert j.salary_min is None
    assert j.salary_max is None
    # Summary still surfaced so downstream enrichment can use it.
    assert j.salary_summary == "Konkurenční plat"
    assert j.salary_currency == "CZK"


# --- posting pages ----------------------------------------------------------

_POSTING = """<html><head><script type="application/ld+json">{
  "@context": "https://schema.org/", "@type": "JobPosting", "title": "Svářeč",
  "description": "<p>Hledáme <strong>svářeče</strong>.</p><ul><li>Plný úvazek</li></ul>",
  "datePosted": "2026-11-26T13:45:48.850038+01:00",
  "validThrough": "2027-01-25T23:59:59.999+01:00T23:59"
}</script></head><body></body></html>"""


def _listing_of(httpx_mock, *job_ids: str) -> None:
    httpx_mock.add_response(
        url=re.compile(r"^https://www\.jobs\.cz/prace/praha/$"),
        text=_page([_card(job_id=i, title=f"Job {i}") for i in job_ids]),
    )
    httpx_mock.add_response(
        url=re.compile(r"^https://www\.jobs\.cz/prace/praha/\?page=2$"), text=_page([]),
    )


def test_reads_text_and_dates_from_the_posting_page(httpx_mock) -> None:
    _listing_of(httpx_mock, "detail-1")
    httpx_mock.add_response(url="https://www.jobs.cz/rpd/detail-1/", text=_POSTING)

    job, = JobsCzScraper("any", location_seeds=("praha",)).fetch()

    assert job.description == "Hledáme svářeče.\nPlný úvazek"
    assert job.posted_at == datetime(2026, 11, 26, 12, 45, 48, 850038, tzinfo=UTC)
    assert job.application_deadline == datetime(2027, 1, 25, 22, 59, 59, 999000, tzinfo=UTC)
    # The redesign's page carries the JSON-LD.
    detail, = (r for r in httpx_mock.get_requests() if r.url.path.startswith("/rpd/"))
    assert "beta_bucket=6%3AA" in detail.headers["Cookie"]


def test_classic_posting_page_gives_the_text(httpx_mock) -> None:
    scraper = JobsCzScraper("any", location_seeds=("praha",), include_descriptions=False)
    _listing_of(httpx_mock, "detail-2")
    job, = scraper.fetch()
    httpx_mock.add_response(url="https://www.jobs.cz/rpd/detail-2/", text="""
      <div data-test="jd-header-text">Úvod</div>
      <div data-test="jd-body-richtext"><p>Náplň práce</p><p>Požadujeme</p></div>""")

    assert scraper.get_description(job) == "Náplň práce\nPožadujeme"
    assert job.posted_at is None


def test_posting_without_a_readable_page_keeps_no_text(httpx_mock) -> None:
    """A career-site page renders its text in the browser; a failing page is skipped."""
    _listing_of(httpx_mock, "detail-3", "detail-4")
    httpx_mock.add_response(
        url="https://www.jobs.cz/rpd/detail-3/", status_code=302,
        headers={"Location": "https://acme.jobs.cz/detail-pozice?r=detail&id=3"},
    )
    httpx_mock.add_response(
        url="https://acme.jobs.cz/detail-pozice?r=detail&id=3",
        text='<html><head><meta name="description" content="Teaser"></head></html>',
    )
    httpx_mock.add_response(url="https://www.jobs.cz/rpd/detail-4/", status_code=500, is_reusable=True)

    jobs = JobsCzScraper("any", location_seeds=("praha",)).fetch()

    assert [(job.ats_id, job.description) for job in jobs] == [("detail-3", None), ("detail-4", None)]
    # Only the page that was read names the career site that holds the text.
    assert [(job.raw or {}).get("career_site") for job in jobs] == [
        "https://acme.jobs.cz/detail-pozice?r=detail&id=3", None,
    ]


def test_posting_page_on_the_board_names_no_career_site(httpx_mock) -> None:
    _listing_of(httpx_mock, "detail-5")
    httpx_mock.add_response(
        url="https://www.jobs.cz/rpd/detail-5/", status_code=302,
        headers={"Location": "https://beta.jobs.cz/nabidka/5/"},
    )
    httpx_mock.add_response(url="https://beta.jobs.cz/nabidka/5/", text="<html></html>")

    job, = JobsCzScraper("any", location_seeds=("praha",)).fetch()

    assert job.description is None
    assert "career_site" not in (job.raw or {})


# --- career sites -----------------------------------------------------------

_SERVER_RENDERED = """<html><body>
<header><nav>Volné pozice</nav></header>
<div style="display:none"><div id="widget_container" data-page-rendered="detail">
  <article id="capybara-position-detail" class="cp-detail">
    <section class="cp-detail__header">
      <div class="cp-detail__header-info"><p>O firmě Acme.</p></div>
      <div class="cp-detail__header-title"><h1>Svářeč</h1></div>
    </section>
    <section class="cp-detail__content"><p>Náplň práce</p><ul><li>Svařování</li></ul></section>
    <section class="cp-detail__info"><dl><dt>Typ úvazku</dt><dd>Plný úvazek</dd></dl></section>
  </article>
</div></div>
<footer>Nastavení cookies</footer></body></html>"""

_BROWSER_SHELL = """<html><body><div id="vacancy-detail" data-widget="main">
<div class="cp-loader cp-loader--detail"></div></div></body></html>"""

_BROWSER_RENDERED = """<html><body><div id="vacancy-detail" data-widget="main">
  <section class="cp-detail"><h1 class="hero__title">Svářeč</h1>
    <div class="cp-detail__content"><p>Náplň práce</p><h2>Nabízíme</h2><ul><li>Stravenky</li></ul></div>
    <div class="cp-detail__contact">Jana Nováková</div>
  </section>
  <section class="similar"><h2>Další volná místa</h2>
    <a class="vacancies__job" href="/detail-pozice?r=detail&amp;id=9">Jiná pozice</a></section>
</div></body></html>"""


def _career_posting(httpx_mock, job_id: str, page: str, *, posting: str | None = None) -> str:
    """Send ``detail-<job_id>`` to a career page that shows ``page``."""
    site = f"https://acme.jobs.cz/detail-pozice?r=detail&id={posting or f'detail-{job_id}'}"
    httpx_mock.add_response(
        url=f"https://www.jobs.cz/rpd/detail-{job_id}/", status_code=302, headers={"Location": site},
    )
    httpx_mock.add_response(url=site, text=page)
    return site


class _Pages:
    """Stands in for the cloakbrowser that renders career pages."""

    made: ClassVar[list[dict[str, object]]] = []
    answers: ClassVar[dict[str, object]] = {}
    rendered: ClassVar[list[str]] = []
    closed = 0

    def __init__(self, **options: object) -> None:
        type(self).made.append(options)

    async def render(self, url: str, ready: str, *, html: str | None = None) -> object:
        from ats_scrapers.cloud_browser import RenderedPage

        # The page as the read found it: the browser does not load it again.
        assert html == _BROWSER_SHELL
        type(self).rendered.append(url)
        answer = type(self).answers[url]
        if isinstance(answer, Exception):
            raise answer
        return RenderedPage(html=str(answer), url=url)

    def close(self) -> None:
        type(self).closed += 1


@pytest.fixture
def pages(monkeypatch: pytest.MonkeyPatch) -> type[_Pages]:
    from ats_scrapers.scrapers import _cloakbrowser, jobs_cz

    monkeypatch.setattr(_cloakbrowser, "is_enabled", lambda: True)
    monkeypatch.setattr(_cloakbrowser, "CloakPages", _Pages)
    monkeypatch.setattr(jobs_cz, "CAREER_REQUESTS_PER_SECOND", 1000.0)
    _Pages.made, _Pages.answers, _Pages.rendered, _Pages.closed = [], {}, [], 0
    return _Pages


def _listed(httpx_mock, *ids: str) -> tuple[JobsCzScraper, list[Job]]:
    scraper = JobsCzScraper("any", location_seeds=("praha",), include_descriptions=False)
    _listing_of(httpx_mock, *ids)
    return scraper, scraper.fetch()


def test_a_career_page_rendered_on_the_server_gives_the_posting_body(httpx_mock, pages) -> None:
    scraper, (job,) = _listed(httpx_mock, "detail-10")
    site = _career_posting(httpx_mock, "10", _SERVER_RENDERED)

    # Only the body: not the company's introduction, the facts list or the page around.
    assert scraper.get_description(job) == "Náplň práce\nSvařování"
    assert job.raw == {"career_site": site}
    assert pages.rendered == []


def test_a_career_page_rendered_in_the_browser_gives_the_posting_body(httpx_mock, pages) -> None:
    scraper, (job,) = _listed(httpx_mock, "detail-11")
    site = _career_posting(httpx_mock, "11", _BROWSER_SHELL)
    pages.answers[site] = _BROWSER_RENDERED

    assert scraper.get_description(job) == "Náplň práce\nNabízíme\nStravenky"
    assert pages.rendered == [site]
    # One browser serves every posting until the scraper is closed.
    _listing_of(httpx_mock, "detail-12")
    other = _career_posting(httpx_mock, "12", _BROWSER_SHELL)
    pages.answers[other] = _BROWSER_RENDERED.replace("Náplň práce", "Jiná práce")
    job, = scraper.fetch()
    assert scraper.get_description(job) == "Jiná práce\nNabízíme\nStravenky"
    assert len(pages.made) == 1
    scraper.close()
    assert pages.closed == 1


def test_a_fetch_leaves_the_career_pages_to_get_description(httpx_mock, pages) -> None:
    _listing_of(httpx_mock, "detail-13")
    site = _career_posting(httpx_mock, "13", _SERVER_RENDERED)

    job, = JobsCzScraper("any", location_seeds=("praha",)).fetch()

    assert job.description is None
    assert job.raw == {"career_site": site}
    assert pages.made == []


def test_requests_to_career_sites_wait_for_their_pace(httpx_mock, pages) -> None:
    scraper, (job,) = _listed(httpx_mock, "detail-20")
    site = _career_posting(httpx_mock, "20", _SERVER_RENDERED)
    paced: list[str] = []

    class Pacer:
        async def wait(self, url: str, *, timeout: float | None = None) -> None:
            paced.append(url)

    scraper._career_pacer = Pacer()  # type: ignore[assignment]

    assert scraper.get_description(job) == "Náplň práce\nSvařování"
    # The board's own page goes at once.
    assert paced == [site]
    assert pages.made == []


@pytest.mark.parametrize(
    "rendered",
    [
        # The posting is gone.
        '<div id="vacancy-detail"><section class="cp-detail"><div class="cp-message">'
        "<h1>Pozice nenalezena</h1></div></section></div>",
        # Still loading: placeholders where the text will be.
        '<div id="widget_container"><article class="cp-is-loading cp-detail">'
        '<section class="cp-detail__content"><span class="cp-ph">x</span></section></article></div>',
        # A layout whose body is not known.
        '<div id="vacancy-detail"><div class="job"><p>Náplň práce</p></div></div>',
        # Two bodies: which one is the posting's is not known.
        '<div id="vacancy-detail"><div class="cp-detail__content">A</div>'
        '<div class="detail__content">B</div></div>',
        # A body outside the widget's view.
        '<div class="cp-detail__content">Náplň práce</div>',
    ],
)
def test_a_career_page_without_one_known_posting_body_gives_no_text(
    httpx_mock, pages, rendered: str,
) -> None:
    scraper, (job,) = _listed(httpx_mock, "detail-14")
    pages.answers[_career_posting(httpx_mock, "14", _BROWSER_SHELL)] = rendered

    assert scraper.get_description(job) is None


def test_a_career_page_of_another_posting_gives_no_text(httpx_mock, pages) -> None:
    scraper, (job,) = _listed(httpx_mock, "detail-15")
    site = _career_posting(httpx_mock, "15", _SERVER_RENDERED, posting="detail-16")

    assert scraper.get_description(job) is None
    assert job.raw == {"career_site": site}


@pytest.mark.parametrize("status", [403, 429])
def test_a_career_site_that_refuses_the_read_fails_it_and_rests_them_all(
    httpx_mock, pages, status: int,
) -> None:
    scraper, (job, other) = _listed(httpx_mock, "detail-21", "detail-22")
    site = "https://acme.jobs.cz/detail-pozice?r=detail&id=detail-21"
    httpx_mock.add_response(
        url="https://www.jobs.cz/rpd/detail-21/", status_code=302, headers={"Location": site},
    )
    httpx_mock.add_response(url=site, status_code=status, text="Request blocked.")
    httpx_mock.add_response(
        url="https://www.jobs.cz/rpd/detail-22/", status_code=302,
        headers={"Location": "https://other.jobs.cz/detail-pozice?r=detail&id=detail-22"},
    )

    # Not a posting without text: it is read again later.
    with pytest.raises(ScraperError, match=f"answered {status}"):
        scraper.get_description(job)
    # No career site is asked for a while.
    with pytest.raises(ScraperError, match="refused lately"):
        scraper.get_description(other)


def test_a_refusal_while_a_request_waits_for_the_pace_keeps_it_from_the_site(httpx_mock, pages) -> None:
    import time

    scraper, (job,) = _listed(httpx_mock, "detail-23")
    httpx_mock.add_response(
        url="https://www.jobs.cz/rpd/detail-23/", status_code=302,
        headers={"Location": "https://acme.jobs.cz/detail-pozice?r=detail&id=detail-23"},
    )

    class Pacer:
        async def wait(self, url: str, *, timeout: float | None = None) -> None:
            # Another read is refused meanwhile.
            scraper._career_rest_until = time.monotonic() + 300

    scraper._career_pacer = Pacer()  # type: ignore[assignment]

    with pytest.raises(ScraperError, match="refused lately"):
        scraper.get_description(job)


def test_each_attempt_at_a_career_page_waits_for_the_pace(httpx_mock, pages) -> None:
    scraper, (job,) = _listed(httpx_mock, "detail-25")
    site = "https://acme.jobs.cz/detail-pozice?r=detail&id=detail-25"
    httpx_mock.add_response(
        url="https://www.jobs.cz/rpd/detail-25/", status_code=302, headers={"Location": site},
    )
    httpx_mock.add_response(url=site, status_code=503)
    httpx_mock.add_response(url=site, text=_SERVER_RENDERED)
    paced: list[str] = []

    class Pacer:
        async def wait(self, url: str, *, timeout: float | None = None) -> None:
            paced.append(url)

    scraper._career_pacer = Pacer()  # type: ignore[assignment]

    assert scraper.get_description(job) == "Náplň práce\nSvařování"
    # The retry too.
    assert paced == [site, site]


def test_a_career_page_that_fails_every_attempt_fails_the_read(httpx_mock, pages) -> None:
    scraper, (job,) = _listed(httpx_mock, "detail-27")
    site = "https://acme.jobs.cz/detail-pozice?r=detail&id=detail-27"
    httpx_mock.add_response(
        url="https://www.jobs.cz/rpd/detail-27/", status_code=302, headers={"Location": site},
    )
    httpx_mock.add_response(url=site, status_code=503, is_reusable=True)

    # Not a posting without text: it is read again later.
    with pytest.raises(ScraperError):
        scraper.get_description(job)


def test_a_request_the_browser_sees_refused_rests_the_career_sites(httpx_mock, pages) -> None:
    scraper, (job,) = _listed(httpx_mock, "detail-28")
    site = _career_posting(httpx_mock, "28", _BROWSER_SHELL)
    pages.answers[site] = _BROWSER_RENDERED
    assert scraper.get_description(job)

    pages.made[0]["refused"](429)
    assert scraper._career_resting()


def test_a_scraper_left_unclosed_is_collected_with_its_browser(httpx_mock, pages) -> None:
    import gc
    import weakref

    scraper, (job,) = _listed(httpx_mock, "detail-26")
    site = _career_posting(httpx_mock, "26", _BROWSER_SHELL)
    pages.answers[site] = _BROWSER_RENDERED
    assert scraper.get_description(job)
    left = weakref.ref(scraper)

    del scraper
    gc.collect()
    assert left() is None
    assert pages.closed == 1


def test_a_refusal_during_a_render_leaves_the_posting_for_later(
    httpx_mock, pages, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    from ats_scrapers.cloud_browser import RenderedPage

    scraper, (job,) = _listed(httpx_mock, "detail-24")
    _career_posting(httpx_mock, "24", _BROWSER_SHELL)

    async def render(self: object, url: str, ready: str, *, html: str | None = None) -> RenderedPage:
        scraper._career_rest_until = time.monotonic() + 300
        return RenderedPage(html=_BROWSER_RENDERED, url=url)

    monkeypatch.setattr(pages, "render", render)

    # The page may be partial: not a posting without text.
    with pytest.raises(ScraperError, match="refused lately"):
        scraper.get_description(job)
    assert pages.made[0]["resting"]() is True


def test_a_refused_career_page_fails_the_read_and_rests_the_browser(httpx_mock, pages) -> None:
    from ats_scrapers.cloud_browser import PageStatusError

    scraper, (first, second) = _listed(httpx_mock, "detail-17", "detail-18")
    site = _career_posting(httpx_mock, "17", _BROWSER_SHELL)
    pages.answers[site] = PageStatusError("answered 403", status=403)
    httpx_mock.add_response(
        url="https://www.jobs.cz/rpd/detail-18/", status_code=302,
        headers={"Location": "https://acme.jobs.cz/detail-pozice?r=detail&id=detail-18"},
    )

    # A failed read is not a posting without text: it is read again later.
    with pytest.raises(ScraperError):
        scraper.get_description(first)
    # No career site is asked for a while.
    with pytest.raises(ScraperError, match="refused lately"):
        scraper.get_description(second)
    assert pages.rendered == [site]


def test_without_cloakbrowser_a_page_rendered_in_the_browser_gives_no_text(
    httpx_mock, pages, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ats_scrapers.scrapers import _cloakbrowser

    monkeypatch.setattr(_cloakbrowser, "is_enabled", lambda: False)
    scraper, (job,) = _listed(httpx_mock, "detail-19")
    _career_posting(httpx_mock, "19", _BROWSER_SHELL)

    assert scraper.get_description(job) is None
    assert pages.made == []


# --- live e2e ---------------------------------------------------------------


def test_live_e2e_fetches_real_jobs_cz_page() -> None:
    """Opt-in smoke test against the real jobs.cz listing page.

    Normal CI keeps this skipped because it depends on the public site.
    Run with ``ATS_SCRAPERS_LIVE_E2E=1`` when reviewing the scraper PR.
    """
    if os.environ.get("ATS_SCRAPERS_LIVE_E2E") != "1":
        pytest.skip("set ATS_SCRAPERS_LIVE_E2E=1 to hit the real jobs.cz site")

    jobs = JobsCzScraper(
        "jobs_cz",
        location_seeds=("praha",),
        max_pages=1,
        timeout=20,
    ).fetch()

    assert jobs
    for job in jobs[:5]:
        assert job.ats_type is ATSType.JOBSCZ
        assert job.ats_id
        assert job.title
        assert job.company
        assert str(job.url).startswith("https://www.jobs.cz/")
        print(f"{job.title} | {job.company} | {job.location} | {job.url}")


# --- module-level helpers ---------------------------------------------------


def test_parse_salary_handles_zwj_and_nbsp() -> None:
    """The live HTML interleaves U+200D (zero-width joiner) and U+00A0
    (non-breaking space) into the salary text. The parser strips both
    before matching."""
    from ats_scrapers.scrapers.jobs_cz import _normalize_whitespace, _parse_salary

    raw = "60 000 ‍–‍ 70 000 Kč"
    cleaned = _normalize_whitespace(raw)
    lo, hi, summary = _parse_salary(cleaned)
    assert lo == 60_000
    assert hi == 70_000
    assert summary is not None and "Kč" in summary


def test_missing_bs4_raises_scraper_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drop bs4 from sys.modules and force a fresh import to fail — the
    parser must raise a clear ``ScraperError`` rather than crashing with
    an ``ImportError`` deep in the stack."""
    import builtins
    import sys

    monkeypatch.delitem(sys.modules, "bs4", raising=False)
    real_import = builtins.__import__

    def fake_import(name: str, *a: object, **k: object) -> object:
        if name == "bs4":
            raise ImportError("no bs4 for you")
        return real_import(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", fake_import)

    from ats_scrapers.scrapers.jobs_cz import _parse_listing

    with pytest.raises(ScraperError):
        _parse_listing("<html></html>")
