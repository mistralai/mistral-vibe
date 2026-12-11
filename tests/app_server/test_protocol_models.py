"""Tests for the live app-server wire models."""

from __future__ import annotations

from copy import deepcopy
from uuid import UUID

from pydantic import ValidationError
import pytest

from vibe.app_server._model import validate_wire
from vibe.app_server._session_peers import RenameSessionArgs
from vibe.app_server.models import (
    IdleSessionStatus,
    MCPSourceSummary,
    PublicError,
    PublicQueuedTurn,
    PublicRetryCategory,
    PublicRetryState,
    PublicSession,
    PublicSessionState,
    PublicTurn,
    PublicTurnQueue,
    PublicTurnQueueEditState,
    PublicTurnStatus,
    TextContentBlock,
    TurnErrorCode,
    validate_history_entry,
)
from vibe.app_server.protocol import (
    SERVER_METHODS,
    AgentConfig,
    AppServerResponseError,
    CallbackResult,
    CallbackResultError,
    CallbackResultResponse,
    EventWatermarkResponse,
    FeedbackShouldShowResponse,
    InitializeParams,
    InvalidParamsData,
    InvalidParamsIssue,
    LoopsCreateParams,
    LoopsUpdateParams,
    MessageAnnotations,
    PageRequest,
    ProtocolError,
    ProtocolErrorCode,
    PublicSubscription,
    SessionContinueResponse,
    SessionEmbeddedResourceContentBlock,
    SessionForkResponse,
    SessionHistoryListParams,
    SessionImageContentBlock,
    SessionPeerRenameParams,
    SessionReadResponse,
    SessionResourceLinkContentBlock,
    SessionResumeParams,
    SessionResumeResponse,
    SessionShellCommandResponse,
    SessionStartParams,
    SessionStartResponse,
    SessionTextContentBlock,
    SubscriptionsListResponse,
    SubscriptionsSetParams,
    SubscriptionsUpdatedParams,
    TurnContextInputEntry,
    TurnEnqueueParams,
    TurnEnqueueResponse,
    TurnInterruptResponse,
    TurnQueueEditAbandonParams,
    TurnQueueEditAbandonResponse,
    TurnQueueEditCancelParams,
    TurnQueueEditCancelResponse,
    TurnQueueEditSaveParams,
    TurnQueueEditSaveResponse,
    TurnQueueEditStartParams,
    TurnQueueEditStartResponse,
    TurnQueueReadResponse,
    TurnQueueRemoveParams,
    TurnQueueRemoveResponse,
    TurnQueueReplaceParams,
    TurnQueueReplaceResponse,
    TurnQueueResumeResponse,
    TurnQueueSteerParams,
    TurnQueueSteerResponse,
    TurnQueueUpdatedParams,
    TurnStartResponse,
    TurnSteerParams,
    TurnSteerResponse,
    TurnUserInputEntry,
)


@pytest.mark.parametrize("method", ["tools/list", "stats/read", "diagnostics/list"])
def test_retired_methods_are_not_advertised(method: str) -> None:
    assert method not in SERVER_METHODS


from vibe.user_content import UserDisplayContent


def _turn_queue() -> PublicTurnQueue:
    return PublicTurnQueue(
        items=[
            PublicQueuedTurn(
                id="queue-1",
                created_at=10,
                entries=[
                    TurnUserInputEntry(
                        entry_id="user-2",
                        content=[SessionTextContentBlock(text="next prompt")],
                    )
                ],
            )
        ],
        paused=True,
    )


def test_public_protocol_has_no_session_mcp_methods() -> None:
    assert not [
        method for method in SERVER_METHODS if method.startswith("session/mcp/")
    ]


def test_wire_models_serialize_camel_case_and_reject_snake_case_wire_keys() -> None:
    params = SessionHistoryListParams.model_validate({
        "sessionId": "session-1",
        "page": {"cursor": "entry-1", "limit": 10, "direction": "backward"},
    })

    assert params.model_dump(mode="json") == {
        "sessionId": "session-1",
        "turnId": None,
        "page": {"cursor": "entry-1", "limit": 10, "direction": "backward"},
    }

    with pytest.raises(ValidationError):
        validate_wire(SessionHistoryListParams, {"session_id": "session-1"})


def test_feedback_response_serializes_cooldown_and_accepts_legacy_shape() -> None:
    response = FeedbackShouldShowResponse(show=True, snooze_duration_seconds=604_800)

    assert response.model_dump(mode="json") == {
        "show": True,
        "snoozeDurationSeconds": 604_800,
    }
    assert (
        validate_wire(
            FeedbackShouldShowResponse, {"show": True}
        ).snooze_duration_seconds
        is None
    )


@pytest.mark.parametrize(
    ("status", "code", "retryable"),
    [
        (PublicTurnStatus.FAILED, TurnErrorCode.BACKEND_ERROR, True),
        (PublicTurnStatus.FAILED, TurnErrorCode.RATE_LIMIT, True),
        (PublicTurnStatus.FAILED, TurnErrorCode.RESPONSE_TOO_LONG, True),
        (PublicTurnStatus.FAILED, TurnErrorCode.INCOMPLETE_STREAM, True),
        (PublicTurnStatus.FAILED, TurnErrorCode.CONTEXT_TOO_LONG, False),
        (PublicTurnStatus.FAILED, TurnErrorCode.INVALID_API_KEY, False),
        (PublicTurnStatus.FAILED, None, False),
        (PublicTurnStatus.INTERRUPTED, None, True),
        (PublicTurnStatus.COMPLETED, None, False),
        (PublicTurnStatus.IN_PROGRESS, None, False),
    ],
)
def test_public_turn_is_retryable_from_its_status_and_error_code(
    status: PublicTurnStatus, code: TurnErrorCode | None, retryable: bool
) -> None:
    error = PublicError(message="failed", code=code) if code else None

    turn = PublicTurn(
        id="turn-1", session_id="session-1", status=status, started_at=1, error=error
    )
    from_wire = validate_wire(
        PublicTurn, {**turn.model_dump(mode="json"), "retryable": not retryable}
    )

    assert turn.retryable is retryable
    assert turn.model_dump(mode="json")["retryable"] is retryable
    assert from_wire.retryable is retryable


