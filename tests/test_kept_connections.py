"""Detail requests of a scraper that keeps its connections share them: checked
against a server on this machine."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from ats_scrapers import fetch
from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers._details import detail_request
from ats_scrapers.scrapers.base import BaseScraper

PROXY_NAMES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "ATS_SCRAPERS_PROXY", "PROXY")


class _Scraper(BaseScraper):
    ats = ATSType.CUSTOM
    keeps_detail_connections = True

    async def afetch(self) -> list[Job]:
        return []


class _Site(ThreadingHTTPServer):
    """Counts the connections opened and the requests received; ``answer`` gives
    a path's status and headers, or None to hang up without an answer."""

    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Page)
        self.connections = 0
        self.paths: list[str] = []
        self.cookies: list[str | None] = []
        self.answer: Callable[[str], tuple[int, dict[str, str]] | None] = lambda _: (200, {})

    def process_request(self, request, client_address) -> None:
        self.connections += 1
        super().process_request(request, client_address)

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}{path}"


class _Page(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: _Site

    def do_GET(self) -> None:
        self.server.paths.append(self.path)
        self.server.cookies.append(self.headers.get("Cookie"))
        answer = self.server.answer(self.path)
        if answer is None:
            self.close_connection = True
            return
        status, headers = answer
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    do_POST = do_GET  # noqa: N815

    def log_message(self, *_: object) -> None:
        return None


@pytest.fixture
def no_proxy(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """No proxy in the environment, and no connection kept from or for another test."""
    for name in PROXY_NAMES:
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    monkeypatch.setattr(fetch, "getproxies", dict)
    monkeypatch.setattr(fetch, "_kept", {})
    yield
    for transport in fetch._kept.values():
        transport.close()


@pytest.fixture
def site(no_proxy: None) -> Iterator[_Site]:
    with _Site() as server:
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        yield server
        server.shutdown()


@pytest.mark.parametrize("proxy", [None, "", "local:127.0.0.1"])
def test_pages_are_read_on_one_connection_whoever_asks(site: _Site, proxy: str | None) -> None:
    for number in range(3):
        answer = detail_request(_Scraper(f"employer-{number}", proxy=proxy), site.url(f"/{number}"))
        assert answer.text == "ok"

    assert site.paths == ["/0", "/1", "/2"]
    assert site.connections == 1


def test_a_cookie_stays_with_its_request(site: _Site) -> None:
    site.answer = lambda _: (200, {"Set-Cookie": "session=1"})

    for _ in range(2):
        detail_request(_Scraper("acme"), site.url("/job"))

    assert site.cookies == [None, None]


@pytest.mark.parametrize(
    ("status", "headers", "connections"),
    [
        (404, {}, 1),
        (410, {}, 1),
        (302, {"Location": "/closed"}, 1),
        (403, {}, 2),
        (429, {}, 2),
        (503, {}, 2),
        (202, {"x-amzn-waf-action": "challenge"}, 2),
    ],
)
def test_a_connection_a_site_refuses_is_not_kept(
    site: _Site, status: int, headers: dict[str, str], connections: int
) -> None:
    site.answer = lambda _: (status, headers)

    for _ in range(2):
        answer = detail_request(_Scraper("acme"), site.url("/job"), follow_redirects=False)
        assert (answer.status_code, answer.text) == (status, "ok")

    assert site.connections == connections


def test_a_kept_connection_that_died_is_replaced_once(site: _Site) -> None:
    detail_request(_Scraper("acme"), site.url("/first"))
    site.answer = lambda _: None if site.paths.count("/second") == 1 else (200, {})

    assert detail_request(_Scraper("acme"), site.url("/second")).status_code == 200

    assert site.paths == ["/first", "/second", "/second"]
    assert site.connections == 2


def test_many_threads_share_connections_some_of_them_refused(site: _Site) -> None:
    site.answer = lambda path: (403 if path.endswith("7") else 200, {})

    def read(number: int) -> int:
        return detail_request(_Scraper("acme"), site.url(f"/{number}")).status_code

    with ThreadPoolExecutor(8) as readers:
        answers = list(readers.map(read, range(400)))

    assert answers == [403 if number % 10 == 7 else 200 for number in range(400)]
    assert len(site.paths) == 400
    assert 40 <= site.connections < 100


def test_a_new_connection_that_dies_is_not_retried(site: _Site) -> None:
    site.answer = lambda _: None

    with pytest.raises(httpx.RemoteProtocolError):
        detail_request(_Scraper("acme"), site.url("/job"))

    assert site.paths == ["/job"]


def test_a_scraper_keeps_no_connection_by_default(site: _Site, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr(_Scraper, "keeps_detail_connections")

    for _ in range(2):
        detail_request(_Scraper("acme"), site.url("/job"))

    assert site.connections == 2


def test_a_post_opens_its_own_connection(site: _Site) -> None:
    for _ in range(2):
        detail_request(_Scraper("acme"), site.url("/job"), method="POST")

    assert site.connections == 2


def test_a_proxys_connections_are_not_shared(monkeypatch: pytest.MonkeyPatch, no_proxy: None) -> None:
    assert fetch.kept_connections("http://proxy.example:8080") is None
    assert fetch.kept_connections(None) is not None

    monkeypatch.setattr(fetch, "getproxies", lambda: {"https": "http://proxy.example:8080"})
    assert fetch.kept_connections(None) is None
    assert fetch.kept_connections("") is not None
