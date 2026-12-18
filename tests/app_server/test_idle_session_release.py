"""Sessions that no client views and nothing uses are released once their grace
ends: viewed-only sessions after ``VIEWED_SESSION_RELEASE_GRACE_S``, and any
attached session of a client declaring ``idleSessionRelease`` after
``IDLE_SESSION_RELEASE_GRACE_S``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import dataclasses
import json
from pathlib import Path
import tomllib
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest
import respx
import tomli_w

from tests.app_server.test_parked_sessions import (
    _QUESTION_CALL,
    _close,
    _held,
    _lease,
    _Multiplex,
    _released,
    _sse,
    multiplex,
    persistent_sessions,
)
from tests.conftest import build_test_vibe_config
from tests.constants import (
    CHAT_COMPLETIONS_PATH,
    CONNECTORS_BOOTSTRAP_PATH,
    MISTRAL_BASE_URL,
)
from vibe.app_server import _idle_release, _resident_sessions
from vibe.app_server._host import HostRequestHandler
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._session_hosts import NO_SESSION_HOSTS
from vibe.app_server.client import AppServerClient
from vibe.app_server.models import (
    GoalStatus,
    PublicGoal,
    PublicRetryState,
    PublicSession,
    PublicSessionState,
    PublicTurnQueue,
    PublicTurnQueueEditState,
    PublicTurnStatus,
)
from vibe.app_server.protocol import (
    ClientCapabilities,
    ClientInfo,
    Notification,
    SessionOptions,
    SessionResumeParams,
    SessionStartParams,
    SessionViewParams,
)
from vibe.app_server.server import AppServer
from vibe.app_server.transport import memory_transport_pair
from vibe.core.config import SessionLoggingConfig
from vibe.core.config.harness_files import HarnessFilesManager

__all__ = ["multiplex", "persistent_sessions"]

_VIEWED_GRACE_S = 0.2
_IDLE_GRACE_S = 0.35
# Post-turn work still in flight at the first probe makes the session busy; on a
# loaded CI runner the production 30 s recheck then outlasts the 5 s wait.
_BUSY_RECHECK_S = 0.05


@pytest.fixture(autouse=True)
def short_grace(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        _idle_release, "VIEWED_SESSION_RELEASE_GRACE_S", _VIEWED_GRACE_S
    )
    monkeypatch.setattr(_idle_release, "IDLE_SESSION_RELEASE_GRACE_S", _IDLE_GRACE_S)
    monkeypatch.setattr(_idle_release, "BUSY_RECHECK_S", _BUSY_RECHECK_S)


def _model(respx_mock: respx.MockRouter, *answers: httpx.Response) -> respx.Route:
    respx_mock.get(f"{MISTRAL_BASE_URL}{CONNECTORS_BOOTSTRAP_PATH}").mock(
        return_value=httpx.Response(200, json={"connectors": []})
    )
    respx_mock.get(url__regex=r".*").mock(return_value=httpx.Response(401))
    route = respx_mock.post(f"{MISTRAL_BASE_URL}{CHAT_COMPLETIONS_PATH}")
    if answers:
        route.mock(side_effect=list(answers))
    else:
        route.mock(side_effect=lambda _request: _sse("Done"))
    return route


@pytest.fixture
def model(respx_mock: respx.MockRouter) -> respx.Route:
    return _model(respx_mock)


@pytest.fixture
def question_model(respx_mock: respx.MockRouter) -> respx.Route:
    return _model(respx_mock, _sse("", [_QUESTION_CALL]), _sse("Shipped"))


async def _init_with_idle_release(multiplex: _Multiplex, channel: str) -> None:
    await multiplex.initialize(channel, client_tools={"idleSessionRelease": True})


async def _stored_session(multiplex: _Multiplex, tmp_path: Path) -> str:
    await multiplex.initialize("1")
    started = await multiplex.request("1", "session/start", {"agentConfig": {}})
    session_id = started["state"]["session"]["id"]
    await _send(multiplex, "1", session_id)
    await _close(multiplex, "1")
    await _released(_lease(tmp_path, session_id))
    return session_id


async def _send(multiplex: _Multiplex, channel: str, session_id: str) -> None:
    await multiplex.request(
        channel,
        "turn/start",
        {"sessionId": session_id, "message": [{"type": "text", "text": "go"}]},
    )
    await multiplex.wait_for_method(channel, "turn/completed")


async def _open_for_view(
    multiplex: _Multiplex, channel: str, session_id: str, *, idle_release: bool = False
) -> None:
    await multiplex.initialize(
        channel, client_tools={"idleSessionRelease": True} if idle_release else None
    )
    await multiplex.request(
        channel, "session/resume", {"sessionId": session_id, "viewing": True}
    )


async def _view(
    multiplex: _Multiplex, channel: str, session_id: str, *, viewing: bool
) -> None:
    await multiplex.request(
        channel, "session/view", {"sessionId": session_id, "viewing": viewing}
    )


async def _past_viewed_grace() -> None:
    await asyncio.sleep(_VIEWED_GRACE_S * 4)


async def _past_idle_grace() -> None:
    await asyncio.sleep(_IDLE_GRACE_S * 3)


def _was_released(multiplex: _Multiplex, channel: str) -> bool:
    return "session/released" in multiplex.methods(channel)


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_a_viewed_idle_session_is_released_once_no_one_views_it(
    multiplex: _Multiplex, tmp_path: Path
) -> None:
    session_id = await _stored_session(multiplex, tmp_path)
    await _open_for_view(multiplex, "2", session_id)
    assert _held(_lease(tmp_path, session_id))

    await _view(multiplex, "2", session_id, viewing=False)
    view_end_id = multiplex._next_id

    released = await multiplex.wait_for_method("2", "session/released")
    assert released["params"] == {
        "sessionId": session_id,
        "reason": "not_viewed",
        "lastRequestId": view_end_id,
    }
    await _close(multiplex, "2")
    await _released(_lease(tmp_path, session_id))


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_a_viewed_session_is_kept_while_it_is_viewed(
    multiplex: _Multiplex, tmp_path: Path
) -> None:
    session_id = await _stored_session(multiplex, tmp_path)

    await _open_for_view(multiplex, "2", session_id)
    await _past_viewed_grace()

    assert not _was_released(multiplex, "2")
    assert _held(_lease(tmp_path, session_id))


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_a_view_that_comes_back_within_the_grace_keeps_the_session(
    multiplex: _Multiplex, tmp_path: Path
) -> None:
    session_id = await _stored_session(multiplex, tmp_path)
    await _open_for_view(multiplex, "2", session_id)

    await _view(multiplex, "2", session_id, viewing=False)
    await _view(multiplex, "2", session_id, viewing=True)
    await _past_viewed_grace()

    assert not _was_released(multiplex, "2")
    assert _held(_lease(tmp_path, session_id))


@pytest.mark.asyncio
@pytest.mark.usefixtures("question_model")
async def test_a_viewed_session_is_kept_while_its_turn_waits_on_a_question(
    multiplex: _Multiplex, tmp_path: Path
) -> None:
    await multiplex.initialize("1")
    started = await multiplex.request(
        "1", "session/start", {"agentConfig": {"enabledTools": ["ask_user_question"]}}
    )
    session_id = started["state"]["session"]["id"]
    await multiplex.request(
        "1",
        "turn/start",
        {"sessionId": session_id, "message": [{"type": "text", "text": "ask me"}]},
    )
    await multiplex.accept("1", await multiplex.wait_for_method("1", "callback/call"))
    await _close(multiplex, "1")
    await _open_for_view(multiplex, "2", session_id)
    call = await multiplex.wait_for_method("2", "callback/call")
    await multiplex.accept("2", call)

    await _view(multiplex, "2", session_id, viewing=False)
    await _past_viewed_grace()

    assert not _was_released(multiplex, "2")
    assert _held(_lease(tmp_path, session_id))
    await multiplex.request(
        "2",
        "callback/result",
        {
            "sessionId": session_id,
            "result": {
                "callbackId": call["params"]["callback"]["callbackId"],
                "output": {
                    "type": "user_input",
                    "result": {"answers": [{"question": "Ship it?", "answer": "Yes"}]},
                },
            },
        },
    )
    await multiplex.wait_for_method("2", "turn/completed")


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_reading_auto_fix_for_a_viewed_session_still_lets_it_go(
    multiplex: _Multiplex, tmp_path: Path
) -> None:
    session_id = await _stored_session(multiplex, tmp_path)
    await _open_for_view(multiplex, "2", session_id)

    await multiplex.request("2", "subscriptions/list", {"sessionId": session_id})
    await _view(multiplex, "2", session_id, viewing=False)

    await multiplex.wait_for_method("2", "session/released")


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_a_send_after_the_view_keeps_the_session_without_idle_capability(
    multiplex: _Multiplex, tmp_path: Path
) -> None:
    session_id = await _stored_session(multiplex, tmp_path)
    await _open_for_view(multiplex, "2", session_id)

    await _send(multiplex, "2", session_id)
    await _view(multiplex, "2", session_id, viewing=False)
    await _past_idle_grace()

    assert not _was_released(multiplex, "2")
    assert _held(_lease(tmp_path, session_id))


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_a_session_opened_for_a_send_is_not_released_without_idle_capability(
    multiplex: _Multiplex, tmp_path: Path
) -> None:
    session_id = await _stored_session(multiplex, tmp_path)
    await multiplex.initialize("2")
    await multiplex.request("2", "session/resume", {"sessionId": session_id})

    await _view(multiplex, "2", session_id, viewing=False)
    await _past_idle_grace()

    assert not _was_released(multiplex, "2")
    assert _held(_lease(tmp_path, session_id))


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_a_released_session_opens_again_on_the_next_view(
    multiplex: _Multiplex, tmp_path: Path
) -> None:
    session_id = await _stored_session(multiplex, tmp_path)
    await _open_for_view(multiplex, "2", session_id)
    await _view(multiplex, "2", session_id, viewing=False)
    await multiplex.wait_for_method("2", "session/released")
    await _close(multiplex, "2")
    await _released(_lease(tmp_path, session_id))

    await _open_for_view(multiplex, "3", session_id)
    await _send(multiplex, "3", session_id)

    assert _held(_lease(tmp_path, session_id))
    read = await multiplex.request("3", "session/read", {"sessionId": session_id})
    assert read["state"]["turns"][-1]["status"] == "completed"


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_a_send_racing_the_release_runs_before_the_session_closes(
    multiplex: _Multiplex, tmp_path: Path
) -> None:
    session_id = await _stored_session(multiplex, tmp_path)
    await _open_for_view(multiplex, "2", session_id)
    await _view(multiplex, "2", session_id, viewing=False)
    await multiplex.wait_for_method("2", "session/released")

    await _send(multiplex, "2", session_id)
    await _close(multiplex, "2")

    await _released(_lease(tmp_path, session_id))
    await _open_for_view(multiplex, "3", session_id)
    read = await multiplex.request("3", "session/read", {"sessionId": session_id})
    assert len(read["state"]["history"]) == 4
    assert read["state"]["turns"][-1]["status"] == "completed"


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_a_session_kept_for_a_view_that_crossed_the_release_is_released_later(
    multiplex: _Multiplex, tmp_path: Path
) -> None:
    session_id = await _stored_session(multiplex, tmp_path)
    await _open_for_view(multiplex, "2", session_id)
    await _view(multiplex, "2", session_id, viewing=False)
    await multiplex.wait_for_method("2", "session/released")

    await _view(multiplex, "2", session_id, viewing=True)
    await _view(multiplex, "2", session_id, viewing=False)

    await multiplex.wait_for(
        "2",
        "a second session/released",
        lambda _frame: multiplex.methods("2").count("session/released") == 2,
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_a_started_session_is_released_when_idle_after_turn_completion(
    multiplex: _Multiplex, tmp_path: Path
) -> None:
    await _init_with_idle_release(multiplex, "1")
    started = await multiplex.request("1", "session/start", {"agentConfig": {}})
    session_id = started["state"]["session"]["id"]
    await _view(multiplex, "1", session_id, viewing=True)
    await _send(multiplex, "1", session_id)
    assert _held(_lease(tmp_path, session_id))

    await _view(multiplex, "1", session_id, viewing=False)
    view_end_id = multiplex._next_id

    released = await multiplex.wait_for_method("1", "session/released")
    assert released["params"] == {
        "sessionId": session_id,
        "reason": "idle",
        "lastRequestId": view_end_id,
    }
    await _close(multiplex, "1")
    await _released(_lease(tmp_path, session_id))

    await _init_with_idle_release(multiplex, "2")
    await multiplex.request("2", "session/resume", {"sessionId": session_id})
    await _send(multiplex, "2", session_id)
    read = await multiplex.request("2", "session/read", {"sessionId": session_id})
    assert len(read["state"]["history"]) == 4
    assert read["state"]["turns"][-1]["status"] == "completed"


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_a_send_on_a_viewed_session_switches_to_the_idle_grace_when_capable(
    multiplex: _Multiplex, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_idle_release, "VIEWED_SESSION_RELEASE_GRACE_S", 0.05)
    monkeypatch.setattr(_idle_release, "IDLE_SESSION_RELEASE_GRACE_S", 0.4)
    session_id = await _stored_session(multiplex, tmp_path)
    await _open_for_view(multiplex, "2", session_id, idle_release=True)

    await _send(multiplex, "2", session_id)
    await _view(multiplex, "2", session_id, viewing=False)
    await asyncio.sleep(0.15)
    assert not _was_released(multiplex, "2")

    released = await multiplex.wait_for_method("2", "session/released")
    assert released["params"]["reason"] == "idle"
    assert released["params"]["sessionId"] == session_id


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_resumed_continued_and_forked_sessions_release_when_idle_and_unviewed(
    multiplex: _Multiplex, tmp_path: Path
) -> None:
    session_id = await _stored_session(multiplex, tmp_path)

    # session/resume (non-viewing)
    await _init_with_idle_release(multiplex, "2")
    await multiplex.request("2", "session/resume", {"sessionId": session_id})
    released = await multiplex.wait_for_method("2", "session/released")
    assert released["params"]["reason"] == "idle"
    await _close(multiplex, "2")
    await _released(_lease(tmp_path, session_id))

    # session/continue
    await _init_with_idle_release(multiplex, "3")
    await multiplex.request("3", "session/continue", {})
    released = await multiplex.wait_for_method("3", "session/released")
    assert released["params"]["reason"] == "idle"
    await _close(multiplex, "3")
    await _released(_lease(tmp_path, session_id))

    # session/fork (attach=True)
    await _init_with_idle_release(multiplex, "4")
    forked = await multiplex.request(
        "4", "session/fork", {"sourceSessionId": session_id, "attach": True}
    )
    fork_id = forked["state"]["session"]["id"]
    released = await multiplex.wait_for_method("4", "session/released")
    assert released["params"]["sessionId"] == fork_id
    assert released["params"]["reason"] == "idle"
    await _close(multiplex, "4")
    await _released(_lease(tmp_path, fork_id))


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_a_started_session_is_not_released_without_idle_capability(
    multiplex: _Multiplex, tmp_path: Path
) -> None:
    await multiplex.initialize("1")
    started = await multiplex.request("1", "session/start", {"agentConfig": {}})
    session_id = started["state"]["session"]["id"]
    await _send(multiplex, "1", session_id)

    await _past_idle_grace()

    assert not _was_released(multiplex, "1")
    assert _held(_lease(tmp_path, session_id))


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_an_ephemeral_unpromoted_session_is_not_released(
    multiplex: _Multiplex, tmp_path: Path
) -> None:
    await _init_with_idle_release(multiplex, "1")
    started = await multiplex.request("1", "session/start", {"agentConfig": {}})
    session_id = started["state"]["session"]["id"]

    await _past_idle_grace()

    assert not _was_released(multiplex, "1")

    # Once promoted by a turn, idle release takes effect.
    await _send(multiplex, "1", session_id)
    released = await multiplex.wait_for_method("1", "session/released")
    assert released["params"]["sessionId"] == session_id
    assert released["params"]["reason"] == "idle"


@pytest.mark.asyncio
async def test_a_live_root_background_process_blocks_idle_release(
    multiplex: _Multiplex,
    respx_mock: respx.MockRouter,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_idle_release, "BUSY_RECHECK_S", 0.05)
    call_start = {
        "id": "call_start",
        "index": 0,
        "function": {
            "name": "run_typescript",
            "arguments": json.dumps({
                "code": (
                    "async function main() { return tools.process.start("
                    "{command: 'sleep 30'}); }"
                )
            }),
        },
    }
    _model(respx_mock, _sse("", [call_start]), _sse("Started process"))
    await _init_with_idle_release(multiplex, "1")
    started = await multiplex.request(
        "1",
        "session/start",
        {"agentConfig": {"cwd": str(tmp_path), "autoApprove": True}},
    )
    session_id = started["state"]["session"]["id"]
    await _send(multiplex, "1", session_id)
    read = await multiplex.request("1", "session/read", {"sessionId": session_id})
    running = [
        p for p in read["state"]["backgroundProcesses"] if p["status"] == "running"
    ]
    assert len(running) == 1
    process_id = running[0]["processId"]

    await _past_idle_grace()
    assert not _was_released(multiplex, "1")

    await multiplex.request(
        "1",
        "session/backgroundProcess/stop",
        {"sessionId": session_id, "processId": process_id},
    )
    released = await multiplex.wait_for_method("1", "session/released")
    assert released["params"]["sessionId"] == session_id
    assert released["params"]["reason"] == "idle"
    await _close(multiplex, "1")
    await _released(_lease(tmp_path, session_id))


@pytest.mark.asyncio
async def test_a_live_subagent_background_process_blocks_idle_release(
    multiplex: _Multiplex,
    respx_mock: respx.MockRouter,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_idle_release, "BUSY_RECHECK_S", 0.05)
    child_start_process = {
        "id": "call_child_proc",
        "index": 0,
        "function": {
            "name": "run_typescript",
            "arguments": json.dumps({
                "code": (
                    "async function main() { return tools.process.start("
                    "{command: 'sleep 30'}); }"
                )
            }),
        },
    }
    root_spawn = {
        "id": "call_spawn",
        "index": 0,
        "function": {
            "name": "run_typescript",
            "arguments": json.dumps({
                "code": (
                    "async function main() { return await tools.agents.spawn("
                    "{name: 'worker', instructions: 'Run the task.', message: 'start sleep'}); }"
                )
            }),
        },
    }
    root_wait = {
        "id": "call_wait",
        "index": 0,
        "function": {"name": "wait", "arguments": json.dumps({"timeout_ms": 5000})},
    }

    def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        messages = body.get("messages", [])
        text = json.dumps(messages)
        first_user = next(
            (m.get("content", "") for m in messages if m.get("role") == "user"), ""
        )
        if first_user == "start sleep" or (
            isinstance(first_user, list) and "start sleep" in json.dumps(first_user)
        ):
            if "call_child_proc" in text:
                return _sse("Child process started.")
            return _sse("", [child_start_process])
        if "Child process started." in text:
            return _sse("Root done.")
        if "call_spawn" in text:
            return _sse("", [root_wait])
        return _sse("", [root_spawn])

    respx_mock.get(f"{MISTRAL_BASE_URL}{CONNECTORS_BOOTSTRAP_PATH}").mock(
        return_value=httpx.Response(200, json={"connectors": []})
    )
    respx_mock.get(url__regex=r".*").mock(return_value=httpx.Response(401))
    respx_mock.post(f"{MISTRAL_BASE_URL}{CHAT_COMPLETIONS_PATH}").mock(
        side_effect=respond
    )

    await _init_with_idle_release(multiplex, "1")
    started = await multiplex.request(
        "1",
        "session/start",
        {"agentConfig": {"cwd": str(tmp_path), "autoApprove": True}},
    )
    session_id = started["state"]["session"]["id"]
    await _send(multiplex, "1", session_id)
    root_read = await multiplex.request("1", "session/read", {"sessionId": session_id})
    assert root_read["state"]["backgroundProcesses"] == []
    [child] = root_read["state"]["childSessions"]
    child_id = child["id"]
    child_read = await multiplex.request("1", "session/read", {"sessionId": child_id})
    running = [
        p
        for p in child_read["state"]["backgroundProcesses"]
        if p["status"] == "running"
    ]
    assert len(running) == 1
    process_id = running[0]["processId"]

    # Both root and subagent turns finished, only subagent PTY is still alive.
    await _past_idle_grace()
    assert not _was_released(multiplex, "1")

    await multiplex.request(
        "1",
        "session/backgroundProcess/stop",
        {"sessionId": child_id, "processId": process_id},
    )
    released = await multiplex.wait_for_method("1", "session/released")
    assert released["params"]["sessionId"] == session_id
    assert released["params"]["reason"] == "idle"
    await _close(multiplex, "1")
    await _released(_lease(tmp_path, session_id))


@pytest.mark.asyncio
async def test_turn_completion_while_unviewed_resets_the_full_idle_grace(
    multiplex: _Multiplex,
    respx_mock: respx.MockRouter,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    grace_s = 0.45
    monkeypatch.setattr(_idle_release, "IDLE_SESSION_RELEASE_GRACE_S", grace_s)
    monkeypatch.setattr(_idle_release, "BUSY_RECHECK_S", 0.05)

    release_turn = asyncio.Event()
    turn_started = asyncio.Event()
    call_count = 0

    async def respond(_request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        if call_count == 2:
            turn_started.set()
            await release_turn.wait()
        return _sse("Done")

    respx_mock.get(f"{MISTRAL_BASE_URL}{CONNECTORS_BOOTSTRAP_PATH}").mock(
        return_value=httpx.Response(200, json={"connectors": []})
    )
    respx_mock.get(url__regex=r".*").mock(return_value=httpx.Response(401))
    respx_mock.post(f"{MISTRAL_BASE_URL}{CHAT_COMPLETIONS_PATH}").mock(
        side_effect=respond
    )

    await _init_with_idle_release(multiplex, "1")
    started = await multiplex.request("1", "session/start", {"agentConfig": {}})
    session_id = started["state"]["session"]["id"]
    await _send(multiplex, "1", session_id)

    # Start a second turn, then switch away before it finishes.
    await multiplex.request(
        "1",
        "turn/start",
        {"sessionId": session_id, "message": [{"type": "text", "text": "slow"}]},
    )
    await asyncio.wait_for(turn_started.wait(), 5)
    await _view(multiplex, "1", session_id, viewing=False)

    # Wait 60% of the grace while the turn is running, then complete the turn.
    await asyncio.sleep(grace_s * 0.6)
    release_turn.set()
    await multiplex.wait_for(
        "1",
        "second turn completed",
        lambda _f: multiplex.methods("1").count("turn/completed") == 2,
    )
    completed_at = asyncio.get_running_loop().time()

    released = await multiplex.wait_for_method("1", "session/released")
    released_at = asyncio.get_running_loop().time()

    assert released["params"]["reason"] == "idle"
    # Must wait nearly a full grace after turn completion, not the remaining 40%.
    assert released_at - completed_at >= grace_s * 0.85


@pytest.mark.asyncio
async def test_target_runtime_idle_release_unlocks_stage_two_unload(
    tmp_path: Path, process_services: ProcessServices, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Releasing the app-server channel drops the target stream follower so
    ``LocalSessionManager`` can run Stage 2 (drop record & free lock).
    """
    from mistralai.vibe.harness.app_server.session import (
        local_manager as target_local_manager,
    )
    from mistralai.vibe.harness.runtime.hosts.local.residency import (
        LocalSessionResidencyPolicy,
    )

    from tests.app_server.test_unified_harness_backend_adapter import (
        _harness_backend_host,
    )
    from vibe.app_server import _target_session_store

    monkeypatch.setattr(_idle_release, "IDLE_SESSION_RELEASE_GRACE_S", 0.25)
    monkeypatch.setattr(_idle_release, "BUSY_RECHECK_S", 0.05)

    real_manager_cls = target_local_manager.LocalSessionManager
    created_managers: list[Any] = []

    def short_idle_manager(*args: Any, **kwargs: Any) -> Any:
        policy = kwargs.get("residency_policy") or LocalSessionResidencyPolicy()
        kwargs["residency_policy"] = dataclasses.replace(
            policy, idle_timeout_seconds=0.05
        )
        manager = real_manager_cls(*args, **kwargs)
        created_managers.append(manager)
        return manager

    monkeypatch.setattr(
        _target_session_store, "LocalSessionManager", short_idle_manager
    )

    # The target reads its model facts with HTTPX, and sends completions through
    # the Mistral SDK on HTTPX2: each transport needs its own mocker.
    with (
        respx.mock(
            using="httpcore", assert_all_mocked=False, assert_all_called=False
        ) as router,
        respx.mock(assert_all_called=False) as completions,
    ):
        router.get(f"{MISTRAL_BASE_URL}{CONNECTORS_BOOTSTRAP_PATH}").mock(
            return_value=httpx.Response(200, json={"connectors": []})
        )
        router.get(url__regex=rf"^{MISTRAL_BASE_URL}/v1/models/.*").mock(
            return_value=httpx.Response(
                200,
                json={
                    "id": "mistral-medium-latest",
                    "max_context_length": 128_000,
                    "capabilities": {"vision": False},
                },
            )
        )
        completions.post(f"{MISTRAL_BASE_URL}{CHAT_COMPLETIONS_PATH}").mock(
            side_effect=lambda _request: _sse("Target done")
        )

        config = build_test_vibe_config(
            session_logging=SessionLoggingConfig(enabled=True, save_dir=str(tmp_path)),
            experimental_target_runtime=True,
        )
        host = _harness_backend_host(config)
        client_transport, server_transport = memory_transport_pair()
        server = AppServer(
            server_transport,
            oidc_tenants=process_services.oidc_tenants,
            platform_credential_lenders=process_services.platform_credential_lenders,
            session_backend_host_factory=lambda _: host,
            host_handler=HostRequestHandler(
                HarnessFilesManager(sources=("user", "project")),
                org_config=process_services.org_config,
                worktrees=process_services.worktrees,
                experiments=process_services.experiments,
                model_catalog=process_services.model_catalog,
                session_configs=process_services.session_configs,
            ),
            session_hosts=NO_SESSION_HOSTS,
        )

        released_event = asyncio.Event()
        released_params: list[dict[str, Any]] = []
        turn_done = asyncio.Event()

        client = AppServerClient(
            client_transport,
            run_peer=lambda: server.serve_connection(
                server_transport, close_on_disconnect=True
            ),
        )

        async def pump_incoming() -> None:
            async for message in client.incoming():
                if not isinstance(message, Notification):
                    continue
                if message.method == "turn/completed":
                    turn_done.set()
                elif message.method == "session/released":
                    released_params.append(dict(message.params))
                    released_event.set()

        pump = asyncio.create_task(pump_incoming())
        try:
            await client.initialize(
                ClientInfo(name="desktop", version="1"),
                capabilities=ClientCapabilities(idle_session_release=True),
            )
            await client.notify("initialized")
            started = await client.request(
                "session/start",
                SessionStartParams(agent_config=SessionOptions(cwd=str(tmp_path))),
            )
            session_id = started["state"]["session"]["id"]
            await client.request(
                "session/view", SessionViewParams(session_id=session_id, viewing=True)
            )
            await client.request(
                "turn/start",
                {
                    "sessionId": session_id,
                    "message": [{"type": "text", "text": "hello target"}],
                },
            )
            await asyncio.wait_for(turn_done.wait(), 5)

            assert len(created_managers) == 1
            manager = created_managers[0]
            # Stage 1 unloads after 50ms, but while the channel is held open the
            # stream follower prevents Stage 2 from dropping the record and lock.
            await asyncio.sleep(0.2)
            assert session_id in manager._sessions.records
            assert not manager._sessions.records[session_id].closed

            # User stops viewing -> idle eviction fires -> client closes channel.
            await client.request(
                "session/view", SessionViewParams(session_id=session_id, viewing=False)
            )
            await asyncio.wait_for(released_event.wait(), 3)
            assert released_params[0]["reason"] == "idle"
            await client.close()

            # Closing the channel frees the target session lock so a new channel
            # can cleanly resume it and run another turn.
            host2 = _harness_backend_host(config)
            client2_transport, server2_transport = memory_transport_pair()
            server2 = AppServer(
                server2_transport,
                oidc_tenants=process_services.oidc_tenants,
                platform_credential_lenders=process_services.platform_credential_lenders,
                session_backend_host_factory=lambda _: host2,
                host_handler=HostRequestHandler(
                    HarnessFilesManager(sources=("user", "project")),
                    org_config=process_services.org_config,
                    worktrees=process_services.worktrees,
                    experiments=process_services.experiments,
                    model_catalog=process_services.model_catalog,
                    session_configs=process_services.session_configs,
                ),
                session_hosts=NO_SESSION_HOSTS,
            )
            client2 = AppServerClient(
                client2_transport,
                run_peer=lambda: server2.serve_connection(
                    server2_transport, close_on_disconnect=True
                ),
            )
            try:
                await client2.initialize(
                    ClientInfo(name="desktop", version="1"),
                    capabilities=ClientCapabilities(idle_session_release=True),
                )
                await client2.notify("initialized")
                resumed = await client2.request(
                    "session/resume", SessionResumeParams(session_id=session_id)
                )
                assert resumed["state"]["session"]["id"] == session_id
            finally:
                await client2.close()
        finally:
            pump.cancel()
            await asyncio.gather(pump, return_exceptions=True)