def test_public_session_state_carries_optional_retry_state() -> None:
    session = PublicSession(
        id="session-1", status=IdleSessionStatus(), created_at=1, updated_at=1
    )

    idle = PublicSessionState(event_id=0, session=session)
    retrying = PublicSessionState(
        event_id=1,
        session=session,
        retrying=PublicRetryState(
            turn_id="turn-1",
            category=PublicRetryCategory.RATE_LIMITED,
            detail="HTTP 429",
        ),
    )

    assert idle.model_dump(mode="json")["retrying"] is None
    assert retrying.model_dump(mode="json")["retrying"] == {
        "turnId": "turn-1",
        "category": "rate_limited",
        "detail": "HTTP 429",
        "retryAt": None,
        "retryAttempt": None,
    }


def test_public_session_state_carries_optional_runtime_quiescence() -> None:
    session = PublicSession(
        id="session-1", status=IdleSessionStatus(), created_at=1, updated_at=1
    )

    unknown = PublicSessionState(event_id=0, session=session)
    pending = PublicSessionState(event_id=1, session=session, is_quiescent=False)

    assert unknown.model_dump(mode="json")["isQuiescent"] is None
    assert pending.model_dump(mode="json")["isQuiescent"] is False


def test_public_session_harness_field_defaults_to_none() -> None:
    session = PublicSession(
        id="session-1", status=IdleSessionStatus(), created_at=1, updated_at=1
    )

    assert session.harness is None
    assert session.model_dump(mode="json")["harness"] is None


def test_public_session_says_only_a_missing_folder_is_missing() -> None:
    bare = PublicSession(
        id="session-1", status=IdleSessionStatus(), created_at=1, updated_at=1
    )
    gone = bare.model_copy(update={"cwd_missing": True})

    assert "cwdMissing" not in bare.model_dump(mode="json", by_alias=True)
    assert gone.model_dump(mode="json", by_alias=True)["cwdMissing"] is True


def test_public_session_leaves_out_an_unknown_repository_root() -> None:
    bare = PublicSession(
        id="session-1", status=IdleSessionStatus(), created_at=1, updated_at=1
    )
    grouped = bare.model_copy(update={"repository_root": "/work/repository"})

    assert "repositoryRoot" not in bare.model_dump(mode="json", by_alias=True)
    assert grouped.model_dump(mode="json", by_alias=True)["repositoryRoot"] == (
        "/work/repository"
    )
    assert (
        PublicSession.model_validate(
            bare.model_dump(mode="json", by_alias=True)
        ).repository_root
        is None
    )


def test_public_session_serializes_nullable_bumped_at() -> None:
    session = PublicSession(
        id="session-1",
        status=IdleSessionStatus(),
        created_at=1,
        updated_at=1,
        bumped_at=42,
    )

    assert session.model_dump(mode="json")["bumpedAt"] == 42


def test_public_session_without_bumped_at_ranks_by_created_at() -> None:
    session = PublicSession(
        id="session-1", status=IdleSessionStatus(), created_at=7, updated_at=99
    )

    assert session.model_dump(mode="json")["bumpedAt"] == 7


@pytest.mark.parametrize("harness", ["legacy", "unified"])
def test_public_session_harness_field_accepts_provenance(harness: str) -> None:
    session = PublicSession(
        id="session-1",
        status=IdleSessionStatus(),
        created_at=1,
        updated_at=1,
        harness=harness,  # type: ignore[arg-type]
    )

    assert session.harness == harness
    assert session.model_dump(mode="json")["harness"] == harness


def test_public_session_harness_field_rejects_unknown_value() -> None:
    with pytest.raises(ValidationError):
        PublicSession(
            id="session-1",
            status=IdleSessionStatus(),
            created_at=1,
            updated_at=1,
            harness="other",  # type: ignore[arg-type]
        )


def test_agent_config_carries_app_server_and_vibe_launch_fields() -> None:
    config = AgentConfig.model_validate({
        "completion": {"type": "mistral", "model": "mistral-large-latest"},
        "sandbox": {"type": "managed", "networkAccess": False},
        "instructions": "Use the project conventions.",
        "workdir": "/workspace",
        "workspaceRoots": ["/workspace", "/shared"],
        "agent": "reviewer",
        "approvalPolicy": "ask",
        "tools": [
            {
                "name": "select_customer",
                "description": "Ask the client to select a customer.",
                "inputSchema": {"type": "object"},
                "outputSchema": {"type": "object"},
            }
        ],
        "hooks": [{"type": "before_tool", "name": "guard"}],
    })

    assert config.completion is not None
    assert config.completion.model == "mistral-large-latest"
    assert config.workdir == "/workspace"
    assert config.workspace_roots == ["/workspace", "/shared"]
    assert (config.agent, config.approval_policy) == ("reviewer", "ask")
    assert config.tools[0].input_schema == {"type": "object"}


@pytest.mark.parametrize("project", [{"kind": "local"}, {"kind": "cloud", "id": ""}])
def test_session_start_rejects_a_project_stamp_without_a_project(
    project: dict[str, str],
) -> None:
    with pytest.raises(ValidationError):
        validate_wire(SessionStartParams, {"project": project})


def test_session_start_takes_no_project() -> None:
    params = validate_wire(SessionStartParams, {"project": {"kind": "none"}})

    assert params.project is not None
    assert params.project.kind == "none"


def test_a_session_start_without_a_project_refuses_a_worktree() -> None:
    with pytest.raises(ValidationError):
        validate_wire(
            SessionStartParams,
            {
                "project": {"kind": "none"},
                "agentConfig": {"worktree": {"kind": "auto"}},
            },
        )


def test_session_start_wraps_vibe_configuration_in_agent_config() -> None:
    params = SessionStartParams(
        agent_config=AgentConfig(cwd="/workspace", headless=True), history_limit=100
    )

    assert params.model_dump(mode="json") == {
        "agentConfig": {
            "completion": None,
            "sandbox": None,
            "instructions": "",
            "workdir": None,
            "tools": [],
            "hooks": [],
            "cwd": "/workspace",
            "workspaceRoots": [],
            "accessRoots": [],
            "worktree": None,
            "agent": None,
            "approvalPolicy": None,
            "autoApprove": False,
            "enabledTools": None,
            "disabledTools": [],
            "maxTurns": None,
            "maxPrice": None,
            "maxSessionTokens": None,
            "headless": True,
            "todoPlan": True,
            "trustWorkspace": False,
            "mcpServers": [],
            "terminalKey": None,
            "systemPrompt": None,
        },
        "historyLimit": 100,
        "idempotencyKey": None,
        "project": None,
        "kind": "normal",
        "title": None,
        "model": None,
        "reasoningEffort": None,
        "sessionOnly": False,
        "firstTurn": None,
        "startedBySessionId": None,
        "spawnedBySessionId": None,
    }


