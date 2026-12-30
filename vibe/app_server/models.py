from __future__ import annotations

from datetime import datetime
from enum import StrEnum, auto
from functools import cache
from typing import Annotated, Literal, Self

from pydantic import BeforeValidator, Field, JsonValue, TypeAdapter, model_validator

from vibe.agents import AgentSafety, AgentType
from vibe.app_server._effect_models import (
    MANUAL_SHELL_TOOL_NAME as MANUAL_SHELL_TOOL_NAME,
    AnyMcpAppReference as AnyMcpAppReference,
    EffectDetail as EffectDetail,
    FileEditEffectBatchInput as FileEditEffectBatchInput,
    FileEditEffectChange as FileEditEffectChange,
    FileEditEffectDetail as FileEditEffectDetail,
    FileEditEffectInput as FileEditEffectInput,
    FileEditEffectOccurrence as FileEditEffectOccurrence,
    FileEditEffectOutput as FileEditEffectOutput,
    FileReadEffectDetail as FileReadEffectDetail,
    FileReadEffectInput as FileReadEffectInput,
    FileReadEffectOutput as FileReadEffectOutput,
    FileSearchEffectDetail as FileSearchEffectDetail,
    FileSearchEffectInput as FileSearchEffectInput,
    FileSearchEffectMatch as FileSearchEffectMatch,
    FileSearchEffectOutput as FileSearchEffectOutput,
    FileWriteEffectDetail as FileWriteEffectDetail,
    FileWriteEffectInput as FileWriteEffectInput,
    FileWriteEffectOutput as FileWriteEffectOutput,
    GenericEffectDetail as GenericEffectDetail,
    McpAppReference as McpAppReference,
    McpServerAppReference as McpServerAppReference,
    PluginMcpAppReference as PluginMcpAppReference,
    ProcessEffectDetail as ProcessEffectDetail,
    ScratchpadEffectDetail as ScratchpadEffectDetail,
    ScratchpadEffectInput as ScratchpadEffectInput,
    ScratchpadEffectOutput as ScratchpadEffectOutput,
    ScratchpadListInput as ScratchpadListInput,
    ScratchpadReadInput as ScratchpadReadInput,
    ScratchpadWriteInput as ScratchpadWriteInput,
    ShellEffectDetail as ShellEffectDetail,
    ShellEffectInput as ShellEffectInput,
    ShellEffectOutput as ShellEffectOutput,
    SkillEffectDetail as SkillEffectDetail,
    SkillEffectInput as SkillEffectInput,
    SkillEffectOutput as SkillEffectOutput,
    SubagentEffectDetail as SubagentEffectDetail,
    SubagentEffectInput as SubagentEffectInput,
    SubagentEffectOutput as SubagentEffectOutput,
    TodoEffectDetail as TodoEffectDetail,
    TodoEffectInput as TodoEffectInput,
    TodoEffectItem as TodoEffectItem,
    TodoEffectOutput as TodoEffectOutput,
    TodoEffectPriority as TodoEffectPriority,
    TodoEffectStatus as TodoEffectStatus,
    UserQuestionEffectDetail as UserQuestionEffectDetail,
    WebFetchEffectDetail as WebFetchEffectDetail,
    WebFetchEffectInput as WebFetchEffectInput,
    WebFetchEffectOutput as WebFetchEffectOutput,
    WebSearchEffectDetail as WebSearchEffectDetail,
    WebSearchEffectInput as WebSearchEffectInput,
    WebSearchEffectOutput as WebSearchEffectOutput,
    WebSearchEffectSource as WebSearchEffectSource,
    WorktreeEffectDetail as WorktreeEffectDetail,
    WorktreeEffectInput as WorktreeEffectInput,
    WorktreeEffectProgress as WorktreeEffectProgress,
    effect_input_json as effect_input_json,
)
from vibe.app_server._model import ProtocolModel
from vibe.app_server._session_capabilities import SessionCapabilities
from vibe.app_server._vibe_annotations import USER_DISPLAY_CONTENT
from vibe.config_values import ThinkingLevel
from vibe.permissions import PathGrantScope, RequiredPermission
from vibe.questions import (
    QuestionChoice as QuestionChoice,
    UserAnswer as UserAnswer,
    UserQuestion as UserQuestion,
    UserQuestionRequest as UserQuestionRequest,
    UserQuestionResult as UserQuestionResult,
)
from vibe.user_content import UserDisplayContent as UserDisplayContent, UserResource
from vibe.utils.pricing import session_token_cost
from vibe.utils.tool_presentation import (
    EffectCallDisplay as EffectCallDisplay,
    EffectResultDisplay as EffectResultDisplay,
)


class AccountStatus(StrEnum):
    READY = auto()
    MISSING_KEY = auto()
    UNAUTHORIZED = auto()
    UNAVAILABLE = auto()


class AccountPlanKind(StrEnum):
    API = auto()
    CHAT = auto()
    MISTRAL_CODE = auto()


class AccountActionKind(StrEnum):
    SWITCH_API_KEY = auto()
    UPGRADE_TO_PRO = auto()


class AccountPlanView(ProtocolModel):
    kind: AccountPlanKind
    name: str
    title: str | None = None


class AccountAction(ProtocolModel):
    kind: AccountActionKind
    url: str


class AccountApiKeyView(ProtocolModel):
    preview: str
    scope: str
    # "shared_only" or "personal_and_shared"; None on older backends.
    access_scope: str | None = None


class AccountBudgetWindowView(ProtocolModel):
    """A shorter window inside the month: the week."""

    # Billing's name for it: "week".
    name: str
    usage_percentage: float
    # None while the window starts with the user's next request.
    resets_at: str | None = None


class AccountBudgetView(ProtocolModel):
    """The monthly Vibe Code allowance, from ``/v1/billing/budget``."""

    usage_percentage: float
    reset_at: str | None = None
    # Usage past 100% is billed instead of paused.
    payg_enabled: bool = False
    # The week, when Billing has one; empty from a Billing without budget windows.
    windows: list[AccountBudgetWindowView] = Field(
        default_factory=list, exclude_if=lambda value: not value
    )


class OidcRecoveryKind(StrEnum):
    """Server-owned 401 -> OIDC sign-in recovery reason (ADR 0002 / ADR 0014)."""

    STORED_API_KEY = auto()
    EXPIRED_SIGN_IN = auto()


