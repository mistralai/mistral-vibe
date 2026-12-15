from __future__ import annotations

import asyncio
import base64
from pathlib import Path
import threading
import time
from typing import Any

import pytest

from vibe.app_server._dispatch import RequestFailure
from vibe.app_server._effect_models import (
    EffectDetail,
    FileWriteEffectDetail,
    FileWriteEffectInput,
    ShellEffectDetail,
    ShellEffectInput,
)
from vibe.app_server._settled_callbacks import (
    MAX_SETTLED_AGE_MS,
    MAX_SETTLED_CALLBACKS,
    SettledCallbacksStore,
    _ParsedStore,
    compact_settled_callback,
)
from vibe.app_server.models import (
    AnsweredCallbackState,
    ApprovalCallbackDetail,
    ApprovalCallbackOutput,
    ApprovalDecision,
    ApprovalDecisionType,
    CancelledCallbackState,
    EffectCallDisplay,
    ExpiredCallbackState,
    PublicCallbackEntry,
    PublicEntryGenerationStatus,
    RequiredPermission,
    UserInputCallbackDetail,
    UserInputCallbackOutput,
)
from vibe.app_server.protocol import PendingCallbackEntry, ProtocolErrorCode
from vibe.permissions import PermissionScope
from vibe.questions import (
    QuestionChoice,
    UserAnswer,
    UserQuestion,
    UserQuestionRequest,
    UserQuestionResult,
)

_OWNER_A = ("desktop", "org-1", "ws-1", "u-1")
_OWNER_B = ("desktop", "org-1", "ws-1", "u-2")


def _approval_entry(
    session_id: str,
    callback_id: str,
    *,
    opened_at: int = 1_000,
    closed_at: int = 2_000,
    effect: EffectDetail | None = None,
    tool_name: str = "bash",
    state: AnsweredCallbackState
    | CancelledCallbackState
    | ExpiredCallbackState
    | None = None,
    reason: str = "Needs approval",
) -> PendingCallbackEntry:
    resolved_effect: EffectDetail = effect or ShellEffectDetail(
        tool_name=tool_name,
        input=ShellEffectInput(command="ls"),
        display=EffectCallDisplay(summary="Run ls", status_text="Running ls"),
    )
    callback = PublicCallbackEntry(
        id=callback_id,
        session_id=session_id,
        created_at=opened_at,
        updated_at=closed_at,
        generation_status=PublicEntryGenerationStatus.COMPLETED,
        callback_id=callback_id,
        title="Approval required",
        detail=ApprovalCallbackDetail(
            effect=resolved_effect,
            required_permissions=[
                RequiredPermission(
                    scope=PermissionScope.COMMAND_PATTERN,
                    invocation_pattern="ls",
                    session_pattern="ls *",
                    label="Run ls",
                )
            ],
            choices=[
                ApprovalDecisionType.APPROVE,
                ApprovalDecisionType.APPROVE_FOR_SESSION,
                ApprovalDecisionType.DENY,
            ],
            reason=reason,
        ),
        state=state
        or AnsweredCallbackState(
            output=ApprovalCallbackOutput(
                decision=ApprovalDecision(type=ApprovalDecisionType.APPROVE)
            )
        ),
    )
    return PendingCallbackEntry(
        session_id=session_id,
        title=f"Session {session_id}",
        cwd="/tmp/repo",
        callback=callback,
        opened_at=opened_at,
        closed_at=closed_at,
    )


def _question_entry(
    session_id: str,
    callback_id: str,
    *,
    opened_at: int = 1_000,
    closed_at: int = 2_000,
    answer_text: str = "Postgres",
    canceled: bool = False,
) -> PendingCallbackEntry:
    callback = PublicCallbackEntry(
        id=callback_id,
        session_id=session_id,
        created_at=opened_at,
        updated_at=closed_at,
        generation_status=PublicEntryGenerationStatus.COMPLETED,
        callback_id=callback_id,
        title="User input required",
        detail=UserInputCallbackDetail(
            request=UserQuestionRequest(
                questions=[
                    UserQuestion(
                        question="Which database?",
                        options=[
                            QuestionChoice(label="Postgres", description="Primary"),
                            QuestionChoice(label="SQLite", description="Local"),
                        ],
                    )
                ]
            )
        ),
        state=AnsweredCallbackState(
            output=UserInputCallbackOutput(
                result=UserQuestionResult(
                    answers=[]
                    if canceled
                    else [UserAnswer(question="Which database?", answer=answer_text)],
                    cancelled=canceled,
                )
            )
        ),
    )
    return PendingCallbackEntry(
        session_id=session_id,
        title=f"Session {session_id}",
        cwd="/tmp/repo",
        callback=callback,
        opened_at=opened_at,
        closed_at=closed_at,
    )


def test_compact_settled_callback_strips_large_file_payloads_and_keeps_shell_command() -> (
    None
):
    write_entry = _approval_entry(
        "s-1",
        "cb-write",
        tool_name="write_file",
        effect=FileWriteEffectDetail(
            tool_name="write_file",
            input=FileWriteEffectInput(file_path="big.txt", content="x" * 100_000),
            display=EffectCallDisplay(
                summary="Write big.txt",
                status_text="Writing big.txt",
                content="x" * 50_000,
            ),
        ),
    )
    compacted_write = compact_settled_callback(write_entry.callback)
    assert isinstance(compacted_write.detail, ApprovalCallbackDetail)
    assert isinstance(compacted_write.detail.effect, FileWriteEffectDetail)
    assert compacted_write.detail.effect.input is None
    assert compacted_write.detail.effect.display.summary == "Write big.txt"
    assert compacted_write.detail.effect.display.content is None
    assert compacted_write.detail.required_permissions[0].session_pattern == "ls *"

    shell_entry = _approval_entry(
        "s-1",
        "cb-shell",
        tool_name="bash",
        effect=ShellEffectDetail(
            tool_name="bash",
            input=ShellEffectInput(command="pnpm test --filter web"),
            display=EffectCallDisplay(
                summary="pnpm test --filter web", status_text="Running command"
            ),
        ),
    )
    compacted_shell = compact_settled_callback(shell_entry.callback)
    assert isinstance(compacted_shell.detail, ApprovalCallbackDetail)
    assert isinstance(compacted_shell.detail.effect, ShellEffectDetail)
    assert compacted_shell.detail.effect.input is not None
    assert compacted_shell.detail.effect.input.command == "pnpm test --filter web"


@pytest.mark.asyncio
async def test_store_paginates_newest_closed_first_with_stable_cursors(
    tmp_path: Path,
) -> None:
    now = 100_000
    store = SettledCallbacksStore(tmp_path / "pending-callbacks", clock=lambda: now)

    for idx in range(5):
        await store.record(
            _OWNER_A,
            _approval_entry(
                f"s-{idx}",
                f"cb-{idx}",
                opened_at=10_000 + idx,
                closed_at=20_000 + idx * 100,
            ),
        )

    page1, cursor1 = await store.read(_OWNER_A, limit=2)
    assert [entry.callback.callback_id for entry in page1] == ["cb-4", "cb-3"]
    assert cursor1 is not None

    page2, cursor2 = await store.read(_OWNER_A, cursor=cursor1, limit=2)
    assert [entry.callback.callback_id for entry in page2] == ["cb-2", "cb-1"]
    assert cursor2 is not None

    page3, cursor3 = await store.read(_OWNER_A, cursor=cursor2, limit=2)
    assert [entry.callback.callback_id for entry in page3] == ["cb-0"]
    assert cursor3 is None


