"""A Workday request refused or failed on one address goes again at once
through the next of ``retry_routes``, and the board's later requests stay there."""

from __future__ import annotations

import asyncio
import sys
from typing import Any

import httpx
import pytest

from ats_scrapers.exceptions import ScraperError
from ats_scrapers.scrapers import workday
from ats_scrapers.scrapers.workday import WorkdayScraper

URL = "https://acme.wd5.myworkdayjobs.com/External"
API = "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/External/jobs"
A, B = "http://a.test:1", "http://b.test:1"
CHALLENGE = {"cf-mitigated": "challenge"}


def _page(offset: int, total: int = 25) -> httpx.Response:
    keys = [f"R{i:02d}" for i in range(total)][offset:offset + 20]
    return httpx.Response(200, json={
        "total": total,
        "jobPostings": [{"title": k, "externalPath": f"/job/X/Job_{k}"} for k in keys],
    })


def _detail(url: str) -> httpx.Response:
    return httpx.Response(200, json={"jobPostingInfo": {"jobDescription": f"<p>About {url[-3:]}</p>"}})


class _Route:
    """The listing client of one route: answers each request with ``answer``."""

    def __init__(self, answer: Any) -> None:
        self.answer = answer
        self.sent: list[object] = []
        self.closed = False

    async def post(self, url: str, *, json: Any = None, headers: Any = None) -> httpx.Response:
        self.sent.append(json["offset"])
        return self._reply("POST", json["offset"])

    async def get(self, url: str, *, headers: Any = None) -> httpx.Response:
        self.sent.append(url[-3:])
        return self._reply("GET", url)

    def _reply(self, method: str, what: Any) -> httpx.Response:
        answer = self.answer(method, what)
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def aclose(self) -> None:
        self.closed = True


def _scraper(
    monkeypatch: pytest.MonkeyPatch, clients: dict[str | None, _Route], **kwargs: Any
) -> WorkdayScraper:
    scraper = WorkdayScraper(URL, proxy=A, **kwargs)
    scraper.retry_routes = [B, ""]
    monkeypatch.setattr(scraper, "_listing_client", lambda url, route=None: clients[route])
    return scraper


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    waited: list[float] = []

    async def fake_sleep(delay: float) -> None:
        waited.append(delay)

    monkeypatch.setattr(workday.asyncio, "sleep", fake_sleep)
    return waited


def _listing(answer_a: Any) -> dict[str | None, _Route]:
    """Route A answers ``answer_a``; B and the direct route read the board."""
    def board(method: str, what: Any) -> httpx.Response:
        return _page(what) if method == "POST" else _detail(what)

    return {None: _Route(answer_a), B: _Route(board), "": _Route(board)}


@pytest.mark.parametrize(
    "refusal",
    [
        httpx.Response(429, headers={"Retry-After": "3600"}),
        httpx.Response(429, headers=CHALLENGE),
        httpx.Response(503),
        httpx.ConnectError("proxy refused the connection"),
    ],
    ids=["rate-limit", "bot-challenge", "server-error", "network"],
)
def test_a_refused_search_moves_to_the_next_route_at_once_and_the_board_stays_there(
    monkeypatch: pytest.MonkeyPatch, sleeps: list[float], refusal: object
) -> None:
    clients = _listing(lambda method, what: refusal)

    jobs = _scraper(monkeypatch, clients, include_descriptions=False).fetch()

    assert len(jobs) == 25
    assert clients[None].sent == [0]
    assert clients[B].sent == [0, 20]
    assert clients[""].sent == []
    assert sleeps == []
    assert clients[None].closed and clients[B].closed


def test_a_route_unused_is_never_opened(monkeypatch: pytest.MonkeyPatch, sleeps: list[float]) -> None:
    opened: list[str | None] = []
    clients = _listing(lambda method, what: _page(what))

    def client(url: str, route: str | None = None) -> _Route:
        opened.append(route)
        return clients[route]

    scraper = WorkdayScraper(URL, proxy=A, include_descriptions=False)
    scraper.retry_routes = [B, ""]
    monkeypatch.setattr(scraper, "_listing_client", client)

    assert len(scraper.fetch()) == 25
    assert opened == [None]


def test_a_search_refused_on_every_route_ends_the_board(
    monkeypatch: pytest.MonkeyPatch, sleeps: list[float]
) -> None:
    refused = _Route(lambda method, what: httpx.Response(429, headers=CHALLENGE))
    clients = {None: refused, B: refused, "": refused}

    with pytest.raises(ScraperError, match=r"offset=0: HTTP 429, a bot challenge$"):
        _scraper(monkeypatch, clients, include_descriptions=False).fetch()

    assert refused.sent == [0, 0, 0]
    assert sleeps == []


