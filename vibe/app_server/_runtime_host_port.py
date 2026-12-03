"""The interface the host adapter uses for each runtime that hosts Sessions.

``LocalRuntimeHost`` and ``TargetRuntimeHost`` implement it. A host refuses
what its runtime does not support with ``target_unsupported``.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Never, Protocol

from vibe.app_server._session_backend_port import SessionBackendError
from vibe.app_server.protocol import ProtocolErrorCode

if TYPE_CHECKING:
    from mistralai_vibe_local_harness.session_protocol import (
        JsonValue,
        SessionReadParams as HarnessSessionReadParams,
        SessionSnapshot,
    )
    from mistralai_vibe_local_harness.vibe import (
        DeferredTurnStartCapability,
        HarnessSessionReadResult,
        UnifiedHarnessSessionBackendHost,
    )
    from mistralai_vibe_local_harness.vibe._storage import PluginLockV1, SessionPin
    from vibe.app_server._runtime_session_port import RuntimeSessionPort
    from vibe.app_server._session_api_commands import SessionApiCommands
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedRuntimeDerivation,
        UnifiedSessionContext,
    )
    from vibe.app_server.protocol import SessionOptions

TARGET_RUNTIME_UNSUPPORTED = "target_runtime_unsupported"

TARGET_JOURNAL = Path("target") / "session.json"
"""Where the target runtime saves a Session, inside its folder."""
type RuntimeType = Literal["local", "target"]

type LocalOnlyOperation = Literal[
    "Forking a Session",
    "Clearing a Session's history",
    "Moving a Session to another folder",
    "Rewinding a Session",
    "Starting a Session in a worktree",
    "Switching agents",
    "Changing an open Session's turn limit (max_turns)",
    "Smart Approve",
]
"""Operations that do Vibe work before the runtime call; refuse them first."""


@dataclass(frozen=True, slots=True)
class RuntimeContextCapabilities:
    plugins: bool = True
    skills: bool = True
    mcp: bool = True
    connectors: bool = True
    foreign_hooks: bool = True
    subagents: bool = True
    declared_tool_groups: bool = True
    core_preflight: bool = True


LOCAL_CONTEXT_CAPABILITIES = RuntimeContextCapabilities()
TARGET_CONTEXT_CAPABILITIES = RuntimeContextCapabilities(
    plugins=False,
    skills=False,
    mcp=False,
    connectors=False,
    foreign_hooks=False,
    subagents=False,
    declared_tool_groups=False,
    core_preflight=False,
)


def context_capabilities(runtime_type: RuntimeType) -> RuntimeContextCapabilities:
    return (
        TARGET_CONTEXT_CAPABILITIES
        if runtime_type == "target"
        else LOCAL_CONTEXT_CAPABILITIES
    )


@dataclass(frozen=True, slots=True)
class OpenRequest:
    """What opening a Session needs, whichever runtime runs it."""

    context: UnifiedSessionContext
    derivation: UnifiedRuntimeDerivation
    options: SessionOptions
    cwd: str | None
    history_limit: int
    started_by_session_id: str | None = None
    interrupt_left_turn: bool = False
    interrupt_unrecoverable_left_turn: bool = False
    plugin_lock: PluginLockV1 | None = None
    owner: object | None = None


@dataclass(frozen=True, slots=True)
class OpenedSession:
    """A Session one host opened, with what its adapter needs to drive it.

    ``context`` may differ from the requested one (e.g. the local connector
    catalog). ``harness_host`` is local-only and serves what the Session API
    does not cover yet.
    """

    host: RuntimeHost
    session: RuntimeSessionPort
    context: UnifiedSessionContext
    commands: SessionApiCommands | None
    deferred_turns: DeferredTurnStartCapability | None = None
    harness_host: UnifiedHarnessSessionBackendHost | None = None


class RuntimeHost(Protocol):
    """The Sessions of one runtime, as the host adapter manages them."""

    @property
    def runtime_type(self) -> RuntimeType:
        """The name ``meta.json`` records for the Sessions this host opens."""
        ...

    def require(self, operation: LocalOnlyOperation) -> None:
        """Refuse ``operation`` before its route does any work, if unsupported."""
        ...

    async def start(self, request: OpenRequest) -> OpenedSession: ...

    async def reopen(self, session_id: str, request: OpenRequest) -> OpenedSession: ...

    async def close_session(self, session: RuntimeSessionPort) -> None: ...

    async def rename(self, session_id: str, title: str) -> SessionSnapshot: ...

    async def write_title(self, session_id: str, title: str) -> None:
        """Give the Session a generated title."""
        ...

    async def read_closed(
        self,
        params: HarnessSessionReadParams,
        *,
        resuming_owner: JsonValue = None,
        resuming_session_ids: Collection[str] | None = None,
    ) -> HarnessSessionReadResult:
        """Read a Session through its runtime, for one no adapter here holds open."""
        ...

    async def delete(
        self, session_id: str, *, owner: object | None = None
    ) -> list[str]:
        """Delete a root Session and its subagents; return their IDs, root last."""
        ...

    async def session_cwd(self, session_id: str) -> str | None:
        """The folder of a stored Session, or None when it has none."""
        ...

    async def reopen_cwd(self, session_id: str) -> str | None:
        """The folder a reopen runs the Session's tools in: ``session_cwd``'s,
        unless the runtime saved a later one. Reads more than ``session_cwd``,
        so only a reopen asks for it.
        """
        ...

    async def session_pins(self, session_id: str) -> dict[SessionPin, str | None]:
        """The choices a Session was left with, to reopen it on them."""
        ...


def sessions_dir(storage_root: str) -> Path:
    """The folder that holds a store's Sessions, one subfolder each."""
    return Path(storage_root) / "unified"


def target_unsupported(
    operation: str,
    *,
    code: ProtocolErrorCode = ProtocolErrorCode.NOT_IMPLEMENTED,
    **data: JsonValue,
) -> Never:
    raise SessionBackendError(
        code,
        f"{operation} is not supported on target Sessions yet.",
        {"reason": TARGET_RUNTIME_UNSUPPORTED, **data},
        expected=True,
    )


__all__ = [
    "LOCAL_CONTEXT_CAPABILITIES",
    "TARGET_CONTEXT_CAPABILITIES",
    "TARGET_JOURNAL",
    "TARGET_RUNTIME_UNSUPPORTED",
    "LocalOnlyOperation",
    "OpenRequest",
    "OpenedSession",
    "RuntimeContextCapabilities",
    "RuntimeHost",
    "RuntimeType",
    "context_capabilities",
    "sessions_dir",
    "target_unsupported",
]
