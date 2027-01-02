"""Shared HTTP fetch layer for all scrapers.

One place for the plumbing every scraper used to reimplement: retries
with exponential backoff and ``Retry-After``, status-code → exception
mapping, client lifecycle, default headers, proxy configuration, and
optional escalation to a TLS-impersonation engine when an ATS load
balancer blocks plain httpx.

Two engines behind one request-shaped interface:

- ``"httpx"`` (default): plain :class:`httpx.AsyncClient`. Right for
  the overwhelming majority of ATS APIs.
- ``"cloak"``: `httpcloak`, a TLS+h2-impersonation client whose
  fingerprint passes load balancers that 403/406-block httpx
  (Avature, JazzHR, Eightfold). Sync library, driven through
  ``asyncio.to_thread``.

Escalation is **declared, not automatic**: a scraper that knows its
ATS blocks httpx pins ``engine="cloak"``; one that only sometimes
gets blocked passes ``escalate=True`` to retry a 403/406 through
httpcloak once and stick with it for the rest of the fetcher's life.
Everything else stays on plain httpx so real errors surface instead
of being silently retried through a slower engine.

Browser-shaped fetching is deliberately *not* part of this interface:
a rendered-page workflow shares no request/response semantics with JSON
APIs. See :mod:`ats_scrapers.scrapers._cloakbrowser` for the scrapers
that drive a local browser and :class:`ats_scrapers.CloudBrowser` for
the remote browser a caller can hand to a scraper.

Usage::

    async with Fetcher(label="Greenhouse board acme") as fetch:
        payload = await fetch.get_json(url)

Testing: the httpx engine is mocked by ``pytest-httpx`` exactly like
direct httpx use. The module-level ``DEFAULT_RETRY_BASE_DELAY`` /
``DEFAULT_MAX_RETRY_DELAY`` are read at request time when the
constructor didn't pin values, so the test suite zeroes them once in
``conftest.py`` instead of per-scraper fixtures.
"""

from __future__ import annotations

import asyncio
import json as json_mod
import logging
import os
import socket
import ssl
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing
from http.cookiejar import CookieJar
from pathlib import Path
from types import TracebackType
from typing import Any, Literal, Self
from urllib.parse import urlparse
from urllib.request import getproxies

import httpx

from ats_scrapers.exceptions import CompanyNotFoundError, ScraperError

log = logging.getLogger(__name__)

Engine = Literal["httpx", "cloak"]


class MalformedJSONError(ScraperError, ValueError):
    """A 2xx response whose body is not valid JSON (WAF/maintenance HTML).

    Subclasses both :class:`ScraperError` (the documented scraper
    exception hierarchy) and ``ValueError`` (what ``json.loads`` and
    httpx's ``.json()`` historically raised), so best-effort wrappers
    written against either contract keep working.
    """


class RetryExhaustedError(ScraperError):
    """A retryable HTTP or network failure exhausted its attempt budget."""


# Total attempts per request (first try included). Module-level so the
# suite-wide conftest fixture can dial them down in one place; a
# Fetcher constructed with explicit values ignores these.
DEFAULT_RETRIES = 3
DEFAULT_RETRY_BASE_DELAY = 1.5
DEFAULT_MAX_RETRY_DELAY = 30.0
# A longer wait asked by ``Retry-After`` is not waited for on the address
# that was asked: the request moves to another, or fails at once and its
# caller reads it again through another address, or later (iCIMS boards asked
# for 30 minutes during an outage and held every slot of a run).
MAX_RETRY_AFTER = 60.0
DEFAULT_TIMEOUT = 30.0


def retry_after_seconds(headers: Any) -> float | None:
    """The seconds a numeric ``Retry-After`` asks to wait; None without one."""
    value = headers.get("Retry-After") or headers.get("retry-after")
    return float(value) if isinstance(value, str) and value.isdigit() else None


def retry_after_wait(headers: Any, fallback: float, failure: str) -> float:
    """The wait before trying again: what ``Retry-After`` asks, else ``fallback``.

    A wait past ``MAX_RETRY_AFTER`` raises :class:`RetryExhaustedError`, its
    message ``failure`` and the wait asked.
    """
    seconds = retry_after_seconds(headers)
    if seconds is None:
        return fallback
    if seconds > MAX_RETRY_AFTER:
        raise RetryExhaustedError(f"{failure} and asked to retry after {seconds:,.0f}s")
    return seconds


