"""The history window a resume and a read return, on both runtimes."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
import json
from pathlib import Path
import sys
import tomllib
from typing import Any

import httpx
import pytest
import respx
import tomli_w

from tests.app_server.backend_contract import conftest as contract
from tests.app_server.backend_contract.conftest import (
    connect_backend_contract_client,
    stop_session,
    until_idle,
)
from vibe.app_server import _session_api_path
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._session_api_path import WINDOW_MAX_BYTES, SessionApiPath
from vibe.app_server.client import AppServerClient
from vibe.app_server.models import (
    PublicEffectEntry,
    PublicMessageEntry,
    TextContentBlock,
)
from vibe.app_server.protocol import (
    AgentConfig,
    ClientCapabilities,
    PageRequest,
    SessionHistoryListParams,
    SessionHistoryListResponse,
    SessionOptions,
    SessionReadParams,
    SessionReadResponse,
    SessionResumeParams,
    SessionResumeResponse,
    SessionStartParams,
    SessionStartResponse,
    TurnStartParams,
)

pytestmark = [
    pytest.mark.one_path,
    pytest.mark.usefixtures("backend_contract_persistent_config"),
]

_OPT_IN = "VIBE_EXPERIMENTAL_TARGET_RUNTIME"
_ANSWER_BYTES = 100 * 1024
_RUNTIMES = pytest.mark.parametrize("target", [True, False], ids=["target", "local"])


def _answer(index: int) -> str:
    return f"answer {index} " + "x" * _ANSWER_BYTES


async def _client(process_services: ProcessServices) -> AppServerClient:
    return await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )


async def _run_turn(client: AppServerClient, session_id: str, text: str) -> None:
    await client.request(
        "turn/start",
        TurnStartParams(session_id=session_id, message=[TextContentBlock(text=text)]),
    )
    await until_idle(client, session_id)


async def _saved(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    cwd: Path,
    asks: list[str],
    *,
    target: bool,
    after_turns: Callable[[AppServerClient, str], Awaitable[None]] | None = None,
) -> str:
    """A Session that answered ``asks``, saved by another app server."""
    if target:
        monkeypatch.setenv(_OPT_IN, "true")
    client = await _client(process_services)
    try:
        started = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams(
                    agent_config=AgentConfig(
                        cwd=str(cwd), enabled_tools=["read_file"], auto_approve=True
                    )
                ),
            )
        )
        session_id = started.state.session.id
        for ask in asks:
            await _run_turn(client, session_id, ask)
        if after_turns is not None:
            await after_turns(client, session_id)
        await stop_session(client, session_id)
    finally:
        await client.close()
    monkeypatch.delenv(_OPT_IN, raising=False)
    return session_id


def _answering(
    target_model: respx.Route,
    respond: Callable[..., httpx.Response],
    answers: list[str],
) -> None:
    remaining = iter(answers)
    target_model.mock(side_effect=lambda _request: respond(next(remaining)))


async def _resume(
    client: AppServerClient, session_id: str, *, history_limit: int = 500
) -> SessionResumeResponse:
    return SessionResumeResponse.model_validate(
        await client.request(
            "session/resume",
            SessionResumeParams(session_id=session_id, history_limit=history_limit),
        )
    )


async def _older(
    client: AppServerClient, session_id: str, cursor: str | None
) -> list[Any]:
    """Every entry before ``cursor``, paged back with ``history/list``."""
    entries: list[Any] = []
    while cursor is not None:
        page = SessionHistoryListResponse.model_validate(
            await client.request(
                "session/history/list",
                SessionHistoryListParams(
                    session_id=session_id, page=PageRequest(cursor=cursor, limit=2)
                ),
            )
        )
        entries = [*page.items, *entries]
        cursor = page.next_cursor
    return entries


def _texts(entries: list[Any]) -> list[str]:
    """Each text block's start and length: the answers are too long to diff."""
    return [
        f"{block.text[:12]}…{len(block.text)}"
        for entry in entries
        for block in getattr(entry, "content", None) or []
        if isinstance(block, TextContentBlock)
    ]


def _expected(texts: list[str]) -> list[str]:
    return [f"{text[:12]}…{len(text)}" for text in texts]


def _size(entries: list[Any]) -> int:
    return sum(len(entry.model_dump_json(by_alias=True)) for entry in entries)


