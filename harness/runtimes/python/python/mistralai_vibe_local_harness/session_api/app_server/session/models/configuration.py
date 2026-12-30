"""Transport-neutral agent configuration accepted by Session procedures."""

import re
from collections.abc import Mapping, Sequence
from hashlib import sha256
from typing import Annotated, Final, Literal, Self, TypeVar, cast
from urllib.parse import quote
from uuid import UUID

from pydantic import (
    AfterValidator,
    ConfigDict,
    Field,
    GetJsonSchemaHandler,
    JsonValue,
    SerializationInfo,
    SerializerFunctionWrapHandler,
    StringConstraints,
    field_validator,
    model_serializer,
    model_validator,
)
from pydantic.json_schema import JsonSchemaValue, SkipJsonSchema
from pydantic_core import CoreSchema, PydanticCustomError

from ....session_values import (
    EXPERIMENTAL,
    INSTRUCTIONS_CONTENT_PATTERN,
    INSTRUCTIONS_KEY_MAX_LENGTH,
    INSTRUCTIONS_KEY_PATTERN,
    OptionalPositiveFiniteSeconds,
    PositiveFiniteSeconds,
    reject_core_instructions_key,
    require_absolute_skill_path,
)
from .base import JsonSchema, SessionModel
from .common import AbsolutePath

type InstructionsKey = Annotated[
    str,
    Field(
        min_length=1,
        max_length=INSTRUCTIONS_KEY_MAX_LENGTH,
        pattern=INSTRUCTIONS_KEY_PATTERN,
        description=(
            "1 to 128 letters, digits, `.`, `_`, `:` or `-`, not starting with `core.` or "
            "`core:` in any letter case."
        ),
    ),
    AfterValidator(reject_core_instructions_key),
]
type InstructionsContent = Annotated[
    str, Field(pattern=INSTRUCTIONS_CONTENT_PATTERN, description="Text that is not blank.")
]

type PostCompactionHookType = Annotated[
    Literal["post_compaction"], Field(json_schema_extra=EXPERIMENTAL)
]
type HookType = (
    Literal[
        "pre_agent_turn",
        "post_agent_turn",
        "pre_llm_call",
        "post_llm_call",
        "pre_mcp_tool_call",
        "post_mcp_tool_call",
        "pre_client_tool_call",
        "post_client_tool_call",
        "pre_tool_call",
        "post_tool_call",
    ]
    | PostCompactionHookType
)
DEFAULT_CONCURRENT_CHILD_TURN_LIMIT: Final = 10
DEFAULT_MAX_SUBAGENT_DEPTH: Final = 2
# The longest program budget an agent may ask for (4 hours); fits Core's u64 budget in ms.
MAX_PROGRAM_TIMEOUT_SECONDS: Final = 4 * 60 * 60
# How long one model call may run on the Workflows host (18 minutes) before the host ends it.
# A stream idle limit must be below it: the host refuses a Session whose limit is not.
WORKFLOW_COMPLETION_DEADLINE_SECONDS: Final = 18 * 60
type ToolModelAccess = Literal["direct", "programmatic", "both"]
"""How the model calls a tool: ``"programmatic"`` from ``run_typescript``, ``"direct"`` from its
tool list, or ``"both"``."""
# A tool name of 1 to 128 characters, as MCP recommends (SHOULD), and at most one entry per tool
# of a large server: the map rides in every Session start and child start.
MAX_TOOL_NAME_LENGTH: Final = 128
MAX_TOOL_MODEL_ACCESS_ENTRIES: Final = 512
type ToolModelAccessMap = Annotated[
    dict[Annotated[str, Field(min_length=1, max_length=MAX_TOOL_NAME_LENGTH)], ToolModelAccess],
    Field(max_length=MAX_TOOL_MODEL_ACCESS_ENTRIES),
]
"""Tool name, as the server lists it, to how the model reaches that tool."""
_MCP_TOOL_MODEL_ACCESS_DESCRIPTION: Final = (
    "Tool name, as the server lists it, to how the model reaches that tool. A tool left out "
    "follows model_access. A tool cannot be both here and in disabled_tools."
)
type SandboxAccess = Literal["none", "files", "full"]
SANDBOX_ACCESS_RANK: Final[dict[SandboxAccess, int]] = {"none": 0, "files": 1, "full": 2}

_ENVIRONMENT_VARIABLE_NAME: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# An HTTP field name is an RFC 9110 token.
_HTTP_FIELD_NAME: Final = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
# Credentials whose alphabet is also a valid variable name, so the name check alone passes them.
_CREDENTIAL_PREFIXES: Final = (
    "ghp_",
    "gho_",
    "ghu_",
    "ghs_",
    "ghr_",
    "github_pat_",
    "xoxb",
    "xoxp",
    "xoxa",
    "xoxe",
)
type PermissionDecision = Literal["allow", "deny", "ask"]
_REMOVED_TOOL_SELECTION_FIELDS: Final = (
    "enabled_tools",
    "enabledTools",
    "disabled_tools",
    "disabledTools",
    "flags",
)


class ProgrammaticToolCallingHarnessState(SessionModel):
    """Options of an enabled programmatic tool calling feature.

    Part of `AgentHarnessState`: what the Harness saves of these options.
    """

    sleep: bool = Field(
        default=True,
        description="Expose `tools.self.sleep` to programs.",
    )


class BuiltinsHarnessState(SessionModel):
    """Harness-owned features the model can use.

    Part of `AgentHarnessState`: what the Harness saves of the built-in features.

    A disabled feature has no tool and no guidance in model context.
    """

    skills: bool = Field(
        default=True,
        description="Expose the `skill` tool while at least one skill is configured.",
    )
    subagents: bool = Field(
        default=True,
        description=(
            "Expose `tools.agents`. Requires programmatic tool calling. When off, a child "
            "keeps `send_message` and `wait` to reach the rest of its tree."
        ),
    )
    programmatic_tool_calling: bool | ProgrammaticToolCallingHarnessState = Field(
        default=True,
        description=(
            "Expose `run_typescript` and the `tools.<group>` catalog, with "
            "`search_tool_functions` when the catalog has more than `tools.self`. An options "
            "object enables the feature."
        ),
    )
    background_processes: bool | None = Field(
        default=None,
        description=(
            "Expose `tools.process`. Omitted enables them when the Host supports them, "
            "sandbox access is `full`, and programmatic tool calling is enabled. True fails "
            "Session start when the Host cannot honor it."
        ),
    )
    # Experimental; omitted while off, so such a configuration reads the same to a Runtime
    # that predates it.
    wake_idle_on_commands: bool = Field(
        default=False,
        exclude_if=lambda value: not value,
        json_schema_extra=EXPERIMENTAL,
        description=(
            "Experimental: input from work the agent started, a direct subagent's message "
            "or result or a background process's end, starts a Turn in the idle agent. "
            "Off, the input waits for the agent's next Turn."
        ),
    )

    @property
    def programmatic_enabled(self) -> bool:
        return self.programmatic_tool_calling is not False

    @property
    def programmatic_sleep(self) -> bool:
        options = self.programmatic_tool_calling
        if isinstance(options, ProgrammaticToolCallingHarnessState):
            return options.sleep
        return options

    @model_validator(mode="after")
    def validate_programmatic_dependents(self) -> Self:
        if self.programmatic_enabled:
            return self
        if self.subagents:
            raise ValueError(
                "builtins.subagents requires builtins.programmatic_tool_calling; "
                "set subagents to false"
            )
        if self.background_processes:
            raise ValueError(
                "builtins.background_processes requires builtins.programmatic_tool_calling"
            )
        return self