def test_session_start_keeps_a_session_id_in_its_canonical_form() -> None:
    params = SessionStartParams.model_validate({
        "sessionId": "0B6C3F9E-2D4A-4E8B-9C1F-5A7D3E2B1C0A"
    })

    assert params.model_dump(mode="json")["sessionId"] == (
        "0b6c3f9e-2d4a-4e8b-9c1f-5a7d3e2b1c0a"
    )


@pytest.mark.parametrize(
    "session_id",
    [
        "my-session",
        "{0b6c3f9e-2d4a-4e8b-9c1f-5a7d3e2b1c0a}",
        "0b6c3f9e2d4a4e8b9c1f5a7d3e2b1c0a",
        "urn:uuid:0b6c3f9e-2d4a-4e8b-9c1f-5a7d3e2b1c0a",
        "0b6c3f9e2d4a4e8b9c1f5a7d3e2b1c0a----",
        "{{0b6c3f9e2d4a4e8b9c1f5a7d3e2b1c0a}}",
        "urn:0b6c3f9e2d4a4e8b9c1f5a7d3e2b1c0a",
    ],
)
def test_session_start_refuses_a_session_id_that_is_not_a_hyphenated_uuid(
    session_id: str,
) -> None:
    with pytest.raises(ValidationError, match="sessionId must be a hyphenated UUID"):
        SessionStartParams.model_validate({"sessionId": session_id})


@pytest.mark.parametrize(
    ("given", "resumed"),
    [
        (
            "0B6C3F9E-2D4A-4E8B-9C1F-5A7D3E2B1C0A",
            "0b6c3f9e-2d4a-4e8b-9c1f-5a7d3e2b1c0a",
        ),
        ("0B6C3F9E", "0B6C3F9E"),
        ("legacy-Session-ID", "legacy-Session-ID"),
        (
            "0B6C3F9E2D4A4E8B9C1F5A7D3E2B1C0A----",
            "0B6C3F9E2D4A4E8B9C1F5A7D3E2B1C0A----",
        ),
    ],
)
def test_session_resume_lowercases_only_a_full_uuid(given: str, resumed: str) -> None:
    params = SessionResumeParams(session_id=given)

    assert params.session_id == resumed


def test_a_blank_session_system_prompt_is_refused() -> None:
    with pytest.raises(ValidationError, match="system prompt must not be blank"):
        AgentConfig(system_prompt=" \n")


def test_initialize_accepts_the_desktop_entrypoint_off_the_wire() -> None:
    """Vibe Desktop identifies itself here; the value drives analytics attribution."""
    params = validate_wire(
        InitializeParams,
        {
            "clientInfo": {
                "name": "vibe_desktop",
                "title": "Vibe Desktop",
                "version": "1.2.3",
                "entrypoint": "desktop",
            }
        },
    )

    assert params.client_info.entrypoint == "desktop"
    assert params.client_info.name == "vibe_desktop"


def test_initialize_takes_the_client_instance_desktop_reports() -> None:
    params = validate_wire(
        InitializeParams,
        {
            "clientInfo": {"name": "vibe_desktop", "version": "1.2.3"},
            "clientInstance": "/Users/me/Library/Application Support/le-chat-desktop",
        },
    )

    assert params.client_instance == (
        "/Users/me/Library/Application Support/le-chat-desktop"
    )


def test_initialize_takes_the_client_environment_and_folder() -> None:
    params = validate_wire(
        InitializeParams,
        {
            "clientInfo": {"name": "vibe_cli", "version": "1.2.3"},
            "environment": {
                "vars": {"PATH": "/usr/bin", "MISTRAL_API_KEY": "secret"},
                "cwd": "/work/project",
            },
        },
    )

    assert params.environment is not None
    assert params.environment.vars == {"PATH": "/usr/bin", "MISTRAL_API_KEY": "secret"}
    assert params.environment.cwd == "/work/project"
    assert "secret" not in repr(params)


def test_initialize_drops_the_hidden_windows_drive_variables() -> None:
    params = validate_wire(
        InitializeParams,
        {
            "clientInfo": {"name": "vibe_cli", "version": "1.2.3"},
            "environment": {"vars": {"=C:": "C:\\work", "PATH": "C:\\bin"}},
        },
    )

    assert params.environment is not None
    assert params.environment.vars == {"PATH": "C:\\bin"}


@pytest.mark.parametrize(
    "environment",
    [
        pytest.param({"cwd": "relative/folder"}, id="relative-cwd"),
        pytest.param({"vars": {"A=B": "x"}}, id="name-with-equals"),
        pytest.param({"vars": {"": "x"}}, id="empty-name"),
        pytest.param({"vars": {"A": "x\0y"}}, id="nul-in-value"),
    ],
)
def test_initialize_refuses_an_environment_a_process_cannot_take(
    environment: dict[str, object],
) -> None:
    with pytest.raises(ValidationError) as caught:
        validate_wire(
            InitializeParams,
            {
                "clientInfo": {"name": "vibe_cli", "version": "1.2.3"},
                "environment": environment,
            },
        )

    assert "x\0y" not in str(caught.value.errors(include_input=False))


def test_initialize_ignores_capabilities_this_server_does_not_know() -> None:
    """A client may declare a capability ahead of the servers that use it."""
    params = validate_wire(
        InitializeParams,
        {
            "clientInfo": {"name": "vibe_desktop", "version": "1.2.3"},
            "capabilities": {
                "callbackKinds": ["approval"],
                "sessionSpawn": True,
                "aCapabilityFromTheFuture": {"enabled": True},
            },
        },
    )

    assert params.capabilities.callback_kinds == ["approval"]
    assert params.capabilities.session_spawn is True
    assert "aCapabilityFromTheFuture" not in params.capabilities.model_dump(
        by_alias=True
    )
    # Only the extension point is lenient: the handshake itself stays strict.
    with pytest.raises(ValidationError):
        validate_wire(
            InitializeParams,
            {
                "clientInfo": {"name": "vibe_desktop", "version": "1.2.3"},
                "unknownTopLevelField": True,
            },
        )


def test_page_request_uses_canonical_pagination_shape() -> None:
    assert PageRequest(limit=10, direction="forward").model_dump(mode="json") == {
        "cursor": None,
        "limit": 10,
        "direction": "forward",
    }


