"""Structured ACP error classes for the Vibe agent.

Error codes follow JSON-RPC 2.0 (https://www.jsonrpc.org/specification#error_object)
and ACP error handling (https://agentclientprotocol.com/protocol/overview#error-handling):

  -32700            Parse error (JSON-RPC standard)
  -32600            Invalid request (JSON-RPC standard)
  -32601            Method not found (JSON-RPC standard)
  -32602            Invalid params (JSON-RPC standard)
  -32603            Internal error (JSON-RPC standard)
  -32002            Resource not found (ACP), such as an unknown session
  -32000 to -32099  Server errors (JSON-RPC implementation-defined)
  -31xxx            Application errors (Vibe-specific, outside reserved range)

Vibe application codes:
  -31001            Rate limited, or out of Vibe allowance
  -31002            Configuration error
  -31003            Conversation limit
  -31004            Context too long
  -31005            Refusal
  -31006            Compaction failed
  -31007            Invalid image attachment
  -31008            Images not supported by the active model
  -31009            Sign-in could not be checked right now (retryable)
  -31010            A prompt is already running in the session
  -31011            Session is open in another Vibe process
  -31012            The active model requires a plan upgrade
  -31013            The session's connection to Vibe ended
  -31014            Windows denies the user's account access to the Vibe home
"""

from __future__ import annotations

import ast
from datetime import UTC, datetime
import errno
from http import HTTPStatus
from pathlib import Path
import re
from typing import Any

from acp import RequestError

from vibe.app_server.models import PublicError, TurnErrorCode
from vibe.app_server.protocol import ProtocolError, ProtocolErrorCode
from vibe.utils.platform import is_windows
from vibe.utils.vibe_home import get_vibe_home

# JSON-RPC 2.0 standard codes
UNAUTHENTICATED = -32000
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
RESOURCE_NOT_FOUND = -32002

# Vibe application codes (outside JSON-RPC reserved range)
RATE_LIMITED = -31001
CONFIGURATION_ERROR = -31002
CONVERSATION_LIMIT = -31003
CONTEXT_TOO_LONG = -31004
REFUSAL = -31005
COMPACTION_FAILED = -31006
INVALID_IMAGE_ATTACHMENT = -31007
IMAGES_NOT_SUPPORTED = -31008
CREDENTIAL_UNAVAILABLE = -31009
TURN_ALREADY_RUNNING = -31010
SESSION_OPEN_ELSEWHERE = -31011
MODEL_REQUIRES_UPGRADE = -31012
SESSION_ENDED = -31013
VIBE_HOME_ACCESS_DENIED = -31014

MODEL_REQUIRES_UPGRADE_REASON = "model_requires_upgrade"
# The app server's `harnessCode` for a Vibe home its account cannot open.
VIBE_HOME_ACCESS_DENIED_REASON = "vibe_home_access_denied"
# The harness's `reason`s when compacting cannot fix a refusal as too long: the
# provider still refused after compaction, or refused even the smallest
# compaction request.
COMPACTION_REFUSAL_REASONS = frozenset({"after_compaction", "minimal_summary_request"})


class VibeRequestError(RequestError):
    code: int

    def __init__(self, message: str, data: dict[str, Any] | None = None) -> None:
        super().__init__(self.code, message, data)


class UnauthenticatedError(VibeRequestError):
    code = UNAUTHENTICATED

    def __init__(self, detail: str, *, provider: str | None = None) -> None:
        super().__init__(message=detail)
        self.provider = provider or None

    @classmethod
    def for_provider(
        cls, provider_name: str, *, oidc: bool = False
    ) -> UnauthenticatedError:
        if oidc:
            return cls("Sign in to Mistral to continue.", provider=provider_name)
        return cls(
            f"Missing API key for {provider_name} provider.", provider=provider_name
        )


class NotImplementedMethodError(VibeRequestError):
    code = METHOD_NOT_FOUND

    def __init__(self, method: str) -> None:
        super().__init__(
            message=f"Method not implemented: {method}", data={"method": method}
        )


class InvalidRequestError(VibeRequestError):
    code = INVALID_PARAMS

    def __init__(self, detail: str) -> None:
        super().__init__(message=detail)


class SessionNotFoundError(VibeRequestError):
    code = RESOURCE_NOT_FOUND

    def __init__(self, session_id: str) -> None:
        super().__init__(
            message=f"Session not found: {session_id}", data={"sessionId": session_id}
        )


