"""Persist MCP server and connector enable/disable settings."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from vibe.core.config import VibeConfigSchema
from vibe.core.config.mcp_servers import MCP_DISABLED_MESSAGE
from vibe.core.config.orchestrator import ConfigOrchestrator
from vibe.core.config.types import ConcurrencyConflictError
from vibe.core.utils.matching import has_unparsable_regex, name_matches


def updated_tool_list(tools: list[str], name: str, disabled: bool) -> list[str]:
    if disabled:
        return list(dict.fromkeys([*tools, name]))
    return [tool for tool in tools if tool != name]


def _global_filter_blocks(
    config: VibeConfigSchema,
    *,
    tool_name: str,
    published_name: str,
    unparsable_disables: bool,
) -> str | None:
    """Why ``enabled_tools``/``disabled_tools`` keep ``published_name`` off, if they do."""
    # unparsable_disables mirrors the MCP filter, which hides every tool on a broken re: pattern.
    if config.enabled_tools and not name_matches(published_name, config.enabled_tools):
        reason = "your enabled_tools setting does not match"
    elif config.disabled_tools and name_matches(published_name, config.disabled_tools):
        reason = "your disabled_tools setting matches"
    elif unparsable_disables and has_unparsable_regex(config.disabled_tools):
        reason = "your disabled_tools setting has an invalid re: pattern, which hides"
    else:
        return None
    return (
        f"'{tool_name}' stays off: {reason} {published_name}. "
        "Change enabled_tools/disabled_tools to turn it on."
    )


async def persist_mcp_toggle(
    orchestrator: ConfigOrchestrator[VibeConfigSchema],
    *,
    name: str,
    is_connector: bool,
    disabled: bool,
    tool_name: str | None = None,
    published_name: str | None = None,
    preflight: Callable[[VibeConfigSchema], Awaitable[None]] | None = None,
) -> None:
    cleared = False

    def toggled(tools: list[str], tool: str) -> list[str]:
        nonlocal cleared
        cleared = tool in tools
        return updated_tool_list(tools, tool, disabled)

    async def checked(candidate: VibeConfigSchema) -> None:
        nonlocal cleared
        own_entry_cleared, cleared = cleared, False
        # Refuse only an enable that changes nothing; clearing the entry's own disabled_tools persists.
        if not (
            own_entry_cleared or disabled or tool_name is None or published_name is None
        ):
            blocked = _global_filter_blocks(
                candidate,
                tool_name=tool_name,
                published_name=published_name,
                unparsable_disables=not is_connector,
            )
            if blocked is not None:
                raise ValueError(blocked)
        if preflight is not None:
            await preflight(candidate)

    if is_connector:
        await _persist_connector_toggle(
            orchestrator,
            name=name,
            disabled=disabled,
            tool_name=tool_name,
            toggled=toggled,
            preflight=checked,
        )
        return
    if not orchestrator.config.enable_mcp:
        raise ValueError(MCP_DISABLED_MESSAGE)
    await _persist_server_toggle(
        orchestrator,
        name=name,
        disabled=disabled,
        tool_name=tool_name,
        toggled=toggled,
        preflight=checked,
    )


async def _persist_server_toggle(
    orchestrator: ConfigOrchestrator[VibeConfigSchema],
    *,
    name: str,
    disabled: bool,
    tool_name: str | None,
    toggled: Callable[[list[str], str], list[str]],
    preflight: Callable[[VibeConfigSchema], Awaitable[None]],
) -> None:
    def mutate(raw_servers: Any) -> list[dict[str, Any]]:
        if not isinstance(raw_servers, list):
            raise ValueError("Cannot update mcp_servers: expected a list.")
        servers = [item for item in raw_servers if isinstance(item, dict)]
        for server in servers:
            if server.get("name") != name:
                continue
            if tool_name is not None:
                server["disabled_tools"] = toggled(
                    server.get("disabled_tools", []), tool_name
                )
            else:
                server["disabled"] = disabled
            return servers
        return raw_servers

    mutation = await orchestrator.mutate_field(
        "/mcp_servers", mutate, default=[], preflight=preflight
    )
    _raise_persistence_failure("/mcp_servers", mutation.failures)


async def _persist_connector_toggle(
    orchestrator: ConfigOrchestrator[VibeConfigSchema],
    *,
    name: str,
    disabled: bool,
    tool_name: str | None,
    toggled: Callable[[list[str], str], list[str]],
    preflight: Callable[[VibeConfigSchema], Awaitable[None]],
) -> None:
    def mutate(raw_connectors: Any) -> list[dict[str, Any]]:
        if not isinstance(raw_connectors, list):
            raise ValueError("Cannot update connectors: expected a list.")
        connectors = [item.copy() for item in raw_connectors if isinstance(item, dict)]
        for connector in connectors:
            if connector.get("name") != name:
                continue
            if tool_name is not None:
                connector["disabled_tools"] = toggled(
                    connector.get("disabled_tools", []), tool_name
                )
            else:
                connector["disabled"] = disabled
            break
        else:
            connector: dict[str, Any] = {"name": name}
            if tool_name is not None:
                connector["disabled_tools"] = toggled([], tool_name)
            else:
                connector["disabled"] = disabled
            connectors.append(connector)
        return connectors

    mutation = await orchestrator.mutate_field(
        "/connectors", mutate, default=[], preflight=preflight
    )
    _raise_persistence_failure("/connectors", mutation.failures)


def _raise_persistence_failure(path: str, failures: list[BaseException]) -> None:
    if not failures:
        return
    failure = failures[0]
    if isinstance(failure, ConcurrencyConflictError):
        raise failure
    raise ValueError(f"Failed to persist {path}: {failure}") from failure


__all__ = ["persist_mcp_toggle", "updated_tool_list"]
