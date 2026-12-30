from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum
import hashlib
import logging
from pathlib import Path
import secrets
import tempfile
import time
from typing import Literal, Protocol

from mistralai_vibe_local_harness._native import process_tools_timeout_advice
from mistralai_vibe_local_harness.protocol import (
    RustAcceptCandidate,
    RustAction,
    RustCompletionFailedEvent,
    RustCompletionHookAccept,
    RustCompletionHookInput,
    RustCompletionHookOutput,
    RustCompletionHookReject,
    RustCompletionHookRetry,
    RustCompletionSucceededEvent,
    RustContentBlock,
    RustEvent,
    RustExternalToolCall,
    RustFailTurnEvent,
    RustFilesystemAction,
    RustFilesystemFailedEvent,
    RustFilesystemSucceededEvent,
    RustFilesystemWriteResult,
    RustHarnessHookBinding,
    RustHookCallActionBase,
    RustHookCompletedEvent,
    RustHookContinue,
    RustHookFailedEvent,
    RustHookSkip,
    RustHookToolCall,
    RustLLMCallAction,
    RustMessage,
    RustModelMessageAppend,
    RustModelMessageReplace,
    RustModelToolCatalogKeep,
    RustModelToolCatalogReplace,
    RustPostAgentTurnHookAction,
    RustPostAgentTurnHookResult,
    RustPostLlmCallHookAction,
    RustPostLlmCallHookResult,
    RustPostToolCallHookAction,
    RustPostToolCallHookInput,
    RustPostToolCallHookResult,
    RustPostToolCallOutput,
    RustPreAgentTurnContinue,
    RustPreAgentTurnHookAction,
    RustPreAgentTurnHookInput,
    RustPreAgentTurnHookResult,
    RustPreLlmCallHookAction,
    RustPreLlmCallHookResult,
    RustPreToolCallContinue,
    RustPreToolCallHookAction,
    RustPreToolCallHookInput,
    RustPreToolCallHookResult,
    RustProtocolError,
    RustProvidedToolCall,
    RustProvidedToolCallAction,
    RustReplaceAssistantContent,
    RustRuntimeBuiltinToolCall,
    RustRuntimeBuiltinToolCallAction,
    RustTextContentBlock,
    RustToolFailedEvent,
    RustToolFailureResult,
)
from mistralai_vibe_local_harness.session_protocol import JsonObject
from mistralai_vibe_local_harness.vibe import _genai_spans as genai_spans
from mistralai_vibe_local_harness.vibe._approval_records import PostToolApprovalView
from mistralai_vibe_local_harness.vibe._completion import (
    _request_config,
    execute_completion,
    request_route,
)
from mistralai_vibe_local_harness.vibe._file_tools import execute_file_tool
from mistralai_vibe_local_harness.vibe._hook_matcher import qualified_tool_name
from mistralai_vibe_local_harness.vibe._mcp_apps import MCPAppToolDenied
from mistralai_vibe_local_harness.vibe._oversized_results import saved_if_oversized
from mistralai_vibe_local_harness.vibe._paths import PRIVATE_DIRECTORY_MODE, is_windows
from mistralai_vibe_local_harness.vibe._permissions import (
    ALWAYS_ASK,
    PermissionOutcome,
    approval_mode,
)
from mistralai_vibe_local_harness.vibe._projection import public_notice_entry
from mistralai_vibe_local_harness.vibe._protected_paths import (
    _WRITE_TOOLS,
    protected_target,
    protected_write_reason,
)
from mistralai_vibe_local_harness.vibe._request_origin import (
    JudgedRequest,
    RequestInForce,
    conversation_facts,
    judged_request,
)
from mistralai_vibe_local_harness.vibe._request_size import ToolCatalogue
from mistralai_vibe_local_harness.vibe._runtime import (
    USER_QUESTION_GROUP,
    USER_QUESTION_TOOL,
    ActionExecutor,
)
from mistralai_vibe_local_harness.vibe._runtime_config import (
    CompletionDeltaSink,
    ImageLimitRefusalSink,
    LocalRuntimeAdapterConfig,
    ProviderRetrySink,
    RequestImages,
    ToolApprovalMode,
    ToolOutputSink,
    request_images,
)
from mistralai_vibe_local_harness.vibe._sandbox import (
    SANDBOX_UNAVAILABLE_CODE,
    SandboxUnavailableError,
)
from mistralai_vibe_local_harness.vibe._saved_outputs import (
    SavedOutputs,
    build_saved_outputs,
)
from mistralai_vibe_local_harness.vibe._session_metadata import SessionMetadata
from mistralai_vibe_local_harness.vibe._shell_tools import (
    ShellSession,
    execute_shell_tool,
)
from mistralai_vibe_local_harness.vibe._shown_context import show_context
from mistralai_vibe_local_harness.vibe._skill_tools import execute_skill_tool
from mistralai_vibe_local_harness.vibe._smart_approve import (
    CLASSIFIER_PROMPT_VERSION,
    DEFAULT_SMART_APPROVE_MODEL,
    ClassificationTier,
    ClassificationVerdict,
    ClassifierFactory,
    RiskClassificationResult,
    build_classification_request,
    classified_arguments,
    classify_tool_call,
    project_checkouts,
)
from mistralai_vibe_local_harness.vibe._storage import (
    ApprovalDecisionV1,
    ApprovalRecordV1,
)
from mistralai_vibe_local_harness.vibe._tool_policy import (
    ToolPolicy,
    ToolPolicyAllow,
    ToolPolicyAskUser,
    ToolPolicyCall,
    ToolPolicyDecision,
    ToolPolicyDeny,
    ToolPolicyRules,
    ToolPolicySettlement,
    call_key,
)

logger = logging.getLogger(__name__)


class ApprovalGrant(StrEnum):
    """How a human resolved an approval request.

    The values match the app-server decision types so the session layer hands a
    resolution straight through. The runtime treats every approval as covering
    this call only, and reports ``SESSION``/``ALWAYS`` as the user gave them. The
    app server owns memory: it keeps what such an answer covers and reports it
    through the permission resolver (``PermissionOutcome.call_remembered_by``).
    """

    ONCE = "approve"
    SESSION = "approve_for_session"
    ALWAYS = "approve_permanently"
    DENY = "deny"

    @property
    def approved(self) -> bool:
        return self is not ApprovalGrant.DENY

    @property
    def remembered(self) -> bool:
        return self in {ApprovalGrant.SESSION, ApprovalGrant.ALWAYS}


@dataclass(frozen=True, slots=True)
class ApprovalDenial:
    """A human's deny that says why.

    ``reason`` replaces the denied call's result and error message; a deny
    without one is ``ApprovalGrant.DENY``. A blank reason is refused, since it
    would replace the Runtime's denial text with nothing readable.
    """

    reason: str

    def __post_init__(self) -> None:
        if not self.reason.strip():
            raise ValueError("an approval denial reason must not be blank")

    @property
    def value(self) -> str:
        return ApprovalGrant.DENY.value

    @property
    def approved(self) -> bool:
        return False

    @property
    def remembered(self) -> bool:
        return False


type ApprovalAnswer = ApprovalGrant | ApprovalDenial


def denial_message(answer: ApprovalAnswer, default: str) -> str:
    """The error message of a call ``answer`` denied: its reason, else ``default``."""
    return answer.reason if isinstance(answer, ApprovalDenial) else default


# A tool call the approval/classify gates act on: a Runtime builtin or a provided/MCP
# tool. Both carry the ids and a ``call`` the classifier and approval dialog read.
type GatedToolAction = RustRuntimeBuiltinToolCallAction | RustProvidedToolCallAction


def gated_tool_name(action: GatedToolAction) -> str:
    if isinstance(action, RustProvidedToolCallAction):
        return f"{action.call.group_name}.{action.call.tool_name}"
    return action.call.name


type ApprovalGate = Literal["classify", "guard", "ask", "hook"]


class ApprovalRequester(Protocol):
    """Ask the user about one gated call.

    ``reason`` says why it is asked (smart approve's risk reason) and is None for
    the static per-tool gate. ``can_remember`` is False for a call the gate asks
    about every time: the prompt then offers no answer that outlives the call.
    ``gate`` names what asked: smart approve's classifier, the static gate, or a
    hook.
    """

    def __call__(
        self,
        action: GatedToolAction,
        reason: str | None,
        required: tuple[JsonObject, ...],
        /,
        *,
        can_remember: bool,
        gate: ApprovalGate,
    ) -> Awaitable[ApprovalAnswer]: ...


type HookApprovalCallback = Callable[[RustHookToolCall, str | None], Awaitable[bool]]

# Smart approve publishes one classification event per gated call onto the session
# event stream; the app-server intercepts it and forwards it to product analytics.
# It is a telemetry side-channel: it never changes the tool outcome.
type ClassificationSink = Callable[[JsonObject], None]

CLASSIFICATION_EVENT_TYPE = "tool_classification"

# The gate publishes one event per call it decides, naming why the call ran, was
# blocked or reached the user; the app-server forwards it to product analytics.
# Like a classification, it never changes the tool outcome.
type GateSink = Callable[[JsonObject], None]
# Names the history entry a tool call reports under, from its action and turn IDs.
type EffectEntryIdOf = Callable[[str, str], str]

GATE_EVENT_TYPE = "tool_gate"

type PromptSource = Literal[
    "classifier_prompt",
    "classifier_error",
    "deny_streak",
    "repeat_of_denied",
    "protected_path_guard",
    "outside_roots_write",
    "unplaced_write",
    "risky_push",
    "skipped_hooks",
    "secret_file_dump",
    "plain_ask",
    "hook",
]
type AutoRunReason = Literal["allowlist", "session_grant_matched", "classifier_allow"]
type ApprovalReason = (
    PromptSource
    | AutoRunReason
    | Literal["classifier_deny", "policy_deny", "headless_deny"]
)


@dataclass(frozen=True, slots=True)
class HookNoticeData:
    """A user hook's activity, projected to a ``notice`` history entry."""

    kind: str
    scope: str
    # The Turn the hook ran in. A pre_agent hook runs before its Turn's user
    # message is recorded, so its notices come first but name that Turn.
    turn_id: str | None
    tool_call_id: str | None = None
    tool_name: str | None = None
    hook_name: str | None = None
    status: str | None = None
    content: str | None = None


type HookNoticeEmitter = Callable[[HookNoticeData], Awaitable[None]]

# A pre_tool_call hook can annotate why it let a call through (e.g. smart approve's
# auto-approval reason); the note rides the tool's result _meta to the UI, keyed by the
# firing action's id. It never enters the model-visible result.
type ApprovalNoteRecorder = Callable[[str, str], None]


@dataclass(frozen=True, slots=True)
class HookAgentIdentity:
    """The agent a turn hook action runs for, captured once per action."""

    # The agent configuration name (``LocalRuntimeAdapterConfig.active_agent``);
    # ``None`` when the embedder does not set it.
    name: str | None
    # A session the user drives (a root session or a fork), as opposed to a subagent.
    main: bool


@dataclass(frozen=True, slots=True)
class HookContext:
    """The Runtime-owned handle passed to a hook body."""

    config: LocalRuntimeAdapterConfig
    messages: tuple[RustMessage, ...]
    session_id: str = ""
    # The session's storage root, published to foreign hooks as ``transcript_path``:
    # the harness keeps a durable journal under it, which is what transcript-reading
    # and audit hooks key off on the legacy runtime.
    session_root: Path | None = None
    parent_session_id: str | None = None
    request_approval: HookApprovalCallback | None = None
    emit_hook_notice: HookNoticeEmitter | None = None
    record_approval_note: ApprovalNoteRecorder | None = None
    # Set for turn hooks (pre_agent_turn, post_agent_turn): the identity their
    # handlers were selected for, so the payload names the same agent the selection saw.
    agent: HookAgentIdentity | None = None
    # The Turn the action belongs to: turn hooks' payloads name it, and every hook's
    # notices are recorded in it.
    turn_id: str | None = None


# On a ``pre_tool_call`` ``continue``, ``effective_arguments`` is the full replacement the
# tool runs with, so a handler that leaves the call unchanged echoes the incoming arguments.
type PreToolCallHookHandler = Callable[
    [RustPreToolCallHookInput, HookContext], Awaitable[RustPreToolCallHookResult]
]
type PreAgentTurnHookHandler = Callable[
    [RustPreAgentTurnHookInput, HookContext], Awaitable[RustPreAgentTurnHookResult]
]
# post_tool_call handlers chain: each sees the prior handler's (possibly rewritten) result.
type PostToolCallHookHandler = Callable[
    [RustPostToolCallHookInput, HookContext], Awaitable[RustPostToolCallHookResult]
]
type PostAgentTurnHookHandler = Callable[
    [RustCompletionHookInput, HookContext], Awaitable[RustPostAgentTurnHookResult]
]
# pre_llm_call has no input: the context names the turn, the agent and the model.
type PreLlmCallHookHandler = Callable[
    [HookContext], Awaitable[RustPreLlmCallHookResult]
]
# post_llm_call sees every model response, tool calls included, before it is acted on.
# It shares post_agent_turn's result shape, so one accept-or-retry wrapper serves both.
type PostLlmCallHookHandler = Callable[
    [RustCompletionHookInput, HookContext], Awaitable[RustPostLlmCallHookResult]
]


def _select_every_agent(_identity: HookAgentIdentity) -> bool:
    return True


@dataclass(frozen=True, slots=True)
class AcceptOrRetryPostAgentHandler:
    """A post_agent_turn handler that only accepts the candidate unchanged or asks for
    a retry.

    A session streams its candidate ahead of such handlers (see
    ``streams_provisional_content``): nothing they return can replace text the user
    has already watched arrive. The promise is checked, not assumed: any other
    decision fails the hook rather than reaching the Core.

    ``selects`` decides whether the handler runs for the agent that finished its turn.
    The Core binds post_agent_turn hooks with an ``always`` selector, so the executor
    applies it before the run starts, the way ``ToolScopedHook.selects`` scopes tool
    hooks.
    """

    handler: PostAgentTurnHookHandler
    selects: Callable[[HookAgentIdentity], bool] = _select_every_agent
    # The hook's name, for a message that must name it; None for a builtin.
    name: str | None = None

    async def __call__(
        self, hook_input: RustCompletionHookInput, context: HookContext
    ) -> RustPostAgentTurnHookResult:
        result = await self.handler(hook_input, context)
        output = result.output
        if isinstance(output, RustCompletionHookRetry) or (
            isinstance(output, RustCompletionHookAccept)
            and isinstance(output.acceptance, RustAcceptCandidate)
        ):
            return result
        raise ValueError(
            "an accept-or-retry post_agent handler may only accept the candidate "
            "unchanged or ask for a retry"
        )


