from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from pydantic import JsonValue
import pytest

from vibe.app_server.approvals.policy import GatedCall, GitHold, RuleOutcome
from vibe.app_server.smart_approve._guards import Guard, guard_of

_HOOKS = "This writes /work/.vibe/hooks.toml, which decides what runs later."
_OUTSIDE = "This writes /outside/x, outside the session's writable roots."
_UNPLACED = (
    "This writes $OUT/x, which cannot be checked against the session's writable "
    "roots before it runs."
)
_DUMP = "This command prints all of .env."


def _call(tool_id: str, arguments: Mapping[str, JsonValue]) -> GatedCall:
    return GatedCall(
        session_id="s",
        root_session_id="s",
        turn_id="t",
        tool_call_id="c",
        tool_name=tool_id.rpartition(".")[2],
        tool_id=tool_id,
        arguments=arguments,
        can_ask_user=True,
    )


def _rules(**fields: Any) -> RuleOutcome:
    return RuleOutcome(**{
        "allowed_by": None,
        "shell_write_paths": (),
        "unplaced_shell_writes": (),
        "writable_roots": ("/work",),
        "project_roots": ("/work",),
        **fields,
    })


def _write(path: str) -> GatedCall:
    return _call("file_system.write_file", {"path": path, "content": "x"})


def _bash(command: str) -> GatedCall:
    return _call("file_system.bash", {"command": command})


@pytest.mark.parametrize(
    ("call", "rules", "guard"),
    [
        pytest.param(_bash("npm test"), _rules(), None, id="unguarded"),
        pytest.param(
            _write("/work/.vibe/hooks.toml"), _rules(), Guard(_HOOKS), id="protected"
        ),
        pytest.param(
            _bash("cp a /outside/x"),
            _rules(shell_write_paths=("/outside/x",)),
            Guard(_OUTSIDE),
            id="outside-roots",
        ),
        pytest.param(
            _bash("cp a $OUT/x"),
            _rules(unplaced_shell_writes=("$OUT/x",)),
            Guard(_UNPLACED),
            id="unplaced",
        ),
        pytest.param(
            _bash("cat .env"),
            _rules(shell_read_allowlisted=True, secret_dump="prints all of .env"),
            Guard(_DUMP),
            id="secret-dump",
        ),
        pytest.param(
            _bash("cp .env /outside/x"),
            _rules(
                shell_write_paths=("/outside/x",),
                unplaced_shell_writes=("$OUT/x",),
                secret_dump="prints all of .env",
            ),
            Guard(f"{_OUTSIDE} {_DUMP}"),
            id="first-write-guard-then-dump",
        ),
        pytest.param(
            _bash("git push --force"),
            _rules(git_hold=GitHold("This force-pushes.", can_remember=True)),
            Guard("This force-pushes.", can_remember=True),
            id="push-that-may-be-remembered",
        ),
        pytest.param(
            _bash("git push --force"),
            _rules(
                git_hold=GitHold("This force-pushes.", can_remember=True),
                secret_dump="prints all of .env",
            ),
            Guard(f"This force-pushes. {_DUMP}"),
            id="push-with-dump",
        ),
        pytest.param(
            _bash("cp a /outside/x"),
            _rules(
                shell_write_paths=("/outside/x",),
                git_hold=GitHold("This force-pushes.", can_remember=True),
            ),
            Guard(_OUTSIDE),
            id="write-before-push",
        ),
        pytest.param(
            _bash("cp a /outside/\x1b[31mx"),
            _rules(shell_write_paths=("/outside/\x1b[31mx",)),
            Guard(
                "This writes /outside/\\x1b[31mx, outside the session's writable roots."
            ),
            id="control-characters-escaped",
        ),
    ],
)
def test_guard_of_follows_the_local_runtimes_order(
    call: GatedCall, rules: RuleOutcome, guard: Guard | None
) -> None:
    assert guard_of(call, rules) == guard


@pytest.mark.parametrize(
    ("allowed_by", "held"), [("rules", False), (None, True), ("session_grant", True)]
)
def test_only_a_powershell_line_the_rules_allow_skips_the_protected_path(
    allowed_by: Any, held: bool
) -> None:
    guard = guard_of(
        _bash("Set-Content ~/.bashrc x"), _rules(allowed_by=allowed_by, powershell=True)
    )

    assert (guard is not None) == held


def test_a_powershell_line_the_rules_allow_is_still_held_for_an_outside_write() -> None:
    guard = guard_of(
        _bash("Set-Content /outside/x y"),
        _rules(allowed_by="rules", powershell=True, shell_write_paths=("/outside/x",)),
    )

    assert guard == Guard(_OUTSIDE)


def test_a_write_the_runtime_resolved_to_a_protected_file_is_guarded() -> None:
    guard = guard_of(
        replace(_write("notes.toml"), resolved_path="/work/.vibe/hooks.toml"), _rules()
    )

    assert guard == Guard(_HOOKS)


def test_a_resolved_path_does_not_guard_a_shell_line() -> None:
    assert (
        guard_of(replace(_bash("ls"), resolved_path="/work/.vibe/hooks.toml"), _rules())
        is None
    )


@pytest.mark.parametrize(
    ("call", "resolved_path"),
    [
        (_write("/work/.vibe/skills/review/SKILL.md"), None),
        (_write("/work/.vibe/agents/reviewer.toml"), None),
        (_write(".vibe/skills/review/SKILL.md"), "/work/.vibe/skills/review/SKILL.md"),
        (_write("/work/.vibe/skills/my skill/../../hooks.toml"), None),
        (_write("/work/.vibe/hooks.toml"), None),
        (_bash("echo x > /work/.vibe/skills/review/SKILL.md"), None),
    ],
)
def test_a_protected_write_may_never_be_remembered(
    call: GatedCall, resolved_path: str | None
) -> None:
    guard = guard_of(replace(call, resolved_path=resolved_path), _rules())

    assert guard is not None
    assert not guard.can_remember
