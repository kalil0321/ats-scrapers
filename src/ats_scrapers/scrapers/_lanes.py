"""Reading a source through all of a scraper's addresses at once."""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
from typing import TYPE_CHECKING, Any, Self

if TYPE_CHECKING:
    from ats_scrapers.fetch import Fetcher
    from ats_scrapers.scrapers.base import BaseScraper


class Lanes:
    """A fetcher for each address of ``scraper``, its own and its
    ``retry_routes``, each sending ``per_address`` requests at once. A refused
    request goes out again through the next address. ``options`` are those of
    ``make_fetcher``."""

    def __init__(self, scraper: BaseScraper, per_address: int, **options: Any) -> None:
        self._scraper = scraper
        self._per_address = per_address
        self._options = options
        self._open = AsyncExitStack()
        self._free: asyncio.Queue[Fetcher] = asyncio.Queue()

    async def __aenter__(self) -> Self:
        addresses = [self._scraper.proxy, *(self._scraper.retry_routes or ())]
        await self._open.__aenter__()
        fetchers = [
            await self._open.enter_async_context(self._scraper.make_fetcher(
                proxy=address, routes=addresses[turn + 1:] + addresses[:turn], **self._options,
            ))
            for turn, address in enumerate(addresses)
        ]
        for fetcher in fetchers * self._per_address:
            self._free.put_nowait(fetcher)
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self._open.__aexit__(*exc)

    async def text(self, url: str, params: Any = None) -> str:
        fetcher = await self._free.get()
        try:
            return await fetcher.get_text(url, params=params)
        finally:
            self._free.put_nowait(fetcher)

    async def json(self, url: str, params: Any = None) -> Any:
        fetcher = await self._free.get()
        try:
            return await fetcher.get_json(url, params=params)
        finally:
            self._free.put_nowait(fetcher)