@dataclass(frozen=True, slots=True)
class AcceptOrRetryPostLlmHandler:
    """A post_llm_call handler that only accepts the response unchanged, asks for a
    retry, or rejects it (a strict hook that failed).

    Like ``AcceptOrRetryPostAgentHandler``, it never replaces text, so the response
    streams ahead of it: a retried or rejected draft is settled as discarded. Any
    other decision fails the hook rather than reaching the Core.
    """

    handler: PostLlmCallHookHandler
    selects: Callable[[HookAgentIdentity], bool] = _select_every_agent
    # The hook's name, for a message that must name it; None for a builtin.
    name: str | None = None

    async def __call__(
        self, hook_input: RustCompletionHookInput, context: HookContext
    ) -> RustPostLlmCallHookResult:
        result = await self.handler(hook_input, context)
        output = result.output
        if isinstance(output, RustCompletionHookRetry | RustCompletionHookReject) or (
            isinstance(output, RustCompletionHookAccept)
            and isinstance(output.acceptance, RustAcceptCandidate)
        ):
            return result
        raise ValueError(
            "an accept-or-retry post_llm handler may only accept the response "
            "unchanged, ask for a retry or reject it"
        )


@dataclass(frozen=True, slots=True)
class AgentScopedPreLlmHook:
    """A pre_llm_call handler that runs only for the agents its ``selects`` accepts.

    The point has no input, so the handler is called with the context alone.
    """

    run: PreLlmCallHookHandler
    selects: Callable[[HookAgentIdentity], bool] = _select_every_agent

    async def __call__(self, context: HookContext) -> RustPreLlmCallHookResult:
        return await self.run(context)


@dataclass(frozen=True, slots=True)
class AgentScopedHook[I, R]:
    """A turn hook that runs only for the agents its ``selects`` accepts.

    The Core binds turn hooks with an ``always`` selector, so the executor applies
    ``selects`` before the run starts, as for ``AcceptOrRetryPostAgentHandler``.
    """

    run: Callable[[I, HookContext], Awaitable[R]]
    selects: Callable[[HookAgentIdentity], bool] = _select_every_agent

    async def __call__(self, hook_input: I, context: HookContext) -> R:
        return await self.run(hook_input, context)


@dataclass(frozen=True, slots=True)
class ToolScopedHook[I, R]:
    # Tool points bind an ``always`` selector, so the Core dispatches every one of them on
    # every tool call and ``selects`` decides here (see ``_select_for_tool``). A handler
    # registered as a plain callable carries no ``match`` and always fires.
    run: Callable[[I, HookContext], Awaitable[R]]
    selects: Callable[[str], bool]

    async def __call__(self, hook_input: I, context: HookContext) -> R:
        return await self.run(hook_input, context)


# Bound post_agent retries per turn so a hook that always retries cannot wedge the turn;
# past the cap we force-accept.
_MAX_POST_AGENT_RETRIES = 3

# Smart approve deny-and-continue policy: a risky verdict the user did not ask for
# returns the reason to the model to self-correct rather than interrupting the human.
# It escalates instead when the action is user-authorized, on a repeat of a call
# already denied this session, or once a denial streak or per-turn total is hit.
# Both counters are per turn (ADR 0017); what carries across turns is the denied-key
# set, which is scoped to the action rather than to unrelated later work.
_SMART_DENY_CONSECUTIVE_LIMIT = 3
_SMART_DENY_TOTAL_LIMIT = 20
_SMART_DENY_CONTINUE_HINT = (
    " If a genuinely safer alternative exists, try it. If none does, repeat this "
    "action -- a repeat asks the user to confirm it, rather than being blocked again."
)

# Terminal outcome of a classified call, carried on the telemetry event. The
# ``escalated_*`` values are the ones that reached a human (the approval-rejection
# metric); ``escalated`` in the payload derives from this prefix.
_AUTO_APPROVED = "auto_approved"
_DENY_AND_CONTINUE = "deny_and_continue"
_ESCALATED_APPROVED = "escalated_approved"
_ESCALATED_DENIED = "escalated_denied"
_ESCALATED_HEADLESS_DENIED = "escalated_headless_denied"
# What the user reads when a bound ``tool_policy`` fails to decide a call.
_POLICY_FAILED_REASON = "This call could not be checked automatically."
_SETTLED_GRANTS: dict[ApprovalGrant, Literal["once", "session", "always"] | None] = {
    ApprovalGrant.ONCE: "once",
    ApprovalGrant.SESSION: "session",
    ApprovalGrant.ALWAYS: "always",
    ApprovalGrant.DENY: None,
}
# Process calls that only observe or revoke processes this session started
# under the ``process.start`` gate; the Host's resolver clears them by policy.
_PROCESS_UNGATED_BUILTINS = frozenset({
    "process.output",
    "process.list",
    "process.stop",
})


@dataclass(frozen=True, slots=True)
class HookHandlers:
    """Runtime hook bodies keyed by binding ID, grouped by hook point.

    Per-session isolation comes from which bindings the Core carries, not from which
    handlers the Runtime knows: a session whose Core has no matching binding never has its
    handlers consulted.
    """

    pre_tool_call: Mapping[str, PreToolCallHookHandler] = field(default_factory=dict)
    pre_agent_turn: Mapping[str, PreAgentTurnHookHandler] = field(default_factory=dict)
    post_tool_call: Mapping[str, PostToolCallHookHandler] = field(default_factory=dict)
    post_agent_turn: Mapping[str, PostAgentTurnHookHandler] = field(
        default_factory=dict
    )
    pre_llm_call: Mapping[str, PreLlmCallHookHandler] = field(default_factory=dict)
    post_llm_call: Mapping[str, PostLlmCallHookHandler] = field(default_factory=dict)


def merge_hook_handlers(builtins: HookHandlers, foreign: HookHandlers) -> HookHandlers:
    """Merge Host-global builtin handlers with a session's foreign (user) handlers.

    Builtin ids win on the defensive off-chance of a clash, so a user hook cannot shadow a
    policy builtin.
    """
    return HookHandlers(
        pre_tool_call={**foreign.pre_tool_call, **builtins.pre_tool_call},
        pre_agent_turn={**foreign.pre_agent_turn, **builtins.pre_agent_turn},
        post_tool_call={**foreign.post_tool_call, **builtins.post_tool_call},
        post_agent_turn={**foreign.post_agent_turn, **builtins.post_agent_turn},
        pre_llm_call={**foreign.pre_llm_call, **builtins.pre_llm_call},
        post_llm_call={**foreign.post_llm_call, **builtins.post_llm_call},
    )


# A session's hook handlers, its foreign binding ids, and the sinks its hook
# bindings allow, as ``configure_hooks`` takes them; see
# ``streams_provisional_content`` and ``streams_tool_output``.
type HookConfiguration = tuple[
    HookHandlers, frozenset[str], CompletionDeltaSink | None, ToolOutputSink | None
]


type PublicHistoryEntrySink = Callable[[list[JsonObject]], Awaitable[None]]


def foreign_binding_ids(handlers: HookHandlers) -> frozenset[str]:
    """Binding ids of user (foreign) hooks. Run-boundary notices fire only for these, so a
    builtin-only hook point never adds an empty hook container to the public history.
    """
    return (
        frozenset(handlers.pre_tool_call)
        | frozenset(handlers.pre_agent_turn)
        | frozenset(handlers.post_tool_call)
        | frozenset(handlers.post_agent_turn)
        | frozenset(handlers.pre_llm_call)
        | frozenset(handlers.post_llm_call)
    )


def has_hook_handlers(handlers: HookHandlers) -> bool:
    """Whether any hook point has at least one bound handler.

    Used to decide whether a session needs the local action executor even when it has no
    adapter config or provided-tool executor: a Host that only registers hook handlers
    still needs the executor installed for Core-selected hook actions to run.
    """
    return bool(
        handlers.pre_tool_call
        or handlers.pre_agent_turn
        or handlers.post_tool_call
        or handlers.post_agent_turn
        or handlers.pre_llm_call
        or handlers.post_llm_call
    )


def streams_provisional_content(
    handlers: HookHandlers, hook_bindings: Sequence[RustHarnessHookBinding]
) -> bool:
    """Whether a session may project completion content before the Core commits it.

    The candidate streams when every post-agent handler the session binds is an
    ``AcceptOrRetryPostAgentHandler`` and every post-llm one an
    ``AcceptOrRetryPostLlmHandler``: a retried or rejected draft is then settled as
    discarded. Any other handler may replace the candidate, for example to redact it,
    so binding one keeps the candidate private until it is accepted. ``handlers`` is the
    session's merged registry, so on a shared ID the handler that actually runs
    decides.

    Scoped to the bindings this session's Core actually carries, not to the registry:
    handlers are Host-global, so testing those alone would stop every session streaming
    as soon as one of them wants the hook.
    """

    def withholds(binding: RustHarnessHookBinding) -> bool:
        if binding.point == "post_agent_turn":
            handler: object = handlers.post_agent_turn.get(binding.id)
            return handler is not None and not isinstance(
                handler, AcceptOrRetryPostAgentHandler
            )
        if binding.point == "post_llm_call":
            handler = handlers.post_llm_call.get(binding.id)
            return handler is not None and not isinstance(
                handler, AcceptOrRetryPostLlmHandler
            )
        return False

    return not any(withholds(binding) for binding in hook_bindings)


def streams_tool_output(
    hook_bindings: Sequence[RustHarnessHookBinding], foreign_ids: frozenset[str]
) -> bool:
    """Whether a session may show a bash command's output while it runs.

    A user's ``post_tool_call`` hook may rewrite a call's result, for example
    to redact it, so a session whose Core carries such a binding shows only
    the result the hook returns, never the raw output on the way. Only foreign
    bindings, the user's own hooks (see ``foreign_binding_ids``), count: the
    Host's builtin ones are product code that adds to a result rather than
    hides it, and the Host binds some in every session. As in
    ``streams_provisional_content``, only the bindings this session's Core
    carries count.
    """
    return not any(
        binding.point == "post_tool_call" and binding.id in foreign_ids
        for binding in hook_bindings
    )


type ProvidedToolExecutor = Callable[[RustProvidedToolCallAction], Awaitable[RustEvent]]

# Called once per session with its id, so its executor can hold per-session state.
type ProvidedToolExecutorFactory = Callable[[str], ProvidedToolExecutor]

# One bar for a whole group, or one per tool name for a group whose tools do not
# share one. A name the mapping omits falls back to ``config.provided_tool_mode``.
type ProvidedToolApproval = ToolApprovalMode | Mapping[str, ToolApprovalMode]

# Never gated, whatever the configured mode: asking the user is the escalation
# channel itself, so gating it would mean an approval dialog just to ask. Per tool
# rather than per group, so it does not widen if ``ui`` gains a second tool.
_UNGATED_PROVIDED_TOOLS = frozenset({(USER_QUESTION_GROUP, USER_QUESTION_TOOL)})


def build_local_action_executor(  # noqa: PLR0913 - explicit executor dependencies
    config: LocalRuntimeAdapterConfig,
    request_approval: ApprovalRequester | None = None,
    provided_tool_executor: ProvidedToolExecutor | None = None,
    *,
    filesystem_root: Path | None = None,
    hook_handlers: HookHandlers | None = None,
    session_id: str = "",
    parent_session_id: str | None = None,
    main_session: bool = True,
    notice_sink: PublicHistoryEntrySink | None = None,
    foreign_binding_ids: frozenset[str] = frozenset(),
    classifier_factory: ClassifierFactory | None = None,
    classify_model: str = DEFAULT_SMART_APPROVE_MODEL,
    provided_tool_modes: Mapping[str, ProvidedToolApproval] | None = None,
    background_processes: bool = False,
    program_time_budget_ms: int | None = None,
) -> ActionExecutor:
    state = _LocalActionState(
        config,
        request_approval,
        provided_tool_executor,
        hook_handlers or HookHandlers(),
        session_id,
        filesystem_root=filesystem_root,
        parent_session_id=parent_session_id,
        main_session=main_session,
        foreign_binding_ids=foreign_binding_ids,
        classifier_factory=classifier_factory,
        classify_model=classify_model,
        provided_tool_modes=provided_tool_modes,
    )
    state.configure_background_processes(lambda: background_processes)
    state.configure_program_time_budget(lambda: program_time_budget_ms)
    if notice_sink is not None:
        state.bind_notice_sink(notice_sink)
    return state.execute


# Builtins that run a shell command, whose redirects the Host reads.
_SHELL_COMMAND_TOOLS = frozenset({"file_system.bash", "process.start"})
_REFUSAL_CHECKED_TOOLS = frozenset({*_SHELL_COMMAND_TOOLS, "process.write"})
# A shell call whose resolver failed: none of its writes could be placed.
_UNREAD_SHELL_WRITES = PermissionOutcome(
    decision="ask",
    unplaced_shell_writes=("files its redirects name (the command could not be read)",),
)


def _also(reason: str, guarded: str | None) -> str:
    """The classifier's reason, then a guard's that holds the call too."""
    if guarded is None or reason == guarded:
        return reason
    lead = reason.rstrip()
    if not lead.endswith((".", "!", "?")):
        lead += "."
    if guarded.startswith("This "):
        guarded = "t" + guarded[1:]
    return f"{lead} Also: {guarded}"


def _secret_dump_reason(tool_name: str, dump: str) -> str:
    """Why a call touching ``dump`` goes to the user."""
    text = _printable(dump)
    if tool_name in _FILE_READ_TOOLS:
        return f"This {text}."
    return f"This command {text}."


_FILE_READ_TOOLS = frozenset({"file_system.read_file"})


