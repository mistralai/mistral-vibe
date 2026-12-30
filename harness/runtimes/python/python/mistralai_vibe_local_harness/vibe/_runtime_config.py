from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, fields, replace
import math
import os
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol

from mistralai_vibe_local_harness.protocol import (
    RustCompactionPrompts,
    RustEnabledAgentTools,
    RustEnabledBackgroundProcesses,
    RustEnabledRuntimeToolFeature,
    RustHarnessConfig,
    RustHarnessSettings,
    RustMessage,
    RustRuntimeBuiltinToolName,
    RustToolDefinition,
)
from mistralai_vibe_local_harness.session_protocol import PublicRetryCategory
from mistralai_vibe_local_harness.vibe._completion_budget import (
    CompletionPricing,
    SharedCompletionBudget,
)
from mistralai_vibe_local_harness.vibe._credentials import (
    ProviderCredentialProvider,
    StaticProviderCredentials,
)
from mistralai_vibe_local_harness.vibe._instructions import IN_CONTEXT
from mistralai_vibe_local_harness.vibe._permissions import (
    PermissionResolver,
    RefusalUnderBypass,
)
from mistralai_vibe_local_harness.vibe._sandbox import (
    HelperCrashCount,
    SandboxAdapter,
    sandbox_path,
)
from mistralai_vibe_local_harness.vibe._ssl import ClientCertificate
from mistralai_vibe_local_harness.vibe._tool_policy import ToolPolicy
from mistralai_vibe_local_harness.vibe.completion_profile import (
    FIRST_OUTPUT_WAIT_SECONDS,
    REASONING_OFF,
    REQUIRED_MAX_TOKENS_FALLBACK,
    STREAM_IDLE_SECONDS,
    ReasoningSetting,
    ReasoningSupport,
    RequestReasoning,
    StreamGuard,
    WireFormat,
    request_reasoning,
)
from mistralai_vibe_local_harness.vibe.completion_profile.known_models import (
    instruction_bundle,
)

if TYPE_CHECKING:
    from mistralai_vibe_local_harness.session_api.app_server.session.models.configuration import (
        ExperimentalIdleStarts,
    )
    from mistralai_vibe_local_harness.vibe._genai_spans import LocalGenAISpanSink
    from mistralai_vibe_local_harness.vibe._http_pool import HttpTransportPool

# Off, a standard level, or a level of the model's own: sent as written.
type ThinkingLevel = ReasoningSetting

# "classify" defers to the smart-approve risk classifier at dispatch time; the
# other three are frozen decisions.
type ToolApprovalMode = Literal["allow", "ask", "deny", "classify"]

# ``classify`` names the smart-approve risk classifier's gate call, a
# Runtime-issued completion outside Core's LLM call actions (those stay
# ``agent`` or ``compaction``). It rides the same host seams so a Host
# attributes and counts it like any other completion.
type CompletionPurpose = Literal["agent", "compaction", "classify"]


@dataclass(frozen=True, slots=True)
class ProviderRetry:
    category: PublicRetryCategory
    detail: str
    delay_s: float
    retry_attempt: int


type ProviderRetryObserver = Callable[[ProviderRetry | None], Awaitable[None]]


