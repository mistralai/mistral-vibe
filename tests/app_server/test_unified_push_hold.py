"""Git pushes that change what other people pull are held for the user.

The resolver reads each shell call the way the shell will run it and reports a
risky push on the outcome, so the Runtime asks about it whatever the classifier
or an allowlist entry says.
"""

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

from vibe.app_server._git_push_hold import push_hold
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

    assert outcome.push_hold is not None
    assert outcome.push_hold.can_remember is False
    assert "cannot be read" in outcome.push_hold.reason


@pytest.mark.asyncio
async def test_a_lease_push_to_a_feature_branch_is_held_but_memorable(
    tmp_path: Path,
) -> None:
    resolver = _resolver(tmp_path)

    outcome = await resolver.resolve(
        "process.start",
        {"command": "git push --force-with-lease origin feature:feature"},
    )

    assert outcome.push_hold is not None
    assert outcome.push_hold.can_remember is True
    assert "feature" in outcome.push_hold.reason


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

    assert outcome.push_hold is not None


@pytest.mark.asyncio
async def test_a_plain_feature_branch_push_is_not_held(tmp_path: Path) -> None:
    resolver = _resolver(tmp_path)

    outcome = await resolver.resolve(
        "file_system.bash", {"command": "git push origin feature"}
    )

    assert outcome.push_hold is None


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
    assert outcome.push_hold is not None
    assert outcome.push_hold.can_remember is False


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
    hold = push_hold(command)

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
    ],
)
def test_a_push_that_rewrites_or_targets_a_protected_branch_is_held(
    command: str,
) -> None:
    assert push_hold(command) is not None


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
    hold = push_hold(command)

    assert hold is not None
    assert hold.can_remember is False


@pytest.mark.parametrize("command", ["bash -c 'GIT Push -f'", "eval 'git PUSH'"])
def test_a_line_mentioning_a_push_in_another_case_is_held_as_unreadable(
    command: str,
) -> None:
    hold = push_hold(command)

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
    ],
)
def test_an_ordinary_feature_branch_push_is_not_held(command: str) -> None:
    assert push_hold(command) is None


@pytest.mark.parametrize(
    "command",
    [
        "echo git push -f",
        "echo 'remember to git push'",
        "bash -c 'git push origin feat'",
        "timeout 60 git push origin feat",
        "git log --grep push",
        "printf '%s\\n' git push",
    ],
)
def test_a_line_that_only_mentions_a_push_is_held_as_unreadable(command: str) -> None:
    """Only a command that is itself ``git push`` is read; reading every wrapper
    and runner left a way around the hold each time, so a harmless mention asks.
    """
    hold = push_hold(command)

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
    hold = push_hold(command)

    assert hold is not None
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
    hold = push_hold(command)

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
    hold = push_hold(command)

    assert hold is not None
    assert hold.can_remember is False


def test_a_shortened_harmless_push_option_is_not_held() -> None:
    assert push_hold("git push --verb --set-up origin feat") is None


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
    hold = push_hold(command)

    assert hold is not None
    assert hold.can_remember is False


@pytest.mark.parametrize(
    "command", ['git push origin "$BRANCH"', 'git push -u origin "${BRANCH}"']
)
def test_a_push_to_a_quoted_variable_branch_is_held_but_memorable(command: str) -> None:
    hold = push_hold(command)

    assert hold is not None
    assert hold.can_remember is True


@pytest.mark.parametrize(
    "command",
    [
        "git push origin $'main'",
        "git push origin {main,x}",
        "git push origin {x,release/{1,2}}",
        "git push origin $'HEAD:heads/main'",
    ],
)
def test_a_quoted_or_brace_spelled_protected_branch_is_named(command: str) -> None:
    hold = push_hold(command)

    assert hold is not None
    assert "main" in hold.reason or "release/" in hold.reason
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
    hold = push_hold(command)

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
    assert push_hold(command) is None


@pytest.mark.parametrize(
    "command", ["bash -c 'git pu''sh origin feat'", "eval 'git pu''sh -f'"]
)
def test_a_push_spelled_across_quotes_is_held_as_unreadable(command: str) -> None:
    hold = push_hold(command)

    assert hold is not None
    assert "cannot be read" in hold.reason


