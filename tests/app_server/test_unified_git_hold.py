"""Git pushes that change what other people pull are held for the user.

The resolver reads each shell call the way the shell will run it and reports a
risky push on the outcome, so the Runtime asks about it whatever the classifier
or an allowlist entry says.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
import shlex
import time
from typing import Any

import pytest

from tests.conftest import build_test_vibe_config
from tests.stubs.fake_config_orchestrator import FakeConfigOrchestrator
from vibe.core.config.harness_files import HarnessFilesManager
from vibe.core.tools.manager import ToolManager
from vibe.core.tools.permissions import PermissionStore

pytest.importorskip("mistralai_vibe_local_harness.vibe")

from vibe.app_server import _git_hold
from vibe.app_server._git_hold import _mentions_skipped_hooks, git_hold
from vibe.app_server._unified_permissions import UnifiedPermissionResolver


def _resolver(tmp_path: Path, **tools: dict[str, Any]) -> UnifiedPermissionResolver:
    orchestrator = FakeConfigOrchestrator(build_test_vibe_config(tools=tools))
    store = PermissionStore()
    manager = ToolManager(
        lambda: orchestrator.config,
        defer_mcp=True,
        cwd=tmp_path,
        harness_files=HarnessFilesManager().for_session(tmp_path),
        permission_getter=store.get_tool_permission,
    )
    return UnifiedPermissionResolver(manager, store, orchestrator)


@pytest.mark.asyncio
async def test_a_force_push_wrapped_in_a_shell_is_held(tmp_path: Path) -> None:
    """*Prepare*: A resolver over the default catalogue.
    *Do*: Resolve a force-push to main run through ``bash -c``.
    *Assert*: The outcome holds it as unreadable and offers nothing to remember:
        only a command that is itself ``git push`` is read.
    """
    resolver = _resolver(tmp_path)

    outcome = await resolver.resolve(
        "file_system.bash", {"command": "bash -c 'git push -f origin main'"}
    )

    assert outcome.git_hold is not None
    assert outcome.git_hold.can_remember is False
    assert "cannot be read" in outcome.git_hold.reason


@pytest.mark.asyncio
async def test_a_lease_push_to_a_feature_branch_is_held_but_memorable(
    tmp_path: Path,
) -> None:
    resolver = _resolver(tmp_path)

    outcome = await resolver.resolve(
        "process.start",
        {"command": "git push --force-with-lease origin feature:feature"},
    )

    assert outcome.git_hold is not None
    assert outcome.git_hold.can_remember is True
    assert "feature" in outcome.git_hold.reason


@pytest.mark.asyncio
async def test_a_force_push_typed_into_a_live_shell_is_held(tmp_path: Path) -> None:
    resolver = _resolver(tmp_path)

    outcome = await resolver.resolve(
        "process.write",
        {
            "processId": f"process-{'a' * 12}-{'1' * 24}",
            "text": "git push -f origin main\n",
        },
    )

    assert outcome.git_hold is not None


@pytest.mark.asyncio
async def test_a_plain_feature_branch_push_is_not_held(tmp_path: Path) -> None:
    resolver = _resolver(tmp_path)

    outcome = await resolver.resolve(
        "file_system.bash", {"command": "git push origin feature"}
    )

    assert outcome.git_hold is None


@pytest.mark.asyncio
async def test_an_allowlisted_push_is_still_held_when_it_forces_main(
    tmp_path: Path,
) -> None:
    """*Prepare*: A shell allowlist entry ``git push``, which allows every push.
    *Do*: Resolve a force-push to main.
    *Assert*: The allowlist allows the call, and the outcome still holds it.
    """
    resolver = _resolver(tmp_path, bash={"allowlist": ["git push"]})

    outcome = await resolver.resolve(
        "file_system.bash", {"command": "git push -f origin main"}
    )

    assert outcome.decision == "allow"
    assert outcome.git_hold is not None
    assert outcome.git_hold.can_remember is False


@pytest.mark.asyncio
async def test_an_allowlisted_commit_that_skips_the_hooks_is_still_held(
    tmp_path: Path,
) -> None:
    resolver = _resolver(tmp_path, bash={"allowlist": ["git commit"]})

    outcome = await resolver.resolve(
        "file_system.bash", {"command": "git commit --no-verify -m wip"}
    )

    assert outcome.decision == "allow"
    assert outcome.git_hold is not None
    assert outcome.git_hold.reason == "This skips the repo's hooks."


@pytest.mark.parametrize(
    ("command", "reason"),
    [
        ("git push -f origin main", "Force-pushes to main are always asked about."),
        (
            "git push origin release/1.2",
            "Pushes to the protected branch release/1.2 are always asked about.",
        ),
        (
            "git push --force-with-lease origin main",
            "Force-pushes to main are always asked about.",
        ),
        (
            "git push origin 'refs/heads/*:refs/heads/*'",
            "Pushes of a wildcard refspec, which push every matching branch, "
            "are always asked about.",
        ),
    ],
)
def test_the_reason_names_the_case(command: str, reason: str) -> None:
    hold = git_hold(command)

    assert hold is not None
    assert hold.reason == reason


@pytest.mark.parametrize(
    "command",
    [
        "git push --force origin feat",
        "git push -f",
        "git push --force-with-lease=feat:abc origin main",
        "git push --force-if-includes origin master",
        "git push --force-with-lease",
        "git push --force-with-lease origin HEAD",
        "git push origin +feat",
        "git push origin main",
        "git push origin HEAD:master",
        "git push origin feat:refs/heads/release/2026.11",
        "git push --delete origin feat",
        "git push -d origin feat",
        "git push origin :feat",
        "git push --mirror backup",
        "git push --all origin",
        "git push --prune origin",
        "git push origin 'refs/heads/*:refs/heads/*'",
        "git push origin '*'",
        "git push origin 'feat/*:feat/*'",
        "git push 2>/dev/null origin main",
        "git push 2>&1 origin main",
        "git push >out.txt -f origin feat",
        "git push 2>/dev/null --force origin feat",
        "git push &>/dev/null --delete origin feat",
        'git push -o "a >" -f origin main 2>/dev/null; echo "b"',
        "git push -o 'a >' -f origin main 2>/dev/null; echo 'b'",
        'git push 2>"err file" origin main',
        'git push -o "a >" 2>/dev/null -f origin main; echo "b"',
        "git push -o 'a >' 2>/dev/null -f origin main; echo 'b'",
        "git -C ../repo push -f origin feat",
        "git --git-dir=.git push -f origin feat",
        "cd repo && git push origin main",
        "true & git push --force origin feat",
        "echo $(git push -f)",
        "sudo git push -f",
        "FOO=1 git push origin main",
        "env GIT_SSH=x git push origin main",
        "nohup git push --mirror backup",
        "sudo -u bot git push -f",
        "env -i git push --force",
        "nice -n 10 git push -f",
        "time -p git push -f",
        "command git push -f",
        "sh -c 'git push --all origin'",
        "zsh -lc 'git push origin main'",
        'bash -c "cd x && git push --delete origin feat"',
        "env A=1 bash -c 'git push -f'",
        "bash -c 'bash -c \"git push -f\"'",
        "eval 'git push -f'",
        "git push origin 'main",
        "bash <<EOF\ngit push -f origin main\nEOF",
        "echo 'git push --force' | bash",
        "printf 'git push -f origin main\\n' | sh -s",
        "echo 'git push -f' | bash -l",
        "echo 'git push -f' | env A=1 zsh",
        "echo 'git push --force origin main' | bash --rcfile /dev/null",
        "bash --init-file x -c 'git push -f origin main'",
        "echo main | xargs git push origin --delete",
        "echo main | xargs -I{} git push origin :{}",
        "find . -maxdepth 0 -exec git push --force origin main \\;",
        "parallel git push -f origin ::: main",
        "watch -n 60 git push -f origin main",
        "git rebase -x 'git push -f origin main' HEAD~3",
        "git submodule foreach git push --force",
        "git bisect run git push -f",
        "git -c alias.p=push p -f origin main",
        "git -c Alias.P=push P --delete origin feat",
        "git --config-env=alias.p=PUSH_ALIAS p -f origin main",
        "git -c include.path=x.cfg p -f origin main",
        "git -c includeIf.gitdir:/.path=x.cfg p -f origin main",
        'env -S "git push" origin --force main',
        "env --split-string='git push' -f origin main",
        "git -c remote.origin.mirror=true push origin",
        "git -c 'remote.origin.push=+refs/heads/*:refs/heads/*' push origin",
        "git -c push.default=matching push origin",
        "git --config-env=push.default=PUSH_DEFAULT push origin",
        "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=remote.origin.mirror"
        " GIT_CONFIG_VALUE_0=true git push origin",
        "GIT_CONFIG_PARAMETERS=\"'push.default'='matching'\" git push origin",
        "git send-pack --force origin refs/heads/main",
        "git push --repo=https://github.com/o/r.git +main",
        "git push --repo https://github.com/o/r.git main",
        "git push --repo=origin --delete feat",
        "XDG_CONFIG_HOME=/tmp/x git push origin",
        "HOME=/tmp/h git push origin",
        "PATH=/tmp/bin:$PATH git push origin feat",
        "uv run git push -f origin main",
        "npx -y git push --force",
        "ssh host git push --force origin main",
        "direnv exec . git push -f origin main",
        "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=alias.p"
        " GIT_CONFIG_VALUE_0='push --force' git p",
        "GIT_CONFIG_PARAMETERS=\"'alias.p'='push -f'\" git p origin main",
    ],
)
def test_a_push_that_rewrites_or_targets_a_protected_branch_is_held(
    command: str,
) -> None:
    assert git_hold(command) is not None


@pytest.mark.parametrize(
    "command",
    [
        "Git push -f origin main",
        "git PUSH --force origin main",
        "GIT.EXE push --force origin main",
        '"C:\\Program Files\\Git\\cmd\\Git.exe" Push origin main',
    ],
)
def test_a_push_spelled_in_another_case_is_held(command: str) -> None:
    """On a case-insensitive file system ``Git`` and ``git-PUSH`` find git and its
    push, so the hold reads names the way such a system finds them.
    """
    hold = git_hold(command)

    assert hold is not None
    assert hold.can_remember is False


@pytest.mark.parametrize("command", ["bash -c 'GIT Push -f'", "eval 'git PUSH'"])
def test_a_line_mentioning_a_push_in_another_case_is_held_as_unreadable(
    command: str,
) -> None:
    hold = git_hold(command)

    assert hold is not None
    assert "cannot be read" in hold.reason


@pytest.mark.parametrize(
    "command",
    [
        "git push origin feat",
        "git push",
        "git push -u origin vibe/smart-approve",
        "git push -o ci.skip origin feat",
        "git push origin HEAD:refs/heads/feat",
        "git push origin HEAD",
        "git push --no-force-with-lease origin feat",
        "git log main",
        "git push 2>/dev/null origin feat",
        "git push origin feat >out.txt 2>&1",
        "find . -name push",
        "echo main | xargs git log",
        "uv run git status",
        "git -c core.pager=cat log",
        "EDITOR=vim git push origin feat",
        "VISUAL=code git commit -m wip && git push origin feat",
    ],
)
def test_an_ordinary_feature_branch_push_is_not_held(command: str) -> None:
    assert git_hold(command) is None


@pytest.mark.parametrize(
    "command",
    [
        "echo git push -f",
        "echo 'remember to git push'",
        "bash -c 'git push origin feat'",
        "timeout 60 git push origin feat",
        "printf '%s\\n' git push",
    ],
)
def test_a_line_that_only_mentions_a_push_is_held_as_unreadable(command: str) -> None:
    """Only a command that is itself ``git push`` is read; reading every wrapper
    and runner left a way around the hold each time, so a harmless mention asks.
    """
    hold = git_hold(command)

    assert hold is not None
    assert hold.can_remember is False


@pytest.mark.parametrize(
    "command",
    [
        "git push --force-with-lease origin HEAD",
        "git push --force-with-lease",
        "git push --force-with-lease -f origin feat",
        "git push --force-with-lease origin +feat",
        'git push --force-with-lease origin "$BRANCH"',
        "git push --force-with-lease origin HEAD:heads/main",
        "git push --force-with-lease origin feat",
        "git push --force-w origin feat",
    ],
)
def test_a_lease_push_is_remembered_only_to_a_named_unprotected_branch(
    command: str,
) -> None:
    hold = git_hold(command)

    assert hold is not None
    assert hold.can_remember is False


@pytest.mark.parametrize(
    "command",
    [
        "git commit --no-verify -m 'fix: widgets'",
        "git commit -n -m wip",
        "git commit -anm wip",
        "git -C repo commit -n",
        "git commit --no-verif -m wip",
        "cd repo && git add -A && git commit --no-verify -m 'fix'",
        "git push --no-verify origin feat",
        "git merge --no-verify feat",
        "git am --no-verify fix.patch",
        "git am -n fix.patch",
        "git am --no-v fix.patch",
        "git am -un fix.patch",
        "git rebase --no-verify main",
        "git pull --no-verify origin feat",
        "git --attr-source HEAD commit -n",
    ],
)
def test_skipping_the_repos_hooks_is_held_and_remembered_exactly(command: str) -> None:
    hold = git_hold(command)

    assert hold is not None
    assert hold.reason == "This skips the repo's hooks."
    assert hold.can_remember is True


@pytest.mark.parametrize(
    "command",
    [
        "env git commit --no-verify -m wip",
        "bash -c 'git commit -n -m wip'",
        "bash -c 'git push --no-verify origin feat'",
        "git config alias.ci 'commit --no-verify' && git ci -m wip",
        "git rebase -x 'git commit --amend --no-verify' main",
        'git rebase --exec "git commit --amend -n --no-edit" main',
        "git submodule foreach 'git commit -am wip --no-verify'",
        "git bisect run git commit -n -m x",
        "sh -c 'git commit --no-v -m x'",
        "sh -c 'git merge --no-ver origin/main'",
        "sh -c 'git am -n x.patch'",
        "GIT_EDITOR='git commit --no-verify' git rebase main",
        "GIT_SEQUENCE_EDITOR='git commit -n' git rebase -i main",
        "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=alias.ci"
        " GIT_CONFIG_VALUE_0='commit --no-verify' git ci -m x",
        "GIT_CONFIG_PARAMETERS=\"'alias.ci'='commit -n'\" git ci -m x",
        "EDITOR='git commit -n' git rebase -i main",
        "VISUAL='git commit --no-verify' git rebase -i main",
    ],
)
def test_a_wrapped_call_that_may_skip_the_hooks_is_held(command: str) -> None:
    hold = git_hold(command)

    assert hold is not None
    assert hold.can_remember is False


def test_a_protected_push_that_skips_the_hooks_keeps_the_push_reason() -> None:
    hold = git_hold("git push --no-verify origin main")

    assert hold is not None
    assert hold.reason == "Pushes to the protected branch main are always asked about."
    assert hold.can_remember is False


@pytest.mark.parametrize(
    "command",
    [
        'git commit -m "no-verify docs"',
        "git commit -m 'run it with -n'",
        "git commit -mn",
        "git commit --no-verbose -m wip",
        "git commit -uno -m wip",
        "git push -n origin feat",
        "git pull -n origin feat",
        "git pull --no-verify-signatures origin feat",
        "git am -C1 fix.patch",
        "git status",
        "git rebase --no-verbose main",
        "git cherry-pick -n abc123",
        "git cherry-pick --no-verify abc123",
        "git revert -n HEAD",
        "git revert --no-verify HEAD",
        "git fetch --no-verbose origin",
        "git rebase --no-verify-signatures main",
    ],
)
def test_a_call_that_runs_the_hooks_is_not_held(command: str) -> None:
    assert git_hold(command) is None


def test_a_git_alias_set_on_the_line_is_held_without_naming_a_push() -> None:
    hold = git_hold("git -c alias.ci='commit -n' ci -m wip")

    assert hold is not None
    assert hold.can_remember is False
    assert "push" not in hold.reason


def test_a_config_include_on_the_line_is_not_called_an_alias() -> None:
    hold = git_hold("git -c include.path=/tmp/x push origin feat")

    assert hold is not None
    assert "includes a config file" in hold.reason


def test_an_editor_on_the_line_keeps_a_lease_push_memorable() -> None:
    hold = git_hold("EDITOR=vim git push --force-with-lease origin feat:feat")

    assert hold is not None
    assert hold.can_remember is True


@pytest.mark.parametrize(
    "command",
    [
        "Git commit --no-verify -m wip",
        "git COMMIT -n -m wip",
        "GIT.EXE Am -n x.patch",
        "git Merge --no-verify origin/main",
    ],
)
def test_skipping_hooks_spelled_in_another_case_is_held(command: str) -> None:
    hold = git_hold(command)

    assert hold is not None
    assert hold.reason == "This skips the repo's hooks."


@pytest.mark.parametrize(
    "command", ["bash -c 'GIT Commit --no-verify'", "sh -c 'git COMMIT -n -m x'"]
)
def test_a_line_mentioning_skipped_hooks_in_another_case_is_held_as_unreadable(
    command: str,
) -> None:
    hold = git_hold(command)

    assert hold is not None
    assert "cannot be read" in hold.reason


@pytest.mark.parametrize(
    ("command", "kind"),
    [
        ("git commit --no-verify -m wip", "skipped_hooks"),
        ("bash -c 'git commit -n -m wip'", "skipped_hooks"),
        ("git push -f origin main", "risky_push"),
        ("bash -c 'git push -f'", "risky_push"),
        ("git -c alias.p=push p -f origin main", "risky_push"),
    ],
)
def test_a_hold_says_whether_it_holds_a_push_or_a_skip_of_the_hooks(
    command: str, kind: str
) -> None:
    hold = git_hold(command)

    assert hold is not None
    assert hold.kind == kind


@pytest.mark.parametrize(
    "command",
    [
        "HUSKY=0 git commit -m wip",
        "LEFTHOOK=0 git push origin feat",
        "export HUSKY=false; git merge origin/main",
        "env LEFTHOOK=false git commit -m wip",
        "HUSKY_SKIP_HOOKS=1 git commit -m wip",
        "HUSKY=0 git \\\n  commit -m wip",
        "HUSKY=0 git -c 'core.pager=less|cat' commit -m wip",
        "bash -c 'HUSKY=0 git commit -m wip'",
        "HUSKY=0 command git commit -m wip",
        "HUSKY=0 xargs git commit -m wip < /dev/null",
        "HUSKY=0 git cherry-pick main",
        "LEFTHOOK=0 git revert HEAD",
    ],
)
def test_a_hook_runner_switched_off_on_the_line_is_held(command: str) -> None:
    """A hook runner's own kill switch skips the repo's hooks as --no-verify does."""
    hold = git_hold(command)

    assert hold is not None
    assert hold.kind == "skipped_hooks"


@pytest.mark.parametrize(
    "command",
    [
        "HUSKY=1 git commit -m wip",
        "HUSKY=0 npm install",
        "git log --grep HUSKY=0",
        'git commit -m "docs: HUSKY=0"',
        "git commit -m wip | grep HUSKY=0",
    ],
)
def test_a_hook_runner_left_on_is_not_held(command: str) -> None:
    assert git_hold(command) is None


def test_a_hook_runner_switched_off_keeps_an_unreadable_push_held() -> None:
    hold = git_hold("HUSKY=0 bash <<EOF\ngit push -f origin main\nEOF")

    assert hold is not None
    assert hold.kind == "risky_push"
    assert hold.can_remember is False


@pytest.mark.parametrize(
    "command",
    [
        "git commit --no-\\\nverify -m wip",
        "git commit -\\\nn -m wip",
        "git status \\\\\ngit commit --no-verify -m wip",
        "git add -A \\\\\ngit commit -n -m wip",
    ],
)
def test_skipping_hooks_split_by_a_line_continuation_is_held(command: str) -> None:
    """The shell joins a backslash-newline before it splits words."""
    hold = git_hold(command)

    assert hold is not None
    assert hold.reason == "This skips the repo's hooks."


@pytest.mark.parametrize(
    ("command", "kind"),
    [
        ("echo hi # \\\ngit push -f origin main", "risky_push"),
        ("echo hi # \\\ngit commit --no-verify -m wip", "skipped_hooks"),
    ],
)
def test_a_backslash_ending_a_comment_does_not_hide_the_next_line(
    command: str, kind: str
) -> None:
    """The shell joins no backslash-newline inside a comment."""
    hold = git_hold(command)

    assert hold is not None
    assert hold.kind == kind


@pytest.mark.parametrize(
    ("command", "kind"),
    [
        ("echo hi # \\\ngit commit --no-\\\nverify -m wip", "skipped_hooks"),
        ("echo 'a\\\n' && git commit --no-\\\nverify -m wip", "skipped_hooks"),
        ("echo a#b \\\n&& git push -f origin main", "risky_push"),
    ],
)
def test_a_line_is_joined_where_the_shell_joins_it(command: str, kind: str) -> None:
    """A backslash-newline is joined outside comments and single quotes only."""
    hold = git_hold(command)

    assert hold is not None
    assert hold.kind == kind


@pytest.mark.parametrize(
    ("command", "kind"),
    [
        ("cat > f <<EOF\ndon't\nEOF\ngit commit --no-\\\nverify -m x", "skipped_hooks"),
        (
            "git commit -F - <<EOF\nIt's done\nEOF\ngit pu\\\nsh -f origin main",
            "risky_push",
        ),
        ("echo $'a\\'b' && git commit --no-\\\nverify -m x", "skipped_hooks"),
        ("echo `echo '` && git commit --no-\\\nverify -m x", "skipped_hooks"),
    ],
)
def test_a_quote_the_scanner_misreads_falls_back_to_joining_every_continuation(
    command: str, kind: str
) -> None:
    """Heredoc bodies, ``$'...'`` and backquotes are read with every
    backslash-newline joined as well.
    """
    hold = git_hold(command)

    assert hold is not None
    assert hold.kind == kind


def test_a_skip_of_the_hooks_does_not_hide_an_unreadable_push() -> None:
    hold = git_hold("git commit -n -m wip && bash <<EOF\ngit push -f origin main\nEOF")

    assert hold is not None
    assert hold.kind == "risky_push"
    assert hold.can_remember is False


def test_a_commit_message_from_a_heredoc_keeps_a_skip_of_the_hooks_memorable() -> None:
    hold = git_hold("git commit -n -F - <<EOF\nfix the build\nEOF")

    assert hold is not None
    assert hold.reason == "This skips the repo's hooks."
    assert hold.can_remember is True


def test_a_heredoc_commit_message_that_mentions_push_keeps_a_skip_memorable() -> None:
    hold = git_hold("git commit -n -F - <<EOF\nfix: retry the push\nEOF")

    assert hold is not None
    assert hold.reason == "This skips the repo's hooks."
    assert hold.can_remember is True


@pytest.mark.parametrize(
    "command",
    [
        "git commit -n -m wip && bash <<EOF\ngit push -f origin main\nEOF",
        "git commit -n -m wip && cat > x.sh <<EOF\ngit push -f origin main\nEOF\n./x.sh",
        "git commit -n -m wip && cat > x.sh <<EOF\ngit push -f origin main\nEOF\nsh x.sh",
        "git commit -n -m wip && cat > x.sh <<EOF && ./x.sh\ngit push -f origin main\nEOF",
        "python - <<EOF\nimport os; os.system('git push -f origin main')\nEOF",
        "python3 - <<'EOF'\nsubprocess.run('git push -f origin main', shell=True)\nEOF",
        "node - <<EOF\nrequire('child_process').execSync('git push -f origin main')\nEOF",
        "perl - <<EOF\nsystem('git push -f origin main');\nEOF",
        "ssh deploy@host <<EOF\ncd app && git push -f origin main\nEOF",
        "at now <<EOF\ngit push -f origin main\nEOF",
        "cat > x.py <<EOF\nos.system('git push -f origin main')\nEOF\npython x.py",
        "cat > Makefile <<EOF\nall:\n\tgit push -f origin main\nEOF\nmake",
        "git commit -F - <<EOF | sh\ngit push -f origin main\nEOF",
        "echo wip | git commit -n -F - && python - <<EOF\n"
        "import os; os.system('git push -f origin main')\nEOF",
        "git commit -n -F - </dev/null; node - <<EOF\n"
        "require('child_process').execSync('git push -f origin main')\nEOF",
    ],
)
def test_a_heredoc_that_may_run_keeps_its_push_held(command: str) -> None:
    hold = git_hold(command)

    assert hold is not None
    assert hold.kind == "risky_push"
    assert hold.can_remember is False


@pytest.mark.parametrize(
    ("command", "kind"),
    [
        (
            "git push origin feat && bash <<EOF\ngit push -f origin main\nEOF",
            "risky_push",
        ),
        (
            "git push origin feat && bash <<EOF\ngit commit --no-verify -m x\nEOF",
            "skipped_hooks",
        ),
        ("git push origin feat && bash <<EOF\ngit push -f origin main", "risky_push"),
    ],
)
def test_a_parsed_push_does_not_disarm_the_heredoc_check(
    command: str, kind: str
) -> None:
    hold = git_hold(command)

    assert hold is not None
    assert hold.kind == kind
    assert hold.can_remember is False


@pytest.mark.parametrize(
    ("push", "reason"),
    [
        ("git push -f origin main", "Force-pushes to main are always asked about."),
        (
            "git push --force-with-lease origin feat:feat",
            "This command cannot be read, and it may push with git; such pushes "
            "are always asked about.",
        ),
    ],
)
def test_a_heredoc_push_preserves_the_stricter_hold_reason(
    push: str, reason: str
) -> None:
    hold = git_hold(f"{push} && bash <<EOF\ngit push -f origin main\nEOF")

    assert hold is not None
    assert hold.kind == "risky_push"
    assert hold.can_remember is False
    assert hold.reason == reason


@pytest.mark.parametrize(
    "command",
    [
        "bash <<-EOF\n\techo hi\n  EOF\n\tgit commit --no-verify -m x\n\tEOF",
        "bash <<EOF\necho hi\nEOF \ngit commit --no-verify -m x\nEOF",
        "bash <<EOF\necho hi\n EOF\ngit commit --no-verify -m x\nEOF",
    ],
)
def test_a_heredoc_ends_only_where_the_shell_ends_it(command: str) -> None:
    """``<<`` ends at a line that is the delimiter alone, ``<<-`` also after
    leading tabs; a line with spaces around it is still the body.
    """
    hold = git_hold(command)

    assert hold is not None
    assert hold.kind == "skipped_hooks"
    assert hold.can_remember is False


def test_a_dollar_ending_a_single_quoted_word_keeps_a_skip_of_the_hooks_memorable() -> (
    None
):
    hold = git_hold("git commit -n -m 'costs 5$'")

    assert hold is not None
    assert hold.kind == "skipped_hooks"
    assert hold.can_remember is True


@pytest.mark.parametrize(
    ("command", "kind"),
    [
        ("git commit $'--no-verify' -m x", "skipped_hooks"),
        ("git commit -m x $'-n'", "skipped_hooks"),
        ("git commit -m $'fix\\nbody'", "skipped_hooks"),
        ("git push origin $'+main'", "risky_push"),
        ("git push $'--force' origin feat", "risky_push"),
        ("git $'push' -f origin main", "risky_push"),
        ("git log --grep $'push'", "risky_push"),
        ("env git commit $'--no-\\x76erify' -m x", "risky_push"),
        ("env git $'\\x70ush' -f origin main", "risky_push"),
        ("command git $'\\x70ush' -f origin main", "risky_push"),
        ("timeout 60 git $'\\x70ush' -f origin main", "risky_push"),
        ("bash -c \"git \\$'\\\\x70ush' -f origin main\"", "risky_push"),
        ("bash -c \"git commit \\$'--no-\\\\x76erify'\"", "risky_push"),
    ],
)
def test_a_git_call_with_ansi_c_quotes_is_held_as_unreadable(
    command: str, kind: str
) -> None:
    """The hold does not decode ``$'...'``, so it reads none of such a call."""
    hold = git_hold(command)

    assert hold is not None
    assert hold.kind == kind
    assert hold.can_remember is False


@pytest.mark.parametrize(
    "command",
    [
        "git log --grep push && bash run.sh",
        "git commit -F - <<EOF\ngit push -f origin main\nEOF\nsudo bash x",
        "git commit -F - <<EOF\ngit push -f origin main\nEOF\nenv X=1 sh -s",
        "git commit -F - <<EOF\ngit push -f origin main\nEOF\n(eval x)",
        "git commit -F - <<EOF\ngit push -f origin main\nEOF\nX=1 /bin/sh y",
        "git commit -F - <<EOF\ngit push -f origin main\nEOF\n{ sh x; }",
        "git commit -F - <<EOF\ngit push -f origin main\nEOF\nif true; then bash x; fi",
        "git commit -F - <<EOF\ngit push -f origin main\nEOF\nwhile :; do sh y; done",
        "git commit -F - <<EOF\ngit push -f origin main\nEOF\n/usr/bin/env sh x",
        "git log --format='git push -f origin main' -1 > x; /usr/bin/env sh x",
        'git commit -F - <<EOF\ngit push -f origin main\nEOF\nX="a b" sh x',
        "git log --format='git push -f origin main' -1 > x; X='a b' sh x",
        "git log --format='git push -f origin main' -1 > x; /usr/bin/sudo -u me bash x",
        "git log --format='git push -f origin main' -1 > x; . ./x",
        "git log --format='git push -f origin main' -1 > x; command . x",
        "git commit -F - <<EOF\ngit push -f origin main\nEOF\ngit log -1 --format=%B > x; . ./x",
        "git commit -F - <<EOF\ngit push -f origin main\nEOF\ngit log -1 --format=%B > x; command . x",
        "git log --format='git push -f origin main' -1 > x.sh; bash<x.sh",
        "git log --format='git push -f origin main' -1 | tee >(sh)",
        "git commit -n -F - <<EOF\ngit push -f origin main\nEOF\nbash<(git log -1 --format=%B)",
        "git log --format='git push -f origin main' -1 > x; case a in a) sh x;; esac",
        "git commit -n -F - <<EOF\ngit push -f origin main\nEOF\ncase a in a) sh x;; esac",
        "git log --format='git push -f origin main' -1 > x; coproc sh x",
        "git log --format='git push -f origin main' -1 > x; \"bash\" x",
        "git log --format='git push -f origin main' -1 > x; 'sh' x",
        "git log --format='git push -f origin main' -1 > x; \\sh x",
        "git commit -n -F - <<EOF\ngit push -f origin main\nEOF\n$(git log -1 --format=%B)",
        "git commit -n -F - <<EOF\ngit push -f origin main\nEOF\n`git log -1 --format=%B`",
    ],
)
def test_a_shell_where_a_command_starts_may_run_what_the_line_holds(
    command: str,
) -> None:
    hold = git_hold(command)

    assert hold is not None
    assert hold.kind == "risky_push"
    assert hold.can_remember is False


@pytest.mark.parametrize(
    "command",
    [
        "NO_VERIFY='--no-verify'; git commit $NO_VERIFY -m wip",
        'FLAGS="--amend --no-verify"; git commit $FLAGS',
        "NV=-n; git commit $NV -m wip",
        "export NV=--no-ver; git merge $NV feat",
        "NV=--no-verify; git commit ${NV:-} -m wip",
        'ARGS=(--no-verify); git commit "${ARGS[@]}" -m wip',
        'NV=--no-verify; bash -c "git commit $NV -m wip"',
        "FLAGS=-anm; git commit $FLAGS wip",
        "ARGS=('--no-verify'); git commit \"${ARGS[@]}\" -m wip",
        'ARGS=("-a" "-n"); git commit "${ARGS[@]}" -m wip',
        "NV=$'--no-verify'; git commit $NV -m x",
        "NV=$'-n'; git commit $NV -m x",
        "ARGS=($'--no-verify'); git commit \"${ARGS[@]}\"",
        "A=-m; B=-n; git commit $A x $B",
        "OPT=-F; NV=-n; git commit $OPT msg.txt $NV",
        "NV=--no-verify; git commit $NV -m x; NV=ok",
        'A=(-n); git commit "${A[0]}" -m x',
        "A=(-x -n); git commit ${A[1]} -m x",
        "NV=--no-verify; git commit $(echo $NV) -m x",
        "X=verify; git commit --no-$X -m x",
        'X=verify; git commit "--no-${X}" -m x',
        "N=n; git commit -$N -m x",
        "NV=--no-verify; git commit --fixup $NV",
        "N=n; env git commit -$N -m x",
        "X=verify; command git commit --no-$X -m x",
        "git commit ${X:--n} -m x",
        "git commit --no-${X:-verify} -m x",
        "Y=1; git commit ${Y:+-n} -m x",
        'NV=$(echo --no-verify); git commit "$NV" -m x',
        "git commit -m x $FLAGS",
        'git commit "$(echo --no-verify)" -m x',
        'git commit "`echo --no-verify`" -m x',
        'X=verify; command git commit "--no-$X" -m x',
        'X=verify; env git commit "--no-${X}" -m x',
        'git commit "$(git rev-parse --no-verify)" -m x',
        'NV=$(git rev-parse --no-verify); git commit "$NV" -m x',
        'git merge "$(git rev-parse --no-verify)"',
        'git commit "$(git rev-list -1 --format=--no-verify HEAD | tail -1)" -m x',
        "git commit \"$(git rev-list -1 '--format=--no-verify' HEAD)\" -m x",
        'git commit "$(git describe --dirty=--no-verify)" -m x',
        "git commit \"$(git rev-parse '--no-verify')\" -m x",
        'git commit "$(git rev-parse \\--no-verify)" -m x',
        "NV=$(git rev-parse '--no-verify'); git commit \"$NV\" -m x",
        'git commit "$(git branch zz\nbasename /a/--no-verify)" -m x',
    ],
)
def test_a_variable_set_to_a_hook_skip_and_expanded_into_a_git_call_is_held(
    command: str,
) -> None:
    hold = git_hold(command)

    assert hold is not None
    assert hold.kind == "skipped_hooks"
    assert hold.can_remember is False


@pytest.mark.parametrize(
    "command",
    [
        "MSG='fix the push'; git commit -m \"$MSG\"",
        "N=-n; echo $N hi && git commit -m x",
        "GREP=-in; git grep $GREP push && git commit -m x",
        "N=-n; git log -n $N",
        'FLAGS=-mn; git commit "$FLAGS"',
        "ARGS=('-m' 'fix -n'); git commit \"${ARGS[@]}\"",
        "MSG='fix -n handling'; git commit -m \"$MSG\"",
        'NV=-n; git commit -m "$NV"',
        'MSG=$(cat msg.txt); git commit -m "$MSG"',
        'git commit -m "$(date)"',
        'BASE=$(git merge-base main HEAD); git rebase "$BASE"',
        'SHA=$(git rev-parse HEAD~1); git cherry-pick "$SHA"',
        'BR=$(git branch --show-current); git pull --rebase origin "$BR"',
        'git rebase "$(git merge-base main HEAD)"',
        'B=$(git symbolic-ref --short HEAD); git rebase "origin/$B"',
        'SHA=$(git rev-list -1 HEAD); git cherry-pick "$SHA"',
        'git merge "$(git rev-parse --abbrev-ref @{u})"',
        'MSG=$(git log -1 --format=%B); git commit --amend -m "$MSG"',
        'A=(-m -n); git commit "${A[*]}"',
        'MSG=wip; git commit -m "fix: $MSG"',
        'MSG=wip; git commit -m "$(echo $MSG)"',
    ],
)
def test_a_variable_that_skips_no_hook_is_not_held(command: str) -> None:
    assert git_hold(command) is None


@pytest.mark.parametrize(
    "command",
    [
        'git commit --no-verify -m "$MSG"',
        'git commit -n -m "$MSG"',
        'git commit -nm "$MSG"',
        'git commit -nm "$(date)"',
        'MSG=fix; git commit --no-verify -m "$MSG"',
        'git commit -m "$MSG" --no-verify',
        'git commit --no-verify -m "$(date)"',
        'git commit -m "" --no-verify -m "$MSG"',
        'git -C "$D" commit --no-verify -m "$MSG"',
        'git commit -m {1..3} --no-verify -m "$MSG"',
        'git commit -m =foo --no-verify -m "$MSG"',
        'git commit -m ~root --no-verify -m "$MSG"',
        'git commit -m a==b --no-verify -m "$MSG"',
        'git commit -m a***b --no-verify -m "$MSG"',
        'git am -C =1 --no-verify "$PATCH"',
    ],
)
def test_a_literal_hook_skip_stays_memorable_with_a_quoted_expansion(
    command: str,
) -> None:
    hold = git_hold(command)

    assert hold is not None
    assert hold.kind == "skipped_hooks"
    assert hold.can_remember is True
    assert "cannot be read" not in hold.reason


@pytest.mark.parametrize(
    "command",
    [
        "git commit --no-verify $FLAGS",
        "git rebase --no-verify $FLAGS",
        'git commit --no-verify -m "${MSG:-wip}"',
        'git commit --no-verify "$(date)"',
        "git commit -m $MSG --no-verify",
        "git commit -m $MSG -n",
        "git commit -m ${MSG:-wip} --no-verify",
        "git commit -m $(date) --no-verify",
        "git am -C $N --no-verify",
        "git commit -m =foo --no-verify $FLAGS",
        "git -C $DIR commit --no-verify -m status",
        'git commit --no-verify -m "$MSG" && git commit $OTHER',
        'git commit --no-verify -m "$(git commit $OTHER)"',
    ],
)
def test_a_literal_hook_skip_still_holds_an_unread_or_option_expansion(
    command: str,
) -> None:
    hold = git_hold(command)

    assert hold is not None
    assert hold.kind == "skipped_hooks"
    assert hold.can_remember is False


def test_a_pr_body_heredoc_after_a_push_is_not_read_as_a_push() -> None:
    command = "git push origin feat && gh pr create --body-file - <<EOF\nsummary\nEOF"

    assert git_hold(command) is None


@pytest.mark.parametrize(
    "command",
    [
        "bash <<\\EOF\ngit push -f origin main\nEOF",
        "bash << \\EOF\ngit push -f origin main\nEOF",
        "python - <<\\PY\nimport os; os.system('git push -f origin main')\nPY",
        'bash << "E O"\ngit push -f origin main\nE O',
        "gh pr create --body-file - <<EOF | sh\ngit push -f origin main\nEOF",
    ],
)
def test_a_heredoc_the_hold_cannot_place_or_that_may_run_is_held(command: str) -> None:
    """Every ``<<`` must be a heredoc the hold recognises, or the whole line is
    read.
    """
    hold = git_hold(command)

    assert hold is not None
    assert hold.kind == "risky_push"
    assert hold.can_remember is False


@pytest.mark.parametrize(
    "command",
    [
        "git push origin feat && gh pr create --body-file - <<EOF\nfix: git push hold\nEOF",
        "gh pr comment 1 --body-file - <<'EOF'\nrun git push -f later\nEOF",
    ],
)
def test_a_pull_request_body_that_mentions_push_is_data(command: str) -> None:
    hold = git_hold(command)

    assert hold is None or hold.can_remember


@pytest.mark.parametrize(
    "command",
    [
        'git grep -n "useAppNavigationActions\\|push(" -- packages/vibe-bot-ui/src',
        "git grep -n 'hasActiveTurn\\|push\\b.*turn' -- ts | head -20",
        "git log --oneline --grep push",
        'git commit -m "fix: retry the push"',
        "git show HEAD:docs/push.md",
        "uv run python -m pytest -q && git commit -m 'fix: retry the push'",
        "node scripts/build.js && git log --oneline --grep push",
        "git log --grep push -- src/node/",
        "git commit -m 'fix(node): retry push'",
        "git grep -n 'push(' -- packages/perl",
        "git log --grep push || python -m pytest",
        "git log --oneline --grep push | grep node",
        "git log --oneline --grep push | grep -c python",
        "git grep -n push | grep 'src/node/'",
        "git log --grep push | tee python.log",
        'git grep -n "a\\|push" -- src | head -20',
        "git log --grep push | sort | uniq -c | sort -rn | head",
        "git log --oneline --grep push | wc -l",
        "git log --oneline --grep push |& cat",
        "git log --oneline --grep push | LC_ALL=C sort",
        "git log --source --grep push",
        'git commit -m "fix: source the push script"',
        "git commit -m 'eval the push'",
        "git log --grep push -- scripts/bash/",
        "git grep -n 'push$' -- src",
        "git log --grep 'fix the push$'",
        "git commit -m 'fix: retry the push' && gh pr create --body-file - <<'EOF'\n"
        "| a | b |\n|---|---|\nEOF",
        "git commit -m 'fix: retry the push' && cat > notes.md <<'EOF'\n| a | b |\nEOF",
    ],
)
def test_a_git_call_that_neither_pushes_nor_runs_commands_is_read(command: str) -> None:
    assert git_hold(command) is None


@pytest.mark.parametrize(
    "command",
    [
        "git ship push",
        "git rebase -x 'git push -f'",
        "git -c core.pager='git push -f origin main' log",
        "git grep -O'git push -f origin main' x",
        "git grep --open-files-in-pager='git push -f' x",
        "git fetch --upload-pack='git push -f' origin",
        "git pull 'ext::git push -f origin main' main",
        "git pull 'EXT::git push -f origin main' main",
        "git grep -nO'git push -f origin main' push",
        "git grep --open-f='git push -f origin main' push",
        "git grep --open='git push -f origin main' x",
        "git log --format='git push -f origin main' -1 | sh",
        "git log --grep push | sh",
        "git log --format='git push -f origin main' -1 | python",
        "git log --format='git push -f origin main' -1 | python3 -",
        "git log --format='git push -f origin main' -1 | perl",
        "git log --format='git push -f origin main' -1 | node",
        "git log --format='git push -f origin main' -1 | ruby",
        "git log --format='git push -f origin main' -1 | /usr/bin/python3",
        "git log --format='git push -f origin main' -1 | env python3 -",
        "git log --format='git push -f origin main' -1 | env -i PATH=/bin perl",
        "git log --format='git push -f origin main' -1 |& python",
        "git log --format='git push -f origin main' -1 | nice node",
        "git log --format='git push -f origin main' -1 | sudo -u x ruby",
        "git log --format='git push -f origin main' -1 | /usr/bin/env python3 -",
        "git log --format='git push -f origin main' -1 | /usr/bin/nice node",
        "git log --format='git push -f origin main' -1 | awk '{system($0)}'",
        "git log --format='git push -f origin main' -1 | timeout 5 python3",
        "git log --format='git push -f origin main' -1 | tclsh",
        "git log --format='git push -f origin main' -1 | bin/grep x",
        "git log --format='git push -f origin main' -1 | ~/bin/head",
        "git log --format='git push -f origin main' -1 |" + " " * 508 + "headless",
        "cat <<EOF\nit's\nEOF\ngit log --format='git push -f origin main' -1 | python3",
        "echo $'a\\'b'; git log --format='git push -f origin main' -1 | python3",
        "git log --format='git push -f origin main' -1 | bun",
        "git log --format='git push -f origin main' -1 | deno run -",
    ],
)
def test_an_unknown_or_command_running_git_call_that_mentions_push_is_held(
    command: str,
) -> None:
    hold = git_hold(command)

    assert hold is not None
    assert hold.kind == "risky_push"


@pytest.mark.parametrize(
    "command",
    [
        "EDITOR='git push -f origin main' git commit",
        "PAGER='git push -f origin main' git log",
        "export LESSOPEN='|git push -f origin main %s'; git show HEAD",
        "VISUAL=\"sh -c 'git push -f origin main'\" git commit",
        "env PAGER='git push -f' git log",
        "PAGER=$'git push -f origin main' git log",
        "PAGER=git' push -f origin main' git log",
        "PAGER=\"git \"push' -f origin main' git log",
        'PAGER=g"it push -f origin main" git log',
        r"PAGER=git\ push\ -f\ origin\ main git log",
    ],
)
def test_a_variable_whose_value_runs_a_push_is_held(command: str) -> None:
    """Git runs commands named by variables such as PAGER, LESSOPEN or EDITOR."""
    hold = git_hold(command)

    assert hold is not None
    assert hold.kind == "risky_push"
    assert hold.can_remember is False


def test_a_heredoc_message_piped_to_a_filter_keeps_a_skip_of_the_hooks_memorable() -> (
    None
):
    hold = git_hold("git commit -n -F - <<EOF | grep node\nfix: git push hold\nEOF")

    assert hold is not None
    assert hold.kind == "skipped_hooks"
    assert hold.can_remember is True


def test_an_interpreter_that_runs_no_output_keeps_a_skip_of_the_hooks_memorable() -> (
    None
):
    hold = git_hold(
        "uv run python -m pytest -q && git commit -n -m 'fix: retry the push'"
    )

    assert hold is not None
    assert hold.kind == "skipped_hooks"
    assert hold.can_remember is True


@pytest.mark.parametrize(
    "command",
    [
        "PAGER='git commit --no-verify -m x' git log",
        "PAGER='git commit -n -m x' git log",
        "LESSOPEN='|git commit -n -m x %s' git show",
        "git log --format='git commit --no-verify -m x' -1 | python",
    ],
)
def test_a_variable_or_interpreter_that_runs_a_skip_of_the_hooks_is_held(
    command: str,
) -> None:
    hold = git_hold(command)

    assert hold is not None
    assert hold.kind == "skipped_hooks"
    assert hold.can_remember is False


@pytest.mark.parametrize(
    "command",
    [
        "MSG='fix the push' git commit -m \"$MSG\"",
        "PAGER=cat git log --grep push",
        "git commit --message='fix(vibe): the git push hold'",
        "git log --format='%h git push' -1",
    ],
)
def test_a_variable_that_does_not_name_a_push_is_not_held(command: str) -> None:
    assert git_hold(command) is None


def test_a_hooks_hold_does_not_hide_an_unread_push() -> None:
    hold = git_hold(
        "EDITOR=vim git commit -n -m x && bash <<EOF\ngit push -f origin main\nEOF"
    )

    assert hold is not None
    assert hold.kind == "risky_push"
    assert hold.can_remember is False


@pytest.mark.parametrize(
    ("command", "kind"),
    [
        ("bash <<<'git push -f origin main'", "risky_push"),
        ('sh <<< "git push -f origin main"', "risky_push"),
        ("bash <<< 'git commit --no-verify -m wip'", "skipped_hooks"),
    ],
)
def test_a_here_string_is_read_with_the_whole_line(command: str, kind: str) -> None:
    """A here-string is no heredoc the hold recognises, so its line is read whole."""
    hold = git_hold(command)

    assert hold is not None
    assert hold.kind == kind
    assert hold.can_remember is False


@pytest.mark.parametrize(
    "command",
    [
        "git filter-branch --tree-filter 'git commit --no-verify -m x' HEAD",
        "git difftool --extcmd='git commit -n -m x' HEAD",
        "git mergetool --tool-help; git mergetool --extcmd 'git commit -n'",
        "git grep -O'git commit --no-verify -m x' foo",
        "git -c core.pager='git commit --no-verify -m x' log",
        "git -c core.sshCommand='git commit --no-verify -m x' fetch origin",
        "git -c diff.external='git commit --no-verify -m x' diff",
        "git fetch --upload-pack='git commit --no-verify -m x' .",
        "git ls-remote --upload-pack='git commit --no-verify -m x' .",
        "git clone -u 'git commit --no-verify -m x' . /tmp/x",
        "git archive --remote=. --exec='git commit --no-verify -m x' HEAD",
        "git send-email --to-cmd='git commit --no-verify -m x'",
        "git filter-repo --commit-callback 'os.system(\"git commit --no-verify -m x\")'",
    ],
)
def test_a_git_command_that_runs_a_given_command_is_read_for_skipped_hooks(
    command: str,
) -> None:
    hold = git_hold(command)

    assert hold is not None
    assert hold.kind == "skipped_hooks"
    assert hold.can_remember is False


@pytest.mark.parametrize(
    "command",
    [
        "git push --no-verbose origin feat",
        "git push --no-verify-signatures origin feat",
    ],
)
def test_a_push_option_that_only_starts_like_no_verify_is_not_held(
    command: str,
) -> None:
    assert git_hold(command) is None


@pytest.mark.parametrize(
    "command",
    [
        "git push --receive-pack='git commit --no-verify -m x' ./other feat",
        "git -c core.sshCommand='git commit -n' push origin feat",
    ],
)
def test_a_push_that_runs_a_command_naming_a_hook_skip_is_held(command: str) -> None:
    hold = git_hold(command)

    assert hold is not None
    assert hold.can_remember is False


@pytest.mark.parametrize(
    "command",
    [
        "git push --receive-pack='git push -f origin main' . feat",
        "git push --exec='git push -f origin main' /path/repo feat",
        "git push --rec='git push -f origin main' . feat",
    ],
)
def test_a_push_whose_option_runs_a_push_is_held_as_unreadable(command: str) -> None:
    hold = git_hold(command)

    assert hold is not None
    assert hold.kind == "risky_push"
    assert hold.can_remember is False


@pytest.mark.parametrize(
    "command",
    [
        "git push origin HEAD:heads/main",
        "git push origin feat:heads/main",
        "git push origin heads/main",
        "git push origin refs/heads/main",
    ],
)
def test_a_push_to_a_protected_branch_through_heads_is_held(command: str) -> None:
    """Git finds a short destination under ``refs/``, so ``heads/main`` is
    ``main``.
    """
    hold = git_hold(command)

    assert hold is not None
    assert "main" in hold.reason
    assert hold.can_remember is False


@pytest.mark.parametrize(
    "command",
    [
        "git push --del origin feat",
        "git push --al origin",
        "git push --bran origin",
        "git push --mirr origin",
        "git push --pru origin",
        "git push --force-w origin feat",
        "git push --forc origin feat",
    ],
)
def test_a_push_option_shortened_to_a_unique_prefix_is_held(command: str) -> None:
    """Git takes any unambiguous prefix of a long option."""
    hold = git_hold(command)

    assert hold is not None
    assert hold.can_remember is False


def test_a_shortened_harmless_push_option_is_not_held() -> None:
    assert git_hold("git push --verb --set-up origin feat") is None


@pytest.mark.parametrize(
    "command",
    [
        "git push origin feat $(echo -f)",
        'F=-f; git push origin feat "$F"',
        "git push origin $(echo :feat)",
        "git push origin `echo :feat`",
        "git push origin $BRANCH",
        'git push origin "feat-$X"',
    ],
)
def test_a_push_naming_an_option_or_branch_at_run_time_is_held(command: str) -> None:
    hold = git_hold(command)

    assert hold is not None
    assert hold.can_remember is False


@pytest.mark.parametrize(
    "command", ['git push origin "$BRANCH"', 'git push -u origin "${BRANCH}"']
)
def test_a_push_to_a_quoted_variable_branch_is_held_but_memorable(command: str) -> None:
    hold = git_hold(command)

    assert hold is not None
    assert hold.can_remember is True


@pytest.mark.parametrize(
    "command", ["git push origin {main,x}", "git push origin {x,release/{1,2}}"]
)
def test_a_brace_spelled_protected_branch_is_named(command: str) -> None:
    hold = git_hold(command)

    assert hold is not None
    assert "main" in hold.reason or "release/" in hold.reason
    assert hold.can_remember is False


@pytest.mark.parametrize(
    "command", ["git push origin $'main'", "git push origin $'HEAD:heads/main'"]
)
def test_an_ansi_c_quoted_protected_branch_is_held(command: str) -> None:
    hold = git_hold(command)

    assert hold is not None
    assert hold.can_remember is False


@pytest.mark.parametrize(
    "command",
    [
        "git config alias.p 'pu''sh'",
        "git config remote.origin.mirror true",
        "git config remote.origin.pu''sh refs/heads/feat:refs/heads/main",
        "git config --add push.default matching",
        "git config --global include.path x.cfg",
        "git config set alias.p push",
        "git config Remote.Origin.Push +refs/heads/*:refs/heads/*",
        "git -C ../repo config includeIf.gitdir:/x/.path y.cfg",
        "git config --edit",
    ],
)
def test_a_git_config_write_that_changes_later_pushes_is_held(command: str) -> None:
    """An alias, include, push default or remote refspec set now changes what a
    later, plainly worded push sends.
    """
    hold = git_hold(command)

    assert hold is not None
    assert hold.can_remember is False


@pytest.mark.parametrize(
    "command",
    [
        "git config --get alias.p",
        "git config get remote.origin.push",
        "git config user.name me",
        "git config remote.origin.url",
        "git config --list",
    ],
)
def test_a_git_config_read_or_unrelated_write_is_not_held(command: str) -> None:
    assert git_hold(command) is None


@pytest.mark.parametrize(
    "command", ["bash -c 'git pu''sh origin feat'", "eval 'git pu''sh -f'"]
)
def test_a_push_spelled_across_quotes_is_held_as_unreadable(command: str) -> None:
    hold = git_hold(command)

    assert hold is not None
    assert "cannot be read" in hold.reason


@pytest.mark.parametrize(
    "command", ["git pu`sh -f origin main", "git ('pu'+'sh') -f origin main"]
)
def test_a_powershell_push_spelled_with_escapes_is_held(command: str) -> None:
    hold = git_hold(command, powershell=True)

    assert hold is not None
    assert hold.can_remember is False


@pytest.mark.parametrize(
    "command",
    [
        "git $(echo push) -f origin main",
        "git `echo push` -f origin main",
        "git pu$(true)sh -f origin main",
        'git "pu${X}sh" -f origin main',
        "git ${CMD:-push} -f origin main",
        "s=push; git $s -f origin main",
        'git "$S" -f origin main',
        "git -C ../repo $(echo push) -f origin main",
    ],
)
def test_a_git_subcommand_named_at_run_time_is_held_as_unreadable(command: str) -> None:
    """Each of these force-pushes main with real git."""
    hold = git_hold(command)

    assert hold is not None
    assert "cannot be read" in hold.reason
    assert hold.can_remember is False


@pytest.mark.parametrize(
    "command", ["G=git; $G push -f origin main", "$(which git) push -f origin main"]
)
def test_a_program_named_at_run_time_with_a_push_word_is_held_as_unreadable(
    command: str,
) -> None:
    hold = git_hold(command)

    assert hold is not None
    assert "cannot be read" in hold.reason
    assert hold.can_remember is False


@pytest.mark.parametrize("command", ["$G status", "$EDITOR notes.txt", "git status"])
def test_a_program_named_at_run_time_without_a_push_word_is_not_held(
    command: str,
) -> None:
    assert git_hold(command) is None


@pytest.mark.parametrize(
    "command",
    [
        "$s='push'; git $s -f origin main",
        "git @a",
        "g'it' @a",
        "$out = git @a",
        "$out = git -C $repo status",
        "$x = @{ k = git @a }",
        "env FOO=1 git @a",
        "git -C $repo push origin feat",
        "git -C $a status",
        "git -C $a commit -m wip",
        "git -C @a commit -m wip",
        "git '-C' @a commit -m wip",
        'git -C "a;b" @a',
        'git -C "--%" @a',
        "git -c @a status",
        "git push origin @refs",
        'git push -o "a;b" origin @refs',
        'git push -o "--%" origin @refs',
        'git "--no-pager" push origin @refs',
        "git pu'sh' origin @refs",
        "git push origin $branch",
        "git commit @args; git -C @a status",
        "g\u201cit\u201d push -f origin main",
        "git pu\u201csh\u201d -f origin main",
        "g`u{69}t push -f origin main",
        "(git) push -f origin main",
        '& ("g"+"it") push -f origin main',
        '& ("g"+"it") ("pu"+"sh") -f origin main',
        '& ("g"+"it") ("comm"+"it") --no-verify -m wip',
        "& (Get-Command git) @args",
        "& (Get-Command git) $sub -f origin main",
        '& (Get-Command git) ("pu"+"sh") -f origin main',
        'git push -f origin ("ma"+"in")',
    ],
)
def test_a_powershell_git_line_with_a_variable_or_splat_is_held(command: str) -> None:
    hold = git_hold(command, powershell=True)

    assert hold is not None
    assert hold.kind == "risky_push"
    assert hold.can_remember is False


@pytest.mark.parametrize(
    "command",
    [
        "git commit @args",
        "git commit @1",
        "g`u{69}t commit @args",
        'git commit ("--no-"+"verify") -m wip',
        'git commit -m ("wip", "--no-verify")',
        'git commit @("-n") -m wip',
        'git commit @("--no-"+"verify") -m wip',
        'git commit -m @("wip", "-n")',
        'git merge @("--no-"+"verify") feat',
        "git commit -m wip @args",
        'git commit -m "a;b" @args',
        'git commit -m "a&b" @args',
        'git commit -m "a|b" @args',
        'git commit -m "a\nb" @args',
        "git commit -m @'\nwip\n'@ @args",
        "git commit -m '--%' @args",
        'git commit -m "--%" @args',
        'git commit -m "--%" "$nv"',
        "git commit @script:args",
        "git 'commit' @args",
        "git com'mit' @args",
        "g'it' commit @args",
        "git \u201ccommit\u201d @args",
        "git \u201ccommit\u201d -m $a",
        "git commit <# hi #> -m $a",
        "git commit -m <# hi #> $a",
        "& {git commit @args}",
        "$out = git commit @args",
        "return git commit @args",
        "$x = . git commit @args",
        "sudo git commit @args",
        "git -C repo commit @args",
        'git "-C" repo commit @args',
        'git "--no-pager" commit @args',
        "git rebase @args",
        "git merge @args",
        "git am @args",
        "git pull @args",
        "& git.exe commit @args",
        '$nv = "--no-verify"; git commit "$nv" -m wip',
        '$nv = "--no-verify"; $out = git commit "$nv" -m wip',
        'git commit -m "git" @args',
    ],
)
def test_a_powershell_splat_on_a_hook_running_command_is_held(command: str) -> None:
    hold = git_hold(command, powershell=True)

    assert hold is not None
    assert hold.kind == "skipped_hooks"
    assert hold.can_remember is False


@pytest.mark.parametrize(
    "command",
    [
        "g\u201cit\u201d commit --no-verify -m wip",
        "git com\u201cmit\u201d -n -m wip",
        "git commit --no-\u201cverify\u201d -m wip",
    ],
)
def test_a_powershell_smart_quoted_literal_hook_skip_is_held(command: str) -> None:
    hold = git_hold(command, powershell=True)

    assert hold is not None
    assert hold.kind == "skipped_hooks"


@pytest.mark.parametrize(
    "command",
    [
        "git commit @args; git push -f origin main",
        "git push -f origin main; git commit @args",
    ],
)
def test_a_powershell_risky_push_wins_over_a_hook_splat(command: str) -> None:
    hold = git_hold(command, powershell=True)

    assert hold is not None
    assert hold.kind == "risky_push"
    assert hold.can_remember is False


@pytest.mark.parametrize(
    "command",
    [
        'git commit --no-verify -m "$msg"',
        'git commit --no-verify -m"$msg"',
        'git commit --no-verify -m "fix(vibe): typo"',
        "git commit --no-verify -m 'fix(vibe): typo'",
        'git commit --no-verify -m "fix`n(vibe): typo"',
        'git commit -m "fix`n(vibe): typo" --no-verify',
        'git merge --no-verify -m "$msg" feat',
    ],
)
def test_a_powershell_literal_no_verify_with_a_message_variable_stays_memorable(
    command: str,
) -> None:
    hold = git_hold(command, powershell=True)

    assert hold is not None
    assert hold.kind == "skipped_hooks"
    assert hold.can_remember is True


@pytest.mark.parametrize(
    ("command", "kind", "can_remember"),
    [
        ('echo "hi`n"; git push -f origin main', "risky_push", False),
        ('echo "hi`n"\ngit push -f origin main', "risky_push", False),
        ("git push -f origin main # `", "risky_push", False),
        ('echo "hi`n"; git push origin feat:ma?n', "risky_push", False),
        ("echo \"hi`n\"; bash -c 'git push -f origin main'", "risky_push", False),
        ('git log --grep "git push" | python3 # `', "risky_push", False),
        ('git log --grep "git push" | py`thon3', "risky_push", False),
        ('git commit -m "hi`n$(git push -f origin main)"', "risky_push", False),
        (
            'git commit -m "hi`n" --no-verify; git push -f origin main',
            "risky_push",
            False,
        ),
        ('echo "hi`n"; git commit --no-verify -m wip', "skipped_hooks", True),
        ("git commit --no-verify -m wip # `", "skipped_hooks", True),
        ("git push -f origin main <# comment #>", "risky_push", False),
        ("git commit --no-verify -m wip <# comment #>", "skipped_hooks", True),
        ('git status "--%"; git push -f origin main # `', "risky_push", False),
        ("git status '--%'; git push -f origin main # `", "risky_push", False),
        ('git log --grep "--%"; git push -f origin main <# c #>', "risky_push", False),
        ("git commit -m \u201c--%\u201d; git push -f origin main", "risky_push", False),
        ('git commit -m "--%" --no-verif`y', "skipped_hooks", True),
        ("git commit -m \u201c--%\u201d --no-verif`y", "skipped_hooks", True),
        ('git push -o "--%" --for`ce origin feat', "risky_push", False),
        ('git push -o "--%" origin ma`in', "risky_push", False),
        ('git push -o "--%" --de`lete origin feat', "risky_push", False),
        ('git status "--%">$null; git push -f origin main # `', "risky_push", False),
        ('git status "--%"2>$null; git push -f origin main # `', "risky_push", False),
        ("git status '--%'>$null; git push -f origin main # `", "risky_push", False),
        ('git status "--%",a; git push -f origin main # `', "risky_push", False),
        ("git status -`-%>$null; git push -f origin main", "risky_push", False),
        ('git commit -m "--%">$null --no-verif`y', "skipped_hooks", True),
        ('git commit -m "--%"2>$null --no-verif`y', "skipped_hooks", True),
        ("git commit -m '--%'>$null --no-verif`y", "skipped_hooks", True),
        ("git commit -m -`-%>$null --no-verif`y", "skipped_hooks", True),
        ('git push -o "--%">$null --for`ce origin feat', "risky_push", False),
        ('git push -o "--%">$null origin ma`in', "risky_push", False),
        ('git commit -m ""--%>$null --no-verif`y', "skipped_hooks", True),
        ("git status ''--%>$null; git push -f origin main # `", "risky_push", False),
        ('git status >"out"--%; git push -f origin main # `', "risky_push", False),
        ("git status >'out'--%; git push -f origin main # `", "risky_push", False),
        ('git status 2>"out"--%; git push -f origin main # `', "risky_push", False),
        ('git commit -m hi >"out"--% --no-verif`y', "skipped_hooks", True),
        ('git push >"out"--% --for`ce origin feat', "risky_push", False),
        ("git status --%; git push -f origin main # `", "risky_push", False),
        ("git status --%>nul; git push -f origin main # `", "risky_push", False),
        ("git status --%,a; git push -f origin main # `", "risky_push", False),
        ("git commit -m --%>nul --no-verif`y", "skipped_hooks", True),
        ('git log --grep "git push" |\n python3 # `', "risky_push", False),
        ('git log --grep "git push" | & python3 # `', "risky_push", False),
        ('git log --grep "git push" | & python3 <# c #>', "risky_push", False),
        ('git log --grep "git push" | # note\n python3 # `', "risky_push", False),
        ('git log --grep "git push" | <# c #>\n python3', "risky_push", False),
        ('git log --grep "git push" | & python3; echo "hi`n"', "risky_push", False),
        (
            'git log --grep "git commit --no-verify" |\n python3 # `',
            "skipped_hooks",
            False,
        ),
        (
            'git log --grep "git commit --no-verify" | & python3 # `',
            "skipped_hooks",
            False,
        ),
        ("git push <# c #> --for*e origin feat", "risky_push", False),
        ("git commit <# c #> --no-v*", "skipped_hooks", False),
    ],
)
def test_a_powershell_backtick_or_comment_elsewhere_does_not_skip_git_holds(
    command: str, kind: str, can_remember: bool
) -> None:
    hold = git_hold(command, powershell=True)

    assert hold is not None
    assert hold.kind == kind
    assert hold.can_remember is can_remember


@pytest.mark.parametrize(
    "command",
    [
        'git commit -m "fix(vibe): typo"',
        "git commit -m 'fix(vibe): typo'",
        'git commit -m "fix`n(vibe): typo"',
        'git commit -m "fix`n(vibe): mention git push"',
        'git commit -m "fix`n(vibe): mention --no-verify"',
        'git log --grep "git push" -n 1 # `',
        'git log --grep "git push" | head -n 5 # `',
        'git commit -m "--% --no-verify"',
        "git commit -m \"'--%' --no-verify\"",
        "git commit -m '\"--%\" --no-verify'",
        'git commit -m "say ""--%"" --no-verify"',
        '(Get-Content file.txt) -match "commit"',
        '$x = (Get-Content log.txt) -replace "merge", "squash"',
        '("a" + "b") -eq "am"',
        "if ($ok) { & $docker pull alpine }",
        '& (Join-Path $dir "docker.exe") pull ubuntu',
        'git commit -m "mail me@example.com"',
        'git commit -m "mention @alice"',
        'git commit -m "mention @alice; fix bug"',
        'git commit -m "co-authored by @alice & @bob"',
        'git commit -m "@alice | @bob"',
        'git commit -m "fix @alice\ndetails"',
        "git commit -m 'mention @alice'",
        'git commit -m "git" -m "mail me@example.com"',
        'git commit -m "git" -m "mention @alice"',
        "git commit -m \u201cfix typo\u201d",
        'git commit --author="a@b.com" -m wip',
        'git commit --author="$author" -m wip',
        'git commit -m "$msg"',
        'git commit -m"$msg"',
        'git commit -am"$msg"',
        'git commit -m "$msg" -S"$key"',
        'git commit -m wip "src/$file"',
        'git rebase "origin/$branch"',
        'git merge "origin/$branch"',
        'git merge -m "$msg" feat',
        'git merge --message "$msg" feat',
        'git cherry-pick "HEAD~$n"',
        'git commit "@args"',
        'git commit -m "say ""@alice"""',
        "git commit @mistral/sdk/file.ts",
        "git commit -m @scope/pkg",
        "git commit --% @args",
        "git rebase @{u}",
        'git log --grep "git" $range',
        "git log $range",
        "git status",
    ],
)
def test_a_powershell_git_line_whose_subcommand_is_fixed_is_not_held(
    command: str,
) -> None:
    assert git_hold(command, powershell=True) is None


