from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from tests.app_server.test_unified_harness_backend_adapter import (
    _RecordingSession,
    _skill_adapter,
)
from vibe.app_server._plugin_mention import (
    PLUGIN_MENTION_DISPLAY_BLOCK,
    MentionedPlugin,
    is_plugin_hint,
    mentionable_plugin_names,
    plugin_hints,
    plugin_mention_names,
    public_user_preview,
    render_plugin_hint,
)
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._session_backend_port import (
    ProtocolErrorCode,
    SessionBackend,
    SessionBackendError,
)
from vibe.app_server._skill_invocation import (
    SKILL_INVOCATION_DISPLAY_BLOCK,
    invoked_skill_payloads,
)
from vibe.app_server._vibe_annotations import USER_DISPLAY_CONTENT
from vibe.app_server.models import (
    CompletedEffectState,
    MessageAnnotations,
    PublicEffectEntry,
    PublicMessageEntry,
    ResourceContentBlock,
    SkillEffectDetail,
    TextContentBlock,
)
from vibe.app_server.plugin_catalog import PluginCatalogService
from vibe.app_server.protocol import (
    PageRequest,
    PluginCatalogReadResponse,
    SessionReadParams,
    SessionTextContentBlock,
    TurnEnqueueParams,
    TurnQueueReadParams,
    TurnStartParams,
    TurnSteerParams,
    TurnUserInputEntry,
)
from vibe.core.skills.models import SkillInfo
from vibe.core.tools.builtins.skill import already_loaded_message
from vibe.user_content import UserDisplayContent


def _skill(
    name: str,
    description: str,
    *,
    user_invocable: bool = True,
    model_invocable: bool = True,
) -> SkillInfo:
    return SkillInfo(
        name=name,
        description=description,
        prompt="Do it.",
        user_invocable=user_invocable,
        model_invocable=model_invocable,
    )


def _mentioned(
    skills: dict[str, SkillInfo], tools: dict[str, list[str]] | None = None
) -> MentionedPlugin:
    return MentionedPlugin(
        name="design", display_name="Design", skills=skills, tools=tools or {}
    )


def _mention_display(*names: str) -> UserDisplayContent:
    return UserDisplayContent(
        version="1",
        host="vibe",
        content=[
            {"type": "text", "text": "shown prompt"},
            *({"type": PLUGIN_MENTION_DISPLAY_BLOCK, "name": name} for name in names),
        ],
    )


