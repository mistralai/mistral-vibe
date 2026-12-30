"""Process-shared HTTPX2 transport pool with per-call credential and hook isolation."""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import partial
import math
from typing import Any

import httpx2

from mistralai_vibe_local_harness.vibe._http_pool_core import (
    CoreHttpTransportPool,
    HttpPoolSettings,
    PoolClass,
    ResponseHook,
    ScopedAsyncClient,
    borrowed_transport_for,
    unused_sync_client,
    wrap_stream_for_keepalive,
)
from mistralai_vibe_local_harness.vibe._http_transport import (
    egress_proxy_transport,
    env_proxy_transport,
    keepalive_socket_options,
    proxy_settings,
)
from mistralai_vibe_local_harness.vibe._ssl import (
    ClientCertificate,
    build_ssl_context,
    ssl_cache_key,
)


@dataclass(frozen=True, slots=True)
class HttpTransportPoolPolicy:
    """Typed operational policy for the process-shared HTTP transport pool."""

    max_transports: int = 8
    max_connections: int | None = None
    max_keepalive_connections: int = 20
    keepalive_expiry_seconds: float = 30.0
    pool_acquire_timeout_seconds: float | None = 10.0
    system_proxies_ttl_seconds: float = 60.0
    keepalive_idle_seconds: int = 30
    keepalive_interval_seconds: int = 10
    keepalive_probes: int = 3
    stream_tail_drain_max_bytes: int = 1024
    stream_tail_drain_timeout_seconds: float = 0.05

    def __post_init__(self) -> None:
        if self.max_transports < 1:
            raise ValueError("max_transports must be >= 1")
        if self.max_connections is not None and self.max_connections < 1:
            raise ValueError("max_connections must be >= 1 when set")
        if self.max_keepalive_connections < 0:
            raise ValueError("max_keepalive_connections must be >= 0")
        if (
            not math.isfinite(self.keepalive_expiry_seconds)
            or self.keepalive_expiry_seconds <= 0
        ):
            raise ValueError("keepalive_expiry_seconds must be > 0")
        if self.pool_acquire_timeout_seconds is not None and (
            not math.isfinite(self.pool_acquire_timeout_seconds)
            or self.pool_acquire_timeout_seconds <= 0
        ):
            raise ValueError("pool_acquire_timeout_seconds must be > 0 when set")
        if (
            not math.isfinite(self.system_proxies_ttl_seconds)
            or self.system_proxies_ttl_seconds < 0
        ):
            raise ValueError("system_proxies_ttl_seconds must be >= 0")
        if self.keepalive_idle_seconds < 1:
            raise ValueError("keepalive_idle_seconds must be >= 1")
        if self.keepalive_interval_seconds < 1:
            raise ValueError("keepalive_interval_seconds must be >= 1")
        if self.keepalive_probes < 1:
            raise ValueError("keepalive_probes must be >= 1")
        if self.stream_tail_drain_max_bytes < 0:
            raise ValueError("stream_tail_drain_max_bytes must be >= 0")
        if (
            not math.isfinite(self.stream_tail_drain_timeout_seconds)
            or self.stream_tail_drain_timeout_seconds <= 0
        ):
            raise ValueError("stream_tail_drain_timeout_seconds must be > 0")

    def to_settings(self) -> HttpPoolSettings:
        return HttpPoolSettings(
            max_transports=self.max_transports,
            max_connections=self.max_connections,
            max_keepalive_connections=self.max_keepalive_connections,
            keepalive_expiry_seconds=self.keepalive_expiry_seconds,
            pool_acquire_timeout_seconds=self.pool_acquire_timeout_seconds,
            stream_tail_drain_max_bytes=self.stream_tail_drain_max_bytes,
            stream_tail_drain_timeout_seconds=self.stream_tail_drain_timeout_seconds,
        )


DEFAULT_HTTP_TRANSPORT_POOL_POLICY = HttpTransportPoolPolicy()
UNUSED_SYNC_HTTP_CLIENT: httpx2.Client = unused_sync_client(httpx2)


def _KeepAliveDrainStream(
    stream: httpx2.AsyncByteStream, policy: HttpTransportPoolPolicy
) -> Any:
    return wrap_stream_for_keepalive(httpx2, stream, policy.to_settings())


