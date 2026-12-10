"""Run tools a client of this process serves itself.

An embedding host passes :class:`ClientTools` directly. A connected Desktop
supplies definitions over initialize and implements the same runner using
JSON-RPC. Plugin packages contain guidance, not client execution declarations.

The tools reach the Core as provided-tool groups, one per namespace, and run
like Vibe's own: from the local runtime's provided-tool executor on the direct
path, from a ``client_tool`` callback on the Session API path
(``_tool_bridge``). The runner awaits the host's runner: its ``output`` is the
tool result, and its ``error``, an exception or no answer within the timeout is
a tool error the model reads. The tool call's own history entry records the
call and its result.

Subagents call client tools too. Each call names its caller, the session
that made it, so the client can tell a subagent's call from its root's.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
import json
import re
from typing import Literal, Protocol

from pydantic import JsonValue, ValidationError

from mistralai_vibe_local_harness.protocol import (  # pyright: ignore[reportMissingImports]
    RustProvidedToolDefinition,
    RustToolGroupDefinition,
)
from vibe.app_server._connection_protocol import (
    ClientToolDefaultPermission,
    ClientToolPermissionScope,
)
from vibe.app_server._tool_calls import (
    ToolCall,
    ToolFailed,
    ToolOutcome,
    ToolRunner,
    ToolRunnerFactory,
    ToolSucceeded,
)
from vibe.observability.logging import logger

DEFAULT_NAMESPACE = "client"
"""The namespace of a client tool that names none."""

CLIENT_TOOL_TIMEOUT_SECONDS = 600.0
"""How long a call waits for the client's answer before it is a tool error."""

CLIENT_TOOL_PERMISSION_TIMEOUT_SECONDS = 5.0
"""How long a permission preflight waits for the client before failing closed."""

_PERMISSION_GROUP_RE = re.compile(r"^[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)*$")

# The groups Vibe registers itself; a client namespace cannot take them over.
RESERVED_NAMESPACES = frozenset({"vibe", "ui"})

type ClientToolModelAccess = Literal["programmatic", "direct", "both"]

_EXPOSURE: dict[
    ClientToolModelAccess, Literal["programmatic", "direct", "direct_and_programmatic"]
] = {
    "programmatic": "programmatic",
    "direct": "direct",
    "both": "direct_and_programmatic",
}


class ClientToolDeclarationError(ValueError):
    """A client tool Vibe cannot offer."""


@dataclass(frozen=True, slots=True)
class ClientToolDefinition:
    """A tool the client runs. ``model_access`` says whether the model calls it
    directly, from code it runs, or both. ``default_permission`` says whether
    calls run on the client's own authority (``"always"``) or go through Vibe's
    approval gate (``"ask"``). ``permission_scope`` says whether grants cover
    the whole tool (``"tool"``) or each resolved origin (``"origin"``), and
    ``permission_group`` optionally shares origin grants across tools in the
    same namespace (e.g. ``"browser.read"`` or ``"browser.action"``).
    """

    name: str
    namespace: str = DEFAULT_NAMESPACE
    description: str = ""
    input_schema: Mapping[str, JsonValue] = field(default_factory=dict)
    output_schema: Mapping[str, JsonValue] | None = None
    model_access: ClientToolModelAccess = "programmatic"
    default_permission: ClientToolDefaultPermission = "always"
    permission_scope: ClientToolPermissionScope = "tool"
    permission_group: str | None = None


@dataclass(frozen=True, slots=True)
class ClientToolCaller:
    """The session that made a call. A root session has no parent, no name
    and no agent; a subagent names its parent, its own name and the agent it
    runs as.
    """

    session_id: str
    root_session_id: str
    parent_session_id: str | None = None
    name: str | None = None
    agent_type: str | None = None


type ClientToolCallerResolver = Callable[[str], Awaitable[ClientToolCaller]]
"""Finds the caller for a session ID."""


@dataclass(frozen=True, slots=True)
class ClientToolCall:
    """One call of a client tool. ``call_id`` is unique to the call;
    ``name`` is ``namespace.name``. ``caller`` is ``None`` when Vibe could
    not tell who made the call.
    """

    call_id: str
    name: str
    input: JsonValue
    tool_call_id: str
    caller: ClientToolCaller | None = None