class _Root:
    session_id = "session-1"
    ephemeral = False
    has_turn_work = False
    has_tree_turn_work = False
    has_tree_active_work = False
    has_scheduled_loops = False
    has_subscription_work = False
    runs_loop_turn = False
    turn_end_actions = False

    def keeps_open_for_turn_end_actions(self) -> bool:
        return self.turn_end_actions


def _state(**changes: object) -> PublicSessionState:
    session = PublicSession.model_construct(
        id="session-1",
        loops=changes.pop("loops", []),
        goal=changes.pop("goal", None),
        owes_reply=changes.pop("owes_reply", False),
    )
    return PublicSessionState.model_construct(
        session=session,
        is_quiescent=changes.pop("is_quiescent", True),
        turns=changes.pop("turns", []),
        active_callbacks=changes.pop("active_callbacks", []),
        background_processes=changes.pop("background_processes", []),
        turn_queue=changes.pop("turn_queue", PublicTurnQueue()),
        retrying=changes.pop("retrying", None),
    )


def _goal(status: GoalStatus) -> PublicGoal:
    return PublicGoal(
        goal_id="goal-1",
        revision=1,
        objective_revision=1,
        objective="Ship it",
        status=status,
        created_at=1,
        updated_at=1,
    )


def test_an_unused_session_is_idle() -> None:
    assert _idle_release.is_unused(cast(Any, _Root()), _state())
    assert _idle_release.is_unused(cast(Any, _Root()), _state(is_quiescent=None))


