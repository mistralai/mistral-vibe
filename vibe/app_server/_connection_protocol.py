from __future__ import annotations

from enum import StrEnum
import math
import ntpath
import posixpath
import re
from typing import TYPE_CHECKING, Annotated, Any, Final, Literal, Self, cast

from pydantic import (
    ConfigDict,
    Field,
    JsonValue,
    SerializerFunctionWrapHandler,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
    field_validator,
    model_serializer,
    model_validator,
)

from vibe.app_server._model import ProtocolModel
from vibe.core.hooks.models import _DEFAULT_HOOK_TIMEOUT, STRICT_HOOK_TYPES, HookType
from vibe.setup.auth._auth_mechanism import AuthMechanism
from vibe.utils import AgentEntrypoint
from vibe.utils.terminal import TerminalEmulator

if TYPE_CHECKING:
    from vibe.core.plugins.unsupported import UnsupportedPart


class ClientInfo(ProtocolModel):
    name: str
    version: str
    title: str | None = None
    entrypoint: AgentEntrypoint = "unknown"
    terminal_emulator: TerminalEmulator = TerminalEmulator.UNKNOWN


type CallbackKind = Literal["approval", "user_input", "connector_auth"]
type ClientToolCapability = Literal[
    "filesystem/read",
    "filesystem/write",
    "terminal",
    "tools/call",
    "tools/resolvePermission",
]
type ClientHookCapability = Literal["hooks/invoke"]
type ClientHookType = Literal[
    "pre_tool", "post_tool", "pre_agent", "post_agent", "pre_llm", "post_llm"
]
type ClientHookErrorPolicy = Literal["allow", "block"]
type ClientHookDecision = Literal["allow", "deny"]

DEFAULT_CLIENT_HOOK_TIMEOUT_SECONDS: Final[float] = _DEFAULT_HOOK_TIMEOUT
MAX_CLIENT_HOOK_TIMEOUT_SECONDS: Final[float] = 300.0
_CLIENT_HOOK_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9._/-]{1,128}$")
_REGEX_MATCH_PREFIX: Final[str] = "re:"
type TransportKind = Literal["in_process", "stdio", "local_socket"]


class ClientToolMethod(StrEnum):
    READ_TEXT_FILE = "clientTool/readTextFile"
    WRITE_TEXT_FILE = "clientTool/writeTextFile"
    TERMINAL_CREATE = "clientTool/terminal/create"
    TERMINAL_WAIT = "clientTool/terminal/wait"
    TERMINAL_OUTPUT = "clientTool/terminal/output"
    TERMINAL_KILL = "clientTool/terminal/kill"
    TERMINAL_RELEASE = "clientTool/terminal/release"


type PlatformCredentialsKind = Literal["oauth_access_token", "oidc_id_token"]


# "process": the client keeps this connection open as long as the process
# runs (Desktop's catalogue), so its account always has a lender.
type PlatformCredentialsLifetime = Literal["connection", "process"]


class PlatformCredentialsCapability(ProtocolModel):
    version: Literal[1]
    kind: PlatformCredentialsKind
    lifetime: PlatformCredentialsLifetime = "connection"
    # The API origin the client's tokens are issued for, when it signed in to
    # a server of its own (Private Cloud, on-prem): the sessions of this
    # connection call that server's endpoints. Absent: Mistral's.
    audience: Annotated[str, Field(min_length=1)] | None = None


class PlatformCredentialsRegistration(ProtocolModel):
    """The OIDC registration of a client's ``oidc_id_token`` when the server
    has none built in for its issuer (Desktop builds signed in to staging):
    the first-party web and regional API origins that also accept the token
    issued for ``audience``. Declared with the client's current capabilities,
    which servers that predate it ignore (``ClientCapabilities`` ignores
    unknown fields); it ignores unknown fields for the same reason.
    """

    model_config = ConfigDict(extra="ignore")

    issuer: Annotated[str, Field(min_length=1)]
    audience: Annotated[str, Field(min_length=1)]
    web_origins: list[str] = Field(default_factory=list)
    regional_api_origins: list[str] = Field(default_factory=list)


