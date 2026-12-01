from __future__ import annotations

from vibe.acp.exceptions import (
    COMPACTION_FAILED,
    CONTEXT_TOO_LONG,
    IMAGES_NOT_SUPPORTED,
    RATE_LIMITED,
    CompactionError,
    ImagesNotSupportedError,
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