# Statuses that mean "try again": request timeouts, rate limits, and
# transient server errors. 403/406 are *not* here — they either
# escalate (when enabled) or fail loudly so a newly-blocking ATS is
# noticed.
_RETRYABLE_STATUSES = frozenset({408, 429}) | frozenset(range(500, 600))
_BLOCKED_STATUSES = frozenset({403, 406})
_X509_V_ERR_HOSTNAME_MISMATCH = 62
# The name does not exist, or (glibc) exists without an address.
_NO_ADDRESS_ERRNOS = frozenset(
    code
    for code in (socket.EAI_NONAME, getattr(socket, "EAI_NODATA", None))
    if code is not None
)
_DOES_NOT_RESOLVE = "does not resolve"


# Each thread's SSL contexts, by the variables they read. Loading the CA
# bundle takes about 30 ms of CPU, which httpx spends again for every client.
# Per thread: httpcore sets ALPN on the context for each connection it opens.
_thread_ssl = threading.local()


def _ssl_settings(trust_env: bool) -> tuple[str | None, ...]:
    """The variables an SSL context reads; ``ssl`` itself reads ``SSLKEYLOGFILE``."""
    return (
        (os.environ.get("SSL_CERT_FILE"), os.environ.get("SSL_CERT_DIR"))
        if trust_env
        else (None, None)
    ) + (os.environ.get("SSLKEYLOGFILE"),)


def _ssl_context(trust_env: bool) -> ssl.SSLContext:
    """The context httpx builds for a client with ``verify=True``, made once per
    thread, CA source and key log file."""
    key = _ssl_settings(trust_env)
    contexts: dict[tuple[str | None, ...], ssl.SSLContext] | None = getattr(
        _thread_ssl, "contexts", None
    )
    if contexts is None:
        contexts = _thread_ssl.contexts = {}
    context = contexts.get(key)
    if context is None:
        context = contexts[key] = httpx.create_ssl_context(verify=True, trust_env=trust_env)
    return context


def local_address(address: str | None) -> str | None:
    """The source IP of a local route, including any IPv6 colons."""
    if address is not None and address.startswith("local:"):
        return address.removeprefix("local:")
    return None


def route_proxy(address: str | None) -> str | None:
    """The proxy URL of a route, if it has one."""
    return None if local_address(address) is not None else address or None


def uses_proxy(address: str | None) -> bool:
    """Whether a failed lookup might be for a proxy rather than the target."""
    if address is not None:
        return route_proxy(address) is not None
    return any(
        os.environ.get(name)
        for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy")
    )


def proxy_url_from_env() -> str | None:
    """Resolve the proxy URL from the environment.

    ``ATS_SCRAPERS_PROXY`` takes a standard proxy URL
    (``http://user:pass@host:port``). The legacy ``PROXY`` var uses the
    ``http://host:port:user:pass`` form some residential proxy providers
    hand out (the same form the browser helpers parse) and is normalized
    here.
    """
    url = os.getenv("ATS_SCRAPERS_PROXY")
    if url:
        return url
    raw = os.getenv("PROXY")
    if not raw or local_address(raw) is not None:
        return raw or None
    rest = raw.replace("http://", "").replace("https://", "")
    parts = rest.split(":")
    if len(parts) != 4:
        log.warning("PROXY env var doesn't match host:port:user:pass shape; ignoring.")
        return None
    host, port, user, password = parts
    return f"http://{user}:{password}@{host}:{port}"


class _Unset:
    """No argument given."""


_UNSET = _Unset()


class Routes:
    """The addresses a scraper sends through, one at a time: ``own`` first,
    then ``others`` (proxy URLs, ``""`` for a direct connection, or
    ``local:<ip>`` for a direct connection from that address). ``own`` is
    ``None`` for the address the environment names.

    A refused or failed request moves every later request to the next address
    at once: a scraper's fetchers share one ``Routes``, so a move made by one
    holds for all of them. Thread-safe.
    """

    def __init__(self, label: str, own: str | None, others: Sequence[str] | None = None) -> None:
        self.label = label
        # ``""`` stays beside a ``None`` own: the environment may name a proxy.
        self.addresses: list[str | None] = [
            own, *(route for route in dict.fromkeys(others or ()) if route != own),
        ]
        self._in_use = 0
        self._lock = threading.Lock()

    def current(self) -> tuple[int, str | None]:
        """The place of the address in use, for :meth:`move_on`, and the address."""
        with self._lock:
            return self._in_use, self.addresses[self._in_use]

    def move_on(self, used: int, url: str, failure: str) -> bool:
        """Send later requests through the address after the one at ``used``;
        whether there is another. Requests refused together move them on once.
        ``failure`` is for the log."""
        if len(self.addresses) < 2:
            return False
        with self._lock:
            if self._in_use != used:
                return True
            self._in_use = (used + 1) % len(self.addresses)
        log.info("%s: %s %s, sent again through another address", self.label, url, failure)
        return True