def test_public_turn_queue_serializes_order_and_turn_link() -> None:
    queue = _turn_queue()
    turn = PublicTurn(
        id="turn-2",
        session_id="session-1",
        status=PublicTurnStatus.IN_PROGRESS,
        started_at=20,
        queue_item_id="queue-1",
    )

    assert queue.model_dump(mode="json") == {
        "items": [
            {
                "id": "queue-1",
                "createdAt": 10,
                "entries": [
                    {
                        "role": "user",
                        "entryId": "user-2",
                        "content": [{"type": "text", "text": "next prompt"}],
                        "annotations": {},
                    }
                ],
            }
        ],
        "paused": True,
        "maxItems": 32,
    }
    assert turn.model_dump(mode="json")["queueItemId"] == "queue-1"


def test_turn_queue_protocol_models_use_camel_case() -> None:
    queue = _turn_queue()
    params = TurnEnqueueParams(
        idempotency_key="enqueue-1",
        session_id="session-1",
        entries=[
            TurnUserInputEntry(
                entry_id="user-2", content=[SessionTextContentBlock(text="next prompt")]
            )
        ],
    )
    replace = TurnQueueReplaceParams(
        idempotency_key="replace-1",
        session_id="session-1",
        queue_item_id="queue-1",
        entries=params.entries,
    )
    edit_id = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
    edit_start = TurnQueueEditStartParams(
        session_id="session-1", queue_item_id="queue-1", edit_id=edit_id
    )
    edit_save = TurnQueueEditSaveParams(
        session_id="session-1",
        queue_item_id="queue-1",
        edit_id=edit_id,
        idempotency_key="save-1",
        entries=params.entries,
    )
    edit_cancel = TurnQueueEditCancelParams(
        session_id="session-1", queue_item_id="queue-1", edit_id=edit_id
    )
    remove = TurnQueueRemoveParams(session_id="session-1", queue_item_id="queue-1")
    notification = TurnQueueUpdatedParams(
        event_id=3, session_id="session-1", emitted_at=30, queue=queue
    )

    assert params.model_dump(mode="json") == {
        "idempotencyKey": "enqueue-1",
        "sessionId": "session-1",
        "entries": [
            {
                "role": "user",
                "entryId": "user-2",
                "content": [{"type": "text", "text": "next prompt"}],
                "annotations": {},
            }
        ],
    }
    assert params.input == params.entries[0].content
    assert replace.model_dump(mode="json") == {
        "idempotencyKey": "replace-1",
        "sessionId": "session-1",
        "entries": params.model_dump(mode="json")["entries"],
        "queueItemId": "queue-1",
    }
    assert edit_start.model_dump(mode="json") == {
        "sessionId": "session-1",
        "queueItemId": "queue-1",
        "editId": str(edit_id),
    }
    assert edit_save.model_dump(mode="json") == {
        "sessionId": "session-1",
        "queueItemId": "queue-1",
        "editId": str(edit_id),
        "idempotencyKey": "save-1",
        "entries": params.model_dump(mode="json")["entries"],
    }
    assert edit_cancel.model_dump(mode="json") == edit_start.model_dump(mode="json")
    assert remove.model_dump(mode="json") == {
        "sessionId": "session-1",
        "queueItemId": "queue-1",
    }
    assert notification.model_dump(mode="json") == {
        "eventId": 3,
        "sessionId": "session-1",
        "emittedAt": 30,
        "queue": queue.model_dump(mode="json"),
    }

    assert (
        TurnEnqueueParams(
            session_id="session-1",
            entries=[
                TurnUserInputEntry(
                    content=[SessionTextContentBlock(text="next prompt")]
                )
            ],
        ).idempotency_key
        is None
    )


def test_queued_turn_edit_save_requires_an_idempotency_key() -> None:
    with pytest.raises(ValidationError):
        validate_wire(
            TurnQueueEditSaveParams,
            {
                "sessionId": "session-1",
                "queueItemId": "queue-1",
                "editId": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
                "entries": [
                    {"role": "user", "content": [{"type": "text", "text": "edited"}]}
                ],
            },
        )


def test_public_turn_queue_exposes_only_the_edited_item_identity() -> None:
    queue = _turn_queue().model_copy(
        update={"editing": PublicTurnQueueEditState(queue_item_id="queue-1")}
    )

    assert queue.model_dump(mode="json")["editing"] == {"queueItemId": "queue-1"}
    assert "editId" not in queue.model_dump_json()


def test_canonical_enqueue_rejects_the_old_vibe_payload() -> None:
    with pytest.raises(ValidationError):
        validate_wire(
            TurnEnqueueParams,
            {
                "sessionId": "session-1",
                "messageEntryId": "user-2",
                "message": [{"type": "text", "text": "next prompt"}],
                "replaceQueueItemId": "queue-1",
            },
        )


def test_canonical_enqueue_accepts_context_user_content_and_annotations() -> None:
    display = UserDisplayContent(
        version="1", host="vibe", content=[{"type": "text", "text": "display text"}]
    )
    params = TurnEnqueueParams(
        session_id="session-1",
        entries=[
            TurnContextInputEntry(
                entry_id="context-1",
                content=[SessionTextContentBlock(text="hidden context")],
            ),
            TurnUserInputEntry(
                entry_id="user-1",
                content=[
                    SessionTextContentBlock(text="visible prompt"),
                    SessionImageContentBlock(
                        uri="data:image/png;base64,aGVsbG8=",
                        media_type="image/png",
                        alt_text="image.png",
                    ),
                    SessionResourceLinkContentBlock(
                        uri="file:///workspace/notes.md", name="notes.md"
                    ),
                    SessionEmbeddedResourceContentBlock(
                        uri="file:///workspace/context.txt",
                        media_type="text/plain",
                        text="attached context",
                    ),
                ],
                annotations=MessageAnnotations.model_validate({
                    "vibe.userDisplayContent": display
                }),
            ),
        ],
    )

    dumped = params.model_dump(mode="json")

    assert [entry["role"] for entry in dumped["entries"]] == ["context", "user"]
    assert [block["type"] for block in dumped["entries"][1]["content"]] == [
        "text",
        "image",
        "resource_link",
        "embedded_resource",
    ]
    assert dumped["entries"][1]["annotations"] == {
        "vibe.userDisplayContent": display.model_dump(mode="json")
    }


def test_turn_steer_preserves_user_display_content() -> None:
    """*Prepare*: Host-owned display metadata for a steered user message.
    *Do*: Serialize the typed `turn/steer` request.
    *Assert*: The display metadata remains in the camel-case wire payload.
    """
    # Prepare
    display = UserDisplayContent(
        version="1", host="code-local", content=[{"type": "text", "text": "display"}]
    )

    # Do
    params = TurnSteerParams(
        session_id="session-1",
        expected_turn_id="turn-1",
        message=[TextContentBlock(text="model input")],
        user_display_content=display,
    )

    # Assert
    assert params.model_dump(mode="json", by_alias=True)["userDisplayContent"] == (
        display.model_dump(mode="json", by_alias=True)
    )


