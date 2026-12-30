from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext
from dataclasses import replace
from functools import partial
import json
from pathlib import Path
import shutil
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4

import pytest

from mistralai_vibe_local_harness.session_protocol import PluginInfo
from mistralai_vibe_local_harness.vibe import HarnessTurnConflictError
from mistralai_vibe_local_harness.vibe._storage import PluginLockV1
from mistralai_vibe_local_harness.vibe.plugins import SessionPluginBinder
from tests.app_server._context_builder_stub import as_runtime_context_builder
from tests.stubs import fake_mcp_stdio_server
from vibe.app_server._plugin_mention import (
    PLUGIN_HINT_META_KEY,
    PLUGIN_MENTION_DISPLAY_BLOCK,
    MentionedPlugin,
    is_plugin_hint_blocks,
    is_plugin_hint_context_entry,
    plugin_hint_block_meta,
    plugin_hints,
)
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._runtime import HarnessProcess
from vibe.app_server._runtime_host_port import OpenRequest, context_capabilities
from vibe.app_server._session_api_projection import ApiHistoryProjection
from vibe.app_server._session_backend_port import (
    MCPAuthorizationRef,
    MCPAuthorizationRequired,
    SessionBackendError,
)
from vibe.app_server._target_display_content import (
    display_from_blocks,
    hidden_target_context_message,
    with_block_meta,
    with_display_content,
)
from vibe.app_server._target_session_pins import (
    copy_target_plugin_lock,
    read_target_plugin_lock,
    write_target_plugin_lock,
)
from vibe.app_server._unified_harness_backend_adapter import (
    UnifiedHarnessBackendAdapter,
    UnifiedSessionSettings,
    adapt_harness_host,
)
from vibe.app_server.models import (
    PublicMessageEntry,
    SessionTextContentBlock,
    TextContentBlock,
    TurnContextInputEntry,
    TurnUserInputEntry,
)
from vibe.app_server.protocol import (
    SessionOptions,
    SessionRelocateParams,
    SessionStartParams,
    TurnEnqueueParams,
    TurnStartParams,
)
from vibe.user_content import UserDisplayContent

_store_mod = pytest.importorskip("vibe.app_server._target_session_store")
_session_mod = pytest.importorskip("vibe.app_server._target_runtime_session")


def _lock(version: str | None = None, digest_char: str = "a") -> PluginLockV1:
    if version is None:
        return PluginLockV1(plugins=[])
    return PluginLockV1.model_validate({
        "plugins": [
            {
                "name": "acme",
                "version": version,
                "source": "project",
                "enabled": True,
                "content_digest": digest_char * 64,
            }
        ]
    })


def _binding(
    lock: PluginLockV1, skills: dict[str, tuple[str, str]] | None = None
) -> SimpleNamespace:
    resolved = {
        n: SimpleNamespace(
            name=n, description=d, skill_path=Path(p), model_invocable=True, metadata={}
        )
        for n, (d, p) in (skills or {}).items()
    }
    return SimpleNamespace(
        lock=lock,
        materialized=SimpleNamespace(resolution=SimpleNamespace(skills=resolved)),
    )


class _FakeBinder:
    def __init__(
        self,
        *,
        next_binding: Any = None,
        info_result: PluginInfo | None = None,
        on_create: Callable[[], None] | None = None,
        fail_create: Exception | None = None,
        fail_restore: Exception | None = None,
    ) -> None:
        self._next = next_binding or SimpleNamespace(lock=_lock())
        self._info = info_result or PluginInfo()
        self._on_create, self._fail_create, self._fail_restore = (
            on_create,
            fail_create,
            fail_restore,
        )
        self.reloaded_with: tuple[Any, ...] | None = None
        self.restored: list[PluginLockV1] = []
        self.released: list[str] = []

    async def info(self, *, session_id: str) -> PluginInfo:
        assert session_id == "s1"
        return self._info

    async def create(self, specs: Any, *, session_id: str) -> Any:
        if self._fail_create is not None:
            raise self._fail_create
        if self._on_create is not None:
            self._on_create()
        self.reloaded_with = tuple(specs)
        return self._next

    async def restore(self, lock: PluginLockV1, *, session_id: str) -> Any:
        if self._fail_restore is not None:
            raise self._fail_restore
        self.restored.append(lock)
        return SimpleNamespace(lock=lock)

    async def release(self, *, session_id: str) -> None:
        self.released.append(session_id)


