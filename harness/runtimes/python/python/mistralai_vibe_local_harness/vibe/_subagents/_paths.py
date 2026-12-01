"""Session API agent paths of the root session and its subagents."""

from __future__ import annotations

ROOT_AGENT_PATH = "/root"


def agent_path(agent_name: str) -> str:
    # Subagents are one level deep in this Runtime.
    return f"{ROOT_AGENT_PATH}/{agent_name}"


__all__ = ["ROOT_AGENT_PATH", "agent_path"]
