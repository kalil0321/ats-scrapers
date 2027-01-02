"""``detail_request``: one detail request on the scraper's route."""

from __future__ import annotations

import asyncio
import socketserver
import ssl
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, ClassVar

import httpx
import pytest

from ats_scrapers.exceptions import DetailFetchError
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers import _details
from ats_scrapers.scrapers._details import detail_request, httpcloak_response, with_known
from ats_scrapers.scrapers.base import BaseScraper

URL = "https://jobs.example.com/job/1"


def test_only_an_explicitly_stated_currency_change_clears_pay_figures() -> None:
    job = Job(url=URL, ats_type=ATSType.CUSTOM, ats_id="1", company="Acme", title="Engineer")
    known = job.model_copy(update={"salary_currency": "USD", "salary_min": 75000})
    read = job.model_copy(update={"salary_currency": "CAD"})

    default = with_known(read, known)
    result = with_known(read, known, stated={"salary_currency"})

    assert default.salary_min == 75000
    assert result.salary_currency == "CAD"
    assert result.salary_min is None


class _Scraper(BaseScraper):
    ats = ATSType.CUSTOM

    async def afetch(self) -> list[Job]:
        return []


class _AsyncOnly(httpx.AsyncBaseTransport):
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(200, text="async")


@pytest.mark.parametrize(
    ("status", "headers", "error"),
    [
        (429, {"Content-Encoding": "gzip"}, httpx.DecodingError),
        (302, {"Location": "https://jobs.example.com:bad/"}, httpx.RemoteProtocolError),
    ],
)
def test_detail_request_propagates_httpx_errors_by_default(httpx_mock, status, headers, error) -> None:
    httpx_mock.add_response(
        url=URL, status_code=status, headers=headers, stream=httpx.ByteStream(b"invalid")
    )

    with pytest.raises(error):
        detail_request(_Scraper("acme"), URL, follow_redirects=False)

    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.parametrize("preserve_status", [False, True])
def test_redirect_status_does_not_carry_over_to_a_transport_failure(httpx_mock, preserve_status) -> None:
    httpx_mock.add_response(url=URL, status_code=302, headers={"Location": "/next"})
    httpx_mock.add_exception(httpx.ConnectError("unavailable"), url="https://jobs.example.com/next")

    with pytest.raises(httpx.ConnectError):
        detail_request(_Scraper("acme"), URL, preserve_status=preserve_status)


def test_a_sync_transport_sends_the_request() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, text="sync")

    scraper = _Scraper("acme", transport=httpx.MockTransport(handler))  # type: ignore[arg-type]

    response = detail_request(scraper, URL, headers={"Accept": "text/html"})

    assert response.text == "sync"
    assert [str(r.url) for r in seen] == [URL]
    assert seen[0].headers["Accept"] == "text/html"


@pytest.mark.parametrize("proxy", ["", "http://user:pass@proxy.test:3128"])
def test_details_of_one_thread_load_the_ca_bundle_once(httpx_mock, monkeypatch, proxy) -> None:
    from ats_scrapers import fetch

    monkeypatch.setattr(fetch, "_thread_ssl", threading.local())
    built: list[Any] = []
    create = ssl.create_default_context
    monkeypatch.setattr(ssl, "create_default_context", lambda *a, **k: built.append(k) or create(*a, **k))
    httpx_mock.add_response(url=URL, is_reusable=True)

    for _ in range(3):
        detail_request(_Scraper("acme", proxy=proxy), URL)

    assert len(built) == 1


class _Proxy(socketserver.ThreadingTCPServer):
    """Answers with its name and a cookie, once ``together`` holds a request of each proxy."""

    daemon_threads = True

    def __init__(self, name: str, together: threading.Barrier) -> None:
        self.name, self.together, self.seen = name, together, []
        super().__init__(("127.0.0.1", 0), _Answer)
        threading.Thread(target=self.serve_forever, daemon=True).start()


class _Answer(socketserver.StreamRequestHandler):
    server: _Proxy

    def handle(self) -> None:
        lines = []
        while line := self.rfile.readline().strip():
            lines.append(line.decode())
        self.server.seen.append(lines)
        self.server.together.wait(10)
        name = self.server.name.encode()
        self.wfile.write(b"HTTP/1.1 200 OK\r\nSet-Cookie: via=%b\r\nContent-Length: 1\r\n\r\n%b" % (name, name))