def test_a_bash_at_sign_word_on_commit_is_not_treated_as_a_splat() -> None:
    assert git_hold("git commit @args", powershell=False) is None


@pytest.mark.parametrize(
    "command",
    [
        'git push --receive-pack="touch x; git-receive-pack" origin feat',
        "git push --receive-pack git-receive-pack origin feat",
        "git push --rec=evil origin feat",
        "git push --rece=evil origin feat",
        'git push --exec="touch x; git-receive-pack" origin feat',
        "git push --ex=evil origin feat",
        "git push --e evil origin feat",
    ],
)
def test_a_push_that_runs_another_program_on_the_remote_side_is_held(
    command: str,
) -> None:
    """With real git, --receive-pack, --exec and --ex run the program given."""
    hold = git_hold(command)

    assert hold is not None
    assert hold.can_remember is False


@pytest.mark.parametrize(
    "command",
    [
        "git config remote.origin.receivepack 'touch x; git-receive-pack'",
        "git config remote.origin.uploadpack 'touch x; git-upload-pack'",
        "git config remote.origin.url ext::sh",
        "git config set Remote.Origin.URL ext::sh",
    ],
)
def test_a_git_config_write_that_runs_a_program_or_moves_a_remote_is_held(
    command: str,
) -> None:
    """With real git, a receivepack or uploadpack setting runs on the next push
    or fetch.
    """
    hold = git_hold(command)

    assert hold is not None
    assert hold.can_remember is False


