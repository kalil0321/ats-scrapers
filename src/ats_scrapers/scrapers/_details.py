"""Shared pieces of a per-job detail read (``get_details``)."""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING, Any

import httpx

from ats_scrapers.exceptions import DetailFetchError
from ats_scrapers.fetch import borrowed_transport, proxy_url_from_env

if TYPE_CHECKING:
    from ats_scrapers.models import Job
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


# Fields that describe the place in ``location``: kept from the caller only
# while the posting stays where it was.
_PLACE_FIELDS = frozenset({"country_iso", "region", "lat", "lon", "locations"})


def with_known(read: Job, job: Job) -> Job:
    """``read`` with the fields it left empty taken from ``job``, such as the
    caller's ``uuid`` or a date only the listing gives."""
    moved = read.location is not None and read.location != job.location
    missing = {
        name: copy.deepcopy(value)
        for name in type(job).model_fields
        if getattr(read, name) is None
        and (value := getattr(job, name)) is not None
        and not (moved and name in _PLACE_FIELDS)
    }
    return read.model_copy(update=missing) if missing else read


def sync_client(scraper: BaseScraper) -> httpx.Client:
    """A short-lived synchronous client on ``scraper``'s route: its transport
    (which must then be an ``httpx.BaseTransport``), else its proxy, else
    the proxy the environment names."""
    transport = scraper.transport
    if transport is not None:
        if not isinstance(transport, httpx.BaseTransport):
            raise TypeError(
                "get_details sends synchronous requests: the transport must also be "
                "an httpx.BaseTransport"
            )
        return httpx.Client(
            timeout=scraper.timeout,
            follow_redirects=True,
            transport=borrowed_transport(transport),
        )
    proxy = scraper.proxy if scraper.proxy is not None else proxy_url_from_env()
    return httpx.Client(
        timeout=scraper.timeout,
        follow_redirects=True,
        proxy=proxy or None,
        # An explicit "" is a direct route: HTTPS_PROXY and friends must not apply.
        trust_env=proxy != "",
    )


def _text(response: Any) -> str | None:
    try:
        text = response.text
    except Exception:  # a body in an encoding it does not declare
        return None
    return text if isinstance(text, str) and text else None
