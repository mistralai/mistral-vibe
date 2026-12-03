"""Structured ACP error classes for the Vibe agent.

Error codes follow JSON-RPC 2.0 (https://www.jsonrpc.org/specification#error_object)
and ACP error handling (https://agentclientprotocol.com/protocol/overview#error-handling):

  -32700            Parse error (JSON-RPC standard)
  -32600            Invalid request (JSON-RPC standard)
  -32601            Method not found (JSON-RPC standard)
  -32602            Invalid params (JSON-RPC standard)
  -32603            Internal error (JSON-RPC standard)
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
"""

from __future__ import annotations

from datetime import UTC, datetime
from http import HTTPStatus
from typing import Any

from acp import RequestError

from vibe.app_server.models import PublicError, TurnErrorCode
from vibe.app_server.protocol import ProtocolError, ProtocolErrorCode

# JSON-RPC 2.0 standard codes
UNAUTHENTICATED = -32000
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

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


class VibeRequestError(RequestError):
    code: int

    def __init__(self, message: str, data: dict[str, Any] | None = None) -> None:
        super().__init__(self.code, message, data)


class UnauthenticatedError(VibeRequestError):
    code = UNAUTHENTICATED

    def __init__(self, detail: str) -> None:
        super().__init__(message=detail)

    @classmethod
    def for_provider(
        cls, provider_name: str, *, oidc: bool = False
    ) -> UnauthenticatedError:
        if oidc:
            return cls("Sign in to Mistral to continue.")
        return cls(f"Missing API key for {provider_name} provider.")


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
    code = INVALID_PARAMS

    def __init__(self, session_id: str) -> None:
        super().__init__(
            message=f"Session not found: {session_id}", data={"session_id": session_id}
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
        self, provider: str | None, model: str | None, reset_at: str | None
    ) -> None:
        data = _model_data(provider, model) | {"reason": "usage_limit"}
        message = "You're out of Vibe allowance."
        if (reset := _parse_reset_at(reset_at)) is not None:
            data["resetAt"] = reset.isoformat()
            message += f" It resets on {reset:%B} {reset.day}, {reset.year}."
        super().__init__(message=message, data=data)


class ContextTooLongError(VibeRequestError):
    code = CONTEXT_TOO_LONG

    def __init__(self, provider: str, model: str) -> None:
        super().__init__(
            message=f"Context too long for {provider} (model: {model}). "
            "Run /compact to summarize the conversation, or start a new session.",
            data={"provider": provider, "model": model},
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


class InternalError(VibeRequestError):
    code = INTERNAL_ERROR

    def __init__(self, detail: str) -> None:
        super().__init__(message=detail or "Internal error")


# `model_billing_denied` is the harness's payment refusal; the app server
# passes it through unmapped.
_USAGE_LIMIT_CODES = frozenset({TurnErrorCode.USAGE_LIMIT, "model_billing_denied"})


def is_usage_limit(error: PublicError) -> bool:
    return error.code in _USAGE_LIMIT_CODES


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


def from_public_error(
    error: PublicError, reset_at: str | None = None
) -> VibeRequestError:
    details = error.details if isinstance(error.details, dict) else {}
    provider = details.get("provider")
    model = details.get("model")
    reason = details.get("reason")
    provider_name = provider if isinstance(provider, str) else None
    model_name = model if isinstance(model, str) else None
    match error.code:
        case _ if is_usage_limit(error):
            mapped: VibeRequestError = UsageLimitError(
                provider_name, model_name, reset_at
            )
        case TurnErrorCode.RATE_LIMIT:
            mapped = RateLimitError(provider_name, model_name)
        case TurnErrorCode.CONTEXT_TOO_LONG if isinstance(provider, str) and isinstance(
            model, str
        ):
            mapped = ContextTooLongError(provider, model)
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
        case TurnErrorCode.INVALID_API_KEY if _is_forbidden_turn_error(details):
            mapped = ConfigurationError(error.message)
        case TurnErrorCode.INVALID_API_KEY:
            mapped = UnauthenticatedError(error.message)
        case TurnErrorCode.CREDENTIAL_UNAVAILABLE:
            mapped = CredentialUnavailableError(error.message)
        case TurnErrorCode.INVALID_MODEL:
            mapped = ConfigurationError(error.message)
        case _:
            mapped = InternalError(error.message)
    return mapped


def from_app_server_error(error: ProtocolError) -> VibeRequestError:
    details = error.data if isinstance(error.data, dict) else {}
    reason = details.get("reason")
    match error.code:
        case ProtocolErrorCode.COMPACTION_FAILED if isinstance(reason, str):
            return CompactionError(reason, error.message)
        case _:
            return InternalError(error.message)