class _OmitOnly:
    """Describes an `_Omittable` field without null; validation keeps `T | None`, so a value
    newer than this reader inside `T` still reports only that value's error."""

    def __get_pydantic_json_schema__(
        self, core_schema: CoreSchema, handler: GetJsonSchemaHandler
    ) -> JsonSchemaValue:
        schema = handler(core_schema)
        variants = [variant for variant in schema["anyOf"] if variant != {"type": "null"}]
        return variants[0] if len(variants) == 1 else {**schema, "anyOf": variants}


# A layer field that is omitted to inherit and never null; `validate_layer` refuses null.
# Layer fields default with `default_factory`: a schema default would read an omitted field
# as set to it, while omitted means inherit.
_Value = TypeVar("_Value")
_Omittable = Annotated[_Value | None, _OmitOnly()]


def _omittable_fields(model: type[SessionModel]) -> set[str]:
    return {
        name
        for name, field in model.model_fields.items()
        if any(isinstance(marker, _OmitOnly) for marker in field.metadata)
    }


class SubagentBuiltinsHarnessState(SessionModel):
    """One partial built-ins layer: omitted fields inherit and present fields replace.

    Part of `SubagentHarnessState`: what the Harness saves of a subagent's built-in features.

    Explicit null is accepted only for `background_processes`, where it restores the Host
    default. Serialization preserves field presence.
    """

    skills: _Omittable[bool] = Field(default_factory=lambda: None)
    subagents: _Omittable[bool] = Field(default_factory=lambda: None)
    programmatic_tool_calling: _Omittable[bool | ProgrammaticToolCallingHarnessState] = Field(
        default_factory=lambda: None
    )
    background_processes: bool | None = Field(default_factory=lambda: None)
    wake_idle_on_commands: _Omittable[bool] = Field(
        default_factory=lambda: None, json_schema_extra=EXPERIMENTAL
    )

    @model_validator(mode="after")
    def validate_layer(self) -> Self:
        for name in self.model_fields_set & _omittable_fields(type(self)):
            if getattr(self, name) is None:
                raise ValueError(f"builtins field {name!r} cannot be null; omit it to inherit")
        return self

    # No return annotation: Pydantic would take an annotated return type as the
    # serialization schema of the whole model, which would hide the fields.
    @model_serializer(mode="wrap")
    def serialize_layer(self, handler: SerializerFunctionWrapHandler, info: SerializationInfo):
        return _serialize_present_fields(self, handler, info)

    def apply(self, parent: BuiltinsHarnessState) -> BuiltinsHarnessState:
        """Return ``parent`` with the fields this layer sets replaced."""

        values = {name: getattr(parent, name) for name in BuiltinsHarnessState.model_fields}
        values.update({name: getattr(self, name) for name in self.model_fields_set})
        return BuiltinsHarnessState.model_validate(values)


def reject_removed_tool_selection(data: object, *, owner: str) -> object:
    """Fail on a non-empty legacy tool selection instead of silently widening the agent."""

    if not isinstance(data, dict):
        return data
    for name in _REMOVED_TOOL_SELECTION_FIELDS:
        value = data.get(name)
        if value is not None and value != []:
            raise ValueError(
                f"{owner}.{name} was removed; use builtins and sandbox_access to turn off "
                "Harness features, and the MCP or connector configuration to filter their tools"
            )
    return data


class PermissionRule(SessionModel):
    """Permission behavior for calls whose stable tool ID matches ``tools``."""

    model_config = ConfigDict(frozen=True)

    tools: tuple[str, ...]
    """Glob patterns of the stable tool IDs, such as ``client.deploy_service``, that select the
    rule."""
    decision: PermissionDecision
    """``"allow"``, ``"ask"`` or ``"deny"``: the decision when no argument pattern decides."""
    allowlist: tuple[str, ...] = ()
    """Argument patterns that run without approval, unless ``denylist`` or ``sensitive`` matches;
    when not empty, other calls ask."""
    denylist: tuple[str, ...] = ()
    """Argument patterns that cannot run."""
    sensitive: tuple[str, ...] = ()
    """Argument patterns that ask for approval."""


class PermissionPolicy(SessionModel):
    """Ordered permission rules and the fallback for calls that match no rule."""

    model_config = ConfigDict(frozen=True)

    default: PermissionDecision
    """``"allow"``, ``"ask"`` or ``"deny"``: the decision for a call that matches no rule."""
    rules: tuple[PermissionRule, ...] = ()
    """The rules, in order: the first whose ``tools`` match the call applies."""


class CapabilityBindingReference(SessionModel):
    """Stable serializable identity matched to one live Host registration."""

    id: Annotated[str, Field(min_length=1)]


class ToolAnnotations(SessionModel):
    """Hints about what a tool does, as the Model Context Protocol (MCP) names them.

    A hint the tool does not declare is absent, and an approver reads it with MCP's default:
    not read-only, destructive, not idempotent, open world. They are for approvers; the model
    does not see them.
    """

    read_only_hint: bool | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="The tool does not change its environment. MCP default: false.",
    )
    destructive_hint: bool | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="The tool may delete or overwrite data. MCP default: true.",
    )
    idempotent_hint: bool | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Repeat calls with the same arguments change nothing more. MCP default: false.",
    )
    open_world_hint: bool | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="The tool reaches systems outside the agent's own. MCP default: true.",
    )


class ToolDefinition(SessionModel):
    """Caller-declared tool whose execution is supplied by a Host registration."""

    namespace: Annotated[str | None, Field(min_length=1)] = None
    name: Annotated[str, Field(min_length=1)]
    description: str = ""
    input_schema: JsonSchema = Field(default_factory=dict)
    output_schema: JsonSchema = Field(default_factory=dict)
    model_access: ToolModelAccess = "programmatic"
    required_session_input_ids: Annotated[list[str], Field(default_factory=list)] = Field(
        default_factory=list,
        description="Session input IDs this tool requires, never part of its model-visible schema.",
    )
    annotations: ToolAnnotations | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "Hints about what the tool does, sent to approvers with each approval of it. "
            "The model does not see them."
        ),
    )

    @property
    def binding_reference(self) -> CapabilityBindingReference:
        namespace = "" if self.namespace is None else quote(self.namespace, safe="")
        name = quote(self.name, safe="")
        return CapabilityBindingReference(id=f"tool:{namespace}:{name}")


class AlwaysHookMatcher(SessionModel):
    type: Literal["always"] = "always"


class ToolNameHookMatcher(SessionModel):
    type: Literal["tool_names"] = "tool_names"
    tool_names: Annotated[list[str], Field(min_length=1)]


type HookMatcher = Annotated[
    AlwaysHookMatcher | ToolNameHookMatcher,
    Field(discriminator="type"),
]


class HookDefinition(SessionModel):
    type: HookType
    name: Annotated[str, Field(min_length=1)]
    matcher: HookMatcher = Field(default_factory=AlwaysHookMatcher)
    required_session_input_ids: Annotated[list[str], Field(default_factory=list)] = Field(
        default_factory=list,
        description="Session input IDs this hook requires.",
    )

    @property
    def binding_reference(self) -> CapabilityBindingReference:
        return CapabilityBindingReference(id=f"hook:{quote(self.name, safe='')}")

    @field_validator("matcher", mode="before")
    @classmethod
    def normalize_matcher(cls, value: object) -> object:
        if value is None or value == {}:
            return {"type": "always"}
        if isinstance(value, dict) and "toolNames" in value and "tool_names" not in value:
            return {**value, "tool_names": value["toolNames"]}
        return value


