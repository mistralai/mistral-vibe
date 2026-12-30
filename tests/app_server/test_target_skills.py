from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from vibe.app_server._process_services import ProcessServices
from vibe.app_server._runtime_host_port import context_capabilities
from vibe.app_server._session_api_projection import ApiHistoryProjection
from vibe.app_server._skill_invocation import (
    INVOKED_SKILL_META_KEY,
    invoked_skill_block_meta,
    invoked_skill_from_blocks,
)
from vibe.app_server._target_display_content import with_block_meta
from vibe.app_server._unified_harness_backend_adapter import (
    UnifiedHarnessBackendAdapter,
    _entry_loaded_skill,
)
from vibe.app_server.models import (
    CompletedEffectState,
    PublicEffectEntry,
    PublicEntryGenerationStatus,
    SessionTextContentBlock,
    SkillEffectDetail,
    TextContentBlock,
    TurnContextInputEntry,
    TurnUserInputEntry,
)
from vibe.app_server.protocol import SessionOptions, TurnEnqueueParams, TurnStartParams
from vibe.core.config.models import ProviderConfig
from vibe.core.types import Backend
from vibe.user_content import UserDisplayContent

_target_session_store = pytest.importorskip("vibe.app_server._target_session_store")
_target_skills = pytest.importorskip(
    "mistralai.vibe.harness.runtime.capabilities.skills"
)
_core_protocol = pytest.importorskip("mistralai.vibe.harness.core.protocol")
_runtime_config = pytest.importorskip("mistralai.vibe.harness.runtime.configuration")
_runtime_definition = pytest.importorskip(
    "mistralai.vibe.harness.runtime.session.definition"
)


def test_target_context_capabilities_enable_skills() -> None:
    assert context_capabilities("target").skills is True


@pytest.mark.parametrize(
    ("output_text", "expected"),
    [
        ('<skill_content name="demo">body</skill_content>', True),
        ("Skill path: /tmp/demo/SKILL.md\n\n# Demo", True),
        ('Skill "demo" is already loaded in this session.', False),
    ],
)
def test_entry_loaded_skill_recognizes_local_and_target_outputs(
    output_text: str, expected: bool
) -> None:
    entry = PublicEffectEntry(
        id="e1",
        session_id="s1",
        turn_id="t1",
        created_at=1,
        updated_at=1,
        generation_status=PublicEntryGenerationStatus.COMPLETED,
        title="skill",
        detail=SkillEffectDetail.model_validate({
            "toolName": "skill",
            "display": {"statusText": "demo", "summary": "demo"},
            "input": {"name": "demo"},
        }),
        state=CompletedEffectState.model_validate({
            "status": "completed",
            "outputText": output_text,
            "display": {"success": True, "message": "loaded"},
        }),
    )
    assert (
        _entry_loaded_skill(entry, name="demo", marker='<skill_content name="demo">')
        is expected
    )