@pytest.mark.parametrize(
    "status",
    [
        GoalStatus.PAUSED,
        GoalStatus.BLOCKED,
        GoalStatus.COMPLETE,
        GoalStatus.BUDGET_LIMITED,
        GoalStatus.USAGE_LIMITED,
    ],
)
def test_a_non_active_goal_does_not_block_release(status: GoalStatus) -> None:
    assert _idle_release.is_unused(cast(Any, _Root()), _state(goal=_goal(status)))


@pytest.mark.parametrize(
    "state",
    [
        pytest.param(
            _state(turns=[SimpleNamespace(status=PublicTurnStatus.IN_PROGRESS)]),
            id="a running turn",
        ),
        pytest.param(_state(is_quiescent=False), id="a non-quiescent session"),
        pytest.param(
            _state(
                retrying=PublicRetryState.model_construct(
                    turn_id="turn-1", category="rate_limit", detail="429"
                )
            ),
            id="a retrying turn",
        ),
        pytest.param(
            _state(turn_queue=PublicTurnQueue.model_construct(items=[object()])),
            id="a queued turn",
        ),
        pytest.param(
            _state(
                turn_queue=PublicTurnQueue.model_construct(
                    items=[object()], paused=True
                )
            ),
            id="a paused turn queue",
        ),
        pytest.param(
            _state(
                turn_queue=PublicTurnQueue.model_construct(
                    items=[], editing=PublicTurnQueueEditState(queue_item_id="q-1")
                )
            ),
            id="a queued turn edit",
        ),
        pytest.param(_state(active_callbacks=[object()]), id="a pending question"),
        pytest.param(_state(loops=[object()]), id="a loop"),
        pytest.param(_state(goal=_goal(GoalStatus.ACTIVE)), id="an active goal"),
        pytest.param(_state(owes_reply=True), id="an owed reply"),
        pytest.param(
            _state(background_processes=[SimpleNamespace(status="running")]),
            id="a live process",
        ),
    ],
)
def test_a_session_in_use_is_not_idle(state: PublicSessionState) -> None:
    assert not _idle_release.is_unused(cast(Any, _Root()), state)


