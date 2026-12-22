from __future__ import annotations

from typing import Any

import pytest

from vibe.core.config._migration import (
    BASH_READ_ONLY_MIGRATION,
    HISTORICAL_SHELL_DEFAULT_ALLOWLISTS,
    _current_shell_default_allowlists,
    migrate_config,
)
from vibe.core.tools.builtins import bash, experimental_bash
from vibe.core.tools.builtins.bash import _get_default_allowlist

_FIRST_PUBLIC_DEFAULT = [
    "cat", "echo", "file", "find", "git diff", "git log", "git status", "head",
    "ls", "pwd", "stat", "tail", "tree", "uname", "wc", "which", "whoami",
]  # fmt: skip


def _config(tool: str, **fields: Any) -> dict[str, Any]:
    return {"applied_migrations": [BASH_READ_ONLY_MIGRATION], "tools": {tool: fields}}


def _frozen(tool: str, past_default: frozenset[str], *added: str) -> list[str]:
    current = _current_shell_default_allowlists()[tool]
    return sorted({*past_default, *current, *added})


@pytest.mark.parametrize("tool", ["bash", "git_bash", "powershell"])
@pytest.mark.parametrize(
    "past_default", HISTORICAL_SHELL_DEFAULT_ALLOWLISTS, ids=lambda h: str(len(h))
)
def test_a_frozen_default_allowlist_is_unfrozen_into_the_users_additions(
    tool: str, past_default: frozenset[str]
) -> None:
    data = _config(tool, allowlist=_frozen(tool, past_default, "npm test", "uv run"))

    assert migrate_config(data, user_layer=True)

    assert "allowlist" not in data["tools"][tool]
    assert data["tools"][tool]["allowlist_extra"] == ["npm test", "uv run"]


def test_an_allowlist_missing_a_current_default_entry_stays() -> None:
    allowlist = sorted(
        {*_get_default_allowlist(), "npm test"} - {"find", "less", "grep"}
    )
    data = _config("bash", allowlist=allowlist)

    migrate_config(data, user_layer=True)

    assert data["tools"]["bash"]["allowlist"] == allowlist


def test_a_list_frozen_again_by_an_older_build_is_unfrozen_again() -> None:
    data = _config("bash", allowlist=_frozen("bash", frozenset(), "make"))
    migrate_config(data, user_layer=True)
    assert not migrate_config(data, user_layer=True)
    data["tools"]["bash"]["allowlist"] = _frozen("bash", frozenset(), "cargo")

    migrate_config(data, user_layer=True)

    assert data["tools"]["bash"] == {"allowlist_extra": ["cargo", "make"]}


def test_a_project_config_is_never_unfrozen() -> None:
    allowlist = _frozen("bash", frozenset(), "make")
    data = _config("bash", allowlist=allowlist)

    migrate_config(data, user_layer=False)

    assert data["tools"]["bash"]["allowlist"] == allowlist


def test_entries_the_current_default_holds_are_not_kept_as_additions() -> None:
    data = _config("bash", allowlist=_frozen("bash", frozenset(), "make"))

    migrate_config(data, user_layer=True)

    assert data["tools"]["bash"]["allowlist_extra"] == ["make"]


def test_a_frozen_copy_with_nothing_added_leaves_no_bash_section_entry() -> None:
    data = _config(
        "bash",
        allowlist=_frozen("bash", frozenset(_FIRST_PUBLIC_DEFAULT)),
        permission="ask",
    )

    migrate_config(data, user_layer=True)

    assert data["tools"]["bash"] == {"permission": "ask"}


def test_existing_additions_are_kept_alongside_the_unfrozen_ones() -> None:
    data = _config(
        "bash",
        allowlist=_frozen("bash", frozenset(), "make"),
        allowlist_extra=["cargo build"],
    )

    migrate_config(data, user_layer=True)

    assert data["tools"]["bash"]["allowlist_extra"] == ["cargo build", "make"]


def test_a_short_custom_allowlist_stays_after_the_read_only_merge() -> None:
    data = {"tools": {"bash": {"allowlist": ["echo", "git commit"]}}}

    migrate_config(data, user_layer=True)

    assert "git commit" in data["tools"]["bash"]["allowlist"]
    assert "allowlist_extra" not in data["tools"]["bash"]


def test_a_config_without_a_shell_allowlist_is_left_alone() -> None:
    data: dict[str, Any] = {"tools": {"bash": {"permission": "always"}}}

    assert not migrate_config(data, user_layer=True)


@pytest.mark.parametrize("windows", [False, True])
def test_every_current_shell_default_is_listed_as_a_past_default(
    windows: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bash, "uses_posix_shell", lambda: not windows)
    monkeypatch.setattr(experimental_bash, "is_windows", lambda: windows)

    for current in _current_shell_default_allowlists().values():
        assert frozenset(current) in HISTORICAL_SHELL_DEFAULT_ALLOWLISTS


def test_a_frozen_allowlist_beside_a_string_allowlist_extra_stays() -> None:
    allowlist = _frozen("bash", frozenset(), "make")
    data = _config("bash", allowlist=allowlist, allowlist_extra="npm test")

    assert not migrate_config(data, user_layer=True)

    assert data["tools"]["bash"] == {
        "allowlist": allowlist,
        "allowlist_extra": "npm test",
    }