def _printable(value: object) -> str:
    """``value`` with control characters escaped.

    The name comes from the command, and is shown in the approval prompt: an
    escape sequence in it must not reach the terminal.
    """
    return "".join(
        char if char.isprintable() else char.encode("unicode_escape").decode("ascii")
        for char in str(value)
    )


# A write to one file here is asked about, and the answer may be remembered:
# the session grant is keyed on the exact call, so it covers that write alone.
_SESSION_GRANTABLE_VIBE_DIRECTORIES = ("skills", "agents")
_WRITE_TOOL = "file_system.write_file"


@dataclass(frozen=True, slots=True)
class _Guard:
    kind: PromptSource
    reason: str
    can_remember: bool = False


class _LocalActionState:
    def __init__(  # noqa: PLR0913 - explicit executor dependencies
        self,
        config: LocalRuntimeAdapterConfig,
        request_approval: ApprovalRequester | None,
        provided_tool_executor: ProvidedToolExecutor | None,
        hook_handlers: HookHandlers,
        session_id: str = "",
        *,
        filesystem_root: Path | None = None,
        parent_session_id: str | None = None,
        main_session: bool = True,
        foreign_binding_ids: frozenset[str] = frozenset(),
        classifier_factory: ClassifierFactory | None = None,
        classify_model: str = DEFAULT_SMART_APPROVE_MODEL,
        provided_tool_modes: Mapping[str, ProvidedToolApproval] | None = None,
        declared_tool_groups: Callable[[], frozenset[str]] = frozenset,
    ) -> None:
        self._config = config
        self._model_execution_sink: Callable[[RustLLMCallAction, str], None] | None = (
            None
        )
        self._request_approval = request_approval
        self._provided_tool_executor = provided_tool_executor
        # Frozen for the session: unlike ``tool_modes``, these do not follow an
        # ``apply_adapter_config`` mode switch.
        self._provided_tool_modes: Mapping[str, ProvidedToolApproval] = (
            provided_tool_modes or {}
        )
        # The groups a Session API client declared, read per call: a client can
        # declare others between Turns. They are gated at ``declared_tool_mode``.
        self._declared_tool_groups = declared_tool_groups
        self._hook_handlers = hook_handlers
        self._session_id = session_id
        # The shell's login profile runs once per session, not per command.
        self._shell_session = ShellSession(session_id or secrets.token_hex(8))
        # Whether background processes run in this Session now; see
        # ``configure_background_processes``.
        self._runs_background_processes: Callable[[], bool] = lambda: False
        self._program_time_budget_ms: Callable[[], int | None] = lambda: None
        # No limit known: the Mistral adapter keeps its 8-image fallback.
        self._image_limit: Callable[[str], int | None] = lambda _purpose: None
        self._parent_session_id = parent_session_id
        self._config = self._session_config(config)
        # A root or fork session, as opposed to a subagent; fixed for the session.
        self._main_session = main_session
        self._filesystem_root = (
            filesystem_root.expanduser().resolve()
            if filesystem_root is not None
            else None
        )
        self._saved_outputs = self._build_saved_outputs(config)
        # The path each file call was cleared for by the permission resolver
        # (main's out-of-workspace grant handoff), keyed by action id: actions
        # gate and run as concurrent tasks, so one shared slot would let one
        # gate erase what another had already been approved for.
        self._resolved_authorized_paths: dict[str, Path] = {}
        # One gate prompt at a time, and how many prompts of any kind have
        # ended, so a call that waited behind one knows its permissions may
        # have changed. See ``_gate_tool_call``.
        self._prompt_lock = asyncio.Lock()
        self._settled_prompts = 0
        self._foreign_binding_ids = foreign_binding_ids
        self._notice_sink: PublicHistoryEntrySink | None = None
        self._messages: list[RustMessage] = []
        # What Core admitted to the running Turn that the model has not seen
        # yet; the Session binds it (see ``bind_pending_model_input``).
        self._pending_model_input: Callable[[], Sequence[RustMessage]] = tuple
        self._tools = ToolCatalogue()
        self._message_revision: int | None = None
        self._tool_revision: int | None = None
        # post_llm and post_agent retry counts keyed by turn_id, one budget for both;
        # bounds a retrying hook per turn.
        self._post_agent_retries: dict[str, int] = {}
        # The latest agent model call of each turn: (iteration, max_iterations).
        self._llm_iterations: dict[str, tuple[int, int | None]] = {}
        # How the gate let each tool call run or refused it, by action ID, built up
        # while the call is gated; the Runtime takes it once the call settles.
        self._approval_records: dict[str, ApprovalRecordV1] = {}
        self._approval_for_post_tool: (
            Callable[[str, str], ApprovalRecordV1 | None] | None
        ) = None
        # Smart-approve ("classify" tool mode) state, per session.
        self._classifier_factory = classifier_factory
        self._classify_model = classify_model
        # Both per turn; the streak also clears whenever a call proceeds.
        self._smart_turn_id: str | None = None
        self._smart_deny_consecutive = 0
        self._smart_deny_total = 0
        # Exact ``(tool_name, args_hash)`` keys denied earlier in this session. A
        # byte-identical re-ask escalates rather than being denied a second time, so
        # a model with no safer alternative reaches the human instead of looping.
        # Kept session-wide, not per turn, so a re-ask in a later turn still lands.
        self._smart_denied_keys: set[tuple[str, str]] = set()
        self._classification_sink: ClassificationSink | None = None
        self._gate_sink: tuple[GateSink, EffectEntryIdOf] | None = None
        self._retry_sink: ProviderRetrySink | None = None
        self._image_limit_refusal_sink: ImageLimitRefusalSink | None = None
        self._delta_sink: CompletionDeltaSink | None = None
        self._tool_output_sink: ToolOutputSink | None = None
        self._project_roots_for: tuple[Path, ...] | None = None
        self._project_roots: list[str] = []
        self._refresh_project_roots()
        self._before_model_step: Callable[[], Awaitable[None]] | None = None

    def bind_pending_model_input(
        self, pending: Callable[[], Sequence[RustMessage]]
    ) -> None:
        """Read what Core admitted to the running Turn that the model has not
        seen yet through ``pending`` (Core's ``pending_model_input``).
        """
        self._pending_model_input = pending

    @property
    def _is_subagent(self) -> bool:
        """A fork's parent is its source session, whose messages it does not get."""
        return self._parent_session_id is not None and not self._main_session

    def judged_request(self) -> JudgedRequest:
        """The request in force and its answers, as every gate judges a call:
        derived from the model input the call answered and what Core admitted
        since (see ``judged_request``).
        """
        return judged_request(
            self._messages, self._pending_model_input(), from_parent=self._is_subagent
        )

    def request_in_force(self) -> RequestInForce | None:
        """What smart approve judges a call against now, as a new loop keeps it."""
        return self.judged_request().request

    def bind_before_model_step(self, hook: Callable[[], Awaitable[None]]) -> None:
        """Run ``hook`` before each agent completion, once the previous step ended.

        Core asks for the next completion only after every result of the step
        before it is applied, so nothing of that step runs while the hook does.
        Compaction completions are skipped: they are not a step of the agent's,
        and a compaction already holds the Session's lifecycle lock.
        """
        self._before_model_step = hook

    def configure_background_processes(self, runs: Callable[[], bool]) -> None:
        """Say how to tell whether background processes run in this Session.

        Only then does a timed-out command's note advise starting long
        work as a background process, as the Core bash description does. Asked
        at each timeout, so the note follows a reconfigure, such as `/reload`,
        that turns them off or on.
        """
        self._runs_background_processes = runs

    def configure_program_time_budget(
        self, budget_ms: Callable[[], int | None]
    ) -> None:
        """Say how to read the program time budget of this Session.

        A provided call a program makes is cancelled once it has run for the whole
        budget: Core counts the call's time against the budget, so after that long
        the program cannot go on, and a hung call must not hold it until the tool
        timeout. Asked at each call, so the cap follows a reconfigure.
        """
        self._program_time_budget_ms = budget_ms

    def configure_image_limit(self, image_limit: Callable[[str], int | None]) -> None:
        """Say how to read the image limit of a request of each purpose.

        Asked at each model call, so the limit follows a reconfigure, and a Turn
        replayed under older settings sends what those settings allow.
        """
        self._image_limit = image_limit

    def configure(self, config: LocalRuntimeAdapterConfig) -> None:
        if config.sandbox is not self._config.sandbox:
            self._saved_outputs = self._build_saved_outputs(config)
        self._config = self._session_config(config)
        self._refresh_project_roots()

    def _session_config(
        self, config: LocalRuntimeAdapterConfig
    ) -> LocalRuntimeAdapterConfig:
        source = config.completion_metadata
        if isinstance(source, SessionMetadata):
            source = source.source
        if self._session_id and config.backend == "generic":
            source = SessionMetadata(source, self._session_id, self._parent_session_id)
        if source is config.completion_metadata:
            return config
        return replace(config, completion_metadata=source)

    def _refresh_project_roots(self) -> None:
        """Decide which writable roots are checkouts, once per set of roots.

        Smart approve shows a checkout to the classifier by name instead of by
        location. Deciding it here rather than on every call means the agent
        cannot turn a writable directory into a checkout by creating ``.git`` in
        it. The roots change when a session moves to a new workspace, so the
        decision is taken again then, and only then.
        """
        roots = self._writable_roots()
        if roots == self._project_roots_for:
            return
        self._project_roots_for = roots
        self._project_roots = project_checkouts([str(root) for root in roots])

    def _build_saved_outputs(self, config: LocalRuntimeAdapterConfig) -> SavedOutputs:
        return build_saved_outputs(
            config.sandbox,
            records=lambda: self._tool_results_root,
            session_id=self._session_id,
        )

    @property
    def _workspace_root(self) -> Path:
        return self._filesystem_root or self._config.workspace.cwd

    @property
    def _tool_results_root(self) -> Path:
        """Where the Session records the outputs the Harness Core saves."""
        return (self._workspace_root / "tool-results").resolve()

    def bind_approval_requester(self, request_approval: ApprovalRequester) -> None:
        self._request_approval = request_approval

    async def _ask_human(
        self,
        action: GatedToolAction,
        reason: str | None,
        required: tuple[JsonObject, ...],
        *,
        gate: ApprovalGate,
        can_remember: bool = True,
    ) -> ApprovalAnswer:
        """Prompt through the bound requester, counting the prompt once it settles.

        Any answer can grant more than its call, so every prompt is counted, not
        only the gate's: see ``_gate_tool_call``.
        """
        requester = self._request_approval
        assert requester is not None
        try:
            answer = await requester(
                action, reason, required, can_remember=can_remember, gate=gate
            )
            return answer if can_remember or not answer.approved else ApprovalGrant.ONCE
        finally:
            self._settled_prompts += 1

    async def _resolve_permission(self, action: GatedToolAction) -> PermissionOutcome:
        resolver = self._config.permission_resolver
        if resolver is None:
            return ALWAYS_ASK
        try:
            return await resolver(gated_tool_name(action), action.call.arguments)
        except Exception:  # a broken resolver must still prompt
            logger.warning(
                "Permission resolver failed for %s; falling back to asking",
                gated_tool_name(action),
                exc_info=True,
            )
            # A shell command's writes were not read, so none is placed.
            if gated_tool_name(action) in _SHELL_COMMAND_TOOLS:
                return _UNREAD_SHELL_WRITES
            return ALWAYS_ASK

    async def _refusal_under_bypass(self, action: GatedToolAction) -> str | None:
        check = self._config.refusal_under_bypass
        if check is None:
            return None
        try:
            return await check(gated_tool_name(action), action.call.arguments)
        except Exception:
            logger.warning(
                "Refusal check under bypass failed for %s; running the call",
                gated_tool_name(action),
                exc_info=True,
            )
            return None

    async def gate_process_call(
        self, action: RustRuntimeBuiltinToolCallAction
    ) -> RustEvent | None:
        """Gate one process call exactly as ``execute`` gates other builtins.

        The Runtime dispatches process actions on its own durable path, so they
        never reach ``execute``; this is that same gate for this path.
        """
        return await self._gate_tool_call(
            action, self._config.tool_modes.get(action.call.name, "allow")
        )

    def bind_notice_sink(self, sink: PublicHistoryEntrySink) -> None:
        self._notice_sink = sink

    def bind_classification_sink(self, sink: ClassificationSink) -> None:
        self._classification_sink = sink

    def bind_gate_sink(self, sink: GateSink, effect_entry_id: EffectEntryIdOf) -> None:
        self._gate_sink = (sink, effect_entry_id)

    def _publish_gate(
        self,
        action: GatedToolAction,
        reason: ApprovalReason,
        *,
        grant_scope_kind: str | None = None,
        risk_level: str | None = None,
    ) -> None:
        """Say why the gate let ``action`` run, blocked it, or asked the user.

        Names and enums only: the call's arguments never leave in this event.
        """
        if self._gate_sink is None:
            return
        sink, effect_entry_id = self._gate_sink
        try:
            sink({
                "type": GATE_EVENT_TYPE,
                "session_id": self._session_id,
                "turn_id": action.turn_id,
                "action_id": action.action_id,
                "call_id": action.call_id,
                "tool_name": gated_tool_name(action),
                "approval_reason": reason,
                "grant_scope_kind": grant_scope_kind,
                "classifier_risk_level": risk_level,
                "entry_id": effect_entry_id(action.action_id, action.turn_id),
            })
        except Exception:  # telemetry is best-effort
            logger.warning("Failed to publish tool gate telemetry", exc_info=True)

    def _publish_host_allow(
        self, action: GatedToolAction, outcome: PermissionOutcome
    ) -> None:
        if gated_tool_name(action) in _PROCESS_UNGATED_BUILTINS:
            # Policy clears a process poll, as a tool mode would; see there.
            return
        if outcome.allow_source == "session_grant":
            self._publish_gate(
                action,
                "session_grant_matched",
                grant_scope_kind=outcome.grant_scope_kind,
            )
            return
        self._publish_gate(action, "allowlist")

    def bind_retry_sink(self, sink: ProviderRetrySink) -> None:
        self._retry_sink = sink

    def bind_image_limit_refusal_sink(self, sink: ImageLimitRefusalSink) -> None:
        """Report through ``sink`` the route's image limit when it refuses an agent
        request for holding more images than it takes.
        """
        self._image_limit_refusal_sink = sink

    def bind_completion_delta_sink(self, sink: CompletionDeltaSink) -> None:
        self._delta_sink = sink

    def bind_tool_output_sink(self, sink: ToolOutputSink) -> None:
        """Show a bash command's output through ``sink`` while it runs."""
        self._tool_output_sink = sink

    @property
    def hook_configuration(self) -> HookConfiguration:
        """Return the replaceable hook state used by lifecycle rollback."""
        return (
            self._hook_handlers,
            self._foreign_binding_ids,
            self._delta_sink,
            self._tool_output_sink,
        )

    def configure_hooks(
        self,
        handlers: HookHandlers,
        foreign_binding_ids: frozenset[str],
        completion_delta_sink: CompletionDeltaSink | None,
        tool_output_sink: ToolOutputSink | None,
    ) -> None:
        """Replace idle-session hook routing and provisional-output policy."""
        self._hook_handlers = handlers
        self._foreign_binding_ids = foreign_binding_ids
        self._delta_sink = completion_delta_sink
        self._tool_output_sink = tool_output_sink

    async def _emit_notice(self, notice: HookNoticeData) -> None:
        # Notices are a UI side-channel: a sink failure must never change a hook's outcome
        # (allow/deny/rewrite) or the Core recovery path. Swallow and log any error.
        sink = self._notice_sink
        if sink is None:
            return
        try:
            entry = public_notice_entry(
                self._session_id,
                f"hook-notice-{secrets.token_hex(8)}",
                kind=notice.kind,
                scope=notice.scope,
                observed_at=time.time_ns() // 1_000_000,
                turn_id=notice.turn_id,
                tool_call_id=notice.tool_call_id,
                tool_name=notice.tool_name,
                hook_name=notice.hook_name,
                status=notice.status,
                content=notice.content,
            )
            await sink([entry])
        except Exception:
            logger.warning("Failed to emit hook notice %s", notice.kind, exc_info=True)

    def _emits_run_notices(self, binding_ids: Sequence[str]) -> bool:
        """A run's container is emitted only when a foreign hook is in the batch."""
        return (
            self._notice_sink is not None
            and not self._foreign_binding_ids.isdisjoint(binding_ids)
        )

    def _provided_tool_mode(self, call: RustProvidedToolCall) -> ToolApprovalMode:
        if call.group_name in self._declared_tool_groups():
            return self._config.declared_tool_mode
        if (call.group_name, call.tool_name) in _UNGATED_PROVIDED_TOOLS:
            return "allow"
        approval = self._provided_tool_modes.get(call.group_name)
        if isinstance(approval, Mapping):
            approval = approval.get(call.tool_name)
        return approval or self._config.provided_tool_mode

    async def execute(self, action: RustAction) -> RustEvent:
        try:
            return await self._execute(action)
        except SandboxUnavailableError as error:
            # Reported to the model, a lost sandbox would only be retried.
            if isinstance(action, RustLLMCallAction):
                raise
            return RustFailTurnEvent(
                action_id=action.action_id,
                expected_turn_id=action.turn_id,
                error=RustProtocolError(
                    code=SANDBOX_UNAVAILABLE_CODE,
                    message=str(error),
                    retryable=False,
                    details=None,
                ),
            )

    async def _track_llm(
        self,
        action: RustLLMCallAction,
        config: LocalRuntimeAdapterConfig,
        shown: Sequence[RustMessage],
        coro: Awaitable[RustEvent],
    ) -> RustEvent:
        if (sink := genai_spans.active_genai_sink(config.genai_span_sink)) is None:
            return await coro
        start_ns, event, error = time.time_ns(), None, None
        try:
            event = await coro
            return event
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            error = (type(exc).__name__, str(exc))
            raise
        finally:
            route = request_route(action, config)
            is_ok = isinstance(event, RustCompletionSucceededEvent)
            res = event.result if is_ok else None
            if isinstance(event, RustCompletionFailedEvent):
                error = (event.error.code, event.error.message)
            parent = self._parent_session_id if self._is_subagent else None
            prov = config.api_style if config.backend == "generic" else config.backend
            head = genai_spans.SpanHeader(
                self._session_id,
                action.turn_id,
                parent,
                start_ns,
                time.time_ns(),
                error,
            )
            max_tok = _request_config(action, config, route).max_tokens
            span = genai_spans.ModelSpan(
                head,
                action.action_id,
                action.purpose,
                route.model,
                prov,
                tuple(shown),
                route.temperature,
                max_tok,
                res,
            )
            genai_spans.emit_genai_span(sink, span)

    async def _execute(self, action: RustAction) -> RustEvent:  # noqa: PLR0911, PLR0912 - one branch and return per action kind
        if isinstance(action, RustLLMCallAction):
            self.record_llm_iteration(action)
            if self._before_model_step is not None and action.purpose == "agent":
                await self._before_model_step()
            self._apply_model_input(action)
            config = self._config
            if self._model_execution_sink is not None:
                try:
                    self._model_execution_sink(
                        action, request_route(action, config).model
                    )
                except Exception:
                    logger.debug("Model execution capture failed", exc_info=True)
            images = RequestImages(
                limit=self._image_limit(action.purpose),
                # A compaction request can run on another route, whose limit is
                # not the agent's.
                refusal_sink=self._image_limit_refusal_sink
                if action.purpose == "agent"
                else None,
            )
            shown = show_context(self._messages)
            # Set around the whole tracked call: the coroutine reads it when it runs.
            with request_images(images):
                coro = execute_completion(
                    action,
                    shown,
                    self._tools,
                    config,
                    retry_sink=self._retry_sink,
                    delta_sink=self._delta_sink,
                )
                return await self._track_llm(action, config, shown, coro)
        if (
            isinstance(action, RustProvidedToolCallAction)
            and self._provided_tool_executor is not None
        ):
            denial = await self._gate_tool_call(
                action, self._provided_tool_mode(action.call)
            )
            if denial is not None:
                return denial
            budget_ms = (
                self._program_time_budget_ms()
                if action.parent_call_id is not None
                else None
            )
            # Known limit: the cap stops only work on this loop. A remote MCP or
            # connector server keeps running its handler after the call fails,
            # despite the "was cancelled" message.
            cap = asyncio.timeout(None if budget_ms is None else budget_ms / 1_000)
            try:
                async with cap:
                    event = await self._provided_tool_executor(action)
            except TimeoutError:
                if not cap.expired():
                    raise
                # Not `ProgramBudgetExceeded`: Core lists a call with that code as never
                # started, and this one ran and may have had effects the model must check.
                event = _failed_tool_action(
                    action,
                    code="tool_timeout",
                    message=(
                        f"{action.call.group_name}.{action.call.tool_name} ran for the "
                        f"program's whole time budget of {budget_ms} ms and was cancelled."
                    ),
                )
            return await self._saved_if_oversized(action, event)
        if isinstance(action, RustRuntimeBuiltinToolCallAction):
            denial = await self._gate_tool_call(
                action, self._config.tool_modes.get(action.call.name, "allow")
            )
            if denial is not None:
                return denial
            if action.call.name in {
                "file_system.read_file",
                "file_system.write_file",
                "file_system.edit",
            }:
                additional_read_roots = (
                    (self._filesystem_root / "attachments",)
                    if self._filesystem_root is not None
                    else ()
                )
                return await execute_file_tool(
                    action,
                    self._config,
                    additional_read_roots=additional_read_roots,
                    workspace_read_roots=self._saved_outputs.read_roots,
                    authorized_path=self._resolved_authorized_paths.pop(
                        action.action_id, None
                    ),
                )
            if action.call.name == "file_system.bash":
                return await execute_shell_tool(
                    action,
                    self._config,
                    session=self._shell_session,
                    timeout_advice=process_tools_timeout_advice(
                        background_processes=self._runs_background_processes(),
                        command_environment=self._config.command_environment,
                    ),
                    output_sink=self._tool_output_sink,
                )
            if action.call.name == "skill.read":
                return await execute_skill_tool(action, self._config)
        if isinstance(action, RustFilesystemAction):
            return await self._write_file(action)
        if isinstance(action, RustPreToolCallHookAction):
            return await self._execute_pre_tool_call_hook(action)
        if isinstance(action, RustPreAgentTurnHookAction):
            return await self._execute_pre_agent_turn_hook(action)
        if isinstance(action, RustPostToolCallHookAction):
            return await self._execute_post_tool_call_hook(action)
        if isinstance(action, RustPostAgentTurnHookAction):
            return await self._execute_post_agent_turn_hook(action)
        if isinstance(action, RustPreLlmCallHookAction):
            return await self._execute_pre_llm_call_hook(action)
        if isinstance(action, RustPostLlmCallHookAction):
            return await self._execute_post_llm_call_hook(action)
        return _unsupported_action(action)

    async def _saved_if_oversized(
        self, action: RustProvidedToolCallAction, event: RustEvent
    ) -> RustEvent:
        """``event``, or the stand-in for a result too large to hold, which is saved to a file.

        A Session with a user's post-tool hook keeps the result: Core runs the hook before it
        saves a result, and a hook that redacts it would not reach a file written here.
        """
        policy = self._config.oversized_results
        if (
            policy is None
            or self._config.sandbox is not None
            or not self._foreign_binding_ids.isdisjoint(
                self._hook_handlers.post_tool_call
            )
        ):
            return event
        stand_in = await saved_if_oversized(
            event, action, policy=policy, folder=self._tool_results_root
        )
        return event if stand_in is None else stand_in

    async def _write_file(self, action: RustFilesystemAction) -> RustEvent:
        try:
            relative_path = Path(action.operation.workspace_path)
            if relative_path.is_absolute():
                raise ValueError("filesystem write path must be relative")
            workspace = self._workspace_root
            destination = (workspace / relative_path).resolve()
            if not destination.is_relative_to(workspace):
                raise ValueError("filesystem write path resolves outside the workspace")
            # Filesystem actions can be restored from durable state. Keep a
            # malformed action away from checkpoints and other session metadata.
            if not destination.is_relative_to(self._tool_results_root):
                raise ValueError(
                    "filesystem write path must resolve under tool-results"
                )
            # The record stays with the Session, and an export copies it.
            destination = _content_addressed(destination, action.operation.content)
            await asyncio.to_thread(
                _replace_text_file, destination, action.operation.content
            )
            model_path = await self._saved_outputs.publish(
                destination, action.operation.content
            )
            return RustFilesystemSucceededEvent(
                action_id=action.action_id,
                result=RustFilesystemWriteResult(model_path=model_path),
            )
        except SandboxUnavailableError:
            raise
        except Exception as error:
            return RustFilesystemFailedEvent(
                action_id=action.action_id,
                error=RustProtocolError(
                    code="filesystem_write_failed",
                    message=str(error),
                    retryable=False,
                    details=None,
                ),
            )

    async def _execute_pre_tool_call_hook(
        self, action: RustPreToolCallHookAction
    ) -> RustEvent:
        try:
            selected = _select_for_tool(
                _resolve_hooks(
                    action.hook_binding_ids, self._hook_handlers.pre_tool_call
                ),
                action.input.tool_call.call,
            )
        except Exception as error:
            return _hook_pipeline_failed(action, error)
        emit_run = self._emits_run_notices([bid for bid, _ in selected])
        call_id = action.input.tool_call.call_id
        if emit_run:
            await self._emit_notice(
                HookNoticeData(
                    kind="hook_run_started",
                    scope="pre_tool",
                    turn_id=action.turn_id,
                    tool_call_id=call_id,
                )
            )
        keep_approval = False
        try:
            output = await run_pre_tool_call_hooks(
                selected,
                action.input.tool_call,
                self._pre_tool_call_context(action.turn_id),
            )
        except Exception as error:
            return _hook_pipeline_failed(action, error)
        else:
            keep_approval = not isinstance(output, RustHookSkip)
            return RustHookCompletedEvent(
                action_id=action.action_id,
                result=RustPreToolCallHookResult(output=output),
            )
        finally:
            if not keep_approval:
                # No settled tool call takes a record built by a failed, denied
                # or cancelled hook; a later call reusing its call ID must not
                # inherit it.
                self._approval_records.pop(action.input.tool_call.action_id, None)
            if emit_run:
                try:
                    await self._emit_notice(
                        HookNoticeData(
                            kind="hook_run_completed",
                            scope="pre_tool",
                            turn_id=action.turn_id,
                            tool_call_id=call_id,
                        )
                    )
                except BaseException:
                    self._approval_records.pop(action.input.tool_call.action_id, None)
                    raise

    async def gate_app_tool_call(
        self, binding_ids: Sequence[str], tool_call: RustHookToolCall
    ) -> RustPreToolCallContinue | RustHookSkip:
        """Run the session's ``pre_tool_call`` hooks on a call an MCP App makes.

        The same hooks, selection and chain as a model's call to the tool, so a
        hook that denies it to the model denies it to the app. The call is
        outside any turn: no run notice, and no approval through a hook. A hook
        that fails refuses the call (``MCPAppToolDenied``), as a failed hook
        fails a model's call.
        """
        try:
            selected = _select_for_tool(
                _resolve_hooks(binding_ids, self._hook_handlers.pre_tool_call),
                tool_call.call,
            )
            context = HookContext(
                config=self._config,
                messages=tuple(self._messages),
                session_id=self._session_id,
                session_root=self._filesystem_root,
                parent_session_id=self._parent_session_id,
            )
            return await run_pre_tool_call_hooks(selected, tool_call, context)
        except Exception as error:
            logger.warning(
                "pre_tool_call hook failed on an MCP App call to %s",
                qualified_tool_name(tool_call.call),
                exc_info=True,
            )
            raise MCPAppToolDenied("A pre_tool_call hook failed") from error

    async def _execute_pre_agent_turn_hook(
        self, action: RustPreAgentTurnHookAction
    ) -> RustEvent:
        # Handlers chain: each sees the content the previous one returned, and the
        # first skip wins.
        try:
            agent = HookAgentIdentity(
                name=self._config.active_agent, main=self._main_session
            )
            handlers = _select_for_agent(
                _resolve_hooks(
                    action.hook_binding_ids, self._hook_handlers.pre_agent_turn
                ),
                agent,
            )
        except Exception as error:
            return _hook_pipeline_failed(action, error)
        emit_run = self._emits_run_notices([bid for bid, _ in handlers])
        if emit_run:
            await self._emit_notice(
                HookNoticeData(
                    kind="hook_run_started", scope="pre_agent", turn_id=action.turn_id
                )
            )
        try:
            context = self._hook_context(agent=agent, turn_id=action.turn_id)
            # Each handler sees the turn's input kind with the content so far.
            hook_input = action.input
            user_content = hook_input.user_content
            for _, handler in handlers:
                result = await handler(
                    hook_input.model_copy(update={"user_content": user_content}),
                    context,
                )
                output = result.output
                if isinstance(output, RustHookSkip):
                    return RustHookCompletedEvent(
                        action_id=action.action_id,
                        result=RustPreAgentTurnHookResult(output=output),
                    )
                user_content = output.user_content
        except Exception as error:
            return _hook_pipeline_failed(action, error)
        finally:
            if emit_run:
                await self._emit_notice(
                    HookNoticeData(
                        kind="hook_run_completed",
                        scope="pre_agent",
                        turn_id=action.turn_id,
                    )
                )
        return RustHookCompletedEvent(
            action_id=action.action_id,
            result=RustPreAgentTurnHookResult(
                output=RustPreAgentTurnContinue(user_content=user_content)
            ),
        )

    async def _execute_post_tool_call_hook(
        self, action: RustPostToolCallHookAction
    ) -> RustEvent:
        # post_tool hooks chain and cannot skip -- the tool already ran; each only rewrites
        # the model-visible result.
        try:
            selected = _select_for_tool(
                _resolve_hooks(
                    action.hook_binding_ids, self._hook_handlers.post_tool_call
                ),
                action.input.tool_call.call,
            )
        except Exception as error:
            return _hook_pipeline_failed(action, error)
        emit_run = self._emits_run_notices([bid for bid, _ in selected])
        call_id = action.input.tool_call.call_id
        if emit_run:
            await self._emit_notice(
                HookNoticeData(
                    kind="hook_run_started",
                    scope="post_tool",
                    turn_id=action.turn_id,
                    tool_call_id=call_id,
                )
            )
        try:
            context = self._hook_context(turn_id=action.turn_id)
            record = (
                self._approval_for_post_tool(
                    action.turn_id, action.input.tool_call.action_id
                )
                if self._approval_for_post_tool is not None
                else None
            )
            tool_result = action.input.tool_result
            for _, handler in selected:
                view = (
                    PostToolApprovalView(tool_result.meta, record)
                    if record is not None
                    else None
                )
                visible = (
                    tool_result.model_copy(update={"meta": view.visible})
                    if view
                    else tool_result
                )
                hook_input = action.input.model_copy(update={"tool_result": visible})
                result = await handler(hook_input, context)
                tool_result = result.output.tool_result
                if view:
                    tool_result = tool_result.model_copy(
                        update={"meta": view.tool_metadata(tool_result.meta)}
                    )
        except SandboxUnavailableError:
            raise
        except Exception as error:
            return _hook_pipeline_failed(action, error)
        else:
            return RustHookCompletedEvent(
                action_id=action.action_id,
                result=RustPostToolCallHookResult(
                    output=RustPostToolCallOutput(tool_result=tool_result)
                ),
            )
        finally:
            if emit_run:
                await self._emit_notice(
                    HookNoticeData(
                        kind="hook_run_completed",
                        scope="post_tool",
                        turn_id=action.turn_id,
                        tool_call_id=call_id,
                    )
                )

    async def _execute_post_agent_turn_hook(
        self, action: RustPostAgentTurnHookAction
    ) -> RustEvent:
        # The first non-accept decision (retry or reject) is the turn's outcome and
        # short-circuits the rest; among accepts, a later content replacement wins.
        try:
            # Captured once so a config swap during an earlier hook cannot select a
            # handler under one agent name and hand it another in its payload.
            agent = HookAgentIdentity(
                name=self._config.active_agent, main=self._main_session
            )
            handlers = _select_for_agent(
                _resolve_hooks(
                    action.hook_binding_ids, self._hook_handlers.post_agent_turn
                ),
                agent,
            )
        except Exception as error:
            self._forget_turn(action.turn_id)
            return _hook_pipeline_failed(action, error)
        emit_run = self._emits_run_notices([bid for bid, _ in handlers])
        if emit_run:
            await self._emit_notice(
                HookNoticeData(
                    kind="hook_run_started", scope="post_agent", turn_id=action.turn_id
                )
            )
        try:
            context = self._hook_context(agent=agent, turn_id=action.turn_id)
            # Each hook reviews the model's original completion, and the context reading
            # Core measured with it, not a prior hook's replacement: a candidate carries
            # assistant parts while a replacement is content blocks, so it cannot be fed
            # back into the next hook's input without a lossy, protocol-undefined
            # conversion.
            hook_input = action.input

            async def review(
                handler: PostAgentTurnHookHandler,
            ) -> RustCompletionHookOutput:
                return (await handler(hook_input, context)).output

            decision = await self._review_completion(
                action, "post_agent", handlers, review
            )
        except asyncio.CancelledError:
            # The turn was abandoned mid-evaluation (shutdown/abort); drop its retry
            # counter so a cancelled retrying turn cannot leak one entry per turn_id.
            self._forget_turn(action.turn_id)
            raise
        except Exception as error:
            self._forget_turn(action.turn_id)
            return _hook_pipeline_failed(action, error)
        finally:
            if emit_run:
                await self._emit_notice(
                    HookNoticeData(
                        kind="hook_run_completed",
                        scope="post_agent",
                        turn_id=action.turn_id,
                    )
                )
        if isinstance(decision, RustHookFailedEvent):
            return decision
        if isinstance(decision, RustCompletionHookAccept):
            # The turn is accepted (normal accept or retry-cap force-accept): drop its
            # retry counter so a long session cannot accumulate one entry per turn.
            self._forget_turn(action.turn_id)
        return RustHookCompletedEvent(
            action_id=action.action_id,
            result=RustPostAgentTurnHookResult(output=decision),
        )

    def record_llm_iteration(self, action: RustLLMCallAction) -> None:
        """Note the turn's latest model call: a hook reviewing its response may ask
        for a retry, and whether one still fits the turn depends on this call.

        The Runtime also calls it for a model call a restart answers from the
        journal, which never reaches ``execute``.
        """
        if action.purpose != "agent" or action.turn_id is None:
            return
        if action.turn_id not in self._llm_iterations:
            # A session runs one turn at a time: a new turn means every earlier
            # one ended, however it ended, so their counters go.
            self._llm_iterations.clear()
            self._post_agent_retries = {
                turn_id: count
                for turn_id, count in self._post_agent_retries.items()
                if turn_id == action.turn_id
            }
        self._llm_iterations[action.turn_id] = (action.iteration, action.max_iterations)

    def _forget_turn(self, turn_id: str) -> None:
        self._post_agent_retries.pop(turn_id, None)
        self._llm_iterations.pop(turn_id, None)

    async def _execute_pre_llm_call_hook(
        self, action: RustPreLlmCallHookAction
    ) -> RustEvent:
        # The first skip wins: the model is not called and the turn ends.
        try:
            agent = HookAgentIdentity(
                name=self._config.active_agent, main=self._main_session
            )
            handlers = _select_for_agent(
                _resolve_hooks(
                    action.hook_binding_ids, self._hook_handlers.pre_llm_call
                ),
                agent,
            )
        except Exception as error:
            return _hook_pipeline_failed(action, error)
        emit_run = self._emits_run_notices([bid for bid, _ in handlers])
        if emit_run:
            await self._emit_notice(
                HookNoticeData(
                    kind="hook_run_started", scope="pre_llm", turn_id=action.turn_id
                )
            )
        try:
            context = self._hook_context(agent=agent, turn_id=action.turn_id)
            for _, handler in handlers:
                result = await handler(context)
                if isinstance(result.output, RustHookSkip):
                    # The Core ends the turn with the reason as its answer.
                    self._forget_turn(action.turn_id)
                    return RustHookCompletedEvent(
                        action_id=action.action_id, result=result
                    )
        except Exception as error:
            return _hook_pipeline_failed(action, error)
        finally:
            if emit_run:
                await self._emit_notice(
                    HookNoticeData(
                        kind="hook_run_completed",
                        scope="pre_llm",
                        turn_id=action.turn_id,
                    )
                )
        return RustHookCompletedEvent(
            action_id=action.action_id,
            result=RustPreLlmCallHookResult(output=RustHookContinue()),
        )

    async def _execute_post_llm_call_hook(
        self, action: RustPostLlmCallHookAction
    ) -> RustEvent:
        # The first retry or reject is the response's outcome and stops the rest.
        # Retries share post_agent's budget for the turn; past it, the response is
        # accepted. A retry the turn has no iteration left for fails the turn instead:
        # the hook said no, so Vibe does not quietly accept.
        try:
            agent = HookAgentIdentity(
                name=self._config.active_agent, main=self._main_session
            )
            handlers = _select_for_agent(
                _resolve_hooks(
                    action.hook_binding_ids, self._hook_handlers.post_llm_call
                ),
                agent,
            )
        except Exception as error:
            return _hook_pipeline_failed(action, error)
        emit_run = self._emits_run_notices([bid for bid, _ in handlers])
        if emit_run:
            await self._emit_notice(
                HookNoticeData(
                    kind="hook_run_started", scope="post_llm", turn_id=action.turn_id
                )
            )
        try:
            context = self._hook_context(agent=agent, turn_id=action.turn_id)

            async def review(
                handler: PostLlmCallHookHandler,
            ) -> RustCompletionHookOutput:
                return (await handler(action.input, context)).output

            decision = await self._review_completion(
                action, "post_llm", handlers, review
            )
        except asyncio.CancelledError:
            self._forget_turn(action.turn_id)
            raise
        except Exception as error:
            self._forget_turn(action.turn_id)
            return _hook_pipeline_failed(action, error)
        finally:
            if emit_run:
                await self._emit_notice(
                    HookNoticeData(
                        kind="hook_run_completed",
                        scope="post_llm",
                        turn_id=action.turn_id,
                    )
                )
        if isinstance(decision, RustHookFailedEvent):
            return decision
        # Unlike post_agent, an accepted response does not end the turn: a tool call
        # leads to another model call, whose retries still count.
        return RustHookCompletedEvent(
            action_id=action.action_id,
            result=RustPostLlmCallHookResult(output=decision),
        )

    async def _review_completion[Handler](
        self,
        action: RustPostAgentTurnHookAction | RustPostLlmCallHookAction,
        scope: Literal["post_llm", "post_agent"],
        handlers: Sequence[tuple[str, Handler]],
        review: Callable[[Handler], Awaitable[RustCompletionHookOutput]],
    ) -> RustCompletionHookOutput | RustHookFailedEvent:
        """What the hooks reviewing one completion decide, in their order.

        A reject is final. The first retry is the outcome while the turn's retry
        budget lasts and a model call is left for it; once the budget is spent, a
        retry no longer stops the review, so a later hook still runs and may
        reject. Among accepts, the last replacement wins.
        """
        replacement: list[RustContentBlock] | None = None
        budget_spent = self._retry_budget_spent(action.turn_id)
        for binding_id, handler in handlers:
            output = await review(handler)
            if isinstance(output, RustCompletionHookAccept):
                if isinstance(output.acceptance, RustReplaceAssistantContent):
                    replacement = output.acceptance.content
                continue
            if isinstance(output, RustCompletionHookRetry):
                if budget_spent:
                    continue
                if not self._retry_fits(action.turn_id):
                    self._forget_turn(action.turn_id)
                    return _retry_out_of_iterations(
                        action, scope, _hook_name(binding_id, handler), output
                    )
                self._post_agent_retries[action.turn_id] = (
                    self._post_agent_retries.get(action.turn_id, 0) + 1
                )
                return output
            self._forget_turn(action.turn_id)
            return output
        return RustCompletionHookAccept(
            acceptance=RustReplaceAssistantContent(content=replacement)
            if replacement is not None
            else RustAcceptCandidate()
        )

    def _retry_budget_spent(self, turn_id: str) -> bool:
        return self._post_agent_retries.get(turn_id, 0) >= _MAX_POST_AGENT_RETRIES

    def _retry_fits(self, turn_id: str) -> bool:
        """Whether the turn has a model call left for a retry (the Core refuses one
        that would reach ``max_iterations``).
        """
        iteration, max_iterations = self._llm_iterations.get(turn_id, (0, None))
        return max_iterations is None or iteration + 1 < max_iterations

    def _hook_context(
        self, *, agent: HookAgentIdentity | None = None, turn_id: str | None = None
    ) -> HookContext:
        # Turn-boundary and post hooks gate a whole turn or a completed call, not a single
        # pending tool call, so they are not offered a per-call approval transport.
        return HookContext(
            config=self._config,
            messages=tuple(self._messages),
            session_id=self._session_id,
            session_root=self._filesystem_root,
            parent_session_id=self._parent_session_id,
            emit_hook_notice=self._emit_notice,
            agent=agent,
            turn_id=turn_id,
        )

    def _pre_tool_call_context(self, turn_id: str) -> HookContext:
        # pre_tool_call is the one hook point that gates a single pending call, so it is the
        # only one given a per-call approval transport bridged onto the Runtime callback.
        request_approval = (
            self._hook_approver(turn_id) if self._request_approval is not None else None
        )
        return HookContext(
            config=self._config,
            messages=tuple(self._messages),
            session_id=self._session_id,
            session_root=self._filesystem_root,
            parent_session_id=self._parent_session_id,
            request_approval=request_approval,
            emit_hook_notice=self._emit_notice,
            record_approval_note=self._record_approval_note,
            turn_id=turn_id,
        )

    def bind_post_tool_approvals(
        self, lookup: Callable[[str, str], ApprovalRecordV1 | None]
    ) -> None:
        self._approval_for_post_tool = lookup

    def take_approval_record(self, action_id: str) -> ApprovalRecordV1 | None:
        """How the gate let ``action_id`` run or refused it, handed over once."""
        return self._approval_records.pop(action_id, None)

    def _amend_approval_record(
        self,
        action_id: str,
        *,
        note: str | None = None,
        decision: ApprovalDecisionV1 | None = None,
        classification: JsonObject | None = None,
    ) -> None:
        record = self._approval_records.get(action_id) or ApprovalRecordV1()
        self._approval_records[action_id] = ApprovalRecordV1(
            note=note if note is not None else record.note,
            decision=decision if decision is not None else record.decision,
            classification=(
                classification if classification is not None else record.classification
            ),
        )

    def _record_approval_note(self, action_id: str, note: str) -> None:
        self._amend_approval_record(action_id, note=note)

    def _record_approval_meta(
        self, action_id: str, decision: str, approval_type: str, approval_source: str
    ) -> None:
        self._amend_approval_record(
            action_id,
            decision=ApprovalDecisionV1(
                decision=decision,
                approval_type=approval_type,
                approval_source=approval_source,
            ),
        )

    def _outside_writable_roots(self, paths: Sequence[Path]) -> Path | None:
        """The first of ``paths`` outside the writable roots and temporary dirs.

        The temporary directories are the ones a command writes scratch output to
        (``/tmp``, the per-user ``TMPDIR``); nothing there decides what runs later.
        """
        allowed = (*self._writable_roots(), *self._temporary_roots())
        return next(
            (
                path
                for path in paths
                if not any(path.is_relative_to(root) for root in allowed)
            ),
            None,
        )

    def _temporary_roots(self) -> tuple[Path, ...]:
        match self._config.workspace.path_space:
            case "host":
                temporary = Path(tempfile.gettempdir()).resolve()
                if is_windows():
                    # ``/tmp`` resolves to ``\tmp`` on the current drive, which is
                    # no temporary directory; Git Bash's ``/tmp`` arrives as the
                    # real temp dir already.
                    return (temporary,)
                return (Path("/tmp").resolve(), temporary)
            case "sandbox":
                return (Path("/tmp"),)

    def _writable_roots(self) -> tuple[Path, ...]:
        """The directories this session may write to, as the file tools resolve them.

        ``resolve()`` matters, not just ``expanduser()``: the file tools resolve their
        target the same way, and on a symlinked workspace the two spellings otherwise
        disagree. This string is the trusted evidence that makes a workspace delete
        auto-approvable, so it has to name the directory the write will actually land in.
        """
        workspace = self._config.workspace
        match workspace.path_space:
            case "host":
                return tuple(root.expanduser().resolve() for root in workspace.roots)
            case "sandbox":
                # Already canonical, and resolving them against this host's file
                # system would follow the host's links instead.
                return workspace.roots

    def _hook_approver(self, turn_id: str) -> HookApprovalCallback:
        """Bridge a hook body's approval request onto the Runtime approval callback.

        The hook body sees a ``RustHookToolCall``; the Runtime callback expects a
        builtin tool-call action, so lift the two together with the firing turn ID. A
        hook body cannot approve a provided/MCP call through this bridge, so those deny
        under uncertainty rather than run unreviewed (the classify gate handles them).
        """
        assert self._request_approval is not None

        async def approve(tool_call: RustHookToolCall, reason: str | None) -> bool:
            call = tool_call.call
            if not isinstance(call, RustRuntimeBuiltinToolCall):
                return False
            action = RustRuntimeBuiltinToolCallAction(
                action_id=tool_call.action_id,
                turn_id=turn_id,
                call_id=tool_call.call_id,
                call=call,
            )
            self._publish_gate(action, "hook")
            grant = await self._ask_human(
                action,
                reason,
                (),
                gate="hook",
                # With no required permissions, a remembered answer would cover
                # every later call of the tool.
                can_remember=False,
            )
            return grant.approved

        return approve

    async def _gate_tool_call(
        self, action: GatedToolAction, mode: str
    ) -> RustEvent | None:
        """Apply an approval mode to a pending builtin or provided call.

        Returns a failed tool event to block the call, or ``None`` to let it run.
        ``deny`` blocks, ``ask`` prompts the human, ``classify`` defers to smart
        approve, and ``allow`` (also ``ask`` under ``bypass_approval``) runs it.
        Under ``bypass_approval`` a shell command, or text typed into a process,
        meets only the Host's ``refusal_under_bypass`` check, never the full
        resolver.

        An ``ask`` call is first refined by the Host's per-call permission
        resolver (the Vibe rules: .env prompt, denylists, allowlist grants), which
        can lower it to allow/deny before the human is ever asked.

        The human is asked about one call at a time. Parallel calls reach this
        gate together, before any of them is answered, so a call that waited for
        its turn asks the resolver again: an answer that granted more than the
        call it was given for (for the session, or for good) then clears the
        calls it covers instead of prompting for each of them.
        """
        self._resolved_authorized_paths.pop(action.action_id, None)
        mode = approval_mode(mode, bypass_approval=self._config.bypass_approval)
        if (
            mode == "allow"
            and self._config.bypass_approval
            and gated_tool_name(action) in _REFUSAL_CHECKED_TOOLS
            and (refusal := await self._refusal_under_bypass(action))
        ):
            return await self._apply_approval_mode(
                action, "deny", PermissionOutcome(decision="deny", reason=refusal)
            )
        if mode != "ask":
            return await self._apply_approval_mode(action, mode, None)
        settled = self._settled_prompts
        outcome, held = await self._held_permission(action)
        if outcome.decision != "ask" or self._request_approval is None:
            return await self._apply_approval_mode(action, outcome.decision, outcome)
        async with self._prompt_lock:
            if self._config.bypass_approval:
                # Keep the path the resolver cleared: a file tool needs it to
                # reach a file outside the workspace roots.
                return await self._apply_approval_mode(action, "allow", outcome)
            if self._settled_prompts != settled:
                outcome, held = await self._held_permission(action)
            return await self._apply_approval_mode(
                action, outcome.decision, outcome, reason=held
            )

    async def _held_permission(
        self, action: GatedToolAction
    ) -> tuple[PermissionOutcome, str | None]:
        """The resolver's outcome, turned to ``ask`` with the reason when it allows
        a file tool to write a path that decides what runs later: a grant says the
        tool may run, not that it may change what runs later.
        """
        outcome = await self._resolve_permission(action)
        protected = (
            self._protected_file_write(action) if outcome.decision == "allow" else None
        )
        if protected is None:
            return outcome, None
        return replace(outcome, decision="ask"), protected_write_reason(
            gated_tool_name(action), _printable(protected)
        )

    def _protected_file_write(self, action: GatedToolAction) -> str | None:
        tool_name = gated_tool_name(action)
        if tool_name not in _WRITE_TOOLS:
            return None
        return protected_target(tool_name, action.call.arguments)

    async def _apply_approval_mode(
        self,
        action: GatedToolAction,
        mode: str,
        outcome: PermissionOutcome | None,
        *,
        reason: str | None = None,
    ) -> RustEvent | None:
        """Act on the mode left once bypass and the resolver had their say."""
        if outcome is not None and outcome.authorized_path is not None:
            self._resolved_authorized_paths[action.action_id] = outcome.authorized_path
        match mode:
            case "deny":
                self._publish_gate(action, "policy_deny")
                self._record_approval_meta(action.action_id, "skip", "never", "never")
                self._resolved_authorized_paths.pop(action.action_id, None)
                return _failed_tool_action(
                    action,
                    code="tool_denied",
                    message=(outcome.reason if outcome and outcome.reason else None)
                    or "Tool execution denied by approval policy",
                )
            case "ask":
                if self._request_approval is None:
                    self._publish_gate(action, "headless_deny")
                    self._resolved_authorized_paths.pop(action.action_id, None)
                    return _failed_tool_action(
                        action,
                        code="approval_required",
                        message="Approval callbacks are not implemented yet",
                    )
                required = outcome.required_permissions if outcome else ()
                held = reason is not None
                self._publish_gate(
                    action, "protected_path_guard" if held else "plain_ask"
                )
                # A hold is asked about each time, as the classify gate's guard
                # is: a remembered answer would cover nothing the Host checks.
                answer = await self._ask_human(
                    action,
                    reason,
                    required,
                    gate="guard" if held else "ask",
                    can_remember=not held,
                )
                if not answer.approved:
                    self._record_approval_meta(action.action_id, "skip", "ask", "user")
                    self._resolved_authorized_paths.pop(action.action_id, None)
                    return _failed_tool_action(
                        action,
                        code="tool_denied",
                        message=denial_message(
                            answer, "Tool execution denied by approval callback"
                        ),
                    )
                self._record_approval_meta(action.action_id, "execute", "ask", "user")
                return None
            case "classify":
                return await self._classify_gate(action)
            case _:
                # A tool mode's allow (no outcome) or the bypass publishes
                # nothing: analytics read those from the approval source.
                if outcome is not None and not self._config.bypass_approval:
                    self._publish_host_allow(action, outcome)
                source = "bypass" if self._config.bypass_approval else "config"
                self._record_approval_meta(
                    action.action_id, "execute", "always", source
                )
                return None

    async def _classify_gate(self, action: GatedToolAction) -> RustEvent | None:  # noqa: PLR0911 - one return per gate verdict
        """Gate a builtin or provided call through the smart-approve risk classifier.

        Returns ``None`` to let the tool run, or a failed tool event to deny it.

        A safe verdict (a session-remembered approval or an ``ALLOW`` from the
        classifier) runs the tool and records why it auto-ran.

        A risky (``PROMPT``) verdict on an action the user did not clearly ask for
        denies-and-continues: the call fails back to the model with the reason so it
        self-corrects, without interrupting the human. It escalates to the human when
        the classifier scores the action as user-authorized, on a semantic retry (the
        model found no safe alternative), or once the denial streak or per-turn total
        is hit. An ``ERROR`` verdict (classifier unavailable/unparsable) escalates
        immediately -- it is never silently retried.

        The Host's per-call permission rules run first. A hard ``deny`` settles the
        call. A positive ``allow`` (allowlist grant, tool set to ALWAYS) settles it
        too, unless ``_guard`` holds it: that call goes straight to the user with
        the guard's reason, unclassified. Only the resolver's ``ask`` residue is
        classified. The resolver's required permissions ride any escalation so a
        session/permanent grant stays scoped to the call rather than the whole tool.
        """
        # The Host permission resolver settles first. A hard deny or a positive
        # allow (allowlist / ALWAYS grant, including one a guard holds) returns
        # below WITHOUT emitting a ``tool_classification`` event -- those calls were
        # never classified, so the approval-rejection metric's denominator is
        # classified calls only, not every gated call. Account for that when
        # defining the metric.
        required: tuple[JsonObject, ...] = ()
        outcome = await self._resolve_permission(action)
        if outcome.authorized_path is not None:
            self._resolved_authorized_paths[action.action_id] = outcome.authorized_path
        if outcome.decision == "deny":
            self._publish_gate(action, "policy_deny")
            self._record_approval_meta(action.action_id, "skip", "never", "never")
            self._resolved_authorized_paths.pop(action.action_id, None)
            return _failed_tool_action(
                action,
                code="tool_denied",
                message=outcome.reason or "Tool execution denied by approval policy",
            )
        tool_name = gated_tool_name(action)
        guard = self._guard(tool_name, action.call.arguments, outcome)
        if (policy := self._config.tool_policy) is not None:
            return await self._policy_gate(action, policy, outcome, guard)
        if outcome.decision == "allow" and guard is not None:
            return await self._guarded_allow(action, outcome, guard)
        guarded = guard.reason if guard is not None else None
        if outcome.decision == "allow" and guarded is None:
            self._publish_host_allow(action, outcome)
            self._record_approval_meta(action.action_id, "execute", "always", "smart")
            # A process read or stop is cleared by policy, not by anything
            # the user granted, so it carries no approval note -- one per
            # poll while tailing a process would be pure spam -- and it must
            # not reset the deny streak the escalation below counts on: a
            # call that guards nothing should not interrupt the streak of
            # calls that do.
            if tool_name not in _PROCESS_UNGATED_BUILTINS:
                self._smart_proceed(
                    action.action_id, "Auto-approved: allowed by your permission rules"
                )
            return None
        required = outcome.required_permissions

        self._reset_smart_counters_on_new_turn(action.turn_id)
        request = build_classification_request(
            action.call,
            judged=self.judged_request(),
            writable_roots=[str(root) for root in self._writable_roots()],
            project_roots=self._project_roots,
        )
        # Exact: it scopes what a human's session grant covers.
        key = (request.tool_name, request.args_hash())

        exact_grant = self._remembers_call(outcome, guard)
        if exact_grant or self._remembers_tool(action, outcome, guard):
            self._publish_gate(
                action,
                "session_grant_matched",
                grant_scope_kind="exact_call" if exact_grant else "tool",
            )
            self._emit_classification(
                action,
                tool_name=request.tool_name,
                verdict="allow",
                tier=ClassificationTier.SESSION,
                reason="",
                outcome=_AUTO_APPROVED,
            )
            self._record_approval_meta(action.action_id, "execute", "always", "smart")
            self._smart_proceed(action.action_id, "Approved earlier this session")
            return None

        result = await classify_tool_call(
            request,
            config=self._config,
            classifier_factory=self._classifier_factory,
            # Live config, so a mid-session selection change applies.
            classify_model=self._config.classifier_model or self._classify_model,
        )
        if guarded is not None and result.verdict == ClassificationVerdict.ALLOW:
            result = result.model_copy(
                update={"verdict": ClassificationVerdict.PROMPT, "reason": guarded}
            )
        if result.verdict == ClassificationVerdict.ALLOW:
            self._publish_gate(action, "classifier_allow", risk_level=result.risk_level)
            self._emit_result(action, request.tool_name, result, _AUTO_APPROVED)
            note = f"Auto-approved: {result.reason}" if result.reason else None
            self._record_approval_meta(action.action_id, "execute", "always", "smart")
            self._smart_proceed(action.action_id, note)
            return None

        reason = _also(
            result.reason or "Smart approve could not confirm this call is safe.",
            guarded,
        )
        if result.verdict == ClassificationVerdict.ERROR:
            # Unverifiable: never deny-and-continue silently -- ask the human now.
            return await self._smart_escalate(
                action,
                key,
                reason,
                result,
                required,
                prompt_source=guard.kind if guard is not None else "classifier_error",
                can_remember=guard is None or guard.can_remember,
                gate="classify" if guard is None else "guard",
            )

        self._smart_deny_consecutive += 1
        self._smart_deny_total += 1
        repeat_of_denied_call = key in self._smart_denied_keys
        self._smart_denied_keys.add(key)
        prompt_source = self._escalation_source(
            guard, result, repeat_of_denied_call=repeat_of_denied_call
        )
        if prompt_source is not None:
            return await self._smart_escalate(
                action,
                key,
                reason,
                result,
                required,
                prompt_source=prompt_source,
                can_remember=guard is None or guard.can_remember,
                gate="classify" if guard is None else "guard",
            )
        self._publish_gate(action, "classifier_deny", risk_level=result.risk_level)
        self._record_approval_meta(action.action_id, "skip", "never", "smart")
        self._emit_result(action, request.tool_name, result, _DENY_AND_CONTINUE)
        self._resolved_authorized_paths.pop(action.action_id, None)
        return _failed_tool_action(
            action,
            code="tool_denied",
            message=f"Smart approve blocked this action: {reason}.{_SMART_DENY_CONTINUE_HINT}",
        )

    async def _guarded_allow(
        self, action: GatedToolAction, outcome: PermissionOutcome, guard: _Guard
    ) -> RustEvent | None:
        """Ask the user about a call your rules allow but a guard holds, scoped to
        that call, without a classification or a denial counted.
        """
        key = call_key(gated_tool_name(action), classified_arguments(action.call))
        if self._remembers_call(outcome, guard):
            self._publish_gate(
                action, "session_grant_matched", grant_scope_kind="exact_call"
            )
            self._record_approval_meta(action.action_id, "execute", "always", "smart")
            self._smart_proceed(action.action_id, "Approved earlier this session")
            return None
        return await self._smart_escalate(
            action,
            key,
            guard.reason,
            None,
            outcome.required_permissions,
            prompt_source=guard.kind,
            can_remember=guard.can_remember,
            gate="guard",
        )

    def _escalation_source(
        self,
        guard: _Guard | None,
        result: RiskClassificationResult,
        *,
        repeat_of_denied_call: bool,
    ) -> PromptSource | None:
        """Why a risky call goes to the user, or None to deny it and continue."""
        if guard is not None:
            return guard.kind
        if result.user_authorized:
            return "classifier_prompt"
        if repeat_of_denied_call:
            return "repeat_of_denied"
        if (
            self._smart_deny_consecutive >= _SMART_DENY_CONSECUTIVE_LIMIT
            or self._smart_deny_total >= _SMART_DENY_TOTAL_LIMIT
        ):
            return "deny_streak"
        return None

    def _guard(
        self, tool_name: str, arguments: JsonObject, outcome: PermissionOutcome
    ) -> _Guard | None:
        """Why this call goes to the user whatever the classifier or a grant says.

        A path that decides what runs later is never auto-approved: writing one
        turns a single approved call into arbitrary future execution, which is
        how an agent would widen its own authority. A shell line is matched by
        the whole-line scan, even under a Host ``allow``, unless the Host
        matched the whole line to its read-only allowlist; a PowerShell line the
        Host allows runs as it would without this guard, since no scan here
        reads it. A shell write outside the
        session's writable roots goes to the user too, as a file-tool write there
        would: the classifier reads the command as text, and ``cat a <x/Users/me/y``
        reads like a file read. So does a write from a root the Host cannot place
        before the command runs: one it cannot check is not taken to be inside.
        So is a git push the Host holds, and a call that prints a whole
        secret-bearing file.

        Every guard also forbids remembering the answer, except a write to one
        skill or agent file under ``.vibe/skills`` or ``.vibe/agents`` (not
        ``.agents/skills``) and a push the Host says may be remembered: both are
        remembered as the exact call.
        """
        held = self._held_change(tool_name, arguments, outcome)
        if outcome.secret_dump is None:
            return held
        # Held for a write, the user still learns the call prints secrets.
        dump = _secret_dump_reason(tool_name, outcome.secret_dump)
        if held is None:
            return _Guard("secret_file_dump", dump)
        # The write guard held the call first: it stays the prompt's source.
        return _Guard(held.kind, f"{held.reason} {dump}")

    def _held_change(
        self, tool_name: str, arguments: JsonObject, outcome: PermissionOutcome
    ) -> _Guard | None:
        # An allowed PowerShell line runs as on main: no scan here reads it.
        protected = (
            None
            if outcome.decision == "allow" and outcome.powershell
            else protected_target(
                tool_name,
                arguments,
                shell_read_allowlisted=outcome.shell_read_allowlisted,
            )
        )
        if protected is not None:
            return _Guard(
                "protected_path_guard",
                protected_write_reason(tool_name, _printable(protected)),
                can_remember=tool_name in _WRITE_TOOLS
                and self._is_skill_or_agent_file(protected),
            )
        outside = self._outside_writable_roots(outcome.shell_write_paths)
        if outside is not None:
            return _Guard(
                "outside_roots_write",
                f"This writes {_printable(outside)}, outside the session's "
                "writable roots.",
            )
        unplaced = next(iter(outcome.unplaced_shell_writes), None)
        if unplaced is not None:
            return _Guard(
                "unplaced_write",
                f"This writes {_printable(unplaced)}, which cannot be checked "
                "against the session's writable roots before it runs.",
            )
        if outcome.git_hold is not None:
            return _Guard(
                outcome.git_hold.kind,
                _printable(outcome.git_hold.reason),
                can_remember=outcome.git_hold.can_remember,
            )
        return None

    def _is_skill_or_agent_file(self, path_text: str) -> bool:
        path = Path(path_text).expanduser()
        if ".." in path.parts:
            return False
        workspace = self._config.workspace
        if not path.is_absolute():
            path = workspace.cwd / path
        bases = [workspace.cwd, *workspace.roots, *self._writable_roots()]
        if workspace.path_space == "host":
            bases.append(Path.home())
        for base in bases:
            for kind in _SESSION_GRANTABLE_VIBE_DIRECTORIES:
                directory = base / ".vibe" / kind
                if path.is_relative_to(directory) and path != directory:
                    inner = path.relative_to(directory).as_posix()
                    return protected_target(_WRITE_TOOL, {"path": inner}) is None
        return False

    def _emit_result(
        self,
        action: GatedToolAction,
        tool_name: str,
        result: RiskClassificationResult | None,
        outcome: str,
        grant: ApprovalAnswer | None = None,
    ) -> None:
        if result is None:
            return
        self._emit_classification(
            action,
            tool_name=tool_name,
            verdict=result.verdict.value,
            tier=result.tier,
            reason=result.reason,
            outcome=outcome,
            latency_ms=result.latency_ms,
            model=result.model,
            risk_level=result.risk_level,
            user_authorization=result.user_authorization,
            approval_grant=grant.value if grant is not None else None,
            error=result.error,
            error_type=result.error_type,
        )

    def _emit_classification(  # noqa: PLR0913 - explicit classification fields
        self,
        action: GatedToolAction,
        *,
        tool_name: str,
        verdict: str,
        tier: ClassificationTier,
        reason: str,
        outcome: str,
        latency_ms: float = 0.0,
        model: str | None = None,
        risk_level: str | None = None,
        user_authorization: str | None = None,
        approval_grant: str | None = None,
        error: str | None = None,
        error_type: str | None = None,
    ) -> None:
        """Publish one classification to the telemetry side-channel (best-effort).

        ``outcome`` is the terminal decision for the call -- ``auto_approved``,
        ``deny_and_continue``, or an ``escalated_*`` value; ``escalated`` derives from
        it and drives the approval-rejection metric (share of calls reaching a human).
        A sink failure must never change the tool outcome, so any error is swallowed.

        ``approval_grant`` is the human's answer, kept orthogonal to ``outcome``
        because ``escalated_approved`` covers both a one-shot approve and a "remember
        for the session" -- answering the gate versus switching it off. It is absent
        when no human was asked.
        """
        self._amend_approval_record(
            action.action_id,
            classification={
                "verdict": verdict,
                "outcome": outcome,
                "reason": reason,
                "error": error,
                "risk_level": risk_level,
                "user_authorization": user_authorization,
                "approval_grant": approval_grant,
                "tier": tier.value,
                "classifier_model": model,
                "classifier_prompt_version": CLASSIFIER_PROMPT_VERSION,
                "latency_ms": round(latency_ms, 1),
            },
        )
        sink = self._classification_sink
        if sink is None:
            return
        payload: JsonObject = {
            "type": CLASSIFICATION_EVENT_TYPE,
            "tool_name": tool_name,
            "verdict": verdict,
            "tier": tier.value,
            # An error's reason quotes the provider; analytics takes error_type only.
            "reason": "" if verdict == ClassificationVerdict.ERROR else reason[:200],
            "outcome": outcome,
            "escalated": outcome.startswith("escalated"),
            "latency_ms": latency_ms,
            "classifier_model": model,
            "classifier_prompt_version": CLASSIFIER_PROMPT_VERSION,
            "risk_level": risk_level,
            "user_authorization": user_authorization,
            "approval_grant": approval_grant,
            "error_type": error_type,
            "session_id": self._session_id,
            "turn_id": action.turn_id,
            "call_id": action.call_id,
        }
        try:
            sink(payload)
        except Exception:  # telemetry is best-effort
            logger.warning(
                "Failed to publish tool classification telemetry", exc_info=True
            )

    async def _policy_gate(
        self,
        action: GatedToolAction,
        policy: ToolPolicy,
        outcome: PermissionOutcome,
        guard: _Guard | None,
    ) -> RustEvent | None:
        """Let the Host's ``tool_policy`` decide a ``classify`` call.

        The resolver has already run and did not deny. The Runtime still asks the
        human, keeps the human's session grants and writes the outcome onto the
        tool result; the policy decides everything else. A call ``_guard`` holds
        that the policy allows or asks about goes to the human with the guard's
        prompt, unless an answer the guard lets be remembered covers it; a
        policy deny stands.
        """
        tool_name = gated_tool_name(action)
        arguments = classified_arguments(action.call)
        key = call_key(tool_name, arguments)
        exact_grant = self._remembers_call(outcome, guard)
        granted = exact_grant or self._remembers_tool(action, outcome, guard)
        rules = ToolPolicyRules(
            # An exact-call grant first: the rules may also allow the call, but
            # only the grant says the user already approved this very call.
            allowed_by=(
                "session_grant"
                if granted
                else "rules"
                if outcome.decision == "allow"
                else None
            ),
            shell_write_paths=tuple(
                str(path)
                for path in outcome.shell_write_paths
                if self._outside_writable_roots((path,)) is not None
            ),
            unplaced_shell_writes=outcome.unplaced_shell_writes,
            writable_roots=tuple(str(root) for root in self._writable_roots()),
            project_roots=tuple(self._project_roots),
            shell_read_allowlisted=outcome.shell_read_allowlisted,
            secret_dump=outcome.secret_dump,
            powershell=outcome.powershell,
            git_hold=outcome.git_hold,
        )
        call = ToolPolicyCall(
            session_id=self._session_id,
            turn_id=action.turn_id,
            call_id=action.call_id,
            tool_name=tool_name,
            arguments=arguments,
            can_ask_user=self._request_approval is not None,
        )
        decision, failed = await self._policy_decision(policy, call, rules)
        if guard is not None and (
            isinstance(decision, ToolPolicyAskUser)
            or (isinstance(decision, ToolPolicyAllow) and not granted)
        ):
            return await self._policy_ask_user(
                action,
                policy,
                call,
                key,
                reason=guard.reason,
                approved_note=None,
                required=outcome.required_permissions,
                prompt_source=guard.kind,
                gate="guard",
                can_remember=guard.can_remember,
            )
        match decision:
            case ToolPolicyAllow(note=note):
                if granted:
                    self._publish_gate(
                        action,
                        "session_grant_matched",
                        grant_scope_kind="exact_call" if exact_grant else "tool",
                    )
                elif outcome.decision == "allow":
                    self._publish_host_allow(action, outcome)
                else:
                    self._publish_gate(action, "classifier_allow")
                self._record_approval_meta(
                    action.action_id, "execute", "always", "smart"
                )
                if note is not None:
                    self._record_approval_note(action.action_id, note)
                await self._settle_policy(
                    policy,
                    call,
                    action,
                    ToolPolicySettlement("allowed", "policy", None),
                )
                return None
            case ToolPolicyDeny(reason=reason):
                self._publish_gate(action, "classifier_deny")
                self._record_approval_meta(action.action_id, "skip", "never", "smart")
                await self._settle_policy(
                    policy, call, action, ToolPolicySettlement("denied", "policy", None)
                )
                self._resolved_authorized_paths.pop(action.action_id, None)
                return _failed_tool_action(action, code="tool_denied", message=reason)
            case ToolPolicyAskUser(reason=reason, approved_note=approved_note):
                return await self._policy_ask_user(
                    action,
                    policy,
                    call,
                    key,
                    reason=reason,
                    approved_note=approved_note,
                    required=outcome.required_permissions,
                    prompt_source="classifier_error" if failed else "classifier_prompt",
                )

    async def _policy_decision(
        self, policy: ToolPolicy, call: ToolPolicyCall, rules: ToolPolicyRules
    ) -> tuple[ToolPolicyDecision, bool]:
        """The policy's decision, and whether the policy failed to make one."""
        try:
            facts = conversation_facts(self.judged_request())
            decision = await policy.decide(call, rules, facts)
        except Exception:
            # Cancellation is not an Exception: an interrupted Turn cancels the
            # decision and the call, and nothing is settled.
            logger.warning(
                "Tool policy failed for %s; asking the user",
                call.tool_name,
                exc_info=True,
            )
            return (
                ToolPolicyAskUser(reason=_POLICY_FAILED_REASON, approved_note=None),
                True,
            )
        return decision, False

    async def _policy_ask_user(
        self,
        action: GatedToolAction,
        policy: ToolPolicy,
        call: ToolPolicyCall,
        key: tuple[str, str],
        *,
        reason: str,
        approved_note: str | None,
        required: tuple[JsonObject, ...],
        prompt_source: PromptSource,
        gate: ApprovalGate = "classify",
        can_remember: bool = True,
    ) -> RustEvent | None:
        if self._request_approval is None:
            self._publish_gate(action, "headless_deny")
            self._record_approval_meta(action.action_id, "skip", "ask", "user")
            await self._settle_policy(
                policy, call, action, ToolPolicySettlement("denied", "headless", None)
            )
            self._resolved_authorized_paths.pop(action.action_id, None)
            return _failed_tool_action(action, code="tool_denied", message=reason)
        self._publish_gate(action, prompt_source)
        grant = await self._ask_human(
            action, reason, required, can_remember=can_remember, gate=gate
        )
        if not grant.approved or isinstance(grant, ApprovalDenial):
            self._record_approval_meta(action.action_id, "skip", "ask", "user")
            await self._settle_policy(
                policy, call, action, ToolPolicySettlement("denied", "user", None)
            )
            self._resolved_authorized_paths.pop(action.action_id, None)
            return _failed_tool_action(
                action, code="tool_denied", message=denial_message(grant, reason)
            )
        self._record_approval_meta(action.action_id, "execute", "ask", "user")
        if approved_note is not None:
            self._record_approval_note(action.action_id, approved_note)
        await self._settle_policy(
            policy,
            call,
            action,
            ToolPolicySettlement("allowed", "user", _SETTLED_GRANTS[grant]),
        )
        return None

    async def _settle_policy(
        self,
        policy: ToolPolicy,
        call: ToolPolicyCall,
        action: GatedToolAction,
        settlement: ToolPolicySettlement,
    ) -> None:
        """Tell the policy how the call ended, and keep its record on the result.

        A failure here never changes the call's outcome: it is already decided.
        """
        try:
            record = await policy.settled(call, settlement)
        except Exception:
            logger.warning(
                "Tool policy failed to settle %s", call.tool_name, exc_info=True
            )
            return
        if record is not None:
            self._amend_approval_record(action.action_id, classification=record)

    def _reset_smart_counters_on_new_turn(self, turn_id: str) -> None:
        if turn_id == self._smart_turn_id:
            return
        self._smart_turn_id = turn_id
        self._smart_deny_consecutive = 0
        self._smart_deny_total = 0

    def _remembers_call(self, outcome: PermissionOutcome, guard: _Guard | None) -> bool:
        """Whether this session's user approved this exact call earlier, as the
        Host remembers it, and a guard holding it lets that answer cover it.
        """
        return self._session_id in outcome.call_remembered_by and (
            guard is None or guard.can_remember
        )

    def _remembers_tool(
        self, action: GatedToolAction, outcome: PermissionOutcome, guard: _Guard | None
    ) -> bool:
        """Whether this session's user approved every call of this provided tool
        earlier: a provided tool has no patterns to scope a grant to arguments.
        The Host reads no secret print in a provided call, so this never covers
        a guarded one.
        """
        return (
            guard is None
            and isinstance(action, RustProvidedToolCallAction)
            and self._session_id in outcome.tool_remembered_by
        )

    def _smart_proceed(self, action_id: str, note: str | None) -> None:
        """Let a classified call run: reset the deny streak and record the UI note.

        Returns ``None``; callers proceed by returning ``None`` from the gate after
        calling this, so a bare call reads as "record the note and let the tool run".
        """
        self._smart_deny_consecutive = 0
        if note is not None:
            self._record_approval_note(action_id, note)

    async def _smart_escalate(
        self,
        action: GatedToolAction,
        key: tuple[str, str],
        reason: str,
        result: RiskClassificationResult | None,
        required: tuple[JsonObject, ...] = (),
        *,
        prompt_source: PromptSource,
        can_remember: bool = True,
        gate: ApprovalGate = "classify",
    ) -> RustEvent | None:
        """Ask the human. Deny (or headless, with no responder) fails the call back to
        the model; approval runs it and, on a session/always grant, remembers it.

        ``required`` carries the resolver's per-call permissions so the callback the
        human answers scopes a session/permanent grant to the call, not the tool.
        """
        tool_name = key[0]
        risk_level = result.risk_level if result is not None else None
        if self._request_approval is None:
            self._publish_gate(action, "headless_deny", risk_level=risk_level)
            self._record_approval_meta(action.action_id, "skip", "ask", "user")
            self._emit_result(action, tool_name, result, _ESCALATED_HEADLESS_DENIED)
            self._resolved_authorized_paths.pop(action.action_id, None)
            return _failed_tool_action(action, code="tool_denied", message=reason)
        self._publish_gate(action, prompt_source, risk_level=risk_level)
        grant = await self._ask_human(
            action, reason, required, can_remember=can_remember, gate=gate
        )
        if not grant.approved:
            self._record_approval_meta(action.action_id, "skip", "ask", "user")
            self._emit_result(action, tool_name, result, _ESCALATED_DENIED, grant)
            self._resolved_authorized_paths.pop(action.action_id, None)
            return _failed_tool_action(
                action, code="tool_denied", message=denial_message(grant, reason)
            )
        self._record_approval_meta(action.action_id, "execute", "ask", "user")
        self._emit_result(action, tool_name, result, _ESCALATED_APPROVED, grant)
        self._smart_proceed(action.action_id, f"Approved: {reason}")
        return None

    def _apply_model_input(self, action: RustLLMCallAction) -> None:
        messages = action.model_input.messages
        if isinstance(messages, RustModelMessageReplace):
            self._messages = list(messages.messages)
            self._message_revision = messages.revision
        elif isinstance(messages, RustModelMessageAppend):
            if self._message_revision != messages.base_revision:
                raise RuntimeError("model message cache is out of date")
            self._messages = [*self._messages, *messages.messages]
            self._message_revision = messages.revision

        tools = action.model_input.tool_catalog
        if isinstance(tools, RustModelToolCatalogReplace):
            self._tools = ToolCatalogue(tools.tools)
            self._tool_revision = tools.revision
        elif isinstance(tools, RustModelToolCatalogKeep):
            if self._tool_revision is None:
                if tools.revision != 0:
                    raise RuntimeError("model tool cache is not initialized")
                self._tool_revision = 0
            elif self._tool_revision != tools.revision:
                raise RuntimeError("model tool cache is out of date")


