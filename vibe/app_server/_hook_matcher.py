"""Call-time matching of a command hook's ``match`` against a tool or an agent.

The app server's copy of the local runtime's matcher, for the hooks it runs itself:
a target Session's turn hooks (``_target_hooks``) and the Host's lifecycle hooks
(``_host_hooks``). The local runtime keeps its own copy, which its Sessions use.

The glob dialect is :mod:`fnmatch`, case-insensitive and anchored, so ``*``, ``?``
and ``[...]`` behave as in ``hooks.toml``'s documentation. ``re:<regex>`` selects
the regex dialect instead. A ``pre_agent`` or ``post_agent`` hook's ``match`` uses
the same dialect against the agent whose turn it is: its agent configuration name
and, for a main session (a root session or a fork), the ``main`` alias.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from fnmatch import fnmatch
import re

_MATCH_ALL = "*"
_REGEX_PREFIX = "re:"

# The alias every main session (a root session or a fork) answers to, whatever agent
# it runs, so a post_agent hook can target the user's agent but not its subagents.
MAIN_AGENT_ALIAS = "main"

# What the model calls each builtin: the name a user reads off the tool list and
# writes in ``match``, which is often neither the qualified name nor its leaf.
_BUILTIN_MODEL_NAMES: dict[str, tuple[str, ...]] = {
    "self.wait": ("wait",),
    "self.sleep": ("sleep",),
    "file_system.read_file": ("read_file",),
    "file_system.write_file": ("write_file",),
    "file_system.edit": ("edit",),
    "file_system.bash": ("bash",),
    "skill.read": ("skill",),
    "process.start": ("process_start",),
    "process.output": ("process_output",),
    "process.write": ("process_write",),
    "process.list": ("process_list",),
    "process.stop": ("process_stop",),
    "agents.list_configs": ("agents_list_configs",),
    "agents.list": ("agents_list",),
    "agents.spawn": ("agents_spawn",),
    "agents.send_message": ("agents_send_message",),
    "agents.interrupt": ("agents_interrupt",),
    # Deprecated: retired `subagent.*` spellings, kept only so hooks still match
    # replayed calls. Use the `agents.*` entries above.
    "subagent.list": ("agent_list",),
    "subagent.spawn": ("agent_spawn",),
    "subagent.wait": ("agent_wait",),
    "subagent.send_message": ("agent_message",),
    "subagent.interrupt": ("agent_interrupt",),
    "subagent.stop": ("agent_stop",),
}


def model_called_tool_name(name: str) -> str:
    """The qualified name of a builtin the model called by its model name (``bash``
    is ``file_system.bash``); any other name as the model wrote it.
    """
    for qualified, names in _BUILTIN_MODEL_NAMES.items():
        if name in names:
            return qualified
    return name


def match_predicate(match: str | None) -> Callable[[str], bool]:
    if match is None or match == _MATCH_ALL:
        return lambda _name: True

    if match.startswith(_REGEX_PREFIX):
        try:
            compiled = re.compile(match[len(_REGEX_PREFIX) :], re.IGNORECASE)
        except re.error:
            # The CLI reports the bad pattern; a hook that matches nothing beats one
            # that raises on every tool call.
            return lambda _name: False
        return lambda name: compiled.fullmatch(name) is not None

    pattern = match.lower()
    return lambda name: fnmatch(name.lower(), pattern)


def _candidate_names(qualified_name: str) -> tuple[str, ...]:
    leaf = qualified_name.rsplit(".", 1)[-1]
    # The underscore-joined form is what legacy published MCP tools under.
    names = {qualified_name, leaf, qualified_name.replace(".", "_")}
    names.update(_BUILTIN_MODEL_NAMES.get(qualified_name, ()))
    return tuple(names)


def selects_tool(predicate: Callable[[str], bool], qualified_name: str) -> bool:
    return any(predicate(name) for name in _candidate_names(qualified_name))


def _is_unscoped(match: str | None) -> bool:
    return match is None or match == _MATCH_ALL


def _agent_candidate_names(name: str | None, *, main: bool) -> tuple[str, ...]:
    # A subagent configuration spelled like the alias must not pass for the main agent.
    names = (
        ()
        if name is None or (not main and name.casefold() == MAIN_AGENT_ALIAS)
        else (name,)
    )
    return (*names, MAIN_AGENT_ALIAS) if main else names


def selects_agent(match: str | None, name: str | None, *, main: bool) -> bool:
    """Whether a turn hook's ``match`` selects the agent named ``name``.

    An unscoped hook (no ``match``, or ``*``) selects every agent, including one
    whose name is unknown; any other pattern needs a candidate name to match.
    """
    if _is_unscoped(match):
        return True
    predicate = match_predicate(match)
    return any(
        predicate(candidate) for candidate in _agent_candidate_names(name, main=main)
    )


def count_scoped_post_agent_matches(matches: Iterable[str | None]) -> tuple[int, int]:
    """Count scoped ``post_agent`` hook patterns (``match`` other than ``*``)
    and those selecting the ``main`` session alias.
    """
    scoped = [match for match in matches if not _is_unscoped(match)]
    targeting_main = sum(1 for match in scoped if selects_agent(match, None, main=True))
    return len(scoped), targeting_main
