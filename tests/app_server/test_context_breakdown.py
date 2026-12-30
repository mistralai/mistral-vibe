"""Tests for the `/context` breakdown in `vibe.app_server._context_breakdown`."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import gc
import json
from pathlib import Path
import threading
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock
import weakref

import pytest

from mistralai_vibe_local_harness.protocol import (
    RustAssistantMessage,
    RustImageContentBlock,
    RustJsonToolArguments,
    RustModelToolCallPart,
    RustSystemMessage,
    RustTextContentBlock,
    RustToolDefinition,
    RustToolMessage,
    RustUserMessage,
)
from mistralai_vibe_local_harness.vibe import ModelRequest
from vibe.app_server import _context_breakdown
from vibe.app_server._context_breakdown import (
    ModelRequestLog,
    PayloadSizes,
    build_context_breakdown,
    payload_sizes,
)
from vibe.app_server._unified_harness_backend_adapter import (
    UnifiedHarnessBackendAdapter,
)
from vibe.app_server.models import (
    IdleSessionStatus,
    PublicSession,
    PublicSessionState,
    TokenUsage,
)
from vibe.app_server.protocol import ContextCategoryId
from vibe.core.tools.builtins.skill import skill_content_marker

_SKILL_BODY = (
    f"{skill_content_marker('review')}\n# Skill: review\nbody\n</skill_content>"
)


def _text(text: str) -> RustTextContentBlock:
    return RustTextContentBlock(text=text)


def _state(usage: TokenUsage | None) -> PublicSessionState:
    return PublicSessionState(
        event_id=0,
        session=PublicSession(
            id="session-1",
            status=IdleSessionStatus(),
            created_at=1,
            updated_at=1,
            context_usage=usage,
        ),
        history=[],
    )


def test_payload_sizes_split_a_model_input_by_category() -> None:
    tool = RustToolDefinition(
        name="read_file",
        description="Read a file.",
        parameters={"type": "object", "properties": {"path": {"type": "string"}}},
    )
    arguments = RustJsonToolArguments(raw='{"name":"review"}', value={"name": "review"})
    sizes = payload_sizes(
        [
            RustSystemMessage(content=[_text("system prompt")]),
            RustUserMessage(content=[_text("/review this"), _text(_SKILL_BODY)]),
            RustAssistantMessage(
                content=[
                    _text("loading"),
                    RustModelToolCallPart(id="c1", name="skill", arguments=arguments),
                ]
            ),
            RustToolMessage(
                tool_call_id="c1",
                name="skill",
                outcome="success",
                content=[_text("loaded skill body")],
            ),
            RustToolMessage(
                tool_call_id="c2",
                name="read_file",
                outcome="success",
                content=[
                    _text("file text"),
                    RustImageContentBlock(data="AAAA", mime_type="image/png"),
                ],
            ),
        ],
        [tool],
    )

    assert sizes == PayloadSizes(
        system=len("system prompt"),
        tools=len("read_file")
        + len("Read a file.")
        + len(json.dumps(tool.parameters, separators=(",", ":"))),
        skills=len(_SKILL_BODY) + len("loaded skill body"),
        # Images are not text: they cost tokens the character share cannot see.
        conversation=len("/review this")
        + len("loading")
        + len("skill")
        + len(arguments.raw)
        + len("file text"),
    )


def test_unmeasured_session_has_no_estimates() -> None:
    breakdown = build_context_breakdown(
        _state(None),
        payload=PayloadSizes(system=10, conversation=10),
        context_window=200_000,
        compaction_threshold=150_000,
    )

    assert breakdown.measured is False
    assert breakdown.used_tokens == 0
    assert all(category.estimated_tokens == 0 for category in breakdown.categories)


def test_input_tokens_split_by_share_and_output_joins_the_conversation() -> None:
    breakdown = build_context_breakdown(
        _state(TokenUsage(input_tokens=1_000, output_tokens=50)),
        payload=PayloadSizes(system=400, tools=300, skills=100, conversation=200),
        context_window=200_000,
        compaction_threshold=150_000,
    )

    tokens = {c.id: c.estimated_tokens for c in breakdown.categories}
    assert breakdown.used_tokens == 1_050
    assert tokens == {
        ContextCategoryId.SYSTEM: 400,
        ContextCategoryId.TOOLS: 300,
        ContextCategoryId.SKILLS: 100,
        ContextCategoryId.CONVERSATION: 250,
    }
    assert breakdown.total_characters == 1_000


def test_estimates_sum_exactly_to_the_measured_total() -> None:
    breakdown = build_context_breakdown(
        _state(TokenUsage(input_tokens=7, output_tokens=2)),
        payload=PayloadSizes(system=3, tools=3, skills=3, conversation=3),
        context_window=100,
        compaction_threshold=90,
    )

    assert sum(c.estimated_tokens for c in breakdown.categories) == 9


def test_an_unseen_model_input_reports_the_total_without_a_split() -> None:
    breakdown = build_context_breakdown(
        _state(TokenUsage(input_tokens=1_000, output_tokens=0)),
        payload=None,
        context_window=200_000,
        compaction_threshold=150_000,
    )

    assert breakdown.measured is True
    assert breakdown.used_tokens == 1_000
    assert breakdown.categories == []


def test_a_reading_zeroed_by_compaction_is_unmeasured_and_unsplit() -> None:
    # Compaction zeroes the usage without a new model input: the newest input
    # (in memory or saved for a resume) describes the context it replaced.
    breakdown = build_context_breakdown(
        _state(TokenUsage(input_tokens=0, output_tokens=0)),
        payload=PayloadSizes(system=400, tools=300, skills=100, conversation=200),
        context_window=200_000,
        compaction_threshold=150_000,
    )

    assert breakdown.measured is False
    assert breakdown.used_tokens == 0
    assert breakdown.categories == []
    assert breakdown.total_characters == 0


def test_a_reading_without_input_tokens_is_unmeasured() -> None:
    breakdown = build_context_breakdown(
        _state(TokenUsage(input_tokens=0, output_tokens=50)),
        payload=PayloadSizes(system=400, tools=300, skills=100, conversation=200),
        context_window=200_000,
        compaction_threshold=150_000,
    )

    assert breakdown.measured is False
    assert breakdown.categories == []


def test_threshold_is_clamped_to_the_window() -> None:
    breakdown = build_context_breakdown(
        _state(None), payload=None, context_window=100, compaction_threshold=500
    )

    assert breakdown.compaction_threshold == 100


def _system_request(turn_id: str, text: str) -> ModelRequest:
    return ModelRequest(
        turn_id=turn_id, messages=(RustSystemMessage(content=[_text(text)]),), tools=()
    )


def test_the_log_keys_the_root_and_each_child_apart() -> None:
    log = ModelRequestLog()
    log.bind("root-1", None)

    log.record(_system_request("turn-abc", "root"))
    log.record(_system_request("child-1:turn:2", "child prompt"))

    assert log.latest("root-1") == PayloadSizes(system=len("root"))
    assert log.latest("child-1") == PayloadSizes(system=len("child prompt"))
    assert log.latest("child-2") is None


def test_a_saved_split_survives_a_new_process(tmp_path: Path) -> None:
    (tmp_path / "root-1").mkdir()
    (tmp_path / "child-1").mkdir()
    first = ModelRequestLog()
    first.bind("root-1", tmp_path)
    first.record(_system_request("turn-abc", "root"))
    first.record(_system_request("child-1:turn:2", "child prompt"))

    reopened = ModelRequestLog()
    reopened.bind("root-1", tmp_path)

    assert reopened.latest("root-1") is None
    assert reopened.saved("root-1") == PayloadSizes(system=len("root"))
    assert reopened.saved("child-1") == PayloadSizes(system=len("child prompt"))
    assert reopened.saved("child-2") is None


def test_a_session_not_on_disk_keeps_its_split_in_memory(tmp_path: Path) -> None:
    log = ModelRequestLog()
    log.bind("root-1", tmp_path)

    log.record(_system_request("turn-abc", "root"))

    assert log.latest("root-1") == PayloadSizes(system=len("root"))
    assert not (tmp_path / "root-1").exists()


def test_an_unreadable_saved_split_is_ignored(tmp_path: Path) -> None:
    (tmp_path / "root-1").mkdir()
    (tmp_path / "root-1" / "context-breakdown.json").write_text("{", "utf-8")
    log = ModelRequestLog()
    log.bind("root-1", tmp_path)

    assert log.saved("root-1") is None


def _on_loop_thread() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


@pytest.mark.asyncio
async def test_the_saved_split_is_written_off_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "root-1").mkdir()
    written = threading.Event()
    on_loop: list[bool] = []

    def write(session_dir: Path, sizes: PayloadSizes) -> None:
        on_loop.append(_on_loop_thread())
        written.set()

    monkeypatch.setattr(_context_breakdown, "_write_sizes", write)
    log = ModelRequestLog()
    log.bind("root-1", tmp_path)

    log.record(_system_request("turn-abc", "root"))

    assert await asyncio.to_thread(written.wait, 5)
    assert on_loop == [False]


@pytest.mark.asyncio
async def test_writes_queued_behind_a_slow_one_collapse_to_the_newest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "root-1").mkdir()
    first_write_started = threading.Event()
    release = threading.Event()
    newest_written = threading.Event()
    written: list[int] = []
    write_sizes = _context_breakdown._write_sizes

    def slow_write(session_dir: Path, sizes: PayloadSizes) -> None:
        first_write_started.set()
        release.wait(5)
        write_sizes(session_dir, sizes)
        written.append(sizes.system)
        if sizes.system == 5:
            newest_written.set()

    monkeypatch.setattr(_context_breakdown, "_write_sizes", slow_write)
    log = ModelRequestLog()
    log.bind("root-1", tmp_path)

    log.record(_system_request("turn-abc", "x"))
    assert await asyncio.to_thread(first_write_started.wait, 5)
    for length in range(2, 6):
        log.record(_system_request("turn-abc", "x" * length))
    release.set()

    assert await asyncio.to_thread(newest_written.wait, 5)
    assert written == [1, 5]
    assert log.saved("root-1") == PayloadSizes(system=5)


@pytest.mark.asyncio
async def test_a_failed_write_does_not_stop_the_next_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "root-1").mkdir()
    attempted = threading.Event()
    saved = threading.Event()
    write_sizes = _context_breakdown._write_sizes
    failures = [RuntimeError("disk driver bug")]

    def failing_once(session_dir: Path, sizes: PayloadSizes) -> None:
        attempted.set()
        if failures:
            raise failures.pop()
        write_sizes(session_dir, sizes)
        saved.set()

    monkeypatch.setattr(_context_breakdown, "_write_sizes", failing_once)
    log = ModelRequestLog()
    log.bind("root-1", tmp_path)
    log.record(_system_request("turn-abc", "first"))
    assert await asyncio.to_thread(attempted.wait, 5)

    log.record(_system_request("turn-abc", "second"))

    assert await asyncio.to_thread(saved.wait, 5)
    assert log.saved("root-1") == PayloadSizes(system=len("second"))


def test_tool_sizes_are_measured_once_per_tool_catalogue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    measured: list[int] = []
    tool_characters = _context_breakdown.tool_characters

    def counting(tools: Iterable[RustToolDefinition]) -> int:
        measured.append(1)
        return tool_characters(tools)

    monkeypatch.setattr(_context_breakdown, "tool_characters", counting)
    tool = RustToolDefinition(
        name="read_file", description="", parameters={"type": "object"}
    )
    log = ModelRequestLog()
    log.bind("root-1", None)

    log.record(_tools_request("turn-abc", tool))
    log.record(_tools_request("turn-abc", tool))
    changed = tool.model_copy(update={"name": "read"})
    log.record(_tools_request("turn-abc", changed))

    assert len(measured) == 2
    assert log.latest("root-1") == PayloadSizes(tools=tool_characters([changed]))


def test_interleaved_children_each_measure_their_tools_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    measured: list[int] = []
    tool_characters = _context_breakdown.tool_characters

    def counting(tools: Iterable[RustToolDefinition]) -> int:
        measured.append(1)
        return tool_characters(tools)

    monkeypatch.setattr(_context_breakdown, "tool_characters", counting)
    log = ModelRequestLog()
    log.bind("root-1", None)
    tools = [
        RustToolDefinition(name=f"tool-{child}", description="", parameters={})
        for child in range(12)
    ]

    for _ in range(3):
        for child, tool in enumerate(tools):
            log.record(_tools_request(f"child-{child}:turn:1", tool))

    assert len(measured) == len(tools)


@pytest.mark.asyncio
async def test_a_flush_puts_the_newest_split_on_disk(tmp_path: Path) -> None:
    (tmp_path / "root-1").mkdir()
    log = ModelRequestLog()
    log.bind("root-1", tmp_path)

    log.record(_system_request("turn-abc", "first"))
    log.record(_system_request("turn-abc", "newest"))
    await log.flush()

    assert log.saved("root-1") == PayloadSizes(system=len("newest"))


def test_a_finished_child_session_keeps_no_tools_alive() -> None:
    log = ModelRequestLog()
    log.bind("root-1", None)
    first = RustToolDefinition(name="a", description="", parameters={})
    log.record(_tools_request("child-1:turn:1", first))
    first_alive = weakref.ref(first)
    del first

    log.record(
        _tools_request(
            "child-2:turn:1",
            RustToolDefinition(name="b", description="", parameters={}),
        )
    )
    gc.collect()

    assert first_alive() is None


def _tools_request(turn_id: str, *tools: RustToolDefinition) -> ModelRequest:
    return ModelRequest(turn_id=turn_id, messages=(), tools=tools)


@pytest.mark.asyncio
async def test_flushes_finish_when_their_saves_queue_behind_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # One worker per log: each first save holds it until every flush is
    # waiting, and each log's child records after its flush began, so the
    # child's save queues behind the flush that waits for it.
    sessions = 4
    asyncio.get_running_loop().set_default_executor(
        ThreadPoolExecutor(max_workers=sessions)
    )
    release = threading.Event()
    all_roots_holding = threading.Event()
    holding = threading.Lock()
    held_count = 0
    write_sizes = _context_breakdown._write_sizes

    def held_write(session_dir: Path, sizes: PayloadSizes) -> None:
        nonlocal held_count
        if session_dir.name.startswith("root-"):
            with holding:
                held_count += 1
                if held_count == sessions:
                    all_roots_holding.set()
            release.wait(5)
        write_sizes(session_dir, sizes)

    monkeypatch.setattr(_context_breakdown, "_write_sizes", held_write)
    logs: list[ModelRequestLog] = []
    for index in range(sessions):
        for session_id in (f"root-{index}", f"child-{index}"):
            (tmp_path / session_id).mkdir()
        log = ModelRequestLog()
        log.bind(f"root-{index}", tmp_path)
        log.record(_system_request("turn-abc", "root"))
        logs.append(log)
    flushes = [asyncio.ensure_future(log.flush()) for log in logs]
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 5.0
    while not all_roots_holding.is_set():
        if loop.time() > deadline:
            pytest.fail("the root saves never all reached their hold")
        await asyncio.sleep(0.01)
    for index, log in enumerate(logs):
        log.record(_system_request(f"child-{index}:turn:1", "child"))
    release.set()

    await asyncio.wait_for(asyncio.gather(*flushes), 1.0)

    assert [log.saved(f"child-{index}") for index, log in enumerate(logs)] == [
        PayloadSizes(system=len("child"))
    ] * sessions


@pytest.mark.asyncio
async def test_a_cancelled_flush_at_session_close_still_closes_the_telemetry() -> None:
    adapter = cast(
        Any, UnifiedHarnessBackendAdapter.__new__(UnifiedHarnessBackendAdapter)
    )
    adapter._persist_session_metadata_best_effort = AsyncMock()
    adapter._release_titles = Mock()
    adapter._scheduled_loops = SimpleNamespace(persist=AsyncMock())
    adapter._goal = SimpleNamespace(suspend=AsyncMock())
    adapter._commands = SimpleNamespace(close=AsyncMock())
    adapter._session = SimpleNamespace(shutdown=AsyncMock())
    adapter._context = SimpleNamespace(
        model_requests=SimpleNamespace(
            flush=AsyncMock(side_effect=asyncio.CancelledError)
        )
    )
    adapter._telemetry = SimpleNamespace(aclose=AsyncMock())

    with pytest.raises(asyncio.CancelledError):
        await adapter._save_and_close_runtime()

    adapter._telemetry.aclose.assert_awaited_once()


def test_a_refused_request_is_kept_apart_from_the_measured_one() -> None:
    log = ModelRequestLog()
    log.bind("root-1", None)
    log.record(_system_request("turn-abc", "measured"))

    log.record(
        replace(
            _system_request("turn-def", "refused prompt"),
            refusal="64000 maximum context length",
        )
    )

    # The breakdown pairs the newest input with the newest usage reading, which
    # a refused call does not have.
    assert log.latest("root-1") == PayloadSizes(system=len("measured"))
    refused = log.take_refused("root-1", "turn-def")
    assert refused is not None
    assert refused.turn_id == "turn-def"
    assert refused.refusal == "64000 maximum context length"
    assert refused.purpose == "agent"
    assert not refused.has_media
    # Core reports each refusal once.
    assert log.take_refused("root-1", "turn-def") is None


def test_a_refused_summary_is_kept_but_a_measured_one_is_not() -> None:
    log = ModelRequestLog()
    log.bind("root-1", None)

    log.record(replace(_system_request("turn-abc", "summary"), purpose="compaction"))
    log.record(
        replace(
            _system_request("turn-abc", "refused summary"),
            purpose="compaction",
            refusal="The prompt exceeds the model's context limit.",
        )
    )

    # A summary request is not the context the agent works in.
    assert log.latest("root-1") is None
    refused = log.take_refused("root-1", "turn-abc")
    assert refused is not None
    assert refused.purpose == "compaction"