def check_tool_model_access(
    disabled_tools: Sequence[str], tool_model_access: Mapping[str, object]
) -> None:
    """Refuse a tool that an MCP source both disables and gives a model access to."""

    if both := sorted(set(disabled_tools) & tool_model_access.keys()):
        raise ValueError(
            f"tool_model_access names the disabled tools {both}: a disabled tool is not mounted, "
            "so the model cannot reach it; remove each from disabled_tools or tool_model_access"
        )


class McpHttpSourceConfiguration(SessionModel):
    """HTTP MCP source whose credentials are supplied by the host."""

    # A value in `auth_header_env_vars` may be a credential pasted in place of a variable name, so
    # no validation error may print the input.
    model_config = ConfigDict(hide_input_in_errors=True)

    transport: Literal["http"] = "http"
    id: Annotated[str | None, Field(min_length=1)] = None
    name: Annotated[str | None, Field(min_length=1)] = None
    namespace: Annotated[str | None, Field(min_length=1)] = None
    url: Annotated[str, Field(min_length=1)]
    auth_header_env_vars: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Header name to the NAME of the environment variable holding that header's complete "
            "value, never the value itself. The host resolves each name when it makes the request, "
            "so no credential is carried in Session state. Each header name must be an HTTP token "
            "such as 'Authorization' or 'X-Api-Key', and appear once: names are case-insensitive."
        ),
    )
    model_access: ToolModelAccess = "programmatic"
    disabled_tools: list[str] = Field(default_factory=list)
    tool_model_access: ToolModelAccessMap = Field(
        default_factory=dict,
        exclude_if=lambda value: not value,
        description=_MCP_TOOL_MODEL_ACCESS_DESCRIPTION,
        json_schema_extra=EXPERIMENTAL,
    )
    startup_timeout_seconds: PositiveFiniteSeconds = 30.0
    tool_timeout_seconds: PositiveFiniteSeconds = 300.0

    @model_validator(mode="after")
    def _reject_model_access_on_disabled_tools(self) -> Self:
        check_tool_model_access(self.disabled_tools, self.tool_model_access)
        return self

    @field_validator("auth_header_env_vars")
    @classmethod
    def validate_auth_header_env_vars(cls, value: dict[str, str]) -> dict[str, str]:
        # A rejected variable is never echoed: it may be a credential pasted in place of its name.
        seen: dict[str, str] = {}
        for header, variable in value.items():
            if not header.strip():
                raise ValueError(
                    "auth_header_env_vars maps a header name to an environment variable name; "
                    "a header name may not be blank"
                )
            if not _HTTP_FIELD_NAME.fullmatch(header):
                raise ValueError(
                    f"auth_header_env_vars has an invalid header name {header!r}: a header name "
                    "is an HTTP token such as 'Authorization' or 'X-Api-Key', without spaces, "
                    "colons or other separators"
                )
            if (previous := seen.setdefault(header.lower(), header)) != header:
                raise ValueError(
                    f"auth_header_env_vars sets the same header twice, as {previous!r} and "
                    f"{header!r}; header names are case-insensitive"
                )
            if not is_environment_variable_name(variable):
                raise ValueError(
                    f"auth_header_env_vars[{header!r}] must be the NAME of an environment variable "
                    "holding the header value, such as 'MY_MCP_TOKEN', never the value itself"
                )
        return value


def is_environment_variable_name(variable: str) -> bool:
    """Whether ``variable`` names an environment variable and does not look like a credential."""

    return bool(_ENVIRONMENT_VARIABLE_NAME.fullmatch(variable)) and not variable.startswith(
        _CREDENTIAL_PREFIXES
    )


class McpHostSourceConfiguration(SessionModel):
    """Host-resolved MCP source whose endpoint is never serialized in Runtime state."""

    transport: Literal["host"] = "host"
    id: Annotated[str | None, Field(min_length=1)] = None
    name: Annotated[str | None, Field(min_length=1)] = None
    namespace: Annotated[str | None, Field(min_length=1)] = None
    source_ref: Annotated[str | None, Field(min_length=1)] = None
    model_access: ToolModelAccess = "programmatic"
    disabled_tools: list[str] = Field(default_factory=list)
    tool_model_access: ToolModelAccessMap = Field(
        default_factory=dict,
        exclude_if=lambda value: not value,
        description=_MCP_TOOL_MODEL_ACCESS_DESCRIPTION,
        json_schema_extra=EXPERIMENTAL,
    )
    startup_timeout_seconds: PositiveFiniteSeconds = 30.0
    tool_timeout_seconds: PositiveFiniteSeconds = 300.0

    @model_validator(mode="after")
    def _reject_model_access_on_disabled_tools(self) -> Self:
        check_tool_model_access(self.disabled_tools, self.tool_model_access)
        return self


class McpStdioSourceConfiguration(SessionModel):
    """Stdio MCP source that runs as a retained background process in the Session sandbox.

    The server starts from a clean environment (the system `PATH`, `LANG`, `HOME` and
    `TMPDIR`), then `env`: set anything else it needs in `env`. A durable Session keeps `env`
    in its history, so it must hold no secret.

    This model is experimental: a minor release can change it without a compatibility path.
    """

    model_config = ConfigDict(json_schema_extra=EXPERIMENTAL)

    transport: Literal["stdio"] = "stdio"
    id: Annotated[str | None, Field(min_length=1)] = None
    name: Annotated[str | None, Field(min_length=1)] = None
    namespace: Annotated[str | None, Field(min_length=1)] = None
    command: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    args: list[str] = Field(default_factory=list)
    cwd: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)] | None = None
    env: dict[str, str] = Field(default_factory=dict, exclude_if=lambda env: not env)
    model_access: ToolModelAccess = "programmatic"
    disabled_tools: list[str] = Field(default_factory=list)
    tool_model_access: ToolModelAccessMap = Field(
        default_factory=dict,
        exclude_if=lambda value: not value,
        description=_MCP_TOOL_MODEL_ACCESS_DESCRIPTION,
        json_schema_extra=EXPERIMENTAL,
    )
    startup_timeout_seconds: PositiveFiniteSeconds = 30.0
    tool_timeout_seconds: PositiveFiniteSeconds = 300.0

    @model_validator(mode="after")
    def _reject_model_access_on_disabled_tools(self) -> Self:
        check_tool_model_access(self.disabled_tools, self.tool_model_access)
        return self


type McpSourceConfiguration = Annotated[
    McpHttpSourceConfiguration | McpHostSourceConfiguration | McpStdioSourceConfiguration,
    Field(discriminator="transport"),
]


class ConnectorAllSelection(SessionModel):
    type: Literal["all"] = "all"


class ConnectorAllowlistSelection(SessionModel):
    type: Literal["allowlist"] = "allowlist"
    connector_ids: Annotated[list[str], Field(min_length=1)]


type ConnectorSelection = Annotated[
    ConnectorAllSelection | ConnectorAllowlistSelection,
    Field(discriminator="type"),
]
type MaterializedSkillPath = Annotated[AbsolutePath, Field(pattern=r"(?:^|[\\/])SKILL\.md$")]


class MistralConnectorConfiguration(SessionModel):
    """Mistral connector discovery and authentication policy."""

    selection: ConnectorSelection = Field(default_factory=ConnectorAllSelection)
    credential_names: dict[str, str] = Field(default_factory=dict)
    authentication: Literal["interactive", "existing_only"] = "interactive"
    execution_identity: Literal["auto", "deployment"] = "auto"
    tool_model_access: dict[Annotated[str, Field(min_length=1)], ToolModelAccessMap] = Field(
        default_factory=dict,
        exclude_if=lambda value: not value,
        json_schema_extra=EXPERIMENTAL,
        description=(
            "Connector id to how the model reaches each of its tools, by tool name. A connector's "
            "tools are programmatic: only the tools listed here change. With an allowlist "
            "selection, each id must be one of its connector_ids, so a connector that the host "
            "adds for a plugin takes no entry; with an all selection, an id the Session does not "
            "have is ignored."
        ),
    )

    @model_validator(mode="after")
    def _reject_tool_model_access_for_unselected_connectors(self) -> Self:
        if not isinstance(self.selection, ConnectorAllowlistSelection):
            return self
        if unknown := sorted(self.tool_model_access.keys() - set(self.selection.connector_ids)):
            raise ValueError(
                f"tool_model_access names the connectors {unknown}, which selection.connector_ids "
                "does not list; add each to connector_ids or remove it from tool_model_access"
            )
        return self


