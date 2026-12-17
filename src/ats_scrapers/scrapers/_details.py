"""Shared pieces of a per-job detail read (``get_details``)."""

from __future__ import annotations

import copy
from contextlib import closing
from typing import TYPE_CHECKING, Any

import httpx

from ats_scrapers.exceptions import DetailFetchError
from ats_scrapers.fetch import borrowed_transport, client_options, cloak_options, proxy_url_from_env

if TYPE_CHECKING:
    from collections.abc import Collection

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


def is_challenge(response: httpx.Response) -> bool:
    """A challenge can keep the origin's status and body."""
    return (
        response.headers.get("cf-mitigated", "").strip().lower() == "challenge"
        or response.headers.get("x-amzn-waf-action", "").strip().lower() in {"challenge", "captcha"}
    )


def json_text(response: Any, key: str) -> str | None:
    """A non-empty string field of a JSON error body, such as its error code."""
    try:
        body = response.json()
    except ValueError:
        return None
    value = body.get(key) if isinstance(body, dict) else None
    return value.strip() if isinstance(value, str) and value.strip() else None


_PLACE_FIELDS = frozenset({"country_iso", "region", "lat", "lon", "locations"})
_ATTENDANCE_FIELDS = frozenset({"workplace_type", "is_remote"})
_PAY_FIELDS = frozenset({
    "salary_summary", "salary_min", "salary_max", "salary_currency", "salary_period", "compensation_components",
})


def stated_pay(read: Job) -> set[str]:
    """Pay fields supplied by a posting, including units without amounts."""
    return {name for name in _PAY_FIELDS if getattr(read, name) is not None}


def with_known(read: Job, job: Job, *, stated: Collection[str] = ()) -> Job:
    """``read`` with the fields it left empty taken from ``job``, such as the
    caller's ``uuid`` or a date only the listing gives. A stated field can
    be empty, for example when a new label has no canonical value."""
    stale = set(stated)
    if (read.location is None and "location" in stated) or (
        read.location is not None and read.location != job.location
    ):
        stale |= _PLACE_FIELDS | _ATTENDANCE_FIELDS
    if read.workplace_type is not None or read.is_remote is not None or stale & _ATTENDANCE_FIELDS:
        stale |= _ATTENDANCE_FIELDS
    pay = stale & _PAY_FIELDS
    if read.salary_summary is not None:
        pay.add("salary_summary")
    if ("salary_summary" in pay and read.salary_summary is None) or any(
        getattr(read, name) != getattr(job, name) for name in pay
    ):
        stale |= _PAY_FIELDS
    missing = {
        name: copy.deepcopy(value)
        for name in type(job).model_fields
        if getattr(read, name) is None
        and (value := getattr(job, name)) is not None
        and name not in stale
    }
    return read.model_copy(update=missing) if missing else read


def detail_request(
    scraper: BaseScraper,
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    follow_redirects: bool = True,
    connect_timeout: float | None = None,
    preserve_status: bool = False,
    use_httpcloak: bool = False,
) -> httpx.Response:
    """Send one detail request on ``scraper``'s route: its transport, else its
    address, else the address the environment names (``""`` is a direct route).
    Request headers override ``default_headers`` regardless of case.

    With ``preserve_status``, a failure reading a response raises
    ``DetailFetchError`` with its status. Transport errors propagate.

    An async-only transport belongs to the event loop it was made for (see
    ``BaseScraper.transport``), so this synchronous read never drives it: it
    uses the configured route instead. A scraper pinned to httpcloak sends
    through that client on its route.
    """
    merged = httpx.Headers(type(scraper).default_headers or {})
    merged.update(headers or {})
    if use_httpcloak:
        import httpcloak  # type: ignore[import-untyped]

        proxy = scraper.proxy if scraper.proxy is not None else proxy_url_from_env()
        route = cloak_options(proxy)
        route.update(allow_redirects=follow_redirects, retry=0)
        if "local_address" in route:
            with closing(httpcloak.Session(**route)) as session:
                answer = session.request(method, url, headers=dict(merged), timeout=scraper.timeout)
        else:
            answer = httpcloak.request(method, url, headers=dict(merged), timeout=scraper.timeout, **route)
        try:
            response = httpx.Response(answer.status_code, text=answer.text)
            for name, value in (getattr(answer, "headers", None) or {}).items():
                response.headers[name] = value if isinstance(value, str) else ", ".join(value)
            response.encoding = "utf-8"
            return response
        except Exception as exc:
            raise response_error(scraper.ats.value, url, answer, reason="an unreadable response") from exc

    transport = scraper.transport
    if isinstance(transport, httpx.BaseTransport):
        options: dict[str, Any] = {"transport": borrowed_transport(transport)}
    else:
        proxy = scraper.proxy if scraper.proxy is not None else proxy_url_from_env()
        options = client_options(proxy, sync=True)

    timeout: float | httpx.Timeout = scraper.timeout
    if connect_timeout is not None:
        timeout = httpx.Timeout(scraper.timeout, connect=connect_timeout)
    received: list[httpx.Response] = []
    if preserve_status:
        # HTTPX parses Location even with redirects off. Each hop has its own status.
        options["event_hooks"] = {"request": [lambda _: received.clear()], "response": [received.append]}
    try:
        with httpx.Client(
            timeout=timeout,
            follow_redirects=follow_redirects,
            **options,
        ) as client:
            return client.request(method, url, headers=merged)
    except Exception as exc:
        if not preserve_status:
            raise
        # A transport can raise for status before the response hook runs.
        failed = getattr(exc, "response", None)
        if failed is None and received:
            failed = received[-1]
        if failed is None:
            raise
        raise response_error(scraper.ats.value, url, failed, reason="an unreadable response") from exc


def _text(response: Any) -> str | None:
    try:
        text = response.text
    except Exception:  # a body in an encoding it does not declare
        return None
    return text if isinstance(text, str) and text else None
