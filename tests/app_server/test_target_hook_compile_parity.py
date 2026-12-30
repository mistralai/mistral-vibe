"""Parity test: the app-server target compile produces the same hooks as the local
runtime's compile for the same declarations.
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("mistralai_vibe_local_harness.vibe")

from mistralai_vibe_local_harness.vibe import (
    ForeignHookDefinition as LocalForeignHookDefinition,
    compile_foreign_hooks,
)
from vibe.app_server._hook_compile import ForeignHookDefinition, compile_target_hooks
from vibe.app_server._runtime import _foreign_hook_definitions
from vibe.core.hooks.models import HookConfig, HookConfigResult, HookType

CASES = [
    ForeignHookDefinition(
        source="project",
        name="guard",
        point="pre_tool",
        command="echo guard",
        match="bash",
        order=0,
        timeout_s=30.0,
        strict=True,
    ),
    ForeignHookDefinition(
        source="project", name="note", point="post_tool", command="echo note", order=1
    ),
    ForeignHookDefinition(
        source="user",
        name="ctx",
        point="pre_agent",
        command="echo ctx",
        match="re:.*",
        order=2,
    ),
    ForeignHookDefinition(
        source="user", name="llm-pre", point="pre_llm", command="echo pre", order=3
    ),
    ForeignHookDefinition(
        source="plugin:proj",
        name="plug",
        point="post_agent",
        command="echo plug",
        match="main",
        order=4,
        timeout_s=5.0,
    ),
    ForeignHookDefinition(
        source="managed",
        name="llm-post",
        point="post_llm",
        command="echo post",
        order=5,
    ),
]


def test_target_compile_matches_local_compile_field_by_field() -> None:
    local = compile_foreign_hooks(
        [
            LocalForeignHookDefinition(
                source=d.source,
                name=d.name,
                point=d.point,
                command=d.command,
                match=d.match,
                order=d.order,
                timeout_s=d.timeout_s,
                strict=d.strict,
            )
            for d in CASES
        ],
        tool_catalog=lambda: [],
    )
    target = compile_target_hooks(CASES)

    # Same binding ids, points and orders, in the same order.
    assert [(b.id, b.point, b.order) for b in target.bindings] == [
        (b.id, b.point, b.order) for b in local.bindings
    ]
    # Same specs field by field (the local HookSpec carries the same fields).
    assert len(target.specs) == len(local.specs)
    for ts, ls in zip(target.specs, local.specs, strict=False):
        assert (
            ts.id,
            ts.point,
            ts.order,
            ts.name,
            ts.command,
            ts.match,
            ts.timeout_s,
            ts.strict,
        ) == (
            ls.id,
            ls.point,
            ls.order,
            ls.name,
            ls.command,
            ls.match,
            ls.timeout_s,
            ls.strict,
        )


def test_target_compile_rejects_duplicate_binding_ids() -> None:
    dup = [
        ForeignHookDefinition(
            source="project", name="a", point="pre_tool", command="x"
        ),
        ForeignHookDefinition(
            source="project", name="a", point="post_tool", command="y"
        ),
    ]
    with pytest.raises(ValueError, match="duplicate hook binding id"):
        compile_target_hooks(dup)


def test_target_compile_rejects_unknown_point() -> None:
    with pytest.raises(ValueError, match="unknown authorable hook point"):
        compile_target_hooks([
            ForeignHookDefinition(source="u", name="a", point="nope", command="x")
        ])


def test_shared_definitions_use_the_app_server_definition(tmp_path: Path) -> None:
    result = HookConfigResult(
        hooks=[
            HookConfig(
                name="guard", type=HookType.PRE_TOOL, command="echo guard", match="bash"
            )
        ],
        issues=[],
    )

    definitions = _foreign_hook_definitions(result, cwd=tmp_path)
    compiled = compile_target_hooks(definitions)

    assert all(type(definition) is ForeignHookDefinition for definition in definitions)
    assert not any(
        type(definition) is LocalForeignHookDefinition for definition in definitions
    )
    assert [(binding.id, binding.point) for binding in compiled.bindings] == [
        (f"{tmp_path}:guard", "pre_tool_call")
    ]
