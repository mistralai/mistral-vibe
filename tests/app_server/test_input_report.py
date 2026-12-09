from __future__ import annotations

from pathlib import Path
from typing import Any, Literal
from uuid import UUID

import pytest

from tests.app_server.test_plugin_mention import _mention_display, _write_plugin
from tests.app_server.test_unified_harness_backend_adapter import (
    _RecordingSession,
    _skill_adapter,
    _write_workspace_skill,
)
from vibe.app_server._input_report import (
    InputReport,
    QueuedSkillCalls,
    SkillCall,
    skill_calls,
)
from vibe.app_server._plugin_mention import PluginMentionReport
from vibe.app_server._process_services import ProcessServices
from vibe.app_server.models import (
    RegistryRefView,
    SkillSummary,
    TextContentBlock,
    TurnUserInputEntry,
)
from vibe.app_server.protocol import (
    SessionTextContentBlock,
    TurnEnqueueParams,
    TurnInputEntry,
    TurnQueueEditSaveParams,
    TurnQueueEditStartParams,
    TurnQueueReplaceParams,
    TurnStartParams,
)
from vibe.core.skills.models import SkillSource

_CALL_PROPERTIES = ("trigger", "skill_source", "skill_id")


def _called(telemetry_events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            key: event["properties"][key]
            for key in _CALL_PROPERTIES
            if key in event["properties"]
        }
        for event in telemetry_events
        if event["event_name"] == "vibe.skill.called"
    ]


def test_a_leading_name_is_a_command_and_a_later_one_a_mention() -> None:
    skills = [
        SkillSummary(name="code-review", description="", prompt=""),
        SkillSummary(
            name="deploy",
            description="",
            prompt="",
            source="registry",
            registry=RegistryRefView(skill_id="id-deploy", version=2),
        ),
    ]

    calls = skill_calls(
        "/code-review then /deploy it",
        [("code-review", "body"), ("deploy", "body")],
        skills,
    )

    assert [call.properties() for call in calls] == [
        {"trigger": "command", "skill_source": "local"},
        {"trigger": "mention", "skill_source": "registry", "skill_id": "id-deploy"},
    ]


def test_a_skill_a_mentioned_plugin_chose_is_not_called_by_name() -> None:
    skills = [SkillSummary(name="design:review", description="", prompt="")]

    assert skill_calls("check this", [("design:review", "body")], skills) == ()


def test_an_input_reports_its_plugin_mentions_then_its_skill_calls() -> None:
    mention = PluginMentionReport(
        input_kind="turn",
        mentioned=1,
        dropped=0,
        hinted=0,
        builtin=0,
        skills_loaded=0,
        message_id=None,
    )
    call = SkillCall(
        name="review", trigger="command", source=SkillSource.BUILTIN, skill_id=None
    )

    report = InputReport(plugin_mention=mention, skill_calls=(call, call))

    assert [name for name, _properties in report.events()] == [
        "vibe.plugin_mention.resolved",
        "vibe.skill.called",
        "vibe.skill.called",
    ]
    assert InputReport().events() == []


def _local(name: str, trigger: Literal["command", "mention"]) -> SkillCall:
    return SkillCall(
        name=name, trigger=trigger, source=SkillSource.LOCAL, skill_id=None
    )


def test_a_rewritten_queued_message_reports_only_the_skills_it_adds() -> None:
    queued = QueuedSkillCalls()
    review, lint = _local("review", "command"), _local("lint", "mention")

    first = queued.added(InputReport(skill_calls=(review,)), item="q-1")
    merged = InputReport(skill_calls=(review, lint))
    rewrite = queued.added(merged, item="q-2", rewrites="q-1")
    again = queued.added(merged, item="q-2", rewrites="q-2")

    assert first.skill_calls == (review,)
    assert rewrite.skill_calls == (lint,)
    assert again.skill_calls == ()


def test_a_rewrite_follows_each_skill_by_name_however_the_text_runs_it() -> None:
    queued = QueuedSkillCalls()
    queued.added(InputReport(skill_calls=(_local("review", "command"),)), item="q-1")

    replaced = queued.added(
        InputReport(skill_calls=(_local("lint", "command"),)),
        item="q-1",
        rewrites="q-1",
    )
    edited = queued.added(
        InputReport(
            skill_calls=(_local("review", "mention"), _local("lint", "command"))
        ),
        item="q-1",
        rewrites="q-1",
    )

    assert replaced.skill_calls == (_local("lint", "command"),)
    assert edited.skill_calls == ()


def test_a_queued_message_without_an_item_id_keeps_its_calls() -> None:
    report = InputReport(skill_calls=(_local("review", "command"),))

    assert QueuedSkillCalls().added(report, item=None) == report


@pytest.mark.asyncio
async def test_a_turn_reports_each_skill_its_message_runs_by_name(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    telemetry_events: list[dict[str, Any]],
) -> None:
    """Prepare a workspace skill.

    Do start a turn running it by its leading ``/name``, one mentioning it,
    and one that names no skill.

    Assert one command and one mention, by source and never by name.
    """
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    session = _RecordingSession()
    adapter = await _skill_adapter(tmp_path, session, process_services=process_services)

    for text in ("/code-review this diff", "and run /code-review again", "plain"):
        await adapter.start_turn(
            TurnStartParams(
                session_id=session.session_id, message=[TextContentBlock(text=text)]
            )
        )

    assert _called(telemetry_events) == [
        {"trigger": "command", "skill_source": "local"},
        {"trigger": "mention", "skill_source": "local"},
    ]


