"""``session/pendingCallbacks/*`` and ``session/pendingCallback/answer``: the
open asks of the owner's root sessions, listed and answered from one place,
on the production multiplexed entry point.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import json
from pathlib import Path
import tomllib
from typing import Any

import httpx
import pytest
import pytest_asyncio
import respx
import tomli_w

from mistralai_vibe_local_harness.vibe import _local_actions
from tests.app_server.test_parked_sessions import _close, _Multiplex, _sse
from tests.app_server.test_turns_in_flight import _register_peer
from tests.app_server.test_unified_api_callbacks import _RootSpawnsAskingChild
from tests.constants import (
    CHAT_COMPLETIONS_PATH,
    CONNECTORS_BOOTSTRAP_PATH,
    MISTRAL_BASE_URL,
)
from vibe.app_server._dispatch import RequestFailure
from vibe.app_server._pending_callbacks import listed_session, merged_answer
from vibe.app_server._session_follower import FollowedSessionState
from vibe.app_server._session_states import FollowedBackend
from vibe.app_server._vibe_bot import VibeBotLocalSessions, vibe_bot_session_hosts
from vibe.app_server.models import IdleSessionStatus, PublicSession
from vibe.app_server.protocol import PendingCallbackAnswerResponse, UnansweredProcess
from vibe.app_server.server import AppServer
from vibe.app_server.stdio import serve_stdio
from vibe.app_server.transport import StdioJsonRpcTransport, memory_transport_pair

_COMMAND = "vibe-test-tool --check"
"""A command no allowlist covers, so it asks; it does not exist, so it is harmless."""

_BOT_THREAD = "vibebot:vibe-bot--u1--default:local_c:1"
_CHANGED = "session/states/changed"
_ALICE = "u-1"

_BASH_CALL = {
    "id": "bash-1",
    "index": 0,
    "function": {"name": "bash", "arguments": json.dumps({"command": _COMMAND})},
}
_LONG_REPLY = " ".join(f"Line {n} of a long answer." for n in range(200))
_SECOND_BASH_CALL = {**_BASH_CALL, "id": "bash-2", "index": 1}
_QUESTION_CALL = {
    "id": "question-1",
    "index": 0,
    "function": {
        "name": "ask_user_question",
        "arguments": json.dumps({
            "questions": [
                {
                    "question": "Ship it?",
                    "options": [
                        {"label": "Yes", "description": "Ship now"},
                        {"label": "No", "description": "Wait"},
                    ],
                }
            ]
        }),
    },
}


@pytest.fixture(autouse=True, params=["direct", "session_api"])
def _runtime_path(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(
        "VIBE_EXPERIMENTAL_LOCAL_RUNTIME_SESSION_API",
        "true" if request.param == "session_api" else "false",
    )


def _last_user_text(body: dict[str, Any]) -> str | None:
    """The user's text, unless the model is answering a tool's result."""
    last = body["messages"][-1]
    if last["role"] != "user":
        return None
    content = last["content"]
    if isinstance(content, str):
        return content
    return " ".join(part.get("text", "") for part in content)


@pytest.fixture
def model(respx_mock: respx.MockRouter) -> list[dict[str, Any]]:
    """Asks a question on "ask me", runs two unlisted commands at once on
    "run two", answers with text alone on "say hi", runs one unlisted command
    on anything else a user says, and answers "Done" once a tool answered.
    Returns the requests it got.
    """
    respx_mock.get(f"{MISTRAL_BASE_URL}{CONNECTORS_BOOTSTRAP_PATH}").mock(
        return_value=httpx.Response(200, json={"connectors": []})
    )
    respx_mock.get(f"{MISTRAL_BASE_URL}/v1/users/me").mock(
        return_value=httpx.Response(401)
    )
    respx_mock.get("https://console.mistral.ai/api/vibe/whoami").mock(
        return_value=httpx.Response(401)
    )
    requests: list[dict[str, Any]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append(body)
        said = _last_user_text(body)
        if said is None:
            return _sse("Done")
        if "say hi" in said:
            return _sse(_LONG_REPLY)
        if "run two" in said:
            return _sse("", [_BASH_CALL, _SECOND_BASH_CALL])
        return _sse("", [_QUESTION_CALL if "ask me" in said else _BASH_CALL])

    respx_mock.post(f"{MISTRAL_BASE_URL}{CHAT_COMPLETIONS_PATH}").mock(
        side_effect=answer
    )
    return requests


@pytest.fixture
def _persistent_sessions(config_dir: Path, tmp_path: Path) -> None:
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["session_logging"] = {"enabled": True, "save_dir": str(tmp_path / "s")}
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


@asynccontextmanager
async def _serve(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Multiplex]:
    """A multiplexed app-server process, as Desktop starts it."""
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    peer, transport = memory_transport_pair()
    monkeypatch.setattr(
        StdioJsonRpcTransport, "from_standard_streams", lambda: transport
    )
    serving = asyncio.create_task(serve_stdio(multiplex=True))
    client = _Multiplex(peer, serving)
    try:
        yield client
    finally:
        await client.aclose()
        await serving


@pytest_asyncio.fixture
async def desktop(
    _persistent_sessions: None, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[_Multiplex]:
    async with _serve(monkeypatch) as client:
        yield client


async def _connect(
    desktop: _Multiplex, channel: str, *, listens: bool = True, user: str = _ALICE
) -> None:
    """A channel of ``user``'s Desktop (alice's), told of its sessions' state
    changes when ``listens``.
    """
    await desktop.initialize(
        channel,
        ("approval", "user_input"),
        account=user,
        lends=f"{user}-token",
        client_tools={"sessionStates": True} if listens else None,
    )


async def _blocked(
    desktop: _Multiplex,
    channel: str,
    text: str,
    *,
    started_by: str | None = None,
    tools: tuple[str, ...] = ("bash",),
) -> tuple[str, dict[str, Any]]:
    """A session of ``channel`` whose turn waits on the user; its id and the
    ``callback/call`` its pane got.
    """
    params: dict[str, Any] = {"agentConfig": {"enabledTools": list(tools)}}
    if started_by is not None:
        params["startedBySessionId"] = started_by
    started = await desktop.request(channel, "session/start", params)
    session_id = started["state"]["session"]["id"]
    await desktop.request(
        channel,
        "turn/start",
        {"sessionId": session_id, "message": [{"type": "text", "text": text}]},
    )
    try:
        call = await desktop.wait_for_method(channel, "callback/call")
    except AssertionError:
        raise AssertionError(
            json.dumps(desktop.received.get(channel), default=str)[-3000:]
        )
    await desktop.accept(channel, call)
    return session_id, call


def _callback_id(call: dict[str, Any]) -> str:
    return call["params"]["callback"]["callbackId"]


async def _read(desktop: _Multiplex, channel: str) -> list[dict[str, Any]]:
    read = await desktop.request(channel, "session/pendingCallbacks/read", {})
    return read["entries"]


async def _answer(
    desktop: _Multiplex,
    channel: str,
    session_id: str,
    callback_id: str,
    kind: str,
    output: dict[str, Any],
) -> dict[str, Any]:
    return await desktop.request(
        channel,
        "session/pendingCallback/answer",
        {
            "sessionId": session_id,
            "callbackId": callback_id,
            "kind": kind,
            "output": output,
        },
    )


_APPROVE = {"type": "approval", "decision": {"type": "approve"}}
_YES = {
    "type": "user_input",
    "result": {"answers": [{"question": "Ship it?", "answer": "Yes"}]},
}


def _changes(desktop: _Multiplex, channel: str) -> int:
    return desktop.methods(channel).count(_CHANGED)


async def _wait_changes(desktop: _Multiplex, channel: str, count: int) -> None:
    await desktop.wait_for_frames(
        channel, f"{count} state changes", lambda: _changes(desktop, channel) >= count
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_the_open_asks_of_plain_sessions_are_listed_with_their_choices(
    desktop: _Multiplex,
) -> None:
    """*Prepare*: Two of alice's sessions, each on its own channel: one waits
    on her approval of a command, the other on her answer to a question.
    *Do*: A third channel of hers reads the open asks.
    *Assert*: Both are listed, oldest first, with their session, the
    approval's command and choices as its pane offers them, and the question
    with its options.
    """
    # Prepare
    await _connect(desktop, "1")
    await _connect(desktop, "2")
    await _connect(desktop, "3")
    approving, approval = await _blocked(desktop, "1", "run it")
    asking, question = await _blocked(
        desktop, "2", "ask me", tools=("ask_user_question",)
    )

    # Do
    entries = await _read(desktop, "3")

    # Assert
    assert [(e["sessionId"], e["callback"]["callbackId"]) for e in entries] == [
        (approving, _callback_id(approval)),
        (asking, _callback_id(question)),
    ]
    first, second = entries
    assert first["callback"] == approval["params"]["callback"]
    # On session_api, a fresh read falls back to turn.started_at for questions
    # whose CALLBACK_DETAILS carries no openedAt, so timestamps may differ by
    # a few ms from the live callback/call notification.
    timestamps = {"createdAt", "updatedAt"}
    assert {k: v for k, v in second["callback"].items() if k not in timestamps} == {
        k: v for k, v in question["params"]["callback"].items() if k not in timestamps
    }
    detail = first["callback"]["detail"]
    assert detail["kind"] == "approval"
    assert _COMMAND in json.dumps(detail["effect"])
    assert {"approve", "deny"} <= set(detail["choices"])
    [asked] = second["callback"]["detail"]["request"]["questions"]
    assert (asked["question"], [o["label"] for o in asked["options"]]) == (
        "Ship it?",
        ["Yes", "No"],
    )
    assert all(e["cwd"] for e in entries)
    assert all(isinstance(e["openedAt"], int) for e in entries)


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_a_session_a_host_started_is_neither_listed_nor_answered(
    desktop: _Multiplex,
) -> None:
    """*Prepare*: A session a host of this process (Vibebot) started, waiting
    on alice's approval.
    *Do*: Read the open asks, then answer it from the list.
    *Assert*: It is not listed, and the answer is refused as not listed: its
    host answers it.
    """
    # Prepare
    await _connect(desktop, "1")
    await _connect(desktop, "2")
    session_id, call = await _blocked(desktop, "1", "run it", started_by=_BOT_THREAD)

    # Do
    entries = await _read(desktop, "2")
    answer = await _answer(
        desktop, "2", session_id, _callback_id(call), "approval", _APPROVE
    )

    # Assert
    assert entries == []
    assert answer == {"answered": False, "reason": "not_listed"}


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_an_answer_from_the_list_runs_the_tool_once(
    desktop: _Multiplex, model: list[dict[str, Any]]
) -> None:
    """*Prepare*: A session waiting on alice's approval of a command.
    *Do*: Approve it from the list, then answer it again.
    *Assert*: The first answer runs the command and the turn ends; it is no
    longer listed, and the second answer is refused as no longer open.
    """
    # Prepare
    await _connect(desktop, "1")
    await _connect(desktop, "2")
    session_id, call = await _blocked(desktop, "1", "run it")

    # Do
    first = await _answer(
        desktop, "2", session_id, _callback_id(call), "approval", _APPROVE
    )
    await desktop.wait_for_method("1", "turn/completed")
    again = await _answer(
        desktop, "2", session_id, _callback_id(call), "approval", _APPROVE
    )

    # Assert
    assert first == {"answered": True}
    assert again == {"answered": False, "reason": "not_open"}
    assert await _read(desktop, "2") == []
    tool_results = [m for m in model[-1]["messages"] if m["role"] == "tool"]
    assert tool_results, model[-1]["messages"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_an_answer_from_the_list_answers_a_question(
    desktop: _Multiplex, model: list[dict[str, Any]]
) -> None:
    """*Prepare*: A session waiting on alice's answer to a question.
    *Do*: Answer "Yes" from the list.
    *Assert*: The session's turn goes on with her answer, and ends.
    """
    # Prepare
    await _connect(desktop, "1")
    await _connect(desktop, "2")
    session_id, call = await _blocked(
        desktop, "1", "ask me", tools=("ask_user_question",)
    )

    # Do
    answered = await _answer(
        desktop, "2", session_id, _callback_id(call), "user_input", _YES
    )
    await desktop.wait_for_method("1", "turn/completed")

    # Assert
    assert answered == {"answered": True}
    assert "Yes" in json.dumps(model[-1]["messages"][-1])


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_an_ask_answered_in_its_pane_is_no_longer_open(
    desktop: _Multiplex,
) -> None:
    """*Prepare*: A session waiting on alice's approval, which she gives in
    its pane.
    *Do*: Answer it from the list.
    *Assert*: The answer is refused as no longer open.
    """
    # Prepare
    await _connect(desktop, "1")
    await _connect(desktop, "2")
    session_id, call = await _blocked(desktop, "1", "run it")
    await desktop.request(
        "1",
        "callback/result",
        {
            "sessionId": session_id,
            "result": {"callbackId": _callback_id(call), "output": _APPROVE},
        },
    )
    await desktop.wait_for_method("1", "turn/completed")
    await desktop.wait_for_frames(
        "1",
        "settled change",
        lambda: any(
            frame["params"].get("settledChanged") is True
            for frame in desktop.received.get("1", [])
            if isinstance(frame, dict) and frame.get("method") == _CHANGED
        ),
    )

    # Do
    answer = await _answer(
        desktop, "2", session_id, _callback_id(call), "approval", _APPROVE
    )

    # Assert
    assert answer == {"answered": False, "reason": "not_open"}


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_an_answer_that_does_not_fit_the_ask_is_refused(
    desktop: _Multiplex,
) -> None:
    """*Prepare*: A session waiting on alice's approval.
    *Do*: Answer it as a question; then as an approval whose output is a
    question's; then for a session no channel of this process holds.
    *Assert*: Each is refused with its reason, and the approval stays open.
    """
    # Prepare
    await _connect(desktop, "1")
    await _connect(desktop, "2")
    session_id, call = await _blocked(desktop, "1", "run it")
    callback_id = _callback_id(call)

    # Do
    as_question = await _answer(
        desktop, "2", session_id, callback_id, "user_input", _YES
    )
    wrong_output = await _answer(
        desktop, "2", session_id, callback_id, "approval", _YES
    )
    elsewhere = await _answer(
        desktop, "2", "another-process-session", callback_id, "approval", _APPROVE
    )

    # Assert
    assert as_question == {"answered": False, "reason": "kind_mismatch"}
    assert wrong_output == {"answered": False, "reason": "invalid_output"}
    assert elsewhere == {"answered": False, "reason": "session_not_here"}
    assert [e["callback"]["callbackId"] for e in await _read(desktop, "2")] == [
        callback_id
    ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_a_change_is_told_only_to_the_clients_that_listen(
    desktop: _Multiplex,
) -> None:
    """*Prepare*: Alice's channel told of state changes, and one that is not.
    *Do*: A session's turn stops on an approval, which she then gives.
    *Assert*: The listening channel hears a change once the ask is open and
    again once it is answered; the other hears none.
    """
    # Prepare
    await _connect(desktop, "3")
    await _connect(desktop, "4", listens=False)
    await _connect(desktop, "1", listens=False)

    # Do
    session_id, call = await _blocked(desktop, "1", "run it")
    await _wait_changes(desktop, "3", 1)
    await _until_listed(desktop, "3")
    opened = _changes(desktop, "3")
    await _answer(desktop, "3", session_id, _callback_id(call), "approval", _APPROVE)
    await desktop.wait_for_method("1", "turn/completed")

    # Assert
    await _wait_changes(desktop, "3", opened + 1)
    assert _changes(desktop, "4") == 0
    assert _changes(desktop, "1") == 0


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_an_ask_that_follows_another_tells_a_change(desktop: _Multiplex) -> None:
    """*Prepare*: A session whose turn runs two commands at once, blocked on
    alice's approval of the first; her listening channel lists it.
    *Do*: She approves it from the list; the second command then asks.
    *Assert*: Her channel hears a change, and lists the second ask.
    """
    # Prepare
    await _connect(desktop, "3")
    await _connect(desktop, "1", listens=False)
    session_id, first = await _blocked(desktop, "1", "run two")
    await _until_listed(desktop, "3")
    before = _changes(desktop, "3")

    # Do
    await _answer(desktop, "3", session_id, _callback_id(first), "approval", _APPROVE)
    second = await _next_call(desktop, "1", after=first)

    # Assert
    await _wait_changes(desktop, "3", before + 1)
    assert [e["callback"]["callbackId"] for e in await _read(desktop, "3")] == [
        _callback_id(second)
    ]


async def _next_call(
    desktop: _Multiplex, channel: str, *, after: dict[str, Any]
) -> dict[str, Any]:
    call = await desktop.wait_for(
        channel,
        "callback/call after the first",
        lambda frame: (
            isinstance(frame, dict)
            and frame.get("method") == "callback/call"
            and _callback_id(frame) != _callback_id(after)
        ),
    )
    assert call is not None
    await desktop.accept(channel, call)
    return call


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_a_message_alone_tells_no_change(desktop: _Multiplex) -> None:
    """*Prepare*: Alice's listening channel, and a session of hers.
    *Do*: She sends a message the model answers with a long text.
    *Assert*: Her channel hears the turn start and end, and nothing for the
    messages streamed in between.
    """
    # Prepare
    await _connect(desktop, "3")
    await _connect(desktop, "1", listens=False)
    started = await desktop.request("1", "session/start", {"agentConfig": {}})
    session_id = started["state"]["session"]["id"]
    before = _changes(desktop, "3")

    # Do
    await desktop.request(
        "1",
        "turn/start",
        {"sessionId": session_id, "message": [{"type": "text", "text": "say hi"}]},
    )
    await desktop.wait_for_method("1", "turn/completed")
    await _wait_changes(desktop, "3", before + 2)
    await asyncio.sleep(0.2)

    # Assert
    assert _changes(desktop, "3") - before == 2
    notices = [
        frame["params"]
        for frame in desktop.received.get("3", [])
        if isinstance(frame, dict) and frame.get("method") == "session/states/changed"
    ]
    assert notices[-2:] == [{"sessionId": session_id}, {"sessionId": session_id}]


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_a_subagents_ask_is_not_listed(
    desktop: _Multiplex, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A session whose subagent waits on alice's approval of a
    command; the parent's pane shows it.
    *Do*: Read the open asks.
    *Assert*: None is listed: only a root session's own asks are.
    """
    # Prepare
    monkeypatch.setattr(_local_actions, "execute_completion", _RootSpawnsAskingChild())
    await _connect(desktop, "1")
    await _connect(desktop, "2")
    started = await desktop.request("1", "session/start", {"agentConfig": {}})
    session_id = started["state"]["session"]["id"]
    await desktop.request(
        "1",
        "turn/start",
        {"sessionId": session_id, "message": [{"type": "text", "text": "go"}]},
    )
    call = await desktop.wait_for_method("1", "callback/call")
    await desktop.accept("1", call)

    # Do
    entries = await _read(desktop, "2")

    # Assert
    assert call["params"]["callback"]["sessionId"] != session_id
    assert entries == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_a_parked_sessions_ask_is_listed_and_answered(
    desktop: _Multiplex,
) -> None:
    """*Prepare*: A session waiting on alice's answer to a question, whose
    channel then closes: the session runs on with no client.
    *Do*: Another channel of hers reads the open asks and answers it.
    *Assert*: It is listed, and her answer is taken.
    """
    # Prepare
    await _connect(desktop, "1")
    await _connect(desktop, "2")
    session_id, call = await _blocked(
        desktop, "1", "ask me", tools=("ask_user_question",)
    )
    await desktop.close_channel("1")
    await desktop.wait_for("1", "close", lambda frame: frame is None)

    # Do
    entries = await _read(desktop, "2")
    answered = await _answer(
        desktop, "2", session_id, _callback_id(call), "user_input", _YES
    )

    # Assert
    assert [e["sessionId"] for e in entries] == [session_id]
    assert answered == {"answered": True}
    await _until_empty(desktop, "2")


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_an_ask_opening_in_a_parked_session_tells_its_owner(
    desktop: _Multiplex,
) -> None:
    """*Prepare*: A session whose turn runs two commands at once, blocked on
    alice's approval of the first, whose channel then closes: the session
    runs on with no client.
    *Do*: Her listening channel approves the first from the list; the second
    command then asks, in the parked session.
    *Assert*: Her channel hears the change and lists the second ask.
    """
    # Prepare
    await _connect(desktop, "1", listens=False)
    await _connect(desktop, "2")
    session_id, first = await _blocked(desktop, "1", "run two")
    await desktop.close_channel("1")
    await desktop.wait_for("1", "close", lambda frame: frame is None)
    await _until_listed(desktop, "2")
    before = _changes(desktop, "2")

    # Do
    await _answer(desktop, "2", session_id, _callback_id(first), "approval", _APPROVE)

    # Assert
    await _wait_changes(desktop, "2", before + 1)

    async def past_the_first() -> bool:
        listed = [e["callback"]["callbackId"] for e in await _read(desktop, "2")]
        return listed not in ([], [_callback_id(first)])

    await desktop.poll(past_the_first, "next callback")


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_a_change_while_a_closing_channel_parks_its_session_is_told(
    desktop: _Multiplex, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A session waiting on alice's approval, whose channel closes:
    between the channel letting it go and parking it, its state changes,
    when no channel holds it.
    *Do*: Let the session be parked.
    *Assert*: Her listening channel hears the change once it is parked.
    """
    # Prepare
    stop_background_tasks = AppServer._stop_background_tasks

    async def changing_meanwhile(
        server: AppServer, current: asyncio.Task[object] | None
    ) -> list[BaseException]:
        errors = await stop_background_tasks(server, current)
        root = server._root
        if isinstance(root, FollowedBackend):
            root.session_follower.report_state(
                FollowedSessionState(status="running", open_callback_ids=frozenset())
            )
        return errors

    monkeypatch.setattr(AppServer, "_stop_background_tasks", changing_meanwhile)
    await _connect(desktop, "1", listens=False)
    await _connect(desktop, "2")
    await _blocked(desktop, "1", "run it")
    await _until_listed(desktop, "2")
    before = _changes(desktop, "2")

    # Do
    await desktop.close_channel("1")
    await desktop.wait_for("1", "close", lambda frame: frame is None)

    # Assert
    await _wait_changes(desktop, "2", before + 1)


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_a_turn_that_ends_while_its_channel_closes_is_told(
    desktop: _Multiplex, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A session waiting on alice's approval, whose channel closes:
    between the channel letting it go and parking it, its turn ends, so
    there is nothing left to park and the session closes.
    *Do*: Let the channel close.
    *Assert*: Her listening channel hears the change.
    """
    # Prepare
    stop_background_tasks = AppServer._stop_background_tasks

    async def ending_meanwhile(
        server: AppServer, current: asyncio.Task[object] | None
    ) -> list[BaseException]:
        errors = await stop_background_tasks(server, current)
        root = server._root
        if isinstance(root, FollowedBackend):
            root.session_follower.report_state(
                FollowedSessionState(status="idle", open_callback_ids=frozenset())
            )
        return errors

    async def no_work_left(_server: AppServer) -> bool:
        return False

    monkeypatch.setattr(AppServer, "_stop_background_tasks", ending_meanwhile)
    monkeypatch.setattr(AppServer, "_park_running_session", no_work_left)
    await _connect(desktop, "1", listens=False)
    await _connect(desktop, "2")
    await _blocked(desktop, "1", "run it")
    await _until_listed(desktop, "2")
    before = _changes(desktop, "2")

    # Do
    await desktop.close_channel("1")
    await desktop.wait_for("1", "close", lambda frame: frame is None)

    # Assert
    await _wait_changes(desktop, "2", before + 1)


async def _until_empty(desktop: _Multiplex, channel: str) -> None:
    async def empty() -> bool:
        return not await _read(desktop, channel)

    await desktop.poll(empty, "empty list")


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_an_ask_of_another_process_is_listed_and_answered_from_this_one(
    desktop: _Multiplex, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: Alice's session waiting on her approval in one app-server
    process, and a second process of the same Vibe home, which her client
    reaches only through its own connection.
    *Do*: That connection reads the open asks, then answers it, then answers
    it again.
    *Assert*: It lists the ask; the process that runs the session takes the
    answer and the command runs; the second answer is refused as no longer
    open.
    """
    # Prepare
    await _connect(desktop, "1")
    session_id, call = await _blocked(desktop, "1", "run it")
    async with _serve(monkeypatch) as other:
        await _connect(other, "1")

        # Do
        entries = await _read_until_listed(other, "1")
        answered = await _answer(
            other, "1", session_id, _callback_id(call), "approval", _APPROVE
        )
        await desktop.wait_for_method("1", "turn/completed")
        again = await _answer(
            other, "1", session_id, _callback_id(call), "approval", _APPROVE
        )

    # Assert
    assert [(e["sessionId"], e["callback"]["callbackId"]) for e in entries] == [
        (session_id, _callback_id(call))
    ]
    assert answered == {"answered": True}
    assert again == {"answered": False, "reason": "not_open"}


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_an_ask_answered_from_another_process_says_the_history_changed(
    desktop: _Multiplex, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: Alice's session waiting on her approval in one app-server
    process, a second process of the same Vibe home, and a listening channel
    on each.
    *Do*: She answers from the second process.
    *Assert*: Both listening channels hear that the settled history changed.
    """
    await _connect(desktop, "3")
    await _connect(desktop, "1", listens=False)
    session_id, call = await _blocked(desktop, "1", "run it")
    async with _serve(monkeypatch) as other:
        await _connect(other, "1")
        await _read_until_listed(other, "1")

        assert (
            await _answer(
                other, "1", session_id, _callback_id(call), "approval", _APPROVE
            )
        ) == {"answered": True}

        def settled_notices(server: _Multiplex, channel: str) -> list[dict[str, Any]]:
            return [
                frame["params"]
                for frame in server.received.get(channel, [])
                if isinstance(frame, dict)
                and frame.get("method") == _CHANGED
                and frame["params"].get("settledChanged") is True
            ]

        await desktop.wait_for_frames(
            "3", "local settled change", lambda: bool(settled_notices(desktop, "3"))
        )
        await other.wait_for_frames(
            "1", "peer settled change", lambda: bool(settled_notices(other, "1"))
        )
        assert settled_notices(desktop, "3") == [
            {"sessionId": session_id, "settledChanged": True}
        ]
        assert settled_notices(other, "1") == [
            {"sessionId": session_id, "settledChanged": True}
        ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_an_ask_of_another_process_tells_its_changes_to_this_one(
    desktop: _Multiplex, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: Alice's session waiting on her approval in one app-server
    process, and her listening client connected only to a second process of
    the same Vibe home, which lists that ask.
    *Do*: She approves it in the session's pane.
    *Assert*: Her client on the second process hears that the ask closed.
    """
    # Prepare
    await _connect(desktop, "1")
    session_id, call = await _blocked(desktop, "1", "run it")
    async with _serve(monkeypatch) as other:
        await _connect(other, "1")
        await _read_until_listed(other, "1")
        before = _changes(other, "1")

        # Do
        await desktop.request(
            "1",
            "callback/result",
            {
                "sessionId": session_id,
                "result": {"callbackId": _callback_id(call), "output": _APPROVE},
            },
        )

        # Assert
        await _wait_changes(other, "1", before + 1)


async def _read_until_listed(desktop: _Multiplex, channel: str) -> list[dict[str, Any]]:
    # The second process registers with its peers as it starts serving.
    entries: list[dict[str, Any]] = []

    async def listed() -> bool:
        nonlocal entries
        entries = await _read(desktop, channel)
        return bool(entries)

    await desktop.poll(listed, "listed callback")
    return entries


def test_an_archived_or_hosted_session_is_not_listed(tmp_path: Path) -> None:
    """*Do*: Ask whether a root session, an archived one, a subagent, one a
    host started and one another session started are listed.
    *Assert*: The plain root session and the one another session started are.
    """
    hosts = vibe_bot_session_hosts(
        VibeBotLocalSessions(client_id_file=tmp_path / "client-id")
    )

    def session(
        *,
        archived_at: int | None = None,
        parent_session_id: str | None = None,
        started_by_session_id: str | None = None,
    ) -> PublicSession:
        return PublicSession(
            id="s",
            status=IdleSessionStatus(),
            created_at=1,
            updated_at=1,
            archived_at=archived_at,
            parent_session_id=parent_session_id,
            started_by_session_id=started_by_session_id,
        )

    assert listed_session(session(), hosts)
    assert not listed_session(session(archived_at=5), hosts)
    assert not listed_session(session(parent_session_id="p"), hosts)
    assert not listed_session(session(started_by_session_id=_BOT_THREAD), hosts)
    assert listed_session(session(started_by_session_id="local-parent"), hosts)


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_a_change_is_told_only_to_its_owner(desktop: _Multiplex) -> None:
    """*Prepare*: Alice's and Bob's Desktops share the process, each with a
    channel that lists open asks.
    *Do*: One of Alice's sessions stops on an approval.
    *Assert*: Alice's listening channel hears the change; Bob lists nothing
    and hears nothing.
    """
    # Prepare
    await _connect(desktop, "3")
    await _connect(desktop, "4", user="u-2")
    await _connect(desktop, "1", listens=False)

    # Do
    await _blocked(desktop, "1", "run it")
    await _wait_changes(desktop, "3", 1)
    bobs_list = await _read(desktop, "4")

    # Assert
    assert bobs_list == []
    assert _changes(desktop, "4") == 0


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_another_owner_cannot_answer_an_open_ask_in_the_same_process(
    desktop: _Multiplex,
) -> None:
    """*Prepare*: Alice's session waiting on her approval, and Bob's channel
    in the same app-server process.
    *Do*: Bob tries to answer Alice's open ask.
    *Assert*: Bob is refused with ``session_not_here`` and Alice's ask stays
    listed.
    """
    # Prepare
    await _connect(desktop, "3")
    await _connect(desktop, "4", user="u-2")
    await _connect(desktop, "1", listens=False)
    session_id, call = await _blocked(desktop, "1", "run it")

    # Do
    reply = await _answer(
        desktop, "4", session_id, _callback_id(call), "approval", _APPROVE
    )

    # Assert
    assert reply == {"answered": False, "reason": "session_not_here"}
    assert await _read(desktop, "4") == []
    assert [
        (e["sessionId"], e["callback"]["callbackId"]) for e in await _read(desktop, "3")
    ] == [(session_id, _callback_id(call))]


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_another_owner_cannot_answer_an_open_ask_through_another_process(
    desktop: _Multiplex, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: Alice's session waiting on her approval in one app-server
    process, and a second peered process of the same Vibe home where Bob
    connects.
    *Do*: Bob reads open asks and tries to answer Alice's open ask through the
    second process.
    *Assert*: Bob lists nothing, is refused with ``session_not_here``, and
    Alice's ask stays listed.
    """
    # Prepare
    await _connect(desktop, "1")
    session_id, call = await _blocked(desktop, "1", "run it")
    async with _serve(monkeypatch) as other:
        await _connect(other, "1", user="u-2")
        await _connect(other, "2")
        # Confirm cross-process peering is active before Bob probes it.
        await _read_until_listed(other, "2")

        # Do
        bobs_list = await _read(other, "1")
        reply = await _answer(
            other, "1", session_id, _callback_id(call), "approval", _APPROVE
        )
        alices_list = await _read(other, "2")

    # Assert
    assert bobs_list == []
    assert reply == {"answered": False, "reason": "session_not_here"}
    assert [(e["sessionId"], e["callback"]["callbackId"]) for e in alices_list] == [
        (session_id, _callback_id(call))
    ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_after_an_account_switch_a_change_is_told_to_the_owner_only(
    desktop: _Multiplex,
) -> None:
    """*Prepare*: Alice's session waiting on her approval, whose channel
    closes: the session runs on, parked, hers. After an account switch, Bob's
    channel tries to open it and is refused: it runs for Alice. Each has a
    listening channel.
    *Do*: Alice approves it from her list.
    *Assert*: Her listening channel hears the change; his does not.
    """
    # Prepare
    await _connect(desktop, "3")
    await _connect(desktop, "4", user="u-2")
    await _connect(desktop, "1", listens=False)
    await _connect(desktop, "2", listens=False, user="u-2")
    session_id, call = await _blocked(desktop, "1", "run it")
    await desktop.close_channel("1")
    await desktop.wait_for("1", "close", lambda frame: frame is None)
    refused = await desktop.call("2", "session/resume", {"sessionId": session_id})
    await _until_listed(desktop, "3")
    alice, bob = _changes(desktop, "3"), _changes(desktop, "4")

    # Do
    await _answer(desktop, "3", session_id, _callback_id(call), "approval", _APPROVE)

    # Assert
    assert "error" in refused
    await _wait_changes(desktop, "3", alice + 1)
    await asyncio.sleep(0.3)
    assert _changes(desktop, "4") == bob


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_after_an_account_switch_a_reopened_session_is_told_to_its_new_owner(
    desktop: _Multiplex,
) -> None:
    """*Prepare*: Alice's idle session, after a turn, which her channel
    closes. After an account switch, Bob's channel opens it. Each has a
    listening channel.
    *Do*: Bob's turn in it stops on an approval.
    *Assert*: His listening channel hears the change; hers does not.
    """
    # Prepare
    await _connect(desktop, "3")
    await _connect(desktop, "4", user="u-2")
    await _connect(desktop, "1", listens=False)
    await _connect(desktop, "2", listens=False, user="u-2")
    started = await desktop.request(
        "1", "session/start", {"agentConfig": {"enabledTools": ["bash"]}}
    )
    session_id = started["state"]["session"]["id"]
    await desktop.request(
        "1",
        "turn/start",
        {"sessionId": session_id, "message": [{"type": "text", "text": "say hi"}]},
    )
    await desktop.wait_for_method("1", "turn/completed")
    await desktop.close_channel("1")
    await desktop.wait_for("1", "close", lambda frame: frame is None)
    # The closed channel's session is let go shortly after.

    async def resumed() -> bool:
        answer = await desktop.call("2", "session/resume", {"sessionId": session_id})
        if "error" not in answer:
            return True
        assert answer["error"]["code"] == "conflict", answer
        return False

    await desktop.poll(resumed, "session resume")
    alice, bob = _changes(desktop, "3"), _changes(desktop, "4")

    # Do
    await desktop.request(
        "2",
        "turn/start",
        {"sessionId": session_id, "message": [{"type": "text", "text": "run it"}]},
    )
    call = await desktop.wait_for_method("2", "callback/call")
    await desktop.accept("2", call)

    # Assert
    await _wait_changes(desktop, "4", bob + 1)
    await asyncio.sleep(0.3)
    assert _changes(desktop, "3") == alice


@pytest.mark.asyncio
@pytest.mark.usefixtures("model", "_persistent_sessions")
async def test_an_ask_open_before_its_session_reopens_tells_its_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A session waiting on alice's answer to a question, in an app
    server that then exits; a new process reopens the session, its question
    still open.
    *Do*: She answers it in its pane.
    *Assert*: Her listening channel hears that it closed.
    """
    # Prepare
    async with _serve(monkeypatch) as first:
        await _connect(first, "1")
        session_id, _ = await _blocked(
            first, "1", "ask me", tools=("ask_user_question",)
        )
    async with _serve(monkeypatch) as reopened:
        await _connect(reopened, "1", listens=False)
        await _connect(reopened, "3")
        await reopened.request("1", "session/resume", {"sessionId": session_id})
        call = await reopened.wait_for_method("1", "callback/call")
        await reopened.accept("1", call)
        await _until_listed(reopened, "3")
        before = _changes(reopened, "3")

        # Do
        await reopened.request(
            "1",
            "callback/result",
            {
                "sessionId": session_id,
                "result": {"callbackId": _callback_id(call), "output": _YES},
            },
        )

        # Assert
        await _wait_changes(reopened, "3", before + 1)


async def _until_listed(desktop: _Multiplex, channel: str) -> None:
    await _read_until_listed(desktop, channel)


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_a_session_another_local_session_started_is_listed(
    desktop: _Multiplex,
) -> None:
    """*Prepare*: A root session another local session started (as one a host
    session may start: its starter is a local session, not the host's), and
    that waits on alice's approval.
    *Do*: Read the open asks.
    *Assert*: It is listed: no host's inbox shows it.
    """
    # Prepare
    await _connect(desktop, "1")
    await _connect(desktop, "2")
    starter = await desktop.request("2", "session/start", {"agentConfig": {}})
    starter_id = starter["state"]["session"]["id"]
    session_id, _ = await _blocked(desktop, "1", "run it", started_by=starter_id)

    # Do
    entries = await _read(desktop, "2")

    # Assert
    assert [e["sessionId"] for e in entries] == [session_id]


@pytest.mark.asyncio
@pytest.mark.usefixtures("model", "_persistent_sessions")
async def test_an_ask_open_before_its_session_reopens_tells_its_end_on_interrupt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A session waiting on alice's answer to a question, in an app
    server that then exits; a new process reopens the session, its question
    still open.
    *Do*: She stops its turn instead of answering.
    *Assert*: Her listening channel hears that the ask closed, and it is no
    longer listed.
    """
    # Prepare
    async with _serve(monkeypatch) as first:
        await _connect(first, "1")
        session_id, _ = await _blocked(
            first, "1", "ask me", tools=("ask_user_question",)
        )
    async with _serve(monkeypatch) as reopened:
        await _connect(reopened, "1", listens=False)
        await _connect(reopened, "3")
        await reopened.request("1", "session/resume", {"sessionId": session_id})
        call = await reopened.wait_for_method("1", "callback/call")
        await reopened.accept("1", call)
        await _until_listed(reopened, "3")
        before = _changes(reopened, "3")

        # Do
        await reopened.request(
            "1",
            "turn/interrupt",
            {
                "sessionId": session_id,
                "expectedTurnId": call["params"]["callback"]["turnId"],
            },
        )

        # Assert
        await _wait_changes(reopened, "3", before + 1)
        assert await _read(reopened, "3") == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("model", "_persistent_sessions")
async def test_an_ask_open_before_its_session_reopens_is_listed_as_blocked_on_it(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    """*Prepare*: A session waiting on alice's answer to a question, in an app
    server that then exits; a new process reopens it on channel 1, its
    question still open.
    *Do*: List the sessions from channel 3 while channel 1 holds the session,
    then again once channel 1 closes and the session is parked.
    *Assert*: Both rows are blocked on the question channel 1 was asked.
    """
    if request.node.callspec.params["_runtime_path"] == "direct":
        pytest.skip("Only the Session API path lists a live question (VIBE-6497).")
    # Prepare
    async with _serve(monkeypatch) as first:
        await _connect(first, "1")
        session_id, _ = await _blocked(
            first, "1", "ask me", tools=("ask_user_question",)
        )
    async with _serve(monkeypatch) as reopened:
        await _connect(reopened, "1", listens=False)
        await _connect(reopened, "3", listens=False)
        await reopened.request("1", "session/resume", {"sessionId": session_id})
        call = await reopened.wait_for_method("1", "callback/call")
        await reopened.accept("1", call)

        # Do
        held = await _listed_status(reopened, "3", session_id)
        await _close(reopened, "1")
        parked = await _listed_status(reopened, "3", session_id)

    # Assert
    for status in (held, parked):
        assert (status["type"], status["reason"], status["callbackId"]) == (
            "blocked",
            "user_input",
            _callback_id(call),
        )


async def _listed_status(
    desktop: _Multiplex, channel: str, session_id: str
) -> dict[str, Any]:
    listed = await desktop.request(channel, "session/list", {})
    [row] = [item for item in listed["items"] if item["id"] == session_id]
    return row["status"]


def _reply(reason: str | None = None) -> PendingCallbackAnswerResponse:
    if reason is None:
        return PendingCallbackAnswerResponse(answered=True)
    return PendingCallbackAnswerResponse.model_validate({
        "answered": False,
        "reason": reason,
    })


_GONE = UnansweredProcess(process_id=7, reason="timed_out")


@pytest.mark.parametrize(
    ("there", "unanswered", "expected"),
    [
        pytest.param([_reply("not_open"), _reply()], [], _reply(), id="answered_first"),
        pytest.param(
            [_reply("session_not_here"), _reply("kind_mismatch")],
            [],
            _reply("kind_mismatch"),
            id="then_a_refusal",
        ),
        pytest.param(
            [_reply("session_not_here")],
            [],
            _reply("session_not_here"),
            id="else_not_here",
        ),
        pytest.param([_reply()], [_GONE], _reply(), id="held_though_one_is_gone"),
    ],
)
def test_the_answer_of_the_process_that_holds_the_session_wins(
    there: list[PendingCallbackAnswerResponse],
    unanswered: list[UnansweredProcess],
    expected: PendingCallbackAnswerResponse,
) -> None:
    """*Do*: Merge this process's ``session_not_here`` with its peers'.
    *Assert*: An answer comes first, then the first other refusal, else
    ``session_not_here``.
    """
    here = _reply("session_not_here")

    assert merged_answer(here, there, unanswered) == expected


def test_no_session_here_is_not_said_while_a_peer_did_not_answer() -> None:
    """*Do*: Merge when no peer that answered holds the session and one peer
    did not answer.
    *Assert*: It fails, naming the process: that one may hold it.
    """
    with pytest.raises(RequestFailure) as failed:
        merged_answer(_reply("session_not_here"), [_reply("session_not_here")], [_GONE])

    assert failed.value.data == [{"processId": 7, "reason": "timed_out"}]


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_an_answer_fails_when_a_peer_that_may_hold_it_does_not_answer(
    desktop: _Multiplex, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: Beside alice's process, another registered process of the
    same Vibe home that never answers.
    *Do*: Answer an ask of a session this process does not hold.
    *Assert*: The answer fails instead of saying no process holds it.
    """
    # Prepare
    from vibe.app_server import _turns_in_flight_peers

    monkeypatch.setattr(_turns_in_flight_peers, "INTERRUPT_TIMEOUT_S", 0.3)

    async def silent(reader: asyncio.StreamReader, _w: asyncio.StreamWriter) -> None:
        await reader.read()

    hung = await asyncio.start_server(silent, "127.0.0.1", 0)
    await _connect(desktop, "1")
    [directory] = {path.parent for path in config_dir.rglob("app-servers/*.json")}
    lock = _register_peer(directory, "hung", 101, hung.sockets[0].getsockname()[1])
    try:
        # Do
        reply = await desktop.call(
            "1",
            "session/pendingCallback/answer",
            {
                "sessionId": "held-elsewhere",
                "callbackId": "cb-1",
                "kind": "approval",
                "output": _APPROVE,
            },
        )
    finally:
        lock.close()
        hung.close()

    # Assert
    assert reply["error"]["data"] == [{"processId": 101, "reason": "timed_out"}]


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_session_states_subscribe_toggles_listening_on_a_live_channel(
    desktop: _Multiplex, config_dir: Path
) -> None:
    """*Prepare*: A channel that connected without declaring ``sessionStates``,
    so no ``.states`` marker exists.
    *Do*: Subscribe via ``session/states/subscribe`` (``enabled: true``),
    trigger an approval ask, then unsubscribe (``enabled: false``) and
    approve the ask.
    *Assert*: No marker exists before subscribing; subscribing creates the
    marker and delivers ``session/states/changed``; unsubscribing removes the
    marker and stops further notices.
    """
    # Prepare
    await _connect(desktop, "3", listens=False)
    await _connect(desktop, "1", listens=False)
    assert list(config_dir.rglob("app-servers/*.states")) == []

    # Do: subscribe on the live channel
    await desktop.request("3", "session/states/subscribe", {"enabled": True})
    assert len(list(config_dir.rglob("app-servers/*.states"))) == 1

    session_id, call = await _blocked(desktop, "1", "run it")
    await _wait_changes(desktop, "3", 1)
    after_open = _changes(desktop, "3")

    # Unsubscribe on the live channel
    await desktop.request("3", "session/states/subscribe", {"enabled": False})
    assert list(config_dir.rglob("app-servers/*.states")) == []

    await _answer(desktop, "3", session_id, _callback_id(call), "approval", _APPROVE)
    await desktop.wait_for_method("1", "turn/completed")
    await asyncio.sleep(0.1)

    # Assert
    assert _changes(desktop, "3") == after_open


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result_payload",
    [
        {"answers": [], "canceled": True},
        {
            "answers": [{"question": "Ship?", "answer": "Yes", "isOtherr": True}],
            "cancelled": False,
        },
    ],
    ids=["misspelled-cancelled", "misspelled-answer-field"],
)
async def test_pending_callback_answer_rejects_unknown_question_result_fields(
    desktop: _Multiplex, result_payload: dict[str, Any]
) -> None:
    from vibe.app_server.protocol import ProtocolErrorCode

    await _connect(desktop, "1")

    reply = await desktop.call(
        "1",
        "session/pendingCallback/answer",
        {
            "sessionId": "session-1",
            "callbackId": "cb-1",
            "kind": "user_input",
            "output": {"type": "user_input", "result": result_payload},
        },
    )

    assert reply["error"]["code"] == ProtocolErrorCode.INVALID_PARAMS


async def _read_settled(
    desktop: _Multiplex,
    channel: str,
    *,
    cursor: str | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    params: dict[str, Any] = {"status": "settled"}
    if cursor is not None:
        params["cursor"] = cursor
    if limit is not None:
        params["limit"] = limit
    return await desktop.request(channel, "session/pendingCallbacks/read", params)


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_settled_asks_capture_inbox_pane_cancel_and_interrupt_with_pagination(
    desktop: _Multiplex,
) -> None:
    await _connect(desktop, "1")
    await _connect(desktop, "2")
    await _connect(desktop, "3")
    await _connect(desktop, "4")
    await _connect(desktop, "5")

    # 1. Approval answered from the Inbox.
    s1, c1 = await _blocked(desktop, "1", "run it")
    cb1 = _callback_id(c1)
    assert (await _answer(desktop, "5", s1, cb1, "approval", _APPROVE))[
        "answered"
    ] is True
    await desktop.wait_for_method("1", "turn/completed")

    # 2. Approval denied inside the session pane.
    s2, c2 = await _blocked(desktop, "2", "run it")
    cb2 = _callback_id(c2)
    await desktop.request(
        "2",
        "callback/result",
        {
            "sessionId": s2,
            "result": {
                "callbackId": cb2,
                "output": {"type": "approval", "decision": {"type": "deny"}},
            },
        },
    )
    await desktop.wait_for_method("2", "turn/completed")

    # 3. Question canceled inside the session pane.
    s3, c3 = await _blocked(desktop, "3", "ask me", tools=("ask_user_question",))
    cb3 = _callback_id(c3)
    await desktop.request(
        "3",
        "callback/result",
        {
            "sessionId": s3,
            "result": {
                "callbackId": cb3,
                "output": {
                    "type": "user_input",
                    "result": {"answers": [], "cancelled": True},
                },
            },
        },
    )
    await desktop.wait_for_method("3", "turn/completed")

    # 4. Approval cancelled when the turn is interrupted.
    s4, c4 = await _blocked(desktop, "4", "run it")
    cb4 = _callback_id(c4)
    await desktop.request(
        "4",
        "turn/interrupt",
        {"sessionId": s4, "expectedTurnId": c4["params"]["callback"]["turnId"]},
    )
    await desktop.wait_for_method("4", "turn/completed")

    # Poll briefly until all 4 settled callbacks finish recording.
    async def _all_four() -> list[dict[str, Any]]:
        read = await _read_settled(desktop, "5", limit=10)
        return read["entries"]

    async def four() -> bool:
        return len(await _all_four()) >= 4

    await desktop.poll(four, "four settled callbacks")

    # Paginate 2 at a time, newest closedAt first.
    page1 = await _read_settled(desktop, "5", limit=2)
    assert len(page1["entries"]) == 2
    assert page1["nextCursor"] is not None
    page2 = await _read_settled(desktop, "5", cursor=page1["nextCursor"], limit=2)
    assert len(page2["entries"]) == 2
    assert page2.get("nextCursor") is None

    combined = [*page1["entries"], *page2["entries"]]
    by_id = {entry["callback"]["callbackId"]: entry for entry in combined}
    assert set(by_id) == {cb1, cb2, cb3, cb4}
    assert all(isinstance(entry["closedAt"], int) for entry in combined)
    assert by_id[cb1]["callback"]["state"]["status"] == "answered"
    assert by_id[cb1]["callback"]["state"]["output"]["decision"]["type"] == "approve"
    assert by_id[cb2]["callback"]["state"]["status"] == "answered"
    assert by_id[cb2]["callback"]["state"]["output"]["decision"]["type"] == "deny"
    assert by_id[cb3]["callback"]["state"]["status"] == "answered"
    assert by_id[cb3]["callback"]["state"]["output"]["result"]["cancelled"] is True
    assert by_id[cb4]["callback"]["state"]["status"] == "cancelled"

    # Passing a cursor with status="open" is rejected.
    bad = await desktop.call(
        "5",
        "session/pendingCallbacks/read",
        {"status": "open", "cursor": page1["nextCursor"]},
    )
    assert bad["error"]["code"] == "invalid_params"


@pytest.mark.asyncio
@pytest.mark.usefixtures("model", "_persistent_sessions")
async def test_settled_asks_persist_across_restart_and_processes_with_owner_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    async with _serve(monkeypatch) as first:
        await _connect(first, "1", user=_ALICE)
        await _connect(first, "2", user=_ALICE)
        session_id, call = await _blocked(
            first, "1", "ask me", tools=("ask_user_question",)
        )
        cb_id = _callback_id(call)
        assert (await _answer(first, "2", session_id, cb_id, "user_input", _YES))[
            "answered"
        ] is True
        await first.wait_for_method("1", "turn/completed")

    # A fresh app-server process sees Alice's settled ask, and Bob does not.
    async with _serve(monkeypatch) as second:
        await _connect(second, "1", user=_ALICE)
        await _connect(second, "2", user="u-2")

        alice_settled = await _read_settled(second, "1")
        bob_settled = await _read_settled(second, "2")
        assert len(alice_settled["entries"]) == 1
        assert alice_settled["entries"][0]["callback"]["callbackId"] == cb_id
        assert (
            alice_settled["entries"][0]["callback"]["state"]["output"]["result"][
                "answers"
            ][0]["answer"]
            == "Yes"
        )
        assert bob_settled["entries"] == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_settled_asks_are_shared_across_live_peers_and_skip_hosted_sessions(
    desktop: _Multiplex, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _connect(desktop, "1", user=_ALICE)
    await _connect(desktop, "2", user=_ALICE)
    await _connect(desktop, "3", user=_ALICE)
    async with _serve(monkeypatch) as peer_b:
        await _connect(peer_b, "1", user=_ALICE)

        # Peer A holds a hosted session (must never be recorded in settled asks).
        hosted_sid, hosted_call = await _blocked(
            desktop, "3", "run it", started_by=_BOT_THREAD
        )
        await desktop.request(
            "3",
            "callback/result",
            {
                "sessionId": hosted_sid,
                "result": {"callbackId": _callback_id(hosted_call), "output": _APPROVE},
            },
        )
        await desktop.wait_for_method("3", "turn/completed")

        # Peer A settles one ask inside its pane.
        s1, c1 = await _blocked(desktop, "1", "run it")
        cb1 = _callback_id(c1)
        await desktop.request(
            "1",
            "callback/result",
            {"sessionId": s1, "result": {"callbackId": cb1, "output": _APPROVE}},
        )
        await desktop.wait_for_method("1", "turn/completed")

        # Peer B answers a second ask held by Peer A through the peer link.
        s2, c2 = await _blocked(desktop, "2", "ask me", tools=("ask_user_question",))
        cb2 = _callback_id(c2)
        assert (await _answer(peer_b, "1", s2, cb2, "user_input", _YES))[
            "answered"
        ] is True
        await desktop.wait_for_method("2", "turn/completed")

        settled: dict[str, Any] = {}
        ids: set[str] = set()

        async def both_settled() -> bool:
            nonlocal settled, ids
            settled = await _read_settled(peer_b, "1", limit=10)
            ids = {entry["callback"]["callbackId"] for entry in settled["entries"]}
            return {cb1, cb2}.issubset(ids)

        await peer_b.poll(both_settled, "both settled callbacks")

        assert ids == {cb1, cb2}
        assert settled["unanswered"] == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_settled_asks_hide_archived_sessions_and_forget_deleted_sessions(
    desktop: _Multiplex,
) -> None:
    await _connect(desktop, "1", user=_ALICE)
    await _connect(desktop, "2", user=_ALICE)

    s1, c1 = await _blocked(desktop, "1", "run one")
    cb1 = _callback_id(c1)
    assert (await _answer(desktop, "2", s1, cb1, "approval", _APPROVE))[
        "answered"
    ] is True
    await desktop.wait_for_method("1", "turn/completed")

    s2, c2 = await _blocked(desktop, "2", "run second")
    cb2 = _callback_id(c2)
    assert (await _answer(desktop, "1", s2, cb2, "approval", _APPROVE))[
        "answered"
    ] is True
    await desktop.wait_for_method("2", "turn/completed")

    settled = await _read_settled(desktop, "1", limit=10)
    assert {entry["callback"]["callbackId"] for entry in settled["entries"]} == {
        cb1,
        cb2,
    }

    await desktop.request("2", "session/states/subscribe", {"enabled": True})

    async def mutate(method: str, params: dict[str, Any]) -> None:
        before = len(desktop.received["2"])
        await desktop.request("1", method, params)
        await desktop.wait_for_frames(
            "2",
            f"change after {method}",
            lambda: any(
                frame is not None
                and frame.get("method") == _CHANGED
                and frame["params"].get("sessionId") == s1
                for frame in desktop.received["2"][before:]
            ),
        )

    # Archiving s1 hides its settled ask and notifies subscribers; unarchiving brings it back.
    await mutate("session/archive", {"sessionId": s1, "archived": True})
    after_archive = await _read_settled(desktop, "1", limit=10)
    assert [entry["callback"]["callbackId"] for entry in after_archive["entries"]] == [
        cb2
    ]

    await mutate("session/archive", {"sessionId": s1, "archived": False})
    after_unarchive = await _read_settled(desktop, "1", limit=10)
    assert {
        entry["callback"]["callbackId"] for entry in after_unarchive["entries"]
    } == {cb1, cb2}

    # Deleting s1 scrubs its settled ask from the store on disk and notifies subscribers.
    await mutate("session/delete", {"sessionId": s1})
    after_delete = await _read_settled(desktop, "1", limit=10)
    assert [entry["callback"]["callbackId"] for entry in after_delete["entries"]] == [
        cb2
    ]

    # Verify the on-disk pending-callbacks file(s) actually scrubbed s1.
    from vibe.app_server._settled_callbacks import SETTLED_CALLBACKS_DIR
    from vibe.core.paths import VIBE_HOME

    store_dir = VIBE_HOME.path / SETTLED_CALLBACKS_DIR
    store_files = list(store_dir.glob("*.json"))
    assert store_files
    for store_file in store_files:
        doc = json.loads(store_file.read_text(encoding="utf-8"))
        assert all(item.get("sessionId") != s1 for item in doc["entries"])
        assert any(item.get("sessionId") == s2 for item in doc["entries"])


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_a_change_that_moves_the_settled_history_says_so(
    desktop: _Multiplex,
) -> None:
    """*Prepare*: Alice's listening channel, and a session of hers whose turn
    waits on her approval.
    *Do*: She approves it from the list, then archives, unarchives and deletes
    the session.
    *Assert*: Each notice that follows says the settled history changed; the
    ones for the ask opening and for the turn ending do not.
    """
    await _connect(desktop, "3")
    await _connect(desktop, "1", listens=False)

    def settled_notices() -> list[dict[str, Any]]:
        return [
            frame["params"]
            for frame in desktop.received.get("3", [])
            if isinstance(frame, dict)
            and frame.get("method") == _CHANGED
            and frame["params"].get("settledChanged") is True
        ]

    session_id, call = await _blocked(desktop, "1", "run one")
    await _until_listed(desktop, "3")
    await asyncio.sleep(0.2)
    assert settled_notices() == []

    assert (
        await _answer(
            desktop, "3", session_id, _callback_id(call), "approval", _APPROVE
        )
    )["answered"] is True
    await desktop.wait_for_method("1", "turn/completed")
    await desktop.wait_for_frames(
        "3", "settled answer", lambda: bool(settled_notices())
    )
    await asyncio.sleep(0.2)
    assert settled_notices() == [{"sessionId": session_id, "settledChanged": True}]

    for params in (
        {"sessionId": session_id, "archived": True},
        {"sessionId": session_id, "archived": False},
    ):
        before = len(settled_notices())
        await desktop.request("1", "session/archive", params)
        await desktop.wait_for_frames(
            "3",
            "settled archive change",
            lambda before=before: len(settled_notices()) > before,
        )
        assert settled_notices()[-1] == {
            "sessionId": session_id,
            "settledChanged": True,
        }

    before = len(settled_notices())
    await desktop.request("1", "session/delete", {"sessionId": session_id})
    await desktop.wait_for_frames(
        "3", "settled deletion", lambda: len(settled_notices()) > before
    )
    assert settled_notices()[-1] == {"sessionId": session_id, "settledChanged": True}


def test_open_pending_callbacks_response_omits_next_cursor_for_peer_compatibility() -> (
    None
):
    from vibe.app_server.protocol import PendingCallbacksReadResponse

    dumped = PendingCallbacksReadResponse().model_dump(mode="json", by_alias=True)
    assert "nextCursor" not in dumped


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_settled_asks_reflect_renamed_session_title_and_cross_entrypoint_delete(
    desktop: _Multiplex,
) -> None:
    from vibe.app_server._settled_callbacks import SETTLED_CALLBACKS_DIR
    from vibe.core.paths import VIBE_HOME

    await _connect(desktop, "1", user=_ALICE)
    await _connect(desktop, "2", user=_ALICE)

    s1, c1 = await _blocked(desktop, "1", "run one")
    cb1 = _callback_id(c1)
    assert (await _answer(desktop, "2", s1, cb1, "approval", _APPROVE))[
        "answered"
    ] is True
    await desktop.wait_for_method("1", "turn/completed")

    # Rename the session after the ask settled; settled reads return the live title.
    await desktop.request(
        "1", "session/rename", {"sessionId": s1, "title": "Renamed after approval"}
    )
    renamed = await _read_settled(desktop, "1", limit=10)
    assert [e["title"] for e in renamed["entries"] if e["sessionId"] == s1] == [
        "Renamed after approval"
    ]

    # Close s1 on Desktop, then delete it from another connection/owner (e.g. CLI
    # without Desktop's owner scope); Desktop's on-disk pending-callbacks file is
    # scrubbed and Desktop's listening channel receives session/states/changed.
    await desktop.close_channel("1")
    await desktop.wait_for("1", "close", lambda frame: frame is None)
    await desktop.request("2", "session/states/subscribe", {"enabled": True})
    before_delete = _changes(desktop, "2")
    await desktop.initialize("3", ("approval", "user_input"), account=None)
    await desktop.request("3", "session/delete", {"sessionId": s1})
    await desktop.wait_for(
        "2",
        "session/states/changed",
        lambda frame: (frame or {}).get("params", {}).get("sessionId") == s1,
    )
    assert _changes(desktop, "2") > before_delete

    store_dir = VIBE_HOME.path / SETTLED_CALLBACKS_DIR
    for store_file in store_dir.glob("*.json"):
        doc = json.loads(store_file.read_text(encoding="utf-8"))
        assert all(item.get("sessionId") != s1 for item in doc["entries"])


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_timed_out_approval_is_recorded_as_expired_in_settled_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("VIBE_APPROVAL_TIMEOUT_SECONDS", "1")
    async with _serve(monkeypatch) as desktop:
        await _connect(desktop, "1", user=_ALICE)
        await _connect(desktop, "2", user=_ALICE)

        session_id, call = await _blocked(desktop, "1", "run one")
        callback_id = _callback_id(call)

        await desktop.wait_for_method("1", "turn/completed")
        await _wait_changes(desktop, "2", 1)

        assert await _read(desktop, "2") == []
        settled = await _read_settled(desktop, "2", limit=10)
        entries = [
            e
            for e in settled["entries"]
            if e["sessionId"] == session_id
            and e["callback"]["callbackId"] == callback_id
        ]
        assert len(entries) == 1
        assert entries[0]["callback"]["state"]["status"] == "expired"
        assert entries[0]["callback"]["state"]["reason"]