@pytest.mark.parametrize(
    ("skills", "expected_enabled"),
    [
        (
            [
                SimpleNamespace(
                    name="demo", description="Demo skill", path="/tmp/demo/SKILL.md"
                )
            ],
            True,
        ),
        ([], True),
    ],
)
def test_agent_config_passes_materialized_skills_and_builtin_flag(
    skills: list[Any], expected_enabled: bool
) -> None:
    provider = ProviderConfig(
        name="mistral",
        backend=Backend.MISTRAL,
        api_base="https://api.mistral.ai/v1",
        api_key_env_var="MISTRAL_API_KEY",
    )
    context = SimpleNamespace(
        config_orchestrator=SimpleNamespace(
            config=SimpleNamespace(
                providers=[provider],
                api_stream_idle_timeout=0,
                api_timeout=720.0,
                enable_subagents=False,
                max_concurrent_subagents=2,
                enable_background_processes=False,
            )
        )
    )
    route = SimpleNamespace(
        model="mistral-large-latest",
        temperature=0.2,
        thinking=None,
        top_p=None,
        max_output_tokens=None,
        output_room=None,
        reasoning=None,
    )
    derived = SimpleNamespace(
        local=SimpleNamespace(
            provider="mistral",
            active_model=route,
            compaction_model=route,
            max_tokens=None,
            agent_max_tokens=None,
            compaction_max_tokens=None,
        ),
        core=SimpleNamespace(
            system_instructions="Be helpful.",
            capabilities=SimpleNamespace(skills=skills),
            settings=SimpleNamespace(
                context=SimpleNamespace(
                    model_facts=SimpleNamespace(
                        context_window=128_000,
                        compaction_threshold=100_000,
                        max_output_tokens=None,
                    )
                ),
                tools=SimpleNamespace(bash_timeout=None),
            ),
        ),
    )

    cfg, _ = _target_session_store._agent_config(
        cast(Any, context), derived, workdir="/tmp"
    )
    assert cfg.builtins.skills is expected_enabled
    assert [(s.name, s.description, s.path) for s in cfg.skills] == [
        (s.name, s.description, s.path) for s in skills
    ]


def _project_skill(workspace: Path, name: str, size: int) -> Path:
    """A project ``SKILL.md`` of exactly ``size`` bytes."""
    skill = workspace / ".vibe" / "skills" / name / "SKILL.md"
    skill.parent.mkdir(parents=True)
    head = f"---\nname: {name}\ndescription: The {name} skill.\n---\n\n"
    skill.write_text(head + "x" * (size - len(head)), encoding="utf-8")
    assert skill.stat().st_size == size
    return skill


@pytest.mark.parametrize("runtime_type", ["local", "target"])
@pytest.mark.asyncio
async def test_a_skill_over_the_target_read_limit_is_left_out_of_a_target_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    runtime_type: str,
) -> None:
    """*Prepare*: A project skill one byte over the target runtime's ``SKILL.md``
    read limit, and one at the limit.
    *Do*: Derive a Session's configuration on each runtime.
    *Assert*: A target Session does not offer the model the larger skill, and
    reports why; a local Session, whose skill tool has no such limit, offers
    both. The client lists both either way, so a user can still invoke it.
    """
    # Prepare
    from vibe.app_server._runtime import HarnessProcess
    from vibe.app_server._unified_harness_backend_adapter import UnifiedSessionSettings

    limit = _target_skills.MAX_SKILL_MARKDOWN_BYTES
    _project_skill(tmp_path, "at-limit", limit)
    over = _project_skill(tmp_path, "over-limit", limit + 1)
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    process = HarnessProcess(services=process_services)

    # Do
    context = await process.build_unified_session_context(
        SessionOptions(cwd=str(tmp_path), trust_workspace=True),
        runtime_type=cast(Any, runtime_type),
    )
    derivation = context.derive(UnifiedSessionSettings())

    # Assert
    offered = {skill.name for skill in derivation.core_config.capabilities.skills}
    listed = {skill.name for skill in derivation.runtime.skills}
    issues = [
        issue.message for issue in derivation.runtime.issues if issue.file == str(over)
    ]
    assert {"at-limit", "over-limit"} <= listed
    if runtime_type == "local":
        assert {"at-limit", "over-limit"} <= offered
        assert issues == []
        return
    assert "at-limit" in offered
    assert "over-limit" not in offered
    assert issues == [
        "Skill 'over-limit' is left out of the model's skills: its SKILL.md is"
        " 512.1 KiB, over the 512 KiB limit"
    ]


