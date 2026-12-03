"""Shared pieces of a per-job detail read (``get_details``)."""

from __future__ import annotations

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
    headers = {**(type(scraper).default_headers or {}), **(headers or {})} or None
    transport = scraper.transport
    if transport is not None and not isinstance(transport, httpx.BaseTransport):
        return scraper._run_sync(
            _async_request(scraper, transport, method, url, headers, follow_redirects)
        )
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
        return client.request(method, url, headers=headers)


async def _async_request(
    scraper: BaseScraper,
    transport: httpx.AsyncBaseTransport,
    method: str,
    url: str,
    headers: dict[str, str] | None,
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