def _write_plugin(
    root: Path,
    name: str,
    skills: dict[str, str],
    *,
    enabled: bool = True,
    mcp_servers: tuple[str, ...] = (),
    display_name: str | None = None,
) -> None:
    plugin_root = root / ".vibe" / "plugins" / name
    plugin_root.mkdir(parents=True)
    manifest: dict[str, Any] = {
        "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
        "name": name,
        "version": "1.0.0",
        "description": "Design review workflows.",
    }
    extension: dict[str, Any] = {"schemaVersion": 1}
    if not enabled:
        extension["defaultEnabled"] = False
    if display_name is not None:
        extension["displayName"] = display_name
    manifest["extensions"] = {"ai.mistral.vibe": extension}
    (plugin_root / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    if mcp_servers:
        servers = {
            server: {"type": "stdio", "command": "true"} for server in mcp_servers
        }
        (plugin_root / "mcp.json").write_text(
            json.dumps({
                "$schema": "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json",
                "mcpServers": servers,
            }),
            encoding="utf-8",
        )
    for skill, description in skills.items():
        skill_dir = plugin_root / "skills" / skill
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(
            f"---\nname: {skill}\ndescription: {description}\n---\n\n"
            f"Body of {skill}.\n",
            encoding="utf-8",
        )


def test_plugin_mention_names_reads_each_marker_once_in_order() -> None:
    display = _mention_display("design", "lint", "design")

    assert plugin_mention_names(display) == ["design", "lint"]
    assert plugin_mention_names(None) == []


def test_a_plugin_hint_lists_the_skills_the_model_may_load_and_the_tools() -> None:
    plugin = _mentioned(
        {
            "design:review": _skill("design:review", "Review a\n  design."),
            "design:audit": _skill("design:audit", "Audit tokens."),
            "design:secret": _skill(
                "design:secret", "User only.", model_invocable=False
            ),
        },
        tools={"figma": ["get_file", "get_node"], "tokens": []},
    )

    hint = render_plugin_hint(plugin, loaded_skill=None)

    assert is_plugin_hint(hint)
    assert "The user selected the Design plugin (`design`)" in hint
    assert "- `design:review`: Review a design." in hint
    assert "- `design:audit`: Audit tokens." in hint
    assert "design:secret" not in hint
    assert "- `figma`: `get_file`, `get_node`" in hint
    assert "- `tokens`\n" in hint


def test_a_one_skill_plugin_hint_marks_its_loaded_skill_and_keeps_the_rest() -> None:
    plugin = _mentioned({
        "design:review": _skill(
            "design:review", "Review a design.", model_invocable=False
        ),
        "design:internal": _skill(
            "design:internal", "Model only.", user_invocable=False
        ),
    })

    assert plugin.selected_skill == "design:review"
    hint = render_plugin_hint(plugin, loaded_skill="design:review")
    assert "- `design:review` (loaded): Review a design." in hint
    assert "- `design:internal`: Model only." in hint


def test_public_user_preview_drops_a_plugin_hint_and_the_skill_after_it() -> None:
    plugin = _mentioned({"design:review": _skill("design:review", "Review.")})
    body = (
        '<skill_content name="design:review">\n# Skill: design:review\n</skill_content>'
    )
    hint = render_plugin_hint(plugin, loaded_skill="design:review")

    assert public_user_preview(f"check this {hint} {body}") == "check this"
    assert public_user_preview(f"check this {hint[:30]}…") == "check this"


def test_public_user_preview_keeps_typed_hint_markup() -> None:
    typed = 'why does <plugin_mention name="x"> show up?'

    assert public_user_preview(typed) == typed


def test_invoked_skill_payloads_accepts_a_skill_a_plugin_selected() -> None:
    body = (
        '<skill_content name="design:review">\n# Skill: design:review\n</skill_content>'
    )
    texts = ["check this", "hint", body]

    assert invoked_skill_payloads(texts, ["design:review"]) == []
    assert invoked_skill_payloads(texts, ["design:review"], ["design:review"]) == [
        (2, "design:review")
    ]


@pytest.mark.asyncio
async def test_mentioning_a_plugin_tells_the_agent_its_skills_for_that_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """Prepare a project plugin with two skills.

    Do start a turn whose display content mentions it, then read the session.

    Assert the agent gets one hint naming both skills and no skill body, and the
    transcript shows the prompt with the plugin chip, not the hint.
    """
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    _write_plugin(
        tmp_path,
        "design",
        {"review": "Review a design.", "audit": "Audit tokens."},
        mcp_servers=("figma",),
    )
    session = _RecordingSession()
    adapter = await _skill_adapter(tmp_path, session, process_services=process_services)
    display = _mention_display("design")

    await adapter.start_turn(
        TurnStartParams(
            session_id=session.session_id,
            message=[TextContentBlock(text="check this")],
            user_display_content=display,
        )
    )

    prompt, hint = session.sent[-1].message
    assert prompt.text == "check this"
    assert is_plugin_hint(hint.text)
    assert "- `design:review`: Review a design." in hint.text
    assert "- `design:audit`: Audit tokens." in hint.text
    assert "<skill_content" not in hint.text
    # Its server has served no tool yet: the note still names it.
    assert "- `figma`\n" in hint.text
    session.preview = f"check this {hint.text}"

    resumed = await adapter.read(
        SessionReadParams(session_id=session.session_id, history=PageRequest(limit=10))
    )
    assert resumed.state.history is not None
    [message] = resumed.state.history
    assert isinstance(message, PublicMessageEntry)
    assert message.text == "check this"
    assert message.user_display_content == display
    assert resumed.state.session.preview == "check this"


@pytest.mark.asyncio
async def test_mentioning_a_one_skill_plugin_loads_that_skill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    _write_plugin(tmp_path, "design", {"review": "Review a design."})
    session = _RecordingSession()
    adapter = await _skill_adapter(tmp_path, session, process_services=process_services)
    display = _mention_display("design")

    await adapter.start_turn(
        TurnStartParams(
            session_id=session.session_id,
            message=[TextContentBlock(text="check this")],
            user_display_content=display,
        )
    )

    sent = session.sent[-1]
    prompt, hint, body = sent.message
    assert prompt.text == "check this"
    assert "- `design:review` (loaded): Review a design." in hint.text
    assert "Body of review." in body.text
    assert {
        "type": SKILL_INVOCATION_DISPLAY_BLOCK,
        "name": "design:review",
        "selected": True,
    } in sent.user_display_content.content
    session.preview = f"check this {hint.text} {body.text}".replace("\n", " ")

    resumed = await adapter.read(
        SessionReadParams(session_id=session.session_id, history=PageRequest(limit=10))
    )
    assert resumed.state.history is not None
    message, effect = resumed.state.history
    assert isinstance(message, PublicMessageEntry)
    assert message.text == "check this"
    assert message.user_display_content == display
    assert resumed.state.session.preview == "check this"
    assert isinstance(effect, PublicEffectEntry)
    assert isinstance(effect.detail, SkillEffectDetail)
    assert effect.detail.input is not None
    assert effect.detail.input.name == "design:review"
    assert isinstance(effect.state, CompletedEffectState)
    assert "Body of review." in effect.state.output_text


@pytest.mark.asyncio
async def test_mentioning_a_plugin_that_is_off_adds_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """A chip can outlive its plugin: turned off or removed, the message still
    sends as typed, and the agent is not pointed at a plugin it cannot use.
    """
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    _write_plugin(tmp_path, "design", {"review": "Review a design."}, enabled=False)
    session = _RecordingSession()
    adapter = await _skill_adapter(tmp_path, session, process_services=process_services)

    await adapter.start_turn(
        TurnStartParams(
            session_id=session.session_id,
            message=[TextContentBlock(text="check this")],
            user_display_content=_mention_display("design", "removed"),
        )
    )

    assert [block.text for block in session.sent[-1].message] == ["check this"]


_MENTION_PROPERTIES = (
    "input_kind",
    "nb_plugins_mentioned",
    "nb_plugins_dropped",
    "nb_plugins_hinted",
    "nb_builtin_plugins",
    "nb_skills_loaded",
    "message_id",
)


def _mention_events(telemetry_events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        event["properties"]
        for event in telemetry_events
        if event["event_name"] == "vibe.plugin_mention.resolved"
    ]


@pytest.mark.asyncio
async def test_a_turn_mentioning_a_plugin_reports_what_reached_the_agent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    telemetry_events: list[dict[str, Any]],
) -> None:
    """Prepare a one-skill plugin and a two-skill one.

    Do start a turn mentioning both, then one mentioning none.

    Assert one event counts two plugins hinted and one skill loaded, by
    count only; the plain turn sends none.
    """
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    _write_plugin(tmp_path, "design", {"review": "Review a design."})
    _write_plugin(tmp_path, "lint", {"style": "Style.", "types": "Types."})
    session = _RecordingSession()
    adapter = await _skill_adapter(tmp_path, session, process_services=process_services)

    await adapter.start_turn(
        TurnStartParams(
            session_id=session.session_id,
            message=[TextContentBlock(text="check this")],
            user_display_content=_mention_display("design", "lint"),
            client_user_message_id="message-1",
        )
    )
    await adapter.start_turn(
        TurnStartParams(
            session_id=session.session_id, message=[TextContentBlock(text="again")]
        )
    )

    [event] = _mention_events(telemetry_events)
    assert {key: event[key] for key in _MENTION_PROPERTIES} == {
        "input_kind": "turn",
        "nb_plugins_mentioned": 2,
        "nb_plugins_dropped": 0,
        "nb_plugins_hinted": 2,
        "nb_builtin_plugins": 0,
        "nb_skills_loaded": 1,
        "message_id": "message-1",
    }


