"""The Session follower's feed on the Session API path.

``SessionApiFeed`` is a pure observer over ``SessionApiPath``'s single root
``ApiSessionState`` and event stream. No Session API event removes history
entries, so after an in-place rewind the adapter tells the feed, which awaits
the path's rewind reset before reporting the history reset.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
import logging
from pathlib import Path
from typing import Final

from mistralai_vibe_local_harness.session_api.app_server.session.models import TurnState
from vibe.app_server._session_api_session import ApiSessionState, AppliedBatch
from vibe.app_server._session_follower import (
    EndedTurn,
    EntryLedger,
    SessionFollower,
    ended_turn,
)
from vibe.app_server.models import (
    PublicEntryGenerationStatus,
    PublicHistoryEntry,
    PublicTurn,
)

logger = logging.getLogger(__name__)

_RETRY_SECONDS: Final = 1.0
_RETRY_MAX_SECONDS: Final = 30.0


class SessionApiFeed:
    """Pure observer over ``SessionApiPath``'s single root state and stream."""

    def __init__(
        self,
        session_id: str,
        *,
        display_roots: Callable[[], Sequence[Path]],
        public_turn: Callable[[object], PublicTurn],
        start_path_stream: Callable[
            [Callable[[ApiSessionState], None]], Awaitable[ApiSessionState | None]
        ],
        reset_path_state: Callable[[], Awaitable[bool]],
        rewrite_resolved_callback: Callable[[object], object] | None = None,
    ) -> None:
        self._session_id = session_id
        self._display_roots = display_roots
        self._public_turn = public_turn
        self._start_path_stream = start_path_stream
        self._reset_path_state = reset_path_state
        self._rewrite_resolved_callback = rewrite_resolved_callback
        self._follower: SessionFollower | None = None
        self._state: ApiSessionState | None = None
        self._ledger = EntryLedger()
        # Held across start and rewind so they never interleave.
        self._following = asyncio.Lock()
        self._rereading: asyncio.Task[None] | None = None
        self._closed = False

    @property
    def state(self) -> ApiSessionState | None:
        return self._state

    async def start(self, follower: SessionFollower) -> None:
        async with self._following:
            if self._closed:
                return
            await self._start_path_stream(
                lambda state: self._attach_follower_from_path(follower, state)
            )

    def _attach_follower_from_path(
        self, follower: SessionFollower, state: ApiSessionState
    ) -> None:
        if self._closed or self._follower is follower:
            return
        self._state = state
        self._ledger = EntryLedger()
        self._ledger.reset((entry.id, _completed(entry)) for entry in state.history)
        self._report_initial(follower, state)
        self._follower = follower
        follower.report_state(state.followed_state())

    def _report_initial(
        self, follower: SessionFollower, state: ApiSessionState
    ) -> None:
        turn = state.latest_turn_state
        if turn is not None and follower.reports_baseline_turn(turn.id):
            follower.report_entries(
                entry for entry in state.history if entry.turn_id == turn.id
            )
        if turn is not None and turn.status == "terminated":
            follower.baseline_turn_ended(self._ended(state, turn))

    def on_path_batch(self, state: ApiSessionState, applied: AppliedBatch) -> None:
        if self._closed or self._follower is None:
            return
        self._state = state
        self._report_applied(self._follower, state, applied)

    def on_path_state_reset(
        self,
        state: ApiSessionState,
        *,
        keep_reported: bool = False,
        report_unseen: bool = False,
        unseen_after_id: str | None = None,
    ) -> None:
        if self._closed:
            return
        reported = self._ledger
        self._state = state
        self._ledger = EntryLedger()
        self._ledger.reset((entry.id, _completed(entry)) for entry in state.history)
        if report_unseen:
            self._report_unseen(reported, after_id=unseen_after_id)
        if keep_reported:
            self._ledger.absorb(reported)
        follower = self._follower
        if follower is not None and not report_unseen:
            follower.report_state(state.followed_state())

    def on_path_recovered(self, state: ApiSessionState) -> None:
        if self._closed:
            return
        reported = self._ledger
        self._state = state
        self._ledger = EntryLedger()
        self._ledger.reset((entry.id, _completed(entry)) for entry in state.history)
        self._report_unseen(reported)
        self._ledger.absorb(reported)
        follower = self._follower
        if follower is not None:
            follower.report_history_reset()

    async def history_rewound(self) -> None:
        async with self._following:
            await self._stop_rereading()
            if self._closed or self._follower is None:
                return
            ok = await self._reset_path_state()
            if self._closed:
                return
            if not ok:
                self._rereading = asyncio.create_task(
                    self._reread_later(),
                    name=f"vibe-session-follower-reread-{self._session_id}",
                )
                return
            follower = self._follower
        if follower is not None and not self._closed:
            follower.report_history_reset()

    def _report_unseen(
        self, reported: EntryLedger, *, after_id: str | None = None
    ) -> None:
        """Report what the new read holds that was not reported before."""
        follower = self._follower
        state = self._state
        if follower is None or state is None:
            return
        entries = state.history
        if after_id is not None:
            for index, entry in enumerate(entries):
                if entry.id == after_id:
                    entries = entries[index:]
                    break
            else:
                entries = []
        follower.report_entries(
            entry
            for entry in entries
            if reported.changed(entry.id, completed=_completed(entry))
        )
        turn = state.latest_turn_state
        if turn is not None and turn.status == "terminated":
            follower.report_turn_end(self._ended(state, turn))
        follower.report_state(state.followed_state())

    async def _reread_later(self) -> None:
        """Retry the path rewind reset until it answers, then report history reset."""
        wait = _RETRY_SECONDS
        while not self._closed:
            await asyncio.sleep(wait)
            wait = min(max(wait * 2, _RETRY_SECONDS), _RETRY_MAX_SECONDS)
            async with self._following:
                if self._closed:
                    return
                ok = await self._reset_path_state()
                if not ok:
                    continue
            follower = self._follower
            if follower is not None and not self._closed:
                follower.report_history_reset()
            return

    async def _stop_rereading(self) -> None:
        task, self._rereading = self._rereading, None
        if task is None or task is asyncio.current_task():
            return
        task.cancel()
        current = asyncio.current_task()
        try:
            await task
        except asyncio.CancelledError:
            if current is not None and current.cancelling():
                raise
        except Exception:
            pass

    async def close(self) -> None:
        self._closed = True
        self._follower = None
        self._state = None
        await self._stop_rereading()

    def _report_applied(
        self, follower: SessionFollower, state: ApiSessionState, applied: AppliedBatch
    ) -> None:
        follower.report_entries(
            change.entry
            for change in applied.history_changes
            if self._ledger.changed(change.entry.id, completed=_completed(change.entry))
        )
        roots = self._display_roots()
        for callback in applied.opened_callbacks:
            follower.report_callback_opened(callback, roots)
        for callback in applied.resolved_callbacks:
            raw_callback: object = callback
            if self._rewrite_resolved_callback is not None:
                raw_callback = self._rewrite_resolved_callback(raw_callback)
            follower.report_callback_resolved(raw_callback, roots)
        for turn in applied.terminated_turns:
            follower.report_turn_end(self._ended(state, turn))
        follower.report_state(state.followed_state())

    def _ended(self, state: ApiSessionState, turn: TurnState) -> EndedTurn:
        try:
            raw: object = state.runtime_turn(turn)
        except Exception:
            logger.warning(
                "The Session follower could not read an ended Turn", exc_info=True
            )
            return EndedTurn(turn_id=turn.id, turn=None)
        return ended_turn(turn.id, raw, self._public_turn)


def _completed(entry: PublicHistoryEntry) -> bool:
    return entry.generation_status is PublicEntryGenerationStatus.COMPLETED


__all__ = ["SessionApiFeed"]
