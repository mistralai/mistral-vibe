"""Shared MCP stdio process pool without MCP SDK imports."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
import hashlib
import itertools
import logging
import time
from typing import Final, cast

from mistralai_vibe_local_harness.vibe._cancellation import finish_despite_cancellation
from mistralai_vibe_local_harness.vibe._mcp_models import (
    JsonObject,
    MCPClientConnection,
    MCPClientInfo,
    MCPNormalizedResult,
    MCPRemoteToolDescriptor,
    MCPRuntimeFailure,
    MCPSamplingCallback,
    MCPSamplingCompletion,
    McpStdioPoolPolicy,
    MCPTransportDisconnected,
    MCPTransportFactory,
    ResolvedMCPServerConfig,
)

# Safety guard against float overflow in exponential backoff doubling.
_MAX_BACKOFF_DOUBLINGS: Final[int] = 32
_LEASE_IDS = itertools.count(1)
logger = logging.getLogger(__name__)

type _StdioKey = tuple[str, MCPClientInfo | None]


def _operation_name(kind: str) -> str:
    if kind == "list":
        return "discovery"
    if kind == "read":
        return "resource read"
    return "call"


def _timeout_error(kind: str) -> MCPRuntimeFailure:
    return MCPRuntimeFailure(
        "mcp_timeout", f"MCP {_operation_name(kind)} timed out", retryable=True
    )


@dataclass(slots=True)
class _Request:
    kind: str
    name: str | None
    arguments: JsonObject | None
    deadline: float
    future: asyncio.Future[object]


class _PooledConnection:
    def __init__(
        self,
        factory: MCPTransportFactory,
        server: ResolvedMCPServerConfig,
        *,
        sampling_completion: MCPSamplingCompletion | None,
        policy: McpStdioPoolPolicy,
        clock: Callable[[], float],
    ) -> None:
        self._factory = factory
        self._server = server
        self._sampling_completion = (
            sampling_completion if server.sampling_enabled else None
        )
        self._policy = policy
        self._clock = clock
        self._requests: asyncio.Queue[_Request | None] = asyncio.Queue()
        self._worker: asyncio.Task[None] | None = None
        self._connection: MCPClientConnection | None = None
        self._inflight: _Request | None = None
        self._consecutive_crashes = 0
        self._next_retry_at = 0.0
        self._circuit_open = False
        self._closing = False
        self._closing_connection = False

    async def list_tools(
        self, *, timeout_s: float | None = None
    ) -> tuple[MCPRemoteToolDescriptor, ...]:
        effective_timeout = (
            self._server.startup_timeout_s if timeout_s is None else timeout_s
        )
        result = await self._request("list", None, None, effective_timeout)
        if not isinstance(result, tuple):
            raise TypeError("MCP list request returned an invalid result")
        return result

    async def call_tool(
        self, name: str, arguments: JsonObject, *, timeout_s: float | None = None
    ) -> MCPNormalizedResult:
        effective_timeout = (
            self._server.tool_timeout_s if timeout_s is None else timeout_s
        )
        result = await self._request("call", name, arguments, effective_timeout)
        if not isinstance(result, MCPNormalizedResult):
            raise TypeError("MCP call request returned an invalid result")
        return result

    async def read_resource(
        self, uri: str, *, timeout_s: float | None = None
    ) -> JsonObject:
        effective_timeout = (
            self._server.tool_timeout_s if timeout_s is None else timeout_s
        )
        result = await self._request("read", uri, None, effective_timeout)
        if not isinstance(result, dict):
            raise TypeError("MCP read request returned an invalid result")
        return cast(JsonObject, result)

    async def _request(
        self,
        kind: str,
        name: str | None,
        arguments: JsonObject | None,
        timeout_s: float,
    ) -> object:
        if self._closing:
            raise MCPTransportDisconnected("MCP stdio connection closed")
        self._ensure_worker()
        deadline = self._clock() + timeout_s
        future: asyncio.Future[object] = asyncio.get_running_loop().create_future()
        await self._requests.put(_Request(kind, name, arguments, deadline, future))
        try:
            return await asyncio.wait_for(future, timeout=timeout_s)
        except TimeoutError as exc:
            raise _timeout_error(kind) from exc

    def _ensure_worker(self) -> None:
        if self._closing:
            return
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(
                self._run(), name=f"mcp-stdio-{self._server.name}"
            )

    async def _next_request(self) -> _Request | None:
        while not self._closing:
            if self._connection is None or self._policy.idle_ttl_seconds is None:
                return await self._requests.get()
            try:
                return await asyncio.wait_for(
                    self._requests.get(), timeout=self._policy.idle_ttl_seconds
                )
            except TimeoutError:
                if self._requests.empty():
                    await self._close_connection()
        return None

    async def _run(self) -> None:
        try:
            while not self._closing:
                request = await self._next_request()
                if request is None or self._closing:
                    if request is not None and not request.future.done():
                        request.future.set_exception(
                            MCPTransportDisconnected("MCP stdio connection closed")
                        )
                    return
                if request.future.done():
                    continue
                if request.deadline - self._clock() <= 0:
                    request.future.set_exception(_timeout_error(request.kind))
                    continue
                self._inflight = request
                try:
                    result = await self._execute_with_reconnect(request)
                except asyncio.CancelledError:
                    if not request.future.done():
                        request.future.set_exception(
                            MCPTransportDisconnected("MCP stdio connection closed")
                        )
                    raise
                except BaseException as exc:
                    if not request.future.done():
                        request.future.set_exception(exc)
                else:
                    if not request.future.done():
                        request.future.set_result(result)
                finally:
                    self._inflight = None
        finally:
            self._closing_connection = True
            self._fail_pending()
            try:
                await self._close_connection()
            finally:
                self._fail_pending()

    async def _execute_with_reconnect(self, request: _Request) -> object:
        self._guard_crash_state()
        if request.future.done():
            return None
        if request.deadline - self._clock() <= 0:
            raise _timeout_error(request.kind)
        connection = await self._ensure_connection()
        if request.future.done():
            return None
        try:
            return await self._run_operation(connection, request)
        except MCPTransportDisconnected:
            await self._close_connection()
            if self._closing or request.future.done():
                raise
            if request.deadline - self._clock() <= 0:
                raise _timeout_error(request.kind) from None
            # Retry once immediately on a call-time disconnect without counting
            # call-time crashes against the shared spawn circuit breaker.
            connection = await self._ensure_connection()
            if request.future.done():
                return None
            try:
                return await self._run_operation(connection, request)
            except MCPTransportDisconnected:
                await self._close_connection()
                raise

    async def _run_operation(
        self, connection: MCPClientConnection, request: _Request
    ) -> object:
        remaining = request.deadline - self._clock()
        if remaining <= 0:
            raise _timeout_error(request.kind)
        if request.kind == "list":
            try:
                return await asyncio.wait_for(
                    connection.list_tools(), timeout=remaining
                )
            except TimeoutError as exc:
                raise _timeout_error(request.kind) from exc
        if request.kind == "read":
            if request.name is None:
                raise TypeError("MCP read request is incomplete")
            return await connection.read_resource(request.name, timeout_s=remaining)
        if request.name is None or request.arguments is None:
            raise TypeError("MCP call request is incomplete")
        return await connection.call_tool(
            request.name, request.arguments, timeout_s=remaining
        )

    def _guard_crash_state(self) -> None:
        now = self._clock()
        if self._circuit_open:
            if now < self._next_retry_at:
                raise MCPTransportDisconnected(
                    f"MCP stdio server {self._server.name!r} circuit breaker open after "
                    f"{self._consecutive_crashes} consecutive crashes"
                )
            return
        if now < self._next_retry_at:
            raise MCPTransportDisconnected(
                f"MCP stdio server {self._server.name!r} backing off after crash"
            )

    def _record_crash(self) -> None:
        self._consecutive_crashes += 1
        if self._consecutive_crashes >= self._policy.max_consecutive_crashes:
            self._circuit_open = True
            self._next_retry_at = self._clock() + self._policy.circuit_reset_seconds
            return
        exponent = min(self._consecutive_crashes - 1, _MAX_BACKOFF_DOUBLINGS)
        delay = min(
            self._policy.crash_backoff_max_s,
            self._policy.crash_backoff_base_s * (2**exponent),
        )
        self._next_retry_at = self._clock() + delay

    def _reset_crash_state(self) -> None:
        self._consecutive_crashes = 0
        self._next_retry_at = 0.0
        self._circuit_open = False

    async def _ensure_connection(self) -> MCPClientConnection:
        if self._connection is None:
            try:
                self._connection = await self._factory.open_stdio(
                    self._server, sampling_callback=self._sampling_callback()
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                self._record_crash()
                raise
            self._reset_crash_state()
        return self._connection

    def _sampling_callback(self) -> MCPSamplingCallback | None:
        if self._sampling_completion is None:
            return None
        from mistralai_vibe_local_harness.vibe._mcp_sampling import (
            build_sampling_callback,
        )

        return build_sampling_callback(self._sampling_completion)

    async def _close_connection(self) -> None:
        connection, self._connection = self._connection, None
        if connection is None:
            return
        previous = self._closing_connection
        self._closing_connection = True
        try:
            await asyncio.wait_for(
                connection.aclose(), timeout=self._policy.shutdown_timeout_s
            )
        except TimeoutError:
            logger.warning(
                "Timed out closing MCP stdio server %r after %.1fs",
                self._server.name,
                self._policy.shutdown_timeout_s,
            )
        except Exception:
            logger.warning(
                "Failed closing MCP stdio server %r", self._server.name, exc_info=True
            )
        finally:
            self._closing_connection = previous

    def _fail_pending(self) -> None:
        error = MCPTransportDisconnected("MCP stdio connection closed")
        if self._inflight is not None and not self._inflight.future.done():
            self._inflight.future.set_exception(error)
        while not self._requests.empty():
            request = self._requests.get_nowait()
            if request is not None and not request.future.done():
                request.future.set_exception(error)

    async def aclose(self) -> None:
        self._closing = True
        worker, self._worker = self._worker, None
        if worker is None:
            return
        if worker.done():
            if not worker.cancelled():
                await worker
            return
        # A cancelled close still runs the bounded stop to its end, not halfway.
        await finish_despite_cancellation(
            self._stop_worker(worker), name=f"mcp-stdio-close-{self._server.name}"
        )

    async def _stop_worker(self, worker: asyncio.Task[None]) -> None:
        await self._requests.put(None)
        _, pending = await asyncio.wait(
            {worker}, timeout=self._policy.shutdown_timeout_s
        )
        if pending:
            if not self._closing_connection:
                worker.cancel()
            _, still_pending = await asyncio.wait(
                {worker}, timeout=self._policy.shutdown_timeout_s
            )
            if still_pending:
                self._fail_pending()
                logger.warning(
                    "Timed out waiting for MCP stdio worker %r to stop after %.1fs",
                    self._server.name,
                    self._policy.shutdown_timeout_s,
                )
                return
        if worker.cancelled():
            return
        await worker


class MCPStdioPool:
    """One process per server and client identity, shared across leases and hosts.

    Callers hold a :class:`MCPStdioPoolLease` rather than the pool itself. A process
    outlives the lease that opened it and is torn down when the last lease releases it,
    so one Session disabling a server cannot take the process out from under another.
    """

    def __init__(
        self,
        factory: MCPTransportFactory | None = None,
        *,
        sampling_completion: MCPSamplingCompletion | None = None,
        policy: McpStdioPoolPolicy | None = None,
        clock: Callable[[], float] = time.monotonic,
        closed: bool = False,
    ) -> None:
        self._factory = factory
        self._sampling_completion = sampling_completion
        self._policy = policy or McpStdioPoolPolicy()
        self._clock = clock
        self._connections: dict[_StdioKey, _PooledConnection] = {}
        self._holders: dict[_StdioKey, set[MCPStdioPoolLease]] = {}
        self._lock = asyncio.Lock()
        self._closed = closed

    @property
    def policy(self) -> McpStdioPoolPolicy:
        return self._policy

    def lease(
        self,
        *,
        sampling_completion: MCPSamplingCompletion | None = None,
        principal_scope: str = "",
        client_info: MCPClientInfo | None = None,
    ) -> MCPStdioPoolLease:
        return MCPStdioPoolLease(
            self,
            sampling_completion=sampling_completion,
            principal_scope=principal_scope,
            client_info=client_info,
        )

    def _effective_sampling(
        self, lease: MCPStdioPoolLease
    ) -> MCPSamplingCompletion | None:
        return (
            lease._sampling_completion
            if lease._sampling_completion is not None
            else self._sampling_completion
        )

    def _lease_key(
        self, lease: MCPStdioPoolLease, server: ResolvedMCPServerConfig
    ) -> _StdioKey:
        effective = self._effective_sampling(lease)
        sampling_active = server.sampling_enabled and effective is not None
        return (
            _stdio_key(
                server,
                principal_scope=lease._principal_scope,
                lease_id=lease._lease_id if sampling_active else None,
            ),
            lease._client_info,
        )

    async def acquire(
        self, lease: MCPStdioPoolLease, server: ResolvedMCPServerConfig
    ) -> _PooledConnection:
        effective = self._effective_sampling(lease)
        key = self._lease_key(lease, server)
        async with self._lock:
            # Checked under the lock: a spawn racing ``aclose`` would outlive the pool
            # that is supposed to reap it.
            if self._closed:
                raise MCPTransportDisconnected("MCP stdio pool is closed")
            connection = self._connections.get(key)
            if connection is None:
                connection = _PooledConnection(
                    self._resolve_factory(lease._client_info),
                    server,
                    sampling_completion=effective if server.sampling_enabled else None,
                    policy=self._policy,
                    clock=self._clock,
                )
                self._connections[key] = connection
            self._holders.setdefault(key, set()).add(lease)
            return connection

    async def release(
        self, lease: MCPStdioPoolLease, server: ResolvedMCPServerConfig
    ) -> None:
        key = self._lease_key(lease, server)
        async with self._lock:
            connection = self._release_locked(lease, key)
        if connection is not None:
            await connection.aclose()

    async def release_all(self, lease: MCPStdioPoolLease) -> None:
        async with self._lock:
            released = [
                connection
                for key in tuple(self._holders)
                if (connection := self._release_locked(lease, key)) is not None
            ]
        await _close_all(released, "Failed to release MCP stdio connections")

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        async with self._lock:
            connections = list(self._connections.values())
            self._connections.clear()
            self._holders.clear()
        await _close_all(connections, "Failed to close MCP stdio pool")

    def _release_locked(
        self, lease: MCPStdioPoolLease, key: _StdioKey
    ) -> _PooledConnection | None:
        holders = self._holders.get(key)
        if holders is None:
            return None
        holders.discard(lease)
        if holders:
            return None
        del self._holders[key]
        return self._connections.pop(key, None)

    def _resolve_factory(
        self, client_info: MCPClientInfo | None
    ) -> MCPTransportFactory:
        if self._factory is not None:
            return self._factory
        from mistralai_vibe_local_harness.vibe._mcp_transport import (
            UnifiedMCPTransportFactory,
        )

        return UnifiedMCPTransportFactory(client_info=client_info)


class MCPStdioPoolLease:
    """One MCP Runtime's hold on the shared stdio processes."""

    def __init__(
        self,
        pool: MCPStdioPool,
        *,
        sampling_completion: MCPSamplingCompletion | None = None,
        principal_scope: str = "",
        client_info: MCPClientInfo | None = None,
    ) -> None:
        self._pool = pool
        self._client_info = client_info
        self._sampling_completion = sampling_completion
        self._principal_scope = principal_scope
        self._lease_id = next(_LEASE_IDS)

    async def list_tools(
        self, server: ResolvedMCPServerConfig, *, persistent: bool = False
    ) -> tuple[MCPRemoteToolDescriptor, ...]:
        connection = await self._pool.acquire(self, server)
        try:
            return await connection.list_tools(timeout_s=server.startup_timeout_s)
        finally:
            if not persistent:
                await self.close_server(server)

    async def call_tool(
        self, server: ResolvedMCPServerConfig, *, name: str, arguments: JsonObject
    ) -> MCPNormalizedResult:
        connection = await self._pool.acquire(self, server)
        return await connection.call_tool(
            name, arguments, timeout_s=server.tool_timeout_s
        )

    async def read_resource(
        self, server: ResolvedMCPServerConfig, *, uri: str
    ) -> JsonObject:
        connection = await self._pool.acquire(self, server)
        return await connection.read_resource(uri, timeout_s=server.tool_timeout_s)

    async def close_server(self, server: ResolvedMCPServerConfig) -> None:
        await self._pool.release(self, server)

    async def close_replaced_server(
        self, previous: ResolvedMCPServerConfig, replacement: ResolvedMCPServerConfig
    ) -> None:
        """Release a process when the pool's complete connection identity changes."""
        if self._pool._lease_key(self, previous) == self._pool._lease_key(
            self, replacement
        ):
            return
        await self.close_server(previous)

    async def aclose(self) -> None:
        await self._pool.release_all(self)


async def _close_all(connections: list[_PooledConnection], message: str) -> None:
    if not connections:
        return
    results = await asyncio.gather(
        *(connection.aclose() for connection in connections), return_exceptions=True
    )
    errors = [result for result in results if isinstance(result, BaseException)]
    if len(errors) == 1:
        raise errors[0]
    if errors:
        raise BaseExceptionGroup(message, errors)


def _stdio_key(
    server: ResolvedMCPServerConfig,
    *,
    principal_scope: str = "",
    lease_id: int | None = None,
) -> str:
    resolved_cwd = (
        str(server.cwd.expanduser().resolve()) if server.cwd is not None else ""
    )
    lease_part = "" if lease_id is None else f"lease={lease_id}"
    raw = "\0".join((
        server.authorization.server_fingerprint,
        # The program the configuration found, when it looked the command up:
        # a process started from another one is never shared with it.
        server.program or server.command or "",
        *server.args,
        "\x01",
        *(f"{key}={value}" for key, value in sorted(server.env.items())),
        "\x01",
        resolved_cwd,
        f"principal={principal_scope}",
        lease_part,
    ))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


__all__ = ["MCPStdioPool", "MCPStdioPoolLease", "McpStdioPoolPolicy"]
