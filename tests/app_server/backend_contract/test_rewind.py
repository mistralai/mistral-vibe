from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
import json
from pathlib import Path
from typing import Any, Literal

import httpx
import pytest
import respx

from tests.app_server.backend_contract._background_processes import (
    act,
    last_text,
    open_auto_approved_session,
    process_ids,
    process_starting_model,
)
from tests.app_server.backend_contract.conftest import connect_backend_contract_host
from vibe.app_server._process_services import ProcessServices
from vibe.app_server.events import TurnCompleted
from vibe.app_server.models import (
    GoalNoticeDetail,
    PublicCheckpointEntry,
    PublicMessageEntry,
    PublicNoticeEntry,
    PublicTurnStatus,
)
from vibe.app_server.protocol import (
    AppServerResponseError,
    ClientCapabilities,
    ProtocolErrorCode,
    SessionOptions,
)
from vibe.app_server.session import AppServerSession, AppServerTurnError

pytestmark = pytest.mark.both_paths


def _texts(session: AppServerSession) -> list[str]:
    return [
        entry.text for entry in session.history if isinstance(entry, PublicMessageEntry)
    ]


def _user_entry_id(session: AppServerSession, text: str) -> str:
    for entry in session.history:
        if (
            isinstance(entry, PublicMessageEntry)
            and entry.role == "user"
            and entry.text == text
        ):
            return entry.id
    raise AssertionError(f"No user history entry with text {text!r}: {_texts(session)}")


def _last_prompt(route: respx.Route) -> list[str]:
    """The non-system turns of the conversation the last model call was sent."""
    payload = json.loads(route.calls.last.request.content)
    texts: list[str] = []
    for message in payload["messages"]:
        if message["role"] == "system":
            continue
        content = message.get("content")
        if isinstance(content, str):
            texts.append(content)
            continue
        for block in content or []:
            if block.get("type") == "text":
                texts.append(block["text"])
    return texts


@pytest.mark.asyncio
async def test_in_place_rewind_of_the_only_message_returns_it_and_keeps_the_session(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> None:
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("First answer")
    )
    await act(backend_contract_persistent_session, "First", "user-1")
    session_id = backend_contract_persistent_session.session_id
    entry_id = _user_entry_id(backend_contract_persistent_session, "First")

    paths = await backend_contract_persistent_session.resources.sessions.rewind_preview(
        entry_id
    )
    result = await backend_contract_persistent_session.resources.sessions.rewind(
        entry_id, restore_files=False, inplace=True
    )

    assert paths == []
    assert result.message == "First"
    assert result.restore_errors == []
    assert backend_contract_persistent_session.session_id == session_id
    assert result.state.session.id == session_id
    assert _texts(backend_contract_persistent_session) == []


@pytest.mark.asyncio
async def test_in_place_rewind_leaves_the_session_usable_for_the_next_turn(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> None:
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response("First answer"),
            backend_contract_mistral_response("Second answer"),
        ]
    )
    await act(backend_contract_persistent_session, "First", "user-1")
    session_id = backend_contract_persistent_session.session_id

    # A rewind is issued the moment the client sees the turn complete, so the
    # backend must not reject it for a turn that is only still winding down.
    await backend_contract_persistent_session.resources.sessions.rewind(
        _user_entry_id(backend_contract_persistent_session, "First"),
        restore_files=False,
        inplace=True,
    )
    await act(backend_contract_persistent_session, "Second", "user-2")
    result = await backend_contract_persistent_session.resources.sessions.rewind(
        _user_entry_id(backend_contract_persistent_session, "Second"),
        restore_files=False,
        inplace=True,
    )

    assert result.message == "Second"
    assert backend_contract_persistent_session.session_id == session_id
    assert _texts(backend_contract_persistent_session) == []


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_in_place_rewind_past_the_latest_turn_leaves_no_earlier_turn_outcome(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> None:
    # The rewind drops the latest Turn. The failed Turn before it must not
    # come back as the latest Turn: the Session is idle, as a fresh read
    # shows, and the next Turn's updates apply to what the client was given.
    backend_contract_mistral_api.mock(
        side_effect=[
            httpx.Response(400, json={"message": "provider rejected the request"}),
            backend_contract_mistral_response("Second answer"),
            backend_contract_mistral_response("Third answer"),
        ]
    )
    session = backend_contract_persistent_session
    with pytest.raises(AppServerTurnError):
        await act(session, "First", "user-1")
    await act(session, "Second", "user-2")

    result = await session.resources.sessions.rewind(
        "user-2", restore_files=False, inplace=True
    )

    assert result.state.session.status.type == "idle"
    assert result.state.latest_turn is None
    assert session.state.session.status.type == "idle"
    assert session.state.latest_turn is None
    reread = await session.resources.sessions.get_session_history(session.session_id)
    assert [entry.id for entry in reread] == [entry.id for entry in session.history]

    await act(session, "Third", "user-3")

    assert session.state.session.status.type == "idle"
    latest = session.state.latest_turn
    assert latest is not None
    assert latest.status == "completed"
    assert _texts(session) == ["First", "Third", "Third answer"]


@pytest.mark.asyncio
async def test_the_turn_that_replaces_a_rewound_turn_is_answered_by_the_model(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> None:
    # A rewind hands the backend a conversation rebuilt from history, and the
    # turns of a rebuilt conversation are numbered from the beginning again. The
    # turn that takes over a rewound turn's number must still be put to the
    # model rather than answered from what that number once resolved to.
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response("First answer"),
            backend_contract_mistral_response("Second answer"),
            backend_contract_mistral_response("Third answer"),
        ]
    )
    await act(backend_contract_persistent_session, "First", "user-1")
    await act(backend_contract_persistent_session, "Second", "user-2")

    await backend_contract_persistent_session.resources.sessions.rewind(
        _user_entry_id(backend_contract_persistent_session, "Second"),
        restore_files=False,
        inplace=True,
    )
    await act(backend_contract_persistent_session, "Third", "user-3")

    assert _last_prompt(backend_contract_mistral_api) == [
        "First",
        "First answer",
        "Third",
    ]
    assert _texts(backend_contract_persistent_session) == [
        "First",
        "First answer",
        "Third",
        "Third answer",
    ]