@dataclass(frozen=True, slots=True)
class ClientToolError:
    message: str
    code: str | None = None
    details: JsonValue = None


@dataclass(frozen=True, slots=True)
class ClientToolResult:
    """The client's answer: ``output`` is the tool result unless ``error`` says
    the call failed. ``annotations`` stay with the result for the session's
    readers; the model does not see them.
    """

    output: JsonValue = None
    annotations: Mapping[str, JsonValue] = field(default_factory=dict)
    error: ClientToolError | None = None


@dataclass(frozen=True, slots=True)
class ClientToolPermissionContext:
    """Factual context resolved by the client before an approval prompt.

    ``origin`` is the active/target page origin (validated by Vibe); ``target``
    is a short human-readable description of what the call acts on (never a
    typed secret value). The client never returns an allow decision here.
    """

    origin: str | None = None
    target: str | None = None


type ClientToolPermissionResolver = Callable[
    [str, JsonValue, ClientToolCaller | None], Awaitable[ClientToolPermissionContext]
]


class ClientToolRunner(Protocol):
    async def call_tool(self, call: ClientToolCall) -> ClientToolResult: ...


@dataclass(frozen=True, slots=True)
class ClientTools:
    """The tools a client serves, the runner that calls them, and how long a
    call may take.
    """

    definitions: Sequence[ClientToolDefinition]
    runner: ClientToolRunner
    timeout: float = CLIENT_TOOL_TIMEOUT_SECONDS
    resolve_permission: ClientToolPermissionResolver | None = None
    permission_timeout: float = CLIENT_TOOL_PERMISSION_TIMEOUT_SECONDS