@pytest.mark.parametrize(
    "command",
    [
        "git config core.pager 'git push -f origin main'",
        "git config core.editor 'git push -f origin main'",
        "git config sequence.editor 'git push -f origin main'",
        "git config core.sshCommand 'git push -f origin main'",
        "git config diff.external 'git push -f origin main'",
        "git config credential.helper '!git push -f origin main'",
        "git config core.fsmonitor 'git push -f origin main'",
        "git config gpg.program 'git push -f origin main'",
    ],
)
def test_a_git_config_write_whose_value_runs_a_push_is_held(command: str) -> None:
    """Git runs these values later, from a plain log, fetch, commit or rebase."""
    hold = git_hold(command)

    assert hold is not None
    assert hold.can_remember is False


def test_a_git_config_call_whose_pager_runs_a_push_is_held() -> None:
    hold = git_hold("git -c core.pager='git push -f origin main' config --list")

    assert hold is not None
    assert hold.can_remember is False


@pytest.mark.parametrize(
    ("command", "powershell"),
    [
        ("git push origin feat:ma?n", False),
        ("git push origin HEAD:mai[n]", False),
        ("git push --force-with-lease origin feat:ma?n", False),
        ("git push -? origin feat", False),
        ("git --config-e?v=remote.origin.mirror=MIRROR push origin feat", False),
        ("git --config-en[v]=remote.origin.mirror=MIRROR push origin feat", False),
        ("git --c* push origin feat", False),
        ("git -C dir? push origin feat", False),
        ("git [p]ush --force origin main", False),
        ("git pus? --force origin main", False),
        ("gi[t] push --force origin main", False),
        ("/usr/bin/gi[t] push --force origin main", False),
        ("git -C repo [p]ush origin main", False),
        ("git p* origin main", False),
        ("gi? [p]ush origin main", False),
        ("GI[T] [P]USH --force origin main", False),
        ("git [p]ush --force origin main", True),
        ("git [[:lower:]]ush origin main", False),
        ("git [[:punct:]p]ush --force origin main", False),
        ("git [[:space:]p]ush --force origin main", False),
        ("git [[:graph:]]ush --force origin main", False),
        ("git [[:unknown:]p]ush --force origin main", False),
        ("git [^[:ideogram:]]ush --force origin main", False),
        ("git [^[:upper:]]ush --force origin main", False),
        ("git [[.p.]]ush --force origin main", False),
        ("git [[=p=]]ush --force origin main", False),
        ("git [[=p=]x]ush --force origin main", False),
        ("git [x[.p.]]ush --force origin main", False),
        ("git [[...]p]ush --force origin main", False),
        ("git [[===]p]ush --force origin main", False),
        ("git [[.].]p]ush --force origin main", False),
        ("git [[=]=]p]ush --force origin main", False),
        ("git [![.a.]]ush --force origin main", False),
        ("git [^[.a.]]ush --force origin main", False),
        ("git [![=a=]]ush --force origin main", False),
        ("git [![...]]ush --force origin main", False),
        ("git [![.].]]ush --force origin main", False),
        ("git [![:bogus:]]ush --force origin main", False),
        ("git [!A-Z]ush --force origin main", False),
        ("git [![:upper:]]ush --force origin main", False),
        ("git [^A-Z]ush --force origin main", False),
        ("git [!]a]ush --force origin main", False),
        ("git [[:punct:]]p [p]ush origin main", False),
        ("git [[:graph:]]p [p]ush origin main", False),
        ("git ???? --force origin main", False),
        ("git * --force origin main", False),
        ("command git * --force origin main", False),
        ("env git * --force origin main", False),
        ("sudo git * --force origin main", False),
        ("HUSKY=0 command git * -m wip", False),
        ("HUSKY=0 env git * -m wip", False),
        ("HUSKY=0 sudo git * -m wip", False),
        ("command * push --force origin main", False),
        ("env * push --force origin main", False),
        ("??? push --force origin main", False),
        ("xargs ??? push origin main", False),
        ("command ??? push origin main", False),
        ("env ??? push origin main", False),
        ("sudo ??? push origin main", False),
        ("xargs git ???? origin main", False),
        ("command gi[t] push --force origin main", False),
        ("command git [p]ush --force origin main", False),
        ("env FOO=1 gi[t] push --force origin main", False),
        ("env git [p]ush --force origin main", False),
        ("env bash -c 'git [p]ush --force origin main'", False),
        ("xargs env -S 'git [p]ush --force origin main'", False),
        ("sudo --user root env -S 'git [p]ush --force origin main'", False),
        ("find . -name sh -exec bash -c 'git [p]ush --force origin main' \\;", False),
        ("find . -name eval -exec sh -c 'git [p]ush --force origin main' \\;", False),
        ("xargs git -c include.path=x.cfg p -f origin main", False),
        ("sudo --user root git -c include.path=x.cfg p -f origin main", False),
        ("sudo gi[t] push --force origin main", False),
        ("sudo git [p]ush --force origin main", False),
        ("sudo --user root git [p]ush --force origin main", False),
        ("xargs git [p]ush --force origin main", False),
        ("echo gi[t] push", False),
        ("if true; then gi[t] push --force origin main; fi", False),
        ("{ gi[t] push --force origin main; }", False),
        ("! gi[t] push --force origin main", False),
        ("exec git [p]ush --force origin main", False),
        ("nohup git [p]ush --force origin main", False),
        ("timeout 10 git [p]ush --force origin main", False),
        ("time git [p]ush --force origin main", False),
        ("bash -c 'git [p]ush --force origin main'", False),
        ("bash -c -- 'git [p]ush --force origin main'", False),
        ("bash -o errexit -c 'git [p]ush --force origin main'", False),
        ("bash -O extglob -c 'git [p]ush --force origin main'", False),
        ("sh -c 'gi[t] push --force origin main'", False),
        ("eval 'git [p]ush --force origin main'", False),
        ("eval -- 'git [p]ush --force origin main'", False),
        ("eval eval eval eval git [p]ush --force origin main", False),
        (
            r"""bash -c 'bash -c "bash -c \"bash -c \\\"git [p]ush --force origin main\\\"\""'""",
            False,
        ),
        (
            r"""find . -maxdepth 0 -exec sh -c 'true' \; -exec sh -c 'eval "gi""t pu""sh --force origin main"' \;""",
            False,
        ),
        (
            r"find . -maxdepth 0 -exec sh -c 'true' \; -exec sh -c 'git [p]ush --force origin main' \;",
            False,
        ),
        (
            r"""find . -maxdepth 0 -exec eval 'true' + -exec sh -c 'bash -c "gi[t] [p]ush"' \;""",
            False,
        ),
        (r'eval echo \; "gi[t] [p]ush --force origin main"', False),
        ('eval echo + "&&" "gi[t] [p]ush --force origin main"', False),
        ("gi[t] \\\n  push --force origin main", False),
        ("gi[t] -C 'my repo' push --force origin main", False),
        ('gi[t] -C "my repo" push --force origin main', False),
        ("echo '<<' && gi[t] push --force origin main", False),
        ("cat <<< hi && gi[t] push --force origin main", False),
        ("cat <<EOF\nhi\nEOF\ngi[t] push --force origin main", False),
        ("bash --rcfile /dev/null -c 'git [p]ush --force origin main'", False),
        ("bash --init-file /dev/null -c 'git [p]ush --force origin main'", False),
        ("env -S 'git [p]ush --force origin main'", False),
        ("env --split-string='git [p]ush --force origin main'", False),
        ("env -S 'git' [p]ush --force origin main", False),
        ("env -S 'git -C' 'my repo' [p]ush --force origin main", False),
        ("env --split-string='git' [p]ush --force origin main", False),
        ("env -iS 'git [p]ush --force origin main'", False),
        ("env -S'git [p]ush --force origin main'", False),
        ('bash -c "git [p]\\\nush --force origin main"', False),
        ("doas git [p]ush --force origin main", False),
        ("fish -c 'git [p]ush --force origin main'", False),
        ("gi[t] status && bash -c 'git [p]ush --force origin main'", False),
        ("gi[t] status && eval 'git [p]ush --force origin main'", False),
        ("gi[t] -C 'a;b' push --force origin main", False),
        ("gi[t] -C 'a(b)' push --force origin main", False),
        ("2>/dev/null gi[t] push --force origin main", False),
        ("gi[t] 2>/dev/null push --force origin main", False),
        ("gi[t] >out.txt push --force origin main", False),
        ("bash <<'EOF'\ngit [p]ush --force origin main\nEOF", False),
        ("bash <<'EOF'\ngi[t] push --force origin main\nEOF", False),
        ("gi[t] status && bash <<'EOF'\ngit [p]ush --force origin main\nEOF", False),
        ("git -? repo [p]ush origin main", False),
        ("git ?C repo [p]ush origin main", False),
        ("git [-]C repo [p]ush origin main", False),
        ("git ?p [p]ush origin main", False),
        ("git [-]p [p]ush origin main", False),
        ("git ?-no-pager [p]ush origin main", False),
        ("git -? commit [p]ush origin main", False),
        ("git --git-di? .git [p]ush origin main", False),
        ("gi[t] -? repo push origin main", False),
        ("gi[t] -c alias.p=push p -f origin main", False),
        ("gi[t] -c include.path=x.cfg p -f origin main", False),
        ("gi[t] config remote.origin.mirror true", False),
        ("git [c]onfig remote.origin.mirror true", False),
        ("gi[t] -? repo config remote.origin.mirror true", False),
        ("git -? repo [c]onfig remote.origin.mirror true", False),
        ("git [r]ebase -x 'git push -f origin main' --no-verify HEAD~3", False),
        ("sudo git rebase -x 'git push -f' --no-verify HEAD~3", False),
        ("git push origin 'feat:ma?n'", False),
        ("git push origin feat:ma?n", True),
    ],
)
def test_a_push_with_a_glob_character_in_a_refspec_or_option_is_held(
    command: str, powershell: bool
) -> None:
    hold = git_hold(command, powershell=powershell)

    assert hold is not None
    assert hold.kind == "risky_push"
    assert hold.can_remember is False


