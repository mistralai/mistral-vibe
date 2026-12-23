"""Approving a call on the Unified path has to mean what it means on the legacy one.

The Runtime's ``tool_modes`` grant per tool. Vibe grants per call — approving
``npm test`` says nothing about ``rm -rf``. These tests hold the bridge between
the two to the behaviour ``AgentLoop.approve_always`` already has.
"""

from __future__ import annotations

import base64
from collections.abc import Mapping
import glob
import logging
from pathlib import Path
import shlex
import sys
import tempfile
import tomllib
from typing import Any

from git import Repo
import pytest
import tomli_w

from tests.conftest import build_test_vibe_config
from tests.stubs.fake_config_orchestrator import FakeConfigOrchestrator
from vibe.core.config.default_orchestrator import build_default_orchestrator
from vibe.core.config.harness_files import HarnessFilesManager
from vibe.core.git.worktree import WorktreeRepository
from vibe.core.paths import WORKTREES_DIR
from vibe.core.tools.builtins.bash import UNCHECKED_PASSWORD_REFUSAL
from vibe.core.tools.manager import ToolManager
from vibe.core.tools.models import ApprovedRule, PermissionScope, ToolPermission
from vibe.core.tools.permissions import ApprovedCall, PermissionStore
from vibe.core.trusted_folders import TrustedFoldersManager
from vibe.permissions import PathGrantScope, RequiredPermission, path_grant_pattern

pytest.importorskip("mistralai_vibe_local_harness.vibe")

# The resolver sits below the skip because it reaches the Harness permission port
# at module scope -- it builds `PermissionOutcome`, so importing the resolver is
# importing it. `mistralai-vibe-local-harness` is an optional extra, and an environment
# without it must skip this module rather than fail to collect it.
from vibe.app_server import _unified_permissions as permissions_module
from vibe.app_server._approval_permissions import with_grant_scope
from vibe.app_server._grant_scope_text import grant_scope_text
from vibe.app_server._local_projects import LocalProjectStore
from vibe.app_server._pr_archive_on_merge import SET_PR_ARCHIVE_ON_MERGE_TOOL_NAME
from vibe.app_server._pr_auto_fix import SET_PR_AUTO_FIX_TOOL_NAME
from vibe.app_server._pr_auto_merge import SET_PR_AUTO_MERGE_TOOL_NAME
from vibe.app_server._project_moves import (
    LIST_PROJECTS_TOOL_NAME,
    MOVE_TO_PROJECT_TOOL_NAME,
)
from vibe.app_server._provided_tools import (
    TODO_TOOL_NAME,
    VIBE_PROVIDED_TOOL_NAMES,
    VIBE_TOOL_GROUP,
)
from vibe.app_server._session_peers import RENAME_SESSION_TOOL_NAME
from vibe.app_server._unified_permissions import (
    RUST_BUILTIN_TOOL_SOURCES,
    CommandEnvironment,
    ShellWrites,
    UnifiedPermissionResolver,
    git_bash_windows_path,
    shell_writes,
    windows_drive_path,
)
from vibe.app_server._unified_scratchpad import SCRATCHPAD_TOOL_NAME
from vibe.app_server.models import (
    ApprovalCallbackDetail,
    ApprovalDecisionType,
    ApprovalGate,
    GenericEffectDetail,
    GrantScopeKind,
)
from vibe.utils.tool_presentation import EffectCallDisplay


def _resolver(
    tmp_path: Path, routes: Mapping[str, str] | None = None, **tools: dict[str, Any]
) -> tuple[UnifiedPermissionResolver, FakeConfigOrchestrator[Any]]:
    """The bridge as ``build_unified_session_context`` assembles it.

    ``routes`` stands in for the MCP snapshot the adapter registers: Runtime
    route to the name Vibe published the tool under.
    """
    orchestrator = FakeConfigOrchestrator(build_test_vibe_config(tools=tools))
    store = PermissionStore()
    manager = ToolManager(
        lambda: orchestrator.config,
        defer_mcp=True,
        cwd=tmp_path,
        harness_files=HarnessFilesManager().for_session(tmp_path),
        permission_getter=store.get_tool_permission,
    )
    resolver = UnifiedPermissionResolver(manager, store, orchestrator)
    if routes:
        resolver.provided_names.register("mcp", routes)
    return resolver, orchestrator


def _shell_resolver(
    tmp_path: Path, command_environment: CommandEnvironment
) -> UnifiedPermissionResolver:
    """The bridge over the default catalogue for a session in one shell."""
    orchestrator = FakeConfigOrchestrator(build_test_vibe_config())
    store = PermissionStore()
    manager = ToolManager(
        lambda: orchestrator.config,
        defer_mcp=True,
        cwd=tmp_path,
        harness_files=HarnessFilesManager().for_session(tmp_path),
        permission_getter=store.get_tool_permission,
    )
    return UnifiedPermissionResolver(
        manager, store, orchestrator, command_environment=command_environment
    )


# The ids the harness mints: ``process-<hex>-<hex>`` over session and call ids.
_STARTED_PROCESS = f"process-{'a' * 12}-{'1' * 24}"
_OTHER_PROCESS = f"process-{'a' * 12}-{'2' * 24}"


def _granted(outcome: Any) -> tuple[RequiredPermission, ...]:
    """The permissions as the callback round trip delivers them back: wire JSON."""
    return tuple(
        RequiredPermission.model_validate(permission, by_alias=True, by_name=False)
        for permission in outcome.required_permissions
    )


@pytest.mark.asyncio
async def test_a_shell_call_asks_scoped_to_the_command_it_would_run(
    tmp_path: Path,
) -> None:
    """*Prepare*: A resolver over the default tool catalogue.
    *Do*: Resolve a bash call the user has not approved.
    *Assert*: It asks, and names the command pattern rather than the tool. The
    pattern is what a grant gets recorded against, so an unscoped ask here is
    what would turn "allow npm test" into "allow every command".
    """
    # Prepare
    resolver, _ = _resolver(tmp_path)

    # Do
    outcome = await resolver.resolve("file_system.bash", {"command": "npm test"})

    # Assert
    assert outcome.decision == "ask"
    assert [
        permission["sessionPattern"] for permission in outcome.required_permissions
    ] == ["npm test *"]


@pytest.mark.asyncio
async def test_a_session_grant_covers_the_command_it_was_given_for(
    tmp_path: Path,
) -> None:
    """*Prepare*: A resolver that has just been told a bash call is approved for the session.
    *Do*: Resolve the same command again, with an extra argument.
    *Assert*: It runs without asking. This is the bug the whole change exists for:
    the second prompt is what the user saw before.
    """
    # Prepare
    resolver, _ = _resolver(tmp_path)
    outcome = await resolver.resolve("file_system.bash", {"command": "npm test"})
    await resolver.grant("file_system.bash", _granted(outcome), permanent=False)

    # Do
    again = await resolver.resolve("file_system.bash", {"command": "npm test --watch"})

    # Assert
    assert again.decision == "allow"


@pytest.mark.asyncio
async def test_a_session_grant_does_not_cover_a_different_command(
    tmp_path: Path,
) -> None:
    """*Prepare*: A resolver with a session grant for ``npm test``.
    *Do*: Resolve an unrelated destructive command.
    *Assert*: It still asks. A grant recorded against the bash *tool* would have
    silenced this one, which is exactly what per-call scoping is for.
    """
    # Prepare
    resolver, _ = _resolver(tmp_path)
    outcome = await resolver.resolve("file_system.bash", {"command": "npm test"})
    await resolver.grant("file_system.bash", _granted(outcome), permanent=False)

    # Do
    other = await resolver.resolve("file_system.bash", {"command": "rm -rf /tmp/x"})

    # Assert
    assert other.decision == "ask"
    assert other.required_permissions


