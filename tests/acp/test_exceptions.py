from __future__ import annotations

from typing import Any

import pytest

from vibe.acp.exceptions import (
    COMPACTION_FAILED,
    CONFIGURATION_ERROR,
    CONTEXT_TOO_LONG,
    CREDENTIAL_UNAVAILABLE,
    IMAGES_NOT_SUPPORTED,
    RATE_LIMITED,
    UNAUTHENTICATED,
    CompactionError,
    ConfigurationError,
    ContextTooLongError,
    CredentialUnavailableError,
    ImagesNotSupportedError,
    UnauthenticatedError,
    from_app_server_error,
    from_public_error,
)
from vibe.app_server.models import PublicError, TurnErrorCode
from vibe.app_server.protocol import ProtocolError, ProtocolErrorCode


def test_public_compaction_error_maps_to_acp_error() -> None:
    error = from_public_error(
        PublicError(
            code=TurnErrorCode.COMPACTION_FAILED,
            message="Compaction failed",
            details={"reason": "tool_call"},
        )
    )

    assert isinstance(error, CompactionError)
    assert error.code == COMPACTION_FAILED
    assert error.data == {"reason": "tool_call"}


def test_app_server_compaction_error_maps_to_acp_error() -> None:
    error = from_app_server_error(
        ProtocolError(
            code=ProtocolErrorCode.COMPACTION_FAILED,
            message="Compaction failed",
            data={"reason": "empty_summary"},
        )
    )

    assert isinstance(error, CompactionError)
    assert error.code == COMPACTION_FAILED
    assert error.data == {"reason": "empty_summary"}


def test_public_images_not_supported_maps_to_acp_error() -> None:
    error = from_public_error(
        PublicError(
            code=TurnErrorCode.IMAGES_NOT_SUPPORTED,
            message="model does not support images",
            details={"model": "text-model"},
        )
    )

    assert isinstance(error, ImagesNotSupportedError)
    assert error.code == IMAGES_NOT_SUPPORTED


def test_usage_limit_maps_to_rate_limited_with_reset_date() -> None:
    error = from_public_error(
        PublicError(
            code=TurnErrorCode.USAGE_LIMIT,
            message="Payment required",
            details={"provider": "mistral", "model": "devstral"},
        ),
        reset_at="2026-06-01T00:00:00Z",
    )

    assert error.code == RATE_LIMITED
    assert "out of Vibe allowance" in str(error)
    assert "June 1, 2026" in str(error)
    assert error.data == {
        "provider": "mistral",
        "model": "devstral",
        "reason": "usage_limit",
        "resetAt": "2026-06-01T00:00:00+00:00",
    }


def test_billing_denied_maps_to_rate_limited_without_reset_date() -> None:
    error = from_public_error(
        PublicError(
            code="model_billing_denied",
            message="You have exhausted your budget.",
            details={"provider": "mistral", "model": "devstral", "reason": "budget"},
        )
    )

    assert error.code == RATE_LIMITED
    assert "out of Vibe allowance" in str(error)
    assert error.data == {
        "provider": "mistral",
        "model": "devstral",
        "reason": "usage_limit",
    }


def test_unparseable_reset_date_is_left_out() -> None:
    error = from_public_error(
        PublicError(code=TurnErrorCode.USAGE_LIMIT, message="Payment required"),
        reset_at="next month",
    )

    assert error.code == RATE_LIMITED
    assert error.data == {"reason": "usage_limit"}


def test_rate_limit_with_details_keeps_provider_and_model() -> None:
    error = from_public_error(
        PublicError(
            code=TurnErrorCode.RATE_LIMIT,
            message="Too many requests",
            details={"provider": "mistral", "model": "devstral"},
        )
    )

    assert error.code == RATE_LIMITED
    assert str(error) == "Rate limit exceeded for mistral (model: devstral)."
    assert error.data == {"provider": "mistral", "model": "devstral"}


def test_rate_limit_without_details_maps_to_rate_limited() -> None:
    error = from_public_error(
        PublicError(code=TurnErrorCode.RATE_LIMIT, message="Too many requests")
    )

    assert error.code == RATE_LIMITED
    assert str(error) == "Rate limit exceeded."


def test_context_too_long_points_to_commands_acp_has() -> None:
    error = from_public_error(
        PublicError(
            code=TurnErrorCode.CONTEXT_TOO_LONG,
            message="Context too long",
            details={"provider": "mistral", "model": "devstral"},
        )
    )

    assert error.code == CONTEXT_TOO_LONG
    assert "/rewind" not in str(error)
    assert "/compact" in str(error)
    assert "new session" in str(error)


