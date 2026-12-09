"""The gate's rules are the resolver, grants and profiles the local runtime asks today."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.conftest import build_test_vibe_config
from tests.stubs.fake_config_orchestrator import FakeConfigOrchestrator
from vibe.core.config.harness_files import HarnessFilesManager
from vibe.core.tools.manager import ToolManager
from vibe.core.tools.permissions import PermissionStore

pytest.importorskip("mistralai_vibe_local_harness.vibe")

from mistralai_vibe_local_harness.vibe._permissions import PermissionOutcome
from vibe.app_server._unified_permissions import UnifiedPermissionResolver
from vibe.app_server.approvals._rules import ResolverApprovalRules


def _rules(
    tmp_path: Path, profile_answer: PermissionOutcome | None = None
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