def _register(
    store: Any,
    sid: str,
    binder: Any,
    session: Any,
    commands: Any,
    *,
    provider: Any = None,
) -> Any:
    rec = _store_mod._OpenRecord(
        observations=cast(Any, SimpleNamespace()),
        open=cast(
            Any,
            SimpleNamespace(
                context=lambda: SimpleNamespace(
                    config_orchestrator=SimpleNamespace(config=None)
                )
            ),
        ),
        runtime=cast(Any, SimpleNamespace()),
        plugin_session=_store_mod._PluginSession(
            binder=binder, provider=provider, session=session, commands=commands
        ),
    )
    store._open_stack.setdefault(sid, []).append(rec)
    return rec


def _make_store_session(
    tmp_path: Path,
    *,
    lock: PluginLockV1 | None = None,
    binder: Any = None,
    provider: Any = None,
    plugins: Any = None,
    live_skills: Sequence[tuple[str, str, str]] = (),
    ephemeral: bool = False,
    active_turn_id: str | None = None,
    write_plugins: Any = None,
) -> tuple[Any, Any, list[dict[str, Any]]]:
    from mistralai_vibe_local_harness.session_api.app_server.session.models import (
        MaterializedSkillDefinition as LocalSkill,
    )

    session = object.__new__(_session_mod.TargetRuntimeSession)
    session._plugin_lock = lock if lock is not None else _lock()
    session._ephemeral = ephemeral
    session._transport = cast(
        Any,
        SimpleNamespace(
            active_turn_id=active_turn_id, turned=not ephemeral, session_id="s1"
        ),
    )
    session._context = cast(
        Any,
        SimpleNamespace(
            plugin_provider=provider,
            plugins=plugins if plugins is not None else _binding(session._plugin_lock),
            config_orchestrator=SimpleNamespace(
                config=SimpleNamespace(providers=[], enable_subagents=False)
            ),
        ),
    )
    session._derived = cast(
        Any,
        SimpleNamespace(
            local=SimpleNamespace(provider="mistral"),
            core=SimpleNamespace(capabilities=SimpleNamespace(skills=[])),
        ),
    )
    if binder is not None:
        session.read_plugin_info_fn = lambda: binder.info(session_id="s1")

    written: list[dict[str, Any]] = []
    live_cfg = SimpleNamespace(
        skills=[LocalSkill(name=n, description=d, path=p) for n, d, p in live_skills]
    )

    async def _default_write(build: Any) -> None:
        skills, fp, subagents = build(live_cfg)
        written.append({
            "skills": skills,
            "skill_catalog_fingerprint": fp,
            "subagents": subagents,
        })

    store = _store_mod.TargetSessionStore(
        cast(Any, SimpleNamespace()), tmp_path / "sessions"
    )
    (tmp_path / "sessions" / "s1").mkdir(parents=True, exist_ok=True)
    _register(
        store,
        "s1",
        cast(SessionPluginBinder | None, binder),
        session,
        cast(Any, SimpleNamespace(write_plugins=write_plugins or _default_write)),
        provider=provider,
    )
    return store, session, written


def _acme_mentioned() -> MentionedPlugin:
    return MentionedPlugin(
        name="acme",
        display_name="Acme",
        skills=cast(
            Any,
            {
                "acme:deploy": SimpleNamespace(
                    name="acme:deploy",
                    description="Deploy service",
                    user_invocable=True,
                    model_invocable=True,
                )
            },
        ),
        tools={},
    )


def _acme_display() -> UserDisplayContent:
    return UserDisplayContent(
        version="1",
        host="vibe",
        content=[
            {
                "type": PLUGIN_MENTION_DISPLAY_BLOCK,
                "name": "acme",
                "displayName": "Acme",
            },
            {"type": "text", "text": " deploy now"},
        ],
    )


