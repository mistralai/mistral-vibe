"""What the MCP App of an MCP server may ask of that server.

The app runs in a client sandbox and reaches its server only through
``session/mcpApp/readResource`` and ``session/mcpApp/callTool``. Each request
names the server; only a plugin's own server, or one of the user's or the
project's Vibe config, of this session answers. A tool call passes the hooks
and the denials a model call to that tool would, but never asks the user: as in
Vibe Work, the app is the server's own interface, and a tool its server shows
to the app runs when the app calls it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
import copy
from dataclasses import dataclass
import json
import logging
import time
from typing import TYPE_CHECKING, Final, Literal, Protocol

from pydantic import JsonValue

from vibe.app_server._session_backend_port import SessionBackendError
from vibe.app_server.protocol import (
    McpAppCallToolParams,
    McpAppCallToolResponse,
    McpAppPluginSource,
    McpAppReadResourceParams,
    McpAppReadResourceResponse,
    McpAppSource,
    McpAppToolResult,
    ProtocolErrorCode,
)

if TYPE_CHECKING:
    from mistralai_vibe_local_harness.vibe._mcp_models import (
        MCPCallAdmit,
        MCPNormalizedResult,
        MCPReadAdmit,
        MCPToolDescriptor,
        ResolvedMCPServerConfig,
    )
    from vibe.app_server._mcp_app_sources import ContactedServer

logger = logging.getLogger(__name__)

MAX_MCP_APP_RESOURCE_BYTES: Final = 5 * 1024 * 1024
# A tool's input schema is the server's to write; one this large is refused
# rather than compiled.
MAX_MCP_APP_INPUT_SCHEMA_BYTES: Final = 256 * 1024
# How much of a server or tool name an app sent the call log line keeps.
_LOGGED_NAME_CHARS: Final = 128

UNKNOWN_SERVER: Final = "mcp_app_unknown_server"
UNKNOWN_TOOL: Final = "mcp_app_unknown_tool"
TOOL_NOT_APP_VISIBLE: Final = "mcp_app_tool_not_app_visible"
INVALID_ARGUMENTS: Final = "mcp_app_invalid_arguments"
TOOL_DENIED: Final = "mcp_app_tool_denied"
RESOURCE_TOO_LARGE: Final = "mcp_app_resource_too_large"
SERVER_FAILED: Final = "mcp_app_server_failed"
UNAVAILABLE: Final = "mcp_app_unavailable"

type ApprovalDecision = Literal["allow", "ask", "deny"]


class McpAppServerSession(Protocol):
    """The Harness session calls the app's requests go through.

    ADR 0020 gaps (HAR-1419): direct Runtime calls, until the Session API has
    a procedure for an app's requests to its server.
    """

    async def mcp_server_tools(
        self, server_name: str
    ) -> tuple[MCPToolDescriptor, ...]: ...

    async def read_mcp_resource(
        self, *, server_name: str, uri: str, admit: MCPReadAdmit
    ) -> dict[str, JsonValue]: ...

    async def gate_mcp_app_tool_call(
        self, *, server_name: str, remote_name: str, arguments: dict[str, JsonValue]
    ) -> dict[str, JsonValue]: ...

    async def call_mcp_server_tool(
        self,
        *,
        server_name: str,
        remote_name: str,
        arguments: dict[str, JsonValue],
        admit: MCPCallAdmit,
    ) -> MCPNormalizedResult: ...


class HarnessCall(Protocol):
    """Runs one Harness session call, mapping its errors to the app server's."""

    def __call__[ResultT](
        self, operation: Awaitable[ResultT], /
    ) -> Awaitable[ResultT]: ...


