"""Conditional listing reads: a board read again sends the validators of its
last read (``ETag``, ``Last-Modified``) and the server answers 304 Not
Modified, without a body, while the listing is unchanged.

Validators are a dict with ``etag`` and/or ``last_modified``, the header
values exactly as the server sent them (weak ETags included: a GET compares
them weakly).
"""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING, Any

from ats_scrapers.exceptions import NotModifiedError

if TYPE_CHECKING:
    from ats_scrapers.fetch import Fetcher, FetchResponse


def conditional_headers(validators: dict[str, str] | None) -> dict[str, str]:
    """The request headers that make a read conditional on ``validators``."""
    headers: dict[str, str] = {}
    if not validators:
        return headers
    if etag := validators.get("etag"):
        headers["If-None-Match"] = etag
    if last_modified := validators.get("last_modified"):
        headers["If-Modified-Since"] = last_modified
    return headers


def response_validators(response: FetchResponse) -> dict[str, str] | None:
    """The validators a full answer carries, ``None`` when it carries none."""
    headers = {name.lower(): value for name, value in response.headers.items()}
    found = {
        key: value
        for key, header in (("etag", "etag"), ("last_modified", "last-modified"))
        if (value := headers.get(header))
    }
    return found or None


def content_validators(content: Any) -> dict[str, str]:
    """Validators made of a listing's own JSON, for a server that sends none."""
    text = json.dumps(content, sort_keys=True, ensure_ascii=False)
    return {"etag": f'"sha256-{hashlib.sha256(text.encode()).hexdigest()}"'}


async def conditional_get(
    fetch: Fetcher,
    url: str,
    validators: dict[str, str] | None,
    *,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    handled: frozenset[int] | set[int] = frozenset(),
) -> FetchResponse:
    """GET ``url``, conditional on ``validators`` when given.

    Raises :class:`NotModifiedError` on 304; otherwise behaves as
    ``fetch.request("GET", url, ...)``.
    """
    conditions = conditional_headers(validators)
    if not conditions:
        return await fetch.request("GET", url, params=params, headers=headers, handled=handled)
    response = await fetch.request(
        "GET", url, params=params, headers={**(headers or {}), **conditions}, handled={*handled, 304},
    )
    if response.status_code == 304:
        raise NotModifiedError(f"{fetch.label}: {url} not modified since the last read")
    return response
