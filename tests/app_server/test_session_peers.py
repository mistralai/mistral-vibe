from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator, Sequence
import logging
from pathlib import Path
import tomllib
from types import SimpleNamespace
from typing import Any

from pydantic import JsonValue
import pytest
import tomli_w

from mistralai_vibe_local_harness.protocol import (
    RustProvidedToolCall,
    RustProvidedToolCallAction,
    RustToolFailedEvent,
    RustToolSucceededEvent,
)
from tests.app_server._hop_time import FakeHopTime
from tests.app_server.test_unified_harness_backend_adapter import _BOT_HOSTS
from tests.conftest import build_test_vibe_config
from tests.stubs.fake_config_orchestrator import FakeConfigOrchestrator
from vibe.app_server import _session_peers
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._provided_tool_executor import provided_tool_executor_factory
from vibe.app_server._provided_tools import (
    VIBE_PROVIDED_TOOL_MODES,
    VIBE_PROVIDED_TOOL_NAMES,
    VIBE_TOOL_GROUP,
    VibeProvidedTools,
    vibe_tool_groups,
)
from vibe.app_server._session_hosts import (
    NO_SESSION_HOSTS,
    HostedSendParams,
    SessionHosts,
)
from vibe.app_server._session_peers import (
    ARCHIVE_SESSIONS_TOOL_NAME,
    LIST_SESSIONS_TOOL_NAME,
    MARK_SESSIONS_SEEN_TOOL_NAME,
    PIN_SESSIONS_TOOL_NAME,
    READ_SESSION_TOOL_NAME,
    RENAME_SESSION_TOOL_NAME,
    RESTORE_SESSIONS_TOOL_NAME,
    SEND_TO_SESSION_TOOL_NAME,
    SenderOf,
    SessionPeerError,
    TurnStarts,
)
from vibe.app_server._session_spawn import (
    HOP_PACE_SECONDS,
    MAX_SESSION_HOPS,
    MAX_TURN_STARTED_SESSIONS,
    HopPacer,
)
from vibe.app_server._turns_in_flight_peers import HELD_TIMEOUT_S
from vibe.app_server._unified_permissions import UnifiedPermissionResolver
from vibe.app_server.protocol import (
    ClientCapabilities,
    PeerSessionArchived,
    PeerSessionMarkedSeen,
    PeerSessionMessage,
    PeerSessionPinned,
    PeerSessionRestored,
    PeerSessionStatus,
    PeerSessionSummary,
    SessionBotApprovalParams,
    SessionMessageSender,
    SessionPeerArchiveParams,
    SessionPeerArchiveResponse,
    SessionPeerListParams,
    SessionPeerListResponse,
    SessionPeerMarkSeenParams,
    SessionPeerMarkSeenResponse,
    SessionPeerPinParams,
    SessionPeerPinResponse,
    SessionPeerReadParams,
    SessionPeerReadResponse,
    SessionPeerRenameParams,
    SessionPeerRenameResponse,
    SessionPeerRestoreParams,
    SessionPeerRestoreResponse,
    SessionPeerSendParams,
    SessionPeerSendResponse,
    SessionPeerWaitingParams,
)
from vibe.core.config.harness_files import HarnessFilesManager
from vibe.core.tools.base import ToolPermission
from vibe.core.tools.manager import ToolManager
from vibe.core.tools.permissions import PermissionStore

_PEER_TOOLS = [
    LIST_SESSIONS_TOOL_NAME,
    READ_SESSION_TOOL_NAME,
    RENAME_SESSION_TOOL_NAME,
    SEND_TO_SESSION_TOOL_NAME,
    ARCHIVE_SESSIONS_TOOL_NAME,
    RESTORE_SESSIONS_TOOL_NAME,
    MARK_SESSIONS_SEEN_TOOL_NAME,
    PIN_SESSIONS_TOOL_NAME,
]


_PARENT_ID = "c07d9946-6298-0d14-2abf-daa76a0a0a3f"


def _asked(
    session_ids: list[str], sessions: list[PeerSessionSummary]
) -> SessionPeerListResponse:
    """As the server answers a listing by id: those it has, and the rest."""
    found = [session for session in sessions if session.session_id in session_ids]
    known = {session.session_id for session in found}
    return SessionPeerListResponse(
        sessions=found, not_found=[i for i in session_ids if i not in known]
    )


def _forget_unconfirmed_sends() -> None:
    for sent in _session_peers._unconfirmed_sends.values():  # pyright: ignore[reportPrivateUsage]
        sent.delivery.cancel()
    _session_peers._unconfirmed_sends.clear()  # pyright: ignore[reportPrivateUsage]


@pytest.fixture(autouse=True)
def _own_unconfirmed_sends() -> Iterator[None]:
    _forget_unconfirmed_sends()
    yield
    _forget_unconfirmed_sends()


class _FakePeers:
    """Lists ``other`` to the model's own `list_sessions`; resolving a
    reference reads every listed session, archived included.
    """

    def __init__(self, sessions: list[PeerSessionSummary] | None = None) -> None:
        self.sessions = sessions or [
            PeerSessionSummary(session_id="other", title="Flaky test", status="idle"),
            PeerSessionSummary(session_id="a", status="idle"),
            PeerSessionSummary(session_id="b", status="idle"),
            PeerSessionSummary(session_id="parent", status="working"),
        ]
        # Real sessions a paged project listing does not reach.
        self.unlisted: list[PeerSessionSummary] = []
        self.resolves = 0
        self.lists: list[SessionPeerListParams] = []
        self.reads: list[SessionPeerReadParams] = []
        self.sends: list[SessionPeerSendParams] = []
        self.archives: list[SessionPeerArchiveParams] = []
        self.restores: list[SessionPeerRestoreParams] = []
        self.renames: list[SessionPeerRenameParams] = []
        self.marks: list[SessionPeerMarkSeenParams] = []
        self.pins: list[SessionPeerPinParams] = []
        self.hang = False
        self.list_all = False

    def client_capabilities(self) -> ClientCapabilities:
        return ClientCapabilities(
            session_peers=True,
            session_peer_restore=True,
            session_peer_mark_seen=True,
            session_peer_rename=True,
            session_peer_pin=True,
        )

    async def list_peer_sessions(
        self, params: SessionPeerListParams
    ) -> SessionPeerListResponse:
        if params.statuses is not None and "archived" in params.statuses:
            self.resolves += 1
            if params.session_ids is not None:
                return _asked(params.session_ids, [*self.sessions, *self.unlisted])
            return SessionPeerListResponse(sessions=self.sessions)
        self.lists.append(params)
        if params.session_ids is not None:
            return _asked(params.session_ids, self.sessions)
        return SessionPeerListResponse(
            sessions=self.sessions if self.list_all else self.sessions[:1]
        )

    async def read_peer_session(
        self, params: SessionPeerReadParams
    ) -> SessionPeerReadResponse:
        self.reads.append(params)
        return SessionPeerReadResponse(
            session_id=params.target_session_id,
            status="idle",
            messages=[PeerSessionMessage(role="assistant", text="Fixed it.")],
        )

    async def send_to_peer_session(
        self, params: SessionPeerSendParams, *, opening: asyncio.Event | None = None
    ) -> SessionPeerSendResponse:
        self.sends.append(params)
        if self.hang:
            await asyncio.Event().wait()
        return SessionPeerSendResponse(
            session_id=params.target_session_id, queued=False
        )

    async def report_bot_approval(self, params: SessionBotApprovalParams) -> None:
        return None

    async def tell_peer_session_waiting(self, params: SessionPeerWaitingParams) -> None:
        raise NotImplementedError

    async def archive_peer_sessions(
        self, params: SessionPeerArchiveParams
    ) -> SessionPeerArchiveResponse:
        self.archives.append(params)
        return SessionPeerArchiveResponse(
            archived=[
                PeerSessionArchived(session_id=session_id)
                for session_id in params.session_ids
            ]
        )

    async def restore_peer_sessions(
        self, params: SessionPeerRestoreParams
    ) -> SessionPeerRestoreResponse:
        self.restores.append(params)
        return SessionPeerRestoreResponse(
            restored=[
                PeerSessionRestored(session_id=session_id)
                for session_id in params.session_ids
            ]
        )

    async def rename_peer_session(
        self, params: SessionPeerRenameParams
    ) -> SessionPeerRenameResponse:
        self.renames.append(params)
        if self.hang:
            await asyncio.Event().wait()
        return SessionPeerRenameResponse(
            session_id=params.session_id, title=params.title, url="/code/other"
        )

    async def mark_peer_sessions_seen(
        self, params: SessionPeerMarkSeenParams
    ) -> SessionPeerMarkSeenResponse:
        self.marks.append(params)
        return SessionPeerMarkSeenResponse(
            marked=[
                PeerSessionMarkedSeen(session_id=session_id)
                for session_id in params.session_ids
            ]
        )

    async def pin_peer_sessions(
        self, params: SessionPeerPinParams
    ) -> SessionPeerPinResponse:
        self.pins.append(params)
        return SessionPeerPinResponse(
            sessions=[
                PeerSessionPinned(
                    session_id=session_id,
                    pinned_at="2026-11-27T11:00:00.000Z" if params.pinned else None,
                )
                for session_id in params.session_ids
            ]
        )


def _executor(
    tmp_path: Path,
    peers: _FakePeers,
    *,
    hops: int = 0,
    started_by: str | None = None,
    session_id: str = "me",
    turn_starts: list[int] | None = None,
    sender_of: SenderOf | None = None,
    session_hosts: SessionHosts = NO_SESSION_HOSTS,
    owes_reply_to: frozenset[str] = frozenset(),
    started: list[str] | None = None,
    archive_when_turn_ends: Callable[[str], None] | None = None,
    pacer: HopPacer | None = None,
):
    async def fix_ci(caller: str) -> SessionMessageSender:
        return SessionMessageSender(session_id=caller, title="Fix CI")

    starts = turn_starts if turn_starts is not None else [0]

    def count_turn_start(_session_id: str, delta: int) -> None:
        starts[0] += delta

    async def started_sessions(
        _session_id: str, among: Sequence[str] | None
    ) -> list[str]:
        return [name for name in started or [] if among is None or name in among]

    return provided_tool_executor_factory(
        VibeProvidedTools().runner_factory(
            tmp_path,
            max_todos=lambda: 10,
            session_peers=peers,
            hops_of=lambda _session_id: hops,
            pace_hops=None if pacer is None else lambda _session_id: pacer.wait(),
            sender_of=sender_of or fix_ci,
            starter_of=lambda _session_id: started_by,
            started_sessions=started_sessions,
            owes_reply_to=lambda _session_id, _turn_id: owes_reply_to,
            turn_starts=TurnStarts(
                of=lambda _session_id: starts[0], count=count_turn_start
            ),
            session_hosts=session_hosts,
            archive_when_turn_ends=archive_when_turn_ends,
        )
    )(session_id)


def _call(
    action_id: str, tool_name: str, **arguments: JsonValue
) -> RustProvidedToolCallAction:
    return RustProvidedToolCallAction(
        action_id=action_id,
        turn_id="turn-1",
        call_id=f"call-{action_id}",
        call=RustProvidedToolCall(
            group_name=VIBE_TOOL_GROUP, tool_name=tool_name, arguments=arguments
        ),
    )


def _failure(event: object) -> str:
    assert isinstance(event, RustToolFailedEvent)
    return event.result.error.message


def _timeout_logged(caplog: pytest.LogCaptureFixture) -> str:
    [record] = [r for r in caplog.records if r.name == _session_peers.__name__]
    assert record.levelno == logging.WARNING
    return record.getMessage()


def test_the_peer_tools_are_offered_only_to_a_client_that_hosts_peers() -> None:
    def names(groups: list) -> list[str]:
        return [tool.name for group in groups for tool in group.tools]

    assert not set(_PEER_TOOLS) & set(names(vibe_tool_groups({"bash"})))
    assert set(_PEER_TOOLS) <= set(
        names(
            vibe_tool_groups(
                {"bash"},
                session_peers=True,
                session_peer_restore=True,
                session_peer_rename=True,
                session_peer_mark_seen=True,
                session_peer_pin=True,
            )
        )
    )
    basic = names(vibe_tool_groups({"bash"}, session_peers=True))
    assert RESTORE_SESSIONS_TOOL_NAME not in basic
    assert MARK_SESSIONS_SEEN_TOOL_NAME not in basic
    assert PIN_SESSIONS_TOOL_NAME not in basic
    assert RENAME_SESSION_TOOL_NAME not in basic
    filtered = vibe_tool_groups(
        {"bash"}, session_peers=True, disabled_tools=[SEND_TO_SESSION_TOOL_NAME]
    )
    assert SEND_TO_SESSION_TOOL_NAME not in names(filtered)
    assert READ_SESSION_TOOL_NAME in names(filtered)


@pytest.mark.asyncio
async def test_list_sessions_returns_what_the_client_lists(tmp_path: Path) -> None:
    """The client knows which listed session is the caller and leaves it out."""
    peers = _FakePeers()

    listed = await _executor(tmp_path, peers)(_call("list", LIST_SESSIONS_TOOL_NAME))

    assert isinstance(listed, RustToolSucceededEvent)
    assert peers.lists == [SessionPeerListParams(limit=20)]
    assert SessionPeerListResponse.model_validate(
        listed.result.structured_content
    ).sessions == [
        PeerSessionSummary(session_id="other", title="Flaky test", status="idle")
    ]


@pytest.mark.asyncio
async def test_list_sessions_passes_its_filters_and_page(tmp_path: Path) -> None:
    peers = _FakePeers()

    listed = await _executor(tmp_path, peers)(
        _call(
            "list",
            LIST_SESSIONS_TOOL_NAME,
            session_ids=["other"],
            statuses=["working", "waiting_for_user"],
            limit=5,
            cursor="page-2",
        )
    )

    assert isinstance(listed, RustToolSucceededEvent)
    assert peers.lists == [
        SessionPeerListParams(
            session_ids=["other"],
            statuses=["working", "waiting_for_user"],
            limit=5,
            cursor="page-2",
        )
    ]