@pytest.mark.parametrize(
    "flag",
    [
        "ephemeral",
        "has_tree_turn_work",
        "has_tree_active_work",
        "has_scheduled_loops",
        "has_subscription_work",
    ],
)
def test_a_session_with_backend_work_or_ephemeral_is_not_idle(flag: str) -> None:
    root = _Root()
    setattr(root, flag, True)
    assert not _idle_release.is_unused(cast(Any, root), _state())


def test_a_session_archiving_what_it_started_is_not_idle() -> None:
    root = _Root()
    root.turn_end_actions = True
    assert not _idle_release.is_unused(cast(Any, root), _state())


@pytest.mark.asyncio
async def test_an_archived_session_no_one_views_is_released_soon(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_idle_release, "ARCHIVED_SESSION_RELEASE_GRACE_S", 0.05)
    reasons: list[str] = []
    released = asyncio.Event()

    async def idle() -> bool:
        return True

    async def release(reason: _idle_release.ReleaseReason) -> None:
        reasons.append(reason)
        released.set()

    tracker = _idle_release.IdleSessionRelease(
        idle=idle, release=release, received=lambda: None
    )
    tracker.opened(viewing=False, idle_enabled=True)

    tracker.archived(True)

    await asyncio.wait_for(released.wait(), 1.0)
    assert reasons == ["idle"]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["viewed", "restored"])