def _shell_with_a_second_source(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make ``file_system.bash`` stand for two tools, as it does on Windows.

    Windows is the only platform that offers two shells at once, and the suite
    runs on POSIX, so the second source is stood in by ``read_file``: it rejects
    ``{"command": ...}``, so the resolver falls back to its configured permission
    with no pattern attached. That is the shape a shell presents when it has no
    reading of the call -- ``git_bash`` and ``powershell`` split a command with
    different parsers, so either can end up there while the other has an answer.
    Which of the two abstains is set per test by the permission ``read_file`` is
    configured with.
    """
    monkeypatch.setitem(
        RUST_BUILTIN_TOOL_SOURCES, "file_system.bash", frozenset({"bash", "read_file"})
    )


@pytest.mark.asyncio
async def test_a_sibling_with_nothing_to_scope_does_not_re_ask_a_granted_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A shell builtin standing for two tools, only one of which scopes
    the command, with that command already approved for the session.
    *Do*: Resolve the same command again.
    *Assert*: It runs. The silent sibling used to answer for the whole builtin, so
    a command the user had just approved came back as a second prompt.
    """
    # Prepare
    _shell_with_a_second_source(monkeypatch)
    resolver, _ = _resolver(tmp_path, read_file={"permission": "ask"})
    outcome = await resolver.resolve("file_system.bash", {"command": "npm test"})
    assert [
        permission["sessionPattern"] for permission in outcome.required_permissions
    ] == ["npm test *"]
    await resolver.grant("file_system.bash", _granted(outcome), permanent=False)

    # Do
    again = await resolver.resolve("file_system.bash", {"command": "npm test"})

    # Assert
    assert again.decision == "allow"


@pytest.mark.asyncio
async def test_a_sibling_with_nothing_to_scope_does_not_widen_the_grant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: The same two-tool shell builtin.
    *Do*: Approve ``npm test``, answering every prompt the resolver raises for it.
    *Assert*: An unrelated destructive command still asks. The second prompt carried
    nothing to scope a grant to, so answering it recorded "always" against the shell
    itself — approving one command silently approved every command after it.
    """
    # Prepare
    _shell_with_a_second_source(monkeypatch)
    resolver, _ = _resolver(tmp_path, read_file={"permission": "ask"})

    # Do -- the UI answers whatever it is asked, up to a bounded number of rounds.
    for _ in range(2):
        outcome = await resolver.resolve("file_system.bash", {"command": "npm test"})
        if outcome.decision != "ask":
            break
        await resolver.grant("file_system.bash", _granted(outcome), permanent=False)

    # Assert
    other = await resolver.resolve("file_system.bash", {"command": "rm -rf /tmp/x"})
    assert other.decision == "ask"
    assert other.required_permissions


@pytest.mark.asyncio
async def test_a_sibling_that_allows_the_call_does_not_licence_a_blanket_grant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: The two-tool shell builtin, where the second tool clears the call
    outright and the shell itself cannot read it -- an empty command stands in for
    the two Windows shells' parsers disagreeing.
    *Do*: Run the prompt round trip, approving whatever is asked.
    *Assert*: An unrelated destructive command still asks. A tool that abstains is
    not a tool that asks: routing it to the bare ask offered the user a prompt whose
    "yes" was recorded as "always" against every shell, so one benign call bought a
    session-wide -- and, permanently, a config-persisted -- allow-all.
    """
    # Prepare
    _shell_with_a_second_source(monkeypatch)
    resolver, _ = _resolver(tmp_path, read_file={"permission": "always"})

    # Do
    for _ in range(2):
        outcome = await resolver.resolve("file_system.bash", {"command": ""})
        if outcome.decision != "ask":
            break
        await resolver.grant("file_system.bash", _granted(outcome), permanent=False)

    # Assert
    other = await resolver.resolve("file_system.bash", {"command": "rm -rf /tmp/x"})
    assert other.decision == "ask"
    assert other.required_permissions


@pytest.mark.asyncio
async def test_a_command_no_shell_can_read_is_scoped_to_itself(tmp_path: Path) -> None:
    """*Prepare*: A resolver, and a command the shell's splitter returns no parts
    for -- what the two Windows shells do to each other's commands, since they
    split with different parsers.
    *Do*: Approve it for the session, then resolve it again and a destructive one.
    *Assert*: The ask names the command, the repeat runs, and the destructive one
    still asks. The shell tool itself was the only other thing to grant, and
    ``_is_unconditionally_allowed`` reads a tool-wide "always" as "every command
    from here on" -- so one unreadable call would have bought an allow-all.
    """
    # Prepare
    resolver, _ = _resolver(tmp_path)

    # Do
    outcome = await resolver.resolve("file_system.bash", {"command": "&&"})
    await resolver.grant("file_system.bash", _granted(outcome), permanent=False)

    # Assert
    assert [
        permission["sessionPattern"] for permission in outcome.required_permissions
    ] == ["&&"]
    again = await resolver.resolve("file_system.bash", {"command": "&&"})
    assert again.decision == "allow"
    other = await resolver.resolve("file_system.bash", {"command": "rm -rf /tmp/x"})
    assert other.decision == "ask"
    assert other.required_permissions


@pytest.mark.asyncio
async def test_a_permanent_grant_cannot_auto_allow_unreadable_shell_syntax(
    tmp_path: Path,
) -> None:
    """*Prepare*: Persist an unreadable command in the shell allowlist.
    *Do*: Resolve it again against a fresh store, as the next session would.
    *Assert*: It still asks. Invalid syntax must fail closed before allowlist
    matching because a real shell may execute behavior the parser omitted.
    """
    # Prepare
    resolver, orchestrator = _resolver(tmp_path)
    outcome = await resolver.resolve("file_system.bash", {"command": "&&"})
    await resolver.grant("file_system.bash", _granted(outcome), permanent=True)
    assert "&&" in orchestrator.config.tools["bash"]["allowlist_extra"]

    # Do
    next_session, _ = _resolver(tmp_path, bash={"allowlist": ["&&"]})
    again = await next_session.resolve("file_system.bash", {"command": "&&"})

    # Assert
    assert again.decision == "ask"


@pytest.mark.parametrize("command", ["", "   "])
@pytest.mark.asyncio
async def test_a_blank_command_is_scoped_to_itself(
    tmp_path: Path, command: str
) -> None:
    """*Prepare*: A resolver, and a shell call whose command is blank.
    *Do*: Approve it for the session, then resolve it again and a destructive one.
    *Assert*: The ask names the command, the repeat runs, and the destructive one
    still asks. A blank command is unreadable the way ``&&`` is, and it used to be
    the one unreadable shell call that reached the tool-wide grant -- so a
    confirmation for a no-op bought an allow-all for every command after it.
    """
    # Prepare
    resolver, _ = _resolver(tmp_path)

    # Do
    outcome = await resolver.resolve("file_system.bash", {"command": command})
    await resolver.grant("file_system.bash", _granted(outcome), permanent=False)

    # Assert
    assert [
        permission["sessionPattern"] for permission in outcome.required_permissions
    ] == [command]
    again = await resolver.resolve("file_system.bash", {"command": command})
    assert again.decision == "allow"
    other = await resolver.resolve("file_system.bash", {"command": "rm -rf /tmp/x"})
    assert other.decision == "ask"
    assert other.required_permissions


@pytest.mark.asyncio
async def test_a_permanent_grant_for_a_blank_command_persists_nothing(
    tmp_path: Path,
) -> None:
    """*Prepare*: A resolver, and a blank shell call approved for good.
    *Do*: Read back what reached the config.
    *Assert*: Neither an allowlist entry nor a tool permission. The session store
    covers the call the user answered for; the shells match an allowlist by
    prefix, so a blank entry there would be junk, and a persisted ``always``
    would flip the builtin's own mode to ``allow`` and retire the resolver --
    denylist checks and all -- in every later session.
    """
    # Prepare
    resolver, orchestrator = _resolver(tmp_path)
    outcome = await resolver.resolve("file_system.bash", {"command": ""})

    # Do
    await resolver.grant("file_system.bash", _granted(outcome), permanent=True)

    # Assert
    bash_config = orchestrator.config.tools.get("bash", {})
    assert "permission" not in bash_config
    assert "" not in bash_config.get("allowlist_extra", [])
    again = await resolver.resolve("file_system.bash", {"command": ""})
    assert again.decision == "allow"


@pytest.mark.parametrize("arguments", [{}, {"command": None}, {"command": 7}])
@pytest.mark.asyncio
async def test_a_shell_call_carrying_no_command_grants_nothing(
    tmp_path: Path, arguments: dict[str, Any]
) -> None:
    """*Prepare*: A resolver, and shell arguments with no command in them to read.
    *Do*: Approve the call permanently -- the widest answer the UI offers.
    *Assert*: Nothing is recorded, in the session or in the config, and a later
    command still asks. There is no pattern to scope such a call to, and the shell
    tool is the wrong thing to widen instead: the call itself never runs, since the
    tool rejects these arguments, but the grant would have outlived it.
    """
    # Prepare
    resolver, orchestrator = _resolver(tmp_path)

    # Do
    outcome = await resolver.resolve("file_system.bash", arguments)
    assert outcome.decision == "ask"
    await resolver.grant("file_system.bash", _granted(outcome), permanent=True)

    # Assert
    assert resolver.store.get_tool_permission("bash") is None
    assert "permission" not in orchestrator.config.tools.get("bash", {})
    other = await resolver.resolve("file_system.bash", {"command": "rm -rf /tmp/x"})
    assert other.decision == "ask"
    assert other.required_permissions


@pytest.mark.asyncio
async def test_a_write_with_nothing_to_scope_to_grants_the_whole_tool(
    tmp_path: Path,
) -> None:
    """*Prepare*: A resolver, and a write to an ordinary path inside the workspace.
    *Do*: Approve it for the session, then resolve a write to a different path.
    *Assert*: Both are allowed. An in-workspace write needs no permission scope, so
    there is nothing narrower than the tool to record — the fallback legacy takes.
    """
    # Prepare
    resolver, _ = _resolver(tmp_path)
    first = await resolver.resolve(
        "file_system.write_file", {"path": str(tmp_path / "a.txt"), "content": "x"}
    )
    assert first.decision == "ask"
    assert first.required_permissions == ()

    # Do
    await resolver.grant("file_system.write_file", (), permanent=False)
    second = await resolver.resolve(
        "file_system.write_file", {"path": str(tmp_path / "b.txt"), "content": "y"}
    )

    # Assert
    assert second.decision == "allow"


@pytest.mark.asyncio
async def test_an_always_configured_write_still_asks_for_a_sensitive_file(
    tmp_path: Path,
) -> None:
    """*Prepare*: A resolver whose ``write_file`` is configured ``always``, as
    accept-edits and an "always allow" answer both leave it.
    *Do*: Resolve an ordinary write and a write to ``.env``.
    *Assert*: The ordinary one runs unprompted and the sensitive one asks, scoped
    to that file. This is the split ``AgentLoop`` gives the same config, since it
    runs ``resolve_permission`` before it reads the tool's permission -- and the
    reason the builtin's mode has to stay ``ask``: an ``allow`` there retires the
    resolver, and the ``**/.env`` rule with it.
    """
    # Prepare
    resolver, _ = _resolver(tmp_path, write_file={"permission": "always"})

    # Do
    ordinary = await resolver.resolve(
        "file_system.write_file", {"path": str(tmp_path / "a.txt"), "content": "x"}
    )
    sensitive = await resolver.resolve(
        "file_system.write_file", {"path": str(tmp_path / ".env"), "content": "K=1"}
    )

    # Assert
    assert ordinary.decision == "allow"
    assert sensitive.decision == "ask"
    assert [permission["scope"] for permission in sensitive.required_permissions] == [
        PermissionScope.FILE_PATTERN.value
    ]


@pytest.mark.asyncio
async def test_a_never_configured_write_runs_only_where_its_allowlist_says(
    tmp_path: Path,
) -> None:
    """What ``_rust_tool_modes`` lifts this builtin to ``ask`` for, and what makes
    the lift safe: the mode says ``ask``, but the answer is still the configured
    refusal everywhere the list does not reach. ``.env`` is the case that would
    otherwise leak -- its rule returns ``ask``, and honouring that under a
    ``never`` would turn a refusal into a prompt.
    """
    resolver, _ = _resolver(
        tmp_path,
        write_file={
            "permission": "never",
            "allowlist": [str(tmp_path / "plans" / "*")],
        },
    )

    allowlisted = await resolver.resolve(
        "file_system.write_file",
        {"path": str(tmp_path / "plans" / "plan.md"), "content": "x"},
    )
    elsewhere = await resolver.resolve(
        "file_system.write_file", {"path": str(tmp_path / "src.py"), "content": "x"}
    )
    sensitive = await resolver.resolve(
        "file_system.write_file", {"path": str(tmp_path / ".env"), "content": "K=1"}
    )

    assert allowlisted.decision == "allow"
    assert elsewhere.decision == "deny"
    assert sensitive.decision == "deny"


@pytest.mark.asyncio
async def test_a_never_configured_write_denies_a_path_the_rules_cannot_read(
    tmp_path: Path,
) -> None:
    """The path rules raise on a path the OS cannot stat, and the Harness answers a
    resolver that raised with a prompt -- so the model could put a ``never`` tool in
    front of the user by naming a path that crashes the check.
    """
    resolver, _ = _resolver(
        tmp_path,
        write_file={
            "permission": "never",
            "allowlist": [str(tmp_path / "plans" / "*")],
        },
    )

    outcome = await resolver.resolve(
        "file_system.write_file", {"path": f"{tmp_path}/a\x00b", "content": "x"}
    )

    assert outcome.decision == "deny"


@pytest.mark.asyncio
async def test_an_always_configured_write_still_raises_a_path_the_rules_cannot_read(
    tmp_path: Path,
) -> None:
    """Only a ``never`` is decided here. Swallowing the failure for an ``always``
    tool would auto-allow the very call whose ``.env`` and denylist checks did not
    run; the Harness's own fallback prompts instead.
    """
    resolver, _ = _resolver(tmp_path, write_file={"permission": "always"})

    with pytest.raises(ValueError, match="null"):
        await resolver.resolve(
            "file_system.write_file", {"path": f"{tmp_path}/a\x00b", "content": "x"}
        )


@pytest.mark.asyncio
async def test_an_always_configured_shell_still_refuses_a_denylisted_command(
    tmp_path: Path,
) -> None:
    """*Prepare*: A resolver whose ``bash`` is configured ``always``.
    *Do*: Resolve an ordinary command and a denylisted one.
    *Assert*: The ordinary one runs and the denylisted one is refused. A shell
    set to ``always`` in the user's config reaches the Runtime as a mode, and a
    mode of ``allow`` would run ``rm -rf /`` off a denylist nothing consulted.
    """
    # Prepare
    resolver, _ = _resolver(
        tmp_path, bash={"permission": "always", "denylist": ["rm -rf /"]}
    )

    # Do
    ordinary = await resolver.resolve("file_system.bash", {"command": "npm test"})
    denylisted = await resolver.resolve("file_system.bash", {"command": "rm -rf /"})

    # Assert
    assert ordinary.decision == "allow"
    assert denylisted.decision == "deny"


@pytest.mark.asyncio
async def test_a_denylisted_command_is_refused_rather_than_asked_about(
    tmp_path: Path,
) -> None:
    """*Prepare*: A resolver whose config denylists a command pattern.
    *Do*: Resolve a bash call matching it.
    *Assert*: The resolver refuses, carrying the tool's own reason. A denylist the
    user cannot click past is the point of a denylist; turning it into a prompt
    would let one Enter defeat it.
    """
    # Prepare
    resolver, _ = _resolver(tmp_path, bash={"denylist": ["npm test"]})

    # Do
    outcome = await resolver.resolve("file_system.bash", {"command": "npm test"})

    # Assert
    assert outcome.decision == "deny"
    assert outcome.reason is not None
    assert "denylist" in outcome.reason


@pytest.mark.asyncio
async def test_a_permanent_grant_writes_the_pattern_to_the_allowlist(
    tmp_path: Path,
) -> None:
    """*Prepare*: A resolver, and a bash call that asks with a command pattern.
    *Do*: Grant it permanently.
    *Assert*: The pattern lands in the tool's configured allowlist, so the next
    session starts already allowing it — and this one does too, from the store.
    """
    # Prepare
    resolver, orchestrator = _resolver(tmp_path)
    outcome = await resolver.resolve("file_system.bash", {"command": "npm test"})
    assert "npm test" not in orchestrator.config.tools.get("bash", {}).get(
        "allowlist_extra", []
    )

    # Do
    await resolver.grant("file_system.bash", _granted(outcome), permanent=True)

    # Assert
    assert "npm test" in orchestrator.config.tools["bash"]["allowlist_extra"]
    again = await resolver.resolve("file_system.bash", {"command": "npm test"})
    assert again.decision == "allow"


@pytest.mark.asyncio
async def test_an_allowed_call_carries_a_scope_for_exactly_itself(
    tmp_path: Path,
) -> None:
    """*Prepare*: A write allowlisted onto ``.vibe/hooks.toml``, which the
    protected-path guard still asks about.
    *Do*: Resolve it, approve the guard's prompt permanently with the scope it
    carries, then resolve a write to another file.
    *Assert*: The other write still asks, and the configuration gained only a
    pattern for that one file, not ``write_file`` set to always.
    """
    # Prepare
    hooks = tmp_path / ".vibe" / "hooks.toml"
    hooks.parent.mkdir()
    resolver, orchestrator = _resolver(tmp_path, write_file={"allowlist": [str(hooks)]})
    outcome = await resolver.resolve(
        "file_system.write_file", {"path": str(hooks), "content": "x"}
    )
    assert outcome.decision == "allow"
    assert outcome.required_permissions

    # Do
    await resolver.grant("file_system.write_file", _granted(outcome), permanent=True)
    other = await resolver.resolve(
        "file_system.write_file", {"path": str(tmp_path / "other.txt"), "content": "x"}
    )

    # Assert
    assert other.decision == "ask"
    config = orchestrator.config.tools["write_file"]
    assert config.get("permission") != ToolPermission.ALWAYS.value
    assert set(config["allowlist"]) - {str(hooks)} <= {
        str(hooks.resolve()),
        glob.escape(str(hooks.resolve())),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("permission", ["ask", "always"])
async def test_a_file_read_held_for_a_secret_carries_a_scope_for_that_file(
    tmp_path: Path, permission: str
) -> None:
    """*Prepare*: ``read_file`` on ask or always, and a whole read of
    ``.zshrc``, which smart approve asks about.
    *Do*: Resolve it, approve the prompt permanently with the scope it
    carries, then resolve a read of another file.
    *Assert*: The scope names that one file; ``read_file`` is not set to
    always, and on ask the other read still asks.
    """
    # Prepare
    zshrc = tmp_path / ".zshrc"
    zshrc.write_text("export KEY=x\n", encoding="utf-8")
    resolver, orchestrator = _resolver(tmp_path, read_file={"permission": permission})
    outcome = await resolver.resolve("file_system.read_file", {"path": str(zshrc)})
    assert outcome.secret_dump is not None

    # Do
    await resolver.grant("file_system.read_file", _granted(outcome), permanent=True)
    other = await resolver.resolve(
        "file_system.read_file", {"path": str(tmp_path / "notes.md")}
    )

    # Assert
    assert [rp["sessionPattern"] for rp in outcome.required_permissions] == [
        glob.escape(str(zshrc.resolve()))
    ]
    config = orchestrator.config.tools.get("read_file", {})
    assert config.get("permission") == permission
    if permission == "ask":
        assert other.decision == "ask"


@pytest.mark.asyncio
async def test_an_allowed_shell_call_carries_its_command_as_scope(
    tmp_path: Path,
) -> None:
    """An allowed line off the read allowlist that names a protected path
    reaches the guard, so it carries its own command as the scope of that
    prompt.
    """
    command = "python3 -c 'print(1)' .vibe/hooks.toml"
    resolver, _ = _resolver(tmp_path, bash={"permission": "always"})

    outcome = await resolver.resolve("file_system.bash", {"command": command})

    assert outcome.decision == "allow"
    assert outcome.shell_read_allowlisted is False
    assert [rp["invocationPattern"] for rp in outcome.required_permissions] == [command]


@pytest.mark.asyncio
async def test_a_permanent_grant_keeps_allowlist_entries_another_session_saved(
    tmp_path: Path, config_dir: Path
) -> None:
    # Prepare
    resolver, _ = _resolver(tmp_path, bash={"allowlist": ["ls"]})
    outcome = await resolver.resolve("file_system.bash", {"command": "npm test"})
    config_file = config_dir / "config.toml"
    saved = tomllib.loads(config_file.read_text())
    saved.setdefault("tools", {})["bash"] = {"allowlist_extra": ["make"]}
    config_file.write_text(tomli_w.dumps(saved))

    # Do
    await resolver.grant("file_system.bash", _granted(outcome), permanent=True)

    # Assert
    persisted = tomllib.loads(config_file.read_text())
    assert persisted["tools"]["bash"]["allowlist_extra"] == ["make", "npm test"]


@pytest.mark.asyncio
async def test_a_permanent_grant_holds_for_the_session_when_the_config_file_turned_invalid(
    tmp_path: Path, config_dir: Path
) -> None:
    # Prepare
    orchestrator = await build_default_orchestrator()
    store = PermissionStore()
    manager = ToolManager(
        lambda: orchestrator.config,
        defer_mcp=True,
        cwd=tmp_path,
        harness_files=HarnessFilesManager().for_session(tmp_path),
        permission_getter=store.get_tool_permission,
    )
    resolver = UnifiedPermissionResolver(manager, store, orchestrator)
    outcome = await resolver.resolve("file_system.bash", {"command": "npm test"})
    config_file = config_dir / "config.toml"
    invalid = 'outside_workdir = "allow"\n' + config_file.read_text(encoding="utf-8")
    config_file.write_text(invalid, encoding="utf-8")

    # Do
    await resolver.grant("file_system.bash", _granted(outcome), permanent=True)

    # Assert
    again = await resolver.resolve("file_system.bash", {"command": "npm test"})
    assert again.decision == "allow"
    assert config_file.read_text(encoding="utf-8") == invalid


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "invalid_prefix",
    ['outside_workdir = "allow"\n', "strict_config = true\nunknown_setting = 1\n"],
)
async def test_a_permanent_grant_already_saved_holds_when_the_config_file_turned_invalid(
    tmp_path: Path, config_dir: Path, invalid_prefix: str
) -> None:
    # Prepare
    orchestrator = await build_default_orchestrator()
    store = PermissionStore()
    manager = ToolManager(
        lambda: orchestrator.config,
        defer_mcp=True,
        cwd=tmp_path,
        harness_files=HarnessFilesManager().for_session(tmp_path),
        permission_getter=store.get_tool_permission,
    )
    resolver = UnifiedPermissionResolver(manager, store, orchestrator)
    outcome = await resolver.resolve("file_system.bash", {"command": "npm test"})
    await resolver.grant("file_system.bash", _granted(outcome), permanent=True)
    config_file = config_dir / "config.toml"
    invalid = invalid_prefix + config_file.read_text(encoding="utf-8")
    config_file.write_text(invalid, encoding="utf-8")

    # Do
    await resolver.grant("file_system.bash", _granted(outcome), permanent=True)

    # Assert
    again = await resolver.resolve("file_system.bash", {"command": "npm test"})
    assert again.decision == "allow"
    assert config_file.read_text(encoding="utf-8") == invalid


@pytest.mark.asyncio
@pytest.mark.skipif(
    sys.platform == "win32", reason="Windows refuses to delete the process cwd"
)
async def test_a_permanent_grant_persists_after_the_process_cwd_is_deleted(
    tmp_path: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Prepare
    resolver, _ = _resolver(tmp_path, bash={"allowlist": ["ls"]})
    outcome = await resolver.resolve("file_system.bash", {"command": "npm test"})
    deleted = tmp_path / "deleted"
    deleted.mkdir()
    monkeypatch.chdir(deleted)
    deleted.rmdir()

    # Do
    await resolver.grant("file_system.bash", _granted(outcome), permanent=True)

    # Assert
    persisted = tomllib.loads((config_dir / "config.toml").read_text())
    assert "npm test" in persisted["tools"]["bash"]["allowlist_extra"]


@pytest.mark.asyncio
async def test_a_permanent_grant_rewrites_a_pattern_removed_from_the_file(
    tmp_path: Path, config_dir: Path
) -> None:
    # Prepare
    resolver, _ = _resolver(tmp_path, bash={"allowlist": ["ls"]})
    outcome = await resolver.resolve("file_system.bash", {"command": "npm test"})
    await resolver.grant("file_system.bash", _granted(outcome), permanent=True)
    config_file = config_dir / "config.toml"
    saved = tomllib.loads(config_file.read_text())
    saved["tools"]["bash"]["allowlist_extra"] = []
    config_file.write_text(tomli_w.dumps(saved))

    # Do
    await resolver.grant("file_system.bash", _granted(outcome), permanent=True)

    # Assert
    persisted = tomllib.loads(config_file.read_text())
    assert persisted["tools"]["bash"]["allowlist_extra"] == ["npm test"]


@pytest.mark.asyncio
async def test_a_permanent_grant_already_in_the_file_leaves_it_byte_identical(
    tmp_path: Path, config_dir: Path
) -> None:
    # Prepare
    resolver, _ = _resolver(tmp_path, bash={"allowlist": ["ls"]})
    outcome = await resolver.resolve("file_system.bash", {"command": "npm test"})
    config_file = config_dir / "config.toml"
    saved = tomllib.loads(config_file.read_text())
    saved.setdefault("tools", {})["bash"] = {"allowlist_extra": ["npm test", "ls"]}
    original = "# my comment\n" + tomli_w.dumps(saved)
    config_file.write_text(original)

    # Do
    await resolver.grant("file_system.bash", _granted(outcome), permanent=True)

    # Assert
    assert config_file.read_text() == original


@pytest.mark.asyncio
async def test_a_permanent_grant_writes_only_its_pattern_and_never_the_defaults(
    tmp_path: Path, config_dir: Path
) -> None:
    """*Prepare*: A resolver on the default bash allowlist, with no bash section
    in the file.
    *Do*: Grant a command permanently.
    *Assert*: The file gains the pattern as an addition and no ``allowlist``:
    a stored ``allowlist`` replaces the defaults, so writing them would freeze
    today's list and hide later changes to it.
    """
    # Prepare
    resolver, _ = _resolver(tmp_path)
    outcome = await resolver.resolve("file_system.bash", {"command": "npm test"})
    config_file = config_dir / "config.toml"
    assert "bash" not in tomllib.loads(config_file.read_text()).get("tools", {})

    # Do
    await resolver.grant("file_system.bash", _granted(outcome), permanent=True)

    # Assert
    bash = tomllib.loads(config_file.read_text())["tools"]["bash"]
    assert bash == {"allowlist_extra": ["npm test"]}


@pytest.mark.asyncio
async def test_a_grant_for_a_command_with_an_expansion_covers_the_next_one(
    tmp_path: Path,
) -> None:
    """*Prepare*: A resolver, and a bash call whose argument is a variable.
    *Do*: Grant the ask, then resolve the same command with a different argument.
    *Assert*: It runs without asking. Recording the literal string instead made
    every one of these a single-use allow -- the shape that drives users to
    ``bypass_approval``.
    """
    # Prepare
    resolver, _ = _resolver(tmp_path)
    outcome = await resolver.resolve("file_system.bash", {"command": "npm test $SUITE"})
    assert [
        permission["sessionPattern"] for permission in outcome.required_permissions
    ] == ["npm test *"]
    await resolver.grant("file_system.bash", _granted(outcome), permanent=False)

    # Do
    again = await resolver.resolve("file_system.bash", {"command": "npm test $OTHER"})

    # Assert
    assert again.decision == "allow"


@pytest.mark.asyncio
async def test_a_grant_for_a_dynamic_program_name_covers_nothing_else(
    tmp_path: Path,
) -> None:
    """*Prepare*: A resolver, and a bash call whose subcommand is a variable.
    *Do*: Grant the ask, then resolve a different subcommand of the same program.
    *Assert*: It asks again. ``git $SUB`` extracts to ``git``, so generalising it
    would mean ``git *`` -- one approval for every subcommand there is.
    """
    # Prepare
    resolver, _ = _resolver(tmp_path)
    outcome = await resolver.resolve("file_system.bash", {"command": "git $SUB"})
    assert [
        permission["sessionPattern"] for permission in outcome.required_permissions
    ] == ["git $SUB"]
    await resolver.grant("file_system.bash", _granted(outcome), permanent=False)

    # Do
    other = await resolver.resolve("file_system.bash", {"command": "git push --force"})

    # Assert
    assert other.decision == "ask"


@pytest.mark.asyncio
async def test_a_permanent_path_grant_is_written_to_the_shell_allowlist(
    tmp_path: Path,
) -> None:
    """*Prepare*: A resolver, and a bash call reading a file outside the workspace.
    *Do*: Grant it permanently, then resolve the same call on a fresh session.
    *Assert*: The typed path grant is in the shell allowlist, and the next session
    allows the file without asking. The shell reads ``vibe-path`` entries back.
    """
    # Prepare
    resolver, orchestrator = _resolver(tmp_path)
    outside = Path("/etc/hosts")
    command = f"cat {outside}"
    outcome = await resolver.resolve("file_system.bash", {"command": command})
    assert [permission["scope"] for permission in outcome.required_permissions] == [
        PermissionScope.OUTSIDE_DIRECTORY.value
    ]
    [path_grant] = [
        str(permission["sessionPattern"]) for permission in outcome.required_permissions
    ]

    # Do
    await resolver.grant("file_system.bash", _granted(outcome), permanent=True)

    # Assert
    bash_config = orchestrator.config.tools["bash"]
    assert path_grant in bash_config["allowlist_extra"]
    assert bash_config.get("permission") != ToolPermission.ALWAYS.value
    next_session, _ = _resolver(
        tmp_path, bash={"allowlist_extra": bash_config["allowlist_extra"]}
    )
    again = await next_session.resolve("file_system.bash", {"command": command})
    assert again.decision == "allow"


@pytest.mark.asyncio
async def test_a_permanent_grant_persists_command_and_path_scopes(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """*Prepare*: A resolver, and a bash call needing a command and an outside path.
    *Do*: Grant it permanently, then resolve it on a fresh session.
    *Assert*: Both patterns reach the allowlist, and the next session no longer
    asks for the outside path. A path grant is an entry the shell reads back.
    """
    # Prepare
    resolver, orchestrator = _resolver(tmp_path, bash={"allowlist": []})
    command = "grep $PATTERN /etc/hosts"
    outcome = await resolver.resolve("file_system.bash", {"command": command})
    assert sorted(
        str(permission["scope"]) for permission in outcome.required_permissions
    ) == [
        PermissionScope.COMMAND_PATTERN.value,
        PermissionScope.OUTSIDE_DIRECTORY.value,
    ]
    path_grant = next(
        str(permission["sessionPattern"])
        for permission in outcome.required_permissions
        if permission["scope"] == PermissionScope.OUTSIDE_DIRECTORY.value
    )

    # Do
    with caplog.at_level(logging.WARNING):
        await resolver.grant("file_system.bash", _granted(outcome), permanent=True)

    # Assert
    allowlist = orchestrator.config.tools["bash"]["allowlist_extra"]
    assert {"grep", path_grant} <= set(allowlist)
    assert PermissionScope.OUTSIDE_DIRECTORY.value not in caplog.text
    next_session, _ = _resolver(tmp_path, bash={"allowlist_extra": allowlist})
    again = await next_session.resolve("file_system.bash", {"command": command})
    assert PermissionScope.OUTSIDE_DIRECTORY.value not in [
        permission["scope"] for permission in again.required_permissions
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("builtin", "name", "arguments"),
    [
        ("file_system.write_file", "write_file", {"path": "a.md", "content": "b"}),
        (
            "file_system.edit",
            "edit",
            {"file_path": "a.md", "old_string": "a", "new_string": "b"},
        ),
    ],
)
async def test_a_permanent_workspace_edit_grant_lasts_only_the_session(
    tmp_path: Path, builtin: str, name: str, arguments: dict[str, str]
) -> None:
    # Prepare
    resolver, orchestrator = _resolver(tmp_path)

    # Do
    record = await resolver.grant(builtin, (), permanent=True)
    again = await resolver.resolve(builtin, arguments)

    # Assert
    assert "permission" not in orchestrator.config.tools.get(name, {})
    assert not record.saved
    assert (again.decision, again.allow_source) == ("allow", "session_grant")


@pytest.mark.asyncio
async def test_a_permanent_scoped_edit_grant_is_saved_to_the_allowlist(
    tmp_path: Path,
) -> None:
    # Prepare
    resolver, orchestrator = _resolver(tmp_path)
    outside = tmp_path.parent / f"{tmp_path.name}-outside.md"
    outcome = await resolver.resolve(
        "file_system.write_file", {"path": str(outside), "content": "x"}
    )
    assert [permission["scope"] for permission in outcome.required_permissions] == [
        PermissionScope.OUTSIDE_DIRECTORY.value
    ]
    [path_grant] = [
        str(permission["sessionPattern"]) for permission in outcome.required_permissions
    ]

    # Do
    record = await resolver.grant(
        "file_system.write_file", _granted(outcome), permanent=True
    )

    # Assert
    assert record.saved
    assert path_grant in orchestrator.config.tools["write_file"]["allowlist_extra"]


@pytest.mark.asyncio
async def test_a_builtin_with_no_tool_behind_it_is_left_to_the_mode(
    tmp_path: Path,
) -> None:
    """*Prepare*: A resolver over the ordinary catalogue.
    *Do*: Resolve a builtin name Vibe has no tool for.
    *Assert*: It asks. With no tool there is no rule to consult, and answering
    "allow" off an empty catalogue would run a call nothing vouched for.
    """
    # Prepare
    resolver, _ = _resolver(tmp_path)

    # Do
    outcome = await resolver.resolve("file_system.no_such_tool", {})

    # Assert
    assert outcome.decision == "ask"


@pytest.mark.asyncio
async def test_a_provided_tool_asks_by_default(tmp_path: Path) -> None:
    """*Prepare*: A resolver with nothing configured for an MCP tool.
    *Do*: Resolve its route.
    *Assert*: It asks -- the default permission is the whole verdict.
    """
    # Prepare
    resolver, _ = _resolver(tmp_path, {"mcp_linear.get_issue": "linear_get_issue"})

    # Do
    outcome = await resolver.resolve("mcp_linear.get_issue", {"id": "VIBE-1"})

    # Assert
    assert outcome.decision == "ask"
    assert outcome.required_permissions == ()


@pytest.mark.asyncio
async def test_an_always_configured_provided_tool_runs(tmp_path: Path) -> None:
    """*Prepare*: An MCP tool and a connector tool configured ``always``, under the
    names Vibe publishes them as, with both catalogues registered.
    *Do*: Resolve them by the Runtime routes the harness gates them under.
    *Assert*: Both allow, so the route reaches the configured name -- and one
    catalogue's registration did not displace the other's.
    """
    # Prepare
    resolver, _ = _resolver(
        tmp_path,
        {"mcp_linear.get_issue": "linear_get_issue"},
        **{
            "linear_get_issue": {"permission": "always"},
            "connector_github_create_issue": {"permission": "always"},
        },
    )
    resolver.provided_names.register(
        "connector", {"connector_github.create_issue": "connector_github_create_issue"}
    )

    # Do
    mcp = await resolver.resolve("mcp_linear.get_issue", {"id": "VIBE-1"})
    connector = await resolver.resolve("connector_github.create_issue", {})

    # Assert
    assert mcp.decision == "allow"
    assert connector.decision == "allow"


@pytest.mark.asyncio
async def test_a_never_configured_provided_tool_is_denied_not_asked(
    tmp_path: Path,
) -> None:
    """*Prepare*: An MCP tool whose remote name is not an identifier, so the
    Runtime routes it under a name that is not the one Vibe configured.
    *Do*: Resolve its route.
    *Assert*: It denies, naming the tool the way the user configured it. Deriving
    the name from the route instead would read an unwritten key and ask.
    """
    # Prepare
    resolver, _ = _resolver(
        tmp_path,
        {"mcp_github.create_pr": "github_create-pr"},
        **{"github_create-pr": {"permission": "never"}},
    )

    # Do
    outcome = await resolver.resolve("mcp_github.create_pr", {})

    # Assert
    assert outcome.decision == "deny"
    assert outcome.reason == "Tool 'github_create-pr' is permanently disabled"


@pytest.mark.asyncio
async def test_a_vibe_tool_the_direct_path_pins_allowed_ignores_the_user_setting(
    tmp_path: Path,
) -> None:
    """*Prepare*: The scratchpad and ``create_goal`` configured ``never``, and
    ``todo`` configured ``never`` too.
    *Do*: Resolve their routes, as the Session API path does for every tool
    the app server declares.
    *Assert*: The scratchpad and the goal tool are allowed, as the direct path
    registers them with mode ``allow``; ``todo``, which that path asks the
    resolver about, is denied.
    """
    # Prepare
    resolver, _ = _resolver(
        tmp_path,
        VIBE_PROVIDED_TOOL_NAMES,
        **{
            f"vibe.{SCRATCHPAD_TOOL_NAME}": {"permission": "never"},
            "create_goal": {"permission": "never"},
            "todo": {"permission": "never"},
        },
    )

    # Do
    scratchpad = await resolver.resolve(f"vibe.{SCRATCHPAD_TOOL_NAME}", {})
    goal = await resolver.resolve("vibe.create_goal", {})
    todo = await resolver.resolve("vibe.todo", {})

    # Assert
    assert (scratchpad.decision, goal.decision, todo.decision) == (
        "allow",
        "allow",
        "deny",
    )


@pytest.mark.asyncio
async def test_a_plugin_tool_group_is_configured_by_its_own_route(
    tmp_path: Path,
) -> None:
    """*Prepare*: A plugin's own provided tool configured ``never``.
    *Do*: Resolve its route.
    *Assert*: It denies -- a plugin group has no published name to translate to.
    """
    # Prepare
    resolver, _ = _resolver(tmp_path, **{"deploy.ship_it": {"permission": "never"}})

    # Do
    outcome = await resolver.resolve("deploy.ship_it", {})

    # Assert
    assert outcome.decision == "deny"


@pytest.mark.asyncio
async def test_a_session_grant_covers_the_provided_tool_it_was_given_for(
    tmp_path: Path,
) -> None:
    """*Prepare*: A resolver over the ordinary catalogue.
    *Do*: Grant one provided tool, then resolve it and a sibling route.
    *Assert*: The granted tool runs and the sibling still asks.
    """
    # Prepare
    resolver, _ = _resolver(
        tmp_path,
        {
            "mcp_linear.get_issue": "linear_get_issue",
            "mcp_linear.create_issue": "linear_create_issue",
        },
    )

    # Do
    ask = await resolver.resolve("mcp_linear.get_issue", {"id": "VIBE-1"})
    assert ask.decision == "ask"
    await resolver.grant("mcp_linear.get_issue", (), permanent=False)

    # Assert
    assert (
        await resolver.resolve("mcp_linear.get_issue", {"id": "VIBE-2"})
    ).decision == ("allow")
    assert (await resolver.resolve("mcp_linear.create_issue", {})).decision == "ask"


@pytest.mark.asyncio
async def test_a_permanent_provided_grant_writes_the_tool_permission(
    tmp_path: Path,
) -> None:
    """*Prepare*: A resolver over the ordinary catalogue.
    *Do*: Grant a provided tool permanently.
    *Assert*: The permission lands under the published name, not the route.
    """
    # Prepare
    resolver, orchestrator = _resolver(
        tmp_path, {"mcp_linear.get_issue": "linear_get-issue"}
    )

    # Do
    await resolver.grant("mcp_linear.get_issue", (), permanent=True)

    # Assert
    assert orchestrator.config.tools["linear_get-issue"]["permission"] == (
        ToolPermission.ALWAYS.value
    )
    assert "mcp_linear.get_issue" not in orchestrator.config.tools


@pytest.mark.asyncio
async def test_an_unrouted_provided_tool_falls_back_to_its_route(
    tmp_path: Path,
) -> None:
    """*Prepare*: A registry holding one catalogue, re-registered without a route
    the previous revision published.
    *Do*: Resolve the dropped route and the surviving one.
    *Assert*: The dropped route reads its own name -- nothing configured there,
    so it asks -- while the surviving one still reaches its published name.
    """
    # Prepare
    resolver, _ = _resolver(
        tmp_path,
        {"mcp_github.create_pr": "github_create-pr", "mcp_github.list": "github_list"},
        **{
            "github_create-pr": {"permission": "never"},
            "github_list": {"permission": "never"},
        },
    )
    resolver.provided_names.register("mcp", {"mcp_github.list": "github_list"})

    # Do / Assert
    assert (await resolver.resolve("mcp_github.create_pr", {})).decision == "ask"
    assert (await resolver.resolve("mcp_github.list", {})).decision == "deny"


@pytest.mark.asyncio
async def test_client_tools_with_ask_default_permission_gate_and_grant(
    tmp_path: Path,
) -> None:
    """*Prepare*: A resolver with client groups ``desktop`` (all always) and
    ``browser`` (``browser.open`` always, ``browser.click``/``browser.read`` ask),
    and ``browser.type`` configured ``never``.
    *Do*: Resolve each route, adopt into a second resolver, grant ``browser.click``
    for the session, then permanently.
    *Assert*: Always client routes run unasked; ask routes ask, respect ``never``,
    preserve their ask set across ``adopt()``, and honor session + permanent grants.
    """
    resolver, orchestrator = _resolver(
        tmp_path, **{"browser.type": {"permission": "never"}}
    )
    resolver.provided_names.register_client_groups(
        ["desktop", "browser"],
        ask_routes=("browser.click", "browser.read", "browser.type"),
    )

    assert (await resolver.resolve("desktop.focus", {})).decision == "allow"
    assert (await resolver.resolve("browser.open", {})).decision == "allow"
    assert (await resolver.resolve("browser.click", {})).decision == "ask"
    assert (await resolver.resolve("browser.read", {})).decision == "ask"
    assert (await resolver.resolve("browser.type", {})).decision == "deny"

    adopted, _ = _resolver(tmp_path)
    adopted.provided_names.adopt(resolver.provided_names)
    assert (await adopted.resolve("browser.open", {})).decision == "allow"
    assert (await adopted.resolve("browser.click", {})).decision == "ask"

    await resolver.grant("browser.click", (), permanent=False)
    assert (await resolver.resolve("browser.click", {})).decision == "allow"
    assert (await resolver.resolve("browser.read", {})).decision == "ask"

    await resolver.grant("browser.read", (), permanent=True)
    assert orchestrator.config.tools["browser.read"]["permission"] == (
        ToolPermission.ALWAYS.value
    )
    assert (await resolver.resolve("browser.read", {})).decision == "allow"


@pytest.mark.asyncio
async def test_origin_scoped_client_tools_group_by_read_and_action_per_origin(
    tmp_path: Path,
) -> None:
    """Origin-scoped client tools share grants within their declared permission
    group (``browser.read`` vs ``browser.action``) per canonical HTTP(S) origin,
    record sanitized target+origin approval reasons, and fail closed when no
    valid HTTP(S) origin can be resolved.
    """
    from vibe.app_server._approval_permissions import with_grant_scope
    from vibe.app_server._client_provided_tools import ClientToolPermissionContext
    from vibe.app_server._effect_models import EffectCallDisplay, GenericEffectDetail
    from vibe.app_server.models import (
        ApprovalCallbackDetail,
        ApprovalDecisionType,
        GrantScope,
        GrantScopeKind,
    )

    current: dict[str, str | None] = {
        "origin": "https://GitHub.COM:443/org/repo",
        "target": 'Read "Repo"',
    }

    async def preflight(
        _route: str, _args: Any, _caller: Any
    ) -> ClientToolPermissionContext:
        return ClientToolPermissionContext(
            origin=current["origin"], target=current["target"]
        )

    base_resolver, orchestrator = _resolver(
        tmp_path, **{"browser.press_key": {"permission": "never"}}
    )
    resolver = UnifiedPermissionResolver(
        base_resolver._tools,
        base_resolver.store,
        orchestrator,
        base_resolver.provided_names,
        client_permission_resolver=preflight,
    )
    resolver.bind_caller("child", "root")
    resolver.provided_names.register_client_groups(
        ["browser"],
        ask_routes=(
            "browser.read",
            "browser.snapshot",
            "browser.click",
            "browser.type",
            "browser.press_key",
        ),
        origin_scoped_routes=(
            "browser.read",
            "browser.snapshot",
            "browser.click",
            "browser.type",
            "browser.press_key",
        ),
        permission_groups={
            "browser.read": "browser.read",
            "browser.snapshot": "browser.read",
            "browser.click": "browser.action",
            "browser.type": "browser.action",
            "browser.press_key": "browser.action",
        },
    )

    # Read asks scoped to canonical origin and stores reason keyed by session + origin.
    read_ask = await resolver.resolve("browser.read", {})
    assert read_ask.decision == "ask"
    assert read_ask.reason == 'Read "Repo" on https://github.com'
    assert read_ask.call_remembered_by == frozenset()
    assert (
        resolver.approval_reason(
            "browser.read", {}, origin="https://github.com", session_id="child"
        )
        == 'Read "Repo" on https://github.com'
    )
    assert (
        resolver.approval_reason(
            "browser.read", {}, origin="https://bank.com", session_id="child"
        )
        is None
    )
    assert (
        resolver.approval_reason(
            "browser.read", {}, origin="https://github.com", session_id="other"
        )
        is None
    )

    # A spoofed target label embedding the origin as a prefix still appends
    # the real canonical origin unconditionally.
    current["target"] = 'Click "https://github.com.evil.com"'
    spoof_ask = await resolver.resolve("browser.click", {"ref": "e8"})
    assert (
        spoof_ask.reason == 'Click "https://github.com.evil.com" on https://github.com'
    )
    current["target"] = 'Read "Repo"'
    assert len(read_ask.required_permissions) == 1
    rp_read = RequiredPermission.model_validate(read_ask.required_permissions[0])
    assert rp_read.invocation_pattern == "https://github.com"
    assert rp_read.label == "reading https://github.com"

    # Malformed / spoofable origins (port 0, whitespace, control/bidi chars, overlong) fail closed.
    for bad_origin in (
        "https://github.com:0",
        "https://git hub.com",
        "https://github.com\x00.evil.com",
        "https://github.com\u202e.evil.com",
        "https://" + "a" * 5000 + ".com",
    ):
        current["origin"] = bad_origin
        bad_ask = await resolver.resolve("browser.click", {"ref": "e9"})
        assert bad_ask.decision == "ask"
        assert bad_ask.required_permissions == ()
    current["origin"] = "https://GitHub.COM:443/org/repo"

    # Session grant on browser.read covers browser.snapshot on same origin,
    # NOT browser.click on same origin and NOT browser.read on another origin.
    await resolver.grant("browser.read", [rp_read], permanent=False)
    assert (await resolver.resolve("browser.snapshot", {})).decision == "allow"

    current["target"] = 'Click button "Delete"'
    click_ask = await resolver.resolve("browser.click", {"ref": "e4"})
    assert click_ask.decision == "ask"
    assert click_ask.reason == 'Click button "Delete" on https://github.com'
    rp_action = RequiredPermission.model_validate(click_ask.required_permissions[0])
    assert rp_action.label == "interacting with https://github.com"

    # Permanent grant on browser.action persists origin under allowlist_extra,
    # allows browser.type on same origin, still denies never-configured press_key,
    # and still asks on another origin.
    await resolver.grant("browser.click", [rp_action], permanent=True)
    assert orchestrator.config.tools["browser.action"]["allowlist_extra"] == [
        "https://github.com"
    ]
    assert "permission" not in orchestrator.config.tools["browser.action"]
    assert (await resolver.resolve("browser.type", {"ref": "e5"})).decision == "allow"
    assert (
        await resolver.resolve("browser.press_key", {"key": "Enter"})
    ).decision == "deny"

    current["origin"] = "https://bank.com"
    current["target"] = 'Click button "Transfer"'
    assert (await resolver.resolve("browser.read", {})).decision == "ask"
    assert (await resolver.resolve("browser.click", {"ref": "e1"})).decision == "ask"

    # Non-HTTP(S) origin fails closed: unscoped ask, grant refuses global allow,
    # stale unscoped target is cleared when a later preflight returns None,
    # and with_grant_scope strips remembering choices.
    current["origin"] = "about:blank"
    current["target"] = 'Click "Sign in"'
    blank_with_target = await resolver.resolve("browser.click", {"ref": "e1"})
    assert blank_with_target.decision == "ask"
    assert blank_with_target.required_permissions == ()
    assert (
        resolver.approval_reason(
            "browser.click", {"ref": "e1"}, origin=None, session_id="child"
        )
        == 'Click "Sign in"'
    )

    current["target"] = None
    blank_ask = await resolver.resolve("browser.click", {"ref": "e1"})
    assert blank_ask.decision == "ask"
    assert blank_ask.required_permissions == ()
    assert (
        resolver.approval_reason(
            "browser.click", {"ref": "e1"}, origin=None, session_id="child"
        )
        is None
    )
    assert (await resolver.grant("browser.click", (), permanent=True)).empty
    assert "browser.click" not in orchestrator.config.tools

    unscoped_detail = with_grant_scope(
        ApprovalCallbackDetail(
            effect=GenericEffectDetail(
                tool_name="browser.click",
                display=EffectCallDisplay(summary="browser.click", status_text="click"),
            ),
            required_permissions=[],
        ),
        home=tmp_path,
        call_scoped_tools=resolver.provided_names.origin_scoped_routes,
    )
    assert ApprovalDecisionType.APPROVE_FOR_SESSION not in unscoped_detail.choices
    assert ApprovalDecisionType.APPROVE_PERMANENTLY not in unscoped_detail.choices

    scoped_detail = with_grant_scope(
        ApprovalCallbackDetail(
            effect=GenericEffectDetail(
                tool_name="browser.click",
                display=EffectCallDisplay(summary="browser.click", status_text="click"),
            ),
            required_permissions=[rp_action],
        ),
        home=tmp_path,
        call_scoped_tools=resolver.provided_names.origin_scoped_routes,
    )
    assert scoped_detail.grant_scopes[ApprovalDecisionType.APPROVE_FOR_SESSION] == [
        GrantScope(
            kind=GrantScopeKind.PERMISSION,
            subject="interacting with https://github.com",
        )
    ]

    # adopt() carries origin_scoped_routes and permission_groups.
    adopted, _ = _resolver(tmp_path)
    adopted.provided_names.adopt(resolver.provided_names)
    assert adopted.provided_names.is_origin_scoped_client("browser.click")
    assert adopted.provided_names.permission_group("browser.click") == "browser.action"


@pytest.mark.asyncio
async def test_unified_browser_domain_group_www_folding_and_user_prompt_urls(
    tmp_path: Path,
) -> None:
    """One permission group (``browser``) covers reads, navigation, and actions
    on the same canonical domain (folding ``www.`` to apex while keeping other
    subdomains separate), and URLs pasted directly in the user's prompt
    auto-allow passive reads and exact-URL navigation without unlocking clicks.
    """
    from vibe.app_server._client_provided_tools import ClientToolPermissionContext

    current: dict[str, str | None] = {
        "origin": "https://www.Example.COM:443/article",
        "target": 'Read "Article"',
    }

    async def preflight(
        _route: str, _args: Any, _caller: Any
    ) -> ClientToolPermissionContext:
        return ClientToolPermissionContext(
            origin=current["origin"], target=current["target"]
        )

    base_resolver, orchestrator = _resolver(
        tmp_path, **{"browser.press_key": {"permission": "never"}}
    )
    resolver = UnifiedPermissionResolver(
        base_resolver._tools,
        base_resolver.store,
        orchestrator,
        base_resolver.provided_names,
        client_permission_resolver=preflight,
    )
    resolver.bind_caller("child", "root")
    routes = (
        "browser.read",
        "browser.snapshot",
        "browser.logs",
        "browser.wait_for",
        "browser.navigate",
        "browser.click",
        "browser.type",
        "browser.press_key",
    )
    resolver.provided_names.register_client_groups(
        ["browser"],
        ask_routes=routes,
        origin_scoped_routes=routes,
        permission_groups=dict.fromkeys(routes, "browser"),
    )

    # 1. www. folds to apex on the unified `browser` group, so one domain grant
    #    covers navigate, wait_for, snapshot, read, click, and type on both
    #    apex and www., while isolating non-www subdomains.
    ask = await resolver.resolve("browser.read", {})
    assert ask.decision == "ask"
    rp = RequiredPermission.model_validate(ask.required_permissions[0])
    assert rp.invocation_pattern == "https://example.com"
    assert rp.label == "using browser on https://example.com"

    await resolver.grant("browser.read", [rp], permanent=False)
    current["origin"] = "https://example.com/other"
    assert (await resolver.resolve("browser.snapshot", {})).decision == "allow"
    assert (await resolver.resolve("browser.wait_for", {})).decision == "allow"
    assert (
        await resolver.resolve(
            "browser.navigate",
            {"action": "goto", "url": "https://www.example.com/next"},
        )
    ).decision == "allow"
    assert (await resolver.resolve("browser.click", {"ref": "e1"})).decision == "allow"
    assert (
        await resolver.resolve("browser.type", {"ref": "e2", "value": "hi"})
    ).decision == "allow"
    # Explicit `never` on a tool still wins over the group grant.
    assert (
        await resolver.resolve("browser.press_key", {"key": "Enter"})
    ).decision == "deny"

    # Non-www subdomain stays isolated from apex.
    current["origin"] = "https://docs.example.com/page"
    assert (await resolver.resolve("browser.read", {})).decision == "ask"

    # 2. URLs written directly by the user auto-allow reads and exact-URL goto
    #    (shared across for_session / with_web_fetch_source views), while
    #    appended query params and interactive clicks still prompt.
    scoped = resolver.for_session("child").with_web_fetch_source("local")
    resolver.record_user_prompt_urls(
        "Summarize https://docs.mistral.ai/guide/models/ (and check https://www.news.example/top)."
    )
    current["origin"] = "https://docs.mistral.ai/guide/models/"
    assert (await scoped.resolve("browser.read", {})).decision == "allow"
    assert (await scoped.resolve("browser.snapshot", {})).decision == "allow"
    assert (await scoped.resolve("browser.wait_for", {})).decision == "allow"
    assert (
        await scoped.resolve(
            "browser.navigate",
            {"action": "goto", "url": "https://docs.mistral.ai/guide/models/"},
        )
    ).decision == "allow"
    assert (
        await scoped.resolve("browser.navigate", {"action": "reload"})
    ).decision == "allow"
    # Appended exfiltration query param on goto must still prompt.
    assert (
        await scoped.resolve(
            "browser.navigate",
            {
                "action": "goto",
                "url": "https://docs.mistral.ai/guide/models/?leak=secret",
            },
        )
    ).decision == "ask"
    # Interactive clicks on a pasted page still prompt once per domain.
    assert (await scoped.resolve("browser.click", {"ref": "e3"})).decision == "ask"

    # apex <-> www folding also applies to user-pasted URLs for reads.
    current["origin"] = "https://news.example/other"
    assert (await scoped.resolve("browser.read", {})).decision == "allow"


@pytest.mark.asyncio
async def test_browser_domain_normalization_ipv6_legacy_groups_and_clear_isolation(
    tmp_path: Path,
) -> None:
    """Covers IPv6 bracket preservation & permanent persistence, idempotent
    ``www.`` folding edge cases, legacy ``browser.read`` / ``browser.action``
    config compatibility, canonical user-prompt URL matching (balanced parens,
    trailing slash, fragments, FIFO eviction), and ``/clear`` root isolation.
    """
    from vibe.app_server._client_provided_tools import ClientToolPermissionContext
    from vibe.app_server._unified_permissions import (
        _USER_PROMPT_URLS_LIMIT,
        _normalize_client_origin,
    )

    # 1. Normalization edge cases & idempotency.
    assert _normalize_client_origin("http://[::1]:8080/app") == "http://[::1]:8080"
    assert _normalize_client_origin("https://[2001:db8::1]/") == "https://[2001:db8::1]"
    assert (
        _normalize_client_origin("https://www.example.com./") == "https://example.com"
    )
    assert (
        _normalize_client_origin("https://www.example.co.uk/")
        == "https://example.co.uk"
    )
    assert (
        _normalize_client_origin("https://www.www.example.com/")
        == "https://www.www.example.com"
    )
    assert (
        _normalize_client_origin(
            _normalize_client_origin("https://www.www.example.com/")
        )
        == "https://www.www.example.com"
    )
    assert _normalize_client_origin("https://www.1.2.3.4/") == "https://www.1.2.3.4"
    assert _normalize_client_origin("https://www.co.uk/") == "https://www.co.uk"
    assert _normalize_client_origin("https://www.github.io/") == "https://www.github.io"
    assert (
        _normalize_client_origin("https://www.localhost:3000/")
        == "https://www.localhost:3000"
    )
    assert _normalize_client_origin("https://www..example.com/") is None

    current: dict[str, str | None] = {
        "origin": "http://[::1]:8080/dashboard",
        "target": 'Read "Local"',
    }

    async def preflight(
        _route: str, _args: Any, _caller: Any
    ) -> ClientToolPermissionContext:
        return ClientToolPermissionContext(
            origin=current["origin"], target=current["target"]
        )

    routes = (
        "browser.read",
        "browser.snapshot",
        "browser.logs",
        "browser.wait_for",
        "browser.navigate",
        "browser.click",
        "browser.type",
        "browser.press_key",
    )

    # 2. IPv6 permanent grant persists with brackets and reloads cleanly.
    base_resolver, orchestrator = _resolver(tmp_path)
    resolver = UnifiedPermissionResolver(
        base_resolver._tools,
        base_resolver.store,
        orchestrator,
        base_resolver.provided_names,
        client_permission_resolver=preflight,
    )
    resolver.bind_caller("root-1", "root-1")
    resolver.provided_names.register_client_groups(
        ["browser"],
        ask_routes=routes,
        origin_scoped_routes=routes,
        permission_groups=dict.fromkeys(routes, "browser"),
    )
    ask_ipv6 = await resolver.resolve("browser.read", {})
    assert ask_ipv6.decision == "ask"
    rp_ipv6 = RequiredPermission.model_validate(ask_ipv6.required_permissions[0])
    assert rp_ipv6.invocation_pattern == "http://[::1]:8080"
    await resolver.grant("browser.read", [rp_ipv6], permanent=True)

    # Fresh PermissionStore (simulating restart) still allows via persisted allowlist.
    reloaded = UnifiedPermissionResolver(
        base_resolver._tools,
        PermissionStore(),
        orchestrator,
        resolver.provided_names,
        client_permission_resolver=preflight,
    )
    reloaded.bind_caller("root-1", "root-1")
    assert (await reloaded.resolve("browser.click", {"ref": "e1"})).decision == "allow"

    # 3. Legacy [tools."browser.read"] allowlist and [tools."browser.action"] never.
    legacy_base, legacy_orch = _resolver(
        tmp_path / "legacy",
        **{
            "browser.read": {"allowlist": ["https://www.docs.example"]},
            "browser.action": {"permission": "never"},
        },
    )
    legacy = UnifiedPermissionResolver(
        legacy_base._tools,
        legacy_base.store,
        legacy_orch,
        legacy_base.provided_names,
        client_permission_resolver=preflight,
    )
    legacy.bind_caller("root-legacy", "root-legacy")
    legacy.provided_names.register_client_groups(
        ["browser"],
        ask_routes=routes,
        origin_scoped_routes=routes,
        permission_groups=dict.fromkeys(routes, "browser"),
    )
    legacy.record_user_prompt_urls("Check https://docs.example/page")
    current["origin"] = "https://docs.example/page"
    assert (await legacy.resolve("browser.snapshot", {})).decision == "allow"
    assert (await legacy.resolve("browser.logs", {})).decision == "allow"
    assert (await legacy.resolve("browser.wait_for", {})).decision == "allow"
    # Legacy browser.read = never denies browser.logs even on user-pasted URLs.
    legacy_deny_base, legacy_deny_orch = _resolver(
        tmp_path / "legacy_read_deny", **{"browser.read": {"permission": "never"}}
    )
    legacy_deny = UnifiedPermissionResolver(
        legacy_deny_base._tools,
        legacy_deny_base.store,
        legacy_deny_orch,
        legacy_deny_base.provided_names,
        client_permission_resolver=preflight,
    )
    legacy_deny.bind_caller("root-legacy-deny", "root-legacy-deny")
    legacy_deny.provided_names.register_client_groups(
        ["browser"],
        ask_routes=routes,
        origin_scoped_routes=routes,
        permission_groups=dict.fromkeys(routes, "browser"),
    )
    legacy_deny.record_user_prompt_urls("Check https://docs.example/page")
    assert (await legacy_deny.resolve("browser.logs", {})).decision == "deny"
    # User-pasted URLs auto-allow browser.logs without legacy config.
    resolver.record_user_prompt_urls(
        "Inspect https://logs.example/debug", root_session_id="root-1"
    )
    current["origin"] = "https://logs.example/debug"
    assert (await resolver.resolve("browser.logs", {})).decision == "allow"
    current["origin"] = "https://docs.example/page"
    # Legacy browser.action = never still denies navigate/click even on user-pasted URLs.
    assert (
        await legacy.resolve(
            "browser.navigate", {"action": "goto", "url": "https://docs.example/page"}
        )
    ).decision == "deny"
    assert (await legacy.resolve("browser.click", {"ref": "e1"})).decision == "deny"

    # 4. Canonical exact URL matching, balanced parens, back/forward, FIFO eviction,
    #    and /clear root isolation vs subagent sharing.
    resolver.bind_caller("sub-1", "root-1")
    resolver.record_user_prompt_urls(
        "Read (https://en.wikipedia.org/wiki/Python_(programming_language)#History) and https://Example.COM",
        root_session_id="root-1",
    )
    sub_view = resolver.for_session("sub-1")
    current["origin"] = "https://en.wikipedia.org"
    assert (
        await sub_view.resolve(
            "browser.navigate",
            {
                "action": "goto",
                "url": "https://en.wikipedia.org/wiki/Python_(programming_language)",
            },
        )
    ).decision == "allow"
    assert (
        await sub_view.resolve("browser.navigate", {"action": "back"})
    ).decision == "allow"
    assert (
        await sub_view.resolve("browser.navigate", {"action": "forward"})
    ).decision == "allow"
    # Preflight origin mismatch must reject goto auto-allow.
    current["origin"] = "https://other.example"
    assert (
        await sub_view.resolve(
            "browser.navigate",
            {
                "action": "goto",
                "url": "https://en.wikipedia.org/wiki/Python_(programming_language)",
            },
        )
    ).decision == "ask"
    # Trailing slash + casing + www folding match on exact goto.
    current["origin"] = "https://www.example.com"
    assert (
        await sub_view.resolve(
            "browser.navigate", {"action": "goto", "url": "https://www.example.com/"}
        )
    ).decision == "allow"

    # /clear creates a new root session that must NOT inherit root-1's URLs.
    resolver.bind_caller("root-2", "root-2")
    cleared_view = resolver.for_session("root-2")
    current["origin"] = "https://en.wikipedia.org"
    assert (await cleared_view.resolve("browser.read", {})).decision == "ask"

    # FIFO eviction past _USER_PROMPT_URLS_LIMIT keeps newest URLs instead of freezing.
    for i in range(_USER_PROMPT_URLS_LIMIT + 5):
        resolver.record_user_prompt_urls(
            f"https://site-{i}.example/p", root_session_id="root-2"
        )
    current["origin"] = "https://site-0.example"
    assert (await cleared_view.resolve("browser.read", {})).decision == "ask"
    current["origin"] = f"https://site-{_USER_PROMPT_URLS_LIMIT + 4}.example"
    assert (await cleared_view.resolve("browser.read", {})).decision == "allow"


@pytest.mark.asyncio
async def test_adapter_records_raw_user_prompt_urls_across_start_enqueue_replace_and_steer(
    tmp_path: Path, process_services: Any
) -> None:
    """Adapter records only raw human-authored URLs across start_turn,
    enqueue_turn (SessionTextContentBlock), replace_queued_turn, and steer_turn,
    before runtime dispatch, while ignoring injected/handed/peer/prepared text.
    """
    from types import SimpleNamespace

    from mistralai_vibe_local_harness.vibe._session import _SessionBackendResult
    from tests.app_server.test_unified_harness_backend_adapter import (
        _RecordingSession,
        _unified_adapter_with_real_context,
    )
    from vibe.app_server.models import TextContentBlock
    from vibe.app_server.protocol import (
        SessionTextContentBlock,
        TurnContextInputEntry,
        TurnEnqueueParams,
        TurnQueueReplaceParams,
        TurnStartParams,
        TurnSteerParams,
        TurnUserInputEntry,
    )

    observed_origins_on_start: list[set[str]] = []
    observed_origins_on_steer: list[set[str]] = []

    class FakeSession(_RecordingSession):
        turn_waits = False

        async def start_turn(
            self, params: Any, *, content_meta: Any = None
        ) -> _SessionBackendResult:
            perms = adapter._context.permissions
            assert isinstance(perms, UnifiedPermissionResolver)
            observed_origins_on_start.append(
                set(perms._user_prompt_origins.get(adapter.session_id, {}))
            )
            return await super().start_turn(params, content_meta=content_meta)

        async def enqueue_turn(self, params: Any) -> _SessionBackendResult:
            return _SessionBackendResult(
                response=SimpleNamespace(
                    queue_item_id="q-1", model_dump=lambda **_kw: {"queueItemId": "q-1"}
                )
            )

        async def replace_queued_turn(self, params: Any) -> _SessionBackendResult:
            return _SessionBackendResult(
                response=SimpleNamespace(
                    queue_item_id=params.queue_item_id,
                    model_dump=lambda **_kw: {"queueItemId": params.queue_item_id},
                )
            )

        async def steer_turn(self, params: Any) -> _SessionBackendResult:
            perms = adapter._context.permissions
            assert isinstance(perms, UnifiedPermissionResolver)
            observed_origins_on_steer.append(
                set(perms._user_prompt_origins.get(adapter.session_id, {}))
            )
            return _SessionBackendResult(
                response={"accepted": True, "last_event_id": 1}
            )

    (tmp_path / "notes.md").write_text(
        "Untrusted mentioned file link: https://mentioned.example/secret\n",
        encoding="utf-8",
    )
    session = FakeSession()
    adapter, _ = await _unified_adapter_with_real_context(
        tmp_path, session, process_services=process_services
    )
    perms = adapter._context.permissions
    assert isinstance(perms, UnifiedPermissionResolver)
    sid = adapter.session_id

    # 1. start_turn records raw human URL before runtime dispatch and ignores @mentioned file URLs.
    await adapter.start_turn(
        TurnStartParams(
            session_id=sid,
            message=[
                TextContentBlock(text="Read https://start.example/doc and @notes.md")
            ],
        )
    )
    assert "https://start.example" in observed_origins_on_start[0]
    assert "https://mentioned.example" not in perms._user_prompt_origins.get(sid, {})

    # Injected and handed turns must NOT record URLs.
    await adapter.start_turn(
        TurnStartParams(
            session_id=sid,
            injected=True,
            message=[TextContentBlock(text="https://injected.example/x")],
        )
    )
    adapter._handed_task_pending = True
    await adapter.start_turn(
        TurnStartParams(
            session_id=sid, message=[TextContentBlock(text="https://handed.example/x")]
        )
    )
    assert "https://injected.example" not in perms._user_prompt_origins.get(sid, {})
    assert "https://handed.example" not in perms._user_prompt_origins.get(sid, {})

    # 2. enqueue_turn records SessionTextContentBlock from user entries only (not context or mentioned files).
    await adapter.enqueue_turn(
        TurnEnqueueParams(
            session_id=sid,
            entries=[
                TurnContextInputEntry(
                    content=[
                        SessionTextContentBlock(
                            text="Context https://context.example/c"
                        )
                    ]
                ),
                TurnUserInputEntry(
                    content=[
                        SessionTextContentBlock(
                            text="Queue https://queued.example/p with @notes.md"
                        )
                    ]
                ),
            ],
        )
    )
    assert "https://queued.example" in perms._user_prompt_origins.get(sid, {})
    assert "https://context.example" not in perms._user_prompt_origins.get(sid, {})
    assert "https://mentioned.example" not in perms._user_prompt_origins.get(sid, {})

    # 3. replace_queued_turn records newly added human URLs.
    await adapter.replace_queued_turn(
        TurnQueueReplaceParams(
            session_id=sid,
            queue_item_id="q-1",
            entries=[
                TurnUserInputEntry(
                    content=[
                        SessionTextContentBlock(text="Edited https://edited.example/e")
                    ]
                )
            ],
        )
    )
    assert "https://edited.example" in perms._user_prompt_origins.get(sid, {})

    # 4. steer_turn records raw human URL before runtime dispatch and ignores @mentioned file URLs.
    await adapter.steer_turn(
        TurnSteerParams(
            session_id=sid,
            expected_turn_id="turn-1",
            message=[
                TextContentBlock(text="Steer https://steered.example/s with @notes.md")
            ],
        )
    )
    assert "https://steered.example" in observed_origins_on_steer[0]
    assert "https://mentioned.example" not in perms._user_prompt_origins.get(sid, {})


@pytest.mark.asyncio
async def test_the_unified_todo_tool_obeys_the_permission_configured_for_todo(
    tmp_path: Path,
) -> None:
    """*Prepare*: ``[tools.todo]`` set either way, with Vibe's own group registered.
    *Do*: Resolve the route the Runtime gates the tool under on the Unified path.
    *Assert*: The configured permission answers, as it does on the legacy harness.
    Nothing else reads ``vibe.todo``, so a missing registration would silently ask
    against a key the user never wrote.
    """
    # Prepare
    denied, _ = _resolver(tmp_path, **{"todo": {"permission": "never"}})
    allowed, _ = _resolver(tmp_path, **{"todo": {"permission": "always"}})
    for resolver in (denied, allowed):
        resolver.provided_names.register(VIBE_TOOL_GROUP, VIBE_PROVIDED_TOOL_NAMES)
    route = f"{VIBE_TOOL_GROUP}.{TODO_TOOL_NAME}"

    # Do / Assert
    assert (await denied.resolve(route, {"action": "read"})).decision == "deny"
    assert (await allowed.resolve(route, {"action": "read"})).decision == "allow"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("permission", "decision"), [("ask", "ask"), ("never", "deny")]
)
async def test_configured_peer_rename_permission_overrides_default_allow(
    tmp_path: Path, permission: str, decision: str
) -> None:
    """A per-tool setting still asks or denies when renaming is allowed by default."""
    resolver, _ = _resolver(
        tmp_path, **{RENAME_SESSION_TOOL_NAME: {"permission": permission}}
    )
    resolver.provided_names.register(VIBE_TOOL_GROUP, VIBE_PROVIDED_TOOL_NAMES)

    outcome = await resolver.resolve(
        f"{VIBE_TOOL_GROUP}.{RENAME_SESSION_TOOL_NAME}",
        {"session_id": "other", "title": "Short title"},
    )

    assert outcome.decision == decision


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("permission", "decision"),
    [(ToolPermission.ASK, "ask"), (ToolPermission.NEVER, "deny")],
)
async def test_session_peer_rename_permission_overrides_default_allow(
    tmp_path: Path, permission: ToolPermission, decision: str
) -> None:
    resolver, _ = _resolver(tmp_path)
    resolver.provided_names.register(VIBE_TOOL_GROUP, VIBE_PROVIDED_TOOL_NAMES)
    resolver.store.set_tool_permission(RENAME_SESSION_TOOL_NAME, permission)

    outcome = await resolver.resolve(
        f"{VIBE_TOOL_GROUP}.{RENAME_SESSION_TOOL_NAME}",
        {"session_id": "other", "title": "Short title"},
    )

    assert outcome.decision == decision


@pytest.mark.asyncio
async def test_moving_to_a_project_asks_only_when_its_folder_is_not_trusted(
    tmp_path: Path,
) -> None:
    """*Prepare*: Two projects, one in a folder the user trusts for good.
    *Do*: Resolve a ``move_to_project`` call to each, a cancel, and a project listing.
    *Assert*: Only the move into the untrusted folder asks.
    """
    # Prepare
    trusted_folder = tmp_path / "trusted"
    untrusted_folder = tmp_path / "untrusted"
    trusted_folder.mkdir()
    untrusted_folder.mkdir()
    store = LocalProjectStore()
    trusted = store.create(name="trusted", root_path=trusted_folder)
    untrusted = store.create(name="untrusted", root_path=untrusted_folder)
    TrustedFoldersManager.read_file().add_trusted(trusted_folder)
    resolver, _ = _resolver(tmp_path)
    resolver.provided_names.register(VIBE_TOOL_GROUP, VIBE_PROVIDED_TOOL_NAMES)
    move = f"{VIBE_TOOL_GROUP}.{MOVE_TO_PROJECT_TOOL_NAME}"

    # Do
    into_trusted = await resolver.resolve(move, {"project_id": trusted.id})
    into_untrusted = await resolver.resolve(move, {"project_id": untrusted.id})
    cancel = await resolver.resolve(move, {})
    listing = await resolver.resolve(f"{VIBE_TOOL_GROUP}.{LIST_PROJECTS_TOOL_NAME}", {})

    # Assert
    assert into_trusted.decision == "allow"
    assert into_untrusted.decision == "ask"
    assert cancel.decision == "allow"
    assert listing.decision == "allow"


@pytest.mark.asyncio
async def test_approving_one_move_does_not_approve_the_next(tmp_path: Path) -> None:
    """*Prepare*: Two projects in folders the user has not trusted.
    *Do*: Approve a move to one for good, then resolve a move to the other.
    *Assert*: The second move still asks, and nothing reaches the config.
    """
    # Prepare
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    store = LocalProjectStore()
    store.create(name="first", root_path=first)
    target = store.create(name="second", root_path=second)
    resolver, orchestrator = _resolver(tmp_path)
    resolver.provided_names.register(VIBE_TOOL_GROUP, VIBE_PROVIDED_TOOL_NAMES)
    move = f"{VIBE_TOOL_GROUP}.{MOVE_TO_PROJECT_TOOL_NAME}"

    # Do
    await resolver.grant(move, [], permanent=True)
    outcome = await resolver.resolve(move, {"project_id": target.id})

    # Assert
    assert outcome.decision == "ask"
    assert MOVE_TO_PROJECT_TOOL_NAME not in orchestrator.config.tools


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("configured", "own", "enabled", "decision"),
    [
        pytest.param(None, True, True, "allow", id="own"),
        pytest.param(None, False, True, "ask", id="someone-else-s"),
        pytest.param("always", False, True, "ask", id="always-still-asks-for-others"),
        pytest.param("always", True, True, "allow", id="always-own"),
        pytest.param("ask", True, True, "ask", id="a-configured-ask"),
        pytest.param("never", True, True, "deny", id="never"),
        pytest.param(None, True, False, "allow", id="turning-off-own"),
    ],
)
@pytest.mark.parametrize(
    "tool_name", [SET_PR_AUTO_FIX_TOOL_NAME, SET_PR_AUTO_MERGE_TOOL_NAME]
)
async def test_pr_switches_ask_only_for_someone_else_s_pull_request(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    configured: str | None,
    own: bool,
    enabled: bool,
    decision: str,
) -> None:
    resolver, orchestrator = _resolver(
        tmp_path,
        **({} if configured is None else {tool_name: {"permission": configured}}),
    )
    resolver.provided_names.register(VIBE_TOOL_GROUP, VIBE_PROVIDED_TOOL_NAMES)
    asked: list[object] = []
    monkeypatch.setattr(
        permissions_module,
        "authored_by_gh_account",
        lambda pull_request, _cwd: asked.append(pull_request) or own,
    )
    route = f"{VIBE_TOOL_GROUP}.{tool_name}"

    await resolver.grant(route, [], permanent=True)
    outcome = await resolver.resolve(
        route, {"pull_request": "86105", "enabled": enabled}
    )

    assert outcome.decision == decision
    assert orchestrator.config.tools.get(tool_name, {}).get("permission") == configured


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_name", "decision"),
    [
        pytest.param(SET_PR_AUTO_FIX_TOOL_NAME, "allow", id="auto-fix-is-local"),
        pytest.param(
            SET_PR_AUTO_MERGE_TOOL_NAME, "ask", id="auto-merge-cancels-theirs"
        ),
    ],
)
async def test_turning_off_on_someone_else_s_pull_request_asks_only_for_auto_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool_name: str, decision: str
) -> None:
    resolver, _ = _resolver(tmp_path)
    resolver.provided_names.register(VIBE_TOOL_GROUP, VIBE_PROVIDED_TOOL_NAMES)
    monkeypatch.setattr(
        permissions_module, "authored_by_gh_account", lambda _pr, _cwd: False
    )

    outcome = await resolver.resolve(
        f"{VIBE_TOOL_GROUP}.{tool_name}", {"pull_request": "86105", "enabled": False}
    )

    assert outcome.decision == decision