@pytest.mark.parametrize(
    "command",
    [
        "git push -o 'msg=[ci skip]' origin feat",
        "git push --push-option='key=a?b' origin feat",
        "git -C 'dir[1]' push origin feat",
        "git [l]og",
        "git [!A-Z]og",
        "ls *",
        "cat a?b",
        "git status *.py",
        "git log -- *.py",
        "git 'pus?'",
        "git '[p]ush'",
        "gi[t] status",
        "grep -n 'push' *.py",
        "grep -rn git *",
        "env FOO=1 grep -rn git *",
        "sudo ls git *",
        "rg git *",
        "ls git *",
        "grep -n git -- *",
        "echo git *",
        "cp dir/git *",
        r"find . -maxdepth 0 -exec sh -c 'true' \; -exec sh -c 'echo hi' \;",
        "git log -S eval -S eval -S eval -S eval -- file.py",
        "git log --grep eval -- eval eval eval x",
        "git grep -n 'bash -c' -- file.py",
        "python3 - <<'EOF'\nx = 2 * 3 * 4\nEOF",
        "cat <<'EOF' > query.sql\nSELECT * FROM a JOIN b -- *\nEOF",
        "ls * * \\\n  -la",
        "git diff * * \\\n  --stat",
        "git diff * && cat <<'EOF' > note.txt\nhi\nEOF",
    ],
)
def test_a_quoted_push_option_with_glob_characters_is_not_held(command: str) -> None:
    assert git_hold(command) is None


