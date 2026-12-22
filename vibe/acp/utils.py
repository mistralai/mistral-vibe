from __future__ import annotations

from enum import StrEnum

from acp.schema import (
    ContentToolCallContent,
    Implementation,
    PermissionOption,
    PermissionOptionKind,
    SessionConfigOptionSelect,
    SessionConfigSelectOption,
    SessionMode,
    SessionModeState,
    TextContentBlock,
    ToolCallProgress,
    ToolCallStart,
)

from vibe.app_server._approval_permissions import escaped_subject
from vibe.app_server._grant_scope_text import grant_scope_text
from vibe.app_server.config import ConfigView, ProxySettingsView
from vibe.app_server.models import (
    AgentSummary,
    AgentType,
    ApprovalCallbackDetail,
    ApprovalDecisionType,
    ApprovalPolicySummary,
    PathGrantScope,
)
from vibe.utils.tool_presentation import path_scope_label


class ToolOption(StrEnum):
    ALLOW_ONCE = "allow_once"
    ALLOW_ONCE_OUTSIDE_WORKSPACE = "allow_once_outside_workspace"
    ALLOW_ALWAYS = "allow_always"
    ALLOW_ALWAYS_PERMANENT = "allow_always_permanent"
    REJECT_ONCE = "reject_once"
    ALLOW_SESSION_EXACT = "allow_session_exact"
    ALLOW_SESSION_DIRECTORY_RECURSIVE = "allow_session_directory_recursive"
    ALLOW_PERMANENT_EXACT = "allow_permanent_exact"
    ALLOW_PERMANENT_DIRECTORY_RECURSIVE = "allow_permanent_directory_recursive"


_KIND_ALLOW_ONCE: PermissionOptionKind = "allow_once"
_KIND_ALLOW_ALWAYS: PermissionOptionKind = "allow_always"
_KIND_REJECT_ONCE: PermissionOptionKind = "reject_once"

_ANSWERS = {
    ToolOption.ALLOW_ONCE: ApprovalDecisionType.APPROVE,
    ToolOption.ALLOW_ONCE_OUTSIDE_WORKSPACE: ApprovalDecisionType.APPROVE,
    ToolOption.ALLOW_ALWAYS: ApprovalDecisionType.APPROVE_FOR_SESSION,
    ToolOption.ALLOW_SESSION_EXACT: ApprovalDecisionType.APPROVE_FOR_SESSION,
    ToolOption.ALLOW_SESSION_DIRECTORY_RECURSIVE: ApprovalDecisionType.APPROVE_FOR_SESSION,
    ToolOption.ALLOW_ALWAYS_PERMANENT: ApprovalDecisionType.APPROVE_PERMANENTLY,
    ToolOption.ALLOW_PERMANENT_EXACT: ApprovalDecisionType.APPROVE_PERMANENTLY,
    ToolOption.ALLOW_PERMANENT_DIRECTORY_RECURSIVE: ApprovalDecisionType.APPROVE_PERMANENTLY,
    ToolOption.REJECT_ONCE: ApprovalDecisionType.DENY,
}


def build_permission_options(detail: ApprovalCallbackDetail) -> list[PermissionOption]:
    if detail.outside_default_scope is True:
        return _outside_default_scope_options(detail)
    return [
        option
        for option in _permission_options(detail)
        if _ANSWERS[ToolOption(option.option_id)] in detail.choices
    ]


def _outside_allow_once_path(detail: ApprovalCallbackDetail) -> str | None:
    if (
        detail.resolved_path is None
        or not detail.resolved_path.strip()
        or ApprovalDecisionType.APPROVE not in detail.choices
    ):
        return None
    return detail.resolved_path


def _outside_default_scope_options(
    detail: ApprovalCallbackDetail,
) -> list[PermissionOption]:
    deny = PermissionOption(
        option_id=ToolOption.REJECT_ONCE, name="Deny", kind=_KIND_REJECT_ONCE
    )
    path = _outside_allow_once_path(detail)
    if path is None:
        return [deny]
    return [
        PermissionOption(
            option_id=ToolOption.ALLOW_ONCE_OUTSIDE_WORKSPACE,
            name=f"Allow once (outside the workspace: {escaped_subject(path)})",
            kind=_KIND_ALLOW_ONCE,
        ),
        deny,
    ]


