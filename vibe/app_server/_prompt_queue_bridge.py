"""The adapter's side of the app server's prompt queue.

``QueueBridge`` implements the prompt queue's ports on a Session adapter: it
starts queued prompts through the adapter's own Turn-start path, settles the
configuration before them, and publishes the queue on the client event stream.
Keeping it here leaves the adapter with thin forwards, and the queue module
with no knowledge of the adapter (ADR 0018).
"""

from __future__ import annotations

from collections.abc import Awaitable
from dataclasses import dataclass
from typing import Protocol

from vibe.app_server._plugin_mention import is_plugin_hint_context_entry
from vibe.app_server._prompt_queue import QueuedItem, StartedTurn, TurnStartRefused
from vibe.app_server._session_backend_port import SessionBackendError
from vibe.app_server._skill_invocation import is_invoked_skill_context_entry
from vibe.app_server._turn_input import vibe_content_blocks
from vibe.app_server.models import (
    PublicHistoryEntry,
    PublicTurnQueue,
    TurnInputEntry,
    TurnUserInputEntry,
)
from vibe.app_server.protocol import (
    ContextInjectParams,
    ProtocolErrorCode,
    TurnStartParams,
    TurnSteerParams,
)


class QueueAdapter(Protocol):
    """What the bridge needs of the Session adapter."""

    @property
    def session_id(self) -> str: ...

    def queue_active_turn_id(self) -> str | None: ...

    def queue_compacting(self) -> bool: ...

    def queue_running_shell(self) -> bool: ...

    async def start_queued_turn_params(self, params: TurnStartParams) -> str:
        """Start a prepared Turn the queue opens; returns its Turn ID."""
        ...

    async def steer_queued_params(self, params: TurnSteerParams) -> None: ...

    async def inject_queued_context(self, params: ContextInjectParams) -> None: ...

    async def history_has_entry(self, entry_id: str) -> bool: ...

    async def history_has_steer(self, *, turn_id: str, entry_id: str) -> bool: ...

    async def settle_before_queued_turn(self, queue_item_id: str) -> None: ...

    async def flush_client_events(self) -> None: ...

    async def running_turn_entries(self) -> list[PublicHistoryEntry]:
        """The running Turn's history entries, read from the runtime."""
        ...

    def publish_turn_queue(self, queue: PublicTurnQueue) -> None: ...

    async def flush_host_events(self) -> None: ...

    def note_queued_steer(self) -> None: ...


@dataclass(slots=True)
class QueueBridge:
    """The prompt queue's runtime and host, on one Session adapter."""

    adapter: QueueAdapter

    # -- QueueRuntime ----------------------------------------------------------

    def active_turn_id(self) -> str | None:
        return self.adapter.queue_active_turn_id()

    def compacting(self) -> bool:
        return self.adapter.queue_compacting()

    def running_shell(self) -> bool:
        return self.adapter.queue_running_shell()

    async def start_queued_turn(self, item: QueuedItem, key: str) -> StartedTurn:
        entry = _user_entry(item)
        params = TurnStartParams(
            idempotency_key=key,
            session_id=self.adapter.session_id,
            message=vibe_content_blocks(entry.content),
            client_user_message_id=entry.entry_id,
            user_display_content=entry.annotations.vibe_user_display_content,
        )
        if context_messages := _skill_context_messages(item):
            params = params.with_context_messages(context_messages)
        try:
            turn_id = await self.adapter.start_queued_turn_params(params)
        except SessionBackendError as exc:
            if exc.code is ProtocolErrorCode.CONFLICT and _turn_conflict(exc):
                raise TurnStartRefused from exc
            raise
        return StartedTurn(turn_id=turn_id)

    async def send_queued_context(self, entries: tuple[TurnInputEntry, ...]) -> None:
        remaining = [
            entry
            for entry in entries
            if not is_invoked_skill_context_entry(entry)
            and not is_plugin_hint_context_entry(entry)
        ]
        if not remaining:
            return
        await self.adapter.inject_queued_context(
            ContextInjectParams(
                session_id=self.adapter.session_id,
                input=vibe_content_blocks([
                    block for entry in remaining for block in entry.content
                ]),
            )
        )

    async def steer_queued_turn(
        self, item: QueuedItem, *, expected_turn_id: str, key: str
    ) -> None:
        entry = _user_entry(item)
        params = TurnSteerParams(
            idempotency_key=key,
            session_id=self.adapter.session_id,
            expected_turn_id=expected_turn_id,
            message=vibe_content_blocks(entry.content),
            client_user_message_id=entry.entry_id,
            user_display_content=entry.annotations.vibe_user_display_content,
            # The queue stored the skill bodies at enqueue time.
            inject_invoked_skill=False,
        )
        if context_messages := _skill_context_messages(item):
            params = params.with_context_messages(context_messages)
        await self.adapter.steer_queued_params(params)

    async def was_taken(self, entry_id: str, queue_item_id: str) -> bool:
        return await self.adapter.history_has_entry(entry_id)

    async def steer_taken(self, entry_id: str, turn_id: str) -> bool:
        return await self.adapter.history_has_steer(turn_id=turn_id, entry_id=entry_id)

    # -- QueueHost -------------------------------------------------------------

    async def settle_before_queued_turn(self, item: QueuedItem) -> None:
        await self.adapter.settle_before_queued_turn(item.id)

    async def wait_until_clients_saw_turn_end(self) -> None:
        await self.adapter.flush_client_events()

    async def running_turn_entries(self) -> list[PublicHistoryEntry]:
        return await self.adapter.running_turn_entries()

    def publish(self, queue: PublicTurnQueue) -> Awaitable[None]:
        self.adapter.publish_turn_queue(queue)
        return self.adapter.flush_host_events()

    def queued_steer_landed(self) -> None:
        self.adapter.note_queued_steer()


def _skill_context_messages(item: QueuedItem) -> tuple[object, ...]:
    from vibe.app_server._target_display_content import hidden_target_context_message

    return tuple(
        msg
        for entry in item.entries
        if (msg := hidden_target_context_message(entry)) is not None
    )


def _user_entry(item: QueuedItem) -> TurnUserInputEntry:
    entry = item.user_entry
    if entry is None:
        raise ValueError(f"Queued turn has no user entry: {item.id}")
    return entry


def _turn_conflict(exc: SessionBackendError) -> bool:
    data = exc.data
    if not isinstance(data, dict):
        return True
    return data.get("harnessCode") in {None, "turn_conflict", "session_busy"}


__all__ = ["QueueAdapter", "QueueBridge"]