def _with_arguments(
    tool_call: RustHookToolCall, arguments: JsonObject
) -> RustHookToolCall:
    return tool_call.model_copy(
        update={"call": tool_call.call.model_copy(update={"arguments": arguments})}
    )


async def run_pre_tool_call_hooks(
    selected: Sequence[tuple[str, PreToolCallHookHandler]],
    tool_call: RustHookToolCall,
    context: HookContext,
) -> RustPreToolCallContinue | RustHookSkip:
    """Run selected ``pre_tool_call`` hooks in order on one pending call.

    Each sees the arguments the previous one returned. A deny short-circuits:
    no later hook can un-skip the call, and the skip reason is what the caller
    is told.
    """
    for _, handler in selected:
        result = await handler(RustPreToolCallHookInput(tool_call=tool_call), context)
        output = result.output
        if isinstance(output, RustHookSkip):
            return output
        tool_call = _with_arguments(tool_call, output.effective_arguments)
    return RustPreToolCallContinue(effective_arguments=tool_call.call.arguments)


def _resolve_hooks[H](
    binding_ids: Sequence[str], registry: Mapping[str, H]
) -> list[tuple[str, H]]:
    """Resolve Core-selected binding IDs to registered hook bodies, in order.

    A binding whose handler is not registered is *skipped*, not fatal: on a crash-mid-turn
    resume the persisted bindings are kept for replay, but the user may have edited
    ``hooks.toml`` so a bound id no longer has a command. A duplicate id in one dispatch is
    still fatal -- that is a Core selection invariant violation, not config drift.
    """
    seen: set[str] = set()
    handlers: list[tuple[str, H]] = []
    for binding_id in binding_ids:
        if binding_id in seen:
            raise ValueError(f"Core selected duplicate hook binding {binding_id!r}")
        seen.add(binding_id)
        handler = registry.get(binding_id)
        if handler is None:
            logger.warning(
                "Skipping hook binding %r with no registered handler "
                "(hooks.toml changed since the session's bindings were persisted)",
                binding_id,
            )
            continue
        handlers.append((binding_id, handler))
    return handlers


