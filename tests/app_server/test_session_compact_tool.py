from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import respx

from mistralai_vibe_local_harness.protocol import (
    RustToolFailedEvent,
    RustToolSucceededEvent,
)
from mistralai_vibe_local_harness.vibe import HarnessTurnConflictError
from tests.app_server.test_session_reply import (
    _call_vibe_tool,
    _from,
    _host,
    _message,
    _owing_turn,
    _Peers,
    _runtime_path as _runtime_path,
    _send,
    _until,
)
from tests.constants import (
    CHAT_COMPLETIONS_PATH,
    CONNECTORS_BOOTSTRAP_PATH,
    MISTRAL_BASE_URL,
)
from vibe.app_server import _unified_harness_backend_adapter as adapter_module
from vibe.app_server._provided_tools import vibe_tool_groups
from vibe.app_server._session_backend_port import SessionBackendError
from vibe.app_server.protocol import ProtocolErrorCode, SessionReadParams

_COMPACTION_MARKER = "handoff summary"


def _waits_then_summarises(respx_mock: respx.MockRouter) -> list[str]:
    """The model waits, then answers; a compaction request gets a summary."""
    requests: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        body = request.content.decode()
        requests.append(body)
        text = "<summary>Compacted.</summary>" if _COMPACTION_MARKER in body else None
        if text is None and len(requests) == 1:
            delta: dict[str, Any] = {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "wait-1",
                        "index": 0,
                        "type": "function",
                        "function": {
                            "name": "wait",
                            "arguments": json.dumps({"timeout_ms": 3_600_000}),
                        },
                    }
                ],
            }
            finish = "tool_calls"
        else:
            delta = {"role": "assistant", "content": text or "Done."}
            finish = "stop"
        chunk: dict[str, Any] = {
            "id": "cmpl-1",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": "mistral-vibe-cli-latest",
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        }
        return httpx.Response(
            200,
            content=b"data: " + json.dumps(chunk).encode() + b"\n\ndata: [DONE]",
            headers={"Content-Type": "text/event-stream"},
        )

    respx_mock.get(f"{MISTRAL_BASE_URL}{CONNECTORS_BOOTSTRAP_PATH}").mock(
        return_value=httpx.Response(200, json={"connectors": []})
    )
    respx_mock.post(f"{MISTRAL_BASE_URL}{CHAT_COMPLETIONS_PATH}").mock(
        side_effect=answer
    )
    return requests


def _compactions(requests: list[str]) -> list[str]:
    return [body for body in requests if _COMPACTION_MARKER in body]


def _compacted(session: Any) -> bool:
    return "Context compacted" in str(session._translated_state)