def transport_options(address: str | None) -> dict[str, Any]:
    """Options for an httpx transport that makes its own connections."""
    local = local_address(address)
    if local is not None:
        return {"local_address": local, "trust_env": False, "verify": _ssl_context(False)}
    return {"proxy": address or None}


def client_options(
    address: str | None, *, sync: bool = False, trust_env: bool = True, **options: Any,
) -> dict[str, Any]:
    """Options for an httpx AsyncClient, or Client with ``sync=True``."""
    options["trust_env"] = trust_env and address != "" and local_address(address) is None
    if options.get("transport") is not None:
        return options
    connection = transport_options(address)
    if "local_address" in connection:
        # httpx leaves TLS and connection limits to an explicit transport.
        for name in ("verify", "limits"):
            if name in options:
                connection[name] = options.pop(name)
        transport = httpx.HTTPTransport if sync else httpx.AsyncHTTPTransport
        options["transport"] = transport(**connection)
        options["proxy"] = None
    else:
        options.update(connection)
        if "verify" not in options:
            options["verify"] = _ssl_context(options["trust_env"])
    return options


# Transports whose connections stay open for the next request, by process (a
# fork must not share a socket), source address and certificate settings.
_kept: dict[tuple[int, str | None, tuple[str | None, ...]], httpx.HTTPTransport] = {}
# One context for every thread, as in any client that threads share: the
# connections it opens all set the same ALPN on it.
_kept_ssl: dict[tuple[str | None, ...], ssl.SSLContext] = {}
_kept_lock = threading.Lock()
# An idle connection closes after five seconds, httpx's own default.
_KEPT_LIMITS = httpx.Limits(
    max_connections=None, max_keepalive_connections=100, keepalive_expiry=5.0,
)


def kept_connections(address: str | None) -> httpx.HTTPTransport | None:
    """The transport that direct requests from ``address`` share, for a page to
    be read without a new connection. None through a proxy, which can give each
    connection another address. It outlives every client: none may close it."""
    if route_proxy(address) or (address is None and any(map(getproxies().get, ("http", "https", "all")))):
        return None
    local = local_address(address)
    trust_env = address is None
    settings = _ssl_settings(trust_env)
    key = (os.getpid(), local, settings)
    with _kept_lock:
        transport = _kept.get(key)
        if transport is None:
            context = _kept_ssl.get(settings)
            if context is None:
                context = _kept_ssl[settings] = httpx.create_ssl_context(trust_env=trust_env)
            transport = _kept[key] = httpx.HTTPTransport(
                verify=context, trust_env=trust_env, local_address=local, limits=_KEPT_LIMITS,
            )
    return transport


def cloak_options(address: str | None) -> dict[str, Any]:
    """Connection options for an httpcloak session."""
    local = local_address(address)
    if local is not None:
        return {"local_address": local}
    return {"proxy": address} if address else {}


def cloak_request(
    method: Literal["GET", "POST"], url: str, address: str | None, *,
    follow_redirects: bool = True, **kwargs: Any,
) -> Any:
    """Send one request through httpcloak without keeping a session open."""
    import httpcloak  # type: ignore[import-untyped]

    options = cloak_options(address)
    if not follow_redirects:
        options["allow_redirects"] = False
    # Only Session accepts local_address. Redirects and retries are session settings.
    if "local_address" in options:
        if "retry" in kwargs:
            options["retry"] = kwargs.pop("retry")
        with closing(httpcloak.Session(**options)) as session:
            send = session.get if method == "GET" else session.post
            return send(url, **kwargs)
    send = httpcloak.get if method == "GET" else httpcloak.post
    return send(url, **options, **kwargs)


class FetchResponse:
    """Engine-independent response: status, text, headers, ``.json()``.

    ``json()`` raises :class:`ScraperError` (not a bare
    ``JSONDecodeError``) on malformed bodies, so a 200 that turns out
    to be a WAF/maintenance HTML page stays inside the scraper
    exception hierarchy callers are documented to handle.

    ``url`` is the address that answered, after redirects, when the
    engine reports it.
    """

    __slots__ = ("_context", "headers", "route", "status_code", "text", "url")

    def __init__(
        self,
        status_code: int,
        text: str,
        headers: dict[str, str],
        context: str | None = None,
        url: str | None = None,
    ) -> None:
        self.status_code = status_code
        self.text = text
        self.url = url
        self.headers = headers
        self._context = context
        # The place of the address it came through, for :meth:`Fetcher.rotate`.
        self.route = 0

    def json(self) -> Any:
        try:
            return json_mod.loads(self.text)
        except ValueError as exc:
            raise MalformedJSONError(
                f"{self._context or 'fetch'}: response is not valid JSON: {exc}"
            ) from exc


