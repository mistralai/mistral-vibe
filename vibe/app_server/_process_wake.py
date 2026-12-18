from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine, Mapping, Sequence
from dataclasses import dataclass
import logging
from typing import Literal

from pydantic import JsonValue

from vibe.app_server._context_turn import ContextTurnStartParams
from vibe.app_server._session_follower import (
    EndedTurn,
    FollowedProcess,
    FollowedSessionState,
    SessionFollowerConsumer,
)
from vibe.app_server._untyped_prompts import (
    NOT_TYPED_BY_USER,
    SUBSCRIPTION_EVENT_DISPLAY_BLOCK,
)
from vibe.app_server._wake_entry import WakeEntry
from vibe.app_server.models import (
    CompletedEffectState,
    FailedEffectState,
    PublicEffectEntry,
    PublicEntryGenerationStatus,
    PublicHistoryEntry,
    PublicMessageEntry,
    PublicReasoningEntry,
    PublicTurnQueue,
    TextContentBlock,
)
from vibe.app_server.protocol import TurnStartParams
from vibe.core.subscriptions.guards import MAX_WAKE_TURNS
from vibe.user_content import UserDisplayContent

__all__ = ["PROCESS_KEY_PREFIX", "ProcessEnd", "ProcessEndWake", "process_end_line"]

logger = logging.getLogger(__name__)

PROCESS_KEY_PREFIX = "process:"
_EVENT_KIND = "ended"
_KEY = "processes"
_MAX_COMMAND_CHARS = 120
_TURN_STATUSES = frozenset({"running", "blocked"})
_TYPED_SOURCES = frozenset({"turn_start", "turn_steer"})
_MAX_REPEATED_FAILURES = 2
_MAX_UNSEEN_LINES = 20

type ProcessEndStatus = Literal["completed", "failed"]


@dataclass(frozen=True, slots=True)
class ProcessEnd:
    process_id: str
    command: str
    status: ProcessEndStatus
    exit_code: int | None


class ProcessEndWake(SessionFollowerConsumer):
    def __init__(
        self,
        *,
        session_id: str,
        entry: WakeEntry,
        available: Callable[[], bool],
        notice: Callable[[str], None],
        subscribed: Callable[[], bool],
        spawn: Callable[[Coroutine[object, object, None]], None],
    ) -> None:
        self._session_id = session_id
        self._entry = entry
        self._available = available
        self._notice = notice
        self._subscribed = subscribed
        self._spawn = spawn
        self._lock = asyncio.Lock()
        self._status: str | None = None
        self._running: frozenset[str] | None = None
        self._ended: dict[str, ProcessEnd] = {}
        self._during_turn: dict[str, ProcessEnd] = {}
        self._failed_in_a_row: dict[str, int] = {}
        self._refused = False
        self._unseen: list[tuple[str, str]] = []
        self._unseen_dropped = 0

    def state_updated(self, state: FollowedSessionState) -> None:
        self._status = state.status
        running = frozenset(
            process.process_id
            for process in state.processes
            if process.status == "running"
        )
        previously_running, self._running = self._running, running
        if previously_running is None:
            return
        ended = [
            end
            for process in state.processes
            if process.process_id in previously_running
            and (end := _ended(process)) is not None
        ]
        if not ended or not self._available():
            return
        if state.status in _TURN_STATUSES:
            for end in ended:
                self._during_turn[end.process_id] = end
            return
        for end in ended:
            self._ended[end.process_id] = end
        self._notify()

    def entry_reported(self, entry: PublicHistoryEntry) -> None:
        if (
            isinstance(entry, PublicMessageEntry)
            and entry.role == "user"
            and entry.turn_id is not None
        ):
            self._ended.clear()
            self._during_turn.clear()
            if _typed_by_user(entry):
                self._failed_in_a_row.clear()
        elif _calls_the_model_again(entry):
            # The Runtime steers a process end into the running Turn: a model
            # call or tool result reported after the end was seen is followed
            # by a call that reads it. Only an end routed after the final reply
            # was applied is left for the next Turn, and that Turn is ours.
            self._during_turn.clear()

    def turn_ended(self, ended: EndedTurn) -> None:
        self._status = None
        missed, self._during_turn = self._during_turn, {}
        if missed and self._available():
            self._ended.update(missed)
            self._notify()
            return
        self._retry()

    def history_reset(self) -> None:
        self._ended.clear()
        self._during_turn.clear()
        self._failed_in_a_row.clear()

    def queue_published(self, queue: PublicTurnQueue) -> None:
        if not queue.items and not queue.paused:
            self._retry()

    def _retry(self) -> None:
        if self._refused and self._ended:
            self._notify()

    def _notify(self) -> None:
        self._spawn(self._notify_entry())

    async def _notify_entry(self) -> None:
        async with self._lock:
            try:
                await self._entry.notify(self, _KEY, "wake")
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning(
                    "Process wake failed, session_id=%s",
                    self._session_id,
                    exc_info=True,
                )

    async def pending(self, key: str) -> list[ProcessEnd]:
        if not self._may_deliver():
            return []
        if await self._entry.stopped_since_user():
            self._hold(
                list(self._ended.values()), "you stopped a turn since your last message"
            )
            return []
        self._hold_repeated_failures()
        if self._ended:
            await self._hold_past_the_ceiling()
        return list(self._ended.values())

    def _may_deliver(self) -> bool:
        if not self._available():
            self._ended.clear()
            return False
        return not self._turn_runs() and bool(self._ended)

    def _hold_repeated_failures(self) -> None:
        repeated = [
            end
            for end in self._ended.values()
            if _failed(end)
            and self._failed_in_a_row.get(_command(end), 0) >= _MAX_REPEATED_FAILURES
        ]
        if repeated:
            self._hold(
                repeated,
                f"it already reported this command failing {_MAX_REPEATED_FAILURES}"
                " times in a row",
            )

    async def _hold_past_the_ceiling(self) -> None:
        turns = await self._entry.wake_turns()
        if turns is None:
            self._hold(
                list(self._ended.values()),
                "Vibe could not find your last message to count its wake-ups",
            )
        elif turns >= MAX_WAKE_TURNS:
            self._hold(
                list(self._ended.values()),
                f"it already woke {MAX_WAKE_TURNS} times since your last message",
            )

    async def ready(self, key: str, batch: Sequence[ProcessEnd]) -> bool:
        if not self._available() or any(
            end.process_id not in self._ended for end in batch
        ):
            return False
        if self._turn_runs():
            return False
        self._refused = True
        return True

    def _turn_runs(self) -> bool:
        if self._status not in _TURN_STATUSES:
            return False
        self._during_turn.update(self._ended)
        self._ended.clear()
        return True

    def _hold(self, ends: Sequence[ProcessEnd], reason: str) -> None:
        for end in ends:
            self._ended.pop(end.process_id, None)
        lines = [process_end_line(end) for end in ends]
        if self._subscribed():
            self._notice(_held_notice({reason: lines}))
            return
        self._unseen.extend((line, reason) for line in lines)
        overflow = len(self._unseen) - _MAX_UNSEEN_LINES
        if overflow > 0:
            del self._unseen[:overflow]
            self._unseen_dropped += overflow

    def client_subscribed(self) -> None:
        unseen, self._unseen = self._unseen, []
        dropped, self._unseen_dropped = self._unseen_dropped, 0
        if not unseen:
            return
        by_reason: dict[str, list[str]] = {}
        for line, reason in unseen:
            by_reason.setdefault(reason, []).append(line)
        notice = _held_notice(by_reason)
        if dropped:
            notice = f"{dropped} earlier process ends are not shown.\n{notice}"
        self._notice(notice)

    def message(self, event: ProcessEnd) -> str:
        return process_end_line(event)

    def turn(self, key: str, batch: Sequence[ProcessEnd]) -> TurnStartParams:
        return ContextTurnStartParams(
            session_id=self._session_id,
            message=[
                TextContentBlock(text="\n".join(process_end_line(end) for end in batch))
            ],
            user_display_content=UserDisplayContent(
                version="1",
                host="vibe",
                content=[
                    {
                        "type": SUBSCRIPTION_EVENT_DISPLAY_BLOCK,
                        "externalKey": f"{PROCESS_KEY_PREFIX}{batch[0].process_id}",
                        "eventKind": _EVENT_KIND,
                        "processes": [_display_process(end) for end in batch],
                    }
                ],
            ),
        )

    def started(self, key: str, batch: Sequence[ProcessEnd]) -> None:
        self._refused = False

    async def delivered(self, key: str, batch: Sequence[ProcessEnd]) -> None:
        for end in batch:
            self._ended.pop(end.process_id, None)
        failed = {_command(end) for end in batch if _failed(end)}
        for command in {_command(end) for end in batch} - failed:
            self._failed_in_a_row.pop(command, None)
        for command in failed:
            self._failed_in_a_row[command] = self._failed_in_a_row.get(command, 0) + 1


