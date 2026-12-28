"""Recruitee offer responses from 60secondstonapoli on 2026-12-17.
The published offer keeps the fields used here, with the description and
requirements shortened. Offer 2848347 returned the not-found answer and
2850213 the rate limit page. On 11bitstudios the live id 2855886 returned
the identical not-found body. The ROVC listing links to freelancebijrovc.nl.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from ats_scrapers.exceptions import DetailFetchError, PostingClosedError
from ats_scrapers.fetch import HostPacer
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers.recruitee import RecruiteeScraper

FIXTURES = Path(__file__).parent / "fixtures" / "recruitee_details"
BOARD = "60secondstonapoli"
SITE = f"https://{BOARD}.recruitee.com"
PAGE = f"{SITE}/o/social-content-creative-lead-mwd-3"
API = f"{SITE}/api/offers"
DETAIL = f"{API}/2855886"
REMOVED = f"{SITE}/o/barkeeper-mwd-minijob-16"
NOT_FOUND = (FIXTURES / "not_found_404.json").read_text(encoding="utf-8")
UUID = "0190b3a0-1c2d-7e3f-8a4b-5c6d7e8f9a0b"


def _offer(**changes: object) -> dict:
    payload = json.loads((FIXTURES / "live.json").read_text(encoding="utf-8"))
    return {**payload["offer"], **changes}


def _job(url: str = PAGE, ats_id: str | None = "2855886", **extra: object) -> Job:
    return Job(
        url=url,
        ats_id=ats_id,
        ats_type=ATSType.RECRUITEE,
        title="Engineer",
        company="Acme Group",
        **extra,
    )


def test_stored_row_reads_the_live_offer_without_a_listing(httpx_mock) -> None:
    offer = _offer()
    job = Job(
        url=offer["careers_url"], title=offer["title"], company=offer["company_name"],
        ats_type=ATSType.RECRUITEE, ats_id=str(offer["id"]), location=offer["location"],
    )
    httpx_mock.add_response(method="GET", url=DETAIL, json={"offer": offer})

    result = RecruiteeScraper(BOARD).get_details(job)

    assert result.url == job.url
    assert result.ats_id == job.ats_id
    assert result.title == offer["title"]
    assert result.description.startswith("**Wir sind die Vorreiter")
    assert len(httpx_mock.get_requests()) == 1


def test_live_offer_is_read_as_the_listing_reads_it(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL, json={"offer": _offer()})
    httpx_mock.add_response(url=API, json={"offers": [_offer()]})
    httpx_mock.add_response(method="HEAD", url=f"{SITE}/")
    job = _job(description="Listed.", uuid=UUID)
    before = job.model_dump()

    result = RecruiteeScraper(BOARD, include_descriptions=False).get_details(job)

    [request] = httpx_mock.get_requests()
    assert request.headers["Accept"] == "application/json"
    assert job.model_dump() == before
    [listed] = RecruiteeScraper(BOARD).fetch()
    exclude = {"uuid", "fetched_at", "posted_at"}
    assert result.model_dump(exclude=exclude) == listed.model_dump(exclude=exclude)
    assert result.posted_at == listed.posted_at.replace(tzinfo=UTC)
    assert result.uuid == UUID
    assert result.title == "Social Content & Creative Lead (m/w/d)"
    assert result.location == "München, Bayern, Deutschland"
    assert result.country_iso == "DE"
    assert result.is_remote is False
    assert result.employment_type == "FULL_TIME"
    assert result.description.startswith("**Wir sind die Vorreiter")
    assert "\n\n\n* Nachweisbare Erfolge:" in result.description
    assert result.source_updated_at == datetime(2026, 12, 4, 9, 3, 33, tzinfo=UTC)
    assert result.posted_at == datetime(2026, 12, 4, 8, 28, 17, tzinfo=UTC)


@pytest.mark.parametrize("include", [False, True])
def test_listing_preserves_utc_suffix_and_inline_description(httpx_mock, include: bool) -> None:
    offer = _offer(created_at="2026-12-04 08:28:17  UTC")
    httpx_mock.add_response(url=API, json={"offers": [offer]})
    httpx_mock.add_response(method="HEAD", url=f"{SITE}/")
    scraper = RecruiteeScraper(BOARD, include_descriptions=include)

    [job] = scraper.fetch()

    assert job.posted_at == datetime(2026, 12, 4, 8, 28, 17)
    assert scraper.get_description(job).startswith("**Wir sind die Vorreiter")
    assert len(httpx_mock.get_requests()) == 2


@pytest.mark.parametrize("include", [False, True])
def test_rovc_listing_raw_only_adds_the_native_offer_url(httpx_mock, include: bool) -> None:
    site = "https://rovcfreelance.recruitee.com"
    payload = json.loads((FIXTURES / "rovc_listing.json").read_text(encoding="utf-8"))
    httpx_mock.add_response(url=f"{site}/api/offers", json=payload)
    httpx_mock.add_response(method="HEAD", url=f"{site}/")

    jobs = RecruiteeScraper("rovcfreelance", include_descriptions=include).fetch()

    assert [str(job.url) for job in jobs] == [offer["careers_url"] for offer in payload["offers"]]
    expected = (
        [{"employment_type_code": "freelance"}] * 3
        + [{"employment_type_code": "freelance", "tags": ["Freelance"]}] * 2
    )
    for job, offer, raw in zip(jobs, payload["offers"], expected, strict=True):
        assert job.raw == {**raw, "recruitee_offer_url": f"{site}/api/offers/{offer['id']}"}
    assert len(httpx_mock.get_requests()) == 2


@pytest.mark.parametrize(
    "created", ["2026-12-04 08:28:17", "2026-12-04 08:28:17  UTC", "2026-12-04T09:28:17+01:00"]
)
def test_posted_at_is_aware(httpx_mock, created: str) -> None:
    httpx_mock.add_response(url=DETAIL, json={"offer": _offer(created_at=created)})

    result = RecruiteeScraper(BOARD).get_details(_job())

    assert result.posted_at == datetime(2026, 12, 4, 8, 28, 17, tzinfo=UTC)


def test_a_new_salary_replaces_the_whole_range(httpx_mock) -> None:
    salary = {"min": 150_000, "currency": "EUR"}
    httpx_mock.add_response(url=DETAIL, json={"offer": _offer(salary=salary)})
    job = _job(
        salary_min=100_000, salary_max=130_000, salary_currency="USD", salary_period="YEAR",
        salary_summary="$100k to $130k", compensation_components=[{"kind": "bonus", "currency": "USD"}],
    )

    result = RecruiteeScraper(BOARD).get_details(job)

    assert result.salary_min == 150_000
    assert result.salary_currency == "EUR"
    assert result.salary_max is None
    assert result.salary_summary is None
    assert result.salary_period is None
    assert result.compensation_components is None
    assert job.salary_max == 130_000


def test_an_empty_salary_keeps_the_callers_pay(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL, json={"offer": _offer(salary={"min": None, "max": None})})
    job = _job(salary_min=100_000, salary_max=130_000, salary_currency="USD")

    assert RecruiteeScraper(BOARD).get_details(job).salary == job.salary


def test_a_new_currency_cannot_inherit_old_amounts(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL, json={"offer": _offer(salary={"currency": "EUR"})})
    job = _job(salary_currency="USD", salary_min=100_000, salary_summary="$100k")

    result = RecruiteeScraper(BOARD).get_details(job)

    assert result.salary_currency == "EUR"
    assert result.salary_min is None
    assert result.salary_summary is None


def test_stated_locations_keep_attendance_at_an_unchanged_location(httpx_mock) -> None:
    offer = _offer(locations=[{"country_code": "DE"}])
    del offer["remote"]
    httpx_mock.add_response(url=DETAIL, json={"offer": offer})
    job = _job(location=offer["location"], is_remote=True, workplace_type="remote")

    result = RecruiteeScraper(BOARD).get_details(job)

    assert result.location == job.location
    assert result.is_remote is True
    assert result.workplace_type == "remote"


def test_two_countries_replace_a_single_country_at_the_same_location(httpx_mock) -> None:
    offer = _offer(
        location="Remote", remote=True, country_code="NL",
        locations=[{"country_code": "NL"}, {"country_code": "DE"}],
    )
    httpx_mock.add_response(url=DETAIL, json={"offer": offer})
    job = _job(location="Remote", country_iso="NL", region="Utrecht", is_remote=True)

    result = RecruiteeScraper(BOARD).get_details(job)

    assert result.location == "Remote"
    assert result.country_iso is None
    assert result.region is None
    assert job.country_iso == "NL"


@pytest.mark.parametrize("country", ["DE", "nl", None])
def test_geography_follows_the_country_at_an_unchanged_location(httpx_mock, country: str | None) -> None:
    offer = _offer(location="Remote", remote=True)
    if country is None:
        del offer["country_code"]
    else:
        offer["country_code"] = country
    httpx_mock.add_response(url=DETAIL, json={"offer": offer})
    job = _job(
        location="Remote", country_iso="NL", region="Utrecht", lat=52.09, lon=5.12,
        locations=[{"label": "Utrecht", "country_iso": "NL"}],
    )
    before = job.model_dump()

    result = RecruiteeScraper(BOARD).get_details(job)

    assert job.model_dump() == before
    assert result.location == "Remote"
    if country == "DE":
        assert result.country_iso == "DE"
        assert (result.region, result.lat, result.lon, result.locations) == (None, None, None, None)
    else:
        assert result.country_iso == "NL"
        assert (result.region, result.lat, result.lon, result.locations) == ("Utrecht", 52.09, 5.12, job.locations)


def test_a_new_employment_label_replaces_the_engagement_and_attendance(httpx_mock) -> None:
    offer = _offer(employment_type_code="full_time", remote=False)
    httpx_mock.add_response(url=DETAIL, json={"offer": offer})
    job = _job(location=offer["location"], engagement_type="internship", is_remote=True, workplace_type="remote")

    result = RecruiteeScraper(BOARD).get_details(job)

    assert result.employment_type == "FULL_TIME"
    assert result.engagement_type is None
    assert result.is_remote is False
    assert result.workplace_type is None


def test_unmentioned_fields_survive_when_the_offer_is_unchanged(httpx_mock) -> None:
    offer = _offer()
    for key in ("country_code", "careers_apply_url", "careers_url", "slug", "employment_type_code", "remote"):
        del offer[key]
    httpx_mock.add_response(url=DETAIL, json={"offer": offer})
    job = _job(
        location=offer["location"], country_iso="DE", apply_url=f"{PAGE}/c/new",
        engagement_type="permanent", is_remote=False,
        raw={"recruitee_offer_url": DETAIL, "tags": ["Engineering"]},
    )

    result = RecruiteeScraper(BOARD).get_details(job)

    assert result.country_iso == "DE"
    assert result.url == job.url
    assert result.apply_url == job.apply_url
    assert result.engagement_type == "permanent"
    assert result.is_remote is False
    assert result.raw == job.raw


@pytest.mark.parametrize("raw", [None, {"tags": ["Engineering"]}])
def test_offer_moving_to_a_custom_domain_can_be_read_again(httpx_mock, raw: dict | None) -> None:
    page = "https://careers.example.com/o/engineer"
    offer = _offer(careers_url=page, careers_apply_url=None, employment_type_code=None)
    httpx_mock.add_response(url=DETAIL, json={"offer": offer}, is_reusable=True)
    job = _job(raw=raw)
    scraper = RecruiteeScraper(BOARD)

    first = scraper.get_details(job)
    second = scraper.get_details(first)

    assert str(first.url) == str(second.url) == page
    assert first.raw == second.raw == {**(raw or {}), "recruitee_offer_url": DETAIL}
    assert job.raw == raw
    assert [str(r.url) for r in httpx_mock.get_requests()] == [DETAIL, DETAIL]


def test_overflow_is_a_failed_read(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL, json={"offer": _offer(salary={"min": 10**350})})

    with pytest.raises(DetailFetchError) as caught:
        RecruiteeScraper(BOARD).get_details(_job())

    assert caught.value.status_code == 200
    assert isinstance(caught.value.__cause__, OverflowError)


def test_offer_on_a_custom_domain_is_read_there(httpx_mock) -> None:
    site = "https://jobs.example.com"
    page = f"{site}/o/senior-engineer"
    offer = _offer(careers_url=page, careers_apply_url=None, company_name=None)
    httpx_mock.add_response(url=f"{site}/api/offers/2855886", json={"offer": offer})

    result = RecruiteeScraper(site).get_details(_job(f"{page}?lang=en"))

    assert str(result.url) == page
    assert result.company == "Acme Group"


def test_custom_listing_with_a_recruitee_link_uses_the_listing_host(httpx_mock) -> None:
    site = "https://careers.example.com"
    offer = _offer(careers_url="https://acme.recruitee.com/o/engineer", id=1)
    httpx_mock.add_response(url=f"{site}/api/offers", json={"offers": [offer]})
    httpx_mock.add_response(method="HEAD", url=f"{site}/")
    httpx_mock.add_response(url=f"{site}/api/offers/1", json={"offer": offer})
    [listed] = RecruiteeScraper(site).fetch()
    job = Job.model_validate_json(listed.model_dump_json())

    assert RecruiteeScraper(site).get_details(job).ats_id == "1"
    with pytest.raises(DetailFetchError):
        RecruiteeScraper("acme").get_details(job)
    assert len(httpx_mock.get_requests()) == 3


@pytest.mark.parametrize("public_host", [SITE, "https://careers.example.com"])
def test_redirected_listing_uses_the_responding_api_host(httpx_mock, public_host: str) -> None:
    site = "https://careers.example.com"
    offer = _offer(careers_url=PAGE.replace(SITE, public_host))
    httpx_mock.add_response(url=f"{site}/api/offers", status_code=302, headers={"Location": API})
    httpx_mock.add_response(url=API, json={"offers": [offer]})
    httpx_mock.add_response(method="HEAD", url=f"{site}/")
    httpx_mock.add_response(url=DETAIL, json={"offer": offer})
    scraper = RecruiteeScraper(site)
    [listed] = scraper.fetch()
    job = Job.model_validate_json(listed.model_dump_json())

    assert job.raw == {"employment_type_code": "fulltime_permanent", "recruitee_offer_url": DETAIL}
    assert scraper.get_details(job).ats_id == "2855886"
    assert str(httpx_mock.get_requests()[-1].url) == DETAIL
    assert len(httpx_mock.get_requests()) == 4


@pytest.mark.parametrize("path", ["/o/2855886", "/o/123", "/o/0001/", "/o/%32255886/", "/o/１２３"])
@pytest.mark.parametrize("raw", [None, {"recruitee_offer_url": DETAIL}])
def test_a_numeric_posting_slug_sends_nothing(httpx_mock, path: str, raw: dict | None) -> None:
    job = _job(f"{SITE}{path}", raw=raw)

    with pytest.raises(DetailFetchError) as caught:
        RecruiteeScraper(BOARD).get_details(job)

    assert caught.value.status_code is None
    assert httpx_mock.get_requests() == []


def test_a_numeric_slug_without_an_offer_id_is_never_requested(httpx_mock) -> None:
    scraper = RecruiteeScraper(BOARD)
    job = scraper._parse_offer(_offer(id=None, slug="2855886", careers_url=f"{SITE}/o/2855886"))
    assert job.ats_id == "2855886"
    assert job.raw == {"employment_type_code": "fulltime_permanent"}

    with pytest.raises(DetailFetchError) as caught:
        scraper.get_details(job)

    assert caught.value.status_code is None
    assert httpx_mock.get_requests() == []


def test_numeric_fallback_with_a_different_public_slug_looks_like_a_native_id(httpx_mock) -> None:
    listed = RecruiteeScraper(BOARD)._parse_offer(_offer(id=None, slug="2855886", careers_url=PAGE))
    assert listed.ats_id == "2855886"
    assert listed.raw == {"employment_type_code": "fulltime_permanent"}
    httpx_mock.add_response(method="GET", url=DETAIL, json={"offer": _offer()})

    assert RecruiteeScraper(BOARD).get_details(listed).ats_id == "2855886"


def test_custom_posting_domain_needs_a_link_to_the_configured_board(httpx_mock) -> None:
    board = "rovcfreelance"
    offer = json.loads((FIXTURES / "rovc_listing.json").read_text(encoding="utf-8"))["offers"][0]
    listed = RecruiteeScraper(board)._parse_offer(offer)
    restored = Job.model_validate_json(listed.model_dump_json())
    with pytest.raises(DetailFetchError):
        RecruiteeScraper(board).get_details(restored.model_copy(update={"raw": None}))
    assert httpx_mock.get_requests() == []

    url = f"https://{board}.recruitee.com/api/offers/{listed.ats_id}"
    httpx_mock.add_response(method="GET", url=url, json={"offer": {**offer, "status": "published"}})
    assert RecruiteeScraper(board).get_details(restored).url == listed.url


def test_a_stored_offer_cannot_authorize_a_different_id(httpx_mock) -> None:
    job = RecruiteeScraper(BOARD)._parse_offer(_offer())
    restored = Job.model_validate_json(job.model_dump_json())
    restored.ats_id = "2848347"

    with pytest.raises(DetailFetchError) as caught:
        RecruiteeScraper(BOARD).get_details(restored)

    assert caught.value.status_code is None
    assert httpx_mock.get_requests() == []


def test_a_saved_api_url_cannot_authorize_another_recruitee_board(httpx_mock) -> None:
    job = _job("https://other.recruitee.com/o/engineer", raw={"recruitee_offer_url": DETAIL})

    with pytest.raises(DetailFetchError) as caught:
        RecruiteeScraper(BOARD).get_details(job)

    assert caught.value.status_code is None
    assert httpx_mock.get_requests() == []


def test_listing_api_url_requires_a_public_posting_page(httpx_mock) -> None:
    scraper = RecruiteeScraper(API)
    job = scraper._parse_offer(_offer(careers_url=None, careers_apply_url=None))

    assert str(job.url) == f"{API}/o/social-content-creative-lead-mwd-3"
    with pytest.raises(DetailFetchError):
        scraper.get_details(job)
    assert httpx_mock.get_requests() == []

    httpx_mock.add_response(method="GET", url=DETAIL, json={"offer": _offer()})
    assert scraper.get_details(_job()).ats_id == job.ats_id


def test_a_renamed_offer_is_live_by_id(httpx_mock) -> None:
    offer = _offer()
    del offer["careers_apply_url"]
    httpx_mock.add_response(url=DETAIL, json={"offer": offer})
    job = _job(f"{SITE}/o/old-slug", apply_url=f"{SITE}/o/old-slug/c/new")

    result = RecruiteeScraper(BOARD).get_details(job)

    assert str(result.url) == PAGE
    assert result.apply_url is None
    assert job.apply_url is not None


def test_stored_row_reads_the_removed_offer_as_closed_without_a_listing(httpx_mock) -> None:
    job = Job(url=REMOVED, title="", company="", ats_type=ATSType.RECRUITEE, ats_id="2848347", location=None)
    httpx_mock.add_response(method="GET", url=f"{API}/2848347", status_code=404, text=NOT_FOUND)

    with pytest.raises(PostingClosedError, match="not found"):
        RecruiteeScraper(BOARD).get_details(job)

    assert len(httpx_mock.get_requests()) == 1


def test_not_found_is_relative_to_the_configured_board(httpx_mock) -> None:
    other = "https://11bitstudios.recruitee.com"
    url = f"{other}/api/offers/2855886"
    httpx_mock.add_response(url=DETAIL, json={"offer": _offer()})
    httpx_mock.add_response(url=url, status_code=404, text=NOT_FOUND)

    assert RecruiteeScraper(BOARD).get_details(_job()).ats_id == "2855886"
    with pytest.raises(DetailFetchError):
        RecruiteeScraper(other).get_details(_job())
    with pytest.raises(PostingClosedError):
        RecruiteeScraper(other).get_details(_job(PAGE.replace(SITE, other)))
    assert [str(r.url) for r in httpx_mock.get_requests()] == [DETAIL, url]


@pytest.mark.parametrize(
    "payload",
    [
        [],
        {"offers": [_offer()]},
        {"offer": None},
        {"offer": _offer(id=888)},
        {"error": "Not Found"},
        {"error": "Not Found", "offer": _offer()},
        {"errors": ["unavailable"], "offer": _offer()},
        {"offer": _offer(error="Not Found")},
        {"offer": _offer(id=None)},
        {"offer": _offer(status="unknown")},
        {"offer": _offer(title="  ")},
        {"offer": _offer(careers_url="invalid")},
    ],
)
def test_unexpected_offer_is_a_failed_read(httpx_mock, payload: object) -> None:
    httpx_mock.add_response(url=DETAIL, json=payload)

    with pytest.raises(DetailFetchError) as caught:
        RecruiteeScraper(BOARD).get_details(_job())

    assert caught.value.status_code == 200
    assert caught.value.url == DETAIL


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (200, "<html>challenge</html>"),
        (302, ""),
        (403, '{"error":"Public API disabled"}'),
        (404, "Not Found"),
        (404, '{"error":"Board not found"}'),
        (404, '{"error":"Not Found","code":"site_disabled"}'),
        (404, json.dumps({"error": "Not Found", "offer": _offer()})),
        (429, NOT_FOUND),
        (410, "Gone"),
        (429, (FIXTURES / "throttled_429.html").read_text(encoding="utf-8")),
        (503, NOT_FOUND),
    ],
)
def test_failed_read_is_sent_once(httpx_mock, status: int, body: str) -> None:
    httpx_mock.add_response(url=DETAIL, status_code=status, text=body, headers={"Location": SITE})

    with pytest.raises(DetailFetchError) as caught:
        RecruiteeScraper(BOARD).get_details(_job())

    assert caught.value.status_code == status
    assert caught.value.body == (body or None)
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.parametrize(
    "error", [httpx.ConnectTimeout("timed out"), httpx.InvalidURL("bad URL"), ValueError("proxy")]
)
def test_transport_failure_has_no_status(httpx_mock, error: Exception) -> None:
    httpx_mock.add_exception(error, url=DETAIL)

    with pytest.raises(DetailFetchError) as caught:
        RecruiteeScraper(BOARD).get_details(_job())

    assert caught.value.status_code is None
    assert caught.value.__cause__ is error


def test_a_held_transport_does_not_retry_or_change_routes() -> None:
    pacer = HostPacer(1)
    pacer.hold(DETAIL, 60)
    seen = []

    def send(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        pacer.wait_sync(str(request.url), timeout=0)
        pytest.fail("the route is on hold")

    scraper = RecruiteeScraper(BOARD, proxy="http://first.test:8080")
    scraper.retry_routes = ["http://fallback.test:8080"]
    scraper.transport = httpx.MockTransport(send)
    routes = scraper.shared_routes()
    assert routes.addresses == ["http://first.test:8080", "http://fallback.test:8080"]
    before = routes.current()
    assert before == (0, "http://first.test:8080")
    with pytest.raises(DetailFetchError) as caught:
        scraper.get_details(_job())

    assert scraper.shared_routes().current() == before
    assert seen == [DETAIL]
    assert caught.value.status_code is None
    assert isinstance(caught.value.__cause__, TimeoutError)


def test_unreadable_json_keeps_the_response_status(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL, content=b'{"offer":"\xff"}')

    with pytest.raises(DetailFetchError) as caught:
        RecruiteeScraper(BOARD).get_details(_job())

    assert caught.value.status_code == 200
    assert isinstance(caught.value.__cause__, UnicodeDecodeError)


def test_transport_status_error_keeps_the_response() -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, request=request, text="Slow down").raise_for_status()

    scraper = RecruiteeScraper(BOARD)
    scraper.transport = httpx.MockTransport(answer)
    with pytest.raises(DetailFetchError) as caught:
        scraper.get_details(_job())

    assert caught.value.status_code == 429
    assert caught.value.body == "Slow down"
    assert isinstance(caught.value.__cause__, httpx.HTTPStatusError)


def test_request_construction_errors_do_not_escape(httpx_mock, monkeypatch) -> None:
    def fail():
        raise RuntimeError("invalid board")

    scraper = RecruiteeScraper(BOARD)
    monkeypatch.setattr(scraper, "_resolve_api_url", fail)
    with pytest.raises(DetailFetchError) as caught:
        scraper.get_details(_job())

    assert caught.value.status_code is None
    assert isinstance(caught.value.__cause__, RuntimeError)
    assert httpx_mock.get_requests() == []


def test_unexpected_parser_failure_keeps_the_status(httpx_mock, monkeypatch) -> None:
    def fail(offer):
        raise KeyError("missing field")

    scraper = RecruiteeScraper(BOARD)
    httpx_mock.add_response(url=DETAIL, json={"offer": _offer()})
    monkeypatch.setattr(scraper, "_parse_offer", fail)

    with pytest.raises(DetailFetchError) as caught:
        scraper.get_details(_job())

    assert caught.value.status_code == 200
    assert isinstance(caught.value.__cause__, KeyError)


def test_a_read_timeout_after_headers_keeps_the_status(httpx_mock) -> None:
    class BrokenStream(httpx.SyncByteStream):
        def __iter__(self):
            yield b'{"error":'
            raise httpx.ReadTimeout("timed out")

    httpx_mock.add_response(url=DETAIL, status_code=404, stream=BrokenStream())
    with pytest.raises(DetailFetchError) as caught:
        RecruiteeScraper(BOARD).get_details(_job())

    assert caught.value.status_code == 404
    assert caught.value.url == DETAIL
    assert isinstance(caught.value.__cause__, httpx.ReadTimeout)


@pytest.mark.parametrize(
    "url",
    [
        SITE, API, DETAIL, f"{SITE}/o/", f"{PAGE}/c/new", f"{PAGE}/more", f"{PAGE}%2Fmore",
        "https://other.recruitee.com/o/senior-engineer", "https://careers.example.com/o/engineer",
        f"{SITE}:8443/o/engineer", PAGE.replace("https:", "http:"),
    ],
)
def test_url_outside_the_offer_sends_nothing(httpx_mock, url: str) -> None:
    with pytest.raises(DetailFetchError) as caught:
        RecruiteeScraper(BOARD).get_details(_job(url))

    assert caught.value.status_code is None
    assert httpx_mock.get_requests() == []


@pytest.mark.parametrize(
    "ats_id",
    [None, "", "0", "02855886", "-1", "+1", "1.5", "1２", "slug:2855886", "senior-engineer", "123/456", "..", "12?x"],
)
def test_job_without_an_offer_id_sends_nothing(httpx_mock, ats_id: str | None) -> None:
    with pytest.raises(DetailFetchError) as caught:
        RecruiteeScraper(BOARD).get_details(_job(ats_id=ats_id))

    assert caught.value.status_code is None
    assert httpx_mock.get_requests() == []


def test_get_description_keeps_a_listed_description(httpx_mock) -> None:
    assert RecruiteeScraper(BOARD).get_description(_job(description="Listed.")) == "Listed."
    assert httpx_mock.get_requests() == []


def test_get_description_does_not_fetch_a_missing_description(httpx_mock) -> None:
    scraper = RecruiteeScraper(BOARD)
    listed = scraper._parse_offer(_offer())
    job = Job.model_validate_json(listed.model_dump_json(exclude={"description"}))
    httpx_mock.add_response(url=DETAIL, json={"offer": _offer()}, is_optional=True)

    assert scraper.get_description(job) is None
    assert httpx_mock.get_requests() == []


def test_malformed_redirect_preserves_its_status(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL, status_code=302, headers={"Location": "https://jobs.example.com:bad/"})

    with pytest.raises(DetailFetchError) as caught:
        RecruiteeScraper(BOARD).get_details(_job())

    assert caught.value.status_code == 302
    assert len(httpx_mock.get_requests()) == 1
