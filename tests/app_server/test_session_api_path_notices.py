"""Target runtime notices reach clients as ``warning`` notifications, live and on reopen."""

from __future__ import annotations

from collections.abc import Mapping
from types import SimpleNamespace
from typing import Any, Literal, cast

import pytest

from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    Event,
    HistoryEntry,
    HistoryEntryAddedEvent,
    HistoryEntryCompletedEvent,
    NoticeHistoryEntry,
    Page,
    Session,
    SessionState,
)
from mistralai_vibe_local_harness.session_api.app_server.session.procedures import (
    SessionReadResponse,
)
from mistralai_vibe_local_harness.vibe._session_api_extensions import (
    VibeSessionReadResponse,
)
from vibe.app_server._session_api_path import (
    SessionApiPath,
    _events_left,
    _not_queued_for,
    _SubscriberQueue,
)
from vibe.app_server._session_api_session import ApiSessionState
from vibe.app_server._session_api_streams import SessionBatch, StreamBatch
from vibe.app_server._session_backend_port import SessionBackendEvent
from vibe.app_server._unified_harness_backend_adapter import (
    UnifiedHarnessBackendAdapter,
)
from vibe.app_server.events import ServerWarning

SESSION_ID = "session-1"


def _notice(
    entry_id: str,
    index: int,
    *,
    level: Literal["info", "warning", "error"] = "warning",
    message: str = "Tool left out",
    details: dict[str, Any] | None = None,
) -> NoticeHistoryEntry:
    return NoticeHistoryEntry(
        id=entry_id,
        index=index,
        turn_id="turn-1",
        generation_status="complete",
        created_at=10,
        updated_at=10,
        level=level,
        message=message,
        details=details,
    )


def _read_with(entries: list[HistoryEntry]) -> SessionReadResponse:
    return SessionReadResponse(
        state=SessionState(
            session=Session(
                id=SESSION_ID,
                root_session_id=SESSION_ID,
                title="Test",
                created_at=1,
                updated_at=1,
                status="waiting",
            ),
            history=Page(items=entries),
            turns=Page(items=[]),
        ),
        last_event_id="evt-1",
    )


def _state_with(entries: list[HistoryEntry]) -> ApiSessionState:
    state = ApiSessionState(SESSION_ID, (), inputs_from_history=True)
    state.reset(
        _read_with(entries),
        VibeSessionReadResponse(
            session_id=SESSION_ID, last_event_id="evt-1", extensions={}
        ),
    )
    return state


class _RecordingAdapter:
    def __init__(self) -> None:
        self.session_id = SESSION_ID
        self._event_id = 0
        self._mcp_apps = None
        self._plugin_owners = None
        self._translated_state = object()

    def _session_display_roots(self) -> tuple[str, ...]:
        return ()

    def _notice_event(self, event: Mapping[str, object]) -> Any:
        return UnifiedHarnessBackendAdapter._notice_event(cast(Any, self), event)

    async def _with_turn_start_effects(self, translated: Any) -> Any:
        for item in translated:
            yield item


def _path(
    adapter: _RecordingAdapter, state: ApiSessionState, *, on_target: bool
) -> SessionApiPath:
    path = SessionApiPath(
        cast(Any, adapter),
        cast(Any, SimpleNamespace(approvals=None, on_target=on_target)),
    )
    path._states[SESSION_ID] = state
    path._has_client_consumers = lambda: True  # type: ignore[method-assign]

    async def _root_update(
        _state: ApiSessionState, _applied: Any, previous: Any
    ) -> tuple[list[Any], Any]:
        return [], previous

    path._root_update = _root_update  # type: ignore[method-assign]
    return path