@pytest.mark.parametrize(
    ("input_fields", "expected_input_entry_id"),
    [
        pytest.param({}, None, id="omitted"),
        pytest.param({"inputEntryId": None}, None, id="null"),
        pytest.param({"inputEntryId": "steer-1"}, "steer-1", id="linked"),
    ],
)
def test_public_models_serialize_nullable_input_entry_id(
    input_fields: dict[str, str | None], expected_input_entry_id: str | None
) -> None:
    """*Prepare*: Turn, message, and callback payloads with absent or linked input.
    *Do*: Parse and serialize the public app-server models.
    *Assert*: Missing input IDs become null without mutating the original payloads.
    """
    # Prepare
    turn = {
        "id": "turn-1",
        "sessionId": "session-1",
        "status": "in_progress",
        "startedAt": 1,
        **input_fields,
    }
    entry_base = {
        "sessionId": "session-1",
        "turnId": "turn-1",
        "createdAt": 2,
        "updatedAt": 2,
        "generationStatus": "completed",
        "relatedEntryId": None,
        **input_fields,
    }
    entries = [
        {
            **entry_base,
            "type": "message",
            "id": "assistant-1",
            "role": "assistant",
            "content": [{"type": "text", "text": "Done"}],
            "source": "harness",
        },
        {
            **entry_base,
            "type": "callback",
            "id": "callback-entry-1",
            "callbackId": "callback-1",
            "relatedEntryId": "effect-1",
            "title": "Choose an option",
            "detail": {
                "kind": "user_input",
                "request": {
                    "questions": [
                        {
                            "question": "Continue?",
                            "options": [{"label": "Yes"}, {"label": "No"}],
                        }
                    ]
                },
            },
            "state": {"status": "open"},
        },
    ]
    original_turn = deepcopy(turn)
    original_entries = deepcopy(entries)

    # Do
    parsed_turn = validate_wire(PublicTurn, turn)
    parsed_entries = [validate_history_entry(entry) for entry in entries]
    serialized_turn = parsed_turn.model_dump(mode="json", by_alias=True)
    serialized_entries = [
        entry.model_dump(mode="json", by_alias=True) for entry in parsed_entries
    ]

    # Assert
    assert parsed_turn.input_entry_id == expected_input_entry_id
    assert serialized_turn["inputEntryId"] == expected_input_entry_id
    assert [entry.input_entry_id for entry in parsed_entries] == [
        expected_input_entry_id,
        expected_input_entry_id,
    ]
    assert [entry["inputEntryId"] for entry in serialized_entries] == [
        expected_input_entry_id,
        expected_input_entry_id,
    ]
    assert [entry["relatedEntryId"] for entry in serialized_entries] == [
        None,
        "effect-1",
    ]
    assert turn == original_turn
    assert entries == original_entries


def test_canonical_enqueue_requires_the_user_entry_to_be_last() -> None:
    with pytest.raises(ValidationError, match="final turn input entry"):
        TurnEnqueueParams(
            session_id="session-1",
            entries=[
                TurnUserInputEntry(
                    content=[SessionTextContentBlock(text="visible prompt")]
                ),
                TurnContextInputEntry(
                    content=[SessionTextContentBlock(text="hidden context")]
                ),
            ],
        )


def test_turn_queue_methods_are_advertised() -> None:
    assert {
        "session/turn/enqueue",
        "session/turn/queue/edit/cancel",
        "session/turn/queue/edit/abandon",
        "session/turn/queue/edit/save",
        "session/turn/queue/edit/start",
        "session/turn/queue/read",
        "session/turn/queue/remove",
        "session/turn/queue/replace",
        "session/turn/queue/steer",
        "session/turn/queue/resume",
    }.issubset(SERVER_METHODS)
    assert {
        "turn/enqueue",
        "turn/queue/read",
        "turn/queue/remove",
        "turn/queue/resume",
        "vibe/turn/queue/replace",
    }.isdisjoint(SERVER_METHODS)


def test_background_process_output_method_is_advertised() -> None:
    """*Prepare*: The app-server's public method catalogue.
    *Do*: Inspect the background-process output method.
    *Assert*: Clients can discover the typed output read capability.
    """
    # Prepare
    method = "session/backgroundProcess/output"

    # Do
    is_advertised = method in SERVER_METHODS

    # Assert
    assert is_advertised


def test_turn_queue_abandonment_uses_only_the_edit_identity() -> None:
    """*Prepare*: A queue edit identity belonging to one Session.
    *Do*: Serialize the abandonment request and response.
    *Assert*: The request carries no content and the response is empty.
    """
    # Prepare
    identity = {
        "sessionId": "session-1",
        "queueItemId": "queue-1",
        "editId": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
    }

    # Do
    params = TurnQueueEditAbandonParams.model_validate(identity)
    response = TurnQueueEditAbandonResponse()

    # Assert
    assert params.model_dump(mode="json") == identity
    assert response.model_dump(mode="json") == {}


def test_turn_queue_command_results_are_minimal() -> None:
    assert TurnEnqueueResponse(queue_item_id="queue-1").model_dump(mode="json") == {
        "queueItemId": "queue-1"
    }
    assert TurnQueueReplaceResponse(queue_item_id="queue-1").model_dump(
        mode="json"
    ) == {"queueItemId": "queue-1"}
    assert TurnQueueEditStartResponse(queue_item_id="queue-1").model_dump(
        mode="json"
    ) == {"queueItemId": "queue-1"}
    assert TurnQueueEditSaveResponse(queue_item_id="queue-1").model_dump(
        mode="json"
    ) == {"queueItemId": "queue-1"}
    assert TurnQueueEditCancelResponse().model_dump(mode="json") == {}
    assert TurnQueueReadResponse(queue=_turn_queue()).model_dump(mode="json") == {
        "queue": _turn_queue().model_dump(mode="json")
    }
    assert TurnQueueRemoveResponse().model_dump(mode="json") == {}
    assert TurnQueueResumeResponse().model_dump(mode="json") == {}
    assert TurnQueueSteerParams(
        session_id="session-1", queue_item_id="queue-1", expected_turn_id="turn-1"
    ).model_dump(mode="json") == {
        "sessionId": "session-1",
        "queueItemId": "queue-1",
        "expectedTurnId": "turn-1",
    }
    assert TurnQueueSteerResponse(
        queue_item_id="queue-1", turn_id="turn-1", last_event_id=7
    ).model_dump(mode="json") == {
        "queueItemId": "queue-1",
        "turnId": "turn-1",
        "lastEventId": 7,
    }