async def test_an_archived_session_viewed_or_restored_is_kept(
    monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    monkeypatch.setattr(_idle_release, "ARCHIVED_SESSION_RELEASE_GRACE_S", 0.1)
    reasons: list[str] = []

    async def idle() -> bool:
        return True

    async def release(reason: _idle_release.ReleaseReason) -> None:
        reasons.append(reason)

    tracker = _idle_release.IdleSessionRelease(
        idle=idle, release=release, received=lambda: None
    )
    tracker.opened(viewing=False, idle_enabled=True)
    tracker.archived(True)

    if change == "viewed":
        tracker.viewing(True)
    else:
        tracker.archived(False)
    await asyncio.sleep(0.3)

    assert reasons == []
    tracker.stop()


@pytest.mark.asyncio
async def test_a_viewed_session_busy_at_the_grace_is_released_soon_after_it_settles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_idle_release, "VIEWED_SESSION_RELEASE_GRACE_S", 1.0)
    monkeypatch.setattr(_idle_release, "BUSY_RECHECK_S", 0.05)
    checks: list[float] = []
    reasons: list[str] = []
    released = asyncio.Event()

    async def idle() -> bool:
        checks.append(asyncio.get_running_loop().time())
        return len(checks) > 1

    async def release(reason: _idle_release.ReleaseReason) -> None:
        reasons.append(reason)
        released.set()

    tracker = _idle_release.IdleSessionRelease(
        idle=idle, release=release, received=lambda: None
    )
    start = asyncio.get_running_loop().time()
    tracker.opened(viewing=True, idle_enabled=True)
    tracker.viewing(False)

    await asyncio.wait_for(released.wait(), 1.5)
    assert reasons == ["not_viewed"]
    assert checks[1] - start < 1.5


@pytest.mark.asyncio
async def test_an_idle_session_busy_at_the_grace_waits_a_full_grace_after_settling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    grace_s = 0.25
    monkeypatch.setattr(_idle_release, "IDLE_SESSION_RELEASE_GRACE_S", grace_s)
    monkeypatch.setattr(_idle_release, "BUSY_RECHECK_S", 0.03)
    checks = 0
    settled_at: float | None = None
    reasons: list[str] = []
    released = asyncio.Event()

    async def idle() -> bool:
        nonlocal checks, settled_at
        checks += 1
        if checks <= 2:
            return False
        if settled_at is None:
            settled_at = asyncio.get_running_loop().time()
        return True

    async def release(reason: _idle_release.ReleaseReason) -> None:
        reasons.append(reason)
        released.set()

    tracker = _idle_release.IdleSessionRelease(
        idle=idle, release=release, received=lambda: None
    )
    tracker.opened(viewing=False, idle_enabled=True)

    await asyncio.wait_for(released.wait(), 2.0)
    released_at = asyncio.get_running_loop().time()
    assert reasons == ["idle"]
    assert settled_at is not None
    assert released_at - settled_at >= grace_s * 0.85


