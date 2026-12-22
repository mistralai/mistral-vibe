from __future__ import annotations

import pytest

from vibe.acp.utils import (
    ToolOption,
    build_agent_config,
    build_mode_state,
    build_permission_options,
)
from vibe.agents import AgentSafety, AgentType
from vibe.app_server._grant_scope_text import grant_scope_text
from vibe.app_server.models import (
    AgentSummary,
    ApprovalCallbackDetail,
    ApprovalDecisionType,
    ApprovalPolicySummary,
    GenericEffectDetail,
    GrantScope,
    GrantScopeKind,
)
from vibe.permissions import PathGrantScope, PermissionScope, RequiredPermission
from vibe.utils.tool_presentation import EffectCallDisplay


def _detail(
    required_permissions: list[RequiredPermission] | None = None,
    path_scope_choices: list[PathGrantScope] | None = None,
    **fields: object,
) -> ApprovalCallbackDetail:
    return ApprovalCallbackDetail.model_validate({
        "effect": GenericEffectDetail(
            tool_name="bash",
            display=EffectCallDisplay(summary="run", status_text="running"),
        ),
        "required_permissions": required_permissions or [],
        "path_scope_choices": path_scope_choices or [],
        **fields,
    })


def test_build_permission_options_serializes_scopes_with_snake_case_keys() -> None:
    required = [
        RequiredPermission(
            scope=PermissionScope.COMMAND_PATTERN,
            invocation_pattern="pnpm add --save-dev vitest",
            session_pattern="pnpm *",
            label="pnpm *",
        )
    ]

    options = build_permission_options(_detail(required))

    session_options = [option for option in options if option.kind == "allow_always"]
    assert session_options
    expected_meta = [
        {
            "scope": "command_pattern",
            "invocation_pattern": "pnpm add --save-dev vitest",
            "session_pattern": "pnpm *",
            "label": "pnpm *",
        }
    ]
    for option in session_options:
        assert option.field_meta is not None
        assert option.field_meta["required_permissions"] == expected_meta


def test_build_permission_options_exposes_exact_file_scope() -> None:
    required = [
        RequiredPermission(
            scope=PermissionScope.OUTSIDE_DIRECTORY,
            invocation_pattern="/outside/config.json",
            session_pattern="vibe-path:exact:/outside/config.json",
            label="outside workdir (/outside/config.json)",
        )
    ]

    options = build_permission_options(_detail(required, [PathGrantScope.EXACT]))

    assert [option.option_id for option in options] == [
        ToolOption.ALLOW_ONCE,
        ToolOption.ALLOW_SESSION_EXACT,
        ToolOption.ALLOW_PERMANENT_EXACT,
        ToolOption.REJECT_ONCE,
    ]
    assert [option.name for option in options] == [
        "Allow once",
        "Allow this file only for this session",
        "Always allow this file",
        "Deny",
    ]


def test_build_permission_options_exposes_recursive_folder_scope() -> None:
    options = build_permission_options(
        _detail([], [PathGrantScope.DIRECTORY_RECURSIVE])
    )

    assert [option.name for option in options] == [
        "Allow once",
        "Allow this folder for this session",
        "Always allow this folder",
        "Deny",
    ]


def test_build_permission_options_names_every_recursive_folder() -> None:
    required = [
        RequiredPermission(
            scope=PermissionScope.OUTSIDE_DIRECTORY,
            invocation_pattern=path,
            session_pattern=f"vibe-path:exact:{path}",
            label=f"outside workdir ({path})",
            path_scope_root=path,
        )
        for path in ("/etc", "/var/log")
    ]

    options = build_permission_options(
        _detail(required, [PathGrantScope.DIRECTORY_RECURSIVE])
    )

    assert [option.name for option in options] == [
        "Allow once",
        "Allow these folders for this session",
        "Always allow these folders",
        "Deny",
    ]


