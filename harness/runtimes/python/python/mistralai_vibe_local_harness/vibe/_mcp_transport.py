"""MCP SDK and HTTPX2 boundary for Unified Harness transports."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import AsyncExitStack
import importlib.metadata
import json
import logging
import os
import random
import tempfile
import time
from types import TracebackType
from typing import Any, Final, Protocol, Self, cast
from urllib.parse import urlsplit

import anyio
import httpx2
from mcp import ClientSession
from mcp.client.auth import OAuthFlowError
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import MCPError
from mcp.types import (
    CONNECTION_CLOSED,
    Implementation,
    PaginatedRequestParams,
    ReadResourceRequest,
    ReadResourceRequestParams,
    ReadResourceResult,
    ToolListChangedNotification,
)
from pydantic import JsonValue, TypeAdapter

from mistralai_vibe_local_harness.vibe._http_transport import (
    egress_proxy_transport,
    env_proxy_transport,
    keepalive_socket_options,
    proxy_settings,
)
from mistralai_vibe_local_harness.vibe._mcp_before_call import BeforeCallStep
from mistralai_vibe_local_harness.vibe._mcp_command import (
    names_a_path,
    not_found_message,
    path_not_found_message,
    working_folder,
)
from mistralai_vibe_local_harness.vibe._mcp_models import (
    JsonObject,
    JsonSchema,
    MCPAuthorizationRejected,
    MCPAuthorizationSnapshot,
    MCPClientConnection,
    MCPClientInfo,
    MCPCommandNotFound,
    MCPHTTPStatusFailure,
    MCPHTTPTransportPolicy,
    MCPNormalizedResult,
    MCPRemoteToolDescriptor,
    MCPRuntimeFailure,
    MCPSamplingCallback,
    MCPTransportDisconnected,
    MCPTransportFactory,
    ResolvedMCPServerConfig,
)
from mistralai_vibe_local_harness.vibe._mcp_stdio_reader import (
    install_message_joining_reader,
)
from mistralai_vibe_local_harness.vibe._ssl import build_ssl_context

logger = logging.getLogger(__name__)

# Process-wide, on purpose: the SDK builds its stdout reader inside `stdio_client`,
# so every stdio client of the process reads through the replacement; see
# `_mcp_stdio_reader`.
install_message_joining_reader()

_JSON_VALUE = TypeAdapter(JsonValue)
_JSON_SCHEMA = TypeAdapter(JsonSchema)
_TRANSPORT_FAILURES = (
    anyio.BrokenResourceError,
    anyio.ClosedResourceError,
    BrokenPipeError,
    ConnectionError,
    EOFError,
)
_MAX_TOOLS_LIST_PAGES = 1_000
_MAX_DISCOVERED_TOOLS = 1_000
_TRANSIENT_STATUSES: Final = frozenset({502, 503, 504})
_PRE_CALL_METHODS = frozenset({"initialize", "notifications/initialized", "tools/list"})


def _vibe_distribution() -> tuple[str, str | None]:
    """The name and version of the installed distribution that ships this Runtime.

    The combined ``mistral-vibe`` package, else the standalone Harness. The
    version is None when the distribution's metadata has none.
    """
    try:
        return "mistral-vibe", importlib.metadata.version("mistral-vibe")
    except importlib.metadata.PackageNotFoundError:
        name = "mistralai-vibe-local-harness"
        return name, importlib.metadata.version(name)


def _vibe_client_info(name: str, version: str | None) -> Implementation | None:
    """The `clientInfo` naming the distribution, or None for the MCP SDK default.

    A distribution whose metadata has no usable version keeps the SDK default
    rather than failing at import and taking every MCP transport down with it.
    """
    if not version:
        logger.warning(
            "Distribution %s has no usable version; MCP servers will see the MCP"
            " SDK default clientInfo",
            name,
        )
        return None
    return Implementation(name=name, version=version)


_VIBE_DISTRIBUTION_NAME, _VIBE_DISTRIBUTION_VERSION = _vibe_distribution()

# Default User-Agent of MCP HTTP calls; the host overrides it per product
# (``MCPHTTPTransportPolicy.user_agent``) for connectors-gateway attribution.
_VIBE_CLI_USER_AGENT = f"MistralAI-VibeCLI/{_VIBE_DISTRIBUTION_VERSION}"

# The `clientInfo` of the MCP handshake, so a server, stdio ones included, can
# tell which client calls it. Without it, the MCP SDK names itself ("mcp" 0.1.0).
_VIBE_CLIENT_INFO = _vibe_client_info(
    _VIBE_DISTRIBUTION_NAME, _VIBE_DISTRIBUTION_VERSION
)

# The request `_meta` key that tells a Mistral-hosted MCP server which Vibe session made a
# tool call, so its analytics join the session's own events and traces.
SESSION_ID_META_KEY = "ai.mistral/session_id"


def session_request_meta(session_id: str | None, url: str | None) -> JsonObject | None:
    """The `_meta` naming the Vibe session, for a server Mistral hosts; None for any other.

    Third-party MCP servers never receive the session id.
    """
    if session_id is None or url is None:
        return None
    host = (urlsplit(url).hostname or "").lower()
    if host != "mistral.ai" and not host.endswith(".mistral.ai"):
        return None
    return {SESSION_ID_META_KEY: session_id}


def _resolve_client_info(client_info: MCPClientInfo | None) -> Implementation | None:
    if client_info is None:
        return _VIBE_CLIENT_INFO
    return Implementation(name=client_info.name, version=client_info.version)


class UnifiedMCPTransportFactory(MCPTransportFactory):
    def __init__(self, *, client_info: MCPClientInfo | None = None) -> None:
        self._client_info = client_info

    async def open_stdio(
        self,
        server: ResolvedMCPServerConfig,
        *,
        sampling_callback: MCPSamplingCallback | None,
    ) -> MCPClientConnection:
        return await _StdioConnection.open(
            server, sampling_callback=sampling_callback, client_info=self._client_info
        )


async def discover_http(
    server: ResolvedMCPServerConfig,
    authorization: MCPAuthorizationSnapshot,
    *,
    http_transport_policy: MCPHTTPTransportPolicy,
    sampling_callback: MCPSamplingCallback | None = None,
) -> tuple[MCPRemoteToolDescriptor, ...]:
    if not server.url:
        raise MCPRuntimeFailure(
            "mcp_invalid_configuration", "MCP HTTP server has no URL"
        )
    try:
        async with _http_session(
            server,
            authorization,
            http_transport_policy,
            sampling_callback=sampling_callback,
        ) as session:
            return await _list_all_tools(session)
    except asyncio.CancelledError:
        raise
    except BaseException as exc:
        raise _translate_failure(exc, operation="discovery") from exc


async def call_http(
    server: ResolvedMCPServerConfig,
    authorization: MCPAuthorizationSnapshot,
    *,
    http_transport_policy: MCPHTTPTransportPolicy,
    tool_name: str,
    arguments: JsonObject,
    sampling_callback: MCPSamplingCallback | None = None,
    meta: JsonObject | None = None,
) -> MCPNormalizedResult:
    if not server.url:
        raise MCPRuntimeFailure(
            "mcp_invalid_configuration", "MCP HTTP server has no URL"
        )
    step: BeforeCallStep | None = "initialize"
    try:
        async with _http_session(
            server,
            authorization,
            http_transport_policy,
            sampling_callback=sampling_callback,
            allow_retry=lambda: step is not None,
        ) as session:
            step = "tools/list"
            await _list_tools_through(session, tool_name)
            step = None
            result = await session.call_tool(
                tool_name,
                cast(dict[str, Any], arguments),
                read_timeout_seconds=server.tool_timeout_s,
                meta=cast(Any, meta),
            )
            return _normalize_result(result)
    except asyncio.CancelledError:
        raise
    except BaseException as exc:
        failure = _translate_failure(
            exc, operation="call" if step is None else f"{step} before the call"
        )
        # Before `tools/call` was sent, the tool has not run.
        failure.before_call_step = step
        raise failure from exc


async def _list_tools_through(session: ClientSession, tool_name: str) -> None:
    """List the server's tools up to the page that names *tool_name*.

    The MCP SDK checks a call's result against its tool's output schema, and lists
    the tools to learn that schema when the session has not, after the call. There,
    a failed listing reports a tool that ran as failed, and its side effects repeat
    when the call is tried again. Listed before the call, a failed listing means the
    tool has not run. When no page names the tool, or the server repeats a cursor,
    the call still runs, and the SDK lists after it as it did before.
    """
    cursor: str | None = None
    seen_cursors: set[str] = set()
    for _ in range(_MAX_TOOLS_LIST_PAGES):
        page = await session.list_tools(
            params=None if cursor is None else PaginatedRequestParams(cursor=cursor)
        )
        if any(tool.name == tool_name for tool in page.tools):
            return
        cursor = page.next_cursor
        if cursor is None or cursor in seen_cursors:
            return
        seen_cursors.add(cursor)


async def read_resource_http(
    server: ResolvedMCPServerConfig,
    authorization: MCPAuthorizationSnapshot,
    *,
    http_transport_policy: MCPHTTPTransportPolicy,
    uri: str,
    sampling_callback: MCPSamplingCallback | None = None,
) -> JsonObject:
    if not server.url:
        raise MCPRuntimeFailure(
            "mcp_invalid_configuration", "MCP HTTP server has no URL"
        )
    try:
        async with _http_session(
            server,
            authorization,
            http_transport_policy,
            sampling_callback=sampling_callback,
        ) as session:
            return await _read_resource(session, uri, timeout_s=server.tool_timeout_s)
    except asyncio.CancelledError:
        raise
    except BaseException as exc:
        raise _translate_failure(exc, operation="resource read") from exc


class _HttpSessionContext:
    def __init__(
        self,
        server: ResolvedMCPServerConfig,
        authorization: MCPAuthorizationSnapshot,
        http_transport_policy: MCPHTTPTransportPolicy,
        sampling_callback: MCPSamplingCallback | None,
        allow_retry: Callable[[], bool] | None = None,
    ) -> None:
        self._server = server
        self._authorization = authorization
        self._http_transport_policy = http_transport_policy
        self._sampling_callback = sampling_callback
        self._allow_retry = allow_retry or (lambda: True)
        self._stack = AsyncExitStack()

    async def __aenter__(self) -> ClientSession:
        server = self._server
        logger.debug("Opening MCP HTTP session for %r (%s)", server.name, server.url)
        try:
            pool = self._http_transport_policy.http_transport_pool
            if pool is not None:
                borrowed = await self._stack.enter_async_context(
                    pool.borrow_transport(
                        pool_class="mcp",
                        use_system_trust_store=(
                            self._http_transport_policy.enable_system_trust_store
                        ),
                        client_certificate=(
                            self._http_transport_policy.client_certificate
                        ),
                        egress_proxy_url=self._http_transport_policy.egress_proxy_url,
                    )
                )
                client = await self._stack.enter_async_context(
                    _build_http_client(
                        authorized_url=cast(str, server.url),
                        # The MCP SDK follows same-origin redirects itself and refuses others.
                        follow_redirects=False,
                        headers=dict(self._authorization.headers),
                        timeout=httpx2.Timeout(
                            server.startup_timeout_s, read=server.tool_timeout_s
                        ),
                        policy=self._http_transport_policy,
                        transport=borrowed,
                        allow_retry=self._allow_retry,
                    )
                )
            else:
                client = await self._stack.enter_async_context(
                    await _build_http_client_off_loop(
                        authorized_url=cast(str, server.url),
                        # The MCP SDK follows same-origin redirects itself and refuses others.
                        follow_redirects=False,
                        headers=dict(self._authorization.headers),
                        timeout=httpx2.Timeout(
                            server.startup_timeout_s, read=server.tool_timeout_s
                        ),
                        policy=self._http_transport_policy,
                        allow_retry=self._allow_retry,
                    )
                )
            # A tool result, such as a long file or an image, often arrives as one
            # server-sent event over the SDK's default 1 MiB cap. Lift the cap here:
            # results are bounded where they reach the model, not at the transport.
            read, write = await self._stack.enter_async_context(
                streamable_http_client(
                    cast(str, server.url), http_client=client, max_sse_event_size=None
                )
            )
            session = await self._stack.enter_async_context(
                ClientSession(
                    read,
                    write,
                    read_timeout_seconds=server.startup_timeout_s,
                    sampling_callback=cast(Any, self._sampling_callback),
                    client_info=_resolve_client_info(
                        self._http_transport_policy.client_info
                    ),
                )
            )
            await session.initialize()
        except BaseException as exc:
            # __aexit__ only runs once __aenter__ returns, so a failed handshake here
            # would leak the entered
            # streamable-HTTP client. Its async generator is then finalized by the
            # garbage collector on a *different* task, which raises "Attempted to exit
            # cancel scope in a different task than it was entered in" as an unretrieved
            # task exception. Tear the transport down here, on the task that entered it.
            logger.debug(
                "MCP HTTP session entry failed for %r (%s): %s; closing transport in-task",
                server.name,
                server.url,
                type(exc).__name__,
            )
            teardown_error = await self._aclose_after_failed_entry()
            logger.debug(
                "MCP HTTP transport closed after failed entry for %r (%s)",
                server.name,
                server.url,
            )
            # The MCP SDK cancels its internal task-group scope when the handshake
            # fails, so `initialize()` raises a CancelledError while the concrete cause
            # (e.g. a 401) only surfaces when the transport is torn down. Prefer that
            # concrete cause so discovery can translate and isolate the source instead
            # of the bare CancelledError aborting session open. A genuine cancellation
            # (teardown also cancelled) still propagates untouched.
            if teardown_error is not None and not _is_cancellation(teardown_error):
                raise teardown_error from exc
            raise
        logger.debug("MCP HTTP session ready for %r (%s)", server.name, server.url)
        return session

    async def _aclose_after_failed_entry(self) -> BaseException | None:
        try:
            await self._stack.aclose()
        except BaseException as exc:
            return exc
        return None

    async def __aexit__(
        self, exception_type: object, exception: object, traceback: object
    ) -> None:
        logger.debug(
            "Closing MCP HTTP session for %r (%s)", self._server.name, self._server.url
        )
        await self._stack.aclose()


def _http_session(
    server: ResolvedMCPServerConfig,
    authorization: MCPAuthorizationSnapshot,
    http_transport_policy: MCPHTTPTransportPolicy,
    *,
    sampling_callback: MCPSamplingCallback | None,
    allow_retry: Callable[[], bool] | None = None,
) -> _HttpSessionContext:
    return _HttpSessionContext(
        server, authorization, http_transport_policy, sampling_callback, allow_retry
    )


class _StdioWatch:
    """What a stdio session reports on its own: that it stopped reading from
    the server, and that the server said its tools changed.

    The session stops reading when the server process exits, which closes its
    output, or when its read loop fails. Either ends the connection: the MCP
    SDK fails every request of the session from then on. Until ``observe``
    names the callbacks, both are kept for them.
    """

    def __init__(self) -> None:
        self.ended = False
        self.closing = False
        self._tools_changed = False
        self._on_lost: Callable[[], None] | None = None
        self._on_tools_changed: Callable[[], None] | None = None

    def observe(
        self, *, on_lost: Callable[[], None], on_tools_changed: Callable[[], None]
    ) -> None:
        self._on_lost = on_lost
        self._on_tools_changed = on_tools_changed
        if self._tools_changed:
            self._tools_changed = False
            _notify(on_tools_changed)
        if self.ended and not self.closing:
            _notify(on_lost)

    def end(self) -> None:
        if self.ended:
            return
        self.ended = True
        if not self.closing and self._on_lost is not None:
            _notify(self._on_lost)

    async def receive(self, message: object) -> None:
        """The session's ``message_handler``: server notifications and the
        transport errors the session does not raise.
        """
        if not isinstance(message, ToolListChangedNotification):
            return
        if self._on_tools_changed is None:
            self._tools_changed = True
            return
        _notify(self._on_tools_changed)


def _notify(callback: Callable[[], None]) -> None:
    try:
        callback()
    except Exception:
        logger.warning("An MCP stdio connection observer failed", exc_info=True)


class _ReceiveStream[T](Protocol):
    async def receive(self) -> T: ...

    async def aclose(self) -> None: ...


class _WatchedReadStream[T]:
    """The stream a session reads the server from, telling ``watch`` when the
    session stops reading it: at its end, or when the session closes it.
    """

    def __init__(self, stream: _ReceiveStream[T], watch: _StdioWatch) -> None:
        self._stream = stream
        self._watch = watch

    @property
    def last_context(self) -> object:
        # The session reads it, when present, with each message.
        return getattr(self._stream, "last_context", None)

    async def receive(self) -> T:
        try:
            return await self._stream.receive()
        except (anyio.EndOfStream, anyio.ClosedResourceError):
            self._watch.end()
            raise

    async def aclose(self) -> None:
        self._watch.end()
        await self._stream.aclose()

    def __aiter__(self) -> Self:
        return self

    async def __anext__(self) -> T:
        try:
            return await self.receive()
        except anyio.EndOfStream:
            raise StopAsyncIteration from None

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> bool | None:
        await self.aclose()
        return None


class _StdioConnection(MCPClientConnection):
    def __init__(
        self,
        stack: AsyncExitStack,
        session: ClientSession,
        stderr: Any,
        watch: _StdioWatch,
    ) -> None:
        self._stack = stack
        self._session = session
        self._stderr = stderr
        self._watch = watch
        self._closed = False

    @classmethod
    async def open(
        cls,
        server: ResolvedMCPServerConfig,
        *,
        sampling_callback: MCPSamplingCallback | None,
        client_info: MCPClientInfo | None,
    ) -> Self:
        if not server.command:
            raise MCPRuntimeFailure(
                "mcp_invalid_configuration", "MCP stdio server has no command"
            )
        if server.command_not_found is not None:
            raise MCPCommandNotFound(server.command_not_found)
        # The program the Runtime looked up for this configuration, never
        # looked up again: its descriptors and its pooled process name it.
        command = server.program or server.command
        if server.program is not None and not os.path.isfile(server.program):
            # Gone since the configuration found it.
            raise MCPCommandNotFound(
                path_not_found_message(server.command, working_folder(server.cwd))
                if names_a_path(server.command)
                else not_found_message(server.command)
            )
        stack = AsyncExitStack()
        stderr = tempfile.TemporaryFile(mode="w+", encoding="utf-8")
        watch = _StdioWatch()
        try:
            read, write = await stack.enter_async_context(
                stdio_client(
                    StdioServerParameters(
                        command=command,
                        args=list(server.args),
                        env=dict(server.env) or None,
                        cwd=str(server.cwd) if server.cwd is not None else None,
                    ),
                    errlog=stderr,
                )
            )
            session = await stack.enter_async_context(
                ClientSession(
                    _WatchedReadStream(read, watch),
                    write,
                    read_timeout_seconds=server.startup_timeout_s,
                    sampling_callback=cast(Any, sampling_callback),
                    message_handler=watch.receive,
                    client_info=_resolve_client_info(client_info),
                )
            )
            await session.initialize()
        except asyncio.CancelledError:
            await stack.aclose()
            stderr.close()
            raise
        except BaseException as exc:
            await stack.aclose()
            _log_stderr(stderr)
            stderr.close()
            raise _translate_failure(exc, operation="stdio startup") from exc
        return cls(stack, session, stderr, watch)

    @property
    def lost(self) -> bool:
        return self._watch.ended and not self._watch.closing

    def observe(
        self, *, on_lost: Callable[[], None], on_tools_changed: Callable[[], None]
    ) -> None:
        self._watch.observe(on_lost=on_lost, on_tools_changed=on_tools_changed)

    async def list_tools(self) -> tuple[MCPRemoteToolDescriptor, ...]:
        try:
            return await _list_all_tools(self._session)
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            raise self._failure(exc, operation="discovery") from exc

    async def call_tool(
        self, name: str, arguments: JsonObject, *, timeout_s: float
    ) -> MCPNormalizedResult:
        try:
            result = await self._session.call_tool(
                name, cast(dict[str, Any], arguments), read_timeout_seconds=timeout_s
            )
            return _normalize_result(result)
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            raise self._failure(exc, operation="call") from exc

    async def read_resource(self, uri: str, *, timeout_s: float) -> JsonObject:
        try:
            return await _read_resource(self._session, uri, timeout_s=timeout_s)
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            raise self._failure(exc, operation="resource read") from exc

    def _failure(self, exc: BaseException, *, operation: str) -> MCPRuntimeFailure:
        # Once the session stopped reading, the MCP SDK fails each request with
        # CONNECTION_CLOSED. A server may send that code too, for an error of
        # its own: only the ended session tells the two apart.
        if self._watch.ended and any(
            isinstance(nested, MCPError) and nested.code == CONNECTION_CLOSED
            for nested in _flatten_exceptions(exc)
        ):
            # The request may have reached the server before the session
            # ended, so the tool may have run.
            return MCPTransportDisconnected(
                f"MCP {operation} transport disconnected", retryable=False
            )
        return _translate_failure(exc, operation=operation)

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._watch.closing = True
        try:
            await self._stack.aclose()
        finally:
            _log_stderr(self._stderr)
            self._stderr.close()


async def _list_all_tools(
    session: ClientSession,
) -> tuple[MCPRemoteToolDescriptor, ...]:
    descriptors: list[MCPRemoteToolDescriptor] = []
    cursor: str | None = None
    seen_cursors: set[str] = set()
    while True:
        if len(seen_cursors) >= _MAX_TOOLS_LIST_PAGES:
            raise MCPRuntimeFailure(
                "mcp_pagination_limit", "MCP tools/list returned too many pages"
            )
        page = await session.list_tools(
            params=None if cursor is None else PaginatedRequestParams(cursor=cursor)
        )
        descriptors.extend(_normalize_descriptor(tool) for tool in page.tools)
        if len(descriptors) > _MAX_DISCOVERED_TOOLS:
            raise MCPRuntimeFailure(
                "mcp_descriptor_limit", "MCP server returned too many tools"
            )
        next_cursor = page.next_cursor
        if next_cursor is None:
            return tuple(descriptors)
        if next_cursor in seen_cursors:
            raise MCPRuntimeFailure(
                "mcp_invalid_pagination", "MCP tools/list repeated a cursor"
            )
        seen_cursors.add(next_cursor)
        cursor = next_cursor


def _normalize_descriptor(value: object) -> MCPRemoteToolDescriptor:
    raw = _model_dump(value)
    name = raw.get("name")
    if not isinstance(name, str) or not name:
        raise MCPRuntimeFailure(
            "mcp_invalid_descriptor", "MCP tool descriptor has no name"
        )
    description = raw.get("description")
    input_schema = _JSON_SCHEMA.validate_python(raw.get("inputSchema", {}))
    output_raw = raw.get("outputSchema")
    output_schema = (
        None if output_raw is None else _JSON_SCHEMA.validate_python(output_raw)
    )
    return MCPRemoteToolDescriptor(
        remote_name=name,
        description=description if isinstance(description, str) else "",
        input_schema=input_schema,
        output_schema=output_schema,
        annotations=_JSON_VALUE.validate_python(raw.get("annotations")),
        meta=_JSON_VALUE.validate_python(raw.get("_meta")),
    )


async def _read_resource(
    session: ClientSession, uri: str, *, timeout_s: float
) -> JsonObject:
    # The session's own read timeout is the startup one: give this read the
    # same time as a tool call, as `call_tool` does.
    with anyio.fail_after(timeout_s):
        result = await session.send_request(
            ReadResourceRequest(params=ReadResourceRequestParams(uri=uri)),
            ReadResourceResult,
            request_read_timeout_seconds=timeout_s,
        )
    return _normalize_resource(result)


def _normalize_resource(value: object) -> JsonObject:
    """The ``resources/read`` result as MCP JSON: its contents and ``_meta``."""
    raw = _model_dump(value)
    contents = _JSON_VALUE.validate_python(raw.get("contents", []))
    if not isinstance(contents, list) or not all(
        isinstance(item, dict) for item in contents
    ):
        raise MCPRuntimeFailure(
            "mcp_invalid_result", "MCP resource contents are not a list of objects"
        )
    normalized: JsonObject = {
        "contents": [
            _without_nulls(cast(dict[str, JsonValue], item)) for item in contents
        ]
    }
    meta = _JSON_VALUE.validate_python(raw.get("_meta"))
    if meta is not None:
        normalized["_meta"] = meta
    return normalized


def _normalize_result(value: object) -> MCPNormalizedResult:
    raw = _model_dump(value)
    raw_content = raw.get("content", [])
    if not isinstance(raw_content, list):
        raise MCPRuntimeFailure(
            "mcp_invalid_result", "MCP tool result content is not a list"
        )
    content: list[JsonObject] = []
    for block in raw_content:
        normalized = _JSON_VALUE.validate_python(block)
        if not isinstance(normalized, dict):
            raise MCPRuntimeFailure(
                "mcp_invalid_result", "MCP tool result block is not an object"
            )
        block_type = normalized.get("type")
        if block_type not in {"text", "image", "audio", "resource_link", "resource"}:
            raise MCPRuntimeFailure(
                "mcp_invalid_result", "MCP tool result has an unsupported content block"
            )
        content.append(_without_unset_fields(normalized))
    structured = _JSON_VALUE.validate_python(raw.get("structuredContent"))
    meta_raw = _JSON_VALUE.validate_python(raw.get("_meta"))
    if meta_raw is not None and not isinstance(meta_raw, dict):
        raise MCPRuntimeFailure("mcp_invalid_result", "MCP result metadata is invalid")
    is_error = raw.get("isError", False)
    if not isinstance(is_error, bool):
        raise MCPRuntimeFailure("mcp_invalid_result", "MCP isError is not a boolean")
    return MCPNormalizedResult(
        content=tuple(content),
        structured_content=structured,
        meta=cast(JsonObject | None, meta_raw),
        is_error=is_error,
    )


def _without_unset_fields(block: dict[str, JsonValue]) -> JsonObject:
    """``block`` without the null fields the SDK dump fills in for unset ones.

    The dump keeps ``None`` fields, so a resource link without icons arrives
    as ``"icons": null`` where the Harness block wants a list, and would fail
    the whole call. Only the block and its SDK-modelled parts (annotations,
    embedded resource, icons) are cleaned: ``_meta`` and the other values are
    the server's own JSON and keep their nulls.
    """
    cleaned: JsonObject = {}
    for key, value in block.items():
        if value is None:
            continue
        if key in {"annotations", "resource"} and isinstance(value, dict):
            value = _without_nulls(value)
        elif key == "icons" and isinstance(value, list):
            value = [
                _without_nulls(icon) if isinstance(icon, dict) else icon
                for icon in value
            ]
        cleaned[key] = value
    return cleaned


def _without_nulls(value: dict[str, JsonValue]) -> JsonObject:
    return {key: inner for key, inner in value.items() if inner is not None}


def _model_dump(value: object) -> dict[str, Any]:
    dump = getattr(value, "model_dump", None)
    if not callable(dump):
        raise MCPRuntimeFailure(
            "mcp_invalid_payload", "MCP SDK returned an invalid value"
        )
    raw = dump(mode="json", by_alias=True, exclude_none=False)
    if not isinstance(raw, dict):
        raise MCPRuntimeFailure(
            "mcp_invalid_payload", "MCP SDK returned an invalid object"
        )
    return cast(dict[str, Any], raw)


def _translate_failure(exc: BaseException, *, operation: str) -> MCPRuntimeFailure:  # noqa: PLR0911 - one return per failure kind
    flattened = _flatten_exceptions(exc)
    for nested in flattened:
        if (
            isinstance(nested, httpx2.HTTPStatusError)
            and nested.response.status_code == httpx2.codes.UNAUTHORIZED
        ):
            return MCPAuthorizationRejected(
                f"MCP {operation} requires authorization", reason="http_unauthorized"
            )
        if isinstance(nested, OAuthFlowError):
            return MCPAuthorizationRejected(
                f"MCP {operation} requires authorization", reason="mcp_unauthorized"
            )
        if isinstance(nested, httpx2.HTTPStatusError):
            return MCPHTTPStatusFailure(
                nested.response.status_code,
                f"MCP {operation} failed with an HTTP error",
                retry_after_s=_retry_after_s(nested.response),
            )
        if isinstance(nested, MCPRuntimeFailure):
            return nested
        if isinstance(nested, TimeoutError | httpx2.TimeoutException):
            return MCPRuntimeFailure(
                "mcp_timeout", f"MCP {operation} timed out", retryable=True
            )
        if isinstance(nested, _TRANSPORT_FAILURES):
            return MCPTransportDisconnected(f"MCP {operation} transport disconnected")
    return MCPRuntimeFailure("mcp_transport_failed", f"MCP {operation} failed")


def _retry_after_s(response: httpx2.Response) -> int | None:
    # Only the delay-seconds form: the HTTP-date form depends on clock agreement.
    value = response.headers.get("retry-after", "").strip()
    return int(value) if value.isdigit() else None


def _flatten_exceptions(exc: BaseException) -> tuple[BaseException, ...]:
    if isinstance(exc, BaseExceptionGroup):
        return tuple(
            nested for child in exc.exceptions for nested in _flatten_exceptions(child)
        )
    return (exc,)


def _is_cancellation(exc: BaseException) -> bool:
    """True when *exc* carries only cancellation, so it must keep propagating.

    A handshake failure surfaces the concrete cause (e.g. a 401) nested in the group,
    which is not cancellation and should be preferred over the SDK's internal scope
    CancelledError.
    """
    return all(
        isinstance(nested, asyncio.CancelledError)
        for nested in _flatten_exceptions(exc)
    )


def _build_http_client(
    *,
    authorized_url: str,
    follow_redirects: bool,
    headers: dict[str, str],
    timeout: httpx2.Timeout,
    policy: MCPHTTPTransportPolicy,
    transport: httpx2.AsyncBaseTransport | None = None,
    allow_retry: Callable[[], bool] | None = None,
) -> httpx2.AsyncClient:
    if not any(k.lower() == "user-agent" for k in headers):
        headers["User-Agent"] = policy.user_agent or _VIBE_CLI_USER_AGENT
    resolved_transport: httpx2.AsyncBaseTransport = (
        transport if transport is not None else _unpooled_transport(policy)
    )
    if allow_retry is not None and policy.pre_call_max_retries > 0:
        resolved_transport = _PreCallRetryTransport(
            resolved_transport, allow_retry, timeout.connect or 30.0, policy
        )
    redirect_guard = _AuthorizationRedirectGuard(authorized_url, tuple(headers))
    return httpx2.AsyncClient(
        event_hooks={"request": [redirect_guard], "response": [_raise_for_status]},
        follow_redirects=follow_redirects,
        headers=headers,
        timeout=timeout,
        trust_env=False,
        transport=resolved_transport,
    )


def _unpooled_transport(policy: MCPHTTPTransportPolicy) -> httpx2.AsyncBaseTransport:
    verify = build_ssl_context(
        use_system_trust_store=policy.enable_system_trust_store,
        client_certificate=policy.client_certificate,
    )
    if policy.egress_proxy_url is not None:
        return egress_proxy_transport(
            proxy_url=policy.egress_proxy_url,
            verify=verify,
            socket_options=keepalive_socket_options(),
        )
    return env_proxy_transport(
        proxies=proxy_settings(),
        verify=verify,
        socket_options=keepalive_socket_options(),
    )


async def _build_http_client_off_loop(
    *,
    authorized_url: str,
    follow_redirects: bool,
    headers: dict[str, str],
    timeout: httpx2.Timeout,
    policy: MCPHTTPTransportPolicy,
    allow_retry: Callable[[], bool] | None = None,
) -> httpx2.AsyncClient:
    return await asyncio.to_thread(
        _build_http_client,
        authorized_url=authorized_url,
        follow_redirects=follow_redirects,
        headers=headers,
        timeout=timeout,
        policy=policy,
        allow_retry=allow_retry,
    )


class _AuthorizationRedirectGuard:
    def __init__(self, authorized_url: str, header_names: tuple[str, ...]) -> None:
        self._authorized_origin = _url_origin(httpx2.URL(authorized_url))
        self._header_names = header_names

    async def __call__(self, request: httpx2.Request) -> None:
        if _url_origin(request.url) == self._authorized_origin:
            return
        for name in self._header_names:
            request.headers.pop(name, None)


async def _jsonrpc_post_info(request: httpx2.Request) -> tuple[str | None, bool]:
    try:
        body = json.loads(await request.aread())
    except (UnicodeDecodeError, ValueError):
        return None, True
    if not isinstance(body, dict):
        return None, True
    method = body.get("method")
    name = method if isinstance(method, str) else None
    return name, "jsonrpc" not in body or (
        name is not None and body.get("id") is not None
    )


def _retry_delay_s(
    attempt: int, retry_after_s: int | None, policy: MCPHTTPTransportPolicy
) -> float:
    max_delay = policy.pre_call_retry_max_delay_s
    if retry_after_s is not None:
        return min(float(retry_after_s), max_delay)
    cap = min(policy.pre_call_retry_base_delay_s * (2 ** min(attempt, 30)), max_delay)
    return cap * random.uniform(0.5, 1.0)


class _PreCallRetryTransport(httpx2.AsyncBaseTransport):
    def __init__(
        self,
        inner: httpx2.AsyncBaseTransport,
        allow_retry: Callable[[], bool],
        timeout_s: float,
        policy: MCPHTTPTransportPolicy,
    ) -> None:
        self._inner, self._allow_retry = inner, allow_retry
        self._timeout_s, self._policy = timeout_s, policy

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        if request.method != "POST" or not self._allow_retry():
            return await self._inner.handle_async_request(request)
        method, _ = await _jsonrpc_post_info(request)
        if method not in _PRE_CALL_METHODS:
            return await self._inner.handle_async_request(request)
        deadline, attempt = time.monotonic() + self._timeout_s, 0
        max_retries = self._policy.pre_call_max_retries
        while True:
            resp = await self._inner.handle_async_request(request)
            if resp.status_code not in _TRANSIENT_STATUSES or not self._allow_retry():
                return resp
            if attempt >= max_retries or (
                (delay := _retry_delay_s(attempt, _retry_after_s(resp), self._policy))
                >= deadline - time.monotonic()
            ):
                logger.warning(
                    "MCP HTTP %s to %s failed (HTTP %d, %d attempts)",
                    method,
                    request.url.host,
                    resp.status_code,
                    attempt + 1,
                )
                return resp
            attempt += 1
            logger.debug(
                "Retrying MCP HTTP %s to %s (HTTP %d, %d/%d, delay=%.3fs)",
                method,
                request.url.host,
                resp.status_code,
                attempt,
                max_retries,
                delay,
            )
            await resp.aclose()
            await asyncio.sleep(delay)

    async def aclose(self) -> None:
        await self._inner.aclose()


async def _raise_for_status(response: httpx2.Response) -> None:
    # mcp 2 answers an HTTP error on a POST with a generic JSON-RPC error;
    # raising keeps the status, which tells a rejected credential from a
    # missing route. Skip non-request POSTs so post_writer does not crash.
    if response.request.method == "POST" and response.is_error:
        if (await _jsonrpc_post_info(response.request))[1]:
            await response.aread()
            response.raise_for_status()


def _url_origin(url: httpx2.URL) -> tuple[str, str, int | None]:
    port = url.port or {"http": 80, "https": 443}.get(url.scheme)
    return url.scheme.lower(), (url.host or "").lower(), port


def _log_stderr(stderr: Any) -> None:
    try:
        stderr.flush()
        stderr.seek(0)
        for line in stderr:
            if str(line).strip():
                logger.debug("MCP stdio server emitted stderr")
                return
    except (OSError, ValueError):
        return


__all__ = [
    "UnifiedMCPTransportFactory",
    "call_http",
    "discover_http",
    "read_resource_http",
]
