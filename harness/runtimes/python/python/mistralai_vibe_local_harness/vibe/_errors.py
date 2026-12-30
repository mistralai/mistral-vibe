"""Errors shared by the Vibe Harness Host and its Sessions."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any, Final, Literal


class HarnessSessionError(RuntimeError):
    """Dependency-neutral failure exposed by the Harness Runtime boundary."""

    def __init__(
        self, code: str, message: str, *, details: dict[str, Any] | None = None
    ) -> None:
        self.code = code
        self.details = details
        super().__init__(message)


class HarnessSessionBusyError(HarnessSessionError):
    def __init__(self, session_id: str, *, process_id: int | None = None) -> None:
        details: dict[str, Any] = {"session_id": session_id}
        if process_id is not None:
            details["process_id"] = process_id
        super().__init__(
            "session_busy", f"Session is already open: {session_id}", details=details
        )


class HarnessSessionExistsError(HarnessSessionError):
    """A new Session was asked for under the ID of a stored one."""

    def __init__(self, session_id: str) -> None:
        super().__init__(
            "session_exists",
            f"Session already exists: {session_id}",
            details={"session_id": session_id},
        )


class HarnessChildSessionRequiresParentError(HarnessSessionError):
    def __init__(self, session_id: str, operation: str) -> None:
        super().__init__(
            "child_session_requires_parent",
            f"A subagent Session cannot be {operation} independently: {session_id}",
            details={
                "reason": "child_session_requires_parent",
                "session_id": session_id,
            },
        )


class HarnessInvalidSessionStoreError(HarnessSessionError):
    def __init__(self, session_id: str, message: str) -> None:
        super().__init__(
            "invalid_session_store", message, details={"session_id": session_id}
        )


class HarnessStoreRequiresNewerReaderError(HarnessInvalidSessionStoreError):
    """Raised when a store was written by a newer store-format minor.

    A newer writer records a higher store-format minor and may add records or
    fields this reader cannot interpret. The store is intact; it just needs a
    newer reader. This subclasses the invalid-store error so callers that already
    handle an unreadable store keep working, while its distinct code and message
    let a host tell the difference between a store that needs an upgrade and one
    that is broken.
    """

    def __init__(self, session_id: str, store_format_minor: int) -> None:
        HarnessSessionError.__init__(
            self,
            "store_requires_newer_reader",
            f"This session was written by a newer store format (1.{store_format_minor}) "
            "and needs a newer reader to open.",
            details={
                "session_id": session_id,
                "store_format_minor": store_format_minor,
            },
        )


type ReadOnlyReason = Literal["store_requires_newer_writer"]
STORE_REQUIRES_NEWER_WRITER: Final = "store_requires_newer_writer"


class HarnessStoreRequiresNewerWriterError(HarnessSessionError):
    """Raised on any write to a session a newer build keeps as a log.

    This build reads such a session, lists it and forks it, but only the build
    that writes logs may add to one: the session is read-only here.
    """

    def __init__(self, session_id: str) -> None:
        super().__init__(
            STORE_REQUIRES_NEWER_WRITER,
            "This session was saved by a newer version and is read-only here.",
            details={"reason": STORE_REQUIRES_NEWER_WRITER, "session_id": session_id},
        )


class HarnessUnfinishedMigrationError(HarnessSessionError):
    def __init__(self, session_id: str, source_backend: str) -> None:
        super().__init__(
            "unfinished_work_migration",
            f"The {source_backend} session has unfinished recoverable work: {session_id}",
            details={"session_id": session_id, "source_backend": source_backend},
        )


class HarnessInvalidMigrationSourceError(HarnessSessionError):
    def __init__(self, session_id: str, source_backend: str, message: str) -> None:
        super().__init__(
            "invalid_migration_source",
            message,
            details={"session_id": session_id, "source_backend": source_backend},
        )


class HarnessCommandConflictError(HarnessSessionError):
    def __init__(
        self, client_command_id: str, reason: str = "reused with different input"
    ) -> None:
        super().__init__(
            "client_command_conflict",
            f"Client command ID was {reason}: {client_command_id}",
            details={"client_command_id": client_command_id},
        )


class HarnessTurnConflictError(HarnessSessionError):
    def __init__(self, active_turn_id: str) -> None:
        super().__init__(
            "turn_conflict",
            f"A turn is already running: {active_turn_id}",
            details={"active_turn_id": active_turn_id},
        )


class HarnessPluginRewriteBusyError(HarnessSessionError):
    """A plugin re-pin refused because the Session still has work to settle.

    A running Core, or unsettled work with no turn running: a background
    process, a running child or a command not answered yet holds the store off
    quiescence too. The same re-pin is accepted once that work settles, so a
    caller retries it later. ``unsettled`` describes each piece of that work.
    """

    def __init__(self, unsettled: Sequence[str]) -> None:
        super().__init__(
            "plugin_rewrite_busy",
            "Cannot re-pin the plugins while the session has work: "
            + "; ".join(unsettled),
            details={"unsettled": list(unsettled)},
        )


class HarnessConfigurationRejectedError(HarnessSessionError):
    """Core refused a configuration; the Session keeps the one it was running.

    The refusal is deterministic: Core refuses the same configuration again
    until the context changes, so a caller drops it rather than retrying it.
    """

    def __init__(self, message: str) -> None:
        super().__init__("configuration_rejected", message)


class HarnessForkEntryRequiredError(HarnessSessionError):
    def __init__(self) -> None:
        super().__init__(
            "fork_entry_required",
            "Cannot find where the active Turn starts: fork at an entry_id or "
            "once the Turn finishes",
        )


class HarnessForkActiveTurnError(HarnessSessionError):
    def __init__(self, entry_id: str) -> None:
        super().__init__(
            "fork_active_turn",
            f"Cannot fork from active Turn entry: {entry_id}",
            details={"entry_id": entry_id},
        )


class HarnessForkEntryNotFoundError(HarnessSessionError):
    def __init__(self, entry_id: str) -> None:
        super().__init__(
            "fork_entry_not_found",
            f"Cannot find user entry: {entry_id}",
            details={"entry_id": entry_id},
        )


class HarnessBackgroundProcessesRunningError(HarnessSessionError):
    """A rewind, fork or summary refused only because background processes still run.

    Stopping them lets the same operation proceed, so the details name each one.
    """

    def __init__(self, message: str, processes: Sequence[tuple[str, str]]) -> None:
        super().__init__(
            "background_processes_running",
            message,
            details={
                "reason": "background_processes_running",
                "processes": [
                    {"process_id": process_id, "command": command}
                    for process_id, command in processes
                ],
            },
        )


class HarnessTurnQueueFullError(HarnessSessionError):
    def __init__(self, max_items: int) -> None:
        super().__init__(
            "turn_queue_full",
            f"Turn queue is full ({max_items} items)",
            details={"max_items": max_items},
        )


class HarnessTurnQueueIdempotencyConflictError(HarnessSessionError):
    def __init__(self, idempotency_key: str) -> None:
        super().__init__(
            "turn_queue_idempotency_conflict",
            f"Idempotency key was already used with different input: {idempotency_key}",
            details={"idempotency_key": idempotency_key},
        )


class HarnessTurnQueueItemNotFoundError(HarnessSessionError):
    def __init__(self, queue_item_id: str) -> None:
        super().__init__(
            "turn_queue_item_not_found",
            f"Queued turn not found: {queue_item_id}",
            details={"queue_item_id": queue_item_id},
        )


class HarnessTurnQueueEditConflictError(HarnessSessionError):
    def __init__(self, queue_item_id: str) -> None:
        super().__init__(
            "turn_queue_edit_conflict",
            f"Queued turn cannot change while an edit is active: {queue_item_id}",
            details={"queue_item_id": queue_item_id},
        )


class HarnessTurnQueuePendingError(HarnessSessionError):
    def __init__(self) -> None:
        super().__init__(
            "turn_queue_pending", "Resume queued turns before starting a direct turn"
        )


class HarnessContextCompactionError(HarnessSessionError):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        details: Any = None,
        after_response: Callable[[], None] | None = None,
        on_response_abandoned: Callable[[], None] | None = None,
    ) -> None:
        self.after_response = after_response
        self.on_response_abandoned = on_response_abandoned
        super().__init__(
            "context_compaction_failed",
            message,
            details={"reason": code, "details": details},
        )


class HarnessHistoryEntryConflictError(HarnessSessionError):
    def __init__(self, entry_id: str) -> None:
        super().__init__(
            "history_entry_conflict",
            f"Public history entry already exists: {entry_id}",
            details={"entry_id": entry_id},
        )


class HarnessStaleTurnError(HarnessSessionError):
    def __init__(self, active_turn_id: str | None) -> None:
        super().__init__(
            "stale_turn",
            "No matching active turn",
            details={"active_turn_id": active_turn_id},
        )


class HarnessCallbackClosedError(HarnessSessionError):
    def __init__(self, callback_id: str) -> None:
        super().__init__(
            "callback_closed",
            f"Callback is closed: {callback_id}",
            details={"callback_id": callback_id},
        )


class HarnessCallbackNotFoundError(HarnessSessionError):
    def __init__(self, callback_id: str) -> None:
        super().__init__(
            "callback_not_found",
            f"Callback not found: {callback_id}",
            details={"callback_id": callback_id},
        )


class HarnessCallbackRejectedError(HarnessSessionError):
    def __init__(self, callback_id: str, message: str) -> None:
        super().__init__(
            "callback_rejected", message, details={"callback_id": callback_id}
        )


class HarnessCallbackConflictError(HarnessSessionError):
    def __init__(self, callback_id: str) -> None:
        super().__init__(
            "callback_conflict",
            f"Callback result conflicts with the accepted result: {callback_id}",
            details={"callback_id": callback_id},
        )


class HarnessReplayDivergenceError(HarnessSessionError):
    def __init__(self, session_id: str, sequence: int) -> None:
        super().__init__(
            "replay_divergence",
            f"Core replay diverged for session {session_id} at sequence {sequence}",
            details={"session_id": session_id, "sequence": sequence},
        )


class HarnessResourceLockError(HarnessSessionError):
    def __init__(self, session_id: str, resource: str) -> None:
        super().__init__(
            "resource_lock_mismatch",
            f"Stored {resource} lock does not match the current environment",
            details={"session_id": session_id, "resource": resource},
        )


class HarnessNotImplementedError(NotImplementedError):
    """Raised when a Harness operation is unavailable."""


class HarnessSessionNotFoundError(LookupError):
    """Raised when an operation names a session this Host does not hold."""

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        super().__init__(f"Session not found: {session_id}")


class HarnessSessionDeleteError(HarnessSessionError):
    def __init__(self, session_id: str, message: str) -> None:
        super().__init__(
            "session_delete_failed",
            message,
            details={"reason": "session_delete_failed", "session_id": session_id},
        )


class HarnessRewindConflictError(HarnessSessionError):
    """The conversation changed while it was being rewound, or an earlier
    rewind to the same user entry already landed.
    """

    def __init__(self, *, already_rewound_entry_id: str | None = None) -> None:
        if already_rewound_entry_id is None:
            super().__init__(
                "rewind_conflict",
                "The conversation changed while it was being rewound; try again.",
            )
            return
        super().__init__(
            "rewind_conflict",
            "The conversation was already rewound to this message.",
            details={"reason": "already_rewound", "entry_id": already_rewound_entry_id},
        )


class HarnessSessionClosedDuringCutError(HarnessSessionError):
    """The Session was deleted or shut down while a rewind or summary cut it.

    Shares ``session_busy`` with ``HarnessSessionBusyError``: the Session is
    not available to this caller, and a retry finds it gone or reopened.
    """

    def __init__(
        self, session_id: str, operation: Literal["rewind", "summarize"]
    ) -> None:
        cut = "rewind" if operation == "rewind" else "summary"
        super().__init__(
            "session_busy",
            f"Session was deleted or shut down during the {cut}: {session_id}",
            details={"reason": "closed_during_cut", "session_id": session_id},
        )


class HarnessSummaryConflictError(HarnessSessionError):
    """The conversation changed while a summary of it was being written."""

    def __init__(self) -> None:
        super().__init__(
            "summary_conflict",
            "The conversation changed while it was being summarized; try again.",
        )


__all__ = [
    "HarnessCallbackClosedError",
    "HarnessCallbackConflictError",
    "HarnessCallbackNotFoundError",
    "HarnessCallbackRejectedError",
    "HarnessChildSessionRequiresParentError",
    "HarnessCommandConflictError",
    "HarnessContextCompactionError",
    "HarnessForkActiveTurnError",
    "HarnessForkEntryNotFoundError",
    "HarnessForkEntryRequiredError",
    "HarnessHistoryEntryConflictError",
    "HarnessInvalidMigrationSourceError",
    "HarnessInvalidSessionStoreError",
    "HarnessNotImplementedError",
    "HarnessPluginRewriteBusyError",
    "HarnessReplayDivergenceError",
    "HarnessResourceLockError",
    "HarnessRewindConflictError",
    "HarnessSessionBusyError",
    "HarnessSessionClosedDuringCutError",
    "HarnessSessionDeleteError",
    "HarnessSessionError",
    "HarnessSessionExistsError",
    "HarnessSessionNotFoundError",
    "HarnessStaleTurnError",
    "HarnessSummaryConflictError",
    "HarnessTurnConflictError",
    "HarnessTurnQueueEditConflictError",
    "HarnessTurnQueueFullError",
    "HarnessTurnQueueIdempotencyConflictError",
    "HarnessTurnQueueItemNotFoundError",
    "HarnessTurnQueuePendingError",
    "HarnessUnfinishedMigrationError",
]
