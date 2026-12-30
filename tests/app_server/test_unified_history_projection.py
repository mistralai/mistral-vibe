"""Public effect entries projected from the runtime's settled tool records."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from mistralai_vibe_local_harness.vibe._session_api_entries import convert_history_entry
from mistralai_vibe_local_harness.vibe._session_api_state import HistoryIndex
from vibe.app_server import _unified_history_projection
from vibe.app_server._patch import apply_json_patch, make_json_patch
from vibe.app_server._session_api_projection import ApiHistoryProjection
from vibe.app_server._session_projection import HistoryProjections
from vibe.app_server._unified_history_projection import (
    project_callback_entry,
    project_raw_history_entry,
    validate_callback_entry,
)
from vibe.app_server.models import (
    ApprovalCallbackDetail,
    ApprovalDecisionType,
    CompletedEffectState,
    FailedEffectState,
    GrantScope,
    GrantScopeKind,
    PublicCallbackEntry,
    PublicEffectEntry,
    PublicHistoryEntry,
    PublicNoticeEntry,
    UnreadableEntryNoticeDetail,
    validate_history_entry,
)
from vibe.permissions import PathGrantScope, PermissionScope, RequiredPermission
from vibe.utils.tool_presentation import ToolEffectKind

OUTPUT = "first line\nsecond line"


def _connector_effect(state: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "effect",
        "id": "effect-1",
        "sessionId": "session-1",
        "turnId": "turn-1",
        "createdAt": 1,
        "updatedAt": 2,
        "generationStatus": "completed",
        "relatedEntryId": None,
        "inputEntryId": None,
        "title": "connector_linear.list_issues",
        "detail": {
            "kind": "tool",
            "toolName": "connector_linear.list_issues",
            "input": {"team": "VIB"},
            "display": {
                "summary": "connector_linear.list_issues",
                "message": "connector_linear.list_issues",
                "statusText": "Running connector_linear.list_issues",
            },
        },
        "state": state,
    }


def _output() -> dict[str, Any]:
    return {
        "type": "success",
        "content": [{"type": "text", "text": OUTPUT}],
        "structured_content": {"rows": 2},
    }


def _project(state: dict[str, Any]) -> PublicEffectEntry:
    (entry,) = project_raw_history_entry(
        _connector_effect(state), (Path("/work"),), session_id="session-1"
    )
    assert isinstance(entry, PublicEffectEntry)
    return entry


_SETTLED_STATES = [
    {
        "status": "completed",
        "output": _output(),
        "display": {"success": True, "message": "done"},
    },
    {
        "status": "failed",
        "error": {"code": "tool_failed", "message": "boom"},
        "output": {**_output(), "type": "failure"},
        "display": {"success": False, "message": "boom"},
    },
]


@pytest.mark.parametrize("state", _SETTLED_STATES, ids=["completed", "failed"])
def test_a_settled_record_without_output_text_shows_its_content_text(
    state: dict[str, Any],
) -> None:
    """*Prepare*: A settled tool record that keeps its text only in output.content.
    *Do*: Project it.
    *Assert*: Clients get that text as outputText, and the structured output
        the rich views read is kept.
    """
    # Do
    entry = _project(state)

    # Assert
    assert isinstance(entry.state, CompletedEffectState | FailedEffectState)
    assert entry.state.output_text == OUTPUT
    wire = entry.model_dump(mode="json", by_alias=True)["state"]
    assert wire["outputText"] == OUTPUT
    assert wire["output"]["structured_content"] == {"rows": 2}


def test_a_record_saved_with_its_output_text_keeps_it() -> None:
    """*Prepare*: A completed record saved with its outputText.
    *Do*: Project it.
    *Assert*: The saved outputText is what clients get.
    """
    # Do
    entry = _project({
        "status": "completed",
        "output": _output(),
        "outputText": "saved text",
        "display": {"success": True, "message": "done"},
    })

    # Assert
    assert isinstance(entry.state, CompletedEffectState)
    assert entry.state.output_text == "saved text"


@pytest.mark.parametrize("state", _SETTLED_STATES, ids=["completed", "failed"])
def test_a_session_api_client_gets_the_content_text_as_output_text(
    state: dict[str, Any],
) -> None:
    """*Prepare*: A settled tool record without outputText, as Session API
        history entries.
    *Do*: Project them as a Session API read does.
    *Assert*: The effect's outputText is its content text.
    """
    # Prepare
    entries = convert_history_entry(_connector_effect(state), HistoryIndex(), {})
    projection = ApiHistoryProjection("session-1", [Path("/work")])

    # Do
    (entry,) = projection.reset(entries)

    # Assert
    wire = entry.model_dump(mode="json", by_alias=True)["state"]
    assert wire["status"] == state["status"]
    assert wire["outputText"] == OUTPUT


def _agent_result(entry_id: str, outcome: str) -> dict[str, Any]:
    return {
        "type": "agent_result",
        "id": entry_id,
        "sessionId": "session-1",
        "turnId": None,
        "createdAt": 1,
        "updatedAt": 1,
        "generationStatus": "completed",
        "relatedEntryId": None,
        "agentPath": "/root/qa",
        "childSessionId": "child-0123",
        "outcome": outcome,
        "message": "boom",
        "output": None,
    }


def test_a_subagent_result_with_an_outcome_added_later_does_not_fail_the_read() -> None:
    """*Prepare*: A raw history holding a known subagent failure, then a result
        whose outcome this build does not know.
    *Do*: Project the history as a session read does.
    *Assert*: The failure shows and the unknown result shows nothing.
    """
    history = HistoryProjections().project(
        [_agent_result("result-1", "failed"), _agent_result("result-2", "paused")],
        (),
        session_id="session-1",
    )

    assert [(entry.type, entry.id) for entry in history] == [
        ("agent_result", "result-1")
    ]


def _question_callback(request: object) -> dict[str, Any]:
    return {
        "type": "callback",
        "id": "user-input-1",
        "callbackId": "user-input-1",
        "sessionId": "session-1",
        "turnId": "turn-1",
        "createdAt": 1,
        "updatedAt": 2,
        "generationStatus": "in_progress",
        "relatedEntryId": None,
        "inputEntryId": None,
        "title": "User input required",
        "detail": {"kind": "user_input", "request": request},
        "state": {"status": "open"},
    }


@pytest.mark.parametrize(
    "read", [validate_callback_entry, lambda raw: project_callback_entry(raw, [])]
)
def test_a_callback_whose_request_cannot_be_read_is_left_out(
    read: Callable[[object], PublicCallbackEntry | None],
) -> None:
    """*Prepare*: Two open questions, one with a request this build reads and
        one whose question has a single option, as an older build or a looser
        schema could have stored it.
    *Do*: Read each as an open callback.
    *Assert*: The first reads, and the second is left out instead of failing
        the read of every open callback.
    """
    # Prepare
    valid = {
        "questions": [
            {"question": "Ok?", "options": [{"label": "Yes"}, {"label": "No"}]}
        ]
    }
    one_option = {"questions": [{"question": "Ok?", "options": [{"label": "Yes"}]}]}

    # Do
    readable = read(_question_callback(valid))
    unreadable = read(_question_callback(one_option))

    # Assert
    assert readable is not None
    assert readable.callback_id == "user-input-1"
    assert unreadable is None


def _shell_approval(
    command: str,
    *,
    tool_name: str = "file_system.bash",
    gate: str | None = None,
    required_permissions: list[RequiredPermission] | None = None,
) -> dict[str, Any]:
    return {
        "type": "callback",
        "id": "approval-1",
        "callbackId": "approval-1",
        "sessionId": "session-1",
        "turnId": "turn-1",
        "createdAt": 1,
        "updatedAt": 1,
        "generationStatus": "in_progress",
        "relatedEntryId": "effect-1",
        "title": f"Approve {tool_name}",
        "detail": {
            "kind": "approval",
            "effect": {
                "kind": "tool",
                "toolName": tool_name,
                "input": {"command": command},
                "display": {"summary": tool_name, "statusText": f"Running {tool_name}"},
            },
            "requiredPermissions": [
                permission.model_dump(mode="json", by_alias=True)
                for permission in required_permissions or []
            ],
            "choices": ["approve", "approve_for_session", "deny"],
            "gate": gate,
            "relatedEntryId": "effect-1",
        },
        "state": {"status": "open"},
    }


@pytest.mark.parametrize(
    "read", [validate_callback_entry, lambda raw: project_callback_entry(raw, [])]
)
def test_a_shell_approval_shows_the_command_that_will_run(
    read: Callable[[object], PublicCallbackEntry | None],
) -> None:
    command = "rg -n --hidden TODO tests docs"

    callback = read(_shell_approval(command))

    assert callback is not None
    assert isinstance(callback.detail, ApprovalCallbackDetail)
    assert callback.detail.effect.display.summary == f"bash: {command}"
    assert callback.detail.effect.display.message == command


def test_a_reattached_bare_bash_approval_keeps_its_tool_grant_subject() -> None:
    command = "rg -n --hidden TODO tests docs"

    callback = validate_callback_entry(_shell_approval(command, tool_name="bash"))

    assert callback is not None
    assert isinstance(callback.detail, ApprovalCallbackDetail)
    assert callback.detail.effect.display.summary == f"bash: {command}"
    assert callback.detail.grant_scopes == {
        ApprovalDecisionType.APPROVE_FOR_SESSION: [
            GrantScope(kind=GrantScopeKind.TOOL, subject="bash")
        ]
    }


def test_a_grep_approval_keeps_its_search_grant_scopes() -> None:
    path = "/srv/data/notes.txt"
    permission = RequiredPermission(
        scope=PermissionScope.OUTSIDE_DIRECTORY,
        invocation_pattern=path,
        session_pattern=path,
        label=path,
        reads_only=True,
    )

    callback = project_callback_entry(
        _shell_approval(
            f"grep -rn TODO {path}", gate="classify", required_permissions=[permission]
        ),
        [],
    )

    assert callback is not None
    assert isinstance(callback.detail, ApprovalCallbackDetail)
    assert callback.detail.effect.tool_name == "grep"
    assert callback.detail.effect.kind is ToolEffectKind.FILE_SEARCH
    assert callback.detail.choices == [
        ApprovalDecisionType.APPROVE,
        ApprovalDecisionType.APPROVE_FOR_SESSION,
        ApprovalDecisionType.DENY,
    ]
    assert callback.detail.path_scope_choices == [PathGrantScope.EXACT]
    assert callback.detail.grant_scopes == {
        ApprovalDecisionType.APPROVE_FOR_SESSION: [
            GrantScope(kind=GrantScopeKind.PATH, subject=path)
        ]
    }


@pytest.mark.parametrize("generation", ["in_progress", "completed"])
def test_an_entry_that_cannot_be_projected_keeps_its_place_and_status(
    generation: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: Two raw entries without an ID whose projection fails.
    *Do*: Project each.
    *Assert*: Each becomes an unreadable notice with an ID of its own and its
        entry's generation status, so a later update of it still applies.
    """

    # Prepare
    def failing(value: object, display_roots: object) -> PublicHistoryEntry:
        raise RuntimeError("a projection bug")

    monkeypatch.setattr(_unified_history_projection, "project_history_entry", failing)
    first = {"type": "effect", "generationStatus": generation}
    second = {**first, "title": "another"}

    # Do
    [one] = project_raw_history_entry(first, [], session_id="session-1")
    [other] = project_raw_history_entry(second, [], session_id="session-1")

    # Assert
    assert isinstance(one, PublicNoticeEntry)
    assert one.detail == UnreadableEntryNoticeDetail(entry_type="effect")
    assert one.generation_status == generation
    assert one.session_id == "session-1"
    assert one.id != other.id
    assert one.id == project_raw_history_entry(first, [], session_id="s")[0].id