@dataclass(frozen=True, slots=True)
class McpAppRequests:
    """Serves the ``session/mcpApp/*`` requests of one session.

    ``app_source`` says whose server the session runs under a server name: a
    plugin's own, one of the user's config, or None for any other (a
    connector, an unknown name). It is the adapter's one rule.
    ``contacted_source`` applies it to the server config the Runtime is about
    to contact, None when the session runs another one under that name: a
    request is named after, and judged against, the server it reaches, so a
    config reload while it awaits cannot change either. ``approval``
    answers, for a tool named as Vibe configures it, what the session's
    approval policy and permission rules decide for a model call; an app's
    call honours only its ``deny``.
    """

    session: McpAppServerSession
    app_source: Callable[[str], McpAppSource | None]
    contacted_source: Callable[[ContactedServer], McpAppSource | None]
    approval: Callable[[str], ApprovalDecision]
    harness_call: HarnessCall

    async def read_resource(
        self, params: McpAppReadResourceParams
    ) -> McpAppReadResourceResponse:
        self._source(params.server)
        # The source keys the app's origin and storage: the server that
        # answers names it.
        contacted = _Contacted()

        def admit(server: ResolvedMCPServerConfig) -> None:
            contacted.source = self._contacted(server)

        result = await self._server_call(
            self.session.read_mcp_resource(
                server_name=params.server, uri=params.uri, admit=admit
            )
        )
        source = contacted.reached()
        if len(_json_bytes(result)) > MAX_MCP_APP_RESOURCE_BYTES:
            raise _refusal(
                ProtocolErrorCode.INVALID_REQUEST,
                RESOURCE_TOO_LARGE,
                "The MCP App resource is larger than 5 MiB",
            )
        contents = result.get("contents")
        meta = result.get("_meta")
        if not isinstance(contents, list):
            raise _refusal(
                ProtocolErrorCode.INTERNAL_ERROR,
                SERVER_FAILED,
                "The MCP server returned no resource contents",
            )
        return McpAppReadResourceResponse.model_validate({
            "contents": [item for item in contents if isinstance(item, dict)],
            "_meta": meta if isinstance(meta, dict) else None,
            "source": source.model_dump(mode="json", by_alias=True),
        })

    async def call_tool(self, params: McpAppCallToolParams) -> McpAppCallToolResponse:
        started = time.monotonic()
        outcome = "failed"
        source: McpAppSource | None = None
        contacted = _Contacted()
        try:
            source = self._source(params.server)
            response = await self._checked_call(params, contacted)
            outcome = "tool_error" if response.result.is_error else "ok"
            return response
        except SessionBackendError as exc:
            data = exc.data
            if isinstance(data, dict) and isinstance(data.get("code"), str):
                outcome = str(data["code"])
            raise
        finally:
            source = contacted.source or source
            # Never the arguments or the result: either can carry user data.
            logger.info(
                "mcp_app.call source=%s plugin=%s server=%s tool=%s "
                "outcome=%s duration_ms=%d",
                None if source is None else source.kind,
                _plugin_name(source),
                _loggable(params.server),
                _loggable(params.tool_name),
                outcome,
                round((time.monotonic() - started) * 1_000),
            )

    async def _checked_call(
        self, params: McpAppCallToolParams, contacted: _Contacted
    ) -> McpAppCallToolResponse:
        tool = await self._tool(params.server, params.tool_name)
        _refuse_hidden(tool, params)
        await asyncio.to_thread(
            _validate_arguments, tool.input_schema, params.arguments
        )
        # In a model call's order: the ``pre_tool_call`` hooks first, then the
        # schema on what they returned, then the denials. Compared with a copy,
        # since a hook may edit the arguments in place and return them.
        sent = copy.deepcopy(params.arguments)
        arguments = await self._server_call(
            self.session.gate_mcp_app_tool_call(
                server_name=params.server,
                remote_name=tool.remote_name,
                arguments=params.arguments,
            )
        )
        if arguments != sent:
            await asyncio.to_thread(
                _validate_arguments, tool.input_schema, arguments, rewritten=True
            )
        self._refuse_denied(tool, params)

        def admit(server: ResolvedMCPServerConfig, listed: MCPToolDescriptor) -> None:
            # Judged again on the server the call reaches: a config reload
            # during the hooks may have hidden, disabled or changed the tool.
            reached = self._contacted(server)
            _refuse_hidden(listed, params)
            self._refuse_denied(listed, params)
            if listed.input_schema != tool.input_schema:
                raise _refusal(
                    ProtocolErrorCode.INVALID_PARAMS,
                    INVALID_ARGUMENTS,
                    f"The tool {params.tool_name!r} changed its input schema "
                    "during the call: try again",
                )
            contacted.source = reached

        result = await self._server_call(
            self.session.call_mcp_server_tool(
                server_name=params.server,
                remote_name=tool.remote_name,
                arguments=arguments,
                admit=admit,
            )
        )
        return McpAppCallToolResponse(result=_tool_result(result))

    def _source(self, server: str) -> McpAppSource:
        source = self.app_source(server)
        if source is None:
            raise _unknown_server(server)
        return source

    def _contacted(self, server: ResolvedMCPServerConfig) -> McpAppSource:
        source = self.contacted_source(server)
        if source is None:
            raise _refusal(
                ProtocolErrorCode.NOT_FOUND,
                UNKNOWN_SERVER,
                f"The MCP server {server.name!r} changed during the request: try again",
            )
        return source

    async def _tool(self, server: str, tool_name: str) -> MCPToolDescriptor:
        tools = await self._server_call(self.session.mcp_server_tools(server))
        for tool in tools:
            if tool.remote_name == tool_name:
                return tool
        raise _refusal(
            ProtocolErrorCode.NOT_FOUND,
            UNKNOWN_TOOL,
            f"The MCP server {server!r} has no tool {tool_name!r}",
        )

    def _refuse_denied(
        self, tool: MCPToolDescriptor, params: McpAppCallToolParams
    ) -> None:
        """Refuse a tool the user turned off or the permission rules deny.

        Vibe Work asks nothing before an app's call: its server-side check is
        only that the tool is visible to the app (le-chat-server
        ``callConnectorToolForApp`` and ``callPluginTool``). Desktop matches
        it, so an ``ask``, the default policy's answer, lets the call run,
        whatever its ``readOnlyHint``. What Work has no counterpart for still
        refuses: a ``never`` rule or the user's tool filters.
        """
        from mistralai_vibe_local_harness.vibe._mcp_naming import mcp_tool_config_name

        # Under the name a model call's route resolves to, so the same config
        # key answers; an app-only tool has no route but follows the scheme.
        if tool.user_disabled or (
            self.approval(mcp_tool_config_name(tool.server_name, tool.remote_name))
            == "deny"
        ):
            raise _refusal(
                ProtocolErrorCode.FORBIDDEN,
                TOOL_DENIED,
                f"The tool {params.tool_name!r} is denied by the approval policy",
            )

    async def _server_call[ResultT](self, call: Awaitable[ResultT]) -> ResultT:
        return await self.harness_call(_typed_failures(call))