def test_two_proxies_used_at_once_share_no_connection_nor_cookie() -> None:
    together = threading.Barrier(2)
    with _Proxy("a", together) as a, _Proxy("b", together) as b, ThreadPoolExecutor(2) as pool:
        def read(proxy: _Proxy) -> list[str]:
            address = f"http://{proxy.name}:secret@127.0.0.1:{proxy.server_address[1]}"
            return [detail_request(_Scraper("acme", proxy=address), "http://jobs.example.com/job/1").text for _ in range(3)]

        assert list(pool.map(read, (a, b))) == [["a"] * 3, ["b"] * 3]
        for proxy, login in ((a, "YTpzZWNyZXQ="), (b, "YjpzZWNyZXQ=")):
            assert len(proxy.seen) == 3, "a connection for each request"
            for lines in proxy.seen:
                assert f"Proxy-Authorization: Basic {login}" in lines
                assert not any(line.lower().startswith("cookie:") for line in lines)
            proxy.shutdown()


def test_an_async_only_transport_is_left_to_its_loop(httpx_mock) -> None:
    httpx_mock.add_response(url=URL, method="HEAD", text="direct")
    transport = _AsyncOnly()

    response = detail_request(_Scraper("acme", transport=transport), URL, method="HEAD")

    assert response.text == "direct"
    assert transport.requests == []


def test_detail_request_propagates_httpx_decoding_errors_by_default(httpx_mock) -> None:
    httpx_mock.add_response(
        url=URL, status_code=503, headers={"Content-Encoding": "gzip"}, stream=httpx.ByteStream(b"broken")
    )

    with pytest.raises(httpx.DecodingError):
        detail_request(_Scraper("acme"), URL)


def test_a_transport_status_error_propagates_by_default() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, request=request, text="Slow down").raise_for_status()

    scraper = _Scraper("acme", transport=httpx.MockTransport(handler))
    with pytest.raises(httpx.HTTPStatusError) as caught:
        detail_request(scraper, URL)

    assert caught.value.response.text == "Slow down"


def test_httpcloak_keeps_decoded_text_and_challenge_headers() -> None:
    answer = SimpleNamespace(
        status_code=410, text="Zürich", content=b"Z\xfcrich",
        headers={"Content-Type": "text/html; charset=latin-1", "cf-mitigated": ["challenge"]},
    )
    response = httpcloak_response("JazzHR", httpx.Request("GET", URL), answer)

    assert response.status_code == 410
    assert response.text == "Zürich"
    assert response.headers["cf-mitigated"] == "challenge"


def test_httpcloak_preserves_json_bytes_and_request_url() -> None:
    answer = SimpleNamespace(status_code=200, content=b'{"id":"\xff"}', text='{"id":"replacement"}')
    response = httpcloak_response("Eightfold", httpx.Request("GET", URL), answer, binary=True)

    assert str(response.url) == URL
    with pytest.raises(UnicodeDecodeError):
        response.json()


class _RecordingClient:
    """Stands in for ``httpx.Client`` and keeps the arguments it was built with."""

    built: ClassVar[list[dict[str, Any]]] = []

    def __init__(self, **kwargs: Any) -> None:
        type(self).built.append(kwargs)

    def __enter__(self) -> _RecordingClient:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def request(self, method: str, url: str, headers: Any = None) -> httpx.Response:
        return httpx.Response(200)