@pytest.mark.asyncio
@_RUNTIMES
async def test_a_resume_and_a_read_stop_at_the_window_byte_budget(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    tmp_path: Path,
    target: bool,
) -> None:
    """*Prepare*: A Session whose six answers are 100 KiB each, saved by
    another app server.
    *Do*: Resume it and read it with a 500-entry window, then page the older
    entries back with ``history/list``.
    *Assert*: Both windows stop once their entries reach the byte budget,
    keeping the newest entries and saying older ones exist; paging back from
    them brings every earlier entry once, in order.
    """
    # Prepare
    _answering(
        target_model, backend_contract_mistral_response, [_answer(i) for i in range(6)]
    )
    asks = [f"ask {index}" for index in range(6)]
    session_id = await _saved(
        monkeypatch, process_services, tmp_path, asks, target=target
    )

    # Do
    client = await _client(process_services)
    try:
        resumed = await _resume(client, session_id)
        read = SessionReadResponse.model_validate(
            await client.request(
                "session/read",
                SessionReadParams(
                    session_id=session_id, history=PageRequest(limit=500), turns=None
                ),
            )
        )
        before_resumed = await _older(
            client, session_id, resumed.state.history_before_cursor
        )
        before_read = await _older(client, session_id, read.state.history_before_cursor)
    finally:
        await client.close()

    # Assert
    expected = [text for index in range(6) for text in (asks[index], _answer(index))]
    for window, before in (
        (resumed.state.history or [], before_resumed),
        (read.state.history or [], before_read),
    ):
        assert window
        assert _size(window) <= WINDOW_MAX_BYTES + _ANSWER_BYTES + 4096
        assert len(_texts(window)) < len(expected)
        assert _texts([*before, *window]) == _expected(expected)
    assert resumed.state.history_before_cursor is not None
    assert read.state.history_before_cursor is not None


@pytest.mark.asyncio
@_RUNTIMES
async def test_a_window_after_large_entries_and_small_newer_ones_stays_in_budget(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    tmp_path: Path,
    target: bool,
) -> None:
    """*Prepare*: A Session with three 100 KiB answers, then twenty short
    Turns, saved by another app server.
    *Do*: Resume it with a 500-entry window.
    *Assert*: The window keeps the newest entries within the byte budget plus
    one entry, though its reads met the large entries in one go, and the
    older ones page back whole.
    """
    # Prepare
    answers = [*(_answer(i) for i in range(3)), *(f"ok {i}" for i in range(20))]
    _answering(target_model, backend_contract_mistral_response, answers)
    asks = [f"ask {index}" for index in range(23)]
    session_id = await _saved(
        monkeypatch, process_services, tmp_path, asks, target=target
    )

    # Do
    client = await _client(process_services)
    try:
        resumed = await _resume(client, session_id)
        before = await _older(client, session_id, resumed.state.history_before_cursor)
    finally:
        await client.close()

    # Assert
    window = resumed.state.history or []
    expected = [
        text
        for ask, answer in zip(asks, answers, strict=True)
        for text in (ask, answer)
    ]
    assert resumed.state.history_before_cursor is not None
    assert _size(window) <= WINDOW_MAX_BYTES + _ANSWER_BYTES + 4096
    assert _texts([*before, *window]) == _expected(expected)


def _read_call(index: int, path: Path) -> dict[str, Any]:
    return {
        "id": f"read{index}",
        "index": index,
        "function": {"name": "read_file", "arguments": json.dumps({"path": str(path)})},
    }