def _command_preview(end: ProcessEnd) -> str:
    command = end.command.strip().splitlines()[0] if end.command.strip() else ""
    if len(command) > _MAX_COMMAND_CHARS:
        return f"{command[: _MAX_COMMAND_CHARS - 1]}…"
    return command


def process_end_line(end: ProcessEnd) -> str:
    command = _command_preview(end)
    result = "failed" if _failed(end) else "completed"
    if end.exit_code is not None:
        result = f"{result}, exit code {end.exit_code}"
    return f"{command} {result} (process {end.process_id})"


def _held_notice(by_reason: Mapping[str, Sequence[str]]) -> str:
    held = "\n".join(
        "\n".join([*lines, f"The agent was not woken to report this: {reason}."])
        for reason, lines in by_reason.items()
    )
    return f"{held} Send a message to continue."


def _display_process(end: ProcessEnd) -> dict[str, JsonValue]:
    return {
        "processId": end.process_id,
        "command": _command_preview(end),
        "status": "failed" if _failed(end) else "completed",
        "exitCode": end.exit_code,
    }


def _failed(end: ProcessEnd) -> bool:
    return end.status == "failed" or end.exit_code not in {None, 0}


def _command(end: ProcessEnd) -> str:
    return end.command.strip()


def _typed_by_user(entry: PublicMessageEntry) -> bool:
    if entry.source not in _TYPED_SOURCES:
        return False
    display = entry.user_display_content
    blocks = display.content if display is not None else []
    return not any(block.get("type") in NOT_TYPED_BY_USER for block in blocks)


def _calls_the_model_again(entry: PublicHistoryEntry) -> bool:
    match entry:
        case PublicEffectEntry(state=CompletedEffectState() | FailedEffectState()):
            return True
        case PublicMessageEntry(role="assistant") | PublicReasoningEntry():
            return entry.generation_status is PublicEntryGenerationStatus.IN_PROGRESS
        case _:
            return False


def _ended(process: FollowedProcess) -> ProcessEnd | None:
    match process.status:
        case "completed" | "failed" as status:
            return ProcessEnd(
                process_id=process.process_id,
                command=process.command,
                status=status,
                exit_code=process.exit_code,
            )
        case _:
            return None