@pytest.mark.asyncio
async def test_target_context_enables_and_discovers_plugins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    assert context_capabilities("target").plugins is True
    home, workspace = tmp_path / "vibe-home", tmp_path / "workspace"
    plugin_dir = workspace / ".vibe" / "plugins" / "acme"
    home.mkdir()
    (plugin_dir / "skills" / "deploy").mkdir(parents=True)
    (plugin_dir / "plugin.json").write_text(
        json.dumps({"name": "acme", "version": "1.0.0", "description": "Acme plugin"}),
        encoding="utf-8",
    )
    (plugin_dir / "skills" / "deploy" / "SKILL.md").write_text(
        "---\nname: deploy\ndescription: Deploy service\n---\n# Deploy\nRun deploy.\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("VIBE_HOME", str(home))
    ctx = await HarnessProcess(services=process_services).build_unified_session_context(
        SessionOptions(cwd=str(workspace), trust_workspace=True), runtime_type="target"
    )
    assert ctx.plugin_provider is not None and ctx.plugin_store is not None
    assert ctx.requested_plugins


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime_type", ["target", "local"])
async def test_prepared_params_plugin_hint_and_chip_retention(
    runtime_type: str,
) -> None:
    mentioned, display = [_acme_mentioned()], _acme_display()
    adapter = object.__new__(UnifiedHarnessBackendAdapter)

    async def _no_skills(*_: Any) -> list[tuple[str, TextContentBlock]]:
        return []

    async def _identity(p: Any) -> Any:
        return p

    adapter.runtime_host = cast(Any, SimpleNamespace(runtime_type=runtime_type))
    adapter._runtime = cast(Any, SimpleNamespace(skills=[]))
    adapter._mentioned_plugins = cast(Any, lambda _d: mentioned)
    adapter._invoked_skill_blocks = cast(Any, _no_skills)
    adapter._resolved_invoked_skills = cast(Any, lambda _t, _s: [])
    for attr in (
        "_with_described_images",
        "_with_mentioned_file_blocks",
        "_with_described_image_entries",
        "_with_mentioned_file_entries",
    ):
        setattr(adapter, attr, _identity)

    expected_hint = plugin_hints(mentioned, set())[0]
    has_hint = lambda blocks: any(
        isinstance(b, TextContentBlock | SessionTextContentBlock)
        and expected_hint in b.text
        for b in blocks
    )

    turn, _ = await adapter._prepared_turn_params(
        TurnStartParams(
            session_id="s1",
            message=[TextContentBlock(text="@acme deploy now")],
            user_display_content=display,
        ),
        inject_skill=True,
    )
    assert turn.user_display_content == display
    if runtime_type == "target":
        assert not has_hint(turn.message) and len(turn.context_messages) == 1
        assert is_plugin_hint_blocks(turn.context_messages[0].content)
    else:
        assert has_hint(turn.message) and turn.context_messages == ()

    queued, _ = await adapter._prepared_queue_params(
        TurnEnqueueParams(
            session_id="s1",
            entries=[
                TurnUserInputEntry(
                    entry_id="e1",
                    content=[SessionTextContentBlock(text="@acme deploy now")],
                    annotations=cast(Any, {"vibe_user_display_content": display}),
                )
            ],
        )
    )
    if runtime_type == "target":
        hint_entry, user_entry = queued.entries
        assert isinstance(hint_entry, TurnContextInputEntry)
        assert is_plugin_hint_context_entry(hint_entry)
        assert isinstance(user_entry, TurnUserInputEntry) and not has_hint(
            user_entry.content
        )
        ctx_msg = hidden_target_context_message(hint_entry)
        assert ctx_msg is not None and is_plugin_hint_blocks(ctx_msg.content)
    else:
        assert len(queued.entries) == 1 and has_hint(queued.entries[0].content)


def test_session_api_projection_hides_plugin_hint_and_keeps_chip() -> None:
    from mistralai_vibe_local_harness.session_api.app_server.session.models import (
        InputContextMessageHistoryEntry,
        MessageHistoryEntry,
        TextContentBlock as ApiTextContentBlock,
    )

    hint_text, display = plugin_hints([_acme_mentioned()], set())[0], _acme_display()
    hint_entry = InputContextMessageHistoryEntry(
        id="ctx-hint",
        index=0,
        turn_id="t1",
        created_at=10,
        updated_at=10,
        generation_status="complete",
        content=[
            with_block_meta(
                ApiTextContentBlock(text=hint_text), plugin_hint_block_meta()
            )
        ],
    )
    assert isinstance(hint_entry.content[0], ApiTextContentBlock)
    assert hint_entry.content[0].meta == {PLUGIN_HINT_META_KEY: True}

    user_blocks = with_display_content(
        [ApiTextContentBlock(text="@acme deploy now")], display
    )
    assert display_from_blocks(user_blocks) == display.model_dump(
        by_alias=True, exclude_none=True
    )
    user_entry = MessageHistoryEntry(
        id="usr-1",
        index=1,
        turn_id="t1",
        role="user",
        created_at=11,
        updated_at=11,
        generation_status="complete",
        content=user_blocks,
    )
    projected = ApiHistoryProjection("s1", ()).reset([hint_entry, user_entry])
    assert len(projected) == 1 and isinstance(projected[0], PublicMessageEntry)
    assert projected[0].user_display_content == display


@pytest.mark.asyncio
async def test_target_queue_accepts_plugin_hint_only_with_a_prompt() -> None:
    hint = TurnContextInputEntry(
        content=[
            SessionTextContentBlock(text=plugin_hints([_acme_mentioned()], set())[0])
        ]
    )
    user = TurnUserInputEntry(
        content=[SessionTextContentBlock(text="@acme deploy now")]
    )
    adapter = cast(
        UnifiedHarnessBackendAdapter,
        SimpleNamespace(
            runtime_host=SimpleNamespace(runtime_type="target"),
            _session=SimpleNamespace(image_source_roots=()),
        ),
    )
    await UnifiedHarnessBackendAdapter._reject_unsupported_queued_entries(
        adapter, [hint, user]
    )
    with pytest.raises(SessionBackendError, match="Queueing context entries"):
        await UnifiedHarnessBackendAdapter._reject_unsupported_queued_entries(
            adapter, [hint]
        )
    # A client may queue context entries, as on the local runtime (HAR-1765):
    # only a forged invoked-skill entry is refused before preparation.
    UnifiedHarnessBackendAdapter._reject_client_queued_context_entries(
        adapter, [hint, user]
    )


@pytest.mark.asyncio
async def test_target_plugin_lock_persistence_and_fork_copy(tmp_path: Path) -> None:
    src, fork = tmp_path / "sessions" / "s1", tmp_path / "sessions" / "s2"
    src.mkdir(parents=True)
    fork.mkdir(parents=True)
    assert read_target_plugin_lock(src) is None
    lock = _lock("1.0.0")
    await write_target_plugin_lock(src, lock)
    assert read_target_plugin_lock(src) == lock
    copy_target_plugin_lock(src, fork)
    assert read_target_plugin_lock(fork) == lock


@pytest.mark.asyncio
async def test_target_session_plugin_info_and_reload_replaces_skills(
    tmp_path: Path,
) -> None:
    lock_v1, lock_v2 = _lock("1.0.0", "a"), _lock("2.0.0", "b")
    old_b = _binding(
        lock_v1,
        {
            "acme:deploy": ("Old", "/old/d/SKILL.md"),
            "acme:legacy": ("Old", "/old/l/SKILL.md"),
        },
    )
    new_b = _binding(
        lock_v2,
        {
            "acme:deploy": ("New", "/new/d/SKILL.md"),
            "acme:verify": ("New", "/new/v/SKILL.md"),
        },
    )
    current = [old_b]
    binder = _FakeBinder(
        next_binding=new_b,
        info_result=PluginInfo(workdir="/tmp/ws"),
        on_create=lambda: current.__setitem__(0, new_b),
    )
    store, session, written = _make_store_session(
        tmp_path,
        lock=lock_v1,
        binder=binder,
        provider=SimpleNamespace(bound=lambda _sid: current[0]),
        plugins=old_b,
        live_skills=[
            ("ws", "WS", "/ws/SKILL.md"),
            ("acme:deploy", "Old", "/old/d/SKILL.md"),
            ("acme:legacy", "Old", "/old/l/SKILL.md"),
        ],
    )
    adapter = object.__new__(UnifiedHarnessBackendAdapter)
    adapter.runtime_host = cast(Any, SimpleNamespace(runtime_type="target"))
    adapter._api_path = cast(
        Any, SimpleNamespace(read_plugin_info=lambda: pytest.fail("must use session"))
    )
    adapter._session = session
    assert (await adapter._read_plugin_info()).workdir == "/tmp/ws"

    binding = await store.rewrite_session_plugins("s1", ("acme",))
    assert binding.lock == lock_v2 and binder.reloaded_with == ("acme",)
    assert read_target_plugin_lock(tmp_path / "sessions" / "s1") == lock_v2
    by_name = {s.name: s for s in written[0]["skills"]}
    assert set(by_name) == {"ws", "acme:deploy", "acme:verify"}
    assert (by_name["acme:deploy"].description, by_name["acme:deploy"].path) == (
        "New",
        "/new/d/SKILL.md",
    )


@pytest.mark.asyncio
async def test_session_api_commands_write_plugins_coerces_target_models() -> None:
    from mistralai.vibe.harness.app_server.session.models import (
        MaterializedSkillDefinition as TargetSkill,
        SubagentConfig as TargetSubagentConfig,
    )
    from mistralai.vibe.harness.app_server.session.models.configuration import (
        calculate_skill_catalog_fingerprint,
    )

    from mistralai_vibe_local_harness.session_api.app_server.session.models import (
        AgentHarnessState as LocalAgentHarnessState,
        BuiltinsHarnessState as LocalBuiltinsHarnessState,
        MaterializedSkillDefinition as LocalSkill,
        SubagentHarnessState as LocalSubagentHarnessState,
    )
    from vibe.app_server._session_api_commands import SessionApiCommands

    skill = TargetSkill(name="qa:deploy", description="Deploy", path="/tmp/qa/SKILL.md")
    subagent = TargetSubagentConfig(description="QA", instructions="Be concise.")
    fp = calculate_skill_catalog_fingerprint([skill])
    base = LocalAgentHarnessState(
        completion={"model": "mistral-large-latest"},
        instructions="test",
        workdir="/tmp",
        builtins=LocalBuiltinsHarnessState(skills=False),
    )
    updated: list[LocalAgentHarnessState] = []

    class _FakeWriter:
        async def update(self, fn: Any, **_kw: Any) -> None:
            updated.append(
                LocalAgentHarnessState.model_validate(
                    fn(base).model_dump(mode="python")
                )
            )

    @asynccontextmanager
    async def _no_refusals(_turn_id: Any):
        yield

    commands = object.__new__(SessionApiCommands)
    commands._config = cast(Any, _FakeWriter())
    commands._active_turn_id = cast(Any, lambda _sid=None: None)
    commands._target_admission = nullcontext
    commands.refusals = cast(Any, _no_refusals)
    await commands.write_plugins(lambda _cur: ([skill], fp, {"qa:r": subagent}))
    assert len(updated) == 1 and updated[0].skill_catalog_fingerprint == fp
    assert updated[0].builtins.skills is True
    assert isinstance(updated[0].skills[0], LocalSkill)
    assert isinstance(updated[0].subagents["qa:r"], LocalSubagentHarnessState)

    await commands.write_plugins(lambda _cur: ([], None, {}))
    assert updated[-1].skills == []
    assert updated[-1].builtins.skills is True


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_at", ["push", "lock", "lock_and_restore"])
async def test_rewrite_session_plugins_rollback_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_at: str
) -> None:
    lock_v1, lock_v2 = _lock(), _lock("1.0.0")
    binder = _FakeBinder(
        next_binding=SimpleNamespace(lock=lock_v2),
        fail_restore=RuntimeError("restore boom")
        if fail_at == "lock_and_restore"
        else None,
    )

    async def _fail_push(_build: Any) -> None:
        raise RuntimeError("push failed")

    store, session, written = _make_store_session(
        tmp_path,
        lock=lock_v1,
        binder=binder,
        write_plugins=_fail_push if fail_at == "push" else None,
    )
    session_dir = tmp_path / "sessions" / "s1"
    await write_target_plugin_lock(session_dir, lock_v1)
    if fail_at != "push":

        async def _fail_lock(_d: Path, _l: PluginLockV1) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(_store_mod, "write_target_plugin_lock", _fail_lock)

    with pytest.raises(RuntimeError if fail_at == "push" else OSError):
        await store.rewrite_session_plugins("s1", ("acme",))
    assert read_target_plugin_lock(session_dir) == lock_v1
    assert await session.read_plugin_lock() == lock_v1
    assert binder.restored == ([] if fail_at == "lock_and_restore" else [lock_v1])
    assert len(written) == (0 if fail_at == "push" else 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["before_create", "after_create"])
