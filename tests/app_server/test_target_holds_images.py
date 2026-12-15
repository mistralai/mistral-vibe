from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from mistralai.vibe.harness.app_server.session.models import (
    NoticeEvent as TargetNoticeEvent,
)
import pytest

from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    NoticeEvent,
)
from vibe.app_server._session_api_projection import runtime_notice_data
from vibe.app_server._target_runtime_session import TargetRuntimeSession
from vibe.app_server._target_session_store import (
    _input_modalities,
    _reopen_notice_events,
    _with_window,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("started", [False, True])
async def test_target_holds_images_returns_false_without_rpc(
    tmp_path: Path, started: bool
) -> None:
    async def fail(method: str, *_a: object, **_k: object) -> Any:
        raise AssertionError(f"unexpected RPC: {method}")

    transport = SimpleNamespace(
        session_id="session-1", started=started, turned=started, request=fail
    )
    none = cast(Any, None)
    session = TargetRuntimeSession(
        transport=cast(Any, transport),
        cwd=str(tmp_path),
        ephemeral=not started,
        started_by_session_id=None,
        ended_left_turn=False,
        on_shutdown=lambda: None,
        derived=none,
        provider="mistral",
        observations=none,
        pins=none,
        mcp=none,
        connectors=none,
    )
    assert await session.holds_images() is False


@pytest.mark.parametrize(
    "bad", [None, {"source_id": "mcp"}, {"code": ""}, {"kind": "goal", "code": "x"}]
)
def test_runtime_notice_data_handles_live_notice_event(
    bad: dict[str, Any] | None,
) -> None:
    ok: dict[str, Any] = {"code": "images_replaced", "subject": "input_modalities"}
    got = runtime_notice_data(NoticeEvent(message="m", details=ok))
    assert got is not None
    assert (got["type"], got["level"], got["code"], got["message"], got["details"]) == (
        "notice",
        "warning",
        "images_replaced",
        "m",
        ok,
    )
    assert runtime_notice_data(NoticeEvent(message="m", details=bad)) is None


@pytest.mark.parametrize(
    ("window", "facts", "ctx", "want"),
    [
        (128_000, SimpleNamespace(input_modalities=("text",)), None, ["text"]),
        (
            None,
            SimpleNamespace(input_modalities=("text", "image")),
            SimpleNamespace(compaction_model_input_modalities=["text"]),
            ["text"],
        ),
        (
            128_000,
            SimpleNamespace(input_modalities=("text", "image")),
            SimpleNamespace(),
            ["text", "image"],
        ),
        (128_000, SimpleNamespace(input_modalities=None), None, None),
        (128_000, SimpleNamespace(), SimpleNamespace(), None),
    ],
)
def test_target_completion_input_modalities(
    window: int | None, facts: object, ctx: object, want: list[str] | None
) -> None:
    mods = _input_modalities(facts, ctx)
    assert mods == want
    base = {"type": "mistral", "context_window": 64_000, "input_modalities": ["text"]}
    upd = _with_window(base, window, mods)
    assert (upd.get("context_window"), upd.get("input_modalities")) == (window, want)


@pytest.mark.parametrize(
    ("since", "opened_at", "want"),
    [(None, 200, ["new"]), ("e1", 999, ["new"]), ("evicted", 200, ["new"])],
)
def test_reopen_notice_events_filters_since_reopen(
    since: str | None, opened_at: int, want: list[str]
) -> None:
    d: dict[str, Any] = {"code": "images_replaced", "subject": "input_modalities"}
    events = [
        SimpleNamespace(
            event_id="e1",
            emitted_at=100,
            payload=TargetNoticeEvent(message="old", details=d),
        ),
        SimpleNamespace(event_id="e2", emitted_at=200, payload=object()),
        SimpleNamespace(
            event_id="e3",
            emitted_at=250,
            payload=TargetNoticeEvent(message="new", details=d),
        ),
    ]
    got = _reopen_notice_events(events, since_event_id=since, opened_at=opened_at)
    assert [n.message for n in got] == want