@pytest.mark.asyncio
async def test_two_sequential_in_place_rewinds_leave_the_abandoned_turns_behind(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> None:
    # Rewinding twice without a turn in between walks the same numbering back
    # over itself, so the turn resumed from the second rewind lands on a number
    # that two abandoned turns have already used.
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response("First answer"),
            backend_contract_mistral_response("Second answer"),
            backend_contract_mistral_response("Weather answer"),
            backend_contract_mistral_response("Fourth answer"),
        ]
    )
    await act(backend_contract_persistent_session, "First", "user-1")
    await act(backend_contract_persistent_session, "Second", "user-2")
    await act(backend_contract_persistent_session, "Weather", "user-3")

    await backend_contract_persistent_session.resources.sessions.rewind(
        _user_entry_id(backend_contract_persistent_session, "Weather"),
        restore_files=False,
        inplace=True,
    )
    await backend_contract_persistent_session.resources.sessions.rewind(
        _user_entry_id(backend_contract_persistent_session, "Second"),
        restore_files=False,
        inplace=True,
    )
    await act(backend_contract_persistent_session, "Fourth", "user-4")

    assert _last_prompt(backend_contract_mistral_api) == [
        "First",
        "First answer",
        "Fourth",
    ]
    assert _texts(backend_contract_persistent_session) == [
        "First",
        "First answer",
        "Fourth",
        "Fourth answer",
    ]


@pytest.mark.asyncio
async def test_a_turn_kept_by_a_rewind_can_be_rewound_onto_after_the_next_turn(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> None:
    # An in-place rewind rebuilds the conversation from its own transcript, and
    # the turns it keeps go on being published under the ids already recorded
    # for them. Those ids have to survive the rebuild, or the next rewind onto
    # one of the kept turns has nothing left to anchor to.
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response("First answer"),
            backend_contract_mistral_response("Second answer"),
            backend_contract_mistral_response("Third answer"),
            backend_contract_mistral_response("Fourth answer"),
        ]
    )
    await act(backend_contract_persistent_session, "First", "user-1")
    await act(backend_contract_persistent_session, "Second", "user-2")

    await backend_contract_persistent_session.resources.sessions.rewind(
        _user_entry_id(backend_contract_persistent_session, "Second"),
        restore_files=False,
        inplace=True,
    )
    await act(backend_contract_persistent_session, "Third", "user-3")
    result = await backend_contract_persistent_session.resources.sessions.rewind(
        _user_entry_id(backend_contract_persistent_session, "First"),
        restore_files=False,
        inplace=True,
    )
    await act(backend_contract_persistent_session, "Fourth", "user-4")

    assert result.message == "First"
    assert _last_prompt(backend_contract_mistral_api) == ["Fourth"]
    assert _texts(backend_contract_persistent_session) == ["Fourth", "Fourth answer"]


@pytest.mark.asyncio
async def test_a_turn_can_be_rewound_after_an_earlier_turn_was_interrupted(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> None:
    # Interrupting a turn cancels the request that started it, and a rewind
    # needs the session settled enough to be read back from storage. Ending a
    # turn early has to leave it as settled as letting it finish would.
    started = asyncio.Event()
    release = asyncio.Event()
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response("First answer"),
            backend_contract_gated_mistral_response(
                "unreachable", started=started, release=release
            ),
        ]
    )
    await act(backend_contract_persistent_session, "First", "user-1")
    session_id = backend_contract_persistent_session.session_id

    async def consume_turn() -> None:
        await act(backend_contract_persistent_session, "Second", "user-2")

    turn = asyncio.create_task(consume_turn())
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        await backend_contract_persistent_session.interrupt()
        await turn
    finally:
        release.set()
        if not turn.done():
            turn.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await turn

    result = await backend_contract_persistent_session.resources.sessions.rewind(
        _user_entry_id(backend_contract_persistent_session, "First"),
        restore_files=False,
        inplace=True,
    )

    assert result.message == "First"
    assert backend_contract_persistent_session.session_id == session_id
    assert _texts(backend_contract_persistent_session) == []


@pytest.mark.asyncio
async def test_a_turn_can_be_rewound_after_the_session_was_renamed_between_turns(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> None:
    # A title lands once the turn that prompted it is over, the automatic one
    # included. Writing it down must not leave the session looking busy to the
    # rewind that follows.
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("First answer")
    )
    await act(backend_contract_persistent_session, "First", "user-1")
    await backend_contract_persistent_session.resources.sessions.rename("Renamed")

    result = await backend_contract_persistent_session.resources.sessions.rewind(
        _user_entry_id(backend_contract_persistent_session, "First"),
        restore_files=False,
        inplace=True,
    )

    assert result.message == "First"
    assert result.state.session.title == "Renamed"
    assert _texts(backend_contract_persistent_session) == []