@pytest.mark.parametrize("runtime_type", ["local", "target"])
@pytest.mark.asyncio
async def test_a_skill_left_out_of_a_target_session_is_not_a_load_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    runtime_type: str,
) -> None:
    """*Prepare*: A project skill over the target runtime's ``SKILL.md`` read
    limit, and one that fails to load.
    *Do*: Derive a Session's configuration on each runtime.
    *Assert*: The Session counts the one load failure ``/skills`` lists, and not
    the skill a target Session leaves out of the model's skills, though it
    reports that one too.
    """
    from vibe.app_server._runtime import HarnessProcess
    from vibe.app_server._unified_harness_backend_adapter import UnifiedSessionSettings

    over = _project_skill(
        tmp_path, "over-limit", _target_skills.MAX_SKILL_MARKDOWN_BYTES + 1
    )
    broken = tmp_path / ".vibe" / "skills" / "broken" / "SKILL.md"
    broken.parent.mkdir(parents=True)
    broken.write_text("---\nname: [\n---\n", encoding="utf-8")
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    process = HarnessProcess(services=process_services)

    context = await process.build_unified_session_context(
        SessionOptions(cwd=str(tmp_path), trust_workspace=True),
        runtime_type=cast(Any, runtime_type),
    )
    derivation = context.derive(UnifiedSessionSettings())

    reported = {issue.file for issue in derivation.runtime.issues}
    assert str(broken) in reported
    assert (str(over) in reported) is (runtime_type == "target")
    assert derivation.skill_load_failures == 1


def _make_adapter_stub(runtime_type: str) -> UnifiedHarnessBackendAdapter:
    skill_text = '<skill_content name="demo">body</skill_content>'
    adapter = object.__new__(UnifiedHarnessBackendAdapter)

    async def _skill_blocks(*_: Any) -> list[tuple[str, TextContentBlock]]:
        return [("demo", TextContentBlock(text=skill_text))]

    async def _identity(params: Any) -> Any:
        return params

    adapter.runtime_host = cast(Any, SimpleNamespace(runtime_type=runtime_type))
    adapter._runtime = cast(Any, SimpleNamespace(skills=[]))
    adapter._mentioned_plugins = cast(Any, lambda _display: [])
    adapter._invoked_skill_blocks = cast(Any, _skill_blocks)
    adapter._resolved_invoked_skills = cast(
        Any, lambda _text, _selected: [("demo", skill_text)]
    )
    adapter._with_described_images = cast(Any, _identity)
    adapter._with_mentioned_file_blocks = cast(Any, _identity)
    adapter._with_described_image_entries = cast(Any, _identity)
    adapter._with_mentioned_file_entries = cast(Any, _identity)
    return adapter


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime_type", ["target", "local"])
async def test_prepared_params_skill_injection_and_display_content(
    runtime_type: str,
) -> None:
    adapter = _make_adapter_stub(runtime_type)
    marker = '<skill_content name="demo">'
    desktop_display = UserDisplayContent(
        version="1", host="vibe", content=[{"type": "text", "text": "/demo run"}]
    )

    def has_marker(blocks: list[Any]) -> bool:
        return any(
            isinstance(b, TextContentBlock | SessionTextContentBlock)
            and marker in b.text
            for b in blocks
        )

    turn, _ = await adapter._prepared_turn_params(
        TurnStartParams(
            session_id="s1",
            message=[TextContentBlock(text="/demo run")],
            user_display_content=desktop_display,
        ),
        inject_skill=True,
    )
    if runtime_type == "target":
        assert not has_marker(turn.message)
        assert len(turn.context_messages) == 1
        ctx = turn.context_messages[0]
        assert invoked_skill_from_blocks(ctx.content) == "demo"
        assert marker in ctx.content[0].text
        assert turn.user_display_content == desktop_display
    else:
        assert has_marker(turn.message)
        assert turn.context_messages == ()
        assert turn.user_display_content is not None

    queued_params, _ = await adapter._prepared_queue_params(
        TurnEnqueueParams(
            session_id="s1",
            entries=[
                TurnUserInputEntry(
                    entry_id="e1", content=[SessionTextContentBlock(text="/demo run")]
                )
            ],
        )
    )
    if runtime_type == "target":
        assert len(queued_params.entries) == 2
        ctx_entry, user_entry = queued_params.entries
        assert isinstance(ctx_entry, TurnContextInputEntry)
        assert isinstance(user_entry, TurnUserInputEntry)
        assert has_marker(ctx_entry.content)
        assert not has_marker(user_entry.content)
        assert user_entry.annotations.vibe_user_display_content is None
    else:
        queued = queued_params.entries[0]
        assert isinstance(queued, TurnUserInputEntry)
        assert has_marker(queued.content)
        assert queued.annotations.vibe_user_display_content is not None