class ClientToolExecutor:
    """The client variant; builds the same ProvidedToolExecutor as MCP tools."""

    def __init__(self, tools: ClientTools | None = None) -> None:
        self._tools = tools
        self._groups = () if tools is None else _tool_groups(tools.definitions)
        self._ask_routes: frozenset[str] = (
            frozenset()
            if tools is None
            else frozenset(
                f"{tool.namespace or DEFAULT_NAMESPACE}.{tool.name}"
                for tool in tools.definitions
                if tool.default_permission == "ask"
            )
        )
        self._origin_scoped_routes: frozenset[str] = (
            frozenset()
            if tools is None
            else frozenset(
                f"{tool.namespace or DEFAULT_NAMESPACE}.{tool.name}"
                for tool in tools.definitions
                if tool.permission_scope == "origin"
            )
        )
        self._permission_groups: dict[str, str] = (
            {}
            if tools is None
            else {
                f"{tool.namespace or DEFAULT_NAMESPACE}.{tool.name}": tool.permission_group
                for tool in tools.definitions
                if tool.permission_group is not None
            }
        )
        self._pinned_modes: dict[
            str, Literal["allow", "ask"] | dict[str, Literal["allow", "ask"]]
        ] = _pinned_modes(self._groups, self._ask_routes, self._origin_scoped_routes)

    @property
    def groups(self) -> list[RustToolGroupDefinition]:
        return list(self._groups)

    @property
    def group_names(self) -> list[str]:
        return [group.name for group in self._groups]

    @property
    def ask_routes(self) -> frozenset[str]:
        return self._ask_routes

    @property
    def origin_scoped_routes(self) -> frozenset[str]:
        return self._origin_scoped_routes

    @property
    def permission_groups(self) -> Mapping[str, str]:
        return self._permission_groups

    async def resolve_permission(
        self,
        route: str,
        arguments: Mapping[str, JsonValue],
        caller: ClientToolCaller | None,
    ) -> ClientToolPermissionContext:
        """Ask the client for factual permission context (origin/target).

        Fails closed (returns an empty context) on missing resolver, timeout,
        or transport error so the server never grants an unscoped call globally.
        """
        tools = self._tools
        if tools is None or tools.resolve_permission is None:
            return ClientToolPermissionContext()
        try:
            async with asyncio.timeout(tools.permission_timeout):
                return await tools.resolve_permission(route, dict(arguments), caller)
        except TimeoutError:
            logger.warning(
                "Permission preflight for client tool %s timed out after %g seconds",
                route,
                tools.permission_timeout,
            )
            return ClientToolPermissionContext()
        except Exception:
            logger.warning(
                "Permission preflight for client tool %s failed", route, exc_info=True
            )
            return ClientToolPermissionContext()

    def group_modes(
        self, group: str
    ) -> Literal["allow", "ask"] | Mapping[str, Literal["allow", "ask"]] | None:
        return self._pinned_modes.get(group)

    def pinned_modes(
        self,
    ) -> Mapping[str, Literal["allow", "ask"] | Mapping[str, Literal["allow", "ask"]]]:
        return self._pinned_modes

    def check_mcp_server_names(self, server_names: Iterable[str]) -> None:
        """Raise :class:`ClientToolDeclarationError` when a client namespace
        is also the name of one of the session's MCP servers.

        Their tools would not collide, but the model could not tell which
        tools are whose.
        """
        clashes = sorted(set(self.group_names).intersection(server_names))
        if clashes:
            raise ClientToolDeclarationError(
                "Client tool namespaces must not be named like an MCP server: "
                + ", ".join(clashes)
            )

    def runner_factory(
        self, resolve_caller: ClientToolCallerResolver | None = None
    ) -> ToolRunnerFactory:
        """Build one runner per session. ``resolve_caller`` names the session on
        its calls; it runs on the session's first call.
        """

        def build(session_id: str) -> ToolRunner:
            caller: ClientToolCaller | None = None

            async def execute(call: ToolCall) -> ToolOutcome:
                nonlocal caller
                if caller is None and resolve_caller is not None:
                    caller = await _resolve(resolve_caller, session_id)
                return await self._call(call, caller)

            return execute

        return build

    async def _call(
        self, tool_call: ToolCall, caller: ClientToolCaller | None
    ) -> ToolOutcome:
        tools = self._tools
        name = tool_call.name
        if tools is None:
            return ToolFailed("client_tool_unknown", f"No client tool {name}")
        call = ClientToolCall(
            call_id=f"client_tool:{tool_call.invocation_id}",
            name=name,
            input=dict(tool_call.arguments),
            tool_call_id=tool_call.tool_call_id,
            caller=caller,
        )
        deadline = asyncio.timeout(tools.timeout)
        try:
            async with deadline:
                result = await tools.runner.call_tool(call)
        except TimeoutError as e:
            if not deadline.expired():
                # The client gave up on the call itself.
                return ToolFailed("client_tool_timeout", f"{name} timed out: {e}")
            return ToolFailed(
                "client_tool_timeout",
                f"{name} did not answer within {tools.timeout:g} seconds",
            )
        except Exception as e:
            # A call that fails to run is a tool error the model reads, not
            # the end of the session: the model can retry it or do without.
            logger.warning("The client tool %s failed", name, exc_info=True)
            return ToolFailed("client_tool_failed", f"{name} failed: {e}")
        if result.error is not None:
            return ToolFailed(
                result.error.code or "client_tool_failed",
                result.error.message,
                details=result.error.details,
            )
        return _succeeded(result)


async def _resolve(
    resolve_caller: ClientToolCallerResolver, session_id: str
) -> ClientToolCaller | None:
    try:
        return await resolve_caller(session_id)
    except Exception:
        # The call still runs: a client that needs its caller refuses it.
        logger.warning(
            "Could not tell which session called a client tool", exc_info=True
        )
        return None


def check_client_tools(tools: Sequence[ClientToolDefinition]) -> None:
    """Raise :class:`ClientToolDeclarationError` when Vibe cannot offer ``tools``."""
    _tool_groups(tools)