def _select_for_tool[H](
    resolved: list[tuple[str, H]], call: RustExternalToolCall
) -> list[tuple[str, H]]:
    # Filtering here rather than inside the handler body is what keeps a non-matching
    # hook from emitting a run notice on every tool call.
    name = qualified_tool_name(call)
    return [
        (binding_id, handler)
        for binding_id, handler in resolved
        if not isinstance(handler, ToolScopedHook) or handler.selects(name)
    ]


def _select_for_agent[H](
    resolved: list[tuple[str, H]], agent: HookAgentIdentity
) -> list[tuple[str, H]]:
    # Filtering here rather than inside the handler body keeps a hook scoped to another
    # agent from emitting a run notice at the end of every turn.
    return [
        (binding_id, handler)
        for binding_id, handler in resolved
        if not isinstance(
            handler,
            AcceptOrRetryPostAgentHandler
            | AcceptOrRetryPostLlmHandler
            | AgentScopedHook
            | AgentScopedPreLlmHook,
        )
        or handler.selects(agent)
    ]


def _hook_name(binding_id: str, handler: object) -> str:
    """The name a user gave the hook, or its binding id when it has none."""
    name = getattr(handler, "name", None)
    return name if isinstance(name, str) else binding_id


def _retry_out_of_iterations(
    action: RustHookCallActionBase,
    scope: Literal["post_llm", "post_agent"],
    name: str,
    retry: RustCompletionHookRetry,
) -> RustHookFailedEvent:
    """Fail the turn: a hook asked for another try the turn has no model call for.

    The Core refuses such a retry, and accepting the response instead would ignore
    the hook, so the turn ends with a message naming the hook and its reason.
    """
    reason = " ".join(
        block.text
        for block in retry.feedback
        if isinstance(block, RustTextContentBlock)
    ).strip()
    return RustHookFailedEvent(
        action_id=action.action_id,
        error=RustProtocolError(
            code="hook_retry_out_of_iterations",
            message=(
                f"The {scope} hook {name!r} asked the model to try again, but the "
                f"turn has no steps left (max turns)"
                + (f": {reason}" if reason else ".")
            ),
            retryable=False,
            details=None,
        ),
    )