def test_session_api_projection_projects_invoked_skill_context_as_effect() -> None:
    from mistralai_vibe_local_harness.session_api.app_server.session.models import (
        InputContextMessageHistoryEntry,
        TextContentBlock as ApiTextContentBlock,
    )

    skill_body = '<skill_content name="demo">body</skill_content>'
    entry = InputContextMessageHistoryEntry(
        id="ctx-1",
        index=0,
        turn_id="t1",
        created_at=10,
        updated_at=10,
        generation_status="complete",
        content=[
            with_block_meta(
                ApiTextContentBlock(text=skill_body), invoked_skill_block_meta("demo")
            )
        ],
    )
    first_block = entry.content[0]
    assert isinstance(first_block, ApiTextContentBlock)
    assert first_block.meta == {INVOKED_SKILL_META_KEY: {"name": "demo"}}

    projection = ApiHistoryProjection("s1", ())
    projected = projection.reset([entry])
    assert len(projected) == 1
    effect = projected[0]
    assert isinstance(effect, PublicEffectEntry)
    assert isinstance(effect.detail, SkillEffectDetail)
    assert effect.detail.input is not None
    assert effect.detail.input.name == "demo"
    assert isinstance(effect.state, CompletedEffectState)
    assert effect.state.output_text == skill_body
    assert _entry_loaded_skill(
        effect, name="demo", marker='<skill_content name="demo">'
    )


@pytest.mark.asyncio
async def test_target_session_store_bind_wires_skill_host_and_read_handler(
    tmp_path: Path,
) -> None:
    skill_file = tmp_path / "skills" / "demo" / "SKILL.md"
    skill_file.parent.mkdir(parents=True)
    skill_file.write_text("# Demo\nhello from skill.read\n", encoding="utf-8")

    skill_def = _runtime_config.MaterializedSkillDefinition(
        name="demo", description="Demo skill", path=str(skill_file)
    )
    definition = _runtime_definition.SessionDefinition(
        session_id="s1",
        agent_config=_runtime_config.AgentConfig(
            workdir=str(tmp_path),
            completion={
                "type": "mistral",
                "model": "mistral-large-latest",
                "api_base": "https://api.mistral.ai/v1",
            },
            skills=[skill_def],
            skill_catalog_fingerprint=_target_skills.skill_catalog_fingerprint([
                skill_def
            ]),
            builtins={"skills": True},
        ),
    )
    store = _target_session_store.TargetSessionStore(
        cast(Any, SimpleNamespace()), tmp_path / "sessions"
    )
    binding = await store._bind(definition, root=None)
    assert binding.skill_host is not None
    assert binding.skill_host.workspace == str(tmp_path)

    with pytest.raises(ValueError, match="exceeds"):
        await binding.skill_host.read_materialized_skill(
            _target_skills.SkillReadRequest(path=str(skill_file), max_bytes=4)
        )

    catalog = _target_skills.SkillCatalogState()
    catalog.replace([
        _core_protocol.SkillDefinition(
            name="demo", description="Demo skill", path=str(skill_file)
        )
    ])
    result = await _target_skills.SkillReadHandler(
        host=binding.skill_host, catalog_state=catalog
    ).execute(
        _core_protocol.RuntimeBuiltinToolCallAction(
            action_id="a1",
            turn_id="t1",
            call_id="c1",
            call=_core_protocol.RuntimeBuiltinToolCall(
                name=_core_protocol.SKILL_READ_TOOL_NAME, arguments={"name": "demo"}
            ),
        )
    )
    assert result.outcome == "succeeded"
    assert len(result.content) == 1
    assert f"Skill path: {skill_file}" in result.content[0].text
    assert "hello from skill.read" in result.content[0].text