class Fetcher:
    """Request-shaped fetch with retries, error mapping, and engines.

    Parameters
    ----------
    label:
        Human-readable subject for error messages, e.g.
        ``"Greenhouse board acme"`` — produces
        ``CompanyNotFoundError("Greenhouse board acme not found")``.
    engine:
        ``"httpx"`` (default) or ``"cloak"`` (httpcloak TLS
        impersonation) — pin ``"cloak"`` when the ATS is known to
        block httpx.
    escalate:
        Retry a 403/406 through httpcloak once and keep using it for
        subsequent requests on this fetcher. Requires httpcloak to be
        installed; without it the original status raises.
    retries / retry_base_delay / max_retry_delay:
        Total attempts and exponential-backoff bounds. ``None`` (the
        default) reads the module-level ``DEFAULT_*`` at request time.
    proxy:
        Proxy URL or ``local:<ip>`` source address for both engines. ``None`` reads
        ``ATS_SCRAPERS_PROXY`` / legacy ``PROXY`` from the environment;
        ``""`` connects directly whatever those say.
    routes:
        Other addresses (see :class:`Routes`), or a
        :class:`Routes` shared with other fetchers (its own address then
        stands for ``proxy``). A request refused for the rate limit (429) or
        answered with a server error goes through the next one after the
        backoff, never a longer ``Retry-After``; one cut at the network moves
        at once. Later requests stay there. Ignored with a ``transport``.
    transport:
        An ``httpx.AsyncBaseTransport`` that sends every request instead
        of a direct connection or a proxy, e.g. one that forwards requests
        to another service. The fetcher never closes it, and never
        escalates to httpcloak, which cannot use it. Use it from the event
        loop it was made for.
    connect_timeout:
        Seconds to open a connection, when shorter than ``timeout``. A host
        that drops connections then costs this per attempt, not ``timeout``.
        The httpx engine only.
    pacer:
        A :class:`HostPacer` every attempt waits for, whatever address it
        goes through: a site's crawl delay holds for all of them together.
        It can be set on the fetcher after it was made.
    default_encoding:
        Encoding of a body whose response names no charset, or a function
        that picks it from the bytes. The httpx engine only.
    missing_host_not_found:
        Raise :class:`CompanyNotFoundError` when the host name does not
        resolve, or when the last attempt failed because the host presents
        a certificate for another name or sits behind a CDN that can no
        longer resolve its origin. A name that does not resolve is not
        retried: resolvers cache that answer. Only for scrapers whose host
        belongs to the tenant (its own subdomain or custom domain), where
        each means the board was taken down.
    """

    def __init__(
        self,
        *,
        label: str,
        timeout: float = DEFAULT_TIMEOUT,
        engine: Engine = "httpx",
        escalate: bool = False,
        headers: dict[str, str] | None = None,
        proxy: str | None = None,
        follow_redirects: bool = True,
        retries: int | None = None,
        retry_base_delay: float | None = None,
        max_retry_delay: float | None = None,
        missing_host_not_found: bool = False,
        transport: httpx.AsyncBaseTransport | None = None,
        connect_timeout: float | None = None,
        routes: Sequence[str] | Routes | None = None,
        pacer: HostPacer | None = None,
        default_encoding: str | Callable[[bytes], str] = "utf-8",
    ) -> None:
        if transport is not None and engine == "cloak":
            raise ValueError(f"{label}: the cloak engine cannot send through a transport")
        self.label = label
        self.timeout = timeout
        self.connect_timeout = connect_timeout
        self.engine: Engine = engine
        self.escalate = escalate
        self.headers = headers or {}
        self.follow_redirects = follow_redirects
        self._retries = retries
        self._retry_base_delay = retry_base_delay
        self._max_retry_delay = max_retry_delay
        self.missing_host_not_found = missing_host_not_found
        self.transport = transport
        self.pacer = pacer
        self.default_encoding = default_encoding
        # The proxy that stands for a ``None`` address of the routes.
        self._env_proxy = proxy_url_from_env()
        if transport is not None:
            self._routes = Routes(label, proxy)
        elif isinstance(routes, Routes):
            self._routes = routes
        else:
            own = proxy if proxy is not None else self._env_proxy
            self._routes = Routes(label, own, routes)
        # One client per address, opened on first use. They share one cookie
        # jar, its policy included: the session is the fetcher's, whatever
        # address a response came through.
        self._clients: dict[str | None, httpx.AsyncClient] = {}
        self._jar: CookieJar | None = None

    @property
    def proxy(self) -> str | None:
        """The current route, with an environment proxy resolved if set."""
        address = self._routes.current()[1]
        return self._env_proxy if address is None else address

    @proxy.setter
    def proxy(self, value: str | None) -> None:
        """Send every request through ``value`` alone; ``None`` here is no
        proxy of ours, while httpx still reads the standard variables."""
        self._env_proxy = None
        self._routes = Routes(self.label, value)

    @property
    def route(self) -> int:
        """The place of the address in use, for :meth:`rotate` after a request
        that raised."""
        return self._routes.current()[0]

    def rotate(self, url: str, failure: str, route: int | None = None) -> bool:
        """Send later requests through the next address; whether there is
        another. ``route`` is the :attr:`FetchResponse.route` of the refused
        response: once another request has moved them on, this one does not
        move them again. ``failure`` is for the log."""
        return self._routes.move_on(self.route if route is None else route, url, failure)

    def _uses_proxy(self, proxy: str | _Unset | None = _UNSET) -> bool:
        """Whether requests through ``proxy``, by default the address in use,
        go through a proxy, ours or one httpx reads from the standard
        environment variables, or through a given transport."""
        if isinstance(proxy, _Unset):
            proxy = self.proxy
        return self.transport is not None or uses_proxy(proxy)

    # --- lifecycle --------------------------------------------------------

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        clients, self._clients = list(self._clients.values()), {}
        for client in clients:
            await client.aclose()

    @property
    def cookies(self) -> httpx.Cookies:
        """Cookie jar of the underlying httpx client.

        Session-flow scrapers (e.g. Phenom's CSRF dance) seed cookies
        with an initial request on this fetcher and need to read them
        back; the jar persists for the fetcher's lifetime. Only
        meaningful on the httpx engine — the cloak engine is
        stateless per request.
        """
        return self._httpx_client().cookies

    def _httpx_client(self, proxy: str | _Unset | None = _UNSET) -> httpx.AsyncClient:
        """The client of ``proxy``, by default the address in use."""
        if isinstance(proxy, _Unset):
            proxy = self.proxy
        client = self._clients.get(proxy)
        if client is None:
            options = client_options(
                proxy,
                transport=borrowed_transport(self.transport) if self.transport is not None else None,
            )
            client = self._clients[proxy] = httpx.AsyncClient(
                timeout=(
                    httpx.Timeout(self.timeout, connect=self.connect_timeout)
                    if self.connect_timeout is not None
                    else self.timeout
                ),
                follow_redirects=self.follow_redirects,
                headers=self.headers or None,
                default_encoding=self.default_encoding,
                **options,
            )
            if self._jar is None:
                self._jar = client.cookies.jar
            else:
                client.cookies.jar = self._jar
        return client

    # --- public API -------------------------------------------------------

    async def get_json(self, url: str, **kwargs: Any) -> Any:
        return (await self.request("GET", url, **kwargs)).json()

    async def post_json(self, url: str, *, json: Any = None, **kwargs: Any) -> Any:
        return (await self.request("POST", url, json=json, **kwargs)).json()

    async def get_text(self, url: str, **kwargs: Any) -> str:
        return (await self.request("GET", url, **kwargs)).text

    async def request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        json: Any = None,
        handled: frozenset[int] | set[int] = frozenset(),
        gone: Callable[[FetchResponse], str | None] | None = None,
        into: Path | None = None,
    ) -> FetchResponse:
        """Perform one logical request with retries and error mapping.

        With ``into``, a successful response's body is written to that file
        and ``text`` is empty. The httpx engine writes it as it arrives, so
        a document of hundreds of MB never sits in memory whole.

        Status handling, in order:

        - ``gone`` names why an unsuccessful response shows the board is
          gone → :class:`CompanyNotFoundError` with that reason, unretried;
        - status in ``handled`` → returned to the caller unmapped
          (for provider quirks like "410 means empty board");
        - 200–299 → returned;
        - 404 → :class:`CompanyNotFoundError`;
        - 403/406 → escalate to httpcloak when enabled, else
          :class:`ScraperError`;
        - 429 / 5xx → retried after the backoff through the next of
          ``routes``; with none, after the backoff or a numeric
          ``Retry-After`` up to ``MAX_RETRY_AFTER``; :class:`ScraperError`
          after the last attempt, or with no other route a longer
          ``Retry-After``;
        - anything else → :class:`ScraperError`.

        Network errors are retried like 5xx.
        """
        retries = self._retries if self._retries is not None else DEFAULT_RETRIES
        base_delay = (
            self._retry_base_delay
            if self._retry_base_delay is not None
            else DEFAULT_RETRY_BASE_DELAY
        )
        max_delay = (
            self._max_retry_delay
            if self._max_retry_delay is not None
            else DEFAULT_MAX_RETRY_DELAY
        )

        last_error: str = "exhausted retries"
        for attempt in range(1, retries + 1):
            if self.pacer is not None:
                await self.pacer.wait(url)
            used, address = self._routes.current()
            proxy = self._env_proxy if address is None else address
            try:
                response = await self._perform(
                    method, url, params=params, headers=headers, json=json, into=into,
                    proxy=proxy,
                )
                response.route = used
            except ScraperError:
                raise
            except Exception as exc:  # network layer (httpx transport, cloak)
                last_error = str(exc)
                reason = (
                    _missing_host_reason(exc, via_proxy=self._uses_proxy(proxy))
                    if self.missing_host_not_found
                    else None
                )
                if reason and (reason == _DOES_NOT_RESOLVE or attempt == retries):
                    raise CompanyNotFoundError(
                        f"{self.label}: {urlparse(url).hostname} {reason}"
                    ) from exc
                if attempt == retries:
                    # The type tells a connection that never opened from one
                    # cut mid-answer; a timeout's own message is empty.
                    raise RetryExhaustedError(
                        f"{self.label}: {method} {url} failed after "
                        f"{retries} attempts: {type(exc).__name__}"
                        + (f": {exc}" if str(exc) else "")
                    ) from exc
                if not self.rotate(url, f"failed: {type(exc).__name__}", used):
                    await asyncio.sleep(min(base_delay * 2 ** (attempt - 1), max_delay))
                continue

            status = response.status_code
            if gone is not None and not 200 <= status < 300:
                reason = gone(response)
                if reason:
                    raise CompanyNotFoundError(f"{self.label}: {reason}")
            if status in handled:
                return response
            if 200 <= status < 300:
                return response
            if status == 404:
                raise CompanyNotFoundError(f"{self.label} not found")
            if status in _BLOCKED_STATUSES and self.engine == "httpx":
                if self.escalate and self.transport is None and _cloak_available():
                    log.info(
                        "%s: %s blocked httpx (%d) — escalating to httpcloak",
                        self.label, url, status,
                    )
                    self.engine = "cloak"
                    # httpcloak sends the User-Agent of the browser it imitates;
                    # any other one contradicts its TLS fingerprint.
                    self.headers = {
                        name: value
                        for name, value in self.headers.items()
                        if name.lower() != "user-agent"
                    }
                    # Restart the logical request with a fresh attempt
                    # budget: the cloak retry is promised regardless of
                    # how many httpx attempts were already spent (e.g.
                    # retries=1 blocked on the only attempt).
                    return await self.request(
                        method,
                        url,
                        params=params,
                        headers=headers,
                        json=json,
                        handled=handled,
                        gone=gone,
                        into=into,
                    )
                raise ScraperError(
                    f"{self.label}: {url} returned {status} — the load "
                    f"balancer is blocking plain HTTP clients"
                    + (
                        " (install httpcloak to enable escalation)"
                        if self.escalate
                        else ""
                    )
                )
            if status in _RETRYABLE_STATUSES:
                last_error = f"HTTP {status}"
                if attempt == retries:
                    if self.missing_host_not_found and _cdn_origin_missing(response):
                        raise CompanyNotFoundError(
                            f"{self.label}: {urlparse(url).hostname} has no "
                            f"origin left behind its CDN (DNS failure)"
                        )
                    raise RetryExhaustedError(
                        f"{self.label}: {url} returned {status} after "
                        f"{retries} attempts"
                    )
                backoff = min(base_delay * 2 ** (attempt - 1), max_delay)
                if self.rotate(url, f"returned {status}", used):
                    # Sent on at once, refused requests carry a site's rate
                    # limit to every address in turn.
                    await asyncio.sleep(backoff)
                    continue
                await asyncio.sleep(retry_after_wait(
                    response.headers, backoff, f"{self.label}: {url} returned {status}",
                ))
                continue
            raise ScraperError(f"{self.label}: {url} returned {status}")

        raise ScraperError(f"{self.label}: {method} {url} failed: {last_error}")

    # --- engines ----------------------------------------------------------

    async def _perform(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None,
        headers: dict[str, str] | None,
        json: Any,
        into: Path | None = None,
        proxy: str | _Unset | None = _UNSET,
    ) -> FetchResponse:
        """Send through ``proxy``, by default the address in use."""
        if isinstance(proxy, _Unset):
            proxy = self.proxy
        if self.engine == "cloak":
            cloaked, body = await asyncio.to_thread(
                self._cloak_request_sync, method, url, params, headers, json, into is not None,
                proxy,
            )
            # Written here, not in the thread: a cancelled request writes nothing.
            if into is not None and body is not None:
                into.write_bytes(body)
            return cloaked
        if into is not None:
            return await self._perform_into(
                method, url, params=params, headers=headers, json=json, into=into, proxy=proxy,
            )
        response = await self._httpx_client(proxy).request(
            method, url, params=params, headers=headers, json=json
        )
        return FetchResponse(
            response.status_code,
            response.text,
            dict(response.headers),
            context=f"{self.label}: {url}",
            url=str(response.url),
        )

    async def _perform_into(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None,
        headers: dict[str, str] | None,
        json: Any,
        into: Path,
        proxy: str | None,
    ) -> FetchResponse:
        async with self._httpx_client(proxy).stream(
            method, url, params=params, headers=headers, json=json
        ) as response:
            text = ""
            if 200 <= response.status_code < 300:
                with into.open("wb") as fh:
                    async for chunk in response.aiter_bytes():
                        fh.write(chunk)
            else:
                await response.aread()
                text = response.text
            return FetchResponse(
                response.status_code,
                text,
                dict(response.headers),
                context=f"{self.label}: {url}",
                url=str(response.url),
            )

    def _cloak_request_sync(
        self,
        method: str,
        url: str,
        params: dict[str, Any] | None,
        headers: dict[str, str] | None,
        json: Any,
        keep_body: bool = False,
        proxy: str | _Unset | None = _UNSET,
    ) -> tuple[FetchResponse, bytes | None]:
        """The response through ``proxy``, by default the address in use, and
        with ``keep_body`` the bytes of a successful one, whose ``text`` is
        then empty."""
        if isinstance(proxy, _Unset):
            proxy = self.proxy
        merged_headers = {**self.headers, **(headers or {})}
        kwargs: dict[str, Any] = {
            "params": params,
            "headers": merged_headers or None,
            "timeout": self.timeout,
            "follow_redirects": self.follow_redirects,
        }
        if method.upper() == "GET":
            response = cloak_request("GET", url, proxy, **kwargs)
        elif method.upper() == "POST":
            response = cloak_request("POST", url, proxy, json=json, **kwargs)
        else:
            raise ScraperError(
                f"{self.label}: cloak engine does not support {method}"
            )
        final_url = getattr(response, "url", None)
        # httpcloak lists every header's values.
        response_headers = {
            name: value if isinstance(value, str) else ", ".join(value)
            for name, value in (getattr(response, "headers", {}) or {}).items()
        }
        body: bytes | None = None
        if keep_body and 200 <= response.status_code < 300:
            content = getattr(response, "content", None)
            body = content if isinstance(content, bytes) else response.text.encode()
        return FetchResponse(
            response.status_code,
            "" if body is not None else response.text,
            response_headers,
            context=f"{self.label}: {url}",
            url=str(final_url) if final_url else None,
        ), body