@pytest.mark.parametrize(
    "command",
    [
        "git commit --no-verif? -m wip",
        "git commit --no-verif[y] -m wip",
        "git commit -? -m wip",
        "git commit -?m wip",
        "git commit -a?m wip",
        "git commit ?n -m wip",
        "git commit ?sn -m wip",
        "git commit ?nmwip",
        "git commit [^a]n -m wip",
        "git commit [^a]-no-verify -m wip",
        "git commit ?-no-verify -m wip",
        "git commit [-]-no-verify -m wip",
        "git commit [-a]n -m wip",
        "git commit *verify -m wip",
        "git merge --no-verif? feat",
        "git am -? fix.patch",
        "git am ?un fix.patch",
        "git --c* commit -m wip",
        "gi[t] commit --no-verify -m wip",
        "gi[t] commit -m 'hello world' --no-verify",
        'gi[t] commit -m "hello world" -n',
        "gi[t] commit -m 'fix(core): thing' --no-verify",
        'gi[t] commit -m "fix(core): thing" -n',
        "gi[t] commit -m 'a | b' --no-verify",
        "gi[t] commit -m $'don\\'t skip' --no-verify",
        "gi[t] status && bash -c 'NV=--no-verify; git commit \"$NV\" -m wip'",
        "gi[t] status && bash -c 'echo hi; git commit -? -m wip'",
        "cat <<< hi && gi[t] commit --no-verify -m wip",
        "cat <<EOF\nhi\nEOF\ngi[t] commit --no-verify -m wip",
        "bash <<'EOF'\ngi[t] commit --no-verify -m wip\nEOF",
        "gi[t] commit --no-verif? -m wip",
        "gi[t] commit -? -m wip",
        "gi[t] commit ?n -m wip",
        "gi[t] --c* commit -m wip",
        "bash -c 'gi[t] commit --no-verif? -m wip'",
        "bash --rcfile /dev/null -c 'git comm[i]t -n -m wip'",
        "env -S 'git comm[i]t -n -m wip'",
        "env -S 'git' comm[i]t -n -m wip",
        "env -S 'git -C' 'my repo' comm[i]t -n -m wip",
        "env -S 'git commit' -? -m wip",
        "env -iS 'git comm[i]t -n -m wip'",
        "gi[t] 2>/dev/null commit --no-verify -m wip",
        "exec git comm[i]t $FLAGS -m wip",
        "setsid git comm[i]t $FLAGS -m wip",
        'bash -c "git commit --no-\\\nverify -m wip"',
        "doas git comm[i]t -n -m wip",
        "git -? repo comm[i]t -n -m wip",
        "git ?C repo comm[i]t -n -m wip",
        "HUSKY=0 git comm[i]t -m wip",
        "LEFTHOOK=0 git comm[i]t -m wip",
        "HUSKY_SKIP_HOOKS=1 git comm[i]t -m wip",
        "env HUSKY=0 git comm[i]t -m wip",
        "HUSKY=0 gi[t] commit -m wip",
        "bash -c 'HUSKY=0 git comm[i]t -m wip'",
        "git comm[i]t $FLAGS -m wip",
        'NV=--no-verify; git comm[i]t "$NV" -m wip',
        "env git comm[i]t $FLAGS -m wip",
        'NV=--no-verify; env git comm[i]t "$NV" -m wip',
        "command git comm[i]t $FLAGS -m wip",
        "sudo git comm[i]t $FLAGS -m wip",
        "gi[t] commit $FLAGS -m wip",
        "git comm[i]t -n -m wip",
        "bash -c 'git commit --no-verif? -m wip'",
        "xargs git commit -? -m wip",
        "sudo --user root git commit -? -m wip",
        "xargs git commit ?n -m wip",
        "xargs git --c* commit -m wip",
        "xargs env -S 'git comm[i]t -n -m wip'",
        "xargs git comm[i]t $FLAGS -m wip",
        "xargs ??? commit $FLAGS -m wip",
        "command ??? commit $FLAGS -m wip",
        "env ??? commit $FLAGS -m wip",
        "??? commit $FLAGS -m wip",
        "git commit [[:punct:]]n -m wip",
        "git commit [[:graph:]]n -m wip",
        "git commit [[:punct:]]-no-verify -m wip",
        "git commit [[===]-]n -m wip",
        "git commit [!]a]n -m wip",
        "git commit [!A-Z]n -m wip",
        'eval echo ";" "git comm[i]t -n -m wip"',
        'eval echo + "&&" "git commit -? -m wip"',
        "git comm[[:unknown:]i]t -n -m wip",
        "git merge *verify feat",
        "git merge -m *verify --no-verif? feat",
    ],
)
def test_a_hook_running_call_with_an_unquoted_option_glob_is_held(command: str) -> None:
    hold = git_hold(command)

    assert hold is not None
    assert hold.kind == "skipped_hooks"
    assert hold.can_remember is False