@dataclass(slots=True)
class _Contacted:
    """The source of the server a request reached, set right before contact."""

    source: McpAppSource | None = None

    def reached(self) -> McpAppSource:
        if self.source is None:
            # The Runtime answered without contacting a server.
            raise _refusal(
                ProtocolErrorCode.INTERNAL_ERROR,
                SERVER_FAILED,
                "The MCP App request reached no server",
            )
        return self.source


def _refuse_hidden(tool: MCPToolDescriptor, params: McpAppCallToolParams) -> None:
    if not tool.app_visible:
        raise _refusal(
            ProtocolErrorCode.FORBIDDEN,
            TOOL_NOT_APP_VISIBLE,
            f"The tool {params.tool_name!r} is not visible to its MCP App",
        )


async def _typed_failures[ResultT](call: Awaitable[ResultT]) -> ResultT:
    """Turn what the Runtime raises for an app's request into its typed refusal."""
    from mistralai_vibe_local_harness.vibe import HarnessNotImplementedError
    from mistralai_vibe_local_harness.vibe._mcp_models import MCPRuntimeFailure

    try:
        return await call
    except HarnessNotImplementedError as exc:
        # A session the Runtime gave no MCP runtime cannot serve an app.
        raise _refusal(
            ProtocolErrorCode.NOT_IMPLEMENTED,
            UNAVAILABLE,
            "MCP Apps are unavailable in this session",
        ) from exc
    except MCPRuntimeFailure as exc:
        if exc.code == TOOL_DENIED:
            # A ``pre_tool_call`` hook denied it, as it would the model's call.
            raise _refusal(ProtocolErrorCode.FORBIDDEN, TOOL_DENIED, str(exc)) from exc
        if exc.code == "mcp_unknown_server":
            raise _unknown_server(None) from exc
        if exc.code == "mcp_unknown_tool":
            raise _refusal(ProtocolErrorCode.NOT_FOUND, UNKNOWN_TOOL, str(exc)) from exc
        raise SessionBackendError(
            ProtocolErrorCode.INTERNAL_ERROR,
            str(exc),
            {"code": SERVER_FAILED, "mcpCode": exc.code},
            expected=True,
        ) from exc


