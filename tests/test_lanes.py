from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from ats_scrapers.scrapers import MagnitScraper
from ats_scrapers.scrapers._lanes import Lanes

if TYPE_CHECKING:
    import pytest


def test_lanes_send_through_every_address_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    made: list[tuple[str | None, list[str | None]]] = []

    class Lane:
        async def __aenter__(self) -> Lane:
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

    def make(proxy: str | None, routes: list[str | None], **_: object) -> Lane:
        made.append((proxy, routes))
        return Lane()

    scraper = MagnitScraper(proxy="http://a")
    scraper.retry_routes = ["", "http://b"]
    monkeypatch.setattr(scraper, "make_fetcher", make)

    async def open_lanes() -> int:
        async with Lanes(scraper, 4) as opened:
            return opened._free.qsize()

    assert asyncio.run(open_lanes()) == 3 * 4
    assert made == [("http://a", ["", "http://b"]), ("", ["http://b", "http://a"]), ("http://b", ["http://a", ""])]