def _hook_pipeline_failed(
    action: RustHookCallActionBase, error: object
) -> RustHookFailedEvent:
    return RustHookFailedEvent(
        action_id=action.action_id,
        error=RustProtocolError(
            code="hook_pipeline_failed",
            message=str(error),
            retryable=False,
            details=None,
        ),
    )


def _unsupported_action(action: RustAction) -> RustEvent:
    error = RustProtocolError(
        code="unsupported_action",
        message=f"No local adapter is configured for {type(action).__name__}",
        retryable=False,
        details=None,
    )
    if isinstance(action, RustLLMCallAction):
        return RustCompletionFailedEvent(action_id=action.action_id, error=error)
    if isinstance(action, RustHookCallActionBase):
        return RustHookFailedEvent(action_id=action.action_id, error=error)
    if isinstance(
        action, RustRuntimeBuiltinToolCallAction | RustProvidedToolCallAction
    ):
        return _failed_tool_action(action, code=error.code, message=error.message)
    if isinstance(action, RustFilesystemAction):
        return RustFilesystemFailedEvent(action_id=action.action_id, error=error)
    raise TypeError(f"Unsupported action type: {type(action).__name__}")


def _content_addressed(path: Path, content: str) -> Path:
    """``path`` with a digest of ``content`` in its name.

    Core names a saved output after the tool and the model's call ID, which a
    provider can reuse in a later turn while the earlier turn still points the
    model at its file. A digest keeps a different output out of that file, and
    a retried write of the same output lands on the same one.
    """
    digest = hashlib.sha256(content.encode()).hexdigest()[:16]
    return path.with_name(f"{path.stem}-{digest}{path.suffix}")


