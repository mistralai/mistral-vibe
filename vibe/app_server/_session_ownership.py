"""Session ownership on the shared app server (ADR 0023).

The connection that opens or resumes a session holds it. A request that names
a session (``sessionId``, or ``sourceSessionId`` for a fork; the session a
``session/continue`` picks is checked as it opens) is a write unless it is a read (:data:`READS`) or a
metadata change routed through the holder (:data:`HOLDER_ROUTED`, and
``session/archive`` with ``requireIdle: true``): a method added later is a
write. Only the holder writes. Another connection is refused with
``conflict``, ``data.reason: "held_by_another_connection"`` and the holder's
label; a write to a session the process has open with no holder (parked, or
running a left turn) is refused with ``data.reason: "no_holder"``, except a
``session/resume`` that takes a background session back (:func:`takes_back`):
the connection attaches to it and becomes its holder.

Only the shared server enforces it (``OpenSessions.enforce_ownership``):
Desktop's multiplexed processes let one channel answer the callbacks of a
session another channel holds.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
import contextlib
from dataclasses import dataclass
import os
from typing import Any, Final, Protocol, runtime_checkable

from vibe.app_server._dispatch import RequestFailure
from vibe.app_server.protocol import ProtocolErrorCode

# The protocol reference's list, in its order.
READS: Final = frozenset({
    "events/read",
    "session/read",
    "session/list",
    "session/history/get",
    "session/history/list",
    "session/log/read",
    "session/turns/list",
    "session/turn/queue/read",
    "session/context/read",
    "session/scratchpad/read",
    "session/subagents/read",
    "session/subagents/wait",
    "session/rewind/read",
    "session/cut/read",
    "session/leftTurns/read",
    "session/turnsInFlight/read",
    "session/backgroundProcess/output",
    "session/rememberedApprovals/list",
    "session/ready/read",
    "session/ready/wait",
    "session/states/subscribe",
    "session/stored/subscribe",
    "session/lease/subscribe",
    "goal/get",
})
HOLDER_ROUTED: Final = frozenset({
    "session/rename",
    "session/pin",
    "session/markAsSeen",
    "session/markAsUnseen",
})

HELD_BY_ANOTHER_CONNECTION: Final = "held_by_another_connection"
HELD_BY_ANOTHER_PROCESS: Final = "held_by_another_process"
NO_HOLDER: Final = "no_holder"

_DESCRIBE_TIMEOUT_S = 2.0


def is_write(method: str, params: Mapping[str, Any]) -> bool:
    """Whether ``method`` changes the session it names, as only its holder
    may.
    """
    if method in READS or method in HOLDER_ROUTED:
        return False
    if method == "session/archive":
        return params.get("requireIdle") is not True
    return True


def takes_back(method: str, params: Mapping[str, Any]) -> bool:
    """Whether the request takes a background session it names back: a
    ``session/resume`` not for viewing. The CLI sends it only on a user
    action (``vibe --resume <id>``, the Sessions page).
    """
    return method == "session/resume" and params.get("viewing") is not True


def named_session(params: Mapping[str, Any]) -> str | None:
    """The session a request acts on: ``sessionId``, or the source of a
    ``session/fork``. ``session/continue`` names none: the server opens the
    one it picks as a resume does (``SessionBackendHostGatedContinue``).
    """
    for key in ("sessionId", "sourceSessionId"):
        session_id = params.get(key)
        if isinstance(session_id, str):
            return session_id
    return None


@dataclass(frozen=True, slots=True)
class HolderLabel:
    """Who holds a session, for the client another connection refused to
    show: its pid, executable name and terminal, each None when unknown.
    """

    client_pid: int | None
    executable: str | None = None
    terminal: str | None = None

    def wire(self) -> dict[str, Any]:
        return {
            "clientPid": self.client_pid,
            "executable": self.executable,
            "terminal": self.terminal,
        }


@runtime_checkable
class SessionHolder(Protocol):
    """A channel of the process, as the ownership rule sees it."""

    def holds_session(self, session_id: str) -> bool: ...

    async def holder_label(self) -> HolderLabel | None:
        """None when no client holds the channel: the process's own."""
        ...


def held_by_another_connection(session_id: str, label: HolderLabel) -> RequestFailure:
    return RequestFailure(
        ProtocolErrorCode.CONFLICT,
        f"Another connection holds session {session_id}",
        {"reason": HELD_BY_ANOTHER_CONNECTION, "holder": label.wire()},
    )


def no_holder(session_id: str) -> RequestFailure:
    return RequestFailure(
        ProtocolErrorCode.CONFLICT,
        f"Session {session_id} runs with no client holding it",
        {"reason": NO_HOLDER, "sessionId": session_id},
    )


def held_by_another_process(session_id: str) -> RequestFailure:
    """A write to a session another app-server process holds (Desktop, for
    example): the shared server forwards none.
    """
    return RequestFailure(
        ProtocolErrorCode.CONFLICT,
        f"Another app-server process holds session {session_id}",
        {"reason": HELD_BY_ANOTHER_PROCESS},
    )


def is_ownership_refusal(data: object) -> bool:
    """Whether an error's ``data`` is a refusal of this rule's."""
    return isinstance(data, Mapping) and data.get("reason") in {
        HELD_BY_ANOTHER_CONNECTION,
        HELD_BY_ANOTHER_PROCESS,
        NO_HOLDER,
    }


async def describe_client(pid: int | None) -> HolderLabel:
    """The label of the client process ``pid``, from ``ps``: its executable
    name and terminal, left None when ``ps`` cannot tell.
    """
    if pid is None:
        return HolderLabel(None)
    try:
        process = await asyncio.create_subprocess_exec(
            "ps",
            "-o",
            "tty=",
            "-o",
            # The executable's name alone: ``comm`` is its path on macOS,
            # and can carry its arguments there.
            "ucomm=",
            "-p",
            str(pid),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError:
        return HolderLabel(pid)
    try:
        output, _ = await asyncio.wait_for(process.communicate(), _DESCRIBE_TIMEOUT_S)
    except TimeoutError:
        return HolderLabel(pid)
    finally:
        # Timed out or cancelled: ``ps`` is not left behind. It may have
        # exited just now, which is no error.
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()
    return parse_ps_line(pid, output.decode(errors="replace"))


def parse_ps_line(pid: int, line: str) -> HolderLabel:
    """``<tty> <command>``: the terminal has no space, the command (a path on
    macOS) may.
    """
    terminal, _, command = line.strip().partition(" ")
    if not command.strip():
        return HolderLabel(pid)
    return HolderLabel(
        pid,
        executable=os.path.basename(command.strip()) or None,
        # ``?`` on Linux, ``??`` on macOS: no terminal.
        terminal=None if terminal.strip("?") == "" else terminal,
    )


__all__ = [
    "HELD_BY_ANOTHER_CONNECTION",
    "HELD_BY_ANOTHER_PROCESS",
    "HOLDER_ROUTED",
    "NO_HOLDER",
    "READS",
    "HolderLabel",
    "SessionHolder",
    "describe_client",
    "held_by_another_connection",
    "held_by_another_process",
    "is_ownership_refusal",
    "is_write",
    "named_session",
    "no_holder",
    "parse_ps_line",
    "takes_back",
]
