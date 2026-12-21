"""Unit tests for the cloakbrowser helper used by Tesla / Meta."""

from __future__ import annotations

import logging
from typing import ClassVar

import pytest

from ats_scrapers.scrapers import _cloakbrowser as cb


def test_proxy_from_env_returns_none_when_env_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PROXY", raising=False)
    assert cb.proxy_from_env() is None


def test_proxy_from_env_parses_4_colon_shape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PROXY", "http://proxy.example.com:1000:myuser:mypass")
    assert cb.proxy_from_env() == {
        "server": "http://proxy.example.com:1000",
        "username": "myuser",
        "password": "mypass",
    }


def test_proxy_from_env_accepts_no_scheme_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same env var without ``http://`` must still parse — the
    library tolerates both shapes for back-compat with hand-edited
    .env files."""
    monkeypatch.setenv("PROXY", "host.example.com:1234:user:pwd")
    assert cb.proxy_from_env() == {
        "server": "http://host.example.com:1234",
        "username": "user",
        "password": "pwd",
    }


def test_proxy_from_env_returns_none_for_malformed(
    monkeypatch: pytest.MonkeyPatch, caplog
) -> None:
    """Wrong number of colons → warn + return None so callers can
    decide whether to no-op or fall back to direct."""
    monkeypatch.setenv("PROXY", "http://just:two:parts")
    with caplog.at_level(logging.WARNING):
        assert cb.proxy_from_env() is None
    assert any("doesn't match" in r.getMessage() for r in caplog.records)


def test_warn_disabled_emits_install_hint(caplog) -> None:
    with caplog.at_level(logging.WARNING):
        cb.warn_disabled("TestATS")
    assert any(
        "TestATS" in r.getMessage() and "cloakbrowser" in r.getMessage()
        for r in caplog.records
    )


def test_is_enabled_returns_bool() -> None:
    """Sanity: ``is_enabled`` returns a real boolean (not raising)."""
    assert isinstance(cb.is_enabled(), bool)



# --- CloakPages ---------------------------------------------------------------


class _Request:
    def __init__(self, url: str, resource_type: str, method: str = "GET", post_data: str = "") -> None:
        self.url, self.resource_type, self.method, self.post_data = url, resource_type, method, post_data
        self.headers = {"user-agent": "Chrome", "cookie": "kept=1"}


class _Route:
    """What the page's handler did with one request."""

    def __init__(self, site: _Site, request: _Request) -> None:
        self.site, self.request, self.served = site, request, {}
        self.answered: int | None = None
        self.failure: str | None = None

    async def abort(self) -> None:
        self.failure = "net::ERR_FAILED"

    async def continue_(self) -> None:
        self.site.sent.append(self.request.url)
        if self.request.url in self.site.broken:
            self.failure = "net::ERR_FAILED"
            return
        self.answered = self.site.answers.get(self.request.url, (200, b""))[0]

    async def fulfill(self, **served: object) -> None:
        self.served = served
        self.answered = int(served["status"])  # type: ignore[call-overload]
        self.site.served.append(served)


class _Site:
    """The web as the fake browser sees it: each page loads ``scripts``."""

    def __init__(self, scripts: list[_Request]) -> None:
        self.scripts = scripts
        self.answers: dict[str, tuple[int, bytes]] = {}
        # Requests that fail on the way, as one a firewall turns away.
        self.broken: set[str] = set()
        self.sent: list[str] = []
        self.served: list[dict[str, object]] = []
        self.launches: list[dict[str, object]] = []
        self.closed = 0
        self.threads: set[str] = set()


class _Page:
    def __init__(self, site: _Site) -> None:
        self.site, self.url, self.html = site, "", ""

    async def route(self, _pattern: str, handler) -> None:
        self.handler = handler

    def on(self, event: str, listener) -> None:
        self.listeners = {**getattr(self, "listeners", {}), event: listener}

    async def goto(self, url: str, **_kwargs: object):
        import threading
        from types import SimpleNamespace

        self.site.threads.add(threading.current_thread().name)
        self.url = url
        document = _Route(self.site, _Request(url, "document"))
        await self.handler(document)
        self.html = str(document.served.get("body", "<html>from the network</html>"))
        for request in self.site.scripts:
            route = _Route(self.site, request)
            await self.handler(route)
            if route.answered is not None:
                self.listeners["response"](SimpleNamespace(status=route.answered, url=request.url))
            if route.failure is not None:
                request.failure = route.failure
                self.listeners["requestfailed"](request)
        return SimpleNamespace(status=self.site.answers.get(url, (200, b""))[0])

    async def wait_for_function(self, ready: str, timeout: float) -> None:
        import asyncio

        if ready == "never":
            raise TimeoutError("waited")
        if ready == "slow":
            await asyncio.sleep(5)

    async def content(self) -> str:
        return self.html

    async def close(self) -> None:
        return


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch) -> _Site:
    import importlib.machinery
    import sys
    import types

    site = _Site([
        _Request("https://acme.jobs.cz/app.js", "script"),
        _Request("https://cdn.example.com/track.js", "script"),
        _Request("https://acme.jobs.cz/logo.png", "image"),
        _Request("https://api.lmc.cz/graphql", "xhr", "POST", "query LIST"),
        _Request("https://api.lmc.cz/graphql", "xhr", "POST", "query DETAIL"),
    ])
    monkeypatch.setattr(cb, "_SCRIPTS", cb._Scripts())

    class Context:
        async def new_page(self) -> _Page:
            return _Page(site)

    class Browser:
        contexts: ClassVar[list[Context]] = []

        def is_connected(self) -> bool:
            return True

        async def new_context(self) -> Context:
            self.contexts = [Context()]
            return self.contexts[0]

        async def close(self) -> None:
            site.closed += 1

    async def launch_async(**kwargs: object) -> Browser:
        site.launches.append(kwargs)
        return Browser()

    module = types.ModuleType("cloakbrowser")
    module.__spec__ = importlib.machinery.ModuleSpec("cloakbrowser", None)
    module.launch_async = launch_async  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "cloakbrowser", module)
    return site


