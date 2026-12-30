from __future__ import annotations

from typing import Annotated, Any, Literal, Self, assert_never

from pydantic import (
    AfterValidator,
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    TypeAdapter,
    field_validator,
    model_serializer,
    model_validator,
)
from pydantic.json_schema import SkipJsonSchema

type JsonObject = dict[str, JsonValue]
type JsonSchema = bool | JsonObject
type RustHookPoint = Literal[
    "pre_agent_turn",
    "pre_llm_call",
    "post_llm_call",
    "post_agent_turn",
    "pre_tool_call",
    "post_tool_call",
]

# Every built-in Core can name in a Step Protocol Action.
RustRuntimeBuiltinToolName = Literal[
    "self.wait",
    "self.sleep",
    "file_system.read_file",
    "file_system.write_file",
    "file_system.edit",
    "file_system.bash",
    "skill.read",
    "process.start",
    "process.output",
    "process.write",
    "process.list",
    "process.stop",
    "agents.list_configs",
    "agents.list",
    "agents.spawn",
    "subagent.list",
    "subagent.spawn",
    "subagent.send_message",
    "subagent.interrupt",
    "subagent.wait",
    "agents.send_message",
    "agents.interrupt",
    "subagent.stop",
    "file_system.search_replace",
]

RUNTIME_BUILTIN_TOOL_NAMES: tuple[RustRuntimeBuiltinToolName, ...] = (
    "self.wait",
    "self.sleep",
    "file_system.read_file",
    "file_system.write_file",
    "file_system.edit",
    "file_system.bash",
    "skill.read",
    "process.start",
    "process.output",
    "process.write",
    "process.list",
    "process.stop",
    "agents.list_configs",
    "agents.list",
    "agents.spawn",
    "subagent.list",
    "subagent.spawn",
    "subagent.send_message",
    "subagent.interrupt",
    "subagent.wait",
    "agents.send_message",
    "agents.interrupt",
    "subagent.stop",
    "file_system.search_replace",
)


# Deprecated: retired names, accepted only so restored Actions can be failed
# with a migration hint. Use the `agents.*` names; `subagent.wait` is replaced
# by standalone `wait`, `subagent.stop` has no replacement, and
# `file_system.search_replace` is replaced by `file_system.edit`.
DEPRECATED_RUNTIME_BUILTIN_TOOL_NAMES: frozenset[RustRuntimeBuiltinToolName] = (
    frozenset({
        "subagent.list",
        "subagent.spawn",
        "subagent.send_message",
        "subagent.interrupt",
        "subagent.wait",
        "subagent.stop",
        "file_system.search_replace",
    })
)


class RustProtocolModel(BaseModel):
    model_config = ConfigDict(extra="forbid", serialize_by_alias=True)


class RustProvidedToolDefinition(RustProtocolModel):
    name: str
    description: str = ""
    input_schema: JsonSchema = Field(default_factory=dict)
    output_schema: JsonSchema | None = None
    exposure: Literal["programmatic", "direct", "direct_and_programmatic"]


class RustConnectorToolGroupMetadata(RustProtocolModel):
    type: Literal["connector"] = "connector"
    connector_id: str = Field(min_length=1)


class RustToolGroupDefinition(RustProtocolModel):
    name: str
    description: str = ""
    metadata: RustConnectorToolGroupMetadata | None = None
    icon_url: str | None = None
    tools: list[RustProvidedToolDefinition] = Field(default_factory=list)
    # The group's skills: Core lists them with the group's connector entry in
    # `search_tool_functions` results instead of the skill catalog.
    skills: list[RustSkillDefinition] = Field(
        default_factory=list, exclude_if=lambda value: not value
    )

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        if not _is_programmatic_identifier(value):
            raise ValueError("tool group name must be a valid TypeScript identifier")
        return value

    @model_validator(mode="after")
    def validate_tools(self) -> Self:
        names: set[str] = set()
        for tool in self.tools:
            if not _is_programmatic_identifier(tool.name):
                raise ValueError(
                    f"tool function {tool.name!r} must be a valid TypeScript identifier"
                )
            if tool.name in names:
                raise ValueError(f"duplicate tool function {self.name}.{tool.name}")
            names.add(tool.name)
        return self