class SandboxHarnessState(SessionModel):
    """Part of `AgentHarnessState`: what the Harness saves of the sandbox configuration."""

    type: Literal["local", "managed"] = "local"
    image: str | None = None
    size: str | None = None
    network_access: bool | None = None
    env: dict[str, str] = Field(default_factory=dict)
    options: dict[str, JsonValue] = Field(default_factory=dict)


class SkillDefinition(SessionModel):
    """Legacy inline skill available to an app-server session."""

    name: Annotated[str, Field(min_length=1)]
    description: Annotated[str, Field(min_length=1)]
    content: Annotated[str, Field(min_length=1)]
    license: str | None = None
    compatibility: str | None = None
    metadata: dict[str, JsonValue] = Field(default_factory=dict)
    allowed_tools: list[str] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def reject_materialized_path(cls, data: object) -> object:
        if isinstance(data, dict) and "path" in data:
            raise PydanticCustomError(
                "skill_inline_content_migration_required",
                "inline and materialized skill fields cannot be combined",
            )
        return data


class MaterializedSkillDefinition(SessionModel):
    """One materialized skill available to a Unified Harness remote session."""

    name: Annotated[str, Field(min_length=1)]
    description: Annotated[str, Field(min_length=1)]
    path: MaterializedSkillPath

    @model_validator(mode="before")
    @classmethod
    def reject_inline_content(cls, data: object) -> object:
        if isinstance(data, dict) and "content" in data:
            raise PydanticCustomError(
                "skill_inline_content_migration_required",
                "inline skill content is unsupported; provide a materialized SKILL.md path",
            )
        return data

    @field_validator("description", "path")
    @classmethod
    def reject_blank_values(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("value must not be blank")
        return value

    @field_validator("path")
    @classmethod
    def require_absolute_path(cls, value: str) -> str:
        return require_absolute_skill_path(value)


type SessionSkillDefinition = SkillDefinition | MaterializedSkillDefinition


class LocalSkillSourceFile(SessionModel):
    path: Annotated[str, Field(min_length=1)]
    content_base64: str


class LocalSkillSourceConfiguration(SessionModel):
    type: Literal["local"] = "local"
    files: list[LocalSkillSourceFile] = Field(default_factory=list)


class RegistrySkillSourceConfiguration(SessionModel):
    type: Literal["registry"] = "registry"
    id: UUID
    version: Annotated[int | None, Field(ge=1)] = None


type SkillSourceConfiguration = Annotated[
    LocalSkillSourceConfiguration | RegistrySkillSourceConfiguration,
    Field(discriminator="type"),
]


def _inside_the_plugin(path: str) -> str:
    """Refuse a path that starts at a root or climbs out of the plugin's folder."""

    if path[:1] in ("/", "\\") or ".." in re.split(r"[\\/]", path):
        raise ValueError("a plugin path is relative to the plugin's root and stays inside it")
    return path


# One alias with one pattern: an alias that another `Field` narrows gets a schema name with an
# object id, which changes from run to run. The pattern has no look-around, which the Rust
# regex engine refuses; the validator keeps the path inside the plugin.
type PluginSkillPath = Annotated[
    str,
    StringConstraints(min_length=1, pattern=r"(?:^|[\\/])SKILL\.md$"),
    AfterValidator(_inside_the_plugin),
]


class PluginSkillDefinition(SessionModel):
    """One skill of a plugin: its `SKILL.md` lives at `path`, relative to the plugin's root."""

    model_config = ConfigDict(json_schema_extra=EXPERIMENTAL)

    name: Annotated[str, Field(min_length=1)]
    description: Annotated[str, Field(min_length=1)]
    path: PluginSkillPath


class PluginMcpStdioServer(SessionModel):
    """A plugin's stdio MCP server, run in the sandbox, as its `mcp.json` declares it.

    `${PLUGIN_ROOT}` in `command`, `args`, `env` and `cwd` is the plugin's mounted root, and
    `${PLUGIN_DATA}` a folder the plugin may write to. A relative `cwd` is relative to the
    root, which is also the default.
    """

    # `env` may hold a credential: a validation error must not print it.
    model_config = ConfigDict(json_schema_extra=EXPERIMENTAL, hide_input_in_errors=True)

    transport: Literal["stdio"] = "stdio"
    command: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict, exclude_if=lambda env: not env)
    cwd: str | None = Field(default=None, exclude_if=lambda value: value is None)


class PluginMcpStreamableHttpServer(SessionModel):
    """A plugin's Streamable HTTP MCP server, as its `mcp.json` declares it.

    The Worker never calls it: the Runtime starts a bridge process in the sandbox, which relays
    each JSON-RPC message to `url`, so the call leaves through the sandbox's network and follows
    its policy. The bridge runs on the sandbox's `python3`. `${PLUGIN_ROOT}` and `${PLUGIN_DATA}`
    in `url` and `headers` are expanded as for a stdio server.
    """

    # `headers` may hold a credential: a validation error must not print it.
    model_config = ConfigDict(json_schema_extra=EXPERIMENTAL, hide_input_in_errors=True)

    transport: Literal["streamable-http"] = "streamable-http"
    url: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    headers: dict[str, str] = Field(default_factory=dict, exclude_if=lambda headers: not headers)


# No discriminator: a stdio server written before `transport` existed has none, and each variant
# requires its own field (`command`, `url`), so the union picks the one that validates.
type PluginMcpServerTransport = PluginMcpStdioServer | PluginMcpStreamableHttpServer


class PluginMcpServer(SessionModel):
    """One MCP server of a plugin, with the tools its build-time manifest lists.

    `tools` are MCP `Tool` objects as `tools/list` returns them: the Runtime offers them
    without starting the server, and starts it at the first call.
    """

    model_config = ConfigDict(json_schema_extra=EXPERIMENTAL)

    name: Annotated[str, Field(min_length=1)]
    server: PluginMcpServerTransport
    tools: list[dict[str, JsonValue]] = Field(default_factory=list)
    instructions: str | None = Field(default=None, exclude_if=lambda value: value is None)


class PluginConnectorReference(SessionModel):
    """One Mistral connector a plugin's `ai.mistral.vibe/connectors.json` declares.

    `id` is the connector's name or template, as the user's connectors list it. The Host
    mounts the user's matching connector, never a credential or a URL from the plugin, and only
    the `tools` the plugin declares on a connector it added.
    """

    model_config = ConfigDict(json_schema_extra=EXPERIMENTAL)

    id: Annotated[str, Field(min_length=1, max_length=256)]
    tools: list[Annotated[str, Field(min_length=1)]] = Field(
        default_factory=list, exclude_if=lambda value: not value
    )