@pytest.fixture
def recording(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    _RecordingClient.built = []
    monkeypatch.setattr(_details.httpx, "Client", _RecordingClient)
    return _RecordingClient.built


def test_the_environment_proxy_applies_when_the_scraper_names_none(
    recording: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ATS_SCRAPERS_PROXY", "http://proxy.example:8080")

    detail_request(_Scraper("acme"), URL)

    assert recording[0]["proxy"] == "http://proxy.example:8080"
    assert recording[0]["trust_env"] is True


def test_an_empty_proxy_is_a_direct_route(
    recording: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ATS_SCRAPERS_PROXY", "http://proxy.example:8080")

    detail_request(_Scraper("acme", proxy=""), URL, follow_redirects=False)

    assert recording[0]["proxy"] is None
    assert recording[0]["trust_env"] is False
    assert recording[0]["follow_redirects"] is False


def test_local_detail_route_uses_a_synchronous_transport(recording, monkeypatch) -> None:
    monkeypatch.setenv("ATS_SCRAPERS_PROXY", "local:2001:db8::1")

    detail_request(_Scraper("acme"), URL, follow_redirects=False, preserve_status=True)

    options, = recording
    assert options["proxy"] is None
    assert options["trust_env"] is False
    assert options["follow_redirects"] is False
    transport = options["transport"]
    assert isinstance(transport, httpx.HTTPTransport)
    assert transport._pool._local_address == "2001:db8::1"
    transport.close()


class _WithHeaders(_Scraper):
    default_headers: ClassVar[dict[str, str] | None] = {
        "User-Agent": "acme-agent",
        "Accept": "application/json",
    }


def test_the_scrapers_default_headers_go_with_a_transports_request() -> None:
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    scraper = _WithHeaders("acme", transport=httpx.MockTransport(answer))  # type: ignore[arg-type]

    detail_request(scraper, URL, headers={"Accept": "text/html"})

    assert seen[0].headers["User-Agent"] == "acme-agent"
    assert seen[0].headers["Accept"] == "text/html"


def test_default_headers_go_through_a_proxy_route_too(
    recording: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[Any] = []
    monkeypatch.setattr(
        _RecordingClient,
        "request",
        lambda self, method, url, headers=None: sent.append(headers) or httpx.Response(200),
    )

    detail_request(_WithHeaders("acme", proxy="http://proxy.example:8080"), URL)

    assert recording[0]["proxy"] == "http://proxy.example:8080"
    assert dict(sent[0]) == {"user-agent": "acme-agent", "accept": "application/json"}


def test_an_override_replaces_its_default_whatever_its_case() -> None:
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    scraper = _WithHeaders("acme", transport=httpx.MockTransport(answer))  # type: ignore[arg-type]

    detail_request(scraper, URL, headers={"accept": "text/html"})

    assert seen[0].headers.get_list("Accept") == ["text/html"]


class _Pooled(httpx.AsyncHTTPTransport):
    """A pooled async transport that notes the loop of every request it sends."""

    def __init__(self) -> None:
        super().__init__()
        self.loops: list[asyncio.AbstractEventLoop] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.loops.append(asyncio.get_running_loop())
        return await super().handle_async_request(request)


def test_a_listing_then_two_details_on_one_pooled_async_transport(httpx_mock) -> None:
    listing = "https://jobs.example.com/jobs"
    httpx_mock.add_response(url=listing, text="listing")
    httpx_mock.add_response(url=URL, text="first")
    httpx_mock.add_response(url=URL, text="second")
    transport = _Pooled()
    scraper = _Scraper("acme", transport=transport)

    async def read_listing() -> str:
        async with scraper.make_fetcher() as fetch:
            return await fetch.get_text(listing)

    assert asyncio.run(read_listing()) == "listing"
    assert [detail_request(scraper, URL).text for _ in range(2)] == ["first", "second"]
    # The details never drove the pool the listing opened on its own loop.
    assert len(transport.loops) == 1


@dataclass
class _Unhashable(httpx.AsyncBaseTransport):
    """A dataclass with ``eq`` and no ``frozen``: instances cannot be hashed."""

    name: str = "unhashable"

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        raise AssertionError("a synchronous detail read must not drive it")


def test_an_unhashable_async_transport_does_not_break_a_read(httpx_mock) -> None:
    httpx_mock.add_response(url=URL, text="direct")
    transport = _Unhashable()
    with pytest.raises(TypeError):
        hash(transport)

    assert detail_request(_Scraper("acme", transport=transport), URL).text == "direct"


@pytest.mark.parametrize(
    ("status", "headers"),
    [
        (302, {"Location": "https://example.com:bad/job"}),
        (200, {"Content-Encoding": "gzip"}),
    ],
)
def test_failure_after_the_headers_keeps_the_response_status(status, headers) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, headers=headers, stream=httpx.ByteStream(b"plain text"))

    scraper = _Scraper("acme", transport=httpx.MockTransport(answer))
    with pytest.raises(DetailFetchError) as caught:
        detail_request(scraper, URL, follow_redirects=False, preserve_status=True)

    assert caught.value.status_code == status
    assert caught.value.url == URL
    assert caught.value.__cause__ is not None


def test_explicit_false_replaces_the_known_remote_flag() -> None:
    job = Job(
        url=URL, title="Designer", company="Acme", ats_type=ATSType.CUSTOM,
        ats_id="1", is_remote=True, workplace_type="remote", department="Design",
    )
    read = job.model_copy(update={"is_remote": False, "workplace_type": None, "department": None})

    refreshed = with_known(read, job)

    assert refreshed.is_remote is False
    assert refreshed.workplace_type is None
    assert refreshed.department == "Design"