def _tool_groups(
    tools: Sequence[ClientToolDefinition],
) -> tuple[RustToolGroupDefinition, ...]:
    declared_groups: dict[str, str | None] = {
        f"{tool.namespace or DEFAULT_NAMESPACE}.{tool.name}": tool.permission_group
        for tool in tools
    }
    by_namespace: dict[str, list[RustProvidedToolDefinition]] = {}
    for tool in tools:
        namespace = tool.namespace or DEFAULT_NAMESPACE
        route = f"{namespace}.{tool.name}"
        if namespace in RESERVED_NAMESPACES:
            raise ClientToolDeclarationError(
                f"Tool {route}: the {namespace!r} namespace is Vibe's own"
            )
        if tool.permission_scope == "origin" and tool.default_permission != "ask":
            raise ClientToolDeclarationError(
                f"Tool {route}: permission_scope='origin' requires "
                "default_permission='ask'"
            )
        if tool.permission_group is not None and tool.permission_scope != "origin":
            raise ClientToolDeclarationError(
                f"Tool {route}: permission_group requires permission_scope='origin'"
            )
        if tool.permission_group is not None and (
            not _PERMISSION_GROUP_RE.fullmatch(tool.permission_group)
            or (
                tool.permission_group != namespace
                and not tool.permission_group.startswith(f"{namespace}.")
            )
        ):
            raise ClientToolDeclarationError(
                f"Tool {route}: permission_group "
                f"{tool.permission_group!r} must stay within namespace {namespace!r}"
            )
        if (
            tool.permission_group is not None
            and tool.permission_group in declared_groups
            and declared_groups[tool.permission_group] != tool.permission_group
        ):
            raise ClientToolDeclarationError(
                f"Tool {route}: permission_group {tool.permission_group!r} "
                "aliases a sibling tool that does not share that group"
            )
        by_namespace.setdefault(namespace, []).append(
            RustProvidedToolDefinition(
                name=tool.name,
                description=tool.description,
                input_schema=dict(tool.input_schema) or {"type": "object"},
                output_schema=dict(tool.output_schema) if tool.output_schema else None,
                exposure=_EXPOSURE[tool.model_access],
            )
        )
    try:
        return tuple(
            RustToolGroupDefinition(
                name=namespace,
                description="Tools the client provides.",
                tools=definitions,
            )
            for namespace, definitions in by_namespace.items()
        )
    except ValidationError as e:
        raise ClientToolDeclarationError(
            "; ".join(str(error["msg"]) for error in e.errors())
        ) from e


def _pinned_modes(
    groups: Sequence[RustToolGroupDefinition],
    ask_routes: frozenset[str],
    origin_scoped_routes: frozenset[str] = frozenset(),
) -> dict[str, Literal["allow", "ask"] | dict[str, Literal["allow", "ask"]]]:
    modes: dict[str, Literal["allow", "ask"] | dict[str, Literal["allow", "ask"]]] = {}
    for group in groups:
        pinned: dict[str, Literal["allow", "ask"]] = {}
        for tool in group.tools:
            route = f"{group.name}.{tool.name}"
            if route not in ask_routes:
                pinned[tool.name] = "allow"
            elif route in origin_scoped_routes:
                # Origin-scoped client tools are pinned to "ask" (like web_fetch)
                # so Smart Approve never auto-allows opaque args across origins,
                # while Auto Approve bypass still applies.
                pinned[tool.name] = "ask"
        if not pinned:
            continue
        if len(pinned) == len(group.tools) and set(pinned.values()) == {"allow"}:
            modes[group.name] = "allow"
        else:
            modes[group.name] = pinned
    return modes


def _succeeded(result: ClientToolResult) -> ToolSucceeded:
    output = result.output
    return ToolSucceeded(
        text=output if isinstance(output, str) else json.dumps(output),
        output=output,
        meta=dict(result.annotations),
    )


__all__ = [
    "CLIENT_TOOL_PERMISSION_TIMEOUT_SECONDS",
    "CLIENT_TOOL_TIMEOUT_SECONDS",
    "DEFAULT_NAMESPACE",
    "ClientToolCall",
    "ClientToolCaller",
    "ClientToolCallerResolver",
    "ClientToolDeclarationError",
    "ClientToolDefaultPermission",
    "ClientToolDefinition",
    "ClientToolError",
    "ClientToolExecutor",
    "ClientToolPermissionContext",
    "ClientToolPermissionResolver",
    "ClientToolPermissionScope",
    "ClientToolResult",
    "ClientToolRunner",
    "ClientTools",
    "check_client_tools",
]