class PluginDefinition(SessionModel):
    """One plugin a Session has on, pinned to one version.

    The Runtime mounts its files in the sandbox, at `/plugins/<name>/<version>` outside the
    workdir, the first time the model reads one of its skills or calls one of its tools. The
    Host resolves `mount_ref` to the files: the Runtime never reads it.

    This model is experimental: a minor release can change it without a compatibility path.
    """

    model_config = ConfigDict(json_schema_extra=EXPERIMENTAL)

    name: Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")]
    version: Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,127}$")]
    description: str = ""
    mount_ref: Annotated[str, Field(min_length=1)]
    skills: list[PluginSkillDefinition] = Field(default_factory=list)
    mcp_servers: list[PluginMcpServer] = Field(default_factory=list)
    # Left out when empty, so a plugin without connectors reads as before.
    connectors: list[PluginConnectorReference] = Field(
        default_factory=list, exclude_if=lambda value: not value
    )

    @model_validator(mode="after")
    def validate_unique_names(self) -> Self:
        skill_names = [skill.name for skill in self.skills]
        if len(skill_names) != len(set(skill_names)):
            raise ValueError(f"plugin {self.name!r} has duplicate skill names")
        server_names = [server.name for server in self.mcp_servers]
        if len(server_names) != len(set(server_names)):
            raise ValueError(f"plugin {self.name!r} has duplicate MCP server names")
        return self


class PluginSourceDefinition(SessionModel):
    """Plugins the Host lists when the Session starts, such as the AI Registry's.

    `name` names one plugin, at `version` or its current version; without `name`, every
    plugin of the source that is on for the Session's user. The Host's `PluginCatalog`
    resolves them to `PluginDefinition`s, each pinned to one version: the Session keeps them
    until its plugins change.

    This model is experimental: a minor release can change it without a compatibility path.
    """

    model_config = ConfigDict(json_schema_extra=EXPERIMENTAL)

    kind: Literal["registry"] = "registry"
    name: Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")] | None = None
    version: Annotated[str, Field(min_length=1, max_length=128)] | None = None

    @model_validator(mode="after")
    def validate_version_names_a_plugin(self) -> Self:
        if self.version is not None and self.name is None:
            raise ValueError("a plugin source with a version names one plugin")
        return self


class SkillInlineContentMigrationError(ValueError):
    pass


def calculate_skill_catalog_fingerprint(skills: Sequence[MaterializedSkillDefinition]) -> str:
    """Calculate the canonical fingerprint for one materialized skill catalog."""

    digest = sha256()
    for skill in sorted(skills, key=lambda value: value.name.encode("utf-8")):
        for value in (skill.name, skill.description, skill.path):
            encoded = value.encode("utf-8")
            digest.update(len(encoded).to_bytes(4, byteorder="big"))
            digest.update(encoded)
    return digest.hexdigest()


class ExperimentalIdleStarts(SessionModel):
    """Experimental: whether a stop holds the Turns the agents of the tree start on their own,
    at any depth. Which inputs start such a Turn is each agent's
    `builtins.wake_idle_on_commands`.

    This model is experimental: a minor release can change it without a compatibility path.
    """

    model_config = ConfigDict(json_schema_extra=EXPERIMENTAL)

    # After a stop by its controller, an agent and every agent below it, idle or running,
    # start no Turn on their own until their own controller's next input.
    hold_after_stop: bool = False


class SubagentPolicy(SessionModel):
    """Delegation limits for one Session tree, read from the root configuration only."""

    concurrent_child_turn_limit: Annotated[int, Field(ge=1)] = DEFAULT_CONCURRENT_CHILD_TURN_LIMIT
    # The deepest level that may exist below the root (depth 0); agents at it cannot spawn.
    max_depth: Annotated[int, Field(ge=1)] = DEFAULT_MAX_SUBAGENT_DEPTH
    idle_message_starts: Literal["direct_children", "none"] = "direct_children"
    # Experimental; the Agents SDK sets it with `experimental.with_idle_starts`. Omitted while
    # every flag is off, so such a configuration reads the same to a Runtime that predates it.
    experimental_idle_starts: ExperimentalIdleStarts = Field(
        default_factory=ExperimentalIdleStarts,
        exclude_if=lambda value: value == ExperimentalIdleStarts(),
        json_schema_extra=EXPERIMENTAL,
    )


