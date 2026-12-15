"""The addresses a scraper that builds its own httpx clients sends through:
its own first, then each of its ``retry_routes``. A refused or failed request
moves to the next at once, and later requests stay there, as ``routes`` of
:class:`ats_scrapers.fetch.Fetcher` does for a fetcher's requests."""

from __future__ import annotations

from typing import TYPE_CHECKING, Self

from ats_scrapers.fetch import Routes, client_options

if TYPE_CHECKING:
    from collections.abc import Callable

    import httpx

__all__ = ["AsyncClients", "Routes", "client_options"]


class AsyncClients:
    """One client per address of ``routes``, made by ``build`` when first used
    and closed on leaving the ``async with``."""

    def __init__(self, routes: Routes, build: Callable[[str | None], httpx.AsyncClient]) -> None:
        self.routes = routes
        self._build = build
        self._clients: dict[str | None, httpx.AsyncClient] = {}

    def current(self) -> tuple[int, httpx.AsyncClient]:
        """The place of the address in use, for :meth:`move_on`, and its client."""
        used, address = self.routes.current()
        client = self._clients.get(address)
        if client is None:
            client = self._clients[address] = self._build(address)
        return used, client

    def move_on(self, used: int, url: str, failure: str) -> bool:
        return self.routes.move_on(used, url, failure)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        clients, self._clients = list(self._clients.values()), {}
        for client in clients:
            await client.aclose()