def test_build_permission_options_offers_only_the_offered_choices() -> None:
    options = build_permission_options(
        _detail(
            choices=[
                ApprovalDecisionType.APPROVE,
                ApprovalDecisionType.APPROVE_FOR_SESSION,
                ApprovalDecisionType.DENY,
                ApprovalDecisionType.CANCEL_TURN,
            ]
        )
    )

    assert [option.option_id for option in options] == [
        ToolOption.ALLOW_ONCE,
        ToolOption.ALLOW_ALWAYS,
        ToolOption.REJECT_ONCE,
    ]


def test_build_permission_options_offers_only_the_offered_path_choices() -> None:
    options = build_permission_options(
        _detail(
            [],
            [PathGrantScope.EXACT],
            choices=[ApprovalDecisionType.APPROVE, ApprovalDecisionType.DENY],
        )
    )

    assert [option.option_id for option in options] == [
        ToolOption.ALLOW_ONCE,
        ToolOption.REJECT_ONCE,
    ]


def test_build_permission_options_names_each_answer_s_own_scope() -> None:
    options = build_permission_options(
        _detail(
            grant_scopes={
                ApprovalDecisionType.APPROVE_FOR_SESSION: [
                    GrantScope(kind=GrantScopeKind.READS_UNDER, subject="~/notes")
                ],
                ApprovalDecisionType.APPROVE_PERMANENTLY: [
                    GrantScope(kind=GrantScopeKind.PATH, subject="~/notes/a.md")
                ],
            }
        )
    )

    assert [option.name for option in options] == [
        "Allow once",
        "Allow for remainder of this session (reading files under ~/notes)",
        "Always allow (~/notes/a.md)",
        "Deny",
    ]


def test_build_permission_options_keeps_plain_labels_without_scopes() -> None:
    options = build_permission_options(
        _detail(grant_scopes={ApprovalDecisionType.APPROVE_FOR_SESSION: []})
    )

    assert [option.name for option in options] == [
        "Allow once",
        "Allow for remainder of this session",
        "Always allow",
        "Deny",
    ]


@pytest.mark.parametrize(
    ("scope", "text"),
    [
        (
            GrantScope(kind=GrantScopeKind.READS_UNDER, subject="~/notes"),
            "reading files under ~/notes",
        ),
        (
            GrantScope(kind=GrantScopeKind.PATHS_UNDER, subject="~/notes"),
            "files under ~/notes",
        ),
        (
            GrantScope(kind=GrantScopeKind.PATH, subject="~/notes/todo.md"),
            "~/notes/todo.md",
        ),
        (
            GrantScope(kind=GrantScopeKind.COMMAND_PREFIX, subject="grep"),
            'commands starting with "grep"',
        ),
        (
            GrantScope(kind=GrantScopeKind.EXACT_COMMAND, subject="ls -la"),
            "this exact command",
        ),
        (GrantScope(kind=GrantScopeKind.EXACT_COMMAND), "this exact command"),
        (
            GrantScope(kind=GrantScopeKind.WORKSPACE_EDITS),
            "edits inside this workspace",
        ),
        (
            GrantScope(kind=GrantScopeKind.TOOL, subject="Create issue"),
            "every Create issue call",
        ),
        (
            GrantScope(kind=GrantScopeKind.PERMISSION, subject="Network access"),
            "Network access",
        ),
    ],
)
def test_grant_scope_text_words_each_kind(scope: GrantScope, text: str) -> None:
    assert grant_scope_text([scope]) == text


def test_grant_scope_text_joins_scopes() -> None:
    assert (
        grant_scope_text([
            GrantScope(kind=GrantScopeKind.COMMAND_PREFIX, subject="grep"),
            GrantScope(kind=GrantScopeKind.EXACT_COMMAND),
        ])
        == 'commands starting with "grep", this exact command'
    )


def _policy(
    name: str, *, safety: AgentSafety = AgentSafety.NEUTRAL
) -> ApprovalPolicySummary:
    return ApprovalPolicySummary(
        name=name,
        display_name=name.replace("-", " ").title(),
        description=f"{name} policy",
        safety=safety,
    )


def _agent(name: str, *, agent_type: AgentType = AgentType.AGENT) -> AgentSummary:
    return AgentSummary(
        name=name,
        display_name=name.replace("-", " ").title(),
        description=f"{name} agent",
        agent_type=agent_type,
    )