@pytest.mark.asyncio
async def test_the_agent_compacts_its_context_once_its_turn_ends(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    requests = _waits_then_summarises(respx_mock)
    host = _host(tmp_path, _Peers(), waits=True)
    session = await _owing_turn(host, "task")

    subscription = await session.subscribe(
        SessionReadParams(session_id=session.session_id)
    )
    streamed: list[str] = []

    async def follow() -> None:
        async for event in subscription.events:
            streamed.append(str(event))

    follower = asyncio.create_task(follow())

    asked = await _call_vibe_tool(
        host, session, "compact_context", extra_instructions="Keep the file list"
    )
    assert isinstance(asked, RustToolSucceededEvent)
    assert "once this turn ends" in str(asked.result.structured_content)
    assert _compactions(requests) == []

    await _send(session, _message("Go on", sender=_from("other-1"), hops=1))
    await _until(lambda: bool(_compactions(requests)))

    assert "Keep the file list" in _compactions(requests)[0]
    await _until(lambda: _compacted(session))
    await _until(lambda: any("Context compacted" in event for event in streamed))
    follower.cancel()
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_turn_that_fails_does_not_compact(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    requests = _waits_then_summarises(respx_mock)
    host = _host(tmp_path, _Peers(), waits=True)
    session = await _owing_turn(host, "task")
    notices = _notices(session)
    await _call_vibe_tool(host, session, "compact_context")
    respx_mock.post(f"{MISTRAL_BASE_URL}{CHAT_COMPLETIONS_PATH}").mock(
        return_value=httpx.Response(400, json={"message": "Bad request"})
    )

    await _send(session, _message("Go on", sender=_from("other-1"), hops=1))
    await _until(lambda: session._parked_compactions == {})
    await _until(lambda: bool(notices))
    await asyncio.sleep(0.3)

    assert "turn that asked for it failed" in notices[0]
    assert _compactions(requests) == []
    assert not session._compaction_tasks
    await host.shutdown()


class _FakeChild:
    def __init__(self) -> None:
        self.observers: dict[str, Any] = {}
        self.compactions: list[Any] = []
        self.released = 0
        self.conflicts = 0
        self.active_turn_id: str | None = None

    def observe_events(self, observer_id: str, observer: Any) -> None:
        self.observers[observer_id] = observer

    def stop_observing_events(self, observer_id: str) -> None:
        self.observers.pop(observer_id, None)

    async def compact(self, params: Any) -> Any:
        if self.conflicts:
            self.conflicts -= 1
            raise HarnessTurnConflictError("turn-2")
        self.compactions.append(params)

        def release() -> None:
            self.released += 1

        return SimpleNamespace(after_response=release, on_response_abandoned=None)

    def end_turn(self, status: str) -> None:
        turn: dict[str, Any] = {
            "id": "turn-1",
            "sessionId": "subagent-1",
            "status": status,
            "startedAt": 0,
            "completedAt": 1,
        }
        if status == "failed":
            turn["error"] = {"message": "Boom"}
        for observer in tuple(self.observers.values()):
            observer({"type": "session_state_updated", "state": {"latestTurn": turn}})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "compacts"), [("completed", True), ("interrupted", False)]
)
async def test_a_subagent_compacts_its_own_context_once_its_turn_completes(
    tmp_path: Path, respx_mock: respx.MockRouter, status: str, compacts: bool
) -> None:
    _waits_then_summarises(respx_mock)
    host = _host(tmp_path, _Peers(), waits=True)
    root = await _owing_turn(host, "task")
    child = _FakeChild()
    root._host.live_child = lambda root_id, child_id: (
        child if (root_id, child_id) == (root.session_id, "subagent-1") else None
    )
    root._host.references_child = lambda root_id, child_id: (
        (root_id, child_id) == (root.session_id, "subagent-1")
    )

    asked = await _call_vibe_tool(
        host,
        root,
        "compact_context",
        caller="subagent-1",
        extra_instructions="Be brief",
    )
    assert isinstance(asked, RustToolSucceededEvent)
    assert child.compactions == []
    child.end_turn(status)
    await _until(lambda: not root._compaction_tasks)

    assert [p.extra_instructions for p in child.compactions] == (
        ["Be brief"] if compacts else []
    )
    assert child.released == int(compacts)
    assert root._parked_compactions == {}
    await host.shutdown()


def _offered_tools(*, offered: bool, disabled: list[str] | None = None) -> set[str]:
    return {
        tool.name
        for group in vibe_tool_groups(
            set(), compact_context=offered, disabled_tools=disabled or []
        )
        for tool in group.tools
    }


def test_the_tool_is_offered_only_when_asked_for() -> None:
    assert "compact_context" not in _offered_tools(offered=False)
    assert "compact_context" in _offered_tools(offered=True)
    assert "compact_context" not in _offered_tools(
        offered=True, disabled=["compact_context"]
    )