class SubagentHarnessState(SessionModel):
    """One named partial layer; omitted fields inherit and present collections replace.

    Part of `AgentHarnessState`: what the Harness saves of one subagent's configuration.

    Serialization preserves field presence, including explicit null for nullable
    settings, so Workflow inputs retain the author's inheritance choices.
    """

    description: str = Field(min_length=1)
    instructions: str = Field(min_length=1)
    completion: _Omittable[dict[str, JsonValue]] = Field(default_factory=lambda: None)
    max_iterations: Annotated[int | None, Field(gt=0)] = Field(default_factory=lambda: None)
    max_identical_tool_failures: Annotated[int | None, Field(gt=0)] = Field(
        default_factory=lambda: None,
        json_schema_extra=EXPERIMENTAL,
        description=(
            "Experimental: a minor release may change or remove it. "
            "Replaces the parent's limit; omitted inherits it. Explicit null sets no limit."
        ),
    )
    first_output_timeout_seconds: OptionalPositiveFiniteSeconds = Field(
        default_factory=lambda: None
    )
    stream_idle_timeout_seconds: OptionalPositiveFiniteSeconds = Field(
        default_factory=lambda: None,
        json_schema_extra=EXPERIMENTAL,
        description=(
            "Experimental: a minor release may change or remove it. "
            "Replaces the parent's limit; omitted inherits it. Explicit null resets it to "
            "the Runtime's default. A limit above the Runtime's maximum fails the spawn."
        ),
    )
    program_timeout_seconds: Annotated[
        OptionalPositiveFiniteSeconds, Field(le=MAX_PROGRAM_TIMEOUT_SECONDS)
    ] = Field(
        default_factory=lambda: None,
        json_schema_extra=EXPERIMENTAL,
        description=(
            "Experimental: a minor release may change or remove it. "
            "Replaces the parent's program time budget; omitted inherits it. Explicit null "
            "resets it to the Host's default."
        ),
    )
    builtins: _Omittable[SubagentBuiltinsHarnessState] = Field(default_factory=lambda: None)
    sandbox_access: SandboxAccess | None = Field(
        default_factory=lambda: None,
        description=(
            "Replaces the parent's level. Explicit null grants everything the Host sandbox "
            "supports."
        ),
    )
    auto_compact_threshold: Annotated[_Omittable[int], Field(gt=0)] = Field(
        default_factory=lambda: None,
        description="Replaces the parent's threshold; omitted inherits it.",
    )
    tools: _Omittable[list[ToolDefinition]] = Field(default_factory=lambda: None)
    hooks: _Omittable[list[HookDefinition]] = Field(default_factory=lambda: None)
    mcps: _Omittable[dict[str, McpSourceConfiguration]] = Field(default_factory=lambda: None)
    connectors: MistralConnectorConfiguration | None = Field(default_factory=lambda: None)
    skills: _Omittable[list[SessionSkillDefinition]] = Field(default_factory=lambda: None)
    skill_sources: _Omittable[list[SkillSourceConfiguration]] = Field(default_factory=lambda: None)
    plugin_names: _Omittable[list[str]] = Field(
        default_factory=lambda: None,
        json_schema_extra=EXPERIMENTAL,
        description=(
            "Experimental: a minor release may change or remove it. The names of the parent's "
            "plugins the child keeps; a name the parent does not have gives nothing. Omitted "
            "or null keeps all of the parent's."
        ),
    )
    subagents: "_Omittable[dict[str, SubagentHarnessState]]" = Field(default_factory=lambda: None)

    @model_validator(mode="before")
    @classmethod
    def reject_permission_policy(cls, data: object) -> object:
        """Every agent in a tree uses the root's permission policy."""
        if isinstance(data, dict) and ("permission_policy" in data or "permissionPolicy" in data):
            raise PydanticCustomError(
                "subagent_permission_policy_unsupported",
                "permission_policy can't be set on a subagent; set it on the root agent. "
                "Every subagent uses the root's policy.",
            )
        return data

    @field_validator("description", "instructions")
    @classmethod
    def reject_blank_metadata(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("value must not be blank")
        return value

    @field_validator("subagents")
    @classmethod
    def reject_blank_subagent_names(
        cls, value: "dict[str, SubagentHarnessState] | None"
    ) -> "dict[str, SubagentHarnessState] | None":
        return _reject_blank_subagent_names(value) if value is not None else None

    @model_validator(mode="before")
    @classmethod
    def reject_removed_fields(cls, data: object) -> object:
        return reject_removed_tool_selection(data, owner="SubagentHarnessState")

    @model_validator(mode="after")
    def validate_layer(self) -> Self:
        for name in self.model_fields_set & _omittable_fields(type(self)):
            if getattr(self, name) is None:
                raise ValueError(f"Subagent field {name!r} cannot be null; omit it to inherit")
        return self

    # No return annotation: Pydantic would take an annotated return type as the
    # serialization schema of the whole model, which would hide the fields.
    @model_serializer(mode="wrap")
    def serialize_layer(self, handler: SerializerFunctionWrapHandler, info: SerializationInfo):
        return _serialize_present_fields(self, handler, info)


def _serialize_present_fields(
    layer: SessionModel, handler: SerializerFunctionWrapHandler, info: SerializationInfo
) -> dict[str, JsonValue]:
    """Serialize only the fields a partial layer sets, keeping an explicit null."""

    serialized = cast(dict[str, JsonValue], handler(layer))
    result: dict[str, JsonValue] = {}
    for name in layer.model_fields_set:
        if info.include is not None and name not in info.include:
            continue
        if info.exclude is not None and name in info.exclude:
            continue
        field = type(layer).model_fields[name]
        key = (field.serialization_alias or name) if info.by_alias is not False else name
        if key in serialized:
            result[key] = serialized[key]
        elif getattr(layer, name) is None:
            result[key] = None
    return result


def _reject_blank_subagent_names(
    value: dict[str, SubagentHarnessState],
) -> dict[str, SubagentHarnessState]:
    for name in value:
        if not name.strip():
            raise ValueError("Subagent names must not be blank")
    return value


class BashTimeout(SessionModel):
    """How long the agent's bash commands may run, in seconds.

    The model's bash schema shows both values.
    """

    default_seconds: Annotated[int, Field(gt=0, le=9007199254740991)] = Field(
        description="What a call without a timeout gets."
    )
    max_seconds: Annotated[int, Field(gt=0, le=9007199254740991)] = Field(
        description="The longest timeout a call may ask for."
    )

    @model_validator(mode="after")
    def reject_a_default_above_the_maximum(self) -> Self:
        if self.default_seconds > self.max_seconds:
            raise ValueError("default_seconds must be less than or equal to max_seconds")
        return self


# Copies `HARD_INLINE_TOKEN_LIMIT` in harness/core/src/core/features/large_output/mod.rs.
LARGE_OUTPUT_MAX_TOKENS: Final = 25_000
"""The Harness Core's hard inline limit: no tool result above it reaches the model whole."""

# Copies `MAX_OUTPUT_BYTES` of the Vibe CLI's sandbox helper, in
# mistralai_vibe_local_harness/vibe/_sandbox_helper.py.
LARGE_OUTPUT_MAX_BASH_OUTPUT_BYTES: Final = 512 * 1_024
"""The most of each of a bash command's stdout and stderr an agent may keep: the Vibe CLI's
own limit."""


class LargeOutput(SessionModel):
    """How much of a large tool result the model reads, in tokens of about four characters.

    This model is experimental: a minor release can change it without a compatibility path.
    """

    model_config = ConfigDict(json_schema_extra=EXPERIMENTAL)

    max_output_tokens: Annotated[int, Field(gt=0, le=LARGE_OUTPUT_MAX_TOKENS)] = Field(
        description=(
            "A tool result larger than this is saved to a file in the sandbox, and the model "
            "reads an excerpt of it with the file's path instead."
        )
    )
    model_visible_output_tokens: Annotated[int, Field(gt=0, le=LARGE_OUTPUT_MAX_TOKENS)] = Field(
        description=(
            "The size of that excerpt: the start and end of each long text field, or of the "
            "whole result. At most `max_output_tokens`."
        )
    )
    # Null is left out of the wire, so a server that predates the field accepts a
    # configuration without it.
    max_bash_output_bytes: (
        Annotated[int, Field(gt=0, le=LARGE_OUTPUT_MAX_BASH_OUTPUT_BYTES)] | None
    ) = Field(
        default=None,
        exclude_if=lambda value: value is None,
        json_schema_extra=EXPERIMENTAL,
        description=(
            "How much of each of a bash command's stdout and stderr the sandbox keeps, in "
            "bytes: the whole stream below it, else its start and end around an omission "
            "marker. At most 524288, the Vibe CLI's limit. Null or omitted keeps the Host's, "
            "64000 by default. A result saved to a file holds what the sandbox kept."
        ),
    )

    @model_validator(mode="after")
    def reject_an_excerpt_above_the_maximum(self) -> Self:
        if self.model_visible_output_tokens > self.max_output_tokens:
            raise ValueError(
                "model_visible_output_tokens must be less than or equal to max_output_tokens"
            )
        return self


class KeyedInstructions(SessionModel):
    """Standing instructions held under a key until they are replaced or removed.

    The model reads them as an `<Instructions key="...">` note, so it sees the key: do not use
    an identifier, such as a customer ID, that the model must not read. When the Session
    compacts its history, the model keeps each live key once, with its newest text, right
    after the system prompt; a removed key leaves nothing.
    """

    key: InstructionsKey
    content: InstructionsContent


def _normalize_mcp_source_discriminators(data: object) -> object:
    if not isinstance(data, dict):
        return data
    raw_mcps = data.get("mcps")
    if not isinstance(raw_mcps, dict):
        return data
    normalized_mcps: dict[object, object] = {}
    changed = False
    for name, value in raw_mcps.items():
        if isinstance(value, dict) and "transport" not in value:
            normalized_value = dict(value)
            normalized_value["transport"] = normalized_value.get("type", "http")
            normalized_mcps[name] = normalized_value
            changed = True
            continue
        normalized_mcps[name] = value
    if not changed:
        return data
    return {**data, "mcps": normalized_mcps}


class AgentHarnessState(SessionModel):
    """Serializable configuration shared by local and remote Session Runtimes.

    It is the state of the configuration that a Session runs: a Host assembles it from
    `AgentConfig`, the public shape of agent configuration, and the Runtime takes it.
    """

    completion: dict[str, JsonValue] = Field(
        default_factory=lambda: {"type": "mistral", "model": "mistral-small-latest"}
    )
    # Null is left out of the wire, so a server that predates the field accepts a
    # configuration without a compaction model.
    compaction_completion: dict[str, JsonValue] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        json_schema_extra=EXPERIMENTAL,
        description=(
            "Experimental: a minor release may change or remove it. The model that writes "
            "compaction summaries, with the same shape as `completion`. Null or omitted "
            "compacts with `completion`. A summary request is sized to this model's context "
            "window and an image reaches it only when its `input_modalities` include images. "
            "Its `max_tokens` caps the output of every compaction request, manual or "
            "automatic, and is sent as written. When this model's context window is known, a "
            "summary request leaves room for it in that window. A config write may change the "
            "keys a write may change in `completion`, and add a compaction model that differs "
            "from `completion` only in those keys; it cannot remove it."
        ),
    )
    name: str = "sdk_agent"
    max_iterations: Annotated[int | None, Field(gt=0)] = None
    max_identical_tool_failures: Annotated[int | None, Field(gt=0)] = Field(
        default=None,
        json_schema_extra=EXPERIMENTAL,
        description=(
            "Experimental: a minor release may change or remove it. "
            "Tool calls in a row, counting identical parallel calls one by one, that may fail "
            "the same call the same way before the Turn stops with `repeated_tool_failure`. "
            "Null sets no limit."
        ),
    )
    first_output_timeout_seconds: OptionalPositiveFiniteSeconds = None
    # Null and omitted both take the Runtime's default, so null is left out of the wire
    # and a server that predates the field accepts a default start.
    stream_idle_timeout_seconds: OptionalPositiveFiniteSeconds = Field(
        default=None,
        exclude_if=lambda value: value is None,
        json_schema_extra=EXPERIMENTAL,
        description=(
            "Experimental: a minor release may change or remove it. "
            "Seconds a model stream may stay silent after its first output before the "
            "call is stopped as stalled. Null or omitted uses the Runtime's default. A "
            "limit above the Runtime's maximum fails Session start."
        ),
    )
    program_timeout_seconds: Annotated[
        OptionalPositiveFiniteSeconds, Field(le=MAX_PROGRAM_TIMEOUT_SECONDS)
    ] = Field(
        default=None,
        exclude_if=lambda value: value is None,
        json_schema_extra=EXPERIMENTAL,
        description=(
            "Experimental: a minor release may change or remove it. "
            "Seconds each `run_typescript` program may run, the calls it makes included. "
            "Null or omitted uses the Host's budget."
        ),
    )
    bash_timeout: BashTimeout | None = Field(
        default=None,
        json_schema_extra=EXPERIMENTAL,
        description=(
            "Experimental: a minor release may change or remove it. "
            "The agent's bash timeouts. Null uses the Host's; a maximum the Host or its "
            "sandbox cannot run fails Session start."
        ),
    )
    # Null is left out of the wire, so a server that predates the field accepts a
    # configuration without it.
    large_output: LargeOutput | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        json_schema_extra=EXPERIMENTAL,
        description=(
            "Experimental: a minor release may change or remove it. How much of a large tool "
            "result the model reads, when the Host saves large results to files. Null or "
            "omitted uses the Host's limits. `config/write` cannot change them, and subagents "
            "inherit them."
        ),
    )
    builtins: BuiltinsHarnessState = Field(default_factory=BuiltinsHarnessState)
    sandbox_access: SandboxAccess | None = Field(
        default=None,
        description=(
            "`none` exposes no sandbox tool, `files` exposes the file tools, and `full` adds "
            "`bash`. Omitted grants everything the Host sandbox supports; without a sandbox "
            "the model has neither. A level the Host cannot honor fails Session start."
        ),
    )
    sandbox: SandboxHarnessState | None = None
    instructions: str = ""
    auto_compact_threshold: Annotated[int | None, Field(gt=0)] = Field(
        default=None,
        description=(
            "Context tokens that start an automatic compaction. Compaction is always on; "
            "null uses the model's default, and a value outside the model's range fails "
            "Session start."
        ),
    )
    workdir: AbsolutePath | None = None
    tools: list[ToolDefinition] = Field(default_factory=list)
    skills: list[SessionSkillDefinition] = Field(default_factory=list)
    skill_catalog_fingerprint: Annotated[str | None, Field(pattern=r"^[0-9a-f]{64}$")] = None
    skill_sources: list[SkillSourceConfiguration] = Field(default_factory=list)
    mcps: dict[str, McpSourceConfiguration] = Field(default_factory=dict)
    # Left out when empty, so a server that predates plugins accepts a configuration without.
    plugins: list[PluginDefinition] = Field(
        default_factory=list,
        exclude_if=lambda value: not value,
        json_schema_extra=EXPERIMENTAL,
        description=(
            "Experimental: a minor release may change or remove it. The plugins the Session "
            "has on, each pinned to one version. Their skills and tools reach the model as "
            "one plugin each; the Runtime mounts a plugin in the sandbox at its first use."
        ),
    )
    plugin_sources: list[PluginSourceDefinition] = Field(
        default_factory=list,
        exclude_if=lambda value: not value,
        json_schema_extra=EXPERIMENTAL,
        description=(
            "Experimental: a minor release may change or remove it. Plugins the Host lists "
            "when the Session starts, such as the AI Registry's, as the Session's user. A "
            "plugin of `plugins` wins over a listed one with the same name. A listing that "
            "fails leaves a notice and a Session without those plugins."
        ),
    )
    plugin_listing_key: str = Field(
        default="",
        exclude_if=lambda value: value == "",
        json_schema_extra=EXPERIMENTAL,
        description=(
            "Experimental: a minor release may change or remove it. The listing of "
            "`plugin_sources` stays pinned while this key and the sources stay the same; a "
            "`config/write` with another key lists them again, at their current versions."
        ),
    )
    plugin_names: list[str] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        json_schema_extra=EXPERIMENTAL,
        description=(
            "Experimental: a minor release may change or remove it. Keeps only the plugins "
            "with these names, of `plugins` and of the listing of `plugin_sources`. Null keeps "
            "them all. A subagent sets it to use only some of its parent's plugins."
        ),
    )
    connectors: MistralConnectorConfiguration | None = None
    guardrails: list[HookDefinition] = Field(
        default_factory=list,
        exclude_if=lambda value: not value,
    )
    hooks: list[HookDefinition] = Field(default_factory=list)
    subagent_policy: SubagentPolicy | None = None
    subagents: dict[str, SubagentHarnessState] = Field(default_factory=dict)
    permission_policy: PermissionPolicy | None = None

    def effective_subagent_policy(self) -> SubagentPolicy | None:
        """Return the declared tree policy, or the default when subagents are enabled."""
        if not self.builtins.subagents:
            return None
        if self.subagent_policy is not None or not self.subagents:
            return self.subagent_policy
        return SubagentPolicy()

    @field_validator("subagents")
    @classmethod
    def reject_blank_subagent_names(
        cls, value: dict[str, SubagentHarnessState]
    ) -> dict[str, SubagentHarnessState]:
        return _reject_blank_subagent_names(value)

    @model_validator(mode="before")
    @classmethod
    def reject_removed_fields(cls, data: object) -> object:
        return reject_removed_tool_selection(data, owner="AgentHarnessState")

    @model_validator(mode="after")
    def validate_builtins(self) -> Self:
        builtins = self.builtins
        if not builtins.skills and (self.skills or self.skill_sources):
            raise ValueError("skills and skill_sources require builtins.skills")
        if not builtins.subagents and (self.subagents or self.subagent_policy is not None):
            raise ValueError("subagents and subagent_policy require builtins.subagents")
        if builtins.programmatic_enabled:
            return self
        programmatic_only = [
            *(f"tool {tool.name!r}" for tool in self.tools if tool.model_access == "programmatic"),
            *(
                f"MCP source {name!r}"
                for name, source in self.mcps.items()
                if source.model_access == "programmatic"
            ),
            *(
                f"MCP tool {tool!r} of {name!r}"
                for name, source in self.mcps.items()
                for tool, access in source.tool_model_access.items()
                if access == "programmatic"
            ),
        ]
        if programmatic_only:
            raise ValueError(
                "programmatic-only "
                + ", ".join(programmatic_only)
                + " requires builtins.programmatic_tool_calling; set its model_access, or "
                "the tool's tool_model_access entry, to 'direct' or 'both'"
            )
        if self.connectors is not None:
            raise ValueError("connectors require builtins.programmatic_tool_calling")
        return self

    @model_validator(mode="before")
    @classmethod
    def normalize_mcp_source_discriminators(cls, data: object) -> object:
        return _normalize_mcp_source_discriminators(data)

    @model_validator(mode="after")
    def validate_skills(self) -> Self:
        if self.builtins.skills and any(tool.name == "skill" for tool in self.tools):
            raise ValueError(
                "The 'skill' tool is built in; set builtins.skills to false to declare one"
            )
        skill_names = [skill.name for skill in self.skills]
        if len(skill_names) != len(set(skill_names)):
            raise ValueError("Agent configuration contains duplicate skill names")
        materialized_skills = [
            skill for skill in self.skills if isinstance(skill, MaterializedSkillDefinition)
        ]
        if materialized_skills and len(materialized_skills) != len(self.skills):
            raise ValueError("Agent configuration cannot mix inline and materialized skills")
        if materialized_skills and self.skill_catalog_fingerprint is None:
            raise ValueError("Agent configuration with skills requires a skill catalog fingerprint")
        if (
            self.skill_catalog_fingerprint is not None
            and self.skill_catalog_fingerprint
            != calculate_skill_catalog_fingerprint(materialized_skills)
        ):
            raise ValueError("Agent configuration skill catalog fingerprint does not match skills")
        source_keys = [
            (
                source.type,
                (
                    str(source.id)
                    if isinstance(source, RegistrySkillSourceConfiguration)
                    else source.model_dump_json()
                ),
            )
            for source in self.skill_sources
        ]
        if len(source_keys) != len(set(source_keys)):
            raise ValueError("Agent configuration contains duplicate skill sources")
        return self


