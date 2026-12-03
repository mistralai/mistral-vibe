from __future__ import annotations

import pytest

from vibe.core.tools.base import ToolPermission
from vibe.core.tools.permissions import (
    ApprovedRule,
    PermissionScope,
    PermissionStore,
    RequiredPermission,
)
from vibe.permissions import PathGrantScope, path_grant_pattern


class TestPermissionStore:
    def test_covers_returns_false_when_empty(self):
        store = PermissionStore()
        rp = RequiredPermission(
            scope=PermissionScope.COMMAND_PATTERN,
            invocation_pattern="npm install foo",
            session_pattern="npm install *",
            label="npm install *",
        )

        assert not store.covers("bash", rp)

    def test_covers_returns_true_after_matching_rule_added(self):
        store = PermissionStore()
        store.add_rule(
            ApprovedRule(
                tool_name="bash",
                scope=PermissionScope.COMMAND_PATTERN,
                session_pattern="npm install *",
            )
        )
        rp = RequiredPermission(
            scope=PermissionScope.COMMAND_PATTERN,
            invocation_pattern="npm install foo",
            session_pattern="npm install *",
            label="npm install *",
        )

        assert store.covers("bash", rp)

    def test_covers_isolates_by_tool_name(self):
        store = PermissionStore()
        store.add_rule(
            ApprovedRule(
                tool_name="bash",
                scope=PermissionScope.COMMAND_PATTERN,
                session_pattern="npm install *",
            )
        )
        rp = RequiredPermission(
            scope=PermissionScope.COMMAND_PATTERN,
            invocation_pattern="npm install foo",
            session_pattern="npm install *",
            label="npm install *",
        )

        assert not store.covers("read", rp)

    def test_tool_permission_round_trip(self):
        store = PermissionStore()
        assert store.get_tool_permission("bash") is None

        store.set_tool_permission("bash", ToolPermission.ALWAYS)

        assert store.get_tool_permission("bash") == ToolPermission.ALWAYS

    @pytest.mark.parametrize(
        ("scope", "covered", "not_covered"),
        [
            (
                PathGrantScope.EXACT,
                "/outside/shared/config[prod].json",
                "/outside/shared/other.json",
            ),
            (
                PathGrantScope.DIRECTORY_RECURSIVE,
                "/outside/shared/private/notes.txt",
                "/outside/sibling/notes.txt",
            ),
        ],
    )
    def test_outside_path_scopes_do_not_overgrant(
        self, scope: PathGrantScope, covered: str, not_covered: str
    ) -> None:
        store = PermissionStore()
        grant_path = (
            "/outside/shared/config[prod].json"
            if scope is PathGrantScope.EXACT
            else "/outside/shared"
        )
        store.add_rule(
            ApprovedRule(
                tool_name="read_file",
                scope=PermissionScope.OUTSIDE_DIRECTORY,
                session_pattern=path_grant_pattern(grant_path, scope),
            )
        )

        def permission(path: str) -> RequiredPermission:
            return RequiredPermission(
                scope=PermissionScope.OUTSIDE_DIRECTORY,
                invocation_pattern=path,
                session_pattern=path_grant_pattern(path, PathGrantScope.EXACT),
                label=path,
            )

        assert store.covers("read_file", permission(covered))
        assert not store.covers("read_file", permission(not_covered))
        assert not store.covers("write_file", permission(covered))

    def test_outside_path_scope_normalizes_traversal_and_windows_case(self) -> None:
        store = PermissionStore()
        store.add_rule(
            ApprovedRule(
                tool_name="read_file",
                scope=PermissionScope.OUTSIDE_DIRECTORY,
                session_pattern=path_grant_pattern(
                    r"C:\Users\Me\Shared", PathGrantScope.DIRECTORY_RECURSIVE
                ),
            )
        )
        permission = RequiredPermission(
            scope=PermissionScope.OUTSIDE_DIRECTORY,
            invocation_pattern=r"c:\users\me\shared\private\..\notes.txt",
            session_pattern="unused",
            label="unused",
        )

        assert store.covers("read_file", permission)

    def test_reset_drops_path_scope_rules(self) -> None:
        store = PermissionStore()
        permission = RequiredPermission(
            scope=PermissionScope.OUTSIDE_DIRECTORY,
            invocation_pattern="/outside/file.txt",
            session_pattern=path_grant_pattern(
                "/outside/file.txt", PathGrantScope.EXACT
            ),
            label="unused",
        )
        store.add_rule(
            ApprovedRule(
                tool_name="read_file",
                scope=permission.scope,
                session_pattern=permission.session_pattern,
            )
        )

        store.reset()

        assert not store.covers("read_file", permission)