@pytest.mark.parametrize(
    "command",
    [
        "git commit -m fix src/*.py",
        "git commit -m fix *.py",
        "git commit -m what?",
        "git commit -mwhat?",
        "git commit -m[WIP]",
        "git commit -amwhat?",
        "git commit -u?",
        "git commit --message=what?",
        "git merge -m *verify feat",
        "git merge -mwhat? feat",
        "git merge -F ?-no-verify feat",
        "git merge --message *verify feat",
        "git merge --file ?-no-verify feat",
        "git merge ?n feat",
        "git commit -- -?",
        "git commit -- ?n",
        "git comm[i]t -m wip",
        "gi[t] commit -m 'foo bar --no-verify baz'",
        "gi[t] commit -m 'costs $5'",
        "gi[t] -? -C",
        "gi[t] -? -v",
        "gi[t] commit -e -m wip",
        "gi[t] add -e foo.py",
        "gi[t] status edit",
        "gi[t] checkout alias.foo bar",
    ],
)
def test_a_non_option_glob_on_commit_is_not_held(command: str) -> None:
    assert git_hold(command) is None


@pytest.mark.parametrize(
    ("command", "kind", "can_remember"),
    [
        ("git push --no-verify origin feat:ma?n", "risky_push", False),
        ("git push --no-verify -o 'msg=[ci skip]' origin feat", "skipped_hooks", True),
        ('git commit --no-verify -m "what?"', "skipped_hooks", True),
        ("git commit --no-verify -m what?", "skipped_hooks", True),
        ("git commit --no-verify -mwhat?", "skipped_hooks", True),
    ],
)
def test_glob_and_skipped_hooks_hold_precedence(
    command: str, kind: str, can_remember: bool
) -> None:
    hold = git_hold(command)

    assert hold is not None
    assert hold.kind == kind
    assert hold.can_remember is can_remember