type ClientToolDefaultPermission = Literal["always", "ask"]
type ClientToolPermissionScope = Literal["tool", "origin"]


class ClientToolDefinitionParams(ProtocolModel):
    name: Annotated[str, Field(min_length=1)]
    namespace: Annotated[str, Field(min_length=1)]
    description: str
    input_schema: dict[str, JsonValue]
    output_schema: dict[str, JsonValue] | None
    default_permission: ClientToolDefaultPermission = "always"
    permission_scope: ClientToolPermissionScope = "tool"
    permission_group: Annotated[str, Field(min_length=1)] | None = None


class AgentPlugin(ProtocolModel):
    name: Annotated[str, Field(min_length=1)]
    root: Annotated[str, Field(min_length=1)]


class ClientToolCallerParams(ProtocolModel):
    session_id: str
    root_session_id: str
    parent_session_id: str | None = None
    name: str | None = None
    agent_type: str | None = None


class ClientToolCallParams(ProtocolModel):
    call_id: str
    name: str
    input: JsonValue
    tool_call_id: str
    caller: ClientToolCallerParams

    @model_serializer(mode="wrap")
    def serialize_call(
        self, handler: SerializerFunctionWrapHandler
    ) -> dict[str, JsonValue]:
        serialized = handler(self)
        # Null is a valid required input, not an absent optional parameter.
        if self.input is None:
            serialized["input"] = None
        return serialized


class ClientToolCallError(ProtocolModel):
    message: str
    code: str | None = None
    details: JsonValue = None


class ClientToolCallResponse(ProtocolModel):
    output: JsonValue = None
    annotations: dict[str, JsonValue] = Field(default_factory=dict)
    error: ClientToolCallError | None = None


class ClientToolResolvePermissionParams(ProtocolModel):
    name: Annotated[str, Field(min_length=1)]
    input: JsonValue
    caller: ClientToolCallerParams

    @model_serializer(mode="wrap")
    def serialize_call(
        self, handler: SerializerFunctionWrapHandler
    ) -> dict[str, JsonValue]:
        serialized = handler(self)
        # Null is a valid required input, not an absent optional parameter.
        if self.input is None:
            serialized["input"] = None
        return serialized


class ClientToolResolvePermissionResponse(ProtocolModel):
    origin: str | None = None
    target: str | None = None


