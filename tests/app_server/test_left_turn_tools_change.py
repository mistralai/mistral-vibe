"""A session left mid-turn, reopened by a build whose app-server tools differ,
as after a Desktop update: the runtime refuses the new tools while the turn
runs, so they are written once it ends, and the session opens and takes
messages meanwhile.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from mistralai_vibe_local_harness.protocol import (
    RustCompletionResult,
    RustCompletionSucceededEvent,
    RustTextContentBlock,
    RustTokenUsage,
)
from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    ToolDefinition,
)
from tests.app_server.test_interrupted_session_listing import (
    DESKTOP,
    _left_mid_turn_by,
    _Multiplexed,
    _read_once_idle,
)
from tests.app_server.test_server_resumes_left_turns import (
    _open_resuming,
    _Resuming,
    _until_completed,
)
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._session_api_commands import SessionApiCommands
from vibe.app_server._unified_harness_backend_adapter import (
    UnifiedHarnessBackendAdapter,
)

_local_actions = pytest.importorskip("mistralai_vibe_local_harness.vibe._local_actions")

USAGE = RustTokenUsage(input_tokens=10, output_tokens=5, total_tokens=15)

_NEW_TOOL = ToolDefinition(
    namespace="sandbox",
    name="echo",
    description="Echo the input.",
    input_schema={"type": "object"},
    model_access="direct",
)


class _NewBuild:
    """The next build: one more app-server tool, and a model held until released.

    ``written`` lists, for each tool write the runtime accepted, whether the
    model was released by then.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.asked = asyncio.Event()
        self.release = asyncio.Event()
        self.written: list[bool] = []
        definitions = UnifiedHarnessBackendAdapter._app_server_tool_definitions
        write_tools = SessionApiCommands.write_tools

        def with_new_tool(self_: UnifiedHarnessBackendAdapter) -> list[ToolDefinition]:
            return [*definitions(self_), _NEW_TOOL]

        async def recorded(
            self_: SessionApiCommands, tools: Sequence[ToolDefinition]
        ) -> bool:
            written = await write_tools(self_, tools)
            if _NEW_TOOL in tools:
                self.written.append(self.release.is_set())
            return written

        async def execute_completion(action: Any, *_args: Any, **_kwargs: Any) -> Any:
            self.asked.set()
            await self.release.wait()
            return RustCompletionSucceededEvent(
                action_id=action.action_id,
                result=RustCompletionResult(
                    parts=[RustTextContentBlock(text="done")],
                    finish_reason="stop",
                    usage=USAGE,
                ),
            )

        monkeypatch.setattr(
            UnifiedHarnessBackendAdapter, "_app_server_tool_definitions", with_new_tool
        )
        monkeypatch.setattr(SessionApiCommands, "write_tools", recorded)
        monkeypatch.setattr(_local_actions, "execute_completion", execute_completion)


def _texts(read: Any) -> list[str]:
    return [
        block["text"]
        for entry in read["state"]["history"]
        for block in entry.get("content") or []
        if block.get("type") == "text"
    ]


@pytest.mark.asyncio
async def test_a_left_turn_is_carried_on_and_the_new_tools_written_when_it_ends(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A session Desktop left mid-turn; the next build adds a tool.
    *Do*: Desktop connects again and opts in to resuming its left turns; the
        model answers once the turn has resumed.
    *Assert*: The turn completes, and the new tool is written after it ended.
    """
    # Prepare
    _calls, session_id = await _left_mid_turn_by(
        DESKTOP, config_dir, tmp_path, monkeypatch, process_services
    )
    build = _NewBuild(monkeypatch)

    # Do
    second = _Resuming(process_services)
    await _open_resuming(second, "1", DESKTOP)
    await asyncio.wait_for(build.asked.wait(), timeout=10)
    build.release.set()
    read = await _until_completed(second, "1", session_id)
    for _ in range(250):
        if build.written:
            break
        await asyncio.sleep(0.02)
    await second.close()

    # Assert
    assert [turn["status"] for turn in read["state"]["turns"]] == ["completed"]
    assert build.written == [True]


@pytest.mark.asyncio
async def test_a_chat_resumed_on_a_left_turn_takes_messages_before_the_new_tools(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A session Desktop left mid-turn; the next build adds a tool.
    *Do*: Desktop resumes the chat while the carried-on turn waits on its
        model, queues a message, then the model answers.
    *Assert*: The resume is accepted and the message waits for the turn; both
        are answered, the history shows one "Resumed after a restart"
        checkpoint, and the new tool is written once the first turn ended.
    """
    # Prepare
    _calls, session_id = await _left_mid_turn_by(
        DESKTOP, config_dir, tmp_path, monkeypatch, process_services
    )
    build = _NewBuild(monkeypatch)
    second = _Multiplexed(process_services)
    await second.open("1", **DESKTOP)

    # Do
    resumed = await second.request("1", "session/resume", {"sessionId": session_id})
    await asyncio.wait_for(build.asked.wait(), timeout=10)
    queued = await second.request(
        "1",
        "session/turn/enqueue",
        {
            "sessionId": session_id,
            "entries": [
                {"role": "user", "content": [{"type": "text", "text": "and then"}]}
            ],
        },
    )
    build.release.set()
    read = await _read_once_idle(second, session_id)
    for _ in range(250):
        if _texts(read)[-2:] == ["and then", "done"]:
            break
        await asyncio.sleep(0.02)
        read = await _read_once_idle(second, session_id)
    await second.close()

    # Assert
    assert "error" not in resumed, resumed
    assert queued["result"]["waits"] is True
    assert _texts(read) == ["work on it", "done", "and then", "done"]
    assert [
        entry["kind"]
        for entry in read["state"]["history"]
        if entry.get("type") == "checkpoint"
    ] == ["resumed"]
    assert build.written and all(build.written)


@pytest.mark.asyncio
async def test_a_left_turn_whose_opens_fail_shows_one_resumed_checkpoint(
    config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A session Desktop left mid-turn; the next build fails to
        write its tools.
    *Do*: Desktop resumes the chat twice, each open failing after the turn
        has carried on, then once more with the tools written.
    *Assert*: The history shows one "Resumed after a restart" checkpoint for
        that turn.
    """
    # Prepare
    _calls, session_id = await _left_mid_turn_by(
        DESKTOP, config_dir, tmp_path, monkeypatch, process_services
    )
    build = _NewBuild(monkeypatch)
    write_tools = SessionApiCommands.write_tools

    async def failing(_self: SessionApiCommands, _tools: Any) -> None:
        raise RuntimeError("the tools could not be written")

    monkeypatch.setattr(SessionApiCommands, "write_tools", failing)

    # Do
    failed = []
    for _ in range(2):
        client = _Multiplexed(process_services)
        await client.open("1", **DESKTOP)
        failed.append(
            await client.request("1", "session/resume", {"sessionId": session_id})
        )
        await client.close()
    monkeypatch.setattr(SessionApiCommands, "write_tools", write_tools)
    build.release.set()
    client = _Multiplexed(process_services)
    await client.open("1", **DESKTOP)
    await client.request("1", "session/resume", {"sessionId": session_id})
    read = await _read_once_idle(client, session_id)
    await client.close()

    # Assert
    assert all("error" in response for response in failed), failed
    assert [
        entry["turnId"]
        for entry in read["state"]["history"]
        if entry.get("type") == "checkpoint" and entry.get("kind") == "resumed"
    ] == [read["state"]["turns"][0]["id"]]