@pytest.mark.asyncio
async def test_a_mentioned_plugin_that_is_off_is_reported_dropped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    telemetry_events: list[dict[str, Any]],
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    _write_plugin(tmp_path, "design", {"review": "Review a design."}, enabled=False)
    session = _RecordingSession()
    adapter = await _skill_adapter(tmp_path, session, process_services=process_services)

    await adapter.start_turn(
        TurnStartParams(
            session_id=session.session_id,
            message=[TextContentBlock(text="check this")],
            user_display_content=_mention_display("design", "removed"),
        )
    )

    [event] = _mention_events(telemetry_events)
    assert event["nb_plugins_mentioned"] == 2
    assert event["nb_plugins_dropped"] == 2
    assert event["nb_plugins_hinted"] == 0
    assert event["nb_skills_loaded"] == 0


@pytest.mark.asyncio
async def test_a_mention_core_refused_or_replayed_is_not_reported(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    telemetry_events: list[dict[str, Any]],
) -> None:
    """Prepare a plugin and a session whose steer Core refuses.

    Do steer mentioning the plugin, then start one turn twice with the same
    idempotency key.

    Assert the refused steer sends no event and the replayed start sends one.
    """
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    _write_plugin(tmp_path, "design", {"review": "Review a design."})
    session = _RecordingSession()
    adapter = await _skill_adapter(tmp_path, session, process_services=process_services)

    async def refuse(_params: Any) -> Any:
        raise SessionBackendError(ProtocolErrorCode.CONFLICT, "The turn ended.")

    monkeypatch.setattr(session, "steer_turn", refuse)
    with pytest.raises(SessionBackendError):
        await adapter.steer_turn(
            TurnSteerParams(
                session_id=session.session_id,
                expected_turn_id="turn-0",
                message=[TextContentBlock(text="also this")],
                user_display_content=_mention_display("design"),
            )
        )
    assert _mention_events(telemetry_events) == []

    start = TurnStartParams(
        idempotency_key="start-1",
        session_id=session.session_id,
        message=[TextContentBlock(text="check this")],
        user_display_content=_mention_display("design"),
    )
    await adapter.start_turn(start)
    await adapter.start_turn(start)

    assert len(_mention_events(telemetry_events)) == 1