@pytest.mark.asyncio
@_RUNTIMES
async def test_a_window_cut_among_parallel_tool_results_keeps_their_calls(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    tmp_path: Path,
    target: bool,
) -> None:
    """*Prepare*: A Session whose one Turn read eight or twelve large files in
    parallel, their outputs together over twice the byte budget, then
    answered, saved by another app server.
    *Do*: Resume it with a 500-entry window and page back what it left out.
    *Assert*: The window shows tool calls with their results, not only the
    answer: no result is kept without its call; paging back brings the rest
    once.
    """
    # Prepare
    # The local read_file cuts outputs shorter: more of them pass the budget.
    count = 8 if target else 12
    files = []
    for index in range(count):
        path = tmp_path / f"big{index}.txt"
        path.write_text(f"line {index} of a large file\n" * 4000)
        files.append(path)
    responses = iter([
        backend_contract_mistral_response(
            "", tool_calls=[_read_call(i, path) for i, path in enumerate(files)]
        ),
        backend_contract_mistral_response("read them all"),
    ])
    target_model.mock(side_effect=lambda _request: next(responses))
    session_id = await _saved(
        monkeypatch, process_services, tmp_path, ["read them"], target=target
    )

    # Do
    client = await _client(process_services)
    try:
        resumed = await _resume(client, session_id)
        before = await _older(client, session_id, resumed.state.history_before_cursor)
    finally:
        await client.close()

    # Assert
    window = resumed.state.history or []
    effects = [e for e in [*before, *window] if isinstance(e, PublicEffectEntry)]
    shown = [e for e in window if isinstance(e, PublicEffectEntry)]
    assert len(effects) == count
    assert _size(effects) > 2 * WINDOW_MAX_BYTES
    assert len(shown) >= 2
    assert all(effect.state.status == "completed" for effect in effects)
    assert _texts([*before, *window]) == _expected(["read them", "read them all"])


@pytest.mark.asyncio
@_RUNTIMES
@pytest.mark.parametrize("window", [10, 30])
async def test_a_read_of_a_saved_session_says_older_entries_exist_after_tool_calls(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    tmp_path: Path,
    target: bool,
    window: int,
) -> None:
    """*Prepare*: A Session whose one Turn read twelve small files in
    parallel, then answered, saved by another app server: fourteen entries,
    of which a tool's call and result are one.
    *Do*: Read it, without opening it, with a window of ten or thirty
    entries.
    *Assert*: The window holds the newest entries and a cursor for the older
    ones unless it reaches the first entry; the older ones page back to it.
    The target runtime's window is shorter than asked when its raw page of
    that many entries shows fewer (five of ten here): it is cut at raw entries,
    not as the local runtime's is, and the cursor says the rest exists.
    """
    # Prepare
    files = []
    for index in range(12):
        path = tmp_path / f"small{index}.txt"
        path.write_text(f"line {index}\n")
        files.append(path)
    responses = iter([
        backend_contract_mistral_response(
            "", tool_calls=[_read_call(i, path) for i, path in enumerate(files)]
        ),
        backend_contract_mistral_response("read them all"),
    ])
    target_model.mock(side_effect=lambda _request: next(responses))
    session_id = await _saved(
        monkeypatch, process_services, tmp_path, ["read them"], target=target
    )

    # Do
    client = await _client(process_services)
    try:
        read = SessionReadResponse.model_validate(
            await client.request(
                "session/read",
                SessionReadParams(
                    session_id=session_id, history=PageRequest(limit=window), turns=None
                ),
            )
        )
        before = await _older(client, session_id, read.state.history_before_cursor)
    finally:
        await client.close()

    # Assert
    shown = read.state.history or []
    assert len(shown) == (5 if target and window == 10 else min(window, 14))
    assert (read.state.history_before_cursor is not None) == (window == 10)
    assert len([*before, *shown]) == 14
    assert _texts([*before, *shown]) == _expected(["read them", "read them all"])


@pytest.mark.asyncio
@_RUNTIMES
async def test_a_window_cut_inside_a_turn_keeps_the_input_its_entries_answer(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    tmp_path: Path,
    target: bool,
) -> None:
    """*Prepare*: A Session whose one Turn read eight large files in parallel
    and answered, so the byte-capped window starts inside the Turn, after the
    user message that started it.
    *Do*: Resume it, and page back what the window left out.
    *Assert*: Every output of the Turn names that user message as its input,
    in the window and on the older pages, as on a read of the whole history.
    """
    # Prepare
    files = []
    for index in range(8):
        path = tmp_path / f"big{index}.txt"
        path.write_text(f"line {index} of a large file\n" * 4000)
        files.append(path)
    responses = iter([
        backend_contract_mistral_response(
            "", tool_calls=[_read_call(i, path) for i, path in enumerate(files)]
        ),
        backend_contract_mistral_response("read them all"),
    ])
    target_model.mock(side_effect=lambda _request: next(responses))
    session_id = await _saved(
        monkeypatch, process_services, tmp_path, ["read them"], target=target
    )

    # Do
    client = await _client(process_services)
    try:
        resumed = await _resume(client, session_id)
        before = await _older(client, session_id, resumed.state.history_before_cursor)
    finally:
        await client.close()

    # Assert
    window = resumed.state.history or []
    entries = [*before, *window]
    (user,) = [
        e for e in entries if isinstance(e, PublicMessageEntry) and e.role == "user"
    ]
    assert window[0] is not user
    outputs = [e for e in entries if e is not user]
    assert len(outputs) > 8
    assert {e.input_entry_id for e in outputs} == {user.id}