@pytest.mark.asyncio
async def test_requests_while_unviewed_reset_the_idle_grace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    grace_s = 0.25
    monkeypatch.setattr(_idle_release, "IDLE_SESSION_RELEASE_GRACE_S", grace_s)
    released = asyncio.Event()

    async def idle() -> bool:
        return True

    async def release(_reason: _idle_release.ReleaseReason) -> None:
        released.set()

    tracker = _idle_release.IdleSessionRelease(
        idle=idle, release=release, received=lambda: None
    )
    tracker.opened(viewing=False, idle_enabled=True)
    await asyncio.sleep(grace_s * 0.6)
    reset_at = asyncio.get_running_loop().time()
    tracker.requested("session/read")

    await asyncio.wait_for(released.wait(), 2.0)
    released_at = asyncio.get_running_loop().time()
    assert released_at - reset_at >= grace_s * 0.85


@pytest.mark.asyncio
async def test_a_request_received_during_the_idle_check_postpones_the_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_idle_release, "VIEWED_SESSION_RELEASE_GRACE_S", 0.01)
    monkeypatch.setattr(_idle_release, "BUSY_RECHECK_S", 0.01)
    last_request_id = 1
    checks = 0
    released_after_checks: list[int] = []
    released = asyncio.Event()

    async def idle() -> bool:
        nonlocal last_request_id, checks
        checks += 1
        if checks == 1:
            last_request_id = 2
        return True

    async def release(_reason: _idle_release.ReleaseReason) -> None:
        released_after_checks.append(checks)
        released.set()

    tracker = _idle_release.IdleSessionRelease(
        idle=idle, release=release, received=lambda: last_request_id
    )
    tracker.opened(viewing=True, idle_enabled=False)
    tracker.viewing(False)

    await asyncio.wait_for(released.wait(), 1)
    assert released_after_checks == [2]


@pytest.mark.asyncio
async def test_a_client_that_disconnects_takes_its_idle_release_with_it(
    tmp_path: Path, process_services: ProcessServices, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.app_server.test_unified_harness_backend_adapter import (
        _harness_backend_host,
    )

    config = build_test_vibe_config(
        session_logging=SessionLoggingConfig(enabled=True, save_dir=str(tmp_path))
    )
    host = _harness_backend_host(config)
    session_id = (await host.start(SessionStartParams())).backend.session_id
    checks_after_disconnect: list[bool] = []
    check = AppServer._idle_for_release

    async def counted(self: AppServer) -> bool:
        checks_after_disconnect.append(True)
        return await check(self)

    monkeypatch.setattr(AppServer, "_idle_for_release", counted)
    client_transport, server_transport = memory_transport_pair()
    server = AppServer(
        server_transport,
        oidc_tenants=process_services.oidc_tenants,
        platform_credential_lenders=process_services.platform_credential_lenders,
        session_backend_host_factory=lambda _: host,
        host_handler=HostRequestHandler(
            HarnessFilesManager(sources=("user", "project")),
            org_config=process_services.org_config,
            worktrees=process_services.worktrees,
            experiments=process_services.experiments,
            model_catalog=process_services.model_catalog,
            session_configs=process_services.session_configs,
        ),
        session_hosts=NO_SESSION_HOSTS,
    )

    first = AppServerClient(
        client_transport,
        run_peer=lambda: server.serve_connection(
            server_transport, close_on_disconnect=False
        ),
    )
    await first.initialize(
        ClientInfo(name="desktop", version="1"),
        capabilities=ClientCapabilities(idle_session_release=True),
    )
    await first.notify("initialized")
    await first.request(
        "session/resume", SessionResumeParams(session_id=session_id, viewing=True)
    )
    await first.request(
        "session/view", SessionViewParams(session_id=session_id, viewing=False)
    )

    await first.close()
    checks_after_disconnect.clear()
    try:
        await _past_idle_grace()
    finally:
        await server.close()

    assert checks_after_disconnect == []


@pytest.mark.asyncio
async def test_in_flight_delete_blocks_idle_release(
    tmp_path: Path, process_services: ProcessServices
) -> None:
    from tests.app_server.test_unified_harness_backend_adapter import (
        _harness_backend_host,
    )

    config = build_test_vibe_config(
        session_logging=SessionLoggingConfig(enabled=True, save_dir=str(tmp_path))
    )
    host = _harness_backend_host(config)
    _, server_transport = memory_transport_pair()
    server = AppServer(
        server_transport,
        oidc_tenants=process_services.oidc_tenants,
        platform_credential_lenders=process_services.platform_credential_lenders,
        session_backend_host_factory=lambda _: host,
        host_handler=HostRequestHandler(
            HarnessFilesManager(sources=("user", "project")),
            org_config=process_services.org_config,
            worktrees=process_services.worktrees,
            experiments=process_services.experiments,
            model_catalog=process_services.model_catalog,
            session_configs=process_services.session_configs,
        ),
        session_hosts=NO_SESSION_HOSTS,
    )
    server._root = cast(Any, _Root())
    gate = asyncio.Event()
    delete_task: asyncio.Task[Any] = asyncio.create_task(gate.wait())
    server._backend_deletes[delete_task] = None
    try:
        assert not await server._idle_for_release()
    finally:
        gate.set()
        await delete_task
        server._backend_deletes.pop(delete_task, None)
        server._root = None
        await server.close()


@pytest.mark.asyncio
async def test_non_turn_busy_work_finishing_before_grace_still_gets_full_grace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    grace_s = 0.3
    monkeypatch.setattr(_idle_release, "IDLE_SESSION_RELEASE_GRACE_S", grace_s)
    monkeypatch.setattr(_idle_release, "BUSY_RECHECK_S", 0.04)
    busy = True
    settled_at: float | None = None
    reasons: list[str] = []
    released = asyncio.Event()

    async def idle() -> bool:
        return not busy

    async def release(reason: _idle_release.ReleaseReason) -> None:
        reasons.append(reason)
        released.set()

    tracker = _idle_release.IdleSessionRelease(
        idle=idle, release=release, received=lambda: None
    )
    tracker.opened(viewing=False, idle_enabled=True)

    await asyncio.sleep(grace_s * 0.6)
    busy = False
    settled_at = asyncio.get_running_loop().time()

    await asyncio.wait_for(released.wait(), 2.0)
    released_at = asyncio.get_running_loop().time()
    assert reasons == ["idle"]
    assert settled_at is not None
    assert released_at - settled_at >= grace_s * 0.85


@pytest.mark.asyncio
async def test_idle_check_skips_state_read_when_backend_reports_work(
    tmp_path: Path, process_services: ProcessServices
) -> None:
    from tests.app_server.test_unified_harness_backend_adapter import (
        _harness_backend_host,
    )

    config = build_test_vibe_config(
        session_logging=SessionLoggingConfig(enabled=True, save_dir=str(tmp_path))
    )
    host = _harness_backend_host(config)
    _, server_transport = memory_transport_pair()
    server = AppServer(
        server_transport,
        oidc_tenants=process_services.oidc_tenants,
        platform_credential_lenders=process_services.platform_credential_lenders,
        session_backend_host_factory=lambda _: host,
        host_handler=HostRequestHandler(
            HarnessFilesManager(sources=("user", "project")),
            org_config=process_services.org_config,
            worktrees=process_services.worktrees,
            experiments=process_services.experiments,
            model_catalog=process_services.model_catalog,
            session_configs=process_services.session_configs,
        ),
        session_hosts=NO_SESSION_HOSTS,
    )
    reads = 0

    class _BusyRoot(_Root):
        ephemeral = True

        async def read(self, _params: object) -> object:
            nonlocal reads
            reads += 1
            raise AssertionError("read should not be called")

    server._root = cast(Any, _BusyRoot())
    try:
        assert not await server._idle_for_release()
        assert reads == 0
    finally:
        server._root = None
        await server.close()


@pytest.mark.asyncio
async def test_a_subagent_scheduled_loop_blocks_idle_release(tmp_path: Path) -> None:
    from tests.app_server.test_unified_harness_backend_adapter import (
        _harness_backend_host,
    )

    config = build_test_vibe_config(
        session_logging=SessionLoggingConfig(enabled=True, save_dir=str(tmp_path))
    )
    host = _harness_backend_host(config)
    lifecycle = await host.start(SessionStartParams())
    adapter = cast(Any, lifecycle.backend)
    live_child = SimpleNamespace(
        child_session_id="child-live", state=SimpleNamespace(type="idle")
    )
    gone_child = SimpleNamespace(
        child_session_id="child-gone", state=SimpleNamespace(type="tombstone")
    )
    records = [live_child, gone_child]
    adapter._host = SimpleNamespace(
        child_session_records=lambda _root_id: tuple(records)
    )
    try:
        assert not adapter.has_scheduled_loops

        gone_loops = await adapter.child_cron_scheduler("child-gone")
        await gone_loops.create("60s", "Stale\nGone child")
        assert not adapter.has_scheduled_loops

        live_loops = await adapter.child_cron_scheduler("child-live")
        await live_loops.create("60s", "Check\nKeep watching")
        assert adapter.has_scheduled_loops
        assert not _idle_release.is_unused(adapter, _state())

        await live_loops.clear()
        assert not adapter.has_scheduled_loops
    finally:
        await adapter.shutdown()
        await host.shutdown()


@pytest.mark.asyncio
async def test_history_clear_and_rewind_fork_rearm_idle_release_preserving_viewing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_idle_release, "VIEWED_SESSION_RELEASE_GRACE_S", 0.05)
    monkeypatch.setattr(_idle_release, "IDLE_SESSION_RELEASE_GRACE_S", 0.25)
    monkeypatch.setattr(_idle_release, "BUSY_RECHECK_S", 0.03)
    reasons: list[str] = []
    released = asyncio.Event()

    async def idle() -> bool:
        return True

    async def release(reason: _idle_release.ReleaseReason) -> None:
        reasons.append(reason)
        released.set()

    tracker = _idle_release.IdleSessionRelease(
        idle=idle, release=release, received=lambda: None
    )
    tracker.stop()
    tracker.reopened(idle_enabled=True)
    await asyncio.wait_for(released.wait(), 1.5)
    assert reasons == ["idle"]

    # Reopening while viewed keeps it viewed and does not mark it view-only:
    # leaving later uses the idle tier (not the shorter not_viewed tier).
    reasons.clear()
    released.clear()
    tracker.viewing(True)
    tracker.reopened(idle_enabled=True)
    await asyncio.sleep(0.35)
    assert not released.is_set()

    tracker.viewing(False)
    await asyncio.sleep(0.12)
    assert not released.is_set()
    await asyncio.wait_for(released.wait(), 1.5)
    assert reasons == ["idle"]

    # Without idle_enabled, reopening while viewed never turns it into view-only.
    reasons.clear()
    released.clear()
    tracker.viewing(True)
    tracker.reopened(idle_enabled=False)
    tracker.viewing(False)
    await asyncio.sleep(0.35)
    assert not released.is_set()
    tracker.stop()