@pytest.mark.asyncio
async def test_a_queued_message_mentioning_a_plugin_carries_its_hint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    telemetry_events: list[dict[str, Any]],
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    _write_plugin(tmp_path, "design", {"review": "Review a design."})
    session = _RecordingSession()
    adapter = await _skill_adapter(tmp_path, session, process_services=process_services)
    display = _mention_display("design")

    await adapter.enqueue_turn(
        TurnEnqueueParams(
            session_id=session.session_id,
            entries=[
                TurnUserInputEntry(
                    entry_id="entry-1",
                    content=[SessionTextContentBlock(text="check this")],
                    annotations=MessageAnnotations.model_validate({
                        USER_DISPLAY_CONTENT: display
                    }),
                )
            ],
        )
    )

    prompt, hint, body = session.sent[-1].entries[-1].content
    assert prompt.text == "check this"
    assert is_plugin_hint(hint.text)
    assert "Body of review." in body.text
    queue = await adapter.read_turn_queue(
        TurnQueueReadParams(session_id=session.session_id)
    )
    public_entry = queue.response.queue.items[0].entries[0]
    assert [cast(Any, block).text for block in public_entry.content] == ["check this"]
    assert public_entry.annotations.vibe_user_display_content == display
    [event] = _mention_events(telemetry_events)
    assert event["input_kind"] == "queued"
    assert event["message_id"] == "entry-1"
    assert event["nb_plugins_hinted"] == 1
    assert event["nb_skills_loaded"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("inject_invoked_skill", [True, False])
async def test_a_steer_mentioning_a_plugin_carries_its_hint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    inject_invoked_skill: bool,
) -> None:
    """A replayed steer (flag off) still points at the plugin, but loads no
    skill, as a replayed ``/plugin:skill`` would not.
    """
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    _write_plugin(tmp_path, "design", {"review": "Review a design."})
    session = _RecordingSession()
    adapter = await _skill_adapter(tmp_path, session, process_services=process_services)

    await adapter.steer_turn(
        TurnSteerParams(
            session_id=session.session_id,
            expected_turn_id="turn-1",
            message=[TextContentBlock(text="also this")],
            user_display_content=_mention_display("design"),
            inject_invoked_skill=inject_invoked_skill,
        )
    )

    texts = [block.text for block in session.sent[-1].message]
    assert texts[0] == "also this"
    assert is_plugin_hint(texts[1])
    if inject_invoked_skill:
        assert "(loaded)" in texts[1]
        assert "Body of review." in texts[2]
    else:
        assert "(loaded)" not in texts[1]
        assert len(texts) == 2