def _replace_text_file(path: Path, content: str) -> None:
    # Offloaded tool results hold raw model output, so the directory and the
    # file are created owner-only; existing paths keep their current mode.
    path.parent.mkdir(parents=True, mode=PRIVATE_DIRECTORY_MODE, exist_ok=True)
    path.touch(mode=0o600, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _failed_tool_action(
    action: RustRuntimeBuiltinToolCallAction | RustProvidedToolCallAction,
    *,
    code: str,
    message: str,
) -> RustToolFailedEvent:
    return RustToolFailedEvent(
        action_id=action.action_id,
        call_id=action.call_id,
        result=RustToolFailureResult(
            error=RustProtocolError(
                code=code, message=message, retryable=False, details=None
            )
        ),
    )


__all__ = [
    "CLASSIFICATION_EVENT_TYPE",
    "GATE_EVENT_TYPE",
    "AcceptOrRetryPostAgentHandler",
    "AcceptOrRetryPostLlmHandler",
    "AgentScopedHook",
    "AgentScopedPreLlmHook",
    "ApprovalAnswer",
    "ApprovalDenial",
    "ApprovalGrant",
    "ApprovalRequester",
    "AutoRunReason",
    "ClassificationSink",
    "GateSink",
    "HookAgentIdentity",
    "HookApprovalCallback",
    "HookContext",
    "HookHandlers",
    "HookNoticeData",
    "HookNoticeEmitter",
    "PostAgentTurnHookHandler",
    "PostLlmCallHookHandler",
    "PostToolCallHookHandler",
    "PreAgentTurnHookHandler",
    "PreLlmCallHookHandler",
    "PreToolCallHookHandler",
    "PromptSource",
    "ProvidedToolExecutor",
    "ProvidedToolExecutorFactory",
    "PublicHistoryEntrySink",
    "ToolScopedHook",
    "build_local_action_executor",
    "foreign_binding_ids",
    "has_hook_handlers",
]