@pytest.mark.parametrize(
    "response_type",
    [
        SessionStartResponse,
        SessionReadResponse,
        SessionResumeResponse,
        SessionContinueResponse,
        SessionForkResponse,
        TurnStartResponse,
        TurnSteerResponse,
        TurnInterruptResponse,
        CallbackResultResponse,
    ],
)
def test_event_watermark_responses_share_a_base(
    response_type: type[EventWatermarkResponse],
) -> None:
    assert issubclass(response_type, EventWatermarkResponse)


def test_event_watermark_defaults_and_shell_requires_an_event_id() -> None:
    assert TurnSteerResponse().model_dump(mode="json") == {
        "lastEventId": 0,
        "accepted": True,
    }

    with pytest.raises(ValidationError):
        validate_wire(SessionShellCommandResponse, {"accepted": True})


def test_callback_result_accepts_rfc_output_or_error_shapes() -> None:
    assert CallbackResult.model_validate({
        "callbackId": "callback-1",
        "output": {"approved": True},
    }).model_dump(mode="json") == {
        "callbackId": "callback-1",
        "output": {"approved": True},
        "error": None,
    }
    assert CallbackResult(
        callback_id="callback-1",
        error=CallbackResultError(
            message="Client tool is unavailable",
            code="client_unavailable",
            details={"retryable": False},
        ),
    ).model_dump(mode="json") == {
        "callbackId": "callback-1",
        "output": None,
        "error": {
            "message": "Client tool is unavailable",
            "code": "client_unavailable",
            "details": {"retryable": False},
        },
    }

    assert CallbackResult(callback_id="callback-1").model_dump(mode="json") == {
        "callbackId": "callback-1",
        "output": None,
        "error": None,
    }


def test_an_mcp_source_names_its_owning_plugin_without_breaking_older_clients() -> None:
    configured = validate_wire(
        MCPSourceSummary,
        {
            "name": "linear",
            "kind": "server",
            "transport": "http",
            "status": "connected",
        },
    )
    owned = validate_wire(
        MCPSourceSummary,
        {
            "name": "figma",
            "kind": "server",
            "transport": "http",
            "status": "needs_auth",
            "pluginName": "figma",
        },
    )

    assert configured.plugin_name is None
    assert owned.plugin_name == "figma"
    assert owned.model_dump(mode="json")["pluginName"] == "figma"

    with pytest.raises(ValidationError):
        validate_wire(
            MCPSourceSummary,
            {
                "name": "figma",
                "kind": "server",
                "transport": "http",
                "status": "needs_auth",
                "plugin_name": "figma",
            },
        )


def test_response_error_message_surfaces_invalid_params_detail() -> None:
    """A validation rejection must name the offending field and reason.

    The generic ``"Invalid request parameters"`` string on its own hides the
    only useful part of the failure, so the rendered message folds in the
    field path and the validator message.
    """
    error = ProtocolError(
        code=ProtocolErrorCode.INVALID_PARAMS,
        message="Invalid request parameters",
        data=InvalidParamsData(
            error_count=1,
            issues=[
                InvalidParamsIssue(
                    path=["agentConfig", "mcpServers", 0, "url"],
                    message="Field required",
                )
            ],
        ).model_dump(mode="json", by_alias=True),
    )

    exc = AppServerResponseError(error)

    text = str(exc)
    assert "Invalid request parameters" in text
    assert "agentConfig.mcpServers.0.url" in text
    assert "Field required" in text
    # The structured detail stays reachable for programmatic handling.
    assert exc.error.code is ProtocolErrorCode.INVALID_PARAMS


def test_response_error_message_lists_every_issue() -> None:
    error = ProtocolError(
        code=ProtocolErrorCode.INVALID_PARAMS,
        message="Invalid request parameters",
        data=InvalidParamsData(
            error_count=2,
            issues=[
                InvalidParamsIssue(path=["sessionId"], message="Field required"),
                InvalidParamsIssue(
                    path=["session_id"], message="Extra inputs are not permitted"
                ),
            ],
        ).model_dump(mode="json", by_alias=True),
    )

    text = str(AppServerResponseError(error))

    assert "sessionId: Field required" in text
    assert "session_id: Extra inputs are not permitted" in text


def test_response_error_message_preserves_plain_errors() -> None:
    """Errors without invalid-params detail keep their original message."""
    error = ProtocolError(code=ProtocolErrorCode.NOT_FOUND, message="No such session")

    assert str(AppServerResponseError(error)) == "No such session"


def test_validate_backend_wire_ignores_unknown_fields() -> None:
    """Reading backend output tolerates fields the client does not know (ADR 0014)."""
    from vibe.app_server._model import validate_backend_wire
    from vibe.app_server.models import TokenUsage

    result = validate_backend_wire(
        TokenUsage,
        {"inputTokens": 1, "outputTokens": 2, "totalTokens": 3, "newHarnessField": 4},
    )

    assert result.input_tokens == 1
    assert result.output_tokens == 2
    assert result.total_tokens == 3
    assert result.cached_input_tokens == 0


def test_validate_backend_wire_respects_model_defaults() -> None:
    from vibe.app_server._model import validate_backend_wire
    from vibe.app_server.models import TokenUsage

    result = validate_backend_wire(TokenUsage, {"inputTokens": 5})

    assert result.input_tokens == 5
    assert result.output_tokens == 0
    assert result.total_tokens == 0


def test_validate_backend_wire_still_rejects_bad_known_fields() -> None:
    """Tolerance is only for unknown fields — real type errors still surface."""
    from vibe.app_server._model import validate_backend_wire
    from vibe.app_server.models import TokenUsage

    with pytest.raises(ValidationError):
        validate_backend_wire(TokenUsage, {"inputTokens": "not-an-int"})


def test_validate_backend_wire_still_requires_fields_without_defaults() -> None:
    """A field the harness dropped that the client needs is a real break."""
    from vibe.app_server._model import ProtocolModel, validate_backend_wire

    class _Needs(ProtocolModel):
        required_value: int

    with pytest.raises(ValidationError):
        validate_backend_wire(_Needs, {"unrelated": 1})


