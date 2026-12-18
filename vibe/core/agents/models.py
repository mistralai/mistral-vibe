from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
import tomllib
from typing import TYPE_CHECKING, Any

from vibe.agents import AgentSafety, AgentType
from vibe.config_values import THINKING_LEVELS
from vibe.core.agents._migration import (
    LEGACY_BASE_DISABLED_KEY,
    migrate_agent_profile_config,
)

if TYPE_CHECKING:
    from vibe.core.config.models import ModelConfig


# A post_agent hook's `match = "main"` selects the user's agent, whatever its mode,
# so no agent profile may take that name.
RESERVED_AGENT_NAME = "main"


class ApprovalPolicyName(StrEnum):
    ASK = "ask"
    ACCEPT_EDITS = "accept-edits"
    SMART_APPROVE = "smart-approve"
    AUTO_APPROVE = "auto-approve"


class BuiltinAgentName(StrEnum):
    DEFAULT = "default"
    EXPLORE = "explore"


@dataclass(frozen=True)
class AgentProfile:
    name: str
    display_name: str
    description: str
    safety: AgentSafety
    agent_type: AgentType = AgentType.AGENT
    overrides: dict[str, Any] = field(default_factory=dict)
    instructions: str | None = None
    source_path: Path | None = None
    """The file this profile was parsed from, or ``None`` when it is built in.

    The Unified Harness records the file behind a subagent as the authority its
    child is admitted under, so a profile read from a file has to remember it; a
    built-in one goes by its name.
    """
    ignored_settings: tuple[str, ...] = field(default=(), compare=False)
    """The settings an agent file wrote that an agent may not set, dropped."""
    config_error: str | None = field(default=None, compare=False)
    """The config error the profile's settings make, or ``None`` when they are
    valid. A profile with one stays discovered, so choosing it gives this error
    as a broken ``config.toml`` does, rather than "not found".
    """

    @classmethod
    def from_toml(cls, path: Path) -> AgentProfile:
        if path.stem.casefold() == RESERVED_AGENT_NAME:
            raise ValueError(
                f"'{RESERVED_AGENT_NAME}' is reserved for hook matching; "
                "rename the agent file"
            )
        with path.open("rb") as f:
            data = tomllib.load(f)
        migrate_agent_profile_config(data)
        data.pop(LEGACY_BASE_DISABLED_KEY, None)
        name = path.stem
        errors: list[str] = []
        display_name = _text_field(
            data, "display_name", name.replace("-", " ").title(), errors
        )
        description = _text_field(data, "description", "", errors)
        instructions = _text_field(data, "instructions", None, errors)
        agent_type = _enum_field(data, "agent_type", AgentType, AgentType.AGENT)
        ignored: tuple[str, ...] = ()
        if agent_type is AgentType.AGENT and name not in BUILTIN_APPROVAL_POLICIES:
            data, ignored = _agent_settings(data)
            safety = AgentSafety.NEUTRAL
        else:
            data.pop("approval_policy", None)
            safety = _enum_field(data, "safety", AgentSafety, AgentSafety.NEUTRAL)
        return cls(
            name=name,
            display_name=display_name,
            description=description,
            safety=safety,
            agent_type=agent_type,
            instructions=instructions,
            overrides=data,
            source_path=path,
            ignored_settings=ignored,
            config_error=" ".join(errors) or None,
        )


def _text_field[T: str | None](
    data: dict[str, Any], key: str, default: T, errors: list[str]
) -> str | T:
    if key not in data:
        return default
    value = data.pop(key)
    if isinstance(value, str):
        return value
    errors.append(f"{key} must be a string, not {_toml_kind(value)}.")
    return default


def _toml_kind(value: object) -> str:
    if isinstance(value, dict):
        return "a table"
    if isinstance(value, list):
        return "an array"
    if isinstance(value, bool):
        return "a boolean"
    if isinstance(value, int | float):
        return "a number"
    return "a date or time"


# Not a config field: the level the agent's model runs at, folded into that
# model's entry when the agent is installed (``agent_layer_data``).
AGENT_THINKING_KEY = "thinking"


