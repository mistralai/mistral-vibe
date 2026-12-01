"""What a view asks on Desktop's catalogue channel reads the stored session's
latest history page and nothing more: loading the whole store is the job of
the resume the view starts in the background, on the session's own channel.
"""

from __future__ import annotations

import logging
from pathlib import Path
import re

import pytest

from tests.app_server.test_interrupted_session_listing import (
    DESKTOP,
    _answer_at_once,
    _Multiplexed,
    _persist_sessions,
    _read_once_idle,
)
from vibe.app_server._process_services import ProcessServices

_local_actions = pytest.importorskip("mistralai_vibe_local_harness.vibe._local_actions")
_storage = pytest.importorskip("mistralai_vibe_local_harness.vibe._storage")


async def _stored_session(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> str:
    monkeypatch.setattr(_local_actions, "execute_completion", _answer_at_once)
    _persist_sessions(config_dir, tmp_path)
    first = _Multiplexed(process_services)
    await first.open("1", **DESKTOP)
    session_id = await first.start("1", tmp_path)
    await first.turn("1", session_id, "say hi")
    await _read_once_idle(first, session_id)
    await first.close()
    return session_id


def _count_store_reads(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[str]]:
    reads: dict[str, list[str]] = {"full": [], "tail": []}
    store = _storage.UnifiedSessionStore
    load = store._load
    read_tail = store._read_projection_tail

    def counting_load(self: object) -> object:
        reads["full"].append(self.session_id)  # type: ignore[attr-defined]
        return load(self)

    def counting_tail(self: object, entries: int) -> object:
        read = read_tail(self, entries)
        if read is not None:
            reads["tail"].append(self.session_id)  # type: ignore[attr-defined]
        return read

    monkeypatch.setattr(store, "_load", counting_load)
    monkeypatch.setattr(store, "_read_projection_tail", counting_tail)
    return reads


async def _view(server: _Multiplexed, session_id: str, cwd: Path) -> None:
    """What Desktop's catalogue channel asks while the session is on screen."""
    await server.rpc(
        "1",
        "session/read",
        {"sessionId": session_id, "history": {"limit": 500, "direction": "backward"}},
    )
    await server.rpc(
        "1",
        "session/list",
        {
            "sessionIds": [session_id],
            "limit": 1,
            "includeArchived": True,
            "include": ["pullRequests"],
        },
    )
    await server.rpc("1", "config/read", {"sessionId": session_id})
    await server.rpc("1", "agents/list", {})
    await server.rpc("1", "skills/list", {"cwd": str(cwd), "trustWorkspace": True})
    await server.rpc("1", "artifacts/list", {"sessionId": session_id})
    await server.rpc("1", "session/markAsSeen", {"sessionId": session_id})
    # The runner reads the session back once it is marked.
    await server.rpc(
        "1",
        "session/read",
        {"sessionId": session_id, "history": {"limit": 500, "direction": "backward"}},
    )


@pytest.mark.asyncio
async def test_the_catalogue_channel_reads_only_the_latest_page(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """*Prepare*: A session that ran a turn, left by the app server that ran it.
    *Do*: View it twice from a new app server's Desktop catalogue channel.
    *Assert*: The views read its latest history page from disk once, and never
        load the whole store; the store's DEBUG line names the request.
    """
    # Prepare
    session_id = await _stored_session(
        config_dir, tmp_path, monkeypatch, process_services
    )
    reads = _count_store_reads(monkeypatch)
    caplog.set_level(logging.DEBUG, logger=_storage.__name__)
    server = _Multiplexed(process_services)
    await server.open("1", **DESKTOP)

    # Do
    await _view(server, session_id, tmp_path)
    await _view(server, session_id, tmp_path)
    await server.close()

    # Assert
    assert reads == {"full": [], "tail": [session_id]}
    logged = [
        record.getMessage()
        for record in caplog.records
        if record.name == _storage.__name__
    ]
    assert len(logged) == 1
    assert re.fullmatch(
        rf"Session store read session={session_id} kind=tail bytes=\d+"
        r" caller=session/read",
        logged[0],
    )