def _permission_options(detail: ApprovalCallbackDetail) -> list[PermissionOption]:
    required_permissions = detail.required_permissions
    path_scope_choices = detail.path_scope_choices
    # The webview parses these snake_case keys (invocation_pattern,
    # session_pattern); RequiredPermission has a camel alias generator, so
    # dumping by_alias would emit camelCase and blank the displayed patterns.
    permissions_meta = [
        permission.model_dump(
            mode="json", exclude_none=True, exclude={"reads_only", "secret"}
        )
        for permission in required_permissions
    ]
    session_meta = (
        {"required_permissions": permissions_meta} if permissions_meta else None
    )
    if path_scope_choices:
        session_ids = {
            PathGrantScope.EXACT: ToolOption.ALLOW_SESSION_EXACT,
            PathGrantScope.DIRECTORY_RECURSIVE: ToolOption.ALLOW_SESSION_DIRECTORY_RECURSIVE,
        }
        permanent_ids = {
            PathGrantScope.EXACT: ToolOption.ALLOW_PERMANENT_EXACT,
            PathGrantScope.DIRECTORY_RECURSIVE: ToolOption.ALLOW_PERMANENT_DIRECTORY_RECURSIVE,
        }
        return [
            PermissionOption(
                option_id=ToolOption.ALLOW_ONCE,
                name="Allow once",
                kind=_KIND_ALLOW_ONCE,
            ),
            *[
                PermissionOption(
                    option_id=session_ids[scope],
                    name=(
                        f"Allow {path_scope_label(required_permissions, scope, for_session=True)} "
                        "for this session"
                    ),
                    kind=_KIND_ALLOW_ALWAYS,
                    field_meta=session_meta,
                )
                for scope in path_scope_choices
            ],
            *[
                PermissionOption(
                    option_id=permanent_ids[scope],
                    name=(
                        f"Always allow {path_scope_label(required_permissions, scope, for_session=False)}"
                    ),
                    kind=_KIND_ALLOW_ALWAYS,
                    field_meta=session_meta,
                )
                for scope in path_scope_choices
            ],
            PermissionOption(
                option_id=ToolOption.REJECT_ONCE, name="Deny", kind=_KIND_REJECT_ONCE
            ),
        ]
    return [
        PermissionOption(
            option_id=ToolOption.ALLOW_ONCE, name="Allow once", kind=_KIND_ALLOW_ONCE
        ),
        PermissionOption(
            option_id=ToolOption.ALLOW_ALWAYS,
            name=_scoped(
                "Allow for remainder of this session",
                detail,
                ApprovalDecisionType.APPROVE_FOR_SESSION,
            ),
            kind=_KIND_ALLOW_ALWAYS,
            field_meta=session_meta,
        ),
        PermissionOption(
            option_id=ToolOption.ALLOW_ALWAYS_PERMANENT,
            name=_scoped(
                "Always allow", detail, ApprovalDecisionType.APPROVE_PERMANENTLY
            ),
            kind=_KIND_ALLOW_ALWAYS,
            field_meta=session_meta,
        ),
        PermissionOption(
            option_id=ToolOption.REJECT_ONCE, name="Deny", kind=_KIND_REJECT_ONCE
        ),
    ]


def _scoped(
    label: str, detail: ApprovalCallbackDetail, answer: ApprovalDecisionType
) -> str:
    scope = grant_scope_text(detail.grant_scopes.get(answer, []))
    return f"{label} ({scope})" if scope else label


def is_jetbrains_client(client_info: Implementation | None) -> bool:
    return bool(client_info and client_info.name.startswith("JetBrains."))


def is_mistral_vscode_client(client_info: Implementation | None) -> bool:
    return bool(client_info and client_info.name == "mistral-vibe-vscode")


def is_t3_code_client(client_info: Implementation | None) -> bool:
    return bool(client_info and client_info.name.startswith("t3-code"))