def agent_declared_thinking(overrides: Mapping[str, Any]) -> str | None:
    from vibe.core.config.models import standard_thinking_level

    level = overrides.get(AGENT_THINKING_KEY)
    if not isinstance(level, str) or not level.strip():
        return None
    return standard_thinking_level(level)


def agent_thinking_invalid(overrides: Mapping[str, Any]) -> object | None:
    """The ``thinking`` an agent wrote that is not a string or is empty, if any.
    A non-empty string is treated as a potential model-specific level name and
    validated at install time against the model's ``thinking_levels``.
    """
    written = overrides.get(AGENT_THINKING_KEY)
    if written is None or agent_declared_thinking(overrides) is not None:
        return None
    return written


def agent_thinking_requires_model(overrides: Mapping[str, Any]) -> bool:
    """Whether the agent sets ``thinking`` without naming ``active_model``.

    A level pins the model it is folded into; without a declared model the
    level would land on whatever model the session happens to run, which
    changes under it. The level is dropped and an issue is reported instead.
    """
    return agent_declared_thinking(
        overrides
    ) is not None and not _declared_active_model(overrides)


def agent_thinking_unavailable(
    overrides: Mapping[str, Any], model: ModelConfig
) -> str | None:
    """The ``thinking`` level the agent wrote that ``model`` does not offer.

    A curated ``thinking_levels`` is the model's whole offer. The uncurated
    default says nothing about the model, so there a standard level is taken.
    """
    level = agent_declared_thinking(overrides)
    if level is None or level in _agent_thinking_offer(model):
        return None
    return level


def _agent_thinking_offer(model: ModelConfig) -> tuple[str, ...]:
    if model.thinking_levels_curated:
        return tuple(model.thinking_levels)
    return THINKING_LEVELS


def thinking_unavailable_message(subject: str, model: ModelConfig, level: str) -> str:
    levels = ", ".join(_agent_thinking_offer(model))
    if model.thinking_levels_curated:
        offered = f"which {model.alias} does not offer ({levels})"
    else:
        offered = f"which is not a standard level ({levels})"
    return f"{subject} sets 'thinking' to {level!r}, {offered}; the model's own level applies."


def _declared_active_model(overrides: Mapping[str, Any]) -> str | None:
    model = overrides.get("active_model")
    return model if isinstance(model, str) and model.strip() else None


# What an agent may set: what it is, never what runs without asking, which
# belongs to the approval policy, nor org-level lists.
_AGENT_KEYS = frozenset({
    "active_model",
    "models",
    "providers",
    "allowed_models",
    "compaction_model",
    "vision_model",
    "auto_compact_threshold",
    "enabled_tools",
    "disabled_tools",
    "enabled_skills",
    "disabled_skills",
    "skill_paths",
    "system_prompt_id",
    "system_prompt_behavior",
    "tools",
})
_NOT_CONFIG_KEYS = frozenset({"safety", "approval_policy"})
_AGENT_TOOL_KEYS = frozenset({"default_timeout", "max_timeout_seconds"})
_NARROWING_PERMISSIONS = frozenset({"ask", "never"})


def _agent_settings(data: dict[str, Any]) -> tuple[dict[str, Any], tuple[str, ...]]:
    """The settings of an agent file an agent may set, and the dotted keys of
    the rest. Per tool it keeps the shell timeouts and a ``permission`` that
    narrows (``ask``, ``never``).
    """
    from vibe.core.config.vibe_schema import VibeConfigSchema

    kept: dict[str, Any] = {}
    ignored: list[str] = []
    for key, value in data.items():
        if key not in _AGENT_KEYS and (
            key in VibeConfigSchema.model_fields or key in _NOT_CONFIG_KEYS
        ):
            ignored.append(key)
        elif key not in _AGENT_KEYS:
            # Unknown keys stay, so strict_config refuses a typo when the
            # agent is used, as for any config file.
            kept[key] = value
        elif key == "tools" and isinstance(value, dict):
            tools: dict[str, Any] = {}
            for tool, settings in value.items():
                if not isinstance(settings, dict):
                    ignored.append(f"tools.{tool}")
                    continue
                own: dict[str, Any] = {}
                for setting, setting_value in settings.items():
                    if setting in _AGENT_TOOL_KEYS or (
                        setting == "permission"
                        and setting_value in _NARROWING_PERMISSIONS
                    ):
                        own[setting] = setting_value
                    else:
                        ignored.append(f"tools.{tool}.{setting}")
                if own:
                    tools[tool] = own
            if tools:
                kept["tools"] = tools
        else:
            kept[key] = value
    return kept, tuple(sorted(ignored))