def test_subscription_methods_are_advertised_and_hide_the_ledger() -> None:
    """*Prepare*: A session's subscription as the app-server projects it.
    *Do*: Serialize the list response and the updated notification.
    *Assert*: The methods are advertised, the wire names are camelCase, and
    no ledger reaches the client.
    """
    # Prepare
    subscription = PublicSubscription(
        external_key="github.com/o/r/pull/1",
        enabled=True,
        state="paused",
        pause_reason="budget_exhausted",
    )

    # Do
    listed = SubscriptionsListResponse(
        available=True, subscriptions=[subscription]
    ).model_dump(mode="json", by_alias=True)
    updated = SubscriptionsUpdatedParams(
        event_id=0,
        session_id="s1",
        emitted_at=1,
        available=False,
        subscriptions=[subscription],
    ).model_dump(mode="json", by_alias=True)
    set_params = validate_wire(
        SubscriptionsSetParams,
        {"sessionId": "s1", "externalKey": "github.com/o/r/pull/1", "enabled": False},
    )

    # Assert
    assert {"subscriptions/list", "subscriptions/set"}.issubset(SERVER_METHODS)
    assert listed == {
        "available": True,
        "subscriptions": [
            {
                "externalKey": "github.com/o/r/pull/1",
                "enabled": True,
                "state": "paused",
                "pauseReason": "budget_exhausted",
                "archiveOnMerge": False,
                "enabledBy": None,
                "archiveOnMergeByDefault": False,
            }
        ],
        "autoFixable": [],
    }
    assert updated["available"] is False
    assert "ledger" not in str(updated)
    assert set_params.enabled is False
    assert set_params.archive_on_merge is None


def test_subscription_set_needs_something_to_set() -> None:
    base = {"sessionId": "s1", "externalKey": "github.com/o/r/pull/1"}

    with pytest.raises(ValidationError):
        validate_wire(SubscriptionsSetParams, base)
    archive_only = validate_wire(
        SubscriptionsSetParams, {**base, "archiveOnMerge": True}
    )
    assert archive_only.enabled is None
    assert archive_only.archive_on_merge is True


def test_cumulative_budgets_validate_values_in_every_mode() -> None:
    """*Prepare*: Interactive and headless session configs with cumulative budgets.
    *Do*: Validate zero, interactive, negative, and non-finite budget values.
    *Assert*: Budgets need no headless flag; negative and non-finite values fail.
    """
    # Prepare / Do / Assert
    config = AgentConfig(headless=True, max_session_tokens=0, max_price=0)
    assert config.max_session_tokens == 0
    assert config.max_price == 0
    interactive = AgentConfig(max_session_tokens=10, max_price=1.5)
    assert interactive.max_session_tokens == 10
    assert interactive.max_price == 1.5
    with pytest.raises(ValueError, match="greater than or equal to 0"):
        AgentConfig(max_session_tokens=-1)
    with pytest.raises(ValueError, match="finite number"):
        AgentConfig(max_price=float("nan"))


@pytest.mark.parametrize(
    "schedule", [{"interval": "30s", "cron": "0 9 * * *"}, {}], ids=["both", "neither"]
)
def test_loops_create_takes_exactly_one_schedule(schedule: dict[str, str]) -> None:
    with pytest.raises(ValidationError, match="Exactly one of interval or cron"):
        LoopsCreateParams.model_validate({"sessionId": "s", "prompt": "p", **schedule})


@pytest.mark.parametrize(
    "schedule",
    [
        {"schedule": {"intervalSeconds": None, "cron": "0 9 * * *"}},
        {"interval": "30s"},
        {"cron": "0 9 * * *"},
    ],
)
def test_loops_update_takes_a_typed_or_one_legacy_recurrence(
    schedule: dict[str, object],
) -> None:
    params = LoopsUpdateParams.model_validate({
        "sessionId": "s",
        "loopId": "l",
        "prompt": "p",
        **schedule,
        "expectedPrompt": "old",
        "expectedSchedule": {"intervalSeconds": 30, "cron": None},
    })
    assert params.expected_prompt == "old"
    assert params.expected_schedule is not None
    assert params.expected_schedule.interval_seconds == 30


def test_loops_update_takes_a_legacy_recurrence_without_a_base() -> None:
    params = LoopsUpdateParams.model_validate({
        "sessionId": "s",
        "loopId": "l",
        "prompt": "p",
        "interval": "30s",
    })
    assert (params.interval, params.expected_prompt) == ("30s", None)


@pytest.mark.parametrize("missing", ["schedule", "expectedPrompt", "expectedSchedule"])
def test_loops_update_typed_recurrence_requires_its_base(missing: str) -> None:
    fields: dict[str, object] = {
        "sessionId": "s",
        "loopId": "l",
        "prompt": "p",
        "schedule": {"intervalSeconds": 60, "cron": None},
        "expectedPrompt": "old",
        "expectedSchedule": {"intervalSeconds": 30, "cron": None},
    }
    del fields[missing]
    with pytest.raises(ValidationError, match="expectedSchedule are required"):
        LoopsUpdateParams.model_validate(fields)


def test_loops_update_rejects_both_recurrences() -> None:
    with pytest.raises(ValidationError, match="At most one of interval or cron"):
        LoopsUpdateParams.model_validate({
            "sessionId": "s",
            "loopId": "l",
            "prompt": "p",
            "interval": "30s",
            "cron": "0 9 * * *",
        })


def test_loops_update_requires_the_loop_id() -> None:
    with pytest.raises(ValidationError, match="loopId"):
        LoopsUpdateParams.model_validate({
            "sessionId": "s",
            "interval": "30s",
            "prompt": "p",
        })


def test_loops_create_keeps_an_interval_only_payload_unchanged() -> None:
    params = LoopsCreateParams(session_id="s", interval="30s", prompt="p")

    assert params.model_dump(mode="json", by_alias=True) == {
        "sessionId": "s",
        "interval": "30s",
        "prompt": "p",
    }


# Desktop's UpdateSessionInputSchema (code-server-contract/src/session/types.ts)
# uses String.trim via Zod: ECMA-262 WhiteSpace + LineTerminator, not str.strip.
_JS_TRIM_CHARACTERS = tuple(
    map(
        chr,
        [
            0x0009,
            0x000A,
            0x000B,
            0x000C,
            0x000D,
            0x0020,
            0x00A0,
            0x1680,
            0x2000,
            0x2001,
            0x2002,
            0x2003,
            0x2004,
            0x2005,
            0x2006,
            0x2007,
            0x2008,
            0x2009,
            0x200A,
            0x2028,
            0x2029,
            0x202F,
            0x205F,
            0x3000,
            0xFEFF,
        ],
    )
)
_JS_NONTRIM_CHARACTERS = tuple(
    map(chr, [0x001C, 0x001D, 0x001E, 0x001F, 0x0085, 0x180E, 0x200B, 0x2060])
)


