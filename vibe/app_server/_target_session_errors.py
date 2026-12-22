"""Map the target runtime's refusals to the errors clients get on local Sessions.

Command, background process and fork refusals become the local runtime's
errors, whole-Session refusals become client errors, and unresumable stream cursors
become ``SessionEventGapError``.
Other errors stay internal errors; an unknown callback ID becomes
``callback_not_found``. Imported only for target Sessions: not every accepted
Harness release has these classes.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import Never

from mistralai.vibe.harness.app_server.session.local_record import (
    LocalSessionEventCursorError,
    LocalSessionProcedureError,
)
from mistralai.vibe.harness.app_server.session.transport import (
    SessionBackgroundProcessError,
    SessionBusyError,
    SessionCallbackRejectedError,
    SessionCallbackSettledError,
    SessionCompactionFailedError,
    SessionConfigRejectedError,
    SessionForkRejectedError,
    SessionIdempotencyConflictError,
    SessionInstructionsRejectedError,
    SessionRewindPendingError,
    SessionRewindRejectedError,
    SessionTerminatedError,
    SessionTurnActiveError,
    SessionTurnConflictError,
)
from mistralai.vibe.harness.runtime.agents.control_plane import (
    SESSION_IN_USE,
    SessionControlPlaneError,
)
from mistralai.vibe.harness.runtime.session.background_processes import (
    ProcessControlError,
)
from mistralai.vibe.harness.runtime.session.rewind import RewindRefusedError

from mistralai_vibe_local_harness.session_api.app_server.session import (
    transport as api_transport,
)
from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    SessionModel,
)
from mistralai_vibe_local_harness.vibe import (
    HarnessConfigurationRejectedError,
    HarnessContextCompactionError,
    HarnessForkActiveTurnError,
    HarnessForkEntryNotFoundError,
    HarnessForkEntryRequiredError,
    HarnessSessionError,
    HarnessStaleTurnError,
    HarnessTurnConflictError,
    HarnessTurnQueueIdempotencyConflictError,
)
from vibe.app_server._harness_errors import (
    _EXPLAINED_HARNESS_CODES,
    raise_session_backend_error,
)
from vibe.app_server._session_api_commands import SessionEventGapError
from vibe.app_server._session_backend_port import SessionBackendError
from vibe.app_server.approvals.session_api import (
    SessionApiApprovalTransport,
    SessionApiRequester,
)
from vibe.app_server.protocol import ProtocolErrorCode

_SESSION_REFUSAL_CODES: dict[str, ProtocolErrorCode] = {
    "session_not_found": ProtocolErrorCode.NOT_FOUND,
    "session_in_use": ProtocolErrorCode.CONFLICT,
    "session_unreadable": ProtocolErrorCode.CONFLICT,
    "session_config_mismatch": ProtocolErrorCode.CONFLICT,
    "session_lock_unsupported": ProtocolErrorCode.NOT_IMPLEMENTED,
    "session_reload_failed": ProtocolErrorCode.CONFLICT,
}


@asynccontextmanager
async def target_refusals(
    session_id: str, active_turn_id: Callable[[], Awaitable[str | None]]
) -> AsyncIterator[None]:
    """Raise a target Session's refusals as the matching Runtime errors.

    The target's Turn conflict (a steer or interrupt that names another Turn)
    carries no active Turn ID, so ``active_turn_id`` reads it back. Its settled
    callback error is raised only for a callback closed or timed out; an
    already answered one is accepted again.
    """
    try:
        yield
    except SessionTurnActiveError as exc:
        raise HarnessTurnConflictError(exc.active_turn_id) from exc
    except SessionBusyError as exc:
        raise HarnessSessionError("session_busy", str(exc)) from exc
    except SessionTurnConflictError as exc:
        raise HarnessStaleTurnError(await active_turn_id()) from exc
    except SessionIdempotencyConflictError as exc:
        raise HarnessTurnQueueIdempotencyConflictError(exc.idempotency_key) from exc
    except SessionCallbackRejectedError as exc:
        raise HarnessSessionError("callback_rejected", str(exc)) from exc
    except SessionCallbackSettledError as exc:
        raise HarnessSessionError("callback_closed", str(exc)) from exc
    except (SessionConfigRejectedError, SessionInstructionsRejectedError) as exc:
        raise HarnessConfigurationRejectedError(str(exc)) from exc
    except SessionCompactionFailedError as exc:
        raise HarnessContextCompactionError(
            exc.error.code or "context_compaction_failed",
            str(exc),
            details=exc.error.details,
        ) from exc
    except SessionRewindRejectedError as exc:
        raise_rewind_rejected(exc)
    except SessionRewindPendingError as exc:
        raise SessionBackendError(
            ProtocolErrorCode.CONFLICT, str(exc), {"harnessCode": "rewind_pending"}
        ) from exc
    except SessionBackgroundProcessError as exc:
        raise _background_process_refusal(exc) from exc
    except SessionControlPlaneError as exc:
        raise _session_refusal(exc, session_id) from exc
    except LocalSessionProcedureError as exc:
        if _is_unknown_callback_error(exc):
            raise HarnessSessionError("callback_not_found", str(exc)) from exc
        raise


def _is_unknown_callback_error(exc: LocalSessionProcedureError) -> bool:
    return str(exc).startswith((
        "Unknown local Session callback ",
        "Local Session callback ids are UUIDs,",
    ))


def _background_process_refusal(
    exc: SessionBackgroundProcessError | ProcessControlError,
) -> HarnessSessionError:
    code = "unknown_process" if exc.code == "process_not_found" else exc.code
    return HarnessSessionError(code, str(exc), details={"process_id": exc.process_id})


@contextmanager
def process_control_refusals() -> Iterator[None]:
    try:
        yield
    except ProcessControlError as exc:
        raise_session_backend_error(_background_process_refusal(exc))


def raise_rewind_rejected(
    exc: SessionRewindRejectedError | RewindRefusedError,
) -> Never:
    code = (
        ProtocolErrorCode.NOT_FOUND
        if exc.code == "unknown_entry"
        else ProtocolErrorCode.CONFLICT
    )
    raise SessionBackendError(
        code, str(exc), {"harnessCode": "rewind_rejected", "reason": exc.code}
    ) from exc


@contextmanager
def process_refusals(process_id: str) -> Iterator[None]:
    """Raise a target Session's background process refusals as the local
    runtime's, which name an unknown process ``unknown_process``.

    A Session closed during the call, such as one deleted while a client reads
    a process's output, gives ``process_unavailable``, as a local Session whose
    processes are no longer attached does.
    """
    try:
        yield
    except SessionBackgroundProcessError as exc:
        raise _background_process_refusal(exc) from exc
    except SessionTerminatedError as exc:
        raise HarnessSessionError(
            "process_unavailable",
            "Background process is not attached to this runtime",
            details={"process_id": process_id},
        ) from exc


@contextmanager
def session_refusals(session_id: str) -> Iterator[None]:
    """The target runtime's refusals of a whole Session, as client errors."""
    try:
        yield
    except SessionControlPlaneError as exc:
        raise _session_refusal(exc, session_id) from exc