class HostPacer:
    """Starts requests to one host at least ``1 / per_second`` seconds apart.

    One pacer can be shared by scrapers running at once, in threads or event
    loops of their own. ``key`` maps a host name to the group paced together,
    the host itself by default.
    """

    def __init__(self, per_second: float, *, key: Callable[[str], str] | None = None) -> None:
        if per_second <= 0:
            raise ValueError("per_second must be positive")
        self._interval = 1.0 / per_second
        # Groups a site asked to slow down, with their own interval.
        self._intervals: dict[str, float] = {}
        # Least interval of groups whose robots.txt asks for a crawl delay.
        self._floors: dict[str, float] = {}
        self._key = key or (lambda host: host)
        self._lock = threading.Lock()
        self._next_start: dict[str, float] = {}
        # Requests of each group waiting for a start.
        self._waiting: dict[str, int] = {}

    def _group(self, url: str) -> str:
        return self._key(urlparse(url).hostname or "")

    def expected_wait(self, url: str) -> float:
        """Seconds a request for ``url`` asking now would wait for its start:
        the time to the next free one, plus an interval per request already
        waiting. Takes no start."""
        group = self._group(url)
        with self._lock:
            now = time.monotonic()
            free = max(0.0, self._next_start.get(group, now) - now)
            return free + self._waiting.get(group, 0) * self._intervals.get(group, self._interval)

    def hold(self, url: str, seconds: float) -> None:
        """Start no request of ``url``'s group for ``seconds``, as when the
        site refuses it for a while: every caller sharing the pacer waits."""
        group = self._group(url)
        with self._lock:
            until = time.monotonic() + seconds
            if self._next_start.get(group, 0.0) < until:
                self._next_start[group] = until

    def slow(self, url: str, *, most: float = 8.0) -> None:
        """Space ``url``'s group twice as far apart, up to ``most`` times the
        pacer's interval, as a site that refused a request at this pace asks."""
        group = self._group(url)
        with self._lock:
            current = self._intervals.get(group, self._interval)
            self._intervals[group] = max(min(current * 2, self._interval * most), self._floors.get(group, 0.0))

    def space(self, url: str, seconds: float) -> None:
        """Start requests of ``url``'s group at least ``seconds`` apart for the
        rest of the run, as a site's robots.txt ``Crawl-delay`` asks."""
        group = self._group(url)
        with self._lock:
            self._floors[group] = max(self._floors.get(group, 0.0), seconds)
            self._intervals[group] = max(self._intervals.get(group, self._interval), seconds)

    def _queue(self, url: str, change: int) -> None:
        group = self._group(url)
        with self._lock:
            waiting = self._waiting.get(group, 0) + change
            if waiting:
                self._waiting[group] = waiting
            else:
                self._waiting.pop(group, None)

    def _start_now(self, url: str) -> float:
        """Take a start for ``url``'s group if one is free: 0, else the seconds to wait."""
        group = self._group(url)
        with self._lock:
            now = time.monotonic()
            next_start = self._next_start.get(group, now)
            if now >= next_start:
                self._next_start[group] = now + self._intervals.get(group, self._interval)
                return 0.0
            return next_start - now

    def _sleep_for(self, url: str, deadline: float | None, timeout: float | None) -> float:
        delay = self._start_now(url)
        if delay > 0 and deadline is not None and time.monotonic() + delay > deadline:
            raise TimeoutError(f"no start for {url} within {timeout:g}s")
        return delay

    async def wait(self, url: str, *, timeout: float | None = None) -> None:
        """Wait for a start; ``TimeoutError`` if none comes within ``timeout``."""
        deadline = None if timeout is None else time.monotonic() + timeout
        # A start is taken only once awake, so waiters held up by a busy loop
        # still start one interval apart.
        delay = self._sleep_for(url, deadline, timeout)
        if delay <= 0:
            return
        self._queue(url, 1)
        try:
            while delay > 0:
                await asyncio.sleep(delay)
                delay = self._sleep_for(url, deadline, timeout)
        finally:
            self._queue(url, -1)

    def wait_sync(self, url: str, *, timeout: float | None = None) -> None:
        deadline = None if timeout is None else time.monotonic() + timeout
        delay = self._sleep_for(url, deadline, timeout)
        if delay <= 0:
            return
        self._queue(url, 1)
        try:
            while delay > 0:
                time.sleep(delay)
                delay = self._sleep_for(url, deadline, timeout)
        finally:
            self._queue(url, -1)