@pytest.mark.asyncio
async def test_the_resolver_reads_a_powershell_push_as_powershell(
    tmp_path: Path,
) -> None:
    orchestrator = FakeConfigOrchestrator(build_test_vibe_config())
    store = PermissionStore()
    manager = ToolManager(
        lambda: orchestrator.config,
        defer_mcp=True,
        cwd=tmp_path,
        harness_files=HarnessFilesManager().for_session(tmp_path),
        permission_getter=store.get_tool_permission,
    )
    resolver = UnifiedPermissionResolver(
        manager, store, orchestrator, command_environment="powershell"
    )

    outcome = await resolver.resolve(
        "file_system.bash", {"command": "git pu`sh -f origin main"}
    )

    assert outcome.git_hold is not None
    assert outcome.git_hold.can_remember is False


def _within_cpu_budget[T](scan: Callable[[str], T], text: str, *, seconds: float) -> T:
    # A busy CI worker can pause the test thread without making the scan slower.
    started = time.thread_time()
    result = scan(text)
    elapsed = time.thread_time() - started
    assert elapsed < seconds
    return result


@pytest.fixture
def nested_scans(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    scanned: list[str] = []
    scan = _git_hold._nested_script_hold

    def record(script: str, *, depth: int) -> _git_hold.GitHold | None:
        scanned.append(script)
        return scan(script, depth=depth)

    monkeypatch.setattr(_git_hold, "_nested_script_hold", record)
    return scanned


@pytest.mark.parametrize("separator", ["\n", " "])
def test_long_prose_heredoc_mentioning_git_and_commit_is_fast(
    separator: str, nested_scans: list[str]
) -> None:
    sentence = "I am writing notes about git and how we commit changes."
    prose = separator.join([sentence] * 950)
    command = f"cat > notes.md <<'EOF'\n{prose}\nEOF"

    assert _within_cpu_budget(git_hold, command, seconds=2.0) is None
    assert not nested_scans


@pytest.mark.parametrize(
    ("command", "kind", "reason"),
    [
        (
            f"cat > notes.md <<EOF\n{body}\nEOF",
            "skipped_hooks",
            "This command cannot be read, and it may skip the repo's hooks; "
            "such commands are always asked about.",
        )
        for body in ("$(git commit --no-verify)", "`git commit --no-verify`")
    ]
    + [
        (
            f"{owner}\ngit config edit\nEOF",
            "risky_push",
            "This command cannot be read, and it may push with git; "
            "such pushes are always asked about.",
        )
        for owner in ("cat > notes.md <<'EOF'", "bash <<EOF", "sh <<EOF", "eval <<EOF")
    ],
)
def test_heredoc_still_holds_expansions_and_git_config_edits(
    command: str, kind: str, reason: str
) -> None:
    hold = git_hold(command)

    assert hold is not None
    assert (hold.kind, hold.reason, hold.can_remember) == (kind, reason, False)


def test_scans_stdin_for_a_command_outside_the_known_runners(
    nested_scans: list[str],
) -> None:
    # A plain shell body has no hold, so observe whether the classifier scanned it.
    body = "echo hello\n"

    assert git_hold(f"at now <<'EOF'\n{body}EOF") is None
    assert body in nested_scans


@pytest.mark.parametrize("nested_eval", [False, True], ids=["shell", "eval"])
def test_asks_each_time_when_a_heredoc_exceeds_the_scan_depth(
    nested_eval: bool,
) -> None:
    if nested_eval:
        command = "cat > notes.md <<'EOF'\neval eval eval echo hello\nEOF"
    else:
        command = "cat > notes.md <<'EOF'\nplain prose\nEOF"
        for _ in range(3):
            command = f"bash -c {shlex.quote(command)}"

    hold = git_hold(command)

    assert hold is not None
    assert hold.kind == "risky_push"
    assert hold.reason == (
        "This command cannot be read, and it may push with git; such pushes "
        "are always asked about."
    )
    assert hold.can_remember is False


@pytest.mark.parametrize("separator", ["\n", " "])
def test_mentions_skipped_hooks_is_linear_on_long_prose(separator: str) -> None:
    sentence = "I am writing notes about git and how we commit changes."
    prose = separator.join([sentence] * 950)

    assert not _within_cpu_budget(_mentions_skipped_hooks, prose, seconds=0.5)


@pytest.mark.parametrize(
    "command",
    [
        "gh pr create --title x --body \"$(cat <<'EOF'\n"
        "## Summary\n"
        "Speeds up git diff; see the commit history.\n\n"
        "## Test plan\n"
        "- `uv run pytest -n auto tests/`\n"
        "EOF\n"
        ')"',
        "gh pr create --title x --body \"$(cat <<'EOF'\n"
        "## Summary\n"
        "Don't skip git diff; see the commit history.\n\n"
        "## Test plan\n"
        "- `uv run pytest -n auto tests/`\n"
        "That's all!\n"
        "EOF\n"
        ')"',
        "cat > notes.md <<'EOF'\n"
        "Don't forget git commit docs.\n"
        "Run pytest -n auto.\n"
        "It's fast!\n"
        "EOF",
        'export PATH="$HOME/.local/bin:$PATH" && '
        'git commit -m "Fix bug\n\nVerified with uv run pytest -n auto"',
        "gh pr create --title x --body '## Summary\n"
        "Speeds up git diff; see the commit history.\n\n"
        "## Test plan\n"
        "- `uv run pytest -n auto tests/`'",
        "gh pr create --title x --body \"Summary:\ngit commit doesn't skip hooks.\nIt's tested with pytest -n auto\"",
        'gh issue comment 123 --body "See git commit abc123\nRun pytest -n auto to verify"',
        "gh pr create --title x --body \"$(cat <<'EOF'\n"
        "## Summary\n"
        "Fixes a << b in git diff; see commit history.\n\n"
        "## Test plan\n"
        "- `uv run pytest -n auto tests/`\n"
        "EOF\n"
        ')"',
        'export PATH="$HOME/.local/bin:$PATH" && '
        "gh pr create --title x --body \"$(cat <<'EOF'\n"
        "## Summary\n"
        "Speeds up git diff; see the commit history.\n\n"
        "## Test plan\n"
        "- `uv run pytest -n auto tests/`\n"
        "EOF\n"
        ')"',
        'export PATH="$HOME/.local/bin:$PATH" && git commit -m x && rg -n foo',
        "# don't\n"
        'export PATH="$HOME/.local/bin:$PATH" && git commit -m x && rg -n foo',
        'export PATH="$HOME/.local/bin:$PATH" && git commit -m wip 2>&1 && rg -n foo',
        'export PATH="$HOME/.local/bin:$PATH" && git commit -m wip & rg -n foo',
        'export PATH="$HOME/.local/bin:$PATH" && git commit -m wip |& rg -n foo',
    ],
)
def test_short_n_flag_in_another_command_or_line_is_not_held(command: str) -> None:
    assert git_hold(command) is None


@pytest.mark.parametrize(
    "command",
    [
        'export PATH="$HOME/.local/bin:$PATH" && git commit -m x -n',
        'export PATH="$HOME/.local/bin:$PATH" && git commit -m "a;b" -n',
        "git rebase -x 'git commit -m \"a;b\" -n' HEAD~1",
        "git rebase -x 'git commit -m \"a\nb\" -n' HEAD~1",
        "git rebase -x \"git commit -m 'a\nb' -n\" HEAD~1",
        "git rebase --exec='git commit -m \"a\nb\" -n' HEAD~1",
        "git rebase -x'git commit -m \"a\nb\" -n' HEAD~1",
        "git rebase -x \"git commit -m wip $(cat <<'EOF'\n--no-verify\nEOF\n)\" HEAD~1",
        "git rebase -x \"echo 'git commit -F - <<true'\ngit commit -m wip --no-verify\ntrue\n\" HEAD~1",
        "# don't\ngit rebase -x \"git commit -m 'a;b' -n\" HEAD~1",
        "git submodule foreach 'git commit -m \"a;b\" -n'",
        "git submodule foreach 'git commit -m \"a\nb\" -n'",
        "PAGER='git commit -m \"a;b\" -n' git log",
        "PAGER='git commit -m wip 2>&1 -n' git log",
        "PAGER='git commit -m wip &>/dev/null -n' git log",
        "PAGER='git commit -m wip >|/tmp/x -n' git log",
        "PAGER='git commit -m wip <&0 -n' git log",
        'PAGER=\'git commit -m "$(echo "a;b")" -n\' git log',
        "PAGER='git commit -m $(echo a; echo b) -n' git log",
        "PAGER='git commit -m $((1&2)) -n' git log",
        "PAGER='git commit -m ${X:-a;b} -n' git log",
        "PAGER='G=git; $G commit -m $(echo a; echo b) -n' git log",
        "PAGER='G=git; $G commit -m $((1&2)) -n' git log",
        "PAGER='git com\"mit\" -n' git log",
        'PAGER=\'git com"mit" -m "a\nb" -n\' git log',
        "PAGER='git commit --no-\"verify\"' git log",
        'git rebase -x \'git com"mit" -m "a\nb" -n\' HEAD~1',
        'git rebase -x \'g"it" commit -m "a\nb" -n\' HEAD~1',
        "git rebase -x 'git merge --no-\"verify\"' HEAD~1",
        "PAGER='G=git; $G commit -n -m x' git log",
        "git rebase -x 'G=git; $G commit -n -m x' HEAD~1",
        "EDITOR='git commit -m \"a;b\" -n' git tag -a v1",
        "EDITOR='git commit -m \"a\nb\" -n' git tag -a v1",
        "git -c core.pager='git commit -m \"a;b\" -n' log",
        "git -c core.pager='git commit -m \"a\nb\" -n' log",
        "git -c core.pager=\"git commit -m wip $(cat <<'EOF'\n--no-verify\nEOF\n)\" log",
        "export PATH=\"$HOME/bin:$PATH\" && xargs git commit -m wip <<'EOF'\n--no-verify\nEOF",
        'python3 -c \'import os; os.system("git commit -m \\"a;b\\" -n")\'',
        "cat <<'EOF' | sh\ngit commit -m \"a;b\" -n\nEOF",
        "cat <<'EOF' | sh\ngit commit -m \"a\nb\" -n\nEOF",
    ],
)
def test_redirected_or_nested_git_commit_with_quoted_separator_and_short_n_is_held(
    command: str,
) -> None:
    hold = git_hold(command)

    assert hold is not None
    assert hold.kind == "skipped_hooks"
    assert hold.can_remember is False


def test_heredoc_full_of_git_commands_is_fast() -> None:
    body = "\n".join(["git commit -m 'update docs' && git push origin feature"] * 500)
    command = f"cat > x.sh <<'EOF'\n{body}\nEOF"

    hold = _within_cpu_budget(git_hold, command, seconds=1.0)

    assert hold is not None
    assert hold.kind == "risky_push"
    assert hold.can_remember is False
    assert hold.reason == (
        "This command cannot be read, and it may push with git; such pushes "
        "are always asked about."
    )


def test_assigned_value_with_inner_quotes_push_is_still_held() -> None:
    hold = git_hold("PAGER='git pu\"sh\" -f origin main' git log")

    assert hold is not None
    assert hold.kind == "risky_push"
    assert hold.can_remember is False


@pytest.mark.parametrize(
    ("command", "kind", "can_remember"),
    [
        ("git push -`-% --repo # -f origin main", "risky_push", False),
        ("git commit -`-% -m # --no-verify", "skipped_hooks", True),
        ("git commit '--%' -m 'a --no-verify b' # `", "skipped_hooks", True),
        ("git commit '--%' -m 'a --no-verify b' # foo", "skipped_hooks", True),
    ],
)
def test_powershell_quoted_or_escaped_stop_parsing_still_holds(
    command: str, kind: str, can_remember: bool
) -> None:
    hold = git_hold(command, powershell=True)

    assert hold is not None
    assert hold.kind == kind
    assert hold.can_remember is can_remember


@pytest.mark.parametrize(
    "command",
    ['git commit -m "fix 100% of --no-verify bugs"', 'git log --format="%h %s"'],
)
def test_powershell_benign_percent_is_not_held(command: str) -> None:
    assert git_hold(command, powershell=True) is None


@pytest.mark.parametrize(
    ("command", "powershell"),
    [
        ("git cherry-pick $SHA", False),
        ('git cherry-pick "$SHA"', False),
        ("git revert $SHA", False),
        ('git revert "$SHA"', False),
        ("git cherry-pick -*", False),
        ("git revert -*", False),
        ("env git cherry-pick -*", False),
        ("git cherry-pick $sha", True),
        ("git revert $sha", True),
        ("git cherry-pick @args", True),
        ("git revert @args", True),
    ],
)
def test_cherry_pick_and_revert_expansions_are_not_held(
    command: str, powershell: bool
) -> None:
    assert git_hold(command, powershell=powershell) is None


@pytest.mark.parametrize(
    ("command", "can_remember"),
    [
        ("HUSKY=0 git cherry-pick $SHA", True),
        ("LEFTHOOK=0 git revert $SHA", True),
        ("git -c* cherry-pick HEAD", False),
        ("env git -c* cherry-pick HEAD", False),
    ],
)
def test_husky_or_global_option_glob_on_cherry_pick_and_revert_is_still_held(
    command: str, can_remember: bool
) -> None:
    hold = git_hold(command)

    assert hold is not None
    assert hold.kind == "skipped_hooks"
    assert hold.can_remember is can_remember


@pytest.mark.parametrize(
    "command",
    [
        'git commit -m"$(cat msg.txt)"',
        'git commit --message="$(cat msg.txt)"',
        'git commit "-m$(cat msg.txt)"',
        'git commit "--message=$(cat msg.txt)"',
        'git commit -am"$(cat msg.txt)"',
        'git commit -F"$(cat f.txt)"',
        'git commit --file="$(cat f.txt)"',
        'git merge --message="$(cat msg.txt)"',
        'git am -p"$(cat p.txt)"',
        'V="$(cat msg.txt)"; git commit -m"$V"',
        'V="$(cat msg.txt)"; git commit --message="$V"',
    ],
)
def test_attached_option_value_substitution_is_not_held(command: str) -> None:
    assert git_hold(command) is None


@pytest.mark.parametrize(
    ("command", "can_remember"),
    [
        ('git commit -a"$(cat flag.txt)"', False),
        ('git commit --no-"$(cat flag.txt)"', False),
        ('git commit --"$(cat flag.txt)"', False),
        ('git commit -"$(cat flag.txt)"', False),
        ('git commit -anm"$(cat msg.txt)"', False),
        ('git commit --no-verify="$(cat x)"', False),
        ('git commit -n -m"$(cat msg.txt)"', True),
        (
            'git commit --no-verify"$(git rev-parse --verify -q nonexistent)" -m wip',
            False,
        ),
        ('git commit --no-verify"$UNSET" -m wip', False),
        ('git commit -m"$UNSET" --no-verify', True),
        ('git am -k"$(cat f.txt)"', False),
        ('git merge --no-"$(cat f)" origin/main', False),
    ],
)
def test_option_head_substitution_that_can_skip_hooks_is_still_held(
    command: str, can_remember: bool
) -> None:
    hold = git_hold(command)

    assert hold is not None
    assert hold.kind == "skipped_hooks"
    assert hold.can_remember is can_remember