async def test_rewrite_session_plugins_rejects_active_turn(
    tmp_path: Path, phase: str
) -> None:
    lock_v1 = _lock()
    store, session, written = _make_store_session(
        tmp_path,
        lock=lock_v1,
        active_turn_id="turn-42" if phase == "before_create" else None,
    )
    binder = _FakeBinder(
        on_create=(
            (lambda: setattr(session._transport, "active_turn_id", "turn-mid"))
            if phase == "after_create"
            else None
        )
    )
    store._open_stack["s1"][-1].plugin_session = _store_mod._PluginSession(
        binder=cast(Any, binder),
        provider=None,
        session=session,
        commands=store._open_stack["s1"][-1].plugin_session.commands,
    )
    with pytest.raises(HarnessTurnConflictError) as exc_info:
        await store.rewrite_session_plugins("s1", ("acme",))
    assert exc_info.value.details == {
        "active_turn_id": "turn-42" if phase == "before_create" else "turn-mid"
    }
    assert await session.read_plugin_lock() == lock_v1
    assert binder.restored == ([] if phase == "before_create" else [lock_v1])
    assert written == []


@pytest.mark.asyncio
async def test_plugin_binder_release_and_shutdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store_mod.TargetSessionStore(
        cast(Any, SimpleNamespace()), tmp_path / "sessions"
    )
    b1, b2 = _FakeBinder(), _FakeBinder()
    live = _register(store, "s1", b1, SimpleNamespace(), SimpleNamespace())
    stacked = _register(store, "s1", b2, SimpleNamespace(), SimpleNamespace())
    store._forget("s1", stacked.observations)
    await store._release_plugin_binder_if_unused("s1", cast(SessionPluginBinder, b2))
    assert b2.released == [] and store._open_stack["s1"] == [live]
    store._forget("s1", live.observations)
    await store._release_plugin_binder_if_unused("s1", cast(SessionPluginBinder, b1))
    assert b1.released == ["s1"] and "s1" not in store._open_stack

    released: list[str] = []

    class _FailingBinder(_FakeBinder):
        def __init__(self, _p: Any, _s: Any) -> None:
            super().__init__(
                fail_create=RuntimeError("create failed"),
                fail_restore=RuntimeError("restore failed"),
            )

        async def release(self, *, session_id: str) -> None:
            released.append(session_id)

    monkeypatch.setattr(_store_mod, "SessionPluginBinder", _FailingBinder)
    ctx = SimpleNamespace(
        plugin_provider=object(), plugin_store=object(), requested_plugins=("acme",)
    )
    with pytest.raises(RuntimeError, match="create failed"):
        await store._bind_session_plugins(
            "s1", cast(Any, SimpleNamespace(context=ctx, plugin_lock=None)), create=True
        )
    with pytest.raises(RuntimeError, match="restore failed"):
        await store._bind_session_plugins(
            "s2",
            cast(Any, SimpleNamespace(context=ctx, plugin_lock=_lock())),
            create=True,
        )
    assert released == ["s1", "s2"]

    events: list[str] = []

    async def _noop() -> None:
        pass

    async def _release() -> None:
        await asyncio.sleep(0)
        events.append("plugins_released")

    session = _session_mod.TargetRuntimeSession(
        cast(Any, SimpleNamespace(close=_noop)),
        cwd="/tmp",
        ephemeral=False,
        started_by_session_id=None,
        ended_left_turn=False,
        on_shutdown=lambda: events.append("forgotten"),
        on_release_plugins=_release,
        derived=cast(Any, SimpleNamespace()),
        provider=None,
        observations=cast(Any, SimpleNamespace()),
        pins=cast(Any, SimpleNamespace()),
        mcp=cast(Any, SimpleNamespace(aclose=_noop)),
        connectors=cast(Any, SimpleNamespace(aclose=_noop)),
    )
    await session.shutdown()
    assert events == ["forgotten", "plugins_released"]