@pytest.mark.asyncio
@pytest.mark.parametrize("on_target", [True, False], ids=["target", "local"])
async def test_live_runtime_notice_emits_warning_only_on_target(
    on_target: bool,
) -> None:
    adapter = _RecordingAdapter()
    state = _state_with([])
    path = _path(adapter, state, on_target=on_target)
    notice = _notice(
        "history:warning:1",
        0,
        level="warning",
        message="Tool schema is not an object",
        details={"code": "tool_schema_not_object", "details": {"tool": "bad"}},
    )
    batch = SessionBatch(
        SESSION_ID,
        StreamBatch(
            events=(
                Event(
                    event_id="evt-2",
                    emitted_at=20,
                    session_id=SESSION_ID,
                    payload=HistoryEntryAddedEvent(entry=notice),
                ),
                Event(
                    event_id="evt-3",
                    emitted_at=21,
                    session_id=SESSION_ID,
                    payload=HistoryEntryCompletedEvent(entry=notice),
                ),
            )
        ),
    )

    events = await path._batch_events(cast(Any, SimpleNamespace()), batch)
    warnings = [event for event in events if event.method == "warning"]

    if on_target:
        assert len(warnings) == 1
        assert isinstance(warnings[0].event, ServerWarning)
        assert warnings[0].event.params.warning.code == "tool_schema_not_object"
        assert (
            warnings[0].event.params.warning.message == "Tool schema is not an object"
        )
        assert warnings[0].event.params.warning.details == {
            "code": "tool_schema_not_object",
            "details": {"tool": "bad"},
        }
    else:
        assert warnings == []


def _queued_warnings(subscriber: _SubscriberQueue) -> list[ServerWarning]:
    warnings: list[ServerWarning] = []
    while not subscriber.queue.empty():
        item = subscriber.queue.get_nowait()
        if isinstance(item, SessionBackendEvent) and item.method == "warning":
            assert isinstance(item.event, ServerWarning)
            warnings.append(item.event)
    return warnings


def test_reopen_queues_stored_runtime_notices_for_each_subscriber_and_skips_vibe_notices() -> (
    None
):
    adapter = _RecordingAdapter()
    runtime_notice = _notice(
        "history:warning:1",
        0,
        level="error",
        message="Request too long",
        details={"code": "request_too_long", "details": {"tokens": 200_000}},
    )
    vibe_notice = _notice(
        "history:vibe:1",
        1,
        level="info",
        message="Agent changed",
        details={"kind": "agent_changed", "agentName": "plan"},
    )
    state = _state_with([runtime_notice, vibe_notice])
    path = _path(adapter, state, on_target=True)

    first = _SubscriberQueue()
    second = _SubscriberQueue()
    path._enqueue_runtime_notices(first, state)
    path._enqueue_runtime_notices(second, state)

    for subscriber in (first, second):
        warnings = _queued_warnings(subscriber)
        assert len(warnings) == 1
        assert warnings[0].params.warning.code == "request_too_long"
        assert warnings[0].params.warning.message == "Request too long"
        assert warnings[0].params.warning.details == {
            "code": "request_too_long",
            "details": {"tokens": 200_000},
        }
    assert path._runtime_notice_events([runtime_notice]) == []
    assert path._fanned_out == 0
    assert first.first_number is None
    assert second.first_number is None


def test_enqueue_runtime_notices_preserves_fan_out_numbering_for_disconnect_handoff() -> (
    None
):
    adapter = _RecordingAdapter()
    state = _state_with([
        _notice("history:warning:1", 0, message="First warning"),
        _notice("history:warning:2", 1, message="Second warning"),
    ])
    path = _path(adapter, state, on_target=True)

    ended = _SubscriberQueue()
    before_a = adapter._notice_event({"message": "before-a"})
    before_b = adapter._notice_event({"message": "before-b"})
    shared = adapter._notice_event({"message": "shared"})
    ended.put(before_a, 0)
    ended.put(before_b, 1)
    path._fanned_out = 2

    pending = _SubscriberQueue()
    path._enqueue_runtime_notices(pending, state)
    assert path._fanned_out == 2
    assert pending.first_number is None

    ended.put(shared, path._fanned_out)
    pending.put(shared, path._fanned_out)
    path._fanned_out += 1

    assert _not_queued_for(pending, ended, _events_left(ended.queue)) == [
        before_a,
        before_b,
    ]
