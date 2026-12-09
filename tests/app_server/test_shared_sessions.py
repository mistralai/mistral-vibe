"""What hello ``status`` and ``stop`` report of the sessions open in the
shared app server, read from fake channels and parked sessions.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from vibe.app_server import _shared_sessions
from vibe.app_server._shared_hello import SharedSession
from vibe.app_server._shared_sessions import read_open_sessions
from vibe.app_server.models import (
    ArchivedSessionStatus,
    BlockedSessionStatus,
    FailedSessionStatus,
    IdleSessionStatus,
    PublicChildSession,
    PublicSession,
    PublicSessionState,
    PublicTurnQueue,
    RunningSessionStatus,
)

if TYPE_CHECKING:
    from vibe.app_server._open_sessions import OwnedChannel, ParkedSession
    from vibe.app_server._session_backend_port import SessionBackend


def _state(
    session_id: str,
    *,
    status: Any = None,
    title: str | None = None,
    cwd: str | None = "/work",
    children: list[PublicChildSession] | None = None,
    archived_at: str | None = None,
) -> PublicSessionState:
    session = PublicSession.model_construct(
        id=session_id,
        title=title,
        preview="",
        cwd=cwd,
        status=status or IdleSessionStatus(),
        archived_at=archived_at,
    )
    return PublicSessionState.model_construct(
        session=session, child_sessions=children or [], turn_queue=PublicTurnQueue()
    )


class _Backend:
    """A session's backend: its read answers ``state``, fails or hangs."""

    def __init__(
        self,
        session_id: str,
        state: PublicSessionState | None = None,
        *,
        fails: bool = False,
        hangs: bool = False,
        has_turn_work: bool = False,
    ) -> None:
        self._session_id = session_id
        self._state = state or _state(session_id)
        self._fails = fails
        self._hangs = hangs
        self._has_turn_work = has_turn_work

    @property
    def session_id(self) -> str:
        return self._session_id

    @property
    def has_turn_work(self) -> bool:
        return self._has_turn_work

    async def read(self, params: object) -> Any:
        if self._hangs:
            await asyncio.sleep(3600)
        if self._fails:
            raise RuntimeError("the session's store is gone")
        return SimpleNamespace(state=self._state)


class _Channel:
    def __init__(self, root: _Backend | None) -> None:
        self._root = root

    def holding_owner(self) -> tuple[str, str, str, str] | None:
        return None

    def held_root(self) -> SessionBackend | None:
        return cast("SessionBackend | None", self._root)


class _Parked:
    def __init__(self, root: _Backend) -> None:
        self._root = root

    def keeps_running(self) -> bool:
        return True

    def runs_turn(self) -> bool:
        return True

    async def stop(self) -> None:
        pass

    def owner(self) -> tuple[str, str, str, str] | None:
        return None

    def root(self) -> SessionBackend | None:
        return cast("SessionBackend", self._root)


class _OpenRoots:
    def __init__(
        self, channels: list[_Channel], parked: dict[str, _Parked] | None = None
    ) -> None:
        self._channels = channels
        self._parked = parked or {}

    def channels(self) -> tuple[OwnedChannel, ...]:
        return tuple(self._channels)

    def parked_sessions(self) -> Mapping[str, ParkedSession]:
        return dict(self._parked)


def _read(
    channels: list[_Channel], parked: dict[str, _Parked] | None = None
) -> list[SharedSession]:
    return asyncio.run(read_open_sessions(_OpenRoots(channels, parked)))


def _states(sessions: list[SharedSession]) -> list[tuple[str, str, bool]]:
    return [(session.id, session.state, session.held) for session in sessions]


def test_each_session_held_or_parked_is_listed_once() -> None:
    held = _Backend("held", _state("held", title="Fix the build", cwd="/repo"))
    parked = _Backend("parked")

    sessions = _read(
        [_Channel(held), _Channel(None)],
        # A session both a channel and the parked ones name is the channel's.
        {"parked": _Parked(parked), "held": _Parked(held)},
    )

    assert sessions == [
        SharedSession(
            id="held", title="Fix the build", cwd="/repo", state="idle", held=True
        ),
        SharedSession(id="parked", title=None, cwd="/work", state="idle", held=False),
    ]


