from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest
import respx

from mistralai_vibe_local_harness.protocol import RustToolSucceededEvent
from mistralai_vibe_local_harness.vibe._session import UnifiedHarnessSessionBackend
from tests.app_server.test_session_reply import (
    _PARENT,
    _call_vibe_tool,
    _from,
    _host,
    _message,
    _owing_turn,
    _Peers,
    _send,
    _until,
    _waits_then_answers,
)
from tests.constants import CHAT_COMPLETIONS_PATH, MISTRAL_BASE_URL
from vibe.app_server._session_projection import metadata_archived_at_ms
from vibe.app_server._unified_scheduled_loops import ScheduledPrompt
from vibe.app_server.models import GoalStatus
from vibe.app_server.protocol import (
    PeerSessionArchived,
    PeerSessionSummary,
    SessionArchiveParams,
    SessionPeerArchiveParams,
    SessionPeerArchiveResponse,
    SessionPeerListParams,
    SessionPeerListResponse,
    SessionStartParams,
)


class _ArchivingPeers(_Peers):
    def __init__(self) -> None:
        super().__init__()
        self.host: Any = None
        self.archives: list[SessionPeerArchiveParams] = []

    async def archive_peer_sessions(
        self, params: SessionPeerArchiveParams
    ) -> SessionPeerArchiveResponse:
        self.archives.append(params)
        for session_id in params.session_ids:
            await self.host.archive(
                SessionArchiveParams(
                    session_id=session_id, archived=True, require_idle=True
                )
            )
        return SessionPeerArchiveResponse(
            archived=[
                PeerSessionArchived(session_id=session_id)
                for session_id in params.session_ids
            ]
        )


def _archived(session: Any) -> bool:
    return bool(metadata_archived_at_ms(session._metadata))


def _notices(session: Any) -> list[str]:
    notices: list[str] = []
    session._publish_notice = lambda message, **_kwargs: notices.append(message)
    return notices