def _enum_field[E: StrEnum](
    data: dict[str, Any], key: str, enum: type[E], default: E
) -> E:
    value = data.pop(key, default)
    try:
        return enum(value)
    except ValueError:
        allowed = ", ".join(repr(member.value) for member in enum)
        raise ValueError(f"{key}: {value!r} is not one of {allowed}") from None


DEFAULT = AgentProfile(
    BuiltinAgentName.DEFAULT,
    "Default",
    "Vibe's own instructions, model and tools",
    AgentSafety.NEUTRAL,
)

ASK = AgentProfile(
    ApprovalPolicyName.ASK,
    "Ask",
    "Requires approval for tool executions",
    AgentSafety.NEUTRAL,
)
ACCEPT_EDITS = AgentProfile(
    ApprovalPolicyName.ACCEPT_EDITS,
    "Accept Edits",
    "Auto-approves file edits only",
    AgentSafety.DESTRUCTIVE,
    overrides={
        "tools": {
            "write_file": {"permission": "always"},
            "edit": {"permission": "always"},
        }
    },
)
AUTO_APPROVE = AgentProfile(
    ApprovalPolicyName.AUTO_APPROVE,
    "Auto Approve",
    "Auto-approves all tool executions",
    AgentSafety.YOLO,
    overrides={"bypass_tool_permissions": True},
)
SMART_APPROVE = AgentProfile(
    ApprovalPolicyName.SMART_APPROVE,
    "Smart Approve",
    "Classifies each tool call and auto-runs the safe ones, prompting only for risky ones",
    AgentSafety.SMART,
    # No static permission overrides: a model classifier gates each call via the
    # runtime "classify" tool mode (Unified Harness only). The runtime derives that
    # gate from the active policy; see build_unified_session_context / _rust_tool_modes.
)

EXPLORE = AgentProfile(
    name=BuiltinAgentName.EXPLORE,
    display_name="Explore",
    description="Read-only subagent for codebase exploration",
    safety=AgentSafety.SAFE,
    agent_type=AgentType.SUBAGENT,
    overrides={
        "enabled_tools": ["grep", "read_file", "skill"],
        "system_prompt_id": "explore",
    },
)

BUILTIN_AGENTS: dict[str, AgentProfile] = {
    BuiltinAgentName.DEFAULT: DEFAULT,
    BuiltinAgentName.EXPLORE: EXPLORE,
}

# A file in an agents directory named after one of these overrides the policy,
# not an agent.
BUILTIN_APPROVAL_POLICIES: dict[str, AgentProfile] = {
    ApprovalPolicyName.ASK: ASK,
    ApprovalPolicyName.ACCEPT_EDITS: ACCEPT_EDITS,
    ApprovalPolicyName.SMART_APPROVE: SMART_APPROVE,
    ApprovalPolicyName.AUTO_APPROVE: AUTO_APPROVE,
}

# Builtin modes dropped from the product, mapped to the policy a config that still
# names one as `default_agent` starts on. Plan was read-only: ask runs no tool
# without approval, so the fallback grants no permission the user did not have.
REMOVED_BUILTIN_AGENTS: dict[str, str] = {"plan": ApprovalPolicyName.ASK}

# Builtin agents dropped from the product. A config that still names one as
# `default_agent` starts on the default agent, unless a custom agent took its name.
RETIRED_BUILTIN_AGENTS: frozenset[str] = frozenset({"lean"})