def test_a_session_whose_read_fails_is_working() -> None:
    sessions = _read([_Channel(_Backend("broken", fails=True))])

    assert sessions == [
        SharedSession(id="broken", title=None, cwd=None, state="working", held=True)
    ]


def test_a_session_whose_read_hangs_is_working_once_the_bound_passes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_shared_sessions, "_READ_S", 0.05)
    started = time.monotonic()

    sessions = _read([
        _Channel(_Backend("stuck", hangs=True)),
        _Channel(_Backend("fine")),
    ])

    assert time.monotonic() - started < 2
    assert _states(sessions) == [("stuck", "working", True), ("fine", "idle", True)]


def test_a_session_in_a_turn_is_working_even_when_its_status_is_idle() -> None:
    running_child = PublicChildSession.model_construct(
        id="child", status=RunningSessionStatus(active_turn_id="t")
    )
    sessions = _read([
        _Channel(_Backend("queued", has_turn_work=True)),
        _Channel(_Backend("subagent", _state("subagent", children=[running_child]))),
        _Channel(
            _Backend(
                "running",
                _state("running", status=RunningSessionStatus(active_turn_id="t")),
            )
        ),
        _Channel(
            _Backend(
                "asking",
                _state(
                    "asking",
                    status=BlockedSessionStatus(
                        active_turn_id="t", callback_id="c", reason="approval"
                    ),
                ),
            )
        ),
        _Channel(_Backend("idle")),
    ])

    assert _states(sessions) == [
        ("queued", "working", True),
        ("subagent", "working", True),
        ("running", "working", True),
        ("asking", "waiting_for_user", True),
        ("idle", "idle", True),
    ]


@pytest.mark.parametrize(
    ("label", "status", "archived_at"),
    [
        ("idle", IdleSessionStatus(), None),
        ("working", RunningSessionStatus(active_turn_id="t"), None),
        ("failed", FailedSessionStatus(message="boom"), None),
        ("archived", ArchivedSessionStatus(), None),
        ("archived", IdleSessionStatus(), "2025-01-01T00:00:00Z"),
    ],
)
def test_a_session_still_in_a_turn_is_busy_whatever_its_own_status(
    label: str, status: Any, archived_at: str | None
) -> None:
    running_child = PublicChildSession.model_construct(
        id="child", status=RunningSessionStatus(active_turn_id="t")
    )
    asking_child = PublicChildSession.model_construct(
        id="child",
        status=BlockedSessionStatus(
            active_turn_id="t", callback_id="c", reason="approval"
        ),
    )

    def state(
        session_id: str, children: list[PublicChildSession] | None = None
    ) -> PublicSessionState:
        return _state(
            session_id, status=status, children=children, archived_at=archived_at
        )

    sessions = _read([
        _Channel(_Backend("queued", state("queued"), has_turn_work=True)),
        _Channel(_Backend("subagent", state("subagent", [running_child]))),
        _Channel(_Backend("asking", state("asking", [asking_child]))),
        _Channel(_Backend("done", state("done"))),
    ])

    assert _states(sessions) == [
        ("queued", "working", True),
        ("subagent", "working", True),
        ("asking", "waiting_for_user", True),
        ("done", label, True),
    ]


def test_an_archived_session_in_a_turn_keeps_its_turn_status() -> None:
    archived_at = "2025-01-01T00:00:00Z"
    sessions = _read([
        _Channel(
            _Backend(
                "asking",
                _state(
                    "asking",
                    status=BlockedSessionStatus(
                        active_turn_id="t", callback_id="c", reason="approval"
                    ),
                    archived_at=archived_at,
                ),
            )
        ),
        _Channel(
            _Backend(
                "running",
                _state(
                    "running",
                    status=RunningSessionStatus(active_turn_id="t"),
                    archived_at=archived_at,
                ),
            )
        ),
    ])

    assert _states(sessions) == [
        ("asking", "waiting_for_user", True),
        ("running", "working", True),
    ]