def test_an_unreadable_entry_is_reported_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """*Prepare*: An entry whose projection fails, as every read projects it again.
    *Do*: Project it three times.
    *Assert*: It is reported once, grouped by its kind and type, and the same
        ID in another Session is reported too.
    """

    # Prepare
    def failing(value: object, display_roots: object) -> PublicHistoryEntry:
        raise RuntimeError("a projection bug")

    reported: list[list[str] | None] = []
    monkeypatch.setattr(_unified_history_projection, "project_history_entry", failing)
    monkeypatch.setattr(_unified_history_projection, "_REPORTED_UNREADABLE", set())
    monkeypatch.setattr(
        _unified_history_projection,
        "capture_cli_exception",
        lambda exc, *, tags, fingerprint=None: reported.append(fingerprint),
    )

    # Do
    for _ in range(3):
        project_raw_history_entry(
            {"type": "effect", "id": "effect-1"}, [], session_id="session-1"
        )
    project_raw_history_entry(
        {"type": "effect", "id": "effect-1", "sessionId": "session-2"},
        [],
        session_id="session-2",
    )

    # Assert
    assert (
        reported
        == [["history.unreadable", "history_entry", "effect", "RuntimeError"]] * 2
    )


def test_a_live_update_turns_an_unreadable_generating_entry_into_its_entry() -> None:
    """*Prepare*: A generating entry a client holds as an unreadable notice,
        and the same entry once it reads.
    *Do*: Apply the update between them as a client does: a JSON patch on the
        entry it holds, then the entry checked again.
    *Assert*: The client holds the readable entry.
    """
    # Prepare
    [effect] = project_raw_history_entry(
        _connector_effect({"status": "running", "outputText": ""})
        | {"generationStatus": "in_progress"},
        [],
        session_id="session-1",
    )
    notice = PublicNoticeEntry(
        id=effect.id,
        session_id=effect.session_id,
        turn_id=effect.turn_id,
        created_at=effect.created_at,
        updated_at=effect.updated_at,
        generation_status=effect.generation_status,
        level="warning",
        message="This entry could not be shown.",
        detail=UnreadableEntryNoticeDetail(entry_type="effect"),
    )
    held = notice.model_dump(mode="json", by_alias=True)

    # Do
    patch = make_json_patch(held, effect.model_dump(mode="json", by_alias=True))
    updated = validate_history_entry(apply_json_patch(held, patch))

    # Assert
    assert updated == effect


