# Twin: mistralai.vibe.harness.runtime._http_pool_core
# ruff: noqa: I002
"""Core bounded HTTP transport pool shared between local and target runtimes."""

import asyncio
from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import cache
from ssl import SSLContext
from threading import Lock
from types import ModuleType
from typing import Any, Literal, Protocol, Self
from urllib.parse import urljoin

PoolClass = Literal["completion", "mcp", "catalogue"]
ResponseHook = Callable[[Any], Awaitable[None]]

type PoolKey = tuple[
    int,
    PoolClass,
    Any,
    tuple[tuple[str, str], ...],
    str | None,
    tuple[int | None, int | None, float | None],
]


@dataclass(frozen=True, slots=True)
class HttpPoolSettings:
    """Normalized numeric limits consumed by ``CoreHttpTransportPool``."""

    max_transports: int = 8
    max_connections: int | None = None
    max_keepalive_connections: int = 20
    keepalive_expiry_seconds: float = 30.0
    pool_acquire_timeout_seconds: float | None = 10.0
    stream_tail_drain_max_bytes: int = 1024
    stream_tail_drain_timeout_seconds: float = 0.05


class HttpRequestClient(Protocol):
    """Minimal async HTTP client interface shared by direct and pooled callers."""

    def build_request(self, method: str, url: Any, **kwargs: Any) -> Any: ...

    async def send(self, request: Any, *, stream: bool = False, **kw: Any) -> Any: ...

    async def get(self, url: Any, **kwargs: Any) -> Any: ...

    async def post(self, url: Any, **kwargs: Any) -> Any: ...

    async def request(self, method: str, url: Any, **kwargs: Any) -> Any: ...

    def stream(self, method: str, url: Any, **kwargs: Any) -> Any: ...

    async def aclose(self) -> None: ...


_UNUSED_SYNC_CLIENTS: dict[int, Any] = {}