@pytest.mark.asyncio
async def test_list_sessions_started_by_me_asks_only_for_the_sessions_it_started(
    tmp_path: Path,
) -> None:
    """*Prepare*: A session that started two others.
    *Do*: It lists the sessions it started.
    *Assert*: The client is asked for those two, archived ones left out, and
        each is listed as started by the caller.
    """
    # Prepare
    peers = _FakePeers([
        PeerSessionSummary(session_id="a", status="idle"),
        PeerSessionSummary(session_id="b", status="working"),
    ])
    execute = _executor(tmp_path, peers, started=["b", "a"])

    # Do
    listed = await execute(_call("list", LIST_SESSIONS_TOOL_NAME, started_by_me=True))

    # Assert
    assert isinstance(listed, RustToolSucceededEvent)
    assert peers.lists == [
        SessionPeerListParams(
            session_ids=["b", "a"],
            statuses=["working", "idle", "waiting_for_user", "failed"],
            limit=20,
        )
    ]
    assert SessionPeerListResponse.model_validate(
        listed.result.structured_content
    ).sessions == [
        PeerSessionSummary(session_id="a", status="idle", relation="started_by_you"),
        PeerSessionSummary(session_id="b", status="working", relation="started_by_you"),
    ]


@pytest.mark.asyncio
async def test_list_sessions_started_by_me_keeps_only_the_named_sessions_it_started(
    tmp_path: Path,
) -> None:
    """*Prepare*: A session that started `a` and `b`.
    *Do*: It lists the sessions it started among `a` and `other`.
    *Assert*: Only `a` is asked for; `other`, a session it did not start, is
        listed as such, not as missing.
    """
    # Prepare
    peers = _FakePeers()
    execute = _executor(tmp_path, peers, started=["a", "b"])

    # Do
    listed = await execute(
        _call(
            "list",
            LIST_SESSIONS_TOOL_NAME,
            started_by_me=True,
            session_ids=["other", "a"],
            statuses=["idle"],
        )
    )

    # Assert
    assert isinstance(listed, RustToolSucceededEvent)
    assert peers.lists == [
        SessionPeerListParams(session_ids=["a"], statuses=["idle"], limit=20)
    ]
    answer = SessionPeerListResponse.model_validate(listed.result.structured_content)
    assert (answer.not_found, answer.not_started_by_you) == ([], ["other"])


@pytest.mark.asyncio
async def test_list_sessions_started_by_me_with_none_started_asks_the_client_nothing(
    tmp_path: Path,
) -> None:
    """*Prepare*: A session that started no other.
    *Do*: It lists the sessions it started.
    *Assert*: The list is empty, without asking the client.
    """
    # Prepare
    peers = _FakePeers()

    # Do
    listed = await _executor(tmp_path, peers)(
        _call("list", LIST_SESSIONS_TOOL_NAME, started_by_me=True)
    )

    # Assert
    assert isinstance(listed, RustToolSucceededEvent)
    assert peers.lists == []
    assert SessionPeerListResponse.model_validate(
        listed.result.structured_content
    ) == SessionPeerListResponse(sessions=[])


@pytest.mark.asyncio
async def test_listed_sessions_say_how_they_relate_to_the_caller(
    tmp_path: Path,
) -> None:
    """*Prepare*: A session `parent` started, which itself started `a`
        detached and `b` attached, in a project with `other`.
    *Do*: It lists the project.
    *Assert*: `parent` started it, it started `a` and `b`, and `other` says
        nothing.
    """
    # Prepare
    peers = _FakePeers([
        PeerSessionSummary(session_id="parent", status="working"),
        PeerSessionSummary(session_id="a", status="idle"),
        PeerSessionSummary(session_id="b", status="idle", started_by_session_id="me"),
        PeerSessionSummary(session_id="other", status="idle"),
    ])
    peers.list_all = True
    execute = _executor(tmp_path, peers, started_by="parent", started=["a"])

    # Do
    listed = await execute(_call("list", LIST_SESSIONS_TOOL_NAME))

    # Assert
    assert isinstance(listed, RustToolSucceededEvent)
    assert {
        session.session_id: session.relation
        for session in SessionPeerListResponse.model_validate(
            listed.result.structured_content
        ).sessions
    } == {
        "parent": "started_you",
        "a": "started_by_you",
        "b": "started_by_you",
        "other": None,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments", [{"limit": 51}, {"statuses": ["busy"]}, {"session_ids": []}]
)
async def test_list_sessions_refuses_arguments_out_of_bounds(
    tmp_path: Path, arguments: dict[str, JsonValue]
) -> None:
    peers = _FakePeers()

    refused = await _executor(tmp_path, peers)(
        _call("list", LIST_SESSIONS_TOOL_NAME, **arguments)
    )

    assert isinstance(refused, RustToolFailedEvent)
    assert peers.lists == []


@pytest.mark.asyncio
async def test_read_session_pages_back_through_the_client(tmp_path: Path) -> None:
    peers = _FakePeers()

    read = await _executor(tmp_path, peers)(
        _call(
            "read",
            READ_SESSION_TOOL_NAME,
            session_id="other",
            cursor="older",
            include_tool_calls=True,
        )
    )

    assert isinstance(read, RustToolSucceededEvent)
    assert peers.reads == [
        SessionPeerReadParams(
            target_session_id="other",
            limit=10,
            cursor="older",
            include_tool_calls=True,
            max_message_chars=4000,
        )
    ]


@pytest.mark.asyncio
async def test_read_session_reads_the_rest_of_a_cut_message(tmp_path: Path) -> None:
    peers = _FakePeers()

    read = await _executor(tmp_path, peers)(
        _call(
            "read",
            READ_SESSION_TOOL_NAME,
            session_id="other",
            message_id="cut",
            offset=4000,
        )
    )

    assert isinstance(read, RustToolSucceededEvent)
    assert peers.reads == [
        SessionPeerReadParams(
            target_session_id="other",
            limit=10,
            max_message_chars=4000,
            message_id="cut",
            offset=4000,
        )
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments",
    [{"message_id": "cut", "cursor": "older"}, {"offset": 4000}],
    ids=["message_id_and_cursor", "offset_alone"],
)
async def test_read_session_refuses_a_message_read_mixed_with_a_page_read(
    tmp_path: Path, arguments: dict[str, JsonValue]
) -> None:
    peers = _FakePeers()

    refused = await _executor(tmp_path, peers)(
        _call("read", READ_SESSION_TOOL_NAME, session_id="other", **arguments)
    )

    assert isinstance(refused, RustToolFailedEvent)
    assert peers.reads == []


@pytest.mark.asyncio
async def test_read_session_never_waits(tmp_path: Path) -> None:
    refused = await _executor(tmp_path, _FakePeers())(
        _call("read", READ_SESSION_TOOL_NAME, session_id="other", wait_seconds=60)
    )

    assert isinstance(refused, RustToolFailedEvent)


def test_list_and_read_can_run_from_a_program_but_acting_cannot() -> None:
    exposures = {
        tool.name: tool.exposure
        for group in vibe_tool_groups(
            {"bash"},
            session_peers=True,
            session_peer_restore=True,
            session_peer_rename=True,
            session_peer_mark_seen=True,
            session_peer_pin=True,
        )
        for tool in group.tools
    }

    assert exposures[LIST_SESSIONS_TOOL_NAME] == "direct_and_programmatic"
    assert exposures[READ_SESSION_TOOL_NAME] == "direct_and_programmatic"
    assert exposures[SEND_TO_SESSION_TOOL_NAME] == "direct"
    assert exposures[ARCHIVE_SESSIONS_TOOL_NAME] == "direct"
    assert exposures[RESTORE_SESSIONS_TOOL_NAME] == "direct"
    assert exposures[MARK_SESSIONS_SEEN_TOOL_NAME] == "direct"
    assert exposures[RENAME_SESSION_TOOL_NAME] == "direct"
    assert exposures[PIN_SESSIONS_TOOL_NAME] == "direct"
    assert VIBE_PROVIDED_TOOL_MODES[RENAME_SESSION_TOOL_NAME] == "ask"


@pytest.mark.asyncio
async def test_archive_sessions_asks_the_client_once_for_every_session(
    tmp_path: Path,
) -> None:
    peers = _FakePeers()

    archived = await _executor(tmp_path, peers)(
        _call("archive", ARCHIVE_SESSIONS_TOOL_NAME, session_ids=["a", "b", "a"])
    )

    assert isinstance(archived, RustToolSucceededEvent)
    assert peers.archives == [SessionPeerArchiveParams(session_ids=["a", "b"])]


@pytest.mark.asyncio
async def test_archive_sessions_without_ids_archives_this_session_when_its_turn_ends(
    tmp_path: Path,
) -> None:
    peers = _FakePeers()
    parked: list[str] = []

    archived = await _executor(tmp_path, peers, archive_when_turn_ends=parked.append)(
        _call("archive", ARCHIVE_SESSIONS_TOOL_NAME)
    )

    assert isinstance(archived, RustToolSucceededEvent)
    assert parked == ["me"]
    assert peers.archives == []
    assert "End your turn now" in str(archived.result.structured_content)


@pytest.mark.asyncio
async def test_archive_sessions_naming_itself_and_others_archives_the_others_now(
    tmp_path: Path,
) -> None:
    peers = _FakePeers()
    parked: list[str] = []

    archived = await _executor(tmp_path, peers, archive_when_turn_ends=parked.append)(
        _call("archive", ARCHIVE_SESSIONS_TOOL_NAME, session_ids=["me", "a"])
    )

    assert isinstance(archived, RustToolSucceededEvent)
    assert parked == ["me"]
    assert peers.archives == [SessionPeerArchiveParams(session_ids=["a"])]


@pytest.mark.asyncio
async def test_archive_sessions_naming_itself_by_title_waits_for_its_turn_to_end(
    tmp_path: Path,
) -> None:
    peers = _FakePeers([
        PeerSessionSummary(session_id="me", title="Watch CI", status="working")
    ])
    parked: list[str] = []

    archived = await _executor(tmp_path, peers, archive_when_turn_ends=parked.append)(
        _call("archive", ARCHIVE_SESSIONS_TOOL_NAME, session_ids=["Watch CI"])
    )

    assert isinstance(archived, RustToolSucceededEvent)
    assert parked == ["me"]
    assert peers.archives == []


@pytest.mark.asyncio
async def test_restore_sessions_asks_the_client_once_for_every_session(
    tmp_path: Path,
) -> None:
    peers = _FakePeers()

    restored = await _executor(tmp_path, peers)(
        _call("restore", RESTORE_SESSIONS_TOOL_NAME, session_ids=["a", "b", "a"])
    )

    assert isinstance(restored, RustToolSucceededEvent)
    assert peers.restores == [SessionPeerRestoreParams(session_ids=["a", "b"])]


@pytest.mark.asyncio
async def test_mark_sessions_seen_asks_the_client_once_for_every_session(
    tmp_path: Path,
) -> None:
    peers = _FakePeers()

    marked = await _executor(tmp_path, peers)(
        _call("mark", MARK_SESSIONS_SEEN_TOOL_NAME, session_ids=["a", "b", "a"])
    )

    assert isinstance(marked, RustToolSucceededEvent)
    assert peers.marks == [SessionPeerMarkSeenParams(session_ids=["a", "b"])]


def test_a_listed_session_says_it_is_unseen_only_when_it_is() -> None:
    assert PeerSessionSummary(
        session_id="other", status="idle", is_unseen=True
    ).model_dump(mode="json", by_alias=False) == {
        "session_id": "other",
        "status": "idle",
        "is_unseen": True,
    }


def test_a_listed_session_leaves_out_what_says_nothing() -> None:
    assert PeerSessionSummary(
        session_id="other", status="idle", queued_messages=0
    ).model_dump(mode="json", by_alias=False) == {
        "session_id": "other",
        "status": "idle",
    }


@pytest.mark.asyncio
async def test_send_to_session_keys_the_message_by_the_tool_call(
    tmp_path: Path,
) -> None:
    peers = _FakePeers()
    execute = _executor(tmp_path, peers)

    sent = await execute(
        _call(
            "send",
            SEND_TO_SESSION_TOOL_NAME,
            session_id="other",
            message="Rebase",
            delivery="start_turn",
        )
    )
    await execute(
        _call(
            "send",
            SEND_TO_SESSION_TOOL_NAME,
            session_id="other",
            message="Rebase",
            delivery="start_turn",
        )
    )
    await execute(
        _call(
            "again",
            SEND_TO_SESSION_TOOL_NAME,
            session_id="other",
            message="Rebase",
            delivery="start_turn",
        )
    )

    assert isinstance(sent, RustToolSucceededEvent)
    assert [send.text for send in peers.sends] == ["Rebase"] * 3
    keys = [send.idempotency_key for send in peers.sends]
    assert keys[0] == keys[1] != keys[2]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reference", "reason"), [("c07d9946", None), ("missing", "session_not_found")]
)
async def test_send_to_session_names_a_reason_only_for_a_session_that_does_not_exist(
    tmp_path: Path, reference: str, reason: str | None
) -> None:
    peers = _FakePeers([
        PeerSessionSummary(
            session_id="c07d9946-0000-4000-8000-00000000aaaa",
            title="First",
            status="idle",
        ),
        PeerSessionSummary(
            session_id="c07d9946-0000-4000-8000-00000000beef",
            title="Second",
            status="idle",
        ),
    ])

    result = await _executor(tmp_path, peers)(
        _call(
            "send",
            SEND_TO_SESSION_TOOL_NAME,
            session_id=reference,
            message="Go",
            delivery="queue",
        )
    )

    assert isinstance(result, RustToolFailedEvent)
    details = result.result.error.details
    assert (details.get("reason") if isinstance(details, dict) else None) == reason
    assert peers.sends == []


