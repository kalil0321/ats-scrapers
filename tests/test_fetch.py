"""Tests for the shared HTTP fetch layer (`ats_scrapers.fetch`)."""

from __future__ import annotations

import asyncio
import socket
import ssl
import sys
import threading
import types
from typing import Any

import httpx
import pytest
from pytest_httpx import IteratorStream

from ats_scrapers.exceptions import CompanyNotFoundError, ScraperError
from ats_scrapers.fetch import (
    Fetcher,
    FetchResponse,
    RetryExhaustedError,
    certificate_error,
    client_options,
    proxy_url_from_env,
)

URL = "https://api.example.com/jobs"


def _fetcher(**kwargs: Any) -> Fetcher:
    kwargs.setdefault("label", "Example board acme")
    return Fetcher(**kwargs)


# --- status mapping ---------------------------------------------------------


async def test_get_json_returns_payload(httpx_mock) -> None:
    httpx_mock.add_response(url=URL, json={"jobs": [1, 2]})
    async with _fetcher() as fetch:
        assert await fetch.get_json(URL) == {"jobs": [1, 2]}


async def test_get_text_returns_body(httpx_mock) -> None:
    httpx_mock.add_response(url=URL, text="<html>hi</html>")
    async with _fetcher() as fetch:
        assert await fetch.get_text(URL) == "<html>hi</html>"


async def test_post_json_sends_body(httpx_mock) -> None:
    httpx_mock.add_response(url=URL, json={"ok": True}, method="POST")
    async with _fetcher() as fetch:
        assert await fetch.post_json(URL, json={"limit": 20}) == {"ok": True}
    request = httpx_mock.get_requests()[0]
    assert b'"limit": 20' in request.read() or b'"limit":20' in request.read()


async def test_404_maps_to_company_not_found(httpx_mock) -> None:
    httpx_mock.add_response(url=URL, status_code=404)
    async with _fetcher() as fetch:
        with pytest.raises(CompanyNotFoundError, match="Example board acme"):
            await fetch.get_json(URL)


async def test_unexpected_4xx_raises_scraper_error(httpx_mock) -> None:
    httpx_mock.add_response(url=URL, status_code=418)
    async with _fetcher() as fetch:
        with pytest.raises(ScraperError, match="418"):
            await fetch.get_json(URL)


async def test_handled_statuses_are_returned_unmapped(httpx_mock) -> None:
    httpx_mock.add_response(url=URL, status_code=410, text="gone")
    async with _fetcher() as fetch:
        response = await fetch.request("GET", URL, handled={410})
        assert response.status_code == 410
        assert response.text == "gone"


# --- retries ----------------------------------------------------------------


async def test_5xx_retries_then_succeeds(httpx_mock) -> None:
    httpx_mock.add_response(url=URL, status_code=502)
    httpx_mock.add_response(url=URL, json={"ok": True})
    async with _fetcher() as fetch:
        assert await fetch.get_json(URL) == {"ok": True}
    assert len(httpx_mock.get_requests()) == 2


async def test_5xx_exhausts_retries(httpx_mock) -> None:
    for _ in range(3):
        httpx_mock.add_response(url=URL, status_code=503)
    async with _fetcher() as fetch:
        with pytest.raises(ScraperError, match="503"):
            await fetch.get_json(URL)
    assert len(httpx_mock.get_requests()) == 3


async def test_429_respects_numeric_retry_after(httpx_mock, monkeypatch) -> None:
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    httpx_mock.add_response(url=URL, status_code=429, headers={"Retry-After": "7"})
    httpx_mock.add_response(url=URL, json={})
    async with _fetcher() as fetch:
        await fetch.get_json(URL)
    assert sleeps == [7.0]


async def test_a_retry_after_past_the_cap_fails_at_once(httpx_mock, monkeypatch) -> None:
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    httpx_mock.add_response(url=URL, status_code=503, headers={"Retry-After": "1800"})
    async with _fetcher() as fetch:
        with pytest.raises(RetryExhaustedError, match="returned 503 and asked to retry after 1,800s"):
            await fetch.get_json(URL)
    assert sleeps == []
    assert len(httpx_mock.get_requests()) == 1


# --- routes -------------------------------------------------------------------


def _recorded_sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    return sleeps


async def test_a_refused_request_goes_through_the_next_route_after_the_backoff_not_its_retry_after(
    httpx_mock, monkeypatch,
) -> None:
    sleeps = _recorded_sleeps(monkeypatch)
    fetch = _fetcher(proxy="http://a.test:1", routes=["http://b.test:1", ""], retry_base_delay=1.5, max_retry_delay=30.0)
    sent: list[str | None] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(fetch.proxy)
        if len(sent) == 1:
            return httpx.Response(429, headers={"Retry-After": "1800"})
        return httpx.Response(200, json={"ok": True})

    httpx_mock.add_callback(answer, url=URL, is_reusable=True)
    async with fetch:
        assert await fetch.get_json(URL) == {"ok": True}
        assert await fetch.get_json(URL) == {"ok": True}

    # The next request stays on the route that answered.
    assert sent == ["http://a.test:1", "http://b.test:1", "http://b.test:1"]
    assert sleeps == [1.5]


async def test_a_request_cut_at_the_network_moves_to_the_next_route(httpx_mock, monkeypatch) -> None:
    sleeps = _recorded_sleeps(monkeypatch)
    fetch = _fetcher(proxy="http://a.test:1", routes=["http://b.test:1"])
    sent: list[str | None] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(fetch.proxy)
        if len(sent) == 1:
            raise httpx.ReadTimeout("", request=request)
        return httpx.Response(200, text="ok")

    httpx_mock.add_callback(answer, url=URL, is_reusable=True)
    async with fetch:
        assert await fetch.get_text(URL) == "ok"

    assert sent == ["http://a.test:1", "http://b.test:1"]
    assert sleeps == []


async def test_routes_are_taken_in_turn_until_the_attempts_run_out(httpx_mock, monkeypatch) -> None:
    sleeps = _recorded_sleeps(monkeypatch)
    fetch = _fetcher(proxy="", routes=["http://b.test:1"], retries=3, retry_base_delay=1.5, max_retry_delay=30.0)
    sent: list[str | None] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(fetch.proxy)
        return httpx.Response(503)

    httpx_mock.add_callback(answer, url=URL, is_reusable=True)
    async with fetch:
        with pytest.raises(RetryExhaustedError, match="returned 503 after 3 attempts"):
            await fetch.get_json(URL)

    assert sent == ["", "http://b.test:1", ""]
    assert sleeps == [1.5, 3.0]