@pytest.mark.asyncio
async def test_a_replayed_turn_reports_its_skill_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    telemetry_events: list[dict[str, Any]],
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    session = _RecordingSession()
    adapter = await _skill_adapter(tmp_path, session, process_services=process_services)
    start = TurnStartParams(
        idempotency_key="start-1",
        session_id=session.session_id,
        message=[TextContentBlock(text="/code-review")],
    )

    await adapter.start_turn(start)
    await adapter.start_turn(start)

    assert len(_called(telemetry_events)) == 1


@pytest.mark.asyncio
async def test_a_queued_message_reports_the_skill_it_runs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    telemetry_events: list[dict[str, Any]],
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    session = _RecordingSession()
    adapter = await _skill_adapter(tmp_path, session, process_services=process_services)

    await adapter.enqueue_turn(
        TurnEnqueueParams(
            session_id=session.session_id,
            entries=[
                TurnUserInputEntry(
                    entry_id="entry-1",
                    content=[SessionTextContentBlock(text="/code-review")],
                )
            ],
        )
    )

    assert _called(telemetry_events) == [
        {"trigger": "command", "skill_source": "local"}
    ]


@pytest.mark.asyncio
async def test_a_skill_a_mentioned_plugin_loads_is_the_mention_s_alone(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    telemetry_events: list[dict[str, Any]],
) -> None:
    """A one-skill plugin's skill rides the message, but no ``/name`` ran it:
    ``vibe.plugin_mention.resolved`` counts it, ``vibe.skill.called`` does not.
    """
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    _write_plugin(tmp_path, "design", {"review": "Review a design."})
    session = _RecordingSession()
    adapter = await _skill_adapter(tmp_path, session, process_services=process_services)

    await adapter.start_turn(
        TurnStartParams(
            session_id=session.session_id,
            message=[TextContentBlock(text="check this")],
            user_display_content=_mention_display("design"),
        )
    )

    names = [event["event_name"] for event in telemetry_events]
    assert names.count("vibe.plugin_mention.resolved") == 1
    assert _called(telemetry_events) == []


def _queued(text: str) -> list[TurnInputEntry]:
    return [
        TurnUserInputEntry(
            entry_id="entry-1", content=[SessionTextContentBlock(text=text)]
        )
    ]


@pytest.mark.asyncio
async def test_a_queued_message_rewritten_reports_each_skill_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    telemetry_events: list[dict[str, Any]],
) -> None:
    """Prepare two workspace skills.

    Do queue ``/code-review``, merge a ``/lint`` prompt into it as the CLI
    does, merge once more, then save an edit of the same text.

    Assert ``code-review`` and ``lint`` reported once each.
    """
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    _write_workspace_skill(tmp_path, "lint", "Lint the diff.")
    session = _RecordingSession()
    adapter = await _skill_adapter(tmp_path, session, process_services=process_services)
    merged = "/code-review this\n\n/lint it"

    await adapter.enqueue_turn(
        TurnEnqueueParams(
            idempotency_key="enqueue-1",
            session_id=session.session_id,
            entries=_queued("/code-review this"),
        )
    )
    for key in ("replace-1", "replace-2"):
        await adapter.replace_queued_turn(
            TurnQueueReplaceParams(
                idempotency_key=key,
                session_id=session.session_id,
                queue_item_id="queue-1",
                entries=_queued(merged),
            )
        )
    edit_id = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
    await adapter.start_queued_turn_edit(
        TurnQueueEditStartParams(
            session_id=session.session_id, queue_item_id="queue-1", edit_id=edit_id
        )
    )
    await adapter.save_queued_turn_edit(
        TurnQueueEditSaveParams(
            idempotency_key="save-1",
            session_id=session.session_id,
            queue_item_id="queue-1",
            edit_id=edit_id,
            entries=_queued(merged),
        )
    )

    assert _called(telemetry_events) == [
        {"trigger": "command", "skill_source": "local"},
        {"trigger": "mention", "skill_source": "local"},
    ]


@pytest.mark.asyncio
async def test_a_queued_message_replaced_by_another_skill_reports_both(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    telemetry_events: list[dict[str, Any]],
) -> None:
    """Prepare two workspace skills of the same source.

    Do queue ``/code-review``, then replace the message with ``/lint``.

    Assert ``lint`` reported too, though both skills run as local commands.
    """
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    _write_workspace_skill(tmp_path, "lint", "Lint the diff.")
    session = _RecordingSession()
    adapter = await _skill_adapter(tmp_path, session, process_services=process_services)

    await adapter.enqueue_turn(
        TurnEnqueueParams(
            idempotency_key="enqueue-1",
            session_id=session.session_id,
            entries=_queued("/code-review this"),
        )
    )
    await adapter.replace_queued_turn(
        TurnQueueReplaceParams(
            idempotency_key="replace-1",
            session_id=session.session_id,
            queue_item_id="queue-1",
            entries=_queued("/lint it"),
        )
    )

    assert _called(telemetry_events) == [
        {"trigger": "command", "skill_source": "local"},
        {"trigger": "command", "skill_source": "local"},
    ]