@pytest.mark.parametrize(
    "command", ["git pu`sh -f origin main", "git ('pu'+'sh') -f origin main"]
)
def test_a_powershell_push_spelled_with_escapes_is_held(command: str) -> None:
    hold = push_hold(command, powershell=True)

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
    hold = push_hold(command)

    assert hold is not None
    assert "cannot be read" in hold.reason
    assert hold.can_remember is False


@pytest.mark.parametrize(
    "command", ["G=git; $G push -f origin main", "$(which git) push -f origin main"]
)
def test_a_program_named_at_run_time_with_a_push_word_is_held_as_unreadable(
    command: str,
) -> None:
    hold = push_hold(command)

    assert hold is not None
    assert "cannot be read" in hold.reason
    assert hold.can_remember is False


@pytest.mark.parametrize("command", ["$G status", "$EDITOR notes.txt", "git status"])
def test_a_program_named_at_run_time_without_a_push_word_is_not_held(
    command: str,
) -> None:
    assert push_hold(command) is None


@pytest.mark.parametrize(
    "command",
    [
        "$s='push'; git $s -f origin main",
        "git @a",
        "git -C $repo push origin feat",
        "git push origin @refs",
        "git push origin $branch",
    ],
)
def test_a_powershell_git_line_with_a_variable_or_splat_is_held(command: str) -> None:
    hold = push_hold(command, powershell=True)

    assert hold is not None
    assert hold.can_remember is False


@pytest.mark.parametrize(
    "command", ['git commit -m "mail me@example.com"', "git log $range", "git status"]
)
def test_a_powershell_git_line_whose_subcommand_is_fixed_is_not_held(
    command: str,
) -> None:
    assert push_hold(command, powershell=True) is None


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
    hold = push_hold(command)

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
    hold = push_hold(command)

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
        ("git [[=p=]]ush --force origin main", False),
        ("git [[.p.]]ush --force origin main", False),
        ("git [[=p=]x]ush --force origin main", False),
        ("git [x[.p.]]ush --force origin main", False),
        ("git [![.a.]]ush --force origin main", False),
        ("git [^[.a.]]ush --force origin main", False),
        ("git [![=a=]]ush --force origin main", False),
        ("git [![:bogus:]]ush --force origin main", False),
        ("git [!A-Z]ush --force origin main", False),
        ("git [![:upper:]]ush --force origin main", False),
        ("git [^A-Z]ush --force origin main", False),
        ("git [!]a]ush --force origin main", False),
        ("git ???? --force origin main", False),
        ("git * --force origin main", False),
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
        ("sudo gi[t] push --force origin main", False),
        ("sudo git [p]ush --force origin main", False),
        ("sudo --user root git [p]ush --force origin main", False),
        ("xargs git [p]ush --force origin main", False),
        ("doas git [p]ush --force origin main", False),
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
        ("eval true ';' 'git [p]ush --force origin main'", False),
        ("eval true '+' 'git [p]ush --force origin main'", False),
        ("env eval true ';' 'git [p]ush --force origin main'", False),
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
        ("gi[t] \\\n  push --force origin main", False),
        ("git push origin 'feat:ma?n'", False),
        ("git push origin feat:ma?n", True),
    ],
)
def test_a_push_with_a_glob_character_in_a_refspec_or_option_is_held(
    command: str, powershell: bool
) -> None:
    hold = push_hold(command, powershell=powershell)

    assert hold is not None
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
        "rg git *",
        "ls git *",
        "grep -n git -- *",
        "echo git *",
        "cp dir/git *",
        r"find . -maxdepth 0 -exec sh -c 'true' \; -exec sh -c 'echo hi' \;",
        "python3 - <<'EOF'\nx = 2 * 3 * 4\nEOF",
        "cat <<'EOF' > query.sql\nSELECT * FROM a JOIN b -- *\nEOF",
        "ls * * \\\n  -la",
        "git diff * * \\\n  --stat",
        "git diff * && cat <<'EOF' > note.txt\nhi\nEOF",
    ],
)
def test_a_quoted_push_option_with_glob_characters_is_not_held(command: str) -> None:
    assert push_hold(command) is None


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

    assert outcome.push_hold is not None
    assert outcome.push_hold.can_remember is False