async def test_a_pacer_spaces_every_try_through_every_route(httpx_mock, monkeypatch) -> None:
    from ats_scrapers.fetch import HostPacer

    now = _fake_clock(monkeypatch)
    fetch = _fetcher(proxy="http://a.test:1", routes=["http://b.test:1"], pacer=HostPacer(0.2))
    sent: list[tuple[str | None, float]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append((fetch.proxy, now[0]))
        return httpx.Response(429 if len(sent) == 1 else 200, json={"ok": True})

    httpx_mock.add_callback(answer, url=URL, is_reusable=True)
    async with fetch:
        assert await fetch.get_json(URL) == {"ok": True}
        assert await fetch.get_json(URL) == {"ok": True}

    assert sent == [("http://a.test:1", 100.0), ("http://b.test:1", 105.0), ("http://b.test:1", 110.0)]


async def test_the_session_cookies_go_along_to_the_next_route(httpx_mock) -> None:
    session = "https://api.example.com/session"
    httpx_mock.add_response(url=session, headers={"Set-Cookie": "sid=1; Path=/"})
    httpx_mock.add_response(url=URL, status_code=503)
    httpx_mock.add_response(url=URL, text="ok")

    async with _fetcher(proxy="http://a.test:1", routes=["http://b.test:1"]) as fetch:
        await fetch.get_text(session)
        assert await fetch.get_text(URL) == "ok"
        assert fetch.proxy == "http://b.test:1"

    assert httpx_mock.get_requests()[-1].headers["cookie"] == "sid=1"


def test_routes_leave_out_the_own_address_and_a_transport() -> None:
    routes = ["", "http://b.test:1", "http://b.test:1"]
    assert _fetcher(proxy="", routes=routes)._routes.addresses == ["", "http://b.test:1"]
    transport = httpx.MockTransport(lambda request: httpx.Response(200))
    assert _fetcher(proxy="", routes=routes, transport=transport)._routes.addresses == [""]


async def test_requests_refused_together_move_on_once(httpx_mock, monkeypatch) -> None:
    sleeps = _recorded_sleeps(monkeypatch)
    fetch = _fetcher(
        proxy="http://a.test:1", routes=["http://b.test:1", "http://c.test:1"], retry_base_delay=1.5, max_retry_delay=30.0,
    )
    sent: list[str | None] = []
    both_sent = asyncio.Event()

    async def answer(request: httpx.Request) -> httpx.Response:
        sent.append(fetch.proxy)
        if fetch.proxy == "http://a.test:1":
            if sent.count("http://a.test:1") == 2:
                both_sent.set()
            await both_sent.wait()
            return httpx.Response(429)
        return httpx.Response(200, text="ok")

    httpx_mock.add_callback(answer, url=URL, is_reusable=True)
    async with fetch:
        assert await asyncio.gather(fetch.get_text(URL), fetch.get_text(URL)) == ["ok", "ok"]

    assert sent == ["http://a.test:1", "http://a.test:1", "http://b.test:1", "http://b.test:1"]
    assert sleeps == [1.5, 1.5]


async def test_a_scraper_s_fetchers_follow_one_another_s_move(httpx_mock, monkeypatch) -> None:
    from ats_scrapers.scrapers.darwinbox import DarwinboxScraper

    _recorded_sleeps(monkeypatch)
    scraper = DarwinboxScraper("acme", proxy="http://a.test:1")
    scraper.retry_routes = ["http://b.test:1"]
    httpx_mock.add_response(url=URL, status_code=503)
    httpx_mock.add_response(url=URL, text="ok", is_reusable=True)

    async with (
        scraper.make_fetcher(engine="httpx") as listing,
        scraper.make_fetcher(engine="httpx") as details,
    ):
        await listing.get_text(URL)
        assert details.proxy == "http://b.test:1"
        assert await details.get_text(URL) == "ok"

    assert len(httpx_mock.get_requests()) == 3


def test_a_direct_route_stays_beside_the_environment_s_proxy() -> None:
    from ats_scrapers.fetch import Routes

    assert Routes("x", None, ["", "http://b.test:1"]).addresses == [None, "", "http://b.test:1"]
    assert Routes("x", "", ["", "http://b.test:1"]).addresses == ["", "http://b.test:1"]


async def test_a_local_route_binds_the_full_ipv6_address_and_uses_direct_tls(monkeypatch) -> None:
    from ats_scrapers.fetch import _ssl_context

    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.test:8080")
    monkeypatch.setenv("SSL_CERT_FILE", "/nonexistent/ca-bundle.crt")
    address = "local:2001:db8:1:2::1"
    async with _fetcher(proxy="", routes=[address, "local:2001:db8:1:2::2"]) as fetch:
        direct = fetch._httpx_client()
        assert fetch.rotate(URL, "refused")
        assert fetch.proxy == address
        assert not fetch._uses_proxy()
        client = fetch._httpx_client()
        assert client is not direct and not client.trust_env
        transport = client._transport_for_url(httpx.URL(URL))
        assert isinstance(transport, httpx.AsyncHTTPTransport)
        assert transport._pool._local_address == "2001:db8:1:2::1"
        assert transport._pool._ssl_context is _ssl_context(False)
        assert fetch.rotate(URL, "refused")
        assert fetch._httpx_client() is not client


@pytest.mark.parametrize("sync", [False, True])
async def test_client_options_bind_the_source_and_keep_connection_limits(sync: bool) -> None:
    options = client_options(
        "local:192.0.2.10", sync=sync, limits=httpx.Limits(max_connections=7),
    )
    assert options["proxy"] is None and not options["trust_env"]
    transport = options["transport"]
    assert isinstance(transport, httpx.HTTPTransport if sync else httpx.AsyncHTTPTransport)
    assert transport._pool._local_address == "192.0.2.10"
    assert transport._pool._max_connections == 7
    if sync:
        transport.close()
    else:
        await transport.aclose()


async def test_a_local_route_sends_from_loopback(monkeypatch) -> None:
    async def echo_address(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readuntil(b"\r\n\r\n")
        peer = writer.get_extra_info("peername")[0]
        writer.write(b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n" + peer.encode())
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    monkeypatch.setenv("ATS_SCRAPERS_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")
    server = await asyncio.start_server(echo_address, "127.0.0.1", 0)
    async with server, _fetcher(proxy="local:127.0.0.1", retries=1) as fetch:
        port = server.sockets[0].getsockname()[1]
        assert await fetch.get_text(f"http://127.0.0.1:{port}/") == "127.0.0.1"


async def test_a_cookie_deleted_on_one_route_stays_deleted_on_the_next(httpx_mock) -> None:
    session = "https://api.example.com/session"
    httpx_mock.add_response(url=session, headers={"Set-Cookie": "sid=1; Path=/"})
    httpx_mock.add_response(url=URL, status_code=503)
    httpx_mock.add_response(url=URL, text="ok")
    httpx_mock.add_response(url=URL, status_code=503)
    httpx_mock.add_response(url=URL, text="ok")

    async with _fetcher(proxy="http://a.test:1", routes=["http://b.test:1"]) as fetch:
        await fetch.get_text(session)
        await fetch.get_text(URL)
        fetch.cookies.clear()
        await fetch.get_text(URL)
        assert fetch.proxy == "http://a.test:1"

    assert "cookie" not in httpx_mock.get_requests()[-1].headers


async def test_every_route_keeps_the_fetcher_s_cookie_policy(httpx_mock) -> None:
    from http.cookiejar import DefaultCookiePolicy

    httpx_mock.add_response(url=URL, status_code=503)
    httpx_mock.add_response(url=URL, text="ok", headers={"Set-Cookie": "sid=1; Path=/"})
    httpx_mock.add_response(url=URL, text="ok")

    async with _fetcher(proxy="http://a.test:1", routes=["http://b.test:1"]) as fetch:
        fetch.cookies.jar.set_policy(DefaultCookiePolicy(allowed_domains=[]))
        await fetch.get_text(URL)
        await fetch.get_text(URL)
        assert fetch.proxy == "http://b.test:1"

    assert "cookie" not in httpx_mock.get_requests()[-1].headers


async def test_a_cookie_set_on_the_route_left_reaches_the_next(httpx_mock) -> None:
    session = "https://api.example.com/session"
    httpx_mock.add_response(url=URL, status_code=503)
    httpx_mock.add_response(url=session, headers={"Set-Cookie": "sid=1; Path=/"})
    httpx_mock.add_response(url=URL, text="ok", is_reusable=True)

    async with _fetcher(proxy="http://a.test:1", routes=["http://b.test:1"]) as fetch:
        # A response that came back through the first route after the move.
        left = fetch._httpx_client("http://a.test:1")
        await fetch.get_text(URL)
        await left.get(session)
        await fetch.get_text(URL)

    assert httpx_mock.get_requests()[-1].headers["cookie"] == "sid=1"


async def test_a_failed_lookup_is_judged_by_the_address_it_went_through(monkeypatch) -> None:
    fetch = _fetcher(missing_host_not_found=True, proxy="http://proxy.invalid:8080", routes=[""])
    tried: list[str | None] = []

    async def perform(method, url, *, params, headers, json, into=None, proxy=None):
        tried.append(proxy)
        if len(tried) == 1:
            # Another request moved on to the direct route meanwhile.
            fetch.rotate(url, "failed")
            raise _connect_error(socket.gaierror(socket.EAI_NONAME, "unknown"))
        return FetchResponse(200, "ok", {})

    monkeypatch.setattr(fetch, "_perform", perform)

    assert await fetch.get_text(URL) == "ok"
    assert tried == ["http://proxy.invalid:8080", ""]


async def test_a_cloak_request_goes_through_the_address_it_is_blamed_on(monkeypatch) -> None:
    _recorded_sleeps(monkeypatch)
    fetch = _fetcher(
        engine="cloak", proxy="http://a.test:1", routes=["http://b.test:1", "http://c.test:1"],
    )
    sent: list[str | None] = []

    def send(method, url, params, headers, json, keep_body=False, proxy=None):
        sent.append(proxy)
        if len(sent) == 1:
            # Another request moves the routes on while this one is sent.
            fetch.rotate(url, "returned 429")
            return FetchResponse(429, "", {}), None
        return FetchResponse(200, "ok", {}), None

    monkeypatch.setattr(fetch, "_cloak_request_sync", send)

    assert await fetch.get_text(URL) == "ok"
    assert sent == ["http://a.test:1", "http://b.test:1"]


def test_setting_the_proxy_pins_the_fetcher_to_it(monkeypatch) -> None:
    monkeypatch.setenv("ATS_SCRAPERS_PROXY", "http://env.test:1")
    fetch = _fetcher(routes=["http://b.test:1"])
    assert fetch.proxy == "http://env.test:1"

    fetch.proxy = None

    assert fetch.proxy is None
    assert fetch._routes.addresses == [None]


async def test_closing_the_fetcher_closes_the_client_of_every_route(httpx_mock) -> None:
    httpx_mock.add_response(url=URL, status_code=503)
    httpx_mock.add_response(url=URL, text="ok")
    fetch = _fetcher(proxy="http://a.test:1", routes=["http://b.test:1"])
    await fetch.get_text(URL)
    clients = list(fetch._clients.values())

    await fetch.aclose()

    assert len(clients) == 2
    assert all(client.is_closed for client in clients)


def test_a_scraper_s_fetchers_take_its_retry_routes() -> None:
    from ats_scrapers.scrapers.darwinbox import DarwinboxScraper

    scraper = DarwinboxScraper("acme", proxy="http://a.test:1")
    scraper.retry_routes = ["http://b.test:1"]

    assert scraper.make_fetcher()._routes.addresses == ["http://a.test:1", "http://b.test:1"]


async def test_a_retry_after_at_the_cap_is_waited_for(httpx_mock, monkeypatch) -> None:
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    httpx_mock.add_response(url=URL, status_code=429, headers={"Retry-After": "60"})
    httpx_mock.add_response(url=URL, json={})
    async with _fetcher() as fetch:
        await fetch.get_json(URL)
    assert sleeps == [60.0]


def test_retry_after_wait_takes_the_wait_asked_up_to_the_cap() -> None:
    from ats_scrapers.fetch import retry_after_wait

    assert retry_after_wait({}, 2.5, "x") == 2.5
    assert retry_after_wait({"Retry-After": "soon"}, 2.5, "x") == 2.5
    assert retry_after_wait({"retry-after": "60"}, 2.5, "x") == 60.0
    with pytest.raises(RetryExhaustedError, match=r"^Site returned 503 and asked to retry after 61s$"):
        retry_after_wait({"Retry-After": "61"}, 2.5, "Site returned 503")


def _closed(response: FetchResponse) -> str | None:
    return "is closed" if "closed" in response.text else None


async def test_gone_response_is_not_found_without_retries(httpx_mock) -> None:
    httpx_mock.add_response(url=URL, status_code=503, text="board closed")
    async with _fetcher() as fetch:
        with pytest.raises(CompanyNotFoundError, match="Example board acme: is closed"):
            await fetch.get_json(URL, gone=_closed)
    assert len(httpx_mock.get_requests()) == 1


async def test_other_response_keeps_retry_after_and_attempts_with_gone(
    httpx_mock, monkeypatch
) -> None:
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    httpx_mock.add_response(url=URL, status_code=503, headers={"Retry-After": "7"})
    httpx_mock.add_response(url=URL, status_code=503, headers={"Retry-After": "9"})
    httpx_mock.add_response(url=URL, status_code=503)
    async with _fetcher() as fetch:
        with pytest.raises(RetryExhaustedError, match="503 after 3 attempts"):
            await fetch.get_json(URL, gone=_closed)
    assert sleeps == [7.0, 9.0]
    assert len(httpx_mock.get_requests()) == 3


async def test_gone_is_not_asked_about_a_success(httpx_mock) -> None:
    httpx_mock.add_response(url=URL, json={"text": "closed"})
    async with _fetcher() as fetch:
        assert await fetch.get_json(URL, gone=_closed) == {"text": "closed"}


async def test_retry_after_non_string_falls_back_without_crashing(monkeypatch) -> None:
    responses = iter(
        [
            FetchResponse(429, "", {"Retry-After": ["1"]}),  # type: ignore[dict-item]
            FetchResponse(200, "{}", {}),
        ]
    )
    sleeps: list[float] = []

    async def fake_perform(*args: Any, **kwargs: Any) -> FetchResponse:
        return next(responses)

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    async with _fetcher(retry_base_delay=1.5, max_retry_delay=30.0) as fetch:
        monkeypatch.setattr(fetch, "_perform", fake_perform)
        monkeypatch.setattr(asyncio, "sleep", fake_sleep)
        assert await fetch.get_json(URL) == {}
    assert sleeps == [1.5]


async def test_network_errors_retry(httpx_mock) -> None:
    import httpx

    httpx_mock.add_exception(httpx.ConnectError("boom"))
    httpx_mock.add_response(url=URL, json={"ok": 1})
    async with _fetcher() as fetch:
        assert await fetch.get_json(URL) == {"ok": 1}


async def test_exhausted_network_error_names_its_type(httpx_mock) -> None:
    import httpx

    httpx_mock.add_exception(httpx.ConnectTimeout(""), is_reusable=True)
    async with _fetcher() as fetch:
        with pytest.raises(RetryExhaustedError, match=r"failed after 3 attempts: ConnectTimeout$"):
            await fetch.get_json(URL)


async def test_connect_timeout_is_shorter_than_the_read_timeout() -> None:
    async with _fetcher(timeout=120.0, connect_timeout=15.0) as fetch:
        timeout = fetch._httpx_client().timeout
    assert (timeout.connect, timeout.read, timeout.write, timeout.pool) == (15.0, 120.0, 120.0, 120.0)


def _connect_error(cause: BaseException) -> Exception:
    import httpx

    try:
        raise httpx.ConnectError("connect failed") from cause
    except httpx.ConnectError as exc:
        return exc


def _certificate_error(verify_code: int) -> ssl.SSLCertVerificationError:
    error = ssl.SSLCertVerificationError(1, "certificate verify failed")
    error.verify_code = verify_code
    return error


@pytest.mark.parametrize(
    ("cause", "reason", "attempts"),
    [
        (
            socket.gaierror(socket.EAI_NONAME, "Name or service not known"),
            "does not resolve",
            1,
        ),
        (
            socket.gaierror(socket.EAI_NODATA, "No address associated with hostname"),
            "does not resolve",
            1,
        ),
        (_certificate_error(62), "certificate for another name", 3),
    ],
)
async def test_missing_host_is_not_found_when_enabled(
    httpx_mock, monkeypatch, cause: BaseException, reason: str, attempts: int
) -> None:
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    httpx_mock.add_exception(_connect_error(cause), is_reusable=True)
    async with _fetcher(missing_host_not_found=True) as fetch:
        with pytest.raises(CompanyNotFoundError, match=reason):
            await fetch.get_text(URL)
    assert len(httpx_mock.get_requests()) == attempts


async def test_lookup_that_fails_for_a_moment_is_retried(httpx_mock, monkeypatch) -> None:
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    httpx_mock.add_exception(
        _connect_error(socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution"))
    )
    httpx_mock.add_response(url=URL, text="ok")
    async with _fetcher(missing_host_not_found=True) as fetch:
        assert await fetch.get_text(URL) == "ok"


async def test_missing_host_is_retried_by_default(httpx_mock) -> None:
    error = _connect_error(socket.gaierror(socket.EAI_NONAME, "unknown"))
    httpx_mock.add_exception(error, is_reusable=True)
    async with _fetcher() as fetch:
        with pytest.raises(RetryExhaustedError):
            await fetch.get_text(URL)


async def test_failed_lookup_behind_a_proxy_is_not_a_missing_host(httpx_mock) -> None:
    error = _connect_error(socket.gaierror(socket.EAI_NONAME, "unknown"))
    httpx_mock.add_exception(error, is_reusable=True)
    async with _fetcher(missing_host_not_found=True, proxy="http://proxy.invalid:8080") as fetch:
        with pytest.raises(RetryExhaustedError):
            await fetch.get_text(URL)


async def test_failed_lookup_behind_an_environment_proxy_is_not_a_missing_host(
    httpx_mock, monkeypatch,
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:8080")
    error = _connect_error(socket.gaierror(socket.EAI_NONAME, "unknown"))
    httpx_mock.add_exception(error, is_reusable=True)
    async with _fetcher(missing_host_not_found=True) as fetch:
        with pytest.raises(RetryExhaustedError):
            await fetch.get_text(URL)


async def test_expired_certificate_is_not_a_missing_host(httpx_mock) -> None:
    error = _connect_error(_certificate_error(10))
    for _ in range(3):
        httpx_mock.add_exception(error)
    async with _fetcher(missing_host_not_found=True) as fetch:
        with pytest.raises(RetryExhaustedError) as excinfo:
            await fetch.get_text(URL)
    assert certificate_error(excinfo.value).verify_code == 10


def test_certificate_error_is_none_for_other_failures() -> None:
    error = _connect_error(socket.gaierror(socket.EAI_NONAME, "unknown"))
    assert certificate_error(error) is None


_AKAMAI_DNS_FAILURE = (
    "<HTML><HEAD><TITLE>Service Unavailable</TITLE></HEAD><BODY>"
    "<H1>Service Unavailable - DNS failure</H1>"
    "The server is temporarily unable to service your request.</BODY></HTML>"
)


async def test_cdn_without_origin_is_not_found_when_enabled(httpx_mock) -> None:
    httpx_mock.add_response(url=URL, status_code=503, text=_AKAMAI_DNS_FAILURE, is_reusable=True)
    async with _fetcher(missing_host_not_found=True) as fetch:
        with pytest.raises(CompanyNotFoundError, match="no origin left behind its CDN"):
            await fetch.get_text(URL)
    assert len(httpx_mock.get_requests()) == 3


async def test_cdn_without_origin_is_retried_by_default(httpx_mock) -> None:
    httpx_mock.add_response(url=URL, status_code=503, text=_AKAMAI_DNS_FAILURE, is_reusable=True)
    async with _fetcher() as fetch:
        with pytest.raises(RetryExhaustedError):
            await fetch.get_text(URL)


async def test_cdn_origin_that_comes_back_is_fetched(httpx_mock) -> None:
    httpx_mock.add_response(url=URL, status_code=503, text=_AKAMAI_DNS_FAILURE)
    httpx_mock.add_response(url=URL, text="ok")
    async with _fetcher(missing_host_not_found=True) as fetch:
        assert await fetch.get_text(URL) == "ok"


async def test_other_503_is_not_a_missing_host(httpx_mock) -> None:
    httpx_mock.add_response(url=URL, status_code=503, text="Service Unavailable", is_reusable=True)
    async with _fetcher(missing_host_not_found=True) as fetch:
        with pytest.raises(RetryExhaustedError):
            await fetch.get_text(URL)


async def test_retries_config_is_respected(httpx_mock) -> None:
    httpx_mock.add_response(url=URL, status_code=500)
    async with _fetcher(retries=1) as fetch:
        with pytest.raises(ScraperError):
            await fetch.get_json(URL)
    assert len(httpx_mock.get_requests()) == 1


async def test_408_is_retried(httpx_mock) -> None:
    httpx_mock.add_response(url=URL, status_code=408)
    httpx_mock.add_response(url=URL, json={"ok": True})
    async with _fetcher() as fetch:
        assert await fetch.get_json(URL) == {"ok": True}
    assert len(httpx_mock.get_requests()) == 2


async def test_malformed_json_raises_scraper_error(httpx_mock) -> None:
    from ats_scrapers.fetch import MalformedJSONError

    httpx_mock.add_response(url=URL, text="<html>WAF page</html>")
    async with _fetcher() as fetch:
        with pytest.raises(ScraperError, match="not valid JSON") as excinfo:
            await fetch.get_json(URL)
    # Subclasses ValueError too, so pre-existing best-effort wrappers
    # (`except ValueError`) keep catching it.
    assert isinstance(excinfo.value, ValueError)
    assert isinstance(excinfo.value, MalformedJSONError)
    assert URL in str(excinfo.value)



# --- body written to a file -------------------------------------------------


async def test_a_successful_body_goes_to_the_file(httpx_mock, tmp_path) -> None:
    httpx_mock.add_response(
        url=URL, stream=IteratorStream([b"<rss>", "é".encode(), b"</rss>"])
    )
    path = tmp_path / "feed.xml"
    async with _fetcher() as fetch:
        response = await fetch.request("GET", URL, into=path)
    assert response.status_code == 200
    assert response.text == ""
    assert path.read_bytes() == "<rss>é</rss>".encode()


async def test_an_unsuccessful_body_stays_in_text(httpx_mock, tmp_path) -> None:
    httpx_mock.add_response(url=URL, status_code=503, text="busy")
    httpx_mock.add_response(url=URL, status_code=410, text="gone")
    path = tmp_path / "feed.xml"
    async with _fetcher() as fetch:
        response = await fetch.request("GET", URL, handled={410}, into=path)
    assert (response.status_code, response.text) == (410, "gone")
    assert not path.exists()


async def test_the_cloak_engine_writes_a_successful_body_to_the_file(
    monkeypatch, tmp_path
) -> None:
    calls: list[dict[str, Any]] = []
    cloaked = _FakeCloakResponse(text="<rss/>")
    cloaked.content = b"<rss/>"
    _install_fake_httpcloak(monkeypatch, calls, cloaked)
    path = tmp_path / "feed.xml"
    async with _fetcher(engine="cloak") as fetch:
        response = await fetch.request("GET", URL, into=path)
    assert response.text == ""
    assert path.read_bytes() == b"<rss/>"


async def test_a_cancelled_cloak_request_writes_no_file(monkeypatch, tmp_path) -> None:
    sent, release = threading.Event(), threading.Event()
    module = types.ModuleType("httpcloak")

    def get(url: str, **kwargs: Any) -> _FakeCloakResponse:
        sent.set()
        release.wait(5)
        cloaked = _FakeCloakResponse(text="<rss/>")
        cloaked.content = b"<rss/>"
        return cloaked

    module.get = get  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "httpcloak", module)
    path = tmp_path / "feed.xml"
    async with _fetcher(engine="cloak") as fetch:
        task = asyncio.create_task(fetch.request("GET", URL, into=path))
        await asyncio.to_thread(sent.wait, 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    release.set()
    await asyncio.sleep(0.2)
    assert not path.exists()


# --- escalation -------------------------------------------------------------


class _FakeCloakResponse:
    def __init__(
        self,
        status_code: int = 200,
        text: str = "{}",
        headers: dict[str, Any] | None = None,
    ) -> None:
        self.status_code = status_code
        self.text = text
        self.headers = headers or {}


def _install_fake_httpcloak(
    monkeypatch: pytest.MonkeyPatch, calls: list[dict[str, Any]],
    response: _FakeCloakResponse | None = None,
) -> None:
    module = types.ModuleType("httpcloak")

    def get(url: str, **kwargs: Any) -> _FakeCloakResponse:
        calls.append({"url": url, **kwargs})
        return response or _FakeCloakResponse()

    module.get = get  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "httpcloak", module)


async def test_403_escalates_to_cloak_when_enabled(httpx_mock, monkeypatch) -> None:
    calls: list[dict[str, Any]] = []
    _install_fake_httpcloak(
        monkeypatch, calls, _FakeCloakResponse(text='{"jobs": []}')
    )
    httpx_mock.add_response(url=URL, status_code=406)
    async with _fetcher(escalate=True, timeout=2.5) as fetch:
        payload = await fetch.get_json(URL)
    assert payload == {"jobs": []}
    assert calls and calls[0]["url"] == URL
    # The fetcher stays escalated: the next request goes straight to cloak.
    async with asyncio.timeout(5):
        await fetch.get_json(URL)
    assert [call["timeout"] for call in calls] == [2.5, 2.5]


async def test_escalation_gets_fresh_attempt_budget(httpx_mock, monkeypatch) -> None:
    """A 403 on the FINAL httpx attempt (retries=1) must still escalate."""
    calls: list[dict[str, Any]] = []
    _install_fake_httpcloak(monkeypatch, calls, _FakeCloakResponse(text='{"ok": 1}'))
    httpx_mock.add_response(url=URL, status_code=403)
    async with _fetcher(escalate=True, retries=1) as fetch:
        assert await fetch.get_json(URL) == {"ok": 1}
    assert len(calls) == 1


async def test_escalation_leaves_the_user_agent_to_httpcloak(httpx_mock, monkeypatch) -> None:
    calls: list[dict[str, Any]] = []
    _install_fake_httpcloak(monkeypatch, calls, _FakeCloakResponse(text="{}"))
    httpx_mock.add_response(url=URL, status_code=403)
    headers = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}
    async with _fetcher(escalate=True, headers=headers) as fetch:
        await fetch.get_json(URL)
    assert calls[0]["headers"] == {"Accept": "application/json"}
    assert headers["User-Agent"] == "Mozilla/5.0"


async def test_cloak_engine_keeps_redirects_when_asked(monkeypatch) -> None:
    calls: list[dict[str, Any]] = []
    _install_fake_httpcloak(
        monkeypatch,
        calls,
        _FakeCloakResponse(status_code=302, text="", headers={"Location": ["/moved"]}),
    )
    async with _fetcher(engine="cloak", follow_redirects=False) as fetch:
        response = await fetch.request("GET", URL, handled={302})
    assert calls[0]["allow_redirects"] is False
    assert response.headers == {"Location": "/moved"}


async def test_cloak_binds_a_local_route_on_the_session(monkeypatch) -> None:
    sessions = []

    class Session:
        def __init__(self, **options: Any) -> None:
            self.options = options
            self.closed = False
            sessions.append(self)

        def post(self, url: str, *, params, headers, timeout, json) -> _FakeCloakResponse:
            assert url == URL and headers == {"Accept": "application/json"}
            assert timeout == 2.5 and json == {"offset": 1}
            return _FakeCloakResponse(text='{"ok": true}')

        def close(self) -> None:
            self.closed = True

    monkeypatch.setitem(sys.modules, "httpcloak", types.SimpleNamespace(Session=Session))
    async with _fetcher(
        engine="cloak", proxy="local:2001:db8::1", follow_redirects=False,
        headers={"Accept": "application/json"}, timeout=2.5,
    ) as fetch:
        assert await fetch.post_json(URL, json={"offset": 1}) == {"ok": True}
    session, = sessions
    assert session.options == {"local_address": "2001:db8::1", "allow_redirects": False}
    assert session.closed


async def test_403_without_escalate_raises(httpx_mock) -> None:
    httpx_mock.add_response(url=URL, status_code=403)
    async with _fetcher() as fetch:
        with pytest.raises(ScraperError, match="403"):
            await fetch.get_json(URL)


async def test_pinned_cloak_engine_never_touches_httpx(monkeypatch) -> None:
    calls: list[dict[str, Any]] = []
    _install_fake_httpcloak(monkeypatch, calls, _FakeCloakResponse(text="[1]"))
    async with _fetcher(engine="cloak") as fetch:
        assert await fetch.get_json(URL) == [1]
    assert len(calls) == 1
    assert calls[0]["timeout"] == 30


# --- proxy config -----------------------------------------------------------


def test_proxy_env_standard_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ATS_SCRAPERS_PROXY", "http://user:pass@proxy.example:8080")
    assert proxy_url_from_env() == "http://user:pass@proxy.example:8080"


def test_proxy_env_legacy_host_port_user_pass_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ATS_SCRAPERS_PROXY", raising=False)
    monkeypatch.setenv("PROXY", "http://proxy.example:8080:user:pass")
    assert proxy_url_from_env() == "http://user:pass@proxy.example:8080"


def test_proxy_env_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ATS_SCRAPERS_PROXY", raising=False)
    monkeypatch.delenv("PROXY", raising=False)
    assert proxy_url_from_env() is None


def test_malformed_legacy_proxy_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ATS_SCRAPERS_PROXY", raising=False)
    monkeypatch.setenv("PROXY", "not-a-proxy")
    assert proxy_url_from_env() is None


async def test_an_empty_proxy_connects_directly_despite_the_environment(
    httpx_mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ATS_SCRAPERS_PROXY", "http://env-proxy.test:3128")
    httpx_mock.add_response(url=URL, text="ok")

    async with _fetcher(proxy="") as fetch:
        assert await fetch.get_text(URL) == "ok"
        assert not fetch._uses_proxy()


async def test_an_empty_proxy_ignores_the_standard_proxy_variables(monkeypatch) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://std-proxy.test:3128")
    async with _fetcher(proxy="") as fetch:
        assert fetch._httpx_client().trust_env is False
    async with _fetcher(proxy=None) as fetch:
        assert fetch._httpx_client().trust_env is True


def _counted_ssl_contexts(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """Start the thread with no cached context and record each one built."""
    import ats_scrapers.fetch as fetch_module

    monkeypatch.setattr(fetch_module, "_thread_ssl", threading.local())
    built: list[bool] = []
    create = httpx.create_ssl_context

    def counted(*args: Any, **kwargs: Any) -> ssl.SSLContext:
        built.append(kwargs.get("trust_env", True))
        return create(*args, **kwargs)

    monkeypatch.setattr(httpx, "create_ssl_context", counted)
    return built


async def test_clients_of_one_thread_load_the_ca_bundle_once(monkeypatch) -> None:
    import certifi

    built = _counted_ssl_contexts(monkeypatch)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    # A direct route (proxy="") does not read it, so it gets a context of its own.
    monkeypatch.setenv("SSL_CERT_FILE", certifi.where())
    for _ in range(3):
        async with _fetcher() as fetch:
            fetch._httpx_client()
    async with _fetcher(proxy="") as fetch:
        fetch._httpx_client()
    assert built == [True, False]


@pytest.mark.parametrize("address", [None, "http://proxy.test:8080"])
def test_a_client_made_for_one_request_loads_no_ca_bundle_again(monkeypatch, address) -> None:
    from ats_scrapers.fetch import client_options

    built = _counted_ssl_contexts(monkeypatch)
    for _ in range(3):
        httpx.Client(**client_options(address, sync=True)).close()
    assert len(built) == 1

    monkeypatch.setenv("SSL_CERT_FILE", "/nonexistent-ca-file")
    assert client_options(address, sync=True, verify=False)["verify"] is False
    assert len(built) == 1


def test_each_thread_and_ca_source_has_its_own_ssl_context(monkeypatch) -> None:
    import certifi

    from ats_scrapers.fetch import _ssl_context

    _counted_ssl_contexts(monkeypatch)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    monkeypatch.setenv("SSL_CERT_FILE", certifi.where())
    here = _ssl_context(True)
    assert _ssl_context(True) is here
    other: list[ssl.SSLContext] = []
    thread = threading.Thread(target=lambda: other.append(_ssl_context(True)))
    thread.start()
    thread.join()
    assert other[0] is not here
    monkeypatch.setenv("SSL_CERT_DIR", "/nonexistent-ca-dir")
    assert _ssl_context(True) is not here
    # Without trust_env, httpx reads neither variable.
    assert _ssl_context(False) is _ssl_context(False)


def test_a_new_key_log_file_gets_its_own_ssl_context(monkeypatch, tmp_path) -> None:
    from ats_scrapers.fetch import _ssl_context

    _counted_ssl_contexts(monkeypatch)
    monkeypatch.delenv("SSLKEYLOGFILE", raising=False)
    plain = _ssl_context(False)
    monkeypatch.setenv("SSLKEYLOGFILE", str(tmp_path / "keys.log"))
    assert _ssl_context(False) is not plain


async def test_a_given_transport_needs_no_ca_bundle(monkeypatch) -> None:
    built = _counted_ssl_contexts(monkeypatch)
    monkeypatch.setenv("SSL_CERT_FILE", "/nonexistent/ca-bundle.crt")
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    transport = _Recorder(payload={"ok": True})

    async with _fetcher(transport=transport, proxy=None) as fetch:
        assert await fetch.get_json(URL) == {"ok": True}

    assert built == []


# --- FetchResponse ----------------------------------------------------------


def test_fetch_response_json_parses_text() -> None:
    response = FetchResponse(200, '{"a": 1}', {})
    assert response.json() == {"a": 1}


async def test_response_reports_the_url_that_answered(httpx_mock) -> None:
    moved = "https://www.example.com/careers"
    httpx_mock.add_response(url=URL, status_code=301, headers={"Location": moved})
    httpx_mock.add_response(url=moved, text="ok")
    async with _fetcher() as fetch:
        response = await fetch.request("GET", URL)
    assert response.url == moved


# --- sync wrapper on BaseScraper -------------------------------------------


def test_run_sync_outside_loop() -> None:
    from ats_scrapers.scrapers.base import BaseScraper

    async def coro() -> int:
        return 42

    assert BaseScraper._run_sync(coro()) == 42


async def test_run_sync_inside_running_loop() -> None:
    """fetch() from a Jupyter-style running loop must not crash."""
    from ats_scrapers.scrapers.base import BaseScraper

    async def coro() -> int:
        await asyncio.sleep(0)
        return 7

    assert BaseScraper._run_sync(coro()) == 7


# --- transport --------------------------------------------------------------


class _Recorder(httpx.AsyncBaseTransport):
    def __init__(self, status: int = 200, payload: Any = None) -> None:
        self.status = status
        self.payload = payload
        self.urls: list[str] = []
        self.closed = False

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.urls.append(str(request.url))
        return httpx.Response(self.status, json=self.payload)

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.parametrize("proxy", ["http://proxy.test:8080", "local:192.0.2.10"])
async def test_a_transport_sends_every_request_and_stays_open(proxy: str) -> None:
    transport = _Recorder(payload={"ok": True})

    async with _fetcher(transport=transport, proxy=proxy) as fetch:
        assert await fetch.get_json(URL) == {"ok": True}

    assert transport.urls == [URL]
    assert not transport.closed


async def test_a_transport_turns_escalation_off(monkeypatch: pytest.MonkeyPatch) -> None:
    from ats_scrapers import fetch as fetch_module

    monkeypatch.setattr(fetch_module, "_cloak_available", lambda: True)

    async with _fetcher(transport=_Recorder(status=403), escalate=True) as fetch:
        with pytest.raises(ScraperError, match="returned 403"):
            await fetch.get_json(URL)
        assert fetch.engine == "httpx"


def test_the_cloak_engine_cannot_use_a_transport() -> None:
    with pytest.raises(ValueError, match="cloak engine"):
        _fetcher(engine="cloak", transport=_Recorder())


def test_scrapers_give_their_transport_to_their_fetchers() -> None:
    from ats_scrapers.scrapers import AshbyScraper

    transport = _Recorder(payload={"jobs": []})

    assert AshbyScraper("acme", transport=transport).fetch() == []
    assert transport.urls[0].startswith("https://api.ashbyhq.com/posting-api/job-board/acme")


# --- pacing -----------------------------------------------------------------


def _fake_clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    from ats_scrapers import fetch as fetch_module

    now = [100.0]

    async def sleep(seconds: float) -> None:
        now[0] += seconds

    monkeypatch.setattr(fetch_module.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(fetch_module.asyncio, "sleep", sleep)
    return now


def test_host_pacer_spaces_starts_per_host(monkeypatch: pytest.MonkeyPatch) -> None:
    from ats_scrapers.fetch import HostPacer

    now = _fake_clock(monkeypatch)
    pacer = HostPacer(2.0)
    starts: list[tuple[str, float]] = []

    async def main() -> None:
        for host in ("a.test", "a.test", "a.test", "b.test"):
            await pacer.wait(f"https://{host}/jobs")
            starts.append((host, now[0]))

    asyncio.run(main())

    assert starts == [("a.test", 100.0), ("a.test", 100.5), ("a.test", 101.0), ("b.test", 101.0)]


def test_host_pacer_spaces_a_group_a_site_refused_further_apart(monkeypatch: pytest.MonkeyPatch) -> None:
    from ats_scrapers.fetch import HostPacer

    now = _fake_clock(monkeypatch)
    pacer = HostPacer(2.0)
    starts: list[tuple[str, float]] = []

    async def main() -> None:
        await pacer.wait("https://a.test/jobs")
        pacer.slow("https://a.test/jobs")
        for host in ("a.test", "a.test", "b.test", "b.test"):
            await pacer.wait(f"https://{host}/jobs")
            starts.append((host, now[0]))

    asyncio.run(main())

    assert starts == [("a.test", 100.5), ("a.test", 101.5), ("b.test", 101.5), ("b.test", 102.0)]


def test_host_pacer_slows_a_group_at_most_eight_times(monkeypatch: pytest.MonkeyPatch) -> None:
    from ats_scrapers.fetch import HostPacer

    now = _fake_clock(monkeypatch)
    pacer = HostPacer(2.0)
    for _ in range(6):
        pacer.slow("https://a.test/jobs")
    starts: list[float] = []

    async def main() -> None:
        for _ in range(3):
            await pacer.wait("https://a.test/jobs")
            starts.append(now[0])

    asyncio.run(main())

    assert starts == [100.0, 104.0, 108.0]


def test_host_pacer_keeps_a_group_spaced_as_its_robots_txt_asks(monkeypatch: pytest.MonkeyPatch) -> None:
    from ats_scrapers.fetch import HostPacer

    now = _fake_clock(monkeypatch)
    pacer = HostPacer(2.0)
    pacer.space("https://a.test/robots.txt", 5.0)
    # Slowing caps at eight times the pacer's interval (4 s), under the delay:
    # neither that nor a shorter delay asked later spaces the group closer.
    pacer.slow("https://a.test/jobs")
    pacer.space("https://a.test/robots.txt", 3.0)
    starts: list[tuple[str, float]] = []

    async def main() -> None:
        for host in ("a.test", "a.test", "a.test", "b.test", "b.test"):
            await pacer.wait(f"https://{host}/jobs")
            starts.append((host, now[0]))

    asyncio.run(main())

    assert starts == [("a.test", 100.0), ("a.test", 105.0), ("a.test", 110.0), ("b.test", 110.0), ("b.test", 110.5)]


def test_host_pacer_groups_hosts_by_key(monkeypatch: pytest.MonkeyPatch) -> None:
    from ats_scrapers.fetch import HostPacer

    now = _fake_clock(monkeypatch)
    pacer = HostPacer(4.0, key=lambda host: host.split(".", 1)[1])
    starts: list[float] = []

    async def main() -> None:
        for url in (
            "https://acme.wd5.myworkdayjobs.com/x",
            "https://other.wd5.myworkdayjobs.com/x",
            "https://acme.wd1.myworkdayjobs.com/x",
        ):
            await pacer.wait(url)
            starts.append(now[0])

    asyncio.run(main())

    assert starts == [100.0, 100.25, 100.25]


def test_host_pacer_releases_late_waiters_one_interval_apart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ats_scrapers import fetch as fetch_module

    now = [100.0]
    monkeypatch.setattr(fetch_module.time, "monotonic", lambda: now[0])
    pacer = fetch_module.HostPacer(2.0)
    assert pacer._start_now("https://a.test/x") == 0.0
    assert [pacer._start_now("https://a.test/x") for _ in range(3)] == [0.5, 0.5, 0.5]

    # The loop was busy well past those starts: one waiter goes, the rest wait.
    now[0] = 105.0
    assert [pacer._start_now("https://a.test/x") for _ in range(3)] == [0.0, 0.5, 0.5]


def test_host_pacer_gives_up_past_the_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    from ats_scrapers.fetch import HostPacer

    _fake_clock(monkeypatch)
    pacer = HostPacer(1.0)

    async def main() -> None:
        await pacer.wait("https://a.test/x")
        await pacer.wait("https://a.test/x", timeout=0.2)

    with pytest.raises(TimeoutError):
        asyncio.run(main())


def test_host_pacer_tells_the_wait_a_request_would_have(monkeypatch: pytest.MonkeyPatch) -> None:
    from ats_scrapers import fetch as fetch_module

    now = [100.0]
    monkeypatch.setattr(fetch_module.time, "monotonic", lambda: now[0])
    pacer = fetch_module.HostPacer(2.0)
    url = "https://a.test/x"
    seen: list[float] = []

    async def sleep(seconds: float) -> None:
        seen.append(pacer.expected_wait(url))
        now[0] += seconds

    monkeypatch.setattr(fetch_module.asyncio, "sleep", sleep)

    async def main() -> None:
        assert pacer.expected_wait(url) == 0.0
        await pacer.wait(url)
        assert pacer.expected_wait(url) == 0.5
        await pacer.wait(url)

    asyncio.run(main())

    # The second request waits for the next start, and counts while it waits.
    assert seen == [1.0]
    assert pacer.expected_wait(url) == 0.5
    assert pacer.expected_wait("https://b.test/x") == 0.0


def test_host_pacer_holds_a_group_for_every_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    from ats_scrapers.fetch import HostPacer

    now = _fake_clock(monkeypatch)
    pacer = HostPacer(2.0)
    starts: list[float] = []

    async def main() -> None:
        pacer.hold("https://a.test/x", 300.0)
        # A shorter hold does not cut the longer one.
        pacer.hold("https://a.test/y", 10.0)
        assert pacer.expected_wait("https://a.test/z") == 300.0
        await pacer.wait("https://b.test/x")
        starts.append(now[0])
        await pacer.wait("https://a.test/x")
        starts.append(now[0])

    asyncio.run(main())

    assert starts == [100.0, 400.0]


def test_host_pacer_needs_a_positive_rate() -> None:
    from ats_scrapers.fetch import HostPacer

    with pytest.raises(ValueError, match="positive"):
        HostPacer(0)


def test_a_transport_runs_a_cloak_scraper_on_httpx() -> None:
    import httpx

    from ats_scrapers.scrapers.darwinbox import DarwinboxScraper

    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={}))
    scraper = DarwinboxScraper("acme")
    scraper.transport = transport

    fetcher = scraper.make_fetcher()

    assert fetcher.engine == "httpx"
