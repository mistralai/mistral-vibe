"""The prompt queue's refusals, with the error codes and data clients read.

Clients branch on these codes and on their ``data``, which the local runtime's
queue used to produce, so each one keeps that exact shape.
"""

from __future__ import annotations

from vibe.app_server._session_backend_port import SessionBackendError
from vibe.app_server.protocol import ProtocolErrorCode

COMPACTION_TURN_ID = "context-compaction"


def queue_full(max_items: int) -> SessionBackendError:
    return SessionBackendError(
        ProtocolErrorCode.CONFLICT,
        f"Turn queue is full ({max_items} items)",
        {"maxItems": max_items},
    )


def idempotency_conflict(idempotency_key: str) -> SessionBackendError:
    return SessionBackendError(
        ProtocolErrorCode.CONFLICT,
        f"Idempotency key was already used with different input: {idempotency_key}",
        {"idempotencyKey": idempotency_key},
    )


def item_not_found(queue_item_id: str) -> SessionBackendError:
    return SessionBackendError(
        ProtocolErrorCode.NOT_FOUND,
        f"Queued turn not found: {queue_item_id}",
        {"queueItemId": queue_item_id},
    )


def edit_conflict(queue_item_id: str) -> SessionBackendError:
    return SessionBackendError(
        ProtocolErrorCode.CONFLICT,
        f"Queued turn cannot change while an edit is active: {queue_item_id}",
    )


def prompts_pending() -> SessionBackendError:
    return SessionBackendError(
        ProtocolErrorCode.CONFLICT,
        "Resume queued turns before starting a direct turn",
        {"harnessCode": "turn_queue_pending"},
    )


def compaction_running() -> SessionBackendError:
    return SessionBackendError(
        ProtocolErrorCode.CONFLICT,
        f"A turn is already running: {COMPACTION_TURN_ID}",
        {
            "harnessCode": "turn_conflict",
            "details": {"active_turn_id": COMPACTION_TURN_ID},
        },
    )


def stale_turn(active_turn_id: str | None) -> SessionBackendError:
    if active_turn_id is None:
        return SessionBackendError(ProtocolErrorCode.CONFLICT, "No active turn")
    return SessionBackendError(
        ProtocolErrorCode.STALE_TURN,
        f"Expected turn is not active: {active_turn_id}",
        {"activeTurnId": active_turn_id},
    )


def steer_receipt_conflict(command_id: str) -> SessionBackendError:
    return SessionBackendError(
        ProtocolErrorCode.CONFLICT,
        f"Client command ID was reused with different input: {command_id}",
        {
            "harnessCode": "client_command_conflict",
            "details": {"client_command_id": command_id},
        },
    )


def already_steered(queue_item_id: str, turn_id: str) -> SessionBackendError:
    return SessionBackendError(
        ProtocolErrorCode.CONFLICT,
        f"Queued prompt {queue_item_id} was already steered into turn {turn_id}",
        {"queueItemId": queue_item_id, "turnId": turn_id},
    )


def not_steerable(reason: str) -> SessionBackendError:
    return SessionBackendError(ProtocolErrorCode.INVALID_PARAMS, reason)


def storage_failed(session_id: str, reason: str) -> SessionBackendError:
    return SessionBackendError(
        ProtocolErrorCode.INTERNAL_ERROR,
        f"Turn queue could not be saved: {reason}",
        {
            "harnessCode": "turn_queue_storage_failed",
            "details": {"session_id": session_id},
        },
        expected=True,
    )


def unreadable(session_id: str, reason: str) -> SessionBackendError:
    return SessionBackendError(
        ProtocolErrorCode.INTERNAL_ERROR,
        f"Turn queue document cannot be read: {reason}",
        {"harnessCode": "turn_queue_unreadable", "details": {"session_id": session_id}},
        expected=True,
    )


__all__ = [
    "COMPACTION_TURN_ID",
    "compaction_running",
    "edit_conflict",
    "idempotency_conflict",
    "item_not_found",
    "not_steerable",
    "prompts_pending",
    "queue_full",
    "stale_turn",
    "steer_receipt_conflict",
    "storage_failed",
    "unreadable",
]
