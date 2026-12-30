"""SDK-independent contracts for Unified Harness MCP execution."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from fnmatch import fnmatch
from functools import lru_cache
import math
from pathlib import Path
import re
from types import MappingProxyType
from typing import TYPE_CHECKING, Final, Literal, Protocol, runtime_checkable

from pydantic import JsonValue

from mistralai_vibe_local_harness.vibe._http_transport import checked_egress_proxy_url
from mistralai_vibe_local_harness.vibe._mcp_before_call import BeforeCallStep
from mistralai_vibe_local_harness.vibe._ssl import ClientCertificate
from mistralai_vibe_local_harness.vibe._tool_schemas import ToolsLeftOutSignal

if TYPE_CHECKING:
    from mistralai_vibe_local_harness.vibe._http_pool import HttpTransportPool

type JsonObject = dict[str, JsonValue]
type JsonSchema = bool | JsonObject
type MCPTransportKind = Literal["http", "streamable-http", "stdio"]
type MCPAuthorizationKind = Literal["none", "static", "oauth"]
type MCPAuthorizationReason = Literal["missing", "expired", "rejected", "invalid"]


@dataclass(frozen=True, slots=True)
class MCPAuthorizationRef:
    server_name: str
    server_fingerprint: str
    kind: MCPAuthorizationKind
    descriptor_revision: str


@dataclass(frozen=True, slots=True)
class MCPAuthorizationSnapshot:
    headers: Mapping[str, str] = field(repr=False)
    connection_revision: str
    descriptor_revision: str
    expires_at: datetime | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "headers", MappingProxyType(dict(self.headers)))


@dataclass(frozen=True, slots=True)
class MCPAuthorizationRequired:
    reason: MCPAuthorizationReason
    descriptor_revision: str
    observed_connection_revision: str | None = None


type MCPAuthorizationResult = MCPAuthorizationSnapshot | MCPAuthorizationRequired


class MCPAuthorizationProvider(Protocol):
    async def resolve(
        self, reference: MCPAuthorizationRef
    ) -> MCPAuthorizationResult: ...

    async def reject(
        self,
        reference: MCPAuthorizationRef,
        *,
        observed_connection_revision: str,
        reason: Literal["http_unauthorized", "mcp_unauthorized"],
    ) -> MCPAuthorizationResult: ...


@dataclass(frozen=True, slots=True)
class ResolvedMCPServerConfig:
    name: str
    transport: MCPTransportKind
    url: str | None = None
    command: str | None = None
    args: tuple[str, ...] = ()
    cwd: Path | None = None
    env: Mapping[str, str] = field(default_factory=dict, repr=False)
    authorization: MCPAuthorizationRef = field(
        default_factory=lambda: MCPAuthorizationRef("", "", "none", "")
    )
    prompt: str | None = None
    startup_timeout_s: float = 30.0
    tool_timeout_s: float = 300.0
    sampling_enabled: bool = False
    disabled: bool = False
    disabled_tools: frozenset[str] = frozenset()
    # The project whose config declares the server, if one does: the same
    # command there is another program, so its app another one.
    project_root: Path | None = None
    # A ``PATH`` a bare stdio ``command`` is looked up on before it starts,
    # and refused when it is not there. Set by a host whose sessions have a
    # ``PATH`` different from the process's: on Windows the MCP SDK and
    # ``CreateProcess`` would search the process's ``PATH``, not the one
    # ``env`` gives the server.
    command_search_path: str | None = field(default=None, repr=False)
    # The program ``command`` names, looked up once per configuration by the
    # Runtime: a bare name on ``command_search_path``, a relative path under
    # ``cwd`` (or this process's folder). The server's descriptors, its pooled
    # process and its start all use this one, so they never disagree.
    program: str | None = field(default=None, repr=False)
    # Why that lookup found no program it can start, when it did not: the
    # server is then unavailable and never discovered, in this configuration
    # only.
    command_not_found: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "env", MappingProxyType(dict(self.env)))


@dataclass(frozen=True, slots=True)
class MCPToolFilter:
    """Host-resolved global tool patterns, case-insensitive fnmatch globs or
    ``re:``-prefixed regex full matches.

    They match a tool's display name (``{server}_{tool}``), not its ``group.tool``
    route: a Host applies one glob list across every tool it publishes.
    """

    enabled_globs: tuple[str, ...] = ()
    disabled_globs: tuple[str, ...] = ()

    def allows(self, display_name: str) -> bool:
        if self.enabled_globs and not _pattern_matches(
            display_name, self.enabled_globs
        ):
            return False
        return not (
            self.disabled_globs
            and _pattern_matches(
                display_name, self.disabled_globs, unparsable_matches=True
            )
        )


# An unparsable ``re:`` pattern cannot be evaluated, so the caller says which way to
# miss; both callers miss toward leaving the tool unpublished.
def _pattern_matches(
    name: str, patterns: tuple[str, ...], *, unparsable_matches: bool = False
) -> bool:
    lowered = name.lower()
    for raw in patterns:
        pattern = (raw or "").strip()
        if not pattern:
            continue
        if pattern.startswith("re:"):
            compiled = _compile_icase(pattern[3:])
            if compiled is None:
                if unparsable_matches:
                    return True
                continue
            if compiled.fullmatch(name):
                return True
        elif fnmatch(lowered, pattern.lower()):
            return True
    return False


@lru_cache(maxsize=256)
def _compile_icase(expression: str) -> re.Pattern[str] | None:
    try:
        return re.compile(expression, re.IGNORECASE)
    except re.error:
        return None


@dataclass(frozen=True, slots=True)
class ResolvedMCPCatalog:
    revision: str
    servers: tuple[ResolvedMCPServerConfig, ...]
    tool_filter: MCPToolFilter | None = None


@dataclass(frozen=True, slots=True)
class MCPRemoteToolDescriptor:
    remote_name: str
    description: str = ""
    input_schema: JsonSchema = field(default_factory=dict)
    output_schema: JsonSchema | None = None
    annotations: JsonValue = None
    # The tool's ``_meta`` as listed, such as an MCP App's ``ui`` entry.
    meta: JsonValue = None


@dataclass(frozen=True, slots=True)
class MCPToolListing:
    """The tools and the start of the stdio request that read them, shared
    by every waiter even when the list cannot be saved to disk.
    """

    descriptors: tuple[MCPRemoteToolDescriptor, ...]
    started: datetime | None


@dataclass(frozen=True, slots=True)
class MCPDescriptorCachePolicy:
    ttl_s: float = 86_400.0
    # A cached-only open still routes descriptors this old, and leaves them
    # for ``discover_pending`` to refresh. None never refreshes them early.
    refresh_after_s: float | None = None
    max_tools_per_record: int = 1_000
    max_record_bytes: int = 2 * 1024 * 1024
    max_files: int = 512
    max_directory_bytes: int = 64 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class MCPClientInfo:
    name: str
    version: str


@dataclass(frozen=True, slots=True)
class MCPHTTPTransportPolicy:
    enable_system_trust_store: bool = False
    client_certificate: ClientCertificate | None = None
    # Sent when the server config sets none; None sends the Vibe CLI's.
    user_agent: str | None = None
    http_transport_pool: HttpTransportPool | None = field(
        default=None, compare=False, repr=False
    )
    client_info: MCPClientInfo | None = None
    pre_call_max_retries: int = 3
    pre_call_retry_base_delay_s: float = 0.25
    pre_call_retry_max_delay_s: float = 2.0
    # Every request goes through this proxy, whatever the proxy environment says;
    # None routes by the environment.
    egress_proxy_url: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        base, cap = self.pre_call_retry_base_delay_s, self.pre_call_retry_max_delay_s
        if (
            isinstance(self.pre_call_max_retries, bool)
            or not isinstance(self.pre_call_max_retries, int)
            or self.pre_call_max_retries < 0
        ):
            raise ValueError("pre_call_max_retries must be a non-negative integer")
        if not (base >= 0 and math.isfinite(base)):
            raise ValueError(
                "pre_call_retry_base_delay_s must be a non-negative finite number"
            )
        if not (cap >= base and math.isfinite(cap)):
            raise ValueError(
                "pre_call_retry_max_delay_s must be finite and at least "
                "pre_call_retry_base_delay_s"
            )
        if self.egress_proxy_url is not None:
            checked_egress_proxy_url(self.egress_proxy_url)


@dataclass(frozen=True, slots=True)
class McpStdioPoolPolicy:
    idle_ttl_seconds: float | None = None
    max_consecutive_crashes: int = 3
    crash_backoff_base_s: float = 1.0
    crash_backoff_max_s: float = 30.0
    circuit_reset_seconds: float = 60.0
    shutdown_timeout_s: float = 5.0
    # Cooldowns and tool changes remembered after the last lease is released.
    max_released_states: int = 512

    def __post_init__(self) -> None:
        if self.idle_ttl_seconds is not None and not (
            self.idle_ttl_seconds > 0 and math.isfinite(self.idle_ttl_seconds)
        ):
            raise ValueError(
                "idle_ttl_seconds must be None or a positive finite number"
            )
        if (
            isinstance(self.max_released_states, bool)
            or not isinstance(self.max_released_states, int)
            or self.max_released_states < 1
        ):
            raise ValueError("max_released_states must be a positive integer")
        if self.max_consecutive_crashes < 1:
            raise ValueError("max_consecutive_crashes must be at least 1")
        if not (
            self.crash_backoff_base_s >= 0 and math.isfinite(self.crash_backoff_base_s)
        ):
            raise ValueError(
                "crash_backoff_base_s must be a non-negative finite number"
            )
        if not (
            self.crash_backoff_max_s >= self.crash_backoff_base_s
            and math.isfinite(self.crash_backoff_max_s)
        ):
            raise ValueError(
                "crash_backoff_max_s must be finite and at least crash_backoff_base_s"
            )
        if not (
            self.circuit_reset_seconds > 0 and math.isfinite(self.circuit_reset_seconds)
        ):
            raise ValueError("circuit_reset_seconds must be a positive finite number")
        if not (self.shutdown_timeout_s > 0 and math.isfinite(self.shutdown_timeout_s)):
            raise ValueError("shutdown_timeout_s must be a positive finite number")


# Bumped when a cached descriptor gains a field: a record written before is a
# miss, so its server is listed again rather than routed without the field.
# Each format keeps its records in its own folder of the cache root
# (``MCPDescriptorCache``), so a build sharing the home with another (an older
# CLI) never reads, nor evicts, the other's records.
type MCPDescriptorCacheFormatVersion = Literal[2]
MCP_DESCRIPTOR_CACHE_FORMAT_VERSION: Final[MCPDescriptorCacheFormatVersion] = 2


@dataclass(frozen=True, slots=True)
class MCPDescriptorCacheKey:
    format_version: int
    naming_version: str
    server_fingerprint: str
    authorization_descriptor_revision: str


@dataclass(frozen=True, slots=True)
class MCPDescriptorCacheRecordV1:
    key: MCPDescriptorCacheKey
    source_name: str
    discovered_at: datetime
    last_used_at: datetime
    descriptors: tuple[MCPRemoteToolDescriptor, ...]


@dataclass(frozen=True, slots=True)
class MCPToolDescriptor:
    server_name: str
    remote_name: str
    group_name: str
    programmatic_name: str
    display_name: str
    description: str
    input_schema: JsonSchema
    output_schema: JsonSchema | None
    annotations: JsonValue
    enabled: bool
    meta: JsonValue = None
    # The user's ``disabled_tools`` or the Host tool filter leaves the tool
    # out, whatever its model visibility.
    user_disabled: bool = False
    # Who may call the tool, from its ``_meta.ui.visibility``: the model, the
    # server's MCP App, or both.
    model_visible: bool = True
    app_visible: bool = True


@dataclass(frozen=True, slots=True)
class MCPToolRoute:
    group_name: str
    tool_name: str
    descriptor: MCPToolDescriptor
    server_fingerprint: str


@dataclass(frozen=True, slots=True)
class MCPToolGroup:
    name: str
    description: str
    tools: tuple[MCPToolDescriptor, ...]


# What an MCP App's request to its server must pass. The Runtime calls it
# synchronously when contact starts, with the config of the server the request
# reaches (a reload after it does not change that config) and, for a tool call,
# the tool as the snapshot lists it then. It raises to refuse: the server is
# not contacted.
type MCPReadAdmit = Callable[[ResolvedMCPServerConfig], None]
type MCPCallAdmit = Callable[[ResolvedMCPServerConfig, MCPToolDescriptor], None]


# The source error of a server a cached-only reconfigure did not contact.
MCP_DISCOVERY_PENDING = "mcp_discovery_pending"


@dataclass(frozen=True, slots=True)
class MCPSourceState:
    name: str
    status: Literal["disabled", "enabled", "connected", "needs_auth", "unavailable"]
    descriptors: tuple[MCPRemoteToolDescriptor, ...] = ()
    descriptor_revision: str = ""
    error: str | None = None


@dataclass(frozen=True, slots=True)
class MCPRouteSnapshot:
    catalog_revision: str
    route_revision: str
    groups: tuple[MCPToolGroup, ...]
    routes: Mapping[tuple[str, str], MCPToolRoute]
    sources: tuple[MCPSourceState, ...]
    # Every listed tool of a routed server, enabled or not, such as a tool
    # only an MCP App may call.
    tools: tuple[MCPToolDescriptor, ...] = ()


@dataclass(frozen=True, slots=True)
class MCPNormalizedResult:
    content: tuple[JsonObject, ...] = ()
    structured_content: JsonValue = None
    meta: JsonObject | None = None
    is_error: bool = False


@dataclass(frozen=True, slots=True)
class MCPAuthorizationRequiredSignal:
    server_name: str
    reason: MCPAuthorizationReason
    descriptor_revision: str
    observed_connection_revision: str | None = None


type MCPRuntimeEventSink = Callable[
    [MCPAuthorizationRequiredSignal | ToolsLeftOutSignal], Awaitable[None] | None
]


class MCPRuntimeFailure(Exception):
    def __init__(self, code: str, message: str, *, retryable: bool = False) -> None:
        self.code = code
        self.retryable = retryable
        # Set only when the failure is known to come before `tools/call` was sent;
        # None says nothing about whether the tool ran.
        self.before_call_step: BeforeCallStep | None = None
        super().__init__(message)


class MCPAuthorizationRejected(MCPRuntimeFailure):
    def __init__(
        self, message: str, *, reason: Literal["http_unauthorized", "mcp_unauthorized"]
    ) -> None:
        self.reason: Literal["http_unauthorized", "mcp_unauthorized"] = reason
        super().__init__("mcp_authorization_required", message)


# The code of a stdio server's command its search path does not find, or
# finds but cannot run.
MCP_COMMAND_NOT_FOUND = "mcp_command_not_found"


class MCPCommandNotFound(MCPRuntimeFailure):
    """A stdio server's command its search path does not find, or cannot run.

    Its message names the command and what is wrong, for the user: the
    server's source error and a failed call's message carry it.
    """

    def __init__(self, message: str) -> None:
        super().__init__(MCP_COMMAND_NOT_FOUND, message)


class MCPTransportDisconnected(MCPRuntimeFailure):
    """The connection to the server ended.

    ``retryable`` unless the caller says otherwise: the stdio pool does, for a
    request that may have reached its process, as the tool may have run.
    """

    def __init__(
        self, message: str, *, retryable: bool = True, retry_after_s: int | None = None
    ) -> None:
        # When the server can be tried again, if known.
        self.retry_after_s = retry_after_s
        super().__init__("mcp_transport_disconnected", message, retryable=retryable)


class MCPHTTPStatusFailure(MCPRuntimeFailure):
    def __init__(
        self, status_code: int, message: str, *, retry_after_s: int | None = None
    ) -> None:
        self.status_code = status_code
        self.retry_after_s = retry_after_s
        super().__init__("mcp_http_error", message)


class MCPClientConnection(Protocol):
    async def list_tools(self) -> tuple[MCPRemoteToolDescriptor, ...]: ...

    async def call_tool(
        self, name: str, arguments: JsonObject, *, timeout_s: float
    ) -> MCPNormalizedResult: ...

    async def read_resource(self, uri: str, *, timeout_s: float) -> JsonObject: ...

    async def aclose(self) -> None: ...


@runtime_checkable
class MCPWatchedConnection(MCPClientConnection, Protocol):
    """A connection that reports, on its own, that its server ended it or
    changed its tools.
    """

    @property
    def lost(self) -> bool:
        """Whether the server ended the connection, its process having exited:
        no request reaches it any more. False after the connection's own
        ``aclose``.
        """
        ...

    def observe(
        self, *, on_lost: Callable[[], None], on_tools_changed: Callable[[], None]
    ) -> None:
        """Call ``on_lost`` once the server ends the connection, never for the
        connection's own ``aclose``, and ``on_tools_changed`` each time the
        server says its tools changed.

        Either may already have happened: it is reported at once.
        """
        ...


type MCPSamplingCallback = Callable[[object, object], Awaitable[object]]


@dataclass(frozen=True, slots=True)
class MCPSamplingMessage:
    role: Literal["user", "assistant"]
    text: str


@dataclass(frozen=True, slots=True)
class MCPSamplingRequest:
    messages: tuple[MCPSamplingMessage, ...]
    system_prompt: str | None
    temperature: float | None
    max_tokens: int


@dataclass(frozen=True, slots=True)
class MCPSamplingResponse:
    text: str
    model: str


type MCPSamplingCompletion = Callable[
    [MCPSamplingRequest], Awaitable[MCPSamplingResponse]
]


class MCPTransportFactory(Protocol):
    async def open_stdio(
        self,
        server: ResolvedMCPServerConfig,
        *,
        sampling_callback: MCPSamplingCallback | None,
    ) -> MCPClientConnection: ...


__all__ = [
    "MCP_COMMAND_NOT_FOUND",
    "MCP_DESCRIPTOR_CACHE_FORMAT_VERSION",
    "MCP_DISCOVERY_PENDING",
    "JsonObject",
    "JsonSchema",
    "MCPAuthorizationProvider",
    "MCPAuthorizationRef",
    "MCPAuthorizationRejected",
    "MCPAuthorizationRequired",
    "MCPAuthorizationRequiredSignal",
    "MCPAuthorizationResult",
    "MCPAuthorizationSnapshot",
    "MCPCallAdmit",
    "MCPClientConnection",
    "MCPClientInfo",
    "MCPCommandNotFound",
    "MCPDescriptorCacheFormatVersion",
    "MCPDescriptorCacheKey",
    "MCPDescriptorCachePolicy",
    "MCPDescriptorCacheRecordV1",
    "MCPHTTPTransportPolicy",
    "MCPNormalizedResult",
    "MCPReadAdmit",
    "MCPRemoteToolDescriptor",
    "MCPRouteSnapshot",
    "MCPRuntimeEventSink",
    "MCPRuntimeFailure",
    "MCPSamplingCallback",
    "MCPSamplingCompletion",
    "MCPSamplingMessage",
    "MCPSamplingRequest",
    "MCPSamplingResponse",
    "MCPSourceState",
    "MCPToolDescriptor",
    "MCPToolFilter",
    "MCPToolGroup",
    "MCPToolListing",
    "MCPToolRoute",
    "MCPTransportDisconnected",
    "MCPTransportFactory",
    "MCPWatchedConnection",
    "McpStdioPoolPolicy",
    "ResolvedMCPCatalog",
    "ResolvedMCPServerConfig",
]
