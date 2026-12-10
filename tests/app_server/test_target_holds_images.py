from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import pytest

from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    CheckpointHistoryEntry,
    EmbeddedResourceContentBlock,
    HistoryEntry,
    ImageContentBlock,
    InputContextMessageHistoryEntry,
    MessageHistoryEntry,
    Page,
    TextContentBlock,
    ToolResultHistoryEntry,
)
from mistralai_vibe_local_harness.session_api.app_server.session.procedures import (
    SessionHistoryListParams,
    SessionHistoryListResponse,
)
from vibe.app_server._target_runtime_session import TargetRuntimeSession

_IMG = ImageContentBlock(
    uri="data:image/png;base64,iVBORw0KGgo=", media_type="image/png"
)
_RAW_IMG = [{"type": "text", "text": "ok"}, {"type": "image", "uri": _IMG.uri}]
_RAW_RES = [
    {
        "type": "embedded_resource",
        "uri": "file:///tmp/a.png",
        "mediaType": "image/png",
        "blob": "iVBORw0KGgo=",
    }
]


class _FakeTransport:
    def __init__(
        self, pages: list[Page[HistoryEntry]], *, started: bool = True
    ) -> None:
        self.session_id = "session-1"
        self.started = self.turned = started
        self.active_turn_id = None
        self.subagent_turns_run = False
        self._pages = pages
        self.requests: list[tuple[str, SessionHistoryListParams]] = []

    async def request(
        self,
        method: str,
        params: SessionHistoryListParams,
        result_type: type[SessionHistoryListResponse],
    ) -> SessionHistoryListResponse:
        self.requests.append((method, params))
        idx = 0 if params.page.cursor is None else int(params.page.cursor)
        page = self._pages[idx] if idx < len(self._pages) else Page[HistoryEntry]()
        return result_type(page=page)


def _session(
    pages: list[Page[HistoryEntry]], tmp_path: Path, *, started: bool = True
) -> tuple[TargetRuntimeSession, _FakeTransport]:
    transport = _FakeTransport(pages, started=started)
    none = cast(Any, None)
    return (
        TargetRuntimeSession(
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
        ),
        transport,
    )


def _base(eid: str = "e1", idx: int = 0, status: str = "complete") -> dict[str, Any]:
    return {
        "id": eid,
        "index": idx,
        "turn_id": "turn-1",
        "generation_status": status,
        "created_at": 1,
        "updated_at": 1,
    }


def _msg(content: list[Any], eid: str = "e1", idx: int = 0) -> MessageHistoryEntry:
    return MessageHistoryEntry(**_base(eid, idx), role="user", content=content)


def _txt(eid: str = "e1", idx: int = 0) -> MessageHistoryEntry:
    return _msg([TextContentBlock(text="hello")], eid, idx)


def _img(eid: str = "e1", idx: int = 0) -> MessageHistoryEntry:
    return _msg([_IMG], eid, idx)


def _res(
    media_type: str | None, blob: str | None, text: str | None = None
) -> MessageHistoryEntry:
    block = EmbeddedResourceContentBlock(
        uri="file:///tmp/a", media_type=media_type, blob=blob, text=text
    )
    return _msg([block])


def _tool(
    *, content: list[Any] | None = None, result: Any = None
) -> ToolResultHistoryEntry:
    return ToolResultHistoryEntry(
        **_base(), tool_call_id="tc-1", name="read_file", content=content, result=result
    )


def _compaction(
    eid: str = "e2",
    idx: int = 1,
    *,
    status: str = "complete",
    outcome: str | None = None,
) -> CheckpointHistoryEntry:
    details: dict[str, Any] | None = (
        {"outcome": outcome} if outcome is not None else None
    )
    return CheckpointHistoryEntry(
        **_base(eid, idx, status), checkpoint_kind="compaction", details=details
    )


@pytest.mark.asyncio
async def test_holds_images_returns_false_without_rpc_when_unstarted(
    tmp_path: Path,
) -> None:
    session, transport = _session([Page(items=[_img()])], tmp_path, started=False)

    assert await session.holds_images() is False
    assert transport.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("entries", "expected"),
    [
        pytest.param([], False, id="empty"),
        pytest.param([_txt()], False, id="user-text"),
        pytest.param([_img()], True, id="user-image"),
        pytest.param(
            [InputContextMessageHistoryEntry(**_base(), content=[_IMG])],
            True,
            id="context-image",
        ),
        pytest.param([_res("image/png", "aGVsbG8=")], True, id="embedded-image-blob"),
        pytest.param([_res("text/plain", None, "hi")], False, id="embedded-text"),
        pytest.param([_tool(content=[_IMG])], True, id="tool-result-content-image"),
        pytest.param([_tool(result=_RAW_IMG)], True, id="tool-result-raw-image"),
        pytest.param(
            [_tool(result=_RAW_RES)], True, id="tool-result-raw-embedded-image"
        ),
        pytest.param(
            [_tool(result=[{"type": "text", "text": "no image"}])],
            False,
            id="tool-result-raw-text",
        ),
        pytest.param([_compaction(), _img()], False, id="image-before-compaction"),
        pytest.param(
            [_compaction(outcome="failed"), _img()],
            True,
            id="image-before-failed-compaction",
        ),
        pytest.param(
            [_compaction(outcome="cancelled"), _img()],
            True,
            id="image-before-cancelled-compaction",
        ),
        pytest.param(
            [_compaction(status="in_progress"), _img()],
            True,
            id="image-before-in-progress-compaction",
        ),
        pytest.param(
            [_img("e2", 1), _compaction("e1", 0)], True, id="image-after-compaction"
        ),
    ],
)
async def test_holds_images_inspects_history_entries(
    tmp_path: Path, entries: list[HistoryEntry], expected: bool
) -> None:
    session, transport = _session([Page(items=entries)], tmp_path)

    assert await session.holds_images() is expected
    assert len(transport.requests) == 1
    method, params = transport.requests[0]
    assert method == "app_server/session/history/list"
    assert params.page.direction == "backward"
    assert params.page.limit == 500


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("pages", "expected", "expected_calls"),
    [
        pytest.param(
            [Page(items=[_txt("e2", 1)], next_cursor="1"), Page(items=[_img()])],
            True,
            2,
            id="image-on-older-page",
        ),
        pytest.param(
            [Page(items=[_txt("e2", 1)], next_cursor="1"), Page(items=[_txt()])],
            False,
            2,
            id="no-image-across-pages",
        ),
        pytest.param(
            [Page(items=[_txt("e2", 1)], next_cursor="0")],
            False,
            2,
            id="repeated-cursor-stops",
        ),
    ],
)
async def test_holds_images_paginates_history(
    tmp_path: Path, pages: list[Page[HistoryEntry]], expected: bool, expected_calls: int
) -> None:
    session, transport = _session(pages, tmp_path)

    assert await session.holds_images() is expected
    assert len(transport.requests) == expected_calls
