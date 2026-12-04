"""Shared pieces of a per-job detail read (``get_details``)."""

from __future__ import annotations

import asyncio
import threading
import weakref
from typing import TYPE_CHECKING, Any

import httpx

from ats_scrapers.exceptions import DetailFetchError
from ats_scrapers.fetch import borrowed_transport, proxy_url_from_env

if TYPE_CHECKING:
    from ats_scrapers.scrapers.base import BaseScraper


def response_error(
    source: str,
    url: str,
    response: Any,
    *,
    reason: str | None = None,
    error_code: str | None = None,
) -> DetailFetchError:
    """A detail answer that is not the posting: its status, the start of its
    body and the source's error code, for the caller to tell a closed posting
    from a blocked or failed request."""
    return DetailFetchError(
        f"{source} detail returned {reason or response.status_code} for {url}",
        status_code=response.status_code,
        url=url,
        body=_text(response),
        error_code=error_code,
    )


def transport_error(source: str, url: str, exc: BaseException) -> DetailFetchError:
    """A detail request that got no answer. Raise it ``from exc``."""
    return DetailFetchError(f"{source} detail fetch failed: {url}: {exc}", status_code=None, url=url)


def json_text(response: Any, key: str) -> str | None:
    """A non-empty string field of a JSON error body, such as its error code."""
    try:
        body = response.json()
    except ValueError:
        return None
    value = body.get(key) if isinstance(body, dict) else None
    return value.strip() if isinstance(value, str) and value.strip() else None


def detail_request(
    scraper: BaseScraper,
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    follow_redirects: bool = True,
) -> httpx.Response:
    """Send one detail request on ``scraper``'s route: its transport, sync or
    async, else its proxy, else the proxy the environment names (``""`` is a
    direct route). The scraper's ``default_headers`` go with it, ``headers``
    over them. Raises ``httpx.HTTPError`` when no answer came."""
    merged = httpx.Headers(type(scraper).default_headers or {})
    merged.update(headers or {})  # case-insensitive: an override replaces its default
    transport = scraper.transport
    if transport is not None and not isinstance(transport, httpx.BaseTransport):
        request = _async_request(scraper, transport, method, url, merged, follow_redirects)
        loop = _transport_loop(transport)
        if loop is None:
            return scraper._run_sync(request)
        return asyncio.run_coroutine_threadsafe(request, loop).result()
    if transport is not None:
        client = httpx.Client(
            timeout=scraper.timeout,
            follow_redirects=follow_redirects,
            transport=borrowed_transport(transport),
        )
    else:
        proxy = scraper.proxy if scraper.proxy is not None else proxy_url_from_env()
        client = httpx.Client(
            timeout=scraper.timeout,
            follow_redirects=follow_redirects,
            proxy=proxy or None,
            # An explicit "" is a direct route: HTTPS_PROXY and friends must not apply.
            trust_env=proxy != "",
        )
    with client:
        return client.request(method, url, headers=merged)


_LOOPS: weakref.WeakKeyDictionary[httpx.AsyncBaseTransport, asyncio.AbstractEventLoop] = (
    weakref.WeakKeyDictionary()
)
_LOOPS_LOCK = threading.Lock()


def _transport_loop(transport: httpx.AsyncBaseTransport) -> asyncio.AbstractEventLoop | None:
    """The event loop that drives ``transport`` for detail reads, one per
    transport, so the connections it keeps always meet the loop they were
    opened on. ``None`` for a transport that cannot be referenced weakly."""
    with _LOOPS_LOCK:
        loop = _LOOPS.get(transport)
        if loop is not None:
            return loop
        loop = asyncio.new_event_loop()
        try:
            _LOOPS[transport] = loop
        except TypeError:
            loop.close()
            return None

        def drive() -> None:
            loop.run_forever()
            loop.close()

        threading.Thread(target=drive, name="detail-reads", daemon=True).start()
        weakref.finalize(transport, loop.call_soon_threadsafe, loop.stop)
        return loop


async def _async_request(
    scraper: BaseScraper,
    transport: httpx.AsyncBaseTransport,
    method: str,
    url: str,
    headers: httpx.Headers,
    follow_redirects: bool,
) -> httpx.Response:
    async with httpx.AsyncClient(
        timeout=scraper.timeout,
        follow_redirects=follow_redirects,
        transport=borrowed_transport(transport),
    ) as client:
        return await client.request(method, url, headers=headers)


def _text(response: Any) -> str | None:
    try:
        text = response.text
    except Exception:  # a body in an encoding it does not declare
        return None
    return text if isinstance(text, str) and text else None
