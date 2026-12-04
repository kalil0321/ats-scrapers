"""``detail_request``: one detail request on the scraper's route."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, ClassVar

import httpx
import pytest

from ats_scrapers.models import ATSType, Job
from ats_scrapers.scrapers import _details
from ats_scrapers.scrapers._details import detail_request
from ats_scrapers.scrapers.base import BaseScraper

URL = "https://jobs.example.com/job/1"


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


def test_an_async_only_transport_is_left_to_its_loop(httpx_mock) -> None:
    httpx_mock.add_response(url=URL, method="HEAD", text="direct")
    transport = _AsyncOnly()

    response = detail_request(_Scraper("acme", transport=transport), URL, method="HEAD")

    assert response.text == "direct"
    assert transport.requests == []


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
