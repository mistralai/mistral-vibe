from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

from mistralai.vibe.harness.core import protocol as core_protocol
import pytest

from mistralai_vibe_local_harness.session_protocol import SessionReadParams
from mistralai_vibe_local_harness.vibe import UnifiedHarnessSessionBackendHost
from mistralai_vibe_local_harness.vibe._storage import (
    _INTEROP_HISTORY_ADAPTER,
    SessionPin,
)
from vibe._experimental_harness import create_experimental_harness_host
from vibe.app_server import _session_compat as sc
from vibe.app_server._runtime_host_port import TARGET_JOURNAL
from vibe.app_server._session_data_store import SessionDataStore, read_session_metadata
from vibe.app_server._unified_scheduled_loops import unified_session_dir
from vibe.core.types import SessionMetadata, SessionProject

_NOW = datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)


def _sample_seed() -> core_protocol.ConversationSeed:
    def msg(role: str, content: Any, src: str = "history", **kw: Any) -> dict[str, Any]:
        return {"source": src, "message": {"role": role, "content": content, **kw}}

    def txt(text: str) -> list[dict[str, str]]:
        return [{"type": "text", "text": text}]

    tc_args = {"type": "json", "raw": '{"cmd":"ls"}', "value": {"cmd": "ls"}}
    tc = {"type": "tool_call", "id": "c1", "name": "bash", "arguments": tc_args}
    parts = [{"type": "reasoning", "content": txt("Plan")}, *txt("Go"), tc]
    return core_protocol.ConversationSeed.model_validate({
        "messages": [
            msg("system", txt("Sys")),
            msg("user", txt("Hi")),
            msg("user", txt("Ctx"), "injection", context=True),
            msg("assistant", parts),
            msg("tool", txt("ok"), tool_call_id="c1", name="bash", outcome="success"),
            msg("assistant", txt("Done")),
        ]
    })


@asynccontextmanager
async def _compat_env(
    tmp_path: Path, sid: str, archive: Any, pins: Any = None, **meta_kw: Any
) -> AsyncIterator[Any]:
    root, work = str(tmp_path / "sessions"), tmp_path / "repo"
    work.mkdir()
    src_dir = unified_session_dir(root, sid)
    src_dir.mkdir(parents=True)
    meta = SessionMetadata(
        session_id=sid,
        start_time=_NOW.isoformat(),
        end_time=None,
        git_commit=None,
        git_branch=None,
        environment={},
        username="",
        runtime="target",
        **meta_kw,
    )
    await SessionDataStore(src_dir).write_metadata(meta, base=None)
    host = cast(UnifiedHarnessSessionBackendHost, create_experimental_harness_host())
    host.configure_storage(root)
    kw: dict[str, Any] = {
        "local_host": SimpleNamespace(host=host),
        "target_host": SimpleNamespace(
            session_cwd=AsyncMock(return_value=str(work)),
            session_pins=AsyncMock(return_value=pins or dict.fromkeys(SessionPin)),
            archive=archive,
        ),
        "closed_context": AsyncMock(return_value=None),
    }
    try:
        yield root, work, src_dir, host, kw
    finally:
        await host.shutdown()


def test_conversation_seed_to_interop_validates_all_message_shapes() -> None:
    exported = sc.conversation_seed_to_interop(_sample_seed())
    validated = _INTEROP_HISTORY_ADAPTER.validate_python(exported)
    roles = ["system", "user", "user", "assistant", "tool", "assistant"]
    assert [m.role for m in validated] == roles
    parts = exported[3]["parts"]
    assert isinstance(parts, list) and [
        p["type"] for p in parts if isinstance(p, dict)
    ] == ["reasoning", "content", "tool_call"]


@pytest.mark.asyncio
async def test_convert_target_session_to_local_concurrent_and_archives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj = SessionProject(kind="local", id="p1")
    pins = dict.fromkeys(SessionPin)
    pins[SessionPin.ACTIVE_MODEL] = "devstral-2"
    pins[SessionPin.AGENT_NAME] = "plan"
    export_calls: list[tuple[Path, str]] = []
    archive = AsyncMock(return_value=None)
    seed = _sample_seed()

    async def fake_export(journal: Path, sid: str) -> core_protocol.ConversationSeed:
        export_calls.append((journal, sid))
        await asyncio.sleep(0)
        return seed

    monkeypatch.setattr(sc, "export_saved_conversation", fake_export)
    async with _compat_env(
        tmp_path, "t1", pins=pins, archive=archive, title="Custom", project=proj
    ) as (root, work, src_dir, host, kw):
        await SessionDataStore(src_dir).append_tool_call("t1", "c1", {"k": "v"})
        id_a, id_b = await asyncio.gather(
            sc.convert_target_session_to_local(root, "t1", **kw),
            sc.convert_target_session_to_local(root, "t1", **kw),
        )
        assert id_a == id_b != "t1"
        assert export_calls == [(src_dir / TARGET_JOURNAL, "t1")]
        archive.assert_awaited_once_with(
            "t1", True, closed_context=kw["closed_context"]
        )
        new_dir = unified_session_dir(root, id_a)
        new_meta = read_session_metadata(new_dir)
        assert new_meta and new_meta.runtime == "local"
        assert new_meta.title == "Custom" and new_meta.project == proj
        assert await host.session_pins(id_a) == pins
        assert (src_meta := read_session_metadata(src_dir)) and src_meta.archived_at
        tc = SessionDataStore(new_dir).read_tool_calls(session_id=id_a)
        assert tc[(id_a, "c1")].data == {"k": "v"}
        read = await host.read(SessionReadParams(session_id=id_a, history_limit=50))
        assert read.cwd == str(work) and len(read.snapshot.state.history.entries) == 5


@pytest.mark.asyncio
async def test_convert_target_session_to_local_archive_failure_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exp = AsyncMock(return_value=_sample_seed())
    monkeypatch.setattr(sc, "export_saved_conversation", exp)
    failing = AsyncMock(side_effect=RuntimeError("catalog busy"))
    async with _compat_env(tmp_path, "t2", failing) as (root, _, src_dir, _, kw):
        assert await sc.convert_target_session_to_local(root, "t2", **kw) != "t2"
        assert (src_meta := read_session_metadata(src_dir)) and src_meta.archived_at