@pytest.mark.parametrize(("reads_only", "covered"), [(True, True), (False, False)])
def test_a_read_grant_covers_reads_only(reads_only: bool, covered: bool) -> None:
    store = PermissionStore()
    store.add_rule(
        ApprovedRule(
            tool_name="bash",
            scope=PermissionScope.OUTSIDE_DIRECTORY,
            session_pattern=path_grant_pattern(
                "/outside/notes", PathGrantScope.DIRECTORY_RECURSIVE, reads_only=True
            ),
        )
    )
    rp = RequiredPermission(
        scope=PermissionScope.OUTSIDE_DIRECTORY,
        invocation_pattern="/outside/notes/a.md",
        session_pattern="/outside/notes/a.md",
        label="/outside/notes/a.md",
        reads_only=reads_only,
    )

    assert store.covers("bash", rp) is covered


@pytest.mark.parametrize(
    ("scope", "reads_only", "covered"),
    [
        (PathGrantScope.DIRECTORY_RECURSIVE, True, False),
        (PathGrantScope.DIRECTORY_RECURSIVE, False, False),
        (PathGrantScope.EXACT, False, True),
    ],
)
def test_only_an_exact_grant_covers_a_secret_file(
    scope: PathGrantScope, reads_only: bool, covered: bool
) -> None:
    target = "/outside/repo/.git/config"
    store = PermissionStore()
    store.add_rule(
        ApprovedRule(
            tool_name="bash",
            scope=PermissionScope.OUTSIDE_DIRECTORY,
            session_pattern=path_grant_pattern(
                target if scope is PathGrantScope.EXACT else "/outside/repo",
                scope,
                reads_only=reads_only,
            ),
        )
    )
    rp = RequiredPermission(
        scope=PermissionScope.OUTSIDE_DIRECTORY,
        invocation_pattern=target,
        session_pattern=target,
        label=target,
        reads_only=True,
        secret=True,
    )

    assert store.covers("bash", rp) is covered


@pytest.mark.parametrize(
    ("invocation", "reads_only", "covered"),
    [
        ("gh api repos/o/r/pulls/2/comments", True, True),
        ("gh api -X DELETE repos/o/r/pulls/comments/5", False, False),
    ],
)
def test_a_read_command_grant_covers_reads_only(
    invocation: str, reads_only: bool, covered: bool
) -> None:
    store = PermissionStore()
    store.add_rule(
        ApprovedRule(
            tool_name="bash",
            scope=PermissionScope.COMMAND_PATTERN,
            session_pattern="gh api *",
            reads_only=True,
        )
    )
    rp = RequiredPermission(
        scope=PermissionScope.COMMAND_PATTERN,
        invocation_pattern=invocation,
        session_pattern="gh api *",
        label="gh api *",
        reads_only=reads_only,
    )

    assert store.covers("bash", rp) is covered


def _npm_rule() -> ApprovedRule:
    return ApprovedRule(
        tool_name="bash",
        scope=PermissionScope.COMMAND_PATTERN,
        session_pattern="npm install *",
    )


def _npm_install() -> RequiredPermission:
    return RequiredPermission(
        scope=PermissionScope.COMMAND_PATTERN,
        invocation_pattern="npm install foo",
        session_pattern="npm install *",
        label="npm install *",
    )


def test_a_removed_rule_stops_covering() -> None:
    store = PermissionStore()
    store.add_rule(_npm_rule())

    store.remove_rule(_npm_rule())

    assert not store.covers("bash", _npm_install())


def test_removing_a_rule_added_twice_keeps_the_other_copy() -> None:
    store = PermissionStore()
    store.add_rule(_npm_rule())
    store.add_rule(_npm_rule())

    store.remove_rule(_npm_rule())

    assert store.covers("bash", _npm_install())


def test_removing_a_rule_never_added_changes_nothing() -> None:
    store = PermissionStore()
    store.add_rule(_npm_rule())

    store.remove_rule(_npm_rule().model_copy(update={"session_pattern": "make *"}))

    assert store.covers("bash", _npm_install())


def test_a_cleared_tool_permission_is_unset() -> None:
    store = PermissionStore()
    store.set_tool_permission("bash", ToolPermission.ALWAYS)

    store.clear_tool_permission("bash")
    store.clear_tool_permission("never_set")

    assert store.get_tool_permission("bash") is None