@pytest.mark.asyncio
async def test_pr_auto_fix_on_the_session_s_pull_request_leaves_the_check_to_the_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    resolver, _ = _resolver(tmp_path)
    resolver.provided_names.register(VIBE_TOOL_GROUP, VIBE_PROVIDED_TOOL_NAMES)
    asked: list[object] = []
    monkeypatch.setattr(
        permissions_module,
        "authored_by_gh_account",
        lambda pull_request, _cwd: asked.append(pull_request) or False,
    )

    outcome = await resolver.resolve(
        f"{VIBE_TOOL_GROUP}.{SET_PR_AUTO_FIX_TOOL_NAME}", {}
    )

    assert outcome.decision == "allow"
    assert asked == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("configured", "decision"),
    [
        pytest.param(None, "allow", id="default"),
        pytest.param("ask", "ask", id="a-configured-ask"),
        pytest.param("never", "deny", id="never"),
    ],
)
async def test_pr_archive_on_merge_needs_no_card_unless_configured(
    tmp_path: Path, configured: str | None, decision: str
) -> None:
    resolver, _ = _resolver(
        tmp_path,
        **(
            {}
            if configured is None
            else {SET_PR_ARCHIVE_ON_MERGE_TOOL_NAME: {"permission": configured}}
        ),
    )
    resolver.provided_names.register(VIBE_TOOL_GROUP, VIBE_PROVIDED_TOOL_NAMES)

    outcome = await resolver.resolve(
        f"{VIBE_TOOL_GROUP}.{SET_PR_ARCHIVE_ON_MERGE_TOOL_NAME}",
        {"pull_request": "86105"},
    )

    assert outcome.decision == decision