@pytest.mark.one_path
@pytest.mark.asyncio
async def test_rewind_rejects_an_entry_that_is_not_a_rewindable_message(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> None:
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("First answer")
    )
    await act(backend_contract_persistent_session, "First", "user-1")

    with pytest.raises(AppServerResponseError) as exc_info:
        await backend_contract_persistent_session.resources.sessions.rewind(
            "missing-entry", restore_files=False, inplace=True
        )

    assert exc_info.value.error.code is ProtocolErrorCode.NOT_FOUND
    assert _texts(backend_contract_persistent_session) == ["First", "First answer"]


@pytest.mark.asyncio
async def test_fork_rewind_attaches_a_truncated_child_and_keeps_the_source_whole(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_session: AppServerSession,
    process_services: ProcessServices,
) -> None:
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response("First answer"),
            backend_contract_mistral_response("Second answer"),
        ]
    )
    await act(backend_contract_persistent_session, "First", "user-1")
    await act(backend_contract_persistent_session, "Second", "user-2")
    source_session_id = backend_contract_persistent_session.session_id
    entry_id = _user_entry_id(backend_contract_persistent_session, "Second")

    result = await backend_contract_persistent_session.resources.sessions.rewind(
        entry_id, restore_files=False, inplace=False
    )

    assert result.message == "Second"
    assert backend_contract_persistent_session.session_id != source_session_id
    assert result.state.session.id == backend_contract_persistent_session.session_id
    assert result.state.session.parent_session_id == source_session_id
    assert _texts(backend_contract_persistent_session) == ["First", "First answer"]

    # The source is no longer attached, so it is read the way a session picker
    # would read it: from storage, once this connection has let go of it.
    await backend_contract_persistent_session.close()
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        source = await connection.host.read_session(source_session_id)
    finally:
        await connection.host.close()

    assert [
        entry.text
        for entry in source.history or []
        if isinstance(entry, PublicMessageEntry)
    ] == ["First", "First answer", "Second", "Second answer"]


@pytest.mark.asyncio
async def test_a_forked_child_can_be_rewound_in_place_onto_an_inherited_turn(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> None:
    # The turns a fork inherits are republished under the child's own entry ids,
    # and those ids are all a second rewind has to work with. The anchor has to
    # resolve against history the child was handed rather than history it
    # recorded itself.
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response("First answer"),
            backend_contract_mistral_response("Second answer"),
            backend_contract_mistral_response("Third answer"),
        ]
    )
    await act(backend_contract_persistent_session, "First", "user-1")
    await act(backend_contract_persistent_session, "Second", "user-2")
    await backend_contract_persistent_session.resources.sessions.rewind(
        _user_entry_id(backend_contract_persistent_session, "Second"),
        restore_files=False,
        inplace=False,
    )
    child_session_id = backend_contract_persistent_session.session_id

    result = await backend_contract_persistent_session.resources.sessions.rewind(
        _user_entry_id(backend_contract_persistent_session, "First"),
        restore_files=False,
        inplace=True,
    )
    await act(backend_contract_persistent_session, "Third", "user-3")

    assert result.message == "First"
    assert backend_contract_persistent_session.session_id == child_session_id
    assert _texts(backend_contract_persistent_session) == ["Third", "Third answer"]


@pytest.mark.asyncio
async def test_a_forked_child_can_be_forked_again_onto_an_inherited_turn(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> None:
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response("First answer"),
            backend_contract_mistral_response("Second answer"),
            backend_contract_mistral_response("Third answer"),
        ]
    )
    await act(backend_contract_persistent_session, "First", "user-1")
    await act(backend_contract_persistent_session, "Second", "user-2")
    await backend_contract_persistent_session.resources.sessions.rewind(
        _user_entry_id(backend_contract_persistent_session, "Second"),
        restore_files=False,
        inplace=False,
    )
    child_session_id = backend_contract_persistent_session.session_id

    result = await backend_contract_persistent_session.resources.sessions.rewind(
        _user_entry_id(backend_contract_persistent_session, "First"),
        restore_files=False,
        inplace=False,
    )
    await act(backend_contract_persistent_session, "Third", "user-3")

    assert result.message == "First"
    assert backend_contract_persistent_session.session_id != child_session_id
    assert result.state.session.parent_session_id == child_session_id
    assert _texts(backend_contract_persistent_session) == ["Third", "Third answer"]


@pytest.mark.asyncio
async def test_fork_rewind_of_the_only_message_yields_an_empty_child(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> None:
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response("First answer"),
            backend_contract_mistral_response("Second answer"),
        ]
    )
    await act(backend_contract_persistent_session, "First", "user-1")
    source_session_id = backend_contract_persistent_session.session_id

    result = await backend_contract_persistent_session.resources.sessions.rewind(
        _user_entry_id(backend_contract_persistent_session, "First"),
        restore_files=False,
        inplace=False,
    )
    await act(backend_contract_persistent_session, "Second", "user-2")

    assert result.message == "First"
    assert backend_contract_persistent_session.session_id != source_session_id
    assert _texts(backend_contract_persistent_session) == ["Second", "Second answer"]


def _write_file_tool_call(
    target: Path, content: str, *, call_id: str = "call_write"
) -> dict[str, Any]:
    """One model write of ``target``, in the backend's own tool vocabulary."""
    name = "write_file"
    path_key = "path"
    return {
        "id": call_id,
        "index": 0,
        "function": {
            "name": name,
            "arguments": json.dumps({path_key: str(target), "content": content}),
        },
    }


def _overwrite_tool_call(target: Path, content: str) -> dict[str, Any]:
    """One model overwrite of ``target``."""
    name = "write_file"
    arguments: dict[str, Any] = {"path": str(target), "content": content}
    return {
        "id": "call_overwrite",
        "index": 0,
        "function": {"name": name, "arguments": json.dumps(arguments)},
    }