@pytest.mark.asyncio
async def test_stacked_reopen_reuses_plugin_session_and_ephemeral_persists_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock_v1, lock_v2 = _lock("1.0.0", "a"), _lock("2.0.0", "b")
    binder = _FakeBinder(next_binding=SimpleNamespace(lock=lock_v2))
    store, session, written = _make_store_session(
        tmp_path, lock=lock_v1, binder=binder, ephemeral=True
    )

    def _must_not_bind(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("stacked reopen must reuse existing plugin session")

    monkeypatch.setattr(_store_mod, "SessionPluginBinder", _must_not_bind)
    ctx = SimpleNamespace(
        plugin_provider=object(), plugin_store=object(), requested_plugins=("acme",)
    )
    reused_binder, reused_provider, reused_lock = await store._bind_session_plugins(
        "s1", cast(Any, SimpleNamespace(context=ctx, plugin_lock=None)), create=False
    )
    assert (
        reused_binder is binder and reused_provider is None and reused_lock == lock_v1
    )

    binding = await store.rewrite_session_plugins("s1", ("acme",))
    assert binding.lock == lock_v2 and written == []
    assert read_target_plugin_lock(tmp_path / "sessions" / "s1") == lock_v2


@pytest.mark.asyncio
async def test_stacked_reopen_reload_pushes_reused_provider_skills(
    tmp_path: Path,
) -> None:
    lock_v1, lock_v2 = _lock("1.0.0", "a"), _lock("2.0.0", "b")
    old_b = _binding(lock_v1, {"acme:old": ("Old", "/old/SKILL.md")})
    new_b = _binding(lock_v2, {"acme:new": ("New", "/new/SKILL.md")})
    current: list[Any] = [old_b]
    reused_provider = SimpleNamespace(bound=lambda _sid: current[0])
    binder = _FakeBinder(
        next_binding=SimpleNamespace(lock=lock_v2),
        on_create=lambda: current.__setitem__(0, new_b),
    )
    store, session, written = _make_store_session(
        tmp_path,
        lock=lock_v1,
        binder=binder,
        provider=reused_provider,
        plugins=old_b,
        live_skills=[
            ("ws", "WS", "/ws/SKILL.md"),
            ("acme:old", "Old", "/old/SKILL.md"),
        ],
    )
    # Simulate a stacked reopen whose new context has an unbound provider.
    session._context = cast(
        Any,
        SimpleNamespace(
            plugin_provider=SimpleNamespace(bound=lambda _sid: None),
            plugins=old_b,
            config_orchestrator=session._context.config_orchestrator,
        ),
    )

    await store.rewrite_session_plugins("s1", ("acme",))
    assert [s.name for s in written[0]["skills"]] == ["ws", "acme:new"]


def _write_stdio_mcp_plugin(
    plugins_dir: Path, name: str, servers: Sequence[str] = ("records",)
) -> Path:
    plugin_dir = plugins_dir / name
    plugin_dir.mkdir(parents=True, exist_ok=True)
    schema = "https://agent-plugins.org/schemas/1.0.0"
    spec = {
        "type": "stdio",
        "command": "python3",
        "args": ["${PLUGIN_ROOT}/run.py"],
        "cwd": "${PLUGIN_ROOT}",
    }
    manifest = {"$schema": f"{schema}/plugin.schema.json", "name": name}
    mcp = {
        "$schema": f"{schema}/mcp.schema.json",
        "mcpServers": dict.fromkeys(servers, spec),
    }
    (plugin_dir / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    (plugin_dir / "mcp.json").write_text(json.dumps(mcp), encoding="utf-8")
    run = f"import runpy; runpy.run_path({fake_mcp_stdio_server.__file__!r}, run_name='__main__')\n"
    (plugin_dir / "run.py").write_text(run, encoding="utf-8")
    return plugin_dir


def _target_context_builder(
    services: ProcessServices, storage: Path, **overrides: Any
) -> Any:
    async def _build(options: SessionOptions, *_a: Any, **_kw: Any) -> Any:
        ctx = await HarnessProcess(services=services).build_unified_session_context(
            options.model_copy(update={"trust_workspace": True}), runtime_type="target"
        )
        return replace(ctx, storage_root=str(storage), **overrides)

    return as_runtime_context_builder(_build)


async def _target_open_request(
    services: ProcessServices,
    workspace: Path,
    storage: Path,
    *,
    owner: object | None = None,
    **overrides: Any,
) -> OpenRequest:
    options = SessionOptions(cwd=str(workspace), trust_workspace=True)
    ctx = await _target_context_builder(services, storage, **overrides)(options)
    return OpenRequest(
        context=ctx,
        derivation=ctx.derive(UnifiedSessionSettings()),
        options=options,
        cwd=str(workspace),
        history_limit=100,
        owner=owner,
    )


@asynccontextmanager
async def _open_store(storage: Path):
    store = _store_mod.TargetSessionStore(cast(Any, None), storage / "unified")
    try:
        yield store
    finally:
        await store.close()


@pytest.mark.usefixtures("fake_model_config")
@pytest.mark.asyncio
async def test_target_open_binds_plugins_before_mcp_and_survives_resume_and_fork_drift(
    tmp_path: Path, process_services: ProcessServices
) -> None:
    workspace, storage = tmp_path / "workspace", tmp_path / "sessions"
    plugins = workspace / ".vibe" / "plugins"
    installed = _write_stdio_mcp_plugin(plugins, "acme")
    req = partial(_target_open_request, process_services, workspace, storage)

    async def _assert_only_records(opened: Any) -> None:
        session = cast(Any, opened.session)
        try:
            [server] = opened.context.mcp_catalog.servers
            assert server.name == "records"
            assert server.cwd is not None and not server.cwd.is_relative_to(installed)
            assert Path(server.args[0]).is_relative_to(server.cwd)
            auth = await opened.context.mcp_authentication.resolve(server.authorization)
            assert not isinstance(auth, MCPAuthorizationRequired)
            assert set(session.mcp.sources()) == {"records"}
            await session.mcp.discover_pending()
            tools = await session.mcp.server_tools("records")
            assert {t.remote_name for t in tools} >= {"echo", "summarize"}
        finally:
            await session.shutdown()

    sid = str(uuid4())
    async with _open_store(storage) as store:
        opened = await store.open(sid, await req(), create=True)
        assert opened.commands is not None
        await opened.commands.rename("pinned")
        shutil.rmtree(installed)
        _write_stdio_mcp_plugin(plugins, "stray", ("stray_srv",))
        await _assert_only_records(opened)

    async with _open_store(storage) as cold:
        await _assert_only_records(await cold.open(sid, await req(), create=False))
        await _assert_only_records(await cold.fork(sid, await req(), entry_id=None))


@pytest.mark.usefixtures("fake_model_config")
@pytest.mark.asyncio
async def test_target_stacked_reopen_inherits_bound_plugin_mcp_and_rolls_back_failed_open(
    tmp_path: Path, process_services: ProcessServices
) -> None:
    async def _fail_catalog(*_a: Any, **_kw: Any) -> Any:
        raise RuntimeError("catalog failed")

    failing = SimpleNamespace(resolve_catalog=_fail_catalog)
    workspace, storage = tmp_path / "workspace", tmp_path / "sessions"
    _write_stdio_mcp_plugin(workspace / ".vibe" / "plugins", "acme")
    sid, bad_sid, owner = str(uuid4()), str(uuid4()), object()
    req = partial(_target_open_request, process_services, workspace, storage)

    async with _open_store(storage) as store, AsyncExitStack() as stack:
        open1 = await store.open(sid, await req(owner=owner), create=True)
        stack.push_async_callback(open1.session.shutdown)
        assert open1.commands is not None
        await open1.commands.rename("live")

        open2 = await store.open(sid, await req(owner=owner), create=False)
        stack.push_async_callback(open2.session.shutdown)
        assert open2.context.plugin_mcp is open1.context.plugin_mcp
        assert open2.context.plugin_provider is open1.context.plugin_provider
        assert set(cast(Any, open2.session).mcp.sources()) == {"records"}

        with pytest.raises(RuntimeError, match="catalog failed"):
            await store.open(
                sid, await req(owner=owner, mcp_catalog_service=failing), create=False
            )
        assert (p1 := open1.context.plugin_provider) and p1.bound(sid) is not None

        fresh_req = await req(mcp_catalog_service=failing)
        with pytest.raises(RuntimeError, match="catalog failed"):
            await store.open(bad_sid, fresh_req, create=True)
        assert (p2 := fresh_req.context.plugin_provider) and p2.bound(bad_sid) is None


@pytest.mark.usefixtures("fake_model_config")
@pytest.mark.asyncio
async def test_target_mcp_auth_adapter_refreshes_on_reload_owner_flip_and_relocation(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    seen: list[MCPAuthorizationRef] = []

    async def _resolve(ref: MCPAuthorizationRef, **_kw: Any):
        seen.append(ref)
        return MCPAuthorizationRequired("missing", ref.descriptor_revision)

    origin, moved = tmp_path / "origin", tmp_path / "moved"
    origin.mkdir()
    (moved / ".vibe").mkdir(parents=True)
    (moved / ".vibe" / "config.toml").write_text(
        '[[mcp_servers]]\nname = "shared"\ntransport = "stdio"\n'
        'command = "python3"\nargs = ["-c", "pass"]\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", "1")
    provider = SimpleNamespace(resolve=_resolve, reject=_resolve)
    host = adapt_harness_host(
        None,
        _target_context_builder(
            process_services, tmp_path / "sessions", mcp_authorization_provider=provider
        ),
        target_runtimes=process_services.target_runtimes,
        session_hosts=process_services.session_hosts,
        session_leases=process_services.session_leases,
        listed_rows=process_services.listed_rows,
    )
    try:
        opts = SessionOptions(cwd=str(origin), trust_workspace=True)
        started = await host.start(SessionStartParams(agent_config=opts))
        backend, sid = cast(Any, started.backend), started.backend.session_id
        _write_stdio_mcp_plugin(config_dir / "plugins", "acme", ("shared", "extra"))

        async def _owners() -> list[str]:
            for name in ("shared", "extra"):
                await backend.authorization_changed(name=name, descriptor_revision="d1")
            return [r.owner for r in seen[-2:]]

        await backend.dispatch_extension("plugin/reload", {"sessionId": sid})
        assert await _owners() == ["plugin", "plugin"]
        relocations = ((moved, ["config", "plugin"]), (origin, ["plugin", "plugin"]))
        for cwd, expected in relocations:
            await host.relocate(
                SessionRelocateParams(session_id=sid, cwd=str(cwd)), backend
            )
            assert await _owners() == expected
    finally:
        await host.shutdown()
