"""A site whose every answer comes from a function of the path and query."""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit

import httpx

if TYPE_CHECKING:
    from collections.abc import Callable

    from ats_scrapers.models import Job
    from ats_scrapers.scrapers.base import BaseScraper


class FakeSite:
    """``answer`` returns a page's text, its JSON, or None for a 404."""

    def __init__(self, answer: Callable[[str, dict[str, str]], Any]) -> None:
        self.answer = answer
        self.requests: list[tuple[str, dict[str, str]]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        parts = urlsplit(str(request.url))
        query = {key: values[0] for key, values in parse_qs(parts.query).items()}
        self.requests.append((parts.path, query))
        body = self.answer(parts.path, query)
        if body is None:
            return httpx.Response(404)
        return httpx.Response(200, text=body if isinstance(body, str) else json.dumps(body))


def read(scraper: BaseScraper, site: FakeSite) -> list[Job]:
    scraper.transport = httpx.MockTransport(site)
    return asyncio.run(scraper.afetch())
