"""Shared helpers for ``cloakbrowser``-backed scrapers.

``cloakbrowser`` is a stealth-patched Chromium fork that ships its own
binary and bypasses every fingerprint check (Akamai, Cloudflare bot
manager, PerimeterX, …). Drop-in Playwright API: same ``page.goto`` /
``page.evaluate`` / ``page.mouse`` surface, just imported from
``cloakbrowser`` instead of ``playwright``. The library auto-downloads
the patched Chromium on first ``launch()`` and caches it under
``~/.cloakbrowser`` — no separate ``playwright install`` step.

Two scrapers use cloakbrowser today:

  - ``tesla.py``: Akamai is aggressive on ``tesla.com``. Even
    Browserbase Sessions over residential proxies return 403/429.
    cloakbrowser + ``humanize=True`` + a behavioural warm-up clears
    the bot manager. From a datacenter IP the warm-up is still
    rate-limited so we route through a residential proxy
    when ``PROXY`` is set; on a residential machine ``PROXY`` is
    typically unset and the warm-up alone suffices.

  - ``meta.py``: GraphQL-driven SPA that needs a real browser to
    issue ``fb_dtsg`` tokens. cloakbrowser handles the cookie
    initialisation transparently; ``humanize`` is optional but
    cheap, so we keep it on for parity with the Tesla path.

When ``cloakbrowser`` isn't installed, the scraper logs a warning and
returns ``[]``.

:class:`CloakPages` keeps one browser for many pages read one at a time,
such as the career sites jobs.cz postings move to (``jobs_cz.py``).
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

import httpx

from ats_scrapers.cloud_browser import CloakBrowserBrowser, PageStatusError, RenderedPage
from ats_scrapers.exceptions import ScraperError
from ats_scrapers.fetch import HostPacer, local_address

if TYPE_CHECKING:
    from collections.abc import Callable

log = logging.getLogger(__name__)

# Keep the binary the pinned wrapper ships with: a background update could
# switch to a newer build that requires a license key.
os.environ.setdefault("CLOAKBROWSER_AUTO_UPDATE", "false")


def is_enabled() -> bool:
    """Return True if cloakbrowser is importable.

    Treated as the on/off switch for cloakbrowser-backed scrapers —
    when the public library is installed without the ``scrapers``
    extra, this returns ``False`` and the scrapers no-op.
    """
    try:
        import cloakbrowser  # noqa: F401
    except ImportError:
        return False
    return True


def require_cloakbrowser() -> None:
    """Raise :class:`ScraperError` with a clear install hint when
    cloakbrowser isn't available. Use after :func:`is_enabled` has
    been checked (the caller decides whether the absence is fatal)."""
    try:
        import cloakbrowser  # noqa: F401
    except ImportError as exc:
        raise ScraperError(
            "cloakbrowser is required for Tesla / Meta scrapers. "
            "Install with `pip install ats-scrapers[scrapers]`."
        ) from exc


def warn_disabled(scraper_name: str) -> None:
    """Log a one-line warning the operator will see in the pipeline
    log when a scraper is skipped because cloakbrowser is missing."""
    log.warning(
        "%s: browser required — install cloakbrowser "
        "(`pip install ats-scrapers[scrapers]`) to enable. Skipping.",
        scraper_name,
    )


def proxy_from_env() -> dict[str, Any] | None:
    """Parse the ``PROXY`` env var into the dict shape cloakbrowser /
    Playwright accept under ``launch(proxy=...)``.

    ``PROXY`` uses the ``http://host:port:user:pass`` form some
    residential proxy providers hand out, the same form
    :func:`ats_scrapers.fetch.proxy_url_from_env` reads. Returns
    ``None`` when no env var is set so the caller passes it straight
    through without a branch.

    From a datacenter address it keeps Tesla's first ``cua-api`` call
    from being rate-limited. On a residential machine ``PROXY`` is
    typically unset and cloakbrowser warms up directly.
    """
    raw = os.getenv("PROXY")
    if not raw or local_address(raw) is not None:
        return None
    rest = raw.replace("http://", "").replace("https://", "")
    parts = rest.split(":")
    if len(parts) != 4:
        log.warning(
            "PROXY env var doesn't match host:port:user:pass shape; "
            "ignoring.",
        )
        return None
    host, port, user, password = parts
    return {
        "server": f"http://{host}:{port}",
        "username": user,
        "password": password,
    }


class _Scripts:
    """Scripts fetched for pages, shared by every :class:`CloakPages` of the
    process: routing turns the browsers' own cache off."""

    #: Bytes kept; past it, scripts are fetched each time.
    LIMIT = 128 * 1024 * 1024

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._kept: dict[str, tuple[int, dict[str, str], bytes]] = {}
        self._size = 0

    def get(self, url: str) -> tuple[int, dict[str, str], bytes] | None:
        return self._kept.get(url)

    def keep(self, url: str, script: tuple[int, dict[str, str], bytes]) -> None:
        with self._lock:
            if url not in self._kept and self._size + len(script[2]) <= self.LIMIT:
                self._kept[url] = script
                self._size += len(script[2])