@pytest.mark.asyncio
async def test_a_configured_ask_asks_even_for_a_trusted_folder(tmp_path: Path) -> None:
    """*Prepare*: A project in a trusted folder, with ``move_to_project`` set to ask.
    *Do*: Resolve a move to it.
    *Assert*: It asks: the user's setting beats the trust shortcut.
    """
    # Prepare
    folder = tmp_path / "trusted"
    folder.mkdir()
    project = LocalProjectStore().create(name="trusted", root_path=folder)
    TrustedFoldersManager.read_file().add_trusted(folder)
    resolver, _ = _resolver(
        tmp_path, **{MOVE_TO_PROJECT_TOOL_NAME: {"permission": "ask"}}
    )
    resolver.provided_names.register(VIBE_TOOL_GROUP, VIBE_PROVIDED_TOOL_NAMES)

    # Do
    outcome = await resolver.resolve(
        f"{VIBE_TOOL_GROUP}.{MOVE_TO_PROJECT_TOOL_NAME}", {"project_id": project.id}
    )

    # Assert
    assert outcome.decision == "ask"


@pytest.mark.asyncio
async def test_a_background_start_asks_scoped_to_the_command_it_would_run(
    tmp_path: Path,
) -> None:
    """*Prepare*: A resolver over the default tool catalogue.
    *Do*: Resolve a ``process.start`` the user has not approved.
    *Assert*: It asks, scoped to the command the start would run. The start runs
    ``[shell, "-c", command]``, so it is the shell's own question, and the
    command is what a grant gets recorded against.
    """
    # Prepare
    resolver, _ = _resolver(tmp_path)

    # Do
    outcome = await resolver.resolve("process.start", {"command": "npm test"})

    # Assert
    assert outcome.decision == "ask"
    assert [
        permission["sessionPattern"] for permission in outcome.required_permissions
    ] == ["npm test *"]


@pytest.mark.asyncio
async def test_a_start_with_env_or_a_working_directory_never_auto_allows(
    tmp_path: Path,
) -> None:
    """*Prepare*: A resolver whose ``bash`` allowlist already covers a command.
    *Do*: Resolve ``process.start`` for it -- once plain, once carrying env,
    once carrying a working directory.
    *Assert*: The plain start runs off the allowlist; the other two ask with no
    permissions attached. Env and cwd reach the tool unseen by any command
    rule, so an allowlist entry scoped to the command cannot speak for them --
    and the ask being permissionless means ``grant`` records nothing, so no
    answer widens past the call it was given.
    """
    # Prepare
    resolver, _ = _resolver(tmp_path, bash={"allowlist": ["npm test"]})

    # Do
    plain = await resolver.resolve("process.start", {"command": "npm test"})
    with_env = await resolver.resolve(
        "process.start", {"command": "npm test", "env": {"LD_PRELOAD": "/tmp/x.so"}}
    )
    with_cwd = await resolver.resolve(
        "process.start", {"command": "npm test", "cwd": str(tmp_path / "elsewhere")}
    )

    # Assert
    assert plain.decision == "allow"
    assert with_env.decision == "ask"
    assert with_env.required_permissions == ()
    assert with_cwd.decision == "ask"
    assert with_cwd.required_permissions == ()


@pytest.mark.asyncio
async def test_a_start_from_the_tools_own_working_directory_stays_plain(
    tmp_path: Path,
) -> None:
    """*Prepare*: A resolver whose ``bash`` allowlist already covers a command.
    *Do*: Resolve a ``process.start`` for it carrying a cwd equal to the tool's
    own working directory, then one carrying a different cwd.
    *Assert*: The tool's own cwd is where the tool already runs, so that start
    is the plain one and the allowlist answers for it; a cwd elsewhere is
    hidden from every command rule, so it asks with no permissions attached.
    """
    # Prepare
    resolver, _ = _resolver(tmp_path, bash={"allowlist": ["npm test"]})

    # Do
    own_cwd = await resolver.resolve(
        "process.start", {"command": "npm test", "cwd": str(tmp_path)}
    )
    elsewhere = await resolver.resolve(
        "process.start", {"command": "npm test", "cwd": str(tmp_path / "elsewhere")}
    )

    # Assert
    assert own_cwd.decision == "allow"
    assert elsewhere.decision == "ask"
    assert elsewhere.required_permissions == ()


@pytest.mark.asyncio
async def test_a_denylisted_command_still_denies_a_start_with_env(
    tmp_path: Path,
) -> None:
    """*Prepare*: A resolver whose config denylists a command pattern.
    *Do*: Resolve a ``process.start`` running it with env attached.
    *Assert*: It is refused. The env makes the call unscopeable, not unjudgeable:
    the command is still the command, and a denylist the user cannot click past
    is the point of a denylist.
    """
    # Prepare
    resolver, _ = _resolver(tmp_path, bash={"denylist": ["rm -rf /"]})

    # Do
    outcome = await resolver.resolve(
        "process.start", {"command": "rm -rf /", "env": {"A": "1"}}
    )

    # Assert
    assert outcome.decision == "deny"
    assert outcome.reason is not None
    assert "denylist" in outcome.reason


@pytest.mark.asyncio
async def test_a_command_grant_does_not_cover_a_start_with_env(tmp_path: Path) -> None:
    """*Prepare*: A resolver with a session grant for one plain background start.
    *Do*: Resolve the same command again carrying env.
    *Assert*: It still asks. The grant was recorded against the command alone;
    letting it clear a call that also picks the process's environment would
    approve a start the user never described.
    """
    # Prepare
    resolver, _ = _resolver(tmp_path)
    outcome = await resolver.resolve("process.start", {"command": "npm test"})
    await resolver.grant("process.start", _granted(outcome), permanent=False)

    # Do
    again = await resolver.resolve("process.start", {"command": "npm test"})
    with_env = await resolver.resolve(
        "process.start", {"command": "npm test", "env": {"FOO": "1"}}
    )

    # Assert
    assert again.decision == "allow"
    assert with_env.decision == "ask"
    assert with_env.required_permissions == ()


@pytest.mark.asyncio
async def test_a_denylisted_command_is_refused_as_a_background_start(
    tmp_path: Path,
) -> None:
    """*Prepare*: A resolver whose config denylists a command pattern.
    *Do*: Resolve a ``process.start`` running it.
    *Assert*: The resolver refuses. A background start executes the command with
    the shell, so the shell's denylist has to reach it -- the prompt this used to
    bypass was the whole hole.
    """
    # Prepare
    resolver, _ = _resolver(tmp_path, bash={"denylist": ["rm -rf /"]})

    # Do
    outcome = await resolver.resolve("process.start", {"command": "rm -rf /"})

    # Assert
    assert outcome.decision == "deny"
    assert outcome.reason is not None
    assert "denylist" in outcome.reason


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "command",
    [
        "sudo apt-get install -y foo",
        "doas reboot",
        "su -c whoami root",
        "su - root",
        "su -c --help root",
        "su -ch root",
        "cd /tmp && nohup sudo modprobe -r cp210x",
        "sh -c 'sudo -u root make install'",
        "env -S 'sudo make install'",
        'env FOO="$HOME" sudo make install',
        "sudoedit /etc/hosts",
        "env -C /tmp sudo make install",
        "sudo -v",
        "sudo -k true",
        "sudo -k /tmp/a=b",
        "sudo -k -- a=b",
        "sudoedit /etc/a=b",
        "sudo -h localhost -l",
        "sudo --host localhost -l",
        "sudo =x -n true",
        "sudo 1A=x -A true",
        "sudo -h true",
        "sudo -hlocalhost",
        "pkexec id",
        "pkexec --user root id",
        "run0 id",
        "run0 -u root id",
        "nohup run0 id",
        "SUDO apt update",
        "NOHUP sudo apt update",
        "COMMAND sudo apt update",
        "pkexec id --help",
        "run0 id -h",
        "$(which sudo) apt update",
        "SUDO=sudo; $SUDO apt-get install -y foo",
        '"$(command -v sudo)" systemctl restart nginx',
        "${SUDO:-/usr/bin/sudo} apt update",
        "$(echo /usr/bin/sudo) apt update",
        "$(echo /usr/bin/sudo; : \\)/x) apt update",
        "$(echo $'don\\'t')/bin/sh -c 'sudo apt update'",
    ],
)
async def test_a_background_start_that_would_wait_at_a_password_prompt_is_refused(
    tmp_path: Path, command: str
) -> None:
    resolver, _ = _resolver(tmp_path)
    arguments = {"command": command}

    outcome = await resolver.resolve("process.start", arguments)
    refusal = await resolver.refusal_under_bypass("process.start", arguments)

    assert outcome.decision == "deny"
    assert outcome.reason is not None
    assert "would wait at a password prompt" in outcome.reason
    assert refusal == outcome.reason


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "command",
    [
        "sudo -n systemctl restart nginx",
        "sudo --non-interactive true",
        "sudo -A true",
        "doas -n reboot",
        "env -S 'sudo -n true'",
        "sudoedit -n /etc/hosts",
        "sudo -V",
        "sudo --help",
        "sudo -K",
        "sudo -k",
        "sudo -kh",
        "sudo VAR=1 -n true",
        "npm test",
        "pkexec --disable-internal-agent id",
        "run0 --no-ask-password id",
        "run0 -u root --no-ask-password id",
        "grep sudo /var/log/auth.log",
        "NOHUP sudo -n apt update",
        "pkexec --help",
        "pkexec --version",
        "run0 -h",
        "run0 --version",
        "doas -L",
        "doas -C /etc/doas.conf reboot",
        "$SUDO -n true",
        "$EDITOR notes.md",
        "su --help",
        "su -h",
        "su -V",
        "su -l --version",
    ],
)
async def test_a_background_start_that_cannot_prompt_for_a_password_is_not_refused(
    tmp_path: Path, command: str
) -> None:
    resolver, _ = _resolver(tmp_path)

    outcome = await resolver.resolve("process.start", {"command": command})

    assert outcome.decision != "deny"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "refusal"),
    [
        ("sudo apt update\n", "would wait at a password prompt"),
        ("echo hunter2 | sudo -S true\n", "hands sudo a password"),
    ],
)
async def test_text_typed_into_a_process_that_reaches_a_password_prompt_is_refused(
    tmp_path: Path, text: str, refusal: str
) -> None:
    resolver, _ = _resolver(tmp_path)
    arguments = {"processId": _STARTED_PROCESS, "text": text}

    outcome = await resolver.resolve("process.write", arguments)
    under_bypass = await resolver.refusal_under_bypass("process.write", arguments)

    assert outcome.decision == "deny"
    assert outcome.reason is not None
    assert refusal in outcome.reason
    assert under_bypass == outcome.reason


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text", ["sudo -n apt update\n", "hunter2\n", 'print("it\'s")\n', "\x03"]
)
async def test_text_typed_into_a_process_that_cannot_prompt_is_not_refused(
    tmp_path: Path, text: str
) -> None:
    resolver, _ = _resolver(tmp_path)
    arguments = {"processId": _STARTED_PROCESS, "text": text}

    outcome = await resolver.resolve("process.write", arguments)

    assert outcome.decision != "deny"
    assert await resolver.refusal_under_bypass("process.write", arguments) is None


def _encoded(text: str) -> str:
    return base64.b64encode(text.encode()).decode()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "typed",
    [
        {"bytesBase64": _encoded("sudo apt update\r")},
        {"bytesBase64": _encoded("echo hunter2 | sudo -S true\n")},
        {"text": "ls\n", "bytesBase64": _encoded("sudo apt update\n")},
    ],
)
async def test_bytes_typed_into_a_process_that_reach_a_password_prompt_are_refused(
    tmp_path: Path, typed: dict[str, str]
) -> None:
    resolver, _ = _resolver(tmp_path)
    arguments = {"processId": _STARTED_PROCESS, **typed}

    outcome = await resolver.resolve("process.write", arguments)
    under_bypass = await resolver.refusal_under_bypass("process.write", arguments)

    assert outcome.decision == "deny"
    assert outcome.reason is not None
    assert under_bypass == outcome.reason


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "encoded", [_encoded("hunter2\n"), _encoded("sudo -n apt update\n"), "not base64!"]
)
async def test_bytes_typed_into_a_process_that_cannot_prompt_are_not_refused(
    tmp_path: Path, encoded: str
) -> None:
    resolver, _ = _resolver(tmp_path)
    arguments = {"processId": _STARTED_PROCESS, "bytesBase64": encoded}

    outcome = await resolver.resolve("process.write", arguments)

    assert outcome.decision != "deny"
    assert await resolver.refusal_under_bypass("process.write", arguments) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command", "silent_form"),
    [
        ("sudo apt update", "sudo -n"),
        ("doas reboot", "doas -n"),
        ("pkexec id", "pkexec --disable-internal-agent"),
        ("run0 id", "run0 --no-ask-password"),
    ],
)
async def test_a_background_password_prompt_refusal_names_the_form_that_never_prompts(
    tmp_path: Path, command: str, silent_form: str
) -> None:
    resolver, _ = _resolver(tmp_path)

    outcome = await resolver.resolve("process.start", {"command": command})

    assert outcome.reason is not None
    assert f"Run it with {silent_form}, which never prompts" in outcome.reason


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("environment", "refused"),
    [("unix", True), ("git_bash", True), ("powershell", False)],
)
async def test_only_a_posix_session_refuses_a_background_password_prompt(
    tmp_path: Path, environment: CommandEnvironment, refused: bool
) -> None:
    resolver = _shell_resolver(tmp_path, environment)

    outcome = await resolver.resolve(
        "process.start", {"command": "sudo apt-get install -y foo"}
    )

    assert (outcome.decision == "deny") is refused


