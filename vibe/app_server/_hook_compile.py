"""Compile user hook declarations into target-Session bindings and specs."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from vibe.app_server._client_hooks import ClientHooks
from vibe.app_server._hook_process import (
    HookProcess,
    HookProcessLike,
    HookProcessResolver,
)
from vibe.app_server._host_hooks import SESSION_START_CONTEXT_BINDING_ID

# Authorable point names and their hook points; identical to the local runtime's
# table, so the same hooks.toml compiles to the same bindings.
_AUTHORABLE_POINTS: dict[str, str] = {
    "pre_tool": "pre_tool_call",
    "post_tool": "post_tool_call",
    "pre_agent": "pre_agent_turn",
    "pre_llm": "pre_llm_call",
    "post_llm": "post_llm_call",
    "post_agent": "post_agent_turn",
}

_DEFAULT_TIMEOUT_S = 60.0

__all__ = [
    "CompiledTargetHooks",
    "ForeignHookDefinition",
    "TargetHookBinding",
    "TargetHookSpec",
    "compile_target_hooks",
    "merge_client_hooks",
    "session_start_context_target_binding",
    "with_session_start_context",
]


@dataclass(frozen=True, slots=True)
class ForeignHookDefinition:
    """A hook declaration, the input ``compile_target_hooks`` reads."""

    name: str
    point: str
    command: str
    source: str = "user"
    match: str | None = None
    order: int = 0
    timeout_s: float = _DEFAULT_TIMEOUT_S
    strict: bool = False
    cwd: Path | None = None
    env: Mapping[str, str] = field(default_factory=dict)
    process: HookProcessResolver | None = None


@dataclass(frozen=True, slots=True)
class TargetHookBinding:
    """A target Session's hook binding: no selector, ``match`` applies at call time."""

    id: str
    point: str
    order: int


@dataclass(frozen=True, slots=True)
class TargetHookSpec:
    """One compiled command hook."""

    id: str
    point: str
    order: int
    name: str
    command: str
    match: str | None = None
    timeout_s: float = _DEFAULT_TIMEOUT_S
    strict: bool = False
    process: HookProcessLike | HookProcessResolver = field(default_factory=HookProcess)


@dataclass(frozen=True, slots=True)
class CompiledTargetHooks:
    """A target Session context's compiled hooks: bindings and command-hook specs."""

    bindings: tuple[TargetHookBinding, ...] = ()
    specs: tuple[TargetHookSpec, ...] = ()


def binding_id(source: str, name: str) -> str:
    # Excludes execution order: bindings are re-attached by id on resume, so
    # reordering hooks.toml must not change an existing hook's id.
    return f"{source}:{name}"


def compile_target_hooks(
    definitions: Sequence[ForeignHookDefinition],
) -> CompiledTargetHooks:
    """Compile ``definitions`` into target-Session bindings and specs.

    ``match`` binds and is applied at call time by the runner, so every
    declaration produces a binding.
    """
    bindings: list[TargetHookBinding] = []
    specs: list[TargetHookSpec] = []
    seen: set[str] = set()

    for definition in definitions:
        point = _AUTHORABLE_POINTS.get(definition.point)
        if point is None:
            raise ValueError(f"unknown authorable hook point {definition.point!r}")

        bid = binding_id(definition.source, definition.name)
        if bid in seen:
            raise ValueError(f"duplicate hook binding id {bid!r}")
        seen.add(bid)

        bindings.append(TargetHookBinding(id=bid, point=point, order=definition.order))
        specs.append(
            TargetHookSpec(
                id=bid,
                point=point,
                order=definition.order,
                name=definition.name,
                command=definition.command,
                match=definition.match,
                timeout_s=definition.timeout_s,
                strict=definition.strict,
                process=definition.process
                or HookProcess(cwd=definition.cwd, env=definition.env),
            )
        )

    return CompiledTargetHooks(bindings=tuple(bindings), specs=tuple(specs))


def session_start_context_target_binding(order: int) -> TargetHookBinding:
    """The target-shaped binding for the builtin session_start context hook.

    ``_target_hooks`` special-cases its id, so it needs no spec.
    """
    return TargetHookBinding(
        id=SESSION_START_CONTEXT_BINDING_ID, point="pre_agent_turn", order=order
    )


def with_session_start_context(
    hooks: CompiledTargetHooks, session_hooks: Any
) -> CompiledTargetHooks:
    """Bind the builtin hook that hands session_start context to the next message.

    After the user's own pre_agent hooks, when the session has session_start hooks.
    """
    if not session_hooks.session_start:
        return hooks
    order = max((binding.order for binding in hooks.bindings), default=-1) + 1
    return CompiledTargetHooks(
        bindings=(*hooks.bindings, session_start_context_target_binding(order)),
        specs=hooks.specs,
    )


def merge_client_hooks(
    hooks: CompiledTargetHooks, client_hooks: ClientHooks | None
) -> CompiledTargetHooks:
    """Merge client-callback hook bindings into a target Session's compiled hooks.

    Only the binding is merged: the callable resolves from context.client_hooks at
    run time (see _target_hooks). Client hooks run after user/plugin hooks and
    before ``builtin:*``; prior ``client:*`` bindings are replaced in place, so
    re-merging never duplicates them.
    """
    if client_hooks is None or not client_hooks.specs:
        return hooks

    remaining = [b for b in hooks.bindings if not b.id.startswith("client:")]
    non_builtin = [b for b in remaining if not b.id.startswith("builtin:")]
    builtin = [b for b in remaining if b.id.startswith("builtin:")]
    base_order = max((b.order for b in non_builtin), default=-1) + 1
    new_bindings = [
        TargetHookBinding(
            id=spec.binding_id, point=spec.point, order=base_order + index
        )
        for index, spec in enumerate(client_hooks.specs)
    ]
    builtin_base = base_order + len(new_bindings)
    reordered_builtin = [
        TargetHookBinding(id=b.id, point=b.point, order=builtin_base + index)
        for index, b in enumerate(builtin)
    ]
    return CompiledTargetHooks(
        bindings=(*non_builtin, *new_bindings, *reordered_builtin), specs=hooks.specs
    )
