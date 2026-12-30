from __future__ import annotations

import asyncio
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Coroutine,
    Mapping,
)
from contextlib import aclosing, asynccontextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial, wraps
import os
from pathlib import Path
import re
import signal
import sys
import time
from types import CoroutineType
from typing import Any, Literal, cast, override
from uuid import uuid4

from acp import (
    PROTOCOL_VERSION,
    Client,
    InitializeResponse,
    LoadSessionResponse,
    NewSessionResponse,
    PromptResponse,
    RequestError,
    SetSessionModeResponse,
    run_agent,
)
from acp.schema import (
    AcceptElicitationResponse,
    AcpMcpServer,
    AgentAuthCapabilities,
    AgentCapabilities,
    AllowedOutcome,
    AuthenticateResponse,
    ClientCapabilities,
    CloseSessionResponse,
    ConfigOptionUpdate,
    Cost,
    DeleteSessionResponse,
    ElicitationBooleanPropertySchema,
    ElicitationFormSessionMode,
    ElicitationIntegerPropertySchema,
    ElicitationMultiSelectPropertySchema,
    ElicitationNumberPropertySchema,
    ElicitationOtherPropertySchema,
    ElicitationSchema,
    ElicitationStringPropertySchema,
    EnumOption,
    ForkSessionResponse,
    HttpMcpServer,
    Implementation,
    InitialSessionConfigOption1,
    InitialSessionConfigOption2,
    ListSessionsResponse,
    LogoutCapabilities,
    LogoutResponse,
    McpCapabilities,
    McpServerStdio,
    PromptCapabilities,
    ResumeSessionResponse,
    SessionCapabilities,
    SessionCloseCapabilities,
    SessionConfigOptionBoolean,
    SessionConfigOptionSelect,
    SessionDeleteCapabilities,
    SessionForkCapabilities,
    SessionInfo,
    SessionInfoUpdate,
    SessionListCapabilities,
    SessionModeState,
    SessionResumeCapabilities,
    SessionTitleCapabilities,
    SetSessionConfigOptionResponse,
    SetSessionTitleResponse,
    SseMcpServer,
    StopReason,
    SystemPrompt,
    TerminalAuthMethod,
    TitledMultiSelectItems,
    Usage,
    UsageUpdate,
)
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from vibe import __version__
from vibe.acp._schema import ContentBlock
from vibe.acp._unsupported_methods import UnsupportedAgentMethods
from vibe.acp.acp_logger import acp_message_observer
from vibe.acp.auth import (
    OIDC_POLL_SECONDS,
    AcpAuthController,
    ApiKeyPersister,
    ApiKeyRemover,
    AuthMechanismLoader,
    BrowserSignInServiceFactory,
    CredentialsPersister,
    OidcCustomerIdFetcher,
    OnboardingContextLoader,
    TenantDomainResolver,
)
from vibe.acp.commands import AcpCommandController, AcpCommandRegistry, RetryTurn
from vibe.acp.content import ProjectedPrompt, project_prompt
from vibe.acp.exceptions import (
    ConfigurationError,
    InternalError,
    InvalidRequestError,
    NotImplementedMethodError,
    SessionEndedError,
    SessionNotFoundError,
    SessionOpenElsewhereError,
    TurnAlreadyRunningError,
    UnauthenticatedError,
    budget_denial_message,
    from_app_server_error,
    from_public_error,
    is_aborted_model_stream,
    is_disk_full,
    is_disk_read_only,
    is_network_failure,
    is_prompt_input_refusal,
    is_session_busy,
    is_stalled_model_stream,
    is_usage_limit,
    session_holder_pid,
)
from vibe.acp.models import (
    ConfigSchemaResponse,
    ConnectorAuthUrlResponse,
    ConnectorRequest,
    ConnectorsListRequest,
    ConnectorsListResponse,
    ConnectorsRefreshRequest,
    ConnectorsToggleRequest,
)
from vibe.acp.oidc_setup import AppServerOidcSetup, OidcSetupPort
from vibe.acp.session import AcpSession, resolve_app_server_cwd
from vibe.acp.session_updates import (
    permission_tool_call,
    replay_session_updates,
    session_updates_for_event,
    todo_plan_removed,
)
from vibe.acp.tool_io import AcpClientToolHandler
from vibe.acp.user_display_content import (
    USER_DISPLAY_CONTENT_META_KEY,
    parse_user_display_content_metadata,
)
from vibe.acp.utils import (
    ToolOption,
    build_agent_config,
    build_mode_state,
    build_model_config,
    build_permission_options,
    is_jetbrains_client,
    is_mistral_vscode_client,
    is_t3_code_client,
    make_thinking_response,
)
from vibe.app_server._auth_context import OnboardingContextReader
from vibe.app_server._execution import run_to_the_end
from vibe.app_server._integration_resources import MCPResource
from vibe.app_server._model import ProtocolModel
from vibe.app_server._service_resources import VoiceNotificationListener
from vibe.app_server.client import AppServerConnectionClosed
from vibe.app_server.config import ConfigView
from vibe.app_server.events import (
    AppServerEvent,
    CallbackRequested,
    ServerWarning,
    SessionUpdated,
    StatsUpdated,
    TurnCompleted,
    TurnRetrying,
)
from vibe.app_server.host import AppServerHost
from vibe.app_server.local import (
    ClientDescriptor,
    LocalHarnessHost,
    LocalHarnessOptions,
    NewSessionIntent,
    ResumeSessionIntent,
)
from vibe.app_server.models import (
    ApprovalCallbackDetail,
    ApprovalCallbackOutput,
    ApprovalDecision,
    ApprovalDecisionType,
    ImageAttachment,
    MCPState,
    MentionStats,
    PathGrantScope,
    PublicCallbackEntry,
    PublicRetryCategory,
    PublicTurn,
    PublicTurnStatus,
    TokenUsage,
    TurnErrorCode,
    TurnStop,
    UserInputCallbackDetail,
    UserInputCallbackOutput,
    turn_stop,
)
from vibe.app_server.protocol import (
    INTEGRATIONS_UNAVAILABLE_WARNING,
    NOTHING_TO_RETRY_REASON,
    VOICE_NARRATION_DONE_METHOD,
    VOICE_NARRATION_ERROR_METHOD,
    VOICE_NARRATION_PREP_METHOD,
    VOICE_TRANSCRIPTION_DELTA_METHOD,
    AppServerResponseError,
    CallbackKind,
    CallbackResultError,
    ClientCapabilities as AppServerClientCapabilities,
    ClientInfo,
    ClientToolCapability,
    ProtocolErrorCode,
    ReviewBaselineParams,
    ReviewHunksParams,
    ReviewMutationParams,
    ReviewStateParams,
    ReviewTurnDiffParams,
    SessionMCPHttpServer,
    SessionMCPServer,
    SessionMCPStdioServer,
    SessionOptions,
    VoiceNarrationDoneParams,
    VoiceNarrationErrorParams,
    VoiceNarrationPrepParams,
    VoiceTranscriptionDeltaParams,
)
from vibe.app_server.session import (
    _INTERRUPT_ON_CANCEL_TIMEOUT_SECONDS,
    AppServerSession,
    AppServerTurnError,
)
from vibe.core.utils.signals import waking_loop_on_signals
from vibe.observability.logging import logger
from vibe.observability.sentry import capture_sentry_exception, set_sentry_tags
from vibe.questions import (
    UserAnswer,
    UserQuestion,
    UserQuestionRequest,
    UserQuestionResult,
)
from vibe.setup.auth.auth_state import AuthStateKind
from vibe.setup.auth.browser_sign_in import BrowserOpener
from vibe.setup.auth.onboarding_context import OnboardingContext
from vibe.user_content import UserDisplayContent, UserResource

NON_INTERACTIVE_DISABLED_TOOLS: tuple[str, ...] = ("ask_user_question",)


def _session_agent_changed(event: SessionUpdated) -> bool:
    for previous, current in (
        (event.previous.agent, event.session.agent),
        (event.previous.approval_policy, event.session.approval_policy),
    ):
        if current and (not previous or previous.name != current.name):
            return True
    return False


def _is_older_title_update(update: SessionInfoUpdate, last: SessionInfoUpdate) -> bool:
    if update.updated_at is None or last.updated_at is None:
        return False
    try:
        return datetime.fromisoformat(update.updated_at) < datetime.fromisoformat(
            last.updated_at
        )
    except (ValueError, TypeError):
        return False


INITIAL_AVAILABLE_COMMANDS_DELAY_SECONDS = 0.1
# On SIGTERM the agent gets this long to close before the closing is cancelled.
_SIGTERM_CLOSE_TIMEOUT_SECONDS = 1.0
# How long an out-of-allowance error waits for the allowance's reset date.
_RESET_AT_LOOKUP_TIMEOUT_SECONDS = 2.0
# How many times in a row a prompt starts its turn when the server answers it is
# busy while no other turn shows.
_TURN_CONFLICT_ATTEMPTS = 3
_TURN_CONFLICT_BACKOFF_SECONDS = 0.2
_COMPACTION_RECHECK_SECONDS = 1.0
type SessionStarter = Callable[[LocalHarnessOptions], Awaitable[AppServerSession]]


async def _allowance_reset_at(session: AcpSession) -> str | None:
    try:
        async with asyncio.timeout(_RESET_AT_LOOKUP_TIMEOUT_SECONDS):
            account = await session.app_server.resources.account.read()
    except Exception:
        logger.warning("Could not read the Vibe allowance reset date", exc_info=True)
        return None
    return account.budget.reset_at if account.budget else None


async def _turn_error_reply(
    session: AcpSession, failure: AppServerTurnError
) -> RequestError:
    error = failure.error
    # Billing's own sentence says what ran out and what to do: a week's reset, or
    # an admin's spending limit. The month's reset date would be the wrong answer.
    if is_usage_limit(error) and budget_denial_message(error) is None:
        return from_public_error(error, await _allowance_reset_at(session))
    reply = from_public_error(error)
    if not isinstance(reply, InternalError):
        return reply
    if is_network_failure(error):
        logger.warning(
            "ACP turn failed, the model API connection failed: %s", error.message
        )
    elif is_aborted_model_stream(error):
        logger.warning(
            "ACP turn failed, the provider aborted the model stream: %s", error.message
        )
    elif is_stalled_model_stream(error):
        logger.warning("ACP turn failed, the model stream stalled: %s", error.message)
    elif is_disk_full(error):
        logger.warning("ACP turn failed, the disk is full: %s", error.message)
    else:
        _report_unmapped_turn_error(failure)
    return reply


def _logged_by_app_server(error: AppServerResponseError) -> bool:
    # Only the app server's crash branches set exceptionType, and they log at error level.
    data = error.error.data
    return (
        error.error.code is ProtocolErrorCode.INTERNAL_ERROR
        and isinstance(data, dict)
        and "exceptionType" in data
    )


def _read_only_disk_fingerprint(error: Exception, scope: str) -> list[str] | None:
    # Grouped by stack, they would join the catch-all issue of the same call site.
    if isinstance(error, AppServerResponseError) and is_disk_read_only(error.error):
        return ["acp-read-only-disk", scope]
    return None


def _report_unexpected_error(error: Exception, acp_method: str) -> None:
    # RequestError and ValidationError are answers to the editor, not crashes.
    if isinstance(error, RequestError | ValidationError):
        return
    if isinstance(error, ConnectionError):
        logger.info("ACP %s stopped, client disconnected: %s", acp_method, error)
        return
    if isinstance(error, AppServerResponseError) and is_disk_full(error.error):
        logger.warning("ACP %s failed, the disk is full: %s", acp_method, error)
        return
    # Sentry drops the app server's own log of an EROFS, EACCES or ENOSPC as
    # environmental; of these, only a read-only disk is reported here.
    if (
        isinstance(error, AppServerResponseError)
        and _logged_by_app_server(error)
        and not is_disk_read_only(error.error)
    ):
        logger.warning("ACP %s failed in the app server: %s", acp_method, error)
        return
    capture_sentry_exception(
        error,
        fatal=False,
        tags={"vibe_boundary": "acp_request_handler", "acp_method": acp_method},
        fingerprint=_read_only_disk_fingerprint(error, acp_method),
    )


def _report_background_failure(
    error: Exception, session: AcpSession, message: str, *, tags: dict[str, str]
) -> None:
    if isinstance(error, ConnectionError | AppServerConnectionClosed):
        logger.info(
            "%s, connection closed session_id=%s: %s", message, session.id, error
        )
        return
    if isinstance(error, AppServerResponseError) and is_disk_full(error.error):
        logger.warning(
            "%s, the disk is full session_id=%s: %s", message, session.id, error
        )
        return
    logger.warning("%s session_id=%s: %s", message, session.id, error, exc_info=error)
    # RequestError and ValidationError are answers from the editor, not crashes.
    if isinstance(error, RequestError | ValidationError):
        return
    capture_sentry_exception(
        error,
        fatal=False,
        tags=tags,
        fingerprint=_read_only_disk_fingerprint(error, tags["vibe_boundary"]),
    )