@pytest.mark.asyncio
@_RUNTIMES
async def test_a_window_cut_at_the_byte_budget_is_not_read_again_after_a_turn(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    tmp_path: Path,
    target: bool,
) -> None:
    """*Prepare*: A Session whose six answers are 100 KiB each, saved by
    another app server, resumed, and given one more Turn.
    *Do*: Resume it again with a 500-entry window, counting the
    newest-entries reads.
    *Assert*: The window it holds is already full: each resume reads it once,
    without a second read to widen it towards 500 entries.
    """
    # Prepare
    answers = [*(_answer(i) for i in range(6)), "short"]
    _answering(target_model, backend_contract_mistral_response, answers)
    session_id = await _saved(
        monkeypatch,
        process_services,
        tmp_path,
        [f"ask {index}" for index in range(6)],
        target=target,
    )
    reads: list[str] = []
    read_page = SessionApiPath._read_page

    async def counting(self: SessionApiPath, read_id: str, limit: int) -> Any:
        reads.append(read_id)
        return await read_page(self, read_id, limit)

    monkeypatch.setattr(SessionApiPath, "_read_page", counting)
    client = await _client(process_services)
    try:
        first = await _resume(client, session_id)
        reads_at_first = list(reads)
        await _run_turn(client, session_id, "one more")
        reads.clear()

        # Do
        again = await _resume(client, session_id)
    finally:
        await client.close()

    # Assert
    assert first.state.history_before_cursor is not None
    assert reads_at_first == [session_id]
    assert reads == [session_id]
    assert _texts(again.state.history or [])[-2:] == _expected(["one more", "short"])


@pytest.mark.asyncio
@_RUNTIMES
async def test_goal_turns_settled_at_attach_count_every_call_past_the_byte_budget(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    tmp_path: Path,
    target: bool,
) -> None:
    """*Prepare*: A Session whose six answers are 100 KiB each, saved by
    another app server and resumed with a window cut at the byte budget, and
    a goal Turn waiting to be settled.
    *Do*: Subscribe to it, recording the state the goal Turns settle from.
    *Assert*: They settle from the latest entries whatever their size, not
    from the cut window.
    """
    # Prepare
    _answering(
        target_model, backend_contract_mistral_response, [_answer(i) for i in range(6)]
    )
    asks = [f"ask {index}" for index in range(6)]
    session_id = await _saved(
        monkeypatch, process_services, tmp_path, asks, target=target
    )
    client = await _client(process_services)
    try:
        resumed = await _resume(client, session_id)
        adapter = [
            backend
            for backend in contract._opened_backends
            if backend.session_id == session_id
        ][-1]
        settled: list[Any] = []

        async def recording(state: Any) -> Any:
            settled.append(state)
            adapter._goal_clock.turns.pop("pending-goal-turn", None)
            return state

        monkeypatch.setattr(adapter, "_settle_goal_turns_on_attach", recording)
        adapter._goal_clock.turns["pending-goal-turn"] = object()

        # Do
        subscription = await adapter.subscribe(
            SessionReadParams(session_id=session_id, history=PageRequest(limit=500))
        )
        await subscription.events.aclose()
    finally:
        await client.close()

    # Assert
    expected = [text for index in range(6) for text in (asks[index], _answer(index))]
    assert resumed.state.history_before_cursor is not None
    assert len(settled) == 1
    assert _texts(settled[0].history or []) == _expected(expected)