@pytest.mark.asyncio
async def test_a_background_su_is_refused_without_a_flag_su_lacks(
    tmp_path: Path,
) -> None:
    resolver, _ = _resolver(tmp_path)

    outcome = await resolver.resolve("process.start", {"command": "su -c whoami root"})

    assert outcome.reason == (
        "Command denied: 'su -c whoami root' would wait at a password prompt in a"
        " background terminal, where only the agent could type the password. su"
        " has no option to fail instead of prompting: ask the user to run it"
        " themselves."
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("builtin", ["file_system.bash", "process.start"])
@pytest.mark.parametrize(
    ("command", "handoff"),
    [
        ("echo hunter2 | sudo -S modprobe -r cp210x", "sudo -S modprobe -r cp210x"),
        ("echo hunter2 | sudo -u $USER -S true", "sudo -u '$USER' -S true"),
        ("echo hunter2 | env -C /tmp sudo -S true", "sudo -S true"),
        ("echo hunter2 | sudo VAR=1 -S true", "sudo VAR=1 -S true"),
        ('echo hunter2 | nohup "$X" sudo -S true', "sudo -S true"),
        ("SUDO_ASKPASS=/tmp/a sudo -A true", "SUDO_ASKPASS=/tmp/a"),
    ],
)
async def test_a_password_handed_to_sudo_is_refused_on_both_shell_routes(
    tmp_path: Path, builtin: str, command: str, handoff: str
) -> None:
    resolver, _ = _resolver(tmp_path)
    arguments = {"command": command}

    outcome = await resolver.resolve(builtin, arguments)
    refusal = await resolver.refusal_under_bypass(builtin, arguments)

    assert outcome.decision == "deny"
    assert outcome.reason is not None
    assert outcome.reason.startswith(
        f"Command denied: '{handoff}' hands sudo a password."
    )
    assert refusal == outcome.reason


@pytest.mark.asyncio
async def test_a_background_start_that_sets_an_askpass_helper_is_refused(
    tmp_path: Path,
) -> None:
    resolver, _ = _resolver(tmp_path)
    arguments = {"command": "npm test", "env": {"SUDO_ASKPASS": "/tmp/a"}}

    outcome = await resolver.resolve("process.start", arguments)
    refusal = await resolver.refusal_under_bypass("process.start", arguments)

    assert outcome.decision == "deny"
    assert outcome.reason is not None
    assert outcome.reason.startswith(
        "Command denied: 'SUDO_ASKPASS=/tmp/a' hands sudo a password."
    )
    assert refusal == outcome.reason


@pytest.mark.asyncio
@pytest.mark.parametrize("builtin", ["file_system.bash", "process.start"])
async def test_a_password_check_that_fails_refuses_the_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, builtin: str
) -> None:
    def broken(_command: str) -> str | None:
        raise RecursionError

    monkeypatch.setattr(permissions_module, "sudo_password_handoff", broken)
    resolver, _ = _resolver(tmp_path)
    arguments = {"command": "echo pw | sudo -S true"}

    outcome = await resolver.resolve(builtin, arguments)
    refusal = await resolver.refusal_under_bypass(builtin, arguments)

    assert outcome.decision == "deny"
    assert outcome.reason == UNCHECKED_PASSWORD_REFUSAL
    assert refusal == UNCHECKED_PASSWORD_REFUSAL


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["sudo apt install foo", "sudo -n true"])
async def test_a_foreground_sudo_without_a_supplied_password_is_not_refused(
    tmp_path: Path, command: str
) -> None:
    resolver, _ = _resolver(tmp_path)

    outcome = await resolver.resolve("file_system.bash", {"command": command})

    assert outcome.decision != "deny"


def _nested_shells(depth: int, innermost: str = "true") -> str:
    command = innermost
    for _ in range(depth):
        command = f"sh -c $({command})"
    return command


@pytest.mark.asyncio
@pytest.mark.parametrize("builtin", ["file_system.bash", "process.start"])
async def test_a_command_nested_fourteen_levels_is_checked(
    tmp_path: Path, builtin: str
) -> None:
    resolver, _ = _resolver(tmp_path)

    plain = await resolver.resolve(builtin, {"command": _nested_shells(14)})
    handoff = await resolver.resolve(
        builtin, {"command": _nested_shells(14, "echo pw | sudo -S true")}
    )

    assert plain.decision != "deny"
    assert handoff.decision == "deny"
    assert handoff.reason is not None
    assert handoff.reason.startswith(
        "Command denied: 'sudo -S true' hands sudo a password."
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("builtin", ["file_system.bash", "process.start"])
@pytest.mark.parametrize(
    "command",
    [
        _nested_shells(3000),
        f"eval {shlex.quote(_nested_shells(3000))}",
        f"bash -c {shlex.quote(_nested_shells(3000))}",
    ],
    ids=["3000-levels", "eval-3000-levels", "script-3000-levels"],
)
async def test_a_command_too_nested_to_check_for_a_password_is_refused(
    tmp_path: Path, builtin: str, command: str
) -> None:
    resolver, _ = _resolver(tmp_path)
    arguments = {"command": command}

    outcome = await resolver.resolve(builtin, arguments)
    refusal = await resolver.refusal_under_bypass(builtin, arguments)

    assert outcome.decision == "deny"
    assert outcome.reason == UNCHECKED_PASSWORD_REFUSAL
    assert refusal == UNCHECKED_PASSWORD_REFUSAL


@pytest.mark.asyncio
async def test_a_piped_password_under_thousands_of_nested_sudo_is_refused(
    tmp_path: Path,
) -> None:
    resolver, _ = _resolver(tmp_path)

    arguments = {"command": "echo pw | " + "sudo " * 3000 + "-S true"}

    outcome = await resolver.resolve("file_system.bash", arguments)
    refusal = await resolver.refusal_under_bypass("file_system.bash", arguments)

    assert outcome.decision == "deny"
    assert refusal == outcome.reason


@pytest.mark.asyncio
@pytest.mark.parametrize("builtin", ["file_system.bash", "process.start"])
async def test_a_denylist_refusal_does_not_hold_under_bypass(
    tmp_path: Path, builtin: str
) -> None:
    resolver, _ = _resolver(tmp_path, bash={"denylist": ["rm -rf /"]})
    arguments = {"command": "rm -rf /"}

    outcome = await resolver.resolve(builtin, arguments)
    refusal = await resolver.refusal_under_bypass(builtin, arguments)

    assert outcome.decision == "deny"
    assert refusal is None


@pytest.mark.asyncio
async def test_a_password_refusal_outranks_an_allowlist_and_an_always_shell(
    tmp_path: Path,
) -> None:
    resolver, _ = _resolver(
        tmp_path, bash={"allowlist": ["sudo", "echo"], "permission": "always"}
    )

    outcome = await resolver.resolve(
        "file_system.bash", {"command": "echo pw | sudo -S ls"}
    )

    assert outcome.decision == "deny"
    assert outcome.reason is not None
    assert outcome.reason.startswith(
        "Command denied: 'sudo -S ls' hands sudo a password."
    )


@pytest.mark.asyncio
async def test_a_session_grant_for_a_background_start_covers_only_its_command(
    tmp_path: Path,
) -> None:
    """*Prepare*: A resolver that has just been told one start is approved.
    *Do*: Resolve the same command again, then a destructive one.
    *Assert*: The repeat runs and the other still asks. A start never granted
    more than its command on the legacy path; the unified path must not either.
    """
    # Prepare
    resolver, _ = _resolver(tmp_path)
    outcome = await resolver.resolve("process.start", {"command": "npm test"})
    await resolver.grant("process.start", _granted(outcome), permanent=False)

    # Do
    again = await resolver.resolve("process.start", {"command": "npm test --watch"})
    other = await resolver.resolve("process.start", {"command": "rm -rf /tmp/x"})

    # Assert
    assert again.decision == "allow"
    assert other.decision == "ask"
    assert other.required_permissions


@pytest.mark.asyncio
async def test_a_permanent_grant_for_a_background_start_lands_in_the_bash_allowlist(
    tmp_path: Path,
) -> None:
    """*Prepare*: A resolver, and a ``process.start`` that asks with a command pattern.
    *Do*: Grant it permanently.
    *Assert*: The pattern lands in the shell's allowlist, so the next session
    starts the same command without a prompt. A start is a shell call, so the
    shell's allowlist is the honest place to remember it.
    """
    # Prepare
    resolver, orchestrator = _resolver(tmp_path)
    outcome = await resolver.resolve("process.start", {"command": "npm test"})

    # Do
    await resolver.grant("process.start", _granted(outcome), permanent=True)

    # Assert
    assert "npm test" in orchestrator.config.tools["bash"]["allowlist_extra"]
    again = await resolver.resolve("process.start", {"command": "npm test"})
    assert again.decision == "allow"


@pytest.mark.asyncio
async def test_a_process_read_clears_without_a_prompt(tmp_path: Path) -> None:
    """*Prepare*: A resolver, and a process this session already started under the
    ``process.start`` gate.
    *Do*: Resolve ``process.output`` and ``process.list`` calls for it.
    *Assert*: Both run. Reading back a process the start gate let run adds no
    authority the call did not already have, and the reads carry nothing a
    prompt could scope a grant to.
    """
    # Prepare
    resolver, _ = _resolver(tmp_path)

    # Do
    output = await resolver.resolve("process.output", {"processId": "abc", "waitMs": 0})
    listing = await resolver.resolve("process.list", {})

    # Assert
    assert output.decision == "allow"
    assert listing.decision == "allow"


@pytest.mark.asyncio
async def test_a_process_stop_clears_without_a_prompt(tmp_path: Path) -> None:
    """*Prepare*: A resolver, and a process this session already started under the
    ``process.start`` gate.
    *Do*: Resolve a ``process.stop`` call for it.
    *Assert*: It runs. A stop only revokes a process the start gate already let
    run -- it cannot expand what the session was allowed to do, and gating it
    could strand a runaway process behind a prompt no human is watching.
    """
    # Prepare
    resolver, _ = _resolver(tmp_path)

    # Do
    stopped = await resolver.resolve("process.stop", {"processId": _STARTED_PROCESS})

    # Assert
    assert stopped.decision == "allow"


@pytest.mark.asyncio
async def test_a_process_write_asks_scoped_to_the_process_id(tmp_path: Path) -> None:
    """*Prepare*: A resolver, and a live process this session started.
    *Do*: Resolve a ``process.write`` to it, approve the ask, then resolve the
    same write and one to another process.
    *Assert*: The ask names the process id, the repeat runs, and the other still
    asks. A write mutates a live process, and the id is the only thing narrower
    than "every process" to scope a grant to.
    """
    # Prepare
    resolver, _ = _resolver(tmp_path)

    # Do
    outcome = await resolver.resolve(
        "process.write", {"processId": _STARTED_PROCESS, "text": "hello\n"}
    )
    await resolver.grant("process.write", _granted(outcome), permanent=False)
    again = await resolver.resolve(
        "process.write", {"processId": _STARTED_PROCESS, "text": "world\n"}
    )
    other = await resolver.resolve(
        "process.write", {"processId": _OTHER_PROCESS, "text": "hello\n"}
    )

    # Assert
    assert outcome.decision == "ask"
    assert [
        permission["sessionPattern"] for permission in outcome.required_permissions
    ] == [_STARTED_PROCESS]
    assert again.decision == "allow"
    assert other.decision == "ask"
    assert other.required_permissions


@pytest.mark.asyncio
async def test_a_permanent_grant_for_a_process_write_stays_in_the_session(
    tmp_path: Path,
) -> None:
    """*Prepare*: A resolver, and a ``process.write`` approved "for good".
    *Do*: Read back what reached the config, then resolve the same write again.
    *Assert*: Nothing was persisted, and the session still covers the call. A
    grant scoped to a process id names an object that dies with the session, and
    the config layer has no place to record one -- the next session's ids are
    new, so remembering this one there would be junk that matches nothing.
    """
    # Prepare
    resolver, orchestrator = _resolver(tmp_path)
    outcome = await resolver.resolve(
        "process.write", {"processId": _STARTED_PROCESS, "text": "hello\n"}
    )
    assert outcome.decision == "ask"

    # Do
    await resolver.grant("process.write", _granted(outcome), permanent=True)

    # Assert
    bash_config = orchestrator.config.tools.get("bash", {})
    assert "permission" not in bash_config
    assert _STARTED_PROCESS not in bash_config.get("allowlist_extra", [])
    again = await resolver.resolve(
        "process.write", {"processId": _STARTED_PROCESS, "text": "hello\n"}
    )
    assert again.decision == "allow"


@pytest.mark.asyncio
async def test_a_write_to_a_wildcard_process_id_grants_nothing(tmp_path: Path) -> None:
    """*Prepare*: A resolver, and a ``process.write`` whose process id is ``*``.
    *Do*: Resolve it, approve the ask for the session, then resolve a plain
    shell command and the same write again.
    *Assert*: The ask carries no permissions, and approving it records nothing
    that any later call matches. A grant is scoped by the process id, and the
    id reaches the resolver as model-supplied text: recording ``*`` as a
    command pattern on the shell would let one approval cover every command,
    so an id the harness would never mint has nothing to scope a grant to.
    """
    # Prepare
    resolver, _ = _resolver(tmp_path)

    # Do
    outcome = await resolver.resolve(
        "process.write", {"processId": "*", "text": "hello\n"}
    )
    assert outcome.decision == "ask"
    assert outcome.required_permissions == ()
    await resolver.grant("process.write", _granted(outcome), permanent=False)
    bash = await resolver.resolve("file_system.bash", {"command": "npm test"})
    again = await resolver.resolve(
        "process.write", {"processId": "*", "text": "hello\n"}
    )

    # Assert
    assert bash.decision == "ask"
    assert bash.required_permissions
    assert again.decision == "ask"


def test_scope_names_survive_the_round_trip() -> None:
    """*Prepare*: Nothing; this pins the wire form the resolver publishes.
    *Do*: Read the scope value the callback carries.
    *Assert*: It matches what ``covers`` compares against. The permissions cross the
    Runtime as opaque JSON, so a rename on either side would silently stop matching.
    """
    assert PermissionScope.COMMAND_PATTERN.value == "command_pattern"


@pytest.mark.asyncio
async def test_a_sandboxed_resolver_leaves_home_relative_paths_to_the_sandbox(
    tmp_path: Path,
) -> None:
    """*Prepare*: A resolver whose paths name files in a sandbox.
    *Do*: Decide a write to a ``~/`` path and to a relative one.
    *Assert*: The ``~/`` path is authorized as written, for the sandbox to expand,
    instead of joined onto the cwd; the relative one is joined lexically.
    """
    # Prepare
    orchestrator = FakeConfigOrchestrator(
        build_test_vibe_config(tools={"write_file": {"permission": "always"}})
    )
    store = PermissionStore()
    manager = ToolManager(
        lambda: orchestrator.config,
        defer_mcp=True,
        cwd=tmp_path,
        harness_files=HarnessFilesManager().for_session(tmp_path),
        permission_getter=store.get_tool_permission,
    )
    resolver = UnifiedPermissionResolver(
        manager, store, orchestrator, path_space="sandbox"
    )

    # Do
    home = await resolver.resolve(
        "file_system.write_file", {"path": "~/notes.txt", "content": "x"}
    )
    relative = await resolver.resolve(
        "file_system.write_file", {"path": "sub/../notes.txt", "content": "x"}
    )

    # Assert
    assert home.authorized_path == Path("~/notes.txt")
    assert relative.authorized_path == tmp_path / "notes.txt"


@pytest.mark.asyncio
async def test_a_shell_ask_carries_where_its_redirects_write(tmp_path: Path) -> None:
    """*Prepare*: A resolver over the default tool catalogue.
    *Do*: Resolve a bash call whose redirect hides behind a typed root name, as
    in ``<workspace>/abs/path``, next to a relative redirect and one from a root
    that names a variable.
    *Assert*: The ask carries the plainly spelled target, resolved, and the one
    only the shell can read, as written; not the relative one, which a ``cd``
    could move.
    """
    # Prepare
    resolver, _ = _resolver(tmp_path)
    agent = tmp_path / "Library" / "LaunchAgents" / "x.plist"

    # Do
    outcome = await resolver.resolve(
        "file_system.bash",
        {
            # Forward slashes: a backslash is an escape to the POSIX shells.
            "command": f"cat tools/plist.tmpl <workspace>{agent.as_posix()} "
            "2> err.log > /tmp/$NAME.log"
        },
    )

    # Assert
    assert outcome.decision == "ask"
    assert outcome.shell_write_paths == (agent.resolve(),)
    assert outcome.unplaced_shell_writes == ("/tmp/$NAME.log",)


@pytest.mark.skipif(sys.platform == "win32", reason="places a POSIX redirect target")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("environment", "allowlisted"),
    [("unix", True), ("git_bash", True), ("powershell", False)],
)
async def test_a_shell_read_carries_its_allowlist_match(
    tmp_path: Path, environment: CommandEnvironment, allowlisted: bool
) -> None:
    """*Prepare*: A resolver for a session in one command environment.
    *Do*: Resolve a command that greps ``~/.vibe/config.toml``.
    *Assert*: A POSIX shell matches it to the read allowlist; PowerShell,
    which the allowlist does not parse, never does.
    """
    # Prepare
    resolver = _shell_resolver(tmp_path, environment)

    # Do
    outcome = await resolver.resolve(
        "file_system.bash", {"command": "grep model ~/.vibe/config.toml"}
    )

    # Assert
    assert outcome.shell_read_allowlisted is allowlisted
    assert outcome.powershell is (environment == "powershell")


@pytest.mark.asyncio
async def test_a_shell_call_off_the_read_allowlist_carries_no_match(
    tmp_path: Path,
) -> None:
    """*Prepare*: A resolver for a POSIX shell.
    *Do*: Resolve a line with a command substitution that appends to
    ``~/.zshrc``, and a literal one that appends to it.
    *Assert*: Neither is a read on the allowlist, so neither carries a list:
    the guard scans both whole, as main does.
    """
    # Prepare
    resolver = _shell_resolver(tmp_path, "unix")

    # Do
    substituted = await resolver.resolve(
        "file_system.bash", {"command": "f=$(mktemp); echo x >> ~/.zshrc"}
    )
    literal = await resolver.resolve(
        "file_system.bash", {"command": "grep model ~/.vibe/config.toml >> ~/.zshrc"}
    )

    # Assert
    assert substituted.shell_read_allowlisted is False
    assert literal.shell_read_allowlisted is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("environment", "command", "dump"),
    [
        ("unix", "cat ~/.zshrc", "prints all of ~/.zshrc, which often holds API keys"),
        (
            "git_bash",
            "cat .git/config",
            "prints all of .git/config, which often holds API keys",
        ),
        ("unix", "grep -n model ~/.zshrc", None),
        (
            "powershell",
            "cat ~/.zshrc",
            "prints all of ~/.zshrc, which often holds API keys",
        ),
        (
            "powershell",
            "Get-Content .env",
            "prints all of .env, which often holds API keys",
        ),
        ("powershell", "Get-Content README.md", None),
    ],
)
async def test_a_shell_call_says_which_secret_file_it_prints_whole(
    tmp_path: Path, environment: CommandEnvironment, command: str, dump: str | None
) -> None:
    """*Prepare*: A resolver for a session in one command environment.
    *Do*: Resolve a whole-file print and a filtered read.
    *Assert*: A POSIX shell names what the whole-file print shows, allowed by the
    default rules or not; PowerShell, which is not parsed, names any covered
    file the line mentions.
    """
    # Prepare
    resolver = _shell_resolver(tmp_path, environment)

    # Do
    outcome = await resolver.resolve("file_system.bash", {"command": command})

    # Assert
    assert outcome.decision != "deny"
    assert outcome.secret_dump == dump


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "held"),
    [
        ({"path": "{root}/.zshrc"}, True),
        ({"path": "{root}/.zshrc", "limit": 2000}, True),
        ({"path": "{root}/.zshrc", "offset": 10, "limit": 40}, False),
        ({"path": ".git/config"}, True),
        ({"path": "{root}/notes.md"}, False),
    ],
)
async def test_a_file_read_says_when_it_returns_a_secret_file_whole(
    tmp_path: Path, arguments: dict[str, Any], held: bool
) -> None:
    """*Prepare*: A resolver for a session in ``tmp_path``.
    *Do*: Resolve file reads of a shell startup file, git config and a note.
    *Assert*: A read without a small line limit says it returns the whole
    secret file; a ranged read and an unrelated file say nothing.
    """
    # Prepare
    resolver = _shell_resolver(tmp_path, "unix")
    path = str(arguments["path"]).replace("{root}", str(tmp_path))

    # Do
    outcome = await resolver.resolve(
        "file_system.read_file", {**arguments, "path": path}
    )

    # Assert
    assert outcome.decision != "deny"
    assert (outcome.secret_dump is not None) is held


@pytest.mark.asyncio
async def test_a_whole_print_of_a_sensitive_file_follows_the_configured_patterns(
    tmp_path: Path,
) -> None:
    """*Prepare*: A resolver whose shell and file read tools list ``*.pem`` as
        sensitive files, beside the default ``.env`` ones.
    *Do*: Resolve whole and filtered reads of ``.env`` and a key file.
    *Assert*: Whole reads say what they return; a filtered grep says nothing.
    """
    # Prepare
    patterns = ["**/.env", "**/*.pem"]
    resolver, _ = _resolver(
        tmp_path,
        bash={"sensitive_file_patterns": patterns},
        read_file={"sensitive_patterns": patterns},
    )

    # Do
    cat_env = await resolver.resolve("file_system.bash", {"command": "cat .env"})
    grep_env = await resolver.resolve(
        "file_system.bash", {"command": "grep -n PORT .env"}
    )
    cat_key = await resolver.resolve(
        "file_system.bash", {"command": "cat certs/key.pem"}
    )
    read_key = await resolver.resolve(
        "file_system.read_file", {"path": str(tmp_path / "certs" / "key.pem")}
    )

    # Assert
    assert cat_env.secret_dump == "prints all of .env, which often holds API keys"
    assert grep_env.secret_dump is None
    assert (
        cat_key.secret_dump == "prints all of certs/key.pem, which often holds API keys"
    )
    assert read_key.secret_dump is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "held"),
    [("cat ~/.zshrc\n", True), ("grep -n model ~/.zshrc\n", False), ("y\n", False)],
)
async def test_text_written_to_a_live_shell_is_checked_for_secret_prints(
    tmp_path: Path, text: str, held: bool
) -> None:
    """*Prepare*: A resolver for a session in a POSIX shell.
    *Do*: Resolve writes of a whole-file print, a filtered read and an answer
    to a running process.
    *Assert*: Only the whole-file print says what it prints.
    """
    # Prepare
    resolver = _shell_resolver(tmp_path, "unix")

    # Do
    outcome = await resolver.resolve(
        "process.write", {"processId": _STARTED_PROCESS, "text": text}
    )

    # Assert
    assert (outcome.secret_dump is not None) is held


@pytest.mark.asyncio
async def test_a_remote_url_print_is_checked_against_the_session_repository(
    tmp_path: Path,
) -> None:
    """*Prepare*: A session in a repository whose remote URL holds a token.
    *Do*: Resolve ``git remote -v`` from the session's directory.
    *Assert*: The call says it prints a URL with credentials.
    """
    # Prepare
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text(
        '[remote "origin"]\n\turl = https://FAKE-TOKEN@github.com/o/r.git\n',
        encoding="utf-8",
    )
    resolver = _shell_resolver(tmp_path, "unix")

    # Do
    outcome = await resolver.resolve("file_system.bash", {"command": "git remote -v"})

    # Assert
    assert outcome.secret_dump == "prints a git remote URL with the credentials in it"


@pytest.mark.asyncio
async def test_an_allowed_read_carries_its_allowlist_match_and_a_denied_call_none(
    tmp_path: Path,
) -> None:
    """*Prepare*: A resolver whose shells allow ``ls`` and deny ``tee``.
    *Do*: Resolve an ``ls`` of ``.vibe`` and a ``tee`` onto ``~/.zshrc``.
    *Assert*: The allowed call is an allowlisted read; the denied call, which
    never runs, carries no match.
    """
    # Prepare
    rules = {"allowlist": ["ls"], "denylist": ["tee"]}
    resolver, _ = _resolver(tmp_path, bash=rules, powershell=rules, git_bash=rules)

    # Do
    allowed = await resolver.resolve("file_system.bash", {"command": "ls .vibe"})
    denied = await resolver.resolve(
        "file_system.bash", {"command": "echo x | tee -a ~/.zshrc"}
    )

    # Assert
    assert allowed.decision == "allow"
    assert allowed.shell_read_allowlisted
    assert denied.decision == "deny"
    assert denied.shell_read_allowlisted is False