@pytest.mark.asyncio
async def test_target_queue_rejects_context_only_invoked_skill_entry() -> None:
    from vibe.app_server._session_backend_port import SessionBackendError
    from vibe.app_server._skill_invocation import with_skill_invocation_display
    from vibe.app_server.models import MessageAnnotations

    adapter = cast(
        UnifiedHarnessBackendAdapter,
        SimpleNamespace(
            runtime_host=SimpleNamespace(runtime_type="target"),
            _session=SimpleNamespace(image_source_roots=()),
        ),
    )
    skill_entry = TurnContextInputEntry(
        content=[
            SessionTextContentBlock(
                text='<skill_content name="demo">body</skill_content>'
            )
        ],
        annotations=MessageAnnotations.model_validate({
            "vibe_user_display_content": with_skill_invocation_display(None, ["demo"])
        }),
    )
    user_entry = TurnUserInputEntry(content=[SessionTextContentBlock(text="run demo")])

    with pytest.raises(SessionBackendError, match="Queueing context entries"):
        await UnifiedHarnessBackendAdapter._reject_unsupported_queued_entries(
            adapter, [skill_entry]
        )

    await UnifiedHarnessBackendAdapter._reject_unsupported_queued_entries(
        adapter, [skill_entry, user_entry]
    )

    plain_context = TurnContextInputEntry(
        content=[SessionTextContentBlock(text="plain context")]
    )
    await UnifiedHarnessBackendAdapter._reject_unsupported_queued_entries(
        adapter, [plain_context]
    )
    await UnifiedHarnessBackendAdapter._reject_unsupported_queued_entries(
        adapter, [plain_context, user_entry]
    )

    # Client-supplied context entries carrying a forged skill display marker
    # are rejected before skill preparation runs; plain context is allowed.
    with pytest.raises(SessionBackendError, match="Queueing context entries"):
        UnifiedHarnessBackendAdapter._reject_client_queued_context_entries(
            adapter, [skill_entry, user_entry]
        )
    UnifiedHarnessBackendAdapter._reject_client_queued_context_entries(
        adapter, [plain_context]
    )
    UnifiedHarnessBackendAdapter._reject_client_queued_context_entries(
        adapter, [user_entry]
    )


@pytest.mark.asyncio
async def test_target_queue_validates_file_path_images_in_plain_context_entries(
    tmp_path: Path,
) -> None:
    from vibe.app_server._session_backend_port import SessionBackendError
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendAdapter,
    )
    from vibe.app_server.models import SessionImageContentBlock
    from vibe.app_server.protocol import ProtocolErrorCode

    workspace = tmp_path / "ws"
    workspace.mkdir()
    allowed = workspace / "shot.png"
    allowed.write_bytes(b"\x89PNG\r\n\x1a\n")
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"\x89PNG\r\n\x1a\n")

    adapter = cast(
        UnifiedHarnessBackendAdapter,
        SimpleNamespace(
            runtime_host=SimpleNamespace(runtime_type="target"),
            _session=SimpleNamespace(image_source_roots=(workspace,)),
        ),
    )

    def _entry(path: Path) -> TurnContextInputEntry:
        return TurnContextInputEntry(
            content=[SessionImageContentBlock(uri=str(path), media_type="image/png")]
        )

    await UnifiedHarnessBackendAdapter._reject_unsupported_queued_entries(
        adapter, [_entry(allowed)]
    )
    for bad in (outside, workspace / "missing.png"):
        with pytest.raises(SessionBackendError) as exc_info:
            await UnifiedHarnessBackendAdapter._reject_unsupported_queued_entries(
                adapter, [_entry(bad)]
            )
        assert exc_info.value.code is ProtocolErrorCode.INVALID_PARAMS