class AccountView(ProtocolModel):
    status: AccountStatus
    plan: AccountPlanView | None = None
    plan_offer: AccountAction | None = None
    rate_limit_action: AccountAction | None = None
    api_key: AccountApiKeyView | None = None
    budget: AccountBudgetView | None = None
    offer_oidc_migration: bool = Field(
        default=False, exclude_if=lambda value: not value
    )
    oidc_migration_mode: Literal["soft", "forced"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    oidc_recovery: OidcRecoveryKind | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    organization_id: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    organization_name: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    workspace_id: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    workspace_name: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class IdentityEntityView(ProtocolModel):
    id: str
    name: str


class IdentityView(ProtocolModel):
    id: str
    email: str | None = None
    first_name: str | None = None
    last_name: str | None = None
    workspace: IdentityEntityView | None = None
    organization: IdentityEntityView | None = None

    @property
    def name(self) -> str | None:
        if self.first_name and self.last_name:
            return f"{self.first_name} {self.last_name}"
        if self.first_name:
            return self.first_name
        return self.email


class FileImageSource(ProtocolModel):
    kind: Literal["file"] = "file"
    path: str


class InlineImageSource(ProtocolModel):
    kind: Literal["inline"] = "inline"
    data: str


ImageSource = Annotated[
    FileImageSource | InlineImageSource, Field(discriminator="kind")
]


class ImageAttachment(ProtocolModel):
    source: ImageSource
    alias: str
    mime_type: str


class MentionStats(ProtocolModel):
    count: int = 0
    context_types: dict[str, int] = Field(default_factory=dict)
    file_extensions: dict[str, int] = Field(default_factory=dict)


class PreparedPrompt(ProtocolModel):
    display_text: str
    prompt_text: str
    images: list[ImageAttachment] = Field(default_factory=list)
    auto_title: str | None = None
    mentions: MentionStats = Field(default_factory=MentionStats)


type WorkspaceTrustDecision = Literal["trust_repo", "trust_cwd", "decline"]
type WorkspaceTrustStatus = Literal["trusted", "session", "untrusted"]


class WorkspaceTrustDetails(ProtocolModel):
    cwd: str
    repo_root: str | None = None
    detected_files: list[str] = Field(default_factory=list)
    repo_detected_files: list[str] = Field(default_factory=list)
    repo_explicitly_untrusted: bool = False
    settings_path: str
    available_decisions: list[WorkspaceTrustDecision] = Field(default_factory=list)


class TextContentBlock(ProtocolModel):
    type: Literal["text"] = "text"
    text: str


class ImageContentBlock(ProtocolModel):
    type: Literal["image"] = "image"
    attachment: ImageAttachment


class ResourceContentBlock(ProtocolModel):
    type: Literal["resource"] = "resource"
    resource: UserResource


ContentBlock = Annotated[
    TextContentBlock | ImageContentBlock | ResourceContentBlock,
    Field(discriminator="type"),
]


class MessageAnnotations(ProtocolModel):
    vibe_user_display_content: UserDisplayContent | None = Field(
        default=None, alias=USER_DISPLAY_CONTENT, exclude_if=lambda value: value is None
    )


class SessionTextContentBlock(ProtocolModel):
    type: Literal["text"] = "text"
    text: str = ""


class SessionImageContentBlock(ProtocolModel):
    type: Literal["image"] = "image"
    uri: str
    media_type: str | None = None
    alt_text: str | None = None


class SessionResourceLinkContentBlock(ProtocolModel):
    type: Literal["resource_link"] = "resource_link"
    uri: str
    name: str | None = None
    title: str | None = None
    description: str | None = None
    media_type: str | None = None
    size: int | None = Field(default=None, ge=0)


class SessionEmbeddedResourceContentBlock(ProtocolModel):
    type: Literal["embedded_resource"] = "embedded_resource"
    uri: str
    media_type: str | None = None
    text: str | None = None
    blob: str | None = None

    @model_validator(mode="after")
    def validate_content(self) -> Self:
        if (self.text is None) == (self.blob is None):
            raise ValueError("Embedded resources require exactly one of text or blob")
        return self


SessionContentBlock = Annotated[
    SessionTextContentBlock
    | SessionImageContentBlock
    | SessionResourceLinkContentBlock
    | SessionEmbeddedResourceContentBlock,
    Field(discriminator="type"),
]


class TurnContextInputEntry(ProtocolModel):
    role: Literal["context"] = "context"
    entry_id: str | None = None
    content: list[SessionContentBlock] = Field(min_length=1)
    annotations: MessageAnnotations = Field(default_factory=MessageAnnotations)

    @property
    def input(self) -> list[SessionContentBlock]:
        return self.content


class TurnUserInputEntry(ProtocolModel):
    role: Literal["user"] = "user"
    entry_id: str | None = None
    content: list[SessionContentBlock] = Field(min_length=1)
    annotations: MessageAnnotations = Field(default_factory=MessageAnnotations)

    @property
    def input(self) -> list[SessionContentBlock]:
        return self.content


TurnInputEntry = Annotated[
    TurnContextInputEntry | TurnUserInputEntry, Field(discriminator="role")
]


def validate_turn_input_entries(entries: list[TurnInputEntry]) -> None:
    user_positions = [
        index for index, entry in enumerate(entries) if entry.role == "user"
    ]
    if len(user_positions) > 1:
        raise ValueError("Turn input accepts at most one user entry")
    if user_positions and user_positions[0] != len(entries) - 1:
        raise ValueError("The user entry must be the final turn input entry")


class ApprovalDecisionType(StrEnum):
    APPROVE = auto()
    APPROVE_FOR_SESSION = auto()
    APPROVE_PERMANENTLY = auto()
    DENY = auto()
    CANCEL_TURN = auto()


class ApprovalDecision(ProtocolModel):
    type: ApprovalDecisionType
    path_scope: PathGrantScope | None = None
    allow_outside_default_scope: bool = Field(
        default=False, exclude_if=lambda value: not value
    )


class ApprovalGate(StrEnum):
    """What asked: smart approve's classifier, its guard (a call the classifier
    or the user's rules cannot clear), the permission gate, or a hook; or a gate
    a later Runtime added, which is treated like the guard.
    """

    CLASSIFY = auto()
    GUARD = auto()
    ASK = auto()
    HOOK = auto()
    UNKNOWN = auto()


def _known_gate(value: object) -> object:
    if value is None or isinstance(value, ApprovalGate):
        return value
    if isinstance(value, str) and value in ApprovalGate._value2member_map_:
        return value
    return ApprovalGate.UNKNOWN


class GrantScopeKind(StrEnum):
    READS_UNDER = auto()
    PATHS_UNDER = auto()
    PATH = auto()
    COMMAND_PREFIX = auto()
    EXACT_COMMAND = auto()
    EXACT_CALL = auto()
    WORKSPACE_EDITS = auto()
    TOOL = auto()
    PERMISSION = auto()


class GrantScope(ProtocolModel):
    """One class of call a remembered approval covers; clients word it."""

    kind: GrantScopeKind
    subject: str | None = None


class ApprovalCallbackDetail(ProtocolModel):
    kind: Literal["approval"] = "approval"
    effect: EffectDetail
    required_permissions: list[RequiredPermission] = Field(default_factory=list)
    choices: list[ApprovalDecisionType] = Field(
        default_factory=lambda: list(ApprovalDecisionType)
    )
    path_scope_choices: list[PathGrantScope] = Field(default_factory=list)
    related_entry_id: str | None = None
    # Why approval is being requested (e.g. smart approve's risk reason); shown in the
    # approval dialog. None for the static per-tool permission gate.
    reason: str | None = None
    # None from a Runtime that predates it; UNKNOWN for a gate a later one added.
    gate: Annotated[ApprovalGate | None, BeforeValidator(_known_gate)] = None
    # What each remembering answer offered would cover.
    grant_scopes: dict[ApprovalDecisionType, list[GrantScope]] = Field(
        default_factory=dict
    )
    resolved_path: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    outside_default_scope: bool | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class UserInputCallbackDetail(ProtocolModel):
    kind: Literal["user_input"] = "user_input"
    request: UserQuestionRequest
    related_entry_id: str | None = None


CallbackDetail = Annotated[
    ApprovalCallbackDetail | UserInputCallbackDetail, Field(discriminator="kind")
]


class ApprovalCallbackOutput(ProtocolModel):
    type: Literal["approval"] = "approval"
    decision: ApprovalDecision
    feedback: str | None = None


class UserInputCallbackOutput(ProtocolModel):
    type: Literal["user_input"] = "user_input"
    result: UserQuestionResult


CallbackOutput = Annotated[
    ApprovalCallbackOutput | UserInputCallbackOutput, Field(discriminator="type")
]


class PublicEntryGenerationStatus(StrEnum):
    IN_PROGRESS = auto()
    COMPLETED = auto()


class PublicTurnStatus(StrEnum):
    IN_PROGRESS = auto()
    COMPLETED = auto()
    FAILED = auto()
    INTERRUPTED = auto()


class PublicTurnStopReason(StrEnum):
    """Why a completed Turn stopped short of the agent finishing on its own."""

    LIMIT = auto()  # an iteration, token or price limit
    LENGTH = auto()  # the last answer was cut off at the output-token cap


class TurnStop(StrEnum):
    """Why a Turn ended before the agent finished, read one way for every client.

    Clients map it to their own vocabulary instead of re-reading the Turn's
    status and stop reason, so an interrupted Turn always wins over its reason.
    """

    INTERRUPTED = auto()
    LIMIT = auto()
    LENGTH = auto()


class PublicRetryCategory(StrEnum):
    RATE_LIMITED = auto()
    SERVER_ERROR = auto()
    TIMED_OUT = auto()
    CONNECTION = auto()
    UNKNOWN = auto()


class PublicRetryState(ProtocolModel):
    turn_id: str
    category: PublicRetryCategory
    detail: str
    retry_at: int | None = None
    retry_attempt: int | None = None


class TurnErrorCode(StrEnum):
    RATE_LIMIT = auto()
    CONTEXT_TOO_LONG = auto()
    RESPONSE_TOO_LONG = auto()
    REFUSAL = auto()
    INVALID_IMAGE_ATTACHMENT = auto()
    IMAGES_NOT_SUPPORTED = auto()
    COMPACTION_FAILED = auto()
    INCOMPLETE_STREAM = auto()
    BACKEND_ERROR = auto()
    INVALID_MODEL = auto()
    INVALID_API_KEY = auto()
    INTERNAL_ERROR = auto()
    # Billing refused the request (HTTP 402): included usage used up, a spending limit, or no credit left.
    USAGE_LIMIT = auto()
    # A price budget is set, but a model the run uses has no price.
    PRICING_UNAVAILABLE = auto()
    # The sign-in could not be checked, as while the computer sleeps, so no
    # request was sent. The same request may pass once it can be.
    CREDENTIAL_UNAVAILABLE = auto()
    # The active Mistral account sign-in (CLI OIDC) expired or was revoked.
    SIGN_IN_EXPIRED = auto()


class PublicError(ProtocolModel):
    message: str
    code: str | None = None
    details: JsonValue = None
    # Server-owned 401 -> OIDC recovery eligibility (ADR 0002 / ADR 0014);
    # omitted when not applicable.
    oidc_recovery: OidcRecoveryKind | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    def http_status(self) -> int | None:
        """Extract an HTTP status code from ``details["httpStatus"]``, if present."""
        details = self.details if isinstance(self.details, dict) else {}
        value = details.get("httpStatus")
        return value if isinstance(value, int) and not isinstance(value, bool) else None


class TokenUsage(ProtocolModel):
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    # The part of ``input_tokens`` the provider served from its prompt cache.
    cached_input_tokens: int = 0


class AgentStatsSnapshot(ProtocolModel):
    steps: int = 0
    # Model calls the session's own agent made: neither its subagents' calls nor
    # utility calls such as compaction. None until one is counted, or when the
    # runtime does not count them.
    model_calls: int | None = None
    session_prompt_tokens: int = 0
    session_completion_tokens: int = 0
    session_cached_tokens: int = 0
    input_price_per_million: float = 0.0
    output_price_per_million: float = 0.0
    cached_input_price_per_million: float | None = None
    tool_calls_agreed: int = 0
    tool_calls_rejected: int = 0
    tool_calls_failed: int = 0
    tool_calls_succeeded: int = 0
    context_tokens: int = 0
    last_turn_prompt_tokens: int = 0
    last_turn_completion_tokens: int = 0
    last_turn_cached_tokens: int = 0
    last_turn_duration: float = 0.0
    tokens_per_second: float = 0.0

    @property
    def session_total_llm_tokens(self) -> int:
        return self.session_prompt_tokens + self.session_completion_tokens

    @property
    def last_turn_total_tokens(self) -> int:
        return self.last_turn_prompt_tokens + self.last_turn_completion_tokens

    @property
    def session_cost(self) -> float:
        return session_token_cost(
            prompt_tokens=self.session_prompt_tokens,
            completion_tokens=self.session_completion_tokens,
            cached_tokens=self.session_cached_tokens,
            input_price_per_million=self.input_price_per_million,
            output_price_per_million=self.output_price_per_million,
            cached_input_price_per_million=self.cached_input_price_per_million,
        )

    @property
    def token_usage(self) -> TokenUsage:
        return TokenUsage(
            input_tokens=self.session_prompt_tokens,
            output_tokens=self.session_completion_tokens,
            total_tokens=self.session_total_llm_tokens,
            cached_input_tokens=self.session_cached_tokens,
        )


class ConfigIssue(ProtocolModel):
    file: str
    message: str
    code: str | None = Field(default=None, exclude_if=lambda value: value is None)


class DebugLogEntry(ProtocolModel):
    id: str
    timestamp: datetime
    ppid: int
    pid: int
    level: str
    message: str
    raw_line: str


class DebugLogPage(ProtocolModel):
    entries: list[DebugLogEntry]
    has_more: bool
    cursor: int | None = None


class AgentSummary(ProtocolModel):
    name: str
    display_name: str
    description: str
    agent_type: AgentType


class ApprovalPolicySummary(ProtocolModel):
    name: str
    display_name: str
    description: str
    safety: AgentSafety


class RegistryRefView(ProtocolModel):
    skill_id: str
    version: int
    alias: str | None = None


class SkillSummary(ProtocolModel):
    name: str
    description: str
    prompt: str
    user_invocable: bool = True
    source: Literal["builtin", "local", "registry", "plugin"] = "local"
    scope: Literal["builtin", "global", "project", "session", "remote"] = "global"
    registry: RegistryRefView | None = None
    enabled: bool = True
    locked: bool = False
    active: bool = True
    path: str | None = None
    """``skills/installed`` only: the skill's ``SKILL.md``, under the root that lists it."""
    linked: bool = False
    """``skills/installed`` only: the listed folder is a link, so a delete drops only the link."""


class SkillCatalogEntry(ProtocolModel):
    name: str
    skill_id: str
    description: str
    latest_version: int
    sharing_scope: str = ""


class SkillVersionView(ProtocolModel):
    version: int
    aliases: list[str] = Field(default_factory=list)


class SkillUpdateView(ProtocolModel):
    name: str
    current_version: int
    latest_version: int


class SkillDetailView(ProtocolModel):
    name: str
    skill_id: str
    version: int
    body: str
    description: str = ""
    created_by: str = ""
    created_at: str = ""
    last_modified_at: str = ""
    sharing_scope: str = ""
    latest_version: int = 0
    version_created_at: str = ""
    aliases: list[str] = Field(default_factory=list)
    notes: str = ""


class ToolSummary(ProtocolModel):
    name: str


# The closed set the App Server contract declares. Vibe never emits "unknown";
# it is here so a component kind Vibe does not model still round-trips.
type PluginComponentKind = Literal[
    "skill",
    "knowledge",
    "library",
    "mcp_server",
    "connector",
    "hook",
    "agent",
    "subagent",
    "tool",
    "view",
    "unknown",
]


class PluginComponent(ProtocolModel):
    kind: PluginComponentKind
    name: str
    # Absolute, and joined against the plugin root at read time. The snapshot
    # stores a portable reference; absolute paths never enter a digested
    # artifact. A component with no file on disk has no source path.
    source_path: str | None = None
    config: dict[str, JsonValue] = Field(default_factory=dict)


class PluginInfo(ProtocolModel):
    workdir: str | None = None
    components: list[PluginComponent] = Field(default_factory=list)
    raw: dict[str, JsonValue] = Field(default_factory=dict)


# Mirrors of the closed sets Core declares, restated because a client reading a
# response must not have to import the resolution stack that produced it.
# `test_the_catalogue_mirrors_every_closed_set_core_declares` holds them equal.
type PluginSourceFormat = Literal[
    "agent_plugins_1_0", "claude_code", "codex", "kimi_code", "opencode"
]
type PluginRouteStatus = Literal["live", "stale", "unavailable"]
type PluginScope = Literal["builtin", "global", "project", "remote"]


# The Vibe-owned catalogue behind /plugins. It carries no component config, so
# an MCP env value, a header value and a URL query have no route into it.
class PluginCatalogComponent(ProtocolModel):
    kind: PluginComponentKind
    name: str
    # Populated for tools alone, and only once a route has drifted: absent
    # means live, the convention plugin/info already uses.
    status: PluginRouteStatus | None = None


class PluginCatalogEntry(ProtocolModel):
    name: str
    version: str | None = None
    source_format: PluginSourceFormat
    manifest_digest: str
    # Everything below comes off the descriptor, which a pinned entry this
    # resolve dropped does not have.
    description: str = ""
    # Presentation only: `name` stays the identity a mention or toggle uses.
    display_name: str | None = None
    author: str | None = None
    scope: PluginScope | None = None
    content_sha256: str | None = None
    pinned_root: str | None = None
    installed_root: str | None = None
    components: list[PluginCatalogComponent] = Field(default_factory=list)
    drifted: int = 0
    # Whether a `vibe.plugin_mention` of this plugin reaches the agent: the
    # rule `_plugin_mention.mentioned_plugins` applies, so clients never
    # re-derive it from the other fields.
    mentionable: bool = False


class PluginCatalogDropped(ProtocolModel):
    file: str
    message: str


class PluginCatalogState(ProtocolModel):
    plugins: list[PluginCatalogEntry] = Field(default_factory=list)
    dropped: list[PluginCatalogDropped] = Field(default_factory=list)


class ConnectorCounts(ProtocolModel):
    connected: int = 0
    total: int | None = None


class MCPSourceKind(StrEnum):
    SERVER = auto()
    CONNECTOR = auto()


class MCPSourceStatus(StrEnum):
    DISABLED = auto()
    CONNECTED = auto()
    ENABLED = auto()
    NEEDS_AUTH = auto()
    NEEDS_SETUP = auto()
    NEEDS_CONNECT = auto()
    UNAVAILABLE = auto()


class MCPToolSummary(ProtocolModel):
    name: str
    description: str = ""
    enabled: bool = True


class MCPSourceSummary(ProtocolModel):
    name: str
    # Human label to render; `name` stays the stable id used for keying, toggles,
    # and option ids. Connectors set this to their bootstrap display_name (already
    # title-or-name); it defaults to `name` when a producer omits it (servers).
    display_name: str = ""
    kind: MCPSourceKind
    transport: str

    @model_validator(mode="after")
    def _default_display_name(self) -> Self:
        if not self.display_name:
            self.display_name = self.name
        return self

    status: MCPSourceStatus
    tools: list[MCPToolSummary] = Field(default_factory=list)
    error: str | None = None
    plugin_name: str | None = None


class MCPState(ProtocolModel):
    sources: list[MCPSourceSummary] = Field(default_factory=list)
    discovery_errors: dict[str, str] = Field(default_factory=dict)
    connector_error: str | None = None
    manage_connectors_url: str | None = None
    private_connectors_hidden: bool = False

    def resolve_source(self, query: str) -> MCPSourceSummary | None:
        # `/mcp <query>` takes an alias, or the display name the browser shows.
        by_alias = next(
            (source for source in self.sources if source.name == query), None
        )
        if by_alias is not None:
            return by_alias
        needle = query.casefold()
        return next(
            (
                source
                for source in self.sources
                if source.display_name.casefold() == needle
            ),
            None,
        )

    @property
    def needs_auth(self) -> list[str]:
        return sorted(
            source.name
            for source in self.sources
            if source.kind is MCPSourceKind.SERVER
            and source.status is MCPSourceStatus.NEEDS_AUTH
        )

    @property
    def statuses(self) -> dict[str, str]:
        return {
            source.name: source.status.value
            for source in self.sources
            if source.kind is MCPSourceKind.SERVER
        }


class SessionLogSummary(ProtocolModel):
    enabled: bool
    session_id: str | None = None
    persisted: bool = False
    path: str | None = None
    title: str | None = None
    needs_initial_auto_title: bool = False


class PendingEffectState(ProtocolModel):
    status: Literal["pending"] = "pending"


class RunningEffectState(ProtocolModel):
    status: Literal["running"] = "running"
    output_text: str = ""


class BlockedEffectState(ProtocolModel):
    status: Literal["blocked"] = "blocked"
    callback_id: str
    output_text: str = ""


class CompletedEffectState(ProtocolModel):
    status: Literal["completed"] = "completed"
    output: JsonValue = None
    output_text: str = ""
    duration_ms: float = 0.0
    display: EffectResultDisplay
    decision: Literal["execute", "skip"] | None = None
    approval_type: Literal["always", "never", "ask"] | None = None
    approval_source: Literal["config", "smart", "user", "bypass", "never"] | None = None


class FailedEffectState(ProtocolModel):
    status: Literal["failed"] = "failed"
    error: PublicError
    output: JsonValue = None
    output_text: str = ""
    duration_ms: float = 0.0
    display: EffectResultDisplay
    decision: Literal["execute", "skip"] | None = None
    approval_type: Literal["always", "never", "ask"] | None = None
    approval_source: Literal["config", "smart", "user", "bypass", "never"] | None = None


class CancelledEffectState(ProtocolModel):
    status: Literal["cancelled"] = "cancelled"
    reason: str
    output_text: str = ""
    duration_ms: float = 0.0
    display: EffectResultDisplay | None = None
    decision: Literal["execute", "skip"] | None = None
    approval_type: Literal["always", "never", "ask"] | None = None
    approval_source: Literal["config", "smart", "user", "bypass", "never"] | None = None


class SkippedEffectState(ProtocolModel):
    status: Literal["skipped"] = "skipped"
    reason: str
    display: EffectResultDisplay
    decision: Literal["execute", "skip"] | None = None
    approval_type: Literal["always", "never", "ask"] | None = None
    approval_source: Literal["config", "smart", "user", "bypass", "never"] | None = None


EffectState = Annotated[
    PendingEffectState
    | RunningEffectState
    | BlockedEffectState
    | CompletedEffectState
    | FailedEffectState
    | CancelledEffectState
    | SkippedEffectState,
    Field(discriminator="status"),
]


class OpenCallbackState(ProtocolModel):
    status: Literal["open"] = "open"


class AnsweredCallbackState(ProtocolModel):
    status: Literal["answered"] = "answered"
    output: CallbackOutput


class CancelledCallbackState(ProtocolModel):
    status: Literal["cancelled"] = "cancelled"
    reason: str


class ExpiredCallbackState(ProtocolModel):
    status: Literal["expired"] = "expired"
    reason: str


CallbackState = Annotated[
    OpenCallbackState
    | AnsweredCallbackState
    | CancelledCallbackState
    | ExpiredCallbackState,
    Field(discriminator="status"),
]


class _PublicHistoryEntryBase(ProtocolModel):
    id: str
    session_id: str
    turn_id: str | None = None
    input_entry_id: str | None = None
    created_at: int
    updated_at: int
    generation_status: PublicEntryGenerationStatus
    related_entry_id: str | None = None


type PublicMessageSource = Literal["turn_start", "turn_steer", "harness"]


class CommittedGenerationOutcome(ProtocolModel):
    type: Literal["committed"] = "committed"


class DiscardedGenerationOutcome(ProtocolModel):
    type: Literal["discarded"] = "discarded"
    # Any string, not the Harness's current set: an app-server must not reject
    # an entry over a cause a newer Harness added.
    cause: str


# Whether completed assistant output was kept or discarded, and why. Unset while
# the entry is generating and on entries a Harness does not settle.
type GenerationOutcome = Annotated[
    CommittedGenerationOutcome | DiscardedGenerationOutcome, Field(discriminator="type")
]


class PublicMessageEntry(_PublicHistoryEntryBase):
    type: Literal["message"] = "message"
    role: Literal["system", "user", "assistant"]
    content: list[ContentBlock]
    source: PublicMessageSource | None = None
    user_display_content: UserDisplayContent | None = None
    outcome: GenerationOutcome | None = None

    @property
    def text(self) -> str:
        return "\n\n".join(
            block.text for block in self.content if isinstance(block, TextContentBlock)
        )

    @property
    def images(self) -> list[ImageAttachment]:
        return [
            block.attachment
            for block in self.content
            if isinstance(block, ImageContentBlock)
        ]


class PublicReasoningEntry(_PublicHistoryEntryBase):
    type: Literal["reasoning"] = "reasoning"
    text: str
    summary: list[str] = Field(default_factory=list)
    outcome: GenerationOutcome | None = None


class PublicEffectEntry(_PublicHistoryEntryBase):
    type: Literal["effect"] = "effect"
    title: str
    detail: EffectDetail
    state: EffectState
    # The model's ID for this call, which a hook notice names in ``toolCallId``
    # (the entry's own ID comes from the Runtime's action). Absent when unknown.
    tool_call_id: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class PublicCallbackEntry(_PublicHistoryEntryBase):
    type: Literal["callback"] = "callback"
    callback_id: str
    title: str
    detail: CallbackDetail
    state: CallbackState


class HookScope(StrEnum):
    POST_AGENT = auto()
    PRE_TOOL = auto()
    POST_TOOL = auto()
    PRE_AGENT = auto()
    PRE_LLM = auto()
    POST_LLM = auto()


class HookSeverity(StrEnum):
    OK = auto()
    WARNING = auto()
    ERROR = auto()


class HookNoticeDetail(ProtocolModel):
    kind: Literal[
        "hook_run_started", "hook_run_completed", "hook_started", "hook_completed"
    ]
    scope: HookScope = HookScope.POST_AGENT
    tool_name: str | None = None
    tool_call_id: str | None = None
    hook_name: str | None = None
    status: HookSeverity | None = None
    content: str | None = None


class AgentChangedNoticeDetail(ProtocolModel):
    kind: Literal["agent_changed"] = "agent_changed"
    agent_name: str


class SessionTitleUpdatedNoticeDetail(ProtocolModel):
    kind: Literal["session_title_updated"] = "session_title_updated"
    title: str


class WaitingForInputNoticeDetail(ProtocolModel):
    kind: Literal["waiting_for_input"] = "waiting_for_input"
    task_id: str
    label: str | None = None
    predefined_answers: list[str] | None = None


class ScheduledLoopFiredNoticeDetail(ProtocolModel):
    kind: Literal["scheduled_loop_fired"] = "scheduled_loop_fired"
    loop_id: str


type GoalNoticeEvent = Literal[
    # The user's actions.
    "set",
    "edited",
    "paused",
    "resumed",
    "cleared",
    # An automatic turn working on the goal.
    "continued",
    # The goal stopped on its own, or the user interrupted it.
    "completed",
    "blocked",
    "budget_limited",
    "usage_limited",
    "interrupted",
]


class GoalModelCost(ProtocolModel):
    """One model's share of a goal's estimated cost."""

    # The model's display name, else its alias.
    model: str
    # None when the model has no configured rates: its usage is not counted.
    amount_usd: float | None = None


class GoalCost(ProtocolModel):
    """A goal's estimated cost, from the configured rates of the models it used.

    Only present once a model with configured rates was used: a goal that only
    used unpriced models has no cost rather than a misleading $0.
    """

    amount_usd: float
    # Some model used has no configured rates: its usage is not counted.
    is_partial: bool = False
    # Every model used, priced or not, in first-used order.
    models: list[GoalModelCost] = Field(default_factory=list)


class GoalNoticeDetail(ProtocolModel):
    """A goal event the transcript shows where it happened."""

    kind: Literal["goal"] = "goal"
    event: GoalNoticeEvent
    goal_id: str
    # The objective, on ``set`` and on an ``edited`` that changed it.
    objective: str | None = None
    status: GoalStatus
    status_reason: GoalStatusReason | None = None
    # The continuation's number, on ``continued``.
    continuation: int | None = None
    tokens_used: int = 0
    token_budget: int | None = None
    time_used_seconds: int = 0
    # On ``blocked``: why the goal was blocked and what to do next, bounded;
    # the failed turn's error for ``turn_failed``. Clients show a blocked
    # notice's reason only when this is set.
    error: str | None = None
    # The turn whose tool call set the goal, on a ``set`` the model made. The
    # notice entry itself stays without a turn, placed by its time; the user's
    # own changes name no turn.
    turn_id: str | None = None
    # On the goal's first ``continued``: ``session/rewind`` can take the
    # goal's ``set`` notice, to go back to before the goal.
    starts_goal: bool | None = None
    # The goal's estimated cost at this point, when it has one.
    cost: GoalCost | None = Field(default=None, exclude_if=lambda value: value is None)
    cost_budget_usd: float | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # As in ``PublicGoal``, at this point.
    reached_budget: GoalBudget | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class UnreadableEntryNoticeDetail(ProtocolModel):
    """Stands in for a history entry the app server could not project, under
    its ID, so the rest of the Session still reads.
    """

    kind: Literal["unreadable_entry"] = "unreadable_entry"
    entry_type: str | None = None


NoticeDetail = Annotated[
    HookNoticeDetail
    | AgentChangedNoticeDetail
    | SessionTitleUpdatedNoticeDetail
    | WaitingForInputNoticeDetail
    | ScheduledLoopFiredNoticeDetail
    | GoalNoticeDetail
    | UnreadableEntryNoticeDetail,
    Field(discriminator="kind"),
]


class PublicCheckpointEntry(_PublicHistoryEntryBase):
    type: Literal["checkpoint"] = "checkpoint"
    kind: str
    message: str | None = None
    details: JsonValue = None


class PublicNoticeEntry(_PublicHistoryEntryBase):
    type: Literal["notice"] = "notice"
    level: Literal["info", "warning", "error"]
    message: str
    detail: NoticeDetail


type AgentResultOutcome = Literal["completed", "failed", "cancelled"]


class PublicAgentResultEntry(_PublicHistoryEntryBase):
    """How one Turn of a subagent ended, as its parent's model receives it."""

    type: Literal["agent_result"] = "agent_result"
    # The subagent's path in its session tree, such as `/root/researcher`.
    agent_path: str
    # None when the runtime does not name the subagent's session.
    child_session_id: str | None = None
    outcome: AgentResultOutcome
    # The error of a failed Turn, or the reason a cancelled one stopped.
    message: str | None = None
    # The subagent's last answer: its result, or what it wrote before it stopped.
    output: str | None = None


PublicHistoryEntry = Annotated[
    PublicMessageEntry
    | PublicReasoningEntry
    | PublicEffectEntry
    | PublicCallbackEntry
    | PublicCheckpointEntry
    | PublicNoticeEntry
    | PublicAgentResultEntry,
    Field(discriminator="type"),
]


@cache
def _public_history_entry_adapter() -> TypeAdapter[PublicHistoryEntry]:
    return TypeAdapter(PublicHistoryEntry)


def validate_history_entry(value: object) -> PublicHistoryEntry:
    return _public_history_entry_adapter().validate_python(
        value, by_alias=True, by_name=False
    )


class HistoryCursor(ProtocolModel):
    before: str | None = None
    after: str | None = None


class PublicHistoryPage(ProtocolModel):
    entries: list[PublicHistoryEntry] = Field(default_factory=list)
    cursor: HistoryCursor = Field(default_factory=HistoryCursor)
    range: Literal["latest", "page"] = "latest"


class IdleSessionStatus(ProtocolModel):
    type: Literal["idle"] = "idle"


class RunningSessionStatus(ProtocolModel):
    type: Literal["running"] = "running"
    active_turn_id: str


class BlockedSessionStatus(ProtocolModel):
    type: Literal["blocked"] = "blocked"
    active_turn_id: str
    callback_id: str
    reason: str


class FailedSessionStatus(ProtocolModel):
    type: Literal["failed"] = "failed"
    message: str


class ArchivedSessionStatus(ProtocolModel):
    type: Literal["archived"] = "archived"


PublicSessionStatus = Annotated[
    IdleSessionStatus
    | RunningSessionStatus
    | BlockedSessionStatus
    | FailedSessionStatus
    | ArchivedSessionStatus,
    Field(discriminator="type"),
]


class PublicSessionWorktree(ProtocolModel):
    """The managed worktree a session runs in, as the session state reports it.

    Carried on ``PublicSession`` so a client learns the move the moment the
    session does, without waiting for the deferred first turn's transcript
    effect: a session opened and quit without a prompt still knows its
    worktree, which is what an exit cleanup prompt needs.
    """

    name: str
    branch: str
    path: str
    # Whether the run that moved the session created the worktree; reused
    # ones are never auto-cleaned.
    created: bool


class PublicSessionProject(ProtocolModel):
    """The project stamp in a session's metadata; ``id`` is None for ``none``."""

    kind: Literal["local", "cloud", "none"]
    id: str | None = None


# Why this app server shows a session it will not run: a newer build keeps it
# in a store layout this one only reads.
type ReadOnlyReason = Literal["store_requires_newer_writer"]


class PublicSession(ProtocolModel):
    id: str
    root_session_id: str | None = None
    parent_session_id: str | None = None
    started_by_session_id: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # The session that started this one, attached (as `started_by_session_id`)
    # or detached.
    spawned_by_session_id: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # A turn another session started ended or was cut short, and the reply
    # to it is still unsent: a client resumes the session to send it.
    owes_reply: bool = Field(default=False, exclude_if=lambda value: not value)
    # Turns turn/retry re-ran: their error is answered by the retry.
    retried_turn_ids: list[str] = Field(
        default_factory=list, exclude_if=lambda value: not value
    )
    awaiting_answer: bool = Field(default=False, exclude_if=lambda value: not value)
    title: str | None = None
    preview: str = ""
    status: PublicSessionStatus
    created_at: int
    updated_at: int
    bumped_at: int | None = None
    pinned_at: int | None = None
    archived_at: int | None = None
    is_unseen: bool = False
    cwd: str | None = None
    # The main checkout of the git repository holding ``cwd``, a linked
    # worktree's included; set by `session/list`, omitted outside a repository
    # so old clients and old servers keep working (ADR 0014).
    repository_root: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # The checkout holding ``cwd``: ``repository_root`` itself, or the linked
    # worktree; recorded with ``repository_root``, omitted when unknown.
    checkout_root: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # ``cwd`` is gone from disk, such as a removed worktree; set by
    # `session/list`, omitted otherwise (ADR 0014).
    cwd_missing: bool = Field(default=False, exclude_if=lambda value: not value)
    workspace_roots: list[str] = Field(default_factory=list)
    # The managed worktree the session runs in, when it does; the additive
    # default keeps old clients and old servers working (ADR 0014).
    worktree: PublicSessionWorktree | None = None
    # What this session runs; ``None`` follows the current default.
    model: str | None = None
    reasoning_effort: str | None = None
    agent: AgentSummary | None = None
    approval_policy: ApprovalPolicySummary | None = None
    token_usage: TokenUsage | None = None
    context_usage: TokenUsage | None = None
    harness: Literal["legacy", "unified"] | None = None
    # Scheduled loops persisted for this session. The additive default keeps
    # old clients and old servers working (ADR 0014).
    loops: list[ScheduledLoop] = Field(default_factory=list)
    # The session's durable goal, if any. Omitted while unset so old clients
    # and old servers keep working (ADR 0014).
    goal: PublicGoal | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # None while unstamped. A listing stamps an unstamped session whose folder is
    # a local project's.
    project: PublicSessionProject | None = None
    # Set when the session can be read and forked here but takes no turn;
    # omitted otherwise so old clients and old servers keep working (ADR 0014).
    read_only_reason: ReadOnlyReason | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # What the session supports, whichever runtime runs it. Carried by the
    # states a session is opened or read with, not by listing rows; omitted
    # otherwise so old clients and old servers keep working (ADR 0014): a client
    # without it gates nothing and lets the server refuse.
    capabilities: SessionCapabilities | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def _default_bumped_at(self) -> Self:
        # A session that has not started a user turn yet ranks by its creation.
        # Clients that each picked their own fallback ranked it differently
        # depending on the endpoint that answered, so the session moved.
        if self.bumped_at is None:
            self.bumped_at = self.created_at
        return self


# The model a child's agent type declares, with the thinking level fitted to it.
class PublicChildModel(ProtocolModel):
    display_name: str
    thinking: ThinkingLevel


class PublicChildSession(ProtocolModel):
    id: str
    name: str
    agent_type: str
    # The child's path in its session tree, such as `/root/researcher`; None
    # until the spawn has named the child.
    agent_path: str | None = None
    # The model its agent type declares, as configured now; None runs on the session's.
    model: PublicChildModel | None = None
    status: PublicSessionStatus
    token_usage: TokenUsage = Field(default_factory=TokenUsage)
    context_usage: TokenUsage | None = None
    created_at: int
    updated_at: int


class PublicQueuedTurn(ProtocolModel):
    id: str
    created_at: int
    entries: list[TurnInputEntry] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_entries(self) -> Self:
        validate_turn_input_entries(self.entries)
        return self


TURN_QUEUE_MAX_ITEMS = 32


class PublicTurnQueueEditState(ProtocolModel):
    queue_item_id: str


class PublicTurnQueue(ProtocolModel):
    items: list[PublicQueuedTurn] = Field(default_factory=list)
    paused: bool = False
    max_items: int = Field(default=TURN_QUEUE_MAX_ITEMS, ge=1, strict=True)
    editing: PublicTurnQueueEditState | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


BudgetStopReason = Literal["token_limit", "price_limit"]


class PublicTurn(ProtocolModel):
    id: str
    session_id: str
    status: PublicTurnStatus
    input_entry_id: str | None = None
    started_at: int
    completed_at: int | None = None
    error: PublicError | None = None
    stop_reason: PublicTurnStopReason | None = None
    # Set only on an ``interrupted`` turn that a cumulative completion budget
    # stopped before its next completion; any other interruption leaves it out.
    budget_stop_reason: BudgetStopReason | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    queue_item_id: str | None = None
    # Why a hook ended the Turn without the model's answer (pre_agent, pre_llm):
    # the hook's reason, empty when it gave none.
    skip_reason: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # Why a hook rejected the Turn's answer (strict post_llm).
    reject_reason: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # The text of the answer that ended a completed Turn, as the runtime reports
    # it: a draft a hook sent back for a retry is never it. Set only when the
    # runtime reports one, so a reader falls back to the history without it.
    final_answer: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    retryable: bool = False

    @model_validator(mode="after")
    def _derive_retryable(self) -> Self:
        self.retryable = turn_retryable(self)
        return self


# Keep in sync with RETRYABLE_ERROR_CODES in cli-rust/src/event_handler.rs.
_RETRYABLE_ERROR_CODES: frozenset[str] = frozenset({
    TurnErrorCode.BACKEND_ERROR,
    TurnErrorCode.RATE_LIMIT,
    TurnErrorCode.RESPONSE_TOO_LONG,
    TurnErrorCode.INCOMPLETE_STREAM,
})


def turn_retryable(turn: PublicTurn | None) -> bool:
    if turn is None:
        return False
    if turn.status is PublicTurnStatus.INTERRUPTED:
        return True
    return (
        turn.status is PublicTurnStatus.FAILED
        and turn.error is not None
        and turn.error.code in _RETRYABLE_ERROR_CODES
    )


def turn_stop(turn: PublicTurn | None) -> TurnStop | None:
    if turn is None:
        return None
    if turn.status is PublicTurnStatus.INTERRUPTED:
        return TurnStop.INTERRUPTED
    match turn.stop_reason:
        case PublicTurnStopReason.LIMIT:
            return TurnStop.LIMIT
        case PublicTurnStopReason.LENGTH:
            return TurnStop.LENGTH
        case None:
            return None


class PublicBackgroundProcess(ProtocolModel):
    process_id: str
    command: str
    description: str | None = None
    # Mirrors the independently versioned Harness PublicBackgroundProcess status.
    status: Literal["running", "completed", "failed", "stopped", "orphaned"]
    exit_code: int | None = None
    created_at: str


class ImportJobStatus(StrEnum):
    QUEUED = auto()
    RUNNING = auto()
    COMPLETED = auto()
    FAILED = auto()


class ImportHarness(StrEnum):
    CLAUDE = auto()


class ImportHarnessDiscovery(ProtocolModel):
    harness: ImportHarness
    project_count: int = Field(ge=0, strict=True)
    session_count: int = Field(ge=0, strict=True)


class ImportSkipReason(StrEnum):
    FOLDER_MISSING = auto()
    UNREADABLE = auto()


class ImportSkippedSession(ProtocolModel):
    source_session_id: str
    source_cwd: str
    reason: ImportSkipReason


class ImportHarnessResult(ProtocolModel):
    harness: ImportHarness
    imported_session_count: int = Field(ge=0, strict=True)
    skipped_sessions: list[ImportSkippedSession]


class ImportJob(ProtocolModel):
    id: str
    status: ImportJobStatus
    message: str | None = None
    created_at: int
    updated_at: int
    # Set once the job completes.
    results: list[ImportHarnessResult] | None = None


class PublicSessionState(ProtocolModel):
    format: Literal["vibe.public-session-state/v1"] = "vibe.public-session-state/v1"
    event_id: int = Field(ge=0, strict=True)
    session: PublicSession
    is_quiescent: bool | None = None
    history: list[PublicHistoryEntry] | None = None
    history_before_cursor: str | None = None
    turns: list[PublicTurn] | None = None
    active_callbacks: list[PublicCallbackEntry] = Field(default_factory=list)
    child_sessions: list[PublicChildSession] = Field(default_factory=list)
    background_processes: list[PublicBackgroundProcess] = Field(default_factory=list)
    turn_queue: PublicTurnQueue = Field(default_factory=PublicTurnQueue)
    retrying: PublicRetryState | None = None

    @property
    def latest_turn(self) -> PublicTurn | None:
        if not self.turns:
            return None
        return self.turns[-1]


class JsonPatchOperation(ProtocolModel):
    op: Literal["add", "append", "replace", "remove", "test"]
    path: str
    value: JsonValue = None


class ScheduledLoop(ProtocolModel):
    id: str
    prompt: str
    interval_seconds: int | None = None
    cron: str | None = Field(default=None, exclude_if=lambda value: value is None)
    next_fire_at: float
    paused: bool = False


class GoalStatus(StrEnum):
    ACTIVE = auto()
    PAUSED = auto()
    BLOCKED = auto()
    COMPLETE = auto()
    BUDGET_LIMITED = auto()
    USAGE_LIMITED = auto()


class GoalBudget(StrEnum):
    """The budget that stopped a ``budget_limited`` goal."""

    TOKEN = auto()
    COST = auto()


class GoalStatusReason(StrEnum):
    """Why a goal left ``active``; ``None`` on a goal the user set active."""

    USER = auto()
    INTERRUPTED = auto()
    SUSPENDED = auto()
    MODEL = auto()
    NO_PROGRESS = auto()
    TOOL_FAILURES = auto()
    TURN_FAILED = auto()


class PublicGoal(ProtocolModel):
    goal_id: str
    # Bumped on every change, for compare-and-swap.
    revision: int
    # Bumped only when the objective text changes.
    objective_revision: int
    objective: str
    status: GoalStatus
    status_reason: GoalStatusReason | None = None
    token_budget: int | None = None
    tokens_used: int = 0
    time_used_seconds: int = 0
    created_at: int
    updated_at: int
    # Estimated from the configured rates of the models the goal used; omitted
    # until one of them has rates.
    cost: GoalCost | None = Field(default=None, exclude_if=lambda value: value is None)
    # The spend limit in US dollars, checked against ``cost``; omitted when unset.
    cost_budget_usd: float | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # On a ``budget_limited`` goal, the budget that stopped it, recorded when
    # it stopped: the token budget when it reached both. Omitted otherwise.
    reached_budget: GoalBudget | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