@pytest.mark.asyncio
@_RUNTIMES
async def test_an_attach_while_a_goal_turn_runs_reads_no_unbounded_window(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    tmp_path: Path,
    target: bool,
) -> None:
    """*Prepare*: A Session whose six answers are 100 KiB each, saved by
    another app server and resumed with a window cut at the byte budget, and
    a goal Turn clocked but still running, so nothing waits to be settled.
    *Do*: Subscribe to it.
    *Assert*: No read past the byte budget happens: only a goal Turn that
    ended needs every call counted.
    """
    # Prepare
    _answering(
        target_model, backend_contract_mistral_response, [_answer(i) for i in range(6)]
    )
    session_id = await _saved(
        monkeypatch,
        process_services,
        tmp_path,
        [f"ask {index}" for index in range(6)],
        target=target,
    )
    unbounded: list[int] = []
    unbounded_state = SessionApiPath._unbounded_state

    async def counting(self: SessionApiPath, history_limit: int) -> Any:
        unbounded.append(history_limit)
        return await unbounded_state(self, history_limit)

    monkeypatch.setattr(SessionApiPath, "_unbounded_state", counting)
    client = await _client(process_services)
    try:
        resumed = await _resume(client, session_id)
        adapter = [
            backend
            for backend in contract._opened_backends
            if backend.session_id == session_id
        ][-1]
        monkeypatch.setattr(adapter, "_goal_turns_to_settle", lambda _state: set())
        adapter._goal_clock.turns["running-goal-turn"] = object()

        # Do
        subscription = await adapter.subscribe(
            SessionReadParams(session_id=session_id, history=PageRequest(limit=500))
        )
        await subscription.events.aclose()
        adapter._goal_clock.turns.pop("running-goal-turn", None)
    finally:
        await client.close()

    # Assert
    assert resumed.state.history_before_cursor is not None
    assert unbounded == []


async def _append_hidden_tail_notice(
    client: AppServerClient, config_dir: Path, session_id: str, *, target: bool
) -> None:
    if target:
        config_file = config_dir / "config.toml"
        config = tomllib.loads(config_file.read_text(encoding="utf-8"))
        config["mcp_servers"] = [
            {
                "name": "broken",
                "transport": "stdio",
                "command": [sys.executable, "-c", "raise SystemExit(1)"],
            }
        ]
        config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
        await client.request("mcp/refresh", {"sessionId": session_id})
        return
    adapter = [
        backend
        for backend in contract._opened_backends
        if backend.session_id == session_id
    ][-1]
    runtime = adapter._session._runtime
    assert runtime is not None
    await runtime.append_public_history_entries([
        {
            "type": "notice",
            "id": "hidden-runtime-notice",
            "sessionId": session_id,
            "turnId": None,
            "createdAt": 1,
            "updatedAt": 1,
            "generationStatus": "completed",
            "relatedEntryId": None,
            "level": "warning",
            "message": "hidden runtime notice",
            "details": {"source": "runtime"},
        }
    ])


@pytest.mark.asyncio
@pytest.mark.usefixtures("host_platform")
@_RUNTIMES
async def test_an_all_hidden_tail_window_keeps_a_cursor_that_pages_to_older_history(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    config_dir: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    tmp_path: Path,
    target: bool,
) -> None:
    # Prepare
    _answering(
        target_model, backend_contract_mistral_response, ["answer 0", "answer 1"]
    )
    session_id = await _saved(
        monkeypatch,
        process_services,
        tmp_path,
        ["ask 0", "ask 1"],
        target=target,
        after_turns=lambda client, sid: _append_hidden_tail_notice(
            client, config_dir, sid, target=target
        ),
    )

    # Do
    monkeypatch.setattr(_session_api_path, "HISTORY_PAGE_WINDOW", 1)
    observer = await _client(process_services)
    try:
        resumed = await _resume(observer, session_id, history_limit=1)
        read = SessionReadResponse.model_validate(
            await observer.request(
                "session/read",
                SessionReadParams(
                    session_id=session_id, history=PageRequest(limit=1), turns=None
                ),
            )
        )
        before_resumed = await _older(
            observer, session_id, resumed.state.history_before_cursor
        )
        before_read = await _older(
            observer, session_id, read.state.history_before_cursor
        )
    finally:
        await observer.close()

    # Assert
    expected = _expected(["ask 0", "answer 0", "ask 1", "answer 1"])
    for response, before in ((resumed, before_resumed), (read, before_read)):
        assert response.state.history == []
        assert response.state.history_before_cursor is not None
        assert _texts(before) == expected
