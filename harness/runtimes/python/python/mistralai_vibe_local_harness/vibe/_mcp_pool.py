"""Shared MCP stdio process pool without MCP SDK imports."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import itertools
import logging
import math
import time
from typing import Final, Literal, cast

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
    MCPToolListing,
    MCPTransportDisconnected,
    MCPTransportFactory,
    MCPWatchedConnection,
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


def _not_sent(
    message: str, *, retry_after_s: int | None = None
) -> MCPTransportDisconnected:
    """A disconnect that came before the request reached any server process."""
    failure = MCPTransportDisconnected(message, retry_after_s=retry_after_s)
    failure.before_call_step = "initialize"
    return failure


def _cut_off(message: str) -> MCPTransportDisconnected:
    """A disconnect after the request may have reached the process: it may
    have run.
    """
    return MCPTransportDisconnected(message, retryable=False)


def _is_lost(connection: MCPClientConnection) -> bool:
    return isinstance(connection, MCPWatchedConnection) and connection.lost


@dataclass(slots=True)
class _ServerState:
    """Only these facts, never a process or its configuration, outlive the last lease."""

    crashes: int = 0
    next_retry_at: float = 0.0
    tools_changed_at: datetime | None = None


@dataclass(slots=True, eq=False)
class _Hold:
    """Why a lease holds a process: until it lets go (``kept``, for calls and
    reads), and for the one-off listings it runs on it.
    """

    kept: bool = False
    listings: int = 0


@dataclass(slots=True)
class _Request:
    kind: str
    name: str | None
    arguments: JsonObject | None
    deadline: float
    future: asyncio.Future[object]
    dispatched: bool = False

    def shutdown_error(self) -> MCPTransportDisconnected:
        if self.kind == "call" and not self.dispatched:
            return _not_sent("MCP stdio connection closed")
        return _cut_off("MCP stdio connection closed")

    def timeout_error(self) -> MCPRuntimeFailure:
        # Either the caller or the worker can observe the deadline first.
        failure = MCPRuntimeFailure(
            "mcp_timeout",
            f"MCP {_operation_name(self.kind)} timed out",
            retryable=not self.dispatched,
        )
        if self.kind == "call" and not self.dispatched:
            failure.before_call_step = "initialize"
        return failure


@dataclass(frozen=True, slots=True)
class _Lost:
    """The server process behind ``connection`` ended on its own."""

    connection: MCPClientConnection


class _PooledConnection:
    """One server process, started at the first request and again at the
    first request after it ends.

    A worker runs the requests one at a time. A process that fails to start,
    or ends on its own during a request or between requests, counts as a
    crash. Each crash in a row, until the server answers a request, makes the
    next start wait longer, up to the policy's circuit breaker; a request that
    comes while a start waits fails at once. A request the process ended
    under may have run: it fails and is never sent again. A request that
    never reached a process says so with ``before_call_step``.
    """

    def __init__(
        self,
        factory: MCPTransportFactory,
        server: ResolvedMCPServerConfig,
        *,
        sampling_completion: MCPSamplingCompletion | None,
        policy: McpStdioPoolPolicy,
        clock: Callable[[], float],
        state: _ServerState,
    ) -> None:
        self._factory = factory
        self._server = server
        self._sampling_completion = (
            sampling_completion if server.sampling_enabled else None
        )
        self._policy = policy
        self._clock = clock
        self._requests: asyncio.Queue[_Request | _Lost | None] = asyncio.Queue()
        self._worker: asyncio.Task[None] | None = None
        self._connection: MCPClientConnection | None = None
        self.state = state
        self.listing_only = True
        self._tool_change: Literal["startup", "dynamic"] | None = None
        self._inflight: _Request | None = None
        self._closing = False
        self._closing_connection = False

    async def list_tools(
        self, *, timeout_s: float | None = None
    ) -> tuple[MCPRemoteToolDescriptor, ...]:
        return (await self.list_tools_with_start(timeout_s=timeout_s)).descriptors

    async def list_tools_with_start(
        self, *, timeout_s: float | None = None
    ) -> MCPToolListing:
        effective_timeout = (
            self._server.startup_timeout_s if timeout_s is None else timeout_s
        )
        result = await self._request("list", None, None, effective_timeout)
        if not isinstance(result, MCPToolListing):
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
            raise _not_sent("MCP stdio connection closed")
        self._guard_crash_state()
        self._ensure_worker()
        deadline = self._clock() + timeout_s
        future: asyncio.Future[object] = asyncio.get_running_loop().create_future()
        request = _Request(kind, name, arguments, deadline, future)
        await self._requests.put(request)
        try:
            return await asyncio.wait_for(future, timeout=timeout_s)
        except TimeoutError as exc:
            raise request.timeout_error() from exc

    def _ensure_worker(self) -> None:
        if self._closing:
            return
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(
                self._run(), name=f"mcp-stdio-{self._server.name}"
            )

    async def _next_request(self) -> _Request | _Lost | None:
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
                item = await self._next_request()
                if item is None or self._closing:
                    if isinstance(item, _Request) and not item.future.done():
                        item.future.set_exception(
                            _not_sent("MCP stdio connection closed")
                        )
                    return
                if isinstance(item, _Lost):
                    await self._reap(item.connection)
                    continue
                request = item
                if request.future.done():
                    continue
                if request.deadline - self._clock() <= 0:
                    request.future.set_exception(request.timeout_error())
                    continue
                self._inflight = request
                try:
                    result = await self._execute(request)
                except asyncio.CancelledError:
                    if not request.future.done():
                        request.future.set_exception(request.shutdown_error())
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

    async def _execute(self, request: _Request) -> object:
        current = self._connection
        if current is not None and _is_lost(current):
            await self._reap(current)
            return None
        self._guard_crash_state()
        if request.future.done():
            return None
        if request.deadline - self._clock() <= 0:
            raise request.timeout_error()
        connection = await self._ensure_connection()
        if request.future.done():
            return None
        if self._closing:
            # The shutdown grace period only drains work already sent.
            raise _not_sent("MCP stdio connection closed")
        if _is_lost(connection):
            await self._reap(connection)
            return None
        try:
            result = await self._run_operation(
                connection, request, starting=current is None
            )
        except MCPRuntimeFailure as exc:
            if request.dispatched and exc.code == "mcp_timeout":
                exc.retryable = False
            if isinstance(exc, MCPTransportDisconnected) or _is_lost(connection):
                # The request reached the process, so it may have run: it is
                # never sent again, to this process or to the next one, and
                # its failure does not invite a resend either.
                exc.retryable = False
                await self._reap(connection, interrupted=exc)
            elif exc.code != "mcp_timeout":
                # The process outlived the request: its crashes, if any, are
                # no longer in a row.
                self._reset_crash_state()
            raise
        self._reset_crash_state()
        return result

    async def _run_operation(
        self, connection: MCPClientConnection, request: _Request, *, starting: bool
    ) -> object:
        remaining = request.deadline - self._clock()
        if remaining <= 0:
            raise request.timeout_error()
        if request.kind == "list":
            try:
                return await asyncio.wait_for(
                    self._list_tools(connection, starting=starting), timeout=remaining
                )
            except TimeoutError as exc:
                raise request.timeout_error() from exc
        if request.kind == "read":
            if request.name is None:
                raise TypeError("MCP read request is incomplete")
            return await connection.read_resource(request.name, timeout_s=remaining)
        if request.name is None or request.arguments is None:
            raise TypeError("MCP call request is incomplete")
        request.dispatched = True
        return await connection.call_tool(
            request.name, request.arguments, timeout_s=remaining
        )

    async def _list_tools(
        self, connection: MCPClientConnection, *, starting: bool
    ) -> MCPToolListing:
        # Date the cache entry at tools/list, not before initialization. A
        # startup notice invalidates older copies, not the list it precedes.
        changed = self.state.tools_changed_at
        started = datetime.now(UTC)
        descriptors = await connection.list_tools()
        if (
            starting
            and changed is not self.state.tools_changed_at
            and not _is_lost(connection)
        ):
            # The notice raced the first reply. Check once on the same process
            # within the original deadline. A later notice stays pending.
            changed = self.state.tools_changed_at
            started = datetime.now(UTC)
            descriptors = await connection.list_tools()
        if starting and self._tool_change and changed is self.state.tools_changed_at:
            # The successful list covers this notice, but a call may yet keep the process.
            self._tool_change = "startup"
        return MCPToolListing(descriptors, started)

    def _guard_crash_state(self) -> None:
        now = self._clock()
        if now >= self.state.next_retry_at:
            return
        # Whole seconds, rounded up: a caller that waits that long is let in.
        retry_after_s = max(1, math.ceil(self.state.next_retry_at - now))
        if self.state.crashes >= self._policy.max_consecutive_crashes:
            raise _not_sent(
                f"MCP stdio server {self._server.name!r} circuit breaker open after "
                f"{self.state.crashes} consecutive crashes",
                retry_after_s=retry_after_s,
            )
        raise _not_sent(
            f"MCP stdio server {self._server.name!r} backing off after crash",
            retry_after_s=retry_after_s,
        )

    def _record_crash(self) -> None:
        self.state.crashes += 1
        if self.state.crashes >= self._policy.max_consecutive_crashes:
            self.state.next_retry_at = (
                self._clock() + self._policy.circuit_reset_seconds
            )
            return
        exponent = min(self.state.crashes - 1, _MAX_BACKOFF_DOUBLINGS)
        delay = min(
            self._policy.crash_backoff_max_s,
            self._policy.crash_backoff_base_s * (2**exponent),
        )
        self.state.next_retry_at = self._clock() + delay

    def _reset_crash_state(self) -> None:
        self.state.crashes = 0
        self.state.next_retry_at = 0.0

    async def _ensure_connection(self) -> MCPClientConnection:
        if self._connection is not None:
            return self._connection
        try:
            connection = await self._factory.open_stdio(
                self._server, sampling_callback=self._sampling_callback()
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._record_crash()
            if isinstance(exc, MCPRuntimeFailure):
                exc.before_call_step = "initialize"
            raise
        self._connection = connection
        if isinstance(connection, MCPWatchedConnection):
            connection.observe(
                on_lost=lambda: self._connection_lost(connection),
                on_tools_changed=lambda: self._tools_changed(connection),
            )
        return connection

    def _connection_lost(self, connection: MCPClientConnection) -> None:
        # Reported from the connection's own tasks: the worker reaps it, in
        # turn with the requests.
        if connection is not self._connection or self._closing:
            return
        self._requests.put_nowait(_Lost(connection))
        self._ensure_worker()

    def _tools_changed(self, connection: MCPClientConnection) -> None:
        if connection is self._connection:
            self._tool_change = "dynamic"
            self.state.tools_changed_at = datetime.now(UTC)

    async def _reap(
        self,
        connection: MCPClientConnection,
        *,
        interrupted: MCPRuntimeFailure | None = None,
    ) -> None:
        """Close ``connection``, whose process ended on its own, as a crash.

        The next request starts a new process once the crash backoff allows.
        """
        if connection is not self._connection:
            return
        logger.warning(
            "MCP stdio server %r disconnected; restart deferred until after backoff",
            self._server.name,
        )
        self._record_crash()
        # Closing the SDK can take longer than the backoff or even the call
        # deadline. Settle this batch first, while we know which call ran.
        retry_after = max(0, math.ceil(self.state.next_retry_at - self._clock()))
        self._fail_pending(
            interrupted
            or _not_sent("MCP stdio server disconnected", retry_after_s=retry_after),
            retry_after_s=retry_after,
        )
        await self._close_connection()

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
        # A one-off list covers its startup notice regardless of whether the
        # child exits first, idles out, or the lease closes it. Shared and
        # dynamically changed lists must still expire with their process.
        change, self._tool_change = self._tool_change, None
        if change == "dynamic" or (change == "startup" and not self.listing_only):
            self.state.tools_changed_at = datetime.now(UTC)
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

    def _fail_pending(
        self,
        failure: MCPRuntimeFailure | None = None,
        *,
        retry_after_s: int | None = None,
    ) -> None:
        if self._inflight is not None and not self._inflight.future.done():
            self._inflight.future.set_exception(
                failure or self._inflight.shutdown_error()
            )
        while not self._requests.empty():
            item = self._requests.get_nowait()
            if isinstance(item, _Request) and not item.future.done():
                item.future.set_exception(
                    _not_sent(
                        "MCP stdio connection closed", retry_after_s=retry_after_s
                    )
                )

    def begin_close(self) -> None:
        self._closing = True

    async def aclose(self) -> None:
        self.begin_close()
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
        self._holders: dict[_StdioKey, dict[MCPStdioPoolLease, _Hold]] = {}
        # Keep cooldowns and invalidations across one-off listings without
        # keeping the worker or unbounded history of old environments.
        self._released: dict[_StdioKey, _ServerState] = {}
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
        """The server's connection, held for ``lease`` until it lets go."""
        connection, _ = await self._acquire(lease, server, listing=False)
        return connection

    async def _acquire(
        self,
        lease: MCPStdioPoolLease,
        server: ResolvedMCPServerConfig,
        *,
        listing: bool,
    ) -> tuple[_PooledConnection, _Hold]:
        """The server's connection and ``lease``'s hold on it, which keeps it
        until the lease lets go or, for a ``listing``, until ``_end_listing``.
        """
        effective = self._effective_sampling(lease)
        key = self._lease_key(lease, server)
        async with self._lock:
            # Checked under the lock: a spawn racing ``aclose`` would outlive the pool
            # that is supposed to reap it.
            if self._closed:
                raise _not_sent("MCP stdio pool is closed")
            connection = self._connections.get(key)
            if connection is None:
                connection = _PooledConnection(
                    self._resolve_factory(lease._client_info),
                    server,
                    sampling_completion=effective if server.sampling_enabled else None,
                    policy=self._policy,
                    clock=self._clock,
                    state=self._released.pop(key, None) or _ServerState(),
                )
                self._connections[key] = connection
            hold = self._holders.setdefault(key, {}).setdefault(lease, _Hold())
            if listing:
                hold.listings += 1
            else:
                # A retained lease may leave before the final listing finishes.
                connection.listing_only = False
                hold.kept = True
            return connection, hold

    async def _end_listing(
        self, lease: MCPStdioPoolLease, server: ResolvedMCPServerConfig, hold: _Hold
    ) -> None:
        """End a one-off listing ``hold`` was taken for: the lease lets go of
        the process unless it keeps it, or another of its listings runs on it.
        """
        key = self._lease_key(lease, server)
        async with self._lock:
            # The lease let go meanwhile: any hold it has now is another one.
            if self._holders.get(key, {}).get(lease) is not hold:
                return
            hold.listings -= 1
            if hold.kept or hold.listings:
                return
            connection = self._release_locked(lease, key)
        if connection is not None:
            await connection.aclose()

    def _tools_changed_at(self, key: _StdioKey) -> datetime | None:
        current = self._connections.get(key)
        state = current.state if current is not None else self._released.get(key)
        return state.tools_changed_at if state is not None else None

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
            self._released.clear()
        await _close_all(connections, "Failed to close MCP stdio pool")

    def _release_locked(
        self, lease: MCPStdioPoolLease, key: _StdioKey
    ) -> _PooledConnection | None:
        holders = self._holders.get(key)
        if holders is None:
            return None
        holders.pop(lease, None)
        if holders:
            return None
        del self._holders[key]
        connection = self._connections.pop(key)
        state = connection.state
        if state.crashes or state.tools_changed_at is not None:
            self._released[key] = state
            if len(self._released) > self._policy.max_released_states:
                del self._released[next(iter(self._released))]
        return connection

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
        """List the server's tools; unless ``persistent``, let go of the process
        after, unless this lease holds it for a call or read too, taken before
        or during the listing.
        """
        return (
            await self.list_tools_with_start(server, persistent=persistent)
        ).descriptors

    async def list_tools_with_start(
        self, server: ResolvedMCPServerConfig, *, persistent: bool = False
    ) -> MCPToolListing:
        connection, hold = await self._pool._acquire(
            self, server, listing=not persistent
        )
        try:
            return await connection.list_tools_with_start(
                timeout_s=server.startup_timeout_s
            )
        finally:
            if not persistent:
                await self._pool._end_listing(self, server, hold)

    def tools_changed_at(self, server: ResolvedMCPServerConfig) -> datetime | None:
        """Descriptors discovered before this instant need a fresh listing."""
        return self._pool._tools_changed_at(self._pool._lease_key(self, server))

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
    # A worker finishing startup can run before gather schedules its close.
    for connection in connections:
        connection.begin_close()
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
