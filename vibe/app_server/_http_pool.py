"""Process-shared HTTP transport pools for local and target runtimes."""

from __future__ import annotations

from contextlib import AbstractAsyncContextManager
import importlib
import threading
from typing import TYPE_CHECKING, Any, Literal, Protocol, cast

from vibe.utils.http import client_certificate, system_trust_store_enabled

if TYPE_CHECKING:
    from mistralai_vibe_local_harness.vibe import (
        HttpTransportPool as LocalHttpTransportPool,
        HttpTransportPoolPolicy as LocalHttpTransportPoolPolicy,
    )
    from vibe.core.llm.completion import UtilityCompletionBackend


class TargetHttpTransportPool(Protocol):
    """Subset of the target runtime's ``HttpTransportPool`` managed by Vibe."""

    @property
    def is_closed(self) -> bool: ...

    def borrow_client(
        self,
        *,
        pool_class: Literal["completion", "mcp", "catalogue"] = ...,
        follow_redirects: bool = ...,
    ) -> AbstractAsyncContextManager[Any]: ...

    async def aclose(self) -> None: ...


def _target_tls_config(pool_mod: Any, http_mod: Any) -> Any:
    cert = client_certificate()
    target_cert = (
        http_mod.ClientCertificate(
            cert_file=cert.cert_file,
            key_file=cert.key_file,
            key_password=cert.key_password,
        )
        if cert is not None
        else None
    )
    return pool_mod.HttpTlsConfig(
        use_system_trust_store=system_trust_store_enabled(),
        client_certificate=target_cert,
    )


class SharedHttpTransportPool:
    """Process-wide owner of the local and target runtime HTTP transport pools.

    Each runtime's pool is created lazily on first use so a local-only process
    never imports the target runtime. Returns ``None`` for ``target`` when the
    installed ``mistralai-vibe-harness`` release predates ``runtime.http_pool``.
    """

    def __init__(
        self,
        *,
        local_policy: LocalHttpTransportPoolPolicy | None = None,
        target_policy: object | None = None,
    ) -> None:
        self._local_policy = local_policy
        self._target_policy = target_policy
        self._lock = threading.Lock()
        self._local_pool: LocalHttpTransportPool | None = None
        self._target_pool: TargetHttpTransportPool | None = None
        self._target_unavailable = False
        self._closed = False

    @property
    def local(self) -> LocalHttpTransportPool:
        with self._lock:
            if self._local_pool is None:
                from mistralai_vibe_local_harness.vibe import HttpTransportPool

                self._local_pool = HttpTransportPool(
                    self._local_policy, closed=self._closed
                )
            return self._local_pool

    @property
    def target(self) -> TargetHttpTransportPool | None:
        with self._lock:
            if self._target_pool is not None:
                return self._target_pool
            if self._target_unavailable:
                return None
            try:
                pool_mod = importlib.import_module(
                    "mistralai.vibe.harness.runtime.http_pool"
                )
                http_mod = importlib.import_module(
                    "mistralai.vibe.harness.runtime.http"
                )
            except ModuleNotFoundError:
                self._target_unavailable = True
                return None
            self._target_pool = cast(
                TargetHttpTransportPool,
                pool_mod.HttpTransportPool(
                    policy=(
                        self._target_policy
                        or pool_mod.DEFAULT_HTTP_TRANSPORT_POOL_POLICY
                    ),
                    tls_provider=lambda: _target_tls_config(pool_mod, http_mod),
                    closed=self._closed,
                ),
            )
            return self._target_pool

    async def close(self) -> None:
        with self._lock:
            self._closed = True
            local_pool = self._local_pool
            target_pool = self._target_pool
        first_error: BaseException | None = None
        for pool in (local_pool, target_pool):
            if pool is None:
                continue
            try:
                await pool.aclose()
            except BaseException as exc:
                if first_error is None:
                    first_error = exc
        if first_error is not None:
            raise first_error


def utility_completion_backend_for(
    runtime_type: Literal["local", "target"],
    http_pool: SharedHttpTransportPool | None = None,
) -> UtilityCompletionBackend | None:
    if runtime_type != "target":
        return None
    from vibe.app_server._target_utility_completion import (
        TargetUtilityCompletionBackend,
    )

    return TargetUtilityCompletionBackend(
        http_transport_pool=None if http_pool is None else http_pool.target
    )


__all__ = [
    "SharedHttpTransportPool",
    "TargetHttpTransportPool",
    "utility_completion_backend_for",
]