def _unknown_server(server: str | None) -> SessionBackendError:
    named = "" if server is None else f" named {server!r}"
    return _refusal(
        ProtocolErrorCode.NOT_FOUND,
        UNKNOWN_SERVER,
        f"No MCP server{named} with an app in this session",
    )


def _refusal(
    code: ProtocolErrorCode, app_code: str, message: str
) -> SessionBackendError:
    return SessionBackendError(code, message, {"code": app_code}, expected=True)


def _validate_arguments(
    schema: object, arguments: dict[str, JsonValue], *, rewritten: bool = False
) -> None:
    """Check ``arguments`` against a tool's input schema, offline.

    ``rewritten`` when a ``pre_tool_call`` hook returned them: the refusal
    says so, as a model call's ``invalid_pre_hook_arguments`` does.

    Runs in a worker thread: a schema is the server's to write, and checking
    one can take long. The registry is empty and retrieves nothing, so a
    ``$ref`` the schema does not hold itself (``http://``, ``file://``, ...)
    is never fetched: it fails the call instead.
    """
    from jsonschema import SchemaError, validators
    from jsonschema.exceptions import best_match
    from referencing import Registry
    from referencing.exceptions import Unresolvable

    if not isinstance(schema, Mapping):
        # A boolean schema: MCP requires an object one, so the server judges.
        return
    document = dict(schema)
    if len(_json_bytes(document)) > MAX_MCP_APP_INPUT_SCHEMA_BYTES:
        raise _refusal(
            ProtocolErrorCode.INVALID_PARAMS,
            INVALID_ARGUMENTS,
            "The tool's input schema is larger than 256 KiB",
        )
    validator_class = validators.validator_for(document)
    try:
        validator_class.check_schema(document)
    except SchemaError:
        # The server's own schema is broken: the server judges the call.
        return
    validator = validator_class(document, registry=Registry())
    try:
        error = best_match(validator.iter_errors(arguments))
    except Unresolvable as exc:
        raise _refusal(
            ProtocolErrorCode.INVALID_PARAMS,
            INVALID_ARGUMENTS,
            "The tool's input schema refers to a schema it does not hold",
        ) from exc
    if error is None:
        return
    # The path and the rule only: a value can be user data.
    path = "/".join(str(part) for part in error.absolute_path) or "(root)"
    whose = "A pre_tool hook rewrote the call into invalid" if rewritten else "Invalid"
    raise _refusal(
        ProtocolErrorCode.INVALID_PARAMS,
        INVALID_ARGUMENTS,
        f"{whose} arguments at {path}: fails {error.validator!r}",
    )


def _tool_result(result: MCPNormalizedResult) -> McpAppToolResult:
    if result.structured_content is not None and not isinstance(
        result.structured_content, dict
    ):
        raise _refusal(
            ProtocolErrorCode.INTERNAL_ERROR,
            SERVER_FAILED,
            "The MCP server returned structuredContent that is not an object",
        )
    return McpAppToolResult.model_validate({
        "content": list(result.content),
        "structuredContent": result.structured_content,
        "_meta": result.meta,
        "isError": result.is_error,
    })


def _loggable(name: str) -> str:
    """An app-chosen name, quoted and cut: one bounded line, whatever it holds."""
    if len(name) <= _LOGGED_NAME_CHARS:
        return repr(name)
    return f"{name[:_LOGGED_NAME_CHARS]!r}…"


def _plugin_name(source: McpAppSource | None) -> str | None:
    return source.plugin_name if isinstance(source, McpAppPluginSource) else None


def _json_bytes(value: JsonValue) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


__all__ = [
    "MAX_MCP_APP_INPUT_SCHEMA_BYTES",
    "MAX_MCP_APP_RESOURCE_BYTES",
    "ApprovalDecision",
    "HarnessCall",
    "McpAppRequests",
    "McpAppServerSession",
]