def unused_sync_client(http_module: ModuleType) -> Any:
    """Sentinel sync client preventing SDKs from allocating an unused default pool."""
    key = id(http_module)
    if (cached := _UNUSED_SYNC_CLIENTS.get(key)) is not None:
        return cached

    class _UnusedSyncClient(http_module.Client):  # type: ignore[valid-type, misc]
        def __init__(self) -> None:
            pass

        def send(self, request: Any, *args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("Synchronous HTTP requests are disabled on async pool")

        def close(self) -> None:
            return None

    client = _UnusedSyncClient()
    _UNUSED_SYNC_CLIENTS[key] = client
    return client


@cache
def _keepalive_stream_cls(http_module: ModuleType) -> type[Any]:
    base_stream = http_module.AsyncByteStream

    class _KeepAliveDrainStream(base_stream):  # type: ignore[valid-type, misc]
        def __init__(self, stream: Any, settings: HttpPoolSettings) -> None:
            self._stream = stream
            self._settings = settings
            self._iterator: AsyncIterator[bytes] | None = None
            self._started = False
            self._eof = False
            self._failed = False

        async def __aiter__(self) -> AsyncIterator[bytes]:
            self._started = True
            if self._iterator is None:
                self._iterator = aiter(self._stream)
            iterator = self._iterator
            try:
                while True:
                    try:
                        chunk = await anext(iterator)
                    except StopAsyncIteration:
                        self._eof = True
                        return
                    yield chunk
            except GeneratorExit:
                raise
            except BaseException:
                self._failed = True
                raise

        def _should_drain(self) -> bool:
            if (
                not self._started
                or self._iterator is None
                or self._eof
                or self._failed
                or self._settings.stream_tail_drain_max_bytes <= 0
            ):
                return False
            task = asyncio.current_task()
            return task is None or task.cancelling() == 0

        async def _drain_tail(self) -> None:
            if not self._should_drain() or self._iterator is None:
                return
            iterator = self._iterator
            remaining = self._settings.stream_tail_drain_max_bytes
            drain_timeout = self._settings.stream_tail_drain_timeout_seconds
            try:
                async with asyncio.timeout(drain_timeout):
                    while True:
                        try:
                            chunk = await anext(iterator)
                        except StopAsyncIteration:
                            self._eof = True
                            return
                        remaining -= len(chunk)
                        if remaining < 0:
                            return
            except Exception:
                return

        async def aclose(self) -> None:
            try:
                await self._drain_tail()
            finally:
                iterator = self._iterator
                self._iterator = None
                try:
                    if iterator is not None and not self._eof:
                        close_iter: Any = getattr(iterator, "aclose", None)
                        if close_iter is not None:
                            await close_iter()
                finally:
                    await self._stream.aclose()

    return _KeepAliveDrainStream


def wrap_stream_for_keepalive(
    http_module: ModuleType, stream: Any, settings: HttpPoolSettings
) -> Any:
    if not isinstance(stream, http_module.AsyncByteStream):
        return stream
    return _keepalive_stream_cls(http_module)(stream, settings)


@cache
def _borrowed_transport_cls(http_module: ModuleType) -> type[Any]:
    base_cls = http_module.AsyncBaseTransport

    class _BorrowedTransport(base_cls):  # type: ignore[valid-type, misc]
        def __init__(self, transport: Any, settings: HttpPoolSettings) -> None:
            self._transport = transport
            self._settings = settings

        async def handle_async_request(self, request: Any) -> Any:
            pool_s = self._settings.pool_acquire_timeout_seconds
            if pool_s is not None:
                ext = request.extensions.get("timeout")
                if isinstance(ext, dict):
                    cur_pool = ext.get("pool")
                    if cur_pool is None or cur_pool > pool_s:
                        request.extensions["timeout"] = {**ext, "pool": pool_s}
                else:
                    request.extensions["timeout"] = {"pool": pool_s}
            response = await self._transport.handle_async_request(request)
            response.stream = wrap_stream_for_keepalive(
                http_module, response.stream, self._settings
            )
            return response

        async def aclose(self) -> None:
            return None

    return _BorrowedTransport


def borrowed_transport_for(
    http_module: ModuleType, transport: Any, settings: HttpPoolSettings
) -> Any:
    return _borrowed_transport_cls(http_module)(transport, settings)


@cache
def _noop_cookies_cls(http_module: ModuleType) -> type[Any]:
    base_cls = http_module.Cookies

    class _NoOpCookies(base_cls):  # type: ignore[valid-type, misc]
        def set(self, name: str, value: str, domain: str = "", path: str = "/") -> None:
            return None

        def extract_cookies(self, response: Any) -> None:
            return None

        def set_cookie_header(self, request: Any) -> None:
            return None

    return _NoOpCookies


def build_stateless_async_client(
    http_module: ModuleType, transport: Any, settings: HttpPoolSettings
) -> Any:
    client = http_module.AsyncClient(
        transport=borrowed_transport_for(http_module, transport, settings),
        trust_env=False,
    )
    # httpx / httpx2 copy cookies= during __init__, so swap after construction.
    client._cookies = _noop_cookies_cls(http_module)()  # type: ignore[attr-defined]
    return client


def _is_unset_timeout(timeout: Any, http_mod: ModuleType) -> bool:
    if timeout is None:
        return True
    sentinel = getattr(http_mod, "USE_CLIENT_DEFAULT", None)
    if sentinel is not None and timeout is sentinel:
        return True
    return type(timeout).__name__ == "UseClientDefault"


def cap_pool_timeout(timeout: Any, pool_s: float | None, http_mod: ModuleType) -> Any:
    """Normalize timeout and bound pool wait without lengthening shorter timeouts."""
    if _is_unset_timeout(timeout, http_mod):
        return None
    is_timeout = isinstance(timeout, http_mod.Timeout)
    base = timeout if is_timeout else http_mod.Timeout(timeout)
    if pool_s is None:
        return base
    current_pool = getattr(base, "pool", None)
    if current_pool is None or current_pool > pool_s:
        c, r, w = base.connect, base.read, base.write
        return http_mod.Timeout(connect=c, read=r, write=w, pool=pool_s)
    return base


class ScopedAsyncClient:
    """Per-call wrapper delegating requests to one shared stateless AsyncClient."""

    def __init__(
        self,
        client: Any,
        *,
        http_module: ModuleType,
        base_url: str = "",
        timeout: Any = None,
        follow_redirects: bool = False,
        headers: Mapping[str, str] | None = None,
        transform_request: Callable[[Any], Any] | None = None,
        response_hooks: Sequence[ResponseHook] = (),
        pool_acquire_timeout_seconds: float | None = None,
    ) -> None:
        self._client = client
        self._http_module = http_module
        self._base_url = base_url.rstrip("/") + "/" if base_url else ""
        self._pool_timeout_s = pool_acquire_timeout_seconds
        raw_t = None if _is_unset_timeout(timeout, http_module) else timeout
        self._timeout = cap_pool_timeout(raw_t, self._pool_timeout_s, http_module)
        self._follow_redirects = follow_redirects
        self._headers = dict(headers) if headers else {}
        self._transform_request = transform_request
        self._response_hooks = tuple(response_hooks)

    def _resolve_url(self, url: Any) -> Any:
        if not self._base_url:
            return url
        if isinstance(url, str):
            if url.startswith(("http://", "https://")):
                return url
            return urljoin(self._base_url, url.lstrip("/"))
        if isinstance(url, self._http_module.URL) and not url.scheme:
            return urljoin(self._base_url, str(url).lstrip("/"))
        return url

    def _merge_headers(self, extra: Any) -> dict[str, str] | None:
        if not self._headers and not extra:
            return None
        merged = dict(self._headers)
        if extra:
            extra_map = dict(extra.items()) if hasattr(extra, "items") else dict(extra)
            existing_lower = {k.lower(): k for k in merged}
            for k, v in extra_map.items():
                if (old := existing_lower.get(k.lower())) is not None and old != k:
                    del merged[old]
                merged[k] = v
        return merged

    def _effective_timeout(self, timeout: Any) -> Any:
        if _is_unset_timeout(timeout, self._http_module):
            return self._timeout
        return cap_pool_timeout(timeout, self._pool_timeout_s, self._http_module)

    def build_request(
        self,
        method: str,
        url: Any,
        *,
        headers: Any = None,
        timeout: Any = None,
        **kwargs: Any,
    ) -> Any:
        merged_headers = self._merge_headers(headers)
        effective_timeout = self._effective_timeout(timeout)
        if merged_headers is not None:
            kwargs["headers"] = merged_headers
        if effective_timeout is not None:
            kwargs["timeout"] = effective_timeout
        return self._client.build_request(method, self._resolve_url(url), **kwargs)

    async def send(
        self,
        request: Any,
        *,
        stream: bool = False,
        follow_redirects: Any = None,
        **kwargs: Any,
    ) -> Any:
        if self._headers:
            existing_lower = {k.lower() for k in request.headers}
            for k, v in self._headers.items():
                if k.lower() not in existing_lower:
                    request.headers[k] = v
        ext = request.extensions.get("timeout")
        if self._timeout is not None and not isinstance(ext, dict):
            request.extensions["timeout"] = self._timeout.as_dict()
        elif self._pool_timeout_s is not None and isinstance(ext, dict):
            cur_pool = ext.get("pool")
            if cur_pool is None or cur_pool > self._pool_timeout_s:
                request.extensions["timeout"] = {**ext, "pool": self._pool_timeout_s}
        if self._transform_request is not None:
            request = self._transform_request(request)
        follow = follow_redirects
        if follow is None:
            follow = self._follow_redirects
        response = await self._client.send(
            request, stream=stream, follow_redirects=follow, **kwargs
        )
        if self._response_hooks:
            try:
                for hook in self._response_hooks:
                    await hook(response)
            except BaseException:
                await response.aclose()
                raise
        return response

    async def request(
        self,
        method: str,
        url: Any,
        *,
        headers: Any = None,
        timeout: Any = None,
        follow_redirects: Any = None,
        **kw: Any,
    ) -> Any:
        req = self.build_request(method, url, headers=headers, timeout=timeout, **kw)
        return await self.send(req, stream=False, follow_redirects=follow_redirects)

    async def get(self, url: Any, **kwargs: Any) -> Any:
        return await self.request("GET", url, **kwargs)

    async def post(self, url: Any, **kwargs: Any) -> Any:
        return await self.request("POST", url, **kwargs)

    def stream(
        self,
        method: str,
        url: Any,
        *,
        headers: Any = None,
        timeout: Any = None,
        follow_redirects: Any = None,
        **kw: Any,
    ) -> Any:
        scoped = self

        class _StreamContext:
            def __init__(self) -> None:
                self._response: Any = None

            async def __aenter__(self) -> Any:
                req = scoped.build_request(method, url, headers=headers, **kw)
                if not _is_unset_timeout(timeout, scoped._http_module):
                    eff = scoped._effective_timeout(timeout)
                    if eff is not None:
                        req.extensions["timeout"] = eff.as_dict()
                self._response = await scoped.send(
                    req, stream=True, follow_redirects=follow_redirects
                )
                return self._response

            async def __aexit__(self, _t: object, _e: object, _tb: object) -> None:
                if self._response is not None:
                    await self._response.aclose()

        return _StreamContext()

    async def aclose(self) -> None:
        """Called at scope exit: the client must not be used afterwards, it sends without hooks."""
        self._response_hooks = ()
        self._transform_request = None

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        return None


@dataclass
class _PoolEntry:
    http_module: ModuleType
    transport: Any
    client: Any | None = None
    active_borrows: int = 0
    retired: bool = False
    closed: bool = False

    async def aclose(self) -> None:
        if self.closed:
            return
        self.closed = True
        first_error: BaseException | None = None
        if self.client is not None:
            try:
                await self.client.aclose()
            except BaseException as exc:
                first_error = exc
        try:
            await self.transport.aclose()
        except BaseException as exc:
            if first_error is None:
                first_error = exc
        if first_error is not None:
            raise first_error


class CoreHttpTransportPool:
    """Bounded LRU pool of HTTP transports keyed by library, class, TLS, proxy, and limits."""

    def __init__(self, settings: HttpPoolSettings, *, closed: bool = False) -> None:
        self._settings = settings
        self._lock = Lock()
        self._entries: OrderedDict[PoolKey, _PoolEntry] = OrderedDict()
        self._retired: list[_PoolEntry] = []
        self._closed = closed

    @property
    def settings(self) -> HttpPoolSettings:
        return self._settings

    @property
    def is_closed(self) -> bool:
        return self._closed

    def _effective_limits(self, http_module: ModuleType, limits: Any) -> Any:
        if limits is not None:
            return limits
        return http_module.Limits(
            max_connections=self._settings.max_connections,
            max_keepalive_connections=self._settings.max_keepalive_connections,
            keepalive_expiry=self._settings.keepalive_expiry_seconds,
        )

    async def acquire(
        self,
        *,
        http_module: ModuleType,
        pool_class: PoolClass,
        ssl_key: Any,
        build_ssl: Callable[[], SSLContext],
        read_proxies: Callable[[], Mapping[str, str]],
        build_transport: Callable[[Mapping[str, str], SSLContext, Any], Any],
        limits: Any = None,
        with_client: bool = False,
        egress_proxy_url: str | None = None,
    ) -> tuple[_PoolEntry, bool]:
        # A transport bound to an egress proxy reads no proxy environment: the
        # environment never keys it, nor routes the transports it shares an entry with.
        proxies: Mapping[str, str] = {}
        if egress_proxy_url is None:
            proxies = await asyncio.to_thread(read_proxies)
        effective_limits = self._effective_limits(http_module, limits)
        key: PoolKey = (
            id(http_module),
            pool_class,
            ssl_key,
            tuple(sorted(proxies.items())),
            egress_proxy_url,
            (
                effective_limits.max_connections,
                effective_limits.max_keepalive_connections,
                effective_limits.keepalive_expiry,
            ),
        )
        with self._lock:
            if not self._closed and (existing := self._entries.get(key)) is not None:
                if with_client and existing.client is None:
                    existing.client = build_stateless_async_client(
                        http_module, existing.transport, self._settings
                    )
                self._entries.move_to_end(key)
                existing.active_borrows += 1
                return existing, False

        ssl_context = await asyncio.to_thread(build_ssl)
        to_close: list[_PoolEntry] = []
        with self._lock:
            if self._closed:
                transport = build_transport(proxies, ssl_context, effective_limits)
                client = (
                    build_stateless_async_client(http_module, transport, self._settings)
                    if with_client
                    else None
                )
                return _PoolEntry(
                    http_module=http_module,
                    transport=transport,
                    client=client,
                    retired=True,
                ), True
            if (existing := self._entries.get(key)) is not None:
                if with_client and existing.client is None:
                    existing.client = build_stateless_async_client(
                        http_module, existing.transport, self._settings
                    )
                self._entries.move_to_end(key)
                existing.active_borrows += 1
                return existing, False
            transport = build_transport(proxies, ssl_context, effective_limits)
            client = (
                build_stateless_async_client(http_module, transport, self._settings)
                if with_client
                else None
            )
            entry = _PoolEntry(
                http_module=http_module,
                transport=transport,
                client=client,
                active_borrows=1,
            )
            self._entries[key] = entry
            while len(self._entries) > self._settings.max_transports:
                _, evicted = self._entries.popitem(last=False)
                evicted.retired = True
                if evicted.active_borrows == 0:
                    to_close.append(evicted)
                else:
                    self._retired.append(evicted)
        if to_close:
            try:
                await _close_entries(to_close)
            except BaseException:
                await self.release(entry, owned=False)
                raise
        return entry, False

    async def release(self, entry: _PoolEntry, *, owned: bool) -> None:
        if owned:
            await entry.aclose()
            return
        to_close: list[_PoolEntry] = []
        with self._lock:
            entry.active_borrows = max(0, entry.active_borrows - 1)
            if entry.retired and entry.active_borrows == 0:
                to_close.append(entry)
                if entry in self._retired:
                    self._retired.remove(entry)
            still_retired: list[_PoolEntry] = []
            for item in self._retired:
                if item.active_borrows == 0:
                    to_close.append(item)
                else:
                    still_retired.append(item)
            self._retired = still_retired
        await _close_entries(to_close)

    async def aclose(self) -> None:
        with self._lock:
            self._closed = True
            entries = [*self._entries.values(), *self._retired]
            self._entries.clear()
            self._retired.clear()
            for entry in entries:
                entry.retired = True
        await _close_entries(entries)


async def _close_entries(entries: Sequence[_PoolEntry]) -> None:
    first_error: BaseException | None = None
    for entry in entries:
        try:
            await entry.aclose()
        except BaseException as exc:
            if first_error is None:
                first_error = exc
    if first_error is not None:
        raise first_error


__all__ = [
    "CoreHttpTransportPool",
    "HttpPoolSettings",
    "HttpRequestClient",
    "PoolClass",
    "PoolKey",
    "ResponseHook",
    "ScopedAsyncClient",
    "borrowed_transport_for",
    "build_stateless_async_client",
    "cap_pool_timeout",
    "unused_sync_client",
    "wrap_stream_for_keepalive",
]
