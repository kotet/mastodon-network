"""HTTP client that is polite per host: one request at a time, spaced, robots.txt-aware."""

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from ipaddress import ip_address
from urllib.parse import urlsplit

import httpx
from protego import Protego

from . import __version__
from .models import FetchFailed

USER_AGENT = f"fedinet/{__version__}"
MAX_ATTEMPTS = 4
MAX_WAIT = 3600.0
ROBOTS_MAX_AGE = 86400  # RFC 9309 asks not to use a cached copy for longer


@dataclass
class HostState:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    last_request: float = float("-inf")
    blocked_until: float = float("-inf")
    robots: Protego | None = None  # None: not loaded
    robots_loaded: float = float("-inf")
    robots_unreachable: bool = False
    announced: bool = False


def check_host(url: str) -> str:
    """Only talk to public-looking https hosts; addresses come from remote data."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    try:
        ip_address(host)
        is_ip = True
    except ValueError:
        is_ip = False
    if (
        parts.scheme != "https"
        or is_ip
        or "." not in host
        or host.endswith((".local", ".internal"))
    ):
        raise FetchFailed("unsupported", f"接続対象外の URL です: {url}")
    return parts.netloc.lower()


def seconds_until_reset(headers: httpx.Headers) -> float | None:
    """Understand Retry-After (seconds) and X-RateLimit-Reset (ISO 8601 or epoch)."""
    if (retry := headers.get("retry-after", "")).isdigit():
        return float(retry)
    reset = headers.get("x-ratelimit-reset")
    if not reset:
        return None
    try:
        return float(reset) - time.time()
    except ValueError:
        pass
    try:
        return datetime.fromisoformat(reset).timestamp() - time.time()
    except ValueError:
        return None


class Client:
    def __init__(
        self,
        *,
        interval: float,
        slow_interval: float,
        concurrency: int = 20,
        token: str | None = None,
        token_host: str | None = None,
        notify: Callable[[str], None] = lambda _: None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        self.interval = interval
        self.slow_interval = max(slow_interval, interval)
        self.token = token
        self.token_host = token_host
        self.notify = notify
        self.clock = clock
        self.sleep = sleep
        self.hosts: dict[str, HostState] = {}
        self.connections = asyncio.Semaphore(concurrency)
        self.http = httpx.AsyncClient(headers={"User-Agent": USER_AGENT}, timeout=30)

    async def __aenter__(self) -> "Client":
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.http.aclose()

    async def get(self, url: str, **kwargs) -> httpx.Response:
        return await self.request("GET", url, **kwargs)

    async def request(self, method: str, url: str, **kwargs) -> httpx.Response:
        """Send a request, retrying temporary failures. Returns any non-429, non-5xx response."""
        host = check_host(url)
        state = self.hosts.setdefault(host, HostState())
        if self.token and host == self.token_host:
            kwargs["headers"] = {"Authorization": f"Bearer {self.token}"}
        async with state.lock:
            if self.clock() - state.robots_loaded > ROBOTS_MAX_AGE:
                await self._load_robots(host, state)
            interval = self._interval(host, state, url)
            for attempt in range(MAX_ATTEMPTS):
                last = attempt == MAX_ATTEMPTS - 1
                try:
                    response = await self._send(state, interval, method, url, **kwargs)
                except httpx.HTTPError as e:
                    if last:
                        raise FetchFailed("error", f"{type(e).__name__}: {e}") from e
                    self._block(state, 5 * 4**attempt)
                    continue
                if response.status_code == 429:
                    wait = seconds_until_reset(response.headers)
                    self._block(state, 60 * 2**attempt if wait is None else wait + 1)
                elif response.status_code >= 500:
                    self._block(state, 5 * 4**attempt)
                else:
                    self._respect_ratelimit(state, response.headers)
                    return response
            raise FetchFailed("error", f"HTTP {response.status_code}")

    async def _send(self, state: HostState, interval: float, method: str, url: str, **kwargs):
        ready = max(state.last_request + interval, state.blocked_until)
        if (delay := ready - self.clock()) > 0:
            await self.sleep(delay)
        async with self.connections:
            try:
                return await self.http.request(method, url, **kwargs)
            finally:
                state.last_request = self.clock()

    async def _load_robots(self, host: str, state: HostState) -> None:
        # RFC 9309: 4xx means no restrictions, an unreachable file means assume disallowed.
        text = ""
        state.robots_unreachable = False
        try:
            response = await self._send(
                state, self.interval, "GET", f"https://{host}/robots.txt", follow_redirects=True
            )
            state.robots_unreachable = response.status_code >= 500 or response.status_code == 429
            if response.is_success:
                text = response.text
        except httpx.HTTPError:
            state.robots_unreachable = True
        state.robots = Protego.parse(text)
        state.robots_loaded = self.clock()

    def _interval(self, host: str, state: HostState, url: str) -> float:
        assert state.robots is not None
        crawl_delay = min(float(state.robots.crawl_delay(USER_AGENT) or 0), MAX_WAIT)
        if state.robots_unreachable or not state.robots.can_fetch(url, USER_AGENT):
            interval = max(self.slow_interval, crawl_delay)
            if not state.announced:
                state.announced = True
                reason = "を確認できない" if state.robots_unreachable else "で不許可の"
                self.notify(f"{host}: robots.txt {reason}ため {interval:g} 秒間隔で取得します")
            return interval
        return max(self.interval, crawl_delay)

    def _block(self, state: HostState, seconds: float) -> None:
        state.blocked_until = self.clock() + min(max(seconds, 1), MAX_WAIT)

    def _respect_ratelimit(self, state: HostState, headers: httpx.Headers) -> None:
        """Pause before the quota is used up, leaving 5% of it unused."""
        try:
            remaining = int(headers["x-ratelimit-remaining"])
            limit = int(headers["x-ratelimit-limit"])
        except (KeyError, ValueError):
            return
        wait = seconds_until_reset(headers)
        if remaining <= limit * 0.05 and wait is not None:
            self._block(state, wait + 1)