class HttpTransportPool:
    """Bounded LRU pool of HTTPX2 transports keyed by class, TLS, proxy, and limits."""

    def __init__(
        self, policy: HttpTransportPoolPolicy | None = None, *, closed: bool = False
    ) -> None:
        self._policy = policy or HttpTransportPoolPolicy()
        self._settings = self._policy.to_settings()
        self._core = CoreHttpTransportPool(self._settings, closed=closed)

    @property
    def policy(self) -> HttpTransportPoolPolicy:
        return self._policy

    @property
    def is_closed(self) -> bool:
        return self._core.is_closed

    @property
    def _entries(self) -> Any:
        return self._core._entries

    def _socket_options(self) -> tuple[tuple[int, int, int], ...]:
        return keepalive_socket_options(
            idle_seconds=self._policy.keepalive_idle_seconds,
            interval_seconds=self._policy.keepalive_interval_seconds,
            probes=self._policy.keepalive_probes,
        )

    def _build_transport(
        self, proxies: Mapping[str, str], ssl_context: Any, limits: httpx2.Limits
    ) -> httpx2.AsyncBaseTransport:
        return env_proxy_transport(
            proxies=proxies,
            verify=ssl_context,
            limits=limits,
            socket_options=self._socket_options(),
        )

    def _transport_builder(self, egress_proxy_url: str | None) -> Any:
        if egress_proxy_url is None:
            return self._build_transport
        return lambda _proxies, ssl_context, limits: egress_proxy_transport(
            proxy_url=egress_proxy_url,
            verify=ssl_context,
            limits=limits,
            socket_options=self._socket_options(),
        )

    @asynccontextmanager
    async def borrow_transport(
        self,
        *,
        pool_class: PoolClass = "completion",
        use_system_trust_store: bool = False,
        client_certificate: ClientCertificate | None = None,
        limits: httpx2.Limits | None = None,
        egress_proxy_url: str | None = None,
    ) -> AsyncIterator[httpx2.AsyncBaseTransport]:
        entry, owned = await self._core.acquire(
            http_module=httpx2,
            pool_class=pool_class,
            ssl_key=ssl_cache_key(
                use_system_trust_store=use_system_trust_store,
                client_certificate=client_certificate,
            ),
            build_ssl=partial(
                build_ssl_context,
                use_system_trust_store=use_system_trust_store,
                client_certificate=client_certificate,
            ),
            read_proxies=partial(
                proxy_settings, ttl_seconds=self._policy.system_proxies_ttl_seconds
            ),
            build_transport=self._transport_builder(egress_proxy_url),
            limits=limits,
            with_client=False,
            egress_proxy_url=egress_proxy_url,
        )
        try:
            yield borrowed_transport_for(httpx2, entry.transport, self._settings)
        finally:
            await self._core.release(entry, owned=owned)

    @asynccontextmanager
    async def borrow_client(
        self,
        *,
        timeout: httpx2.Timeout,
        pool_class: PoolClass = "completion",
        use_system_trust_store: bool = False,
        client_certificate: ClientCertificate | None = None,
        follow_redirects: bool = False,
        headers: Mapping[str, str] | None = None,
        response_hooks: Sequence[ResponseHook] = (),
        limits: httpx2.Limits | None = None,
        egress_proxy_url: str | None = None,
    ) -> AsyncIterator[ScopedAsyncClient]:
        entry, owned = await self._core.acquire(
            http_module=httpx2,
            pool_class=pool_class,
            ssl_key=ssl_cache_key(
                use_system_trust_store=use_system_trust_store,
                client_certificate=client_certificate,
            ),
            build_ssl=partial(
                build_ssl_context,
                use_system_trust_store=use_system_trust_store,
                client_certificate=client_certificate,
            ),
            read_proxies=partial(
                proxy_settings, ttl_seconds=self._policy.system_proxies_ttl_seconds
            ),
            build_transport=self._transport_builder(egress_proxy_url),
            limits=limits,
            with_client=True,
            egress_proxy_url=egress_proxy_url,
        )
        assert entry.client is not None
        scoped: ScopedAsyncClient | None = None
        try:
            scoped = ScopedAsyncClient(
                entry.client,
                http_module=httpx2,
                timeout=timeout,
                follow_redirects=follow_redirects,
                headers=headers,
                response_hooks=response_hooks,
                pool_acquire_timeout_seconds=self._policy.pool_acquire_timeout_seconds,
            )
            yield scoped
        finally:
            if scoped is not None:
                await scoped.aclose()
            await self._core.release(entry, owned=owned)

    async def aclose(self) -> None:
        await self._core.aclose()


__all__ = [
    "DEFAULT_HTTP_TRANSPORT_POOL_POLICY",
    "UNUSED_SYNC_HTTP_CLIENT",
    "HttpTransportPool",
    "HttpTransportPoolPolicy",
    "PoolClass",
    "ScopedAsyncClient",
]