def _pages(**options: object) -> cb.CloakPages:
    return cb.CloakPages(
        hosts=("jobs.cz", "lmc.cz"), refuse=lambda request: "LIST" in request.post_data,
        **options,  # type: ignore[arg-type]
    )


def test_one_browser_serves_sync_calls_and_sends_only_what_the_page_needs(
    site: _Site, httpx_mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    proxies: list[object] = []
    client = cb.httpx.AsyncClient

    def through(**options: object) -> object:
        proxies.append(options.get("proxy"))
        return client(**options)

    monkeypatch.setattr(cb.httpx, "AsyncClient", through)
    httpx_mock.add_response(
        url="https://acme.jobs.cz/app.js", content=b"script",
        headers={"content-type": "text/javascript", "content-encoding": "identity"},
    )
    pages = _pages(proxy="http://user:pw@proxy:1")
    first = asyncio.run(pages.render("https://acme.jobs.cz/job?id=1", "ready"))
    second = asyncio.run(pages.render("https://acme.jobs.cz/job?id=2", "ready"))
    pages.close()

    assert (first.url, second.url) == ("https://acme.jobs.cz/job?id=1", "https://acme.jobs.cz/job?id=2")
    assert site.launches == [{"headless": True, "proxy": "http://user:pw@proxy:1"}]
    # Both pages ran on the browser's own thread, not on the callers' loops.
    assert site.threads == {"CloakBrowserBrowser"}
    assert site.closed == 1
    # The site's script once, through the proxy and without the page's
    # cookies; no image, no other site, no refused query.
    assert site.sent == [
        "https://acme.jobs.cz/job?id=1", "https://api.lmc.cz/graphql",
        "https://acme.jobs.cz/job?id=2", "https://api.lmc.cz/graphql",
    ]
    script, = httpx_mock.get_requests()
    assert (script.url, script.headers["user-agent"]) == ("https://acme.jobs.cz/app.js", "Chrome")
    assert "cookie" not in script.headers
    assert proxies == ["http://user:pw@proxy:1"]
    # A kept script comes decoded: it is served without its encoding header.
    assert site.served == [
        {"status": 200, "headers": {"content-type": "text/javascript"}, "body": b"script"},
    ] * 2


def test_a_page_already_read_is_not_loaded_again(site: _Site, httpx_mock) -> None:
    import asyncio

    httpx_mock.add_response(url="https://acme.jobs.cz/app.js", content=b"script")
    pages = _pages()
    page = asyncio.run(pages.render("https://acme.jobs.cz/job?id=1", "ready", html="<p>read</p>"))
    pages.close()

    assert page.html == "<p>read</p>"
    assert "https://acme.jobs.cz/job?id=1" not in site.sent


def test_a_refused_or_unrendered_page_raises(site: _Site, httpx_mock) -> None:
    import asyncio

    httpx_mock.add_response(url="https://acme.jobs.cz/app.js", content=b"script")
    from ats_scrapers.cloud_browser import PageStatusError

    site.answers["https://acme.jobs.cz/job?id=1"] = (403, b"")
    pages = _pages()
    try:
        with pytest.raises(PageStatusError) as refused:
            asyncio.run(pages.render("https://acme.jobs.cz/job?id=1", "ready"))
        with pytest.raises(cb.ScraperError, match="did not render"):
            asyncio.run(pages.render("https://acme.jobs.cz/job?id=2", "never"))
    finally:
        pages.close()
    assert refused.value.status == 403


@pytest.mark.parametrize("ready", ["ready", "never"])
def test_a_page_whose_data_request_is_refused_raises_even_when_it_shows_something(
    site: _Site, httpx_mock, ready: str,
) -> None:
    import asyncio

    from ats_scrapers.cloud_browser import PageStatusError

    httpx_mock.add_response(url="https://acme.jobs.cz/app.js", content=b"script")
    site.answers["https://api.lmc.cz/graphql"] = (429, b"")
    pages = _pages()
    try:
        with pytest.raises(PageStatusError) as refused:
            asyncio.run(pages.render("https://acme.jobs.cz/job?id=1", ready, html="<p>error</p>"))
    finally:
        pages.close()
    assert refused.value.status == 429


def test_a_refused_request_is_told_at_once_and_ends_the_wait_for_the_page(
    site: _Site, httpx_mock,
) -> None:
    import asyncio
    import time

    from ats_scrapers.cloud_browser import PageStatusError

    httpx_mock.add_response(url="https://acme.jobs.cz/app.js", content=b"script")
    site.answers["https://api.lmc.cz/graphql"] = (403, b"")
    told: list[int] = []
    pages = _pages(refused=told.append)
    started = time.monotonic()
    try:
        with pytest.raises(PageStatusError):
            asyncio.run(pages.render("https://acme.jobs.cz/job?id=1", "slow", html="<p>read</p>"))
    finally:
        pages.close()
    assert time.monotonic() - started < 2
    assert told == [403]


def test_a_page_whose_data_request_fails_raises(site: _Site, httpx_mock) -> None:
    import asyncio

    httpx_mock.add_response(url="https://acme.jobs.cz/app.js", content=b"script")
    pages = _pages()
    try:
        # The requests turned away (image, other site, refused query) fail too.
        page = asyncio.run(pages.render("https://acme.jobs.cz/job?id=1", "ready"))
        site.broken.add("https://api.lmc.cz/graphql")
        with pytest.raises(cb.ScraperError, match=r"failed: https://api\.lmc\.cz/graphql"):
            asyncio.run(pages.render("https://acme.jobs.cz/job?id=2", "ready"))
    finally:
        pages.close()
    assert page.url == "https://acme.jobs.cz/job?id=1"


def test_a_page_whose_data_request_answers_a_server_error_raises(site: _Site, httpx_mock) -> None:
    import asyncio

    httpx_mock.add_response(url="https://acme.jobs.cz/app.js", content=b"script")
    site.answers["https://api.lmc.cz/graphql"] = (503, b"")
    pages = _pages()
    try:
        # The page renders the error as a message: not a posting without text.
        with pytest.raises(cb.ScraperError, match=r"graphql answered 503"):
            asyncio.run(pages.render("https://acme.jobs.cz/job?id=1", "ready", html="<p>error</p>"))
    finally:
        pages.close()


def test_no_request_goes_out_while_the_sites_rest(site: _Site) -> None:
    import asyncio

    pages = _pages(resting=lambda: True)
    try:
        with pytest.raises(cb.ScraperError, match="failed"):
            asyncio.run(pages.render("https://acme.jobs.cz/job?id=1", "ready", html="<p>read</p>"))
    finally:
        pages.close()
    assert site.sent == []


def test_each_request_a_page_sends_waits_for_the_pacer(site: _Site, httpx_mock) -> None:
    import asyncio

    httpx_mock.add_response(url="https://acme.jobs.cz/app.js", content=b"script")
    paced: list[str] = []

    class Pacer:
        async def wait(self, url: str) -> None:
            paced.append(url)

    pages = _pages(pacer=Pacer())
    try:
        asyncio.run(pages.render("https://acme.jobs.cz/job?id=1", "ready", html="<p>read</p>"))
        asyncio.run(pages.render("https://acme.jobs.cz/job?id=2", "ready", html="<p>read</p>"))
    finally:
        pages.close()
    # The script once, the data request of each page; nothing turned away.
    assert paced == [
        "https://acme.jobs.cz/app.js", "https://api.lmc.cz/graphql", "https://api.lmc.cz/graphql",
    ]


def test_every_browser_of_the_process_shares_the_scripts_fetched(site: _Site, httpx_mock) -> None:
    import asyncio

    httpx_mock.add_response(url="https://acme.jobs.cz/app.js", content=b"script")
    for proxy in ("http://one:1", "http://two:2"):
        pages = _pages(proxy=proxy)
        try:
            asyncio.run(pages.render("https://acme.jobs.cz/job?id=1", "ready"))
        finally:
            pages.close()
    assert len(httpx_mock.get_requests()) == 1
    assert len(site.launches) == 2


def test_page_starts_keep_their_spacing(
    site: _Site, httpx_mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    httpx_mock.add_response(url="https://acme.jobs.cz/app.js", content=b"script", is_reusable=True)
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(round(seconds, 1))

    pages = _pages(spacing=5.0)
    monkeypatch.setattr(cb.asyncio, "sleep", sleep)

    async def both() -> None:
        await asyncio.gather(
            pages.render("https://acme.jobs.cz/job?id=1", "ready"),
            pages.render("https://acme.jobs.cz/job?id=2", "ready"),
        )

    try:
        asyncio.run(both())
    finally:
        pages.close()
    assert slept == [5.0]