@pytest.mark.asyncio
async def test_store_isolates_owners_and_shares_across_instances(
    tmp_path: Path,
) -> None:
    now = 100_000
    directory = tmp_path / "pending-callbacks"
    writer = SettledCallbacksStore(directory, clock=lambda: now)
    reader = SettledCallbacksStore(directory, clock=lambda: now)

    await writer.record(_OWNER_A, _approval_entry("s-a", "cb-a", closed_at=50_000))
    await writer.record(_OWNER_B, _question_entry("s-b", "cb-b", closed_at=60_000))

    a_entries, _ = await reader.read(_OWNER_A)
    b_entries, _ = await reader.read(_OWNER_B)
    assert [entry.callback.callback_id for entry in a_entries] == ["cb-a"]
    assert [entry.callback.callback_id for entry in b_entries] == ["cb-b"]


@pytest.mark.asyncio
async def test_store_deduplicates_and_keeps_first_answered_closed_at(
    tmp_path: Path,
) -> None:
    now = 100_000
    store = SettledCallbacksStore(tmp_path / "pending-callbacks", clock=lambda: now)

    answered_first = _approval_entry("s-1", "cb-1", closed_at=50_000)
    answered_earlier_ts = _approval_entry("s-1", "cb-1", closed_at=49_500)
    cancelled = _approval_entry(
        "s-1",
        "cb-1",
        closed_at=50_500,
        state=CancelledCallbackState(reason="interrupted"),
    )

    assert await store.record(_OWNER_A, answered_first) is True
    assert await store.record(_OWNER_A, answered_earlier_ts) is False
    assert await store.record(_OWNER_A, cancelled) is False

    entries, _ = await store.read(_OWNER_A)
    assert len(entries) == 1
    assert isinstance(entries[0].callback.state, AnsweredCallbackState)
    assert entries[0].closed_at == 50_000


@pytest.mark.asyncio
async def test_store_prunes_by_age_and_max_entries(tmp_path: Path) -> None:
    now = MAX_SETTLED_AGE_MS + 100_000
    store = SettledCallbacksStore(tmp_path / "pending-callbacks", clock=lambda: now)

    # Expired entry older than 30 days is dropped.
    await store.record(_OWNER_A, _approval_entry("s-old", "cb-old", closed_at=1_000))
    entries, _ = await store.read(_OWNER_A)
    assert entries == []

    for idx in range(MAX_SETTLED_CALLBACKS + 5):
        await store.record(
            _OWNER_A,
            _approval_entry(
                "s-cap",
                f"cb-{idx:03d}",
                opened_at=now - 10_000 + idx,
                closed_at=now - 5_000 + idx,
            ),
        )

    entries, next_cursor = await store.read(_OWNER_A, limit=MAX_SETTLED_CALLBACKS)
    assert len(entries) == MAX_SETTLED_CALLBACKS
    assert next_cursor is None
    assert entries[0].callback.callback_id == f"cb-{MAX_SETTLED_CALLBACKS + 4:03d}"
    assert entries[-1].callback.callback_id == "cb-005"


@pytest.mark.asyncio
async def test_store_rejects_malformed_cursor(tmp_path: Path) -> None:
    store = SettledCallbacksStore(tmp_path / "pending-callbacks", clock=lambda: 100_000)
    bad_cursor = base64.urlsafe_b64encode(b"not-json").decode()

    with pytest.raises(RequestFailure) as exc_info:
        await store.read(_OWNER_A, cursor=bad_cursor)

    assert exc_info.value.code is ProtocolErrorCode.INVALID_PARAMS


@pytest.mark.asyncio
async def test_store_recovers_from_corrupt_file(tmp_path: Path) -> None:
    directory = tmp_path / "pending-callbacks"
    store = SettledCallbacksStore(directory, clock=lambda: 100_000)
    await store.record(_OWNER_A, _approval_entry("s-1", "cb-1", closed_at=50_000))
    for path in directory.glob("*.json"):
        path.write_text("{corrupt", encoding="utf-8")

    entries, cursor = await store.read(_OWNER_A)
    assert entries == []
    assert cursor is None


def test_compact_settled_callback_caps_user_input_and_state_text() -> None:
    huge = "x" * 10_000
    entry = _question_entry("s-1", "cb-q", answer_text=huge)
    detail = entry.callback.detail
    assert isinstance(detail, UserInputCallbackDetail)
    oversized = entry.callback.model_copy(
        update={
            "detail": detail.model_copy(
                update={
                    "request": detail.request.model_copy(
                        update={
                            "footer_note": huge,
                            "questions": [
                                UserQuestion(
                                    question=huge,
                                    context=huge,
                                    options=[
                                        QuestionChoice(label=huge, description=huge),
                                        QuestionChoice(label="B", description="ok"),
                                    ],
                                )
                            ],
                        }
                    )
                }
            )
        }
    )

    compacted = compact_settled_callback(oversized)
    assert isinstance(compacted.detail, UserInputCallbackDetail)
    q = compacted.detail.request.questions[0]
    assert len(q.question) <= 2_000
    assert len(q.context) <= 2_000
    assert len(q.options[0].label) <= 2_000
    assert len(q.options[0].description) <= 2_000
    assert compacted.detail.request.footer_note is not None
    assert len(compacted.detail.request.footer_note) <= 2_000
    assert isinstance(compacted.state, AnsweredCallbackState)
    assert isinstance(compacted.state.output, UserInputCallbackOutput)
    assert len(compacted.state.output.result.answers[0].answer) <= 2_000

    compacted_approval = compact_settled_callback(
        _approval_entry("s-1", "cb-reason", reason=huge).callback
    )
    assert isinstance(compacted_approval.detail, ApprovalCallbackDetail)
    assert compacted_approval.detail.reason is not None
    assert len(compacted_approval.detail.reason) <= 2_000


@pytest.mark.asyncio
async def test_store_uses_stat_cache_for_repeated_reads_and_reloads_on_external_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 100_000
    directory = tmp_path / "pending-callbacks"
    store = SettledCallbacksStore(directory, clock=lambda: now)
    peer = SettledCallbacksStore(directory, clock=lambda: now)

    await store.record(_OWNER_A, _approval_entry("s-1", "cb-1", closed_at=50_000))

    read_calls = 0
    original_read = SettledCallbacksStore._read_file

    def counting_read(path: Path):
        nonlocal read_calls
        read_calls += 1
        return original_read(path)

    monkeypatch.setattr(
        SettledCallbacksStore, "_read_file", staticmethod(counting_read)
    )

    first, _ = await store.read(_OWNER_A)
    second, _ = await store.read(_OWNER_A)
    assert [e.callback.callback_id for e in first] == ["cb-1"]
    assert [e.callback.callback_id for e in second] == ["cb-1"]
    assert read_calls == 0

    await peer.record(_OWNER_A, _approval_entry("s-2", "cb-2", closed_at=60_000))
    after_peer, _ = await store.read(_OWNER_A)
    assert [e.callback.callback_id for e in after_peer] == ["cb-2", "cb-1"]
    assert read_calls >= 1