@pytest.mark.one_path
@pytest.mark.asyncio
async def test_in_place_rewind_restores_a_file_the_rewound_turn_created(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    tmp_path: Path,
    process_services: ProcessServices,
) -> None:
    target = tmp_path / "created.txt"
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response(
                "", tool_calls=[_write_file_tool_call(target, "created")]
            ),
            backend_contract_mistral_response("Done."),
        ]
    )
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(cwd=str(tmp_path), auto_approve=True),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        session = await connection.host.open_session()
        await act(session, "create the file", "user-1")
        assert target.read_text(encoding="utf-8") == "created"
        entry_id = _user_entry_id(session, "create the file")

        paths = await session.resources.sessions.rewind_preview(entry_id)
        result = await session.resources.sessions.rewind(
            entry_id, restore_files=True, inplace=True
        )

        assert paths == [str(target.resolve())]
        assert result.restored_paths == [str(target.resolve())]
        assert result.restore_errors == []
        assert not target.exists()
    finally:
        await connection.host.close()


@pytest.mark.one_path
@pytest.mark.asyncio
async def test_in_place_rewind_restores_a_file_the_rewound_turn_overwrote(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    tmp_path: Path,
    process_services: ProcessServices,
) -> None:
    target = tmp_path / "config.yaml"
    target.write_text("key: original", encoding="utf-8")
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response(
                "", tool_calls=[_overwrite_tool_call(target, "key: overwritten")]
            ),
            backend_contract_mistral_response("Done."),
        ]
    )
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(cwd=str(tmp_path), auto_approve=True),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        session = await connection.host.open_session()
        await act(session, "overwrite the config", "user-1")
        assert target.read_text(encoding="utf-8") == "key: overwritten"

        changes = await session.resources.sessions.rewind_has_file_changes(
            _user_entry_id(session, "overwrite the config")
        )
        result = await session.resources.sessions.rewind(
            _user_entry_id(session, "overwrite the config"),
            restore_files=True,
            inplace=True,
        )

        assert changes
        assert result.restored_paths == [str(target.resolve())]
        assert target.read_text(encoding="utf-8") == "key: original"
    finally:
        await connection.host.close()


@pytest.mark.one_path
@pytest.mark.asyncio
async def test_a_fork_restores_files_of_the_turns_it_inherited(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    tmp_path: Path,
    process_services: ProcessServices,
) -> None:
    inherited = tmp_path / "inherited.txt"
    rewound = tmp_path / "rewound.txt"
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response(
                "", tool_calls=[_write_file_tool_call(inherited, "first")]
            ),
            backend_contract_mistral_response("Done."),
            backend_contract_mistral_response(
                "",
                tool_calls=[
                    _write_file_tool_call(rewound, "second", call_id="call_second")
                ],
            ),
            backend_contract_mistral_response("Done."),
        ]
    )
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(cwd=str(tmp_path), auto_approve=True),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        session = await connection.host.open_session()
        await act(session, "create the first file", "user-1")
        await act(session, "create the second file", "user-2")
        await session.resources.sessions.rewind(
            _user_entry_id(session, "create the second file"),
            restore_files=False,
            inplace=False,
        )
        entry_id = _user_entry_id(session, "create the first file")

        paths = await session.resources.sessions.rewind_preview(entry_id)
        result = await session.resources.sessions.rewind(
            entry_id, restore_files=True, inplace=True
        )

        assert paths == [str(inherited.resolve())]
        assert result.restored_paths == [str(inherited.resolve())]
        assert not inherited.exists()
        # The fork never recorded the turn it rewound past.
        assert rewound.read_text(encoding="utf-8") == "second"
    finally:
        await connection.host.close()


@pytest.mark.asyncio
async def test_a_turn_after_rewinding_past_a_compaction_is_answered_below_its_message(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> None:
    # The rewind rebuilds the conversation from its compacted transcript. The
    # next answer must not replace one kept from before the compaction.
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response("First answer"),
            backend_contract_mistral_response("Second answer"),
            backend_contract_mistral_response("Third answer"),
            backend_contract_mistral_response("Fourth answer"),
            backend_contract_mistral_response("<summary>Four turns</summary>"),
            backend_contract_mistral_response("Fifth answer"),
            backend_contract_mistral_response("Sixth answer"),
        ]
    )
    for index, prompt in enumerate(("First", "Second", "Third", "Fourth"), start=1):
        await act(backend_contract_persistent_session, prompt, f"user-{index}")
    await backend_contract_persistent_session.compact()
    await act(backend_contract_persistent_session, "Fifth", "user-5")

    await backend_contract_persistent_session.resources.sessions.rewind(
        _user_entry_id(backend_contract_persistent_session, "Fifth"),
        restore_files=False,
        inplace=True,
    )
    await act(backend_contract_persistent_session, "Sixth", "user-6")

    assert _texts(backend_contract_persistent_session) == [
        "First",
        "First answer",
        "Second",
        "Second answer",
        "Third",
        "Third answer",
        "Fourth",
        "Fourth answer",
        "Sixth",
        "Sixth answer",
    ]


def _checkpoint(session: AppServerSession) -> PublicCheckpointEntry:
    checkpoints = [
        entry for entry in session.history if isinstance(entry, PublicCheckpointEntry)
    ]
    assert checkpoints, f"No checkpoint in {session.history}"
    return checkpoints[-1]


