"""Eightfold PCSX and SmartApply answers recorded on 17 Dec 2026.
The ATB listing row and live detail are for the same posting.
Its requisition number as a position id, and its actual id on app.eightfold.ai,
both give the same JSON 404 as a removed posting. A wrong domain gives HTML.
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from ats_scrapers.exceptions import DetailFetchError, PostingClosedError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers.eightfold import EightfoldScraper

FIXTURES = Path(__file__).parent / "fixtures" / "eightfold_details"
HOST = "atb.eightfold.ai"
POSITION = "1125899907745731"
PAGE = f"https://{HOST}/careers/job/{POSITION}"
DETAIL = f"https://{HOST}/api/pcsx/position_details?position_id={POSITION}&domain=atb.com&hl=en"
REMOVED = "1125899907745152"


@pytest.fixture(autouse=True)
def _one_order(monkeypatch: pytest.MonkeyPatch) -> None:
    """The listing recorded announces 11 jobs and keeps one."""
    monkeypatch.setattr("ats_scrapers.scrapers.eightfold.MOVED_WHILE_READ", 1_000)


def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _job(url: str = PAGE, ats_id: str | None = "3643", **fields: object) -> Job:
    return Job(
        url=url,
        title="Listed title",
        company="ATB Financial",
        ats_type=ATSType.EIGHTFOLD,
        ats_id=ats_id,
        **fields,
    )


def test_live_posting_returns_a_filled_copy(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL, text=_fixture("live.json"))
    job = _job(location="Toronto", lat=43.65, lon=-79.38, description="Old description")
    before = job.model_dump()

    scraper = EightfoldScraper("atb", company_name="ATB Financial", include_descriptions=False)
    read = scraper.get_details(job)

    assert job.model_dump() == before
    assert read is not job
    assert read.title == "Director, Structuring & Execution"
    assert read.ats_id == job.ats_id
    assert read.global_id == job.global_id
    assert read.url == job.url
    assert read.description == (
        '<p dir="ltr">At ATB, we exist to make it possible for our clients, team members and communities.</p>'
    )
    assert read.location == "Calgary, AB, CA"
    assert read.locations is not None and read.locations[0].label == read.location
    assert (read.lat, read.lon) == (None, None)
    assert read.department == "Capital Markets"
    assert read.workplace_type == "onsite"
    assert read.posted_at == datetime(2026, 12, 16, 21, 21, 10, tzinfo=UTC)
    assert read.fetched_at is not None
    assert str(read.company_website) == "https://atb.com/"
    assert len(httpx_mock.get_requests()) == 1
    assert httpx_mock.get_requests()[0].headers["Accept"] == "application/json"


def test_detail_keeps_the_stored_employer_name(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL, text=_fixture("live.json"))
    job = _job()

    read = EightfoldScraper("atb").get_details(job)

    assert read.company == job.company == "ATB Financial"


def test_detail_honors_an_explicit_company_name_matching_the_default(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL, text=_fixture("live.json"))
    job = _job()

    read = EightfoldScraper("atb", company_name="Atb").get_details(job)

    assert read.company == "Atb"
    assert job.company == "ATB Financial"


def test_custom_host_uses_the_boards_api_and_domain(httpx_mock) -> None:
    scraper = EightfoldScraper(
        "acme",
        base_url="https://jobs.acme.org",
        domain="acme.org",
    )
    page = f"https://jobs.acme.org/careers/job/{POSITION}/?hl=en#description"
    url = f"https://jobs.acme.org/api/pcsx/position_details?position_id={POSITION}&domain=acme.org&hl=en"
    httpx_mock.add_response(url=url, json={"data": {"id": POSITION, "name": "Engineer"}})

    job = _job(url=page, ats_id="R-123", department="Engineering")
    read = scraper.get_details(job)

    assert read.url == job.url
    assert read.ats_id == "R-123"
    assert read.department == "Engineering"


def test_hybrid_posting_clears_a_stale_remote_flag(httpx_mock) -> None:
    position = "1125899907745893"
    job = _job(
        url=PAGE.replace(POSITION, position), ats_id="3658",
        location="Calgary, AB, CA", workplace_type="remote", is_remote=True,
    )
    httpx_mock.add_response(url=DETAIL.replace(POSITION, position), text=_fixture("hybrid.json"))

    read = EightfoldScraper("atb").get_details(job)

    assert read.workplace_type == "hybrid"
    assert read.is_remote is None
    assert job.is_remote is True


def test_onsite_replaces_a_remote_flag_at_the_same_address(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL, text=_fixture("live.json"))
    job = _job(location="Calgary, AB, CA", workplace_type="remote", is_remote=True)

    read = EightfoldScraper("atb").get_details(job)

    assert read.workplace_type == "onsite"
    assert read.is_remote is False


@pytest.mark.parametrize("move", [True, False])
def test_same_city_name_keeps_coordinates_only_for_the_same_place(httpx_mock, move) -> None:
    row = json.loads(_fixture("listed.json"))
    del row["standardizedLocations"]
    row["primaryLocation"] = {"city": "London", "state": "England", "country": "United Kingdom"}
    scraper = EightfoldScraper("atb")
    job = scraper._parse_job(row).model_copy(update={"region": "Europe", "lat": 51.5, "lon": -0.12})
    answer = json.loads(_fixture("live.json"))
    del answer["data"]["standardizedLocations"]
    answer["data"]["primaryLocation"] = (
        {"city": "London", "state": "Ontario", "country": "Canada"} if move else row["primaryLocation"]
    )
    httpx_mock.add_response(url=DETAIL, json=answer)

    read = scraper.get_details(job)

    assert read.location == job.location == "London"
    assert read.country_iso == ("CA" if move else "GB")
    assert read.locations[0].region == ("Ontario" if move else "England")
    assert (read.region, read.lat, read.lon) == ((None, None, None) if move else ("Europe", 51.5, -0.12))


def test_listing_without_links_can_use_its_native_position_id(httpx_mock) -> None:
    scraper = EightfoldScraper("atb")
    job = scraper._parse_job({"id": int(POSITION), "name": "Listed title"})
    assert str(job.url) == PAGE
    httpx_mock.add_response(url=DETAIL, text=_fixture("live.json"))

    read = scraper.get_details(job)

    assert read.ats_id == job.ats_id == POSITION
    assert read.description
    assert len(httpx_mock.get_requests()) == 1


def test_listing_with_only_a_numeric_requisition_sends_nothing(httpx_mock) -> None:
    scraper = EightfoldScraper("atb")
    job = scraper._parse_job({"atsJobId": "3643", "name": "Listed title"})

    with pytest.raises(DetailFetchError) as caught:
        scraper.get_details(job)

    assert caught.value.status_code is None
    assert httpx_mock.get_requests() == []


@pytest.mark.parametrize("stored", [False, True])
def test_synthetic_requisition_url_sends_nothing(httpx_mock, stored) -> None:
    row = json.loads(_fixture("listed.json"))
    scraper = EightfoldScraper("atb")
    listed = scraper._parse_job(row)
    del row["positionUrl"]
    job = scraper._parse_job(row)
    if stored:
        job = Job.model_validate_json(job.model_dump_json())
    assert job.global_id == listed.global_id
    assert str(job.url) == f"https://{HOST}/careers/job/3643"
    httpx_mock.add_response(
        url=DETAIL.replace(POSITION, "3643"), status_code=404,
        text=_fixture("removed_404.json"), is_optional=True,
    )

    with pytest.raises(DetailFetchError) as caught:
        scraper.get_details(job)

    assert caught.value.status_code is None
    assert httpx_mock.get_requests() == []


@pytest.mark.parametrize(
    ("ats_id", "requisition"),
    [(None, None), ("3643#1", None), ("3643?hl=en", None), ("3643/", None), ("ATB-1", "3643#1")],
)
def test_unverified_or_truncated_position_sends_nothing(httpx_mock, ats_id, requisition) -> None:
    job = _job(url=f"https://{HOST}/careers/job/3643", ats_id=ats_id, requisition_id=requisition)
    httpx_mock.add_response(
        url=DETAIL.replace(POSITION, "3643"), status_code=404,
        text=_fixture("removed_404.json"), is_optional=True,
    )

    with pytest.raises(DetailFetchError) as caught:
        EightfoldScraper("atb").get_details(job)

    assert caught.value.status_code is None
    assert httpx_mock.get_requests() == []


def test_conflicting_listing_links_do_not_prove_a_position(httpx_mock) -> None:
    row = json.loads(_fixture("listed.json"))
    del row["id"]
    row["canonicalPositionUrl"] = f"/careers/job/{REMOVED}"
    _listing(httpx_mock, row)
    scraper = EightfoldScraper("atb", include_descriptions=False)
    job, = scraper.fetch()
    assert str(job.url) == f"https://{HOST}/careers/job/{REMOVED}"
    assert job.ats_id == job.requisition_id == "3643"
    httpx_mock.add_response(
        url=DETAIL.replace(POSITION, REMOVED), status_code=404,
        text=_fixture("removed_404.json"), is_optional=True,
    )

    with pytest.raises(DetailFetchError) as caught:
        scraper.get_details(job)

    assert caught.value.status_code is None
    assert len(httpx_mock.get_requests()) == 2


@pytest.mark.parametrize("target", [f"https://{HOST}", "https://app.eightfold.ai"])
def test_redirected_listing_cannot_close_a_position_on_the_original_board(httpx_mock, target) -> None:
    original = "https://app.eightfold.ai"
    domain = "atb.com" if target != original else "other.example"
    search = "/api/pcsx/search?domain=atb.com&query=&location=&start=0&sort_by=timestamp"
    final = target + search.replace("atb.com", domain)
    httpx_mock.add_response(url=original + search, status_code=302, headers={"Location": final})
    httpx_mock.add_response(url=final, json={"data": {"count": 1, "positions": [json.loads(_fixture("listed.json"))]}})
    httpx_mock.add_response(
        url=DETAIL.replace(HOST, "app.eightfold.ai"), status_code=404,
        text=_fixture("removed_404.json"), is_optional=True,
    )
    scraper = EightfoldScraper("atb", base_url=original)

    job, = scraper.fetch()
    assert str(job.url) == f"{original}/careers/job/{POSITION}"
    with pytest.raises(DetailFetchError) as caught:
        scraper.get_details(job)

    assert caught.value.status_code is None
    assert len(httpx_mock.get_requests()) == 2


def test_stale_api_host_never_gets_the_posting(httpx_mock) -> None:
    scraper = EightfoldScraper(
        "atb", base_url="https://app.eightfold.ai", job_url_host=f"https://{HOST}",
    )
    httpx_mock.add_response(
        url=DETAIL.replace(HOST, "app.eightfold.ai"), status_code=404,
        text=_fixture("removed_404.json"), is_optional=True,
    )

    with pytest.raises(DetailFetchError) as caught:
        scraper.get_details(_job())

    assert caught.value.status_code is None
    assert httpx_mock.get_requests() == []


def test_another_tenant_on_the_same_host_sends_nothing(httpx_mock) -> None:
    listed = EightfoldScraper("atb")._parse_job(json.loads(_fixture("listed.json")))

    with pytest.raises(DetailFetchError) as caught:
        EightfoldScraper("atb", domain="other.example").get_details(listed)

    assert caught.value.status_code is None
    assert httpx_mock.get_requests() == []


def test_public_url_cannot_replace_a_different_listing_host(httpx_mock) -> None:
    listing = EightfoldScraper("atb", base_url="https://app.eightfold.ai", job_url_host=f"https://{HOST}")
    job = listing._parse_job(json.loads(_fixture("listed.json")))

    with pytest.raises(DetailFetchError) as caught:
        EightfoldScraper("atb").get_details(job)

    assert caught.value.status_code is None
    assert httpx_mock.get_requests() == []


def test_a_stored_url_without_a_host_sends_nothing(httpx_mock) -> None:
    job = _job().model_copy(update={"url": f"/careers/job/{POSITION}"})

    with pytest.raises(DetailFetchError) as caught:
        EightfoldScraper("atb").get_details(job)

    assert caught.value.status_code is None
    assert httpx_mock.get_requests() == []


def test_listing_without_display_id_keeps_the_position_as_ats_id(httpx_mock) -> None:
    row = json.loads(_fixture("listed.json"))
    del row["displayJobId"]
    scraper = EightfoldScraper("atb")
    listed = scraper._parse_job(row)
    httpx_mock.add_response(url=DETAIL, text=_fixture("live.json"))

    read = scraper.get_details(listed)

    assert read.ats_id == listed.ats_id == POSITION
    assert read.global_id == listed.global_id
    assert read.requisition_id == listed.requisition_id == "3643"
    assert read.description is not None


def test_display_id_does_not_replace_an_upstream_id_the_detail_omits(httpx_mock) -> None:
    row = json.loads(_fixture("listed.json"))
    row["atsJobId"] = "internal-3643"
    scraper = EightfoldScraper("atb")
    answer = json.loads(_fixture("live.json"))
    del answer["data"]["atsJobId"]
    httpx_mock.add_response(url=DETAIL, json=answer)

    read = scraper.get_details(scraper._parse_job(row))

    assert read.ats_id == "3643"
    assert read.requisition_id == "internal-3643"


def test_native_id_proves_the_position_without_a_stored_requisition(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL, text=_fixture("live.json"))

    read = EightfoldScraper("atb").get_details(_job(ats_id=None, raw={"id": int(POSITION)}))

    assert read.ats_id == "3643"
    assert str(read.url) == PAGE


def test_position_not_found_is_closed(httpx_mock) -> None:
    httpx_mock.add_response(
        url=DETAIL.replace(POSITION, REMOVED), status_code=404, text=_fixture("removed_404.json")
    )
    job = _job(url=PAGE.replace(POSITION, REMOVED), ats_id="3595")

    with pytest.raises(PostingClosedError, match="not found"):
        EightfoldScraper("atb").get_details(job)

    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.parametrize("status", [200, 403, 410, 429, 503])
def test_position_not_found_requires_a_404(httpx_mock, status) -> None:
    httpx_mock.add_response(url=DETAIL, status_code=status, text=_fixture("removed_404.json"))

    with pytest.raises(DetailFetchError) as caught:
        EightfoldScraper("atb").get_details(_job())

    assert caught.value.status_code == status


def test_404_with_posting_data_is_ambiguous(httpx_mock) -> None:
    answer = json.loads(_fixture("removed_404.json"))
    answer["data"] = json.loads(_fixture("live.json"))["data"]
    httpx_mock.add_response(url=DETAIL, status_code=404, json=answer)

    with pytest.raises(DetailFetchError) as caught:
        EightfoldScraper("atb").get_details(_job())

    assert caught.value.status_code == 404


@pytest.mark.parametrize("status", [200, 404])
def test_error_body_reporting_maintenance_is_a_failed_read(httpx_mock, status) -> None:
    answer = json.loads(_fixture("removed_404.json" if status == 404 else "live.json"))
    answer["error"]["body"] = "System maintenance"
    httpx_mock.add_response(url=DETAIL, status_code=status, json=answer)

    with pytest.raises(DetailFetchError) as caught:
        EightfoldScraper("atb").get_details(_job())

    assert caught.value.status_code == status
    assert "System maintenance" in caught.value.body


@pytest.mark.parametrize(
    "extra",
    [{"message": "Unavailable"}, {"metadata": {"error": "Unavailable"}}, {"data": {"status": "On hold"}},
     {"challenge": "Verify you are human"}],
)
def test_a_404_with_an_additional_error_is_ambiguous(httpx_mock, extra) -> None:
    answer = json.loads(_fixture("removed_404.json"))
    httpx_mock.add_response(url=DETAIL, status_code=404, json={**answer, **extra})

    with pytest.raises(DetailFetchError) as caught:
        EightfoldScraper("atb").get_details(_job())

    assert caught.value.status_code == 404


def test_a_live_position_under_a_wrong_domain_is_a_failed_read(httpx_mock) -> None:
    url = DETAIL.replace("domain=atb.com", "domain=example.invalid")
    body = _fixture("wrong_domain_404.html")
    httpx_mock.add_response(url=url, status_code=404, text=body)

    with pytest.raises(DetailFetchError) as caught:
        EightfoldScraper("atb", domain="example.invalid").get_details(_job())

    assert caught.value.status_code == 404
    assert caught.value.body == body


@pytest.mark.parametrize(
    "changes",
    [
        {"displayJobId": "123"},
        {"positionUrl": "/careers/job/123"},
        {"positionUrl": "https://["},
        {"postedTs": {"bad": 1}},
        {"postedTs": 10**350},
    ],
)
def test_inconsistent_or_malformed_posting_is_a_failed_read(httpx_mock, changes) -> None:
    answer = json.loads(_fixture("live.json"))
    answer["data"].update(changes)
    httpx_mock.add_response(url=DETAIL, json=answer)

    with pytest.raises(DetailFetchError) as caught:
        EightfoldScraper("atb").get_details(_job())

    assert caught.value.status_code == 200


@pytest.mark.parametrize("title", [None, " ", ["title"]])
def test_posting_without_a_title_is_a_failure(httpx_mock, title) -> None:
    httpx_mock.add_response(url=DETAIL, json={"data": {"id": POSITION, "name": title}})

    with pytest.raises(DetailFetchError) as caught:
        EightfoldScraper("atb").get_details(_job())

    assert caught.value.status_code == 200


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (200, "<html>Just a moment...</html>"),
        (200, "[]"),
        (200, '{"data": null}'),
        (200, '{"data": [{"name": "Engineer"}]}'),
        (200, '{"data": {"id": 123, "name": "Another position"}}'),
        (302, "Moved"),
        (403, "Forbidden"),
        (404, "Page Not Found"),
        (404, "Group ID not found"),
        (404, "Position not found"),
        (404, "<template>Position not found</template>"),
        (404, "<div hidden>Position not found</div>"),
        (404, '{"status":404,"error":{"message":"Page not found"},"data":{}}'),
        (404, '{"status":403,"error":{"message":"Position not found"},"data":{}}'),
        (405, "Blocked"),
        (410, "Gone"),
        (429, "Too Many Requests"),
        (503, "Unavailable"),
    ],
)
def test_failed_read_carries_status_and_body_without_retry(httpx_mock, status, body) -> None:
    headers = {"Location": "/careers"} if status == 302 else {}
    httpx_mock.add_response(url=DETAIL, status_code=status, text=body, headers=headers)
    scraper = EightfoldScraper("atb")
    scraper.retry_routes = [""]

    with pytest.raises(DetailFetchError) as caught:
        scraper.get_details(_job())

    assert caught.value.status_code == status
    assert caught.value.body == body
    assert caught.value.url == DETAIL
    assert len(httpx_mock.get_requests()) == 1


def test_refusal_on_the_configured_proxy_is_not_retried(httpx_mock) -> None:
    proxy = "http://proxy.test:8080/"
    scraper = EightfoldScraper("atb", proxy=proxy)
    scraper.retry_routes = [""]
    httpx_mock.add_response(url=DETAIL, proxy_url=proxy, status_code=429)

    with pytest.raises(DetailFetchError) as caught:
        scraper.get_details(_job())

    assert caught.value.status_code == 429
    assert len(httpx_mock.get_requests()) == 1


def test_transport_failure_has_no_status(httpx_mock) -> None:
    httpx_mock.add_exception(httpx.ReadTimeout("timed out"), url=DETAIL)

    with pytest.raises(DetailFetchError) as caught:
        EightfoldScraper("atb").get_details(_job())

    assert caught.value.status_code is None
    assert caught.value.url == DETAIL
    assert isinstance(caught.value.__cause__, httpx.ReadTimeout)
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.parametrize(
    ("proxy", "cause"),
    [("http://proxy.test:bad", httpx.InvalidURL), ("bad://proxy.test", ValueError)],
)
def test_bad_proxy_is_a_failed_read_without_status(httpx_mock, proxy, cause) -> None:
    with pytest.raises(DetailFetchError) as caught:
        EightfoldScraper("atb", proxy=proxy).get_details(_job())

    assert caught.value.status_code is None
    assert caught.value.url == DETAIL
    assert isinstance(caught.value.__cause__, cause)
    assert httpx_mock.get_requests() == []


def test_missing_socks_dependency_is_a_failed_read(monkeypatch, httpx_mock) -> None:
    monkeypatch.setitem(sys.modules, "socksio", None)
    scraper = EightfoldScraper("atb", proxy="socks5://proxy.test:1080")

    with pytest.raises(DetailFetchError) as caught:
        scraper.get_details(_job())

    assert caught.value.status_code is None
    assert caught.value.url == DETAIL
    assert isinstance(caught.value.__cause__, ImportError)
    assert httpx_mock.get_requests() == []


def test_malformed_redirect_keeps_the_status_without_following(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL, status_code=302, headers={"Location": "https://example.test:bad"})

    with pytest.raises(DetailFetchError) as caught:
        EightfoldScraper("atb").get_details(_job())

    assert caught.value.status_code == 302
    assert caught.value.url == DETAIL
    assert isinstance(caught.value.__cause__, httpx.RemoteProtocolError)
    assert len(httpx_mock.get_requests()) == 1


def test_environment_proxy_carries_the_request(monkeypatch, httpx_mock) -> None:
    proxy = "http://proxy.test:8080/"
    monkeypatch.setenv("ATS_SCRAPERS_PROXY", proxy)
    httpx_mock.add_response(url=DETAIL, proxy_url=proxy, text=_fixture("live.json"))

    assert EightfoldScraper("atb").get_details(_job()).ats_id == "3643"


@pytest.mark.parametrize("kind", ["auto", "httpx", "httpcloak"])
def test_transport_precedes_proxy_and_client_kind(monkeypatch, httpx_mock, kind) -> None:
    calls = []
    monkeypatch.setitem(sys.modules, "httpcloak", None)

    def answer(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200, text=_fixture("live.json"))

    scraper = EightfoldScraper("atb", proxy="http://proxy.test:bad", client_kind=kind)
    scraper.transport = httpx.MockTransport(answer)
    assert scraper.get_details(_job()).ats_id == "3643"
    assert calls == [DETAIL]
    assert httpx_mock.get_requests() == []


def test_pinned_httpcloak_uses_one_request_through_environment_proxy(monkeypatch, httpx_mock) -> None:
    calls = []

    def get(url, **options):
        calls.append((url, options))
        return SimpleNamespace(status_code=200, text=_fixture("live.json"))

    monkeypatch.setitem(sys.modules, "httpcloak", SimpleNamespace(get=get))
    monkeypatch.setenv("ATS_SCRAPERS_PROXY", "http://proxy.test:8080")
    scraper = EightfoldScraper("atb", client_kind="httpcloak", timeout=12)

    assert scraper.get_details(_job()).ats_id == "3643"
    (url, options), = calls
    assert url == DETAIL
    assert options["proxy"] == "http://proxy.test:8080"
    assert options["timeout"] == 12
    assert options["allow_redirects"] is False
    assert options["retry"] == 0
    assert httpx_mock.get_requests() == []


def test_pinned_httpcloak_binds_the_local_address_on_the_session(monkeypatch) -> None:
    calls = []

    class Session:
        def __init__(self, *, local_address, allow_redirects, retry):
            assert (local_address, allow_redirects, retry) == ("2001:db8::1", False, 0)

        def get(self, url, *, headers, timeout):
            calls.append((url, timeout))
            return SimpleNamespace(status_code=200, content=_fixture("live.json").encode())

        def close(self):
            calls.append("closed")

    monkeypatch.setitem(sys.modules, "httpcloak", SimpleNamespace(Session=Session))
    monkeypatch.setenv("ATS_SCRAPERS_PROXY", "local:2001:db8::1")
    scraper = EightfoldScraper("atb", client_kind="httpcloak", timeout=12)

    assert scraper.get_details(_job()).ats_id == "3643"
    assert calls == [(DETAIL, 12), "closed"]


def test_failed_httpcloak_request_has_no_fallback(monkeypatch, httpx_mock) -> None:
    def get(url, **options):
        raise TimeoutError("timed out")

    monkeypatch.setitem(sys.modules, "httpcloak", SimpleNamespace(get=get))
    with pytest.raises(DetailFetchError) as caught:
        EightfoldScraper("atb", client_kind="httpcloak").get_details(_job())

    assert caught.value.status_code is None
    assert isinstance(caught.value.__cause__, TimeoutError)
    assert httpx_mock.get_requests() == []


def test_httpcloak_body_failure_retains_the_response_status(monkeypatch, httpx_mock) -> None:
    class BrokenBody:
        status_code = 404

        @property
        def text(self):
            raise UnicodeDecodeError("utf-8", b"\\xff", 0, 1, "invalid start byte")

    monkeypatch.setitem(sys.modules, "httpcloak", SimpleNamespace(get=lambda *args, **kwargs: BrokenBody()))
    with pytest.raises(DetailFetchError) as caught:
        EightfoldScraper("atb", client_kind="httpcloak").get_details(_job())

    assert caught.value.status_code == 404
    assert isinstance(caught.value.__cause__, UnicodeDecodeError)
    assert httpx_mock.get_requests() == []


@pytest.mark.parametrize(
    ("status", "failure"),
    [(404, httpx.ReadTimeout("body timed out")), (429, httpx.InvalidURL("bad URL"))],
)
def test_body_failure_keeps_the_received_status(httpx_mock, status, failure) -> None:
    class BrokenBody(httpx.SyncByteStream):
        def __iter__(self):
            yield b'{"status":'
            raise failure

    httpx_mock.add_response(url=DETAIL, status_code=status, stream=BrokenBody())

    with pytest.raises(DetailFetchError) as caught:
        EightfoldScraper("atb").get_details(_job())

    assert caught.value.status_code == status
    assert caught.value.url == DETAIL
    assert caught.value.__cause__ is failure
    assert len(httpx_mock.get_requests()) == 1


def test_description_decoding_failure_keeps_the_received_status(httpx_mock) -> None:
    answer = json.loads(_fixture("live.json"))
    answer["data"]["jobDescription"] = "&#" + "9" * 5000 + ";"
    httpx_mock.add_response(url=DETAIL, json=answer)

    with pytest.raises(DetailFetchError) as caught:
        EightfoldScraper("atb").get_details(_job())

    assert caught.value.status_code == 200
    assert caught.value.url == DETAIL
    assert isinstance(caught.value.__cause__, ValueError)


def test_invalid_json_encoding_keeps_the_received_status(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL, status_code=200, content=b'{"data":"\xff"}')

    with pytest.raises(DetailFetchError) as caught:
        EightfoldScraper("atb").get_details(_job())

    assert caught.value.status_code == 200
    assert isinstance(caught.value.__cause__, UnicodeDecodeError)


def test_timestamp_without_an_offset_is_utc(httpx_mock) -> None:
    answer = json.loads(_fixture("live.json"))
    answer["data"]["postedTs"] = "2026-12-16T21:21:10"
    httpx_mock.add_response(url=DETAIL, json=answer)

    read = EightfoldScraper("atb").get_details(_job())

    assert read.posted_at == datetime(2026, 12, 16, 21, 21, 10, tzinfo=UTC)


@pytest.mark.parametrize(
    "url",
    [
        f"https://{HOST}/careers",
        f"https://{HOST}/careers/job/not-a-number",
        f"https://{HOST}/careers/search/123",
        f"https://other.eightfold.ai/careers/job/{POSITION}",
        f"https://{HOST}:444/careers/job/{POSITION}",
        f"https://{HOST}/careers/job/{POSITION}/apply",
    ],
)
def test_job_without_a_position_on_this_board_sends_nothing(httpx_mock, url) -> None:
    with pytest.raises(DetailFetchError) as caught:
        EightfoldScraper("atb").get_details(_job(url=url))

    assert caught.value.status_code is None
    assert httpx_mock.get_requests() == []


def _listing(httpx_mock, row: dict) -> None:
    for start, positions in [(0, [row]), (10, [])]:
        httpx_mock.add_response(
            url=f"https://{HOST}/api/pcsx/search?domain=atb.com&query=&location=&start={start}&sort_by=timestamp",
            json={"data": {"count": 11, "positions": positions}},
        )


@pytest.mark.parametrize("include", [True, False])
def test_split_host_listing_uses_its_api_for_descriptions(httpx_mock, include) -> None:
    api = "https://apply.careers.microsoft.com"
    public = "https://jobs.careers.microsoft.com"
    scraper = EightfoldScraper(
        "microsoft", base_url=api, job_url_host=public, include_descriptions=include,
    )
    for start, positions in [(0, [{"id": 100, "name": "Engineer", "positionUrl": "/careers/job/100"}]), (10, [])]:
        httpx_mock.add_response(
            url=f"{api}/api/pcsx/search?domain=microsoft.com&query=&location=&start={start}&sort_by=timestamp",
            json={"data": {"count": 11, "positions": positions}},
        )
    if include:
        httpx_mock.add_response(
            url=f"{api}/api/pcsx/position_details?position_id=100&domain=microsoft.com&hl=en",
            json={"data": {"id": 100, "jobDescription": "Role", "positionUrl": f"{public}/careers/job/100"}},
        )

    job, = scraper.fetch()

    assert str(job.url) == f"{public}/careers/job/100"
    assert job.description == ("Role" if include else None)
    assert len(httpx_mock.get_requests()) == (3 if include else 2)


def test_verified_split_host_uses_the_host_that_served_the_listing(httpx_mock) -> None:
    public = "https://jobs.atb.com"
    scraper = EightfoldScraper("atb", job_url_host=public, include_descriptions=False)
    _listing(httpx_mock, json.loads(_fixture("listed.json")))
    httpx_mock.add_response(url=DETAIL, text=_fixture("live.json"))

    job, = scraper.fetch()
    read = scraper.get_details(job)

    assert str(read.url) == f"{public}/careers/job/{POSITION}"
    assert read.description is not None
    assert len(httpx_mock.get_requests()) == 3


def test_description_accepts_a_numeric_link_on_a_custom_job_path(httpx_mock) -> None:
    job = _job(url=f"https://{HOST}/job/{POSITION}")
    httpx_mock.add_response(url=DETAIL, text=_fixture("live.json"))

    assert EightfoldScraper("atb").get_description(job) == json.loads(_fixture("live.json"))["data"]["jobDescription"]


def test_stored_position_id_can_still_read_a_redirected_description(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL, status_code=302, headers={"Location": "/position"})
    httpx_mock.add_response(url=f"https://{HOST}/position", json={"data": {"jobDescription": "Role"}})

    assert EightfoldScraper("atb").get_description(_job(ats_id=POSITION)) == "Role"


def test_listing_keeps_a_timestamp_without_an_offset(httpx_mock) -> None:
    row = json.loads(_fixture("listed.json"))
    row["postedTs"] = "2026-12-16T21:21:10"
    _listing(httpx_mock, row)

    job, = EightfoldScraper("atb", include_descriptions=False).fetch()

    assert job.posted_at == datetime(2026, 12, 16, 21, 21, 10)


def test_display_id_is_independent_of_the_upstream_requisition(httpx_mock) -> None:
    row = json.loads(_fixture("listed.json"))
    del row["atsJobId"]
    _listing(httpx_mock, row)
    answer = json.loads(_fixture("live.json"))
    answer["data"]["atsJobId"] = "internal-3643"
    httpx_mock.add_response(url=DETAIL, json=answer, is_reusable=True)
    scraper = EightfoldScraper("atb")

    job, = scraper.fetch()
    read = scraper.get_details(job)

    assert job.description == read.description == answer["data"]["jobDescription"]
    assert job.ats_id == read.ats_id == job.requisition_id == "3643"
    assert read.requisition_id == "internal-3643"


@pytest.mark.parametrize("with_canonical", [False, True])
def test_external_posting_host_with_matching_native_id_sends_nothing(httpx_mock, with_canonical) -> None:
    url = f"https://other.example/careers/job/{POSITION}"
    raw: dict[str, object] = {"id": int(POSITION)}
    if with_canonical:
        raw.update(canonicalPositionUrl=url, base_url=f"https://{HOST}", domain="atb.com")
    job = _job(url=url, raw=raw)
    httpx_mock.add_response(url=DETAIL, status_code=404, text=_fixture("removed_404.json"), is_optional=True)

    with pytest.raises(DetailFetchError) as caught:
        EightfoldScraper("atb").get_details(job)

    assert caught.value.status_code is None
    assert httpx_mock.get_requests() == []


def test_mismatched_native_id_on_the_right_host_sends_nothing(httpx_mock) -> None:
    row = json.loads(_fixture("listed.json"))
    row["id"] = int(REMOVED)
    scraper = EightfoldScraper("atb")
    job = scraper._parse_job(row)
    httpx_mock.add_response(url=DETAIL, status_code=404, text=_fixture("removed_404.json"), is_optional=True)

    with pytest.raises(DetailFetchError) as caught:
        scraper.get_details(job)

    assert caught.value.status_code is None
    assert httpx_mock.get_requests() == []


@pytest.mark.parametrize(
    "changes",
    [
        {"id": int(REMOVED)},
        {"id": None},
        {"atsJobId": "999"},
        {"displayJobId": "999"},
        {"positionUrl": f"/careers/job/{REMOVED}"},
        {"canonicalPositionUrl": f"https://other.example/careers/job/{POSITION}"},
    ],
)
def test_detail_rejects_another_posting(httpx_mock, changes) -> None:
    scraper = EightfoldScraper("atb")
    job = scraper._parse_job(json.loads(_fixture("listed.json")))
    answer = json.loads(_fixture("live.json"))
    answer["data"].update(changes)
    httpx_mock.add_response(url=DETAIL, json=answer)

    with pytest.raises(DetailFetchError) as caught:
        scraper.get_details(job)

    assert caught.value.status_code == 200


@pytest.fixture(params=[
    pytest.param(("frontier", "ftr", "ftr.eightfold.ai"), id="frontier"),
    pytest.param(("millennium", "mlp", "career.mlp.com"), id="millennium"),
    pytest.param(("hsbc", "hsbc", "hsbc.eightfold.ai"), id="hsbc"),
])
def smartapply_listing(httpx_mock, request):
    name, slug, host = request.param
    fixture = json.loads(_fixture(f"{name}.json"))
    row, = fixture["listing"]["positions"]
    domain = f"{slug}.com"
    query = f"domain={domain}&query=&location=&start=0&sort_by=timestamp"
    api = f"https://{host}/api"
    httpx_mock.add_response(
        url=f"{api}/pcsx/search?{query}", status_code=403,
        json={"message": "PCSX is not enabled for this user."},
    )
    httpx_mock.add_response(url=f"{api}/apply/v2/jobs?{query}", json=fixture["listing"])
    scraper = EightfoldScraper(slug, base_url=f"https://{host}", domain=domain)

    job, = scraper.fetch()
    assert str(job.url) == row["canonicalPositionUrl"]
    assert job.description is None
    assert len(httpx_mock.get_requests()) == 2
    url = f"{api}/pcsx/position_details?position_id={row['id']}&domain={domain}&hl=en"
    return scraper, job, url, fixture["detail"]


def test_smartapply_description_uses_the_board_api_for_a_canonical_link(httpx_mock, smartapply_listing) -> None:
    scraper, job, url, detail = smartapply_listing
    httpx_mock.add_response(url=url, json=detail)

    assert scraper.get_description(job) == detail["data"]["jobDescription"]
    assert len(httpx_mock.get_requests()) == 3


@pytest.mark.parametrize("echo_canonical", [False, True])
def test_smartapply_detail_uses_the_listing_api_for_its_canonical_link(
    httpx_mock, smartapply_listing, echo_canonical,
) -> None:
    scraper, job, url, detail = smartapply_listing
    if echo_canonical:
        detail["data"]["canonicalPositionUrl"] = str(job.url)
    httpx_mock.add_response(url=url, json=detail)

    read = scraper.get_details(job)

    assert read.url == job.url
    assert read.ats_id == job.ats_id
    assert read.description == detail["data"]["jobDescription"]
    assert len(httpx_mock.get_requests()) == 3


def test_smartapply_listing_cannot_verify_a_replaced_host(httpx_mock, smartapply_listing) -> None:
    scraper, job, _, detail = smartapply_listing
    changed = job.model_copy(update={"url": f"https://other.example/careers/job/{detail['data']['id']}"})

    with pytest.raises(DetailFetchError) as caught:
        scraper.get_details(changed)

    assert caught.value.status_code is None
    assert len(httpx_mock.get_requests()) == 2


@pytest.mark.parametrize("stored", [True, False])
def test_fresh_scraper_cannot_verify_a_smartapply_host(httpx_mock, smartapply_listing, stored) -> None:
    scraper, job, url, _ = smartapply_listing
    if stored:
        job = Job.model_validate_json(job.model_dump_json())
    fresh = EightfoldScraper(scraper.company_slug, base_url=scraper.base_url, domain=scraper.domain)
    httpx_mock.add_response(url=url, status_code=404, text=_fixture("removed_404.json"), is_optional=True)

    with pytest.raises(DetailFetchError) as caught:
        fresh.get_details(job)

    assert caught.value.status_code is None
    assert len(httpx_mock.get_requests()) == 2


@pytest.mark.parametrize("native_id", [None, int(REMOVED)])
def test_canonical_host_needs_the_matching_native_position_id(httpx_mock, native_id) -> None:
    row = json.loads(_fixture("listed.json"))
    row.update(id=native_id, canonicalPositionUrl=f"https://jobs.atb.com/careers/job/{POSITION}")
    _listing(httpx_mock, row)
    scraper = EightfoldScraper("atb", include_descriptions=False)
    job, = scraper.fetch()

    with pytest.raises(DetailFetchError) as caught:
        scraper.get_details(job)

    assert caught.value.status_code is None
    assert len(httpx_mock.get_requests()) == 2


@pytest.mark.parametrize("with_fields", [True, False])
def test_fetch_only_exposes_the_original_raw_fields(httpx_mock, with_fields) -> None:
    row = json.loads(_fixture("listed.json"))
    if not with_fields:
        del row["workLocationOption"]
    _listing(httpx_mock, row)

    job, = EightfoldScraper("atb", include_descriptions=False).fetch()

    expected = {"workLocationOption": "onsite"} if with_fields else None
    assert job.raw == expected
    assert job.model_dump()["raw"] == expected


def test_listing_does_not_enrich_a_link_with_a_query(httpx_mock) -> None:
    row = json.loads(_fixture("listed.json"))
    row["positionUrl"] += "?hl=en"
    _listing(httpx_mock, row)
    httpx_mock.add_response(url=DETAIL, text=_fixture("live.json"), is_optional=True)

    job, = EightfoldScraper("atb").fetch()

    assert job.description is None
    assert len(httpx_mock.get_requests()) == 2


def test_get_description_keeps_a_listed_description(httpx_mock) -> None:
    assert EightfoldScraper("atb").get_description(_job(description="Listed.")) == "Listed."
    assert httpx_mock.get_requests() == []


def test_get_description_skips_a_locale_query_without_a_request(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL, text=_fixture("live.json"), is_optional=True)

    assert EightfoldScraper("atb").get_description(_job(url=PAGE + "?hl=en")) is None
    assert httpx_mock.get_requests() == []


def test_get_details_accepts_a_locale_query(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL, text=_fixture("live.json"))

    read = EightfoldScraper("atb").get_details(_job(url=PAGE + "?hl=en"))

    assert read.description == json.loads(_fixture("live.json"))["data"]["jobDescription"]
    assert len(httpx_mock.get_requests()) == 1


def test_get_description_returns_none_for_a_removed_posting(httpx_mock) -> None:
    httpx_mock.add_response(url=DETAIL, status_code=404, text=_fixture("removed_404.json"))

    assert EightfoldScraper("atb").get_description(_job()) is None
