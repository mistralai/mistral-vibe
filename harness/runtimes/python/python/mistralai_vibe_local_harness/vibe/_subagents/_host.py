"""Runtime-facing child Session Host contract."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from mistralai_vibe_local_harness.protocol import JsonObject
from mistralai_vibe_local_harness.vibe._subagents._models import (
    ChildCommandTarget,
    ChildGenerationRef,
    ChildTurnOutcome,
    CloseRunningTarget,
    InterruptTarget,
    SpawnTarget,
    SubagentSessionIdentity,
)


@dataclass(frozen=True, slots=True)
class ResolvedChildSessionBinding:
    """Stable, secret-free identity of one Host-materialized child profile."""

    template_digest: str
    policy_ceiling_digest: str


@dataclass(frozen=True, slots=True)
class ChildSessionHandle:
    session_id: str


@dataclass(frozen=True, slots=True)
class ChildCommandAdmission:
    target: ChildCommandTarget
    turn_id: str


class ChildHostClosedError(RuntimeError):
    """Raised when child admission is refused because the session Host closed."""


class ChildSessionHost(Protocol):
    async def create_or_restore_child(
        self,
        *,
        identity: SubagentSessionIdentity,
        binding: ResolvedChildSessionBinding,
        spawn_key: str,
        start_new_actions: bool,
        require_existing: bool,
        instructions: str | None = None,
    ) -> ChildSessionHandle:
        """Open the child under ``binding``; ``instructions`` replace the binding's.

        Raise ``ChildHostClosedError`` if host shutdown refuses the open.
        """
        ...

    async def start_child_turn(
        self,
        child: ChildSessionHandle,
        *,
        message: str,
        target: SpawnTarget,
        operation_key: str,
    ) -> ChildCommandAdmission: ...

    async def send_child_message(
        self,
        child: ChildSessionHandle,
        *,
        message: str,
        known_generation: ChildGenerationRef,
        operation_key: str,
        content_meta: JsonObject | None = None,
    ) -> ChildCommandAdmission: ...

    async def wait_until_child_takes_messages(self, child_session_id: str) -> None: ...

    async def child_runs_pre_agent_hooks(self, child_session_id: str) -> bool: ...

    async def interrupt_child(
        self,
        child: ChildSessionHandle,
        *,
        target: InterruptTarget | CloseRunningTarget,
        operation_key: str,
        reason: str = "interrupted by parent",
    ) -> ChildCommandAdmission: ...

    async def wait_for_child_generation(
        self, child: ChildSessionHandle, generation: int, timeout_ms: int
    ) -> ChildTurnOutcome: ...

    async def acknowledge_child_command(
        self, child: ChildSessionHandle, *, operation_key: str
    ) -> None: ...

    async def child_command_admission(
        self, child_session_id: str, *, operation_key: str
    ) -> ChildCommandAdmission | None: ...

    async def unload_child(self, child: ChildSessionHandle) -> None: ...

    async def reconfigure_child(
        self, child: ChildSessionHandle, binding: ResolvedChildSessionBinding
    ) -> bool: ...

    async def child_turn_in_flight(self, child_session_id: str) -> bool: ...

    async def delete_child(self, child_session_id: str) -> None: ...


__all__ = [
    "ChildCommandAdmission",
    "ChildHostClosedError",
    "ChildSessionHandle",
    "ChildSessionHost",
    "ResolvedChildSessionBinding",
]