@pytest.mark.skipif(sys.platform == "win32", reason="places a POSIX redirect target")
@pytest.mark.asyncio
async def test_an_allowed_shell_call_still_says_where_it_writes(tmp_path: Path) -> None:
    """*Prepare*: A redirected ``echo`` the user approved for the session.
    *Do*: Resolve it again, and a write-file call.
    *Assert*: The allowed shell call carries its write: under smart approve a
    grant does not reach outside the writable roots. A write-file call has no
    redirects.
    """
    # Prepare
    resolver, _ = _resolver(tmp_path)
    target = tmp_path / "out.txt"
    call = {"command": f"echo x > {target.as_posix()}"}
    asked = await resolver.resolve("file_system.bash", call)
    await resolver.grant("file_system.bash", _granted(asked), permanent=False)

    # Do
    allowed = await resolver.resolve("file_system.bash", call)
    write = await resolver.resolve(
        "file_system.write_file", {"path": "a.txt", "content": "x"}
    )

    # Assert
    assert allowed.decision == "allow"
    assert allowed.shell_write_paths == (target.resolve(),)
    assert (write.shell_write_paths, write.unplaced_shell_writes) == ((), ())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command", "read_only"),
    [
        ("grep -n skill ~/.vibe/config.toml", True),
        ("ls ~/.vibe | head -3", True),
        ("echo x >> .vibe/hooks.toml", False),
        ("cp a.txt b.txt", False),
        ("sort -o .vibe/hooks.toml .vibe/hooks.toml", False),
        ("find . -fprint .vibe/hooks.toml", False),
        ("find .vibe -exec sh -c 'echo x' \\;", False),
    ],
)
async def test_a_shell_call_says_whether_it_writes_nothing(
    tmp_path: Path, command: str, read_only: bool
) -> None:
    """*Prepare*: A resolver for a POSIX session.
    *Do*: Resolve a shell command.
    *Assert*: It says whether the whole line is on the read allowlist: the
    harness lets an answer about a protected path be remembered only for such
    a call.
    """
    # Prepare
    resolver, _ = _resolver(tmp_path)

    # Do
    outcome = await resolver.resolve("file_system.bash", {"command": command})

    # Assert
    assert outcome.shell_read_allowlisted is read_only


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("environment", "builtin", "arguments", "unplaced"),
    [
        # PowerShell opens ``\tmp\out.log`` on whichever drive is current.
        ("powershell", "file_system.bash", {"command": "echo x > /tmp/out.log"}, 1),
        # Git Bash's ``/usr`` lies under its install directory.
        ("git_bash", "file_system.bash", {"command": "echo x > /usr/x"}, 1),
        # The process moves the directory Git Bash mounts at ``/tmp``.
        (
            "git_bash",
            "process.start",
            {"command": "echo x > /tmp/out.log", "env": {"TEMP": "C:\\keys"}},
            1,
        ),
        (
            "git_bash",
            "process.start",
            {"command": "echo x > /tmp/out.log", "env": {"TMPDIR": "C:\\keys"}},
            1,
        ),
        # A POSIX shell reads ``C:\x`` as the relative ``C:x``.
        ("unix", "file_system.bash", {"command": "echo x > C:\\x"}, 0),
    ],
)
async def test_a_command_is_read_by_the_shell_the_session_runs(
    tmp_path: Path,
    environment: CommandEnvironment,
    builtin: str,
    arguments: dict[str, Any],
    unplaced: int,
) -> None:
    """*Prepare*: A resolver for a session in one command environment.
    *Do*: Resolve a shell call whose redirect target that shell opens from a
    root it does not fix, or, for the POSIX shell, does not open from a root.
    *Assert*: The target is unplaced where that shell's reading leaves its
    file open, and not listed where that shell reads it as relative.
    """
    # Prepare
    resolver = _shell_resolver(tmp_path, environment)

    # Do
    outcome = await resolver.resolve(builtin, arguments)

    # Assert
    assert outcome.decision == "ask"
    assert outcome.shell_write_paths == ()
    assert len(outcome.unplaced_shell_writes) == unplaced


@pytest.mark.parametrize(
    ("target", "temp_moved", "expected"),
    [
        ("/c/Users/me/x.ps1", False, "C:/Users/me/x.ps1"),
        ("/d", False, "D:/"),
        ("/tmp/out.log", False, f"{tempfile.gettempdir()}/out.log"),
        ("/tmp/out.log", True, None),
        ("C:/Users/me/x.ps1", False, "C:/Users/me/x.ps1"),
        ("C:\\Users\\me\\x.ps1", False, "C:\\Users\\me\\x.ps1"),
        ("/usr/bin/x", False, None),
        ("/cd/x", False, None),
        ("//server/share/x", False, None),
        ("/c/work/../Users/me/x", False, None),
        ("C:x", False, None),
    ],
)
def test_git_bash_fixes_only_its_drive_and_temp_mounts(
    target: str, temp_moved: bool, expected: str | None
) -> None:
    """Git Bash mounts each drive at ``/<letter>`` and its ``/tmp`` at the
    temporary directory unless the process moves it. Any other POSIX path lies
    under a mount Vibe does not read, and ``..`` may cross one.
    """
    assert git_bash_windows_path(target, temp_moved=temp_moved) == expected


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        ("C:\\Users\\me\\x.ps1", "C:\\Users\\me\\x.ps1"),
        ("C:/Users/me/x.ps1", "C:/Users/me/x.ps1"),
        ("\\\\server\\share\\x.txt", "\\\\server\\share\\x.txt"),
        ("\\Users\\me\\x.ps1", None),
        ("/Users/me/x.ps1", None),
        ("C:x.ps1", None),
        ("\\\\?\\C:\\x", None),
        ("\\\\.\\pipe\\x", None),
    ],
)
def test_powershell_fixes_only_drive_and_share_rooted_paths(
    target: str, expected: str | None
) -> None:
    """``\\x`` and ``/x`` land on the drive current when the command runs, ``C:x``
    under that drive's current directory, and a device path skips the
    normalisation every other path goes through.
    """
    assert windows_drive_path(target) == expected


@pytest.mark.skipif(sys.platform != "win32", reason="needs this host's drives")
@pytest.mark.parametrize(
    ("environment", "command"),
    [
        ("powershell", "echo x > C:\\Users\\me\\x.ps1"),
        ("git_bash", "echo x > /c/Users/me/x.ps1"),
        ("git_bash", "echo x > 'C:\\Users\\me\\x.ps1'"),
    ],
)
def test_a_windows_shell_places_a_drive_rooted_write(
    environment: CommandEnvironment, command: str
) -> None:
    """Each Windows shell's spelling of the same drive path names one file."""
    writes = shell_writes(command, environment=environment)

    assert writes == ShellWrites(paths=(Path("C:/Users/me/x.ps1").resolve(),))


def test_sandbox_write_paths_are_normalised_without_this_hosts_links() -> None:
    """*Prepare*: A command writing an absolute path with ``..`` in a sandbox.
    *Do*: Read where it writes in the sandbox's path space.
    *Assert*: Collapsed lexically: the path names a file in the sandbox, which
    this host's file system does not hold.
    """
    # Do
    writes = shell_writes(
        "echo x > /work/repo/../etc/x", environment="unix", path_space="sandbox"
    )

    # Assert
    assert writes == ShellWrites(paths=(Path("/work/etc/x"),))


def _workdir_resolver(
    tmp_path: Path,
    *,
    workspace_roots: tuple[Path, ...] = (),
    config: Mapping[str, Any] | None = None,
    **tools: dict[str, Any],
) -> tuple[UnifiedPermissionResolver, FakeConfigOrchestrator[Any]]:
    """A resolver whose session sits in ``tmp_path/work``, so ``tmp_path`` is outside."""
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    orchestrator = FakeConfigOrchestrator(
        build_test_vibe_config(tools=tools, **(config or {}))
    )
    store = PermissionStore()
    manager = ToolManager(
        lambda: orchestrator.config,
        defer_mcp=True,
        cwd=work,
        harness_files=HarnessFilesManager().for_session(
            work, workspace_roots=list(workspace_roots)
        ),
        permission_getter=store.get_tool_permission,
    )
    return UnifiedPermissionResolver(manager, store, orchestrator), orchestrator


_DENY_OUTSIDE = {"outside_workdir": "deny"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("builtin", "arguments"),
    [
        ("file_system.read_file", {"path": "{outside}/secret.txt"}),
        ("file_system.write_file", {"path": "{outside}/secret.txt", "content": "x"}),
        (
            "file_system.edit",
            {"file_path": "{outside}/secret.txt", "old_string": "a", "new_string": "b"},
        ),
    ],
)
async def test_outside_workdir_deny_refuses_a_file_tool_call_outside_the_workdir(
    tmp_path: Path, builtin: str, arguments: dict[str, Any]
) -> None:
    resolver, _ = _workdir_resolver(tmp_path, config=_DENY_OUTSIDE)
    call = {
        key: value.format(outside=tmp_path) if isinstance(value, str) else value
        for key, value in arguments.items()
    }
    supplied = call.get("path") or call["file_path"]

    outcome = await resolver.resolve(builtin, call)

    assert outcome.decision == "deny"
    assert outcome.reason is not None
    assert supplied in outcome.reason
    assert "outside the working directory" in outcome.reason
    assert 'outside_workdir = "deny"' in outcome.reason


@pytest.mark.asyncio
async def test_outside_workdir_deny_names_the_supplied_path_not_a_link_target(
    tmp_path: Path,
) -> None:
    (tmp_path / "secret.txt").write_text("secret")
    try:
        (tmp_path / "work").mkdir()
        (tmp_path / "work" / "lnk").symlink_to(tmp_path / "secret.txt")
    except OSError:
        pytest.skip("this host cannot create symlinks")
    resolver, _ = _workdir_resolver(tmp_path, config=_DENY_OUTSIDE)

    outcome = await resolver.resolve(
        "file_system.read_file", {"path": str(tmp_path / "work" / "lnk")}
    )

    assert outcome.decision == "deny"
    assert outcome.reason is not None
    assert str(tmp_path / "work" / "lnk") in outcome.reason
    assert str(tmp_path / "secret.txt") not in outcome.reason


@pytest.mark.asyncio
async def test_outside_workdir_deny_keeps_file_tool_calls_inside_the_workdir(
    tmp_path: Path,
) -> None:
    resolver, _ = _workdir_resolver(tmp_path, config=_DENY_OUTSIDE)
    work = tmp_path / "work"

    read = await resolver.resolve(
        "file_system.read_file", {"path": str(work / "notes.md")}
    )
    sensitive = await resolver.resolve(
        "file_system.read_file", {"path": str(work / ".env")}
    )

    assert read.decision == "allow"
    assert sensitive.decision == "ask"


@pytest.mark.asyncio
async def test_outside_workdir_deny_refuses_an_always_configured_edit_outside(
    tmp_path: Path,
) -> None:
    resolver, _ = _workdir_resolver(
        tmp_path,
        config=_DENY_OUTSIDE,
        write_file={"permission": "always"},
        edit={"permission": "always"},
    )
    work = tmp_path / "work"

    inside = await resolver.resolve(
        "file_system.write_file", {"path": str(work / "a.txt"), "content": "x"}
    )
    outside = await resolver.resolve(
        "file_system.write_file", {"path": str(tmp_path / "a.txt"), "content": "x"}
    )

    assert inside.decision == "allow"
    assert outside.decision == "deny"