class ProviderRetrySink(Protocol):
    """Reports one model call's retry: the Turn, the call (its action ID), and
    the retry, or None once that call's retry ended.

    The arguments are keyword-only: the Turn and call IDs are both strings, and
    a swap would show the retry under the wrong call.
    """

    async def __call__(
        self, *, turn_id: str, call_id: str, retry: ProviderRetry | None
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class ProviderStreamDelta:
    """One streamed chunk's visible fragments, straight off the provider stream.

    A chunk carries text, reasoning, part of a tool call, or several of them;
    the observer is not called for a chunk with none. ``tool_call`` only says
    that the chunk carries part of one: the call itself arrives in the result.
    """

    text: str = ""
    reasoning: str = ""
    tool_call: bool = False


# Per-chunk observer for a provider stream in progress. Emission is
# best-effort side traffic: the completion's terminal result is unaffected.
type ProviderDeltaObserver = Callable[[ProviderStreamDelta], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class CompletionDelta:
    """Provisional assistant output for one completion action.

    ``text`` and ``reasoning`` are fragments to append to the action's
    provisional history entries. ``restart`` discards everything projected so
    far for the action: a retried attempt must not leave the failed attempt's
    partial output in the public history.

    ``turn_id`` is required, unlike on the action it comes from: a provisional
    entry is settled by its turn's terminal observation, which matches on turn
    id, so one stamped ``None`` would stay in progress with no boundary able to
    close it.
    """

    action_id: str
    turn_id: str
    text: str = ""
    reasoning: str = ""
    restart: bool = False


# Host sink for provisional completion content. Called from the completion
# executor while the provider stream is live, so a slow sink delays the
# stream itself: keep projection work bounded.
type CompletionDeltaSink = Callable[[CompletionDelta], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class ToolOutputDelta:
    """Output a running tool Action printed since its previous delta.

    ``text`` is shown after what the Action's running entry already shows,
    until the Action's result replaces it. The model never reads it: it reads
    only the result.
    """

    action_id: str
    turn_id: str
    text: str


# Host sink for the output of a running tool Action. Called while the tool
# runs; best effort: a failing sink must not fail the tool call.
type ToolOutputSink = Callable[[ToolOutputDelta], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class ImageLimitRefusal:
    """A route refused an agent request for holding more images than it takes.

    ``limit`` is the route's limit: the one the provider named, or the fallback
    limit when its refusal named none. The route is the model at ``base_url``.
    """

    base_url: str
    model: str
    limit: int


# Host sink for an image limit refusal, called from the completion executor
# before the failed call returns to Core. Synchronous and best effort: it only
# records the limit, and the Host lowers the Session's limit between Turns.
type ImageLimitRefusalSink = Callable[[ImageLimitRefusal], None]


@dataclass(frozen=True, slots=True)
class RequestImages:
    """How a model call treats its images.

    ``limit`` is the image limit of the Core configuration the call was built under;
    the request keeps that many of the most recent images (8 without a limit).
    ``refusal_sink`` hears the route's limit when the provider refuses the call for
    holding more images than the route takes.
    """

    limit: int | None = None
    refusal_sink: ImageLimitRefusalSink | None = None


_NO_IMAGE_RULES = RequestImages()
# A one-item list, emptied when the call ends: a task or timer started during the
# call copies the context and can outlive it, and the copy must not keep the
# refusal sink, and through it the Session, alive.
_REQUEST_IMAGES: ContextVar[list[RequestImages] | None] = ContextVar(
    "request_images", default=None
)


def current_request_images() -> RequestImages:
    """The images of the model call running now (``request_images``)."""
    held = _REQUEST_IMAGES.get()
    return held[0] if held else _NO_IMAGE_RULES


@contextmanager
def request_images(images: RequestImages) -> Iterator[None]:
    """Run the model calls made inside with ``images``.

    One call's value, not the Session's: the executor sets it around each call.
    """
    held = [images]
    token = _REQUEST_IMAGES.set(held)
    try:
        yield
    finally:
        held.clear()
        _REQUEST_IMAGES.reset(token)


# Host sink for the provider request-correlation id, called once per completion.
type CorrelationIdSink = Callable[[str | None], None]

# Host source of provider request metadata, called once per completion with the
# call's purpose and iteration. Backend-neutral for the same reason as
# ``RequestSentTelemetry``: the runtime reports the call's shape and the Host
# owns the call-type taxonomy. A callable rather than a value because a Host may
# only learn part of its attribution -- its session id, say -- after this config
# is built.
type CompletionMetadataSource = Callable[[CompletionPurpose, int], Mapping[str, str]]
type AffinityIdSource = Callable[[], str | None]


@dataclass(frozen=True, slots=True)
class RequestSentTelemetry:
    """One completion's request shape, reported before the provider call.

    Only transport-neutral primitives cross to the Host. The Host maps
    ``purpose`` and ``iteration`` onto its call-type taxonomy and forwards the
    remaining request metrics once per provider call. ``turn_id`` is the turn
    an agent or compaction call serves, which tells a Session's own calls
    from its subagents' when they share one sink; utility completions have
    none. ``reasoning_effort`` is the reasoning setting the request sends, or
    ``off`` when it sends none.
    """

    model: str
    purpose: CompletionPurpose
    iteration: int
    nb_context_chars: int
    nb_context_messages: int
    nb_prompt_chars: int
    turn_id: str | None = None
    reasoning_effort: ReasoningSetting = REASONING_OFF


# Host sink for per-completion request telemetry, called once per LLM call.
type RequestSentSink = Callable[[RequestSentTelemetry], None]


@dataclass(frozen=True, slots=True)
class ModelRequest:
    """The model input of one agent completion, reported once the call succeeded.

    ``messages`` and ``tools`` are exactly what the completion sent: the
    assembled system prompt, the conversation, and the tool catalogue. A Host
    can measure them to explain what fills the model's context window; as only
    successful calls are reported, the newest input always pairs with the
    newest usage reading. They are shared with the Runtime, so a sink must not
    mutate them.
    ``turn_id`` is the turn the call serves, which tells a Session's own calls
    from its subagents' when they share one sink.
    ``refusal`` is set on a call the provider refused as over the context
    window, reported too so a Host can tell what filled it and what the
    provider said; such a call pairs with no usage. A refused in-turn
    compaction call is reported as well, with its ``purpose``: its model's
    window is the one the provider measured.
    """

    turn_id: str
    messages: tuple[RustMessage, ...]
    tools: tuple[RustToolDefinition, ...]
    refusal: str | None = None
    purpose: CompletionPurpose = "agent"


# Host sink for each agent completion's model input, called once per agent
# call, and for each in-turn compaction call the provider refused as too long,
# which its ``purpose`` and ``refusal`` mark.
type ModelRequestSink = Callable[[ModelRequest], None]

# The ways a provider response can break the tool call contract Core enforces,
# each named after the rejection it would cause.
type MalformedToolCallReason = Literal[
    "tool_call_finish_without_tool_call",
    "empty_tool_call_identity",
    "tool_call_with_non_tool_call_finish",
]


@dataclass(frozen=True, slots=True)
class MalformedToolCallsTelemetry:
    """One completion whose provider responses broke the tool call contract.

    Reported once, when the completion ends, and only when the adapters had to
    repair at least one response. ``reasons`` names each kind of repair made.
    ``nb_unusable_attempts`` counts the responses whose every tool call lacked a
    name, which the retry policy retries. ``nb_dropped_tool_calls`` counts the
    tool calls dropped for lacking a name. ``succeeded`` says whether the
    completion still produced a result. ``purpose``, ``iteration`` and
    ``turn_id`` mean what they mean on ``RequestSentTelemetry``.
    """

    model: str
    backend: str
    api_style: str
    purpose: CompletionPurpose
    iteration: int
    reasons: tuple[MalformedToolCallReason, ...]
    nb_unusable_attempts: int
    nb_dropped_tool_calls: int
    succeeded: bool
    turn_id: str | None = None


# Host sink for malformed tool call telemetry, called at most once per LLM call.
type MalformedToolCallsSink = Callable[[MalformedToolCallsTelemetry], None]


@dataclass(frozen=True, slots=True)
class LocalModelRoute:
    model: str = "mistral-vibe-cli-latest"
    temperature: float = 1.0
    thinking: ThinkingLevel = "off"
    # Nucleus sampling; None leaves it to the provider's default.
    top_p: float | None = None
    # The model's max output, sent as ``max_tokens`` where the format requires one
    # and the adapter config sets none of its own.
    max_output_tokens: int | None = None
    # What the model's window leaves for output once a request's input reaches
    # the compaction threshold; None when unknown.
    output_room: int | None = None
    # The model's reasoning levels; None when nobody knows them.
    reasoning: ReasoningSupport | None = None
    # The model picks its own temperature and top_p, so a request sends neither.
    picks_own_sampling: bool = False
    # Whether this Mistral-wire route accepts signed thinking blocks on replay.
    signed_thinking_blocks: bool = False
    # One request's own setting, such as the lowest for a summary; None keeps
    # ``thinking``.
    request_thinking: RequestReasoning | None = None
    pricing: CompletionPricing | None = None
    instruction_bundle: str | None = None

    def reasoning_setting(self, wire: WireFormat) -> ReasoningSetting | None:
        """The setting one request on this route sends; None leaves the field out."""
        return request_reasoning(
            wire, self.thinking, self.reasoning, self.request_thinking
        )


_DEFAULT_LOCAL_MODEL_ROUTE = LocalModelRoute()


def output_room(context_window: int, compaction_threshold: int) -> int | None:
    """What a request at the compaction threshold leaves the model for output.

    A server that checks input plus ``max_tokens`` against the window refuses
    more. A window with no room left at the threshold overflows on input
    alone, so it bounds nothing and the room is None.
    """
    room = context_window - compaction_threshold
    return room if room > 0 else None


@dataclass(frozen=True, slots=True)
class LocalProviderRoute:
    """A provider destination for a completion: where to send it and how to auth.

    Lets a utility completion (e.g. the smart-approve classifier) target a
    provider other than the session's active one — for example the cheap fast
    Mistral model while the coding session runs on Anthropic — without threading
    a second config through the completion adapters. The adapters still take one
    ``LocalRuntimeAdapterConfig``; the utility path overlays this route onto it.
    """

    provider: str
    backend: str
    api_style: str
    base_url: str
    credentials: ProviderCredentialProvider
    reasoning_field_name: str = "reasoning_content"
    emits_finish_reason: bool = True
    tool_result_images: bool = False
    extra_headers: Mapping[str, str] = field(default_factory=dict)
    project_id: str = ""
    region: str = ""


type CommandEnvironment = Literal[
    "disabled", "unix", "git_bash", "powershell", "in_memory_bash"
]
type ProcessAuthority = Literal["disabled", "host_shell", "sandbox"]
"""Where background processes run: nowhere, in the host shell, or in the
Session's Sandbox Environment."""
type PathSpace = Literal["host", "sandbox"]
"""Whose file system a Session's workspace paths name."""


@dataclass(frozen=True, slots=True)
class SessionWorkspace:
    """The canonical local workspace owned by one Harness Session.

    ``path_space`` says whose file system the paths name. Host paths are
    resolved; sandbox paths are normalized with :func:`sandbox_path` instead,
    as this host's file system may not hold them or may link them elsewhere.
    """

    cwd: Path = field(default_factory=Path.cwd)
    roots: tuple[Path, ...] = ()
    path_space: PathSpace = "host"

    def __post_init__(self) -> None:
        cwd = self._canonical(self.cwd)
        roots = tuple(dict.fromkeys(self._canonical(root) for root in self.roots))
        if not roots:
            roots = (cwd,)
        object.__setattr__(self, "cwd", cwd)
        object.__setattr__(self, "roots", roots)

    def moved_to(self, cwd: str | Path) -> SessionWorkspace:
        """Move the working directory without widening explicit access roots."""
        destination = self._canonical(Path(cwd))
        if destination == self.cwd:
            return self
        roots = tuple(destination if root == self.cwd else root for root in self.roots)
        return SessionWorkspace(
            cwd=destination, roots=roots, path_space=self.path_space
        )

    def _canonical(self, path: Path) -> Path:
        match self.path_space:
            case "host":
                return path.expanduser().resolve()
            case "sandbox":
                return sandbox_path(path)


@dataclass(frozen=True, slots=True)
class LocalRuntimeAdapterPorts:
    """Host-owned callbacks and live providers that must be rebound on fork."""

    credentials: ProviderCredentialProvider
    classifier_provider: LocalProviderRoute | None
    affinity_id: AffinityIdSource | None
    completion_metadata: CompletionMetadataSource | None
    permission_resolver: PermissionResolver | None
    correlation_id_sink: CorrelationIdSink | None
    request_sent_sink: RequestSentSink | None
    tool_policy: ToolPolicy | None = None
    refusal_under_bypass: RefusalUnderBypass | None = None
    malformed_tool_calls_sink: MalformedToolCallsSink | None = None
    model_request_sink: ModelRequestSink | None = None
    genai_span_sink: LocalGenAISpanSink | None = None
    sandbox: SandboxAdapter | None = None
    helper_crashes: HelperCrashCount = field(
        default_factory=HelperCrashCount, compare=False
    )
    http_transport_pool: HttpTransportPool | None = field(
        default=None, compare=False, repr=False
    )


def this_process_environment() -> Mapping[str, str]:
    """What a command on the host starts from when its Host gives no
    environment of its own (``LocalRuntimeAdapterConfig.base_env``).
    """
    return os.environ


_MIN_EXCERPT_CHARACTERS = 4


@dataclass(frozen=True, slots=True)
class OversizedResultPolicy:
    """When a tool result is saved to a file as it comes instead of being held.

    A provided tool's result whose JSON is longer than ``limit_bytes`` is written to the
    Session's saved outputs. The Runtime keeps a stand-in of about ``excerpt_characters``
    characters in its place, shrunk until it is under ``stand_in_max_characters``: the size
    above which the Core saves a result, which the stand-in must not reach or its path would
    sit in a second file.
    """

    limit_bytes: int
    excerpt_characters: int = 8_000
    stand_in_max_characters: int = 15_000

    def __post_init__(self) -> None:
        if (
            self.limit_bytes < 1
            or self.excerpt_characters < _MIN_EXCERPT_CHARACTERS
            or self.stand_in_max_characters < self.excerpt_characters
        ):
            raise ValueError(
                f"an oversized-result policy needs a positive limit, an excerpt of at least {_MIN_EXCERPT_CHARACTERS} characters and a stand-in cap above it"
            )


@dataclass(frozen=True, slots=True)
class LocalRuntimeAdapterConfig:
    provider: str = "mistral"
    # Selects the completion adapter family: "mistral" (Mistral SDK) or
    # "generic" (OpenAI-compatible / anthropic / openai-responses / vertex).
    backend: str = "mistral"
    # For the generic backend, the wire format of the endpoint. One of
    # "openai", "reasoning", "anthropic", "openai-responses", "vertex-anthropic",
    # "bedrock-anthropic".
    api_style: str = "openai"
    base_url: str = "https://api.mistral.ai/v1"
    # Replaces a frozen ``api_key``: a credential that can expire mid-session
    # cannot be a value resolved once at session open. The Host supplies a live
    # resolver; a standalone Harness or a test supplies a static token.
    credentials: ProviderCredentialProvider = field(
        default_factory=StaticProviderCredentials
    )
    # The active route's fields remain accepted for direct generic-adapter
    # callers. Runtime dispatch always selects an explicit route instead.
    model: str = "mistral-vibe-cli-latest"
    temperature: float = 1.0
    # Reasoning effort passed to reasoning-capable providers: "off" or a level.
    thinking: ThinkingLevel = "off"
    active_model: LocalModelRoute = field(default_factory=LocalModelRoute)
    # The name the user knows the active model by (its alias in the embedder's
    # config), reported to pre_llm hooks; None when the embedder has none.
    active_model_alias: str | None = None
    # The agent configuration this session runs: recorded in the transcript when it
    # changes, and matched by post_agent hooks. None disables the transcript record.
    active_agent: str | None = None
    compaction_model: LocalModelRoute = field(default_factory=LocalModelRoute)
    # Optional destination for the smart-approve classifier completion. The
    # classifier runs a fast Mistral model regardless of the session's active
    # model, so when the session runs on another provider (e.g. Anthropic) this
    # routes the classify call to Mistral with Mistral credentials. ``None``
    # keeps the classifier on the session provider (already Mistral).
    classifier_provider: LocalProviderRoute | None = None
    # Model for the classify gate; empty keeps the Runtime default. The gate pins
    # its own sampling settings, while pricing follows this selected model.
    classifier_model: str = ""
    classifier_pricing: CompletionPricing | None = None
    # The levels the embedder's config lists for ``classifier_model``. Used only
    # when the known-model table has no row for it, so the classifier can still
    # turn its reasoning off.
    classifier_reasoning: ReasoningSupport | None = None
    # Per-call classify budget. The gate blocks the tool on this completion and
    # calls are serialized, so a turn with N classified tools pays up to N of
    # these back to back. A timeout asks the user, never a silent allow.
    classifier_timeout_s: float = 10.0
    completion_budget: SharedCompletionBudget | None = None
    max_tokens: int | None = None
    # Caps sent as ``max_tokens`` on every agent or compaction request whatever
    # the format; None sends one only where the format requires it.
    agent_max_tokens: int | None = None
    compaction_max_tokens: int | None = None
    # How the Runtime shapes compaction requests. The names match the Vibe
    # settings. The first, in-context request reuses the conversation's prompt
    # prefix, tool catalog and reasoning; the standalone fallback always runs
    # without tools and without reasoning.
    # Reasoning, in estimated tokens, after which the in-context request is
    # abandoned so Core falls back to the standalone request. ``None`` lets it
    # reason up to the output cap.
    compaction_reasoning_limit_tokens: int | None = 32_000
    # OpenAI-compatible providers expose reasoning under different keys.
    reasoning_field_name: str = "reasoning_content"
    # Some OpenAI-compatible endpoints never emit a finish reason.
    emits_finish_reason: bool = True
    # Whether the endpoint takes images in a tool message, which the Chat
    # Completions spec does not allow. Off, tool results carry `[Image]` in
    # place of each image; an endpoint that takes them sets it to True.
    tool_result_images: bool = False
    # Extra static headers merged into every provider request.
    extra_headers: dict[str, str] = field(default_factory=dict)
    affinity_id: AffinityIdSource | None = None
    # Host attribution: full metadata goes in Mistral request bodies; generic
    # providers receive only session lineage headers.
    completion_metadata: CompletionMetadataSource | None = None
    # Vertex AI routing.
    project_id: str = ""
    region: str = ""
    # How long a response stream may wait for the model's first output. The
    # transport read timeout sits above it and above the idle limit.
    timeout_s: float = FIRST_OUTPUT_WAIT_SECONDS
    # Silence allowed once the model has produced output. ``None`` gives that
    # silence the first-output wait instead: some providers, Mistral included,
    # send a tool call in one piece once it is fully generated, so a long tool
    # call is a long silence that a short limit cannot tell apart from a stall.
    stream_idle_timeout_s: float | None = STREAM_IDLE_SECONDS
    # Seconds the computer is awake that a model call may spend retrying, counted
    # from the first failure after the computer last slept.
    retry_max_elapsed_time_s: float = 300.0
    # How old a model call may get, asleep time included, before a sleep of the
    # computer stops restarting ``retry_max_elapsed_time_s``: a turn survives a
    # night with the lid closed, not a week.
    retry_max_time_with_sleep_s: float = 86_400.0
    # How long, in seconds the computer is awake, a model call waits for a
    # provider credential the Host could not check yet (``ProviderAuthRequired``
    # with reason ``unavailable``) before the turn fails. Separate from
    # ``retry_max_elapsed_time_s``: no request has been sent yet. The last 5 s
    # are left for the last check, so a budget of 5 s or less fails at once.
    credential_wait_s: float = 120.0
    # Verify provider certificates with the operating system's trust store (the
    # macOS Keychain, for example) instead of OpenSSL's default roots plus
    # Certifi. That store also skips the strict chain checks of Python's
    # default context, which some private CAs fail.
    enable_system_trust_store: bool = False
    # Presented to a provider that asks for a client certificate (mTLS).
    client_certificate: ClientCertificate | None = None
    workspace: SessionWorkspace = field(default_factory=SessionWorkspace)
    # Saves a provided tool's result above its limit to a file before the Runtime journals it
    # or the Harness Core reads it. ``None``: the result goes on as it is. A Session whose tools
    # run in a Sandbox Environment never saves one.
    oversized_results: OversizedResultPolicy | None = None
    # What commands run on the host add to ``base_env``. Commands in a Sandbox
    # Environment run with the sandbox's own environment and never see it.
    env: dict[str, str] = field(default_factory=dict)
    # The environment commands run on the host start from: the bash tool, the
    # login shell it reads, background processes and hooks. It is called at
    # each start, so a Host that changes what children see (a credential
    # removed, a session's own variables) reaches the next command of a
    # running Session. By default, this process's whole environment
    # (``this_process_environment``), credentials included: a Host whose
    # commands must not see some of it passes its own.
    base_env: Callable[[], Mapping[str, str]] = this_process_environment
    command_environment: CommandEnvironment = "unix"
    shell: str | None = None
    process_authority: ProcessAuthority = "disabled"
    release_processes_on_completion: Callable[[str], bool] | None = None
    bypass_approval: bool = False
    # "classify" routes the call through the smart-approve risk classifier at
    # dispatch time; unlike the frozen ask/allow/deny gates it can be flipped on
    # or off mid-session via apply_adapter_config, so switching modes works live.
    tool_modes: dict[RustRuntimeBuiltinToolName, ToolApprovalMode] = field(
        default_factory=dict
    )
    # Provided/MCP tools have no per-name entry in tool_modes, so a single mode gates
    # them all. Per-tool decisions come from ``permission_resolver`` instead, and a
    # Host can override the mode per group via ``configure_provided_tool_executor``.
    provided_tool_mode: ToolApprovalMode = "allow"
    # The bar of the tools a Session API client declares in ``AgentHarnessState.tools``.
    # The Host's own modes never apply to them, since the client chooses the names.
    # It acts as ``provided_tool_mode`` does: ``ask`` asks the permission resolver,
    # then the user; ``classify`` gates through the risk classifier after the
    # resolver's rules; ``bypass_approval`` turns ``ask`` into ``allow``. A host
    # that serves its own tools as declared ones gives it the mode it registers
    # them with, so they are approved as when it registers them.
    declared_tool_mode: ToolApprovalMode = "allow"
    # Subagent admission limits for the session's controller, resolved into
    # ``SubagentLimits`` when the subagent configuration is built. ``None``
    # keeps the Runtime default.
    subagent_max_children: int | None = None
    subagent_max_concurrent_turns: int | None = None
    # Whether a stop holds the Turns the Session starts on its own; ``None``, off.
    # ``None`` rather than an all-off default, so a process the Session API does not
    # serve loads none of its modules.
    idle_starts: ExperimentalIdleStarts | None = None
    # Experimental, the Session API's ``builtins.wake_idle_on_commands``: a child's result
    # starts a Turn in its idle parent, and a background process's end one in the idle root
    # Session. A CLI child cannot send its parent a message, so no message starts one.
    wake_idle_on_commands: bool = False
    # Whether the Session API serves this session. Only then does the Runtime
    # record the Session API facts and save them in the Session file.
    session_api: bool = False
    execution_metadata_limit: int = 1_000
    # Host-bound per-call permission resolver: refines an ``ask`` call into allow/ask/deny
    # (main's Vibe rules — .env prompt, denylists, allowlist grants), named by a builtin's
    # name or a provided tool's full route. Under smart approve it runs first, and only
    # its ``ask`` residue is classified.
    permission_resolver: PermissionResolver | None = None
    # Host-bound check of a shell command that ``bypass_approval`` runs unasked:
    # the reason it is refused all the same, or None to run it.
    refusal_under_bypass: RefusalUnderBypass | None = None
    # Host-bound decision for ``classify`` calls. When set, it decides each call the
    # resolver does not deny, in place of the built-in classifier.
    tool_policy: ToolPolicy | None = None
    correlation_id_sink: CorrelationIdSink | None = None
    request_sent_sink: RequestSentSink | None = None
    malformed_tool_calls_sink: MalformedToolCallsSink | None = None
    model_request_sink: ModelRequestSink | None = None
    genai_span_sink: LocalGenAISpanSink | None = None
    skills: Mapping[str, str] = field(default_factory=dict)
    # Where workspace file and shell tools run. None runs them on this host;
    # an adapter runs them in its Sandbox Environment, whose paths ``workspace``
    # then names. Session storage, attachments, provided tools, MCP servers
    # and hooks stay on the host either way. A saved tool output is recorded
    # in Session storage and copied to where the tools run.
    sandbox: SandboxAdapter | None = None
    # The tool helper's crashes in a row in ``sandbox``, shared by every
    # Session whose tools run there (see ``HelperCrashCount``).
    helper_crashes: HelperCrashCount = field(
        default_factory=HelperCrashCount, compare=False
    )
    http_transport_pool: HttpTransportPool | None = field(
        default=None, compare=False, repr=False
    )

    def __post_init__(self) -> None:
        if self.execution_metadata_limit < 1:
            raise ValueError("execution_metadata_limit must be positive")
        for name in ("agent_max_tokens", "compaction_max_tokens"):
            cap = getattr(self, name)
            if cap is not None and cap < 1:
                raise ValueError(f"{name} must be positive")
        if (
            self.compaction_reasoning_limit_tokens is not None
            and self.compaction_reasoning_limit_tokens < 1
        ):
            raise ValueError("compaction_reasoning_limit_tokens must be positive")
        if self.credential_wait_s < 0:
            raise ValueError("credential_wait_s must not be negative")
        if isinstance(self.classifier_timeout_s, bool) or not (
            self.classifier_timeout_s > 0 and math.isfinite(self.classifier_timeout_s)
        ):
            raise ValueError("classifier_timeout_s must be a positive finite number")
        if self.retry_max_time_with_sleep_s < 0:
            raise ValueError("retry_max_time_with_sleep_s must not be negative")
        if self.subagent_max_children is not None and self.subagent_max_children < 1:
            raise ValueError("subagent_max_children must be positive")
        if (
            self.subagent_max_concurrent_turns is not None
            and self.subagent_max_concurrent_turns < 1
        ):
            raise ValueError("subagent_max_concurrent_turns must be positive")
        # ``sandbox`` decides where tools run; the workspace and the process
        # tools have to agree with it.
        if self.workspace.path_space != self.path_space:
            raise ValueError(
                f"a {self.path_space} session cannot use a workspace of "
                f"{self.workspace.path_space} paths"
            )
        if self.sandbox is not None and self.process_authority == "host_shell":
            raise ValueError(
                "a sandboxed session cannot run processes in the host shell"
            )
        if self.sandbox is None and self.process_authority == "sandbox":
            raise ValueError("sandbox processes need a sandboxed session")
        direct_route = LocalModelRoute(
            model=self.model, temperature=self.temperature, thinking=self.thinking
        )
        active_model = self.active_model
        if (
            active_model == _DEFAULT_LOCAL_MODEL_ROUTE
            and direct_route != _DEFAULT_LOCAL_MODEL_ROUTE
        ):
            active_model = direct_route
        compaction_model = self.compaction_model
        if compaction_model == _DEFAULT_LOCAL_MODEL_ROUTE:
            compaction_model = active_model
        object.__setattr__(self, "active_model", active_model)
        object.__setattr__(self, "compaction_model", compaction_model)
        object.__setattr__(self, "model", active_model.model)
        object.__setattr__(self, "temperature", active_model.temperature)
        object.__setattr__(self, "thinking", active_model.thinking)

    @property
    def path_space(self) -> PathSpace:
        """Whose file system the workspace paths name."""
        return "host" if self.sandbox is None else "sandbox"

    @classmethod
    def at(
        cls,
        cwd: str | Path,
        *additional_roots: str | Path,
        roots: tuple[str | Path, ...] = (),
        **config: object,
    ) -> LocalRuntimeAdapterConfig:
        """Build a config rooted at ``cwd`` without duplicating workspace fields.

        With a ``sandbox``, ``cwd`` and the roots are paths in its Sandbox
        Environment.
        """
        if additional_roots and roots:
            raise ValueError(
                "pass workspace roots positionally or by keyword, not both"
            )
        configured_roots = additional_roots or roots
        return replace(
            cls(),
            workspace=SessionWorkspace(
                cwd=Path(cwd),
                roots=tuple(Path(root) for root in configured_roots),
                path_space="host" if config.get("sandbox") is None else "sandbox",
            ),
            **config,
        )

    def request_headers(self) -> dict[str, str]:
        headers = dict(self.extra_headers)
        affinity_id = self.affinity_id() if self.affinity_id is not None else None
        if affinity_id:
            headers = {
                name: value
                for name, value in headers.items()
                if name.lower() != "x-affinity"
            }
            headers["x-affinity"] = affinity_id
        return headers

    def stream_guard(self) -> StreamGuard:
        """A guard for one response stream, with this config's limits."""
        idle_s = self.stream_idle_timeout_s
        return StreamGuard(self.timeout_s, self.timeout_s if idle_s is None else idle_s)

    def output_token_cap(
        self, route: LocalModelRoute, *, required: bool = False
    ) -> int | None:
        """The ``max_tokens`` one request on ``route`` sends, or None for none.

        ``max_tokens`` wins when set, so a caller that pins a short completion
        keeps its cap whatever the model allows. Otherwise only a format that
        requires the field sends it: the model's max output, else a fixed
        fallback.
        """
        if self.max_tokens is not None:
            return self.max_tokens
        if not required:
            return None
        return route.max_output_tokens or REQUIRED_MAX_TOKENS_FALLBACK

    def with_workspace(self, workspace: SessionWorkspace) -> LocalRuntimeAdapterConfig:
        """Return this config projected onto the Session's canonical workspace."""
        if self.workspace == workspace:
            return self
        return replace(self, workspace=workspace)

    def fork_ports(self) -> LocalRuntimeAdapterPorts:
        """Project the Host-owned values that a child Session must receive anew."""
        return LocalRuntimeAdapterPorts(
            credentials=self.credentials,
            classifier_provider=self.classifier_provider,
            affinity_id=self.affinity_id,
            completion_metadata=self.completion_metadata,
            permission_resolver=self.permission_resolver,
            tool_policy=self.tool_policy,
            refusal_under_bypass=self.refusal_under_bypass,
            correlation_id_sink=self.correlation_id_sink,
            request_sent_sink=self.request_sent_sink,
            malformed_tool_calls_sink=self.malformed_tool_calls_sink,
            model_request_sink=self.model_request_sink,
            genai_span_sink=self.genai_span_sink,
            sandbox=self.sandbox,
            helper_crashes=self.helper_crashes,
            http_transport_pool=self.http_transport_pool,
        )

    def forked_with(
        self, *, workspace: SessionWorkspace, ports: LocalRuntimeAdapterPorts
    ) -> LocalRuntimeAdapterConfig:
        """Keep this Session's behavior while assigning the child's ownership."""
        _validate_fork_field_partition()
        return replace(
            self,
            workspace=workspace,
            release_processes_on_completion=None,
            credentials=ports.credentials,
            classifier_provider=ports.classifier_provider,
            affinity_id=ports.affinity_id,
            completion_metadata=ports.completion_metadata,
            permission_resolver=ports.permission_resolver,
            tool_policy=ports.tool_policy,
            refusal_under_bypass=ports.refusal_under_bypass,
            correlation_id_sink=ports.correlation_id_sink,
            request_sent_sink=ports.request_sent_sink,
            malformed_tool_calls_sink=ports.malformed_tool_calls_sink,
            model_request_sink=ports.model_request_sink,
            genai_span_sink=ports.genai_span_sink,
            sandbox=ports.sandbox,
            helper_crashes=ports.helper_crashes,
            http_transport_pool=ports.http_transport_pool,
        )


_LOCAL_RUNTIME_ADAPTER_BEHAVIOR_FIELDS = frozenset({
    "provider",
    "backend",
    "api_style",
    "base_url",
    "model",
    "temperature",
    "thinking",
    "active_model",
    "active_model_alias",
    "active_agent",
    "compaction_model",
    "classifier_model",
    "classifier_pricing",
    "classifier_reasoning",
    "classifier_timeout_s",
    "completion_budget",
    "max_tokens",
    "agent_max_tokens",
    "compaction_max_tokens",
    "compaction_reasoning_limit_tokens",
    "reasoning_field_name",
    "emits_finish_reason",
    "tool_result_images",
    "extra_headers",
    "project_id",
    "region",
    "timeout_s",
    "stream_idle_timeout_s",
    "retry_max_elapsed_time_s",
    "retry_max_time_with_sleep_s",
    "credential_wait_s",
    "enable_system_trust_store",
    "client_certificate",
    "env",
    "base_env",
    "command_environment",
    "shell",
    "process_authority",
    "release_processes_on_completion",
    "bypass_approval",
    "tool_modes",
    "provided_tool_mode",
    "declared_tool_mode",
    "subagent_max_children",
    "subagent_max_concurrent_turns",
    "idle_starts",
    "wake_idle_on_commands",
    "session_api",
    "execution_metadata_limit",
    "skills",
    "oversized_results",
})


def _validate_fork_field_partition() -> None:
    actual = {field.name for field in fields(LocalRuntimeAdapterConfig)}
    ports = {field.name for field in fields(LocalRuntimeAdapterPorts)}
    classified = _LOCAL_RUNTIME_ADAPTER_BEHAVIOR_FIELDS | ports | {"workspace"}
    if actual != classified:
        missing = sorted(actual - classified)
        stale = sorted(classified - actual)
        raise RuntimeError(
            "LocalRuntimeAdapterConfig fork ownership is incomplete: "
            f"unclassified={missing}, unknown={stale}"
        )


@dataclass(frozen=True, slots=True)
class SessionConfig:
    """The paired Core and local execution configuration for one Session."""

    core: RustHarnessConfig
    local: LocalRuntimeAdapterConfig


def with_model_prompts(
    config: RustHarnessConfig, adapter: LocalRuntimeAdapterConfig | None
) -> RustHarnessConfig:
    if adapter is None:
        return config
    route = adapter.compaction_model
    bundle = route.instruction_bundle or instruction_bundle(route.model)
    instruction = IN_CONTEXT.get(bundle) if bundle is not None else None
    compaction = RustCompactionPrompts(in_context=instruction) if instruction else None
    if config.settings.prompts.compaction == compaction:
        return config
    prompts = config.settings.prompts.model_copy(update={"compaction": compaction})
    settings = config.settings.model_copy(update={"prompts": prompts})
    return config.model_copy(update={"settings": settings})


def with_idle_start_guidance(
    config: RustHarnessConfig, adapter: LocalRuntimeAdapterConfig | None, *, root: bool
) -> RustHarnessConfig:
    """``config`` telling the model which inputs start its next Turn while it is idle.

    A child's result, and a background process's end for a ``root`` Session, under
    ``wake_idle_on_commands``: a subagent Session never starts a Turn on its own. Applied wherever a Session's Core takes its
    settings, as at a restore or a reload.
    """
    config = with_model_prompts(config, adapter)
    tools_update: dict[str, object] = {}
    subagents = _updated_child_result_wakes(config.settings.tools.subagents, adapter)
    if subagents is not None:
        tools_update["subagents"] = subagents
    wakes = root and adapter is not None and adapter.wake_idle_on_commands
    processes = config.settings.tools.background_processes
    if isinstance(processes, RustEnabledRuntimeToolFeature) and wakes != (
        isinstance(processes, RustEnabledBackgroundProcesses)
        and processes.ends_wake_idle_agent
    ):
        # Off, the feature stays the plain one an embedder builds, so the setting reads as
        # configured.
        tools_update["background_processes"] = (
            RustEnabledBackgroundProcesses(ends_wake_idle_agent=True)
            if wakes
            else RustEnabledRuntimeToolFeature()
        )
    return _with_tools_update(config, tools_update)


def with_child_result_wakes(
    config: RustHarnessConfig, adapter: LocalRuntimeAdapterConfig | None
) -> RustHarnessConfig:
    """``config`` telling the model whether a child's result starts its next Turn.

    That is ``wake_idle_on_commands`` of the adapter the Runtime runs under
    (none starts nothing): Core words the agent tools' guidance after
    ``children_wake_idle_parent``.
    """
    config = with_model_prompts(config, adapter)
    subagents = _updated_child_result_wakes(config.settings.tools.subagents, adapter)
    if subagents is None:
        return config
    return _with_tools_update(config, {"subagents": subagents})


def _updated_child_result_wakes(
    agents: object, adapter: LocalRuntimeAdapterConfig | None
) -> RustEnabledAgentTools | None:
    wakes = adapter is not None and adapter.wake_idle_on_commands
    if (
        not isinstance(agents, RustEnabledAgentTools)
        or agents.children_wake_idle_parent == wakes
    ):
        return None
    return agents.model_copy(update={"children_wake_idle_parent": wakes})


def keeping_creation_agent_tools(
    live: RustHarnessSettings, settings: RustHarnessSettings
) -> RustHarnessSettings:
    """``settings`` with ``live``'s agent tools, except the two idle-wake fields Core lets change after creation."""
    current = live.tools.subagents
    wanted = settings.tools.subagents
    if not isinstance(current, RustEnabledAgentTools) or not isinstance(
        wanted, RustEnabledAgentTools
    ):
        return settings
    kept = current.model_copy(
        update={
            "idle_message_starts": wanted.idle_message_starts,
            "children_wake_idle_parent": wanted.children_wake_idle_parent,
            "concurrent_child_turn_limit": wanted.concurrent_child_turn_limit,
            "max_depth": wanted.max_depth,
            "current_depth": wanted.current_depth,
        }
    )
    if kept == wanted:
        return settings
    return settings.model_copy(
        update={"tools": settings.tools.model_copy(update={"subagents": kept})}
    )


def with_agent_operations_of(
    template: RustHarnessSettings, settings: RustHarnessSettings
) -> RustHarnessSettings:
    """``settings`` with ``template``'s agent operations, which a new Session picks."""
    current = settings.tools.subagents
    wanted = template.tools.subagents
    if (
        not isinstance(current, RustEnabledAgentTools)
        or not isinstance(wanted, RustEnabledAgentTools)
        or current.operations == wanted.operations
    ):
        return settings
    agents = current.model_copy(update={"operations": list(wanted.operations)})
    return settings.model_copy(
        update={"tools": settings.tools.model_copy(update={"subagents": agents})}
    )


def _with_tools_update(
    config: RustHarnessConfig, update: dict[str, object]
) -> RustHarnessConfig:
    if not update:
        return config
    return config.model_copy(
        update={
            "settings": config.settings.model_copy(
                update={"tools": config.settings.tools.model_copy(update=update)}
            )
        }
    )


__all__ = [
    "AffinityIdSource",
    "CommandEnvironment",
    "CompletionDelta",
    "CompletionDeltaSink",
    "CompletionMetadataSource",
    "CompletionPurpose",
    "CorrelationIdSink",
    "ImageLimitRefusal",
    "ImageLimitRefusalSink",
    "LocalModelRoute",
    "LocalProviderRoute",
    "LocalRuntimeAdapterConfig",
    "LocalRuntimeAdapterPorts",
    "MalformedToolCallReason",
    "MalformedToolCallsSink",
    "MalformedToolCallsTelemetry",
    "ModelRequest",
    "ModelRequestSink",
    "OversizedResultPolicy",
    "ProcessAuthority",
    "ProviderDeltaObserver",
    "ProviderStreamDelta",
    "RequestImages",
    "RequestSentSink",
    "RequestSentTelemetry",
    "SessionConfig",
    "SessionWorkspace",
    "ThinkingLevel",
    "ToolApprovalMode",
    "ToolOutputDelta",
    "ToolOutputSink",
    "current_request_images",
    "request_images",
    "this_process_environment",
]
