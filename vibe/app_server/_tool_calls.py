"""One call of a tool the app server runs, and its outcome, in neutral terms.

Vibe's own tools and the tools a client provides run here, whichever runtime
asked for the call: the local runtime through a provided-tool executor, or any
runtime through a ``client_tool`` callback of the Session API. Each side turns
its own request into a ``ToolCall`` and the ``ToolOutcome`` back into its own
reply, so the tools never depend on a runtime's types.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field

from pydantic import JsonValue


@dataclass(frozen=True, slots=True)
class ToolCall:
    """One call. ``invocation_id`` is unique to the call and stable if the call
    is asked again, so a tool can tell a repeat from a new call; ``tool_call_id``
    is the model's ID of the call.
    """

    invocation_id: str
    tool_call_id: str
    turn_id: str
    group: str
    tool: str
    arguments: Mapping[str, JsonValue] = field(default_factory=dict)

    @property
    def name(self) -> str:
        return f"{self.group}.{self.tool}"


@dataclass(frozen=True, slots=True)
class ToolSucceeded:
    """A result. The model reads ``text``; ``output`` is the structured result
    and ``meta`` stays with it for the Session's readers. None and an empty
    ``meta`` both mean no metadata; the local runtime's provided-tool events
    leave out ``_meta`` for None only to keep the bytes they always had.
    """

    text: str
    output: JsonValue = None
    meta: Mapping[str, JsonValue] | None = None


@dataclass(frozen=True, slots=True)
class ToolFailed:
    """A call that failed; the model reads ``message``."""

    code: str
    message: str
    details: JsonValue = None


type ToolOutcome = ToolSucceeded | ToolFailed

type ToolRunner = Callable[[ToolCall], Awaitable[ToolOutcome]]
"""Runs the calls of one Session."""

type ToolRunnerFactory = Callable[[str], ToolRunner]
"""Builds the runner of one Session, by Session ID."""

type SessionToolRunner = Callable[[str, ToolCall], Awaitable[ToolOutcome]]
"""Runs one call that a Session of a tree made, by Session ID."""


@dataclass(frozen=True, slots=True)
class AppServerTools:
    """The tools the app server runs for a Session tree.

    ``runners`` builds the runner of each namespace's tools for one Session.
    ``root_only`` names the tools (``namespace.tool``) that only the root
    Session may call: the Session API offers a Session's tools to its
    subagents too, so a subagent's call of one is refused.
    """

    runners: Mapping[str, ToolRunnerFactory]
    root_only: frozenset[str] = frozenset()

    def owns(self, namespace: str) -> bool:
        return namespace in self.runners

    def session_runner(self, root_session_id: str) -> SessionToolRunner:
        """Run the calls of a root Session and its subagents."""
        built: dict[tuple[int, str], ToolRunner] = {}

        async def run(session_id: str, call: ToolCall) -> ToolOutcome:
            if session_id != root_session_id and call.name in self.root_only:
                return ToolFailed(
                    "tool_failed", f"Only the main agent can call {call.name}"
                )
            factory = self.runners.get(call.group)
            if factory is None:
                return ToolFailed("client_tool_unknown", f"No tool {call.name}")
            # One runner per Session: it keeps the Session's state between calls.
            key = (id(factory), session_id)
            runner = built.get(key)
            if runner is None:
                runner = built[key] = factory(session_id)
            return await runner(call)

        return run


__all__ = [
    "AppServerTools",
    "SessionToolRunner",
    "ToolCall",
    "ToolFailed",
    "ToolOutcome",
    "ToolRunner",
    "ToolRunnerFactory",
    "ToolSucceeded",
]