@pytest.mark.parametrize(
    ("reason", "message"),
    [
        (
            "after_compaction",
            "The provider refused the request as too long even after compaction. "
            "Check the model's context window.",
        ),
        (
            "minimal_summary_request",
            "The provider refused the compaction request as too long even at its "
            "smallest size. Check the model's context window.",
        ),
    ],
    ids=["after_compaction", "minimal_summary_request"],
)
def test_context_too_long_compacting_could_not_fix_keeps_its_code_and_message(
    reason: str, message: str
) -> None:
    # The harness names no provider or model when compacting could not help.
    error = from_public_error(
        PublicError(
            code=TurnErrorCode.CONTEXT_TOO_LONG,
            message=message,
            details={
                "reason": reason,
                "provider_message": "Prompt contains 140000 tokens, too large",
                "provider_details": {},
            },
        )
    )

    assert isinstance(error, ContextTooLongError)
    assert error.code == CONTEXT_TOO_LONG
    assert str(error) == message
    assert error.data == {"reason": reason}


def test_context_too_long_without_details_maps_to_context_too_long() -> None:
    error = from_public_error(
        PublicError(code=TurnErrorCode.CONTEXT_TOO_LONG, message="Context too long")
    )

    assert error.code == CONTEXT_TOO_LONG
    assert "/compact" in str(error)


def test_invalid_api_key_maps_to_unauthenticated() -> None:
    message = "Your Mistral sign-in has expired. Sign in again and retry."
    error = from_public_error(
        PublicError(
            code=TurnErrorCode.INVALID_API_KEY,
            message=message,
            details={"provider": "mistral", "reason": "expired"},
        )
    )

    assert isinstance(error, UnauthenticatedError)
    assert error.code == UNAUTHENTICATED
    assert str(error) == message


def test_http_forbidden_invalid_api_key_keeps_configuration_error() -> None:
    cases: tuple[dict[str, Any], ...] = (
        {"provider": "mistral", "reason": "http_forbidden"},
        {"provider": "mistral", "httpStatus": 403},
        # Target runtime reports 403 as completion_unauthorized with status_code.
        {"status_code": 403},
        {"provider": "mistral", "status_code": 403},
    )
    for details in cases:
        error = from_public_error(
            PublicError(
                code=TurnErrorCode.INVALID_API_KEY,
                message="Access to this model is forbidden.",
                details=details,
            )
        )

        assert isinstance(error, ConfigurationError)
        assert error.code == CONFIGURATION_ERROR
        assert str(error) == "Access to this model is forbidden."


def test_http_unauthorized_with_403_status_maps_to_unauthenticated() -> None:
    # Expired AWS Bedrock credentials return HTTP 403 but the harness
    # explicitly classifies them with reason="http_unauthorized".
    for details in (
        {"provider": "bedrock", "reason": "http_unauthorized", "httpStatus": 403},
        {"provider": "bedrock", "reason": "http_unauthorized", "status_code": 403},
    ):
        error = from_public_error(
            PublicError(
                code=TurnErrorCode.INVALID_API_KEY,
                message="AWS Bedrock credentials expired.",
                details=details,
            )
        )

        assert isinstance(error, UnauthenticatedError)
        assert error.code == UNAUTHENTICATED
        assert str(error) == "AWS Bedrock credentials expired."


def test_credential_unavailable_maps_to_retryable_error() -> None:
    message = "Your Mistral sign-in couldn't be checked right now."
    error = from_public_error(
        PublicError(
            code=TurnErrorCode.CREDENTIAL_UNAVAILABLE,
            message=message,
            details={"provider": "mistral", "reason": "unavailable"},
        )
    )

    assert isinstance(error, CredentialUnavailableError)
    assert error.code == CREDENTIAL_UNAVAILABLE
    assert str(error) == message
    assert error.data == {"retryable": True}


def test_invalid_model_keeps_configuration_error() -> None:
    error = from_public_error(
        PublicError(code=TurnErrorCode.INVALID_MODEL, message="Unknown model")
    )

    assert isinstance(error, ConfigurationError)
    assert error.code == CONFIGURATION_ERROR
    assert str(error) == "Unknown model"


def test_unauthenticated_for_provider_wording() -> None:
    assert str(UnauthenticatedError.for_provider("mistral", oidc=True)) == (
        "Sign in to Mistral to continue."
    )
    assert str(UnauthenticatedError.for_provider("mistral", oidc=False)) == (
        "Missing API key for mistral provider."
    )
    assert str(UnauthenticatedError.for_provider("custom")) == (
        "Missing API key for custom provider."
    )


def test_app_server_unauthorized_maps_to_unauthenticated() -> None:
    message = "Your Mistral sign-in was rejected. Sign in again."
    error = from_app_server_error(
        ProtocolError(code=ProtocolErrorCode.UNAUTHORIZED, message=message)
    )

    assert isinstance(error, UnauthenticatedError)
    assert error.code == UNAUTHENTICATED
    assert str(error) == message