@pytest.mark.parametrize("model", [RenameSessionArgs, SessionPeerRenameParams])
@pytest.mark.parametrize("whitespace", _JS_TRIM_CHARACTERS, ids=ascii)
@pytest.mark.parametrize(
    "title", ["x" * 255, "😀" * 127 + "a"], ids=["ascii-255", "emoji-255"]
)
def test_peer_rename_trims_each_ecmascript_whitespace_before_length_checks(
    model: type[RenameSessionArgs] | type[SessionPeerRenameParams],
    whitespace: str,
    title: str,
) -> None:
    params = model.model_validate({
        "session_id": "other",
        "title": f"{whitespace}{title}{whitespace}",
    })
    assert params.title == title


@pytest.mark.parametrize("model", [RenameSessionArgs, SessionPeerRenameParams])
@pytest.mark.parametrize("whitespace", _JS_TRIM_CHARACTERS, ids=ascii)
@pytest.mark.parametrize(
    "title", ["", "x" * 256, "😀" * 128], ids=["empty", "ascii-256", "emoji-256"]
)
def test_peer_rename_rejects_empty_and_256_units_after_ecmascript_trimming(
    model: type[RenameSessionArgs] | type[SessionPeerRenameParams],
    whitespace: str,
    title: str,
) -> None:
    with pytest.raises(ValidationError):
        model.model_validate({
            "session_id": "other",
            "title": f"{whitespace}{title}{whitespace}",
        })


@pytest.mark.parametrize("model", [RenameSessionArgs, SessionPeerRenameParams])
@pytest.mark.parametrize("character", _JS_NONTRIM_CHARACTERS, ids=ascii)
def test_peer_rename_preserves_non_ecmascript_whitespace_and_counts_it(
    model: type[RenameSessionArgs] | type[SessionPeerRenameParams], character: str
) -> None:
    assert model(session_id="other", title=character).title == character
    boundary = character + "x" * 253 + character
    assert model(session_id="other", title=f" \ufeff{boundary}\n").title == boundary
    with pytest.raises(ValidationError):
        model(session_id="other", title=character + "x" * 254 + character)


@pytest.mark.parametrize("model", [RenameSessionArgs, SessionPeerRenameParams])
@pytest.mark.parametrize("title", [None, 12, {}, []])
def test_peer_rename_trimming_leaves_non_string_validation_to_pydantic(
    model: type[RenameSessionArgs] | type[SessionPeerRenameParams], title: object
) -> None:
    with pytest.raises(ValidationError):
        model.model_validate({"session_id": "other", "title": title})


@pytest.mark.parametrize("model", [RenameSessionArgs, SessionPeerRenameParams])
def test_peer_rename_trims_mixed_ecmascript_whitespace_only_at_the_ends(
    model: type[RenameSessionArgs] | type[SessionPeerRenameParams],
) -> None:
    whitespace = "".join(_JS_TRIM_CHARACTERS)
    title = f"First{whitespace}second"
    params = model(session_id="other", title=f"{whitespace}{title}{whitespace}")
    assert params.title == title
    with pytest.raises(ValidationError):
        model(session_id="other", title=whitespace)


def test_validate_history_entry_tolerates_unknown_question_fields() -> None:
    from vibe.app_server.models import (
        AnsweredCallbackState,
        PublicCallbackEntry,
        PublicEffectEntry,
        UserInputCallbackDetail,
        UserInputCallbackOutput,
        UserQuestionEffectDetail,
    )

    request_payload = {
        "questions": [
            {
                "question": "Enqueue the PR?",
                "context": "CI is green.",
                "options": [{"label": "Yes", "recommended": True}, {"label": "No"}],
            }
        ],
        "futureRequestField": True,
    }
    open_callback = validate_history_entry({
        "type": "callback",
        "id": "callback-open",
        "sessionId": "session-1",
        "turnId": "turn-1",
        "createdAt": 1,
        "updatedAt": 1,
        "generationStatus": "in_progress",
        "callbackId": "callback-open",
        "title": "User input required",
        "detail": {"kind": "user_input", "request": request_payload},
        "state": {"status": "open"},
    })
    assert isinstance(open_callback, PublicCallbackEntry)
    assert isinstance(open_callback.detail, UserInputCallbackDetail)
    assert open_callback.detail.request.questions[0].question == "Enqueue the PR?"

    answered_callback = validate_history_entry({
        "type": "callback",
        "id": "callback-answered",
        "sessionId": "session-1",
        "turnId": "turn-1",
        "createdAt": 1,
        "updatedAt": 2,
        "generationStatus": "completed",
        "callbackId": "callback-answered",
        "title": "User input required",
        "detail": {"kind": "user_input", "request": request_payload},
        "state": {
            "status": "answered",
            "output": {
                "type": "user_input",
                "result": {
                    "answers": [
                        {
                            "question": "Enqueue the PR?",
                            "answer": "Yes",
                            "isOther": False,
                            "futureAnswerField": "extra",
                        }
                    ],
                    "cancelled": False,
                    "futureResultField": True,
                },
            },
        },
    })
    assert isinstance(answered_callback, PublicCallbackEntry)
    assert isinstance(answered_callback.state, AnsweredCallbackState)
    assert isinstance(answered_callback.state.output, UserInputCallbackOutput)
    assert answered_callback.state.output.result.answers[0].answer == "Yes"

    effect = validate_history_entry({
        "type": "effect",
        "id": "effect-question",
        "sessionId": "session-1",
        "turnId": "turn-1",
        "createdAt": 1,
        "updatedAt": 1,
        "generationStatus": "completed",
        "title": "ask_user_question",
        "detail": {
            "kind": "user_question",
            "toolName": "ui.ask_user_question",
            "input": request_payload,
            "display": {
                "summary": "Asking: Enqueue the PR?",
                "statusText": "Waiting for user input",
            },
        },
        "state": {"status": "running", "outputText": ""},
    })
    assert isinstance(effect, PublicEffectEntry)
    assert isinstance(effect.detail, UserQuestionEffectDetail)
    assert effect.detail.input is not None
    assert effect.detail.input.questions[0].question == "Enqueue the PR?"

    with pytest.raises(ValidationError):
        validate_history_entry({
            "type": "callback",
            "id": "callback-bad-envelope",
            "sessionId": "session-1",
            "turnId": "turn-1",
            "createdAt": 1,
            "updatedAt": 1,
            "generationStatus": "in_progress",
            "callbackId": "callback-bad-envelope",
            "title": "User input required",
            "detail": {
                "kind": "user_input",
                "request": request_payload,
                "unknownEnvelopeField": True,
            },
            "state": {"status": "open"},
        })