@pytest.mark.asyncio
async def test_summarizing_from_a_message_keeps_the_turns_before_it_and_a_summary(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> None:
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response("First answer"),
            backend_contract_mistral_response("Second answer"),
            backend_contract_mistral_response(
                "<summary>Second was explored.</summary>"
            ),
            backend_contract_mistral_response("Third answer"),
        ]
    )
    session = backend_contract_persistent_session
    await act(session, "First", "user-1")
    await act(session, "Second", "user-2")
    session_id = session.session_id
    entry_id = _user_entry_id(session, "Second")

    result = await session.resources.sessions.summarize(entry_id, scope="from_here")

    assert result.summary == "Second was explored."
    assert session.session_id == session_id
    assert _texts(session) == ["First", "First answer"]
    checkpoint = _checkpoint(session)
    assert checkpoint.kind == "summary"
    assert checkpoint.message == "Conversation summarized"
    assert checkpoint.details == {
        "entryId": entry_id,
        "summary": "Second was explored.",
        "scope": "from_here",
    }
    assert session.state.latest_turn is None

    await act(session, "Third", "user-3")

    prompt = _last_prompt(backend_contract_mistral_api)
    assert "First answer" in prompt
    assert "Second answer" not in prompt
    assert any("Second was explored." in text for text in prompt)
    assert not any("previous_user_messages" in text for text in prompt)
    assert _texts(session) == ["First", "First answer", "Third", "Third answer"]


@pytest.mark.asyncio
async def test_a_failed_summary_leaves_the_conversation_whole(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> None:
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response("First answer"),
            backend_contract_mistral_response("Second answer"),
            httpx.Response(400, json={"message": "provider rejected the request"}),
        ]
    )
    session = backend_contract_persistent_session
    await act(session, "First", "user-1")
    await act(session, "Second", "user-2")

    with pytest.raises(AppServerResponseError) as exc_info:
        await session.resources.sessions.summarize(
            _user_entry_id(session, "Second"), scope="from_here"
        )

    assert "Could not summarize the conversation" in exc_info.value.error.message
    assert _texts(session) == ["First", "First answer", "Second", "Second answer"]


@pytest.mark.asyncio
async def test_summarizing_up_to_a_message_keeps_it_after_a_summary_of_what_came_before(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> None:
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response("First answer"),
            backend_contract_mistral_response("Second answer"),
            backend_contract_mistral_response("<summary>First was explored.</summary>"),
            backend_contract_mistral_response("Third answer"),
        ]
    )
    session = backend_contract_persistent_session
    await act(session, "First", "user-1")
    await act(session, "Second", "user-2")

    result = await session.resources.sessions.summarize(
        _user_entry_id(session, "Second"),
        scope="up_to_here",
        extra_instructions="Mention the parser.",
    )

    summary_request = _last_prompt(backend_contract_mistral_api)
    assert any("Mention the parser." in text for text in summary_request)
    assert result.summary == "First was explored."
    assert _texts(session) == ["Second", "Second answer"]
    checkpoint = _checkpoint(session)
    assert session.history[0] == checkpoint
    assert checkpoint.details == {
        "entryId": _user_entry_id(session, "Second"),
        "summary": "First was explored.",
        "scope": "up_to_here",
    }

    await act(session, "Third", "user-3")

    prompt = _last_prompt(backend_contract_mistral_api)
    assert "First answer" not in prompt
    summary_index = next(
        index for index, text in enumerate(prompt) if "First was explored." in text
    )
    assert summary_index < prompt.index("Second answer")
    assert _texts(session) == ["Second", "Second answer", "Third", "Third answer"]


@pytest.mark.asyncio
async def test_a_summary_up_to_a_message_after_a_compaction_carries_the_compacted_context(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> None:
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response("First answer"),
            backend_contract_mistral_response("Second answer"),
            backend_contract_mistral_response(
                "<summary>The tokenizer drops a trailing comma.</summary>"
            ),
            backend_contract_mistral_response("Third answer"),
            backend_contract_mistral_response("<summary>Parser work.</summary>"),
        ]
    )
    session = backend_contract_persistent_session
    await act(session, "First", "user-1")
    await act(session, "Second", "user-2")
    await session.compact()
    await act(session, "Third", "user-3")

    await session.resources.sessions.summarize(
        _user_entry_id(session, "Third"), scope="up_to_here"
    )

    summary_request = _last_prompt(backend_contract_mistral_api)
    assert any(
        "The tokenizer drops a trailing comma." in text for text in summary_request
    )