_FORK_LIMITS: dict[str, str] = {
    "before_compaction": (
        "Cannot fork at this message: it comes before the conversation was last "
        "compacted. Fork at a later message."
    ),
    "not_in_model_context": (
        "Cannot fork at this point: this session was saved without what a fork "
        "needs to cut there. Fork after its latest response instead."
    ),
}
"""The refusals of the target's fork that a local fork does not have."""


@contextmanager
def fork_refusals(source_id: str, entry_id: str | None) -> Iterator[None]:
    """The target's refusals of a fork of ``source_id``, as a local fork's.

    ``entry_id`` is the user message the fork copies through, if any. A fork
    without one while a running Turn holds the ended ones is refused as the
    local runtime refuses it; the limits a local fork does not have keep the
    target's code.
    """
    try:
        with session_refusals(source_id):
            yield
    except SessionTurnActiveError as exc:
        if entry_id is None:
            raise HarnessForkEntryRequiredError() from exc
        raise HarnessForkActiveTurnError(entry_id) from exc
    except SessionForkRejectedError as exc:
        if exc.code == "turn_not_ended" and entry_id is not None:
            raise HarnessForkActiveTurnError(entry_id) from exc
        if exc.code == "unknown_turn" and entry_id is not None:
            raise HarnessForkEntryNotFoundError(entry_id) from exc
        raise SessionBackendError(
            ProtocolErrorCode.CONFLICT,
            _FORK_LIMITS.get(exc.code, str(exc)),
            {"harnessCode": exc.code},
            expected=True,
        ) from exc
    except SessionConfigRejectedError as exc:
        raise HarnessConfigurationRejectedError(str(exc)) from exc


def _session_refusal(
    exc: SessionControlPlaneError, session_id: str
) -> SessionBackendError:
    code = _SESSION_REFUSAL_CODES.get(exc.code, ProtocolErrorCode.INTERNAL_ERROR)
    if exc.code == SESSION_IN_USE:
        # As the local runtime names and words a held Session.
        return SessionBackendError(
            code,
            f"Session is already open: {session_id}",
            {"harnessCode": "session_busy"},
        )
    return SessionBackendError(
        code,
        str(exc),
        {"harnessCode": exc.code},
        # Saved by a newer Vibe: clients ask the user to update, as for a
        # local Session, so it is no Vibe bug.
        expected=exc.code in _EXPLAINED_HARNESS_CODES,
    )


def approval_transport(requester: SessionApiRequester) -> SessionApiApprovalTransport:
    """The approval gate's transport over a target Session's ``requester``."""
    return SessionApiApprovalTransport(_ApprovalRefusals(requester))


class _ApprovalRefusals:
    """Raise the target's answer and interrupt refusals as the gate's errors."""

    def __init__(self, requester: SessionApiRequester) -> None:
        self._requester = requester

    async def request[ResultT: SessionModel](
        self, method: str, params: SessionModel, result_type: type[ResultT]
    ) -> ResultT:
        try:
            return await self._requester.request(method, params, result_type)
        except SessionCallbackRejectedError as exc:
            raise api_transport.SessionCallbackRejectedError(str(exc)) from exc
        except SessionCallbackSettledError as exc:
            raise api_transport.SessionCallbackSettledError(str(exc)) from exc
        except SessionTurnConflictError as exc:
            raise api_transport.SessionTurnConflictError(str(exc)) from exc


@asynccontextmanager
async def target_stream_gaps() -> AsyncIterator[None]:
    """Raise a target Session's "cannot resume after this cursor" as
    ``SessionEventGapError``.

    The target refuses an event cursor it did not give, or one older than the
    events it keeps (a reopen keeps the events the Session saved), with
    ``LocalSessionEventCursorError`` or a subclass.
    Either way the reader reads the Session again and follows the new bookmark.
    """
    try:
        yield
    except LocalSessionEventCursorError as exc:
        raise SessionEventGapError(str(exc)) from exc


__all__ = [
    "approval_transport",
    "fork_refusals",
    "process_control_refusals",
    "process_refusals",
    "raise_rewind_rejected",
    "session_refusals",
    "target_refusals",
    "target_stream_gaps",
]