async def _deny_unanswered_callback(
    session: AcpSession, callback: PublicCallbackEntry
) -> None:
    # Without an answer, the turn would wait for this callback forever.
    try:
        await session.app_server.deny_callback(callback)
    except Exception as exc:
        logger.warning(
            "Failed to deny unanswered callback session_id=%s callback_id=%s: %s",
            session.id,
            callback.callback_id,
            exc,
        )


def _report_unmapped_turn_error(error: AppServerTurnError) -> None:
    code = str(error.error.code)
    capture_sentry_exception(
        error,
        fatal=False,
        tags={
            "vibe_boundary": "acp_turn",
            "acp_method": "session/prompt",
            "turn_error_code": code,
        },
        fingerprint=["acp-turn-internal", code],
    )


def _session_model_alias(session: AcpSession) -> str | None:
    config = session.app_server.resources.config.current
    if isinstance(config, ConfigView):
        return config.active_model.alias
    return None


def _require_cwd(cwd: str) -> None:
    if not cwd:
        raise InvalidRequestError("A cwd is required to open a session")


def _paths_match(requested: Path, current: Path) -> bool:
    try:
        return os.path.samefile(requested, current)
    except OSError:
        return str(requested) == str(current)


def _require_matching_cwd(session_id: str, session_cwd: Path, cwd: str) -> None:
    _require_cwd(cwd)
    try:
        requested = Path(cwd).expanduser().resolve()
        current = session_cwd.expanduser().resolve()
    except (OSError, ValueError, RuntimeError) as exc:
        raise InvalidRequestError(f"Invalid cwd {cwd!r}: {exc}") from exc
    if not _paths_match(requested, current):
        raise InvalidRequestError(
            f"Session {session_id} belongs to {current}, not {requested}"
        )


@asynccontextmanager
async def _handler_errors(
    acp_method: str,
    on_unauthenticated: Callable[[str | None], Awaitable[None]] | None = None,
) -> AsyncIterator[None]:
    try:
        yield
    except UnauthenticatedError as exc:
        if on_unauthenticated is not None:
            await on_unauthenticated(exc.provider)
        raise
    except AppServerConnectionClosed as exc:
        raise SessionEndedError from exc
    except AppServerResponseError as exc:
        reply = from_app_server_error(exc.error)
        if isinstance(reply, InternalError):
            _report_unexpected_error(exc, acp_method)
            raise
        if isinstance(reply, UnauthenticatedError) and on_unauthenticated is not None:
            await on_unauthenticated(reply.provider)
        raise reply from exc
    except Exception as exc:
        _report_unexpected_error(exc, acp_method)
        raise


def _reports_unexpected_errors[**P, R](
    acp_method: str,
) -> Callable[
    [Callable[P, CoroutineType[Any, Any, R]]], Callable[P, CoroutineType[Any, Any, R]]
]:
    def decorate(
        handler: Callable[P, CoroutineType[Any, Any, R]],
    ) -> Callable[P, CoroutineType[Any, Any, R]]:
        @wraps(handler)
        async def handle(*args: P.args, **kwargs: P.kwargs) -> R:
            on_unauthenticated = (
                args[0]._auth.record_auth_required
                if args and isinstance(args[0], VibeAcpAgent)
                else None
            )
            async with _handler_errors(acp_method, on_unauthenticated):
                return await handler(*args, **kwargs)

        return handle

    return decorate


type _ElicitationProperty = (
    ElicitationStringPropertySchema
    | ElicitationNumberPropertySchema
    | ElicitationIntegerPropertySchema
    | ElicitationBooleanPropertySchema
    | ElicitationMultiSelectPropertySchema
    | ElicitationOtherPropertySchema
)


def _elicitation_option_title(label: str, recommended: bool) -> str:
    if not recommended:
        return label
    cleaned = re.sub(r"\s*\(recommended\)\s*$", "", label, flags=re.IGNORECASE).strip()
    if not cleaned:
        return label.strip() or label
    return f"{cleaned} (Recommended)"


def _elicitation_other_key(key: str, question: UserQuestion) -> str | None:
    return None if question.hide_other else f"{key}_other"


def _build_elicitation_schema(request: UserQuestionRequest) -> ElicitationSchema:
    properties: dict[str, _ElicitationProperty] = {}
    required: list[str] = []
    for index, question in enumerate(request.questions):
        key = f"q{index}"
        options = [
            EnumOption(
                const=opt.label,
                title=_elicitation_option_title(opt.label, opt.recommended),
            )
            for opt in question.options
        ]
        context = question.context.strip()
        description = (
            f"{question.question}\n\n{context}" if context else question.question
        )
        if question.multi_select:
            properties[key] = ElicitationMultiSelectPropertySchema(
                type="array",
                title=question.header or None,
                description=description,
                items=TitledMultiSelectItems(any_of=options),
            )
        else:
            properties[key] = ElicitationStringPropertySchema(
                type="string",
                title=question.header or None,
                description=description,
                one_of=options,
            )
        if (other_key := _elicitation_other_key(key, question)) is None:
            required.append(key)
            continue
        # ACP has no "choice or free text" property: clients such as T3 Code and
        # Paseo offer "Other" for an optional `<key>_other` string sibling and
        # an optional choice.
        properties[other_key] = ElicitationStringPropertySchema(
            type="string", title="Other"
        )
    return ElicitationSchema(
        properties=properties, required=required, description=request.footer_note
    )


def _elicit_user_answers(
    request: UserQuestionRequest, content: dict[str, Any]
) -> list[UserAnswer]:
    answers: list[UserAnswer] = []
    for index, question in enumerate(request.questions):
        key = f"q{index}"
        labels = {opt.label for opt in question.options}
        raw = content.get(key)
        other_key = _elicitation_other_key(key, question)
        other = content.get(other_key) if other_key else None
        if isinstance(other, str) and other.strip():
            chosen = raw if question.multi_select and isinstance(raw, list) else []
            answers.append(
                UserAnswer(
                    question=question.question,
                    answer=", ".join([*map(str, chosen), other.strip()]),
                    is_other=True,
                )
            )
            continue
        # The choice is optional when "Other" is offered, but an answer has no
        # skipped shape: a blank one ends the question with this reason, and the
        # model may ask again.
        if raw in (None, "", []):
            raise InvalidRequestError(f"The user left question {index + 1} unanswered")
        if question.multi_select:
            if not isinstance(raw, list):
                raise InvalidRequestError(
                    f"Elicitation response for {key} must be an array"
                )
            joined = ", ".join(str(item) for item in raw)
            is_other = any(str(item) not in labels for item in raw)
            answers.append(
                UserAnswer(question=question.question, answer=joined, is_other=is_other)
            )
        else:
            if not isinstance(raw, str):
                raise InvalidRequestError(
                    f"Elicitation response for {key} must be a string"
                )
            answers.append(
                UserAnswer(
                    question=question.question, answer=raw, is_other=raw not in labels
                )
            )
    return answers


@dataclass(frozen=True, slots=True)
class _TurnInput:
    text: str
    client_message_id: str | None = None
    auto_title: str | None = None
    images: list[ImageAttachment] = field(default_factory=list)
    resources: list[UserResource] = field(default_factory=list)
    user_display_content: UserDisplayContent | None = None
    mention_stats: MentionStats | None = None


def _is_callback_already_gone(exc: AppServerResponseError) -> bool:
    code = exc.error.code
    if code in {ProtocolErrorCode.CALLBACK_CLOSED, ProtocolErrorCode.CONFLICT}:
        return True
    return code is ProtocolErrorCode.NOT_FOUND and not (
        isinstance(exc.error.data, dict)
        and exc.error.data.get("harnessCode") == "session_not_found"
    )


def _is_turn_conflict(exc: AppServerResponseError) -> bool:
    return (
        exc.error.code is ProtocolErrorCode.CONFLICT
        and isinstance(exc.error.data, dict)
        and exc.error.data.get("harnessCode") == "turn_conflict"
    )


def _is_compaction_conflict(exc: AppServerResponseError) -> bool:
    # The app server refuses turn/start while the session compacts its context.
    return (
        exc.error.code is ProtocolErrorCode.CONFLICT
        and exc.error.message == "Context compaction is already running"
    )


def _is_nothing_to_retry(exc: Exception) -> bool:
    return (
        isinstance(exc, AppServerResponseError)
        and exc.error.code is ProtocolErrorCode.CONFLICT
        and isinstance(exc.error.data, dict)
        and exc.error.data.get("reason") == NOTHING_TO_RETRY_REASON
    )


def _early_stop_reason(turn: PublicTurn | None) -> StopReason | None:
    match turn_stop(turn):
        case TurnStop.INTERRUPTED:
            return "cancelled"
        case TurnStop.LIMIT:
            return "max_turn_requests"
        case TurnStop.LENGTH:
            return "max_tokens"
        case None:
            return None


def _project_acp_mcp_servers(
    servers: list[HttpMcpServer | SseMcpServer | McpServerStdio | AcpMcpServer],
    cwd: Path,
) -> list[SessionMCPServer]:
    projected: list[SessionMCPServer] = []
    for server in servers:
        match server:
            case HttpMcpServer():
                projected.append(
                    SessionMCPHttpServer(
                        transport="streamable-http",
                        name=server.name,
                        url=server.url,
                        headers={
                            header.name: header.value for header in server.headers
                        },
                    )
                )
            case McpServerStdio():
                projected.append(
                    SessionMCPStdioServer(
                        name=server.name,
                        command=server.command,
                        args=server.args,
                        env={variable.name: variable.value for variable in server.env},
                        cwd=str(cwd),
                    )
                )
            case SseMcpServer():
                raise ConfigurationError(
                    f"MCP server {server.name!r} uses unsupported SSE transport"
                )
            case AcpMcpServer():
                raise ConfigurationError(
                    f"MCP server {server.name!r} uses unsupported ACP transport"
                )
    return projected


class SessionSetTitleRequest(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)
    session_id: str = Field(alias="sessionId", min_length=1)
    title: str = Field(min_length=1)


class SessionDeleteRequest(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)
    session_id: str = Field(alias="sessionId", min_length=1)


class LoopsListRequest(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)
    session_id: str = Field(alias="sessionId", min_length=1)


class SessionIdRequest(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)
    session_id: str = Field(alias="sessionId", min_length=1)


class LoopsCreateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)
    session_id: str = Field(alias="sessionId", min_length=1)
    interval: str = Field(min_length=1)
    prompt: str = Field(min_length=1)


class LoopsDeleteRequest(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)
    session_id: str = Field(alias="sessionId", min_length=1)
    loop_id: str = Field(alias="loopId", min_length=1)


class LoopsClearRequest(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)
    session_id: str = Field(alias="sessionId", min_length=1)


class LogLevelWriteRequest(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)
    session_id: str = Field(alias="sessionId", min_length=1)
    session_override: str | None = Field(default=None, alias="sessionOverride")
    config_level: str | None = Field(default=None, alias="configLevel")


class ForkSessionParams(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)
    message_id: str | None = Field(default=None, alias="messageId")


class TelemetryNotification(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)
    event: str
    properties: dict[str, Any] = Field(default_factory=dict)
    session_id: str = Field(alias="sessionId")


# Bare name: `Client.ext_notification` prepends the `_` that ACP requires on
# extension methods, so the wire method is `_session/retrying` -- which is what
# the VS Code client subscribes to (see acp-session-retrying.ts). Adding the
# prefix here would emit `__session/retrying` and the retry would never arrive.
RETRYING_EXT_METHOD = "session/retrying"

# Clients such as OpenBot cancel a turn after minutes without `session/update`;
# a slow model call sends nothing, so a running turn resends usage this often.
TURN_KEEPALIVE_INTERVAL_SECONDS = 60.0

# Same bare-name convention: the wire method is `_config/changed`.
CONFIG_CHANGED_EXT_METHOD = "config/changed"


async def _send_config_changed(client: Client) -> None:
    try:
        await client.ext_notification(CONFIG_CHANGED_EXT_METHOD, {})
    except Exception:
        logger.debug("config/changed notification failed", exc_info=True)