class _BorrowedTransport(httpx.AsyncBaseTransport, httpx.BaseTransport):
    """A caller's transport, which the clients that send through it leave open."""

    def __init__(self, transport: httpx.AsyncBaseTransport | httpx.BaseTransport) -> None:
        self._transport = transport

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if not isinstance(self._transport, httpx.AsyncBaseTransport):
            raise TypeError("this transport only sends synchronous requests")
        return await self._transport.handle_async_request(request)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if not isinstance(self._transport, httpx.BaseTransport):
            raise TypeError("this transport only sends asynchronous requests")
        return self._transport.handle_request(request)

    async def aclose(self) -> None:
        return None

    def close(self) -> None:
        return None


def borrowed_transport(
    transport: httpx.AsyncBaseTransport | httpx.BaseTransport,
) -> _BorrowedTransport:
    """``transport`` for an httpx client that must not close it.

    A client closes its transport when it closes. A transport shared by
    several scrapers, or reused after one fetch, has to outlive them.
    """
    return _BorrowedTransport(transport)


def _missing_host_reason(exc: BaseException, *, via_proxy: bool) -> str | None:
    """Why a connection error shows the host serves nothing under its name.

    Hosting platforms answer a domain they dropped with their default
    certificate, so a name mismatch means the same as a name that no
    longer resolves. An expired certificate is not treated as gone.
    Through a proxy, a failed lookup may be the proxy's own name, so only
    the certificate, which the tenant host presents end to end, counts.
    """
    for current in _causes(exc):
        if isinstance(current, socket.gaierror):
            if current.errno in _NO_ADDRESS_ERRNOS and not via_proxy:
                return _DOES_NOT_RESOLVE
            return None
        if isinstance(current, ssl.SSLCertVerificationError):
            if current.verify_code == _X509_V_ERR_HOSTNAME_MISMATCH:
                return "presents a certificate for another name"
            return None
    return None


def certificate_error(exc: BaseException) -> ssl.SSLCertVerificationError | None:
    """The certificate check that made a request fail, if one did."""
    for current in _causes(exc):
        if isinstance(current, ssl.SSLCertVerificationError):
            return current
    return None


def _causes(exc: BaseException) -> Iterator[BaseException]:
    """``exc`` and the exceptions it was raised from, outermost first."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def _cdn_origin_missing(response: FetchResponse) -> bool:
    """Akamai's answer when the origin name behind a host no longer resolves."""
    return response.status_code == 503 and (
        "Service Unavailable - DNS failure" in response.text
    )


def _cloak_available() -> bool:
    try:
        import httpcloak  # noqa: F401
    except ImportError:
        return False
    return True