@pytest.mark.asyncio
async def test_send_to_session_takes_a_long_brief_but_not_an_unbounded_one(
    tmp_path: Path,
) -> None:
    peers = _FakePeers()
    execute = _executor(tmp_path, peers)

    sent = await execute(
        _call(
            "long",
            SEND_TO_SESSION_TOOL_NAME,
            session_id="other",
            message="x" * (_session_peers.MAX_SEND_MESSAGE_BYTES - 2),
            delivery="start_turn",
        )
    )
    # Fewer characters than the limit, but two UTF-8 bytes each.
    refused = await execute(
        _call(
            "huge",
            SEND_TO_SESSION_TOOL_NAME,
            session_id="other",
            message="é" * (_session_peers.MAX_SEND_MESSAGE_BYTES // 2),
            delivery="start_turn",
        )
    )

    assert isinstance(sent, RustToolSucceededEvent)
    assert "bytes as UTF-8 JSON" in _failure(refused)
    assert [len(send.text) for send in peers.sends] == [
        _session_peers.MAX_SEND_MESSAGE_BYTES - 2
    ]


@pytest.mark.asyncio
async def test_a_message_names_the_session_that_sends_it(tmp_path: Path) -> None:
    """The client only passes the sender on; it never works it out."""
    peers = _FakePeers()

    await _executor(tmp_path, peers)(
        _call(
            "send",
            SEND_TO_SESSION_TOOL_NAME,
            session_id="other",
            message="Hi",
            delivery="start_turn",
        )
    )

    assert [send.sender for send in peers.sends] == [
        SessionMessageSender(session_id="me", title="Fix CI")
    ]


@pytest.mark.asyncio
async def test_a_message_counts_one_hop_more_than_the_turn_sending_it(
    tmp_path: Path,
) -> None:
    """*Prepare*: A session in a turn another session's message started.
    *Do*: Message another session, for its next turn only.
    *Assert*: The client gets the delivery as asked and one hop more, so the
    receiving session knows how long the chain is.
    """
    peers = _FakePeers()

    sent = await _executor(tmp_path, peers, hops=3)(
        _call(
            "send",
            SEND_TO_SESSION_TOOL_NAME,
            session_id="other",
            message="FYI: CI is green",
            delivery="queue",
        )
    )

    assert isinstance(sent, RustToolSucceededEvent)
    assert [(send.delivery, send.hops) for send in peers.sends] == [("queue", 4)]


@pytest.mark.asyncio
async def test_a_started_session_reports_back_without_naming_its_starter(
    tmp_path: Path,
) -> None:
    """The app server fills in the starter it saved, so a model that would
    mistype a long id never has to copy it.
    """
    peers = _FakePeers()

    sent = await _executor(
        tmp_path, peers, started_by="c07d9946-6298-0d14-2abf-daa76a0a0a3f"
    )(
        _call(
            "report",
            SEND_TO_SESSION_TOOL_NAME,
            message="Found it",
            delivery="start_turn",
        )
    )

    assert isinstance(sent, RustToolSucceededEvent)
    assert [send.target_session_id for send in peers.sends] == [
        "c07d9946-6298-0d14-2abf-daa76a0a0a3f"
    ]


@pytest.mark.asyncio
async def test_a_session_nobody_started_must_name_the_session_to_message(
    tmp_path: Path,
) -> None:
    peers = _FakePeers()

    refused = await _executor(tmp_path, peers)(
        _call("send", SEND_TO_SESSION_TOOL_NAME, message="Hi", delivery="queue")
    )

    assert "name the session to message" in _failure(refused)
    assert peers.sends == []


_PROJECT = [
    PeerSessionSummary(session_id=_PARENT_ID, title="Find articles", status="working"),
    PeerSessionSummary(
        session_id="c13e64cd-2920-5c50-c71d-63ab4763b090",
        title="Funny article finder 2",
        status="working",
    ),
    PeerSessionSummary(
        session_id="c13e64cd-0000-4000-8000-000000000000",
        title="Funny article finder 3",
        status="idle",
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reference",
    [
        _PARENT_ID,
        "c07d9946",
        "Find articles",
        " find ARTICLES ",
        f"lechat://code/{_PARENT_ID}",
        f"lechatdev-main-1a2b://code/{_PARENT_ID}/",
    ],
)
async def test_a_session_is_named_by_its_id_a_short_id_or_its_title(
    tmp_path: Path, reference: str
) -> None:
    peers = _FakePeers(_PROJECT)

    sent = await _executor(tmp_path, peers)(
        _call(
            "send",
            SEND_TO_SESSION_TOOL_NAME,
            session_id=reference,
            message="Done",
            delivery="start_turn",
        )
    )

    assert isinstance(sent, RustToolSucceededEvent)
    assert [send.target_session_id for send in peers.sends] == [_PARENT_ID]


@pytest.mark.asyncio
async def test_list_sessions_resolves_short_ids_and_titles(tmp_path: Path) -> None:
    """*Prepare*: A project of sessions.
    *Do*: List them by a short id, a title, a name matching none and the
    caller itself.
    *Assert*: The client is asked for the full ids; the unknown name is listed
    as not found, as an unknown id is, and the caller is left out.
    """
    peers = _FakePeers(_PROJECT)
    run = _executor(tmp_path, peers)

    listed = await run(
        _call(
            "list",
            LIST_SESSIONS_TOOL_NAME,
            session_ids=["c07d9946", "Funny article finder 2", "Funny finder", "me"],
        )
    )
    only_self = await run(
        _call("only", LIST_SESSIONS_TOOL_NAME, session_ids=["me", "lechat://code/me"])
    )

    assert isinstance(listed, RustToolSucceededEvent)
    assert isinstance(only_self, RustToolSucceededEvent)
    assert [params.session_ids for params in peers.lists] == [
        [_PARENT_ID, "c13e64cd-2920-5c50-c71d-63ab4763b090"]
    ]
    response = SessionPeerListResponse.model_validate(listed.result.structured_content)
    assert response.not_found == ["Funny finder"]
    assert (
        SessionPeerListResponse.model_validate(
            only_self.result.structured_content
        ).not_found
        == []
    )


@pytest.mark.asyncio
async def test_a_full_id_reaches_a_session_the_project_listing_does_not(
    tmp_path: Path,
) -> None:
    """A project's listing is paged; a full id is looked up as it is, so a
    session past the pages read is still found.
    """
    peers = _FakePeers(_PROJECT)
    far = "0f0f0f0f-0000-4000-8000-00000000beef"
    peers.unlisted = [PeerSessionSummary(session_id=far, status="idle")]

    sent = await _executor(tmp_path, peers)(
        _call(
            "send",
            SEND_TO_SESSION_TOOL_NAME,
            session_id=far,
            message="Done",
            delivery="start_turn",
        )
    )

    assert isinstance(sent, RustToolSucceededEvent)
    assert [send.target_session_id for send in peers.sends] == [far]


@pytest.mark.asyncio
async def test_a_mistyped_id_is_answered_with_the_closest_session(
    tmp_path: Path,
) -> None:
    """*Prepare*: A project holding the session a child means to report to.
    *Do*: Message it by its id with two characters dropped, as a model did.
    *Assert*: Nothing is sent, and the error names the session it meant, with
    its full id and title, and says how to call again.
    """
    peers = _FakePeers(_PROJECT)

    refused = await _executor(tmp_path, peers)(
        _call(
            "send",
            SEND_TO_SESSION_TOOL_NAME,
            session_id=_PARENT_ID.replace("0a0a", "0a", 1),
            message="Done",
            delivery="start_turn",
        )
    )

    error = _failure(refused)
    assert peers.sends == []
    assert f'The closest: `{_PARENT_ID}` "Find articles" (working).' in error
    assert "Call again with one of those ids" in error


@pytest.mark.asyncio
async def test_a_short_id_that_names_two_sessions_lists_both(tmp_path: Path) -> None:
    peers = _FakePeers(_PROJECT)

    refused = await _executor(tmp_path, peers)(
        _call("read", READ_SESSION_TOOL_NAME, session_id="c13e64cd")
    )

    error = _failure(refused)
    assert peers.reads == []
    assert "`c13e64cd` names 2 sessions" in error
    assert "Funny article finder 2" in error
    assert "Funny article finder 3" in error


@pytest.mark.asyncio
async def test_a_link_to_a_session_out_of_reach_says_where_it_may_be(
    tmp_path: Path,
) -> None:
    """A link names its session by id. When that session is not in the
    caller's project, the error says it may belong to another project or
    computer, rather than suggesting look-alike sessions.
    """
    peers = _FakePeers(_PROJECT)

    refused = await _executor(tmp_path, peers)(
        _call(
            "read",
            READ_SESSION_TOOL_NAME,
            session_id="lechat://code/0f0f0f0f-0000-4000-8000-00000000beef",
        )
    )

    assert peers.reads == []
    assert "another project or another computer" in _failure(refused)
    assert "Call again" not in _failure(refused)


@pytest.mark.asyncio
async def test_a_name_that_matches_nothing_points_to_list_sessions(
    tmp_path: Path,
) -> None:
    peers = _FakePeers(_PROJECT)

    refused = await _executor(tmp_path, peers)(
        _call("read", READ_SESSION_TOOL_NAME, session_id="zzzz")
    )

    assert "No session of this project is named `zzzz`" in _failure(refused)
    assert "list_sessions" in _failure(refused)


@pytest.mark.asyncio
async def test_archiving_fails_only_the_sessions_it_cannot_name(tmp_path: Path) -> None:
    peers = _FakePeers(_PROJECT)

    archived = await _executor(tmp_path, peers)(
        _call(
            "archive",
            ARCHIVE_SESSIONS_TOOL_NAME,
            session_ids=["Funny article finder 2", "c07d9946-typo"],
        )
    )

    assert isinstance(archived, RustToolSucceededEvent)
    assert peers.archives == [
        SessionPeerArchiveParams(session_ids=["c13e64cd-2920-5c50-c71d-63ab4763b090"])
    ]
    failed = SessionPeerArchiveResponse.model_validate(
        archived.result.structured_content
    ).failed
    assert [entry.session_id for entry in failed] == ["c07d9946-typo"]
    assert _PARENT_ID in failed[0].error


@pytest.mark.asyncio
async def test_a_session_cannot_message_itself_by_name(tmp_path: Path) -> None:
    peers = _FakePeers(_PROJECT)

    refused = await _executor(tmp_path, peers, session_id=_PARENT_ID)(
        _call(
            "send",
            SEND_TO_SESSION_TOOL_NAME,
            session_id=_PARENT_ID,
            message="Hi",
            delivery="queue",
        )
    )

    assert "this session itself" in _failure(refused)
    assert peers.sends == []


@pytest.mark.asyncio
async def test_a_message_must_say_how_it_is_delivered(tmp_path: Path) -> None:
    peers = _FakePeers()

    refused = await _executor(tmp_path, peers)(
        _call("send", SEND_TO_SESSION_TOOL_NAME, session_id="other", message="Hi")
    )

    assert "delivery" in _failure(refused)
    assert peers.sends == []


def _send_call(
    action_id: str, delivery: str = "start_turn", message: str | None = None
) -> RustProvidedToolCallAction:
    return _call(
        action_id,
        SEND_TO_SESSION_TOOL_NAME,
        session_id="other",
        message=message or f"Your turn {action_id}",
        delivery=delivery,
    )


@pytest.mark.asyncio
async def test_a_send_at_the_hop_cap_waits_out_the_pace_and_goes_out(
    tmp_path: Path,
) -> None:
    """*Prepare*: A turn the message that reached the hop cap started 5 s ago.
    *Do*: Send a message that may start a turn.
    *Assert*: It waits out the rest of the pace, goes out on its own, and
    carries the cap, not one hop more.
    """
    time = FakeHopTime()
    pacer = time.pacer()
    pacer.arrived(MAX_SESSION_HOPS)
    time.now += 5
    peers = _FakePeers()

    sent = await _executor(tmp_path, peers, hops=MAX_SESSION_HOPS, pacer=pacer)(
        _send_call("send")
    )

    assert isinstance(sent, RustToolSucceededEvent)
    assert time.sleeps == [HOP_PACE_SECONDS - 5]
    assert [send.hops for send in peers.sends] == [MAX_SESSION_HOPS]


@pytest.mark.asyncio
async def test_time_spent_working_counts_toward_the_hop_pace(tmp_path: Path) -> None:
    time = FakeHopTime()
    pacer = time.pacer()
    pacer.arrived(MAX_SESSION_HOPS)
    time.now += HOP_PACE_SECONDS + 10
    peers = _FakePeers()

    sent = await _executor(tmp_path, peers, hops=MAX_SESSION_HOPS, pacer=pacer)(
        _send_call("send")
    )

    assert isinstance(sent, RustToolSucceededEvent)
    assert time.sleeps == []
    assert len(peers.sends) == 1


@pytest.mark.asyncio
async def test_sessions_keep_messaging_each_other_past_the_hop_cap_at_a_pace(
    tmp_path: Path,
) -> None:
    """*Prepare*: Two sessions answering each other for 40 rounds, each round
    taking 3 s of work.
    *Do*: Run the rounds, each message arriving at the receiver with the
    hops it carries.
    *Assert*: Every message goes out with no user in between, none carries
    more than the cap, and each round at the cap took at least the pace.
    """
    time = FakeHopTime()
    pacer = time.pacer()
    peers = _FakePeers()
    hops = 0
    rounds_at_cap = 0
    started = time.now

    for round_ in range(40):
        pacer.arrived(hops)
        time.now += 3
        rounds_at_cap += hops >= MAX_SESSION_HOPS
        sent = await _executor(tmp_path, peers, hops=hops, pacer=pacer)(
            _send_call(f"round-{round_}")
        )
        assert isinstance(sent, RustToolSucceededEvent), round_
        hops = peers.sends[-1].hops

    assert len(peers.sends) == 40
    assert max(send.hops for send in peers.sends) == MAX_SESSION_HOPS
    assert rounds_at_cap >= 8
    assert time.now - started >= rounds_at_cap * HOP_PACE_SECONDS


@pytest.mark.asyncio
async def test_parallel_sends_at_the_hop_cap_share_one_wait(tmp_path: Path) -> None:
    """*Prepare*: A turn at the hop cap sending to five siblings at once.
    *Assert*: They share one wait, not one each; all go out and each takes
    its turn slot.
    """
    time = FakeHopTime()
    pacer = time.pacer()
    pacer.arrived(MAX_SESSION_HOPS)
    started = time.now
    starts = [0]
    peers = _FakePeers()
    execute = _executor(
        tmp_path, peers, hops=MAX_SESSION_HOPS, pacer=pacer, turn_starts=starts
    )

    results = await asyncio.gather(*(execute(_send_call(f"s{n}")) for n in range(5)))

    assert all(isinstance(result, RustToolSucceededEvent) for result in results)
    assert time.now - started == HOP_PACE_SECONDS
    assert starts == [5]
    assert len(peers.sends) == 5


@pytest.mark.asyncio
async def test_sends_made_at_once_at_the_hop_cap_still_respect_the_turn_cap(
    tmp_path: Path,
) -> None:
    """One turn start short of the cap, three sends wait for the pace together:
    the turn cap is decided after the wait, so one goes out and two are refused.
    """
    time = FakeHopTime()
    pacer = time.pacer()
    pacer.arrived(MAX_SESSION_HOPS)
    starts = [MAX_TURN_STARTED_SESSIONS - 1]
    peers = _FakePeers()
    execute = _executor(
        tmp_path, peers, hops=MAX_SESSION_HOPS, pacer=pacer, turn_starts=starts
    )

    results = await asyncio.gather(*(execute(_send_call(f"s{n}")) for n in range(3)))

    refused = [r for r in results if isinstance(r, RustToolFailedEvent)]
    assert len(peers.sends) == 1 and len(refused) == 2
    assert [r.result.error.details for r in refused] == [
        {"reason": "started_sessions"}
    ] * 2
    assert starts == [MAX_TURN_STARTED_SESSIONS]


@pytest.mark.asyncio
async def test_a_send_at_the_full_turn_cap_is_refused_without_waiting(
    tmp_path: Path,
) -> None:
    time = FakeHopTime()
    pacer = time.pacer()
    pacer.arrived(MAX_SESSION_HOPS)
    peers = _FakePeers()

    refused = await _executor(
        tmp_path,
        peers,
        hops=MAX_SESSION_HOPS,
        pacer=pacer,
        turn_starts=[MAX_TURN_STARTED_SESSIONS],
    )(_send_call("send"))

    assert isinstance(refused, RustToolFailedEvent)
    assert time.sleeps == [] and peers.sends == []


@pytest.mark.asyncio
@pytest.mark.parametrize("hops", [MAX_SESSION_HOPS - 1, MAX_SESSION_HOPS])
async def test_a_resend_joins_its_pending_delivery_with_the_turn_cap_full(
    tmp_path: Path, hops: int
) -> None:
    """*Prepare*: A start_turn that timed out on the turn's last slot and is
    still being delivered.
    *Do*: The model sends the same text again.
    *Assert*: At the hop cap, as below it, the resend gets the pending
    delivery's answer: no wait, no second message, no extra start.
    """
    time = FakeHopTime()
    pacer = time.pacer()
    pacer.arrived(MAX_SESSION_HOPS)
    peers = _FakePeers()
    delivery: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
    delivery.set_result(SessionPeerSendResponse(session_id="other", queued=False))
    sending = ("me", "other", "start_turn", "Same text")
    _session_peers._unconfirmed_sends[sending] = _session_peers._UnconfirmedSend(
        key="pending", delivery=delivery, expires=_session_peers.time.monotonic() + 600
    )
    starts = [MAX_TURN_STARTED_SESSIONS]

    try:
        sent = await _executor(
            tmp_path, peers, hops=hops, pacer=pacer, turn_starts=starts
        )(_send_call("again", message="Same text"))
    finally:
        _session_peers._unconfirmed_sends.pop(sending, None)  # type: ignore[call-overload]

    assert isinstance(sent, RustToolSucceededEvent)
    assert time.sleeps == [] and peers.sends == []
    assert starts == [MAX_TURN_STARTED_SESSIONS]


@pytest.mark.asyncio
async def test_a_send_stopped_while_waiting_for_the_pace_leaves_nothing_behind(
    tmp_path: Path,
) -> None:
    release = asyncio.Event()

    async def sleep(_seconds: float) -> None:
        await release.wait()

    pacer = HopPacer(clock=lambda: 1000.0, sleep=sleep)
    pacer.arrived(MAX_SESSION_HOPS)
    starts = [0]
    peers = _FakePeers()
    task = asyncio.ensure_future(
        _executor(
            tmp_path, peers, hops=MAX_SESSION_HOPS, pacer=pacer, turn_starts=starts
        )(_send_call("send"))
    )
    await asyncio.sleep(0.01)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert starts == [0]
    assert peers.sends == []


@pytest.mark.asyncio
async def test_a_message_that_may_start_a_turn_counts_against_the_turn_cap(
    tmp_path: Path,
) -> None:
    """*Prepare*: A turn one start short of `MAX_TURN_STARTED_SESSIONS`.
    *Do*: Send a message that may start a turn, then another, then a queued
        one.
    *Assert*: The first counts and goes out; the second is refused at the cap
    with a reason the client can read; a queued message starts no turn, so
    it is not counted.
    """
    peers = _FakePeers()
    starts = [MAX_TURN_STARTED_SESSIONS - 1]
    execute = _executor(tmp_path, peers, turn_starts=starts)

    def send(action_id: str, delivery: str) -> RustProvidedToolCallAction:
        return _call(
            action_id,
            SEND_TO_SESSION_TOOL_NAME,
            session_id="other",
            message="Fix it",
            delivery=delivery,
        )

    allowed = await execute(send("first", "start_turn"))
    refused = await execute(send("second", "start_turn"))
    queued = await execute(send("queued", "queue"))

    assert isinstance(allowed, RustToolSucceededEvent)
    assert isinstance(refused, RustToolFailedEvent)
    assert refused.result.error.details == {"reason": "started_sessions"}
    assert isinstance(queued, RustToolSucceededEvent)
    assert [send.delivery for send in peers.sends] == ["start_turn", "queue"]
    assert starts == [MAX_TURN_STARTED_SESSIONS]


@pytest.mark.asyncio
async def test_sends_made_at_once_see_each_other_against_the_turn_cap(
    tmp_path: Path,
) -> None:
    """Reading the sender takes a while, yet the second send made meanwhile
    still sees the first one's start counted.
    """

    async def slow_sender(caller: str) -> SessionMessageSender:
        await asyncio.sleep(0.05)
        return SessionMessageSender(session_id=caller)

    peers = _FakePeers()
    starts = [MAX_TURN_STARTED_SESSIONS - 1]
    execute = _executor(tmp_path, peers, turn_starts=starts, sender_of=slow_sender)

    first, second = await asyncio.gather(
        *(
            execute(
                _call(
                    action_id,
                    SEND_TO_SESSION_TOOL_NAME,
                    session_id="other",
                    message="Fix it",
                    delivery="start_turn",
                )
            )
            for action_id in ("first", "second")
        )
    )

    assert isinstance(first, RustToolSucceededEvent)
    assert isinstance(second, RustToolFailedEvent)
    assert second.result.error.details == {"reason": "started_sessions"}
    assert starts == [MAX_TURN_STARTED_SESSIONS]


@pytest.mark.asyncio
async def test_any_session_can_archive_restore_and_mark_sessions_seen(
    tmp_path: Path,
) -> None:
    """These start nothing, so a long chain of messages does not hold them."""
    peers = _FakePeers()
    execute = _executor(tmp_path, peers, hops=MAX_SESSION_HOPS)

    archived = await execute(
        _call("archive", ARCHIVE_SESSIONS_TOOL_NAME, session_ids=["parent"])
    )
    restored = await execute(
        _call("restore", RESTORE_SESSIONS_TOOL_NAME, session_ids=["parent"])
    )
    marked = await execute(
        _call("mark", MARK_SESSIONS_SEEN_TOOL_NAME, session_ids=["parent"])
    )

    assert isinstance(archived, RustToolSucceededEvent)
    assert isinstance(restored, RustToolSucceededEvent)
    assert isinstance(marked, RustToolSucceededEvent)


@pytest.mark.asyncio
async def test_mark_sessions_seen_takes_short_ids_and_titles(tmp_path: Path) -> None:
    """*Prepare*: A project of sessions.
    *Do*: Mark one by a short id, one by its title, and a name matching none.
    *Assert*: The client gets the full ids; the unknown name fails alone.
    """
    peers = _FakePeers(_PROJECT)

    marked = await _executor(tmp_path, peers)(
        _call(
            "mark",
            MARK_SESSIONS_SEEN_TOOL_NAME,
            session_ids=["c07d9946", "Funny article finder 2", "Funny finder"],
        )
    )

    assert isinstance(marked, RustToolSucceededEvent)
    assert peers.marks == [
        SessionPeerMarkSeenParams(
            session_ids=[_PARENT_ID, "c13e64cd-2920-5c50-c71d-63ab4763b090"]
        )
    ]
    response = SessionPeerMarkSeenResponse.model_validate(
        marked.result.structured_content
    )
    assert [failure.session_id for failure in response.failed] == ["Funny finder"]


@pytest.mark.asyncio
async def test_an_unconfirmed_message_is_reported_as_still_delivering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(_session_peers, "PEER_TARGET_TIMEOUT_SECONDS", 0.01)
    peers = _FakePeers()
    peers.hang = True

    with caplog.at_level(logging.WARNING, logger=_session_peers.__name__):
        unknown = await _executor(tmp_path, peers)(
            _call(
                "send",
                SEND_TO_SESSION_TOOL_NAME,
                session_id="other",
                message="Secret plan",
                delivery="start_turn",
            )
        )

    assert "It is still being delivered" in _failure(unknown)
    logged = _timeout_logged(caplog)
    for field in (
        "tool=send_to_session",
        "step=client_confirmation",
        "request=send_to_peer_session",
        "caller=me",
        "targets=other",
        "limit=0.01s",
        "waited=",
    ):
        assert field in logged
    assert "Secret plan" not in logged


class _SlowToDeliver(_FakePeers):
    """Delivers each message once ``delivered`` is set, or refuses the first
    with ``fail_first``.
    """

    def __init__(self, *, fail_first: bool = False) -> None:
        super().__init__()
        self.delivered = asyncio.Event()
        self.landed: list[SessionPeerSendParams] = []
        self.fail_first = fail_first

    async def send_to_peer_session(
        self, params: SessionPeerSendParams, *, opening: asyncio.Event | None = None
    ) -> SessionPeerSendResponse:
        self.sends.append(params)
        await self.delivered.wait()
        if self.fail_first and len(self.sends) == 1:
            raise SessionPeerError("The session is archived.")
        self.landed.append(params)
        return SessionPeerSendResponse(
            session_id=params.target_session_id, queued=False
        )


def _send(action_id: str, message: str) -> RustProvidedToolCallAction:
    return _call(
        action_id,
        SEND_TO_SESSION_TOOL_NAME,
        session_id="other",
        message=message,
        delivery="start_turn",
    )


@pytest.mark.asyncio
async def test_a_message_resent_after_a_timeout_is_delivered_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Prepare: the first send times out; its delivery lands afterwards.
    monkeypatch.setattr(_session_peers, "PEER_TARGET_TIMEOUT_SECONDS", 0.05)
    peers = _SlowToDeliver()
    execute = _executor(tmp_path, peers)
    first = await execute(_send("first", "Deploy now"))
    peers.delivered.set()
    await asyncio.sleep(0.05)

    # Do: the model sends the same text again, as a new call.
    again = await execute(_send("again", "Deploy now"))
    other = await execute(_send("other", "Deploy later"))

    # Assert: the resend is the first message, which landed once.
    assert "not confirmed in time" in _failure(first)
    assert isinstance(again, RustToolSucceededEvent)
    assert isinstance(other, RustToolSucceededEvent)
    assert [send.text for send in peers.sends] == ["Deploy now", "Deploy later"]
    assert peers.landed == peers.sends


@pytest.mark.asyncio
async def test_a_message_resent_while_still_delivering_waits_for_that_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Prepare: the first send times out and is still being delivered.
    monkeypatch.setattr(_session_peers, "PEER_TARGET_TIMEOUT_SECONDS", 0.05)
    peers = _SlowToDeliver()
    execute = _executor(tmp_path, peers)
    await execute(_send("first", "Deploy now"))

    # Do: the model sends it again; the first delivery then lands.
    again = asyncio.ensure_future(execute(_send("again", "Deploy now")))
    await asyncio.sleep(0.01)
    peers.delivered.set()

    # Assert: one message, which the resend reports.
    assert isinstance(await again, RustToolSucceededEvent)
    assert len(peers.sends) == 1
    assert len(peers.landed) == 1


@pytest.mark.asyncio
async def test_the_same_text_is_sent_again_once_the_retry_was_answered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Prepare: a send times out, its delivery lands, and the model's retry
    # gets that delivery's answer.
    monkeypatch.setattr(_session_peers, "PEER_TARGET_TIMEOUT_SECONDS", 0.05)
    peers = _SlowToDeliver()
    execute = _executor(tmp_path, peers)
    await execute(_send("first", "Check again"))
    peers.delivered.set()
    await asyncio.sleep(0.05)
    await execute(_send("retry", "Check again"))

    # Do: the same text once more.
    again = await execute(_send("again", "Check again"))

    # Assert: a new message.
    assert isinstance(again, RustToolSucceededEvent)
    assert [send.text for send in peers.landed] == ["Check again", "Check again"]


@pytest.mark.asyncio
async def test_a_message_resent_from_another_channel_waits_for_the_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Prepare: a send times out on one channel's peers.
    monkeypatch.setattr(_session_peers, "PEER_TARGET_TIMEOUT_SECONDS", 0.05)
    first_channel = _SlowToDeliver()
    await _executor(tmp_path, first_channel)(_send("first", "Deploy now"))

    # Do: the session, now on another channel, resends it.
    second_channel = _SlowToDeliver()
    again = asyncio.ensure_future(
        _executor(tmp_path, second_channel)(_send("again", "Deploy now"))
    )
    await asyncio.sleep(0.01)
    first_channel.delivered.set()

    # Assert: the first delivery answers it; nothing is sent again.
    assert isinstance(await again, RustToolSucceededEvent)
    assert second_channel.sends == []


class _OpeningTarget(_FakePeers):
    """A target no process holds: its delivery opens it, and lands the message
    once ``opened`` is set, or fails its first one then with ``fail``.
    """

    def __init__(self) -> None:
        super().__init__()
        self.opened = asyncio.Event()
        self.landed: list[SessionPeerSendParams] = []
        self.fail = False

    async def send_to_peer_session(
        self, params: SessionPeerSendParams, *, opening: asyncio.Event | None = None
    ) -> SessionPeerSendResponse:
        self.sends.append(params)
        if opening is not None:
            opening.set()
        await self.opened.wait()
        if self.fail and len(self.sends) == 1:
            raise SessionPeerError("That session is archived.")
        self.landed.append(params)
        return SessionPeerSendResponse(
            session_id=params.target_session_id, title="Flaky test", queued=False
        )


def _opening_answer(sent: object) -> Any:
    assert isinstance(sent, RustToolSucceededEvent)
    content: Any = sent.result.structured_content
    return content


async def _until_done(delivery: _OpeningTarget) -> None:
    for _ in range(100):
        if len(delivery.landed) == len(delivery.sends):
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"Only these landed: {delivery.landed}")


class _LostOpen(_OpeningTarget):
    """The open loses its target to another app, which answers after the
    send's wait would have ended. ``pause`` is how long the open lasts, and
    ``None`` makes it end without letting the send run in between.
    """

    pause: float | None = 0.02

    async def send_to_peer_session(
        self, params: SessionPeerSendParams, *, opening: asyncio.Event | None = None
    ) -> SessionPeerSendResponse:
        self.sends.append(params)
        if opening is not None:
            opening.set()
            if self.pause is not None:
                await asyncio.sleep(self.pause)
            opening.clear()
        await asyncio.sleep(0.4)
        self.landed.append(params)
        return SessionPeerSendResponse(
            session_id=params.target_session_id, title="Flaky test", queued=False
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("pause", [0.02, 0, None])
async def test_a_send_whose_open_ended_here_waits_for_its_answer_in_full(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pause: float | None
) -> None:
    # Prepare: the wait is spent long before the other app answers.
    monkeypatch.setattr(_session_peers, "OPENING_SEND_WAIT_SECONDS", 0.1)
    peers = _LostOpen()
    peers.pause = pause

    # Do: the open ends here while the send waits.
    async with asyncio.timeout(2):
        sent = await _executor(tmp_path, peers)(_send("lost", "Deploy now"))

    # Assert: the send waits for that app's own answer.
    assert _opening_answer(sent) == {
        "session_id": "other",
        "title": "Flaky test",
        "url": None,
        "queued": False,
    }
    assert peers.landed == peers.sends


@pytest.mark.asyncio
async def test_a_send_to_a_target_still_opening_answers_once_its_wait_is_spent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Prepare: the open outlasts the send's wait.
    monkeypatch.setattr(_session_peers, "OPENING_SEND_WAIT_SECONDS", 0.05)
    peers = _OpeningTarget()
    starts = [0]
    execute = _executor(tmp_path, peers, turn_starts=starts)

    # Do: the send answers while the target still opens.
    async with asyncio.timeout(2):
        sent = await execute(_send("first", "Deploy now"))

    # Assert: taken, not landed; its turn-start slot is held, then the turn
    # starts on the target once it is open.
    assert _opening_answer(sent) == {
        "session_id": "other",
        "title": None,
        "url": None,
        "queued": True,
        "target_opening": True,
    }
    assert peers.landed == []
    assert starts == [1]
    peers.opened.set()
    await _until_done(peers)
    assert starts == [1]


@pytest.mark.asyncio
async def test_a_send_to_an_open_target_waits_and_answers_as_delivered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Prepare: a holder that answers more slowly than the wait on an open.
    monkeypatch.setattr(_session_peers, "OPENING_SEND_WAIT_SECONDS", 0.01)

    class SlowToAnswer(_FakePeers):
        async def send_to_peer_session(
            self, params: SessionPeerSendParams, *, opening: asyncio.Event | None = None
        ) -> SessionPeerSendResponse:
            self.sends.append(params)
            await asyncio.sleep(0.05)
            return SessionPeerSendResponse(
                session_id=params.target_session_id, title="Flaky test", queued=True
            )

    peers = SlowToAnswer()

    sent = await _executor(tmp_path, peers)(_send("first", "Deploy now"))

    assert _opening_answer(sent) == {
        "session_id": "other",
        "title": "Flaky test",
        "url": None,
        "queued": True,
    }


@pytest.mark.asyncio
async def test_the_same_text_sent_again_once_an_early_answered_message_landed_is_new(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Prepare: a send answers early, then its message lands.
    monkeypatch.setattr(_session_peers, "OPENING_SEND_WAIT_SECONDS", 0.05)
    peers = _OpeningTarget()
    execute = _executor(tmp_path, peers)
    await execute(_send("first", "Deploy now"))
    peers.opened.set()
    await _until_done(peers)

    # Do: the model sends the same text again, as a new message.
    again = await execute(_send("again", "Deploy now"))

    # Assert: it is sent, under its own key, and answers for itself.
    assert _opening_answer(again)["queued"] is False
    assert [send.text for send in peers.sends] == ["Deploy now", "Deploy now"]
    assert len({send.idempotency_key for send in peers.sends}) == 2
    assert peers.landed == peers.sends


@pytest.mark.asyncio
async def test_a_message_resent_while_its_target_opens_waits_for_that_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Prepare: the first send answers while the target still opens.
    monkeypatch.setattr(_session_peers, "OPENING_SEND_WAIT_SECONDS", 0.05)
    peers = _OpeningTarget()
    execute = _executor(tmp_path, peers)
    await execute(_send("first", "Deploy now"))

    # Do: the model sends the same text again; the target then opens.
    again = asyncio.ensure_future(execute(_send("again", "Deploy now")))
    await asyncio.sleep(0.1)
    peers.opened.set()

    # Assert: one message, which the resend reports as delivered.
    assert _opening_answer(await again) == {
        "session_id": "other",
        "title": "Flaky test",
        "url": None,
        "queued": False,
    }
    assert [send.text for send in peers.sends] == ["Deploy now"]
    assert peers.landed == peers.sends


@pytest.mark.asyncio
async def test_a_delivery_that_fails_after_its_answer_is_logged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # Prepare: the send answers, then the open fails.
    monkeypatch.setattr(_session_peers, "OPENING_SEND_WAIT_SECONDS", 0.05)
    peers = _OpeningTarget()
    peers.fail = True
    starts = [0]
    execute = _executor(tmp_path, peers, turn_starts=starts)
    await execute(_send("first", "Deploy now"))

    # Do
    with caplog.at_level(logging.WARNING, logger=_session_peers.__name__):
        peers.opened.set()
        for _ in range(100):
            if starts == [0]:
                break
            await asyncio.sleep(0.01)
        held = starts[0]
        retried = await execute(_send("retry", "Deploy now"))

    # Assert: one warning names the target and why; the failed start holds no
    # slot, and the retry is sent again under the same key.
    [record] = caplog.records
    assert record.levelno == logging.WARNING
    assert "other" in record.getMessage()
    assert "archived" in record.getMessage()
    assert "Deploy now" not in record.getMessage()
    assert held == 0
    assert isinstance(retried, RustToolSucceededEvent)
    assert len(peers.sends) == 2
    assert len({send.idempotency_key for send in peers.sends}) == 1
    assert peers.landed == peers.sends[1:]
    assert starts == [1]


@pytest.mark.asyncio
async def test_a_send_answered_early_once_its_target_opens_late(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Prepare: finding the target closed takes longer than the send's wait.
    monkeypatch.setattr(_session_peers, "OPENING_SEND_WAIT_SECONDS", 0.05)

    class OpensLate(_FakePeers):
        async def send_to_peer_session(
            self, params: SessionPeerSendParams, *, opening: asyncio.Event | None = None
        ) -> SessionPeerSendResponse:
            self.sends.append(params)
            await asyncio.sleep(0.1)
            if opening is not None:
                opening.set()
            await asyncio.Event().wait()
            raise AssertionError

    peers = OpensLate()

    async with asyncio.timeout(2):
        sent = await _executor(tmp_path, peers)(_send("first", "Deploy now"))

    assert _opening_answer(sent)["target_opening"] is True


@pytest.mark.asyncio
async def test_a_send_cancelled_while_its_target_opens_gives_its_turn_start_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Prepare: the sender is stopped while the target opens.
    monkeypatch.setattr(_session_peers, "OPENING_SEND_WAIT_SECONDS", 0.05)
    peers = _OpeningTarget()
    starts = [0]
    sending = asyncio.ensure_future(
        _executor(tmp_path, peers, turn_starts=starts)(_send("first", "Deploy now"))
    )
    async with asyncio.timeout(5):
        while not peers.sends:
            await asyncio.sleep(0.01)
    assert starts == [1]

    # Do
    sending.cancel()

    # Assert: nothing waits for the open, and the start holds no slot.
    with pytest.raises(asyncio.CancelledError):
        await sending
    assert starts == [0]
    assert peers.landed == []


@pytest.mark.asyncio
async def test_a_resend_that_outlives_the_target_limit_keeps_the_message_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Prepare: a send answers early, then the target outlives the send limit.
    monkeypatch.setattr(_session_peers, "OPENING_SEND_WAIT_SECONDS", 0.05)
    peers = _OpeningTarget()
    execute = _executor(tmp_path, peers)
    await execute(_send("first", "Deploy now"))
    monkeypatch.setattr(_session_peers, "PEER_TARGET_TIMEOUT_SECONDS", 0.05)

    # Do: the model sends the same text again.
    again = await execute(_send("again", "Deploy now"))

    # Assert: unconfirmed, and still the one message.
    assert "not confirmed in time" in _failure(again)
    assert [send.text for send in peers.sends] == ["Deploy now"]


@pytest.mark.asyncio
async def test_a_resend_promised_to_a_timed_out_one_still_waits_once_it_landed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Prepare: a send answers early; a resend of the same text then outlives the
    # send limit and is told that sending it again waits for the delivery.
    monkeypatch.setattr(_session_peers, "OPENING_SEND_WAIT_SECONDS", 0.05)
    peers = _OpeningTarget()
    execute = _executor(tmp_path, peers)
    await execute(_send("first", "Deploy now"))
    monkeypatch.setattr(_session_peers, "PEER_TARGET_TIMEOUT_SECONDS", 0.05)
    assert "not confirmed in time" in _failure(
        await execute(_send("again", "Deploy now"))
    )

    # Do: the delivery lands, then the model sends the same text once more.
    peers.opened.set()
    await _until_done(peers)
    monkeypatch.setattr(_session_peers, "PEER_TARGET_TIMEOUT_SECONDS", 180.0)
    once_more = await execute(_send("once-more", "Deploy now"))

    # Assert: it is that delivery's answer, not a second message; the one
    # after it is a new message.
    assert _opening_answer(once_more)["queued"] is False
    assert [send.text for send in peers.sends] == ["Deploy now"]
    new = await execute(_send("new", "Deploy now"))
    assert _opening_answer(new)["queued"] is False
    assert [send.text for send in peers.sends] == ["Deploy now", "Deploy now"]


@pytest.mark.asyncio
async def test_a_delivery_cancelled_after_its_answer_gives_its_turn_start_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # Prepare: a send answers early; its delivery is given up once it expires.
    monkeypatch.setattr(_session_peers, "OPENING_SEND_WAIT_SECONDS", 0.05)
    peers = _OpeningTarget()
    starts = [0]
    execute = _executor(tmp_path, peers, turn_starts=starts)
    await execute(_send("first", "Deploy now"))
    [unconfirmed] = _session_peers._unconfirmed_sends.values()  # pyright: ignore[reportPrivateUsage]
    unconfirmed.expires = 0

    # Do: the same text is sent again, which drops the expired delivery.
    with caplog.at_level(logging.WARNING, logger=_session_peers.__name__):
        again = await execute(_send("again", "Deploy now"))
        await asyncio.sleep(0.05)

    # Assert: the new send holds the one slot; the old delivery is cancelled,
    # and that is logged.
    assert _opening_answer(again)["target_opening"] is True
    assert len(peers.sends) == 2
    assert starts == [1]
    assert "cancelled" in _timeout_logged(caplog)
    peers.opened.set()
    for _ in range(100):
        if peers.landed:
            break
        await asyncio.sleep(0.01)
    assert peers.landed == peers.sends[1:]


@pytest.mark.asyncio
async def test_a_message_kept_when_the_open_fails_after_its_answer_is_logged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # Prepare: the send answers early; the open then fails and the message is
    # kept with the target for its next open.
    monkeypatch.setattr(_session_peers, "OPENING_SEND_WAIT_SECONDS", 0.05)

    class FailsToOpen(_OpeningTarget):
        async def send_to_peer_session(
            self, params: SessionPeerSendParams, *, opening: asyncio.Event | None = None
        ) -> SessionPeerSendResponse:
            self.sends.append(params)
            if opening is not None:
                opening.set()
            await self.opened.wait()
            return SessionPeerSendResponse(
                session_id=params.target_session_id,
                queued=True,
                stored=True,
                open_error="The session was saved by a newer build",
            )

    peers = FailsToOpen()
    starts = [0]
    execute = _executor(tmp_path, peers, turn_starts=starts)
    await execute(_send("first", "Deploy now"))

    # Do
    with caplog.at_level(logging.WARNING, logger=_session_peers.__name__):
        peers.opened.set()
        for _ in range(100):
            if caplog.records:
                break
            await asyncio.sleep(0.01)

    # Assert: one warning names both sessions and why; the slot is kept, as
    # for an answer the sender reads itself. The message is still with the
    # target, so the same text sent again joins it.
    logged = _timeout_logged(caplog)
    assert "me" in logged and "other" in logged
    assert "newer build" in logged
    assert "Deploy now" not in logged
    assert starts == [1]
    again = await execute(_send("again", "Deploy now"))
    assert _opening_answer(again)["stored"] is True
    assert len(peers.sends) == 1


@pytest.mark.asyncio
async def test_a_timed_out_start_that_later_fails_gives_its_turn_start_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Prepare: a start_turn send times out, then its delivery fails.
    monkeypatch.setattr(_session_peers, "PEER_TARGET_TIMEOUT_SECONDS", 0.05)
    peers = _SlowToDeliver(fail_first=True)
    starts = [0]
    execute = _executor(tmp_path, peers, turn_starts=starts)
    await execute(_send("first", "Deploy now"))
    held = starts[0]

    # Do
    peers.delivered.set()
    await asyncio.sleep(0.05)
    freed = starts[0]
    retried = await execute(_send("retry", "Deploy now"))

    # Assert: the failed start holds no slot; its retry holds one.
    assert (held, freed) == (1, 0)
    assert isinstance(retried, RustToolSucceededEvent)
    assert starts == [1]


@pytest.mark.asyncio
async def test_a_message_whose_outcome_is_unknown_is_resent_under_its_first_key(
    tmp_path: Path,
) -> None:
    # Prepare: the process holding the target took the send, then never
    # answered.
    class AnswerLost(_FakePeers):
        async def send_to_peer_session(
            self, params: SessionPeerSendParams, *, opening: asyncio.Event | None = None
        ) -> SessionPeerSendResponse:
            self.sends.append(params)
            if len(self.sends) == 1:
                raise SessionPeerError(
                    "The app holding that session did not confirm it.",
                    outcome_unknown=True,
                )
            return SessionPeerSendResponse(
                session_id=params.target_session_id, queued=False
            )

    peers = AnswerLost()
    execute = _executor(tmp_path, peers)
    first = await execute(_send("first", "Deploy now"))

    # Do: the model sends it again, as a new call.
    again = await execute(_send("again", "Deploy now"))

    # Assert: the holder can tell it is the same message.
    assert "same text" in _failure(first)
    assert isinstance(again, RustToolSucceededEvent)
    first_key, again_key = (send.idempotency_key for send in peers.sends)
    assert again_key == first_key


@pytest.mark.asyncio
async def test_a_refused_message_gives_its_turn_start_back(tmp_path: Path) -> None:
    class Refusing(_FakePeers):
        async def send_to_peer_session(
            self, params: SessionPeerSendParams, *, opening: asyncio.Event | None = None
        ) -> SessionPeerSendResponse:
            raise SessionPeerError("The session is busy. Try again.")

    starts = [0]

    refused = await _executor(tmp_path, Refusing(), turn_starts=starts)(
        _send("send", "Deploy now")
    )

    assert "busy" in _failure(refused)
    assert starts == [0]


class _ClearedCaller(_FakePeers):
    """Its server reaches the caller, "me", by its id from before a /clear."""

    async def list_peer_sessions(
        self, params: SessionPeerListParams
    ) -> SessionPeerListResponse:
        listed = await super().list_peer_sessions(params)
        if params.session_ids is None or "me-before" not in params.session_ids:
            return listed
        return listed.model_copy(
            update={
                "not_found": [i for i in listed.not_found if i != "me-before"],
                "caller_ids": ["me-before"],
            }
        )


@pytest.mark.asyncio
async def test_the_caller_s_id_from_before_a_clear_is_the_caller_itself(
    tmp_path: Path,
) -> None:
    peers = _ClearedCaller()
    archived: list[str] = []
    execute = _executor(tmp_path, peers, archive_when_turn_ends=archived.append)

    sent = await execute(_send("send", "Hi"))
    sent_to_self = await execute(
        _call(
            "send-self",
            SEND_TO_SESSION_TOOL_NAME,
            session_id="me-before",
            message="Hi",
            delivery="queue",
        )
    )
    renamed = await execute(
        _call("rename", RENAME_SESSION_TOOL_NAME, session_id="me-before", title="New")
    )
    await execute(
        _call("archive", ARCHIVE_SESSIONS_TOOL_NAME, session_ids=["me-before"])
    )
    listed = await execute(
        _call("list", LIST_SESSIONS_TOOL_NAME, session_ids=["me-before"])
    )

    assert isinstance(sent, RustToolSucceededEvent)
    assert "this session itself" in _failure(sent_to_self)
    assert [send.target_session_id for send in peers.sends] == ["other"]
    assert isinstance(renamed, RustToolSucceededEvent)
    assert [rename.session_id for rename in peers.renames] == ["me"]
    assert archived == ["me"]
    assert isinstance(listed, RustToolSucceededEvent)
    assert (
        SessionPeerListResponse.model_validate(
            listed.result.structured_content
        ).not_found
        == []
    )


@pytest.mark.asyncio
async def test_a_send_waits_for_a_slow_target_past_the_other_requests_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A closed target opens before the message lands, which can take a minute
    or more: the send is never cut, or dropped, at the limit reads have.
    """
    monkeypatch.setattr(_session_peers, "PEER_REQUEST_TIMEOUT_SECONDS", 0.01)

    class SlowToOpen(_FakePeers):
        async def send_to_peer_session(
            self, params: SessionPeerSendParams, *, opening: asyncio.Event | None = None
        ) -> SessionPeerSendResponse:
            await asyncio.sleep(0.2)
            return await super().send_to_peer_session(params)

    peers = SlowToOpen()

    sent = await _executor(tmp_path, peers)(
        _call(
            "send",
            SEND_TO_SESSION_TOOL_NAME,
            session_id="other",
            message="Hi",
            delivery="queue",
        )
    )

    assert isinstance(sent, RustToolSucceededEvent)
    assert [send.text for send in peers.sends] == ["Hi"]
    assert _session_peers.PEER_TARGET_TIMEOUT_SECONDS >= 120
    # A send its target's holder took answers before the tool gives up on it.
    assert HELD_TIMEOUT_S < _session_peers.PEER_TARGET_TIMEOUT_SECONDS


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        (READ_SESSION_TOOL_NAME, {"session_id": "other"}),
        (RENAME_SESSION_TOOL_NAME, {"session_id": "other", "title": "Renamed"}),
        (ARCHIVE_SESSIONS_TOOL_NAME, {"session_ids": ["other"]}),
    ],
)
@pytest.mark.asyncio
async def test_a_request_to_a_session_waits_for_it_past_the_listing_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str, args: dict[str, Any]
) -> None:
    """Its holder answers once the session opens, which can take a minute."""
    monkeypatch.setattr(_session_peers, "PEER_REQUEST_TIMEOUT_SECONDS", 0.01)

    class SlowToOpen(_FakePeers):
        async def read_peer_session(
            self, params: SessionPeerReadParams
        ) -> SessionPeerReadResponse:
            await asyncio.sleep(0.2)
            return await super().read_peer_session(params)

        async def rename_peer_session(
            self, params: SessionPeerRenameParams
        ) -> SessionPeerRenameResponse:
            await asyncio.sleep(0.2)
            return await super().rename_peer_session(params)

        async def archive_peer_sessions(
            self, params: SessionPeerArchiveParams
        ) -> SessionPeerArchiveResponse:
            await asyncio.sleep(0.2)
            return await super().archive_peer_sessions(params)

    answered = await _executor(tmp_path, SlowToOpen())(_call("slow", tool, **args))

    assert isinstance(answered, RustToolSucceededEvent)


@pytest.mark.asyncio
async def test_a_send_whose_sender_cannot_be_read_is_reported_as_not_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(_session_peers, "SENDER_READ_SECONDS", 0.01)

    async def stuck_sender(_caller: str) -> SessionMessageSender:
        await asyncio.Event().wait()
        raise AssertionError

    peers = _FakePeers()
    starts = [0]

    with caplog.at_level(logging.WARNING, logger=_session_peers.__name__):
        refused = await asyncio.wait_for(
            _executor(tmp_path, peers, turn_starts=starts, sender_of=stuck_sender)(
                _call(
                    "send",
                    SEND_TO_SESSION_TOOL_NAME,
                    session_id="other",
                    message="Secret plan",
                    delivery="start_turn",
                )
            ),
            timeout=5,
        )

    assert isinstance(refused, RustToolFailedEvent)
    assert refused.result.error.details == {"reason": "not_delivered_in_time"}
    assert peers.sends == []
    assert starts == [0]
    logged = _timeout_logged(caplog)
    for field in (
        "tool=send_to_session",
        "step=read_caller",
        "caller=me",
        "targets=other",
        "limit=0.01s",
        "waited=",
    ):
        assert field in logged
    assert "Secret plan" not in logged


@pytest.mark.asyncio
async def test_a_send_that_times_out_resolving_its_target_logs_the_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(_session_peers, "PEER_REQUEST_TIMEOUT_SECONDS", 0.01)

    class SlowToList(_FakePeers):
        async def list_peer_sessions(
            self, params: SessionPeerListParams
        ) -> SessionPeerListResponse:
            await asyncio.Event().wait()
            raise AssertionError

    with caplog.at_level(logging.WARNING, logger=_session_peers.__name__):
        failed = await _executor(tmp_path, SlowToList())(
            _call(
                "send",
                SEND_TO_SESSION_TOOL_NAME,
                session_id="other",
                message="Secret plan",
                delivery="start_turn",
            )
        )

    assert _failure(failed) == "No answer came in time. Try again."
    logged = _timeout_logged(caplog)
    for field in (
        "tool=send_to_session",
        "step=client_answer",
        "request=list_peer_sessions",
        "caller=me",
        "targets=other",
        "limit=0.01s",
    ):
        assert field in logged
    assert "Secret plan" not in logged


@pytest.mark.asyncio
async def test_an_unconfirmed_archive_logs_its_sessions_and_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(_session_peers, "PEER_TARGET_TIMEOUT_SECONDS", 0.01)

    class SlowToArchive(_FakePeers):
        async def archive_peer_sessions(
            self, params: SessionPeerArchiveParams
        ) -> SessionPeerArchiveResponse:
            await asyncio.Event().wait()
            raise AssertionError

    with caplog.at_level(logging.WARNING, logger=_session_peers.__name__):
        failed = await _executor(tmp_path, SlowToArchive())(
            _call("archive", ARCHIVE_SESSIONS_TOOL_NAME, session_ids=["other"])
        )

    assert "some sessions may have been archived" in _failure(failed)
    logged = _timeout_logged(caplog)
    for field in (
        "tool=archive_sessions",
        "request=archive_peer_sessions",
        "targets=other",
        "limit=0.01s",
    ):
        assert field in logged


@pytest.mark.asyncio
async def test_a_client_refusal_reaches_the_model(tmp_path: Path) -> None:
    class Refusing(_FakePeers):
        async def read_peer_session(
            self, params: SessionPeerReadParams
        ) -> SessionPeerReadResponse:
            raise SessionPeerError("No session other in this project")

    refused = await _executor(tmp_path, Refusing())(
        _call("read", READ_SESSION_TOOL_NAME, session_id="other")
    )

    assert _failure(refused) == "No session other in this project"


@pytest.mark.asyncio
async def test_peer_tools_are_unavailable_without_a_client_that_hosts_peers(
    tmp_path: Path,
) -> None:
    execute = provided_tool_executor_factory(
        VibeProvidedTools().runner_factory(
            tmp_path, max_todos=lambda: 10, session_hosts=NO_SESSION_HOSTS
        )
    )("me")

    refused = await execute(_call("list", LIST_SESSIONS_TOOL_NAME))

    assert "not reachable" in _failure(refused)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_name", "decision"),
    [
        (LIST_SESSIONS_TOOL_NAME, "allow"),
        (READ_SESSION_TOOL_NAME, "allow"),
        (RENAME_SESSION_TOOL_NAME, "allow"),
        (SEND_TO_SESSION_TOOL_NAME, "ask"),
        (ARCHIVE_SESSIONS_TOOL_NAME, "ask"),
        (RESTORE_SESSIONS_TOOL_NAME, "ask"),
        (MARK_SESSIONS_SEEN_TOOL_NAME, "allow"),
        (PIN_SESSIONS_TOOL_NAME, "allow"),
    ],
)
async def test_peer_tools_default_permissions_and_session_overrides(
    tmp_path: Path, tool_name: str, decision: str
) -> None:
    orchestrator = FakeConfigOrchestrator(build_test_vibe_config())
    store = PermissionStore()
    manager = ToolManager(
        lambda: orchestrator.config,
        defer_mcp=True,
        cwd=tmp_path,
        harness_files=HarnessFilesManager().for_session(tmp_path),
        permission_getter=store.get_tool_permission,
    )
    resolver = UnifiedPermissionResolver(manager, store, orchestrator)
    resolver.provided_names.register(VIBE_TOOL_GROUP, VIBE_PROVIDED_TOOL_NAMES)

    outcome = await resolver.resolve(f"{VIBE_TOOL_GROUP}.{tool_name}", {})
    assert outcome.decision == decision

    store.set_tool_permission(tool_name, ToolPermission.ALWAYS)
    outcome = await resolver.resolve(f"{VIBE_TOOL_GROUP}.{tool_name}", {})
    assert outcome.decision == "allow"

    store.set_tool_permission(tool_name, ToolPermission.NEVER)
    outcome = await resolver.resolve(f"{VIBE_TOOL_GROUP}.{tool_name}", {})
    assert outcome.decision == "deny"


@pytest.mark.asyncio
async def test_a_vibebot_session_names_the_bots_threads_by_handle(
    tmp_path: Path,
) -> None:
    """VIB2-163: a session Vibebot started reaches the bot's threads, not this
    project's sessions: its bot resolves the name, as `send_message.to`.
    """
    starter = "vibebot:vibe-bot--u1--default:local_cb-1"
    peers = _FakePeers()
    execute = _executor(tmp_path, peers, started_by=starter, session_hosts=_BOT_HOSTS)

    sent = await execute(
        _call(
            "send",
            SEND_TO_SESSION_TOOL_NAME,
            session_id="fix-login",
            message="Is the fix pushed?",
            delivery="queue",
        )
    )

    assert isinstance(sent, RustToolSucceededEvent)
    [send] = peers.sends
    assert isinstance(send, HostedSendParams)
    assert send.target_session_id == starter and send.to == "fix-login"
    assert send.delivery == "queue" and peers.resolves == 0


@pytest.mark.asyncio
async def test_a_vibebot_session_owing_its_bot_a_reply_still_asks_it(
    tmp_path: Path,
) -> None:
    """A question back to the bot mid-turn reaches it: the bot's threads talk
    through its workflow, which an owed reply does not stand in for.
    """
    starter = "vibebot:vibe-bot--u1--default:local_cb-1"
    peers = _FakePeers()
    execute = _executor(
        tmp_path,
        peers,
        started_by=starter,
        owes_reply_to=frozenset({starter}),
        session_hosts=_BOT_HOSTS,
    )

    sent = await execute(
        _call(
            "send",
            SEND_TO_SESSION_TOOL_NAME,
            message="Which branch?",
            delivery="start_turn",
        )
    )

    assert isinstance(sent, RustToolSucceededEvent)
    assert [(send.target_session_id, send.report) for send in peers.sends] == [
        (starter, False)
    ]


@pytest.mark.asyncio
async def test_a_vibebot_session_answering_the_starter_id_asks_the_thread_it_works_for(
    tmp_path: Path,
) -> None:
    """Benjamin's review: the bot's messages arrive under the starter's id, so
    replying to it is natural; it reaches the thread it works for.
    """
    starter = "vibebot:vibe-bot--u1--default:local_cb-1"
    peers = _FakePeers()
    execute = _executor(tmp_path, peers, started_by=starter, session_hosts=_BOT_HOSTS)

    await execute(
        _call(
            "send",
            SEND_TO_SESSION_TOOL_NAME,
            session_id=starter,
            message="Which policies?",
            delivery="start_turn",
        )
    )

    [send] = peers.sends
    assert isinstance(send, HostedSendParams)
    assert send.target_session_id == starter and send.to is None


def test_rename_tool_filters_apply_after_capability_gating() -> None:
    def names(**filters) -> set[str]:
        return {
            tool.name
            for group in vibe_tool_groups(
                {"bash"}, session_peers=True, session_peer_rename=True, **filters
            )
            for tool in group.tools
        }

    assert RENAME_SESSION_TOOL_NAME in names(enabled_tools=["rename_*"])
    assert RENAME_SESSION_TOOL_NAME not in names(enabled_tools=["read_session"])
    assert RENAME_SESSION_TOOL_NAME not in names(disabled_tools=["rename_*"])
    assert RENAME_SESSION_TOOL_NAME not in names(
        enabled_tools=["rename_*"], disabled_tools=[RENAME_SESSION_TOOL_NAME]
    )
    assert not any(
        tool.name == RENAME_SESSION_TOOL_NAME
        for group in vibe_tool_groups({"bash"}, session_peer_rename=True)
        for tool in group.tools
    )


def test_rename_session_description_tells_the_model_to_rename_only_when_asked() -> None:
    tool = next(
        tool
        for group in vibe_tool_groups(
            {"bash"}, session_peers=True, session_peer_rename=True
        )
        for tool in group.tools
        if tool.name == RENAME_SESSION_TOOL_NAME
    )

    assert "only when" in tool.description.lower()
    assert "automatically" in tool.description.lower()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reference", [_PARENT_ID, "c07d9946", "Find articles", " find ARTICLES "]
)
async def test_rename_resolves_references_and_returns_the_clients_title(
    tmp_path: Path, reference: str
) -> None:
    class CanonicalTitle(_FakePeers):
        async def rename_peer_session(
            self, params: SessionPeerRenameParams
        ) -> SessionPeerRenameResponse:
            self.renames.append(params)
            return SessionPeerRenameResponse(
                session_id=params.session_id, title="Authoritative title"
            )

    peers = CanonicalTitle(_PROJECT)
    result = await _executor(tmp_path, peers)(
        _call(
            "rename",
            RENAME_SESSION_TOOL_NAME,
            session_id=reference,
            title=" New title ",
        )
    )
    assert isinstance(result, RustToolSucceededEvent)
    assert peers.renames == [
        SessionPeerRenameParams(session_id=_PARENT_ID, title="New title")
    ]
    answer = SessionPeerRenameResponse.model_validate(result.result.structured_content)
    assert answer.session_id == _PARENT_ID
    assert answer.title == "Authoritative title" and answer.url is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status", ["working", "idle", "waiting_for_user", "failed", "archived"]
)
async def test_rename_can_manage_any_peer_without_starting_work(
    tmp_path: Path, status: PeerSessionStatus
) -> None:
    peers = _FakePeers([PeerSessionSummary(session_id="other", status=status)])
    starts = [MAX_TURN_STARTED_SESSIONS]
    result = await _executor(
        tmp_path, peers, hops=MAX_SESSION_HOPS, started_by="parent", turn_starts=starts
    )(
        _call(
            "rename",
            RENAME_SESSION_TOOL_NAME,
            session_id="other",
            title="Descriptive title",
        )
    )
    assert isinstance(result, RustToolSucceededEvent)
    assert peers.renames == [
        SessionPeerRenameParams(session_id="other", title="Descriptive title")
    ]
    assert starts == [MAX_TURN_STARTED_SESSIONS]
    assert peers.sends == []


@pytest.mark.asyncio
@pytest.mark.parametrize("reference", [{}, {"session_id": " me "}])
async def test_rename_renames_this_session_without_resolving_it(
    tmp_path: Path, reference: dict[str, JsonValue]
) -> None:
    peers = _FakePeers(_PROJECT)
    result = await _executor(tmp_path, peers)(
        _call("rename", RENAME_SESSION_TOOL_NAME, title="👀 New title", **reference)
    )
    assert isinstance(result, RustToolSucceededEvent)
    assert peers.renames == [
        SessionPeerRenameParams(session_id="me", title="👀 New title")
    ]
    assert peers.resolves == 0


@pytest.mark.asyncio
async def test_rename_answers_a_self_rename_with_this_sessions_own_id(
    tmp_path: Path,
) -> None:
    class ClearedWhileOpen(_FakePeers):
        async def rename_peer_session(
            self, params: SessionPeerRenameParams
        ) -> SessionPeerRenameResponse:
            self.renames.append(params)
            return SessionPeerRenameResponse(
                session_id="code-id-of-me", title=params.title, url="/code/me"
            )

    peers = ClearedWhileOpen(_PROJECT)
    execute = _executor(tmp_path, peers)
    first = await execute(
        _call("rename", RENAME_SESSION_TOOL_NAME, title="👀 New title")
    )
    assert isinstance(first, RustToolSucceededEvent)
    answer = SessionPeerRenameResponse.model_validate(first.result.structured_content)
    assert answer.session_id == "me"

    second = await execute(
        _call(
            "rename",
            RENAME_SESSION_TOOL_NAME,
            session_id=answer.session_id,
            title="New title",
        )
    )

    assert isinstance(second, RustToolSucceededEvent)
    assert [rename.session_id for rename in peers.renames] == ["me", "me"]


@pytest.mark.asyncio
async def test_rename_refuses_a_subagent_renaming_itself(tmp_path: Path) -> None:
    async def runs_under_root(_session_id: str) -> SessionMessageSender:
        return SessionMessageSender(session_id="root", title="Root")

    peers = _FakePeers(_PROJECT)
    result = await _executor(tmp_path, peers, sender_of=runs_under_root)(
        _call("rename", RENAME_SESSION_TOOL_NAME, title="👀 New title")
    )

    assert "subagent cannot rename itself" in _failure(result)
    assert peers.renames == []


@pytest.mark.asyncio
async def test_rename_refuses_a_self_rename_whose_caller_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_session_peers, "SENDER_READ_SECONDS", 0.01)

    async def stuck_sender(_caller: str) -> SessionMessageSender:
        await asyncio.Event().wait()
        raise AssertionError

    peers = _FakePeers(_PROJECT)
    result = await asyncio.wait_for(
        _executor(tmp_path, peers, sender_of=stuck_sender)(
            _call("rename", RENAME_SESSION_TOOL_NAME, title="👀 New title")
        ),
        timeout=5,
    )

    assert "could not be read in time" in _failure(result)
    assert peers.renames == []


@pytest.mark.asyncio
async def test_rename_finds_a_full_id_outside_the_resolver_pages(
    tmp_path: Path,
) -> None:
    peers = _FakePeers(_PROJECT)
    far = "0f0f0f0f-0000-4000-8000-00000000beef"
    peers.unlisted = [PeerSessionSummary(session_id=far, status="archived")]
    result = await _executor(tmp_path, peers)(
        _call("rename", RENAME_SESSION_TOOL_NAME, session_id=far, title="New title")
    )
    assert isinstance(result, RustToolSucceededEvent)
    assert peers.renames[0].session_id == far


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reference", "error"),
    [("c07d9946", "names 2 sessions"), ("missing", "list_sessions")],
)
async def test_rename_rejects_unknown_and_ambiguous_references(
    tmp_path: Path, reference: str, error: str
) -> None:
    peers = _FakePeers([
        PeerSessionSummary(session_id=_PARENT_ID, title="First", status="idle"),
        PeerSessionSummary(
            session_id="c07d9946-0000-4000-8000-00000000beef",
            title="Second",
            status="idle",
        ),
    ])
    result = await _executor(tmp_path, peers)(
        _call(
            "rename", RENAME_SESSION_TOOL_NAME, session_id=reference, title="New title"
        )
    )
    assert error in _failure(result)
    assert peers.renames == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "title", ["", " \t\n ", "\ufeff", "x" * 256, "😀" * 128, 12, None]
)
async def test_rename_validates_titles_before_any_client_request(
    tmp_path: Path, title: JsonValue
) -> None:
    peers = _FakePeers()
    result = await _executor(tmp_path, peers)(
        _call("rename", RENAME_SESSION_TOOL_NAME, session_id="other", title=title)
    )
    assert "title" in _failure(result)
    assert peers.resolves == 0 and peers.renames == []


@pytest.mark.asyncio
@pytest.mark.parametrize("title", ["é" * 255, "😀" * 127 + "a"])
async def test_rename_validates_length_after_trimming(
    tmp_path: Path, title: str
) -> None:
    peers = _FakePeers()
    result = await _executor(tmp_path, peers)(
        _call(
            "rename",
            RENAME_SESSION_TOOL_NAME,
            session_id="other",
            title=f" \t\ufeff{title}\ufeff\n ",
        )
    )
    assert isinstance(result, RustToolSucceededEvent)
    assert peers.renames[0].title == title


@pytest.mark.asyncio
async def test_an_unconfirmed_rename_is_reported_as_possibly_applied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    peers = _FakePeers()
    peers.hang = True
    monkeypatch.setattr(_session_peers, "PEER_TARGET_TIMEOUT_SECONDS", 0.01)
    with caplog.at_level(logging.WARNING, logger=_session_peers.__name__):
        result = await _executor(tmp_path, peers)(
            _call(
                "rename",
                RENAME_SESSION_TOOL_NAME,
                session_id="other",
                title="New title",
            )
        )
    assert _failure(result) == (
        "The rename was not confirmed in time; it may have been applied."
    )
    assert len(peers.renames) == 1
    logged = _timeout_logged(caplog)
    for field in (
        "tool=rename_session",
        "step=client_answer",
        "request=rename_peer_session",
        "caller=me",
        "targets=other",
        "limit=0.01s",
        "waited=",
    ):
        assert field in logged
    assert "New title" not in logged


@pytest.mark.asyncio
async def test_a_rename_refusal_reaches_the_model(tmp_path: Path) -> None:
    class Refusing(_FakePeers):
        async def rename_peer_session(
            self, params: SessionPeerRenameParams
        ) -> SessionPeerRenameResponse:
            raise SessionPeerError("The session no longer belongs to this project")

    result = await _executor(tmp_path, Refusing())(
        _call("rename", RENAME_SESSION_TOOL_NAME, session_id="other", title="New title")
    )
    assert _failure(result) == "The session no longer belongs to this project"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("hosts_peers", "can_rename"), [(False, True), (True, False), (True, True)]
)
async def test_runtime_derivation_gates_peer_rename_on_client_capabilities(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    hosts_peers: bool,
    can_rename: bool,
) -> None:
    from tests.stubs.app_server import FakeSessionBackendServices
    from vibe.app_server import _runtime
    from vibe.app_server._unified_harness_backend_adapter import UnifiedSessionSettings
    from vibe.app_server.host import SessionOptions

    class Services(FakeSessionBackendServices):
        def client_capabilities(self) -> ClientCapabilities:
            return ClientCapabilities(
                session_peers=hosts_peers, session_peer_rename=can_rename
            )

    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    services = Services()
    process = _runtime.HarnessProcess(services=process_services)
    try:
        context = await process.build_unified_session_context(
            SessionOptions(cwd=str(tmp_path)),
            session_peers=_runtime.session_peers_for(services),
        )
        derived = context.derive(UnifiedSessionSettings())
        names = {
            tool.name
            for group in derived.app_server_tool_groups
            for tool in group.tools
        }
        assert (RENAME_SESSION_TOOL_NAME in names) is (hosts_peers and can_rename)
    finally:
        await process.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", ["ask", "accept-edits"])
@pytest.mark.parametrize(
    ("permission", "prompted", "renamed"),
    [(None, False, True), ("ask", True, True), ("never", False, False)],
)
async def test_peer_rename_execution_honors_default_and_explicit_permissions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config_dir: Path,
    process_services: ProcessServices,
    policy: str,
    permission: str | None,
    prompted: bool,
    renamed: bool,
) -> None:
    from mistralai_vibe_local_harness.vibe._local_actions import (
        ApprovalGrant,
        build_local_action_executor,
    )
    from vibe.app_server import _runtime
    from vibe.app_server._unified_harness_backend_adapter import UnifiedSessionSettings
    from vibe.app_server.host import SessionOptions

    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    if permission is not None:
        config_file = config_dir / "config.toml"
        config = tomllib.loads(config_file.read_text(encoding="utf-8"))
        config.setdefault("tools", {})[RENAME_SESSION_TOOL_NAME] = {
            "permission": permission
        }
        config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    peers = _FakePeers()
    prompts = []

    async def request_approval(
        action, _reason, _required, *, can_remember=True, gate="ask"
    ):
        prompts.append(action)
        return ApprovalGrant.ONCE

    process = _runtime.HarnessProcess(services=process_services)
    try:
        context = await process.build_unified_session_context(
            SessionOptions(cwd=str(tmp_path), approval_policy=policy),
            session_peers=peers,
        )
        context.provided_names.register(VIBE_TOOL_GROUP, VIBE_PROVIDED_TOOL_NAMES)
        derived = context.derive(UnifiedSessionSettings())
        assert derived.runtime.active_approval_policy.name == policy
        assert derived.adapter_config.provided_tool_mode == "ask"
        execute = build_local_action_executor(
            derived.adapter_config,
            request_approval=request_approval,
            provided_tool_executor=_executor(tmp_path, peers),
            provided_tool_modes={VIBE_TOOL_GROUP: VIBE_PROVIDED_TOOL_MODES},
        )

        result = await execute(
            _call(
                "rename",
                RENAME_SESSION_TOOL_NAME,
                session_id="other",
                title="Short title",
            )
        )

        assert bool(prompts) is prompted
        assert bool(peers.renames) is renamed
        if renamed:
            assert isinstance(result, RustToolSucceededEvent)
            assert peers.renames == [
                SessionPeerRenameParams(session_id="other", title="Short title")
            ]
        else:
            assert isinstance(result, RustToolFailedEvent)
            assert result.result.error.code == "tool_denied"
    finally:
        await process.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("reference", [{}, {"session_ids": [" me "]}])
async def test_pin_pins_this_session_without_resolving_it(
    tmp_path: Path, reference: dict[str, JsonValue]
) -> None:
    peers = _FakePeers(_PROJECT)
    result = await _executor(tmp_path, peers)(
        _call("pin", PIN_SESSIONS_TOOL_NAME, pinned=True, **reference)
    )
    assert isinstance(result, RustToolSucceededEvent)
    assert peers.pins == [SessionPeerPinParams(session_ids=["me"], pinned=True)]
    assert peers.resolves == 0
    answer = SessionPeerPinResponse.model_validate(result.result.structured_content)
    assert answer.sessions[0].pinned_at is not None


@pytest.mark.asyncio
async def test_pin_unpins_this_session_and_peers_in_one_request(tmp_path: Path) -> None:
    peers = _FakePeers(_PROJECT)
    result = await _executor(tmp_path, peers)(
        _call(
            "unpin",
            PIN_SESSIONS_TOOL_NAME,
            pinned=False,
            session_ids=["Find articles", "me", "missing", _PARENT_ID[:8]],
        )
    )
    assert isinstance(result, RustToolSucceededEvent)
    assert peers.pins == [
        SessionPeerPinParams(session_ids=["me", _PARENT_ID], pinned=False)
    ]
    answer = SessionPeerPinResponse.model_validate(result.result.structured_content)
    assert [session.session_id for session in answer.sessions] == ["me", _PARENT_ID]
    assert all(session.pinned_at is None for session in answer.sessions)
    assert [failure.session_id for failure in answer.failed] == ["missing"]


@pytest.mark.asyncio
async def test_pin_reports_unresolved_references_without_asking_the_client(
    tmp_path: Path,
) -> None:
    peers = _FakePeers(_PROJECT)
    result = await _executor(tmp_path, peers)(
        _call("pin", PIN_SESSIONS_TOOL_NAME, pinned=True, session_ids=["missing"])
    )
    assert isinstance(result, RustToolSucceededEvent)
    assert peers.pins == []
    answer = SessionPeerPinResponse.model_validate(result.result.structured_content)
    assert answer.sessions == []
    assert "list_sessions" in answer.failed[0].error


@pytest.mark.asyncio
async def test_pin_refuses_a_subagent_pinning_itself(tmp_path: Path) -> None:
    async def runs_under_root(_session_id: str) -> SessionMessageSender:
        return SessionMessageSender(session_id="root", title="Root")

    peers = _FakePeers(_PROJECT)
    result = await _executor(tmp_path, peers, sender_of=runs_under_root)(
        _call("pin", PIN_SESSIONS_TOOL_NAME, pinned=True)
    )

    assert isinstance(result, RustToolSucceededEvent)
    answer = SessionPeerPinResponse.model_validate(result.result.structured_content)
    assert answer.sessions == []
    assert "subagent cannot pin itself" in answer.failed[0].error
    assert peers.pins == []


@pytest.mark.asyncio
async def test_pin_still_pins_the_others_a_subagent_names_with_itself(
    tmp_path: Path,
) -> None:
    async def runs_under_root(_session_id: str) -> SessionMessageSender:
        return SessionMessageSender(session_id="root", title="Root")

    peers = _FakePeers(_PROJECT)
    result = await _executor(tmp_path, peers, sender_of=runs_under_root)(
        _call(
            "pin", PIN_SESSIONS_TOOL_NAME, pinned=True, session_ids=["me", _PARENT_ID]
        )
    )

    assert isinstance(result, RustToolSucceededEvent)
    assert peers.pins == [SessionPeerPinParams(session_ids=[_PARENT_ID], pinned=True)]
    answer = SessionPeerPinResponse.model_validate(result.result.structured_content)
    assert [failure.session_id for failure in answer.failed] == ["me"]


@pytest.mark.asyncio
async def test_a_subagent_can_pin_other_sessions(tmp_path: Path) -> None:
    async def runs_under_root(_session_id: str) -> SessionMessageSender:
        return SessionMessageSender(session_id="root", title="Root")

    peers = _FakePeers(_PROJECT)
    result = await _executor(tmp_path, peers, sender_of=runs_under_root)(
        _call("pin", PIN_SESSIONS_TOOL_NAME, pinned=True, session_ids=[_PARENT_ID])
    )

    assert isinstance(result, RustToolSucceededEvent)
    assert peers.pins == [SessionPeerPinParams(session_ids=[_PARENT_ID], pinned=True)]


def test_a_listed_session_says_when_it_is_pinned() -> None:
    assert PeerSessionSummary(
        session_id="other", status="idle", pinned_at="2026-11-27T11:00:00.000Z"
    ).model_dump(mode="json", by_alias=False) == {
        "session_id": "other",
        "status": "idle",
        "pinned_at": "2026-11-27T11:00:00.000Z",
    }


@pytest.mark.asyncio
async def test_an_id_the_server_answers_as_another_session_is_still_known(
    tmp_path: Path,
) -> None:
    """A /clear continued ``old`` in ``other``: the server resolves the id."""

    class Cleared(_FakePeers):
        async def list_peer_sessions(
            self, params: SessionPeerListParams
        ) -> SessionPeerListResponse:
            if params.session_ids == ["old"]:
                return SessionPeerListResponse(
                    sessions=[PeerSessionSummary(session_id="other", status="idle")]
                )
            return await super().list_peer_sessions(params)

    peers = Cleared()

    sent = await _executor(tmp_path, peers)(
        _call(
            "send",
            SEND_TO_SESSION_TOOL_NAME,
            session_id="old",
            message="Hi",
            delivery="queue",
        )
    )

    assert isinstance(sent, RustToolSucceededEvent)
    assert [send.target_session_id for send in peers.sends] == ["old"]


@pytest.mark.asyncio
async def test_a_cleared_starter_and_child_keep_their_relation(tmp_path: Path) -> None:
    """A /clear continued the starter and a started session in new ones: the
    listing shows those, still marked.
    """

    class Cleared(_FakePeers):
        async def list_peer_sessions(
            self, params: SessionPeerListParams
        ) -> SessionPeerListResponse:
            renamed = {"old-parent": "parent"}
            if params.session_ids is not None and set(params.session_ids) <= set(
                renamed
            ):
                return _asked([renamed[i] for i in params.session_ids], self.sessions)
            return await super().list_peer_sessions(params)

    peers = Cleared([
        PeerSessionSummary(session_id="parent", status="working"),
        # A /clear carries the link to its starter into the new conversation.
        PeerSessionSummary(
            session_id="child", status="idle", started_by_session_id="me"
        ),
    ])
    peers.list_all = True

    listed = await _executor(tmp_path, peers, started_by="old-parent")(
        _call("list", LIST_SESSIONS_TOOL_NAME)
    )

    assert isinstance(listed, RustToolSucceededEvent)
    assert {
        session.session_id: session.relation
        for session in SessionPeerListResponse.model_validate(
            listed.result.structured_content
        ).sessions
    } == {"parent": "started_you", "child": "started_by_you"}


@pytest.mark.asyncio
async def test_a_user_writing_during_the_pace_resets_the_hops_the_send_carries(
    tmp_path: Path,
) -> None:
    time = FakeHopTime()
    hops = [MAX_SESSION_HOPS]

    async def sleep(seconds: float) -> None:
        hops[0] = 0
        await time.sleep(seconds)

    pacer = HopPacer(clock=time.clock, sleep=sleep)
    pacer.arrived(MAX_SESSION_HOPS)
    peers = _FakePeers()

    async def fix_ci(caller: str) -> SessionMessageSender:
        return SessionMessageSender(session_id=caller)

    execute = provided_tool_executor_factory(
        VibeProvidedTools().runner_factory(
            tmp_path,
            max_todos=lambda: 10,
            session_peers=peers,
            hops_of=lambda _session_id: hops[0],
            pace_hops=lambda _session_id: pacer.wait(),
            sender_of=fix_ci,
            starter_of=lambda _session_id: None,
            session_hosts=NO_SESSION_HOSTS,
        )
    )("me")

    sent = await execute(_send_call("send"))

    assert isinstance(sent, RustToolSucceededEvent)
    assert [send.hops for send in peers.sends] == [1]


def _failed_delivery() -> asyncio.Future[Any]:
    delivery: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
    delivery.set_exception(RuntimeError("ack lost"))
    delivery.exception()
    return delivery


def _unconfirmed_record(
    delivery: asyncio.Future[Any], *, key: str, expires: float
) -> _session_peers._UnconfirmedSend:
    return _session_peers._UnconfirmedSend(key=key, delivery=delivery, expires=expires)


@pytest.mark.asyncio
async def test_a_retry_waiting_out_the_pace_keeps_the_key_of_its_failed_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A send at the hop cap whose first delivery failed, its
    record due to expire 10 s from now, and a pace of 30 s.
    *Do*: The model sends the same text again.
    *Assert*: The record expires during the wait, yet the one message goes
    out under the failed delivery's key, so the target drops a duplicate.
    """
    time = FakeHopTime()
    monkeypatch.setattr(_session_peers, "time", SimpleNamespace(monotonic=time.clock))
    pacer = time.pacer()
    pacer.arrived(MAX_SESSION_HOPS)
    sending = ("me", "other", "start_turn", "Same text")
    _session_peers._unconfirmed_sends[sending] = _unconfirmed_record(
        _failed_delivery(), key="prior-key", expires=time.now + 10
    )
    peers = _FakePeers()

    try:
        sent = await _executor(tmp_path, peers, hops=MAX_SESSION_HOPS, pacer=pacer)(
            _send_call("again", message="Same text")
        )
    finally:
        _session_peers._unconfirmed_sends.pop(sending, None)  # type: ignore[call-overload]

    assert isinstance(sent, RustToolSucceededEvent)
    assert time.sleeps == [HOP_PACE_SECONDS]
    assert [send.idempotency_key for send in peers.sends] == ["prior-key"]


@pytest.mark.asyncio
async def test_a_resend_joins_its_pending_delivery_without_waiting_out_the_pace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pending delivery whose record would expire within the pace is joined
    at once: the confirmation does not wait for the pace.
    """
    time = FakeHopTime()
    monkeypatch.setattr(_session_peers, "time", SimpleNamespace(monotonic=time.clock))
    pacer = time.pacer()
    pacer.arrived(MAX_SESSION_HOPS)
    delivery: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
    delivery.set_result(SessionPeerSendResponse(session_id="other", queued=False))
    sending = ("me", "other", "start_turn", "Same text")
    _session_peers._unconfirmed_sends[sending] = _unconfirmed_record(
        delivery, key="pending", expires=time.now + 10
    )
    peers = _FakePeers()

    try:
        sent = await _executor(tmp_path, peers, hops=MAX_SESSION_HOPS, pacer=pacer)(
            _send_call("again", message="Same text")
        )
    finally:
        _session_peers._unconfirmed_sends.pop(sending, None)  # type: ignore[call-overload]

    assert isinstance(sent, RustToolSucceededEvent)
    assert time.sleeps == [] and peers.sends == []


@pytest.mark.asyncio
async def test_a_slot_opening_while_the_target_resolves_still_waits_for_the_pace(
    tmp_path: Path,
) -> None:
    """*Prepare*: A turn at the hop cap with its turn cap full, and a target
    that takes a moment to resolve.
    *Do*: A slot frees while the target resolves.
    *Assert*: The send is admitted then and waits for the pace first.
    """
    time = FakeHopTime()
    pacer = time.pacer()
    pacer.arrived(MAX_SESSION_HOPS)
    starts = [MAX_TURN_STARTED_SESSIONS]

    class SlotFrees(_FakePeers):
        async def list_peer_sessions(
            self, params: SessionPeerListParams
        ) -> SessionPeerListResponse:
            starts[0] -= 1
            return await super().list_peer_sessions(params)

    peers = SlotFrees()

    sent = await _executor(
        tmp_path, peers, hops=MAX_SESSION_HOPS, pacer=pacer, turn_starts=starts
    )(_send_call("send"))

    assert isinstance(sent, RustToolSucceededEvent)
    assert time.sleeps == [HOP_PACE_SECONDS]
    assert starts == [MAX_TURN_STARTED_SESSIONS]


@pytest.mark.asyncio
async def test_a_send_the_turn_owes_a_reply_for_is_refused_without_waiting(
    tmp_path: Path,
) -> None:
    time = FakeHopTime()
    pacer = time.pacer()
    pacer.arrived(MAX_SESSION_HOPS)
    peers = _FakePeers()

    refused = await _executor(
        tmp_path,
        peers,
        hops=MAX_SESSION_HOPS,
        pacer=pacer,
        owes_reply_to=frozenset({"other"}),
    )(_send_call("send"))

    assert isinstance(refused, RustToolFailedEvent)
    assert refused.result.error.details == {"reason": "reply_pending"}
    assert time.sleeps == [] and peers.sends == []


@pytest.mark.asyncio
async def test_a_user_writing_releases_the_sends_waiting_for_the_pace(
    tmp_path: Path,
) -> None:
    """*Prepare*: A send waiting out the pace at the hop cap.
    *Do*: The user writes to the session, which clears the pace.
    *Assert*: The send goes out at once with the new chain's first hop.
    """
    hops = [MAX_SESSION_HOPS]
    time = FakeHopTime()
    release_sleep = asyncio.Event()

    async def sleep(_seconds: float) -> None:
        await release_sleep.wait()

    pacer = HopPacer(clock=time.clock, sleep=sleep)
    pacer.arrived(MAX_SESSION_HOPS)
    peers = _FakePeers()
    execute = provided_tool_executor_factory(
        VibeProvidedTools().runner_factory(
            tmp_path,
            max_todos=lambda: 10,
            session_peers=peers,
            hops_of=lambda _session_id: hops[0],
            pace_hops=lambda _session_id: pacer.wait(),
            sender_of=None,
            starter_of=lambda _session_id: None,
            session_hosts=NO_SESSION_HOSTS,
        )
    )("me")
    task = asyncio.ensure_future(execute(_send_call("send")))
    await asyncio.sleep(0.01)
    assert peers.sends == []

    hops[0] = 0
    pacer.arrived(0)
    sent = await asyncio.wait_for(task, timeout=1)

    assert isinstance(sent, RustToolSucceededEvent)
    assert [send.hops for send in peers.sends] == [1]