@pytest.mark.asyncio
async def test_internal_left_turn_channel_does_not_arm_idle_release(
    tmp_path: Path, process_services: ProcessServices
) -> None:
    from tests.app_server.test_unified_harness_backend_adapter import (
        _harness_backend_host,
    )

    config = build_test_vibe_config(
        session_logging=SessionLoggingConfig(enabled=True, save_dir=str(tmp_path))
    )
    host = _harness_backend_host(config)
    _, server_transport = memory_transport_pair()
    server = AppServer(
        server_transport,
        oidc_tenants=process_services.oidc_tenants,
        platform_credential_lenders=process_services.platform_credential_lenders,
        session_backend_host_factory=lambda _: host,
        host_handler=HostRequestHandler(
            HarnessFilesManager(sources=("user", "project")),
            org_config=process_services.org_config,
            worktrees=process_services.worktrees,
            experiments=process_services.experiments,
            model_catalog=process_services.model_catalog,
            session_configs=process_services.session_configs,
        ),
        session_hosts=NO_SESSION_HOSTS,
        left_turn_session="session-1",
    )
    try:
        server._client_capabilities = ClientCapabilities(idle_session_release=True)
        assert not server._idle_release_enabled()
    finally:
        await server.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["session/stored/subscribe", "events/read"])
async def test_session_stored_subscribe_keeps_a_viewed_session_view_only(
    monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    monkeypatch.setattr(_idle_release, "VIEWED_SESSION_RELEASE_GRACE_S", 0.02)
    monkeypatch.setattr(_idle_release, "IDLE_SESSION_RELEASE_GRACE_S", 0.5)
    reasons: list[_idle_release.ReleaseReason] = []
    released = asyncio.Event()

    async def idle() -> bool:
        return True

    async def release(reason: _idle_release.ReleaseReason) -> None:
        reasons.append(reason)
        released.set()

    tracker = _idle_release.IdleSessionRelease(
        idle=idle, release=release, received=lambda: None
    )
    tracker.opened(viewing=True, idle_enabled=True)
    tracker.requested(method)
    assert tracker._view_only is True
    tracker.viewing(False)

    await asyncio.wait_for(released.wait(), 1.0)
    assert reasons == ["not_viewed"]
    tracker.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["config/subscribe", "session/stored/subscribe"])