@pytest.mark.asyncio
async def test_the_tool_fails_for_a_session_it_cannot_park(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    _waits_then_summarises(respx_mock)
    host = _host(tmp_path, _Peers(), waits=True)
    session = await _owing_turn(host, "task")

    refused = await _call_vibe_tool(host, session, "compact_context", caller="nobody")

    assert isinstance(refused, RustToolFailedEvent)
    assert "unknown" in str(refused)
    await host.shutdown()


def _notices(session: Any) -> list[str]:
    notices: list[str] = []
    session._publish_notice = lambda message, **_kwargs: notices.append(message)
    return notices


def _compaction_refused(session: Any, *, times: int, error: Exception) -> list[int]:
    attempts: list[int] = []
    compact = session.compact

    async def refuse(params: Any) -> Any:
        attempts.append(1)
        if len(attempts) <= times:
            raise error
        return await compact(params)

    session.compact = refuse
    return attempts


@pytest.mark.asyncio
async def test_a_compaction_that_conflicts_is_retried_until_the_turn_has_settled(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    requests = _waits_then_summarises(respx_mock)
    host = _host(tmp_path, _Peers(), waits=True)
    session = await _owing_turn(host, "task")
    attempts = _compaction_refused(
        session,
        times=2,
        error=SessionBackendError(ProtocolErrorCode.CONFLICT, "A turn is running"),
    )
    await _call_vibe_tool(host, session, "compact_context")

    await _send(session, _message("Go on", sender=_from("other-1"), hops=1))
    await _until(lambda: bool(_compactions(requests)))

    assert len(attempts) == 3
    await host.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        SessionBackendError(ProtocolErrorCode.CONFLICT, "A turn is running"),
        SessionBackendError(ProtocolErrorCode.INTERNAL_ERROR, "Boom"),
        RuntimeError("Boom"),
    ],
)
async def test_a_compaction_that_cannot_run_says_so(
    tmp_path: Path,
    respx_mock: respx.MockRouter,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
) -> None:
    requests = _waits_then_summarises(respx_mock)
    monkeypatch.setattr(adapter_module, "_TURN_SETTLE_SECONDS", 0.2)
    host = _host(tmp_path, _Peers(), waits=True)
    session = await _owing_turn(host, "task")
    notices = _notices(session)
    _compaction_refused(session, times=1000, error=error)
    await _call_vibe_tool(host, session, "compact_context")

    await _send(session, _message("Go on", sender=_from("other-1"), hops=1))
    await _until(lambda: bool(notices))

    assert "could not be compacted" in notices[0]
    assert _compactions(requests) == []
    # The notice is the task's last step; the task leaves the set in its done
    # callback, which the loop runs on a later turn.
    await _until(lambda: not session._compaction_tasks)
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_later_request_replaces_the_instructions_of_an_earlier_one(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    requests = _waits_then_summarises(respx_mock)
    host = _host(tmp_path, _Peers(), waits=True)
    session = await _owing_turn(host, "task")
    await _call_vibe_tool(host, session, "compact_context", extra_instructions="First")
    await _call_vibe_tool(host, session, "compact_context", extra_instructions="Second")

    await _send(session, _message("Go on", sender=_from("other-1"), hops=1))
    await _until(lambda: bool(_compactions(requests)))

    assert len(_compactions(requests)) == 1
    assert "Second" in _compactions(requests)[0]
    assert "First" not in _compactions(requests)[0]
    await host.shutdown()


@pytest.mark.asyncio
async def test_closing_the_session_drops_a_parked_compaction(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    requests = _waits_then_summarises(respx_mock)
    host = _host(tmp_path, _Peers(), waits=True)
    session = await _owing_turn(host, "task")
    await _call_vibe_tool(host, session, "compact_context")

    await host.shutdown()

    assert session._parked_compactions == {}
    assert _compactions(requests) == []


@pytest.mark.asyncio
async def test_a_compaction_whose_turn_end_never_arrives_is_dropped_with_a_notice(
    tmp_path: Path, respx_mock: respx.MockRouter, monkeypatch: pytest.MonkeyPatch
) -> None:
    _waits_then_summarises(respx_mock)
    monkeypatch.setattr(adapter_module, "_TURN_END_ACTIONS_GRACE_S", 0.0)
    host = _host(tmp_path, _Peers(), waits=True)
    session = await _owing_turn(host, "task")
    notices = _notices(session)
    session._has_turn_work = lambda: False
    await _call_vibe_tool(host, session, "compact_context")

    assert session.keeps_open_for_turn_end_actions() is True
    await asyncio.sleep(0.01)
    assert session.keeps_open_for_turn_end_actions() is False

    assert session._parked_compactions == {}
    assert "was not compacted" in notices[0]
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_subagents_parked_compaction_outlasts_the_roots_idle_grace(
    tmp_path: Path, respx_mock: respx.MockRouter, monkeypatch: pytest.MonkeyPatch
) -> None:
    _waits_then_summarises(respx_mock)
    monkeypatch.setattr(adapter_module, "_TURN_END_ACTIONS_GRACE_S", 0.0)
    host = _host(tmp_path, _Peers(), waits=True)
    root = await _owing_turn(host, "task")
    child = _FakeChild()
    root._host.live_child = lambda root_id, child_id: child
    root._host.references_child = lambda root_id, child_id: True
    await _call_vibe_tool(host, root, "compact_context", caller="subagent-1")
    root._has_turn_work = lambda: False

    root.keeps_open_for_turn_end_actions()
    await asyncio.sleep(0.01)
    root.keeps_open_for_turn_end_actions()
    child.end_turn("completed")
    await _until(lambda: bool(child.compactions))

    assert child.observers == {}
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_turn_that_started_since_takes_the_compaction_over(
    tmp_path: Path, respx_mock: respx.MockRouter, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests = _waits_then_summarises(respx_mock)
    monkeypatch.setattr(adapter_module, "_TURN_SETTLE_SECONDS", 0.2)
    host = _host(tmp_path, _Peers(), waits=True)
    session = await _owing_turn(host, "task")
    notices = _notices(session)
    attempts = _compaction_refused(
        session,
        times=1000,
        error=SessionBackendError(ProtocolErrorCode.CONFLICT, "A turn is running"),
    )
    await _call_vibe_tool(
        host, session, "compact_context", extra_instructions="Keep it"
    )
    session._turn_running = lambda _session_id: True

    await _send(session, _message("Go on", sender=_from("other-1"), hops=1))
    await _until(lambda: not session._compaction_tasks and bool(attempts))

    assert list(session._parked_compactions.values()) == ["Keep it"]
    assert notices == []
    assert _compactions(requests) == []
    await host.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["completed", "failed", "interrupted"])
async def test_a_request_handed_to_a_later_turn_compacts_however_that_turn_ends(
    tmp_path: Path,
    respx_mock: respx.MockRouter,
    monkeypatch: pytest.MonkeyPatch,
    status: str,
) -> None:
    _waits_then_summarises(respx_mock)
    monkeypatch.setattr(adapter_module, "_TURN_SETTLE_SECONDS", 0.2)
    host = _host(tmp_path, _Peers(), waits=True)
    root = await _owing_turn(host, "task")
    notices = _notices(root)
    child = _FakeChild()
    child.conflicts = 1000
    child.active_turn_id = "turn-2"
    root._host.live_child = lambda root_id, child_id: child
    root._host.references_child = lambda root_id, child_id: True
    await _call_vibe_tool(host, root, "compact_context", caller="subagent-1")

    child.end_turn("completed")
    await _until(lambda: not root._compaction_tasks and bool(root._parked_compactions))
    child.conflicts = 0
    child.end_turn(status)
    await _until(lambda: bool(child.compactions))

    assert notices == []
    assert root._parked_compactions == {}
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_newer_request_replaces_one_still_waiting_to_run(
    tmp_path: Path, respx_mock: respx.MockRouter, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests = _waits_then_summarises(respx_mock)
    monkeypatch.setattr(adapter_module, "_TURN_SETTLE_SECONDS", 0.5)
    host = _host(tmp_path, _Peers(), waits=True)
    session = await _owing_turn(host, "task")
    notices = _notices(session)
    attempts = _compaction_refused(
        session,
        times=1000,
        error=SessionBackendError(ProtocolErrorCode.CONFLICT, "A turn is running"),
    )
    session._turn_running = lambda _session_id: True
    await _call_vibe_tool(host, session, "compact_context", extra_instructions="Old")

    await _send(session, _message("Go on", sender=_from("other-1"), hops=1))
    await _until(lambda: bool(attempts))
    await _call_vibe_tool(host, session, "compact_context", extra_instructions="New")
    seen = len(attempts)
    await _until(lambda: not session._compaction_tasks)

    assert len(attempts) <= seen + 1
    assert session._parked_compactions == {session.session_id: "New"}
    assert session._inherited_compactions == set()
    assert notices == []
    assert _compactions(requests) == []
    await host.shutdown()