class RustSkillDefinition(RustProtocolModel):
    name: str
    description: str = Field(min_length=1)
    path: str = Field(pattern=r"(?:^|[\\/])SKILL\.md$")

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        if not _is_skill_name(value):
            raise ValueError(
                "skill name must be an Agent Skill name or a Runtime-qualified namespace:name alias"
            )
        return value

    @field_validator("description", "path")
    @classmethod
    def reject_whitespace_only(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("value must not be blank")
        return value


class RustKnowledgeFolderDefinition(RustProtocolModel):
    name: str
    description: str
    path: str
    access: Literal["read_only", "read_write"]


class RustAgentTypeDefinition(RustProtocolModel):
    name: str
    description: str
    path: str = Field(default="", exclude_if=lambda value: not value)


class RustHarnessHookToolKey(RustProtocolModel):
    target: Literal["self", "filesystem", "process", "provided", "skill", "subagent"]
    qualified_name: str = Field(min_length=1)


class RustAlwaysHookSelector(RustProtocolModel):
    type: Literal["always"] = "always"


class RustToolKeysHookSelector(RustProtocolModel):
    type: Literal["tool_keys"] = "tool_keys"
    tool_keys: list[RustHarnessHookToolKey] = Field(min_length=1)


type RustHarnessHookSelector = Annotated[
    RustAlwaysHookSelector | RustToolKeysHookSelector, Field(discriminator="type")
]


class RustHarnessHookBinding(RustProtocolModel):
    id: str = Field(min_length=1)
    point: RustHookPoint
    order: int = Field(ge=0)
    selector: RustHarnessHookSelector


class RustHarnessCapabilitySet(RustProtocolModel):
    tool_groups: list[RustToolGroupDefinition] = Field(default_factory=list)
    skills: list[RustSkillDefinition] = Field(default_factory=list)
    knowledge_folders: list[RustKnowledgeFolderDefinition] = Field(default_factory=list)
    agent_types: list[RustAgentTypeDefinition] = Field(default_factory=list)
    hook_bindings: list[RustHarnessHookBinding] = Field(default_factory=list)


class RustPluginContextDefinition(RustProtocolModel):
    name: str
    description: str
    path: str
    capabilities: RustHarnessCapabilitySet = Field(
        default_factory=RustHarnessCapabilitySet
    )


class RustDisabledRuntimeToolFeature(RustProtocolModel):
    mode: Literal["disabled"] = "disabled"


class RustEnabledRuntimeToolFeature(RustProtocolModel):
    mode: Literal["enabled"] = "enabled"


type RustAgentOperation = Literal[
    "list_configs", "list", "spawn", "send_message", "interrupt"
]

# Core's `default_operations`, never written: a change to both reaches saved Sessions.
DEFAULT_AGENT_OPERATIONS: tuple[RustAgentOperation, ...] = (
    "list_configs",
    "list",
    "spawn",
    "send_message",
    "interrupt",
)


class RustEnabledAgentTools(RustEnabledRuntimeToolFeature):
    conversation_forking: bool = False
    # Omitted while default, so a build without `list_configs` reads its own four.
    operations: list[RustAgentOperation] = Field(
        default_factory=lambda: list(DEFAULT_AGENT_OPERATIONS),
        exclude_if=lambda value: sorted(value) == sorted(DEFAULT_AGENT_OPERATIONS),
    )
    idle_message_starts: Literal["direct_children", "none"] = Field(
        default="direct_children", exclude_if=lambda value: value == "direct_children"
    )
    children_wake_idle_parent: bool = Field(
        default=False, exclude_if=lambda value: not value
    )
    concurrent_child_turn_limit: Annotated[int, Field(gt=0)] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    max_depth: Annotated[int, Field(gt=0)] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    current_depth: Annotated[int, Field(ge=0)] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


RustAgentToolFeature = Annotated[
    RustDisabledRuntimeToolFeature | RustEnabledAgentTools, Field(discriminator="mode")
]


RustRuntimeToolFeature = Annotated[
    RustDisabledRuntimeToolFeature | RustEnabledRuntimeToolFeature,
    Field(discriminator="mode"),
]


class RustEnabledBackgroundProcesses(RustEnabledRuntimeToolFeature):
    # The Runtime's policy: a process's end starts a Turn in this idle agent, so Core
    # tells the model it may end its Turn while processes run.
    ends_wake_idle_agent: bool = Field(
        default=False, exclude_if=lambda value: not value
    )


# Not discriminated: an embedder still builds the plain enabled feature, which reads
# as ``ends_wake_idle_agent`` off. It comes first, so a configuration that leaves the
# field out reads back as the plain feature.
RustBackgroundProcessFeature = (
    RustDisabledRuntimeToolFeature
    | RustEnabledRuntimeToolFeature
    | RustEnabledBackgroundProcesses
)


type RustReadFileDocuments = Literal["unsupported", "extracted_text"]
type RustReadFileImages = Literal["unsupported", "extracted_text", "native"]


class RustReadFileSupport(RustProtocolModel):
    documents: RustReadFileDocuments = Field(
        default="unsupported", exclude_if=lambda value: value == "unsupported"
    )
    images: RustReadFileImages = Field(
        default="unsupported", exclude_if=lambda value: value == "unsupported"
    )


class RustEnabledFileSystem(RustEnabledRuntimeToolFeature):
    read_file: RustReadFileSupport = Field(
        default_factory=RustReadFileSupport,
        exclude_if=lambda value: value == RustReadFileSupport(),
    )


RustFileSystemFeature = Annotated[
    RustDisabledRuntimeToolFeature | RustEnabledFileSystem, Field(discriminator="mode")
]


class RustWhenConfiguredSkills(RustProtocolModel):
    mode: Literal["when_configured"] = "when_configured"


RustSkillsFeature = Annotated[
    RustDisabledRuntimeToolFeature
    | RustWhenConfiguredSkills
    | RustEnabledRuntimeToolFeature,
    Field(discriminator="mode"),
]


class RustEnabledModelWait(RustEnabledRuntimeToolFeature):
    external_input: bool = Field(default=False, exclude_if=lambda value: not value)


RustModelWaitFeature = Annotated[
    RustDisabledRuntimeToolFeature | RustEnabledModelWait, Field(discriminator="mode")
]


class RustDisabledLargeOutputPolicy(RustProtocolModel):
    mode: Literal["disabled"] = "disabled"


class RustFilesystemLargeOutputPolicy(RustProtocolModel):
    mode: Literal["filesystem"] = "filesystem"
    max_output_tokens: Annotated[int, Field(gt=0)] | SkipJsonSchema[None] = Field(
        default_factory=lambda: None, exclude_if=lambda value: value is None
    )
    model_visible_output_tokens: Annotated[int, Field(gt=0)] | SkipJsonSchema[None] = (
        Field(default_factory=lambda: None, exclude_if=lambda value: value is None)
    )

    @field_validator("max_output_tokens", "model_visible_output_tokens", mode="before")
    @classmethod
    def reject_explicit_null_limits(cls, value: object) -> object:
        if value is None:
            raise ValueError("large-output limits must be omitted or positive integers")
        return value

    @model_validator(mode="after")
    def validate_limits(self) -> Self:
        if (
            self.max_output_tokens is not None
            and self.model_visible_output_tokens is not None
            and self.model_visible_output_tokens > self.max_output_tokens
        ):
            raise ValueError(
                "model_visible_output_tokens must be less than or equal to max_output_tokens"
            )
        return self


RustLargeOutputPolicy = Annotated[
    RustDisabledLargeOutputPolicy | RustFilesystemLargeOutputPolicy,
    Field(discriminator="mode"),
]


class RustBashTimeoutSettings(RustProtocolModel):
    """Seconds a bash command may run, as the Host's Runtime runs it: by
    default, and at most. Core states both to the model and gives a call
    without a timeout the default; it has no values of its own. Core takes both
    as JSON safe integers, at most 2**53 - 1, so a larger value is refused before
    a session starts.
    """

    default_seconds: Annotated[int, Field(gt=0, le=9007199254740991)]
    max_seconds: Annotated[int, Field(gt=0, le=9007199254740991)]

    @model_validator(mode="after")
    def validate_timeouts(self) -> Self:
        if self.default_seconds > self.max_seconds:
            raise ValueError(
                "default_seconds must be less than or equal to max_seconds"
            )
        return self


class RustUnixCommandEnvironment(RustProtocolModel):
    mode: Literal["unix"] = "unix"


class RustGitBashCommandEnvironment(RustProtocolModel):
    mode: Literal["git_bash"] = "git_bash"


class RustPowerShellCommandEnvironment(RustProtocolModel):
    mode: Literal["powershell"] = "powershell"


RustInMemoryBashUnavailableCapability = Literal[
    "network", "archives", "timing", "binary_documents"
]


class RustInMemoryBashCommandEnvironment(RustProtocolModel):
    mode: Literal["in_memory_bash"] = "in_memory_bash"
    unavailable_capabilities: list[RustInMemoryBashUnavailableCapability] = Field(
        default_factory=list,
        exclude_if=lambda value: not value,
        json_schema_extra={"uniqueItems": True},
    )

    @field_validator("unavailable_capabilities")
    @classmethod
    def reject_duplicate_capabilities(
        cls, value: list[RustInMemoryBashUnavailableCapability]
    ) -> list[RustInMemoryBashUnavailableCapability]:
        _reject_duplicates("unavailable capability", list(value))
        return value


class RustDisabledCommandEnvironment(RustProtocolModel):
    mode: Literal["disabled"] = "disabled"


RustCommandEnvironment = Annotated[
    RustDisabledCommandEnvironment
    | RustUnixCommandEnvironment
    | RustGitBashCommandEnvironment
    | RustPowerShellCommandEnvironment
    | RustInMemoryBashCommandEnvironment,
    Field(discriminator="mode"),
]


class RustDisabledCompactionPolicy(RustProtocolModel):
    mode: Literal["disabled"] = "disabled"


class RustAutomaticCompactionPolicy(RustProtocolModel):
    """Compacts when model input reaches `RustModelFacts.compaction_threshold`."""

    mode: Literal["automatic"] = "automatic"


RustCompactionPolicy = Annotated[
    RustDisabledCompactionPolicy | RustAutomaticCompactionPolicy,
    Field(discriminator="mode"),
]


class RustDisabledOutputLimitRecovery(RustProtocolModel):
    mode: Literal["disabled"] = "disabled"


class RustRetryOutputLimitRecovery(RustProtocolModel):
    mode: Literal["retry"] = "retry"
    max_retries: int = Field(gt=0)


RustOutputLimitRecovery = Annotated[
    RustDisabledOutputLimitRecovery | RustRetryOutputLimitRecovery,
    Field(discriminator="mode"),
]


class RustTurnSettings(RustProtocolModel):
    max_iterations: Annotated[int, Field(gt=0)] | None = None
    # Omitted while unset, as Core omits it, so configs and digests recorded
    # before the setting existed still match.
    max_identical_tool_failures: Annotated[int, Field(gt=0)] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # Omitted while disabled, as Core omits it, so configs and digests recorded
    # before the setting existed still match.
    output_limit_recovery: RustOutputLimitRecovery = Field(
        default_factory=RustDisabledOutputLimitRecovery,
        exclude_if=lambda value: value.mode == "disabled",
    )


class RustNotificationSettings(RustProtocolModel):
    pending_count: int = Field(default=1000, gt=0)
    pending_bytes: int = Field(default=1024 * 1024, gt=0)
    recent_ids: int = Field(default=1000, gt=0)


class RustFixedImageCostRule(RustProtocolModel):
    """Every delivered native image counts as the same number of tokens."""

    kind: Literal["fixed"] = "fixed"
    tokens: int = Field(gt=0)


RustImageCostRule = Annotated[RustFixedImageCostRule, Field(discriminator="kind")]


type RustInputModality = Literal["text", "image"]


class RustModelFacts(RustProtocolModel):
    """What the Runtime knows about the model; Core has no defaults for it."""

    context_window: int = Field(gt=0)
    compaction_threshold: int = Field(gt=0)
    compaction_threshold_max: int = Field(gt=0)
    # The kinds of input the model reads: text always, at most once each.
    input_modalities: list[RustInputModality]
    image_cost: RustImageCostRule
    # The most images one request holds; Core sends the newest and a note for each older one.
    # Omitted means no limit.
    max_images: Annotated[int | None, Field(gt=0)] = Field(
        default=None, exclude_if=lambda value: value is None
    )

    def accepts_images(self) -> bool:
        """Whether the model reads images."""
        return "image" in self.input_modalities

    @model_validator(mode="after")
    def _validate_threshold(self) -> Self:
        if not (
            self.compaction_threshold
            <= self.compaction_threshold_max
            < self.context_window
        ):
            raise ValueError(
                "compaction_threshold <= compaction_threshold_max < context_window "
                "must hold"
            )
        if "text" not in self.input_modalities:
            raise ValueError("input_modalities must include text")
        if len(set(self.input_modalities)) != len(self.input_modalities):
            raise ValueError("input_modalities must not repeat a modality")
        return self


class RustCompactionModelWindow(RustProtocolModel):
    """The window of a separate compaction model: what a summary request may hold."""

    context_window: int = Field(gt=0)
    summary_budget: int = Field(gt=0)

    @model_validator(mode="after")
    def _validate_budget(self) -> Self:
        if self.summary_budget >= self.context_window:
            raise ValueError("0 < summary_budget < context_window must hold")
        return self


class RustInstructionsSettings(RustProtocolModel):
    max_tokens: int = Field(gt=0)
    max_threshold_percent: int = Field(ge=1, le=100)


class RustCatalogPlacement(RustProtocolModel):
    """Where requests carry the Session's catalogs."""

    mode: Literal["system_prompt", "instructions"]


class RustContextSettings(RustProtocolModel):
    compaction: RustCompactionPolicy
    notifications: RustNotificationSettings = Field(
        default_factory=RustNotificationSettings
    )
    model_facts: RustModelFacts
    # The input kinds of a separate compaction model, checked like
    # `model_facts.input_modalities`; omitted when compaction uses the agent
    # model.
    compaction_model_input_modalities: list[RustInputModality] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # The window of a separate compaction model, which sizes summary requests;
    # omitted when compaction uses the agent model.
    compaction_model_window: RustCompactionModelWindow | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # The image limit of a separate compaction model; omitted means
    # `model_facts.max_images`.
    compaction_model_max_images: Annotated[int | None, Field(gt=0)] = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # The bound on the live instructions; omitted means Core's defaults.
    instructions: RustInstructionsSettings | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # Omitted means the system prompt, Core's default.
    catalogs: RustCatalogPlacement | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def _validate_compaction_model_input_modalities(self) -> Self:
        modalities = self.compaction_model_input_modalities
        if modalities is None:
            return self
        if "text" not in modalities:
            raise ValueError("compaction_model_input_modalities must include text")
        if len(set(modalities)) != len(modalities):
            raise ValueError(
                "compaction_model_input_modalities must not repeat a modality"
            )
        return self


class RustProgrammaticToolSettings(RustProtocolModel):
    mode: Literal["enabled", "disabled"] = Field(
        default="enabled", exclude_if=lambda value: value == "enabled"
    )
    sleep: Literal["enabled", "disabled"] = Field(
        default="enabled", exclude_if=lambda value: value == "enabled"
    )
    max_effects: int = Field(gt=0)
    max_operations: int = Field(gt=0)
    max_elapsed_ms: int = Field(gt=0)
    max_sleep_ms: int = Field(gt=0)
    max_round_ms: int | None = Field(
        default=None, gt=0, le=2000, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def validate_limits(self) -> Self:
        if self.max_operations < self.max_effects:
            raise ValueError(
                "max_operations must be greater than or equal to max_effects"
            )
        return self


class RustBashSettings(RustProtocolModel):
    """How the bash tool is offered beyond its command environment."""

    descriptions: RustRuntimeToolFeature = Field(
        default_factory=RustDisabledRuntimeToolFeature
    )
    """``enabled`` offers the model an optional ``description`` on the bash
    and ``process.start`` inputs, a short line a Host may show the user in place
    of the command."""


class RustToolSettings(RustProtocolModel):
    model_wait: RustModelWaitFeature = Field(
        default_factory=RustDisabledRuntimeToolFeature
    )
    max_wait_ms: int = Field(default=3_600_000, gt=0)
    programmatic: RustProgrammaticToolSettings
    subagents: RustAgentToolFeature
    background_processes: RustBackgroundProcessFeature
    file_system: RustFileSystemFeature = Field(
        default_factory=RustEnabledFileSystem,
        exclude_if=lambda value: value == RustEnabledFileSystem(),
    )
    command_environment: RustCommandEnvironment
    skills: RustSkillsFeature = Field(
        default_factory=RustWhenConfiguredSkills,
        exclude_if=lambda value: value.mode == "when_configured",
    )
    large_output: RustLargeOutputPolicy
    bash_timeout: RustBashTimeoutSettings | None = None
    bash: RustBashSettings = Field(
        default_factory=RustBashSettings,
        exclude_if=lambda value: value == RustBashSettings(),
    )


class RustCustomGuidance(RustProtocolModel):
    """Guidance text used as written. Empty text omits that paragraph."""

    intro: str
    autonomy: str


type RustGuidanceSettings = Literal["none", "stock"] | RustCustomGuidance


class RustCompactionPrompts(RustProtocolModel):
    in_context: str


class RustPromptSettings(RustProtocolModel):
    compaction: RustCompactionPrompts | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    guidance: RustGuidanceSettings = "none"


class RustHarnessSettings(RustProtocolModel):
    turn: RustTurnSettings
    context: RustContextSettings
    tools: RustToolSettings
    prompts: RustPromptSettings = Field(default_factory=RustPromptSettings)

    def lists_agent_configs(self) -> bool:
        agents = self.tools.subagents
        return (
            isinstance(agents, RustEnabledAgentTools)
            and "list_configs" in agents.operations
        )


def _reject_core_instructions_key(key: str) -> str:
    """Return `key` unchanged. Raise `ValueError` when it starts with `core.` or `core:`, in any
    letter case.

    The Session API's `reject_core_instructions_key` holds the same rule; it is not imported here
    so that a process the Session API does not serve never loads its modules.
    """
    if key.lower().startswith(("core.", "core:")):
        raise ValueError(
            "instructions keys starting with 'core.' or 'core:', in any letter case, "
            "are reserved for the harness"
        )
    return key


# Letters, digits, `.`, `_`, `:` and `-`: a note shows a key in a tag attribute
# without escaping. Keys reserved for the harness are refused.
RustInstructionsKey = Annotated[
    str,
    Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$"),
    AfterValidator(_reject_core_instructions_key),
]
RustInstructionsContent = Annotated[str, Field(pattern=r"\S")]


class RustHarnessConfig(RustProtocolModel):
    task_id: str
    system_instructions: str = ""
    settings: RustHarnessSettings
    capabilities: RustHarnessCapabilitySet = Field(
        default_factory=RustHarnessCapabilitySet
    )
    plugins: list[RustPluginContextDefinition] = Field(default_factory=list)

    @field_validator("task_id")
    @classmethod
    def validate_task_id(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("task_id must not be blank")
        return value

    @model_validator(mode="after")
    def validate_capabilities(self) -> Self:
        capability_sets = [
            self.capabilities,
            *(plugin.capabilities for plugin in self.plugins),
        ]
        tool_groups = [
            group
            for capabilities in capability_sets
            for group in capabilities.tool_groups
        ]
        skills = [
            skill for capabilities in capability_sets for skill in capabilities.skills
        ]
        skills += [skill for group in tool_groups for skill in group.skills]
        _reject_duplicates("tool group name", [group.name for group in tool_groups])
        direct_names = [
            tool.name
            for group in tool_groups
            for tool in group.tools
            if tool.exposure in {"direct", "direct_and_programmatic"}
        ]
        _reject_duplicates("direct tool name", direct_names)
        _reject_duplicates("skill name", [skill.name for skill in skills])
        _reject_duplicates("skill path", [skill.path for skill in skills])
        return self


class RustHarnessConfigUpdate(RustProtocolModel):
    system_instructions: str | None = None
    settings: RustHarnessSettings | None = None
    capabilities: RustHarnessCapabilitySet | None = None
    plugins: list[RustPluginContextDefinition] | None = None


class RustToolCall(RustProtocolModel):
    id: str
    name: str
    arguments: JsonObject = Field(default_factory=dict)
    argument_error: str | None = None


class RustContentAnnotations(RustProtocolModel):
    audience: list[Literal["user", "assistant"]] = Field(default_factory=list)
    priority: float | None = Field(default=None, ge=0, le=1)
    last_modified: str | None = Field(
        default=None,
        validation_alias=AliasChoices("last_modified", "lastModified"),
        serialization_alias="lastModified",
    )


class RustContentIcon(RustProtocolModel):
    src: str
    mime_type: str | None = Field(
        default=None,
        validation_alias=AliasChoices("mime_type", "mimeType"),
        serialization_alias="mimeType",
    )
    sizes: list[str] = Field(default_factory=list)
    theme: Literal["light", "dark"] | None = None


class RustContentBlockMetadata(RustProtocolModel):
    annotations: RustContentAnnotations | None = None
    meta: JsonObject | None = Field(default=None, alias="_meta")


class RustTextContentBlock(RustContentBlockMetadata):
    type: Literal["text"] = "text"
    text: str


class RustImageContentBlock(RustContentBlockMetadata):
    type: Literal["image"] = "image"
    data: str
    mime_type: str = Field(
        validation_alias=AliasChoices("mime_type", "mimeType"),
        serialization_alias="mimeType",
    )


class RustAudioContentBlock(RustContentBlockMetadata):
    type: Literal["audio"] = "audio"
    data: str
    mime_type: str = Field(
        validation_alias=AliasChoices("mime_type", "mimeType"),
        serialization_alias="mimeType",
    )


class RustResourceLinkContentBlock(RustContentBlockMetadata):
    type: Literal["resource_link"] = "resource_link"
    uri: str
    name: str
    title: str | None = None
    description: str | None = None
    mime_type: str | None = Field(
        default=None,
        validation_alias=AliasChoices("mime_type", "mimeType"),
        serialization_alias="mimeType",
    )
    size: int | None = Field(default=None, ge=0)
    icons: list[RustContentIcon] = Field(default_factory=list)


class RustTextResourceContents(RustProtocolModel):
    uri: str
    mime_type: str | None = Field(
        default=None,
        validation_alias=AliasChoices("mime_type", "mimeType"),
        serialization_alias="mimeType",
    )
    text: str
    meta: JsonObject | None = Field(default=None, alias="_meta")


class RustBlobResourceContents(RustProtocolModel):
    uri: str
    mime_type: str | None = Field(
        default=None,
        validation_alias=AliasChoices("mime_type", "mimeType"),
        serialization_alias="mimeType",
    )
    blob: str
    meta: JsonObject | None = Field(default=None, alias="_meta")


RustResourceContents = RustTextResourceContents | RustBlobResourceContents


class RustEmbeddedResourceContentBlock(RustContentBlockMetadata):
    type: Literal["resource"] = "resource"
    resource: RustResourceContents


RustContentBlock = Annotated[
    RustTextContentBlock
    | RustImageContentBlock
    | RustAudioContentBlock
    | RustResourceLinkContentBlock
    | RustEmbeddedResourceContentBlock,
    Field(discriminator="type"),
]


class RustJsonToolArguments(RustProtocolModel):
    type: Literal["json"] = "json"
    raw: str
    value: JsonValue


class RustInvalidJsonToolArguments(RustProtocolModel):
    type: Literal["invalid_json"] = "invalid_json"
    raw: str
    error: str


RustToolArguments = Annotated[
    RustJsonToolArguments | RustInvalidJsonToolArguments, Field(discriminator="type")
]

EMPTY_TOOL_ARGUMENTS = "{}"


def tool_call_wire_arguments(arguments: RustToolArguments) -> str:
    """Never send ``raw`` to a provider directly. A rejected tool call strands the session
    for good, because the assistant message is replayed from committed history every turn.
    """
    if isinstance(arguments, RustJsonToolArguments):
        return (
            arguments.raw if isinstance(arguments.value, dict) else EMPTY_TOOL_ARGUMENTS
        )
    if isinstance(arguments, RustInvalidJsonToolArguments):
        return EMPTY_TOOL_ARGUMENTS
    assert_never(arguments)


class RustReasoningTextContent(RustProtocolModel):
    type: Literal["text"] = "text"
    text: str


class RustReasoningSummaryContent(RustProtocolModel):
    type: Literal["summary"] = "summary"
    text: str


class RustReasoningRedactedContent(RustProtocolModel):
    type: Literal["redacted"] = "redacted"
    data: str


RustReasoningContent = Annotated[
    RustReasoningTextContent
    | RustReasoningSummaryContent
    | RustReasoningRedactedContent,
    Field(discriminator="type"),
]


class RustReasoningPart(RustProtocolModel):
    type: Literal["reasoning"] = "reasoning"
    content: list[RustReasoningContent] = Field(min_length=1)
    meta: JsonObject | None = Field(default=None, alias="_meta")


class RustModelToolCallPart(RustProtocolModel):
    type: Literal["tool_call"] = "tool_call"
    id: str
    name: str
    arguments: RustToolArguments
    meta: JsonObject | None = Field(default=None, alias="_meta")


RustAssistantPart = Annotated[
    RustTextContentBlock
    | RustImageContentBlock
    | RustAudioContentBlock
    | RustResourceLinkContentBlock
    | RustEmbeddedResourceContentBlock
    | RustReasoningPart
    | RustModelToolCallPart,
    Field(discriminator="type"),
]


class RustSystemMessage(RustProtocolModel):
    role: Literal["system"] = "system"
    content: list[RustTextContentBlock] = Field(min_length=1)


class RustUserMessage(RustProtocolModel):
    role: Literal["user"] = "user"
    content: list[RustContentBlock] = Field(min_length=1)
    context: bool = Field(default=False, exclude_if=lambda value: not value)


class RustAssistantMessage(RustProtocolModel):
    role: Literal["assistant"] = "assistant"
    content: list[RustAssistantPart] = Field(min_length=1)


class RustToolMessage(RustProtocolModel):
    role: Literal["tool"] = "tool"
    tool_call_id: str
    name: str
    outcome: Literal["success", "failure"]
    content: list[RustContentBlock] = Field(default_factory=list)
    meta: JsonObject | None = Field(default=None, alias="_meta")


RustMessage = Annotated[
    RustSystemMessage | RustUserMessage | RustAssistantMessage | RustToolMessage,
    Field(discriminator="role"),
]

RustHarnessConfig.model_rebuild()

type RustCompletionFinishReason = Literal[
    "stop", "tool_call", "length", "content_filter", "other"
]


class RustProtocolError(RustProtocolModel):
    code: str
    message: str
    retryable: bool
    details: JsonValue = None


class RustToolSuccessResult(RustProtocolModel):
    type: Literal["success"] = "success"
    content: list[RustContentBlock] = Field(default_factory=list)
    structured_content: JsonValue = None
    meta: JsonObject | None = Field(default=None, alias="_meta")

    @model_serializer(mode="wrap")
    def serialize_model(self, handler: Any) -> Any:
        serialized = handler(self)
        if "structured_content" not in self.model_fields_set:
            serialized.pop("structured_content", None)
        return serialized


class RustToolFailureResult(RustProtocolModel):
    type: Literal["failure"] = "failure"
    content: list[RustContentBlock] = Field(default_factory=list)
    structured_content: JsonValue = None
    meta: JsonObject | None = Field(default=None, alias="_meta")
    error: RustProtocolError

    @model_serializer(mode="wrap")
    def serialize_model(self, handler: Any) -> Any:
        serialized = handler(self)
        if "structured_content" not in self.model_fields_set:
            serialized.pop("structured_content", None)
        return serialized


RustToolResult = Annotated[
    RustToolSuccessResult | RustToolFailureResult, Field(discriminator="type")
]


class RustTokenUsage(RustProtocolModel):
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    total_tokens: int = Field(ge=0)
    cached_input_tokens: int = Field(default=0, ge=0)
    cache_write_tokens: int = Field(default=0, ge=0)
    reasoning_tokens: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def validate_total(self) -> Self:
        if self.total_tokens != self.input_tokens + self.output_tokens:
            raise ValueError("total_tokens must equal input_tokens + output_tokens")
        if self.cached_input_tokens > self.input_tokens:
            raise ValueError("cached_input_tokens must not exceed input_tokens")
        return self


class RustCompletionResultToolCallPart(RustProtocolModel):
    type: Literal["tool_call"] = "tool_call"
    id: str
    name: str
    arguments_json: str
    meta: JsonObject | None = Field(default=None, alias="_meta")


RustCompletionResultPart = Annotated[
    RustTextContentBlock
    | RustImageContentBlock
    | RustAudioContentBlock
    | RustResourceLinkContentBlock
    | RustEmbeddedResourceContentBlock
    | RustReasoningPart
    | RustCompletionResultToolCallPart,
    Field(discriminator="type"),
]


class RustCompletionResult(RustProtocolModel):
    parts: list[RustCompletionResultPart] = Field(min_length=1)
    finish_reason: RustCompletionFinishReason
    # Required: a provider reply without usage is a Provider failure.
    usage: RustTokenUsage


class RustCandidateMessage(RustAssistantMessage):
    pass


class RustCompletionCandidate(RustProtocolModel):
    message: RustCandidateMessage
    finish_reason: RustCompletionFinishReason
    usage: RustTokenUsage | None


class RustAcceptCandidate(RustProtocolModel):
    type: Literal["candidate"] = "candidate"


class RustReplaceAssistantContent(RustProtocolModel):
    type: Literal["replace_assistant_content"] = "replace_assistant_content"
    content: list[RustContentBlock] = Field(min_length=1)


RustAgentCompletionAcceptance = Annotated[
    RustAcceptCandidate | RustReplaceAssistantContent, Field(discriminator="type")
]


class RustToolDefinition(RustProtocolModel):
    name: str
    description: str
    parameters: JsonSchema


class RustModelMessageAppend(RustProtocolModel):
    type: Literal["append"] = "append"
    base_revision: int = Field(default=0, ge=0)
    revision: int = Field(default=0, ge=0)
    messages: list[RustMessage] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_revision(self) -> Self:
        if self.revision < self.base_revision:
            raise ValueError("append message revision cannot precede its base revision")
        return self


class RustModelMessageReplace(RustProtocolModel):
    type: Literal["replace"] = "replace"
    revision: int = Field(default=0, ge=0)
    messages: list[RustMessage]


RustModelMessageUpdate = Annotated[
    RustModelMessageAppend | RustModelMessageReplace, Field(discriminator="type")
]


class RustModelToolCatalogKeep(RustProtocolModel):
    type: Literal["keep"] = "keep"
    revision: int = Field(default=0, ge=0)


class RustModelToolCatalogReplace(RustProtocolModel):
    type: Literal["replace"] = "replace"
    revision: int = Field(default=0, ge=0)
    tools: list[RustToolDefinition]


RustModelToolCatalogUpdate = Annotated[
    RustModelToolCatalogKeep | RustModelToolCatalogReplace, Field(discriminator="type")
]


class RustModelInputUpdate(RustProtocolModel):
    messages: RustModelMessageUpdate
    tool_catalog: RustModelToolCatalogUpdate


class RustRuntimeBuiltinToolCall(RustProtocolModel):
    type: Literal["runtime_builtin"] = "runtime_builtin"
    name: RustRuntimeBuiltinToolName
    arguments: JsonObject = Field(default_factory=dict)


class RustProvidedToolCall(RustProtocolModel):
    type: Literal["provided"] = "provided"
    group_name: str = Field(min_length=1)
    tool_name: str = Field(min_length=1)
    arguments: JsonObject = Field(default_factory=dict)


RustExternalToolCall = Annotated[
    RustRuntimeBuiltinToolCall | RustProvidedToolCall, Field(discriminator="type")
]


class RustOutputType(RustProtocolModel):
    """The JSON Schema one Turn's answer must match."""

    name: str = Field(min_length=1)
    # Named `schema` on the wire; `schema` would shadow a BaseModel attribute.
    json_schema: JsonObject = Field(
        validation_alias="schema", serialization_alias="schema"
    )


class RustLLMCallAction(RustProtocolModel):
    type: Literal["llm_call"] = "llm_call"
    action_id: str
    turn_id: str | None
    purpose: Literal["agent", "compaction"] = "agent"
    compaction_id: str | None = None
    attempt: int | None = Field(default=None, gt=0)
    trigger: Literal["automatic", "manual"] | None = None
    # Omitted from agent calls so transition digests recorded before the field
    # existed still match on replay.
    request: Literal["in_context", "standalone"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    """How a compaction request is shaped: ``standalone`` is sent without
    tools and without reasoning. Core names only that fallback, so ``None``
    is the in-context request, as in journals recorded before the field existed."""
    iteration: int = Field(ge=0)
    max_iterations: Annotated[int, Field(gt=0)] | None
    model_input: RustModelInputUpdate
    # The Turn's output type, on its agent calls only; omitted when unset.
    output_type: RustOutputType | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def validate_purpose(self) -> Self:
        if self.purpose == "agent":
            if self.turn_id is None:
                raise ValueError("agent LLM calls require a turn ID")
            if (
                self.trigger is not None
                or self.compaction_id is not None
                or self.attempt is not None
                or self.request is not None
            ):
                raise ValueError("agent LLM calls cannot have compaction fields")
            return self
        if self.compaction_id is None or self.attempt is None:
            raise ValueError(
                "compaction LLM calls require compaction identity and attempt"
            )
        if self.trigger == "automatic" and self.turn_id is not None:
            return self
        if self.trigger == "manual" and self.turn_id is None:
            return self
        raise ValueError("compaction LLM call trigger and turn ID do not match")


class RustRuntimeBuiltinToolCallAction(RustProtocolModel):
    type: Literal["runtime_builtin_tool_call"] = "runtime_builtin_tool_call"
    action_id: str
    turn_id: str
    call_id: str
    call: RustRuntimeBuiltinToolCall
    # The `run_typescript` call whose program made this call; None for a direct call.
    parent_call_id: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class RustProvidedToolCallAction(RustProtocolModel):
    type: Literal["provided_tool_call"] = "provided_tool_call"
    action_id: str
    turn_id: str
    call_id: str
    call: RustProvidedToolCall
    # The `run_typescript` call whose program made this call; None for a direct call.
    parent_call_id: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class RustFilesystemWriteOperation(RustProtocolModel):
    type: Literal["write"] = "write"
    workspace_path: str = Field(min_length=1)
    content: str


RustFilesystemOperation = RustFilesystemWriteOperation


class RustFilesystemAction(RustProtocolModel):
    type: Literal["filesystem"] = "filesystem"
    action_id: str
    turn_id: str
    operation: RustFilesystemOperation


RustToolCallAction = Annotated[
    RustRuntimeBuiltinToolCallAction | RustProvidedToolCallAction,
    Field(discriminator="type"),
]


class RustHookToolCall(RustProtocolModel):
    action_id: str
    call_id: str
    call: RustExternalToolCall


# What a Turn's input is: a user's message, or context a `context_input` command sent.
type RustTurnInputKind = Literal["user", "context"]


class RustHookContextMessage(RustProtocolModel):
    """One message of context a `pre_agent_turn` hook reads, as the model reads it."""

    content: list[RustContentBlock]


class RustPreAgentTurnHookInput(RustProtocolModel):
    # The user's message; empty for a Turn that starts on context.
    user_content: list[RustContentBlock]
    # Omitted for a user's message.
    input_kind: RustTurnInputKind = Field(
        default="user", exclude_if=lambda value: value == "user"
    )
    # Read-only: the context that reaches the model at the Turn's start, in order: the
    # notifications held for the Turn, the context messages sent before it, then a context
    # Turn's own context. Omitted when empty. The hook cannot change it.
    context_messages: list[RustHookContextMessage] = Field(
        default_factory=list, exclude_if=lambda value: not value
    )


class RustHookContextCategory(RustProtocolModel):
    # An open set: Core may name a category this build does not know.
    id: str = Field(min_length=1)
    tokens: int = Field(ge=0)


class RustHookContextUsage(RustProtocolModel):
    """How full the agent model's context is after a model call.

    ``tokens`` is the reply's total tokens, from the usage the provider reported.
    ``categories`` split ``tokens`` by what fills it.
    """

    tokens: int | None = Field(
        default=None, ge=0, exclude_if=lambda value: value is None
    )
    context_window: int = Field(ge=1)
    # Omitted when automatic compaction is off.
    compaction_threshold: int | None = Field(
        default=None, ge=1, exclude_if=lambda value: value is None
    )
    categories: list[RustHookContextCategory] = Field(
        default_factory=list, exclude_if=lambda value: not value
    )


class RustCompletionHookInput(RustProtocolModel):
    candidate: RustCompletionCandidate
    # Read-only. Core always sets it; a request journaled before Core measured it has none.
    context: RustHookContextUsage | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class RustPreToolCallHookInput(RustProtocolModel):
    tool_call: RustHookToolCall


class RustPostToolCallHookInput(RustProtocolModel):
    tool_call: RustHookToolCall
    tool_result: RustToolResult
    # Sessions stored by earlier releases hold pending post-tool hook actions
    # without a duration; those report 0.
    duration_ms: int = Field(default=0, ge=0)


class RustHookCallActionBase(RustProtocolModel):
    type: Literal["hook_call"] = "hook_call"
    action_id: str
    turn_id: str
    hook_binding_ids: list[str] = Field(min_length=1)


class RustPreAgentTurnHookAction(RustHookCallActionBase):
    hook: Literal["pre_agent_turn"] = "pre_agent_turn"
    input: RustPreAgentTurnHookInput


class RustPreLlmCallHookAction(RustHookCallActionBase):
    hook: Literal["pre_llm_call"] = "pre_llm_call"


class RustPostLlmCallHookAction(RustHookCallActionBase):
    hook: Literal["post_llm_call"] = "post_llm_call"
    input: RustCompletionHookInput


class RustPostAgentTurnHookAction(RustHookCallActionBase):
    hook: Literal["post_agent_turn"] = "post_agent_turn"
    input: RustCompletionHookInput


class RustPreToolCallHookAction(RustHookCallActionBase):
    hook: Literal["pre_tool_call"] = "pre_tool_call"
    input: RustPreToolCallHookInput


class RustPostToolCallHookAction(RustHookCallActionBase):
    hook: Literal["post_tool_call"] = "post_tool_call"
    input: RustPostToolCallHookInput


RustHookCallAction = Annotated[
    RustPreAgentTurnHookAction
    | RustPreLlmCallHookAction
    | RustPostLlmCallHookAction
    | RustPostAgentTurnHookAction
    | RustPreToolCallHookAction
    | RustPostToolCallHookAction,
    Field(discriminator="hook"),
]

RustAction = (
    RustLLMCallAction
    | RustRuntimeBuiltinToolCallAction
    | RustProvidedToolCallAction
    | RustHookCallAction
    | RustFilesystemAction
)


class RustToolResultCommittedObservation(RustProtocolModel):
    type: Literal["tool_result_committed"] = "tool_result_committed"
    turn_id: str
    action_id: str
    call_id: str
    call: RustExternalToolCall
    result: RustToolResult
    duration_ms: int | None = Field(
        default=None, ge=0, exclude_if=lambda value: value is None
    )


class RustToolExecutionStartedObservation(RustProtocolModel):
    type: Literal["tool_execution_started"] = "tool_execution_started"
    turn_id: str
    call_id: str
    # Core runs this tool itself: no tool call Action reaches the Runtime for it.
    executed_by_core: bool = Field(default=False, exclude_if=lambda value: not value)


class RustToolExecutionFinishedObservation(RustProtocolModel):
    type: Literal["tool_execution_finished"] = "tool_execution_finished"
    turn_id: str
    call_id: str
    result: RustToolResult


class RustBackgroundProcessNotificationSource(RustProtocolModel):
    type: Literal["background_process"] = "background_process"
    process_id: str = Field(min_length=1)
    status: Literal["completed", "failed", "stopped", "orphaned"]
    exit_code: int | None = None


class RustSubagentNotificationSource(RustProtocolModel):
    type: Literal["subagent"] = "subagent"
    agent_name: str = Field(min_length=1)
    status: Literal["completed", "failed", "interrupted"]


class RustAsyncToolNotificationSource(RustProtocolModel):
    type: Literal["async_tool"] = "async_tool"
    call_id: str = Field(min_length=1)
    status: Literal["completed", "failed"]


class RustAgentResultError(RustProtocolModel):
    message: str
    code: str | None = None
    details: JsonValue = None


type RustTurnStopReason = Literal[
    "iteration_limit", "skipped", "rejected", "output_limit", "repeated_tool_failure"
]


class RustCompletedAgentResult(RustProtocolModel):
    outcome: Literal["completed"] = "completed"
    output: JsonValue = None
    stop_reason: RustTurnStopReason | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class RustFailedAgentResult(RustProtocolModel):
    outcome: Literal["failed"] = "failed"
    error: RustAgentResultError


class RustCancelledAgentResult(RustProtocolModel):
    outcome: Literal["cancelled"] = "cancelled"
    reason: str | None = None
    output: JsonValue = Field(default=None, exclude_if=lambda value: value is None)


type RustAgentResultTermination = Annotated[
    RustCompletedAgentResult | RustFailedAgentResult | RustCancelledAgentResult,
    Field(discriminator="outcome"),
]

RustAgentResultTerminationAdapter: TypeAdapter[RustAgentResultTermination] = (
    TypeAdapter(RustAgentResultTermination)
)


class RustAgentResultNotificationSource(RustProtocolModel):
    type: Literal["agent_result"] = "agent_result"
    sender_agent_path: str = Field(min_length=1)
    termination: RustAgentResultTermination


class RustAgentMessageNotificationSource(RustProtocolModel):
    type: Literal["agent_message"] = "agent_message"
    sender_agent_path: str = Field(min_length=1)


RustNotificationSource = Annotated[
    RustBackgroundProcessNotificationSource
    | RustSubagentNotificationSource
    | RustAsyncToolNotificationSource
    | RustAgentMessageNotificationSource
    | RustAgentResultNotificationSource,
    Field(discriminator="type"),
]


class RustHarnessNotification(RustProtocolModel):
    id: str = Field(min_length=1)
    source: RustNotificationSource
    level: Literal["info", "warning", "error"]
    message: str = Field(min_length=1)
    content: list[RustContentBlock] = Field(default_factory=list)


class RustNotificationReceivedObservation(RustProtocolModel):
    type: Literal["notification_received"] = "notification_received"
    turn_id: str | None = None
    notification: RustHarnessNotification


class RustActionAbandonedObservation(RustProtocolModel):
    type: Literal["action_abandoned"] = "action_abandoned"
    turn_id: str
    action_id: str
    cause: Literal["steer", "interrupt", "runtime_failure"]


class RustTurnStartedObservation(RustProtocolModel):
    type: Literal["turn_started"] = "turn_started"
    turn_id: str
    # The user's message, or the context that started the Turn: empty when notifications
    # are its only input.
    content: list[RustContentBlock]
    # Omitted for a user's message.
    input_kind: RustTurnInputKind = Field(
        default="user", exclude_if=lambda value: value == "user"
    )


class RustTurnInputCommitted(RustProtocolModel):
    """The Turn's pre_agent_turn hook passed its input on: Core keeps it from now on."""

    type: Literal["committed"] = "committed"


class RustTurnInputDiscarded(RustProtocolModel):
    """The Turn ended while its pre_agent_turn hook held its input, so no model call read it."""

    type: Literal["discarded"] = "discarded"
    cause: Literal["skipped", "failure", "interrupt"]


RustTurnInputOutcome = Annotated[
    RustTurnInputCommitted | RustTurnInputDiscarded, Field(discriminator="type")
]


class RustTurnInputSettledObservation(RustProtocolModel):
    """How the input a Turn's pre_agent_turn hook held ends, said once: kept, or discarded
    right before the Turn's end.
    """

    type: Literal["turn_input_settled"] = "turn_input_settled"
    turn_id: str
    outcome: RustTurnInputOutcome
    # The Turn's message as the hook received it: empty for a Turn started by context.
    content: list[RustContentBlock]
    # Each steer the hook held with the message, in the order Core took them. Omitted when
    # empty.
    steering: list[list[RustContentBlock]] = Field(
        default_factory=list, exclude_if=lambda steering: not steering
    )


class RustTurnSteeringReceivedObservation(RustProtocolModel):
    type: Literal["turn_steering_received"] = "turn_steering_received"
    turn_id: str
    content: list[RustContentBlock] = Field(min_length=1)


class RustTurnSteeredObservation(RustProtocolModel):
    type: Literal["turn_steered"] = "turn_steered"
    turn_id: str
    content: list[RustContentBlock] = Field(min_length=1)


class RustNotificationDeliveredObservation(RustProtocolModel):
    type: Literal["notification_delivered"] = "notification_delivered"
    turn_id: str
    notification: RustHarnessNotification


class RustCompletionFailureDiscardCause(RustProtocolModel):
    type: Literal["failure"] = "failure"
    error: RustProtocolError


class RustCompletionSkippedDiscardCause(RustProtocolModel):
    type: Literal["skipped"] = "skipped"


class RustCompletionRetryDiscardCause(RustProtocolModel):
    type: Literal["retry"] = "retry"


class RustCompletionRejectedDiscardCause(RustProtocolModel):
    type: Literal["rejected"] = "rejected"


class RustCompletionSteerDiscardCause(RustProtocolModel):
    type: Literal["steer"] = "steer"


class RustCompletionInterruptDiscardCause(RustProtocolModel):
    type: Literal["interrupt"] = "interrupt"


RustCompletionDiscardCause = Annotated[
    RustCompletionFailureDiscardCause
    | RustCompletionSkippedDiscardCause
    | RustCompletionRetryDiscardCause
    | RustCompletionRejectedDiscardCause
    | RustCompletionSteerDiscardCause
    | RustCompletionInterruptDiscardCause,
    Field(discriminator="type"),
]


class RustAgentCompletionCandidateDiscardedObservation(RustProtocolModel):
    type: Literal["agent_completion_candidate_discarded"] = (
        "agent_completion_candidate_discarded"
    )
    turn_id: str
    action_id: str
    cause: RustCompletionDiscardCause


class RustAssistantMessageCommittedObservation(RustProtocolModel):
    type: Literal["assistant_message_committed"] = "assistant_message_committed"
    turn_id: str
    action_id: str
    candidate: RustCompletionCandidate


class RustToolDiscoverySummary(RustProtocolModel):
    kind: Literal["best_match", "details", "all_connector_capabilities"]
    tool_count: int = Field(ge=0)
    connector_notice_count: int = Field(ge=0)
    group_namespaces: list[str]


class RustToolDiscoveryFinishedObservation(RustProtocolModel):
    type: Literal["tool_discovery_finished"] = "tool_discovery_finished"
    turn_id: str
    call_id: str
    summary: RustToolDiscoverySummary


class RustLargeOutputSerializedObservation(RustProtocolModel):
    type: Literal["large_output_serialized"] = "large_output_serialized"
    turn_id: str
    call_id: str
    tool_name: str
    serialized_char_count: int = Field(ge=0)


class RustContextCompactedObservation(RustProtocolModel):
    type: Literal["context_compacted"] = "context_compacted"
    turn_id: str | None
    action_id: str
    compaction_id: str
    attempt: int = Field(gt=0)
    trigger: Literal["automatic", "manual"]
    summary: str = Field(min_length=1)
    usage: RustTokenUsage | None


class RustContextCompactionFailedObservation(RustProtocolModel):
    type: Literal["context_compaction_failed"] = "context_compaction_failed"
    turn_id: str | None
    action_id: str
    compaction_id: str
    attempt: int = Field(gt=0)
    trigger: Literal["automatic", "manual"]
    error: RustProtocolError


type RustWarningCode = Literal[
    "request_too_long",
    "compaction_summary_cut_off",
    "compaction_inputs_reduced",
    "post_tool_call_result_inconsistent",
    "pre_tool_call_arguments_invalid",
]


class RustWarningObservation(RustProtocolModel):
    """A degraded but handled situation. The session continues."""

    type: Literal["warning"] = "warning"
    turn_id: str | None
    code: RustWarningCode
    message: str
    details: JsonValue


class RustTurnFailedObservation(RustProtocolModel):
    type: Literal["turn_failed"] = "turn_failed"
    turn_id: str
    error: RustProtocolError


class RustTurnCompletedObservation(RustProtocolModel):
    type: Literal["turn_completed"] = "turn_completed"
    turn_id: str
    output: list[RustContentBlock]
    stop_reason: RustTurnStopReason | None = None


class RustTurnInterruptedObservation(RustProtocolModel):
    type: Literal["turn_interrupted"] = "turn_interrupted"
    turn_id: str
    reason: str | None = None
    output: list[RustContentBlock] = Field(
        default_factory=list, exclude_if=lambda value: not value
    )


RustObservation = Annotated[
    RustTurnStartedObservation
    | RustTurnInputSettledObservation
    | RustTurnSteeringReceivedObservation
    | RustTurnSteeredObservation
    | RustNotificationReceivedObservation
    | RustNotificationDeliveredObservation
    | RustToolExecutionStartedObservation
    | RustToolExecutionFinishedObservation
    | RustToolResultCommittedObservation
    | RustToolDiscoveryFinishedObservation
    | RustLargeOutputSerializedObservation
    | RustActionAbandonedObservation
    | RustAgentCompletionCandidateDiscardedObservation
    | RustAssistantMessageCommittedObservation
    | RustContextCompactedObservation
    | RustContextCompactionFailedObservation
    | RustWarningObservation
    | RustTurnCompletedObservation
    | RustTurnInterruptedObservation
    | RustTurnFailedObservation,
    Field(discriminator="type"),
]


class RustIdleTurn(RustProtocolModel):
    status: Literal["idle"] = "idle"


class RustCompactingTurn(RustProtocolModel):
    status: Literal["compacting"] = "compacting"
    trigger: Literal["automatic", "manual"]


class RustRunningTurn(RustProtocolModel):
    status: Literal["running"] = "running"
    turn_id: str


class RustCompletedTurn(RustProtocolModel):
    status: Literal["completed"] = "completed"
    turn_id: str
    output: list[RustContentBlock]


class RustInterruptedTurn(RustProtocolModel):
    status: Literal["interrupted"] = "interrupted"
    turn_id: str
    reason: str | None = None


class RustFailedTurn(RustProtocolModel):
    status: Literal["failed"] = "failed"
    turn_id: str
    error: RustProtocolError


RustTurn = Annotated[
    RustIdleTurn
    | RustCompactingTurn
    | RustRunningTurn
    | RustCompletedTurn
    | RustInterruptedTurn
    | RustFailedTurn,
    Field(discriminator="status"),
]


class RustNoNextAction(RustProtocolModel):
    type: Literal["none"] = "none"


class RustKeepActionDirective(RustProtocolModel):
    type: Literal["keep"] = "keep"
    action_id: str


class RustDispatchActionDirective(RustProtocolModel):
    type: Literal["dispatch"] = "dispatch"
    action: RustAction


class RustRefreshActionDirective(RustProtocolModel):
    type: Literal["refresh"] = "refresh"
    action: RustLLMCallAction


RustActionDirective = Annotated[
    RustKeepActionDirective | RustDispatchActionDirective | RustRefreshActionDirective,
    Field(discriminator="type"),
]


class RustActionsNextAction(RustProtocolModel):
    type: Literal["actions"] = "actions"
    directives: list[RustActionDirective] = Field(min_length=1)


RustNextAction = Annotated[
    RustNoNextAction | RustActionsNextAction, Field(discriminator="type")
]


class RustTransition(RustProtocolModel):
    next: RustNextAction
    observations: list[RustObservation] = Field(default_factory=list)
    turn: RustTurn

    @model_validator(mode="after")
    def validate_next_for_turn(self) -> Self:
        if isinstance(self.turn, RustCompactingTurn):
            if isinstance(self.next, RustNoNextAction):
                raise ValueError("compacting transitions require a pending next action")
            if any(
                not isinstance(action, RustLLMCallAction)
                or action.purpose != "compaction"
                or action.turn_id is not None
                for action in self.actions
            ):
                raise ValueError("between-turn compaction requires compaction actions")
            return self
        if isinstance(self.turn, RustRunningTurn):
            if isinstance(self.next, RustNoNextAction):
                raise ValueError("running transitions require a pending next action")
            for action in self.actions:
                if action.turn_id != self.turn.turn_id:
                    raise ValueError(
                        "dispatched action turn_id must match the running turn"
                    )
            return self
        if not isinstance(self.next, RustNoNextAction):
            raise ValueError("terminal transitions require next none")
        return self

    @property
    def actions(self) -> list[RustAction]:
        if not isinstance(self.next, RustActionsNextAction):
            return []
        return [
            directive.action
            for directive in self.next.directives
            if isinstance(
                directive, RustDispatchActionDirective | RustRefreshActionDirective
            )
        ]


class RustUserMessageEvent(RustProtocolModel):
    type: Literal["user_message"] = "user_message"
    turn_id: str = Field(min_length=1)
    content: list[RustContentBlock] = Field(min_length=1)
    mode: Literal["queue", "steer"]
    output_type: RustOutputType | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class RustCurrentAgentTaskContext(RustProtocolModel):
    type: Literal["current"] = "current"
    recipient_agent_path: Annotated[str, Field(min_length=1)]


class RustInheritedAgentTaskContext(RustProtocolModel):
    type: Literal["inherited"] = "inherited"
    recipient_agent_path: Annotated[str, Field(min_length=1)]
    source_agent_path: Annotated[str, Field(min_length=1)]


type RustAgentTaskContext = Annotated[
    RustCurrentAgentTaskContext | RustInheritedAgentTaskContext,
    Field(discriminator="type"),
]


class RustAgentTaskMessageContext(RustProtocolModel):
    context: RustAgentTaskContext
    sender_agent_path: str = Field(min_length=1)
    kind: Literal["task"] = "task"
    content: list[RustContentBlock] = Field(min_length=1)


class RustAgentMessageContext(RustProtocolModel):
    sender_agent_path: str = Field(min_length=1)
    kind: Literal["message"] = "message"
    content: list[RustContentBlock] = Field(min_length=1)


class RustAgentResultContext(RustProtocolModel):
    sender_agent_path: str = Field(min_length=1)
    kind: Literal["result"] = "result"
    termination: RustAgentResultTermination


class RustAgentMessageEvent(RustProtocolModel):
    type: Literal["agent_message"] = "agent_message"
    turn_id: str = Field(min_length=1)
    message: Annotated[
        RustAgentTaskMessageContext | RustAgentMessageContext | RustAgentResultContext,
        Field(discriminator="kind"),
    ]
    mode: Literal["queue", "steer"]
    message_id: str | None = Field(default=None, exclude_if=lambda value: value is None)


class RustContextMessageEvent(RustProtocolModel):
    type: Literal["context_message"] = "context_message"
    content: list[RustContentBlock] = Field(min_length=1)


class RustContextInputEvent(RustProtocolModel):
    """Context that is a Turn's input. Queued while idle it starts a Turn (pre-agent hooks
    run, with `input_kind` `context`); steered it extends the running Turn, with no
    `turn_steered`. Empty content: the input is what waits for the Turn, the notifications
    and context sent before it (queue), or steering and notifications already waiting
    (steer); with none, Core rejects it as `invalid_command`.
    """

    type: Literal["context_input"] = "context_input"
    turn_id: str = Field(min_length=1)
    mode: Literal["queue", "steer"]
    content: list[RustContentBlock] = Field(
        default_factory=list, exclude_if=lambda value: not value
    )


class RustInstructionsUpsertEvent(RustProtocolModel):
    type: Literal["instructions_upsert"] = "instructions_upsert"
    key: RustInstructionsKey
    content: RustInstructionsContent


class RustInstructionsDeleteEvent(RustProtocolModel):
    type: Literal["instructions_delete"] = "instructions_delete"
    key: RustInstructionsKey


class RustCompactEvent(RustProtocolModel):
    type: Literal["compact"] = "compact"
    extra_instructions: str = ""


class RustSystemInstructionsChange(RustProtocolModel):
    type: Literal["system_instructions"] = "system_instructions"
    value: str


class RustSettingsChange(RustProtocolModel):
    type: Literal["settings"] = "settings"
    value: RustHarnessSettings


class RustCapabilitiesChange(RustProtocolModel):
    type: Literal["capabilities"] = "capabilities"
    value: RustHarnessCapabilitySet


class RustPluginsChange(RustProtocolModel):
    type: Literal["plugins"] = "plugins"
    value: list[RustPluginContextDefinition]


RustHarnessConfigurationChange = Annotated[
    RustSystemInstructionsChange
    | RustSettingsChange
    | RustCapabilitiesChange
    | RustPluginsChange,
    Field(discriminator="type"),
]


class RustReconfigureEvent(RustProtocolModel):
    type: Literal["reconfigure"] = "reconfigure"
    changes: list[RustHarnessConfigurationChange] = Field(min_length=1)


class RustNotificationEvent(RustProtocolModel):
    type: Literal["notification"] = "notification"
    notification: RustHarnessNotification


class RustCompletionModelInputResyncRequestedEvent(RustProtocolModel):
    type: Literal["completion_model_input_resync_requested"] = (
        "completion_model_input_resync_requested"
    )
    action_id: str


class RustCompletionSucceededEvent(RustProtocolModel):
    type: Literal["completion_succeeded"] = "completion_succeeded"
    action_id: str
    result: RustCompletionResult


class RustCompletionFailedEvent(RustProtocolModel):
    type: Literal["completion_failed"] = "completion_failed"
    action_id: str
    error: RustProtocolError


class RustPreAgentTurnContinue(RustProtocolModel):
    type: Literal["continue"] = "continue"
    # Non-empty for a user Turn, whose message it replaces. A context Turn keeps its context
    # whatever the hook answers: content here joins that context, after it, and empty adds
    # nothing.
    user_content: list[RustContentBlock]


class RustHookSkip(RustProtocolModel):
    type: Literal["skip"] = "skip"
    reason: list[RustContentBlock] = Field(default_factory=list)


class RustHookContinue(RustProtocolModel):
    type: Literal["continue"] = "continue"


class RustCompletionHookAccept(RustProtocolModel):
    type: Literal["accept"] = "accept"
    acceptance: RustAgentCompletionAcceptance


class RustCompletionHookRetry(RustProtocolModel):
    type: Literal["retry"] = "retry"
    feedback: list[RustContentBlock] = Field(min_length=1)


class RustCompletionHookReject(RustProtocolModel):
    type: Literal["reject"] = "reject"
    reason: list[RustContentBlock] = Field(min_length=1)


RustCompletionHookOutput = Annotated[
    RustCompletionHookAccept | RustCompletionHookRetry | RustCompletionHookReject,
    Field(discriminator="type"),
]


class RustPreToolCallContinue(RustProtocolModel):
    type: Literal["continue"] = "continue"
    effective_arguments: JsonObject = Field(default_factory=dict)


class RustPreAgentTurnHookResult(RustProtocolModel):
    hook: Literal["pre_agent_turn"] = "pre_agent_turn"
    output: Annotated[
        RustPreAgentTurnContinue | RustHookSkip, Field(discriminator="type")
    ]


class RustPreLlmCallHookResult(RustProtocolModel):
    hook: Literal["pre_llm_call"] = "pre_llm_call"
    output: Annotated[RustHookContinue | RustHookSkip, Field(discriminator="type")]


class RustPostLlmCallHookResult(RustProtocolModel):
    hook: Literal["post_llm_call"] = "post_llm_call"
    output: RustCompletionHookOutput


class RustPostAgentTurnHookResult(RustProtocolModel):
    hook: Literal["post_agent_turn"] = "post_agent_turn"
    output: RustCompletionHookOutput


class RustPreToolCallHookResult(RustProtocolModel):
    hook: Literal["pre_tool_call"] = "pre_tool_call"
    output: Annotated[
        RustPreToolCallContinue | RustHookSkip, Field(discriminator="type")
    ]


class RustPostToolCallOutput(RustProtocolModel):
    tool_result: RustToolResult


class RustPostToolCallHookResult(RustProtocolModel):
    hook: Literal["post_tool_call"] = "post_tool_call"
    output: RustPostToolCallOutput


RustHookResult = Annotated[
    RustPreAgentTurnHookResult
    | RustPreLlmCallHookResult
    | RustPostLlmCallHookResult
    | RustPostAgentTurnHookResult
    | RustPreToolCallHookResult
    | RustPostToolCallHookResult,
    Field(discriminator="hook"),
]


class RustHookCompletedEvent(RustProtocolModel):
    type: Literal["hook_completed"] = "hook_completed"
    action_id: str
    result: RustHookResult


class RustHookFailedEvent(RustProtocolModel):
    type: Literal["hook_failed"] = "hook_failed"
    action_id: str
    error: RustProtocolError


class RustToolResultEvent(RustProtocolModel):
    type: Literal["tool_result"] = "tool_result"
    action_id: str
    output: JsonValue = None
    content: list[RustContentBlock] = Field(
        default_factory=list, exclude_if=lambda value: not value
    )
    error: str | None = None
    result: RustToolResult | None = None
    effective_arguments: JsonObject | None = None


class RustToolSucceededEvent(RustProtocolModel):
    type: Literal["tool_succeeded"] = "tool_succeeded"
    action_id: str
    call_id: str
    result: RustToolSuccessResult
    duration_ms: int | None = Field(
        default=None, ge=0, exclude_if=lambda value: value is None
    )


class RustToolFailedEvent(RustProtocolModel):
    type: Literal["tool_failed"] = "tool_failed"
    action_id: str
    call_id: str
    result: RustToolFailureResult
    duration_ms: int | None = Field(
        default=None, ge=0, exclude_if=lambda value: value is None
    )


class RustFilesystemWriteResult(RustProtocolModel):
    type: Literal["write"] = "write"
    model_path: str = Field(min_length=1)


RustFilesystemResult = RustFilesystemWriteResult


class RustFilesystemSucceededEvent(RustProtocolModel):
    type: Literal["filesystem_succeeded"] = "filesystem_succeeded"
    action_id: str
    result: RustFilesystemResult


class RustFilesystemFailedEvent(RustProtocolModel):
    type: Literal["filesystem_failed"] = "filesystem_failed"
    action_id: str
    error: RustProtocolError


class RustFailTurnEvent(RustProtocolModel):
    type: Literal["fail_turn"] = "fail_turn"
    expected_turn_id: str = Field(min_length=1)
    action_id: str
    error: RustProtocolError


class RustInterruptEvent(RustProtocolModel):
    type: Literal["interrupt"] = "interrupt"
    expected_turn_id: str = Field(min_length=1)
    reason: str | None = None


RustEvent = Annotated[
    RustUserMessageEvent
    | RustAgentMessageEvent
    | RustContextMessageEvent
    | RustContextInputEvent
    | RustInstructionsUpsertEvent
    | RustInstructionsDeleteEvent
    | RustCompactEvent
    | RustReconfigureEvent
    | RustNotificationEvent
    | RustCompletionModelInputResyncRequestedEvent
    | RustCompletionSucceededEvent
    | RustCompletionFailedEvent
    | RustHookCompletedEvent
    | RustHookFailedEvent
    | RustToolSucceededEvent
    | RustToolFailedEvent
    | RustFilesystemSucceededEvent
    | RustFilesystemFailedEvent
    | RustFailTurnEvent
    | RustInterruptEvent,
    Field(discriminator="type"),
]


class RustPendingCompletionAction(RustProtocolModel):
    type: Literal["completion"] = "completion"
    purpose: Literal["agent", "compaction"] = "agent"
    action_id: str


class RustPendingRuntimeBuiltinToolCallAction(RustProtocolModel):
    type: Literal["runtime_builtin_tool_call"] = "runtime_builtin_tool_call"
    action_id: str
    call_id: str
    name: RustRuntimeBuiltinToolName


class RustPendingProvidedToolCallAction(RustProtocolModel):
    type: Literal["provided_tool_call"] = "provided_tool_call"
    action_id: str
    call_id: str
    group_name: str
    tool_name: str


class RustPendingHookCallAction(RustProtocolModel):
    type: Literal["hook_call"] = "hook_call"
    action_id: str
    hook: RustHookPoint
    hook_binding_ids: list[str] = Field(min_length=1)


class RustPendingFilesystemWriteOperation(RustProtocolModel):
    type: Literal["write"] = "write"
    workspace_path: str = Field(min_length=1)


RustPendingFilesystemOperation = RustPendingFilesystemWriteOperation


class RustPendingFilesystemAction(RustProtocolModel):
    type: Literal["filesystem"] = "filesystem"
    action_id: str
    operation: RustPendingFilesystemOperation


RustPendingAction = Annotated[
    RustPendingCompletionAction
    | RustPendingRuntimeBuiltinToolCallAction
    | RustPendingProvidedToolCallAction
    | RustPendingHookCallAction
    | RustPendingFilesystemAction,
    Field(discriminator="type"),
]


class RustCommittedTokenUsage(RustProtocolModel):
    """Committed reply and compaction tokens, summed over a Session (``token_usage``) or one
    Turn (``turn_token_usage``).
    """

    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    cached_input_tokens: int = Field(ge=0)


class RustSessionInspection(RustProtocolModel):
    has_pending_model_input: bool
    protocol_version: Literal[1]
    status: Literal["idle", "running", "compacting", "completed", "failed"]
    active_turn_id: str | None
    last_turn_id: str | None
    pending_actions: list[RustPendingAction] = Field(default_factory=list)
    message_count: int = Field(ge=0)
    context_revision: int = Field(ge=0)
    tool_catalog_revision: int = Field(ge=0)
    last_input_id: int = Field(ge=0)
    token_usage: RustCommittedTokenUsage | None = None
    context_tokens: int | None = Field(default=None, ge=0)
    turn_token_usage: RustCommittedTokenUsage | None = None
    instruction_keys: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_lifecycle(self) -> Self:
        if self.status == "compacting":
            if self.active_turn_id is not None or len(self.pending_actions) != 1:
                raise ValueError(
                    "compacting inspection requires one pending action and no active turn"
                )
            pending = self.pending_actions[0]
            if (
                not isinstance(pending, RustPendingCompletionAction)
                or pending.purpose != "compaction"
            ):
                raise ValueError("compacting inspection requires a compaction action")
            return self
        if self.status == "running":
            if self.active_turn_id is None or not self.pending_actions:
                raise ValueError(
                    "running inspection requires active_turn_id and pending_actions"
                )
            return self
        if self.active_turn_id is not None or self.pending_actions:
            raise ValueError(
                "non-running inspection cannot expose an active turn or pending actions"
            )
        return self


class RustDeterminismContext(RustProtocolModel):
    time_unix_ms: int = Field(ge=0, le=9007199254740991)
    random_seed: int = Field(ge=0, le=4_294_967_295)


class RustHarnessInput(RustProtocolModel):
    protocol_version: Literal[1] = 1
    input_id: int = Field(ge=1)
    determinism: RustDeterminismContext
    command: RustEvent


class RustSessionTransition(RustTransition):
    protocol_version: Literal[1]
    input_id: int = Field(ge=1)


class RustStaleInputRejection(RustProtocolModel):
    code: Literal["stale_input"] = "stale_input"
    received_input_id: int = Field(ge=1)
    last_accepted_input_id: int = Field(ge=0)


class RustOutOfOrderInputRejection(RustProtocolModel):
    code: Literal["out_of_order_input"] = "out_of_order_input"
    received_input_id: int = Field(ge=1)
    expected_input_id: int = Field(ge=1)


class RustInputConflictRejection(RustProtocolModel):
    code: Literal["input_conflict"] = "input_conflict"
    input_id: int = Field(ge=1)


class RustInvalidStateRejection(RustProtocolModel):
    code: Literal["invalid_state"] = "invalid_state"
    command_type: str
    state: Literal["idle", "running", "compacting"]


class RustInvalidCorrelationRejection(RustProtocolModel):
    code: Literal["invalid_correlation"] = "invalid_correlation"
    received_action_id: str
    pending_action_ids: list[str] = Field(default_factory=list)


class RustQueueFullRejection(RustProtocolModel):
    code: Literal["queue_full"] = "queue_full"


class RustInvalidCommandRejection(RustProtocolModel):
    code: Literal["invalid_command"] = "invalid_command"
    error: RustProtocolError


RustCommandRejection = Annotated[
    RustStaleInputRejection
    | RustOutOfOrderInputRejection
    | RustInputConflictRejection
    | RustInvalidStateRejection
    | RustInvalidCorrelationRejection
    | RustInvalidCommandRejection
    | RustQueueFullRejection,
    Field(discriminator="code"),
]


class RustAcceptedApplyResult(RustProtocolModel):
    type: Literal["accepted"] = "accepted"
    transition: RustSessionTransition


class RustRejectedApplyResult(RustProtocolModel):
    type: Literal["rejected"] = "rejected"
    rejection: RustCommandRejection


RustApplyResult = Annotated[
    RustAcceptedApplyResult | RustRejectedApplyResult, Field(discriminator="type")
]

_RUST_APPLY_RESULT_ADAPTER: TypeAdapter[RustApplyResult] = TypeAdapter(RustApplyResult)


def parse_apply_result(value: str) -> RustApplyResult:
    return _RUST_APPLY_RESULT_ADAPTER.validate_json(value)


def _is_programmatic_identifier(value: str) -> bool:
    if not value:
        return False
    first, *rest = value
    return (first in "_$" or first.isascii() and first.isalpha()) and all(
        character in "_$" or character.isascii() and character.isalnum()
        for character in rest
    )


def _is_skill_name(value: str) -> bool:
    qualifier, separator, skill_name = value.partition(":")
    if not separator:
        return _is_unqualified_skill_name(value)
    return (
        ":" not in skill_name
        and _is_skill_qualifier(qualifier)
        and _is_unqualified_skill_name(skill_name)
    )


def _is_skill_qualifier(value: str) -> bool:
    # Usually the name of the plugin that provides the skill, such as
    # `acme-tools`; a programmatic identifier such as a tool namespace is
    # accepted too.
    return bool(value) and all(
        character.isascii() and (character.isalnum() or character in "-._$")
        for character in value
    )


def _is_unqualified_skill_name(value: str) -> bool:
    return bool(value) and all(
        segment
        and all(character.isascii() and character.isalnum() for character in segment)
        for segment in value.split("-")
    )


def _reject_duplicates(description: str, values: list[str]) -> None:
    seen: set[str] = set()
    for value in values:
        if value in seen:
            raise ValueError(f"duplicate {description} {value!r}")
        seen.add(value)


def json_schema_object(schema: JsonSchema) -> JsonObject:
    if isinstance(schema, dict):
        return schema
    return {} if schema else {"not": {}}


__all__ = [
    "RUNTIME_BUILTIN_TOOL_NAMES",
    "JsonObject",
    "JsonSchema",
    "RustAcceptCandidate",
    "RustAcceptedApplyResult",
    "RustAction",
    "RustActionAbandonedObservation",
    "RustActionDirective",
    "RustActionsNextAction",
    "RustAgentCompletionAcceptance",
    "RustAgentCompletionCandidateDiscardedObservation",
    "RustAgentMessageContext",
    "RustAgentMessageEvent",
    "RustAgentMessageNotificationSource",
    "RustAgentResultContext",
    "RustAgentResultError",
    "RustAgentResultNotificationSource",
    "RustAgentResultTermination",
    "RustAgentResultTerminationAdapter",
    "RustAgentToolFeature",
    "RustAgentTypeDefinition",
    "RustAlwaysHookSelector",
    "RustApplyResult",
    "RustAssistantMessage",
    "RustAssistantMessageCommittedObservation",
    "RustAssistantPart",
    "RustAsyncToolNotificationSource",
    "RustAudioContentBlock",
    "RustAutomaticCompactionPolicy",
    "RustBackgroundProcessFeature",
    "RustBackgroundProcessNotificationSource",
    "RustBashSettings",
    "RustBashTimeoutSettings",
    "RustBlobResourceContents",
    "RustCancelledAgentResult",
    "RustCandidateMessage",
    "RustCapabilitiesChange",
    "RustCatalogPlacement",
    "RustCommandEnvironment",
    "RustCommandRejection",
    "RustCompactEvent",
    "RustCompactEvent",
    "RustCompactingTurn",
    "RustCompactingTurn",
    "RustCompactionModelWindow",
    "RustCompactionPolicy",
    "RustCompletedAgentResult",
    "RustCompletedTurn",
    "RustCompletionCandidate",
    "RustCompletionFailedEvent",
    "RustCompletionFinishReason",
    "RustCompletionHookAccept",
    "RustCompletionHookReject",
    "RustCompletionHookRetry",
    "RustCompletionModelInputResyncRequestedEvent",
    "RustCompletionResult",
    "RustCompletionResultPart",
    "RustCompletionResultToolCallPart",
    "RustCompletionSucceededEvent",
    "RustConnectorToolGroupMetadata",
    "RustContentAnnotations",
    "RustContentBlock",
    "RustContentBlockMetadata",
    "RustContentIcon",
    "RustContextCompactedObservation",
    "RustContextCompactionFailedObservation",
    "RustContextInputEvent",
    "RustContextMessageEvent",
    "RustContextSettings",
    "RustCustomGuidance",
    "RustDeterminismContext",
    "RustDisabledCommandEnvironment",
    "RustDisabledCompactionPolicy",
    "RustDisabledLargeOutputPolicy",
    "RustDisabledOutputLimitRecovery",
    "RustDisabledRuntimeToolFeature",
    "RustDispatchActionDirective",
    "RustEmbeddedResourceContentBlock",
    "RustEnabledAgentTools",
    "RustEnabledBackgroundProcesses",
    "RustEnabledFileSystem",
    "RustEnabledModelWait",
    "RustEnabledRuntimeToolFeature",
    "RustEvent",
    "RustExternalToolCall",
    "RustFailTurnEvent",
    "RustFailedAgentResult",
    "RustFailedTurn",
    "RustFileSystemFeature",
    "RustFilesystemAction",
    "RustFilesystemFailedEvent",
    "RustFilesystemLargeOutputPolicy",
    "RustFilesystemOperation",
    "RustFilesystemResult",
    "RustFilesystemSucceededEvent",
    "RustFilesystemWriteOperation",
    "RustFilesystemWriteResult",
    "RustFixedImageCostRule",
    "RustGitBashCommandEnvironment",
    "RustGuidanceSettings",
    "RustHarnessCapabilitySet",
    "RustHarnessConfig",
    "RustHarnessConfigUpdate",
    "RustHarnessConfigurationChange",
    "RustHarnessHookBinding",
    "RustHarnessHookSelector",
    "RustHarnessHookToolKey",
    "RustHarnessInput",
    "RustHarnessNotification",
    "RustHarnessSettings",
    "RustHookCallAction",
    "RustHookCompletedEvent",
    "RustHookContextCategory",
    "RustHookContextMessage",
    "RustHookContextUsage",
    "RustHookContinue",
    "RustHookFailedEvent",
    "RustHookPoint",
    "RustHookResult",
    "RustHookSkip",
    "RustHookToolCall",
    "RustIdleTurn",
    "RustImageContentBlock",
    "RustImageCostRule",
    "RustInMemoryBashCommandEnvironment",
    "RustInMemoryBashUnavailableCapability",
    "RustInputConflictRejection",
    "RustInstructionsDeleteEvent",
    "RustInstructionsSettings",
    "RustInstructionsUpsertEvent",
    "RustInterruptEvent",
    "RustInterruptedTurn",
    "RustInvalidCommandRejection",
    "RustInvalidCorrelationRejection",
    "RustInvalidJsonToolArguments",
    "RustInvalidStateRejection",
    "RustJsonToolArguments",
    "RustKeepActionDirective",
    "RustKnowledgeFolderDefinition",
    "RustLLMCallAction",
    "RustLargeOutputPolicy",
    "RustLargeOutputSerializedObservation",
    "RustMessage",
    "RustModelFacts",
    "RustModelInputUpdate",
    "RustModelMessageAppend",
    "RustModelMessageReplace",
    "RustModelMessageUpdate",
    "RustModelToolCallPart",
    "RustModelToolCatalogKeep",
    "RustModelToolCatalogReplace",
    "RustModelToolCatalogUpdate",
    "RustModelWaitFeature",
    "RustNextAction",
    "RustNoNextAction",
    "RustNotificationDeliveredObservation",
    "RustNotificationEvent",
    "RustNotificationReceivedObservation",
    "RustNotificationSettings",
    "RustNotificationSource",
    "RustObservation",
    "RustOutOfOrderInputRejection",
    "RustOutputLimitRecovery",
    "RustPendingAction",
    "RustPendingCompletionAction",
    "RustPendingFilesystemAction",
    "RustPendingFilesystemOperation",
    "RustPendingFilesystemWriteOperation",
    "RustPendingHookCallAction",
    "RustPendingProvidedToolCallAction",
    "RustPendingRuntimeBuiltinToolCallAction",
    "RustPluginContextDefinition",
    "RustPluginsChange",
    "RustPostAgentTurnHookAction",
    "RustPostAgentTurnHookResult",
    "RustPostLlmCallHookAction",
    "RustPostLlmCallHookResult",
    "RustPostToolCallHookAction",
    "RustPostToolCallHookResult",
    "RustPostToolCallOutput",
    "RustPowerShellCommandEnvironment",
    "RustPreAgentTurnContinue",
    "RustPreAgentTurnHookAction",
    "RustPreAgentTurnHookResult",
    "RustPreLlmCallHookAction",
    "RustPreLlmCallHookResult",
    "RustPreToolCallContinue",
    "RustPreToolCallHookAction",
    "RustPreToolCallHookResult",
    "RustProgrammaticToolSettings",
    "RustPromptSettings",
    "RustProtocolError",
    "RustProtocolModel",
    "RustProvidedToolCall",
    "RustProvidedToolCallAction",
    "RustProvidedToolDefinition",
    "RustQueueFullRejection",
    "RustReadFileDocuments",
    "RustReadFileImages",
    "RustReadFileSupport",
    "RustReasoningContent",
    "RustReasoningPart",
    "RustReasoningRedactedContent",
    "RustReasoningSummaryContent",
    "RustReasoningTextContent",
    "RustReconfigureEvent",
    "RustRefreshActionDirective",
    "RustRejectedApplyResult",
    "RustReplaceAssistantContent",
    "RustResourceContents",
    "RustResourceLinkContentBlock",
    "RustRetryOutputLimitRecovery",
    "RustRunningTurn",
    "RustRuntimeBuiltinToolCall",
    "RustRuntimeBuiltinToolCallAction",
    "RustRuntimeBuiltinToolName",
    "RustRuntimeToolFeature",
    "RustSessionInspection",
    "RustSessionTransition",
    "RustSettingsChange",
    "RustSkillDefinition",
    "RustSkillsFeature",
    "RustStaleInputRejection",
    "RustSubagentNotificationSource",
    "RustSystemInstructionsChange",
    "RustSystemMessage",
    "RustTextContentBlock",
    "RustTextResourceContents",
    "RustTokenUsage",
    "RustToolArguments",
    "RustToolCall",
    "RustToolCallAction",
    "RustToolDefinition",
    "RustToolDiscoveryFinishedObservation",
    "RustToolDiscoverySummary",
    "RustToolExecutionFinishedObservation",
    "RustToolExecutionStartedObservation",
    "RustToolFailedEvent",
    "RustToolFailureResult",
    "RustToolGroupDefinition",
    "RustToolKeysHookSelector",
    "RustToolMessage",
    "RustToolResult",
    "RustToolResultCommittedObservation",
    "RustToolResultEvent",
    "RustToolSettings",
    "RustToolSucceededEvent",
    "RustToolSuccessResult",
    "RustTransition",
    "RustTurn",
    "RustTurnCompletedObservation",
    "RustTurnFailedObservation",
    "RustTurnInputCommitted",
    "RustTurnInputDiscarded",
    "RustTurnInputKind",
    "RustTurnInputOutcome",
    "RustTurnInputSettledObservation",
    "RustTurnInterruptedObservation",
    "RustTurnSettings",
    "RustTurnStartedObservation",
    "RustTurnSteeredObservation",
    "RustTurnSteeringReceivedObservation",
    "RustTurnStopReason",
    "RustUnixCommandEnvironment",
    "RustUserMessage",
    "RustUserMessageEvent",
    "RustWarningCode",
    "RustWarningObservation",
    "RustWhenConfiguredSkills",
    "json_schema_object",
    "parse_apply_result",
    "tool_call_wire_arguments",
]