@pytest.mark.asyncio
async def test_store_coalesces_concurrent_record_burst_and_serves_reads_immediately(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    now = 100_000
    store = SettledCallbacksStore(tmp_path / "pending-callbacks", clock=lambda: now)

    write_calls = 0
    original_replace = SettledCallbacksStore._write_file_sync

    def counting_write(path: Path, payload: str) -> None:
        nonlocal write_calls
        write_calls += 1
        original_replace(path, payload)

    monkeypatch.setattr(
        SettledCallbacksStore, "_write_file_sync", staticmethod(counting_write)
    )

    results = await asyncio.gather(
        *(
            store.record(
                _OWNER_A,
                _approval_entry("s-burst", f"cb-{idx:03d}", closed_at=50_000 + idx),
            )
            for idx in range(40)
        )
    )
    assert all(results)
    assert write_calls < 10

    entries, _ = await store.read(_OWNER_A, limit=50)
    assert len(entries) == 40
    assert entries[0].callback.callback_id == "cb-039"


@pytest.mark.asyncio
async def test_cancelled_read_does_not_cancel_shared_metadata_persistence(
    tmp_path: Path,
) -> None:
    import asyncio

    now = 100_000
    store = SettledCallbacksStore(tmp_path / "pending-callbacks", clock=lambda: now)
    gate = asyncio.Event()

    async def slow_metadata() -> None:
        await gate.wait()
        store.enqueue(_OWNER_A, _approval_entry("s-1", "cb-slow", closed_at=50_000))

    store.track(slow_metadata(), owners={_OWNER_A})
    read_task = asyncio.create_task(store.read(_OWNER_A))
    await asyncio.sleep(0)
    read_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await read_task

    gate.set()
    await store.close()

    fresh = SettledCallbacksStore(tmp_path / "pending-callbacks", clock=lambda: now)
    entries, _ = await fresh.read(_OWNER_A)
    assert [e.callback.callback_id for e in entries] == ["cb-slow"]


@pytest.mark.asyncio
async def test_concurrent_duplicate_record_waits_for_in_flight_durability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import threading

    now = 100_000
    directory = tmp_path / "pending-callbacks"
    store = SettledCallbacksStore(directory, clock=lambda: now)
    entered = threading.Event()
    release = threading.Event()
    original_commit = SettledCallbacksStore._commit_batch_sync

    def blocking_commit(cls, path, batch, forgotten, ts, cached):
        _ = cls
        entered.set()
        release.wait(timeout=5.0)
        return original_commit(path, batch, forgotten, ts, cached)

    monkeypatch.setattr(
        SettledCallbacksStore, "_commit_batch_sync", classmethod(blocking_commit)
    )

    entry = _approval_entry("s-1", "cb-dup", closed_at=50_000)
    first = asyncio.create_task(store.record(_OWNER_A, entry))
    await asyncio.to_thread(entered.wait, 5.0)
    second = asyncio.create_task(store.record(_OWNER_A, entry))
    await asyncio.sleep(0.02)
    assert not second.done()

    release.set()
    assert await first is True
    assert await second is False
    peer = SettledCallbacksStore(directory, clock=lambda: now)
    entries, _ = await peer.read(_OWNER_A)
    assert [e.callback.callback_id for e in entries] == ["cb-dup"]


def _flaky_commit(
    monkeypatch: pytest.MonkeyPatch,
    *,
    failing_calls: int = 0,
    failing_callbacks: frozenset[str] = frozenset(),
    error: type[Exception] = OSError,
) -> tuple[list[list[str]], threading.Event, threading.Event]:
    from vibe.app_server import _settled_callbacks as settled_callbacks

    original_commit = SettledCallbacksStore._commit_batch_sync
    calls: list[list[str]] = []
    entered = threading.Event()
    release = threading.Event()

    def flaky_commit(cls, path, batch, forgotten, ts, cached):
        ids = [entry.callback.callback_id for entry in batch]
        calls.append(ids)
        if len(calls) == 1:
            entered.set()
            release.wait(timeout=5.0)
        if len(calls) <= failing_calls or failing_callbacks & set(ids):
            raise error("store unavailable")
        return original_commit(path, batch, forgotten, ts, cached)

    monkeypatch.setattr(
        SettledCallbacksStore, "_commit_batch_sync", classmethod(flaky_commit)
    )
    monkeypatch.setattr(settled_callbacks, "_WRITE_RETRY_BACKOFF_SECONDS", 0)
    return calls, entered, release


@pytest.mark.asyncio
async def test_store_retries_a_failed_write_and_keeps_its_in_flight_duplicate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vibe.app_server import _settled_callbacks as settled_callbacks

    now = 100_000
    directory = tmp_path / "pending-callbacks"
    store = SettledCallbacksStore(directory, clock=lambda: now)
    attempts = settled_callbacks._WRITE_ATTEMPTS
    calls, entered, release = _flaky_commit(
        monkeypatch, failing_calls=attempts - 1, error=TimeoutError
    )
    persisted: list[str] = []

    entry = _approval_entry("s-1", "cb-retry", closed_at=50_000)
    store.enqueue(_OWNER_A, entry, on_persisted=lambda: persisted.append("enqueued"))
    await asyncio.sleep(0.02)
    assert not persisted
    duplicate = asyncio.create_task(store.record(_OWNER_A, entry))
    await asyncio.sleep(0.02)
    assert not duplicate.done()

    await asyncio.to_thread(entered.wait, 5.0)
    release.set()
    await store.flush()
    assert await duplicate is False
    assert calls == [["cb-retry"]] * attempts
    assert persisted == ["enqueued"]
    peer = SettledCallbacksStore(directory, clock=lambda: now)
    entries, _ = await peer.read(_OWNER_A)
    assert [e.callback.callback_id for e in entries] == ["cb-retry"]


@pytest.mark.asyncio
async def test_store_drops_a_write_that_fails_every_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vibe.app_server import _settled_callbacks as settled_callbacks

    now = 100_000
    directory = tmp_path / "pending-callbacks"
    store = SettledCallbacksStore(directory, clock=lambda: now)
    attempts = settled_callbacks._WRITE_ATTEMPTS
    calls, entered, release = _flaky_commit(
        monkeypatch, failing_callbacks=frozenset({"cb-lost"})
    )
    persisted: list[str] = []

    entry = _approval_entry("s-1", "cb-lost", closed_at=50_000)
    first = asyncio.create_task(store.record(_OWNER_A, entry))
    await asyncio.sleep(0.02)
    duplicate = asyncio.create_task(store.record(_OWNER_A, entry))
    store.enqueue(_OWNER_A, entry, on_persisted=lambda: persisted.append("lost"))
    behind = asyncio.create_task(
        store.record(_OWNER_A, _approval_entry("s-2", "cb-behind", closed_at=51_000))
    )
    await asyncio.sleep(0.02)
    assert not behind.done()

    await asyncio.to_thread(entered.wait, 5.0)
    release.set()
    with pytest.raises(OSError, match="store unavailable"):
        await first
    with pytest.raises(OSError, match="store unavailable"):
        await duplicate
    assert await behind is True
    assert calls == [["cb-lost"]] * attempts + [["cb-behind"]]
    assert persisted == []

    entries, _ = await store.read(_OWNER_A)
    assert [e.callback.callback_id for e in entries] == ["cb-behind"]
    await store.close()


@pytest.mark.asyncio
async def test_store_skips_unparseable_entries_and_preserves_future_rows_across_writes(
    tmp_path: Path,
) -> None:
    import json

    now = 100_000
    directory = tmp_path / "pending-callbacks"
    store = SettledCallbacksStore(directory, clock=lambda: now)
    await store.record(_OWNER_A, _approval_entry("s-1", "cb-valid", closed_at=50_000))

    store_file = next(directory.glob("*.json"))
    raw = json.loads(store_file.read_text(encoding="utf-8"))
    future_row = {
        "sessionId": "s-future",
        "title": "Future build",
        "cwd": "/tmp",
        "openedAt": 40_000,
        "closedAt": 45_000,
        "unknownFutureField": "keep-me",
        "callback": {"id": "cb-future", "callbackId": "cb-future"},
    }
    raw["entries"].append(future_row)
    store_file.write_text(json.dumps(raw), encoding="utf-8")

    entries, _ = await store.read(_OWNER_A)
    assert [e.callback.callback_id for e in entries] == ["cb-valid"]

    assert (
        await store.record(_OWNER_A, _approval_entry("s-2", "cb-new", closed_at=60_000))
        is True
    )
    persisted = json.loads(store_file.read_text(encoding="utf-8"))
    assert any(
        item.get("unknownFutureField") == "keep-me" for item in persisted["entries"]
    )
    after, _ = await store.read(_OWNER_A)
    assert [e.callback.callback_id for e in after] == ["cb-new", "cb-valid"]


@pytest.mark.asyncio
async def test_store_does_not_overwrite_unknown_future_envelope(tmp_path: Path) -> None:
    import json

    now = 100_000
    directory = tmp_path / "pending-callbacks"
    seed = SettledCallbacksStore(directory, clock=lambda: now)
    await seed.record(_OWNER_A, _approval_entry("s-1", "cb-1", closed_at=50_000))
    await seed.close()

    store_file = next(directory.glob("*.json"))
    future_doc = {"format": "vibe.settled-callbacks/v2", "entries": [{"future": True}]}
    store_file.write_text(json.dumps(future_doc), encoding="utf-8")

    # Record from a fresh store without a prior read() so the locked write guard runs.
    fresh = SettledCallbacksStore(directory, clock=lambda: now)
    assert (
        await fresh.record(_OWNER_A, _approval_entry("s-2", "cb-2", closed_at=60_000))
        is False
    )
    assert json.loads(store_file.read_text(encoding="utf-8")) == future_doc
    entries, _ = await fresh.read(_OWNER_A)
    assert entries == []
    await fresh.close()


@pytest.mark.asyncio
async def test_store_forget_scrubs_deleted_session_and_filters_hydrated_sessions(
    tmp_path: Path,
) -> None:
    from vibe.app_server.models import IdleSessionStatus, PublicSession

    now = 100_000
    directory = tmp_path / "pending-callbacks"
    store = SettledCallbacksStore(directory, clock=lambda: now)
    await store.record(_OWNER_A, _approval_entry("s-1", "cb-1", closed_at=50_000))
    await store.record(_OWNER_A, _approval_entry("s-2", "cb-2", closed_at=60_000))
    await store.record(_OWNER_A, _approval_entry("s-3", "cb-3", closed_at=70_000))

    async def _visible(session_ids: set[str]) -> dict[str, PublicSession]:
        return {
            sid: PublicSession(
                id=sid,
                status=IdleSessionStatus(),
                created_at=1_000,
                updated_at=2_000,
                cwd="/tmp/repo",
                title=f"Session {sid}",
            )
            for sid in session_ids
            if sid in {"s-1", "s-3"}
        }

    page, cursor = await store.read(_OWNER_A, limit=1, hydrate_sessions=_visible)
    assert [e.callback.callback_id for e in page] == ["cb-3"]
    assert cursor is not None
    page2, cursor2 = await store.read(
        _OWNER_A, cursor=cursor, limit=1, hydrate_sessions=_visible
    )
    assert [e.callback.callback_id for e in page2] == ["cb-1"]
    assert cursor2 is None

    assert await store.forget(_OWNER_A, ["s-2"]) is True
    assert await store.forget(_OWNER_A, ["s-2"]) is False
    peer = SettledCallbacksStore(directory, clock=lambda: now)
    remaining, _ = await peer.read(_OWNER_A)
    assert [e.callback.callback_id for e in remaining] == ["cb-3", "cb-1"]


@pytest.mark.parametrize("everywhere", [False, True])
@pytest.mark.asyncio
async def test_store_forget_scrubs_a_session_left_on_disk_only_as_expired_rows(
    tmp_path: Path, everywhere: bool
) -> None:
    import json

    now = [100_000]
    directory = tmp_path / "pending-callbacks"
    writer = SettledCallbacksStore(directory, clock=lambda: now[0])
    await writer.record(_OWNER_A, _approval_entry("s-old", "cb-old", closed_at=50_000))
    await writer.record(_OWNER_A, _approval_entry("s-new", "cb-new", closed_at=60_000))
    await writer.close()
    now[0] = 55_000 + MAX_SETTLED_AGE_MS
    store = SettledCallbacksStore(directory, clock=lambda: now[0])
    entries, _ = await store.read(_OWNER_A)
    assert [e.callback.callback_id for e in entries] == ["cb-new"]

    if everywhere:
        assert await store.forget_everywhere(["s-old"]) is True
    else:
        assert await store.forget(_OWNER_A, ["s-old"]) is True

    store_file = next(directory.glob("*.json"))
    doc = json.loads(store_file.read_text(encoding="utf-8"))
    assert [item["sessionId"] for item in doc["entries"]] == ["s-new"]
    if not everywhere:
        assert await store.forget(_OWNER_A, ["s-old"]) is False
    await store.close()


@pytest.mark.asyncio
async def test_store_forget_scrubs_a_session_cut_from_the_cached_view_by_the_cap(
    tmp_path: Path,
) -> None:
    import json

    now = 100_000_000
    directory = tmp_path / "pending-callbacks"
    writer = SettledCallbacksStore(directory, clock=lambda: now)
    for index in range(MAX_SETTLED_CALLBACKS):
        writer.enqueue(
            _OWNER_A,
            _approval_entry("s-keep", f"cb-{index}", closed_at=now - 1_000 - index),
        )
    await writer.flush()
    await writer.close()
    store_file = next(directory.glob("*.json"))
    doc = json.loads(store_file.read_text(encoding="utf-8"))
    doc["entries"].append(
        _approval_entry("s-old", "cb-old", closed_at=now - 10_000).model_dump(
            mode="json", by_alias=True
        )
    )
    assert len(doc["entries"]) == MAX_SETTLED_CALLBACKS + 1
    store_file.write_text(json.dumps(doc), encoding="utf-8")

    store = SettledCallbacksStore(directory, clock=lambda: now)
    entries, _ = await store.read(_OWNER_A)
    assert {e.session_id for e in entries} == {"s-keep"}
    assert await store.forget(_OWNER_A, ["s-old"]) is True
    doc = json.loads(store_file.read_text(encoding="utf-8"))
    assert {item["sessionId"] for item in doc["entries"]} == {"s-keep"}
    assert len(doc["entries"]) == MAX_SETTLED_CALLBACKS
    await store.close()


@pytest.mark.asyncio
async def test_store_tolerates_additive_future_fields_and_caps_and_scrubs_preserved_raw(
    tmp_path: Path,
) -> None:
    import json

    now = 100_000_000_000
    directory = tmp_path / "pending-callbacks"
    store = SettledCallbacksStore(directory, clock=lambda: now)
    await store.record(_OWNER_A, _approval_entry("s-1", "cb-1", closed_at=now - 1_000))

    store_file = next(directory.glob("*.json"))
    raw = json.loads(store_file.read_text(encoding="utf-8"))
    additive_row = _approval_entry(
        "s-newer", "cb-newer", closed_at=now - 500
    ).model_dump(mode="json", by_alias=True)
    additive_row["hostKind"] = "local"
    additive_row["callback"]["futureField"] = {"nested": True}
    additive_row["callback"]["detail"]["futureDetailField"] = "v2"
    additive_row["callback"]["detail"]["effect"]["futureEffectField"] = 42
    additive_row["callback"]["state"]["futureStateField"] = True
    raw["entries"].append(additive_row)

    # Expired preserved row, deletable preserved row, and > MAX_SETTLED_CALLBACKS preserved rows.
    raw["entries"].append({
        "sessionId": "s-expired-future",
        "closedAt": now - MAX_SETTLED_AGE_MS - 1,
        "callback": {"id": "cb-old-future"},
    })
    raw["entries"].append({
        "sessionId": "s-del-future",
        "closedAt": now - 2_000,
        "callback": {"id": "cb-del-future"},
    })
    for idx in range(MAX_SETTLED_CALLBACKS + 15):
        raw["entries"].append({
            "sessionId": f"s-cap-{idx}",
            "closedAt": now - 10_000 + idx,
            "callback": {"id": f"cb-cap-{idx}"},
        })
    store_file.write_text(json.dumps(raw), encoding="utf-8")

    # Additive future fields still validate cleanly so newer-build entries stay visible.
    entries, _ = await store.read(_OWNER_A)
    assert [e.callback.callback_id for e in entries] == ["cb-newer", "cb-1"]

    # forget() scrubs matching preserved_raw rows AND caps preserved_raw on write.
    assert await store.forget(_OWNER_A, ["s-del-future"]) is True
    persisted = json.loads(store_file.read_text(encoding="utf-8"))
    persisted_sids = [item.get("sessionId") for item in persisted["entries"]]
    assert "s-del-future" not in persisted_sids
    assert "s-expired-future" not in persisted_sids
    unknown_rows = [
        item
        for item in persisted["entries"]
        if item.get("sessionId", "").startswith("s-cap-")
    ]
    assert len(unknown_rows) == MAX_SETTLED_CALLBACKS


@pytest.mark.asyncio
async def test_store_forget_races_queued_record_and_enqueue_fires_on_persisted_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 100_000
    directory = tmp_path / "pending-callbacks"
    store = SettledCallbacksStore(directory, clock=lambda: now)

    gate_entered = asyncio.Event()
    release_gate = asyncio.Event()
    loop = asyncio.get_running_loop()
    real_commit = SettledCallbacksStore._commit_batch_sync

    def blocking_commit(
        path: Path,
        batch: list[PendingCallbackEntry],
        forgotten: frozenset[str],
        ts: int,
        cached: Any,
    ) -> Any:
        if any(entry.session_id == "s-gate" for entry in batch):
            loop.call_soon_threadsafe(gate_entered.set)
            while not release_gate.is_set():
                time.sleep(0.005)
        return real_commit(path, batch, forgotten, ts, cached)

    monkeypatch.setattr(
        SettledCallbacksStore, "_commit_batch_sync", staticmethod(blocking_commit)
    )

    gate_task = asyncio.create_task(
        store.record(_OWNER_A, _approval_entry("s-gate", "cb-gate", closed_at=50_000))
    )
    await asyncio.wait_for(gate_entered.wait(), timeout=2.0)

    # Queue a write for s-race while s-gate is in-flight, then immediately forget s-race.
    race_task = asyncio.create_task(
        store.record(_OWNER_A, _approval_entry("s-race", "cb-race", closed_at=55_000))
    )
    await asyncio.sleep(0)
    forget_task = asyncio.create_task(store.forget(_OWNER_A, ["s-race"]))
    await asyncio.sleep(0)

    release_gate.set()
    assert await gate_task is True
    assert await race_task is False
    assert await forget_task is True

    entries, _ = await store.read(_OWNER_A)
    assert [e.session_id for e in entries] == ["s-gate"]

    # enqueue() calls on_persisted when newly written, and skips it on duplicate.
    persisted_calls = 0

    def _on_persisted() -> None:
        nonlocal persisted_calls
        persisted_calls += 1

    store.enqueue(
        _OWNER_A,
        _approval_entry("s-enq", "cb-enq", closed_at=60_000),
        on_persisted=_on_persisted,
    )
    await store.flush()
    assert persisted_calls == 1

    store.enqueue(
        _OWNER_A,
        _approval_entry("s-enq", "cb-enq", closed_at=60_000),
        on_persisted=_on_persisted,
    )
    await store.flush()
    assert persisted_calls == 1
    await store.close()


def test_compact_settled_callback_handles_all_effect_variants() -> None:
    from vibe.app_server._effect_models import (
        GenericEffectDetail,
        ProcessEffectDetail,
        ScratchpadEffectDetail,
        ScratchpadWriteInput,
        SubagentEffectDetail,
        SubagentEffectInput,
        TodoEffectDetail,
        TodoEffectInput,
    )

    long_task = "t" * 5_000
    variants = [
        SubagentEffectDetail(
            tool_name="agents",
            input=SubagentEffectInput(agent="reviewer", task=long_task),
            display=EffectCallDisplay(summary="Spawn", status_text="Spawning"),
        ),
        ScratchpadEffectDetail(
            tool_name="scratchpad",
            input=ScratchpadWriteInput(path="notes.md", content="secret" * 500),
            display=EffectCallDisplay(summary="Write", status_text="Writing"),
        ),
        GenericEffectDetail(
            tool_name="custom",
            input={"big": "x" * 5_000},
            display=EffectCallDisplay(summary="Run custom", status_text="Running"),
        ),
        ProcessEffectDetail(
            tool_name="process",
            input={"command": "tail -f"},
            display=EffectCallDisplay(summary="Start proc", status_text="Starting"),
        ),
        TodoEffectDetail(
            tool_name="todo",
            input=TodoEffectInput(action="write", todos=[]),
            display=EffectCallDisplay(summary="Write todos", status_text="Writing"),
        ),
    ]
    for idx, effect in enumerate(variants):
        callback = PublicCallbackEntry(
            id=f"cb-{idx}",
            session_id="s-1",
            created_at=1_000,
            updated_at=2_000,
            generation_status=PublicEntryGenerationStatus.COMPLETED,
            callback_id=f"cb-{idx}",
            title="Approve",
            detail=ApprovalCallbackDetail(
                effect=effect,
                required_permissions=[],
                choices=[ApprovalDecisionType.APPROVE, ApprovalDecisionType.DENY],
            ),
            state=AnsweredCallbackState(
                output=ApprovalCallbackOutput(
                    decision=ApprovalDecision(type=ApprovalDecisionType.APPROVE)
                )
            ),
        )
        compacted = compact_settled_callback(callback)
        assert isinstance(compacted.detail, ApprovalCallbackDetail)
        compacted_effect = compacted.detail.effect
        if isinstance(compacted_effect, SubagentEffectDetail):
            assert compacted_effect.input is not None
            assert len(compacted_effect.input.task) == 2_000
            assert compacted_effect.input.task.endswith("…")
        elif isinstance(compacted_effect, ScratchpadEffectDetail):
            assert isinstance(compacted_effect.input, ScratchpadWriteInput)
            assert compacted_effect.input.content == ""
        else:
            assert compacted_effect.input is None


@pytest.mark.asyncio
async def test_store_preserves_unknown_extra_fields_when_rewriting(
    tmp_path: Path,
) -> None:
    import json

    now = 100_000
    directory = tmp_path / "pending-callbacks"
    store = SettledCallbacksStore(directory, clock=lambda: now)
    await store.record(_OWNER_A, _approval_entry("s-1", "cb-1", closed_at=50_000))
    await store.close()

    store_file = next(directory.glob("*.json"))
    doc = json.loads(store_file.read_text(encoding="utf-8"))
    doc["entries"][0]["futureTopLevel"] = "keep-me"
    doc["entries"][0]["callback"]["futureCallbackField"] = {"nested": 42}
    store_file.write_text(json.dumps(doc), encoding="utf-8")

    older = SettledCallbacksStore(directory, clock=lambda: now)
    assert (
        await older.record(_OWNER_A, _approval_entry("s-2", "cb-2", closed_at=60_000))
        is True
    )
    await older.close()

    after = json.loads(store_file.read_text(encoding="utf-8"))
    by_sid = {entry["sessionId"]: entry for entry in after["entries"]}
    assert by_sid["s-1"]["futureTopLevel"] == "keep-me"
    assert by_sid["s-1"]["callback"]["futureCallbackField"] == {"nested": 42}
    assert "s-2" in by_sid


@pytest.mark.asyncio
async def test_store_preserves_ignored_future_fields_nested_in_questions_when_rewriting(
    tmp_path: Path,
) -> None:
    import json

    now = 100_000
    directory = tmp_path / "pending-callbacks"
    store = SettledCallbacksStore(directory, clock=lambda: now)
    await store.record(_OWNER_A, _question_entry("s-1", "cb-1", closed_at=50_000))
    await store.close()

    store_file = next(directory.glob("*.json"))
    doc = json.loads(store_file.read_text(encoding="utf-8"))
    question = doc["entries"][0]["callback"]["detail"]["request"]
    question["futureRequestField"] = "keep-me"
    question["questions"][0]["futureQuestionField"] = {"nested": 42}
    question["questions"][0]["options"][0]["futureChoiceField"] = True
    store_file.write_text(json.dumps(doc), encoding="utf-8")

    older = SettledCallbacksStore(directory, clock=lambda: now)
    assert (
        await older.record(_OWNER_A, _approval_entry("s-2", "cb-2", closed_at=60_000))
        is True
    )
    await older.close()

    after = json.loads(store_file.read_text(encoding="utf-8"))
    request = {entry["sessionId"]: entry for entry in after["entries"]}["s-1"][
        "callback"
    ]["detail"]["request"]
    assert request["futureRequestField"] == "keep-me"
    assert request["questions"][0]["futureQuestionField"] == {"nested": 42}
    assert request["questions"][0]["options"][0]["futureChoiceField"] is True


@pytest.mark.asyncio
async def test_store_drops_a_settle_queued_while_its_session_is_being_forgotten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 100_000
    directory = tmp_path / "pending-callbacks"
    store = SettledCallbacksStore(directory, clock=lambda: now)
    await store.record(_OWNER_A, _approval_entry("s-del", "cb-1", closed_at=50_000))

    gate_entered = asyncio.Event()
    release_gate = asyncio.Event()
    loop = asyncio.get_running_loop()
    real_commit = SettledCallbacksStore._commit_batch_sync

    def blocking_commit(
        path: Any, batch: Any, forgotten: Any, ts: int, cached: Any
    ) -> Any:
        if "s-del" in forgotten:
            loop.call_soon_threadsafe(gate_entered.set)
            while not release_gate.is_set():
                time.sleep(0.005)
        return real_commit(path, batch, forgotten, ts, cached)

    monkeypatch.setattr(
        SettledCallbacksStore, "_commit_batch_sync", staticmethod(blocking_commit)
    )

    forget_task = asyncio.create_task(store.forget(_OWNER_A, ["s-del"]))
    late_task = asyncio.create_task(
        store.record(_OWNER_A, _approval_entry("s-del", "cb-late", closed_at=70_000))
    )
    try:
        assert await asyncio.wait_for(late_task, timeout=2.0) is False
        await asyncio.wait_for(gate_entered.wait(), timeout=2.0)
        during_forget = await store.read(_OWNER_A)
    finally:
        release_gate.set()

    assert during_forget == ([], None)
    assert await late_task is False
    assert await forget_task is True
    assert await store.read(_OWNER_A) == ([], None)
    await store.close()
    assert '"s-del"' not in next(directory.glob("*.json")).read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_store_drops_a_settle_queued_while_a_forget_is_in_flight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 100_000
    directory = tmp_path / "pending-callbacks"
    store = SettledCallbacksStore(directory, clock=lambda: now)
    await store.record(_OWNER_A, _approval_entry("s-del", "cb-1", closed_at=50_000))

    gate_entered = asyncio.Event()
    release_gate = asyncio.Event()
    loop = asyncio.get_running_loop()
    real_commit = SettledCallbacksStore._commit_batch_sync

    def blocking_commit(
        path: Any, batch: Any, forgotten: Any, ts: int, cached: Any
    ) -> Any:
        if "s-del" in forgotten:
            loop.call_soon_threadsafe(gate_entered.set)
            while not release_gate.is_set():
                time.sleep(0.005)
        return real_commit(path, batch, forgotten, ts, cached)

    monkeypatch.setattr(
        SettledCallbacksStore, "_commit_batch_sync", staticmethod(blocking_commit)
    )

    forget_task = asyncio.create_task(store.forget(_OWNER_A, ["s-del"]))
    await asyncio.wait_for(gate_entered.wait(), timeout=2.0)
    late_task = asyncio.create_task(
        store.record(_OWNER_A, _approval_entry("s-del", "cb-late", closed_at=70_000))
    )
    await asyncio.sleep(0)
    release_gate.set()

    assert await late_task is False
    assert await forget_task is True
    assert await store.read(_OWNER_A) == ([], None)
    await store.close()
    assert '"s-del"' not in next(directory.glob("*.json")).read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_store_paginates_five_rows_at_identical_closed_at_without_drops(
    tmp_path: Path,
) -> None:
    now = 100_000
    store = SettledCallbacksStore(tmp_path / "pending-callbacks", clock=lambda: now)
    same_ts = 50_000
    expected_order = [
        ("s-1", "cb-a"),
        ("s-1", "cb-b"),
        ("s-2", "cb-a"),
        ("s-2", "cb-b"),
        ("s-3", "cb-a"),
    ]
    for sid, cb_id in reversed(expected_order):
        await store.record(_OWNER_A, _approval_entry(sid, cb_id, closed_at=same_ts))

    p1, c1 = await store.read(_OWNER_A, limit=2)
    assert c1 is not None
    p2, c2 = await store.read(_OWNER_A, cursor=c1, limit=2)
    assert c2 is not None
    p3, c3 = await store.read(_OWNER_A, cursor=c2, limit=2)
    assert c3 is None

    assert [(e.session_id, e.callback.callback_id) for e in p1] == expected_order[:2]
    assert [(e.session_id, e.callback.callback_id) for e in p2] == expected_order[2:4]
    assert [(e.session_id, e.callback.callback_id) for e in p3] == expected_order[4:]
    await store.close()


@pytest.mark.asyncio
async def test_store_forget_everywhere_scrubs_all_owner_files_on_disk(
    tmp_path: Path,
) -> None:
    import json

    now = 100_000
    directory = tmp_path / "pending-callbacks"
    desktop_owner = ("desktop", "https://api.example", "u-1", "org-1")
    cli_owner = ("cli", "https://api.example", "u-1", "org-1")
    store = SettledCallbacksStore(directory, clock=lambda: now)
    await store.record(
        desktop_owner, _approval_entry("s-shared", "cb-d", closed_at=50_000)
    )
    await store.record(
        desktop_owner, _approval_entry("s-keep", "cb-k", closed_at=51_000)
    )
    await store.record(cli_owner, _approval_entry("s-shared", "cb-c", closed_at=52_000))

    assert await store.forget_everywhere(("s-shared",)) is True

    desktop_entries, _ = await store.read(desktop_owner)
    cli_entries, _ = await store.read(cli_owner)
    assert [e.session_id for e in desktop_entries] == ["s-keep"]
    assert cli_entries == []
    for file_path in directory.glob("*.json"):
        doc = json.loads(file_path.read_text(encoding="utf-8"))
        assert all(item.get("sessionId") != "s-shared" for item in doc["entries"])
    await store.close()


@pytest.mark.asyncio
async def test_store_forget_everywhere_drains_owner_that_becomes_active_mid_scrub(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import threading

    now = 100_000
    directory = tmp_path / "pending-callbacks"
    writer_a = SettledCallbacksStore(directory, clock=lambda: now)
    await writer_a.record(_OWNER_A, _approval_entry("s-del", "cb-a", closed_at=50_000))
    await writer_a.close()

    store = SettledCallbacksStore(directory, clock=lambda: now)
    entered_scrub = threading.Event()
    release_scrub = threading.Event()
    orig_scrub = SettledCallbacksStore._scrub_paths_sync

    def _blocked_scrub(
        cls: type[SettledCallbacksStore], *args: Any, **kwargs: Any
    ) -> Any:
        entered_scrub.set()
        release_scrub.wait(timeout=5)
        return orig_scrub(*args, **kwargs)

    monkeypatch.setattr(
        SettledCallbacksStore, "_scrub_paths_sync", classmethod(_blocked_scrub)
    )

    forget_task = asyncio.create_task(store.forget_everywhere(("s-del",)))
    await asyncio.to_thread(entered_scrub.wait, 5)

    # An idle owner starts a late metadata task + enqueue and finishes writing to disk
    # while disk scrub is still blocked on the original file list.
    late_persisted = asyncio.Event()

    async def _late_persist() -> None:
        await asyncio.sleep(0)
        store.enqueue(
            _OWNER_B,
            _approval_entry("s-del", "cb-b", closed_at=51_000),
            on_persisted=late_persisted.set,
        )

    store.track(_late_persist(), owners={_OWNER_B})
    await asyncio.wait_for(late_persisted.wait(), timeout=5)
    release_scrub.set()

    assert await forget_task is True
    entries_a, _ = await store.read(_OWNER_A)
    entries_b, _ = await store.read(_OWNER_B)
    assert entries_a == []
    assert entries_b == []
    await store.close()


@pytest.mark.asyncio
async def test_store_concurrent_forget_everywhere_same_session_uses_identity_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import threading

    now = 100_000
    directory = tmp_path / "pending-callbacks"
    writer_a = SettledCallbacksStore(directory, clock=lambda: now)
    await writer_a.record(_OWNER_A, _approval_entry("s-del", "cb-a", closed_at=50_000))
    await writer_a.close()

    store = SettledCallbacksStore(directory, clock=lambda: now)
    entered_first = threading.Event()
    release_first = threading.Event()
    orig_scrub = SettledCallbacksStore._scrub_paths_sync
    call_count = 0

    def _scrub_first_blocked(
        cls: type[SettledCallbacksStore], *args: Any, **kwargs: Any
    ) -> Any:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            entered_first.set()
            release_first.wait(timeout=5)
        return orig_scrub(*args, **kwargs)

    monkeypatch.setattr(
        SettledCallbacksStore, "_scrub_paths_sync", classmethod(_scrub_first_blocked)
    )

    first = asyncio.create_task(store.forget_everywhere(("s-del",)))
    await asyncio.to_thread(entered_first.wait, 5)

    # A second concurrent forget_everywhere for the same session finishes while the
    # first is still blocked; it must not unregister the first call's watcher.
    await store.forget_everywhere(("s-del",))

    late_persisted = asyncio.Event()
    store.enqueue(
        _OWNER_B,
        _approval_entry("s-del", "cb-b", closed_at=51_000),
        on_persisted=late_persisted.set,
    )
    await asyncio.wait_for(late_persisted.wait(), timeout=5)
    release_first.set()

    await first
    assert not store._forget_watchers
    entries_b, _ = await store.read(_OWNER_B)
    assert entries_b == []
    await store.close()


@pytest.mark.asyncio
async def test_store_read_hydrates_live_session_metadata(tmp_path: Path) -> None:
    from vibe.app_server.models import (
        IdleSessionStatus,
        PublicSession,
        PublicSessionProject,
    )

    now = 100_000
    store = SettledCallbacksStore(tmp_path / "pending-callbacks", clock=lambda: now)
    await store.record(_OWNER_A, _approval_entry("s-1", "cb-1", closed_at=50_000))

    async def _hydrate(session_ids: set[str]) -> dict[str, PublicSession]:
        assert session_ids == {"s-1"}
        return {
            "s-1": PublicSession(
                id="s-1",
                status=IdleSessionStatus(),
                created_at=1_000,
                updated_at=2_000,
                title="Renamed live title",
                cwd="/moved/repo",
                project=PublicSessionProject(kind="local", id="proj-new"),
            )
        }

    entries, _ = await store.read(_OWNER_A, hydrate_sessions=_hydrate)
    assert len(entries) == 1
    assert entries[0].title == "Renamed live title"
    assert entries[0].cwd == "/moved/repo"
    assert entries[0].project == PublicSessionProject(kind="local", id="proj-new")
    await store.close()


def _shared_stores(
    directory: Path,
) -> tuple[SettledCallbacksStore, SettledCallbacksStore]:
    now = 100_000
    return (
        SettledCallbacksStore(directory, clock=lambda: now),
        SettledCallbacksStore(directory, clock=lambda: now),
    )


async def _read_while_disk_load_is_blocked(
    store: SettledCallbacksStore, monkeypatch: pytest.MonkeyPatch
) -> tuple[asyncio.Task[Any], threading.Event]:
    entered = threading.Event()
    release = threading.Event()
    original_read = SettledCallbacksStore._read_file_with_sig

    def blocked_read(cls: type[SettledCallbacksStore], path: Path) -> Any:
        loaded = original_read(path)
        entered.set()
        release.wait()
        return loaded

    monkeypatch.setattr(
        SettledCallbacksStore, "_read_file_with_sig", classmethod(blocked_read)
    )
    reading = asyncio.create_task(store.read(_OWNER_A))
    deadline = time.monotonic() + 5
    while not entered.is_set() and time.monotonic() < deadline:
        if reading.done():
            reading.result()
            raise AssertionError("the read finished without loading the file")
        await asyncio.sleep(0.01)
    assert entered.is_set()
    return reading, release


@pytest.mark.asyncio
async def test_store_read_sees_a_record_committed_during_its_disk_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, peer = _shared_stores(tmp_path / "pending-callbacks")
    await peer.record(_OWNER_A, _approval_entry("s-1", "cb-1", closed_at=50_000))

    reading, release = await _read_while_disk_load_is_blocked(store, monkeypatch)
    assert await store.record(
        _OWNER_A, _approval_entry("s-2", "cb-2", closed_at=60_000)
    )
    release.set()

    entries, _ = await reading
    assert [e.callback.callback_id for e in entries] == ["cb-2", "cb-1"]
    again, _ = await store.read(_OWNER_A)
    assert [e.callback.callback_id for e in again] == ["cb-2", "cb-1"]


@pytest.mark.asyncio
async def test_store_read_drops_a_session_forgotten_during_its_disk_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, peer = _shared_stores(tmp_path / "pending-callbacks")
    await peer.record(_OWNER_A, _approval_entry("s-1", "cb-1", closed_at=50_000))
    await peer.record(_OWNER_A, _approval_entry("s-2", "cb-2", closed_at=60_000))

    reading, release = await _read_while_disk_load_is_blocked(store, monkeypatch)
    assert await peer.forget(_OWNER_A, ["s-2"])
    release.set()

    entries, _ = await reading
    assert [e.callback.callback_id for e in entries] == ["cb-1"]


def _stat_failing_once(monkeypatch: pytest.MonkeyPatch, store_file: Path) -> None:
    import pathlib

    original_stat = pathlib.Path.stat
    failed = []

    def flaky_stat(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self == store_file and not failed:
            failed.append(True)
            raise PermissionError("sharing violation")
        return original_stat(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "stat", flaky_stat)


@pytest.mark.parametrize("failing_part", ["stat", "read"])
@pytest.mark.asyncio
async def test_store_read_survives_a_transient_disk_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing_part: str
) -> None:
    from vibe.app_server import _settled_callbacks as settled_callbacks

    now = 100_000
    directory = tmp_path / "pending-callbacks"
    writer = SettledCallbacksStore(directory, clock=lambda: now)
    await writer.record(_OWNER_A, _approval_entry("s-1", "cb-1", closed_at=50_000))
    await writer.close()
    monkeypatch.setattr(settled_callbacks, "_DISK_RETRY_BACKOFF_SECONDS", 0)
    store_file = next(directory.glob("*.json"))

    if failing_part == "stat":
        _stat_failing_once(monkeypatch, store_file)
    else:
        original_read = SettledCallbacksStore._read_file_with_sig
        unreadable = _ParsedStore(entries=[], preserved_raw=[], overwrite_safe=False)
        calls = []

        def failing_read(cls: type[SettledCallbacksStore], path: Path) -> Any:
            calls.append(path)
            if len(calls) == 1:
                return None, unreadable
            return original_read(path)

        monkeypatch.setattr(
            SettledCallbacksStore, "_read_file_with_sig", classmethod(failing_read)
        )

    store = SettledCallbacksStore(directory, clock=lambda: now)
    entries, _ = await store.read(_OWNER_A)
    assert [e.callback.callback_id for e in entries] == ["cb-1"]
    await store.close()


@pytest.mark.asyncio
async def test_store_read_keeps_its_last_history_while_the_file_cannot_be_statted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import pathlib

    now = 100_000
    directory = tmp_path / "pending-callbacks"
    store = SettledCallbacksStore(directory, clock=lambda: now)
    await store.record(_OWNER_A, _approval_entry("s-1", "cb-1", closed_at=50_000))
    await store.flush()
    entries, _ = await store.read(_OWNER_A)
    assert [e.callback.callback_id for e in entries] == ["cb-1"]

    original_stat = pathlib.Path.stat

    def failing_stat(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self.parent == directory:
            raise PermissionError("sharing violation")
        return original_stat(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "stat", failing_stat)
    entries, _ = await store.read(_OWNER_A)
    assert [e.callback.callback_id for e in entries] == ["cb-1"]
    await store.close()


@pytest.mark.asyncio
async def test_store_read_drops_its_own_buffered_settle_forgotten_during_its_disk_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 100_000
    directory = tmp_path / "pending-callbacks"
    store = SettledCallbacksStore(directory, clock=lambda: now)
    await store.record(_OWNER_A, _approval_entry("s-0", "cb-0", closed_at=40_000))
    peer = SettledCallbacksStore(directory, clock=lambda: now)
    await peer.record(_OWNER_A, _approval_entry("s-2", "cb-2", closed_at=45_000))
    commit_entered = threading.Event()
    commit_release = threading.Event()
    read_entered = threading.Event()
    read_release = threading.Event()
    original_commit = SettledCallbacksStore._commit_batch_sync
    original_read = SettledCallbacksStore._read_file_with_sig
    commits: list[int] = []

    def gated_commit(cls, path, batch, forgotten, ts, cached):
        commits.append(len(commits) + 1)
        if any(entry.callback.callback_id == "cb-1" for entry in batch):
            commit_entered.set()
            commit_release.wait(timeout=5.0)
        return original_commit(path, batch, forgotten, ts, cached)

    def gated_read(cls: type[SettledCallbacksStore], path: Path) -> Any:
        read_entered.set()
        read_release.wait(timeout=5.0)
        return original_read(path)

    monkeypatch.setattr(
        SettledCallbacksStore, "_commit_batch_sync", classmethod(gated_commit)
    )
    monkeypatch.setattr(
        SettledCallbacksStore, "_read_file_with_sig", classmethod(gated_read)
    )
    store.enqueue(_OWNER_A, _approval_entry("s-1", "cb-1", closed_at=50_000))
    await asyncio.to_thread(commit_entered.wait, 5.0)

    reading = asyncio.create_task(store.read(_OWNER_A))
    assert await asyncio.to_thread(read_entered.wait, 5.0)
    forgetting = asyncio.create_task(store.forget(_OWNER_A, ["s-1"]))
    commit_release.set()
    assert await forgetting is True
    assert len(commits) == 2

    read_release.set()
    entries, _ = await reading
    assert [e.callback.callback_id for e in entries] == ["cb-2", "cb-0"]
    await store.close()


@pytest.mark.asyncio
async def test_store_read_does_not_serve_a_dropped_batch_it_buffered_before_its_disk_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 100_000
    directory = tmp_path / "pending-callbacks"
    store = SettledCallbacksStore(directory, clock=lambda: now)
    await store.record(_OWNER_A, _approval_entry("s-0", "cb-0", closed_at=40_000))
    peer = SettledCallbacksStore(directory, clock=lambda: now)
    await peer.record(_OWNER_A, _approval_entry("s-2", "cb-2", closed_at=45_000))
    calls, commit_entered, commit_release = _flaky_commit(
        monkeypatch, failing_callbacks=frozenset({"cb-1"})
    )
    read_entered = threading.Event()
    read_release = threading.Event()
    original_read = SettledCallbacksStore._read_file_with_sig

    def gated_read(cls: type[SettledCallbacksStore], path: Path) -> Any:
        read_entered.set()
        read_release.wait(timeout=5.0)
        return original_read(path)

    monkeypatch.setattr(
        SettledCallbacksStore, "_read_file_with_sig", classmethod(gated_read)
    )
    store.enqueue(_OWNER_A, _approval_entry("s-1", "cb-1", closed_at=50_000))
    assert await asyncio.to_thread(commit_entered.wait, 5.0)

    reading = asyncio.create_task(store.read(_OWNER_A))
    assert await asyncio.to_thread(read_entered.wait, 5.0)
    commit_release.set()
    await store.flush()
    read_release.set()

    entries, _ = await reading
    assert [e.callback.callback_id for e in entries] == ["cb-2", "cb-0"]


@pytest.mark.asyncio
async def test_store_read_of_an_unreadable_file_it_never_loaded_is_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vibe.app_server import _settled_callbacks as settled_callbacks

    directory = tmp_path / "pending-callbacks"
    store = SettledCallbacksStore(directory)
    store_file = store._path(_OWNER_A)
    store_file.parent.mkdir(parents=True)
    store_file.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(settled_callbacks, "_DISK_RETRY_BACKOFF_SECONDS", 0)

    def failing_stat(self: Path, *args: Any, **kwargs: Any) -> Any:
        raise PermissionError("sharing violation")

    monkeypatch.setattr(Path, "stat", failing_stat)
    entries, _ = await store.read(_OWNER_A)
    assert entries == []
    assert store._cache == {}
    await store.close()
