"""The interface the host adapter uses for each runtime that hosts Sessions.

``LocalRuntimeHost`` and ``TargetRuntimeHost`` implement it. A host refuses
what its runtime does not support with ``target_unsupported``.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Never, Protocol

from vibe.app_server._session_backend_port import SessionBackendError
from vibe.app_server.protocol import ProtocolErrorCode
from vibe.utils.session_id import shorten_session_id

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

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

type ClosedContext = Callable[[str], Awaitable[UnifiedSessionContext]]
"""The context a resume in a folder would bind: the calling adapter's, for a
change to a Session no open holds. Per call, as one host serves every channel.
"""

type LocalOnlyOperation = Literal["Moving a Session to another folder",]
"""Operations that do Vibe work before the runtime call; refuse them first."""


@dataclass(frozen=True, slots=True)
class RuntimeContextCapabilities:
    plugins: bool = True
    skills: bool = True
    # Whether the model is offered a skill whose ``SKILL.md`` is over the target
    # runtime's ``MAX_SKILL_MARKDOWN_BYTES``; when False, such a skill is left
    # out of the model's skills, with a configuration issue.
    large_skills: bool = True
    mcp: bool = True
    connectors: bool = True
    foreign_hooks: bool = True
    subagents: bool = True
    declared_tool_groups: bool = True
    core_preflight: bool = True
    # The ``cron`` tool: its loops fire their Turns as scheduled prompts.
    scheduled_prompts: bool = True
    # The ``compact_context`` tool: the Session compacts when its Turn ends.
    agent_compaction: bool = True


LOCAL_CONTEXT_CAPABILITIES = RuntimeContextCapabilities()
TARGET_CONTEXT_CAPABILITIES = RuntimeContextCapabilities(
    plugins=True,
    skills=True,
    large_skills=False,
    foreign_hooks=True,
    declared_tool_groups=True,
    scheduled_prompts=True,
    agent_compaction=True,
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
    client_owner: JsonValue = None
    title: str | None = None
    """A new Session's title from ``session/start``: the start renames it
    after the open, but the target runtime reads its state at the open."""
    session_id: str | None = None
    """A new Session's ID from ``session/start``; the host mints one without it."""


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

    async def fork(
        self, source_id: str, request: OpenRequest, *, entry_id: str | None
    ) -> tuple[OpenedSession, UnifiedRuntimeDerivation]:
        """Fork ``source_id`` through ``entry_id``'s Turn, else the last ended one."""
        ...

    async def close_session(self, session: RuntimeSessionPort) -> None: ...

    async def rename(
        self, session_id: str, title: str, *, closed_context: ClosedContext
    ) -> SessionSnapshot | None: ...

    async def archive(
        self, session_id: str, archived: bool, *, closed_context: ClosedContext
    ) -> None: ...

    async def write_title(self, session_id: str, title: str) -> None:
        """Give the Session a generated title."""
        ...

    async def stamp_owner(
        self, session_id: str, owner: JsonValue, *, only_unstamped: bool = False
    ) -> bool: ...

    async def read_closed(
        self,
        params: HarnessSessionReadParams,
        *,
        resuming_owner: JsonValue = None,
        resuming_session_ids: Collection[str] | None = None,
    ) -> HarnessSessionReadResult:
        """Read a Session through its runtime, for one no adapter here holds open."""
        ...

    async def started_by_session_id(self, session_id: str) -> str | None:
        """The Session whose attached start started ``session_id``, or None."""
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

    async def check_summarizable(
        self,
        session_id: str,
        entry_id: str,
        *,
        scope: Any,
        running_processes: Literal["refuse", "stop"] = "refuse",
    ) -> Any: ...

    async def summarize(
        self,
        session_id: str,
        entry_id: str,
        *,
        scope: Any,
        summary: str,
        message: str,
        expected_last_entry_id: str | None,
        running_processes: Literal["refuse", "stop"] = "refuse",
    ) -> Any: ...

    def turn_limit(self, session_id: str) -> int | None:
        """The turn limit an open Session was opened with, for the Session that
        replaces it. None when it has none, or when the runtime keeps it in the
        Session's context, which a replacement reuses.
        """
        ...

    def set_turn_limit(self, session_id: str, turn_limit: int | None) -> None:
        """Update the turn limit of an open Session; None lifts it."""
        ...

    async def rewrite_session_plugins(self, session_id: str, requested: Any) -> Any: ...


def sessions_dir(storage_root: str) -> Path:
    """The folder that holds a store's Sessions, one subfolder each."""
    return Path(storage_root) / "unified"


def stored_session_id(storage_root: str, short_id: str) -> str:
    """The stored Session a short ID names, on either runtime.

    A short ID is the first or last 8 characters of a Session ID, as clients
    print it. It resolves as the local runtime resolves its own, counting the
    target runtime's Sessions too; one that names several is refused, and one
    that names none is returned as is.
    """
    root = sessions_dir(storage_root)
    if not root.is_dir():
        return short_id
    matches = [
        folder.name
        for folder in root.iterdir()
        if short_id
        in {
            shorten_session_id(folder.name),
            shorten_session_id(folder.name, from_end=True),
        }
        and _saved(folder)
    ]
    if len(matches) > 1:
        raise SessionBackendError(
            ProtocolErrorCode.INVALID_PARAMS,
            f"Session ID is ambiguous: {short_id}. Use the full session ID.",
        )
    return matches[0] if matches else short_id


def session_folder_exists(storage_root: str, session_id: str) -> bool:
    """Whether a Session folder exists under ``session_id``, on either runtime.

    A saved Session has one, and an unsaved one leaves none, so a new Session
    may take ``session_id`` only when this is false. The local harness refuses
    a start on the same rule.
    """
    return (sessions_dir(storage_root) / session_id).exists()


def _saved(folder: Path) -> bool:
    return (folder / "CURRENT").is_file() or (folder / TARGET_JOURNAL).is_file()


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
    "session_folder_exists",
    "sessions_dir",
    "target_unsupported",
]