class SessionOpenElsewhereError(VibeRequestError):
    code = SESSION_OPEN_ELSEWHERE

    def __init__(self, session_id: str, process_id: int | None = None) -> None:
        holder = "" if process_id is None else f" (pid {process_id})"
        data: dict[str, Any] = {"session_id": session_id}
        if process_id is not None:
            data["process_id"] = process_id
        super().__init__(
            message=f"This session is open in another Vibe process{holder}. "
            "Close it there, or end that process, then try again.",
            data=data,
        )


class SessionEndedError(VibeRequestError):
    code = SESSION_ENDED

    def __init__(self) -> None:
        super().__init__(
            message="This session has ended. Start a new session to continue."
        )


def is_session_busy(error: ProtocolError) -> bool:
    return (
        error.code is ProtocolErrorCode.CONFLICT
        and isinstance(error.data, dict)
        and error.data.get("harnessCode") == "session_busy"
    )


def session_holder_pid(error: ProtocolError) -> int | None:
    details = error.data.get("details") if isinstance(error.data, dict) else None
    pid = details.get("process_id") if isinstance(details, dict) else None
    return pid if type(pid) is int and pid > 0 else None


_OSERROR_PREFIX = re.compile(r"\[(Errno|WinError) (\d+)\]")
_FULL_DISK_CODES = {
    "Errno": frozenset({errno.ENOSPC}),
    # ERROR_HANDLE_DISK_FULL, ERROR_DISK_FULL
    "WinError": frozenset({39, 112}),
}
_READ_ONLY_DISK_CODES = {
    "Errno": frozenset({errno.EROFS}),
    # ERROR_WRITE_PROTECT
    "WinError": frozenset({19}),
}


def _has_oserror_code(
    error: ProtocolError | PublicError, codes: dict[str, frozenset[int]]
) -> bool:
    # The app server answers an unhandled OSError with its `str`: `[Errno N] ...`,
    # or `[WinError N] ...` on Windows.
    match = _OSERROR_PREFIX.match(error.message)
    return match is not None and int(match[2]) in codes[match[1]]


def is_disk_full(error: ProtocolError | PublicError) -> bool:
    return _has_oserror_code(error, _FULL_DISK_CODES)


def is_disk_read_only(error: ProtocolError | PublicError) -> bool:
    return _has_oserror_code(error, _READ_ONLY_DISK_CODES)


# The user's prompt is refused: the app server's PromptPreparationError messages
# and the harness's animated-GIF attachment check.
_PROMPT_INPUT_REFUSAL = re.compile(
    r"Too many file mentions: |Too many image attachments \(|"
    r"Failed to attach (file|image) |animated GIFs are not supported by the model;"
)


def is_prompt_input_refusal(error: ProtocolError) -> bool:
    # These refusals carry no data; a schema rejection carries its issues.
    return (
        error.code is ProtocolErrorCode.INVALID_PARAMS
        and error.data is None
        and _PROMPT_INPUT_REFUSAL.match(error.message) is not None
    )


def _model_data(provider: str | None, model: str | None) -> dict[str, Any]:
    data: dict[str, Any] = {}
    if provider is not None:
        data["provider"] = provider
    if model is not None:
        data["model"] = model
    return data


