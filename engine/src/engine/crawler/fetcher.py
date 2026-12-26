"""HTTP with manners: robots.txt, a real User-Agent, rate limiting and retries.

Pages are fetched with plain HTTP where that is enough and in Chromium where it
is not (see `RenderPolicy`). Nothing here is specific to one site.

Every request a crawl makes to a host — the robots.txt check, a rendered page,
a downloaded file — waits its turn on one `HostRateLimiter`, created when the
Fetcher starts. Nothing reaches a server around it.

A URL that is not fetched comes back as a `Skip` naming the reason, never as a
bare None, so the run can record why it is missing.

TEAM A OWNS THIS FILE.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx
from bs4 import UnicodeDammit
from crawl4ai import (
    AsyncWebCrawler,
    BrowserConfig,
    CacheMode,
    CrawlerRunConfig,
)

from engine.contracts.documents import RawAsset, RawPage
from engine.crawler import page_checks, skips
from engine.crawler.discover import discover
from engine.crawler.render import RenderPolicy, Requests, block_heavy_resources, interact
from engine.crawler.skips import Skip

log = logging.getLogger(__name__)

DEFAULT_USER_AGENT = (
    "CortexEngine/0.1 "
    "(+https://github.com/BdREN-Innovation/Cortex)"
)

RETRYABLE_STATUSES = {429, 502, 503, 504}

# A robots.txt may ask for a longer gap than ours. Honoured up to this many
# seconds; beyond it a crawl would never finish and needs a person to decide.
MAX_CRAWL_DELAY = 30.0

# The same for a server's Retry-After, which is often an hour. A crawl that slept
# that long for each address would be stopped before it saved anything.
MAX_RETRY_WAIT = 30.0

# How Playwright says that the whole browser is gone, not just one page.
_BROWSER_GONE = ("has been closed", "browser has disconnected", "Connection closed")

INSTALL_BROWSER = "uv run playwright install --with-deps chromium"


class BrowserUnavailable(RuntimeError):
    """The browser does not start. No page after this one would load either."""


@dataclass
class _RenderCall:
    """What one browser render is asked to do, and what it noticed."""

    patience: float = 1.0
    notes: list[str] = field(default_factory=list)
    requests: Requests = field(default_factory=Requests)
    # The one that rendered it, which may have been replaced since.
    browser: AsyncWebCrawler | None = None


# Crawl4AI's hooks are shared by every render, so the hook finds its own call here.
_render_call: ContextVar[_RenderCall | None] = ContextVar("render_call", default=None)


@dataclass
class FetchPolicy:
    """How hard we are allowed to hit a server."""

    user_agent: str = DEFAULT_USER_AGENT
    delay_seconds: float = 1.0
    timeout_seconds: float = 20.0
    max_retries: int = 2
    max_bytes: int = 5_000_000
    max_asset_bytes: int = 20_000_000
    obey_robots: bool = True
    concurrency: int = 3
    render: RenderPolicy = field(default_factory=RenderPolicy)


class HostRateLimiter:
    """One request at a time per host, with `delay_seconds` of quiet between them.

    Each host has its own `asyncio.Lock`, held for the whole request. The gap is
    measured from when the previous request *finished*, so a slow response
    never eats into it, and a page render and a file download to the same host
    can never overlap. Different hosts do not wait on each other.
    """

    def __init__(self, delay_seconds: float):
        self.delay_seconds = delay_seconds
        self._locks: dict[str, asyncio.Lock] = {}
        self._finished_at: dict[str, float] = {}
        self._host_delays: dict[str, float] = {}

    def slow_down(self, host: str, delay_seconds: float) -> None:
        """Use a longer gap for one host. Never shortens the configured one."""

        self._host_delays[host.lower()] = max(self.delay_seconds, delay_seconds)

    @asynccontextmanager
    async def slot(self, host: str) -> AsyncIterator[None]:
        """Hold this host's turn for the duration of one request."""

        host = host.lower()
        lock = self._locks.setdefault(host, asyncio.Lock())

        async with lock:
            finished_at = self._finished_at.get(host)

            if finished_at is not None:
                # Re-check after sleeping: the event loop may wake a timer a
                # clock tick early, and the gap is a promise, not an estimate.
                while (
                    remaining := self._host_delays.get(host, self.delay_seconds)
                    - (time.monotonic() - finished_at)
                ) > 0:
                    await asyncio.sleep(remaining)

            try:
                yield
            finally:
                self._finished_at[host] = time.monotonic()