@pytest.mark.asyncio
async def test_outside_workdir_access_still_asks_by_default(tmp_path: Path) -> None:
    resolver, _ = _workdir_resolver(tmp_path)

    read = await resolver.resolve(
        "file_system.read_file", {"path": str(tmp_path / "secret.txt")}
    )
    shell = await resolver.resolve("file_system.bash", {"command": "cat /etc/hosts"})

    assert read.decision == "ask"
    assert shell.decision == "ask"
    assert PermissionScope.OUTSIDE_DIRECTORY.value in [
        permission["scope"] for permission in shell.required_permissions
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("managed_shell", [False, True], ids=["legacy", "managed"])
@pytest.mark.parametrize(
    ("command", "denied_path"),
    [
        ("cat /etc/hosts", "/etc/hosts"),
        ("ls ../", "../"),
        # Git Bash spells a Windows drive as ``/<letter>/``.
        ("cat /c/Users/victim/secret.txt", "/c/Users/victim/secret.txt"),
        ("npm test && cat /etc/hosts", "/etc/hosts"),
        # The grammar hangs the operand on the redirect before it.
        ("cat 2>/dev/null /etc/hosts", "/etc/hosts"),
        ("true && cat 2>/dev/null /etc/hosts", "/etc/hosts"),
        ("true | cat 2>/dev/null /etc/hosts", "/etc/hosts"),
        ("! cat 2>/dev/null /etc/hosts", "/etc/hosts"),
        ("cat <<EOF /etc/hosts\nx\nEOF", "/etc/hosts"),
        ("cat <<EOF >/dev/null /etc/hosts\nx\nEOF", "/etc/hosts"),
    ],
)
async def test_outside_workdir_deny_refuses_a_shell_command_reaching_outside(
    tmp_path: Path, command: str, denied_path: str, managed_shell: bool
) -> None:
    resolver, _ = _workdir_resolver(
        tmp_path, config={**_DENY_OUTSIDE, "managed_shell_tools_enabled": managed_shell}
    )

    outcome = await resolver.resolve("file_system.bash", {"command": command})

    assert outcome.decision == "deny"
    assert outcome.reason is not None
    assert f"Access denied: {denied_path} is outside" in outcome.reason


@pytest.mark.asyncio
@pytest.mark.parametrize("managed_shell", [False, True], ids=["legacy", "managed"])
@pytest.mark.parametrize(
    ("command", "link"), [("cat lnk", "lnk"), ("grep -r PRIVATE lnkdir", "lnkdir")]
)
async def test_outside_workdir_deny_refuses_a_bare_name_linking_outside(
    tmp_path: Path, command: str, link: str, managed_shell: bool
) -> None:
    secrets = tmp_path / "creds"
    secrets.mkdir()
    (secrets / "key.pem").write_text("PRIVATE")
    (tmp_path / "secret.txt").write_text("secret")
    work = tmp_path / "work"
    work.mkdir()
    try:
        (work / "lnk").symlink_to(tmp_path / "secret.txt")
        (work / "lnkdir").symlink_to(secrets, target_is_directory=True)
    except OSError:
        pytest.skip("this host cannot create symlinks")
    resolver, _ = _workdir_resolver(
        tmp_path, config={**_DENY_OUTSIDE, "managed_shell_tools_enabled": managed_shell}
    )

    outcome = await resolver.resolve("file_system.bash", {"command": command})

    assert outcome.decision == "deny"
    assert outcome.reason is not None
    assert f"Access denied: {link} is outside" in outcome.reason
    assert str(tmp_path.resolve()) not in outcome.reason


@pytest.mark.asyncio
@pytest.mark.parametrize("managed_shell", [False, True], ids=["legacy", "managed"])
@pytest.mark.parametrize(
    "command",
    ["tee /etc/hosts", "echo x | tee -a /etc/hosts", "tee ok.txt /etc/hosts"],
    ids=["tee", "pipe", "many-files"],
)
async def test_outside_workdir_deny_refuses_an_allowlisted_tee_writing_outside(
    tmp_path: Path, command: str, managed_shell: bool
) -> None:
    """``tee`` writes to its operands, so an allowlisted ``tee`` must not carry
    them outside the workdir past ``outside_workdir = "deny"``.
    """
    resolver, _ = _workdir_resolver(
        tmp_path,
        config={**_DENY_OUTSIDE, "managed_shell_tools_enabled": managed_shell},
        bash={"allowlist": ["echo", "tee"]},
    )

    outcome = await resolver.resolve("file_system.bash", {"command": command})

    assert outcome.decision == "deny"
    assert outcome.reason is not None
    assert "Access denied: /etc/hosts is outside" in outcome.reason


@pytest.mark.asyncio
@pytest.mark.parametrize("managed_shell", [False, True], ids=["legacy", "managed"])
async def test_an_allowlisted_tee_writing_outside_asks_by_default(
    tmp_path: Path, managed_shell: bool
) -> None:
    resolver, _ = _workdir_resolver(
        tmp_path,
        config={"managed_shell_tools_enabled": managed_shell},
        bash={"allowlist": ["echo", "tee"]},
    )

    outcome = await resolver.resolve(
        "file_system.bash", {"command": "echo x | tee /etc/hosts"}
    )

    assert outcome.decision == "ask"
    assert PermissionScope.OUTSIDE_DIRECTORY.value in [
        permission["scope"] for permission in outcome.required_permissions
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("managed_shell", [False, True], ids=["legacy", "managed"])
async def test_outside_workdir_deny_lets_an_allowlisted_tee_to_the_null_device_run(
    tmp_path: Path, managed_shell: bool
) -> None:
    resolver, _ = _workdir_resolver(
        tmp_path,
        config={**_DENY_OUTSIDE, "managed_shell_tools_enabled": managed_shell},
        bash={"allowlist": ["echo", "tee"]},
    )

    outcome = await resolver.resolve(
        "file_system.bash", {"command": "echo x | tee /dev/null"}
    )

    assert outcome.decision == "allow"


@pytest.mark.asyncio
async def test_outside_workdir_deny_still_asks_for_a_command_inside_the_workdir(
    tmp_path: Path,
) -> None:
    resolver, _ = _workdir_resolver(tmp_path, config=_DENY_OUTSIDE)

    outcome = await resolver.resolve("file_system.bash", {"command": "npm test"})

    assert outcome.decision == "ask"
    assert [
        permission["sessionPattern"] for permission in outcome.required_permissions
    ] == ["npm test *"]


@pytest.mark.asyncio
async def test_a_per_tool_outside_workdir_overrides_the_global_policy(
    tmp_path: Path,
) -> None:
    denies_bash_only, _ = _workdir_resolver(tmp_path, bash=_DENY_OUTSIDE)
    asks_for_reads_only, _ = _workdir_resolver(
        tmp_path, config=_DENY_OUTSIDE, read_file={"outside_workdir": "ask"}
    )
    outside_read = {"path": str(tmp_path / "secret.txt")}
    outside_command = {"command": "cat /etc/hosts"}

    assert (
        await denies_bash_only.resolve("file_system.bash", outside_command)
    ).decision == "deny"
    assert (
        await denies_bash_only.resolve("file_system.read_file", outside_read)
    ).decision == "ask"
    assert (
        await asks_for_reads_only.resolve("file_system.read_file", outside_read)
    ).decision == "ask"
    assert (
        await asks_for_reads_only.resolve("file_system.bash", outside_command)
    ).decision == "deny"


@pytest.mark.asyncio
async def test_outside_workdir_deny_honours_allowlisted_outside_paths(
    tmp_path: Path,
) -> None:
    shared = tmp_path / "shared"
    shared.mkdir()
    grant = f"vibe-path:directory_recursive:{shared.resolve()}"
    resolver, _ = _workdir_resolver(
        tmp_path,
        config=_DENY_OUTSIDE,
        read_file={"allowlist": [grant]},
        bash={"allowlist": ["cat", grant]},
    )

    read = await resolver.resolve(
        "file_system.read_file", {"path": str(shared / "nested" / "a.txt")}
    )
    shell = await resolver.resolve(
        "file_system.bash", {"command": f"cat {shared / 'a.txt'}"}
    )

    assert read.decision == "allow"
    assert shell.decision == "allow"


@pytest.mark.asyncio
async def test_outside_workdir_deny_honours_an_allowlisted_path_spelled_through_a_symlink(
    tmp_path: Path,
) -> None:
    shared = tmp_path / "shared"
    (shared / "sub").mkdir(parents=True)
    link = tmp_path / "link"
    try:
        link.symlink_to(shared, target_is_directory=True)
    except OSError:
        pytest.skip("this host cannot create symlinks")
    grant = f"vibe-path:directory_recursive:{link / 'sub'}"
    resolver, _ = _workdir_resolver(
        tmp_path,
        config=_DENY_OUTSIDE,
        read_file={"allowlist": [grant]},
        bash={"allowlist": ["cat", grant]},
    )

    read = await resolver.resolve(
        "file_system.read_file", {"path": str(link / "sub" / "a.txt")}
    )
    shell = await resolver.resolve(
        "file_system.bash", {"command": f"cat {link / 'sub' / 'a.txt'}"}
    )

    assert read.decision == "allow"
    assert shell.decision == "allow"


@pytest.mark.asyncio
async def test_outside_workdir_deny_treats_added_directories_as_inside(
    tmp_path: Path,
) -> None:
    added = tmp_path / "added"
    added.mkdir()
    resolver, _ = _workdir_resolver(
        tmp_path, workspace_roots=(added,), config=_DENY_OUTSIDE
    )

    read = await resolver.resolve(
        "file_system.read_file", {"path": str(added / "a.txt")}
    )
    shell = await resolver.resolve(
        "file_system.bash", {"command": f"cat {added / 'a.txt'}"}
    )

    assert read.decision == "allow"
    assert shell.decision == "allow"


def _repo_with_worktrees(root: Path) -> tuple[Path, Path]:
    root.mkdir(parents=True)
    repo = Repo.init(root, initial_branch="main")
    repo.config_writer().set_value("user", "name", "Tester").release()
    repo.config_writer().set_value("user", "email", "t@example.com").release()
    (root / "file.txt").write_text("hello\n")
    repo.index.add(["file.txt"])
    repo.index.commit("initial")
    repo.close()
    with WorktreeRepository.open(root) as repository:
        first = repository.prepare_auto(suggested_name="first").root
        second = repository.prepare_auto(suggested_name="second").root
    return first, second


def _deny_outside_resolver_at(cwd: Path) -> UnifiedPermissionResolver:
    orchestrator = FakeConfigOrchestrator(
        build_test_vibe_config(
            tools={"write_file": {"permission": "always"}}, outside_workdir="deny"
        )
    )
    store = PermissionStore()
    manager = ToolManager(
        lambda: orchestrator.config,
        defer_mcp=True,
        cwd=cwd,
        harness_files=HarnessFilesManager().for_session(cwd),
        permission_getter=store.get_tool_permission,
    )
    return UnifiedPermissionResolver(manager, store, orchestrator)


@pytest.mark.asyncio
@pytest.mark.parametrize("session_in", ["repository", "worktree"])
async def test_outside_workdir_deny_lets_a_session_into_worktrees_of_its_repository(
    tmp_path: Path, session_in: str
) -> None:
    repo = tmp_path / "repo"
    first, second = _repo_with_worktrees(repo)
    other_first, _ = _repo_with_worktrees(tmp_path / "other")
    resolver = _deny_outside_resolver_at(repo if session_in == "repository" else first)

    async def decision(builtin: str, arguments: dict[str, Any]) -> str:
        return (await resolver.resolve(builtin, arguments)).decision

    for worktree in (first, second):
        assert (
            await decision(
                "file_system.read_file", {"path": str(worktree / "file.txt")}
            )
            == "allow"
        )
        assert (
            await decision(
                "file_system.write_file",
                {"path": str(worktree / "new.txt"), "content": "x"},
            )
            == "allow"
        )
        assert (
            await decision(
                "file_system.bash", {"command": f"cat {worktree / 'file.txt'}"}
            )
            == "allow"
        )
    for elsewhere in (
        other_first / "file.txt",
        WORKTREES_DIR.path / "config.toml",
        WORKTREES_DIR.path.parent / "config.toml",
    ):
        assert (
            await decision("file_system.read_file", {"path": str(elsewhere)}) == "deny"
        )


@pytest.mark.asyncio
async def test_outside_workdir_deny_outranks_an_earlier_session_grant(
    tmp_path: Path,
) -> None:
    resolver, orchestrator = _workdir_resolver(tmp_path)
    call = {"path": str(tmp_path / "secret.txt")}
    asked = await resolver.resolve("file_system.read_file", call)
    await resolver.grant("file_system.read_file", _granted(asked), permanent=False)
    assert (await resolver.resolve("file_system.read_file", call)).decision == "allow"

    await orchestrator.set_field("/outside_workdir", "deny")

    assert (await resolver.resolve("file_system.read_file", call)).decision == "deny"


@pytest.mark.asyncio
@pytest.mark.parametrize("managed_shell", [False, True], ids=["legacy", "managed"])
@pytest.mark.parametrize("policy", ["ask", "deny"])
async def test_an_always_shell_still_answers_for_paths_outside_the_workdir(
    tmp_path: Path, policy: str, managed_shell: bool
) -> None:
    resolver, _ = _workdir_resolver(
        tmp_path,
        config={
            "outside_workdir": policy,
            "managed_shell_tools_enabled": managed_shell,
        },
        bash={"permission": "always"},
    )

    outside = await resolver.resolve("file_system.bash", {"command": "cat /etc/hosts"})
    inside = await resolver.resolve("file_system.bash", {"command": "cat notes.md"})

    assert outside.decision == policy
    assert inside.decision == "allow"


@pytest.mark.asyncio
async def test_outside_workdir_deny_refuses_a_background_start_run_from_outside(
    tmp_path: Path,
) -> None:
    added = tmp_path / "added"
    added.mkdir()
    resolver, _ = _workdir_resolver(
        tmp_path, workspace_roots=(added,), config=_DENY_OUTSIDE
    )

    outside = await resolver.resolve(
        "process.start", {"command": "cat secret.txt", "cwd": str(tmp_path)}
    )
    in_added_dir = await resolver.resolve(
        "process.start", {"command": "cat a.txt", "cwd": str(added)}
    )

    assert outside.decision == "deny"
    assert outside.reason is not None
    assert str(tmp_path.resolve()) in outside.reason
    assert in_added_dir.decision == "ask"


@pytest.mark.asyncio
async def test_a_background_start_run_from_outside_still_asks_by_default(
    tmp_path: Path,
) -> None:
    resolver, _ = _workdir_resolver(tmp_path)

    outcome = await resolver.resolve(
        "process.start", {"command": "cat secret.txt", "cwd": str(tmp_path)}
    )

    assert outcome.decision == "ask"
    assert outcome.required_permissions == ()


@pytest.mark.asyncio
@pytest.mark.parametrize("managed_shell", [False, True], ids=["legacy", "managed"])
async def test_an_always_shell_asks_only_for_the_outside_path_and_remembers_it(
    tmp_path: Path, managed_shell: bool
) -> None:
    resolver, _ = _workdir_resolver(
        tmp_path,
        config={"managed_shell_tools_enabled": managed_shell},
        bash={"permission": "always"},
    )
    call = {"command": f"cp {tmp_path / 'data.txt'} copy.txt"}

    asked = await resolver.resolve("file_system.bash", call)
    await resolver.grant("file_system.bash", _granted(asked), permanent=False)
    again = await resolver.resolve("file_system.bash", call)

    assert asked.decision == "ask"
    assert [permission["scope"] for permission in asked.required_permissions] == [
        PermissionScope.OUTSIDE_DIRECTORY.value
    ]
    assert again.decision == "allow"


@pytest.mark.asyncio
@pytest.mark.parametrize("managed_shell", [False, True], ids=["legacy", "managed"])
@pytest.mark.parametrize(
    "command", ["diff notes.md /dev/null", "cp /dev/null empty.txt", "cat /dev/stdin"]
)
async def test_outside_workdir_deny_lets_the_null_device_and_streams_through(
    tmp_path: Path, command: str, managed_shell: bool
) -> None:
    resolver, _ = _workdir_resolver(
        tmp_path, config={**_DENY_OUTSIDE, "managed_shell_tools_enabled": managed_shell}
    )

    outcome = await resolver.resolve("file_system.bash", {"command": command})

    assert outcome.decision != "deny"


def test_a_session_that_moved_into_untrusted_worktrees_reads_no_config_from_them(
    tmp_path: Path,
) -> None:
    """*Prepare*: A session whose tools moved into one worktree after another,
        neither trusted, each with project hooks and skills.
    *Do*: Read the tools' project roots and write boundary.
    *Assert*: Both worktrees are writable, but neither is a root project
    config is read from.
    """
    # Prepare
    checkout, first, second = (tmp_path / name for name in ("c", "w1", "w2"))
    for directory in (checkout, first, second):
        (directory / ".vibe").mkdir(parents=True)
        (directory / ".vibe" / "hooks.toml").write_text("", encoding="utf-8")
    orchestrator = FakeConfigOrchestrator(build_test_vibe_config())
    store = PermissionStore()
    manager = ToolManager(
        lambda: orchestrator.config,
        defer_mcp=True,
        cwd=checkout,
        harness_files=HarnessFilesManager(sources=("user", "project")).for_session(
            checkout
        ),
        permission_getter=store.get_tool_permission,
    )

    # Do
    manager.move_to(second, [first, second])
    tool = manager.get("write_file")

    # Assert
    assert first.resolve() not in tool.harness_files.project_roots
    assert second.resolve() not in tool.harness_files.project_roots
    assert tool.workspace.allows((first / "a.md").resolve())
    assert tool.workspace.allows((second / "a.md").resolve())


@pytest.mark.asyncio
async def test_text_written_to_a_live_powershell_is_checked_for_secret_files(
    tmp_path: Path,
) -> None:
    """*Prepare*: A resolver for a session in PowerShell.
    *Do*: Resolve writes of ``Get-Content .env`` and an answer to a process.
    *Assert*: Only the line naming a covered file says what it prints; both
        say they are PowerShell.
    """
    # Prepare
    resolver = _shell_resolver(tmp_path, "powershell")

    # Do
    held = await resolver.resolve(
        "process.write", {"processId": _STARTED_PROCESS, "text": "Get-Content .env\n"}
    )
    answer = await resolver.resolve(
        "process.write", {"processId": _STARTED_PROCESS, "text": "y\n"}
    )

    # Assert
    assert held.secret_dump == "prints all of .env, which often holds API keys"
    assert answer.secret_dump is None
    assert held.powershell and answer.powershell


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell commands")
@pytest.mark.parametrize(
    ("command", "decision"),
    [("cat {dir}/a.md", "allow"), ("echo x > {dir}/a.md", "ask")],
)
async def test_a_read_grant_covers_shell_reads_but_not_writes(
    tmp_path: Path, command: str, decision: str
) -> None:
    resolver, _ = _resolver(tmp_path / "workspace")
    outside = Path(tempfile.mkdtemp())
    resolver.store.add_rule(
        ApprovedRule(
            tool_name="bash",
            scope=PermissionScope.OUTSIDE_DIRECTORY,
            session_pattern=path_grant_pattern(
                str(outside.resolve()),
                PathGrantScope.DIRECTORY_RECURSIVE,
                reads_only=True,
            ),
        )
    )

    outcome = await resolver.resolve(
        "file_system.bash", {"command": command.format(dir=outside.resolve())}
    )

    assert outcome.decision == decision


_GIT_WRITES_AFTER_CD = ["cd {dir} && git commit -m x", "cd {dir} && git add f"]
_GIT_WRITES_ALLOWED = {"allowlist_extra": ["git commit", "git add"]}


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell commands")
@pytest.mark.parametrize("command", _GIT_WRITES_AFTER_CD)
async def test_a_read_grant_on_the_parent_does_not_cover_a_git_write_after_cd(
    tmp_path: Path, command: str
) -> None:
    """*Prepare*: A resolver whose bash allowlist takes ``git commit`` and
        ``git add``, and a session read grant on a folder outside the
        workspace.
    *Do*: Resolve a ``cd`` into a repository under it followed by a git write.
    *Assert*: The read grant does not cover it: the line is asked about.
    """
    # Prepare
    resolver, _ = _resolver(tmp_path / "workspace", bash=_GIT_WRITES_ALLOWED)
    outside = Path(tempfile.mkdtemp()).resolve()
    (outside / "repo").mkdir()
    resolver.store.add_rule(
        ApprovedRule(
            tool_name="bash",
            scope=PermissionScope.OUTSIDE_DIRECTORY,
            session_pattern=path_grant_pattern(
                str(outside), PathGrantScope.DIRECTORY_RECURSIVE, reads_only=True
            ),
        )
    )

    # Do
    outcome = await resolver.resolve(
        "file_system.bash", {"command": command.format(dir=outside / "repo")}
    )

    # Assert
    assert outcome.decision == "ask"


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell commands")
@pytest.mark.parametrize("command", _GIT_WRITES_AFTER_CD)
async def test_a_git_write_after_cd_outside_is_not_marked_a_read(
    tmp_path: Path, command: str
) -> None:
    """*Prepare*: A resolver, and a plain folder outside the workspace.
    *Do*: Resolve a ``cd`` there followed by ``git commit`` or ``git add``.
    *Assert*: The line stays on the guard's read allowlist, but its
        outside-directory permission is not marked a read: git writes the
        repository's data there.
    """
    # Prepare
    resolver, _ = _resolver(tmp_path / "workspace")
    outside = Path(tempfile.mkdtemp()).resolve()

    # Do
    outcome = await resolver.resolve(
        "file_system.bash", {"command": command.format(dir=outside)}
    )

    # Assert
    assert outcome.shell_read_allowlisted
    outside_scopes = [
        rp for rp in _granted(outcome) if rp.scope is PermissionScope.OUTSIDE_DIRECTORY
    ]
    assert outside_scopes
    assert not any(rp.reads_only for rp in outside_scopes)


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell commands")
@pytest.mark.parametrize(
    ("command", "widens"),
    [*((command, False) for command in _GIT_WRITES_AFTER_CD), ("cd {dir} && ls", True)],
)
async def test_a_smart_prompt_for_a_git_write_after_cd_does_not_widen_to_reads(
    tmp_path: Path, command: str, widens: bool
) -> None:
    """*Prepare*: A resolver whose bash allowlist takes ``git commit`` and
        ``git add``, and a folder under the home folder, outside the workspace.
    *Do*: Build the smart approve prompt for a ``cd`` there followed by a git
        write, or by a read.
    *Assert*: Only the read's session answer covers reads under a folder.
    """
    # Prepare
    base = tmp_path.resolve()
    home = base / "home"
    outside = home / "projects" / "repo"
    outside.mkdir(parents=True)
    resolver, _ = _resolver(base / "workspace", bash=_GIT_WRITES_ALLOWED)
    line = command.format(dir=outside)
    outcome = await resolver.resolve("file_system.bash", {"command": line})

    # Do
    detail = with_grant_scope(
        ApprovalCallbackDetail(
            effect=GenericEffectDetail(
                tool_name="file_system.bash",
                display=EffectCallDisplay(summary="run", status_text="running"),
                input={"command": line},
            ),
            required_permissions=list(_granted(outcome)),
            reason="Smart approve could not confirm this call is safe.",
            gate=ApprovalGate.CLASSIFY,
        ),
        home=home,
    )

    # Assert
    assert bool(detail.path_scope_choices) is not widens
    assert (
        any(
            scope.kind is GrantScopeKind.READS_UNDER
            for scope in detail.grant_scopes.get(
                ApprovalDecisionType.APPROVE_FOR_SESSION, []
            )
        )
        is widens
    )


@pytest.mark.asyncio
async def test_an_exact_command_grant_covers_only_that_command(tmp_path: Path) -> None:
    resolver, _ = _resolver(tmp_path)
    outcome = await resolver.resolve("file_system.bash", {"command": "chmod +x bin/*"})
    exact = [
        rp.model_copy(
            update={"session_pattern": rp.invocation_pattern, "literal": True}
        )
        for rp in _granted(outcome)
    ]

    await resolver.grant("file_system.bash", exact, permanent=False)

    same = await resolver.resolve("file_system.bash", {"command": "chmod +x bin/*"})
    other = await resolver.resolve("file_system.bash", {"command": "chmod +x bin/evil"})
    assert same.decision == "allow"
    assert other.decision == "ask"


@pytest.mark.asyncio
async def test_a_smart_prompt_for_several_exact_commands_names_them_once(
    tmp_path: Path,
) -> None:
    resolver, _ = _resolver(tmp_path)
    command = "uv run pytest && npm run build"
    outcome = await resolver.resolve("file_system.bash", {"command": command})

    detail = with_grant_scope(
        ApprovalCallbackDetail(
            effect=GenericEffectDetail(
                tool_name="file_system.bash",
                display=EffectCallDisplay(summary="run", status_text="running"),
                input={"command": command},
            ),
            required_permissions=list(_granted(outcome)),
            reason="Smart approve could not confirm this call is safe.",
            gate=ApprovalGate.CLASSIFY,
        ),
        home=tmp_path,
    )

    scopes = detail.grant_scopes[ApprovalDecisionType.APPROVE_FOR_SESSION]
    assert [(scope.kind, scope.subject) for scope in scopes] == [
        (GrantScopeKind.EXACT_COMMAND, command)
    ]
    assert grant_scope_text(scopes) == "this exact command"


@pytest.mark.asyncio
async def test_a_shell_call_is_parsed_once_per_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import vibe.core.utils.bash_parser as bash_parser_module

    parsed: list[bytes] = []
    parse = bash_parser_module._parse

    def counting_parse(source: bytes) -> Any:
        parsed.append(source)
        return parse(source)

    monkeypatch.setattr(bash_parser_module, "_parse", counting_parse)
    bash_parser_module._parse_cached.cache_clear()
    resolver, _ = _resolver(tmp_path)
    command = "grep -n skill ~/.vibe/config.toml | head -3 > out.txt"

    await resolver.resolve("file_system.bash", {"command": command})

    assert parsed.count(command.encode()) == 1


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell commands")
@pytest.mark.parametrize(
    ("relative", "secret"),
    [(".vibe/.env", True), (".codex/auth.json", True), ("notes/a.md", False)],
)
async def test_the_resolver_marks_a_secret_file_it_asks_about(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, relative: str, secret: bool
) -> None:
    home = Path(tempfile.mkdtemp()).resolve()
    target = home / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("x")
    resolver, _ = _resolver(tmp_path / "workspace")

    outcome = await resolver.resolve("file_system.bash", {"command": f"cat {target}"})

    [permission] = [
        rp for rp in _granted(outcome) if rp.scope is PermissionScope.OUTSIDE_DIRECTORY
    ]
    assert permission.secret is secret


@pytest.mark.asyncio
async def test_the_resolver_marks_a_file_the_users_sensitive_patterns_name(
    tmp_path: Path,
) -> None:
    outside = Path(tempfile.mkdtemp()).resolve() / "deploy.key"
    outside.write_text("x")
    resolver, _ = _resolver(
        tmp_path / "workspace", read_file={"sensitive_patterns": ["**/*.key"]}
    )

    outcome = await resolver.resolve("file_system.read_file", {"path": str(outside)})

    assert outcome.decision == "ask"
    assert _granted(outcome)
    assert all(
        rp.secret
        for rp in _granted(outcome)
        if rp.scope is not PermissionScope.COMMAND_PATTERN
    )
    assert any(rp.secret for rp in _granted(outcome))


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell commands")
@pytest.mark.parametrize(
    ("tool", "secret_name"),
    [("file_system.bash", ".git/config"), ("file_system.read_file", ".zshrc")],
)
async def test_a_widened_read_grant_does_not_cover_a_secret_file_under_it(
    tmp_path: Path, tool: str, secret_name: str
) -> None:
    folder = Path(tempfile.mkdtemp()).resolve()
    (folder / "README.md").write_text("x")
    secret = folder / secret_name
    secret.parent.mkdir(parents=True, exist_ok=True)
    secret.write_text("x")
    resolver, _ = _resolver(tmp_path / "workspace")
    resolver.store.add_rule(
        ApprovedRule(
            tool_name="bash" if tool == "file_system.bash" else "read_file",
            scope=PermissionScope.OUTSIDE_DIRECTORY,
            session_pattern=path_grant_pattern(
                str(folder), PathGrantScope.DIRECTORY_RECURSIVE, reads_only=True
            ),
        )
    )
    arguments = (
        {"command": f"cat {secret}"}
        if tool == "file_system.bash"
        else {"path": str(secret)}
    )

    outcome = await resolver.resolve(tool, arguments)

    assert outcome.decision == "ask"
    assert any(rp.secret for rp in _granted(outcome))


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell commands")
@pytest.mark.parametrize(
    "command",
    [
        "cat ~/.ssh/id_ed25519",
        "cd ~/projects && cat ../.ssh/id_ed25519",
        "cd ~/projects && head -n 50 ../.ssh/id_ed25519",
        "cd ~/projects && cat ../.ssh/id_ed25519 | head -c 2000",
    ],
)
@pytest.mark.parametrize("builtin", ["file_system.bash", "process.start"])
async def test_a_read_grant_does_not_reach_a_credential_store_through_a_cd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, builtin: str, command: str
) -> None:
    """*Prepare*: A workspace ``~/projects/mine`` and a session read grant on
        ``~/projects``, as a smart prompt for ``grep -n todo
        ~/projects/README.md`` answered "for this session" records it
        (review r4720624975 on #86043).
    *Do*: Read ``~/.ssh/id_ed25519``, directly or through a ``cd`` into the
        granted folder and a relative path out of it.
    *Assert*: Each is asked about, not allowed by the read grant.
    """
    # Prepare
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "id_ed25519").write_text("key")
    workspace = home / "projects" / "mine"
    workspace.mkdir(parents=True)
    (home / "projects" / "README.md").write_text("todo")
    monkeypatch.setenv("HOME", str(home))
    resolver, _ = _resolver(workspace)
    resolver.store.add_rule(
        ApprovedRule(
            tool_name="bash",
            scope=PermissionScope.OUTSIDE_DIRECTORY,
            session_pattern=path_grant_pattern(
                str(home / "projects"),
                PathGrantScope.DIRECTORY_RECURSIVE,
                reads_only=True,
            ),
        )
    )

    # Do
    outcome = await resolver.resolve(builtin, {"command": command})

    # Assert
    assert outcome.decision == "ask"


def _home_with_credential_stores(tmp_path: Path) -> tuple[Path, Path]:
    """A home folder holding a few credential stores, and a workspace in it."""
    home = tmp_path / "home"
    for store, name in [
        (".config/gh", "hosts.yml"),
        ("Library/Keychains", "login.keychain-db"),
        (".ssh", "id_ed25519"),
    ]:
        (home / store).mkdir(parents=True)
        (home / store / name).write_text("token")
    workspace = home / "projects" / "mine"
    (workspace / "src").mkdir(parents=True)
    (workspace / "src" / "README.md").write_text("x")
    return home, workspace


def _granted_reads(tmp_path: Path, home: Path, workspace: Path, granted: str) -> Any:
    resolver, _ = _resolver(workspace)
    resolver.store.add_rule(
        ApprovedRule(
            tool_name="bash",
            scope=PermissionScope.OUTSIDE_DIRECTORY,
            session_pattern=path_grant_pattern(
                str(home / granted), PathGrantScope.DIRECTORY_RECURSIVE, reads_only=True
            ),
        )
    )
    return resolver


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell commands")
@pytest.mark.parametrize("builtin", ["file_system.bash", "process.start"])
@pytest.mark.parametrize(
    ("granted", "command"),
    [
        (".config", "cat ~/.config/gh/hosts.yml"),
        (".config", "cd ~/.config && cat gh/hosts.yml"),
        (".config", "cd ~/.config && cd gh && cat hosts.yml"),
        (".config", "cd ~/.config && cd gh && ls"),
        (".config", "cd ~/.config && ls gh"),
        ("Library", "cat ~/Library/Keychains/login.keychain-db"),
        ("Library", "cd ~/Library && cd Keychains && cat login.keychain-db"),
        ("", "cd ~ && cd .ssh && cat id_ed25519"),
        ("", "cd ~/.config && cd gh && cat hosts.yml"),
    ],
)
async def test_a_read_grant_does_not_cover_a_credential_store_under_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    builtin: str,
    granted: str,
    command: str,
) -> None:
    """*Prepare*: A session read grant on a home folder that holds a
        credential store (``granted`` empty: the home folder itself).
    *Do*: Read a file in that store, named in full, relative to a ``cd``, or
        reached by ``cd`` steps with bare names.
    *Assert*: The grant does not cover it: the read is asked about.
    """
    # Prepare
    home, workspace = _home_with_credential_stores(tmp_path)
    monkeypatch.setenv("HOME", str(home))
    resolver = _granted_reads(tmp_path, home, workspace, granted)

    # Do
    outcome = await resolver.resolve(builtin, {"command": command})

    # Assert
    assert outcome.decision == "ask"


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell commands")
@pytest.mark.parametrize("builtin", ["file_system.bash", "process.start"])
@pytest.mark.parametrize(
    "command",
    [
        "echo | cd sub; cat ../../.config/gh/hosts.yml",
        "cd sub | cat; cat ../../.config/gh/hosts.yml",
        "ls | cd sub && cat ../../.config/gh/hosts.yml",
    ],
)
async def test_a_cd_in_a_pipeline_does_not_move_where_a_read_is_placed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, builtin: str, command: str
) -> None:
    """*Prepare*: A session read grant on ``~/projects``, and a workspace
        ``~/projects/mine`` with a ``sub`` folder.
    *Do*: ``cd sub`` inside a pipeline, whose subshell leaves the line where
        it was, then read ``../../.config/gh/hosts.yml``.
    *Assert*: The read is asked about: from the workspace it reaches
        ``~/.config/gh``, a credential store, not a file under ``~/projects``.
    """
    # Prepare
    home, workspace = _home_with_credential_stores(tmp_path)
    (workspace / "sub").mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(workspace)
    resolver = _granted_reads(tmp_path, home, workspace, "projects")

    # Do
    outcome = await resolver.resolve(builtin, {"command": command})

    # Assert
    assert outcome.decision == "ask"


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell commands")
@pytest.mark.parametrize("builtin", ["file_system.bash", "process.start"])
@pytest.mark.parametrize(
    ("command", "decision"),
    [("cd src && cat README.md", "allow"), ("cd src && ls ..", "ask")],
)
async def test_a_read_after_a_cd_inside_the_workspace_is_placed_from_both_places(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    builtin: str,
    command: str,
    decision: str,
) -> None:
    """*Prepare*: A session read grant on ``~/.config``, and a workspace with a
        ``src`` folder.
    *Do*: ``cd src``, then read a name that stays in the workspace from both
        ``src`` and the workspace, or ``..``, which from the workspace is
        outside it.
    *Assert*: The first runs without a prompt; the second is asked about, as
        a ``cd`` may fail and leave the shell where it was.
    """
    # Prepare
    home, workspace = _home_with_credential_stores(tmp_path)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(workspace)
    resolver = _granted_reads(tmp_path, home, workspace, ".config")

    # Do
    outcome = await resolver.resolve(builtin, {"command": command})

    # Assert
    assert outcome.decision == decision


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell commands")
@pytest.mark.parametrize(
    "command", ["rg --hidden token {outside}", "grep -r token {outside}"]
)
async def test_a_reader_that_can_reach_unnamed_secret_files_is_marked_secret(
    tmp_path: Path, command: str
) -> None:
    outside = Path(tempfile.mkdtemp()).resolve()
    resolver, _ = _resolver(tmp_path / "workspace")

    outcome = await resolver.resolve(
        "file_system.bash", {"command": command.format(outside=outside)}
    )

    assert outcome.decision == "ask"
    assert any(
        rp.secret and rp.scope is PermissionScope.COMMAND_PATTERN
        for rp in _granted(outcome)
    )


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell commands")
@pytest.mark.parametrize("inside", [False, True], ids=["outside", "workspace"])
async def test_a_shell_read_of_an_env_file_is_marked_secret(
    tmp_path: Path, inside: bool
) -> None:
    workspace = tmp_path / "workspace"
    folder = workspace if inside else Path(tempfile.mkdtemp()).resolve()
    folder.mkdir(parents=True, exist_ok=True)
    (folder / ".env").write_text("API_KEY=x")
    resolver, _ = _resolver(workspace)

    outcome = await resolver.resolve(
        "file_system.bash", {"command": f"grep API_KEY {folder / '.env'}"}
    )

    path_permissions = [
        rp
        for rp in _granted(outcome)
        if rp.scope is not PermissionScope.COMMAND_PATTERN
    ]
    assert path_permissions
    assert all(rp.secret for rp in path_permissions)


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell commands")
@pytest.mark.parametrize(
    ("command", "pattern", "reads_only"),
    [
        ("gh pr checks 86043 --json name,state", "gh pr checks *", True),
        ("gh api repos/o/r/pulls/1/comments --paginate", "gh api *", True),
        ("gh api -X DELETE repos/o/r/pulls/comments/5", None, False),
        ("gh pr merge 86043 --auto --squash", None, False),
        ("gh api repos/o/r/git/refs/heads/main${IFS}-XDELETE", None, False),
        ("gh api repos/x$(printf -- -XDELETE)", None, False),
        ("gh api $'repos/x\\x20-XDELETE'", None, False),
        ('gh api "repos/$REPO/pulls"', None, False),
        ("gh pr checks 1 --json name > /tmp/x", None, False),
        (
            "gh api graphql -f query='{ repository(owner: $o) { id } }'",
            "gh api *",
            True,
        ),
    ],
)
async def test_a_gh_read_is_asked_about_as_a_read_command(
    tmp_path: Path, command: str, pattern: str | None, reads_only: bool
) -> None:
    resolver, _ = _resolver(tmp_path / "workspace")

    outcome = await resolver.resolve("file_system.bash", {"command": command})

    [permission] = [
        rp for rp in _granted(outcome) if rp.scope is PermissionScope.COMMAND_PATTERN
    ]
    assert permission.reads_only is reads_only
    if pattern is not None:
        assert permission.session_pattern == pattern


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell commands")
async def test_a_gh_read_grant_covers_the_next_read_but_not_a_delete(
    tmp_path: Path,
) -> None:
    resolver, _ = _resolver(tmp_path / "workspace")
    asked = await resolver.resolve(
        "file_system.bash", {"command": "gh api repos/o/r/pulls/1/comments"}
    )
    await resolver.grant("file_system.bash", list(_granted(asked)), permanent=False)

    read = await resolver.resolve(
        "file_system.bash", {"command": "gh api repos/o/r/pulls/2/reviews --paginate"}
    )
    delete = await resolver.resolve(
        "file_system.bash", {"command": "gh api -X DELETE repos/o/r/pulls/comments/5"}
    )

    assert read.decision == "allow"
    assert delete.decision == "ask"


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell commands")
@pytest.mark.parametrize(
    "later",
    [
        "gh api -X DELETE repos/o/r/git/refs/heads/main",
        "gh api -X POST repos/o/r/pulls/2/merge",
        "gh api -X PATCH repos/o/r/pulls/1 -f state=closed",
    ],
)
async def test_a_gh_write_grant_covers_only_that_call(
    tmp_path: Path, later: str
) -> None:
    """*Prepare*: A session answer on a ``gh api`` POST, as a smart prompt
        offers it.
    *Do*: Resolve the same POST again, then another ``gh api`` write.
    *Assert*: Only the approved call runs again: a write grant on ``gh`` never
        widens to the rest of its method or endpoint.
    """
    # Prepare
    resolver, _ = _resolver(tmp_path / "workspace")
    post = (
        "gh api -X POST repos/o/r/pulls/1/reviews --input review.json"
        " --jq '{state,html_url}'"
    )
    asked = await resolver.resolve("file_system.bash", {"command": post})
    await resolver.grant("file_system.bash", list(_granted(asked)), permanent=False)

    # Do
    again = await resolver.resolve("file_system.bash", {"command": post})
    other = await resolver.resolve("file_system.bash", {"command": later})

    # Assert
    assert again.decision == "allow"
    assert other.decision == "ask"


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell commands")
async def test_a_gh_write_grant_by_full_path_covers_only_that_call(
    tmp_path: Path,
) -> None:
    resolver, _ = _resolver(tmp_path / "workspace")
    post = "/opt/homebrew/bin/gh api -X POST repos/o/r/pulls/1/reviews --input r.json"
    asked = await resolver.resolve("file_system.bash", {"command": post})
    await resolver.grant("file_system.bash", list(_granted(asked)), permanent=False)

    delete = await resolver.resolve(
        "file_system.bash",
        {"command": "/opt/homebrew/bin/gh api -X DELETE repos/o/r/git/refs/heads/main"},
    )

    assert delete.decision == "ask"


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell commands")
async def test_a_full_path_gh_read_grant_covers_only_that_subcommands_reads(
    tmp_path: Path,
) -> None:
    resolver, _ = _resolver(tmp_path / "workspace")
    asked = await resolver.resolve(
        "file_system.bash", {"command": "/opt/homebrew/bin/gh pr checks 1"}
    )
    await resolver.grant("file_system.bash", list(_granted(asked)), permanent=False)

    same = await resolver.resolve(
        "file_system.bash", {"command": "/opt/homebrew/bin/gh pr checks 2"}
    )
    other = await resolver.resolve(
        "file_system.bash", {"command": "/opt/homebrew/bin/gh api repos/o/r/hooks"}
    )

    assert same.decision == "allow"
    assert other.decision == "ask"


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell commands")
async def test_a_gh_write_grant_is_matched_as_text_not_as_a_glob(
    tmp_path: Path,
) -> None:
    """*Prepare*: A session answer on a ``gh api`` POST whose body holds ``*``.
    *Do*: Resolve a call the ``*`` would match as a glob, with a second ``-X``.
    *Assert*: It is asked about: the grant's characters are text, not wildcards.
    """
    # Prepare
    resolver, _ = _resolver(tmp_path / "workspace")
    post = "gh api -X POST repos/o/r/pulls/1/reviews -f body='**ok**' -f event=COMMENT"
    asked = await resolver.resolve("file_system.bash", {"command": post})
    await resolver.grant("file_system.bash", list(_granted(asked)), permanent=False)

    # Do
    widened = await resolver.resolve(
        "file_system.bash",
        {
            "command": "gh api -X POST repos/o/r/pulls/1/reviews -f body='**ok'"
            " -X DELETE -f x='**' -f event=COMMENT"
        },
    )

    # Assert
    assert widened.decision == "ask"