def test_build_mode_state_includes_active_mode_hidden_from_picker() -> None:
    # A session can run a policy the rollout gate hides from the offered list
    # (e.g. smart-approve after its experiment flag lapses). The advertised list
    # must still contain the active one so the client can label it and switch
    # away from it.
    offered = [_policy("ask"), _policy("auto-approve", safety=AgentSafety.YOLO)]
    active = _policy("smart-approve", safety=AgentSafety.SMART)

    state, option = build_mode_state(offered, active)

    mode_ids = [mode.id for mode in state.available_modes]
    assert state.current_mode_id == "smart-approve"
    assert state.current_mode_id in mode_ids
    option_values = [choice.value for choice in option.options]
    assert option.current_value == "smart-approve"
    assert option.current_value in option_values


def test_build_mode_state_does_not_duplicate_active_mode() -> None:
    auto = _policy("auto-approve", safety=AgentSafety.YOLO)
    offered = [_policy("ask"), auto]

    state, option = build_mode_state(offered, auto)

    mode_ids = [mode.id for mode in state.available_modes]
    assert mode_ids.count("auto-approve") == 1
    option_values = [choice.value for choice in option.options]
    assert option_values.count("auto-approve") == 1


def test_build_agent_config_lists_primary_agents_only() -> None:
    offered = [
        _agent("default"),
        _agent("explore", agent_type=AgentType.SUBAGENT),
        _agent("task-lead"),
    ]

    option = build_agent_config(offered, offered[2])

    assert option is not None
    assert option.id == "agent"
    assert option.current_value == "task-lead"
    assert [choice.value for choice in option.options] == ["default", "task-lead"]


def test_build_agent_config_is_left_out_with_one_agent() -> None:
    offered = [_agent("default"), _agent("explore", agent_type=AgentType.SUBAGENT)]

    assert build_agent_config(offered, offered[0]) is None


_OUTSIDE_CHOICES = [
    ApprovalDecisionType.APPROVE,
    ApprovalDecisionType.DENY,
    ApprovalDecisionType.CANCEL_TURN,
]


def test_build_permission_options_offers_allow_once_with_the_resolved_path_outside_the_workspace() -> (
    None
):
    options = build_permission_options(
        _detail(
            choices=_OUTSIDE_CHOICES,
            outside_default_scope=True,
            resolved_path="/Users/x/notes/a.md",
        )
    )

    assert [(option.option_id, option.name) for option in options] == [
        (
            ToolOption.ALLOW_ONCE_OUTSIDE_WORKSPACE,
            "Allow once (outside the workspace: /Users/x/notes/a.md)",
        ),
        (ToolOption.REJECT_ONCE, "Deny"),
    ]


@pytest.mark.parametrize(
    ("choices", "resolved_path"),
    [
        (_OUTSIDE_CHOICES, None),
        (_OUTSIDE_CHOICES, ""),
        (_OUTSIDE_CHOICES, "   "),
        (
            [ApprovalDecisionType.DENY, ApprovalDecisionType.CANCEL_TURN],
            "/Users/x/notes/a.md",
        ),
    ],
)
def test_build_permission_options_offers_only_deny_outside_the_workspace_without_a_path_or_approve(
    choices: list[ApprovalDecisionType], resolved_path: str | None
) -> None:
    options = build_permission_options(
        _detail(
            choices=choices, outside_default_scope=True, resolved_path=resolved_path
        )
    )

    assert [option.option_id for option in options] == [ToolOption.REJECT_ONCE]


def test_build_permission_options_escapes_hidden_characters_in_the_resolved_path() -> (
    None
):
    options = build_permission_options(
        _detail(
            choices=_OUTSIDE_CHOICES,
            outside_default_scope=True,
            resolved_path="/Users/x/notes/\u202egpj.md\nb\u2028c",
        )
    )

    assert options[0].name == (
        "Allow once (outside the workspace: /Users/x/notes/\\u202egpj.md\\nb\\u2028c)"
    )
    assert options[0].kind == "allow_once"