def test_browser_approval_display_shows_domain_instead_of_raw_tool_name() -> None:
    from vibe.app_server._unified_history_projection import (
        approval_call_display,
        with_approval_display,
    )
    from vibe.app_server.models import (
        ApprovalCallbackDetail,
        ApprovalDecisionType,
        GenericEffectDetail,
        OpenCallbackState,
        PublicCallbackEntry,
        PublicEntryGenerationStatus,
    )
    from vibe.permissions import PermissionScope, RequiredPermission

    def _entry(perms: list[RequiredPermission]) -> PublicCallbackEntry:
        return PublicCallbackEntry(
            id="cb-1",
            callback_id="cb-1",
            session_id="session-1",
            turn_id="turn-1",
            created_at=1,
            updated_at=1,
            generation_status=PublicEntryGenerationStatus.COMPLETED,
            title="Approval",
            state=OpenCallbackState(),
            detail=ApprovalCallbackDetail(
                effect=GenericEffectDetail(
                    tool_name="browser.wait_for",
                    input={"condition": "load"},
                    display=approval_call_display("browser.wait_for"),
                ),
                choices=[
                    ApprovalDecisionType.APPROVE,
                    ApprovalDecisionType.APPROVE_FOR_SESSION,
                    ApprovalDecisionType.APPROVE_PERMANENTLY,
                    ApprovalDecisionType.DENY,
                ],
                required_permissions=perms,
            ),
        )

    scoped = with_approval_display(
        _entry([
            RequiredPermission(
                scope=PermissionScope.URL_PATTERN,
                invocation_pattern="https://en.wikipedia.org",
                session_pattern="https://en.wikipedia.org",
                label="using browser on https://en.wikipedia.org",
                literal=True,
            )
        ])
    )
    assert isinstance(scoped.detail, ApprovalCallbackDetail)
    assert (
        scoped.detail.effect.display.summary
        == "Use Browser on https://en.wikipedia.org"
    )

    unscoped = with_approval_display(_entry([]))
    assert isinstance(unscoped.detail, ApprovalCallbackDetail)
    assert unscoped.detail.effect.display.summary == "Use Browser"