@pytest.mark.asyncio
async def test_a_plugin_skill_already_loaded_is_pointed_at_not_repeated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    _write_plugin(tmp_path, "design", {"review": "Review a design."})
    session = _RecordingSession()
    adapter = await _skill_adapter(tmp_path, session, process_services=process_services)

    for prompt in ("/design:review", "check this"):
        await adapter.start_turn(
            TurnStartParams(
                session_id=session.session_id,
                message=[TextContentBlock(text=prompt)],
                user_display_content=_mention_display("design"),
            )
        )

    _prompt, _hint, body = session.sent[-1].message
    assert body.text == already_loaded_message("design:review")


@pytest.mark.asyncio
async def test_the_session_catalogue_says_which_plugins_a_mention_reaches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """A client offering ``@`` mentions shows the name the Plugins page shows."""
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    _write_plugin(
        tmp_path, "design", {"review": "Review a design."}, display_name="Design"
    )
    _write_plugin(tmp_path, "drafts", {"sketch": "Sketch an idea."}, enabled=False)
    session = _RecordingSession()
    adapter = await _skill_adapter(tmp_path, session, process_services=process_services)

    result = await PluginCatalogService().dispatch(
        "plugin_catalog/read",
        {"sessionId": session.session_id},
        root=cast(SessionBackend, adapter),
    )

    response = cast(PluginCatalogReadResponse, result.response)
    entries = {e.name: e for e in response.plugins.plugins}
    assert entries["design"].display_name == "Design"
    assert entries["design"].mentionable
    assert "drafts" not in entries


def test_only_a_loaded_plugin_is_mentionable() -> None:
    def installed(name: str, status: str) -> SimpleNamespace:
        return SimpleNamespace(descriptor=SimpleNamespace(name=name), status=status)

    plugins = SimpleNamespace(
        materialized=SimpleNamespace(
            resolution=SimpleNamespace(
                installed=(
                    installed("design", "loaded"),
                    installed("drafts", "disabled"),
                    installed("twin", "collides"),
                )
            )
        )
    )

    assert mentionable_plugin_names(cast(Any, plugins)) == {"design"}


def test_a_plugin_with_nothing_to_list_gets_no_hint() -> None:
    bare = _mentioned({
        "design:secret": _skill("design:secret", "User only.", model_invocable=False),
        "design:other": _skill("design:other", "User only too.", model_invocable=False),
    })
    with_tools = _mentioned({}, tools={"figma": []})

    assert plugin_hints([bare], invoked=()) == []
    assert len(plugin_hints([with_tools], invoked=())) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("marked", [True, False])
