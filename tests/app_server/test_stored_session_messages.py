"""Messages another session left for a session no process could open: what the
host keeps, refuses, and does when the session next opens.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import time
from typing import Any

import pytest
import respx

from tests.app_server.test_unified_harness_backend_adapter import (
    _harness_backend_host,
    _persist_with_a_turn,
    _streamed_answers,
)
from tests.conftest import build_test_vibe_config
from vibe.app_server._session_backend_port import SessionBackendError
from vibe.app_server.protocol import (
    ProtocolErrorCode,
    SessionOptions,
    SessionResumeParams,
    SessionStartParams,
)
from vibe.core.config import SessionLoggingConfig


def _request(session_id: str, key: str, text: str = "Go") -> dict[str, Any]:
    return {
        "sessionId": session_id,
        "idempotencyKey": key,
        "entries": [
            {
                "role": "user",
                "entryId": key,
                "content": [{"type": "text", "text": text}],
                "annotations": {},
            }
        ],
        "sender": {"sessionId": "someone"},
    }


async def _closed_session(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> tuple[Any, str, Path]:
    """A saved session no process holds: its host, id and ``meta.json``."""
    _streamed_answers(respx_mock)
    config = build_test_vibe_config(
        session_logging=SessionLoggingConfig(
            enabled=True, save_dir=str(tmp_path / "sessions")
        )
    )
    host = _harness_backend_host(config)
    started = await host.start(
        SessionStartParams(agent_config=SessionOptions(cwd=str(tmp_path)))
    )
    session_id = started.backend.session_id
    await _persist_with_a_turn(started.backend, "first")
    await started.backend.shutdown()
    return (
        host,
        session_id,
        tmp_path / "sessions" / "unified" / session_id / "meta.json",
    )


def _stored(meta: Path) -> list[dict[str, Any]]:
    inbox = meta.parent / "inbox.json"
    return json.loads(inbox.read_text(encoding="utf-8")) if inbox.exists() else []


@pytest.mark.asyncio
async def test_the_same_message_left_twice_is_kept_once(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    host, session_id, meta = await _closed_session(tmp_path, respx_mock)
    try:
        await host.leave_session_message(session_id, _request(session_id, "k-1"))
        await host.leave_session_message(session_id, _request(session_id, "k-1"))

        assert [m["idempotencyKey"] for m in _stored(meta)] == ["k-1"]
    finally:
        await host.shutdown()


@pytest.mark.asyncio
async def test_a_full_inbox_refuses_the_next_message(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    host, session_id, meta = await _closed_session(tmp_path, respx_mock)
    try:
        for index in range(50):
            await host.leave_session_message(
                session_id, _request(session_id, f"k-{index}")
            )

        with pytest.raises(SessionBackendError, match="inbox is full") as refused:
            await host.leave_session_message(session_id, _request(session_id, "k-50"))

        assert refused.value.code is ProtocolErrorCode.CONFLICT
        assert len(_stored(meta)) == 50
    finally:
        await host.shutdown()


@pytest.mark.asyncio
async def test_a_session_with_no_readable_metadata_is_not_reported_gone(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    host, session_id, meta = await _closed_session(tmp_path, respx_mock)
    try:
        meta.unlink()

        with pytest.raises(SessionBackendError) as refused:
            await host.leave_session_message(session_id, _request(session_id, "k-1"))

        assert refused.value.data is None
        assert refused.value.code is not ProtocolErrorCode.NOT_FOUND
    finally:
        await host.shutdown()


async def _opened_with(host: Any, session_id: str, meta: Path, *keys: str) -> Any:
    for key in keys:
        await host.leave_session_message(session_id, _request(session_id, key))
    return (await host.resume(SessionResumeParams(session_id=session_id))).backend


@pytest.mark.asyncio
async def test_a_refusal_the_sessions_state_makes_is_not_charged_to_the_message(
    tmp_path: Path, respx_mock: respx.MockRouter, monkeypatch: pytest.MonkeyPatch
) -> None:
    host, session_id, meta = await _closed_session(tmp_path, respx_mock)
    try:
        backend = await _opened_with(host, session_id, meta, "k-1")

        async def paused(params: Any) -> Any:
            raise SessionBackendError(
                ProtocolErrorCode.CONFLICT, "Paused", {"refusal": "paused"}
            )

        monkeypatch.setattr(backend, "enqueue_turn", paused)
        for _ in range(4):
            await backend._deliver_stored_messages(until_a_skill=False)

        assert [m.get("failedReplays") for m in _stored(meta)] == [None]
    finally:
        await host.shutdown()


@pytest.mark.asyncio
async def test_a_message_the_session_keeps_failing_to_queue_is_dropped_with_a_note(
    tmp_path: Path, respx_mock: respx.MockRouter, monkeypatch: pytest.MonkeyPatch
) -> None:
    host, session_id, meta = await _closed_session(tmp_path, respx_mock)
    try:
        backend = await _opened_with(host, session_id, meta, "k-1")

        async def broken(params: Any) -> Any:
            raise RuntimeError("broken")

        monkeypatch.setattr(backend, "enqueue_turn", broken)
        await backend._deliver_stored_messages(until_a_skill=False)
        assert [m["failedReplays"] for m in _stored(meta)] == [1]
        await backend._deliver_stored_messages(until_a_skill=False)
        await backend._deliver_stored_messages(until_a_skill=False)

        saved = json.loads(meta.read_text(encoding="utf-8"))
        assert _stored(meta) == []
        assert "someone" in saved["pending_context_notes"][0]
    finally:
        await host.shutdown()


def _prompt(session_id: str, key: str, text: str) -> Any:
    from vibe.app_server.protocol import (
        SessionTextContentBlock,
        TurnEnqueueParams,
        TurnUserInputEntry,
    )

    return TurnEnqueueParams(
        session_id=session_id,
        idempotency_key=key,
        entries=[
            TurnUserInputEntry(
                entry_id=key, content=[SessionTextContentBlock(text=text)]
            )
        ],
    )


@pytest.mark.asyncio
async def test_an_enqueue_starts_the_replay_when_the_opens_response_never_went_out(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    host, session_id, meta = await _closed_session(tmp_path, respx_mock)
    try:
        # Opened, but `after_response` never ran, as when the send failed.
        backend = await _opened_with(host, session_id, meta, "k-1")
        await backend.hold_next_enqueue_for_stored_messages()

        started = time.monotonic()
        await backend.enqueue_turn(_prompt(session_id, "live", "live"))

        assert time.monotonic() - started < 5
        assert _stored(meta) == []
    finally:
        await host.shutdown()


@pytest.mark.asyncio
async def test_a_stuck_replay_holds_one_enqueue_not_every_one(
    tmp_path: Path, respx_mock: respx.MockRouter, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vibe.app_server import _unified_harness_backend_adapter as adapter

    monkeypatch.setattr(adapter, "_STORED_MESSAGES_GATE_SECONDS", 0.3)
    stuck = asyncio.Event()
    host, session_id, meta = await _closed_session(tmp_path, respx_mock)
    try:
        backend = await _opened_with(host, session_id, meta, "k-1")
        await backend.hold_next_enqueue_for_stored_messages()

        async def never(*, until_a_skill: bool) -> None:
            await stuck.wait()

        monkeypatch.setattr(backend, "_deliver_stored_messages", never)

        first = time.monotonic()
        await backend.enqueue_turn(_prompt(session_id, "one", "one"))
        waited = time.monotonic() - first
        second = time.monotonic()
        await backend.enqueue_turn(_prompt(session_id, "two", "two"))

        assert waited >= 0.25
        assert time.monotonic() - second < 0.25
    finally:
        stuck.set()
        await host.shutdown()


@pytest.mark.asyncio
async def test_a_queued_message_invoking_a_skill_is_dropped_at_once_with_a_note(
    tmp_path: Path, respx_mock: respx.MockRouter, monkeypatch: pytest.MonkeyPatch
) -> None:
    host, session_id, meta = await _closed_session(tmp_path, respx_mock)
    try:
        request = _request(session_id, "k-1", "/audit the repo")
        request["delivery"] = "queue"
        await host.leave_session_message(session_id, request)
        backend = (
            await host.resume(SessionResumeParams(session_id=session_id))
        ).backend
        monkeypatch.setattr(
            backend,
            "_resolved_invoked_skills",
            lambda text, selected=(): [("audit", "Audit it.")],
        )

        await backend._deliver_stored_messages(until_a_skill=False)

        saved = json.loads(meta.read_text(encoding="utf-8"))
        assert _stored(meta) == []
        assert "invokes a skill" in saved["pending_context_notes"][0]
    finally:
        await host.shutdown()


@pytest.mark.asyncio
async def test_an_inbox_is_capped_in_bytes_too(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    host, session_id, meta = await _closed_session(tmp_path, respx_mock)
    try:
        big = "x" * 900_000
        await host.leave_session_message(session_id, _request(session_id, "k-1", big))
        await host.leave_session_message(session_id, _request(session_id, "k-2", big))

        with pytest.raises(SessionBackendError, match="inbox is full"):
            await host.leave_session_message(
                session_id, _request(session_id, "k-3", big)
            )

        assert len(_stored(meta)) == 2
    finally:
        await host.shutdown()


@pytest.mark.asyncio
async def test_the_inbox_lives_in_its_own_file_not_in_meta_json(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    host, session_id, meta = await _closed_session(tmp_path, respx_mock)
    try:
        await host.leave_session_message(session_id, _request(session_id, "k-1"))

        inbox = json.loads((meta.parent / "inbox.json").read_text(encoding="utf-8"))
        assert [m["idempotencyKey"] for m in inbox] == ["k-1"]
        assert "pending_session_messages" not in json.loads(
            meta.read_text(encoding="utf-8")
        )
    finally:
        await host.shutdown()


@pytest.mark.asyncio
async def test_an_unreadable_inbox_is_never_overwritten(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    host, session_id, meta = await _closed_session(tmp_path, respx_mock)
    try:
        inbox = meta.parent / "inbox.json"
        inbox.write_text("{not json", encoding="utf-8")

        with pytest.raises(OSError, match="Unreadable session inbox"):
            await host.leave_session_message(session_id, _request(session_id, "k-1"))

        assert inbox.read_text(encoding="utf-8") == "{not json"
    finally:
        await host.shutdown()


@pytest.mark.parametrize(
    "payload", ['{"a": 1}', '"text"', '[{"idempotencyKey": "a"}, 3]']
)
def test_a_wrong_shaped_inbox_is_unreadable_and_never_overwritten(
    tmp_path: Path, payload: str
) -> None:
    from vibe.app_server._session_inbox import SessionInbox

    (tmp_path / "inbox.json").write_text(payload, encoding="utf-8")
    inbox = SessionInbox(tmp_path)

    with pytest.raises(OSError, match="Unreadable session inbox"):
        inbox.read()
    with pytest.raises(OSError, match="Unreadable session inbox"):
        inbox.append({"idempotencyKey": "k"})
    with pytest.raises(OSError, match="Unreadable session inbox"):
        inbox.drop("a")

    assert (tmp_path / "inbox.json").read_text(encoding="utf-8") == payload


def test_a_session_without_an_inbox_reads_empty_and_creates_nothing(
    tmp_path: Path,
) -> None:
    from vibe.app_server._session_inbox import SessionInbox

    assert SessionInbox(tmp_path).read() == []
    assert list(tmp_path.iterdir()) == []


def test_another_process_holding_the_inbox_lock_excludes_a_rewrite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vibe.app_server import _session_inbox
    from vibe.app_server._session_inbox import SessionInbox
    from vibe.core.utils.file_lock import acquire_file_lock, release_file_lock

    monkeypatch.setattr(_session_inbox, "_LOCK_WAIT_SECONDS", 0.2)
    inbox = SessionInbox(tmp_path)
    assert inbox.append({"idempotencyKey": "a"}) == "kept"

    # A second open file description conflicts with the first, as another process does.
    with (tmp_path / "inbox.lock").open("a+b") as other:
        acquire_file_lock(other)
        try:
            with pytest.raises(OSError, match="is locked"):
                inbox.drop("a")
        finally:
            release_file_lock(other)

    assert [m["idempotencyKey"] for m in inbox.read()] == ["a"]
    inbox.drop("a")
    assert inbox.read() == []


def test_an_inbox_held_by_another_process_does_not_block_another_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vibe.app_server import _session_inbox
    from vibe.app_server._session_inbox import SessionInbox
    from vibe.core.utils.file_lock import acquire_file_lock, release_file_lock

    monkeypatch.setattr(_session_inbox, "_LOCK_WAIT_SECONDS", 0.2)
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    with (tmp_path / "a" / "inbox.lock").open("a+b") as held:
        acquire_file_lock(held)
        try:
            with pytest.raises(OSError, match="is locked"):
                SessionInbox(tmp_path / "a").append({"idempotencyKey": "k"})
            assert (
                SessionInbox(tmp_path / "b").append({"idempotencyKey": "k"}) == "kept"
            )
        finally:
            release_file_lock(held)


@pytest.mark.asyncio
async def test_an_inbox_that_cannot_be_rewritten_does_not_stop_the_replay(
    tmp_path: Path, respx_mock: respx.MockRouter
) -> None:
    host, session_id, meta = await _closed_session(tmp_path, respx_mock)
    try:
        backend = await _opened_with(host, session_id, meta, "k-1")
        (meta.parent / "inbox.json").write_text("[1]", encoding="utf-8")

        await backend._drop_stored_message("k-1")
        await backend._replace_stored_message("k-1", {"idempotencyKey": "k-1"})

        assert (meta.parent / "inbox.json").read_text(encoding="utf-8") == "[1]"
    finally:
        await host.shutdown()