_SCRIPTS = _Scripts()
#: Answers that mean the site refuses this address.
_REFUSALS = frozenset({403, 429})


class CloakPages:
    """Pages rendered one after another in one
    :class:`~ats_scrapers.cloud_browser.CloakBrowserBrowser`, whose own thread
    serves any thread and event loop: sync ``get_description`` calls share it.

    Only documents, scripts and data requests to ``hosts`` (and their
    subdomains) go out, and ``refuse`` turns away more. A script is fetched
    once per process, through ``proxy`` too. Page starts are ``spacing``
    seconds apart, ``pages`` at once at most, and each request a page sends
    waits for ``pacer``, then is turned away while ``resting()`` is true.
    ``refused(status)`` is called as soon as a request is refused.
    """

    _SENT_TYPES = frozenset({"document", "script", "xhr", "fetch"})

    def __init__(
        self,
        *,
        hosts: tuple[str, ...],
        proxy: str | None = None,
        pages: int = 1,
        spacing: float = 0.0,
        timeout: float = 30.0,
        refuse: Callable[[Any], bool] | None = None,
        pacer: HostPacer | None = None,
        resting: Callable[[], bool] | None = None,
        refused: Callable[[int], None] | None = None,
    ) -> None:
        self.browser = CloakBrowserBrowser(proxy, timeout=timeout)
        self.pacer = pacer
        self.resting = resting
        self.on_refused = refused
        self.hosts = hosts
        self.pages = max(1, pages)
        self.spacing = spacing
        self.timeout = timeout
        self.refuse = refuse
        self._scripts = _SCRIPTS
        # Used on the browser's loop only.
        self._slots: asyncio.Semaphore | None = None
        self._next_start = 0.0

    async def render(self, url: str, ready: str, *, html: str | None = None) -> RenderedPage:
        """``url`` once the JavaScript function ``ready`` returns true in it.
        ``html``: the page as already read, run instead of loading it again.
        Raises :class:`ScraperError` when the page answers an HTTP error,
        ``ready`` stays false for ``timeout`` seconds or a request of the page
        fails or answers a server error, and :class:`PageStatusError` when the
        page or one of its requests is refused (403, 429): the page may then
        show an error as its content."""
        return await self.browser.run_page(lambda page: self._render(page, url, ready, html))

    def close(self) -> None:
        self.browser.close()

    async def _render(self, page: Any, url: str, ready: str, html: str | None) -> RenderedPage:
        if self._slots is None:
            self._slots = asyncio.Semaphore(self.pages)
        async with self._slots:
            wait = self._next_start - time.monotonic()
            self._next_start = time.monotonic() + max(wait, 0) + self.spacing
            if wait > 0:
                await asyncio.sleep(wait)

            # Requests the route turned away, by identity: Playwright passes the
            # same object to the route and to the page's events.
            turned_away: set[int] = set()

            async def route(route: Any) -> None:
                await self._route(route, url, html, turned_away)

            refused: list[int] = []
            refusal = asyncio.Event()
            failed: list[str] = []
            # A data request's server error can render as a message in the page.
            server_errors: list[str] = []

            def answered(answer: Any) -> None:
                if answer.status in _REFUSALS:
                    refused.append(answer.status)
                    refusal.set()
                    if self.on_refused is not None:
                        self.on_refused(answer.status)
                elif answer.status >= 500:
                    server_errors.append(f"{answer.url} answered {answer.status}")

            page.on("response", answered)
            # A request the page cancelled itself does not count.
            page.on("requestfailed", lambda request: (
                failed.append(request.url)
                if id(request) not in turned_away
                and "ERR_ABORTED" not in str(request.failure)
                else None
            ))
            await page.route("**/*", route)
            response = await page.goto(url, wait_until="domcontentloaded", timeout=self.timeout * 1000)
            if response is not None and response.status >= 400:
                raise PageStatusError(
                    f"cloakbrowser: answered {response.status} for {url}", status=response.status,
                )
            try:
                await self._ready_or_refused(page, ready, refusal)
            except Exception as exc:
                if not (refused or failed or server_errors):
                    raise ScraperError(f"cloakbrowser: {url} did not render: {exc}") from exc
            if refused:
                raise PageStatusError(
                    f"cloakbrowser: a request of {url} answered {refused[0]}", status=refused[0],
                )
            if failed:
                raise ScraperError(f"cloakbrowser: a request of {url} failed: {failed[0]}")
            if server_errors:
                raise ScraperError(f"cloakbrowser: a request of {url}: {server_errors[0]}")
            return RenderedPage(html=await page.content(), url=page.url)

    async def _ready_or_refused(self, page: Any, ready: str, refusal: asyncio.Event) -> None:
        """Until ``ready`` is true in ``page``, or a request of it is refused."""
        rendered = asyncio.ensure_future(page.wait_for_function(ready, timeout=self.timeout * 1000))
        stop = asyncio.ensure_future(refusal.wait())
        try:
            await asyncio.wait({rendered, stop}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            stop.cancel()
            if not rendered.done():
                rendered.cancel()
                await asyncio.gather(rendered, return_exceptions=True)
        if not rendered.cancelled():
            rendered.result()

    async def _route(
        self, route: Any, url: str, html: str | None, turned_away: set[int],
    ) -> None:
        request = route.request
        host = (urlparse(request.url).hostname or "").lower()
        if (
            request.resource_type not in self._SENT_TYPES
            or not any(host == name or host.endswith(f".{name}") for name in self.hosts)
            or (self.refuse is not None and self.refuse(request))
        ):
            turned_away.add(id(request))
            await route.abort()
            return
        if html is not None and request.resource_type == "document" and request.url == url:
            await route.fulfill(status=200, content_type="text/html; charset=utf-8", body=html)
            return
        if request.resource_type != "script" or request.method != "GET":
            if self.pacer is not None:
                await self.pacer.wait(request.url)
            if self.resting is not None and self.resting():
                await route.abort()
                return
            await route.continue_()
            return
        kept = self._scripts.get(request.url)
        if kept is None:
            try:
                kept = await self._fetch_script(request)
            except httpx.HTTPError:
                await route.abort()
                return
            if kept[0] == 200:
                self._scripts.keep(request.url, kept)
        status, headers, body = kept
        await route.fulfill(status=status, headers=headers, body=body)

    async def _fetch_script(self, request: Any) -> tuple[int, dict[str, str], bytes]:
        # Through the browser's proxy: Playwright's own fetch would leave from
        # this machine's address.
        sent = {
            name: value for name, value in request.headers.items()
            if name.lower() in ("user-agent", "accept", "accept-language", "referer")
        }
        if self.pacer is not None:
            await self.pacer.wait(request.url)
        if self.resting is not None and self.resting():
            raise httpx.RequestError(f"{request.url}: the sites rest", request=None)
        async with httpx.AsyncClient(
            proxy=self.browser.proxy, follow_redirects=True, timeout=self.timeout,
        ) as client:
            response = await client.get(request.url, headers=sent)
        # The body comes decoded: its encoding and length headers would lie.
        headers = {
            name: value for name, value in response.headers.items()
            if name.lower() in ("content-type", "access-control-allow-origin")
        }
        return response.status_code, headers, response.content
