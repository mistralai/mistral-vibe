"""The gate's rules are the resolver, grants and profiles the local runtime asks today."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import tempfile
from typing import Any

import pytest

from tests.conftest import build_test_vibe_config
from tests.stubs.fake_config_orchestrator import FakeConfigOrchestrator
from vibe.core.config.harness_files import HarnessFilesManager
from vibe.core.tools.manager import ToolManager
from vibe.core.tools.permissions import PermissionStore

pytest.importorskip("mistralai_vibe_local_harness.vibe")

from mistralai_vibe_local_harness.vibe import (
    LocalRuntimeAdapterConfig,
    SessionWorkspace,
    _local_actions,
)
from mistralai_vibe_local_harness.vibe._permissions import PermissionOutcome
from vibe.app_server._unified_permissions import UnifiedPermissionResolver
from vibe.app_server.approvals._rules import (
    ResolverApprovalRules,
    outside_writable_roots,
)


def _rules(
    tmp_path: Path,
    profile_answer: PermissionOutcome | None = None,
    workspace: SessionWorkspace | None = None,
) -> ResolverApprovalRules:
    orchestrator = FakeConfigOrchestrator(build_test_vibe_config())
    store = PermissionStore()
    manager = ToolManager(
        lambda: orchestrator.config,
        defer_mcp=True,
        cwd=tmp_path,
        harness_files=HarnessFilesManager().for_session(tmp_path),
        permission_getter=store.get_tool_permission,
    )
    resolver = UnifiedPermissionResolver(manager, store, orchestrator)

    async def profile_resolver(route: str, arguments: Any) -> PermissionOutcome:
        assert profile_answer is not None
        return profile_answer

    return ResolverApprovalRules(
        lambda: resolver,
        profile_resolver=lambda name: profile_resolver if name == "reviewer" else None,
        builtin_modes=lambda: {"file_system.bash": "ask"},
        provided_modes=lambda: {"client": "allow"},
        provided_default=lambda: "ask",
        roots=lambda: ((str(tmp_path),), (str(tmp_path),)),
        workspace=lambda: workspace,
    )


@pytest.mark.asyncio
async def test_a_session_grant_covers_the_same_command_and_no_other(
    tmp_path: Path,
) -> None:
    """*Prepare*: The rules ask about ``npm test``; the user grants it for the Session.
    *Do*: Ask again about ``npm test --watch`` and about ``rm -rf x``.
    *Assert*: The first is allowed by the grant; the second still asks.
    """
    rules = _rules(tmp_path)
    first = await rules.decide(
        "file_system.bash", {"command": "npm test"}, profile=None
    )
    await rules.grant("file_system.bash", first.required_permissions, permanent=False)

    covered = await rules.decide(
        "file_system.bash", {"command": "npm test --watch"}, profile=None
    )
    other = await rules.decide(
        "file_system.bash", {"command": "rm -rf x"}, profile=None
    )

    assert first.decision == "ask"
    assert first.required_permissions
    assert covered.decision == "allow"
    assert other.decision == "ask"


@pytest.mark.asyncio
async def test_a_subagent_call_goes_through_its_profile_resolver(
    tmp_path: Path,
) -> None:
    rules = _rules(
        tmp_path, PermissionOutcome(decision="deny", reason="profile refuses")
    )

    answer = await rules.decide(
        "file_system.bash", {"command": "ls"}, profile="reviewer"
    )
    unknown = await rules.decide(
        "file_system.bash", {"command": "ls"}, profile="not-a-profile"
    )

    assert (answer.decision, answer.reason) == ("deny", "profile refuses")
    assert unknown.decision != "deny"


def test_modes_and_roots_are_read_live(tmp_path: Path) -> None:
    rules = _rules(tmp_path)

    assert rules.builtin_mode("file_system.bash") == "ask"
    assert rules.builtin_mode("file_system.edit") == "ask"
    assert rules.provided_modes == {"client": "allow"}
    assert rules.roots == ((str(tmp_path),), (str(tmp_path),))


@pytest.mark.asyncio
async def test_the_rules_carry_the_allowlist_match_and_the_secret_print(
    tmp_path: Path,
) -> None:
    """*Prepare*: The resolver for a POSIX session in ``tmp_path``.
    *Do*: Ask the rules about a line that appends to ``~/.zshrc`` and one that
        prints it whole.
    *Assert*: The append is off the read allowlist (no match), the print is
        on it, and the secret print is carried as the resolver reported it.
    """
    rules = _rules(tmp_path)

    append = await rules.decide(
        "file_system.bash", {"command": "echo x >> ~/.zshrc"}, profile=None
    )
    dump = await rules.decide(
        "file_system.bash", {"command": "cat ~/.zshrc"}, profile=None
    )

    assert append.shell_read_allowlisted is False
    assert dump.shell_read_allowlisted
    assert dump.secret_dump is not None
    assert "~/.zshrc" in dump.secret_dump
    assert not dump.powershell


@pytest.mark.asyncio
async def test_the_rules_carry_the_git_hold(tmp_path: Path) -> None:
    rules = _rules(tmp_path)

    forced = await rules.decide(
        "file_system.bash", {"command": "git push --force origin main"}, profile=None
    )
    lease = await rules.decide(
        "file_system.bash",
        {"command": "git push --force-with-lease origin feat:feat"},
        profile=None,
    )
    hooks = await rules.decide(
        "file_system.bash", {"command": "git commit --no-verify -m wip"}, profile=None
    )
    plain = await rules.decide(
        "file_system.bash", {"command": "git push origin feat"}, profile=None
    )

    assert forced.git_hold is not None
    assert forced.git_hold.can_remember is False
    assert forced.git_hold.kind == "risky_push"
    assert lease.git_hold is not None
    assert lease.git_hold.can_remember is True
    assert lease.git_hold.kind == "risky_push"
    assert hooks.git_hold is not None
    assert hooks.git_hold.can_remember is True
    assert hooks.git_hold.kind == "skipped_hooks"
    assert plain.git_hold is None


# Outside every temp dir, so only the roots rule can let a write in them through.
_ROOTS = (Path("/opt/vibe-root/repo"), Path("/opt/vibe-root/docs"))
_OUTSIDE = Path("/opt/vibe-outside/out.txt")


@pytest.mark.asyncio
async def test_the_rules_keep_only_shell_writes_outside_the_workspace_and_temp_dirs(
    tmp_path: Path,
) -> None:
    """*Prepare*: The rules of a Session whose workspace is outside the temp dirs.
    *Do*: Ask about a command that redirects into the workspace, ``/tmp`` and
    a folder outside both.
    *Assert*: Only the write outside both is left for Smart Approve to hold.
    """
    rules = _rules(tmp_path, workspace=SessionWorkspace(cwd=_ROOTS[0]))

    answer = await rules.decide(
        "file_system.bash",
        {"command": f"echo a > {_ROOTS[0]}/in; echo b > /tmp/t; echo c > {_OUTSIDE}"},
        profile=None,
    )

    assert answer.shell_write_paths == (str(_OUTSIDE.resolve()),)


@pytest.mark.parametrize("windows", [False, True], ids=["posix", "windows"])
@pytest.mark.parametrize("path_space", ["host", "sandbox"])
def test_shell_writes_are_held_by_the_local_runtimes_rule(
    monkeypatch: pytest.MonkeyPatch, path_space: str, windows: bool
) -> None:
    """*Prepare*: A workspace with two roots, in each path space and platform.
    *Do*: Filter redirect targets in ``/tmp``, the temp dir, each root, and
    outside them, with the app server's rule and with the local runtime's.
    *Assert*: Both keep the same targets, and never one inside a root.
    """
    monkeypatch.setattr("vibe.app_server.approvals._rules.is_windows", lambda: windows)
    monkeypatch.setattr(_local_actions, "is_windows", lambda: windows)
    workspace = SessionWorkspace(
        cwd=_ROOTS[0],
        roots=_ROOTS,
        path_space="host" if path_space == "host" else "sandbox",
    )
    sandboxed: dict[str, Any] = (
        {}
        if path_space == "host"
        else {"sandbox": object(), "process_authority": "sandbox"}
    )
    local = _local_actions._LocalActionState(
        replace(LocalRuntimeAdapterConfig(), workspace=workspace, **sandboxed),
        None,
        None,
        _local_actions.HookHandlers(),
    )
    paths = (
        Path("/tmp/out.txt").resolve(),
        Path("/tmp/out.txt"),
        Path(tempfile.gettempdir()).resolve() / "out.txt",
        *(root / "out.txt" for root in workspace.roots),
        _OUTSIDE,
    )

    held = outside_writable_roots(paths, workspace)

    assert held == tuple(
        path for path in paths if local._outside_writable_roots((path,)) is not None
    )
    assert _OUTSIDE in held
    assert not any(root / "out.txt" in held for root in workspace.roots)