def _parse_reset_at(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


class RateLimitError(VibeRequestError):
    code = RATE_LIMITED

    def __init__(self, provider: str | None = None, model: str | None = None) -> None:
        target = f" for {provider} (model: {model})" if provider and model else ""
        super().__init__(
            message=f"Rate limit exceeded{target}.", data=_model_data(provider, model)
        )


class UsageLimitError(VibeRequestError):
    # Shares -31001 with rate limits: ACP clients such as T3 Code show their
    # "Limited" state for that code only.
    code = RATE_LIMITED

    def __init__(
        self,
        provider: str | None,
        model: str | None,
        reset_at: str | None,
        budget_denial: str | None = None,
    ) -> None:
        data = _model_data(provider, model) | {"reason": "usage_limit"}
        if budget_denial is not None:
            super().__init__(message=budget_denial, data=data)
            return
        message = "You're out of Vibe allowance."
        if (reset := _parse_reset_at(reset_at)) is not None:
            data["resetAt"] = reset.isoformat()
            message += f" It resets on {reset:%B} {reset.day}, {reset.year}."
        super().__init__(message=message, data=data)


class ContextTooLongError(VibeRequestError):
    code = CONTEXT_TOO_LONG

    def __init__(
        self,
        provider: str | None = None,
        model: str | None = None,
        *,
        after_compaction: str | None = None,
        reason: str | None = None,
    ) -> None:
        if after_compaction is not None:
            # Compacting could not help, so the /compact advice would not either.
            super().__init__(message=after_compaction, data={"reason": reason})
            return
        target = f" for {provider} (model: {model})" if provider and model else ""
        super().__init__(
            message=f"Context too long{target}. "
            "Run /compact to summarize the conversation, or start a new session.",
            data=_model_data(provider, model),
        )


class RefusalError(VibeRequestError):
    code = REFUSAL

    def __init__(
        self,
        provider: str,
        model: str,
        category: str | None = None,
        explanation: str | None = None,
    ) -> None:
        category_suffix = f" (category: {category})" if category else ""
        detail = explanation or (
            "Try rephrasing your request or starting a new conversation."
        )
        super().__init__(
            message=f"The model declined to respond for {provider} "
            f"(model: {model}){category_suffix}. {detail}",
            data={
                "provider": provider,
                "model": model,
                "category": category,
                "explanation": explanation,
            },
        )


class CompactionError(VibeRequestError):
    code = COMPACTION_FAILED

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(message=detail, data={"reason": reason})


class ConfigurationError(VibeRequestError):
    code = CONFIGURATION_ERROR

    def __init__(self, detail: str) -> None:
        super().__init__(message=detail)


class CredentialUnavailableError(VibeRequestError):
    code = CREDENTIAL_UNAVAILABLE

    def __init__(self, detail: str) -> None:
        super().__init__(message=detail, data={"retryable": True})


class InvalidImageAttachmentError(VibeRequestError):
    code = INVALID_IMAGE_ATTACHMENT

    def __init__(self, detail: str, reason: str) -> None:
        super().__init__(message=detail, data={"reason": reason})


class ImagesNotSupportedError(VibeRequestError):
    code = IMAGES_NOT_SUPPORTED

    def __init__(self, model: str) -> None:
        super().__init__(
            message=f"Model `{model}` does not support images. "
            f"Switch model, or ask me to enable the support for this model."
        )


class ConversationLimitError(VibeRequestError):
    code = CONVERSATION_LIMIT

    def __init__(self, detail: str) -> None:
        super().__init__(message=detail)


class TurnAlreadyRunningError(VibeRequestError):
    code = TURN_ALREADY_RUNNING

    def __init__(self) -> None:
        super().__init__(
            message="A prompt is already running in this session. "
            "Wait for it to finish or cancel it, then send your message again."
        )


class ModelRequiresUpgradeError(VibeRequestError):
    # Not -31001: T3 Code shows that code as a usage limit, which waiting fixes.
    code = MODEL_REQUIRES_UPGRADE

    def __init__(self, detail: str, model: str | None) -> None:
        data: dict[str, Any] = {"reason": MODEL_REQUIRES_UPGRADE_REASON}
        if model is not None:
            data["model"] = model
        super().__init__(
            message=f"{detail.rstrip('.')}. "
            "Pick another model, then send your message again.",
            data=data,
        )


class VibeHomeAccessDeniedError(VibeRequestError):
    code = VIBE_HOME_ACCESS_DENIED

    def __init__(self, path: str, vibe_home: str) -> None:
        super().__init__(
            message=f"Windows denies your account access to {path}. "
            f"Fix the permissions of {vibe_home} so your account has full "
            "control of it (it was likely created from an administrator "
            "prompt), then try again.",
            data={
                "reason": VIBE_HOME_ACCESS_DENIED_REASON,
                "path": path,
                "vibeHome": vibe_home,
            },
        )


class InternalError(VibeRequestError):
    code = INTERNAL_ERROR

    def __init__(self, detail: str) -> None:
        super().__init__(message=detail or "Internal error")


# `model_billing_denied` is the harness's payment refusal; the app server
# passes it through unmapped.
_USAGE_LIMIT_CODES = frozenset({TurnErrorCode.USAGE_LIMIT, "model_billing_denied"})


def is_usage_limit(error: PublicError) -> bool:
    return error.code in _USAGE_LIMIT_CODES


# Billing's sentences for a spent budget before they named its window, amount
# and reset time.
_UNNAMED_BUDGET_DENIALS = frozenset({"Vibe budget exhausted.", "API budget exhausted."})
# The API gateway's error types for Billing's refusals all start with it: a spent
# budget, a spending limit an admin set, a failed payment.
_BILLING_REASON_PREFIX = "billing_"


def budget_denial_message(error: PublicError) -> str | None:
    """Billing's own sentence for a refusal: what ran out, and what to do.

    ``None`` for a refusal without one, and for a spent budget from a Billing whose
    sentence names neither the window nor its reset: the month's reset date is
    then the best answer.
    """
    if not is_usage_limit(error) or not isinstance(error.details, dict):
        return None
    reason = error.details.get("reason")
    message = error.details.get("message")
    if not isinstance(reason, str) or not reason.startswith(_BILLING_REASON_PREFIX):
        return None
    if not isinstance(message, str):
        return None
    message = message.strip()
    return message if message and message not in _UNNAMED_BUDGET_DENIALS else None


# HTTPX errors of a model call that could not reach the API: DNS, refused or reset.
_NETWORK_FAILURE_TYPES = frozenset({
    "ConnectError",
    "ConnectTimeout",
    "ReadError",
    "WriteError",
})
# HTTPX's RemoteProtocolError messages for a dropped connection; a malformed
# response raises it too, and stays reported.
_DROPPED_CONNECTION = re.compile(
    r"Server disconnected without sending a response|"
    r"peer closed connection without sending complete message body"
)
# The local runtime's adapters, when the provider itself aborts the stream.
_ABORTED_MODEL_STREAM = re.compile(
    r"Model stream (from .+ )?ended with the error finish reason\.\Z"
)


def _backend_exception_type(error: PublicError) -> object:
    if error.code != TurnErrorCode.BACKEND_ERROR or not isinstance(error.details, dict):
        return None
    return error.details.get("exceptionType")


def is_network_failure(error: PublicError) -> bool:
    exception_type = _backend_exception_type(error)
    return exception_type in _NETWORK_FAILURE_TYPES or (
        exception_type == "RemoteProtocolError"
        and _DROPPED_CONNECTION.match(error.message) is not None
    )


def is_aborted_model_stream(error: PublicError) -> bool:
    return (
        _backend_exception_type(error) == "IncompleteProviderStream"
        and _ABORTED_MODEL_STREAM.match(error.message) is not None
    )


def is_stalled_model_stream(error: PublicError) -> bool:
    # The local runtime's stream guard stopped a model call that went silent.
    return _backend_exception_type(error) == "StreamStalledError"


def _is_forbidden_turn_error(details: dict[str, Any]) -> bool:
    # HTTP 403 refuses the account or request (model tier, org restriction,
    # key scope), not the sign-in itself: prompting sign-in again cannot fix it.
    # When the harness explicitly classified a 403 as ``http_unauthorized``
    # (e.g. expired AWS Bedrock credentials), keep it on ``auth_required``.
    # Local runtime carries ``httpStatus``; target runtime emits
    # ``completion_unauthorized`` with ``status_code``.
    reason = details.get("reason")
    return reason == "http_forbidden" or (
        reason is None
        and (
            details.get("httpStatus") == HTTPStatus.FORBIDDEN
            or details.get("status_code") == HTTPStatus.FORBIDDEN
        )
    )


_PERMISSION_DENIED = re.compile(r"\[Errno 13\] Permission denied: (.+)\Z")


def _vibe_home_access_denied(error: PublicError) -> VibeHomeAccessDeniedError | None:
    # A turn's unhandled PermissionError reaches ACP as its `str`, which quotes
    # the path with `repr`. On Windows, a denied Vibe home fails every session.
    if error.code != "PermissionError" or not is_windows():
        return None
    match = _PERMISSION_DENIED.match(error.message)
    if match is None:
        return None
    try:
        path = ast.literal_eval(match[1])
    except (ValueError, SyntaxError):
        return None
    vibe_home = get_vibe_home()
    if not isinstance(path, str) or not Path(path).is_relative_to(vibe_home):
        return None
    return VibeHomeAccessDeniedError(path, str(vibe_home))


_TOO_LONG_TO_COMPACT = (
    "This conversation is too long to compact into the model's context. "
    "Start a new session to continue."
)
# Harness codes the app server passes through as is.
_HARNESS_COMPACTION_MESSAGES = {
    "compaction_replacement_too_large": _TOO_LONG_TO_COMPACT,
    "compaction_request_too_large": _TOO_LONG_TO_COMPACT,
    "invalid_compaction_summary": (
        "The model returned an unusable summary while compacting this "
        "conversation. Send your message again, or start a new session if "
        "it keeps failing."
    ),
}


def from_public_error(
    error: PublicError, reset_at: str | None = None
) -> VibeRequestError:
    details = error.details if isinstance(error.details, dict) else {}
    provider = details.get("provider")
    model = details.get("model")
    reason = details.get("reason")
    provider_name = provider if isinstance(provider, str) and provider else None
    model_name = model if isinstance(model, str) else None
    match error.code:
        case _ if is_usage_limit(error):
            mapped: VibeRequestError = UsageLimitError(
                provider_name, model_name, reset_at, budget_denial_message(error)
            )
        case TurnErrorCode.RATE_LIMIT:
            mapped = RateLimitError(provider_name, model_name)
        case TurnErrorCode.CONTEXT_TOO_LONG:
            refusal = (
                reason
                if isinstance(reason, str) and reason in COMPACTION_REFUSAL_REASONS
                else None
            )
            mapped = ContextTooLongError(
                provider_name,
                model_name,
                after_compaction=error.message if refusal else None,
                reason=refusal,
            )
        case TurnErrorCode.RESPONSE_TOO_LONG:
            mapped = ConversationLimitError(error.message)
        case TurnErrorCode.REFUSAL if isinstance(provider, str) and isinstance(
            model, str
        ):
            category = details.get("category")
            explanation = details.get("explanation")
            mapped = RefusalError(
                provider,
                model,
                category if isinstance(category, str) else None,
                explanation if isinstance(explanation, str) else None,
            )
        case TurnErrorCode.INVALID_IMAGE_ATTACHMENT:
            mapped = InvalidImageAttachmentError(
                error.message, reason=TurnErrorCode.INVALID_IMAGE_ATTACHMENT.value
            )
        case TurnErrorCode.IMAGES_NOT_SUPPORTED if isinstance(model, str):
            mapped = ImagesNotSupportedError(model)
        case TurnErrorCode.COMPACTION_FAILED if isinstance(reason, str):
            mapped = CompactionError(reason, error.message)
        case str() as code if (
            message := _HARNESS_COMPACTION_MESSAGES.get(code)
        ) is not None:
            mapped = CompactionError(code, message)
        case TurnErrorCode.INVALID_API_KEY if _is_forbidden_turn_error(details):
            mapped = ConfigurationError(error.message)
        case TurnErrorCode.INVALID_API_KEY | TurnErrorCode.SIGN_IN_EXPIRED:
            mapped = UnauthenticatedError(error.message, provider=provider_name)
        case TurnErrorCode.CREDENTIAL_UNAVAILABLE:
            mapped = CredentialUnavailableError(error.message)
        case TurnErrorCode.INVALID_MODEL:
            mapped = ConfigurationError(error.message)
        case _ if (denied := _vibe_home_access_denied(error)) is not None:
            mapped = denied
        case _:
            mapped = InternalError(error.message)
    return mapped


def from_app_server_error(error: ProtocolError) -> VibeRequestError:
    details = error.data if isinstance(error.data, dict) else {}
    reason = details.get("reason")
    match error.code:
        case ProtocolErrorCode.UNAUTHORIZED:
            provider = details.get("provider")
            provider_name = provider if isinstance(provider, str) and provider else None
            return UnauthenticatedError(error.message, provider=provider_name)
        case ProtocolErrorCode.COMPACTION_FAILED if isinstance(reason, str):
            return CompactionError(reason, error.message)
        case ProtocolErrorCode.FORBIDDEN if reason == MODEL_REQUIRES_UPGRADE_REASON:
            model = details.get("model")
            return ModelRequiresUpgradeError(
                error.message, model if isinstance(model, str) else None
            )
        case ProtocolErrorCode.FORBIDDEN if (
            details.get("harnessCode") == VIBE_HOME_ACCESS_DENIED_REASON
            and isinstance(path := details.get("path"), str)
            and isinstance(vibe_home := details.get("vibeHome"), str)
        ):
            return VibeHomeAccessDeniedError(path, vibe_home)
        case ProtocolErrorCode.INVALID_PARAMS if details.get("kind") == "configuration":
            return ConfigurationError(error.message)
        case _:
            return InternalError(error.message)
