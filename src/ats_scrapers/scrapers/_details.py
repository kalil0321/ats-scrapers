"""Shared pieces of a per-job detail read (``get_details``)."""

from __future__ import annotations

import contextlib
import copy
import socket
from typing import TYPE_CHECKING, Any

import httpx

from ats_scrapers.exceptions import DetailFetchError
from ats_scrapers.fetch import (
    borrowed_transport,
    client_options,
    kept_connections,
    proxy_url_from_env,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterator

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


class _LastRequest:
    """Follows httpcore's trace for whether the last request sent went out on a
    connection that an earlier one had opened."""

    def __init__(self) -> None:
        self._connected = False
        self.on_kept_connection = False

    def __call__(self, event: str, _info: Any) -> None:
        if event == "connection.connect_tcp.started":
            self._connected, self.on_kept_connection = True, False
        elif event == "http11.send_request_headers.started":
            self.on_kept_connection = not self._connected
            self._connected = False


class _LastStream(httpx.SyncByteStream):
    """The body of the last answer on a connection, which ends with it.

    The pool closes a connection that has ended instead of giving it to the next
    request. It gets this one back in ``close``, so no other request holds it yet.
    """

    def __init__(self, stream: httpx.SyncByteStream, connection: socket.socket) -> None:
        self._stream = stream
        self._connection = connection

    def __iter__(self) -> Iterator[bytes]:
        yield from self._stream

    def close(self) -> None:
        with contextlib.suppress(OSError):
            socket.socket.shutdown(self._connection, socket.SHUT_RDWR)
        self._stream.close()


class _KeptTransport(httpx.BaseTransport):
    """Sends on shared connections, which a client leaves open when it closes.
    Some sites judge a connection once: one they refuse is not used again."""

    def __init__(self, transport: httpx.HTTPTransport) -> None:
        self._transport = transport

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        response = self._transport.handle_request(request)
        if (response.status_code < 400 or response.status_code in (404, 410)) and not is_challenge(response):
            return response
        network = response.extensions.get("network_stream")
        connection = network.get_extra_info("socket") if network is not None else None
        if connection is not None and isinstance(response.stream, httpx.SyncByteStream):
            response.stream = _LastStream(response.stream, connection)
        return response


def detail_request(
    scraper: BaseScraper,
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    follow_redirects: bool = True,
    connect_timeout: float | None = None,
    preserve_status: bool = False,
    send: Callable[[httpx.Request, str | None, bool], httpx.Response] | None = None,
) -> httpx.Response:
    """Send one detail request using the synchronous transport or configured route.
    Request headers override ``default_headers`` regardless of case.

    With ``preserve_status``, a failure reading a response raises
    ``DetailFetchError`` with its status. Transport errors propagate.

    An explicit ``send`` handles the request, route and redirect policy.
    Async-only transports stay on the event loop that owns them.

    Direct GETs of a scraper with ``keeps_detail_connections`` share their
    connections. One the server closed in the meantime fails as it is used: the
    request is then sent again on a new one.
    """
    kept: httpx.HTTPTransport | None = None
    merged = httpx.Headers(type(scraper).default_headers or {})
    merged.update(headers or {})
    transport = scraper.transport
    if send is None and isinstance(transport, httpx.BaseTransport):
        options: dict[str, Any] = {"transport": borrowed_transport(transport)}
    else:
        proxy = scraper.proxy if scraper.proxy is not None else proxy_url_from_env()
        if send is not None:
            return send(httpx.Request(method, url, headers=merged), proxy, follow_redirects)
        if method == "GET" and scraper.keeps_detail_connections:
            kept = kept_connections(proxy)
        options = client_options(
            proxy, sync=True, transport=None if kept is None else _KeptTransport(kept),
        )

    timeout: float | httpx.Timeout = scraper.timeout
    if connect_timeout is not None:
        timeout = httpx.Timeout(scraper.timeout, connect=connect_timeout)
    received: list[httpx.Response] = []
    if preserve_status:
        # HTTPX parses Location even with redirects off. Each hop has its own status.
        hooks = {"request": [lambda _: received.clear()], "response": [received.append]}
    else:
        hooks = {}

    def ask(options: dict[str, Any], **request: Any) -> httpx.Response:
        with httpx.Client(
            timeout=timeout,
            follow_redirects=follow_redirects,
            event_hooks=hooks,
            **options,
        ) as client:
            return client.request(method, url, headers=merged, **request)

    try:
        if kept is None:
            return ask(options)
        last = _LastRequest()
        try:
            return ask(options, extensions={"trace": last})
        except (httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError):
            if not last.on_kept_connection:
                raise
            return ask(client_options(proxy, sync=True))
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


def httpcloak_response(
    source: str, request: httpx.Request, answer: Any, *, binary: bool = False,
) -> httpx.Response:
    """Keep the original bytes for JSON and the client's decoded text for HTML."""
    try:
        if binary:
            content = getattr(answer, "content", None)
            return httpx.Response(
                answer.status_code, request=request,
                content=content if isinstance(content, bytes) else answer.text,
            )
        response = httpx.Response(answer.status_code, request=request, text=answer.text)
        for name, value in (getattr(answer, "headers", None) or {}).items():
            response.headers[name] = value if isinstance(value, str) else ", ".join(value)
        response.encoding = "utf-8"
        return response
    except Exception as exc:
        raise response_error(source, str(request.url), answer, reason="an unreadable response") from exc


def _text(response: Any) -> str | None:
    try:
        text = response.text
    except Exception:  # a body in an encoding it does not declare
        return None
    return text if isinstance(text, str) and text else None
