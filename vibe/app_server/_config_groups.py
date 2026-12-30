"""Settings-screen groups and readable labels of config fields."""

from __future__ import annotations

from vibe.app_server.protocol import ConfigFieldGroupWire

ADVANCED = "Advanced"
EXPERIMENTAL = "Experimental"
_EXPERIMENTAL_PREFIX = "experimental_"

# Screen order; a field no group lists lands in Advanced, an experimental_* one in Experimental.
SETTING_GROUPS: tuple[tuple[str, str, frozenset[str]], ...] = (
    (
        "Models",
        "Which models run, their providers and context limits",
        frozenset({
            "active_model",
            "providers",
            "models",
            "allowed_models",
            "compaction_model",
            "vision_model",
            "utility_models",
            "auto_compact_threshold",
            "max_context_length",
            "enable_model_catalog",
            "enable_builtin_models",
        }),
    ),
    (
        "Permissions",
        "Approvals, auto-approve and file access",
        frozenset({
            "default_approval_policy",
            "bypass_tool_permissions",
            "enable_auto_approve",
            "approval_timeout_seconds",
            "smart_approve_classifier_timeout_seconds",
            "outside_workdir",
            "show_dangerous_directory_warning",
            "sandbox",
        }),
    ),
    (
        "Interface",
        "Theme, keys, mouse and what the transcript shows",
        frozenset({
            "theme",
            "cursor_blink",
            "vim_keybindings",
            "autocopy_to_clipboard",
            "enable_mouse_capture",
            "enable_sticky_prompt",
            "enable_user_hints",
            "collapse_turn_details",
            "show_thinking_nodes",
            "show_subagent_status_list",
            "disable_welcome_banner_animation",
            "disable_selection_animation",
            "enable_file_autocomplete",
            "file_watcher_for_autocomplete",
            "ask_confirmation_on_exit",
            "enable_notifications",
            "keep_awake",
        }),
    ),
    (
        "Agents",
        "Default agent, subagents and goals",
        frozenset({
            "default_agent",
            "agent_paths",
            "enabled_agents",
            "disabled_agents",
            "enable_subagents",
            "max_subagents",
            "max_concurrent_subagents",
            "enable_background_processes",
            "headless_keep_processes",
            "wake_on_process_end",
            "max_goal_token_budget",
        }),
    ),
    (
        "Tools & MCP",
        "Tools, MCP servers, connectors, skills and plugins",
        frozenset({
            "enabled_tools",
            "disabled_tools",
            "mcp_servers",
            "enable_mcp",
            "enable_connectors",
            "connectors",
            "skill_paths",
            "enabled_skills",
            "disabled_skills",
            "enabled_plugins",
            "disabled_plugins",
        }),
    ),
    (
        "Voice",
        "Dictation and narration",
        frozenset({
            "voice_mode_enabled",
            "narrator_enabled",
            "active_transcribe_model",
            "transcribe_providers",
            "transcribe_models",
            "active_tts_model",
            "tts_providers",
            "tts_models",
        }),
    ),
    (
        "Git & PRs",
        "Worktrees, pull request automation and commit context",
        frozenset({
            "auto_worktree",
            "worktree_limit",
            "worktree_copy_on_write",
            "enable_pr_monitoring",
            "pr_auto_fix_new_prs",
            "pr_archive_on_merge_new_prs",
            "pr_auto_merge_new_prs",
            "include_commit_signature",
            "include_project_context",
            "project_context",
        }),
    ),
    (
        "Network",
        "Endpoints, timeouts and certificates",
        frozenset({
            "api_timeout",
            "api_retry_max_elapsed_time",
            "api_stream_idle_timeout",
            "enable_system_trust_store",
            "client_cert",
            "client_key",
            "vibe_base_url",
            "console_base_url",
            "vibe_code_sessions_base_url",
        }),
    ),
    (
        "Privacy & logs",
        "Telemetry, tracing, update checks and logs",
        frozenset({
            "enable_telemetry",
            "enable_otel",
            "otel_endpoint",
            "otel_redaction",
            "enable_update_checks",
            "session_logging",
            "log_level",
        }),
    ),
    (
        ADVANCED,
        "Token limits, prompts and internals",
        frozenset({
            "agent_max_output_tokens",
            "compaction_max_output_tokens",
            "compaction_reasoning_limit_tokens",
            "output_limit_retries",
            "system_prompt_id",
            "title_prompt_id",
            "strict_config",
            "experiments",
            "max_resident_sessions",
        }),
    ),
    (EXPERIMENTAL, "Features still being tested", frozenset()),
)

_GROUP_OF = {name: group for group, _, names in SETTING_GROUPS for name in names}

_LABELS = {
    "active_transcribe_model": "Transcription model",
    "active_tts_model": "Speech model",
    "ask_confirmation_on_exit": "Confirm before exit",
    "autocopy_to_clipboard": "Copy on select",
    "bypass_tool_permissions": "Skip all tool approvals",
    "enable_connectors": "Connectors enabled",
    "max_context_length": "Context window",
    "narrator_enabled": "Narrator",
    "outside_workdir": "Paths outside the workdir",
    "voice_mode_enabled": "Voice dictation",
}

_WORDS = {
    "api": "API",
    "id": "ID",
    "mcp": "MCP",
    "otel": "OpenTelemetry",
    "pr": "PR",
    "prs": "PRs",
    "tts": "TTS",
    "url": "URL",
}


def group_of(name: str) -> str:
    if name in _GROUP_OF:
        return _GROUP_OF[name]
    return EXPERIMENTAL if name.startswith(_EXPERIMENTAL_PREFIX) else ADVANCED


def label_of(name: str) -> str:
    if name in _LABELS:
        return _LABELS[name]
    for prefix in ("experimental_enable_", _EXPERIMENTAL_PREFIX, "enable_"):
        if name.startswith(prefix):
            name = name.removeprefix(prefix)
            break
    words = [_WORDS.get(word, word) for word in name.split("_")]
    text = " ".join(words)
    return text[:1].upper() + text[1:]


def group_wires() -> list[ConfigFieldGroupWire]:
    return [
        ConfigFieldGroupWire(name=name, description=description)
        for name, description, _ in SETTING_GROUPS
    ]