def build_mode_state(
    policies: list[ApprovalPolicySummary], active: ApprovalPolicySummary
) -> tuple[SessionModeState, SessionConfigOptionSelect]:
    """The approval policies as ACP session modes."""
    # The current policy must stay in the advertised list even when the rollout
    # gate hides it, so the client can label it and switch away.
    if all(policy.name != active.name for policy in policies):
        policies = [*policies, active]
    modes = [
        SessionMode(
            id=policy.name, name=policy.display_name, description=policy.description
        )
        for policy in policies
    ]
    options = [
        SessionConfigSelectOption(
            value=policy.name, name=policy.display_name, description=policy.description
        )
        for policy in policies
    ]
    return (
        SessionModeState(current_mode_id=active.name, available_modes=modes),
        SessionConfigOptionSelect(
            id="mode",
            name="Session Mode",
            current_value=active.name,
            category="mode",
            type="select",
            options=options,
        ),
    )


def build_agent_config(
    agents: list[AgentSummary], active: AgentSummary
) -> SessionConfigOptionSelect | None:
    """The agent picker, left out while the default agent is the only one."""
    primary = [agent for agent in agents if agent.agent_type is AgentType.AGENT]
    if all(agent.name != active.name for agent in primary):
        primary = [*primary, active]
    if len(primary) <= 1:
        return None
    return SessionConfigOptionSelect(
        id="agent",
        name="Agent",
        current_value=active.name,
        type="select",
        options=[
            SessionConfigSelectOption(
                value=agent.name, name=agent.display_name, description=agent.description
            )
            for agent in primary
        ],
    )


def build_model_config(config: ConfigView) -> SessionConfigOptionSelect:
    return SessionConfigOptionSelect(
        id="model",
        name="Model",
        current_value=config.active_model.alias,
        category="model",
        type="select",
        options=[
            SessionConfigSelectOption(
                value=model.alias,
                name=model.display_name,
                description=model.name,
                # Lets a client show a model's levels before switching to it.
                field_meta={"thinking_levels": list(model.thinking_levels)},
            )
            for model in config.models
            # ACP has no upsell, and a turn on a locked model is refused.
            if model.requires is None
        ],
    )


def make_thinking_response(config: ConfigView) -> SessionConfigOptionSelect:
    return SessionConfigOptionSelect(
        id="thinking",
        name="Thinking",
        current_value=config.active_model.thinking,
        category="thought_level",
        type="select",
        options=[
            SessionConfigSelectOption(value=level, name=level.capitalize())
            for level in config.active_model.thinking_levels
        ],
    )


def compact_start_update(tool_call_id: str) -> ToolCallStart:
    return ToolCallStart(
        session_update="tool_call",
        tool_call_id=tool_call_id,
        title="Compacting conversation history...",
        kind="other",
        status="in_progress",
        content=[
            ContentToolCallContent(
                type="content",
                content=TextContentBlock(
                    type="text",
                    text=(
                        "Automatic context management, no approval required. "
                        "This may take some time..."
                    ),
                ),
            )
        ],
    )


def compact_end_update(tool_call_id: str, message: str) -> ToolCallProgress:
    return ToolCallProgress(
        session_update="tool_call_update",
        tool_call_id=tool_call_id,
        title="Compacted conversation history",
        status="completed",
        content=[
            ContentToolCallContent(
                type="content", content=TextContentBlock(type="text", text=message)
            )
        ],
    )


def compact_error_update(tool_call_id: str, message: str) -> ToolCallProgress:
    return ToolCallProgress(
        session_update="tool_call_update",
        tool_call_id=tool_call_id,
        title="Compaction failed",
        status="failed",
        raw_output=message,
    )


def get_proxy_help_text(settings: ProxySettingsView) -> str:
    lines = [
        "## Proxy Configuration",
        "",
        "Configure proxy and SSL settings for HTTP requests.",
        "",
        "### Usage:",
        "- `/proxy-setup` - Show this help and current settings",
        "- `/proxy-setup KEY value` - Set an environment variable",
        "- `/proxy-setup KEY` - Remove an environment variable",
        "",
        "### Supported Variables:",
        *[
            f"- `{key}`: {description}"
            for key, description in settings.descriptions.items()
        ],
        "",
        "### Current Settings:",
    ]
    configured = [
        f"- `{key}={value}`" for key, value in settings.values.items() if value
    ]
    lines.extend(configured or ["- (none configured)"])
    return "\n".join(lines)