class SessionRetryingNotification(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(serialization_alias="sessionId")
    category: PublicRetryCategory
    detail: str


class _VoiceForwarder(VoiceNotificationListener):
    """The app server's voice pushes, as ACP ext notifications.

    Dictation and narration run in the app server now, so the lifecycle
    the host used to get from the subprocess's own audio managers arrives
    here instead. The bare names keep the wire the clients already
    subscribe to (`_voice/transcriptionDelta`, `_voice/narrationPrep`,
    `_voice/narrationDone`, `_voice/narrationError`).
    """

    def __init__(self, client_getter: Callable[[], Client]) -> None:
        self._client_getter = client_getter

    def _emit(self, method: str, params: ProtocolModel) -> None:
        asyncio.ensure_future(self._safe_emit(method, params))

    async def _safe_emit(self, method: str, params: ProtocolModel) -> None:
        try:
            await self._client_getter().ext_notification(
                method, params.model_dump(mode="json", by_alias=True, exclude_none=True)
            )
        except Exception:
            logger.warning("Failed to emit %s", method, exc_info=True)

    def on_transcription_delta(self, params: VoiceTranscriptionDeltaParams) -> None:
        self._emit(VOICE_TRANSCRIPTION_DELTA_METHOD, params)

    def on_narration_prep(self, params: VoiceNarrationPrepParams) -> None:
        self._emit(VOICE_NARRATION_PREP_METHOD, params)

    def on_narration_done(self, params: VoiceNarrationDoneParams) -> None:
        self._emit(VOICE_NARRATION_DONE_METHOD, params)

    def on_narration_error(self, params: VoiceNarrationErrorParams) -> None:
        self._emit(VOICE_NARRATION_ERROR_METHOD, params)


class VibeAcpAgent(UnsupportedAgentMethods):
    client: Client

    def __init__(  # noqa: PLR0913 - one collaborator per concern, all keyword-only
        self,
        *,
        session_starter: SessionStarter | None = None,
        onboarding_context_loader: OnboardingContextLoader | None = None,
        browser_sign_in_service_factory: BrowserSignInServiceFactory | None = None,
        api_key_persister: ApiKeyPersister | None = None,
        api_key_remover: ApiKeyRemover | None = None,
        credentials_persister: CredentialsPersister | None = None,
        tenant_domain_resolver: TenantDomainResolver | None = None,
        auth_mechanism_loader: AuthMechanismLoader | None = None,
        environ_before_dotenv_load: Mapping[str, str] | None = None,
        oidc_setup: OidcSetupPort | None = None,
        browser_opener: BrowserOpener | None = None,
        oidc_customer_id_fetcher: OidcCustomerIdFetcher | None = None,
        oidc_poll_interval: float = OIDC_POLL_SECONDS,
    ) -> None:
        self.sessions: dict[str, AcpSession] = {}
        # Saved sessions this process is resuming, set once each is in `sessions`.
        self._resuming: dict[str, asyncio.Event] = {}
        self.client_capabilities: ClientCapabilities | None = None
        self.client_info: Implementation | None = None
        self._harness_host = LocalHarnessHost()
        self._start_session = session_starter or self._harness_host.start
        self._passive_host: AppServerHost | None = None
        self._passive_host_lock = asyncio.Lock()
        self._onboarding_contexts: OnboardingContextReader | None = None
        # The loop holds only weak references to tasks.
        self._config_changed_tasks: set[asyncio.Task[None]] = set()
        # Tells the client as soon as the process holds a new org config,
        # before any session has loaded it. Each open session loads it once no
        # turn runs, then sends its own config options.
        self._harness_host.services.org_config.on_changed(
            lambda _key: self._notify_config_changed()
        )
        auth_kwargs: dict[str, Any] = {
            # The reader resolves the provider over the held org config and
            # cached layers, the same resolution the agent's sessions use.
            "context_loader": onboarding_context_loader
            or self._load_onboarding_context,
            "oidc_setup": oidc_setup or AppServerOidcSetup(self._host_resources),
            "service_factory": browser_sign_in_service_factory,
            "environ_before_dotenv_load": environ_before_dotenv_load,
            "on_credentials_changed": self._rebind_credentials,
            "oidc_poll_interval": oidc_poll_interval,
        }
        if browser_opener is not None:
            auth_kwargs["browser_opener"] = browser_opener
        if api_key_persister is not None:
            auth_kwargs["api_key_persister"] = api_key_persister
        if api_key_remover is not None:
            auth_kwargs["api_key_remover"] = api_key_remover
        if credentials_persister is not None:
            auth_kwargs["credentials_persister"] = credentials_persister
        if tenant_domain_resolver is not None:
            auth_kwargs["tenant_domain_resolver"] = tenant_domain_resolver
        if auth_mechanism_loader is not None:
            auth_kwargs["auth_mechanism_loader"] = auth_mechanism_loader
        if oidc_customer_id_fetcher is not None:
            auth_kwargs["oidc_customer_id_fetcher"] = oidc_customer_id_fetcher
        self._auth = AcpAuthController(**auth_kwargs)
        self._command_controller = AcpCommandController(
            lambda: self.client, lambda: is_t3_code_client(self.client_info)
        )

    @override
    @_reports_unexpected_errors("initialize")
    async def initialize(
        self,
        protocol_version: int,
        client_capabilities: ClientCapabilities | None = None,
        client_info: Implementation | None = None,
        **kwargs: Any,
    ) -> InitializeResponse:
        del protocol_version, kwargs
        self.client_capabilities = client_capabilities
        self.client_info = client_info
        if client_info is not None:
            set_sentry_tags({
                "client_name": client_info.name,
                "client_version": client_info.version,
            })
        delegated = self._client_meta_flag("browser-auth-delegated")
        auth_methods: list[TerminalAuthMethod | Any] = [
            *(await self._auth.browser_methods(delegated=delegated))
        ]
        if self._client_meta_flag("terminal-auth"):
            command = sys.executable
            args = (
                ["--setup"]
                if "python" not in Path(command).name
                else [sys.argv[0], "--setup"]
            )
            if await self._auth.signs_in_with_oidc():
                name = "Sign in to Mistral"
                description = "Sign in to Mistral in a terminal"
            else:
                name = "Register your API Key"
                description = "Register your API Key inside Mistral Vibe"
            auth_methods.append(
                TerminalAuthMethod(
                    type="terminal",
                    id="vibe-setup",
                    name=name,
                    description=description,
                    args=args,
                    field_meta={
                        "terminal-auth": {
                            "command": command,
                            "args": args,
                            "label": "Mistral Vibe Setup",
                        }
                    },
                )
            )
        if (
            is_jetbrains_client(client_info)
            and await self._auth.can_skip_initial_auth()
        ):
            auth_methods = []
        return InitializeResponse(
            agent_capabilities=AgentCapabilities(
                auth=AgentAuthCapabilities(logout=LogoutCapabilities()),
                load_session=True,
                mcp_capabilities=McpCapabilities(http=True, sse=False),
                prompt_capabilities=PromptCapabilities(
                    audio=False, embedded_context=True, image=True
                ),
                session_capabilities=SessionCapabilities(
                    close=SessionCloseCapabilities(),
                    delete=SessionDeleteCapabilities(),
                    list=SessionListCapabilities(),
                    fork=SessionForkCapabilities(),
                    resume=SessionResumeCapabilities(),
                    title=SessionTitleCapabilities(),
                ),
            ),
            protocol_version=PROTOCOL_VERSION,
            agent_info=Implementation(
                name="@mistralai/mistral-vibe",
                title="Mistral Vibe",
                version=__version__,
            ),
            auth_methods=cast(Any, auth_methods),
        )

    @override
    @_reports_unexpected_errors("authenticate")
    async def authenticate(
        self, method_id: str, **kwargs: Any
    ) -> AuthenticateResponse | None:
        return await self._auth.authenticate(method_id, kwargs)

    @override
    @_reports_unexpected_errors("logout")
    async def logout(self, **kwargs: Any) -> LogoutResponse:
        await self._auth.sign_out()
        return LogoutResponse()

    @override
    @_reports_unexpected_errors("session/new")
    async def new_session(
        self,
        cwd: str,
        additional_directories: list[str] | None = None,
        mcp_servers: list[HttpMcpServer | SseMcpServer | McpServerStdio | AcpMcpServer]
        | None = None,
        system_prompt: SystemPrompt | None = None,
        config_options: list[InitialSessionConfigOption1 | InitialSessionConfigOption2]
        | None = None,
        **kwargs: Any,
    ) -> NewSessionResponse:
        del system_prompt, config_options, kwargs
        return await self._finish_despite_cancel_request(
            self._new_session(cwd, additional_directories, mcp_servers)
        )

    async def _new_session(
        self,
        cwd: str,
        additional_directories: list[str] | None,
        mcp_servers: list[HttpMcpServer | SseMcpServer | McpServerStdio | AcpMcpServer]
        | None,
    ) -> NewSessionResponse:
        async with self._created_session(
            Path(cwd),
            NewSessionIntent(),
            workspace_roots=additional_directories,
            mcp_servers=mcp_servers,
        ) as session:
            modes, _ = self._mode_state(session)
            self._send_usage_update(session)
            return NewSessionResponse(
                session_id=session.id,
                modes=modes,
                config_options=self._config_options(session),
                field_meta=await self._trust_meta(session, str(session.cwd)),
            )

    @override
    @_reports_unexpected_errors("session/load")
    async def load_session(
        self,
        cwd: str,
        session_id: str,
        mcp_servers: list[HttpMcpServer | SseMcpServer | McpServerStdio | AcpMcpServer]
        | None = None,
        additional_directories: list[str] | None = None,
        system_prompt: SystemPrompt | None = None,
        config_options: list[InitialSessionConfigOption1 | InitialSessionConfigOption2]
        | None = None,
        **kwargs: Any,
    ) -> LoadSessionResponse | None:
        del system_prompt, config_options, kwargs
        return await self._finish_despite_cancel_request(
            self._load_session(cwd, session_id, mcp_servers, additional_directories)
        )

    async def _load_session(
        self,
        cwd: str,
        session_id: str,
        mcp_servers: list[HttpMcpServer | SseMcpServer | McpServerStdio | AcpMcpServer]
        | None,
        additional_directories: list[str] | None,
    ) -> LoadSessionResponse:
        async with self._restored_session(
            session_id, cwd, additional_directories, mcp_servers
        ) as session:
            await self._load_complete_history(session)
            for update in replay_session_updates(
                session.app_server.state,
                plans_by_id=self._takes_plans_by_id(),
                base_dir=session.cwd,
            ):
                if isinstance(update, SessionInfoUpdate):
                    session.last_title = update
                await self.client.session_update(session_id=session.id, update=update)
            self._send_usage_update(session)
            modes, _ = self._mode_state(session)
            return LoadSessionResponse(
                modes=modes,
                config_options=self._config_options(session),
                field_meta=await self._trust_meta(session, str(session.cwd)),
            )

    @asynccontextmanager
    async def _restored_session(
        self,
        session_id: str,
        cwd: str,
        additional_directories: list[str] | None,
        mcp_servers: list[HttpMcpServer | SseMcpServer | McpServerStdio | AcpMcpServer]
        | None,
    ) -> AsyncIterator[AcpSession]:
        if not session_id:
            raise InvalidRequestError("A session ID is required to open a session")
        _require_cwd(cwd)
        await self._wait_until_opened(session_id)
        # A failed reload must not close an existing session or interrupt its turn.
        if (session := self.sessions.get(session_id)) is not None:
            _require_matching_cwd(session.id, session.cwd, cwd)
            yield session
            return
        async with self._created_session(
            Path(cwd),
            # A cold reopen cannot attach to a turn left by a crashed process.
            ResumeSessionIntent(session_id, interrupt_left_turn=True),
            workspace_roots=additional_directories,
            mcp_servers=mcp_servers,
            require_matching_cwd=True,
        ) as session:
            yield session

    async def _require_stored_cwd(self, session_id: str, cwd: str) -> None:
        # Reject a mismatched cwd before a cold resume settles a turn left
        # running. Best effort: the open reports unknown and busy sessions,
        # and the check after it still rejects a mismatched cwd.
        try:
            state = await (await self._host_resources()).read_session(
                session_id, history_limit=1
            )
        except Exception:
            logger.debug("Stored cwd check skipped for %s", session_id, exc_info=True)
            return
        if stored := state.session.cwd:
            _require_matching_cwd(session_id, Path(stored), cwd)

    async def _wait_until_opened(self, session_id: str) -> None:
        # A session this process is still opening is listed before it is ready.
        while (resuming := self._resuming.get(session_id)) is not None:
            await resuming.wait()

    @asynccontextmanager
    async def _created_session(
        self,
        cwd: Path,
        intent: NewSessionIntent | ResumeSessionIntent,
        *,
        workspace_roots: list[str] | None = None,
        mcp_servers: list[HttpMcpServer | SseMcpServer | McpServerStdio | AcpMcpServer]
        | None = None,
        require_matching_cwd: bool = False,
    ) -> AsyncIterator[AcpSession]:
        guarded_id: str | None = None
        resuming = asyncio.Event()

        def guard_session_id(session_id: str) -> None:
            nonlocal guarded_id
            guarded_id = session_id
            self._resuming[session_id] = resuming

        if isinstance(intent, ResumeSessionIntent):
            guard_session_id(intent.session_id)

        try:
            session = await self._open_acp_session(
                cwd,
                intent,
                workspace_roots=workspace_roots,
                mcp_servers=mcp_servers,
                on_new_session_id=guard_session_id,
                require_matching_cwd=require_matching_cwd,
            )
            try:
                yield session
            except BaseException:
                await self._abort_session_open(session)
                raise
        finally:
            if guarded_id is not None:
                resuming.set()
                if self._resuming.get(guarded_id) is resuming:
                    del self._resuming[guarded_id]

    async def _open_acp_session(
        self,
        cwd: Path,
        intent: NewSessionIntent | ResumeSessionIntent,
        *,
        workspace_roots: list[str] | None,
        mcp_servers: list[HttpMcpServer | SseMcpServer | McpServerStdio | AcpMcpServer]
        | None,
        on_new_session_id: Callable[[str], None],
        require_matching_cwd: bool = False,
    ) -> AcpSession:
        if require_matching_cwd and isinstance(intent, ResumeSessionIntent):
            await self._require_stored_cwd(intent.session_id, str(cwd))
        client_tool_handler = AcpClientToolHandler(self.client)
        try:
            disabled_tools = (
                []
                if self._supports_user_input()
                else list(NON_INTERACTIVE_DISABLED_TOOLS)
            )
            app_server = await self._start_session(
                LocalHarnessOptions(
                    client=self._client_descriptor(),
                    session_options=SessionOptions(
                        cwd=str(cwd),
                        workspace_roots=workspace_roots or [],
                        disabled_tools=disabled_tools,
                        mcp_servers=_project_acp_mcp_servers(mcp_servers or [], cwd),
                    ),
                    session=intent,
                    client_tool_handler=client_tool_handler,
                )
            )
        except AppServerResponseError as exc:
            if exc.error.code is ProtocolErrorCode.UNAUTHORIZED:
                data = exc.error.data
                provider = data.get("provider") if isinstance(data, dict) else None
                if isinstance(provider, str) and provider:
                    oidc = await self._auth.signs_in_with_oidc(provider)
                    raise UnauthenticatedError.for_provider(
                        provider, oidc=oidc
                    ) from exc
                raise UnauthenticatedError(exc.error.message) from exc
            if exc.error.code is ProtocolErrorCode.NOT_FOUND and isinstance(
                intent, ResumeSessionIntent
            ):
                raise SessionNotFoundError(intent.session_id) from exc
            if is_session_busy(exc.error) and isinstance(intent, ResumeSessionIntent):
                raise SessionOpenElsewhereError(
                    intent.session_id, session_holder_pid(exc.error)
                ) from exc
            # ``str`` renders the app-server error with its field-level detail
            # (``message (path: reason)``); ``error.message`` alone is the bare
            # protocol code name, which tells an ACP client nothing actionable.
            raise ConfigurationError(str(exc)) from exc
        except ValueError as exc:
            raise ConfigurationError(str(exc)) from exc
        session: AcpSession | None = None
        try:
            if isinstance(intent, ResumeSessionIntent):
                session_id = intent.session_id
            else:
                session_id = app_server.session_id
                on_new_session_id(session_id)
            session_cwd = (
                resolve_app_server_cwd(app_server) or cwd.expanduser().resolve()
            )
            if require_matching_cwd:
                _require_matching_cwd(session_id, session_cwd, str(cwd))
            client_tool_handler.bind_session(session_id)
            commands = AcpCommandRegistry()
            # The app server owns dictation and narration: its voice pushes reach
            # the host under the ACP ext names they always had (see
            # ``_VoiceForwarder``).
            app_server.resources.voice.add_listener(
                _VoiceForwarder(lambda: self.client)
            )
            session = AcpSession(
                session_id=session_id,
                app_server=app_server,
                cwd=session_cwd,
                commands=commands,
            )
            self.sessions[session.id] = session
            # The forwarder keeps the app server's queue drained during the wait.
            session.spawn(self._forward_unsolicited_events(session))
            # Before the config subscription and the commands, so neither sends a
            # picker update for a session the client has no id for yet.
            await self._wait_for_model_catalog(session)
            # A session also loads an org config or model catalog while idle:
            # sending its config options on every config change updates the
            # client's model and mode pickers before the next message.
            app_server.resources.config.subscribe(
                lambda _config: self._spawn_config_options(session)
            )
            session.spawn(self._warm_up(session))
            session.spawn(self._send_initial_commands(session))
        except BaseException:
            if session is not None:
                await self._abort_session_open(session)
            else:
                await self._close_unregistered_app_server(app_server)
            raise
        return session

    async def _abort_session_open(self, session: AcpSession) -> None:
        async def _close_and_unregister() -> None:
            try:
                await session.close()
            except BaseException:
                logger.warning(
                    "Failed to close ACP session %s after open failed",
                    session.id,
                    exc_info=True,
                )
                return
            if self.sessions.get(session.id) is session:
                del self.sessions[session.id]

        await run_to_the_end(_close_and_unregister(), reraise_cancelled=False)

    @staticmethod
    async def _close_unregistered_app_server(app_server: AppServerSession) -> None:
        async def _close() -> None:
            try:
                await app_server.close()
            except BaseException:
                logger.warning(
                    "Failed to close app-server session %s after ACP open failed",
                    app_server.session_id,
                    exc_info=True,
                )

        await run_to_the_end(_close(), reraise_cancelled=False)

    @staticmethod
    async def _wait_for_model_catalog(session: AcpSession) -> None:
        # The response lists the catalog's models: ready/wait holds for the
        # session's catalog fetch within its cap (at once when the process
        # holds it), then `wait_until_ready` re-reads the config (runtime/read).
        try:
            await session.app_server.resources.runtime.wait_until_ready(
                model_catalog=True
            )
        except Exception:
            logger.warning("Answering before the model catalog loaded", exc_info=True)

    @staticmethod
    async def _load_complete_history(session: AcpSession) -> None:
        while before := session.app_server.resources.sessions.history_before_cursor:
            page = await session.app_server.resources.sessions.load_before(
                before, limit=500
            )
            if not page.data:
                raise RuntimeError("History pagination did not advance")

    # Opt-ins a client sends in its initialize `_meta`.
    def _client_meta_flag(self, name: str) -> bool:
        capabilities = self.client_capabilities
        return bool(
            capabilities
            and capabilities.field_meta
            and capabilities.field_meta.get(name) is True
        )

    # A client that advertises `plan` takes `plan_update` and `plan_removed`;
    # ACP forbids sending them to any other.
    def _takes_plans_by_id(self) -> bool:
        capabilities = self.client_capabilities
        return capabilities is not None and capabilities.plan is not None

    def _supports_user_input(self) -> bool:
        capabilities = self.client_capabilities
        return bool(
            capabilities and capabilities.elicitation and capabilities.elicitation.form
        )

    def _client_descriptor(self) -> ClientDescriptor:
        info = self.client_info
        capabilities = self.client_capabilities
        client_tools: list[ClientToolCapability] = []
        if capabilities is not None and capabilities.fs is not None:
            if capabilities.fs.read_text_file:
                client_tools.append("filesystem/read")
            if capabilities.fs.write_text_file:
                client_tools.append("filesystem/write")
        if capabilities is not None and capabilities.terminal:
            client_tools.append("terminal")
        callback_kinds: list[CallbackKind] = ["approval"]
        if self._supports_user_input():
            callback_kinds.append("user_input")
        return ClientDescriptor(
            info=ClientInfo(
                name=info.name if info is not None else "vibe_acp_client",
                title=info.title if info is not None else None,
                version=info.version if info is not None else "unknown",
                entrypoint="acp",
            ),
            capabilities=AppServerClientCapabilities(
                callback_kinds=callback_kinds, client_tools=client_tools
            ),
        )

    async def _warm_up(self, session: AcpSession) -> None:
        # MCP and connector load failures arrive as warnings, whenever the
        # background loads end: see ``_forward_event``.
        with suppress(Exception):
            await session.app_server.resources.runtime.wait_until_ready()
            await self._notify_mcp_auth(session)

    async def _notify_mcp_auth(self, session: AcpSession) -> None:
        aliases = session.app_server.resources.runtime.mcp.needs_auth
        if not aliases:
            return
        message = (
            "MCP OAuth login is required for: "
            f"{', '.join(aliases)}. Run `/mcp login <alias>` in Vibe."
        )
        await self._command_controller.message(session, message)

    async def _forward_unsolicited_events(self, session: AcpSession) -> None:
        # Keeps draining the app server's queue: once full, it blocks the session.
        try:
            async for event in session.app_server.events():
                try:
                    await self._forward_event(session, event)
                    if isinstance(event, TurnCompleted):
                        self._send_usage_update(session)
                except Exception as exc:
                    _report_background_failure(
                        exc,
                        session,
                        f"Failed to forward {type(event).__name__}",
                        tags={
                            "vibe_boundary": "acp_unsolicited_event",
                            "app_server_event": type(event).__name__,
                        },
                    )
                    # A disconnected editor gave no answer: session/stop settles the callback.
                    if (
                        isinstance(event, CallbackRequested)
                        and not isinstance(exc, ConnectionError)
                        and not self._client_connection_closed()
                    ):
                        await _deny_unanswered_callback(session, event.callback)
                session.unsolicited_event_arrived()
        except Exception as exc:
            _report_background_failure(
                exc,
                session,
                "Unsolicited event stream failed",
                tags={"vibe_boundary": "acp_unsolicited_events"},
            )
        else:
            logger.info("Unsolicited event stream ended session_id=%s", session.id)
        finally:
            session.unsolicited_events_ended()

    async def _forward_event(
        self,
        session: AcpSession,
        event: AppServerEvent,
        *,
        omit_user_message_id: str | None = None,
    ) -> None:
        if isinstance(event, CallbackRequested):
            try:
                await self._answer_callback(session, event.callback)
            except AppServerResponseError as exc:
                # A cancel or turn end that lands while the client is still
                # answering closes or drops the callback first; the turn then
                # reports its own stop reason.
                if not _is_callback_already_gone(exc):
                    raise
            return
        if isinstance(event, TurnRetrying):
            await self._send_retrying(session, event)
            # Standard ACP clients only see `session/update`, not the extension.
            self._send_usage_update(session)
            return
        if (
            isinstance(event, ServerWarning)
            and event.params.warning.code == INTEGRATIONS_UNAVAILABLE_WARNING
        ):
            await self._command_controller.message(
                session, event.params.warning.message
            )
            return
        # A profile switch the client did not request (e.g. the org config
        # disabling the active agent) patches the session's `agent`. The mode is
        # otherwise only carried on the load/new session response, so external
        # ACP clients would keep showing the stale mode. `SessionUpdated` is processed after the client state's
        # active agent is flipped, so re-pushing the full config options here
        # reflects the new profile (mode + model + thinking) on the selector.
        if isinstance(event, SessionUpdated) and _session_agent_changed(event):
            await self._send_config_options(session)
        for update in session_updates_for_event(
            event,
            omit_user_message_id=omit_user_message_id,
            plans_by_id=self._takes_plans_by_id(),
            base_dir=session.cwd,
        ):
            if isinstance(update, SessionInfoUpdate):
                await self._send_title(session.id, update, session)
            else:
                await self.client.session_update(session_id=session.id, update=update)
            session.last_update_at = time.monotonic()
        if isinstance(event, StatsUpdated):
            self._send_usage_update(session)

    async def _send_retrying(self, session: AcpSession, event: TurnRetrying) -> None:
        notification = SessionRetryingNotification(
            session_id=session.id,
            category=event.params.category,
            detail=event.params.detail,
        )
        await self.client.ext_notification(
            RETRYING_EXT_METHOD, notification.model_dump(mode="json", by_alias=True)
        )

    @staticmethod
    async def _prepare_turn_input(
        session: AcpSession,
        content: ProjectedPrompt,
        *,
        message_id: str,
        display: UserDisplayContent | None,
    ) -> _TurnInput:
        try:
            prepared = await session.app_server.resources.workspace.prepare_prompt(
                content.text, title_content=content.title_content
            )
        except AppServerResponseError as exc:
            if is_prompt_input_refusal(exc.error):
                raise InvalidRequestError(exc.error.message) from exc
            raise
        return _TurnInput(
            text=prepared.prompt_text,
            client_message_id=message_id,
            auto_title=prepared.auto_title,
            images=[*prepared.images, *content.images],
            resources=content.resources,
            user_display_content=display,
            mention_stats=prepared.mentions,
        )

    def _client_connection_closed(self) -> bool:
        """Whether the ACP connection to the client is closed or disconnected.

        The SDK sets both flags before ``Connection.close()`` cancels in-flight
        handlers, distinguishing connection teardown from a turn-level cancel.
        """
        connection = getattr(self.client, "_conn", None)
        return bool(
            getattr(connection, "_closed", False)
            or getattr(connection, "_disconnected", False)
        )

    async def _finish_despite_cancel_request[T](
        self, operation: Coroutine[Any, Any, T]
    ) -> T:
        # A session setup or close cut short would leave a session the client cannot track.
        task = asyncio.ensure_future(operation)
        while True:
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                if task.cancelled():
                    raise
                if self._client_connection_closed():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    raise
                if (current := asyncio.current_task()) is not None:
                    current.uncancel()

    @override
    @_reports_unexpected_errors("session/prompt")
    async def prompt(
        self, session_id: str, prompt: list[ContentBlock], **kwargs: Any
    ) -> PromptResponse:
        session = self._get_session(session_id)
        if session.closing:
            raise SessionNotFoundError(session_id)
        try:
            return await self._prompt(session, prompt, kwargs)
        except Exception:
            if not session.closing:
                raise
            # session/close cancels the session's work: its failures are the close.
            logger.debug("Prompt ended by session/close", exc_info=True)
            return PromptResponse(stop_reason="cancelled")

    async def _prompt(
        self, session: AcpSession, prompt: list[ContentBlock], kwargs: dict[str, Any]
    ) -> PromptResponse:
        cancels_before = session.cancel_count
        try:
            display = parse_user_display_content_metadata(
                kwargs.get(USER_DISPLAY_CONTENT_META_KEY)
            )
        except ValidationError as exc:
            raise InvalidRequestError(
                f"Invalid user display content metadata: {exc}"
            ) from exc
        prompt = self._command_controller.dollar_skill_to_slash(session, prompt)
        content = project_prompt(prompt)
        if prompt and not content.text and not content.images and not content.resources:
            raise InvalidRequestError("Prompt contains no content for the assistant.")
        message_id = str(uuid4())
        # The Mistral VS Code extension shows its prompt as pending until echoed.
        echo_prompt = is_mistral_vscode_client(self.client_info)
        try:
            command_result = await self._command_controller.execute(
                session, content.text, message_id, echo=echo_prompt
            )
        except AppServerResponseError as exc:
            raise InvalidRequestError(exc.error.message) from exc
        match command_result:
            case PromptResponse() as response:
                return response
            case RetryTurn(turn_id=turn_id, instructions=instructions):
                start_turn = partial(session.app_server.retry, turn_id, instructions)
            case None:
                self._record_skill_command(session, content.text)
                turn_input = await self._prepare_turn_input(
                    session, content, message_id=message_id, display=display
                )
                start_turn = partial(
                    session.app_server.act,
                    turn_input.text,
                    client_message_id=turn_input.client_message_id,
                    auto_title=turn_input.auto_title,
                    images=turn_input.images,
                    resources=turn_input.resources,
                    user_display_content=turn_input.user_display_content,
                    mention_stats=turn_input.mention_stats,
                )
        return await self._run_prompt_turn(
            session,
            start_turn,
            cancels_before=cancels_before,
            is_retry_command=isinstance(command_result, RetryTurn),
            omit_user_message_id=None if echo_prompt else message_id,
        )

    async def _run_prompt_turn(
        self,
        session: AcpSession,
        start_turn: Callable[[], AsyncGenerator[AppServerEvent]],
        *,
        cancels_before: int,
        is_retry_command: bool,
        omit_user_message_id: str | None,
    ) -> PromptResponse:
        usage_at_start = session.app_server.resources.runtime.stats.token_usage
        rejection_generation = self._auth.auth_rejection_generation
        model_alias = _session_model_alias(session)

        def start_turn_now() -> AsyncGenerator[AppServerEvent]:
            nonlocal usage_at_start
            usage_at_start = session.app_server.resources.runtime.stats.token_usage
            return start_turn()

        session.start_prompt(cancels_before)
        try:
            started = await self._with_turn_keepalives(
                session,
                self._run_turn_when_idle(
                    session, start_turn_now, omit_user_message_id=omit_user_message_id
                ),
            )
        except asyncio.CancelledError:
            if self._client_connection_closed():
                # Connection teardown: the client is gone and the sender is
                # closed, so neither a usage update nor a response would get
                # out — re-raise so shutdown is not held up.
                raise
            self._send_usage_update(session)
            # Turn-level cancel: the client still waits for the prompt request
            # to settle, so the "cancelled" response must be delivered.
            return PromptResponse(
                stop_reason="cancelled", usage=self._usage(session, usage_at_start)
            )
        except AppServerTurnError as exc:
            if exc.error.code == TurnErrorCode.RESPONSE_TOO_LONG:
                self._send_usage_update(session)
                return PromptResponse(
                    stop_reason="max_tokens", usage=self._usage(session, usage_at_start)
                )
            reply = await _turn_error_reply(session, exc)
            if isinstance(reply, UnauthenticatedError):
                session.last_unauthenticated = (reply.provider, model_alias)
            raise reply from exc
        except Exception as exc:
            if is_retry_command and _is_nothing_to_retry(exc):
                return await self._command_controller.reply_nothing_to_retry(session)
            if session.closing or isinstance(
                exc, AppServerConnectionClosed | TurnAlreadyRunningError
            ):
                raise
            if isinstance(exc, AppServerResponseError) and not isinstance(
                reply := from_app_server_error(exc.error), InternalError
            ):
                if isinstance(reply, UnauthenticatedError):
                    session.last_unauthenticated = (reply.provider, model_alias)
                raise reply from exc
            if isinstance(exc, AppServerResponseError) and is_prompt_input_refusal(
                exc.error
            ):
                raise InvalidRequestError(exc.error.message) from exc
            _report_unexpected_error(exc, "session/prompt")
            raise InternalError(str(exc)) from exc
        finally:
            was_cancelled = session.prompt_cancelled
            session.end_prompt()
        self._send_usage_update(session)
        if not started:
            return PromptResponse(
                stop_reason="cancelled",
                usage=self._usage(
                    session, session.app_server.resources.runtime.stats.token_usage
                ),
            )
        turn = next(reversed(session.app_server.state.turns or []), None)
        stop_reason = _early_stop_reason(turn)
        turn_completed = (turn is None and not was_cancelled) or (
            turn is not None and turn.status is PublicTurnStatus.COMPLETED
        )
        if stop_reason != "cancelled" and turn_completed:
            await self._clear_auth_required_after_prompt(
                session,
                model_alias=model_alias,
                rejection_generation=rejection_generation,
            )
        if stop_reason is not None:
            return PromptResponse(
                stop_reason=stop_reason, usage=self._usage(session, usage_at_start)
            )
        show_feedback = await self._ask_for_feedback(session)
        return PromptResponse(
            stop_reason="end_turn",
            usage=self._usage(session, usage_at_start),
            field_meta={"show_feedback_prompt": True} if show_feedback else None,
        )

    async def _clear_auth_required_after_prompt(
        self, session: AcpSession, *, model_alias: str | None, rejection_generation: int
    ) -> None:
        if not self._auth.reauth_required:
            session.last_unauthenticated = None
            return
        if rejection_generation != self._auth.auth_rejection_generation:
            return
        if (
            session.last_unauthenticated is not None
            and session.last_unauthenticated[1] == model_alias
        ):
            failed_provider = session.last_unauthenticated[0]
            session.last_unauthenticated = None
            if failed_provider is not None:
                active_provider = await self._auth.active_provider_name()
                self._auth.clear_auth_required(
                    failed_provider,
                    clear_unspecified=failed_provider == active_provider,
                    expected_generation=rejection_generation,
                )
                return
        config = session.app_server.resources.config.current
        if not isinstance(config, ConfigView) or (
            config.active_model.alias == config.default_model_alias
        ):
            self._auth.clear_auth_required(
                await self._auth.active_provider_name(),
                clear_unspecified=True,
                expected_generation=rejection_generation,
            )

    async def _run_turn_when_idle(
        self,
        session: AcpSession,
        start_turn: Callable[[], AsyncGenerator[AppServerEvent]],
        *,
        omit_user_message_id: str | None,
    ) -> bool:
        # ACP clients cannot see turns the agent starts (loops, goals): wait them out.
        # False when session/cancel ends the wait before the turn starts.
        backoff = 0.0
        unexplained_conflicts = 0
        while True:
            other_turn_ran = await session.wait_for_other_turn(backoff=backoff)
            if session.prompt_cancelled:
                return False
            if session.app_server.turn_active:
                # The wait gave up on a turn whose end no event will report.
                raise TurnAlreadyRunningError
            if other_turn_ran:
                unexplained_conflicts = 0
            try:
                async with aclosing(start_turn()) as events:
                    async for event in events:
                        await self._forward_event(
                            session, event, omit_user_message_id=omit_user_message_id
                        )
            except AppServerResponseError as exc:
                if _is_compaction_conflict(exc):
                    # A /compact, even one whose prompt was cancelled, still runs.
                    backoff = _COMPACTION_RECHECK_SECONDS
                    continue
                if not _is_turn_conflict(exc):
                    raise
                # The turn holding the session may not show here yet, or the
                # server may not have released this client's last turn yet.
                unexplained_conflicts += 1
                if unexplained_conflicts == _TURN_CONFLICT_ATTEMPTS:
                    raise TurnAlreadyRunningError from exc
                backoff = _TURN_CONFLICT_BACKOFF_SECONDS
                continue
            return True

    async def _with_turn_keepalives[T](
        self, session: AcpSession, turn: Coroutine[Any, Any, T]
    ) -> T:
        keepalive = asyncio.create_task(self._send_turn_keepalives(session))
        try:
            return await turn
        finally:
            keepalive.cancel()
            await asyncio.gather(keepalive, return_exceptions=True)

    async def _send_turn_keepalives(self, session: AcpSession) -> None:
        session.last_update_at = time.monotonic()
        while True:
            idle = time.monotonic() - session.last_update_at
            if idle >= TURN_KEEPALIVE_INTERVAL_SECONDS:
                self._send_usage_update(session)
                idle = 0.0
            await asyncio.sleep(TURN_KEEPALIVE_INTERVAL_SECONDS - idle)

    async def _ask_for_feedback(self, session: AcpSession) -> bool:
        feedback = session.app_server.resources.feedback
        try:
            show_feedback = await feedback.should_show(pending_user_messages=1)
            if show_feedback:
                await feedback.record("asked")
        except Exception:
            if not session.closing:
                raise
            # The turn already ended: session/close only dropped this extra.
            logger.debug("Skipped feedback check of a closing session", exc_info=True)
            return False
        return show_feedback

    async def _answer_callback(
        self, session: AcpSession, callback: PublicCallbackEntry
    ) -> None:
        detail = callback.detail
        if isinstance(detail, UserInputCallbackDetail):
            await self._answer_user_input(session, callback, detail)
            return
        if not isinstance(detail, ApprovalCallbackDetail):
            await session.app_server.deny_callback(callback)
            return
        tool_call_id = detail.related_entry_id or detail.effect.tool_name
        is_main_session = callback.session_id == session.app_server.session_id
        # Carry title, kind, locations, and input on every permission request so
        # clients that render approval dialogs directly from request_permission
        # show the actual action rather than a bare session ID. Omit content and
        # status for main-session calls because their tool_call was already
        # streamed: ACP clients append ToolCallUpdate.content and merging
        # status="pending" would regress an in_progress blocked call.
        tool_call = permission_tool_call(
            tool_call_id,
            callback.title,
            detail.effect,
            include_content=not is_main_session,
            status=None if is_main_session else "pending",
            resolved_path=detail.resolved_path,
            reason=detail.reason,
            base_dir=session.cwd,
        )
        options = build_permission_options(detail)
        request = asyncio.ensure_future(
            self.client.request_permission(
                session_id=session.id, tool_call=tool_call, options=options
            )
        )
        closed = asyncio.ensure_future(
            session.app_server.wait_for_callback_close(callback.callback_id)
        )
        try:
            await asyncio.wait({request, closed}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            # Cancelling the request sends `$/cancel_request`, so the editor drops its prompt.
            request.cancel()
            closed.cancel()
        if not request.done() or request.cancelled():
            logger.info(
                "Withdrew the permission request of closed callback %s",
                callback.callback_id,
            )
            return
        response = request.result()
        decision = ApprovalDecisionType.DENY
        path_scope: PathGrantScope | None = None
        allows_outside_once = False
        feedback: str | None = None
        if isinstance(response.outcome, AllowedOutcome) and any(
            option.option_id == response.outcome.option_id for option in options
        ):
            match response.outcome.option_id:
                case ToolOption.ALLOW_ONCE:
                    decision = ApprovalDecisionType.APPROVE
                case ToolOption.ALLOW_ONCE_OUTSIDE_WORKSPACE:
                    decision = ApprovalDecisionType.APPROVE
                    allows_outside_once = True
                case ToolOption.ALLOW_ALWAYS:
                    decision = ApprovalDecisionType.APPROVE_FOR_SESSION
                case ToolOption.ALLOW_ALWAYS_PERMANENT:
                    decision = ApprovalDecisionType.APPROVE_PERMANENTLY
                case (
                    ToolOption.ALLOW_SESSION_EXACT
                    | ToolOption.ALLOW_SESSION_DIRECTORY_RECURSIVE
                ):
                    decision = ApprovalDecisionType.APPROVE_FOR_SESSION
                    path_scope = {
                        ToolOption.ALLOW_SESSION_EXACT: PathGrantScope.EXACT,
                        ToolOption.ALLOW_SESSION_DIRECTORY_RECURSIVE: PathGrantScope.DIRECTORY_RECURSIVE,
                    }[ToolOption(response.outcome.option_id)]
                case (
                    ToolOption.ALLOW_PERMANENT_EXACT
                    | ToolOption.ALLOW_PERMANENT_DIRECTORY_RECURSIVE
                ):
                    decision = ApprovalDecisionType.APPROVE_PERMANENTLY
                    path_scope = {
                        ToolOption.ALLOW_PERMANENT_EXACT: PathGrantScope.EXACT,
                        ToolOption.ALLOW_PERMANENT_DIRECTORY_RECURSIVE: PathGrantScope.DIRECTORY_RECURSIVE,
                    }[ToolOption(response.outcome.option_id)]
                case ToolOption.REJECT_ONCE:
                    session.app_server.resources.telemetry.record(
                        "vibe.user_cancelled_action", {"action": "reject_approval"}
                    )
                    feedback = (
                        "User rejected the tool call; provide an alternative plan"
                    )
        await session.app_server.respond_to_callback(
            callback.callback_id,
            ApprovalCallbackOutput(
                decision=ApprovalDecision(
                    type=decision,
                    path_scope=path_scope,
                    allow_outside_default_scope=allows_outside_once,
                ),
                feedback=feedback,
            ),
        )

    async def _answer_user_input(
        self,
        session: AcpSession,
        callback: PublicCallbackEntry,
        detail: UserInputCallbackDetail,
    ) -> None:
        request = detail.request
        schema = _build_elicitation_schema(request)
        mode = ElicitationFormSessionMode(
            session_id=session.id,
            tool_call_id=detail.related_entry_id,
            requested_schema=schema,
        )
        try:
            response = await self.client.create_elicitation(
                message="User input required", mode=mode
            )
        except ValidationError:
            await session.app_server.reject_callback(
                callback.callback_id,
                CallbackResultError(
                    message="Elicitation response does not match the requested schema"
                ),
            )
            return
        if not isinstance(response, AcceptElicitationResponse):
            await session.app_server.deny_callback(callback)
            return
        try:
            answers = _elicit_user_answers(request, response.content or {})
        except InvalidRequestError as exc:
            await session.app_server.reject_callback(
                callback.callback_id, CallbackResultError(message=str(exc))
            )
            return
        await session.app_server.respond_to_callback(
            callback.callback_id,
            UserInputCallbackOutput(result=UserQuestionResult(answers=answers)),
        )

    @override
    async def cancel(self, session_id: str, **kwargs: Any) -> None:
        del kwargs
        session = self._get_session(session_id)
        session.app_server.resources.telemetry.record(
            "vibe.user_cancelled_action", {"action": "interrupt_agent"}
        )
        await session.cancel_prompt()

    @override
    @_reports_unexpected_errors("session/close")
    async def close_session(
        self, session_id: str, **kwargs: Any
    ) -> CloseSessionResponse | None:
        del kwargs
        # Closing is idempotent: an unknown or already closed session is closed.
        await self._finish_despite_cancel_request(
            self._close_session_if_present(session_id)
        )
        return CloseSessionResponse()

    async def _close_session_if_present(self, session_id: str) -> None:
        if session_id in self._resuming:
            raise InvalidRequestError(f"Session is still opening: {session_id}")
        session = self.sessions.get(session_id)
        if session is None:
            return
        session.closing = True
        try:
            async with asyncio.timeout(_INTERRUPT_ON_CANCEL_TIMEOUT_SECONDS):
                await session.cancel_prompt()
        except Exception:
            logger.warning(
                "Could not cancel the prompt of a closing session", exc_info=True
            )
        await session.close()
        self.sessions.pop(session_id, None)

    @override
    @_reports_unexpected_errors("session/delete")
    async def delete_session(
        self, session_id: str, **kwargs: Any
    ) -> DeleteSessionResponse:
        del kwargs
        await self._finish_despite_cancel_request(self._delete_session(session_id))
        return DeleteSessionResponse()

    async def close(self) -> None:
        sessions = list(self.sessions.values())
        self.sessions.clear()
        if sessions:
            await asyncio.gather(
                *(session.close() for session in sessions), return_exceptions=True
            )
        await self._auth.aclose()
        if self._passive_host is not None:
            await self._passive_host.close()
            self._passive_host = None
        await self._harness_host.close()

    def _notify_config_changed(self) -> None:
        """Tell the client the org config changed. Runs as a task so a slow
        client never holds the cache refresh up.
        """
        client = getattr(self, "client", None)
        if client is None:
            return
        task = asyncio.create_task(
            _send_config_changed(client), name="vibe-config-changed-notify"
        )
        self._config_changed_tasks.add(task)
        task.add_done_callback(self._config_changed_tasks.discard)

    @override
    @_reports_unexpected_errors("session/list")
    async def list_sessions(
        self,
        cwd: str | None = None,
        cursor: str | None = None,
        archived: Literal["exclude"]
        | Literal["include"]
        | Literal["only"]
        | str
        | None = None,
        **kwargs: Any,
    ) -> ListSessionsResponse:
        del cursor, archived, kwargs
        saved = await (await self._host_resources()).list_sessions(cwd=cwd)
        return ListSessionsResponse(
            sessions=[
                SessionInfo(
                    session_id=item.id,
                    cwd=item.cwd or "",
                    # No LLM title yet: fall back to the first-message preview so
                    # the list stays readable instead of showing "untitled".
                    title=item.title or item.preview,
                    updated_at=datetime.fromtimestamp(
                        item.updated_at / 1000, UTC
                    ).isoformat(),
                )
                for item in saved
            ]
        )

    @override
    @_reports_unexpected_errors("session/set_mode")
    async def set_session_mode(
        self, session_id: str, mode_id: str, **kwargs: Any
    ) -> SetSessionModeResponse | None:
        del kwargs
        session = self._get_session(session_id)
        if not self._is_primary_mode(session, mode_id):
            return None
        await session.app_server.resources.agents.switch_policy(mode_id)
        return SetSessionModeResponse()

    @override
    @_reports_unexpected_errors("session/set_config_option")
    async def set_config_option(
        self, config_id: str, session_id: str, value: str | bool, **kwargs: Any
    ) -> SetSessionConfigOptionResponse:
        del kwargs
        session = self._get_session(session_id)
        try:
            match config_id, value:
                case "mode", str(mode) if self._is_primary_mode(session, mode):
                    await session.app_server.resources.agents.switch_policy(mode)
                case "agent", str(agent) if self._is_primary_agent(session, agent):
                    await session.app_server.resources.agents.switch(agent)
                case "model", str(model) if model.strip():
                    # The app-server resolves the name, a catalog alias included,
                    # and refuses a model it does not offer.
                    # Session-only: the saved default and other sessions keep theirs.
                    await session.app_server.resources.config.write_model(
                        model_alias=model, session_only=True
                    )
                case "thinking", str(level) if level.strip():
                    await session.app_server.resources.config.set_thinking(
                        level, session_only=True
                    )
                case "max_turns", str(raw):
                    await session.app_server.resources.sessions.update_settings(
                        max_turns=int(raw)
                    )
                case "max_tokens", str(raw):
                    await session.app_server.resources.sessions.update_settings(
                        max_tokens=int(raw)
                    )
                case _:
                    raise InvalidRequestError(
                        f"Unsupported config option {config_id}={value!r}"
                    )
        except ValueError as exc:
            raise InvalidRequestError(str(exc)) from exc
        except AppServerResponseError as exc:
            raise InvalidRequestError(exc.error.message) from exc
        return SetSessionConfigOptionResponse(
            config_options=self._config_options(session)
        )

    @override
    @_reports_unexpected_errors("session/set_title")
    async def set_session_title(
        self, session_id: str, title: str, **kwargs: Any
    ) -> SetSessionTitleResponse:
        del kwargs
        return SetSessionTitleResponse(
            title=await self._set_session_title(session_id, title)
        )

    @override
    @_reports_unexpected_errors("session/fork")
    async def fork_session(
        self,
        session_id: str,
        cwd: str,
        cursor_id: str | None = None,
        additional_directories: list[str] | None = None,
        mcp_servers: list[HttpMcpServer | SseMcpServer | McpServerStdio | AcpMcpServer]
        | None = None,
        system_prompt: SystemPrompt | None = None,
        config_options: list[InitialSessionConfigOption1 | InitialSessionConfigOption2]
        | None = None,
        **kwargs: Any,
    ) -> ForkSessionResponse:
        del system_prompt, config_options
        if cursor_id is not None:
            raise InvalidRequestError("Unknown fork cursor.")
        return await self._finish_despite_cancel_request(
            self._fork_session(
                session_id, cwd, additional_directories, mcp_servers, kwargs
            )
        )

    async def _fork_session(
        self,
        session_id: str,
        cwd: str,
        additional_directories: list[str] | None,
        mcp_servers: list[HttpMcpServer | SseMcpServer | McpServerStdio | AcpMcpServer]
        | None,
        kwargs: dict[str, Any],
    ) -> ForkSessionResponse:
        await self._wait_until_opened(session_id)
        source = self._find_live_session(session_id)
        try:
            params = ForkSessionParams.model_validate(kwargs)
            if source is not None:
                fork = await source.app_server.resources.sessions.fork(
                    params.message_id, attach=False
                )
            else:
                # The read answers not found for an unknown id; the fork does not.
                host = await self._host_resources()
                await host.read_session(session_id, history_limit=1)
                fork = await host.fork_session(session_id, entry_id=params.message_id)
        except ValidationError as exc:
            raise InvalidRequestError(f"Invalid fork parameters: {exc}") from exc
        except AppServerResponseError as exc:
            if source is None and exc.error.code is ProtocolErrorCode.NOT_FOUND:
                raise SessionNotFoundError(session_id) from exc
            if source is None and is_session_busy(exc.error):
                raise SessionOpenElsewhereError(
                    session_id, session_holder_pid(exc.error)
                ) from exc
            raise InvalidRequestError(exc.error.message) from exc
        async with self._created_session(
            Path(cwd),
            ResumeSessionIntent(fork.state.session.id),
            workspace_roots=additional_directories,
            mcp_servers=mcp_servers,
        ) as child:
            modes, _ = self._mode_state(child)
            self._send_usage_update(child)
            return ForkSessionResponse(
                session_id=child.id,
                modes=modes,
                config_options=self._config_options(child),
            )

    @override
    @_reports_unexpected_errors("session/resume")
    async def resume_session(
        self,
        session_id: str,
        cwd: str,
        additional_directories: list[str] | None = None,
        mcp_servers: list[HttpMcpServer | SseMcpServer | McpServerStdio | AcpMcpServer]
        | None = None,
        system_prompt: SystemPrompt | None = None,
        config_options: list[InitialSessionConfigOption1 | InitialSessionConfigOption2]
        | None = None,
        **kwargs: Any,
    ) -> ResumeSessionResponse:
        del system_prompt, config_options, kwargs
        return await self._finish_despite_cancel_request(
            self._resume_session(session_id, cwd, additional_directories, mcp_servers)
        )

    async def _resume_session(
        self,
        session_id: str,
        cwd: str,
        additional_directories: list[str] | None,
        mcp_servers: list[HttpMcpServer | SseMcpServer | McpServerStdio | AcpMcpServer]
        | None,
    ) -> ResumeSessionResponse:
        async with self._restored_session(
            session_id, cwd, additional_directories, mcp_servers
        ) as session:
            self._send_usage_update(session)
            modes, _ = self._mode_state(session)
            return ResumeSessionResponse(
                modes=modes,
                config_options=self._config_options(session),
                field_meta=await self._trust_meta(session, str(session.cwd)),
            )

    @override
    async def ext_method(self, method: str, params: dict) -> dict:
        async with _handler_errors(f"_{method}", self._auth.record_auth_required):
            return await self._handle_ext_method(method, params)

    async def _handle_ext_method(self, method: str, params: dict) -> dict:  # noqa: PLR0912
        match method:
            case "auth/status":
                report = await self._auth.status_report()
                result = {
                    "authenticated": report.state.can_use_active_provider,
                    "authState": self._wire_auth_state(report.state.kind).value,
                    "signOutAvailable": report.state.sign_out_available,
                    "customDomain": report.custom_domain,
                    "customDomainLocked": report.custom_domain_locked,
                    "configError": report.config_error,
                }
            case "auth/signOut":
                await self._auth.sign_out()
                result = {}
            case "config/schema":
                result = await self._config_schema()
            case "session/set_title":
                try:
                    request = SessionSetTitleRequest.model_validate(params)
                except ValidationError as exc:
                    raise InvalidRequestError(
                        f"Invalid ACP session title request: {exc}"
                    ) from exc
                await self._set_session_title(request.session_id, request.title)
                result = {}
            case _ if method.startswith("loops/"):
                result = await self._loops_extension(method, params)
            case "session/delete":
                try:
                    request = SessionDeleteRequest.model_validate(params)
                except ValidationError as exc:
                    raise InvalidRequestError(
                        f"Invalid ACP session delete request: {exc}"
                    ) from exc
                await self._delete_session(request.session_id)
                result = {}
            case "trust/status" | "trust/decision":
                result = await self._trust_extension(method, params)
            case "rewind/preview" | "rewind/to":
                result = await self._rewind_extension(method, params)
            case (
                "review/state"
                | "review/baseline"
                | "review/turnDiff"
                | "review/hunks"
                | "review/approve"
                | "review/revert"
            ):
                result = await self._review_extension(method, params)
            case _ if method.startswith("connectors/"):
                result = await self._connectors_extension(method, params)
            case _ if method.startswith("identity/") or method.startswith("account/"):
                result = await self._whoami_extension(method, params)
            case _ if method.startswith("logLevel/"):
                result = await self._log_level_extension(method, params)
            case _ if method.startswith("voice/"):
                result = await self._voice_extension(method, params)
            case _:
                raise NotImplementedMethodError(method)
        return result

    async def _voice_extension(self, method: str, params: dict) -> dict:
        # Voice runs on the app server now: the session's voice resource owns
        # the audio managers, and pushes the lifecycle notifications we
        # forward to the host (see ``_VoiceForwarder``). The wire shapes the
        # VS Code webview already speaks stay: ``language`` on
        # ``voice/transcribeStart``, ``userMessage``/``assistantText`` on
        # ``voice/narrate``, and the ``ok``/``error``/``text`` answers.
        try:
            session = next(iter(self.sessions.values()), None)
            if session is None:
                return {"ok": False, "error": "No active session"}
            voice = session.app_server.resources.voice
            match method:
                case "voice/transcribeStart":
                    response = await voice.transcribe_start(
                        language=params.get("language", "en")
                    )
                case "voice/transcribeStop":
                    response = await voice.transcribe_stop()
                case "voice/transcribeCancel":
                    response = await voice.transcribe_cancel()
                case "voice/narrate":
                    response = await voice.narrate(
                        user_message=params.get("userMessage", ""),
                        assistant_text=params.get("assistantText", ""),
                    )
                case "voice/narrateCancel":
                    response = await voice.narrate_cancel()
                case _:
                    raise NotImplementedMethodError(method)
        except Exception:
            logger.error("voice extension method %s failed", method, exc_info=True)
            raise
        return response.model_dump(mode="json", by_alias=True, exclude_none=True)

    async def _config_schema(self) -> dict[str, Any]:
        response = await (await self._host_resources()).read_config_schema()
        return ConfigSchemaResponse(
            version=response.config_schema_version, schema=response.config_schema
        ).model_dump(mode="json", by_alias=True)

    # -- whoami (identity + account) ----------------------------------------

    async def _whoami_extension(self, method: str, params: dict) -> dict:
        try:
            request = SessionIdRequest.model_validate(params)
        except ValidationError as exc:
            raise InvalidRequestError(f"Invalid ACP whoami request: {exc}") from exc
        session = self._get_session(request.session_id)
        try:
            match method:
                case "identity/read":
                    identity = await session.app_server.resources.identity.read()
                    result: dict[str, Any] = (
                        identity.model_dump(mode="json") if identity else {}
                    )
                case "account/read":
                    account = await session.app_server.resources.account.read()
                    result = account.model_dump(mode="json")
                case _:
                    raise NotImplementedMethodError(method)
        except AppServerResponseError as exc:
            raise InvalidRequestError(exc.error.message) from exc
        return result

    # -- log level -----------------------------------------------------------

    async def _log_level_extension(self, method: str, params: dict) -> dict:
        from vibe.observability.logging import (
            get_log_level_chain,
            set_config_log_level,
            set_session_override,
        )

        match method:
            case "logLevel/read":
                chain = get_log_level_chain()
                result = {
                    "session": chain.session,
                    "env": chain.env,
                    "config": chain.config,
                    "effective": chain.effective,
                }
            case "logLevel/write":
                try:
                    request = LogLevelWriteRequest.model_validate(params)
                except ValidationError as exc:
                    raise InvalidRequestError(
                        f"Invalid ACP log level write request: {exc}"
                    ) from exc
                if "sessionOverride" in params:
                    set_session_override(request.session_override)
                if "configLevel" in params:
                    session = self._get_session(request.session_id)
                    if request.config_level is not None:
                        await session.app_server.resources.config.update(
                            {"log_level": request.config_level}, reload_runtime=True
                        )
                        set_config_log_level(request.config_level)
                    else:
                        await session.app_server.resources.config.update(
                            {"log_level": None}, reload_runtime=True
                        )
                        set_config_log_level(None)
                chain = get_log_level_chain()
                result = {
                    "session": chain.session,
                    "env": chain.env,
                    "config": chain.config,
                    "effective": chain.effective,
                }
            case _:
                raise NotImplementedMethodError(method)
        return result

    async def _send_title(
        self, session_id: str, update: SessionInfoUpdate, session: AcpSession | None
    ) -> None:
        # A rename's reply and the live session's own event both announce it.
        if session is not None:
            last = session.last_title
            if last is not None and (
                last.title == update.title or _is_older_title_update(update, last)
            ):
                return
            session.last_title = update
        await self.client.session_update(session_id=session_id, update=update)

    async def _set_session_title(self, session_id: str, title: str) -> str:
        session = self._find_live_session(session_id)
        try:
            response = (
                await session.app_server.resources.sessions.rename_with_metadata(title)
                if session is not None
                else await (await self._host_resources()).rename_session(
                    session_id, title
                )
            )
        except AppServerResponseError as exc:
            if is_session_busy(exc.error):
                raise SessionOpenElsewhereError(
                    session_id, session_holder_pid(exc.error)
                ) from exc
            if exc.error.code is ProtocolErrorCode.NOT_FOUND:
                raise SessionNotFoundError(session_id) from exc
            if exc.error.code is ProtocolErrorCode.INVALID_PARAMS:
                raise InvalidRequestError(exc.error.message) from exc
            raise
        await self._send_title(
            session.id if session is not None else session_id,
            SessionInfoUpdate(
                session_update="session_info_update",
                title=response.title,
                updated_at=response.updated_at,
            ),
            session,
        )
        return response.title

    async def _delete_session(self, session_id: str) -> None:
        try:
            session = self._find_live_session(session_id)
            if session is None:
                await (await self._host_resources()).delete_session(session_id)
                return

            saved_session_id = session.app_server.exit_summary().session_id
            await session.close()
            self.sessions.pop(session.id, None)
            if saved_session_id is not None:
                await (await self._host_resources()).delete_session(saved_session_id)
        except AppServerResponseError as exc:
            if is_session_busy(exc.error):
                raise SessionOpenElsewhereError(
                    session_id, session_holder_pid(exc.error)
                ) from exc
            # ACP: deleting a session that does not exist succeeds silently.
            if exc.error.code is not ProtocolErrorCode.NOT_FOUND:
                raise

    @override
    async def ext_notification(self, method: str, params: dict) -> None:
        if method != "telemetry/send":
            return
        try:
            notification = TelemetryNotification.model_validate(params)
        except ValidationError as exc:
            raise InvalidRequestError(
                f"Invalid ACP telemetry notification: {exc}"
            ) from exc
        session = self.sessions.get(notification.session_id)
        if session is None:
            return
        match notification.event:
            case "vibe.at_mention_inserted":
                session.app_server.resources.telemetry.record(
                    notification.event, notification.properties
                )
            case "vibe.user_rating_feedback":
                session.app_server.resources.telemetry.record(
                    notification.event,
                    {
                        "rating": notification.properties.get("rating", 0),
                        "model": session.app_server.resources.config.current.active_model.alias,
                    },
                    correlate_last_request=True,
                )
            case _:
                logger.warning(
                    "Ignoring unsupported ACP telemetry event: %s", notification.event
                )

    def on_connect(self, conn: Client) -> None:
        self.client = conn

    async def _host_resources(self) -> AppServerHost:
        if self._passive_host is not None:
            return self._passive_host
        async with self._passive_host_lock:
            if self._passive_host is None:
                self._passive_host = await self._harness_host.connect(
                    LocalHarnessOptions(
                        client=self._client_descriptor(),
                        session_options=SessionOptions(cwd=str(Path.cwd())),
                    )
                )
        return self._passive_host

    async def _rebind_credentials(self) -> None:
        # Rebind every live app-server connection in place so open sessions and
        # the passive host pick up new credentials without dropping in-flight
        # IDE requests. Resolve once off the event loop so open sessions do not
        # repeat blocking OS keyring reads.
        from vibe.setup.auth._auth_mechanism import resolve_cli_auth_mechanism

        resolved = await asyncio.to_thread(resolve_cli_auth_mechanism, entrypoint="acp")
        self._harness_host.rebind_credentials(resolved)

    async def _load_onboarding_context(self) -> OnboardingContext:
        # The connection binds the process's credential selection, so the
        # process and its passive host must exist before the reader asks it.
        await self._host_resources()
        if self._onboarding_contexts is None:
            self._onboarding_contexts = OnboardingContextReader(
                org_config=self._harness_host.services.org_config,
                model_catalog=self._harness_host.services.model_catalog,
                experiments=self._harness_host.services.experiments,
                session_configs=self._harness_host.services.session_configs,
                credentials=self._harness_host.process_credentials(),
            )
        return await self._onboarding_contexts.load()

    async def _trust_extension(self, method: str, params: dict[str, Any]) -> dict:
        requested_session = params.get("sessionId") or params.get("session_id")
        session = (
            self._get_session(requested_session)
            if isinstance(requested_session, str)
            else None
        )
        if method == "trust/status":
            if session is not None:
                response = await session.app_server.resources.workspace.trust_status(
                    params.get("cwd")
                )
            else:
                host = await self._host_resources()
                response = await host.trust_status(params.get("cwd"))
        else:
            # A trust decision is a persistent write to the trust store, so an
            # untrusted ACP peer's claim must be anchored to a session Vibe
            # itself created: a session-less claim is rejected outright, and
            # the session-scoped backend route pins the decision to the
            # session's own working directory.
            if session is None:
                raise InvalidRequestError("Trust decisions require a valid sessionId")
            try:
                response = await session.app_server.resources.workspace.decide_trust(
                    cast(Any, params.get("decision")), cwd=params.get("cwd")
                )
            except ValidationError as exc:
                raise InvalidRequestError(str(exc)) from exc
            except AppServerResponseError as exc:
                raise InvalidRequestError(exc.error.message) from exc
        return {
            "trust_status": response.status,
            "details": (
                response.details.model_dump(mode="json", by_alias=True)
                if response.details is not None
                else None
            ),
        }

    async def _loops_extension(self, method: str, params: dict[str, Any]) -> dict:
        try:
            if method == "loops/list":
                request: (
                    LoopsListRequest
                    | LoopsCreateRequest
                    | LoopsDeleteRequest
                    | LoopsClearRequest
                ) = LoopsListRequest.model_validate(params)
            elif method == "loops/create":
                request = LoopsCreateRequest.model_validate(params)
            elif method == "loops/delete":
                request = LoopsDeleteRequest.model_validate(params)
            elif method == "loops/clear":
                request = LoopsClearRequest.model_validate(params)
            else:
                raise NotImplementedMethodError(method)
        except ValidationError as exc:
            raise InvalidRequestError(f"Invalid ACP loops request: {exc}") from exc

        session = self._find_live_session(request.session_id)
        if session is None or session.app_server is None:
            raise SessionNotFoundError(request.session_id)

        loops = session.app_server.resources.loops
        try:
            if method == "loops/list":
                result = await loops.list()
                return {"loops": [loop.model_dump(mode="json") for loop in result]}
            elif method == "loops/create":
                assert isinstance(request, LoopsCreateRequest)
                loop = await loops.create(request.interval, request.prompt)
                return {"loop": loop.model_dump(mode="json")}
            elif method == "loops/delete":
                assert isinstance(request, LoopsDeleteRequest)
                loop = await loops.delete(request.loop_id)
                return {"loop": loop.model_dump(mode="json")}
            else:
                count = await loops.clear()
                return {"count": count}
        except AppServerResponseError as exc:
            raise InvalidRequestError(exc.error.message) from exc

    async def _rewind_extension(self, method: str, params: dict[str, Any]) -> dict:
        session_id = params.get("sessionId") or params.get("session_id")
        entry_id = params.get("messageId") or params.get("message_id")
        if not isinstance(session_id, str) or not isinstance(entry_id, str):
            raise InvalidRequestError("Rewind requires sessionId and messageId")
        session = self._get_session(session_id)
        if method == "rewind/preview":
            try:
                paths = await session.app_server.resources.sessions.rewind_preview(
                    entry_id
                )
            except AppServerResponseError as exc:
                raise InvalidRequestError(exc.error.message) from exc
            return {"paths": paths}
        try:
            response = await session.app_server.resources.sessions.rewind(
                entry_id,
                restore_files=bool(params.get("restoreFiles", True)),
                inplace=True,
            )
        except AppServerResponseError as exc:
            raise InvalidRequestError(exc.error.message) from exc
        if self._takes_plans_by_id():
            # The rewind drops the todo list without a history event to forward;
            # the checkpoint it leaves removes the plan when the session replays.
            await self.client.session_update(
                session_id=session.id, update=todo_plan_removed()
            )
            session.last_update_at = time.monotonic()
        return {
            "messageContent": response.message,
            "restoreErrors": list(response.restore_errors),
            "restoredPaths": list(response.restored_paths),
        }

    async def _review_extension(self, method: str, params: dict[str, Any]) -> dict:
        try:
            match method:
                case "review/state":
                    request = ReviewStateParams.model_validate(params)
                    review = self._get_session(
                        request.session_id
                    ).app_server.resources.review
                    response = await review.state()
                case "review/baseline":
                    request = ReviewBaselineParams.model_validate(params)
                    review = self._get_session(
                        request.session_id
                    ).app_server.resources.review
                    response = await review.baseline(request.path)
                case "review/turnDiff":
                    request = ReviewTurnDiffParams.model_validate(params)
                    review = self._get_session(
                        request.session_id
                    ).app_server.resources.review
                    response = await review.turn_diff(request.path, request.owner)
                case "review/hunks":
                    request = ReviewHunksParams.model_validate(params)
                    review = self._get_session(
                        request.session_id
                    ).app_server.resources.review
                    response = await review.hunks(request.path, request.owner)
                case "review/approve" | "review/revert":
                    request = ReviewMutationParams.model_validate(params)
                    review = self._get_session(
                        request.session_id
                    ).app_server.resources.review
                    try:
                        if method == "review/approve":
                            await review.approve(request.target)
                        else:
                            await review.revert(request.target)
                    except AppServerResponseError as exc:
                        raise InvalidRequestError(exc.error.message) from exc
                    return {}
                case _:
                    raise NotImplementedMethodError(method)
        except ValidationError as exc:
            raise InvalidRequestError(f"Invalid ACP {method} request: {exc}") from exc
        return response.model_dump(mode="json", by_alias=True)

    # -- connectors ------------------------------------------------------------

    @staticmethod
    def _connectors_request[RequestT: BaseModel](
        model: type[RequestT], params: dict
    ) -> RequestT:
        try:
            return model.model_validate(params)
        except ValidationError as exc:
            raise InvalidRequestError(f"Invalid ACP connectors request: {exc}") from exc

    # Mutations answer with the recomputed list, so clients never re-read it.
    async def _connectors_extension(self, method: str, params: dict[str, Any]) -> dict:
        response: BaseModel
        try:
            match method:
                case "connectors/list":
                    listing = self._connectors_request(ConnectorsListRequest, params)
                    response = self._connector_list(
                        await self._connectors_resource(listing.session_id).read()
                    )
                case "connectors/authUrl":
                    auth = self._connectors_request(ConnectorRequest, params)
                    response = ConnectorAuthUrlResponse(
                        url=await self._connectors_resource(
                            auth.session_id
                        ).connector_auth_url(auth.name)
                    )
                case "connectors/connect":
                    connect = self._connectors_request(ConnectorRequest, params)
                    response = self._connector_list(
                        await self._connectors_resource(
                            connect.session_id
                        ).connect_connector(connect.name)
                    )
                case "connectors/refresh":
                    refresh = self._connectors_request(ConnectorsRefreshRequest, params)
                    resource = self._connectors_resource(refresh.session_id)
                    # Each answers with a tool count, so read the state back once.
                    failures: list[AppServerResponseError] = []
                    for name in refresh.names:
                        try:
                            await resource.refresh_connector(name)
                        except AppServerResponseError as exc:
                            failures.append(exc)
                    if len(failures) == len(refresh.names):
                        raise failures[0]
                    response = self._connector_list(resource.state)
                case "connectors/toggle":
                    toggle = self._connectors_request(ConnectorsToggleRequest, params)
                    response = self._connector_list(
                        await self._connectors_resource(toggle.session_id).toggle(
                            toggle.name,
                            source="connector",
                            disabled=toggle.disabled,
                            tool_name=toggle.tool_name,
                        )
                    )
                case _:
                    raise NotImplementedMethodError(method)
        except AppServerResponseError as exc:
            raise InvalidRequestError(exc.error.message) from exc
        return response.model_dump(mode="json")

    # Opted into at initialize, like terminal auth: older clients reject the
    # `needs_connect` reachability they have no action for.
    def _connector_list(self, state: MCPState) -> ConnectorsListResponse:
        return ConnectorsListResponse.from_state(
            state, client_can_connect=self._client_meta_flag("connectors-connect")
        )

    # Opted into at initialize, like `connectors-connect`: older clients decode
    # `authState` against a closed enum and would reject `cli_oidc`.
    def _wire_auth_state(self, kind: AuthStateKind) -> AuthStateKind:
        if kind is AuthStateKind.CLI_OIDC and not self._client_meta_flag(
            "auth-status-cli-oidc"
        ):
            return AuthStateKind.OS_KEYRING
        return kind

    def _connectors_resource(self, session_id: str) -> MCPResource:
        return self._get_session(session_id).app_server.resources.mcp

    async def _trust_meta(self, session: AcpSession, cwd: str) -> dict[str, Any]:
        response = await session.app_server.resources.workspace.trust_status(cwd)
        return {
            "workspace_trust": {
                "status": response.status,
                "details": (
                    response.details.model_dump(mode="json", by_alias=True)
                    if response.details is not None
                    else None
                ),
            }
        }

    def _mode_state(
        self, session: AcpSession
    ) -> tuple[SessionModeState, SessionConfigOptionSelect]:
        agents = session.app_server.resources.agents
        return build_mode_state(agents.policies, agents.active_policy)

    def _is_primary_mode(self, session: AcpSession, mode_id: str) -> bool:
        modes, _ = self._mode_state(session)
        return any(mode.id == mode_id for mode in modes.available_modes)

    def _agent_option(self, session: AcpSession) -> SessionConfigOptionSelect | None:
        agents = session.app_server.resources.agents
        return build_agent_config(agents.all, agents.active)

    def _is_primary_agent(self, session: AcpSession, name: str) -> bool:
        option = self._agent_option(session)
        return option is not None and any(
            choice.value == name for choice in option.options
        )

    @staticmethod
    def _record_skill_command(session: AcpSession, text: str) -> None:
        command, _, _ = text.strip().partition(" ")
        if not command.startswith("/"):
            return
        name = command[1:].casefold()
        skill = next(
            (
                candidate
                for candidate in session.app_server.resources.runtime.skills
                if candidate.user_invocable and candidate.name.casefold() == name
            ),
            None,
        )
        if skill is None:
            return
        session.app_server.resources.telemetry.record(
            "vibe.slash_command_used", {"command": skill.name, "command_type": "skill"}
        )

    def _config_options(
        self, session: AcpSession
    ) -> list[SessionConfigOptionSelect | SessionConfigOptionBoolean]:
        _, mode = self._mode_state(session)
        config = session.app_server.resources.config.current
        agent = self._agent_option(session)
        return [
            mode,
            *([agent] if agent is not None else []),
            build_model_config(config),
            make_thinking_response(config),
        ]

    def _usage(self, session: AcpSession, at_start: TokenUsage) -> Usage:
        usage = session.app_server.resources.runtime.stats.token_usage
        cached = max(0, usage.cached_input_tokens - at_start.cached_input_tokens)
        return Usage(
            input_tokens=max(0, usage.input_tokens - at_start.input_tokens),
            output_tokens=max(0, usage.output_tokens - at_start.output_tokens),
            total_tokens=max(0, usage.total_tokens - at_start.total_tokens),
            cached_read_tokens=cached or None,
        )

    def _send_usage_update(self, session: AcpSession) -> None:
        session.last_update_at = time.monotonic()

        async def send() -> None:
            runtime = session.app_server.resources.runtime
            stats = runtime.stats
            cost = (
                Cost(amount=stats.session_cost, currency="USD")
                if stats.session_cost > 0
                else None
            )
            await self.client.session_update(
                session_id=session.id,
                update=UsageUpdate(
                    session_update="usage_update",
                    used=stats.context_tokens,
                    size=runtime.context_window,
                    cost=cost,
                    **{
                        "_meta": {
                            "steps": stats.steps,
                            "promptTokens": stats.session_prompt_tokens,
                            "completionTokens": stats.session_completion_tokens,
                            "cachedTokens": stats.session_cached_tokens,
                            "totalTokens": stats.session_total_llm_tokens,
                            "tokensPerSecond": stats.tokens_per_second,
                            "lastTurnDuration": stats.last_turn_duration,
                            "lastTurnTotalTokens": stats.last_turn_total_tokens,
                        }
                    },
                ),
            )

        session.spawn(send())

    async def _send_initial_commands(self, session: AcpSession) -> None:
        await asyncio.sleep(INITIAL_AVAILABLE_COMMANDS_DELAY_SECONDS)
        await self._command_controller.send_commands(session)

    def _spawn_config_options(self, session: AcpSession) -> None:
        session.spawn(self._send_config_options(session))

    async def _send_config_options(self, session: AcpSession) -> None:
        await self.client.session_update(
            session_id=session.id,
            update=ConfigOptionUpdate(
                session_update="config_option_update",
                config_options=self._config_options(session),
            ),
        )

    def _get_session(self, session_id: str) -> AcpSession:
        if session := self.sessions.get(session_id):
            return session
        raise SessionNotFoundError(session_id)

    def _find_live_session(self, session_id: str) -> AcpSession | None:
        return self.sessions.get(session_id) or next(
            (
                session
                for session in self.sessions.values()
                if session.app_server.session_id == session_id
            ),
            None,
        )


async def _serve_acp_agent(agent: VibeAcpAgent) -> None:
    try:
        await run_agent(
            agent=agent, use_unstable_protocol=True, observers=[acp_message_observer]
        )
    finally:
        await agent.close()


def _terminate_server(server: asyncio.Task[None]) -> None:
    server.cancel()
    # A second cancellation stops an agent close that outlives its budget.
    server.get_loop().call_later(_SIGTERM_CLOSE_TIMEOUT_SECONDS, server.cancel)


def run_acp_server(
    *, environ_before_dotenv_load: Mapping[str, str] | None = None
) -> None:
    agent = VibeAcpAgent(environ_before_dotenv_load=environ_before_dotenv_load)
    previous_sigterm_handler = signal.getsignal(signal.SIGTERM)
    server: asyncio.Task[None] | None = None
    terminating = False

    async def serve() -> None:
        nonlocal server
        server = asyncio.current_task()
        with waking_loop_on_signals():
            await _serve_acp_agent(agent)

    def handle_sigterm(_signum: int, _frame: Any) -> None:
        nonlocal terminating
        if server is None:
            raise KeyboardInterrupt
        # Past the first SIGTERM, raising would interrupt the shutdown itself.
        if server.done() or server.get_loop().is_closed():
            # The teardown can wait on worker threads: let the next SIGTERM end it.
            signal.signal(signal.SIGTERM, previous_sigterm_handler)
            return
        if terminating:
            server.get_loop().call_soon_threadsafe(server.cancel)
            return
        terminating = True
        # Cancel the server from the loop rather than raise here: raised while
        # another task runs, the interrupt is stored on that task and re-raised
        # when the shutdown awaits it. The loop then closes with the server task
        # pending, and the worker threads that stop when it ends block the
        # process exit forever.
        server.get_loop().call_soon_threadsafe(_terminate_server, server)

    signal.signal(signal.SIGTERM, handle_sigterm)
    try:
        asyncio.run(serve())
    except asyncio.CancelledError:
        if not terminating:
            raise
    except BaseExceptionGroup as group:
        # Cancelled close steps, collected together by the runtime close.
        if not terminating or group.split(asyncio.CancelledError)[1] is not None:
            raise
    except KeyboardInterrupt:
        with suppress(Exception):
            asyncio.run(asyncio.wait_for(agent.close(), timeout=1.0))
    finally:
        signal.signal(signal.SIGTERM, previous_sigterm_handler)
