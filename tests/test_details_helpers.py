"""``detail_request``: one detail request on the scraper's route."""

from __future__ import annotations

import asyncio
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


def test_an_async_transport_sends_the_request() -> None:
    transport = _AsyncOnly()

    response = detail_request(_Scraper("acme", transport=transport), URL, method="HEAD")

    assert response.text == "async"
    assert [(r.method, str(r.url)) for r in transport.requests] == [("HEAD", URL)]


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


@pytest.mark.parametrize("asynchronous", [False, True])
def test_the_scrapers_default_headers_go_with_every_request(asynchronous: bool) -> None:
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    class AsyncOnly(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return answer(request)

    transport = AsyncOnly() if asynchronous else httpx.MockTransport(answer)
    scraper = _WithHeaders("acme", transport=transport)  # type: ignore[arg-type]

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


def test_reads_through_one_async_transport_share_one_event_loop() -> None:
    loops: list[asyncio.AbstractEventLoop] = []

    class AsyncOnly(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            loops.append(asyncio.get_running_loop())
            return httpx.Response(200)

    scraper = _Scraper("acme", transport=AsyncOnly())

    detail_request(scraper, URL)
    detail_request(scraper, URL)

    assert len(loops) == 2
    assert loops[0] is loops[1]
