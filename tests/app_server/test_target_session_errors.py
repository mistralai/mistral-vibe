"""The target runtime's refusals, as a client of a target Session sees them."""

from __future__ import annotations

from mistralai.vibe.harness.app_server.session.local_record import (
    LocalSessionProcedureError,
)
from mistralai.vibe.harness.app_server.session.transport import (
    SessionBackgroundProcessError,
    SessionForkRejectedError,
    SessionTurnActiveError,
)
from mistralai.vibe.harness.runtime.agents.control_plane import SessionControlPlaneError
import pytest

from mistralai_vibe_local_harness.vibe import (
    HarnessForkActiveTurnError,
    HarnessForkEntryNotFoundError,
    HarnessForkEntryRequiredError,
    HarnessSessionError,
)
from vibe.app_server._session_backend_port import SessionBackendError
from vibe.app_server._target_session_errors import (
    fork_refusals,
    session_refusals,
    target_refusals,
)
from vibe.app_server.protocol import ProtocolErrorCode


def test_a_limit_of_the_target_fork_is_shown_with_its_code() -> None:
    """A cut the saved conversation cannot place: a local fork has no such limit."""
    # Do
    with pytest.raises(SessionBackendError) as refused:
        with fork_refusals("source", "entry"):
            raise SessionForkRejectedError("refused", code="not_in_model_context")

    # Assert
    assert refused.value.code is ProtocolErrorCode.CONFLICT
    assert refused.value.data == {"harnessCode": "not_in_model_context"}
    assert str(refused.value) == (
        "Cannot fork at this point: this session was saved without what a "
        "fork needs to cut there. Fork after its latest response instead."
    )
    assert refused.value.expected


def test_a_fork_without_a_message_while_the_turns_are_merged_is_refused_as_locally() -> (
    None
):
    """The CLI's ``/branch`` then says to try again when the response finishes."""
    # Do / Assert
    with pytest.raises(HarnessForkEntryRequiredError):
        with fork_refusals("source", None):
            raise SessionTurnActiveError("running", active_turn_id="turn")


@pytest.mark.parametrize(
    ("raised", "expected"),
    [
        pytest.param(
            SessionForkRejectedError("running", code="turn_not_ended"),
            HarnessForkActiveTurnError,
            id="the message's Turn runs",
        ),
        pytest.param(
            SessionTurnActiveError("running", active_turn_id="turn"),
            HarnessForkActiveTurnError,
            id="a compaction merged the message's Turn with the running one",
        ),
        pytest.param(
            SessionForkRejectedError("unknown", code="unknown_turn"),
            HarnessForkEntryNotFoundError,
            id="the message's Turn is gone",
        ),
    ],
)
def test_a_fork_at_a_message_is_refused_as_a_local_one(
    raised: Exception, expected: type[HarnessSessionError]
) -> None:
    # Do / Assert
    with pytest.raises(expected) as refused:
        with fork_refusals("source", "entry"):
            raise raised

    assert isinstance(refused.value, HarnessSessionError)
    assert refused.value.details == {"entry_id": "entry"}


def test_a_session_saved_by_a_newer_vibe_is_refused_as_a_local_one() -> None:
    """Clients ask the user to update Vibe, so it is not reported as a Vibe bug."""
    # Do
    with pytest.raises(SessionBackendError) as refused:
        with session_refusals("saved"):
            raise SessionControlPlaneError(
                "store_requires_newer_reader", "saved by a newer version"
            )

    # Assert
    assert refused.value.code is ProtocolErrorCode.INTERNAL_ERROR
    assert refused.value.data == {"harnessCode": "store_requires_newer_reader"}
    assert refused.value.expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message",
    [
        pytest.param(
            "Unknown local Session callback '00000000-0000-0000-0000-000000000000'",
            id="unknown-uuid",
        ),
        pytest.param(
            "Local Session callback ids are UUIDs, got 'not-a-uuid'", id="non-uuid"
        ),
    ],
)
async def test_unknown_callback_procedure_error_maps_to_callback_not_found(
    message: str,
) -> None:
    async def _no_turn() -> str | None:
        return None

    with pytest.raises(HarnessSessionError) as refused:
        async with target_refusals("session", _no_turn):
            raise LocalSessionProcedureError(message)

    assert refused.value.code == "callback_not_found"


@pytest.mark.asyncio
async def test_unrelated_procedure_error_stays_unmapped() -> None:
    async def _no_turn() -> str | None:
        return None

    with pytest.raises(LocalSessionProcedureError):
        async with target_refusals("session", _no_turn):
            raise LocalSessionProcedureError("The local Session execution is closed")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("code", "expected_code"),
    [
        ("process_not_found", "unknown_process"),
        ("process_unavailable", "process_unavailable"),
    ],
)
async def test_target_refusals_maps_background_process_errors(
    code: str, expected_code: str
) -> None:
    async def _no_turn() -> str | None:
        return None

    with pytest.raises(HarnessSessionError) as refused:
        async with target_refusals("session", _no_turn):
            raise SessionBackgroundProcessError(code, "failed", process_id="p1")

    assert refused.value.code == expected_code
    assert refused.value.details == {"process_id": "p1"}