@pytest.mark.asyncio
async def test_a_session_archives_itself_when_its_turn_ends(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    requests = _waits_then_answers(respx_mock)
    peers = _ArchivingPeers()
    host = _host(tmp_path, peers, waits=True)
    peers.host = host
    child = await _owing_turn(host, "task")

    asked = await _call_vibe_tool(host, child, "archive_sessions")
    assert peers.archives == []
    await _send(child, _message("Go on", sender=_from("other-1"), hops=1))
    await _until(lambda: _archived(child))

    assert isinstance(asked, RustToolSucceededEvent)
    assert "End your turn now" in str(asked.result.structured_content)
    assert peers.archives == [
        SessionPeerArchiveParams(
            session_ids=[child.session_id], include_started_sessions=True
        )
    ]
    assert [send.target_session_id for send in peers.sends if send.reply] == [_PARENT]
    calls = len(requests)
    await child._start_scheduled_loop(
        ScheduledPrompt(
            id="loop-1",
            prompt="Check the PR",
            interval_seconds=60,
            next_fire_at=0,
            created_at=0,
        )
    )
    assert child._session.active_turn_id is None
    assert len(requests) == calls
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_question_waiting_for_an_answer_keeps_the_session(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    _waits_then_answers(respx_mock)
    peers = _ArchivingPeers()
    host = _host(tmp_path, peers, waits=True)
    peers.host = host
    child = await _owing_turn(host, "task")
    notices = _notices(child)

    await _call_vibe_tool(host, child, "request_answer", question="Which?")
    await _call_vibe_tool(host, child, "archive_sessions")
    await _send(child, _message("Go on", sender=_from("other-1"), hops=1))
    await _until(lambda: bool(notices))

    assert peers.archives == []
    assert not _archived(child)
    assert child._awaiting_answer_from == _PARENT
    assert "still pending" in notices[0]
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_queued_turn_started_as_the_turn_ends_keeps_the_session(
    tmp_path: Path, respx_mock: respx.MockRouter, monkeypatch: pytest.MonkeyPatch
) -> None:
    _waits_then_answers(respx_mock)
    peers = _ArchivingPeers()
    host = _host(tmp_path, peers, waits=True)
    peers.host = host
    child = await _owing_turn(host, "task")
    notices = _notices(child)
    queued_turn_running = False
    archive_itself = child._archive_itself

    async def archive_as_a_queued_turn_starts() -> None:
        nonlocal queued_turn_running
        queued_turn_running = True
        await archive_itself()

    child._archive_itself = archive_as_a_queued_turn_starts
    turn_work = cast(Any, UnifiedHarnessSessionBackend.has_turn_work)
    active_turn = cast(Any, UnifiedHarnessSessionBackend.active_turn_id)
    monkeypatch.setattr(
        UnifiedHarnessSessionBackend,
        "has_turn_work",
        property(lambda session: queued_turn_running or turn_work.fget(session)),
    )
    monkeypatch.setattr(
        UnifiedHarnessSessionBackend,
        "active_turn_id",
        property(
            lambda session: (
                "queued-turn" if queued_turn_running else active_turn.fget(session)
            )
        ),
    )

    await _call_vibe_tool(host, child, "archive_sessions")
    await child.enqueue_turn(
        _message("Go on", sender=_from("other-1"), hops=1).model_copy(
            update={"session_id": child.session_id}
        )
    )
    await _until(lambda: bool(notices))
    queued_turn_running = False

    assert peers.archives == []
    assert not _archived(child)
    assert "still pending" in notices[0]
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_failed_turn_keeps_the_session_and_says_so(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    _waits_then_answers(respx_mock)
    peers = _ArchivingPeers()
    host = _host(tmp_path, peers, waits=True)
    peers.host = host
    child = await _owing_turn(host, "task")
    notices = _notices(child)
    await _call_vibe_tool(host, child, "archive_sessions")
    respx_mock.post(f"{MISTRAL_BASE_URL}{CHAT_COMPLETIONS_PATH}").mock(
        return_value=httpx.Response(400, json={"message": "Bad request"})
    )

    await _send(child, _message("Go on", sender=_from("other-1"), hops=1))
    await _until(lambda: bool(notices))

    assert peers.archives == []
    assert not _archived(child)
    assert "turn failed" in notices[0]
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_subagent_cannot_archive_itself(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    _waits_then_answers(respx_mock)
    peers = _ArchivingPeers()
    host = _host(tmp_path, peers, waits=True)
    peers.host = host
    child = await _owing_turn(host, "task")
    host._host.references_child = lambda root, session: (
        root == child.session_id and session == "subagent-1"
    )

    refused = await _call_vibe_tool(
        host, child, "archive_sessions", caller="subagent-1"
    )

    assert isinstance(refused, RustToolSucceededEvent)
    assert "A subagent cannot archive itself" in str(refused)
    assert child._archive_when_turn_ends is False
    await host.shutdown()


class _StartedWorkingPeers(_Peers):
    def __init__(self) -> None:
        super().__init__()
        self.starter: str | None = None

    async def list_peer_sessions(
        self, params: SessionPeerListParams
    ) -> SessionPeerListResponse:
        return SessionPeerListResponse(
            sessions=[
                PeerSessionSummary(
                    session_id="started-1",
                    status="working",
                    started_by_session_id=self.starter,
                )
            ]
        )


@pytest.mark.parametrize(
    ("keeps", "stays"),
    [
        ("nothing", False),
        ("pinned", False),
        ("scheduled_loop", False),
        ("active_goal", True),
        ("started_session", False),
    ],
)
@pytest.mark.asyncio
async def test_what_keeps_a_merged_session_from_archiving_yet(
    tmp_path: Path, keeps: str, stays: bool
) -> None:
    peers = _StartedWorkingPeers()
    host = _host(tmp_path, peers)
    session = (await host.start(SessionStartParams())).backend
    if keeps == "pinned":
        session._metadata = await session._persist_session_metadata(
            pinned_at=datetime.now(UTC)
        )
    elif keeps == "scheduled_loop":
        await session._scheduled_loops.create("1h", "Check the PR")
    elif keeps == "started_session":
        peers.starter = session.session_id

    goal = session._goal
    if keeps == "active_goal":
        session._goal = SimpleNamespace(goal=SimpleNamespace(status=GoalStatus.ACTIVE))

    stayed = await session._stays_after_merge()

    session._goal = goal
    assert stayed is stays
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_merged_session_waits_for_its_project_move_before_deciding(
    tmp_path: Path,
) -> None:
    host = _host(tmp_path, _StartedWorkingPeers())
    session = (await host.start(SessionStartParams())).backend
    moved = asyncio.Event()

    async def move() -> None:
        await asyncio.sleep(0.05)
        moved.set()

    session._project_move_task = asyncio.create_task(move())

    await session._stays_after_merge()

    assert moved.is_set()
    await host.shutdown()
