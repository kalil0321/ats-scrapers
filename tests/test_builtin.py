"""Tests for the Built In scraper.

Pin the JSON-LD ItemList parsing (incl. the ``&#x2B;`` HTML-entity
trick Built In uses in the ``type`` attribute), the job cards, the job
pages, and the guarantee that paid Firecrawl enrichment is not part of
this scraper.
"""

from __future__ import annotations

import html
import re
from datetime import UTC, datetime, timedelta

import pytest

from ats_scrapers.exceptions import ScraperError
from ats_scrapers.models import ATSType, Job, JobLocation
from ats_scrapers.scrapers import BuiltInScraper, ScraperRegistry

_LISTING_RE = re.compile(r"^https://builtin\.com/jobs\?pageSize=25&page=\d+$")


@pytest.fixture(autouse=True)
def _fast_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    import ats_scrapers.scrapers.builtin as bi
    monkeypatch.setattr(bi, "MAX_RETRIES", 1)
    monkeypatch.setattr(bi, "RETRY_BASE_DELAY", 0.0)
    monkeypatch.setattr(bi, "ROUTE_REST", 0.0)


def _listing_only(**kwargs: object) -> BuiltInScraper:
    """A scraper that reads no job page and, unless given pacers, paces no page."""
    routes = kwargs.get("proxies") or [None]
    kwargs.setdefault("pacers", [None] * len(routes))  # type: ignore[arg-type]
    return BuiltInScraper("any", include_descriptions=False, **kwargs)  # type: ignore[arg-type]


def _listing_html(items: list[dict], *, encoded_plus: bool = True, cards: str = "") -> str:
    """Build a Built In listing HTML page with the JSON-LD ItemList
    embedded the same way the real site does."""
    payload = {
        "@context": "https://schema.org",
        "@graph": [
            {"@type": "CollectionPage", "name": "Jobs", "url": "https://builtin.com/jobs"},
            {
                "@type": "ItemList",
                "name": "Top Tech Jobs",
                "numberOfItems": len(items),
                "itemListElement": items,
            },
        ],
    }
    import json
    body = json.dumps(payload)
    type_attr = "application/ld&#x2B;json" if encoded_plus else "application/ld+json"
    return f'<html><body>{cards}<script type="{type_attr}">{body}</script></body></html>'


def _item(*, position: int, job_id: int, name: str, description: str = "Build things.") -> dict:
    return {
        "@type": "ListItem",
        "position": position,
        "name": name,
        "url": f"https://builtin.com/job/{name.lower().replace(' ', '-')}/{job_id}",
        "description": description,
    }


def _empty_page() -> str:
    return _listing_html([])


# --- registry / wiring ------------------------------------------------------


def test_registry_resolves_builtin() -> None:
    assert ScraperRegistry.get(ATSType.BUILTIN) is BuiltInScraper


# --- happy path -------------------------------------------------------------


def test_parses_listing_with_html_entity_type_attr(httpx_mock) -> None:
    """Built In serves ``type='application/ld&#x2B;json'`` (HTML-entity
    encoded '+'); the parser must handle that — naive ``\\+json`` regex
    misses it and silently returns 0 jobs."""
    httpx_mock.add_response(
        url="https://builtin.com/jobs?pageSize=25&page=1",
        text=_listing_html([
            _item(position=1, job_id=9278414, name="Actuarial Associate"),
            _item(position=2, job_id=9269374, name="Account Executive"),
        ], encoded_plus=True),
    )
    httpx_mock.add_response(
        url=re.compile(r"^https://builtin\.com/jobs\?pageSize=25&page=[2-9]$"),
        text=_empty_page(),
        is_reusable=True,
    )

    jobs = _listing_only().fetch()
    assert len(jobs) == 2
    j = jobs[0]
    assert j.ats_type is ATSType.BUILTIN
    assert j.ats_id == "9278414"
    assert j.title == "Actuarial Associate"
    assert j.company == "Unknown"  # no card on the page
    # The ItemList description is Built In's summary, not the posting.
    assert j.description is None
    assert str(j.url) == "https://builtin.com/job/actuarial-associate/9278414"


def test_parses_listing_with_plain_plus_type_attr(httpx_mock) -> None:
    """Defensive: also accept the unencoded ``application/ld+json``
    spelling so the scraper survives a future Built In template change."""
    httpx_mock.add_response(
        url="https://builtin.com/jobs?pageSize=25&page=1",
        text=_listing_html([_item(position=1, job_id=1, name="Engineer")], encoded_plus=False),
    )
    httpx_mock.add_response(
        url=re.compile(r"^https://builtin\.com/jobs\?pageSize=25&page=[2-9]$"),
        text=_empty_page(), is_reusable=True,
    )
    assert len(_listing_only().fetch()) == 1


def test_skips_items_with_missing_required_fields(httpx_mock) -> None:
    httpx_mock.add_response(
        url="https://builtin.com/jobs?pageSize=25&page=1",
        text=_listing_html([
            _item(position=1, job_id=1, name="Good"),
            {"@type": "ListItem", "position": 2, "name": "no url"},
            {"@type": "ListItem", "position": 3, "url": "https://builtin.com/job/no-name/2"},
            # url shape doesn't match /job/{slug}/{id}
            {"@type": "ListItem", "position": 4, "name": "weird url",
             "url": "https://example.com/x"},
        ]),
    )
    httpx_mock.add_response(
        url=re.compile(r"^https://builtin\.com/jobs\?pageSize=25&page=[2-9]$"),
        text=_empty_page(), is_reusable=True,
    )
    jobs = _listing_only().fetch()
    assert [j.ats_id for j in jobs] == ["1"]


# --- pagination -------------------------------------------------------------


def test_paginates_until_three_consecutive_empty_pages(httpx_mock) -> None:
    httpx_mock.add_response(
        url="https://builtin.com/jobs?pageSize=25&page=1",
        text=_listing_html([_item(position=1, job_id=100, name="A")]),
    )
    httpx_mock.add_response(
        url="https://builtin.com/jobs?pageSize=25&page=2",
        text=_listing_html([_item(position=1, job_id=200, name="B")]),
    )
    # Pages 3, 4, 5 all return the same items as before (or empty) →
    # zero new ids → stop after 3 in a row.
    httpx_mock.add_response(
        url=re.compile(r"^https://builtin\.com/jobs\?pageSize=25&page=[3-9]$"),
        text=_empty_page(), is_reusable=True,
    )
    jobs = _listing_only(max_pages=20).fetch()
    assert {j.ats_id for j in jobs} == {"100", "200"}