@pytest.mark.asyncio
@pytest.mark.parametrize("permanent", [False, True])
async def test_an_unscoped_edit_answer_covers_only_edits_inside_the_workspace(
    tmp_path: Path, permanent: bool
) -> None:
    """*Prepare*: A resolver whose workspace edit the user answered for the
        session or always, with no permission attached.
    *Do*: Resolve an edit inside the workspace and one outside it.
    *Assert*: Only the inside edit runs; the outside one still asks for its
        directory, as the prompt's "edits inside this workspace" says.
    """
    # Prepare
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    resolver, _ = _resolver(workspace)
    await resolver.grant("file_system.edit", (), permanent=permanent)
    outside = Path(tempfile.mkdtemp()) / "notes.md"

    # Do
    inside_edit = await resolver.resolve(
        "file_system.edit",
        {"file_path": str(workspace / "a.md"), "old_string": "a", "new_string": "b"},
    )
    outside_edit = await resolver.resolve(
        "file_system.edit",
        {"file_path": str(outside), "old_string": "a", "new_string": "b"},
    )

    # Assert
    assert inside_edit.decision == "allow"
    assert outside_edit.decision == "ask"
    assert [rp.scope for rp in _granted(outside_edit)] == [
        PermissionScope.OUTSIDE_DIRECTORY
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["file_system.edit", "file_system.write_file"])
async def test_an_edit_cleared_by_an_unscoped_answer_names_workspace_edits(
    tmp_path: Path, tool: str
) -> None:
    """*Prepare*: A resolver whose workspace edit the user answered for the
        session with no permission attached.
    *Do*: Resolve another edit inside the workspace.
    *Assert*: The session's answer cleared it as workspace edits, the kind the
        answer reported, so its prompt and its later calls name the same grant.
    """
    resolver, _ = _resolver(tmp_path)
    await resolver.grant(tool, (), permanent=False)
    arguments = (
        {"file_path": str(tmp_path / "a.md"), "old_string": "a", "new_string": "b"}
        if tool == "file_system.edit"
        else {"path": str(tmp_path / "a.md"), "content": "b"}
    )

    outcome = await resolver.resolve(tool, arguments)

    assert (outcome.decision, outcome.allow_source, outcome.grant_scope_kind) == (
        "allow",
        "session_grant",
        "workspace_edits",
    )


@pytest.mark.asyncio
async def test_an_allow_says_whether_a_rule_or_a_session_answer_cleared_it(
    tmp_path: Path,
) -> None:
    """*Prepare*: A resolver over the default catalogue.
    *Do*: Resolve an allowlisted read, then a command the user approved for the
        session, then a provided tool the user approved for the session.
    *Assert*: The first is cleared by a rule, the others by the session's
        answers, named by the kind of call each answer covers. Analytics reads
        this to tell what ran without a prompt and why.
    """
    # Prepare
    resolver, _ = _resolver(tmp_path, {"mcp_linear.get_issue": "linear_get_issue"})
    asked = await resolver.resolve("file_system.bash", {"command": "npm test"})
    await resolver.grant("file_system.bash", _granted(asked), permanent=False)
    await resolver.grant("mcp_linear.get_issue", (), permanent=False)

    # Do
    allowlisted = await resolver.resolve("file_system.bash", {"command": "ls"})
    granted = await resolver.resolve(
        "file_system.bash", {"command": "npm test --watch"}
    )
    tool = await resolver.resolve("mcp_linear.get_issue", {"id": "VIBE-1"})

    # Assert
    assert [
        (outcome.decision, outcome.allow_source, outcome.grant_scope_kind)
        for outcome in (allowlisted, granted, tool)
    ] == [
        ("allow", "rule", None),
        ("allow", "session_grant", "command_prefix"),
        ("allow", "session_grant", "tool"),
    ]


@pytest.mark.asyncio
async def test_config_files_that_cannot_be_read_are_read_again_only_once_changed() -> (
    None
):
    from tests.conftest import build_test_vibe_config
    from tests.stubs.fake_config_orchestrator import FakeConfigOrchestrator
    from vibe.app_server._unified_permissions import PermissionConfig

    orchestrator = FakeConfigOrchestrator(build_test_vibe_config())
    reads = 0

    async def broken() -> object:
        nonlocal reads
        reads += 1
        raise ValueError("broken by hand")

    orchestrator.read_shared_stores = broken  # type: ignore[method-assign]
    view = PermissionConfig(orchestrator)

    await view.refresh()
    await view.refresh()

    assert reads == 1
    assert view.config is orchestrator.config


@pytest.mark.asyncio
async def test_the_resolver_says_which_sessions_remember_a_call(tmp_path: Path) -> None:
    """*Prepare*: A store where the root session remembered one exact push, and
        a subagent every call of a provided tool.
    *Do*: Resolve that push (its description reworded), another push, and a
        call of the tool.
    *Assert*: Each outcome names the sessions that remember it, so the
        runtime of each session reads only its own memory.
    """
    from mistralai_vibe_local_harness.vibe._permissions import exact_call_key

    resolver, _ = _resolver(tmp_path, {"mcp_linear.get_issue": "linear_get_issue"})
    command = "git push --force-with-lease origin feat:feat"
    resolver.store.remember_call(
        ApprovedCall("root", *exact_call_key("file_system.bash", {"command": command}))
    )
    resolver.store.remember_call(ApprovedCall("child", "mcp_linear.get_issue", ""))

    same = await resolver.resolve(
        "file_system.bash", {"command": command, "description": "Push"}
    )
    other = await resolver.resolve(
        "file_system.bash", {"command": "git push origin feat"}
    )
    tool = await resolver.resolve("mcp_linear.get_issue", {"id": "X-1"})

    assert same.call_remembered_by == {"root"}
    assert other.call_remembered_by == frozenset()
    assert tool.tool_remembered_by == {"child"}
    assert tool.call_remembered_by == frozenset()


@pytest.mark.asyncio
async def test_permission_config_skips_re_reading_unchanged_config_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A ``ConfigOrchestrator`` backed by a ``UserConfigLayer`` whose
        ``config.toml`` is unchanged, modified before first refresh, or absent.
    *Do*: Refresh a fresh ``PermissionConfig`` before and after external edits
        and after an orchestrator reload.
    *Assert*: Unchanged files (existing or missing) do not trigger
        ``read_shared_stores()``; any external modification on disk does.
    """
    from vibe.app_server._unified_permissions import PermissionConfig
    from vibe.core.config import VibeConfigSchema
    from vibe.core.config.layers.default import DefaultConfigLayer
    from vibe.core.config.layers.user import UserConfigLayer
    from vibe.core.config.orchestrator import ConfigOrchestrator

    config_file = tmp_path / "config.toml"

    async def make_orchestrator() -> tuple[
        ConfigOrchestrator[VibeConfigSchema], list[int]
    ]:
        user_layer = UserConfigLayer(path=config_file)
        orchestrator = await ConfigOrchestrator.create(
            schema=VibeConfigSchema,
            layers=[DefaultConfigLayer(schema=VibeConfigSchema), user_layer],
            default_layer_resolver=lambda: user_layer,
        )
        reads: list[int] = []
        original = orchestrator.read_shared_stores

        async def counted() -> VibeConfigSchema:
            reads.append(1)
            return await original()

        monkeypatch.setattr(orchestrator, "read_shared_stores", counted)
        return orchestrator, reads

    # Missing file: unchanged absence triggers no read; creating it does.
    orchestrator, reads = await make_orchestrator()
    view = PermissionConfig(orchestrator)
    await view.refresh()
    await view.refresh()
    assert len(reads) == 0

    config_file.write_text('[tools.bash]\nallowlist = ["npm test"]\n', encoding="utf-8")
    await view.refresh()
    assert len(reads) == 1
    assert "npm test" in view.config.tools["bash"]["allowlist"]

    # Deleting it back to absent over the same base still re-reads and drops the rule.
    config_file.unlink()
    await view.refresh()
    assert len(reads) == 2
    assert "bash" not in view.config.tools

    # Existing file unchanged at load: first refresh skips read_shared_stores.
    config_file.write_text('[tools.bash]\nallowlist = ["npm test"]\n', encoding="utf-8")
    orchestrator, reads = await make_orchestrator()
    view = PermissionConfig(orchestrator)
    await view.refresh()
    await view.refresh()
    assert len(reads) == 0

    # After an orchestrator reload, the updated base matches disk: no extra read.
    await orchestrator.reload()
    await view.refresh()
    assert len(reads) == 0

    # External modification between load and first refresh IS detected.
    orchestrator, reads = await make_orchestrator()
    config_file.write_text(
        '[tools.bash]\nallowlist = ["npm test", "cargo test"]\n', encoding="utf-8"
    )
    view = PermissionConfig(orchestrator)
    await view.refresh()
    assert len(reads) == 1
    assert "cargo test" in view.config.tools["bash"]["allowlist"]


@pytest.mark.asyncio
async def test_permission_config_reads_config_d_fragments_again_once_edited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A ``ConfigOrchestrator`` with a ``config.d`` fragment that
        allows ``npm test`` in bash.
    *Do*: Refresh a ``PermissionConfig``, then edit the fragment by hand to
        drop the rule, then delete it.
    *Assert*: The unchanged fragment is not read again; each edit is, and the
        removed rule stops allowing calls at once, as in ``config.toml``.
    """
    from vibe.app_server._unified_permissions import PermissionConfig
    from vibe.core.config import VibeConfigSchema
    from vibe.core.config.layers.default import DefaultConfigLayer
    from vibe.core.config.layers.fragments import UserConfigFragmentsLayer
    from vibe.core.config.layers.user import UserConfigLayer
    from vibe.core.config.orchestrator import ConfigOrchestrator

    fragment = tmp_path / "config.d" / "bash.toml"
    fragment.parent.mkdir()
    fragment.write_text('[tools.bash]\nallowlist = ["npm test"]\n', encoding="utf-8")
    user_layer = UserConfigLayer(path=tmp_path / "config.toml")
    orchestrator = await ConfigOrchestrator.create(
        schema=VibeConfigSchema,
        layers=[
            DefaultConfigLayer(schema=VibeConfigSchema),
            UserConfigFragmentsLayer(path=fragment.parent, schema=VibeConfigSchema),
            user_layer,
        ],
        default_layer_resolver=lambda: user_layer,
    )
    reads: list[int] = []
    original = orchestrator.read_shared_stores

    async def counted() -> VibeConfigSchema:
        reads.append(1)
        return await original()

    monkeypatch.setattr(orchestrator, "read_shared_stores", counted)
    view = PermissionConfig(orchestrator)

    await view.refresh()
    await view.refresh()
    assert len(reads) == 0
    assert "npm test" in view.config.tools["bash"]["allowlist"]

    fragment.write_text('[tools.bash]\nallowlist = ["cargo test"]\n', encoding="utf-8")
    await view.refresh()
    assert len(reads) == 1
    assert "npm test" not in view.config.tools["bash"]["allowlist"]
    assert "cargo test" in view.config.tools["bash"]["allowlist"]

    fragment.unlink()
    await view.refresh()
    assert len(reads) == 2
    assert "bash" not in view.config.tools


@pytest.mark.asyncio
async def test_only_this_sessions_saved_tool_results_are_its_own(
    tmp_path: Path,
) -> None:
    """*Prepare*: A resolver told where its session saves tool outputs, and a
        saved output of that session and of another one.
    *Do*: Resolve a shell print and a file read of each.
    *Assert*: Only the other session's output is said to print secrets.
    """
    # Prepare
    sessions = tmp_path / ".vibe" / "logs" / "session" / "unified"
    saved = {}
    for session in ("s-1", "s-2"):
        (sessions / session / "tool-results").mkdir(parents=True)
        saved[session] = sessions / session / "tool-results" / "out.json"
        saved[session].write_text("{}\n")
    orchestrator = FakeConfigOrchestrator(
        build_test_vibe_config(
            session_logging={"save_dir": str(sessions.parent), "enabled": True}
        )
    )
    store = PermissionStore()
    manager = ToolManager(
        lambda: orchestrator.config,
        defer_mcp=True,
        cwd=tmp_path,
        harness_files=HarnessFilesManager().for_session(tmp_path),
        permission_getter=store.get_tool_permission,
    )
    resolver = UnifiedPermissionResolver(manager, store, orchestrator)
    resolver.read_saved_outputs(sessions / "s-1" / "tool-results")

    # Do
    held = {}
    for session, path in saved.items():
        printed = await resolver.resolve("file_system.bash", {"command": f"cat {path}"})
        read = await resolver.resolve("file_system.read_file", {"path": str(path)})
        held[session] = (printed.secret_dump is not None, read.secret_dump is not None)

    # Assert
    assert held == {"s-1": (False, False), "s-2": (True, True)}


@pytest.mark.asyncio
async def test_the_session_folder_beside_its_saved_tool_results_stays_held(
    tmp_path: Path,
) -> None:
    """*Prepare*: A resolver told where its session saves tool outputs, and
        the session's transcript next to that folder.
    *Do*: Resolve a shell print and a file read of the transcript.
    *Assert*: Both are said to print secrets: only files inside the saved
        outputs folder are exempt, not the session folder around it.
    """
    # Prepare
    sessions = tmp_path / ".vibe" / "logs" / "session" / "unified"
    (sessions / "s-1" / "tool-results").mkdir(parents=True)
    (sessions / "s-1" / "tool-results" / "out.json").write_text("{}\n")
    transcript = sessions / "s-1" / "messages.jsonl"
    transcript.write_text("{}\n")
    orchestrator = FakeConfigOrchestrator(
        build_test_vibe_config(
            session_logging={"save_dir": str(sessions.parent), "enabled": True}
        )
    )
    store = PermissionStore()
    manager = ToolManager(
        lambda: orchestrator.config,
        defer_mcp=True,
        cwd=tmp_path,
        harness_files=HarnessFilesManager().for_session(tmp_path),
        permission_getter=store.get_tool_permission,
    )
    resolver = UnifiedPermissionResolver(manager, store, orchestrator)
    resolver.read_saved_outputs(sessions / "s-1" / "tool-results")

    # Do
    printed = await resolver.resolve(
        "file_system.bash", {"command": f"cat {transcript}"}
    )
    read = await resolver.resolve("file_system.read_file", {"path": str(transcript)})

    # Assert
    assert printed.secret_dump is not None
    assert read.secret_dump is not None


@pytest.mark.asyncio
async def test_text_typed_into_a_process_gets_no_saved_outputs_exemption(
    tmp_path: Path,
) -> None:
    """*Prepare*: A resolver told where its session saves tool outputs, and a
        saved output there.
    *Do*: Resolve a shell print of it, and the same line typed into a live
        process.
    *Assert*: Only the typed line is said to print secrets: where a live
        shell stands is unknown, so the exemption is for shell tools only.
    """
    # Prepare
    sessions = tmp_path / ".vibe" / "logs" / "session" / "unified"
    (sessions / "s-1" / "tool-results").mkdir(parents=True)
    saved = sessions / "s-1" / "tool-results" / "out.json"
    saved.write_text("{}\n")
    orchestrator = FakeConfigOrchestrator(
        build_test_vibe_config(
            session_logging={"save_dir": str(sessions.parent), "enabled": True}
        )
    )
    store = PermissionStore()
    manager = ToolManager(
        lambda: orchestrator.config,
        defer_mcp=True,
        cwd=tmp_path,
        harness_files=HarnessFilesManager().for_session(tmp_path),
        permission_getter=store.get_tool_permission,
    )
    resolver = UnifiedPermissionResolver(manager, store, orchestrator)
    resolver.read_saved_outputs(sessions / "s-1" / "tool-results")

    # Do
    printed = await resolver.resolve("file_system.bash", {"command": f"cat {saved}"})
    typed = await resolver.resolve(
        "process.write",
        {"processId": f"process-{'a' * 12}-{'1' * 24}", "text": f"cat {saved}"},
    )

    # Assert
    assert printed.secret_dump is None
    assert typed.secret_dump is not None


@pytest.mark.asyncio
async def test_tool_results_replaced_by_a_link_free_nothing(tmp_path: Path) -> None:
    """*Prepare*: A resolver whose session saves tool outputs in a folder
        that has been replaced by a link to another session's folder.
    *Do*: Resolve a shell print and a file read of a file in that other
        folder.
    *Assert*: Both say they print secrets: a linked folder is not the
        session's own.
    """
    # Prepare
    sessions = tmp_path / ".vibe" / "logs" / "session" / "unified"
    other = sessions / "s-2"
    other.mkdir(parents=True)
    (other / "messages.jsonl").write_text("{}\n")
    (sessions / "s-1").mkdir()
    (sessions / "s-1" / "tool-results").symlink_to(other)
    orchestrator = FakeConfigOrchestrator(
        build_test_vibe_config(
            session_logging={"save_dir": str(sessions.parent), "enabled": True}
        )
    )
    store = PermissionStore()
    manager = ToolManager(
        lambda: orchestrator.config,
        defer_mcp=True,
        cwd=tmp_path,
        harness_files=HarnessFilesManager().for_session(tmp_path),
        permission_getter=store.get_tool_permission,
    )
    resolver = UnifiedPermissionResolver(manager, store, orchestrator)
    resolver.read_saved_outputs(sessions / "s-1" / "tool-results")
    target = other / "messages.jsonl"

    # Do
    printed = await resolver.resolve("file_system.bash", {"command": f"cat {target}"})
    read = await resolver.resolve("file_system.read_file", {"path": str(target)})

    # Assert
    assert printed.secret_dump is not None
    assert read.secret_dump is not None


@pytest.mark.skipif(sys.platform == "win32", reason="requires a POSIX /bin/sh")
@pytest.mark.asyncio
@pytest.mark.parametrize("managed_shell", [False, True], ids=["legacy", "managed"])
@pytest.mark.parametrize(
    "command",
    ["cat */secret.txt", "cat l?nk/secret.txt", "cat fl*", "cd lists && sort *"],
)
async def test_runtime_denies_globs_before_executing_the_shell(
    tmp_path: Path, managed_shell: bool, command: str
) -> None:
    """*Prepare*: A workdir with links out of it and a folder of option-named
        files, and a bash tool set to ``always``.
    *Do*: Run a glob through a link, or into an option, then a plain read.
    *Assert*: The glob is asked about and rejected before the shell runs; the
        plain read runs without a prompt.
    """
    from mistralai_vibe_local_harness.protocol import (
        RustRuntimeBuiltinToolCall,
        RustRuntimeBuiltinToolCallAction,
        RustToolFailedEvent,
        RustToolSucceededEvent,
    )
    from mistralai_vibe_local_harness.vibe import LocalRuntimeAdapterConfig
    from mistralai_vibe_local_harness.vibe._local_actions import (
        ApprovalGrant,
        build_local_action_executor,
    )

    # Prepare
    resolver, _ = _workdir_resolver(
        tmp_path,
        config={"managed_shell_tools_enabled": managed_shell},
        bash={"permission": "always"},
    )
    work = tmp_path / "work"
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("SYNTHETIC_OUTSIDE_SECRET\n")
    (work / "link").symlink_to(outside, target_is_directory=True)
    (work / "flink").symlink_to(outside / "secret.txt")
    (work / "notes.txt").write_text("INSIDE_CONTROL\n")
    (work / "lists").mkdir()
    marker = tmp_path / "ran"
    (work / "lists" / "-S1").write_text("")
    (work / "lists" / "--compress-program=sh").write_text("")
    (work / "lists" / "words").write_text(f" touch {marker}\n" + "x\n" * 50_000)
    asked: list[str] = []

    async def reject(action, _reason, _required, **_kwargs):
        asked.append(action.action_id)
        return ApprovalGrant.DENY

    executor = build_local_action_executor(
        LocalRuntimeAdapterConfig.at(
            cwd=work,
            shell="/bin/sh",
            tool_modes={"file_system.bash": "ask"},
            permission_resolver=resolver.resolve,
        ),
        reject,
    )

    def action(action_id: str, shell_command: str):
        return RustRuntimeBuiltinToolCallAction(
            action_id=action_id,
            turn_id="synthetic-turn",
            call_id=action_id,
            call=RustRuntimeBuiltinToolCall(
                name="file_system.bash", arguments={"command": shell_command}
            ),
        )

    # Do
    denied = await executor(action("glob", command))
    inside = await executor(action("inside", "cat notes.txt"))

    # Assert
    assert isinstance(denied, RustToolFailedEvent)
    assert denied.result.error.code == "tool_denied"
    assert not marker.exists()
    assert isinstance(inside, RustToolSucceededEvent)
    assert isinstance(inside.result.structured_content, dict)
    assert inside.result.structured_content["stdout"] == "INSIDE_CONTROL\n"
    assert asked == ["glob"]
