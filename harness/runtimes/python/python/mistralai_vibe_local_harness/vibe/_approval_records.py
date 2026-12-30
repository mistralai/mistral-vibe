# ruff: noqa: I002 -- new modules here do without postponed annotations.
"""The approval records of settled tool calls whose result Core has not committed yet.

The Runtime settles a tool call when its result is stored; Core commits that result
later, sometimes much later (after a post-tool hook, a saved large output, or the rest
of a program), and the projection shows the call's approval when it does. Each record
also lives in its settled Action, which the store keeps while it is held here, so a
restored Runtime finds the ones it still needs there.
"""

from collections.abc import Iterable, Sequence
from copy import deepcopy

from mistralai_vibe_local_harness.protocol import (
    RustObservation,
    RustToolResultCommittedObservation,
    RustTurnCompletedObservation,
    RustTurnFailedObservation,
    RustTurnInterruptedObservation,
)
from mistralai_vibe_local_harness.session_protocol import JsonObject
from mistralai_vibe_local_harness.vibe._storage import ApprovalRecordV1, RuntimeActionV1

_TURN_ENDS = (
    RustTurnCompletedObservation,
    RustTurnFailedObservation,
    RustTurnInterruptedObservation,
)


def approval_metadata(record: ApprovalRecordV1 | None) -> JsonObject:
    """A detached view for Python post-tool handlers and effect output, never Core."""
    shown: JsonObject = {}
    if record is None:
        return shown
    if record.note is not None:
        shown["approval_note"] = record.note
    if record.decision is not None:
        shown["approval"] = {
            "decision": record.decision.decision,
            "approvalType": record.decision.approval_type,
            "approvalSource": record.decision.approval_source,
        }
    if record.classification is not None:
        shown["smart_approve"] = deepcopy(record.classification)
    return shown


class PostToolApprovalView:
    """One handler's view. The original and the gate record have separate owners.

    Only returning the unchanged view proves a passthrough. A copied gate
    value could also be a replacement, so it cannot recover a hidden field.
    """

    def __init__(self, original: JsonObject | None, record: ApprovalRecordV1) -> None:
        self._original = original
        self._gate = approval_metadata(record)
        self._shown = deepcopy(self._gate)
        self.visible: JsonObject = {**(original or {}), **self._shown}

    def tool_metadata(self, returned: JsonObject | None) -> JsonObject | None:
        if returned is None:
            return None
        if (
            returned is self.visible
            and all(returned.get(key) is value for key, value in self._shown.items())
            and returned == {**(self._original or {}), **self._gate}
        ):
            return self._original
        if not returned:
            return returned
        # A nested edit of the gate object still contains Runtime fields. A
        # replacement value written by the handler belongs to the tool result.
        cleaned = {
            key: value
            for key, value in returned.items()
            if key not in self._gate
            or (value is not self._shown[key] and value != self._gate[key])
        }
        return None if not cleaned and self._original is None else cleaned


class UnprojectedApprovals:
    """Records by Turn and Action: a provider can reuse a call ID in a later Turn."""

    def __init__(self) -> None:
        self._records: dict[tuple[str, str], ApprovalRecordV1] = {}

    def remember(self, turn_id: str, action_id: str, record: ApprovalRecordV1) -> None:
        self._records[turn_id, action_id] = record

    def recover(
        self,
        actions: Iterable[RuntimeActionV1],
        *,
        active_turn_id: str | None,
        pending_observations: Iterable[RustObservation],
    ) -> None:
        """Take from the restored ledger the records still to be shown: the active
        Turn's, and those whose commit the projection has yet to replay.
        """
        commits: set[tuple[str, str]] = set()
        endings: set[str] = set()
        for observation in pending_observations:
            if isinstance(observation, RustToolResultCommittedObservation):
                commits.add((observation.turn_id, observation.action_id))
            elif isinstance(observation, _TURN_ENDS):
                endings.add(observation.turn_id)
        for action in actions:
            turn_id = _turn_id(action)
            if action.approval is None or turn_id is None:
                continue
            key = (turn_id, action.action_id)
            if turn_id == active_turn_id or turn_id in endings or key in commits:
                self._records[key] = action.approval

    def of(self, turn_id: str, action_id: str) -> ApprovalRecordV1 | None:
        return self._records.get((turn_id, action_id))

    def for_turn(self, turn_id: str) -> dict[str, ApprovalRecordV1]:
        return {
            action: record
            for (turn, action), record in self._records.items()
            if turn == turn_id
        }

    def settle(self, observations: Sequence[RustObservation]) -> None:
        """Forget what the projection showed: each committed result's record, and
        every record of a Turn that ended, whose uncommitted results Core dropped.
        """
        for observation in observations:
            if isinstance(observation, RustToolResultCommittedObservation):
                self._records.pop((observation.turn_id, observation.action_id), None)
            elif isinstance(observation, _TURN_ENDS):
                for key in [
                    key for key in self._records if key[0] == observation.turn_id
                ]:
                    del self._records[key]

    @property
    def action_ids(self) -> frozenset[str]:
        return frozenset(action_id for _turn_id, action_id in self._records)


def _turn_id(action: RuntimeActionV1) -> str | None:
    request = action.request
    turn_id = request.get("turn_id") if isinstance(request, dict) else None
    return turn_id if isinstance(turn_id, str) else None


__all__ = ["PostToolApprovalView", "UnprojectedApprovals", "approval_metadata"]