class Fetcher:
    """One instance per crawl. Owns the per-host limiter and robots rules."""

    def __init__(
        self,
        policy: FetchPolicy | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.policy = policy or FetchPolicy()

        if self.policy.concurrency < 1:
            raise ValueError("concurrency must be at least 1")

        # `transport` exists so tests can stand in for the network.
        self.client = httpx.AsyncClient(
            headers={"User-Agent": self.policy.user_agent},
            timeout=self.policy.timeout_seconds,
            follow_redirects=True,
            transport=transport,
        )

        # robots.txt rules cached by origin. None means allow-all.
        self._robots: dict[str, RobotFileParser | None] = {}

        # Hosts where plain HTTP turned out to miss content, and how many
        # plain-looking pages each host has served.
        self._browser_hosts: set[str] = set()
        self._plain_pages: dict[str, int] = {}

        # Created once in start() and shared by every request of this crawl.
        self._limiter: HostRateLimiter | None = None

        self._browser_config = BrowserConfig(
            browser_type="chromium",
            headless=True,
            user_agent=self.policy.user_agent,
            verbose=False,
        )

        self._run_config = CrawlerRunConfig(
            cache_mode=CacheMode.BYPASS,
            # robots.txt is checked by allowed(), whose request goes through
            # the limiter. Crawl4AI's own check would fetch it around it.
            check_robots_txt=False,
            page_timeout=int(self.policy.timeout_seconds * 1000),
            wait_until="domcontentloaded",
            verbose=False,
        )

        # Persistent Crawl4AI browser for the lifetime of this Fetcher.
        self._crawler: AsyncWebCrawler | None = None
        self._restarting = asyncio.Lock()

    # ------------------------------------------------------------------
    # politeness
    # ------------------------------------------------------------------

    async def allowed(self, url: str) -> bool:
        """Return True when robots.txt permits fetching this URL."""

        if not self.policy.obey_robots:
            return True

        parts = urlsplit(url)

        if not parts.scheme or not parts.netloc:
            log.warning("Invalid URL for robots check: %s", url)
            return False

        origin = f"{parts.scheme.lower()}://{parts.netloc.lower()}"

        if origin not in self._robots:
            await self._load_robots(origin)

        parser = self._robots[origin]

        if parser is None:
            return True

        return parser.can_fetch(self.policy.user_agent, url)

    async def _load_robots(self, origin: str) -> None:
        """Fetch and cache robots.txt for one origin, through the limiter."""

        limiter = await self._started_limiter()
        robots_url = f"{origin}/robots.txt"

        async with limiter.slot(urlsplit(origin).netloc):
            # Another task may have loaded it while this one waited its turn.
            if origin in self._robots:
                return

            try:
                started = time.monotonic()
                response = await self.client.get(robots_url)

            except (httpx.HTTPError, OSError) as exc:
                # If robots.txt cannot be reached, allow the crawl but log it.
                log.warning(
                    "Could not reach robots.txt for %s: %s. Allowing crawl.",
                    origin,
                    exc,
                )
                self._robots[origin] = None
                return

        log.debug(
            "robots.txt %s → %s in %.0f ms",
            robots_url,
            response.status_code,
            (time.monotonic() - started) * 1000,
        )

        # A missing robots.txt means allow-all.
        if response.status_code == 404:
            self._robots[origin] = None
            return

        if response.status_code >= 400:
            log.warning(
                "Could not read robots.txt for %s (HTTP %s); "
                "allowing crawl but recording the problem.",
                origin,
                response.status_code,
            )
            self._robots[origin] = None
            return

        parser = RobotFileParser()
        parser.set_url(robots_url)
        parser.parse(response.text.splitlines())
        self._robots[origin] = parser

        asked = parser.crawl_delay(self.policy.user_agent)
        if asked and float(asked) > self.policy.delay_seconds:
            delay = min(float(asked), MAX_CRAWL_DELAY)
            log.info("robots.txt of %s asks for a %ss delay; using %ss", origin, asked, delay)
            limiter.slow_down(urlsplit(origin).netloc, delay)

    async def declared_sitemaps(self, origin: str) -> list[str]:
        """Sitemap URLs named in an origin's robots.txt."""

        if origin not in self._robots:
            await self._load_robots(origin)

        parser = self._robots[origin]
        return list(parser.site_maps() or []) if parser else []

    async def _started_limiter(self) -> HostRateLimiter:
        """Return the crawl's limiter, starting the Fetcher if needed."""

        if self._limiter is None:
            await self.start()

        assert self._limiter is not None
        return self._limiter

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------

    def _retry_after_seconds(
        self,
        response: httpx.Response,
        attempt: int,
    ) -> float:
        """Return the server-requested retry delay or exponential backoff."""

        retry_after = response.headers.get("Retry-After")

        if retry_after:
            # Retry-After can be either seconds or an HTTP date.
            try:
                return min(MAX_RETRY_WAIT, max(0.0, float(retry_after)))
            except ValueError:
                try:
                    retry_date = parsedate_to_datetime(retry_after)

                    if retry_date.tzinfo is None:
                        retry_date = retry_date.replace(tzinfo=timezone.utc)

                    now = datetime.now(timezone.utc)

                    return min(MAX_RETRY_WAIT, max(0.0, (retry_date - now).total_seconds()))

                except (TypeError, ValueError, OverflowError):
                    pass

        # No usable Retry-After header.
        # attempt 0 → 1 second
        # attempt 1 → 2 seconds
        # attempt 2 → 4 seconds
        return 2**attempt

    def _is_html(self, response: httpx.Response) -> bool:
        """Return True when the response looks like an HTML page."""

        content_type = response.headers.get("Content-Type", "").lower()

        return (
            "text/html" in content_type
            or "application/xhtml+xml" in content_type
            or content_type == ""
        )

    # ------------------------------------------------------------------
    # fetching
    # ------------------------------------------------------------------

    async def fetch_many(self, urls: list[str]) -> list[RawPage | Skip]:
        """Fetch several HTML URLs, in the browser where they need it.

        Returns one result per URL, in the order given: the page, or a `Skip`
        saying why it was not captured. Clean text extraction remains Team B's
        responsibility.
        """

        if not urls:
            return []

        # In normal crawl runs start() is called once by
        # `async with Fetcher(...)`. Keep lazy start for direct callers.
        await self.start()

        semaphore = asyncio.Semaphore(self.policy.concurrency)

        async def fetch_one(url: str) -> RawPage | Skip:
            async with semaphore:
                return await self._fetch_page(url)

        return list(await asyncio.gather(*(fetch_one(url) for url in urls)))

    async def fetch(self, url: str) -> RawPage | None:
        """Fetch one HTML URL, or None if it could not be captured."""

        [result] = await self.fetch_many([url])
        return result if isinstance(result, RawPage) else None

    async def _fetch_page(self, url: str) -> RawPage | Skip:
        """Capture one page the cheapest way that gets all of it."""

        if not await self.allowed(url):
            log.info("Robots.txt disallowed: %s", url)
            return Skip(url=url, reason=skips.ROBOTS)

        render = self.policy.render
        host = urlsplit(url).netloc

        if render.mode == "always":
            return await self._fetch_rendered(url, "render.mode is always")

        if render.mode == "auto":
            if host in self._browser_hosts:
                return await self._fetch_rendered(url, "host needs a browser")
            if urlsplit(url).fragment:
                return await self._fetch_rendered(url, "hash route")

        page = await self._fetch_plain(url)

        if isinstance(page, Skip):
            return page

        if render.mode == "never":
            return self._checked(page)

        reason = page_checks.browser_reason(
            page.html,
            render.min_text_chars,
            wait_for=render.wait_for,
            buttons=[*render.load_more, render.next_page],
        )

        if reason:
            return await self._fetch_rendered(url, reason)

        checked = self._checked(page)

        if isinstance(checked, Skip) or not self._probe_due(host):
            return checked

        # The page looks complete, but content loaded by a script leaves no
        # trace in plain HTML. Compare a few pages before trusting the host.
        rendered = await self._fetch_rendered(url, "probe")

        if isinstance(rendered, Skip):
            return checked

        if page_checks.gained_content(page.html, rendered.html):
            log.info("Plain HTTP misses content on %s; using the browser from now on", host)
            self._browser_hosts.add(host)

        return rendered

    def _probe_due(self, host: str) -> bool:
        """True for the first few plain pages of a host, then one in every 20."""

        count = self._plain_pages.get(host, 0) + 1
        self._plain_pages[host] = count
        probes = self.policy.render.probe_pages
        return probes > 0 and (count <= probes or count % 20 == 0)

    def _checked(self, page: RawPage) -> RawPage | Skip:
        """Return the page, or a Skip if it is not really the page asked for."""

        render = self.policy.render
        reason, detail = page_checks.page_problem(
            page.html, render.min_text_chars, render.not_found_markers
        )

        if not reason:
            return page

        links: list[str] = []
        if reason == skips.EMPTY_RENDER:
            links = [urljoin(page.url, link) for link in discover(page.html, page.url).links]

        return Skip(url=page.url, reason=reason, status=page.status, detail=detail, links=links)

    async def _fetch_plain(self, url: str) -> RawPage | Skip:
        """Fetch one page with plain HTTP."""

        limiter = await self._started_limiter()
        host = urlsplit(url).netloc
        limit = self.policy.max_bytes

        for attempt in range(self.policy.max_retries + 1):
            started = time.monotonic()
            retry_delay = None

            try:
                async with limiter.slot(host):
                    async with self.client.stream("GET", url) as response:
                        status = response.status_code

                        if status in RETRYABLE_STATUSES and attempt < self.policy.max_retries:
                            retry_delay = self._retry_after_seconds(response, attempt)

                        elif status >= 400:
                            log.warning("Skipping %s because server returned HTTP %s", url, status)
                            return Skip(
                                url=url,
                                reason=skips.http_reason(status),
                                status=status,
                                detail=f"after {attempt + 1} attempt(s)" if attempt else "",
                            )

                        elif not self._is_html(response):
                            return Skip(
                                url=url,
                                reason=skips.NOT_HTML,
                                status=status,
                                detail=response.headers.get("Content-Type", ""),
                            )

                        else:
                            body = bytearray()
                            async for chunk in response.aiter_bytes():
                                body += chunk
                                if len(body) > limit:
                                    return Skip(
                                        url=url,
                                        reason=skips.TOO_LARGE,
                                        status=status,
                                        detail=f"more than max_bytes {limit}",
                                    )

                            return RawPage(
                                url=self._final_url(url, str(response.url)),
                                status=status,
                                html=self._decode(bytes(body), response.charset_encoding),
                                headers={
                                    "Content-Type": "text/html; charset=utf-8",
                                    "X-Cortex-Fetcher": "http",
                                },
                                fetched_at=datetime.now(timezone.utc),
                                elapsed_ms=int((time.monotonic() - started) * 1000),
                            )

            except httpx.HTTPError as exc:
                log.warning("HTTP error while fetching %s: %r", url, exc)
                return Skip(url=url, reason=skips.FETCH_FAILED, detail=repr(exc))

            log.warning("Retrying page %s after HTTP %s in %.1f s", url, status, retry_delay)
            await asyncio.sleep(retry_delay)

        # The last attempt always returns above.
        return Skip(url=url, reason=skips.FETCH_FAILED, detail="retries exhausted")

    @staticmethod
    def _decode(body: bytes, declared: str | None) -> str:
        """Decode a page by its header, then its <meta charset>, then UTF-8."""

        decoded = UnicodeDammit(
            body,
            known_definite_encodings=[declared] if declared else [],
            is_html=True,
        ).unicode_markup
        return decoded if decoded is not None else body.decode("utf-8", errors="replace")

    @staticmethod
    def _final_url(requested: str, final: str) -> str:
        """The address the content came from, keeping a hash route if there was one."""

        fragment = urlsplit(requested).fragment
        if fragment and not urlsplit(final).fragment:
            return f"{final}#{fragment}"
        return final

    async def _fetch_rendered(self, url: str, why: str) -> RawPage | Skip:
        """Render one page, with a second, slower try if it came out empty."""

        result = await self._render_once(url, _RenderCall(), why)

        if isinstance(result, Skip) and result.reason == skips.EMPTY_RENDER:
            log.info("Empty render of %s (%s); trying once more", url, result.detail)
            result = await self._render_once(url, _RenderCall(patience=2.5), why)

        return result

    async def _on_page_created(self, page, **_kwargs):
        call = _render_call.get()
        if call is not None:
            call.requests.watch(page)
        await block_heavy_resources(page)
        return page

    async def _on_page_loaded(self, page, **_kwargs):
        call = _render_call.get()
        if call is not None:
            try:
                call.notes += await interact(
                    page, call.requests, self.policy.render, call.patience
                )
            except Exception as exc:
                # Keep what did load; the checks decide whether that is enough.
                call.notes.append(f"interaction failed: {exc!r}"[:200])
        return page

    async def _render_once(self, url: str, call: _RenderCall, why: str) -> RawPage | Skip:
        """Render one page, retrying the statuses worth retrying."""

        result = await self._render_in_browser(url, call, why)

        if isinstance(result, Skip) and result.reason == skips.FETCH_FAILED:
            if any(sign in result.detail for sign in _BROWSER_GONE):
                # It crashed, or the system ended it to free memory.
                await self._restart_browser(call.browser)
                result = await self._render_in_browser(url, call, why)

        return result

    async def _restart_browser(self, lost: AsyncWebCrawler | None) -> None:
        """Replace a browser that is gone, once for all the pages it was loading."""

        async with self._restarting:
            if self._crawler is not lost:
                return
            log.warning("The browser is gone; starting it again")
            self._crawler = None
            if lost is not None:
                try:
                    await asyncio.wait_for(lost.close(), timeout=15)
                except Exception as exc:
                    log.info("Closing the lost browser: %r", exc)
            await self._start_browser()

    async def _render_in_browser(self, url: str, call: _RenderCall, why: str) -> RawPage | Skip:
        limiter = await self._started_limiter()

        host = urlsplit(url).netloc

        for attempt in range(self.policy.max_retries + 1):
            started = time.monotonic()
            call.notes.clear()
            call.requests = Requests()

            try:
                async with limiter.slot(host):
                    async with self._restarting:  # not while it is being replaced
                        crawler = self._crawler
                    if crawler is None:
                        raise BrowserUnavailable("the browser could not be started again")
                    call.browser = crawler
                    token = _render_call.set(call)
                    try:
                        result = await crawler.arun(
                            url=url,
                            config=self._run_config,
                        )
                    finally:
                        _render_call.reset(token)

            except BrowserUnavailable:
                raise
            except Exception as exc:
                log.warning("Crawl4AI raised for %s: %r", url, exc)
                return Skip(url=url, reason=skips.FETCH_FAILED, detail=repr(exc))

            elapsed_ms = int((time.monotonic() - started) * 1000)
            # After a redirect, status_code is the redirect's own 301; the page's
            # status is kept separately.
            status_code = int(
                getattr(result, "redirected_status_code", None)
                or getattr(result, "status_code", 0)
                or 0
            )

            if (
                status_code in RETRYABLE_STATUSES
                and attempt < self.policy.max_retries
            ):
                delay = 2**attempt
                log.warning(
                    "Retrying page %s after HTTP %s in %.1f seconds",
                    url,
                    status_code,
                    delay,
                )
                await asyncio.sleep(delay)
                continue

            if status_code >= 400:
                log.warning(
                    "Skipping %s because server returned HTTP %s",
                    url,
                    status_code,
                )
                return Skip(
                    url=url,
                    reason=skips.http_reason(status_code),
                    status=status_code,
                    detail=f"after {attempt + 1} attempt(s)" if attempt else "",
                )

            html = getattr(result, "html", "") or ""
            error_message = str(getattr(result, "error_message", "") or "")

            # Crawl4AI also reports small or half-empty pages as "blocked". Those
            # go through our own checks, which can tell the difference.
            guessed_block = html and error_message.startswith("Blocked by anti-bot")

            if not getattr(result, "success", False) and not guessed_block:
                log.warning("Crawl4AI failed for %s: %s", url, error_message)
                return Skip(
                    url=url,
                    reason=skips.FETCH_FAILED,
                    status=status_code,
                    detail=error_message,
                )

            html_bytes = len(html.encode("utf-8", errors="replace"))

            if html_bytes > self.policy.max_bytes:
                log.warning(
                    "HTML exceeded max_bytes: %s (%d bytes)",
                    url,
                    html_bytes,
                )
                return Skip(
                    url=url,
                    reason=skips.TOO_LARGE,
                    status=status_code,
                    detail=f"{html_bytes} bytes > max_bytes {self.policy.max_bytes}",
                )

            headers = {
                "Content-Type": "text/html; charset=utf-8",
                "X-Cortex-Fetcher": "crawl4ai",
                "X-Cortex-Browser-Reason": why,
            }
            if call.notes:
                headers["X-Cortex-Render-Notes"] = "; ".join(call.notes)

            final_url = str(getattr(result, "redirected_url", "") or "") or url

            return self._checked(
                RawPage(
                    url=self._final_url(url, final_url),
                    status=status_code or 200,
                    html=html,
                    headers=headers,
                    fetched_at=datetime.now(timezone.utc),
                    elapsed_ms=elapsed_ms,
                )
            )

        # The last attempt always returns above.
        return Skip(url=url, reason=skips.FETCH_FAILED, detail="retries exhausted")

    async def fetch_asset(self, url: str) -> RawAsset | Skip:
        """Download a non-HTML file without exceeding the asset size limit."""

        if not await self.allowed(url):
            log.info("Robots.txt disallowed asset: %s", url)
            return Skip(url=url, reason=skips.ROBOTS)

        limiter = await self._started_limiter()
        host = urlsplit(url).netloc

        for attempt in range(self.policy.max_retries + 1):
            retry_delay = 0.0
            started = time.monotonic()

            try:
                async with limiter.slot(host):
                    async with self.client.stream("GET", url) as response:
                        status_code = response.status_code

                        if (
                            status_code in RETRYABLE_STATUSES
                            and attempt < self.policy.max_retries
                        ):
                            retry_delay = self._retry_after_seconds(
                                response,
                                attempt,
                            )

                        elif status_code >= 400:
                            log.warning(
                                "Skipping asset %s because server returned HTTP %s",
                                url,
                                status_code,
                            )
                            return Skip(
                                url=url,
                                reason=skips.http_reason(status_code),
                                status=status_code,
                                detail=(
                                    f"after {attempt + 1} attempt(s)" if attempt else ""
                                ),
                            )

                        else:
                            return await self._read_asset(response, url, started)

            except httpx.HTTPError as exc:
                log.warning("HTTP error while fetching asset %s: %r", url, exc)
                return Skip(url=url, reason=skips.FETCH_FAILED, detail=repr(exc))

            # Back off outside the host's slot, so the wait holds nobody up.
            log.warning(
                "Retrying asset %s after HTTP %s in %.1f seconds",
                url,
                status_code,
                retry_delay,
            )
            await asyncio.sleep(retry_delay)

        # The last attempt always returns above.
        return Skip(url=url, reason=skips.FETCH_FAILED, detail="retries exhausted")

    async def _read_asset(
        self,
        response: httpx.Response,
        url: str,
        started: float,
    ) -> RawAsset | Skip:
        """Stream a successful response body, stopping at max_asset_bytes."""

        limit = self.policy.max_asset_bytes
        content_length = response.headers.get("Content-Length")

        if content_length:
            try:
                if int(content_length) > limit:
                    log.warning("Asset too large: %s (%s bytes)", url, content_length)
                    return Skip(
                        url=url,
                        reason=skips.TOO_LARGE,
                        status=response.status_code,
                        detail=f"Content-Length {content_length} > max_asset_bytes {limit}",
                    )
            except ValueError:
                pass

        chunks: list[bytes] = []
        total_bytes = 0

        async for chunk in response.aiter_bytes():
            total_bytes += len(chunk)

            if total_bytes > limit:
                log.warning("Asset exceeded max_asset_bytes: %s", url)
                return Skip(
                    url=url,
                    reason=skips.TOO_LARGE,
                    status=response.status_code,
                    detail=f"more than max_asset_bytes {limit}",
                )

            chunks.append(chunk)

        return RawAsset(
            url=str(response.url),
            status=response.status_code,
            content=b"".join(chunks),
            content_type=response.headers.get("Content-Type", ""),
            fetched_at=datetime.now(timezone.utc),
            elapsed_ms=int((time.monotonic() - started) * 1000),
        )

    # ------------------------------------------------------------------
    # lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """Create the per-host limiter and, if it may be needed, one Chromium."""

        if self._limiter is None:
            self._limiter = HostRateLimiter(self.policy.delay_seconds)

        if self._crawler is not None or self.policy.render.mode == "never":
            return

        await self._start_browser()

    async def _start_browser(self) -> None:
        crawler = AsyncWebCrawler(config=self._browser_config)
        try:
            await crawler.start()
        except Exception as exc:
            said = str(exc)
            if "playwright install" in said or "install-deps" in said:
                # Short, and the command first: `engine status` shows only the start.
                raise BrowserUnavailable(
                    f"the browser is not installed for this user; run: {INSTALL_BROWSER}"
                ) from exc
            first = next(iter(said.strip().splitlines()), repr(exc))
            raise BrowserUnavailable(f"the browser did not start: {first}") from exc

        strategy = getattr(crawler, "crawler_strategy", None)
        if strategy is not None:
            strategy.set_hook("on_page_context_created", self._on_page_created)
            strategy.set_hook("before_retrieve_html", self._on_page_loaded)

        self._crawler = crawler

        log.info("Persistent Crawl4AI Chromium started")

    async def close_async(self) -> None:
        """Close persistent Chromium and the reusable HTTP client."""

        crawler = self._crawler
        self._crawler = None

        try:
            if crawler is not None:
                try:
                    await crawler.close()
                finally:
                    log.info("Persistent Crawl4AI Chromium closed")
        finally:
            await self.client.aclose()

    async def __aenter__(self) -> "Fetcher":
        await self.start()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.close_async()