class PartialAgentHarnessState(SessionModel):
    """Changes to an existing `AgentHarnessState`; each field matches its `AgentHarnessState`
    field.

    An omitted field keeps the existing value. Null sets a field that accepts null to null,
    which unsets it; the other fields do not accept null, as in `AgentHarnessState`. Other fields
    replace the existing value, except `completion` and `compaction_completion`, whose keys
    replace the existing keys of the same name and leave the other keys as they are. The
    changed configuration is validated as a whole, so the checks across fields apply to the
    result. A host refuses a change to a field it cannot change on a running Session, as
    `config/write` does.

    This model is experimental: a minor release can change it without a compatibility path.
    """

    model_config = ConfigDict(json_schema_extra=EXPERIMENTAL)

    completion: dict[str, JsonValue] | SkipJsonSchema[None] = Field(default_factory=lambda: None)
    compaction_completion: dict[str, JsonValue] | None = Field(
        default=None,
        json_schema_extra=EXPERIMENTAL,
        description=(
            "Experimental: a minor release may change or remove it. Keys to change in the "
            "model that writes compaction summaries, with the same shape as `completion`: each "
            "key given replaces the existing key of the same name and the other keys stay. A "
            "compaction model added to a configuration without one starts from the changed "
            "`completion`. Omitted keeps the existing compaction model. A host accepts a change "
            "only to the keys a config write may change, and refuses null when the source has "
            "a compaction model, since null would remove it."
        ),
    )
    name: str | SkipJsonSchema[None] = Field(default_factory=lambda: None)
    max_iterations: Annotated[int | None, Field(gt=0)] = None
    max_identical_tool_failures: Annotated[int | None, Field(gt=0)] = None
    first_output_timeout_seconds: OptionalPositiveFiniteSeconds = None
    stream_idle_timeout_seconds: OptionalPositiveFiniteSeconds = None
    program_timeout_seconds: Annotated[
        OptionalPositiveFiniteSeconds, Field(le=MAX_PROGRAM_TIMEOUT_SECONDS)
    ] = None
    bash_timeout: BashTimeout | None = None
    large_output: LargeOutput | None = None
    builtins: BuiltinsHarnessState | SkipJsonSchema[None] = Field(default_factory=lambda: None)
    sandbox_access: SandboxAccess | None = None
    sandbox: SandboxHarnessState | None = None
    instructions: str | SkipJsonSchema[None] = Field(default_factory=lambda: None)
    auto_compact_threshold: Annotated[int | None, Field(gt=0)] = Field(
        default=None,
        description=(
            "Context tokens that start an automatic compaction. Null uses the model's default "
            "and omitted keeps the existing value; a value outside the model's range is "
            "refused with `invalid_config`."
        ),
    )
    workdir: AbsolutePath | None = None
    tools: list[ToolDefinition] | SkipJsonSchema[None] = Field(default_factory=lambda: None)
    skills: list[SessionSkillDefinition] | SkipJsonSchema[None] = Field(
        default_factory=lambda: None
    )
    skill_catalog_fingerprint: Annotated[str | None, Field(pattern=r"^[0-9a-f]{64}$")] = None
    skill_sources: list[SkillSourceConfiguration] | SkipJsonSchema[None] = Field(
        default_factory=lambda: None
    )
    mcps: dict[str, McpSourceConfiguration] | SkipJsonSchema[None] = Field(
        default_factory=lambda: None
    )
    plugins: list[PluginDefinition] | SkipJsonSchema[None] = Field(
        default_factory=lambda: None, json_schema_extra=EXPERIMENTAL
    )
    plugin_sources: list[PluginSourceDefinition] | SkipJsonSchema[None] = Field(
        default_factory=lambda: None, json_schema_extra=EXPERIMENTAL
    )
    plugin_listing_key: str | SkipJsonSchema[None] = Field(
        default_factory=lambda: None, json_schema_extra=EXPERIMENTAL
    )
    plugin_names: list[str] | None = Field(default=None, json_schema_extra=EXPERIMENTAL)
    connectors: MistralConnectorConfiguration | None = None
    guardrails: list[HookDefinition] | SkipJsonSchema[None] = Field(default_factory=lambda: None)
    hooks: list[HookDefinition] | SkipJsonSchema[None] = Field(default_factory=lambda: None)
    subagent_policy: SubagentPolicy | None = None
    subagents: dict[str, SubagentHarnessState] | SkipJsonSchema[None] = Field(
        default_factory=lambda: None
    )
    permission_policy: PermissionPolicy | None = None

    @field_validator(
        "completion",
        "name",
        "builtins",
        "instructions",
        "tools",
        "skills",
        "skill_sources",
        "mcps",
        "plugins",
        "plugin_sources",
        "plugin_listing_key",
        "guardrails",
        "hooks",
        "subagents",
        mode="before",
    )
    @classmethod
    def reject_null_where_agent_config_does(cls, value: object) -> object:
        # These fields allow None only so that an omitted one reads as None; the schema
        # skips it, and an explicit null fails here, on the field, as in `AgentHarnessState`. A
        # field that accepts null reads None both when omitted and when set to null:
        # `model_fields_set` tells them apart.
        if value is None:
            raise ValueError("cannot be null; omit it to keep the existing value")
        return value

    @field_validator("subagents")
    @classmethod
    def reject_blank_subagent_names(
        cls, value: dict[str, SubagentHarnessState] | None
    ) -> dict[str, SubagentHarnessState] | None:
        return _reject_blank_subagent_names(value) if value is not None else None

    @model_validator(mode="before")
    @classmethod
    def reject_removed_fields(cls, data: object) -> object:
        return reject_removed_tool_selection(data, owner="PartialAgentHarnessState")

    @model_validator(mode="before")
    @classmethod
    def normalize_mcp_source_discriminators(cls, data: object) -> object:
        return _normalize_mcp_source_discriminators(data)

    # No return annotation: Pydantic would take an annotated return type as the
    # serialization schema of the whole model, which would hide the fields.
    @model_serializer(mode="wrap")
    def serialize_partial(self, handler: SerializerFunctionWrapHandler, info: SerializationInfo):
        return _serialize_present_fields(self, handler, info)