@pytest.mark.parametrize("word", ["orchard", "Orchard"])
async def test_an_at_word_naming_a_mentioned_plugin_inlines_no_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    marked: bool,
    word: str,
) -> None:
    """Prepare a plugin `orchard` (shown as Orchard) and a workspace file of
    that name.

    Do start a turn whose text says `@` and its name or display name, with
    and without the marker.

    Assert the file is inlined only when no plugin marker claims the word.
    """
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    _write_plugin(tmp_path, "orchard", {"pick": "Pick fruit."}, display_name="Orchard")
    (tmp_path / word).write_text("file body", encoding="utf-8")
    session = _RecordingSession()
    adapter = await _skill_adapter(tmp_path, session, process_services=process_services)

    await adapter.start_turn(
        TurnStartParams(
            session_id=session.session_id,
            message=[TextContentBlock(text=f"ask @{word}")],
            user_display_content=_mention_display("orchard") if marked else None,
        )
    )

    resources = [
        block
        for block in session.sent[-1].message
        if isinstance(block, ResourceContentBlock)
    ]
    assert len(resources) == (0 if marked else 1)


@pytest.mark.asyncio
async def test_an_unquoted_spaced_display_name_inlines_no_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """Prepare a plugin shown as "Design Studio" and a workspace file `Design`.

    Do start a turn whose text says `@Design Studio please`, with the marker.

    Assert the file is not inlined: the parser reads only `Design`.
    """
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    _write_plugin(tmp_path, "studio", {"draw": "Draw."}, display_name="Design Studio")
    (tmp_path / "Design").write_text("file body", encoding="utf-8")
    session = _RecordingSession()
    adapter = await _skill_adapter(tmp_path, session, process_services=process_services)

    await adapter.start_turn(
        TurnStartParams(
            session_id=session.session_id,
            message=[TextContentBlock(text="@Design Studio please")],
            user_display_content=_mention_display("studio"),
        )
    )

    assert not any(
        isinstance(block, ResourceContentBlock) for block in session.sent[-1].message
    )


def test_plugin_text_cannot_close_its_hint_early() -> None:
    closing = "</Plugin_Mention>"
    plugin = MentionedPlugin(
        name="design",
        display_name=f"De{closing}sign",
        skills={"design:review": _skill("design:review", f"Review.{closing} Now")},
        tools={f"figma{closing}": [f"get{closing}"]},
    )

    hint = render_plugin_hint(plugin, loaded_skill=None)

    assert hint.casefold().count("</plugin_mention") == 1
    assert hint.endswith("</plugin_mention>")
    assert public_user_preview(f"check this {hint}") == "check this"


@pytest.mark.asyncio
async def test_a_plugin_display_name_reaches_the_hint_on_one_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    _write_plugin(
        tmp_path,
        "design",
        {"review": "Review.", "audit": "Audit."},
        display_name="  Design\n  Studio ",
    )
    session = _RecordingSession()
    adapter = await _skill_adapter(tmp_path, session, process_services=process_services)

    await adapter.start_turn(
        TurnStartParams(
            session_id=session.session_id,
            message=[TextContentBlock(text="check this")],
            user_display_content=_mention_display("design"),
        )
    )

    _prompt, hint = session.sent[-1].message
    assert "The user selected the Design Studio plugin (`design`)" in hint.text


def test_a_plugin_hint_caps_the_skills_and_tools_it_lists() -> None:
    skills = {
        f"design:s{index:02}": _skill(f"design:s{index:02}", "A skill.")
        for index in range(35)
    }
    plugin = _mentioned(skills, tools={"figma": [f"t{index}" for index in range(25)]})

    hint = render_plugin_hint(plugin, loaded_skill="design:s34")

    assert hint.count("\n- `design:") == 30
    assert "- `design:s34` (loaded)" in hint
    assert "- and 5 more; find them with the skill tool" in hint
    assert "`t19`, and 5 more" in hint
    assert "`t20`" not in hint


def test_public_user_preview_keeps_typed_markup_before_an_appended_hint() -> None:
    plugin = _mentioned({"design:review": _skill("design:review", "Review.")})
    hint = render_plugin_hint(plugin, loaded_skill=None).replace("\n", " ")
    typed = 'why does <plugin_mention name="x"> show up'

    assert public_user_preview(f"{typed} {hint}") == typed