def test_searches_refused_together_move_the_route_one_step() -> None:
    routes = workday._ListingRoutes("Workday (acme)", [None, B, ""], lambda route: _Route(None))

    assert routes.move_on(0, "a search returned HTTP 429")
    assert routes.move_on(0, "another search returned HTTP 429")

    assert routes.current == 1
    assert not workday._ListingRoutes("Workday (acme)", [None], lambda route: _Route(None)).move_on(0, "")


def test_a_refused_description_moves_to_the_next_route_and_the_others_are_read(
    monkeypatch: pytest.MonkeyPatch, sleeps: list[float]
) -> None:
    def search_only(method: str, what: Any) -> httpx.Response:
        return _page(what) if method == "POST" else httpx.Response(429, headers=CHALLENGE)

    clients = _listing(search_only)

    jobs = _scraper(monkeypatch, clients).fetch()

    assert sorted(job.description for job in jobs) == [f"About R{i:02d}" for i in range(25)]
    assert clients[None].sent[:2] == [0, 20]
    # One description refused on A, then every one goes through B.
    assert len(clients[None].sent) == 3
    assert len(clients[B].sent) == 25
    assert sleeps == []


def test_without_other_routes_a_retry_after_past_a_minute_fails_at_once(
    monkeypatch: pytest.MonkeyPatch, sleeps: list[float]
) -> None:
    refused = _Route(lambda method, what: httpx.Response(429, headers={"Retry-After": "61"}))
    scraper = WorkdayScraper(URL, proxy=A, include_descriptions=False)
    monkeypatch.setattr(scraper, "_listing_client", lambda url, route=None: refused)

    with pytest.raises(ScraperError, match="Retry-After 61 s"):
        scraper.fetch()

    assert refused.sent == [0]
    assert sleeps == []


class _Sessions:
    """Stands in for httpcloak: each session answers through its proxy."""

    def __init__(self, answer: Any) -> None:
        self.opened: list[Any] = []
        outer = self

        class Session:
            def __init__(self, **kwargs: Any) -> None:
                self.proxy = kwargs.get("proxy")
                self.closed = False
                outer.opened.append(self)

            def post(self, url: str, json: Any = None, headers: Any = None) -> Any:
                return answer(self.proxy, json["offset"])

            def close(self) -> None:
                self.closed = True

        self.Session = Session


def test_each_route_has_its_own_httpcloak_session(
    monkeypatch: pytest.MonkeyPatch, sleeps: list[float]
) -> None:
    import json
    from types import SimpleNamespace

    def answer(proxy: str | None, offset: int) -> Any:
        if proxy is not None:
            return SimpleNamespace(status_code=503, headers={}, text="")
        body = _page(offset)
        return SimpleNamespace(status_code=200, headers={}, text=json.dumps(body.json()))

    fake = _Sessions(answer)
    monkeypatch.setitem(sys.modules, "httpcloak", fake)
    monkeypatch.setattr(WorkdayScraper, "fetch_engine", "cloak")
    scraper = WorkdayScraper(URL, proxy=A, include_descriptions=False)
    scraper.retry_routes = [A, B, ""]

    assert len(scraper.fetch()) == 25

    # A direct route opens its session without a proxy.
    assert [session.proxy for session in fake.opened] == [A, B, None]
    assert all(session.closed for session in fake.opened)
    assert sleeps == []


def test_a_direct_route_over_httpx_leaves_the_environment_proxy_aside() -> None:
    scraper = WorkdayScraper(URL, proxy=A)
    scraper.fetch_engine = "httpx"

    async def clients() -> list[httpx.AsyncClient]:
        made = [scraper._listing_client(API, route) for route in (None, "")]
        for client in made:
            await client.aclose()
        return made  # type: ignore[return-value]

    own, direct = asyncio.run(clients())

    assert own.trust_env and not direct.trust_env


def test_a_transport_carries_every_request_alone() -> None:
    scraper = WorkdayScraper(URL, transport=httpx.MockTransport(lambda request: httpx.Response(200)))
    scraper.retry_routes = [B]

    assert scraper._listing_routes() == [None]


def test_a_direct_retry_route_stays_beside_an_unset_proxy() -> None:
    from ats_scrapers.scrapers.workday import WorkdayScraper

    scraper = WorkdayScraper("acme|wd1|External")
    scraper.retry_routes = ["", "http://b.test:1"]

    assert scraper._listing_routes() == [None, "", "http://b.test:1"]