def test_waits_out_a_rate_limit_challenge(
    httpx_mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 429 challenge mid-walk is retried; the pages after it are still read."""
    import ats_scrapers.scrapers.builtin as bi
    monkeypatch.setattr(bi, "MAX_RETRIES", 3)
    httpx_mock.add_response(
        url="https://builtin.com/jobs?pageSize=25&page=1",
        text=_listing_html([_item(position=1, job_id=100, name="A")]),
    )
    httpx_mock.add_response(url="https://builtin.com/jobs?pageSize=25&page=2", status_code=429)
    httpx_mock.add_response(
        url="https://builtin.com/jobs?pageSize=25&page=2",
        text=_listing_html([_item(position=1, job_id=200, name="B")]),
    )
    httpx_mock.add_response(
        url="https://builtin.com/jobs?pageSize=25&page=3",
        text=_listing_html([_item(position=1, job_id=300, name="C")]),
    )

    jobs = _listing_only(max_pages=3).fetch()

    assert [j.ats_id for j in jobs] == ["100", "200", "300"]


def test_max_pages_caps_pagination(httpx_mock) -> None:
    """Even with all-fresh content, ``max_pages`` is the hard ceiling."""
    for p in range(1, 6):
        httpx_mock.add_response(
            url=f"https://builtin.com/jobs?pageSize=25&page={p}",
            text=_listing_html([_item(position=1, job_id=p * 100, name=f"Job {p}")]),
        )
    jobs = _listing_only(max_pages=5).fetch()
    assert len(jobs) == 5


# --- filter views -----------------------------------------------------------


def _board_state(
    *,
    remotes: tuple[str, ...] = ("remote", "office"),
    categories: tuple[str, ...] = ("sales",),
    experiences: tuple[str, ...] = ("senior",),
    sizes: tuple[str, ...] = ("1-10", "1000"),
) -> str:
    import json
    state = {
        "criteria": {"country": "USA", "pageSize": 10},
        "remotePreferenceFilterOptions": [{"id": i, "alias": a} for i, a in enumerate(remotes)],
        "categoriesFilterOptions": [{"id": i, "alias": a} for i, a in enumerate(categories)],
        "experiencesFilterOptions": [{"id": i, "alias": a} for i, a in enumerate(experiences)],
        "companySizesFilterOptions": [{"id": i, "alias": a} for i, a in enumerate(sizes)],
    }
    return (
        '<script type="module">\n        Builtin.jobBoardInit('
        f"{json.dumps(state)});\n    </script>"
    )


def _first_page(items: list[dict], **state: tuple[str, ...]) -> str:
    return _listing_html(items).replace("</body>", _board_state(**state) + "</body>")


def _view(path: str, page: int) -> str:
    return f"https://builtin.com/jobs/{path}?allLocations=true&pageSize=25&page={page}"


def test_reads_every_filter_view_in_every_country(httpx_mock) -> None:
    """The unfiltered listing stops at its 10,000th job and holds US jobs only, so
    each remote / category / experience view is read too, for every country
    rather than the one the view would otherwise take from the caller's IP."""
    httpx_mock.add_response(
        url="https://builtin.com/jobs?pageSize=25&page=1",
        text=_first_page([_item(position=1, job_id=1, name="Newest")]),
    )
    httpx_mock.add_response(url="https://builtin.com/jobs?pageSize=25&page=2", text=_empty_page())
    httpx_mock.add_response(
        url=_view("remote/sales/senior", 1),
        text=_listing_html([
            _item(position=1, job_id=1, name="Newest"),
            _item(position=2, job_id=2, name="Remote seller"),
        ]),
    )
    httpx_mock.add_response(
        url=_view("remote/sales/senior", 2),
        text=_listing_html([_item(position=1, job_id=3, name="Older remote seller")]),
    )
    httpx_mock.add_response(url=_view("remote/sales/senior", 3), text=_empty_page())
    httpx_mock.add_response(
        url=_view("office/sales/senior", 1),
        text=_listing_html([_item(position=1, job_id=4, name="Office seller")]),
    )
    httpx_mock.add_response(url=_view("office/sales/senior", 2), text=_empty_page())

    jobs = _listing_only(proxies=[None, "http://route-2:8080"]).fetch()

    assert sorted(j.ats_id for j in jobs) == ["1", "2", "3", "4"]


def test_splits_a_view_still_full_at_the_last_page_by_company_size(httpx_mock) -> None:
    httpx_mock.add_response(
        url="https://builtin.com/jobs?pageSize=25&page=1",
        text=_first_page([], remotes=("office",)),
    )
    httpx_mock.add_response(
        url=_view("office/sales/senior", 1),
        text=_listing_html([_item(position=1, job_id=1, name="Capped")]),
    )
    httpx_mock.add_response(
        url=_view("office/sales/senior/1-10", 1),
        text=_listing_html([_item(position=1, job_id=2, name="Small company")]),
    )
    httpx_mock.add_response(
        url=_view("office/sales/senior/1000", 1),
        text=_listing_html([_item(position=1, job_id=3, name="Large company")]),
    )

    jobs = _listing_only(max_pages=1).fetch()

    assert sorted(j.ats_id for j in jobs) == ["1", "2", "3"]


def test_a_view_full_at_its_10000th_job_is_split(httpx_mock) -> None:
    """Pages of 25 jobs: page 400 holds the 10,000th job, the last one served."""
    httpx_mock.add_response(
        url="https://builtin.com/jobs?pageSize=25&page=1",
        text=_first_page([], remotes=("office",), sizes=("1-10",)),
    )
    httpx_mock.add_response(url="https://builtin.com/jobs?pageSize=25&page=2", text=_empty_page())

    def full_view(request) -> object:
        import httpx
        page = int(request.url.params["page"])
        assert request.url.params["pageSize"] == "25"
        return httpx.Response(200, text=_listing_html(
            [_item(position=1, job_id=page, name=f"Job {page}")]
        ))

    httpx_mock.add_callback(
        full_view, url=re.compile(r"^https://builtin\.com/jobs/office/sales/senior\?"), is_reusable=True,
    )
    httpx_mock.add_response(
        url=_view("office/sales/senior/1-10", 1),
        text=_listing_html([_item(position=1, job_id=99_999, name="Small company")]),
    )
    httpx_mock.add_response(url=_view("office/sales/senior/1-10", 2), text=_empty_page())

    jobs = _listing_only().fetch()

    assert len(jobs) == 401
    pages = [r for r in httpx_mock.get_requests() if "/senior?" in str(r.url)]
    assert len(pages) == 400


def test_reads_a_failed_view_page_again(httpx_mock) -> None:
    httpx_mock.add_response(
        url="https://builtin.com/jobs?pageSize=25&page=1",
        text=_first_page([], remotes=("office",)),
    )
    httpx_mock.add_response(url="https://builtin.com/jobs?pageSize=25&page=2", text=_empty_page())
    httpx_mock.add_response(url=_view("office/sales/senior", 1), status_code=500)
    httpx_mock.add_response(
        url=_view("office/sales/senior", 1),
        text=_listing_html([_item(position=1, job_id=7, name="Second read")]),
    )
    httpx_mock.add_response(url=_view("office/sales/senior", 2), text=_empty_page())

    jobs = _listing_only().fetch()

    assert [j.ats_id for j in jobs] == ["7"]


def test_a_direct_route_skips_the_environment_proxy(
    httpx_mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx

    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ATS_SCRAPERS_PROXY", "http://env-proxy:3128")
    client_proxies: list[object] = []
    real_client = httpx.AsyncClient

    def client(*args: object, **kwargs: object) -> httpx.AsyncClient:
        client_proxies.append(kwargs.get("proxy"))
        return real_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    httpx_mock.add_response(
        url="https://builtin.com/jobs?pageSize=25&page=1",
        text=_first_page([_item(position=1, job_id=1, name="Newest")], remotes=("office",)),
    )
    httpx_mock.add_response(url="https://builtin.com/jobs?pageSize=25&page=2", text=_empty_page())
    httpx_mock.add_response(url=_view("office/sales/senior", 1), text=_empty_page())

    _listing_only(proxies=[None, "http://route-2:8080"]).fetch()

    # The first page is read on the first route, the direct one.
    assert client_proxies[0] is None
    assert set(client_proxies) <= {None, "http://route-2:8080"}


def test_time_budget_keeps_what_was_read(httpx_mock, caplog) -> None:
    httpx_mock.add_response(
        url="https://builtin.com/jobs?pageSize=25&page=1",
        text=_first_page([_item(position=1, job_id=1, name="Newest")]),
    )

    with caplog.at_level("WARNING", logger="ats_scrapers.scrapers.builtin"):
        jobs = _listing_only(max_seconds=0).fetch()

    assert [j.ats_id for j in jobs] == ["1"]
    assert "time budget ran out with 3 views unfinished" in caplog.text



# --- changes since ----------------------------------------------------------


def _recent(path: str, page: int, days: int = 1) -> str:
    return (
        f"https://builtin.com/jobs/{path}?allLocations=true"
        f"&daysSinceUpdated={days}&pageSize=25&page={page}"
    )


def _hours_ago(hours: float) -> datetime:
    return datetime.now(UTC) - timedelta(hours=hours)


def test_a_read_of_the_changes_walks_the_attendance_views_of_the_last_day(httpx_mock) -> None:
    httpx_mock.add_response(
        url="https://builtin.com/jobs?pageSize=25&page=1",
        text=_first_page([_item(position=1, job_id=1, name="Newest")]),
    )
    httpx_mock.add_response(
        url=_recent("office", 1), text=_listing_html([_item(position=1, job_id=2, name="Office")]),
    )
    httpx_mock.add_response(url=_recent("office", 2), text=_empty_page())
    httpx_mock.add_response(
        url=_recent("remote", 1), text=_listing_html([_item(position=1, job_id=3, name="Remote")]),
    )
    httpx_mock.add_response(url=_recent("remote", 2), text=_empty_page())
    scraper = _listing_only(changed_since=_hours_ago(5))

    jobs = scraper.fetch()

    assert sorted(j.ats_id for j in jobs) == ["1", "2", "3"]
    assert scraper.changes_complete


def test_a_read_of_the_changes_takes_the_shortest_window_that_covers_it(httpx_mock) -> None:
    httpx_mock.add_response(
        url="https://builtin.com/jobs?pageSize=25&page=1", text=_first_page([], remotes=("office",)),
    )
    httpx_mock.add_response(url=_recent("office", 1, days=3), text=_empty_page())

    _listing_only(changed_since=_hours_ago(30)).fetch()


def test_a_view_of_the_changes_still_full_is_split_by_category(httpx_mock) -> None:
    httpx_mock.add_response(
        url="https://builtin.com/jobs?pageSize=25&page=1",
        text=_first_page([], remotes=("office",), categories=("sales", "design")),
    )
    httpx_mock.add_response(
        url=_recent("office", 1), text=_listing_html([_item(position=1, job_id=1, name="Capped")]),
    )
    httpx_mock.add_response(
        url=_recent("office/sales", 1), text=_listing_html([_item(position=1, job_id=2, name="Seller")]),
    )
    httpx_mock.add_response(url=_recent("office/design", 1), text=_empty_page())
    scraper = _listing_only(max_pages=1, changed_since=_hours_ago(5))

    jobs = scraper.fetch()

    assert sorted(j.ats_id for j in jobs) == ["1", "2"]
    # The sales view is still full at its last page.
    assert not scraper.changes_complete


def test_a_read_of_the_changes_that_loses_a_page_is_incomplete(httpx_mock) -> None:
    httpx_mock.add_response(
        url="https://builtin.com/jobs?pageSize=25&page=1", text=_first_page([], remotes=("office",)),
    )
    httpx_mock.add_response(url=_recent("office", 1), status_code=500, is_reusable=True)
    scraper = _listing_only(changed_since=_hours_ago(5))

    scraper.fetch()

    assert not scraper.changes_complete


def test_changed_since_needs_a_time_zone() -> None:
    with pytest.raises(ValueError, match="time zone"):
        BuiltInScraper("any", changed_since=datetime(2026, 12, 14, 12, 0))


# --- job cards --------------------------------------------------------------


def _card(
    job_id: int,
    *,
    company: str = "Micron Technology",
    attendance: str = "In-Office",
    place: str = "Boise, ID, USA",
    places: tuple[str, ...] = (),
    pay: str | None = None,
) -> str:
    """A listing card, in the markup Built In serves (trimmed)."""
    if places:
        tooltip = "".join(
            f"&lt;div class=&#x27;text-truncate&#x27;&gt;{p}&lt;/div&gt;" for p in places
        )
        location = (
            '<span class="font-barlow text-gray-04 text-decoration-underline z-1 cursor-pointer" '
            'data-bs-toggle="tooltip" data-bs-placement="bottom" data-bs-html="true" '
            f'role="tooltip" aria-label="Job locations" data-bs-title="{tooltip}">'
            f"{len(places)} Locations\n                                    </span>"
        )
    else:
        location = f'<span class="font-barlow text-gray-04">{place}</span>'
    icon = (
        '<div class="d-flex justify-content-center align-items-center h-lg min-w-md">'
        '<i class="fa-regular fa-{} fs-xs text-pretty-blue"></i></div>\n'
        "                                "
    )
    pay_html = (
        f'<div class="d-flex align-items-start gap-sm">{icon.format("sack-dollar")}'
        f'<span class="font-barlow text-gray-04">{pay}</span></div>'
    ) if pay else ""
    return (
        f'<div id="job-card-{job_id}" data-id="job-card" x-data="jobTracking" '
        f'x-init="initObserver({job_id}, true)" class="job-bounded-responsive">'
        '<div class="left-side-tile-item-2"><a href="/company/acme" target="_blank" '
        f'data-id="company-title" data-builtin-track-job-id="{job_id}" '
        f'class="font-barlow fw-medium fs-xl"><span>{company}</span></a></div>'
        '<span x-show="!showSavedTag" x-cloak class="fs-xs fw-bold">'
        '<i class="fa-regular fa-clock fs-xs text-gray-03"></i>Reposted 35 Minutes Ago</span>'
        f'<div class="d-flex align-items-start gap-sm">{icon.format("house-building")}'
        f'<span class="font-barlow text-gray-04">{attendance}</span></div>'
        f'<div class="d-flex align-items-start gap-sm">{icon.format("location-dot")}'
        f"<div>{location}</div></div>"
        f"{pay_html}{pay_html}"
        '<div class="fs-sm fw-regular mb-md text-gray-04">A summary.</div></div>'
    )


def _one_page(httpx_mock, items: list[dict], cards: str) -> None:
    httpx_mock.add_response(
        url="https://builtin.com/jobs?pageSize=25&page=1", text=_listing_html(items, cards=cards),
    )
    httpx_mock.add_response(url="https://builtin.com/jobs?pageSize=25&page=2", text=_empty_page())


def test_card_gives_company_place_attendance_and_pay(httpx_mock) -> None:
    _one_page(
        httpx_mock,
        [_item(position=1, job_id=11, name="Planner"), _item(position=2, job_id=12, name="Rep")],
        _card(11, company="AT&amp;T", attendance="Remote", place="California, USA",
              pay="107K-183K Annually")
        + _card(12, company="Hilton", place="Zürich, CHE"),
    )

    planner, rep = _listing_only().fetch()

    assert planner.company == "AT&T"
    assert planner.location == "California, USA"
    assert [(p.label, p.country_iso) for p in planner.locations] == [("California, USA", "US")]
    assert planner.country_iso == "US"
    assert (planner.workplace_type, planner.is_remote) == ("remote", True)
    assert planner.salary_summary == "107K-183K Annually"
    assert rep.company == "Hilton"
    assert rep.country_iso == "CH"
    assert (rep.workplace_type, rep.is_remote) == ("onsite", False)
    assert rep.salary_summary is None


def test_card_with_several_places_lists_them_all(httpx_mock) -> None:
    _one_page(
        httpx_mock,
        [_item(position=1, job_id=11, name="Adjuster")],
        _card(11, attendance="Hybrid", places=("Mesa, AZ, USA", "Tempe, AZ, USA", "Berlin, DEU")),
    )

    (job,) = _listing_only().fetch()

    assert job.location == "Mesa, AZ, USA; Tempe, AZ, USA; Berlin, DEU"
    assert [p.country_iso for p in job.locations] == ["US", "US", "DE"]
    assert job.country_iso == "US"  # the first place's
    assert (job.workplace_type, job.is_remote) == ("hybrid", None)


def test_a_place_count_is_not_a_place(httpx_mock) -> None:
    _one_page(
        httpx_mock,
        [_item(position=1, job_id=11, name="Adjuster")],
        _card(11, place="3 Locations\n        "),
    )

    (job,) = _listing_only().fetch()

    assert job.location is None
    assert job.locations is None


def test_fully_remote_is_no_place_in_valais(httpx_mock) -> None:
    _one_page(
        httpx_mock,
        [_item(position=1, job_id=11, name="Designer"), _item(position=2, job_id=12, name="Vintner")],
        _card(11, attendance="In-Office or Remote", place="Fully, Valais, CHE")
        + _card(12, attendance="In-Office", place="Fully, Valais, CHE"),
    )

    remote, onsite = _listing_only().fetch()

    assert (remote.location, remote.locations, remote.country_iso) == (None, None, None)
    assert remote.is_remote is True
    assert onsite.location == "Fully, Valais, CHE"
    assert onsite.country_iso == "CH"


def test_an_office_word_is_no_place(httpx_mock) -> None:
    _one_page(
        httpx_mock,
        [_item(position=1, job_id=11, name="Analyst"), _item(position=2, job_id=12, name="Buyer"),
         _item(position=3, job_id=13, name="Planner")],
        _card(11, place="Office, Machaze, Manica, MOZ")
        + _card(12, places=("Headquarters, AZ, USA", "San Francisco, CA, USA"))
        + _card(13, place="Office, Lilongwe, Central Region, MWI"),
    )

    nowhere, sf, lilongwe = _listing_only().fetch()

    assert (nowhere.location, nowhere.locations, nowhere.country_iso) == (None, None, None)
    assert sf.location == "San Francisco, CA, USA"
    assert [(p.label, p.country_iso) for p in sf.locations] == [("San Francisco, CA, USA", "US")]
    assert (lilongwe.location, lilongwe.country_iso) == (None, None)


@pytest.mark.parametrize(
    ("label", "workplace", "remote"),
    [
        ("In-Office", "onsite", False),
        ("Hybrid", "hybrid", None),
        ("Remote", "remote", True),
        ("Remote or Hybrid", None, True),
        ("In-Office or Remote", "onsite_or_remote", True),
        ("Somewhere", None, None),
    ],
)
def test_attendance_labels(label: str, workplace: str | None, remote: bool | None) -> None:
    from ats_scrapers.scrapers.builtin import _attendance

    assert _attendance(label) == (workplace, remote)


# --- job pages --------------------------------------------------------------

_POSTING = {
    "@context": "https://schema.org",
    "@type": "JobPosting",
    "title": "Planner Scheduler",
    "description": "<p>Plan <b>builds</b>&nbsp;in Milpitas.</p><ul><li>ERP</li></ul>",
    "identifier": {"@type": "PropertyValue", "name": "Flex", "value": "11"},
    "baseSalary": {
        "@type": "MonetaryAmount", "currency": "USD",
        "value": {"@type": "QuantitativeValue", "minValue": 82500, "maxValue": 113500,
                  "unitText": "YEAR"},
    },
    "datePosted": "2026-10-16",
    "employmentType": "FULL_TIME",
    "hiringOrganization": {"@type": "Organization", "name": "Flex"},
    "jobLocation": {
        "@type": "Place",
        "address": {"@type": "PostalAddress", "addressCountry": "USA",
                    "addressLocality": "Milpitas", "addressRegion": "California",
                    "postalCode": "0"},
        "geo": {"@type": "GeoCoordinates", "latitude": 37.43, "longitude": -121.89},
    },
    "validThrough": "2026-12-28T01:21:57+00:00",
}


def _job_page(posting: dict, places: tuple[str, ...] = ()) -> str:
    import json

    return (
        '<html><head><script type="application/ld&#x2B;json">'
        f'{json.dumps({"@context": "https://schema.org", "@graph": [posting]})}'
        f"</script></head><body>{_page_places(places)}Apply</body></html>"
    )


def _page_places(places: tuple[str, ...]) -> str:
    """A job page's place line, as Built In writes it."""
    if not places:
        return ""
    icon = ('<div class="d-flex align-items-center"><i class="fa-regular fa-location-dot fs-xs" '
            'aria-hidden="true"></i></div> <div class="font-barlow text-gray-03 position-relative">')
    if len(places) == 1:
        return f"{icon} <span>Hiring Remotely in </span> <span>{places[0]}</span> </div>"
    cells = "".join(f"<div class='col-lg-6 px-md'>{p}</div>" for p in places)
    title = html.escape(f"<div class='row g-xs py-sm'>{cells}</div>", quote=True)
    return f'{icon} <span class="cursor-pointer" data-bs-toggle="tooltip" title="{title}"> {len(places)} Locations </span> </div>'



def _job(job_id: int = 11) -> Job:
    return Job(
        url=f"https://builtin.com/job/planner-scheduler/{job_id}", title="Planner Scheduler",
        company="Unknown", ats_type=ATSType.BUILTIN, ats_id=str(job_id),
    )


def test_get_description_reads_the_posting_on_the_job_page(httpx_mock) -> None:
    from datetime import UTC, datetime

    httpx_mock.add_response(
        url="https://builtin.com/job/planner-scheduler/11", text=_job_page(_POSTING),
    )
    job = _job()

    description = BuiltInScraper("any").get_description(job)

    assert description == job.description
    assert "<b>builds</b>" in description  # tags survive for the markdown pass
    assert "&nbsp;" not in description
    assert job.company == "Flex"
    assert job.posted_at == datetime(2026, 10, 16, tzinfo=UTC)
    assert job.application_deadline == datetime(2026, 12, 28, 1, 21, 57, tzinfo=UTC)
    assert job.employment_type == "FULL_TIME"
    assert (job.salary_currency, job.salary_min, job.salary_max, job.salary_period) == (
        "USD", 82500, 113500, "YEAR",
    )
    assert [(p.label, p.city, p.region, p.country_iso) for p in job.locations] == [
        ("Milpitas, California, USA", "Milpitas", "California", "US"),
    ]
    assert job.location == "Milpitas, California, USA"
    assert (job.lat, job.lon) == (37.43, -121.89)


def test_job_page_keeps_every_place_and_the_remote_flag(httpx_mock) -> None:
    places = [
        {"@type": "Place", "address": {"addressCountry": country, "addressLocality": city}}
        for city, country in (("Mesa", "USA"), ("London", "GBR"))
    ]
    httpx_mock.add_response(
        url="https://builtin.com/job/planner-scheduler/11",
        text=_job_page({**_POSTING, "jobLocation": places, "jobLocationType": "TELECOMMUTE"}),
    )
    job = _job()
    job.location = "Mesa, AZ, USA; London, GBR"
    job.country_iso = "US"  # what a card naming one US place gives

    BuiltInScraper("any").get_description(job)

    assert [(p.city, p.country_iso) for p in job.locations] == [("Mesa", "US"), ("London", "GB")]
    assert job.location == "Mesa, AZ, USA; London, GBR"  # the card's own wording stays
    assert job.country_iso == "US"  # the first place's
    assert job.is_remote is True
    assert job.lat is None


def test_job_page_of_a_remote_job_drops_fully_valais(httpx_mock) -> None:
    fully = {"@type": "Place", "address": {"addressCountry": "CHE", "addressLocality": "Fully",
                                           "addressRegion": "Valais"},
             "geo": {"latitude": 46.14, "longitude": 7.11}}
    httpx_mock.add_response(
        url="https://builtin.com/job/planner-scheduler/11",
        text=_job_page({**_POSTING, "jobLocation": [fully], "jobLocationType": "TELECOMMUTE"}),
    )
    job = _job()

    BuiltInScraper("any").get_description(job)

    assert (job.location, job.locations, job.country_iso) == (None, None, None)
    assert (job.lat, job.lon) == (None, None)
    assert job.is_remote is True


def test_job_page_drops_an_office_word_place(httpx_mock) -> None:
    office = {"@type": "Place", "address": {"addressCountry": "MOZ", "addressLocality": "Office",
                                            "addressRegion": "Manica"}}
    httpx_mock.add_response(
        url="https://builtin.com/job/planner-scheduler/11",
        text=_job_page({**_POSTING, "jobLocation": [office]}),
    )
    job = _job()

    BuiltInScraper("any").get_description(job)

    assert job.locations is None or all(p.city != "Office" for p in job.locations)
    assert job.country_iso != "MZ"


@pytest.mark.parametrize(("label", "address"), [
    # The posting gives the place the word was read as, without the word.
    ("Office, Machaze, Manica, MOZ", {"addressCountry": "MOZ", "addressRegion": "Manica"}),
    ("Office, Lilongwe, Central Region, MWI",
     {"addressCountry": "MWI", "addressLocality": "Lilongwe", "addressRegion": "Central Region"}),
])
def test_job_page_drops_the_place_its_posting_gives_an_office_word(httpx_mock, label, address) -> None:
    httpx_mock.add_response(
        url="https://builtin.com/job/planner-scheduler/11",
        text=_job_page({**_POSTING, "jobLocation": [{"@type": "Place", "address": address}],
                        "jobLocationType": "TELECOMMUTE"}, places=(label,)),
    )
    job = _job()

    BuiltInScraper("any").get_description(job)

    assert (job.location, job.locations, job.country_iso) == (None, None, None)


def test_job_page_keeps_its_other_places_beside_an_office_word(httpx_mock) -> None:
    places = [{"@type": "Place", "address": {"addressCountry": "MOZ", "addressRegion": "Manica"}},
              {"@type": "Place", "address": {"addressCountry": "USA", "addressLocality": "San Francisco",
                                             "addressRegion": "California"}}]
    httpx_mock.add_response(
        url="https://builtin.com/job/planner-scheduler/11",
        text=_job_page({**_POSTING, "jobLocation": places},
                       places=("Office, Machaze, Manica, MOZ", "San Francisco, CA, USA")),
    )
    job = _job()

    read = BuiltInScraper("any").get_details(job)

    assert [(p.city, p.country_iso) for p in read.locations] == [("San Francisco", "US")]
    assert read.country_iso == "US"


def test_job_page_keeps_a_town_the_page_names_without_an_office_word(httpx_mock) -> None:
    lilongwe = {"addressCountry": "MWI", "addressLocality": "Lilongwe", "addressRegion": "Central Region"}
    httpx_mock.add_response(
        url="https://builtin.com/job/planner-scheduler/11",
        text=_job_page({**_POSTING, "jobLocation": [{"@type": "Place", "address": lilongwe}]},
                       places=("Lilongwe, Central Region, MWI",)),
    )
    job = _job()

    BuiltInScraper("any").get_description(job)

    assert (job.location, job.country_iso) == ("Lilongwe, Central Region, MWI", "MW")


@pytest.mark.parametrize("remote_on", ["card", "page"])
def test_a_card_s_fully_valais_leaves_a_job_that_can_be_remote(httpx_mock, remote_on) -> None:
    zurich = {"@type": "Place", "address": {"addressCountry": "CHE", "addressLocality": "Zurich",
                                            "addressRegion": "Zurich"}}
    posting = {**_POSTING, "jobLocation": [zurich]}
    if remote_on == "page":
        posting["jobLocationType"] = "TELECOMMUTE"
    httpx_mock.add_response(url="https://builtin.com/job/planner-scheduler/11", text=_job_page(posting))
    job = _job()
    job.location, job.country_iso = "Fully, Valais, CHE", "CH"
    job.locations = [JobLocation(label="Fully, Valais, CHE", city="Fully", region="Valais", country_iso="CH")]
    job.is_remote = True if remote_on == "card" else None

    BuiltInScraper("any").get_description(job)

    assert [place.city for place in job.locations] == ["Zurich"]
    assert (job.location, job.country_iso, job.is_remote) == ("Zurich, Zurich, CHE", "CH", True)


def test_a_day_that_does_not_exist_leaves_the_date_empty(httpx_mock) -> None:
    httpx_mock.add_response(
        url="https://builtin.com/job/planner-scheduler/11",
        text=_job_page({**_POSTING, "datePosted": "2026-02-30"}),
    )
    job = _job()

    assert BuiltInScraper("any").get_description(job) is not None
    assert job.posted_at is None


def test_job_pages_go_through_the_callers_transport(httpx_mock) -> None:
    import httpx

    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, text=_job_page(_POSTING))

    scraper = BuiltInScraper("any")
    scraper.transport = httpx.MockTransport(handler)

    assert scraper.get_description(_job()) is not None
    assert seen == ["https://builtin.com/job/planner-scheduler/11"]


def test_an_async_only_transport_fails_the_job_page_not_the_run(httpx_mock) -> None:
    import httpx

    class AsyncOnly(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(200)

    scraper = BuiltInScraper("any")
    scraper.transport = AsyncOnly()

    with pytest.raises(ScraperError, match="BaseTransport"):
        scraper.get_description(_job())


def test_a_gone_job_page_gives_no_description(httpx_mock) -> None:
    httpx_mock.add_response(url="https://builtin.com/job/planner-scheduler/11", status_code=404)

    assert BuiltInScraper("any").get_description(_job()) is None


def test_a_rate_limited_job_page_is_read_again(httpx_mock, monkeypatch) -> None:
    import ats_scrapers.scrapers.builtin as bi

    monkeypatch.setattr(bi, "MAX_RETRIES", 3)
    httpx_mock.add_response(url="https://builtin.com/job/planner-scheduler/11", status_code=429)
    httpx_mock.add_response(
        url="https://builtin.com/job/planner-scheduler/11", text=_job_page(_POSTING),
    )

    assert BuiltInScraper("any").get_description(_job()) is not None


def test_a_job_page_refused_every_time_raises(httpx_mock) -> None:
    httpx_mock.add_response(url="https://builtin.com/job/planner-scheduler/11", status_code=503)

    with pytest.raises(ScraperError, match="503"):
        BuiltInScraper("any").get_description(_job())


def test_fetch_reads_every_job_page_after_the_listing(httpx_mock) -> None:
    _one_page(httpx_mock, [_item(position=1, job_id=11, name="Planner Scheduler")], _card(11))
    httpx_mock.add_response(
        url="https://builtin.com/job/planner-scheduler/11", text=_job_page(_POSTING),
    )

    (job,) = BuiltInScraper("any").fetch()

    assert job.company == "Micron Technology"  # the card's name stays
    assert job.description.startswith("<p>Plan")
    assert job.location == "Boise, ID, USA"


def test_time_budget_leaves_job_pages_unread(httpx_mock, caplog) -> None:
    httpx_mock.add_response(
        url="https://builtin.com/jobs?pageSize=25&page=1",
        text=_listing_html([_item(position=1, job_id=1, name="Newest")]),
    )

    with caplog.at_level("WARNING", logger="ats_scrapers.scrapers.builtin"):
        (job,) = BuiltInScraper("any", max_pages=1, max_seconds=0).fetch()

    assert job.description is None
    assert "1 job pages unread" in caplog.text


class _Clock:
    """``time.monotonic`` and ``time.sleep`` of the scraper and its pacers."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import ats_scrapers.fetch as fetch
        import ats_scrapers.scrapers.builtin as bi

        self.now = 100.0
        self.slept: list[float] = []
        for module in (bi, fetch):
            monkeypatch.setattr(module.time, "monotonic", lambda: self.now)
            monkeypatch.setattr(module.time, "sleep", self.sleep)

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def test_a_route_starts_job_pages_at_its_rate_without_waiting_for_answers(monkeypatch) -> None:
    import ats_scrapers.scrapers.builtin as bi

    clock = _Clock(monkeypatch)
    scraper = BuiltInScraper("any", proxies=["http://route-1:8080"])
    starts: list[float] = []

    def answer(url: str, index: int) -> tuple[int, str]:
        starts.append(clock.now)
        clock.now += 5.0  # a slow answer
        return 200, "page"

    monkeypatch.setattr(scraper, "_get_sync", answer)

    for job_id in (1, 2, 3):
        assert scraper._job_page(f"https://builtin.com/job/a/{job_id}") == "page"

    # Each start waits for the pace, never for the previous answer.
    assert clock.slept == []
    assert starts == [100.0, 105.0, 110.0]
    assert 1 / bi.DETAIL_RATE < 5.0


def test_job_pages_take_turns_over_the_routes(monkeypatch) -> None:
    _Clock(monkeypatch)
    scraper = BuiltInScraper("any", proxies=[None, "http://route-1:8080", "http://route-2:8080"])
    used: list[int] = []
    monkeypatch.setattr(scraper, "_get_sync", lambda url, index: (used.append(index), (200, "page"))[1])

    for job_id in range(6):
        scraper._job_page(f"https://builtin.com/job/a/{job_id}")

    assert used == [0, 1, 2, 0, 1, 2]


def test_a_refused_route_rests_and_another_one_reads_the_page(monkeypatch) -> None:
    import ats_scrapers.scrapers.builtin as bi

    clock = _Clock(monkeypatch)
    monkeypatch.setattr(bi, "MAX_RETRIES", 3)
    monkeypatch.setattr(bi, "ROUTE_REST", 15.0)
    monkeypatch.setattr(bi, "RETRY_BASE_DELAY", 5.0)
    scraper = BuiltInScraper("any", proxies=["http://route-1:8080", "http://route-2:8080"])
    sent: list[tuple[int, float]] = []
    answers = iter([429, 200, 200, 200])

    def answer(url: str, index: int) -> tuple[int, str]:
        sent.append((index, clock.now))
        status = next(answers)
        return status, "page" if status == 200 else ""

    monkeypatch.setattr(scraper, "_get_sync", answer)

    assert scraper._job_page("https://builtin.com/job/a/1") == "page"
    assert scraper._job_page("https://builtin.com/job/b/2") == "page"
    assert scraper._job_page("https://builtin.com/job/c/3") == "page"

    first_route = sent[0][0]
    other = 1 - first_route
    # The refused page goes at once through the other route, which then
    # carries every page until the first one has rested.
    pace = pytest.approx(1 / bi.DETAIL_RATE)
    assert clock.slept == [pace, pace]
    assert [index for index, _ in sent] == [first_route, other, other, other]
    assert all(at < 115.0 for _, at in sent)
    assert scraper.detail_failures == {"429": 1}


def test_a_route_refusing_a_page_s_last_try_rests_and_a_gone_page_clears_its_refusals(monkeypatch) -> None:
    import ats_scrapers.scrapers.builtin as bi
    from ats_scrapers.exceptions import ScraperError

    clock = _Clock(monkeypatch)
    monkeypatch.setattr(bi, "MAX_RETRIES", 1)
    monkeypatch.setattr(bi, "ROUTE_REST", 15.0)
    scraper = BuiltInScraper("any", proxies=["http://route-1:8080"])
    answers = iter([(429, ""), (404, "")])
    monkeypatch.setattr(scraper, "_get_sync", lambda url, index: next(answers))

    with pytest.raises(ScraperError):
        scraper._job_page("https://builtin.com/job/a/1")
    assert scraper._resting_until[0] == pytest.approx(clock.now + 15.0)
    assert scraper._refusals_in_a_row == [1]

    assert scraper._job_page("https://builtin.com/job/b/2") is None
    assert scraper._refusals_in_a_row == [0]


def test_while_every_route_rests_the_page_waits_for_the_first_to_wake(monkeypatch) -> None:
    import ats_scrapers.scrapers.builtin as bi

    clock = _Clock(monkeypatch)
    monkeypatch.setattr(bi, "MAX_RETRIES", 3)
    monkeypatch.setattr(bi, "ROUTE_REST", 15.0)
    scraper = BuiltInScraper("any", proxies=["http://route-1:8080"])
    answers = iter([(403, ""), (0, ""), (200, "page")])
    monkeypatch.setattr(scraper, "_get_sync", lambda url, index: next(answers))

    assert scraper._job_page("https://builtin.com/job/a/1") == "page"

    # Its rest doubles while the route keeps refusing.
    assert clock.slept == [15.0, 30.0]
    assert scraper.detail_failures == {"403": 1, "network": 1}


def test_a_server_error_is_read_again_at_once_through_another_route(monkeypatch) -> None:
    import ats_scrapers.scrapers.builtin as bi

    clock = _Clock(monkeypatch)
    monkeypatch.setattr(bi, "MAX_RETRIES", 2)
    monkeypatch.setattr(bi, "RETRY_BASE_DELAY", 8.0)
    scraper = BuiltInScraper("any", proxies=["http://route-1:8080", "http://route-2:8080"])
    answers = iter([(502, ""), (200, "page")])
    used: list[int] = []
    monkeypatch.setattr(
        scraper, "_get_sync", lambda url, index: (used.append(index), next(answers))[1],
    )

    assert scraper._job_page("https://builtin.com/job/a/1") == "page"
    assert clock.slept == []
    assert sorted(used) == [0, 1]
    # A server error does not rest the route.
    assert scraper._refusals_in_a_row == [0, 0]


def test_a_server_error_on_a_single_route_waits_before_the_page_is_read_again(monkeypatch) -> None:
    import ats_scrapers.scrapers.builtin as bi

    clock = _Clock(monkeypatch)
    monkeypatch.setattr(bi, "MAX_RETRIES", 2)
    monkeypatch.setattr(bi, "RETRY_BASE_DELAY", 8.0)
    scraper = BuiltInScraper("any", proxies=["http://route-1:8080"])
    answers = iter([(502, ""), (200, "page")])
    monkeypatch.setattr(scraper, "_get_sync", lambda url, index: next(answers))

    assert scraper._job_page("https://builtin.com/job/a/1") == "page"
    assert clock.slept == [8.0]


def test_job_pages_follow_the_callers_pacers(monkeypatch) -> None:
    class Pacer:
        def __init__(self) -> None:
            self.started: list[str] = []

        def expected_wait(self, url: str) -> float:
            return float(len(self.started))

        def wait_sync(self, url: str, *, timeout: float | None = None) -> None:
            self.started.append(url)

    pacers = [Pacer(), Pacer()]
    scraper = BuiltInScraper("any", proxies=[None, "http://route-1:8080"], pacers=pacers)  # type: ignore[arg-type]
    monkeypatch.setattr(scraper, "_get_sync", lambda url, index: (200, "page"))

    for job_id in range(4):
        scraper._job_page(f"https://builtin.com/job/a/{job_id}")

    assert [len(pacer.started) for pacer in pacers] == [2, 2]


def test_pacers_need_one_pacer_per_route() -> None:
    with pytest.raises(ValueError, match="one pacer for each route"):
        BuiltInScraper("any", proxies=[None, "http://route-1:8080"], pacers=[None])


def test_job_pages_of_a_route_share_one_client(httpx_mock) -> None:
    for job_id in (11, 12):
        httpx_mock.add_response(
            url=f"https://builtin.com/job/planner-scheduler/{job_id}", text=_job_page(_POSTING),
        )
    scraper = BuiltInScraper("any")

    assert scraper.get_description(_job(11)) is not None
    client = scraper._detail_client(0, cloak=False)
    assert scraper.get_description(_job(12)) is not None

    assert scraper._detail_client(0, cloak=False) is client
    scraper.close()
    assert client.is_closed


# --- spare routes -------------------------------------------------------------


def test_spare_routes_are_the_retry_routes_not_already_spread_over() -> None:
    scraper = BuiltInScraper("any", proxies=[None, "http://route-1:8080"])
    scraper.retry_routes = ["", "http://route-1:8080", "http://spare:8080", "http://spare:8080"]

    assert scraper._spare_routes() == ["http://spare:8080"]


def test_job_pages_take_a_spare_route_while_every_route_rests(monkeypatch) -> None:
    import ats_scrapers.scrapers.builtin as bi

    clock = _Clock(monkeypatch)
    monkeypatch.setattr(bi, "MAX_RETRIES", 3)
    monkeypatch.setattr(bi, "ROUTE_REST", 15.0)
    monkeypatch.setattr(bi, "RETRY_BASE_DELAY", 5.0)
    scraper = BuiltInScraper("any", proxies=["http://route-1:8080"])
    scraper.retry_routes = ["http://route-1:8080", ""]
    sent: list[int] = []
    answers = iter([429, 200, 200])

    def answer(url: str, index: int) -> tuple[int, str]:
        sent.append(index)
        status = next(answers)
        return status, "page" if status == 200 else ""

    monkeypatch.setattr(scraper, "_get_sync", answer)

    assert scraper._job_page("https://builtin.com/job/a/1") == "page"
    assert scraper._job_page("https://builtin.com/job/b/2") == "page"

    # The refused page goes at once through the spare route, a direct one,
    # which carries the next page too while the route rests.
    assert sent == [0, 1, 1]
    assert clock.slept == [pytest.approx(1 / bi.DETAIL_RATE)]
    assert scraper._route(1) == ""


def _httpcloak(monkeypatch: pytest.MonkeyPatch, answer) -> list[tuple[int, str | None]]:
    """Stand in for httpcloak: ``answer(page, proxy)`` gives a status and a
    text, or raises. The pages asked for are recorded with their proxy."""
    import sys
    import types
    from importlib.machinery import ModuleSpec

    sent: list[tuple[int, str | None]] = []

    def get(url: str, timeout: float = 30.0, proxy: str | None = None) -> object:
        page = int(url.rsplit("=", 1)[1])
        sent.append((page, proxy))
        status, text = answer(page, proxy)
        return types.SimpleNamespace(status_code=status, content=text.encode())

    stub = types.ModuleType("httpcloak")
    stub.__spec__ = ModuleSpec("httpcloak", loader=None)
    stub.get = get  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "httpcloak", stub)
    return sent


def _listing_sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    import asyncio

    import ats_scrapers.scrapers.builtin as bi

    waited: list[float] = []
    real_sleep = asyncio.sleep

    async def sleep(delay: float, *args: object) -> None:
        if delay:
            waited.append(delay)
        await real_sleep(0)

    monkeypatch.setattr(bi.asyncio, "sleep", sleep)
    return waited


_PAGES = {n: _listing_html([_item(position=1, job_id=n, name=f"Job {n}")]) for n in (1, 2, 3)}


@pytest.mark.parametrize("refusal", [429, 403, 0], ids=["429", "403", "network"])
def test_a_listing_reader_refused_through_httpcloak_moves_to_a_spare_route(
    monkeypatch, refusal: int,
) -> None:
    import ats_scrapers.scrapers.builtin as bi

    monkeypatch.setattr(bi, "MAX_RETRIES", 3)
    monkeypatch.setattr(bi, "RETRY_BASE_DELAY", 5.0)
    monkeypatch.setattr(bi, "DETAIL_RATE", 1e9)  # the spare's pacer
    sleeps = _listing_sleeps(monkeypatch)

    def answer(page: int, proxy: str | None) -> tuple[int, str]:
        if proxy == "http://route-1:8080" and page == 2:
            if not refusal:
                raise RuntimeError("dial tcp: i/o timeout")
            return refusal, ""
        return 200, _PAGES[page]

    sent = _httpcloak(monkeypatch, answer)
    scraper = _listing_only(proxies=["http://route-1:8080"], max_pages=3)
    scraper.retry_routes = ["http://spare:8080"]
    scraper._use_httpcloak = True

    assert [j.ats_id for j in scraper.fetch()] == ["1", "2", "3"]
    # The reader's next page stays on the spare route.
    assert sent == [
        (1, "http://route-1:8080"), (2, "http://route-1:8080"),
        (2, "http://spare:8080"), (3, "http://spare:8080"),
    ]
    assert sleeps == []


def test_a_listing_reader_never_moves_to_another_reader_s_route(monkeypatch) -> None:
    import ats_scrapers.scrapers.builtin as bi

    monkeypatch.setattr(bi, "MAX_RETRIES", 3)
    monkeypatch.setattr(bi, "RETRY_BASE_DELAY", 5.0)
    sleeps = _listing_sleeps(monkeypatch)
    refused = iter([True])

    def answer(page: int, proxy: str | None) -> tuple[int, str]:
        if page == 2 and next(refused, False):
            return 429, ""
        return 200, _PAGES[page]

    sent = _httpcloak(monkeypatch, answer)
    routes = ["http://route-1:8080", "http://route-2:8080"]
    scraper = _listing_only(proxies=routes, max_pages=3)
    scraper.retry_routes = routes
    scraper._use_httpcloak = True

    assert sorted(j.ats_id for j in scraper.fetch()) == ["1", "2", "3"]
    # The refused route rests while the other reader carries on.
    assert sent[:3] == [(1, routes[0]), (2, routes[0]), (2, routes[0])]
    assert sleeps == [5.0]


class _RecordingPacer:
    """Gives every start at once and records it."""

    def __init__(self) -> None:
        self.started: list[str] = []

    def expected_wait(self, url: str) -> float:
        return 0.0

    async def wait(self, url: str, *, timeout: float | None = None) -> None:
        self.started.append(url)

    def wait_sync(self, url: str, *, timeout: float | None = None) -> None:
        self.started.append(url)


def test_listing_and_job_pages_of_a_route_share_its_pacer(httpx_mock, monkeypatch) -> None:
    listing = "https://builtin.com/jobs?pageSize=25&page=1"
    httpx_mock.add_response(url=listing, text=_listing_html([_item(position=1, job_id=1, name="Job 1")]))
    pacer = _RecordingPacer()
    scraper = _listing_only(proxies=["http://route-1:8080"], pacers=[pacer], max_pages=1)

    scraper.fetch()
    monkeypatch.setattr(scraper, "_get_sync", lambda url, index: (200, "page"))
    scraper._job_page("https://builtin.com/job/a/1")

    assert pacer.started == [listing, "https://builtin.com/job/a/1"]


def test_a_listing_page_moved_to_a_spare_route_by_httpx_waits_for_the_spare_s_pacer(
    httpx_mock, monkeypatch,
) -> None:
    import ats_scrapers.scrapers.builtin as bi

    monkeypatch.setattr(bi, "MAX_RETRIES", 3)
    pages = {p: _listing_html([_item(position=1, job_id=p, name=f"Job {p}")]) for p in (1, 2, 3)}
    httpx_mock.add_response(url="https://builtin.com/jobs?pageSize=25&page=1", text=pages[1])
    httpx_mock.add_response(url="https://builtin.com/jobs?pageSize=25&page=2", status_code=429)
    httpx_mock.add_response(url="https://builtin.com/jobs?pageSize=25&page=2", text=pages[2])
    httpx_mock.add_response(url="https://builtin.com/jobs?pageSize=25&page=3", text=pages[3])
    own, spare = _RecordingPacer(), _RecordingPacer()
    monkeypatch.setattr(bi, "HostPacer", lambda *args, **kwargs: spare)
    scraper = _listing_only(proxies=["http://route-1:8080"], pacers=[own], max_pages=3)
    scraper.retry_routes = ["http://spare:8080"]

    assert sorted(j.ats_id for j in scraper.fetch()) == ["1", "2", "3"]

    def started(pacer: _RecordingPacer) -> list[int]:
        return [int(url.rsplit("=", 1)[1]) for url in pacer.started]

    # The 429 moves the fetcher to the spare, whose pacer then paces its pages.
    assert started(own) == [1, 2]
    assert started(spare) == [2, 3]


def test_a_listing_page_through_httpcloak_waits_for_the_pacer_of_its_route(monkeypatch) -> None:
    import ats_scrapers.scrapers.builtin as bi

    monkeypatch.setattr(bi, "MAX_RETRIES", 3)
    _listing_sleeps(monkeypatch)

    def answer(page: int, proxy: str | None) -> tuple[int, str]:
        if proxy == "http://route-1:8080" and page == 2:
            return 429, ""
        return 200, _PAGES[page]

    _httpcloak(monkeypatch, answer)
    own, spare = _RecordingPacer(), _RecordingPacer()
    monkeypatch.setattr(bi, "HostPacer", lambda *args, **kwargs: spare)
    scraper = _listing_only(proxies=["http://route-1:8080"], pacers=[own], max_pages=3)
    scraper.retry_routes = ["http://spare:8080"]
    scraper._use_httpcloak = True

    scraper.fetch()

    def pages(pacer: _RecordingPacer) -> list[int]:
        return [int(url.rsplit("=", 1)[1]) for url in pacer.started]

    # The refused page goes again through the spare route at the spare's pace.
    assert pages(own) == [1, 2]
    assert pages(spare) == [2, 3]


def test_fetch_stream_hands_on_each_job_once_and_reads_no_job_page(httpx_mock) -> None:
    import json as json_

    state = {
        "remotePreferenceFilterOptions": [{"alias": "remote"}],
        "categoriesFilterOptions": [{"alias": "data"}],
        "experiencesFilterOptions": [{"alias": "senior"}],
        "companySizesFilterOptions": [{"alias": "1000"}],
    }
    first = _listing_html([_item(position=1, job_id=1, name="Analyst")]).replace(
        "<body>", f"<body><script>Builtin.jobBoardInit({json_.dumps(state)});</script>",
    )
    httpx_mock.add_response(url="https://builtin.com/jobs?pageSize=25&page=1", text=first)
    httpx_mock.add_response(url="https://builtin.com/jobs?pageSize=25&page=2", text=_empty_page())
    httpx_mock.add_response(
        url="https://builtin.com/jobs/remote/data/senior?allLocations=true&pageSize=25&page=1",
        text=_listing_html([
            _item(position=1, job_id=1, name="Analyst"),
            _item(position=2, job_id=2, name="Scientist"),
        ]),
    )
    httpx_mock.add_response(
        url="https://builtin.com/jobs/remote/data/senior?allLocations=true&pageSize=25&page=2",
        text=_empty_page(),
    )

    async def collect() -> list[Job]:
        return [job async for job in BuiltInScraper("any", pacers=[None]).fetch_stream()]

    import asyncio

    jobs = asyncio.run(collect())

    assert sorted(job.ats_id for job in jobs) == ["1", "2"]
    assert all(job.description is None for job in jobs)


def test_never_calls_firecrawl_even_when_env_key_exists(
    httpx_mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A leaked FIRECRAWL_API_KEY in cron/env must not turn on per-job
    paid enrichment."""
    monkeypatch.setenv("FIRECRAWL_API_KEY", "fc-leaked-key")
    httpx_mock.add_response(
        url="https://builtin.com/jobs?pageSize=25&page=1",
        text=_listing_html([_item(position=1, job_id=1, name="X")]),
    )
    httpx_mock.add_response(
        url=re.compile(r"^https://builtin\.com/jobs\?pageSize=25&page=[2-9]$"),
        text=_empty_page(), is_reusable=True,
    )
    jobs = _listing_only().fetch()
    assert jobs[0].company == "Unknown"
    assert jobs[0].title == "X"


# --- error handling ---------------------------------------------------------


def test_persistent_500_raises(httpx_mock) -> None:
    httpx_mock.add_response(url=_LISTING_RE, status_code=500, is_reusable=True)
    with pytest.raises(ScraperError):
        _listing_only().fetch()


def test_a_direct_retry_route_stays_beside_an_unset_proxy() -> None:
    unset = BuiltInScraper("any")
    unset.retry_routes = ["", "http://b.test:1"]
    direct = BuiltInScraper("any", proxies=[None])
    direct.retry_routes = ["", "http://b.test:1"]

    assert unset._spare_routes() == ["", "http://b.test:1"]
    assert direct._spare_routes() == ["http://b.test:1"]