@pytest.mark.asyncio
async def test_rewind_read_says_whether_conversation_precedes_the_message(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> None:
    backend_contract_mistral_api.mock(
        side_effect=[
            backend_contract_mistral_response("First answer"),
            backend_contract_mistral_response("Second answer"),
        ]
    )
    session = backend_contract_persistent_session
    await act(session, "First", "user-1")
    await act(session, "Second", "user-2")

    first = await session.resources.sessions.rewind_read(
        _user_entry_id(session, "First")
    )
    second = await session.resources.sessions.rewind_read(
        _user_entry_id(session, "Second")
    )

    assert first.has_earlier is False
    assert second.has_earlier is True


@pytest.mark.asyncio
async def test_a_turn_sent_while_summarizing_is_refused_and_the_summary_lands(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> None:
    session = backend_contract_persistent_session
    summary_started = asyncio.Event()
    release_summary = asyncio.Event()
    answers = iter(["First answer", "Second answer"])

    async def respond(request: httpx.Request) -> httpx.Response:
        if b"conversation_transcript" in request.content:
            summary_started.set()
            await release_summary.wait()
            return backend_contract_mistral_response(
                "<summary>Second was explored.</summary>"
            )
        return backend_contract_mistral_response(next(answers))

    backend_contract_mistral_api.mock(side_effect=respond)
    await act(session, "First", "user-1")
    await act(session, "Second", "user-2")

    summarizing = asyncio.create_task(
        session.resources.sessions.summarize(
            _user_entry_id(session, "Second"), scope="from_here"
        )
    )
    await summary_started.wait()
    with pytest.raises(AppServerResponseError) as exc_info:
        await act(session, "Third", "user-3")
    release_summary.set()
    result = await summarizing

    assert exc_info.value.error.code is ProtocolErrorCode.CONFLICT
    assert result.summary == "Second was explored."
    assert _texts(session) == ["First", "First answer"]


@pytest.mark.asyncio
async def test_a_compaction_asked_while_summarizing_is_refused_and_the_summary_lands(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> None:
    session = backend_contract_persistent_session
    summary_started = asyncio.Event()
    release_summary = asyncio.Event()
    answers = iter(["First answer", "Second answer"])

    async def respond(request: httpx.Request) -> httpx.Response:
        if b"conversation_transcript" in request.content:
            summary_started.set()
            await release_summary.wait()
            return backend_contract_mistral_response(
                "<summary>Second was explored.</summary>"
            )
        return backend_contract_mistral_response(next(answers))

    backend_contract_mistral_api.mock(side_effect=respond)
    await act(session, "First", "user-1")
    await act(session, "Second", "user-2")

    summarizing = asyncio.create_task(
        session.resources.sessions.summarize(
            _user_entry_id(session, "Second"), scope="from_here"
        )
    )
    await summary_started.wait()
    with pytest.raises(AppServerResponseError) as exc_info:
        await session.resources.sessions.compact()
    release_summary.set()
    result = await summarizing

    assert exc_info.value.error.code is ProtocolErrorCode.CONFLICT
    assert result.summary == "Second was explored."
    assert _texts(session) == ["First", "First answer"]


@pytest.mark.asyncio
async def test_a_prompt_queued_while_summarizing_runs_after_the_summary(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_session: AppServerSession,
    session_api_path: bool,
) -> None:
    """*Prepare*: A Session summarizing from its second message, the summary's
        model call held.
    *Do*: Queue a prompt, then let the summary finish.
    *Assert*: On the Session API path, where the app server owns the queue, the
        prompt is accepted and its Turn runs after the summary, on the
        summarized history. On the direct path, it is refused as a conflict.
    """
    # Prepare
    session = backend_contract_persistent_session
    summary_started = asyncio.Event()
    release_summary = asyncio.Event()
    answers = iter(["First answer", "Second answer", "Queued answer"])

    async def respond(request: httpx.Request) -> httpx.Response:
        if b"conversation_transcript" in request.content:
            summary_started.set()
            await release_summary.wait()
            return backend_contract_mistral_response(
                "<summary>Second was explored.</summary>"
            )
        return backend_contract_mistral_response(next(answers))

    backend_contract_mistral_api.mock(side_effect=respond)
    await act(session, "First", "user-1")
    await act(session, "Second", "user-2")
    queued_done = asyncio.Event()
    queued_id: list[str] = []

    async def follow() -> None:
        async for event in session.events():
            if (
                isinstance(event, TurnCompleted)
                and event.turn.queue_item_id is not None
                and event.turn.queue_item_id in queued_id
            ):
                queued_done.set()
                return

    following = asyncio.create_task(follow())
    summarizing = asyncio.create_task(
        session.resources.sessions.summarize(
            _user_entry_id(session, "Second"), scope="from_here"
        )
    )
    refused: AppServerResponseError | None = None
    try:
        await asyncio.wait_for(summary_started.wait(), timeout=10)

        # Do
        try:
            queued = await session.enqueue("Then this")
            queued_id.append(queued.id)
        except AppServerResponseError as exc:
            refused = exc
        release_summary.set()
        await asyncio.wait_for(summarizing, timeout=10)
        if refused is None:
            await asyncio.wait_for(queued_done.wait(), timeout=10)
    finally:
        release_summary.set()
        following.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await following
        await asyncio.gather(summarizing, return_exceptions=True)

    # Assert
    if not session_api_path:
        assert refused is not None
        assert refused.error.code is ProtocolErrorCode.CONFLICT
        assert "summary" in refused.error.message
        return
    assert refused is None
    prompt = _last_prompt(backend_contract_mistral_api)
    assert "Second answer" not in prompt
    summary_index = next(
        index for index, text in enumerate(prompt) if "Second was explored." in text
    )
    assert summary_index < prompt.index("Then this")


_REWIND_STOP = "was stopped when the conversation was rewound"


@pytest.mark.asyncio
async def test_rewind_is_refused_while_a_background_process_runs(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_config: None,
    process_services: ProcessServices,
    tmp_path: Path,
) -> None:
    """*Prepare*: A session whose first turn left a background process running.
    *Do*: Rewind to the second message, in place and as a fork.
    *Assert*: Both are refused as a conflict that names the running process.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        side_effect=process_starting_model(
            backend_contract_mistral_response, {"First": "sleep 30"}
        )
    )
    connection, session = await open_auto_approved_session(process_services, tmp_path)
    try:
        await act(session, "First", "user-1")
        await act(session, "Second", "user-2")
        entry_id = _user_entry_id(session, "Second")
        process_id = process_ids(session)["sleep 30"]

        # Do
        refusals: list[AppServerResponseError] = []
        for inplace in (True, False):
            with pytest.raises(AppServerResponseError) as refused:
                await session.resources.sessions.rewind(
                    entry_id, restore_files=False, inplace=inplace
                )
            refusals.append(refused.value)
    finally:
        await session.close()
        await connection.host.close()

    # Assert
    processes = [{"process_id": process_id, "command": "sleep 30"}]
    for refusal in refusals:
        assert refusal.error.code is ProtocolErrorCode.CONFLICT
        assert refusal.error.data == {
            "harnessCode": "background_processes_running",
            "reason": "background_processes_running",
            "details": {
                "reason": "background_processes_running",
                "processes": processes,
            },
        }


@pytest.mark.parametrize("inplace", [True, False], ids=["in-place", "fork"])
@pytest.mark.asyncio
async def test_a_rewind_that_stops_background_processes_tells_the_model_about_kept_starts(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_config: None,
    process_services: ProcessServices,
    tmp_path: Path,
    inplace: bool,
) -> None:
    """*Prepare*: A session whose first and second turns each left a background
        process running.
    *Do*: Rewind to the second message, stopping processes, then send a message.
    *Assert*: No process runs anymore. The next model call hears that the first
        process was stopped by the rewind, and nothing of the second, whose start
        the rewind dropped.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        side_effect=process_starting_model(
            backend_contract_mistral_response,
            {"First": "sleep 30", "Second": "sleep 31"},
        )
    )
    connection, session = await open_auto_approved_session(process_services, tmp_path)
    try:
        await act(session, "First", "user-1")
        await act(session, "Second", "user-2")
        processes = process_ids(session)

        # Do
        rewound = await session.resources.sessions.rewind(
            _user_entry_id(session, "Second"),
            restore_files=False,
            inplace=inplace,
            stop_background_processes=True,
        )
        await act(session, "Third", "user-3")
        prompt = "\n".join(_last_prompt(backend_contract_mistral_api))
    finally:
        await session.close()
        await connection.host.close()

    # Assert
    assert not any(
        process.status == "running" for process in rewound.state.background_processes
    )
    assert f"Background process {processes['sleep 30']} {_REWIND_STOP}" in prompt
    assert processes["sleep 31"] not in prompt


@pytest.mark.parametrize("scope", ["from_here", "up_to_here"])
@pytest.mark.asyncio
async def test_a_summary_that_stops_background_processes_tells_the_model_about_them(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_config: None,
    process_services: ProcessServices,
    tmp_path: Path,
    scope: Literal["from_here", "up_to_here"],
) -> None:
    """*Prepare*: A session whose first and second turns each left a background
        process running, then a third turn.
    *Do*: Summarize around the second message without stopping processes, then
        stopping them, then send a message.
    *Assert*: The first summary is refused as a conflict naming the running
        processes, before any summary is written, and leaves the conversation
        whole. The second stops both processes and cuts the history once, and
        the next model call reads the summary and hears of both stops.
    """
    # Prepare
    process_model = process_starting_model(
        backend_contract_mistral_response, {"First": "sleep 30", "Second": "sleep 31"}
    )
    summary_requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if b"conversation_transcript" in request.content:
            summary_requests.append(request)
            return backend_contract_mistral_response(
                "<summary>Second was explored.</summary>"
            )
        return process_model(request)

    backend_contract_mistral_api.mock(side_effect=respond)
    connection, session = await open_auto_approved_session(process_services, tmp_path)
    try:
        await act(session, "First", "user-1")
        await act(session, "Second", "user-2")
        await act(session, "Third", "user-3")
        processes = process_ids(session)
        entry_id = _user_entry_id(session, "Second")
        before = [entry.id for entry in session.history]

        # Do
        with pytest.raises(AppServerResponseError) as refused:
            await session.resources.sessions.summarize(entry_id, scope=scope)
        after_refusal = [entry.id for entry in session.history]
        summary_requests_after_refusal = len(summary_requests)
        summarized = await session.resources.sessions.summarize(
            entry_id, scope=scope, stop_background_processes=True
        )
        checkpoints = [
            entry
            for entry in session.history
            if isinstance(entry, PublicCheckpointEntry) and entry.kind == "summary"
        ]
        await act(session, "Fourth", "user-4")
        prompt = "\n".join(_last_prompt(backend_contract_mistral_api))
    finally:
        await session.close()
        await connection.host.close()

    # Assert
    assert refused.value.error.code is ProtocolErrorCode.CONFLICT
    data = refused.value.error.data
    assert isinstance(data, dict)
    assert data["reason"] == "background_processes_running"
    details = data["details"]
    assert isinstance(details, dict)
    running = details["processes"]
    assert isinstance(running, list)
    assert sorted(running, key=str) == sorted(
        (
            {"process_id": process_id, "command": command}
            for command, process_id in processes.items()
        ),
        key=str,
    )
    assert summary_requests_after_refusal == 0
    assert after_refusal == before
    assert summarized.summary == "Second was explored."
    assert len(summary_requests) == 1
    assert len(checkpoints) == 1
    assert not any(
        process.status == "running" for process in summarized.state.background_processes
    )
    assert "Second was explored." in prompt
    for process_id in processes.values():
        assert f"Background process {process_id} {_REWIND_STOP}" in prompt


def _process_starting_goal_model(
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> Callable[[httpx.Request], httpx.Response]:
    """``First`` starts ``sleep 30``; a goal continuation starts ``sleep 31``,
    then pauses the goal.
    """
    start_first = process_starting_model(
        backend_contract_mistral_response, {"First": "sleep 30"}
    )

    def respond(request: httpx.Request) -> httpx.Response:
        last = json.loads(request.content)["messages"][-1]
        if last["role"] == "tool":
            return backend_contract_mistral_response("Done.")
        if not last_text(last).startswith("Continue working toward the session goal"):
            return start_first(request)
        code = "async function main() { return tools.process.start({command: 'sleep 31'}); }"
        return backend_contract_mistral_response(
            "",
            tool_calls=[
                {
                    "id": "call_goal_process",
                    "index": 0,
                    "function": {
                        "name": "run_typescript",
                        "arguments": json.dumps({"code": code}),
                    },
                },
                {
                    "id": "call_goal_pause",
                    "index": 1,
                    "function": {
                        "name": "update_goal",
                        "arguments": json.dumps({"status": "paused"}),
                    },
                },
            ],
        )

    return respond


@pytest.mark.parametrize("inplace", [True, False], ids=["in-place", "fork"])
@pytest.mark.asyncio
# Multiple real turns and processes can use up the default timeout before teardown.
@pytest.mark.timeout(30)
async def test_a_rewind_to_a_goal_start_handles_background_processes(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_config: None,
    process_services: ProcessServices,
    tmp_path: Path,
    inplace: bool,
) -> None:
    """*Prepare*: A turn that left ``sleep 30`` running, then a goal whose
        continuation started ``sleep 31`` and paused the goal.
    *Do*: Rewind to the goal's "Goal set" notice, then again stopping processes,
        then send a message.
    *Assert*: The first rewind is refused for the running processes, not for an
        unknown entry. The second lands: the next model call hears that
        ``sleep 30`` was stopped, and nothing of ``sleep 31``, which the goal's
        dropped turn started.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        side_effect=_process_starting_goal_model(backend_contract_mistral_response)
    )
    connection, session = await open_auto_approved_session(process_services, tmp_path)
    try:
        await act(session, "First", "user-1")
        await session.resources.goal.set(objective="Watch the logs")
        async with asyncio.timeout(10):
            while len(process_ids(session)) < 2 or (
                session.state.latest_turn is not None
                and session.state.latest_turn.status is PublicTurnStatus.IN_PROGRESS
            ):
                await asyncio.sleep(0.02)
        goal_set = next(
            entry.id
            for entry in session.history
            if isinstance(entry, PublicNoticeEntry)
            and isinstance(entry.detail, GoalNoticeDetail)
            and entry.detail.event == "set"
        )
        processes = process_ids(session)

        # Do
        with pytest.raises(AppServerResponseError) as refused:
            await session.resources.sessions.rewind(
                goal_set, restore_files=False, inplace=inplace
            )
        await session.resources.sessions.rewind(
            goal_set,
            restore_files=False,
            inplace=inplace,
            stop_background_processes=True,
        )
        await act(session, "Third", "user-3")
        prompt = "\n".join(_last_prompt(backend_contract_mistral_api))
    finally:
        await session.close()
        await connection.host.close()

    # Assert
    assert refused.value.error.code is ProtocolErrorCode.CONFLICT
    refusal = refused.value.error.data
    assert isinstance(refusal, dict)
    assert refusal["reason"] == "background_processes_running"
    details = refusal["details"]
    assert isinstance(details, dict)
    assert isinstance(details["processes"], list)
    assert sorted(details["processes"], key=str) == sorted(
        (
            {"process_id": process_id, "command": command}
            for command, process_id in processes.items()
        ),
        key=str,
    )
    assert f"Background process {processes['sleep 30']} {_REWIND_STOP}" in prompt
    assert processes["sleep 31"] not in prompt


@pytest.mark.asyncio
async def test_a_summary_anchored_on_a_goal_start_is_refused(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_config: None,
    process_services: ProcessServices,
    tmp_path: Path,
) -> None:
    """*Prepare*: A turn, then a goal whose continuation ran and paused it.
    *Do*: Summarize from the goal's "Goal set" notice, which a rewind accepts.
    *Assert*: The summary is refused as not found: a summary anchors on a user
        message only. The history is unchanged.
    """

    # Prepare
    def respond(request: httpx.Request) -> httpx.Response:
        last = json.loads(request.content)["messages"][-1]
        if last["role"] == "tool":
            return backend_contract_mistral_response("Done.")
        if not last_text(last).startswith("Continue working toward the session goal"):
            return backend_contract_mistral_response("First answer")
        return backend_contract_mistral_response(
            "",
            tool_calls=[
                {
                    "id": "call_goal_pause",
                    "index": 0,
                    "function": {
                        "name": "update_goal",
                        "arguments": json.dumps({"status": "paused"}),
                    },
                }
            ],
        )

    backend_contract_mistral_api.mock(side_effect=respond)
    connection, session = await open_auto_approved_session(process_services, tmp_path)
    try:
        await act(session, "First", "user-1")
        await session.resources.goal.set(objective="Watch the logs")
        async with asyncio.timeout(10):
            while not any(
                isinstance(entry, PublicNoticeEntry)
                and isinstance(entry.detail, GoalNoticeDetail)
                and entry.detail.event == "paused"
                for entry in session.history
            ) or (
                session.state.latest_turn is not None
                and session.state.latest_turn.status is PublicTurnStatus.IN_PROGRESS
            ):
                await asyncio.sleep(0.02)
        goal_set = next(
            entry.id
            for entry in session.history
            if isinstance(entry, PublicNoticeEntry)
            and isinstance(entry.detail, GoalNoticeDetail)
            and entry.detail.event == "set"
        )
        before = [entry.id for entry in session.history]

        # Do
        with pytest.raises(AppServerResponseError) as refused:
            await session.resources.sessions.summarize(goal_set, scope="from_here")
        after = [entry.id for entry in session.history]
    finally:
        await session.close()
        await connection.host.close()

    # Assert
    assert refused.value.error.code is ProtocolErrorCode.NOT_FOUND
    assert after == before