class ClientHookDefinitionParams(ProtocolModel):
    id: Annotated[StrictStr, Field(min_length=1, max_length=128)]
    type: ClientHookType
    name: Annotated[StrictStr, Field(min_length=1, max_length=128)] | None = None
    match: StrictStr | None = None
    timeout_seconds: StrictFloat | StrictInt | None = None
    on_error: ClientHookErrorPolicy = "allow"

    @field_validator("id")
    @classmethod
    def _validate_id(cls, value: str) -> str:
        if not _CLIENT_HOOK_ID_RE.fullmatch(value):
            raise ValueError(
                "Client hook id must contain 1-128 characters from [A-Za-z0-9._/-]"
            )
        return value

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("Client hook name must not be blank")
        return value

    @field_validator("match")
    @classmethod
    def _validate_match(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not value.strip():
            raise ValueError("Client hook match must not be blank")
        if value.startswith(_REGEX_MATCH_PREFIX):
            try:
                re.compile(value[len(_REGEX_MATCH_PREFIX) :])
            except re.error as exc:
                raise ValueError(f"Invalid client hook match regex: {exc}") from exc
        return value

    @field_validator("timeout_seconds")
    @classmethod
    def _validate_timeout(cls, value: float | int | None) -> float | None:
        if value is None:
            return None
        timeout = float(value)
        if (
            not math.isfinite(timeout)
            or timeout <= 0
            or timeout > MAX_CLIENT_HOOK_TIMEOUT_SECONDS
        ):
            raise ValueError(
                f"Client hook timeoutSeconds must be > 0 and <= {MAX_CLIENT_HOOK_TIMEOUT_SECONDS:g}"
            )
        return timeout

    @model_validator(mode="after")
    def _validate_error_policy(self) -> Self:
        if self.on_error == "block" and HookType(self.type) not in STRICT_HOOK_TYPES:
            allowed = " / ".join(sorted(STRICT_HOOK_TYPES))
            raise ValueError(f'onError="block" is only valid for {allowed} hooks')
        return self


class PreToolHookInputParams(ProtocolModel):
    tool_name: str
    tool_call_id: str
    tool_input: dict[str, JsonValue]


class PostToolHookInputParams(ProtocolModel):
    tool_name: str
    tool_call_id: str
    tool_input: dict[str, JsonValue]
    tool_status: Literal["success", "failure"]
    tool_output: JsonValue = None
    tool_output_text: str = ""
    tool_error: str | None = None
    duration_ms: int | None = None


class PreAgentHookInputParams(ProtocolModel):
    input_kind: str
    prompt: str = ""
    context: str | None = None


class PostAgentHookInputParams(ProtocolModel):
    response_text: str


class PreLlmHookInputParams(ProtocolModel):
    model: str | None = None


class HookToolCallParams(ProtocolModel):
    tool_name: str
    tool_call_id: str
    tool_input: dict[str, JsonValue] | None = None
    tool_input_raw: str | None = None


class PostLlmHookInputParams(ProtocolModel):
    response_text: str
    tool_calls: list[HookToolCallParams] = Field(default_factory=list)
    finish_reason: str | None = None
    usage: dict[str, JsonValue] | None = None


type ClientHookInputParams = (
    PreToolHookInputParams
    | PostToolHookInputParams
    | PreAgentHookInputParams
    | PostAgentHookInputParams
    | PreLlmHookInputParams
    | PostLlmHookInputParams
)


class ClientHookInvokeParams(ProtocolModel):
    hook_id: str
    hook_type: ClientHookType
    session_id: str
    turn_id: str | None = None
    parent_session_id: str | None = None
    cwd: str
    agent_name: str | None = None
    input: ClientHookInputParams


class ClientHookInvokeResponse(ProtocolModel):
    decision: ClientHookDecision = "allow"
    reason: StrictStr | None = None
    system_message: StrictStr | None = None
    tool_input: dict[str, JsonValue] | None = None
    additional_context: StrictStr | None = None
    prompt: StrictStr | None = None
    hide_message: StrictBool = False

    @model_serializer(mode="wrap")
    def _serialize_explicit_fields(
        self, handler: SerializerFunctionWrapHandler
    ) -> dict[str, Any]:
        dumped = cast(dict[str, Any], handler(self))
        explicit_keys = {
            self.__class__.model_fields[name].alias or name
            for name in self.model_fields_set
        } | self.model_fields_set
        return {key: value for key, value in dumped.items() if key in explicit_keys}


class ClientCapabilities(ProtocolModel):
    # Unknown capabilities are ignored, so a client can declare one ahead of
    # the servers that use it.
    model_config = ConfigDict(extra="ignore")

    callback_kinds: list[CallbackKind] = Field(default_factory=list)
    client_tools: list[ClientToolCapability] = Field(default_factory=list)
    client_hooks: list[ClientHookCapability] = Field(default_factory=list)
    session_spawn: bool = False
    # Answer `session/spawn` for any session of the client's owner, named by
    # its `parentSessionId`, so a session no client holds can start one.
    session_spawn_any_parent: bool = False
    # Offer the session tools that reach other sessions, which the server
    # answers itself; the four after it offer one more tool each.
    session_peers: bool = False
    session_peer_restore: bool = False
    session_peer_rename: bool = False
    session_peer_mark_seen: bool = False
    session_peer_pin: bool = False
    agent_worktrees: bool = False
    # The client follows a session's `/project` patch, so the agent may move it.
    agent_projects: bool = False
    # Stream each child session's own events, so the client can keep a replica
    # of it as it does of the root.
    child_session_events: bool = False
    disabled_notifications: list[str] = Field(default_factory=list)
    platform_credentials: PlatformCredentialsCapability | None = None
    platform_credentials_registration: PlatformCredentialsRegistration | None = None
    agent_plugins: list[AgentPlugin] = Field(default_factory=list)
    client_tool_definitions: list[ClientToolDefinitionParams] = Field(
        default_factory=list
    )
    client_hook_definitions: list[ClientHookDefinitionParams] = Field(
        default_factory=list
    )
    # The client renders the MCP Apps of local MCP servers (DSK-2287), so a
    # plugin's are not reported to it, or to its sessions' model, as unsupported.
    mcp_server_apps: bool = False
    # The client shows the agent's todo list while a turn runs, so the system
    # prompt asks the agent to plan multi-step work in it.
    todo_plan: bool = False
    # The server carries on, by itself, the turns this connection's owner
    # (``initialize.account``) left mid-flight in an earlier process.
    resume_left_turns: bool = False
    # Told ``session/states/changed`` when the status or the open callbacks
    # of one of its owner's sessions change.
    session_states: bool = False
    idle_session_release: bool = False
    # Told ``turn/steered`` when the local direct runtime confirms that a
    # steered message was delivered to the model.
    turn_steered: bool = False
    # Folders the client gave its sessions once and gives none now. When the
    # server opens a session with the options its client saved (a left turn,
    # a loop, another session's message), it drops a saved folder that is
    # one of them or holds one. Folders inside them are kept.
    withdrawn_roots: list[str] = Field(default_factory=list)

    def supported_plugin_parts(self) -> frozenset[UnsupportedPart]:
        """The plugin parts this client runs: never reported unsupported to it."""
        return frozenset({"mcp_app"}) if self.mcp_server_apps else frozenset()


class ClientAccount(ProtocolModel):
    """The account the client is signed in to, as opaque strings it reports."""

    organization_id: str
    workspace_id: str
    user_id: str


class ConnectionEnvironment(ProtocolModel):
    """The client's environment and the folder it was started in.

    Each session the connection opens runs with ``vars``: the processes the
    server starts for it, and the variables it reads on its behalf. ``cwd``
    only stands in for the server's own folder before a session exists.
    """

    # Never echoed: a validation error names the field only.
    vars: dict[str, str] = Field(default_factory=dict, repr=False)
    cwd: str | None = None

    @field_validator("vars")
    @classmethod
    def _reject_bad_names(cls, value: dict[str, str]) -> dict[str, str]:
        # Windows keeps per-drive folders in hidden variables named ``=C:``; a
        # process cannot be given them, so they are dropped, not refused.
        kept = {name: item for name, item in value.items() if not name.startswith("=")}
        for name, item in kept.items():
            if not name or "=" in name or "\0" in name or "\0" in item:
                raise ValueError("Environment variable names and values are invalid")
        return kept

    @field_validator("cwd")
    @classmethod
    def _require_absolute_cwd(cls, value: str | None) -> str | None:
        # A relative one would resolve against the server's own folder.
        if value is not None and not (posixpath.isabs(value) or ntpath.isabs(value)):
            raise ValueError("Environment cwd must be an absolute path")
        return value


class InitializeParams(ProtocolModel):
    client_info: ClientInfo
    capabilities: ClientCapabilities = Field(default_factory=ClientCapabilities)
    # With ``client_info.entrypoint``, the connection's owner: only the owner
    # that last opened a session is offered a turn a stop left running in it.
    account: ClientAccount | None = None
    # Which client instance this is (Desktop: its profile folder), among those
    # sharing this Vibe home (see `vibe.app_server._client_instance`).
    client_instance: str | None = Field(default=None, min_length=1, max_length=4096)
    # The client's environment, for the sessions it opens. Without it they run
    # with the server's own environment, as in a private server.
    environment: ConnectionEnvironment | None = None
    # Reserved (ADR 0023): a client reconnecting to the shared server may later
    # present its previous connection's token to reclaim its sessions without
    # a take-over. Clients do not send it yet, and the server ignores it.
    hold_token: str | None = Field(default=None, max_length=4096)


class ServerInfo(ProtocolModel):
    name: str
    version: str


class ClientToolReadTextFileParams(ProtocolModel):
    session_id: str
    path: str
    line: Annotated[StrictInt, Field(ge=1)] | None = None
    limit: Annotated[StrictInt, Field(ge=1)] | None = None


class ClientToolReadTextFileResponse(ProtocolModel):
    content: str


class ClientToolWriteTextFileParams(ProtocolModel):
    session_id: str
    path: str
    content: str


class ClientToolTerminalCreateParams(ProtocolModel):
    session_id: str
    command: str
    args: list[str] | None = None
    env: dict[str, str] | None = None
    cwd: str
    output_byte_limit: Annotated[StrictInt, Field(gt=0)]
    tool_call_id: str | None = None


class ClientToolTerminalCreateResponse(ProtocolModel):
    terminal_id: str


class ClientToolTerminalParams(ProtocolModel):
    session_id: str
    terminal_id: str


class ClientToolTerminalWaitResponse(ProtocolModel):
    exit_code: StrictInt | None = None
    signal: str | None = None


class ClientToolTerminalOutputResponse(ProtocolModel):
    output: str
    truncated: bool


type CliAuthMechanism = AuthMechanism


APP_SERVER_PROTOCOL_VERSION: Final[int] = 1


class InitializeResponse(ProtocolModel):
    server_info: ServerInfo
    # Wire protocol version exposed by the server (response-only so older
    # servers with extra="forbid" on InitializeParams never reject newer
    # clients). Absent (`None`) when parsing replies from older pre-versioned
    # servers whose `events/read` is an empty stub.
    protocol_version: int | None = Field(
        default=None, ge=1, strict=True, exclude_if=lambda value: value is None
    )
    process_id: int | None = None
    # Whether this connection uses the client's platform credentials. A client
    # sends `platformCredentials/invalidated` only when this is true, or once
    # the server asked it for a credential; older servers omit it.
    platform_credentials: bool = False
    # The first-party Mistral auth mechanism bound to this CLI connection
    # (`api_key` or `oidc`). Omitted for Desktop / non-CLI connections and by
    # older servers.
    cli_auth_mechanism: CliAuthMechanism | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # How the shell running `session/shellCommand` reads quotes: `posix` (any
    # `$SHELL` off Windows, Git Bash) or `cmd` (cmd.exe). Older servers omit it.
    shell_command_syntax: Literal["posix", "cmd"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # Client hook IDs registered on this connection from
    # `capabilities.clientHookDefinitions`. Omitted when none were registered
    # and by older servers that do not support `hooks/invoke`, so clients
    # requiring hook enforcement can verify registration before starting or
    # resuming a session.
    registered_client_hooks: list[str] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class PlatformCredentialsResolveParams(ProtocolModel):
    audience: Annotated[str, Field(min_length=1)]
    minimum_validity_ms: Annotated[StrictInt, Field(ge=0, le=300_000)]
    rejected_revision: Annotated[str, Field(min_length=1)] | None = None


class PlatformCredentialsSnapshot(ProtocolModel):
    status: Literal["ready"]
    kind: PlatformCredentialsKind
    token: Annotated[str, Field(min_length=1, repr=False)]
    audience: Annotated[str, Field(min_length=1)]
    expires_at: Annotated[StrictInt, Field(gt=0, le=253_402_300_799_999)]
    revision: Annotated[str, Field(min_length=1)]
    # The tenant an ID token's model requests belong to. The Desktop knows it
    # from its session; omitted when it does not, or for access tokens.
    organization_id: Annotated[str, Field(min_length=1)] | None = None
    workspace_id: Annotated[str, Field(min_length=1)] | None = None


class PlatformCredentialsUnavailable(ProtocolModel):
    status: Literal["unavailable"]
    reason: Literal[
        "missing",
        "reauthentication_required",
        "transient",
        "invalid",
        "unauthorized_after_refresh",
    ]


type PlatformCredentialsResolveResponse = (
    PlatformCredentialsSnapshot | PlatformCredentialsUnavailable
)


class PlatformCredentialsInvalidatedParams(ProtocolModel):
    reason: Literal["logout", "account_changed", "workspace_changed"]