async def test_process_subscribe_requests_do_not_reset_idle_grace(
    monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    monkeypatch.setattr(_idle_release, "IDLE_SESSION_RELEASE_GRACE_S", 0.05)
    reasons: list[_idle_release.ReleaseReason] = []
    released = asyncio.Event()

    async def idle() -> bool:
        return True

    async def release(reason: _idle_release.ReleaseReason) -> None:
        reasons.append(reason)
        released.set()

    tracker = _idle_release.IdleSessionRelease(
        idle=idle, release=release, received=lambda: None
    )
    tracker.opened(viewing=False, idle_enabled=True)
    timer_before = tracker._timer
    assert timer_before is not None

    tracker.requested(method)
    assert tracker._timer is timer_before
    assert not timer_before.cancelled()

    await asyncio.wait_for(released.wait(), 1.0)
    assert reasons == ["idle"]
    tracker.stop()


_CAP_MIN_IDLE_S = 0.1


@pytest.fixture
def resident_cap(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> Callable[[int], None]:
    monkeypatch.setattr(_idle_release, "IDLE_SESSION_RELEASE_GRACE_S", 1000.0)
    monkeypatch.setattr(_resident_sessions, "RESIDENT_MIN_IDLE_S", _CAP_MIN_IDLE_S)
    monkeypatch.setattr(_resident_sessions, "RESIDENT_RECHECK_S", 0.05)

    def set_cap(cap: int) -> None:
        config_file = config_dir / "config.toml"
        config = tomllib.loads(config_file.read_text(encoding="utf-8"))
        config["max_resident_sessions"] = cap
        config_file.write_text(tomli_w.dumps(config), encoding="utf-8")

    return set_cap


async def _start_resident(
    multiplex: _Multiplex, channel: str, *, idle_release: bool = True
) -> str:
    await multiplex.initialize(
        channel, client_tools={"idleSessionRelease": True} if idle_release else None
    )
    started = await multiplex.request(channel, "session/start", {"agentConfig": {}})
    session_id = started["state"]["session"]["id"]
    # A session with no turn yet is ephemeral: never released.
    await _send(multiplex, channel, session_id)
    return session_id


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_the_least_recently_used_idle_session_is_released_beyond_the_cap(
    multiplex: _Multiplex, resident_cap: Callable[[int], None]
) -> None:
    resident_cap(2)
    first = await _start_resident(multiplex, "1")
    await _start_resident(multiplex, "2")
    assert not _was_released(multiplex, "1")

    await _start_resident(multiplex, "3")

    released = await multiplex.wait_for_method("1", "session/released")
    assert released["params"]["sessionId"] == first
    assert released["params"]["reason"] == "idle"
    await asyncio.sleep(_CAP_MIN_IDLE_S * 4)
    assert not _was_released(multiplex, "2")
    assert not _was_released(multiplex, "3")


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_no_session_is_released_at_the_cap_or_when_it_is_off(
    multiplex: _Multiplex, resident_cap: Callable[[int], None]
) -> None:
    resident_cap(0)
    for channel in ("1", "2", "3"):
        await _start_resident(multiplex, channel)

    await asyncio.sleep(_CAP_MIN_IDLE_S * 4)

    assert not any(_was_released(multiplex, c) for c in ("1", "2", "3"))


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_a_client_that_cannot_reopen_sessions_is_neither_counted_nor_released(
    multiplex: _Multiplex, resident_cap: Callable[[int], None]
) -> None:
    resident_cap(1)
    await _start_resident(multiplex, "1", idle_release=False)
    second = await _start_resident(multiplex, "2")
    await _start_resident(multiplex, "3")

    released = await multiplex.wait_for_method("2", "session/released")

    assert released["params"]["sessionId"] == second
    await asyncio.sleep(_CAP_MIN_IDLE_S * 4)
    assert not _was_released(multiplex, "1")
    assert not _was_released(multiplex, "3")


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_a_viewed_session_is_kept_and_the_next_oldest_goes(
    multiplex: _Multiplex, resident_cap: Callable[[int], None]
) -> None:
    resident_cap(2)
    first = await _start_resident(multiplex, "1")
    await _view(multiplex, "1", first, viewing=True)
    await _start_resident(multiplex, "2")
    await _start_resident(multiplex, "3")

    await multiplex.wait_for_method("2", "session/released")

    await asyncio.sleep(_CAP_MIN_IDLE_S * 4)
    assert not _was_released(multiplex, "1")
    assert not _was_released(multiplex, "3")


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_a_session_opened_to_view_it_is_not_released_for_the_cap_once_unviewed(
    multiplex: _Multiplex,
    tmp_path: Path,
    resident_cap: Callable[[int], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_idle_release, "VIEWED_SESSION_RELEASE_GRACE_S", 1000.0)
    resident_cap(1)
    stored = await _stored_session(multiplex, tmp_path)
    await _open_for_view(multiplex, "2", stored, idle_release=True)
    await _view(multiplex, "2", stored, viewing=False)
    await _start_resident(multiplex, "3")

    await asyncio.sleep(_CAP_MIN_IDLE_S * 4)

    assert not _was_released(multiplex, "2")
    assert _was_released(multiplex, "3")


@pytest.mark.asyncio
@pytest.mark.usefixtures("question_model")
async def test_a_session_waiting_on_a_question_is_kept_and_the_next_oldest_goes(
    multiplex: _Multiplex, resident_cap: Callable[[int], None]
) -> None:
    resident_cap(2)
    await multiplex.initialize("1", client_tools={"idleSessionRelease": True})
    started = await multiplex.request(
        "1", "session/start", {"agentConfig": {"enabledTools": ["ask_user_question"]}}
    )
    await multiplex.request(
        "1",
        "turn/start",
        {
            "sessionId": started["state"]["session"]["id"],
            "message": [{"type": "text", "text": "ask me"}],
        },
    )
    await multiplex.accept("1", await multiplex.wait_for_method("1", "callback/call"))
    await _start_resident(multiplex, "2")
    await _start_resident(multiplex, "3")

    await multiplex.wait_for_method("2", "session/released")

    await asyncio.sleep(_CAP_MIN_IDLE_S * 4)
    assert not _was_released(multiplex, "1")
    assert not _was_released(multiplex, "3")


@pytest.mark.asyncio
@pytest.mark.usefixtures("model")
async def test_a_session_released_for_the_cap_reopens_on_the_next_use(
    multiplex: _Multiplex, tmp_path: Path, resident_cap: Callable[[int], None]
) -> None:
    resident_cap(1)
    first = await _start_resident(multiplex, "1")
    await _start_resident(multiplex, "2")
    await multiplex.wait_for_method("1", "session/released")
    await _close(multiplex, "1")
    await _released(_lease(tmp_path, first))

    await _init_with_idle_release(multiplex, "3")
    await multiplex.request("3", "session/resume", {"sessionId": first})
    await _send(multiplex, "3", first)

    read = await multiplex.request("3", "session/read", {"sessionId": first})
    assert read["state"]["turns"][-1]["status"] == "completed"
    assert len(read["state"]["history"]) == 4


@pytest.mark.asyncio
async def test_a_session_with_a_live_background_process_is_kept_and_the_next_oldest_goes(
    multiplex: _Multiplex,
    respx_mock: respx.MockRouter,
    tmp_path: Path,
    resident_cap: Callable[[int], None],
) -> None:
    call_start = {
        "id": "call_start",
        "index": 0,
        "function": {
            "name": "run_typescript",
            "arguments": json.dumps({
                "code": (
                    "async function main() { return tools.process.start("
                    "{command: 'sleep 30'}); }"
                )
            }),
        },
    }
    _model(
        respx_mock,
        _sse("", [call_start]),
        _sse("Started process"),
        _sse("Done"),
        _sse("Done"),
    )
    resident_cap(2)
    await _init_with_idle_release(multiplex, "1")
    started = await multiplex.request(
        "1",
        "session/start",
        {"agentConfig": {"cwd": str(tmp_path), "autoApprove": True}},
    )
    first = started["state"]["session"]["id"]
    await _send(multiplex, "1", first)
    await _start_resident(multiplex, "2")
    await _start_resident(multiplex, "3")

    await multiplex.wait_for_method("2", "session/released")

    await asyncio.sleep(_CAP_MIN_IDLE_S * 4)
    assert not _was_released(multiplex, "1")
    assert not _was_released(multiplex, "3")
    read = await multiplex.request("1", "session/read", {"sessionId": first})
    [process] = [
        p for p in read["state"]["backgroundProcesses"] if p["status"] == "running"
    ]
    await multiplex.request(
        "1",
        "session/backgroundProcess/stop",
        {"sessionId": first, "processId": process["processId"]},
    )
