from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys

from pydantic import ValidationError
import pytest

from vibe.core.tools.base import BaseToolState, ToolPermission
import vibe.core.tools.builtins._shell_command_policy as shell_command_policy
from vibe.core.tools.builtins._shell_command_policy import (
    _COMMAND_POLICIES,
    ONLY_READING_COMMANDS_POSIX,
    READ_ONLY_COMMANDS_POSIX,
    analyze_shell_command_policy,
    has_option_guardrails,
)
from vibe.core.tools.builtins._shell_permission_analysis import (
    analyze_shell_command,
    redirect_writes,
    shell_arguments,
)
import vibe.core.tools.builtins.bash as bash_module
from vibe.core.tools.builtins.bash import (
    Bash,
    BashArgs,
    BashToolConfig,
    CapturedShellResult,
    _builtin_arguments,
    _get_default_denylist,
    _get_default_denylist_standalone,
    default_read_only_commands,
    sudo_password_handoff,
)
from vibe.core.tools.builtins.experimental_bash import (
    BashLogFileArgs,
    BashLogFileConfig,
    BashOutputArgs,
    BashOutputConfig,
    BashSessionsArgs,
    BashSessionsConfig,
    BashStdinArgs,
    ExperimentalBash,
    ExperimentalBashArgs,
    ExperimentalBashResult,
    ExperimentalBashToolConfig,
)
from vibe.core.tools.models import ApprovedRule, PermissionScope
from vibe.core.tools.permissions import (
    PermissionContext,
    PermissionStore,
    RequiredPermission,
)
from vibe.core.utils import is_windows
from vibe.permissions import PathGrantScope, path_grant_pattern


@pytest.fixture
def bash(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config = BashToolConfig()
    return Bash(config_getter=lambda: config, state=BaseToolState())


def _hide_standard_git_installs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ProgramFiles", raising=False)
    monkeypatch.delenv("ProgramFiles(x86)", raising=False)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)


def test_shell_results_keep_a_returncode_alias_for_post_tool_hooks():
    # The verbatim result dump is the `tool_output` payload handed to hooks.
    managed = ExperimentalBashResult(command="x", exit_code=3).model_dump(mode="json")
    assert managed["exit_code"] == 3
    assert managed["returncode"] == 3

    captured = CapturedShellResult(command="x", exit_code=2).model_dump(mode="json")
    assert captured["exit_code"] == 2
    assert captured["returncode"] == 2


def test_managed_shell_returncode_alias_is_zero_while_the_exit_code_is_unknown():
    dumped = ExperimentalBashResult(command="x").model_dump(mode="json")

    assert dumped["exit_code"] is None
    assert dumped["returncode"] == 0


def test_bash_stdin_requires_exactly_one_input_source():
    BashStdinArgs(session_id="s", text="hi")
    BashStdinArgs(session_id="s", control=["ctrl_c"])

    with pytest.raises(ValidationError):
        BashStdinArgs(session_id="s")
    with pytest.raises(ValidationError):
        BashStdinArgs(session_id="s", text="hi", control=["ctrl_c"])


def test_bash_stdin_control_field_rejects_unknown_keys():
    BashStdinArgs(session_id="s", control=["ctrl_c", "enter"])

    with pytest.raises(ValidationError):
        BashStdinArgs.model_validate({"session_id": "s", "control": ["not_a_real_key"]})


def test_bash_byte_limit_models_accept_legacy_max_chars_alias():
    assert (
        BashOutputArgs.model_validate({"session_id": "s", "max_chars": 12}).max_bytes
        == 12
    )
    assert (
        BashSessionsArgs.model_validate({
            "action": "inspect",
            "max_chars": 13,
        }).max_bytes
        == 13
    )
    assert (
        BashLogFileArgs.model_validate({"action": "read", "max_chars": 14}).max_bytes
        == 14
    )


def test_bash_config_models_accept_legacy_max_inline_chars_alias():
    assert (
        ExperimentalBashToolConfig.model_validate({
            "max_inline_chars": 12
        }).max_inline_bytes
        == 12
    )
    assert (
        BashOutputConfig.model_validate({"max_inline_chars": 13}).max_inline_bytes == 13
    )
    assert (
        BashSessionsConfig.model_validate({"max_inline_chars": 14}).max_inline_bytes
        == 14
    )
    assert (
        BashLogFileConfig.model_validate({"max_inline_chars": 15}).max_inline_bytes
        == 15
    )


def test_bash_sessions_schema_distinguishes_kill_from_reset():
    schema = BashSessionsArgs.model_json_schema()

    action_description = schema["properties"]["action"]["description"]
    session_id_description = schema["properties"]["session_id"]["description"]

    assert "terminates exactly that one session" in action_description
    assert "stops every session in this tool family" in action_description
    assert "`kill` affects exactly this one session" in session_id_description


@pytest.mark.parametrize("predicate", ["-exec", "-execdir", "-ok", "-okdir"])
def test_find_execution_predicates_force_ask(predicate: str):
    config = BashToolConfig(permission=ToolPermission.ALWAYS)
    bash_tool = Bash(config_getter=lambda: config, state=BaseToolState())

    permission = bash_tool.resolve_permission(
        BashArgs(command=f"find . {predicate} id \\;")
    )

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ASK
    assert [required.label for required in permission.required_permissions] == [
        f"find . {predicate} id \\;"
    ]


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command",
    [
        r"find -- . -exec id \;",
        r"find -L -- . -execdir id \;",
        r"find -- . -ok id \;",
        r"find -- . -okdir id \;",
        "find -- . -delete",
        "find -- . -fprintf out.txt %p",
        r"find . -name -- -exec id \;",
        "find -- -files0-from targets.txt",
        "find -- -files0-from=targets.txt",
    ],
    ids=[
        "exec-after-double-dash",
        "execdir-after-flag-and-double-dash",
        "ok-after-double-dash",
        "okdir-after-double-dash",
        "delete-after-double-dash",
        "fprintf-after-double-dash",
        "double-dash-as-name-operand",
        "files0-from-after-double-dash",
        "files0-from-equals-after-double-dash",
    ],
)
def test_find_side_effecting_predicates_after_double_dash_require_approval(
    shell_kind: str, command: str
):
    result = _resolve_default_shell_permission(shell_kind, command)

    assert isinstance(result, PermissionContext)
    assert result.permission is ToolPermission.ASK


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
def test_find_read_only_after_double_dash_stays_auto_approved(shell_kind: str):
    result = _resolve_default_shell_permission(shell_kind, "find -- . -name '*.py'")

    assert isinstance(result, PermissionContext)
    assert result.permission is ToolPermission.ALWAYS


def test_find_exec_compound_includes_companion_required_permission():
    config = BashToolConfig(permission=ToolPermission.ALWAYS)
    bash_tool = Bash(config_getter=lambda: config, state=BaseToolState())

    permission = bash_tool.resolve_permission(
        BashArgs(command='find . -exec id \\; && python3 -c "import os"')
    )

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ASK
    labels = {rp.label for rp in permission.required_permissions}
    assert any("find" in label for label in labels), (
        f"Expected a find-exec RequiredPermission, got {labels}"
    )
    assert any("python3" in label for label in labels), (
        f"Companion command should also require permission, got {labels}"
    )


def test_find_execution_predicate_does_not_override_denylist():
    config = BashToolConfig(denylist=["passwd"])
    bash_tool = Bash(config_getter=lambda: config, state=BaseToolState())

    permission = bash_tool.resolve_permission(
        BashArgs(command="find . -exec id \\; && passwd root")
    )

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.NEVER
    assert "matches denylist pattern 'passwd'" in (permission.reason or "")


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize("wrapper", ["eval", "exec"])
def test_shell_wrappers_preserve_nested_denylist(shell_kind, wrapper):
    """A shell builtin must not downgrade its statically visible command to ASK."""
    if shell_kind == "legacy":
        tool = Bash(
            config_getter=lambda: BashToolConfig(denylist=["denied-marker"]),
            state=BaseToolState(),
        )
        result = tool.resolve_permission(
            BashArgs(command=f"{wrapper} denied-marker harmless")
        )
    else:
        tool = ExperimentalBash(
            config_getter=lambda: ExperimentalBashToolConfig(
                denylist=["denied-marker"]
            ),
            state=BaseToolState(),
        )
        result = tool.resolve_permission(
            ExperimentalBashArgs(command=f"{wrapper} denied-marker harmless")
        )

    assert isinstance(result, PermissionContext)
    assert result.permission is ToolPermission.NEVER
    assert "matches denylist pattern 'denied-marker'" in (result.reason or "")


def _resolve_default_shell_permission(
    shell_kind: str, command: str
) -> PermissionContext | None:
    if shell_kind == "legacy":
        tool = Bash(config_getter=lambda: BashToolConfig(), state=BaseToolState())
        return tool.resolve_permission(BashArgs(command=command))
    tool = ExperimentalBash(
        config_getter=lambda: ExperimentalBashToolConfig(), state=BaseToolState()
    )
    return tool.resolve_permission(ExperimentalBashArgs(command=command))


@pytest.mark.parametrize(
    ("command", "handoff"),
    [
        ("echo 'hunter2' | sudo -S modprobe -r cp210x", "sudo -S modprobe -r cp210x"),
        (
            "echo 'hunter2' | sudo -S sh -c 'echo 1-3.1 > /sys/bus/usb/drivers/cp210x/bind'",
            "sudo -S sh -c 'echo 1-3.1 > /sys/bus/usb/drivers/cp210x/bind'",
        ),
        (
            "echo 'hunter2' | sudo -S lsof /dev/bus/usb/001/002",
            "sudo -S lsof /dev/bus/usb/001/002",
        ),
        ("sudo -S true <<< hunter2", "sudo -S true"),
        ("sudo -S true <<EOF\nhunter2\nEOF", "sudo -S true"),
        ("sudo -kS true", "sudo -kS true"),
        ("sudo -u root --stdin true", "sudo -u root --stdin true"),
        ("/usr/bin/sudo -S true", "/usr/bin/sudo -S true"),
        ("env LANG=C nohup sudo -S true", "sudo -S true"),
        ("echo pw | env -S 'sudo -S true'", "sudo -S true"),
        ("echo pw | env -iS'LANG=C sudo -S true'", "sudo -S true"),
        ("echo pw | env --split-string 'sudo -S' true", "sudo -S true"),
        ('echo pw | env FOO="$HOME" sudo -S true', "sudo -S true"),
        ('echo pw | env -u "$HOME" sudo -S true', "sudo -S true"),
        ('echo pw | sudo -u "$USER" sh -c "sudo -S true"', "sudo -S true"),
        ("echo pw | sudoedit -S /etc/hosts", "sudoedit -S /etc/hosts"),
        ("bash -o pipefail -c 'echo pw | sudo -S true'", "sudo -S true"),
        ("bash -euo pipefail -c 'echo pw | sudo -S true'", "sudo -S true"),
        ("bash --rcfile x -c 'echo pw | sudo -S true'", "sudo -S true"),
        ("sh -c -- 'echo pw | sudo -S true'", "sudo -S true"),
        ("fish --command 'echo pw | sudo -S true'", "sudo -S true"),
        ("fish --command='echo pw | sudo -S true'", "sudo -S true"),
        ("sudo -n sh -c 'printf pw | sudo -S true'", "sudo -S true"),
        ("eval 'echo pw | sudo -S true'", "sudo -S true"),
        ("echo pw | sudo -u $USER -S true", "sudo -u '$USER' -S true"),
        ("echo pw | LANG=C sudo -S true", "sudo -S true"),
        ("echo pw | env -C /tmp sudo -S true", "sudo -S true"),
        ("echo pw | env --chdir=/tmp sudo -S true", "sudo -S true"),
        ("bash -c 'echo pw | sudo -u $USER -S true'", "sudo -u '$USER' -S true"),
        ("echo pw | sudo -h localhost -S -l", "sudo -h localhost -S -l"),
        ("echo pw | sudo -kh localhost -S -l", "sudo -kh localhost -S -l"),
        ("echo pw | sudo --host localhost -S -l", "sudo --host localhost -S -l"),
        ("sudo -h localhost sh -c 'echo pw | sudo -S true'", "sudo -S true"),
        ("echo pw | sudo VAR=1 -S true", "sudo VAR=1 -S true"),
        (
            "echo pw | sudo -u root VAR=1 --stdin true",
            "sudo -u root VAR=1 --stdin true",
        ),
        ("sudo VAR=1 -u root sh -c 'echo pw | sudo -S true'", "sudo -S true"),
        ("echo pw | sudo 1A=x -S true", "sudo 1A=x -S true"),
        ('echo pw | nohup "$X" sudo -S ls', "sudo -S ls"),
        ('echo pw | "$X" sudo -S ls', "sudo -S ls"),
        ("echo pw | env $VARS sudo -S ls", "sudo -S ls"),
        ("echo pw | chrt 10 sudo -S ls", "sudo -S ls"),
        ("echo pw | ssh host sudo -S ls", "sudo -S ls"),
        ("echo pw | SUDO -S true", "SUDO -S true"),
        ("fish -C 'echo pw | sudo -S true'", "sudo -S true"),
        ("fish --init-command='echo pw | sudo -S true'", "sudo -S true"),
        ("busybox sh -c 'echo pw | sudo -S true'", "sudo -S true"),
        ("flock /tmp/lock sh -c 'echo pw | sudo -S true'", "sudo -S true"),
        ("pkexec sh -c 'echo pw | sudo -S true'", "sudo -S true"),
        ("echo sudo -S true | sh", "sudo -S true"),
        ("echo pw | find . -exec sudo -S true \\;", "sudo -S true ';'"),
        ("echo pw | rg --pre sudo -S x", "sudo -S x"),
        ("echo pw | NOHUP sudo -S true", "sudo -S true"),
        ("EVAL 'echo pw | sudo -S true'", "sudo -S true"),
        ("echo pw | sudo --intercept -S true", "sudo --intercept -S true"),
        ("echo pw | sudo --st true", "sudo --st true"),
        ("echo pw | sudo --us root -S true", "sudo --us root -S true"),
        ("echo pw | sudo $'-S' true", "sudo '$-S' true"),
        ("echo pw | sudo {-S,} true", "sudo '{-S,}' true"),
        ('echo pw | sudo "$(echo -S)" true', "sudo '$(echo -S)' true"),
        ("echo pw | sudo --std{in,} true", "sudo '--std{in,}' true"),
        ("echo pw | sudo --stdi$'n' true", "sudo '--stdi$n' true"),
        ("X=S; echo pw | sudo -$X true", "sudo '-$X' true"),
        ("echo pw | sudo $X -S true", "sudo '$X' -S true"),
        ("echo pw | $(which sudo) -S true", "'$(which sudo)' -S true"),
        ("echo pw | `which sudo` -S true", "'`which sudo`' -S true"),
        ('echo pw | "$(command -v sudo)" -S true', "'$(command -v sudo)' -S true"),
        ("echo pw | ${SUDO:-sudo} -S true", "'${SUDO:-sudo}' -S true"),
        ("SUDO=sudo; echo pw | $SUDO -S true", "'$SUDO' -S true"),
        ("echo pw | chrt 10 $SUDO -S true", "sudo -S true"),
        ("./sudo/$x/sh -c 'echo pw | sudo -S true'", "sudo -S true"),
        ("/opt/sudo/$v/env -S 'sudo -S true'", "sudo -S true"),
        ("echo pw | $(echo /usr/bin/sudo) -S true", "'$(echo /usr/bin/sudo)' -S true"),
        (
            "echo pw | ${SUDO:-/usr/bin/sudo} -S true",
            "'${SUDO:-/usr/bin/sudo}' -S true",
        ),
        ("echo pw | `echo /usr/bin/sudo` -S true", "'`echo /usr/bin/sudo`' -S true"),
        (
            "echo pw | $(echo /usr/bin/sudo; : \\)/x) -S true",
            "'$(echo /usr/bin/sudo; : \\)/x)' -S true",
        ),
        ("$(echo $'don\\'t')/bin/sh -c 'echo pw | sudo -S true'", "sudo -S true"),
        ("$(echo $'don\\'t')/usr/bin/env -S 'sudo -S true'", "sudo -S true"),
        ("$(echo\\ don\\'t)/bin/sh -c 'echo pw | sudo -S true'", "sudo -S true"),
    ],
)
def test_sudo_reading_its_password_from_stdin_is_a_handoff(command, handoff):
    assert sudo_password_handoff(command) == handoff


@pytest.mark.parametrize(
    "command",
    [
        "sudo apt install foo",
        "sudo -n true",
        "sudo -A true",
        "sudo -uS true",
        "sudo VAR=1 tool -S",
        "echo pw | sudo /opt/a=b -S",
        "env -u S sudo true",
        "env -S 'sudo -n true'",
        'env FOO="$HOME" sudo -n true',
        "grep -S sudo notes.txt",
        "bash -- 'sudo -S true'",
        "bash -o c 'sudo -S true'",
        "env -C /tmp sudo -n true",
        'git commit -m "fix sudo -S handling"',
        'grep -rn "sudo -S" .',
        "rg -S sudo src/",
        "fish -c 'sudo -n true'",
        "unset SUDO_ASKPASS",
        "env -u SUDO_ASKPASS sudo -A true",
        "grep SUDO_ASKPASS /etc/sudo.conf",
        '[ -n "$SUDO_ASKPASS" ] && sudo -A true',
        "rg sudo -S src/",
        "echo pw | grep -rn sudo -S .",
        "git log --grep sudo -S foo",
        "NOHUP rg sudo -S src/",
        "sudo --ask true",
        "sudo -u root ls -S",
        'sudo "$(command -v node)" app.js',
        "sudo $EDITOR /etc/hosts",
        'sudo "$VENV/bin/pip" install -r requirements.txt',
        "$SUDO apt update",
        'git commit -m "use $SUDO -S"',
        "echo pw | sudo -- $'-S' true",
        "${SUDO_DIR}/bin/tool -S x",
        "$(echo sudo\\ dir)/bin/tool -S x",
    ],
)
def test_sudo_without_a_supplied_password_is_no_handoff(command):
    assert sudo_password_handoff(command) is None


@pytest.mark.parametrize(
    ("command", "setting"),
    [
        ("SUDO_ASKPASS=/tmp/a sudo -A true", "SUDO_ASKPASS=/tmp/a"),
        ("export SUDO_ASKPASS=/tmp/a", "SUDO_ASKPASS=/tmp/a"),
        ("read -r SUDO_ASKPASS < f; export SUDO_ASKPASS", "export SUDO_ASKPASS"),
        ("env SUDO_ASKPASS=/tmp/a sudo -A true", "SUDO_ASKPASS=/tmp/a"),
        ("sh -c 'SUDO_ASKPASS=/tmp/a sudo -A true'", "SUDO_ASKPASS=/tmp/a"),
        ("set -gx SUDO_ASKPASS /tmp/a", "set -gx SUDO_ASKPASS /tmp/a"),
    ],
)
def test_an_askpass_helper_the_agent_sets_is_a_handoff(command, setting):
    assert sudo_password_handoff(command) == setting


def _nested_shells(depth: int, innermost: str = "true") -> str:
    command = innermost
    for _ in range(depth):
        command = f"sh -c $({command})"
    return command


def test_a_command_nested_fourteen_levels_is_checked():
    handoff = sudo_password_handoff(_nested_shells(14, "echo pw | sudo -S true"))

    assert sudo_password_handoff(_nested_shells(14)) is None
    assert handoff == "sudo -S true"


@pytest.mark.parametrize(
    "command_template",
    [
        "cat x#y {outside}",
        "ls x#y {outside}",
        "find . -name x#y -o -delete",
        r"cat x\ #y {outside}",
        r"cat \"x {outside} \"",
        r"cat \'x {outside} \'",
    ],
)
def test_legacy_bash_guardrail_sees_the_tokens_git_bash_runs(
    command_template, tmp_path, monkeypatch
):
    # On Windows, legacy bash only judges commands when Git Bash runs them.
    monkeypatch.setattr(bash_module, "uses_posix_shell", lambda: True)
    workdir = tmp_path / "workdir"
    outside = tmp_path / "outside" / "secret.txt"
    workdir.mkdir()
    monkeypatch.chdir(workdir)

    permission = _resolve_default_shell_permission(
        "legacy", command_template.format(outside=outside.as_posix())
    )

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ASK


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell commands")
@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    ("command", "named"),
    [
        ("cd {outside} && cat ../secret.txt", "secret.txt"),
        ("cd {outside} && cd gh && cat hosts.yml", "projects/gh/hosts.yml"),
        ("cd {outside} && cd gh && ls", "projects/gh"),
        ("cd {outside} && ls gh", "projects/gh"),
    ],
)
def test_a_relative_operand_after_a_cd_is_placed_from_the_cd_target(
    shell_kind, command, named, tmp_path, monkeypatch
):
    """An operand after a ``cd`` is read next to the cd target, not next to
    the workdir, bare names and the ``cd`` operand included: the outside paths
    the prompt names are those files.
    """
    workdir = tmp_path / "projects" / "mine"
    workdir.mkdir(parents=True)
    (tmp_path / "projects" / "gh").mkdir()
    monkeypatch.chdir(workdir)
    outside = tmp_path / "projects"

    permission = _resolve_default_shell_permission(
        shell_kind, command.format(outside=outside)
    )

    assert isinstance(permission, PermissionContext)
    assert str(tmp_path.resolve() / named) in {
        required.invocation_pattern for required in permission.required_permissions
    }


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command",
    [
        "cat .env",
        "head .env.local",
        "grep --file=.envrc input.txt",
        "od -c config/.env.production",
        "git diff /dev/null .env",
        "git diff --no-index /dev/null .env",
        "git diff -- /dev/null .env",
        "git diff HEAD -- .env",
        "git diff HEAD:.env HEAD~1:.env",
        "git diff :.env :README.md",
        "git diff :0:.env HEAD:README.md",
        "git diff :3:.env HEAD:README.md",
        "git.exe diff /dev/null .env",
        "git log -p -- .env",
        "git diff -- ':/:.env'",
        "git log -p -- ':(top).env'",
        "git diff 'HEAD@{2099-01-01T00:00:00Z}:.env' HEAD:README.md",
        "git diff 'HEAD^{/init: colon}:.env' HEAD:README.md",
    ],
)
def test_allowlisted_readers_require_sensitive_file_approval(
    shell_kind, command, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)

    permission = _resolve_default_shell_permission(shell_kind, command)

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ASK
    sensitive = [
        required
        for required in permission.required_permissions
        if required.scope.value == "file_pattern"
    ]
    assert len(sensitive) == 1
    assert sensitive[0].label == "accessing sensitive files"


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("git show :.env", ["accessing sensitive files"]),
        ("git show HEAD:.env", ["accessing sensitive files"]),
        ("git show HEAD -- .env", ["accessing sensitive files"]),
        ("git show --output=out.txt HEAD", ["git show --output=out.txt HEAD"]),
        ("git show --ext-diff HEAD", ["git show --ext-diff HEAD"]),
        ("git show", []),
        ("git show HEAD", []),
        ("git show HEAD:README.md", []),
        ("git show --stat HEAD~1 -- src", []),
    ],
)
def test_an_allowlisted_git_show_is_checked_like_git_log(
    shell_kind, command, expected, tmp_path, monkeypatch
):
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("[core]\n\trepositoryformatversion = 0\n")
    (tmp_path / "src").mkdir()
    monkeypatch.chdir(tmp_path)

    permission = _resolve_allowlisted_permission(shell_kind, ["git show"], command)

    assert isinstance(permission, PermissionContext)
    assert [required.label for required in permission.required_permissions] == expected
    assert permission.permission is (
        ToolPermission.ASK if expected else ToolPermission.ALWAYS
    )


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
def test_sensitive_file_approval_overrides_always_permission(
    shell_kind, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    if shell_kind == "legacy":
        tool = Bash(
            config_getter=lambda: BashToolConfig(permission=ToolPermission.ALWAYS),
            state=BaseToolState(),
        )
        permission = tool.resolve_permission(BashArgs(command="cat .env"))
    else:
        tool = ExperimentalBash(
            config_getter=lambda: ExperimentalBashToolConfig(
                permission=ToolPermission.ALWAYS
            ),
            state=BaseToolState(),
        )
        permission = tool.resolve_permission(ExperimentalBashArgs(command="cat .env"))

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ASK
    assert any(
        required.scope.value == "file_pattern"
        for required in permission.required_permissions
    )


def _resolve_always_shell_permission(
    shell_kind: str, command: str
) -> PermissionContext | None:
    if shell_kind == "legacy":
        tool = Bash(
            config_getter=lambda: BashToolConfig(permission=ToolPermission.ALWAYS),
            state=BaseToolState(),
        )
        return tool.resolve_permission(BashArgs(command=command))
    tool = ExperimentalBash(
        config_getter=lambda: ExperimentalBashToolConfig(
            permission=ToolPermission.ALWAYS
        ),
        state=BaseToolState(),
    )
    return tool.resolve_permission(ExperimentalBashArgs(command=command))


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command",
    [
        "git --no-pager diff /dev/null .env",
        "git -P log -p -- .env",
        "git --no-pager -p show HEAD:.env",
        "git --no-optional-locks diff /dev/null .env",
        "git --literal-pathspecs show HEAD:.env",
        "git --glob-pathspecs diff HEAD -- .env",
        "git --icase-pathspecs log -p -- .ENV",
    ],
)
def test_git_pager_options_keep_the_sensitive_file_check(
    shell_kind, command, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)

    permission = _resolve_always_shell_permission(shell_kind, command)

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ASK
    assert {"accessing sensitive files", "dynamic sensitive-file read (bash)"} & {
        required.label for required in permission.required_permissions
    }


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command",
    [
        "sed -n '1,50p' .env",
        "sed -e p .env",
        "rg -n KEY .env",
        "rg --hidden KEY",
        "rg -uu KEY src",
        "rg -g '*.env' KEY",
        "rg -f .env .",
        "rg --file=.env .",
        "rg -f=.env .",
        "rg --unrestricted KEY",
    ],
)
def test_readers_off_the_default_allowlist_still_ask_for_sensitive_files(
    shell_kind, command, tmp_path, monkeypatch
):
    """``sed`` and ``rg`` read like ``cat`` once a user allows them, so the
    sensitive-file check covers them too. ``rg`` reaches hidden and ignored
    files only with the options that ask it to.
    """
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").touch()

    permission = _resolve_always_shell_permission(shell_kind, command)

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ASK


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command_template",
    [
        "sed -n '1,50p' {outside}",
        "rg -n KEY {outside}",
        "rg -f {outside} .",
        "rg -f={outside} .",
        "rg --ignore-file {outside} x",
        "rg --files {outside}",
    ],
)
def test_readers_off_the_default_allowlist_still_ask_outside_the_workdir(
    shell_kind, command_template, tmp_path, monkeypatch
):
    monkeypatch.setattr(bash_module, "uses_posix_shell", lambda: True)
    workdir = tmp_path / "workdir"
    outside = tmp_path / "outside" / "secret.txt"
    workdir.mkdir()
    monkeypatch.chdir(workdir)

    permission = _resolve_always_shell_permission(
        shell_kind, command_template.format(outside=outside.as_posix())
    )

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ASK


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command",
    [
        "rg foo f.txt",
        "rg foo src",
        "rg -n foo",
        "rg '/api/users' src",
        "sed '/^#/d' f.txt",
        "sed -n '/secrets.env/p' f.txt",
        "sed -e '/^#/d' -e p f.txt",
        "rg --glob-case-insensitive foo src",
        "rg --no-hidden foo src",
    ],
)
def test_allowed_sed_and_rg_run_on_ordinary_files(
    shell_kind, command, tmp_path, monkeypatch
):
    """A ``sed`` script or an ``rg`` pattern is not a path, and ``rg`` skips
    hidden and ignored files on its own.
    """
    monkeypatch.setattr(bash_module, "uses_posix_shell", lambda: True)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "src").mkdir()
    (tmp_path / "f.txt").touch()

    permission = _resolve_always_shell_permission(shell_kind, command)

    assert permission is None or permission.permission is ToolPermission.ALWAYS


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
def test_shell_reader_uses_configured_sensitive_file_patterns(
    shell_kind, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    if shell_kind == "legacy":
        config = BashToolConfig(sensitive_file_patterns=["**/*.secret"])
        tool = Bash(config_getter=lambda: config, state=BaseToolState())
        permission = tool.resolve_permission(BashArgs(command="cat credentials.secret"))
    else:
        config = ExperimentalBashToolConfig(sensitive_file_patterns=["**/*.secret"])
        tool = ExperimentalBash(config_getter=lambda: config, state=BaseToolState())
        permission = tool.resolve_permission(
            ExperimentalBashArgs(command="cat credentials.secret")
        )

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ASK
    assert any(
        required.scope.value == "file_pattern"
        for required in permission.required_permissions
    )


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command",
    [
        "cat .e??",
        "cat .e* > /dev/null",
        "cat .e* 2>&1",
        "cat .[!x]nv",
        "cat .[^x]nv",
        "cat .e[[:alpha:]]v",
        "cat .[[=e=]]nv",
        "shopt -s nocaseglob; cat .EN?",
    ],
)
def test_shell_reader_expands_globs_before_checking_sensitive_files(
    shell_kind, command, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").touch()

    permission = _resolve_default_shell_permission(shell_kind, command)

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ASK
    # Bracket forms Python's glob cannot evaluate, and globs after a glob
    # option change, are approved as the exact command instead of a file.
    assert any(
        required.scope is PermissionScope.FILE_PATTERN
        or (required.literal and required.session_pattern == command)
        for required in permission.required_permissions
    )
    store = _store_after_granting(shell_kind, command)
    assert _uncovered(store, shell_kind, "cat .env.local")


def _assert_runs_without_asking(permission: PermissionContext | None) -> None:
    assert permission is None or permission.permission is ToolPermission.ALWAYS


def _wide_tree(root, directories: int) -> None:
    for index in range(directories):
        nested = root / f"d{index}" / "a" / "b"
        nested.mkdir(parents=True)
        (nested / "notes.txt").touch()


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
def test_recursive_glob_within_the_walk_budget_stays_automatic(
    shell_kind, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    _wide_tree(tmp_path, 20)

    _assert_runs_without_asking(
        _resolve_default_shell_permission(shell_kind, "cat **/*.txt")
    )


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
def test_recursive_glob_past_the_walk_budget_asks_for_the_exact_command(
    shell_kind, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(bash_module, "_GLOB_WALK_BUDGET", 50)
    _wide_tree(tmp_path, 200)
    scanned: list[str] = []
    real_scandir = bash_module.os.scandir

    def counting_scandir(path):
        scanned.append(str(path))
        return real_scandir(path)

    monkeypatch.setattr(bash_module.os, "scandir", counting_scandir)

    permission = _resolve_default_shell_permission(shell_kind, "cat **/*.txt")

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ASK
    assert any(
        required.literal and required.session_pattern == "cat **/*.txt"
        for required in permission.required_permissions
    )
    assert len(scanned) <= 60


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
def test_a_wide_single_star_glob_also_spends_the_walk_budget(
    shell_kind, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(bash_module, "_GLOB_WALK_BUDGET", 50)
    _wide_tree(tmp_path, 200)

    permission = _resolve_default_shell_permission(shell_kind, "cat */*/*/*.txt")

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ASK


@pytest.mark.skipif(is_windows(), reason="POSIX globbing")
@pytest.mark.parametrize(
    "pattern",
    [
        "**",
        "**/",
        "**/*",
        "**/.env",
        "**/.*",
        "*/**/.env",
        "a/**",
        "a/**/c/*",
        "**/b/**",
        "**/**/.env",
        "**.txt",
        "**/linked/**",
        ".hidden/**",
        "*/*/*",
    ],
)
def test_bounded_glob_finds_everything_glob_finds(tmp_path, pattern):
    import glob
    import os

    for directory in ("a/b/c", ".hidden/x", "d"):
        (tmp_path / directory).mkdir(parents=True)
    for file in ("a/.env", "a/b/c/.env", "a/b/c/n.txt", ".hidden/x/.env", "d/k.txt"):
        (tmp_path / file).touch()
    (tmp_path / "d" / "linked").symlink_to(tmp_path / "a")
    full = str(tmp_path / pattern)

    expected = {os.path.realpath(m) for m in glob.glob(full, recursive=True)}
    found = bash_module._bounded_glob(full, bash_module._WalkBudget(10**6))

    assert found is not None
    assert expected <= {os.path.realpath(m) for m in found}


def test_a_listing_that_fails_midway_makes_the_operand_unknowable(
    tmp_path, monkeypatch
):
    (tmp_path / "a").mkdir()
    real_scandir = bash_module.os.scandir

    class _Failing:
        def __init__(self, path):
            self._entries = real_scandir(path)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._entries.close()

        def __iter__(self):
            yield next(iter(self._entries))
            raise OSError("I/O error")

    monkeypatch.setattr(bash_module.os, "scandir", _Failing)
    (tmp_path / "b").mkdir()

    found = bash_module._bounded_glob(
        str(tmp_path / "**"), bash_module._WalkBudget(10**6)
    )

    assert found is None


def test_a_walk_too_deep_to_recurse_makes_the_operand_unknowable(tmp_path, monkeypatch):
    (tmp_path / "a" / "b").mkdir(parents=True)

    def too_deep(*_args, **_kwargs):
        raise RecursionError

    monkeypatch.setattr(bash_module, "_glob_parts", too_deep)

    found = bash_module._bounded_glob(
        str(tmp_path / "**"), bash_module._WalkBudget(10**6)
    )

    assert found is None


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
def test_recursive_glob_finds_a_nested_sensitive_file(
    shell_kind, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    nested = tmp_path / "services" / "api"
    nested.mkdir(parents=True)
    (nested / ".env").touch()

    permission = _resolve_default_shell_permission(shell_kind, "cat **/.env")

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ASK
    assert any(
        required.scope is PermissionScope.FILE_PATTERN
        for required in permission.required_permissions
    )


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
def test_recursive_glob_reports_a_sensitive_file_inside_dependency_trees(
    shell_kind, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / ".env").touch()
    (tmp_path / "node_modules" / "pkg").mkdir(parents=True)
    (tmp_path / "node_modules" / "pkg" / ".env").touch()

    permission = _resolve_default_shell_permission(shell_kind, "cat **/.env")

    assert isinstance(permission, PermissionContext)
    reported = " ".join(
        required.session_pattern for required in permission.required_permissions
    )
    assert "node_modules" in reported


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
def test_a_trailing_recursive_glob_reads_the_files_below(
    shell_kind, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / "id_rsa").touch()
    if shell_kind == "legacy":
        config = BashToolConfig(sensitive_file_patterns=["**/id_rsa"])
        tool = Bash(config_getter=lambda: config, state=BaseToolState())
        permission = tool.resolve_permission(BashArgs(command="cat secrets/**"))
    else:
        config = ExperimentalBashToolConfig(sensitive_file_patterns=["**/id_rsa"])
        tool = ExperimentalBash(config_getter=lambda: config, state=BaseToolState())
        permission = tool.resolve_permission(
            ExperimentalBashArgs(command="cat secrets/**")
        )

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ASK


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
def test_recursive_globs_in_one_command_share_one_walk_budget(
    shell_kind, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(bash_module, "_GLOB_WALK_BUDGET", 300)
    _wide_tree(tmp_path, 20)

    _assert_runs_without_asking(
        _resolve_default_shell_permission(shell_kind, "cat **/*.txt")
    )
    permission = _resolve_default_shell_permission(
        shell_kind, "cat **/*.txt **/*.md **/*.rst"
    )
    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ASK


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command",
    [
        "cat '.env.a[1]'",
        'cat ".env.a[1]"',
        r"cat .env.a\[1\]",
        "cat .env'.a[1]'",
        "cat '.env.a[1]' > /dev/null",
        "cat '.env.a[1]' 2>&1",
        "cat '.env.a[1]' \"$(printf ordinary.txt)\"",
        "grep -f'.env.a[1]' ordinary.txt",
        'grep --file=".env.a[1]" ordinary.txt',
    ],
)
def test_quoted_sensitive_file_grants_do_not_expand_literal_globs(
    shell_kind, command, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    literal = tmp_path / ".env.a[1]"
    literal.touch()
    (tmp_path / ".env.a1").touch()
    (tmp_path / "ordinary.txt").touch()

    permission = _resolve_default_shell_permission(shell_kind, command)

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ASK
    sensitive = [
        required
        for required in permission.required_permissions
        if required.scope is PermissionScope.FILE_PATTERN
    ]
    assert [required.invocation_pattern for required in sensitive] == [str(literal)]


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
def test_unrelated_glob_does_not_expand_a_quoted_sensitive_operand(
    shell_kind, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    literal = tmp_path / ".env.a[1]"
    for name in [".env.a[1]", ".env.a1", "prefix.env.a1"]:
        (tmp_path / name).touch()

    permission = _resolve_default_shell_permission(
        shell_kind, "cat prefix*.env.a[1] '.env.a[1]'"
    )

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ASK
    sensitive = [
        required
        for required in permission.required_permissions
        if required.scope is PermissionScope.FILE_PATTERN
    ]
    assert [required.invocation_pattern for required in sensitive] == [str(literal)]


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command", ["grep .env.a[1] '.env.a[1]'", "grep -e .env.a[1] '.env.a[1]'"]
)
def test_grep_pattern_glob_does_not_expand_an_equal_literal_file(
    shell_kind, command, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    literal = tmp_path / ".env.a[1]"
    literal.touch()
    (tmp_path / ".env.a1").touch()

    permission = _resolve_default_shell_permission(shell_kind, command)

    assert isinstance(permission, PermissionContext)
    sensitive = [
        required.invocation_pattern
        for required in permission.required_permissions
        if required.scope is PermissionScope.FILE_PATTERN
    ]
    assert sensitive == [str(literal)]


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command", ["cat .env.a[1] '.env.a[1]'", "grep -f .env.a[1] '.env.a[1]'"]
)
def test_repeated_sensitive_file_operands_keep_each_occurrences_glob_policy(
    shell_kind, command, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    literal = tmp_path / ".env.a[1]"
    expanded = tmp_path / ".env.a1"
    literal.touch()
    expanded.touch()

    permission = _resolve_default_shell_permission(shell_kind, command)

    assert isinstance(permission, PermissionContext)
    sensitive = {
        required.invocation_pattern
        for required in permission.required_permissions
        if required.scope is PermissionScope.FILE_PATTERN
    }
    assert sensitive == {str(literal), str(expanded)}


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command",
    [
        "cat '.env.a[1]'*",
        "grep -f'.env.a[1]'* ordinary.txt",
        "grep --file='.env.a[1]'* ordinary.txt",
        "file -m '.env.a[1]'*:.env.b[2] ordinary.txt",
    ],
)
def test_mixed_literal_and_live_globs_preserve_policy_option_operations(
    shell_kind, command, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    for name in [".env.a[1]suffix", ".env.a1suffix", ".env.b2", "ordinary.txt"]:
        (tmp_path / name).touch()

    permission = _resolve_default_shell_permission(shell_kind, command)

    assert isinstance(permission, PermissionContext)
    sensitive = {
        required.invocation_pattern
        for required in permission.required_permissions
        if required.scope is PermissionScope.FILE_PATTERN
    }
    expected = {str(tmp_path / ".env.a[1]suffix")}
    if command.startswith("file"):
        expected.add(str(tmp_path / ".env.b2"))
    assert sensitive == expected


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command", ["grep -f.e?? ordinary.txt", "grep --file=.e?? ordinary.txt"]
)
def test_attached_sensitive_file_options_expand_unquoted_globs(
    shell_kind, command, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    target = tmp_path / ".env"
    target.touch()
    (tmp_path / "ordinary.txt").touch()

    permission = _resolve_default_shell_permission(shell_kind, command)

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ASK
    assert any(
        required.scope is PermissionScope.FILE_PATTERN
        and required.invocation_pattern == str(target)
        for required in permission.required_permissions
    )


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
def test_shell_reader_checks_symlink_target_for_sensitive_files(
    shell_kind, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("secret=value\n")
    (tmp_path / "ordinary.txt").symlink_to(tmp_path / ".env")

    permission = _resolve_default_shell_permission(shell_kind, "cat ordinary.txt")

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ASK
    assert any(
        required.scope.value == "file_pattern"
        for required in permission.required_permissions
    )


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command",
    [
        "cat README.md",
        "grep .env README.md",
        "grep --reg=.env README.md",
        "grep --regex .env README.md",
        "grep --context .env README.md",
        "grep --context=0 .env README.md",
        "grep --con .env README.md",
        "grep --la ordinary-label .env README.md",
        "grep --exclude ignored.txt .env README.md",
        "grep --exclude-dir=cache .env README.md",
    ],
)
def test_non_sensitive_allowlisted_read_remains_allowed(shell_kind, command):
    permission = _resolve_default_shell_permission(shell_kind, command)

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ALWAYS


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "arguments",
    [
        ["--reg=token", ".env"],
        ["--regex=token", ".env"],
        ["--regexp=token", ".env"],
        ["--reg", "token", ".env"],
        ["--regex", "token", ".env"],
        ["--regexp", "token", ".env"],
        ["--context", "token", ".env"],
        ["--context=0", "token", ".env"],
        ["--con", "token", ".env"],
        ["--file=patterns.txt", ".env"],
        ["--file", "patterns.txt", ".env"],
        ["-e", "token", ".env"],
        ["-etoken", ".env"],
        ["-f", "patterns.txt", ".env"],
        ["-fpatterns.txt", ".env"],
    ],
)
def test_actual_grep_option_syntax_keeps_sensitive_operands_gated(
    shell_kind, arguments, tmp_path, monkeypatch
):
    grep = shutil.which("grep")
    if grep is None:
        pytest.skip("native grep is unavailable")
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("token=synthetic\n")
    (tmp_path / "patterns.txt").write_text("token\n")

    result = subprocess.run(
        [grep, *arguments], capture_output=True, text=True, timeout=5, check=False
    )
    version = subprocess.run(
        [grep, "--version"], capture_output=True, text=True, timeout=5, check=False
    )
    if "GNU grep" in version.stdout and arguments[0] in {"--context", "--con"}:
        # GNU requires a number here; BSD permits an omitted context count.
        assert result.returncode == 2, result.stderr
        assert result.stdout == ""
    else:
        assert result.returncode == 0, result.stderr
        assert result.stdout == "token=synthetic\n"
    permission = _resolve_default_shell_permission(
        shell_kind, shlex.join(["grep", *arguments])
    )

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ASK
    assert any(
        required.scope is PermissionScope.FILE_PATTERN
        for required in permission.required_permissions
    )


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command",
    [
        "grep --fil=patterns.txt .env",
        "grep --fil patterns.txt .env",
        "grep --l token .env",
        "grep --ex token .env",
    ],
)
def test_ambiguous_grep_pattern_option_keeps_possible_file_operands_gated(
    shell_kind, command, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)

    permission = _resolve_default_shell_permission(shell_kind, command)

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ASK
    assert any(
        required.scope is PermissionScope.FILE_PATTERN
        for required in permission.required_permissions
    )


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command",
    [
        "grep token .env",
        "grep -e token .env",
        "grep --color token .env",
        "grep --colour token .env",
        "grep --color=always token .env",
    ],
)
def test_grep_sensitive_file_operands_require_approval(
    shell_kind, command, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)

    permission = _resolve_default_shell_permission(shell_kind, command)

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ASK
    assert any(
        required.scope.value == "file_pattern"
        for required in permission.required_permissions
    )


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command",
    [
        "grep -r token .",
        "grep -R token",
        "grep --recursive token .",
        "grep --recurs token .",
        "grep --dereference-recursive token .",
        "grep --directories=recurse token .",
        "grep --directories=rec token .",
        "grep --directories recurse token .",
        "grep -d recurse token .",
        "grep -drec token .",
        "diff -r . other",
        "diff --recursive . other",
        "diff --recurs . other",
    ],
)
def test_recursive_readers_require_approval(shell_kind, command, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("token=secret\n")

    permission = _resolve_default_shell_permission(shell_kind, command)

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ASK
    assert any(
        required.scope.value == "command_pattern"
        for required in permission.required_permissions
    )


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command",
    [
        "git log -L1,10:.env",
        "git log -L :SECRET:.env",
        "git log -pL1,10:.env",
        "git log -p --stdin",
        "git show --stdin",
        "git log --grep -- --stdin",
        "git log -S -- -L :SECRET:.env",
        "git diff HEAD -- '.[e]nv'",
        "git log -p -- '*env*'",
        "git diff -- ':(glob).e?v'",
        "git diff HEAD -- ':(attr:!binary)'",
        "git diff HEAD -- ':(icase).ENV'",
        pytest.param(
            "git diff HEAD -- '.e\\nv'",
            marks=pytest.mark.skipif(
                sys.platform == "win32", reason="a separator in Git for Windows"
            ),
        ),
    ],
)
def test_git_reads_that_name_no_single_file_require_the_exact_command(
    shell_kind, command, tmp_path, monkeypatch
):
    # git-log(1): -L reads the file named after its range, --stdin takes
    # revisions and paths from the input. gitglossary(7): git expands pathspec
    # wildcards itself and attr: magic selects files by attribute.
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("token=secret\n")

    permission = _resolve_allowlisted_permission(
        shell_kind, ["git diff", "git log", "git show"], command
    )

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ASK
    assert any(
        required.session_pattern.startswith(command)
        for required in permission.required_permissions
    )


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command",
    [
        "git diff --no-index docs .",
        "git diff docs .",
        "git diff -- docs .",
        "git diff --no-index -S token docs .",
        "git diff -S token docs .",
        "git diff --no-index --src-prefix --cached . docs",
        "git diff -I --staged . docs",
        "diff . docs",
        "diff -N . docs",
    ],
)
def test_comparing_two_directories_requires_the_exact_command(
    shell_kind, command, tmp_path, monkeypatch
):
    # git-diff(1): without the index (--no-index, or a cwd no work tree holds),
    # git diff given two directories prints every file under both. diff prints
    # the files both hold, every one with -N. Checked with git 2.54.0, Apple diff.
    monkeypatch.chdir(tmp_path)
    (tmp_path / "docs").mkdir()
    (tmp_path / ".env").write_text("token=secret\n")

    permission = _resolve_default_shell_permission(shell_kind, command)

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ASK
    assert [
        required.session_pattern for required in permission.required_permissions
    ] == [command]


@pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0,
    reason="POSIX permissions, not as root",
)
@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command",
    [
        "diff docs locked/x",
        "git diff docs locked/x",
        "git diff --no-index docs locked/x",
    ],
)
def test_an_operand_in_an_unreadable_directory_does_not_break_the_directory_rule(
    shell_kind, command, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "docs").mkdir()
    locked = tmp_path / "locked"
    locked.mkdir()
    (locked / "x").touch()
    locked.chmod(0)
    try:
        permission = _resolve_default_shell_permission(shell_kind, command)
    finally:
        locked.chmod(0o700)

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ALWAYS


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize("permission", [ToolPermission.ASK, ToolPermission.ALWAYS])
@pytest.mark.parametrize(
    "command",
    ["grep -rn TODO .", "diff -r . other", "diff . docs", "git diff --no-index docs ."],
)
def test_recursive_readers_follow_disabled_sensitive_file_patterns(
    shell_kind, permission, command, tmp_path, monkeypatch
):
    """``sensitive_file_patterns = []`` turns the recursive-reader gate off too."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "docs").mkdir()
    if shell_kind == "legacy":
        config = BashToolConfig(permission=permission, sensitive_file_patterns=[])
        tool = Bash(config_getter=lambda: config, state=BaseToolState())
        result = tool.resolve_permission(BashArgs(command=command))
    else:
        managed_config = ExperimentalBashToolConfig(
            permission=permission, sensitive_file_patterns=[]
        )
        managed = ExperimentalBash(
            config_getter=lambda: managed_config, state=BaseToolState()
        )
        result = managed.resolve_permission(ExperimentalBashArgs(command=command))

    assert isinstance(result, PermissionContext)
    assert result.permission is ToolPermission.ALWAYS


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    ("granted", "escalated"),
    [
        ("cat {a,b}.txt", "cat .e{n,}v"),
        ("cat {a,b}.txt", "cat {.e,x}nv"),
        ("sh -c 'cat a.txt'", "sh -c 'cat .env'"),
        ("bash -c 'cat a.txt'", "bash -c 'cat .env'"),
        ("env cat a.txt", "env cat .env"),
        ("env FOO=1 cat a.txt", "env FOO=1 cat .env"),
        ("env -C sub cat a.txt", "env -C sub cat .env"),
        ("command cat a.txt", "command cat .env"),
        ("nice cat a.txt", "nice cat .env"),
        ("nice -n 5 cat a.txt", "nice -n 5 cat .env"),
        ("nohup cat a.txt", "nohup cat .env"),
        ("setsid cat a.txt", "setsid cat .env"),
        ("stdbuf -o0 cat a.txt", "stdbuf -o0 cat .env"),
        ("time -p cat a.txt", "time -p cat .env"),
        ("timeout 5 cat a.txt", "timeout 5 cat .env"),
        ("timeout -s KILL 5 cat a.txt", "timeout -s KILL 5 cat .env"),
        ("echo a.txt | xargs cat", "echo .env | xargs cat"),
        ("xargs cat < a.txt", "xargs cat < .env.list"),
        ("xargs -a a.txt cat", "xargs -a .env.list cat"),
    ],
)
def test_a_wrapper_grant_does_not_cover_a_sensitive_read(
    shell_kind, granted, escalated, tmp_path, monkeypatch
):
    """A session grant on a wrapper, ``cat *`` or ``nice *``, is never the
    approval for a sensitive file the wrapped reader opens.
    """
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("secret\n")
    (tmp_path / "a.txt").write_text("ordinary\n")
    (tmp_path / "sub").mkdir()
    store = _store_after_granting(shell_kind, granted)

    assert _uncovered(store, shell_kind, escalated)


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command",
    [
        "env cat .env",
        "env -i cat .env",
        "nice -n 5 cat .env",
        "nohup cat .env",
        "stdbuf -o0 cat .env",
        "time -p cat .env",
        "timeout 5 cat .env",
    ],
)
def test_a_recognized_wrapper_binds_the_sensitive_file_it_runs(
    shell_kind, command, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)

    permission = _resolve_default_shell_permission(shell_kind, command)

    assert isinstance(permission, PermissionContext)
    assert [
        rp.invocation_pattern
        for rp in permission.required_permissions
        if rp.scope is PermissionScope.FILE_PATTERN
    ] == [str(tmp_path / ".env")]


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command",
    [
        "env --chdir=sub cat .env",
        "env -S 'cat .env'",
        "nice --adj=5 cat .env",
        "timeout --sig=KILL 5 cat .env",
        "nice $LEVEL cat .env",
        "echo .env | xargs cat",
        "xargs -I{} cat {} < list.txt",
    ],
)
def test_an_unreadable_wrapper_requires_the_exact_command(
    shell_kind, command, tmp_path, monkeypatch
):
    """Options outside a wrapper's grammar, abbreviations included, leave the
    command it runs unknown, so no file or wrapper pattern is granted.
    """
    monkeypatch.chdir(tmp_path)

    permission = _resolve_default_shell_permission(shell_kind, command)

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ASK
    assert not any(
        rp.scope is PermissionScope.FILE_PATTERN
        for rp in permission.required_permissions
    )
    assert [
        rp.session_pattern
        for rp in permission.required_permissions
        if rp.scope is PermissionScope.COMMAND_PATTERN
    ] == [command]


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize("command", ["eval cat .env", "exec cat .env"])
def test_wrapped_sensitive_reader_requires_approval(
    shell_kind, command, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)

    permission = _resolve_default_shell_permission(shell_kind, command)

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ASK
    assert any(
        required.scope.value == "file_pattern"
        for required in permission.required_permissions
    )


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command",
    [
        "sort -o sorted.txt input.txt",
        "sort -rosorted.txt input.txt",
        "sort --out=sorted.txt input.txt",
        "sort --temporary-directory=. input.txt",
        "sort --compress-program=gzip input.txt",
        "sort --files0-from=input-files.txt",
        "sort --files0-f=input-files.txt",
        "file --files-from=input-files.txt",
        "file --files-f=input-files.txt",
        "file -f input-files.txt",
        "file -C",
        "file --compile",
        "file -z archive.gz",
        "file -Z archive.gz",
        "du --files0-from=input-files.txt",
        "du --files0-f=input-files.txt",
        "wc --files0-from=input-files.txt",
        "wc --files0-f=input-files.txt",
        "find . -delete",
        "find . -fprint matches.txt",
        "find -files0-from input-files.txt",
        r"find . -exec echo {} \;",
        "md5sum --check checksums.txt",
        "sha1sum -c checksums.txt",
        "sha256sum --check checksums.txt",
        "shasum -c checksums.txt",
        "less -o less.log input.txt",
        "less -Noless.log input.txt",
        "less --LOG-FILE=less.log input.txt",
        "tree -o tree.txt .",
        "tree -aotree.txt .",
        "tree -Xo ignored tree.txt .",
        "tree -Ho ignored tree.txt .",
        "tree -Io ignored tree.txt .",
        "tree -Lo 2 tree.txt .",
        "tree -Po ignored tree.txt .",
        "tree -To ignored tree.txt .",
        "uniq input.txt output.txt",
        "uniq input.txt +output.txt",
        "uniq -f 1 input.txt output.txt",
        "git diff --output=diff.txt",
        "git diff --out=diff.txt",
        "git log --output=log.txt",
        "git diff --ext-diff",
        "git log --remerge-diff -1",
        "git log -p --diff-merges=remerge",
        "git log -p --diff-merges=r",
        "date -s 2020-01-01",
        "date -us 2020-01-01",
        "date --set=2020-01-01",
        "date --se=2020-01-01",
        "date 010112002026",
        "date -f %Y 2026",
    ],
)
def test_side_effecting_allowlisted_options_require_approval(shell_kind, command):
    permission = _resolve_default_shell_permission(shell_kind, command)

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ASK


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize("pager", ["less", "more"])
@pytest.mark.parametrize(
    "arguments",
    [
        "--lesskey-src=keys",
        "--lesskey-src keys",
        "--lesskey-sr=keys",
        "--lesskey-sr keys",
        "--lesskey-context=keys",
        "--lesskey-context keys",
        "--lesskey-contex=keys",  # typos:disable-line
        "--lesskey-contex keys",  # typos:disable-line
        "--lesskey-content=keys",
        "--lesskey-content keys",
        "--lesskey-conten=keys",  # typos:disable-line
        "--lesskey-conten keys",  # typos:disable-line
        "--lesskey-con=keys",
        "--lesskey-con keys",
        "--lesskey-file=keys",
        "--lesskey-file keys",
        "--lesskey-fi=keys",
        "--lesskey-fi keys",
        "--Lesskey-src=keys",
        "--LESSKEY-CONTEXT keys",
        "--Lesskey-Fi=keys",
        "--+LESSKEY-SRC=keys",
        "--+lesskey-src=keys",
        "--+lesskey-src keys",
        "--+lesskey-content=keys",
        "--+lesskey-content keys",
        "--+lesskey-file=keys",
        "--+lesskey-file keys",
        "--+lesskey-sr=keys",
        "--+lesskey-conten keys",  # typos:disable-line
        "--+lesskey-fi=keys",
        "-kkeys",
        "-k keys",
        "-Nkkeys",
        "-Nk keys",
        "-+kkeys",
        "-+k keys",
    ],
)
def test_lesskey_configuration_options_require_approval(shell_kind, pager, arguments):
    permission = _resolve_default_shell_permission(
        shell_kind, f"{pager} {arguments} input.txt"
    )

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ASK


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize("pager", ["less", "more"])
@pytest.mark.parametrize(
    "non_consuming_option",
    [
        "--header",
        "--intr",
        "--match-shift",
        "--modelines",
        "--search-options",
        "--line-num-width",
        "--status-col-width",
        "--wheel-lines",
        "--ma",
        "--p",
        "--s",
        "--w",
    ],
)
@pytest.mark.parametrize("lesskey_option", ["-kkeys", "-k keys", "--lesskey-src=keys"])
def test_non_consuming_less_options_do_not_hide_lesskey_options(
    shell_kind, pager, non_consuming_option, lesskey_option
):
    permission = _resolve_default_shell_permission(
        shell_kind, f"{pager} {non_consuming_option} {lesskey_option} input.txt"
    )

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ASK


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize("pager", ["less", "more"])
@pytest.mark.parametrize("numeric_option", ["#", "b", "h", "j", "x", "y", "z"])
@pytest.mark.parametrize(
    "suffix",
    ["-kkeys", "kkeys", "-olog.txt", "tlabel", "--lesskey-src=keys", "+!harmless"],
)
def test_short_numeric_less_options_do_not_hide_following_options(
    shell_kind, pager, numeric_option, suffix
):
    permission = _resolve_default_shell_permission(
        shell_kind, f"{pager} -{numeric_option}8{suffix} input.txt"
    )

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ASK


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize("pager", ["less", "more"])
@pytest.mark.parametrize(
    "numeric_option",
    [
        "--buffers",
        "--jump-target",
        "--max-back-scroll",
        "--max-forw-scroll",
        "--shift",
        "--tab",
        "--tabs",
        "--window",
        "--header",
        "--line-num-width",
        "--match-shift",
        "--modelines",
        "--status-col-width",
        "--wheel-lines",
    ],
)
@pytest.mark.parametrize(
    "suffix",
    ["-kkeys", "kkeys", "-olog.txt", "tlabel", "--lesskey-src=keys", "+!harmless"],
)
def test_long_numeric_less_options_do_not_hide_following_options(
    shell_kind, pager, numeric_option, suffix
):
    permission = _resolve_default_shell_permission(
        shell_kind, f"{pager} {numeric_option}=8{suffix} input.txt"
    )

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ASK


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize("pager", ["less", "more"])
@pytest.mark.parametrize(
    "arguments",
    [
        r"'-Pprompt$kkeys'",
        r"'--prompt=prompt$kkeys'",
        r"'-Dsr$kkeys'",
        r"'--color=sr$kkeys'",
        "'-\"ab$kkeys'",
        r"'--quotes=ab$kkeys'",
        r"'-Pprompt$+!harmless'",
        r"'--prompt=prompt$--lesskey-src=keys'",
        r"'--emouse=mask$-kkeys'",
        r"'--end-prompt=prompt$-kkeys'",
        r"'--autosave=history$-kkeys'",
    ],
)
def test_attached_less_string_terminator_cannot_hide_lesskey_options(
    shell_kind, pager, arguments
):
    permission = _resolve_default_shell_permission(
        shell_kind, f"{pager} {arguments} input.txt"
    )

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ASK


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize("pager", ["less", "more"])
@pytest.mark.parametrize(
    "arguments",
    [
        "'--lesskey-src keys'",
        "'+/needle$-kkeys'",
        "'-Dsr -kkeys'",
        "'--color=sr -kkeys'",
        "'-b+1!harmless'",
        "-8+!harmless",
        "-8+v",
        "-n8+!harmless",
        "-N+!harmless",
        "'-$+!harmless'",
        "'-Pprompt$$+!harmless'",
        "-N--cmd=harmless",
    ],
)
def test_less_embedded_option_resumption_requires_approval(
    shell_kind, pager, arguments
):
    permission = _resolve_default_shell_permission(
        shell_kind, f"{pager} {arguments} input.txt"
    )

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ASK


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize("pager", ["less", "more"])
@pytest.mark.parametrize(
    "arguments",
    [
        "'safe -- -kkeys'",
        "'safe -- --lesskey-src=keys'",
        "'-Pprompt text$kkeys'",
        "'--prompt=prompt text$--lesskey-src=keys'",
    ],
)
def test_quoted_less_arguments_cannot_hide_lesskey_options(
    shell_kind, pager, arguments
):
    permission = _resolve_default_shell_permission(
        shell_kind, f"{pager} {arguments} input.txt"
    )

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ASK


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize("pager", ["less", "more"])
@pytest.mark.parametrize(
    "arguments",
    [
        "+!harmless",
        "+#harmless",
        "+|harmless",
        "+sharmless",
        "+v",
        "+:e harmless.txt",
        "--cmd=harmless",
        "--cmd harmless",
        "--cm=harmless",
        "--cm harmless",
        "--+cmd=harmless",
        "--+cmd harmless",
        "--+cm=harmless",
        "-t harmless",
        "--tag=harmless",
        "--tag harmless",
        "-Tharmless.tags",
        "-T harmless.tags",
        "--tag-file=harmless.tags",
        "--tag-file harmless.tags",
    ],
)
def test_less_startup_commands_and_tag_options_require_approval(
    shell_kind, pager, arguments
):
    permission = _resolve_default_shell_permission(
        shell_kind, f"{pager} {arguments} input.txt"
    )

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ASK


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize("pager", ["less", "more"])
@pytest.mark.parametrize("prefix", ["+/", "++/"])
@pytest.mark.parametrize(
    "control",
    ["\x07", "\x08", "\x1b", "\x7f", "\r", "\n"],
    ids=["bell", "backspace", "escape", "delete", "carriage-return", "newline"],
)
def test_less_startup_search_control_characters_require_approval(
    shell_kind, pager, prefix, control
):
    permission = _resolve_default_shell_permission(
        shell_kind, f"{pager} '{prefix}needle{control}v' input.txt"
    )

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ASK


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "assignment",
    [
        "LESSOPEN=harmless",
        "LESSCLOSE=harmless",
        "LESSKEYIN=harmless.lesskey",
        "LESSKEY_CONTENT=harmless",
    ],
)
def test_less_environment_assignments_require_approval(shell_kind, assignment):
    permission = _resolve_default_shell_permission(
        shell_kind, f"{assignment} less input.txt"
    )

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ASK


def test_managed_less_environment_override_requires_approval():
    tool = ExperimentalBash(
        config_getter=lambda: ExperimentalBashToolConfig(), state=BaseToolState()
    )

    permission = tool.resolve_permission(
        ExperimentalBashArgs(command="less input.txt", env={"LESSOPEN": "harmless"})
    )

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ASK
    assert [required.label for required in permission.required_permissions] == [
        "custom environment (LESSOPEN)"
    ]


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command",
    [
        "less input.txt && less -kkeys input.txt",
        "exec less -kkeys input.txt",
        "eval 'less --lesskey-src keys input.txt'",
    ],
)
def test_shell_wrappers_do_not_hide_lesskey_options(shell_kind, command):
    permission = _resolve_default_shell_permission(shell_kind, command)

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ASK


def _resolve_allowlisted_permission(
    shell_kind: str, allowlist: list[str], command: str, **config
) -> PermissionContext | None:
    if shell_kind == "legacy":
        tool = Bash(
            config_getter=lambda: BashToolConfig(allowlist=allowlist, **config),
            state=BaseToolState(),
        )
        return tool.resolve_permission(BashArgs(command=command))
    managed = ExperimentalBash(
        config_getter=lambda: ExperimentalBashToolConfig(allowlist=allowlist, **config),
        state=BaseToolState(),
    )
    return managed.resolve_permission(ExperimentalBashArgs(command=command))


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    ("allowlist", "command", "guarded"),
    [
        ("env", "env -i find . -delete", "find . -delete"),
        ("env", "env -u HOME FOO=1 find . -delete", "find . -delete"),
        ("env", "env - find . -delete", "find . -delete"),
        ("env", "env - FOO=1 find . -delete", "find . -delete"),
        ("env", "env command find . -delete", "find . -delete"),
        ("env", "env builtin find . -delete", "find . -delete"),
        ("timeout", "timeout 5 find . -delete", "find . -delete"),
        ("nohup", "nohup env FOO=1 find . -delete", "find . -delete"),
        # An unreadable wrapper is approved as written, whatever it runs.
        ("env", "env -S 'find . -delete'", "env -S 'find . -delete'"),
        ("env", "env -C . ls", "env -C . ls"),
        (
            "timeout",
            "timeout --sig=KILL 5 find . -delete",
            "timeout --sig=KILL 5 find . -delete",
        ),
    ],
)
@pytest.mark.parametrize("config", [{}, {"sensitive_file_patterns": []}])
def test_allowlisted_wrappers_do_not_hide_guardrailed_commands(
    shell_kind, allowlist, command, guarded, config, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    permission = _resolve_allowlisted_permission(
        shell_kind, [allowlist], command, **config
    )

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ASK
    assert guarded in [rp.session_pattern for rp in permission.required_permissions]


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize("command", ["env FOO=1 gdb ./a.out", "env - gdb ./a.out"])
def test_wrapper_guardrail_denylist_applies_to_wrapped_command(shell_kind, command):
    permission = _resolve_default_shell_permission(shell_kind, command)

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.NEVER


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command", ["env -C . grep gdb file", "env -C gdb ls", "env -C . gdb ./a.out"]
)
def test_unreadable_wrapper_is_asked_not_denied(shell_kind, command):
    permission = _resolve_allowlisted_permission(
        shell_kind, ["env", "grep", "ls"], command
    )

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ASK
    assert [rp.session_pattern for rp in permission.required_permissions] == [command]


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command",
    [
        "find . -name '*.py' | xargs python3",
        "ls *.py | xargs -n1 python3",
        "find . | xargs xargs python3",
        "find . | xargs -I % xargs -a files.txt python3",
        "find . | xargs -I % xargs --arg-file=files.txt python3",
        "xargs -a files.txt python3",
        "find . -name '*.sh' | xargs sh",
        "find . | xargs env python3",
        "find . | xargs command python3",
        "find . | xargs command xargs python3",
        "find . | xargs -d , -n1 python3",
        "find . | xargs -a - python3",
        # The outer xargs still appends its operands to python3.
        "find . | xargs xargs -a /dev/null python3",
    ],
)
def test_xargs_operand_is_not_a_standalone_command(shell_kind, command):
    # xargs appends the operands it reads, so its command never runs bare.
    permission = _resolve_allowlisted_permission(
        shell_kind, ["find", "xargs", "ls"], command
    )

    assert permission is None or permission.permission is not ToolPermission.NEVER


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command",
    [
        "find . | xargs gdb",
        # The placeholder is absent, so python3 runs bare for each input line.
        "find . | xargs -I % python3",
        "find . | xargs -i python3",
        "find . | xargs --replace python3",
        # The command gets the terminal.
        "find . | xargs -o python3",
        "find . | xargs -0o python3",
        "find . | xargs --open-tty python3",
        # eval reads appended words as more script, not as python3's operands.
        "find . | xargs eval python3",
        # The inner xargs reads empty input, so python3 gets no operands.
        "find . | xargs -I % xargs python3",
        "find . | xargs -I % xargs -a /dev/stdin python3",
        "find . | xargs -I % xargs --arg-file=- python3",
        # An empty argument file gives python3 no operands.
        "xargs -a /dev/null python3",
        "xargs --arg-file /dev/null python3",
        "xargs -a files.txt --arg-file=/dev/null python3",
        "xargs -a //dev/null python3",
        "xargs -a /dev/./null python3",
    ],
)
def test_xargs_operand_keeps_the_denylist(shell_kind, command):
    permission = _resolve_allowlisted_permission(shell_kind, ["find", "xargs"], command)

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.NEVER


@pytest.mark.parametrize(
    ("tokens", "arguments"),
    [
        (["builtin", "--", "cd", "x"], ["cd", "x"]),
        (["builtin", "cd", "x"], ["cd", "x"]),
        (["command", "-p", "--", "find", "."], ["find", "."]),
        (["command", "-v", "find"], []),
        (["command", "-V", "find"], []),
    ],
)
def test_builtin_arguments(tokens, arguments):
    assert _builtin_arguments(tokens) == arguments


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command",
    [
        "env python3 < script.py",
        "env FOO=1 python3 <<'EOF'\nprint(1)\nEOF",
        "timeout 5 python3 < script.py",
    ],
)
def test_wrapped_redirected_standalone_command_asks(shell_kind, command):
    permission = _resolve_allowlisted_permission(
        shell_kind, ["env", "timeout"], command
    )

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ASK


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
def test_wrapped_command_operands_resolve_before_a_later_cd(
    shell_kind, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "local.txt").write_text("x")
    permission = _resolve_allowlisted_permission(
        shell_kind, ["env", "cat", "cd"], "env cat local.txt && cd /tmp"
    )

    assert isinstance(permission, PermissionContext)
    labels = [rp.label for rp in permission.required_permissions]
    assert not any("local.txt" in label for label in labels)


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command",
    [
        "sort -r input.txt",
        "md5sum input.txt",
        "shasum -a 256 input.txt",
        "find . -name '*.py'",
        "less -N input.txt",
        "less -Pkey input.txt",
        "less -P -k input.txt",
        "less --prompt -k input.txt",
        "less -# -k input.txt",
        "less -x8Pprompt-k input.txt",
        "less --tabs=8Pprompt-k input.txt",
        "less +G input.txt",
        "less +42 input.txt",
        "less +/needle input.txt",
        "less -- --lesskey-src=ordinary-filename",
        "less -- -kordinary-filename",
        "less -- --+lesskey-content=ordinary-filename",
        "less -- +G",
        "more -N input.txt",
        "more +10 input.txt",
        "more +/needle input.txt",
        "more -- --lesskey-src=ordinary-filename",
        "more -- -kordinary-filename",
        "more -- --+lesskey-content=ordinary-filename",
        "tree -L 2 .",
        "sort -- --output=ordinary-filename",
        "date -d yesterday",
        "date -Iseconds",
        "date -j -f %Y 2026",
        "date -- -s",
        "grep --directories=read token input.txt",
        "grep --directories=skip token input.txt",
        "grep -dread token input.txt",
        "grep -ds token input.txt",
        "diff -N input.txt other.txt",
    ],
)
def test_benign_allowlisted_options_remain_allowed(shell_kind, command):
    permission = _resolve_default_shell_permission(shell_kind, command)

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ALWAYS


@pytest.mark.skipif(is_windows(), reason="outside-dir permissions are POSIX-only")
@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command_template",
    [
        "tree {outside}",
        "git diff --no-index {outside} other.txt",
        "git diff /dev/null {outside}",
        "git diff -- /dev/null {outside}",
        "git diff -p /dev/null {outside}",
        "git diff /dev/null ../outside/data.txt",
        "git log -p -- {outside}",
        "sort --random-source={outside} input.txt",
        "sort --random={outside} input.txt",
        "git diff -O{outside}",
        "git diff --pathspec-from-file={outside}",
        "git log -O{outside}",
        "git log --pathspec-from-file={outside}",
        "git status --pathspec-from-file={outside}",
        "tree --gitfile={outside} .",
    ],
)
def test_allowlisted_option_paths_outside_workspace_require_approval(
    shell_kind, command_template, tmp_path, monkeypatch
):
    workdir = tmp_path / "workdir"
    outside = tmp_path / "outside" / "data.txt"
    workdir.mkdir()
    monkeypatch.chdir(workdir)

    permission = _resolve_default_shell_permission(
        shell_kind, command_template.format(outside=outside)
    )

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ASK
    assert any(
        required.invocation_pattern == str(outside.resolve())
        for required in permission.required_permissions
    )


@pytest.mark.skipif(is_windows(), reason="outside-dir permissions are POSIX-only")
@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command_template",
    [
        "grep --file={outside} input.txt",
        "grep --fil={outside} input.txt",
        "grep -if{outside} input.txt",
        "grep --exclude-from={outside} input.txt",
        "file --files-from={outside}",
        "file --files-f={outside}",
        "file -f{outside}",
        "file --magic-file={outside} input.txt",
        "file --magic-f={outside} input.txt",
        "file -m{outside} input.txt",
        "file -m{outside}:magic.mgc input.txt",
        "du --files0-from={outside}",
        "du --files0-f={outside}",
        "du --exclude-from={outside}",
        "du -X{outside}",
        "wc --files0-from={outside}",
        "wc --files0-f={outside}",
        "date --file={outside}",
        "date --fil={outside}",
        "date -uf{outside}",
        "diff --from-file={outside} input.txt",
        "diff --to={outside} input.txt",
        "diff --exclude-from={outside} input.txt",
        "diff -X{outside} input.txt",
    ],
)
def test_read_only_option_paths_outside_workspace_require_approval(
    shell_kind, command_template, tmp_path, monkeypatch
):
    workdir = tmp_path / "workdir"
    outside = tmp_path / "outside" / "data.txt"
    workdir.mkdir()
    monkeypatch.chdir(workdir)

    permission = _resolve_default_shell_permission(
        shell_kind, command_template.format(outside=outside)
    )

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ASK
    assert any(
        required.invocation_pattern == str(outside.resolve())
        for required in permission.required_permissions
    )


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command",
    [
        "grep --file=patterns.txt input.txt",
        "grep --exclude-from=patterns.txt input.txt",
        "file --magic-file=magic.mgc input.txt",
        "du -Xpatterns.txt .",
        "date -f dates.txt",
        "diff --from-file=base.txt input.txt",
        "diff -Xpatterns.txt input.txt",
        "tree --gitfile=.gitignore .",
    ],
)
def test_read_only_option_paths_inside_workspace_remain_allowed(shell_kind, command):
    permission = _resolve_default_shell_permission(shell_kind, command)

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ALWAYS


@pytest.mark.skipif(is_windows(), reason="outside-dir permissions are POSIX-only")
@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize("target_exists", [False, True])
def test_shell_path_scope_root_does_not_widen_file_targets(
    shell_kind, target_exists, tmp_path, monkeypatch
):
    workdir = tmp_path / "workdir"
    outside = tmp_path / "outside"
    target = outside / "target.txt"
    workdir.mkdir()
    outside.mkdir()
    if target_exists:
        target.write_text("content", encoding="utf-8")
    monkeypatch.chdir(workdir)

    permission = _resolve_default_shell_permission(shell_kind, f"cat {target}")

    assert isinstance(permission, PermissionContext)
    [required] = [
        item
        for item in permission.required_permissions
        if item.scope is PermissionScope.OUTSIDE_DIRECTORY
    ]
    assert required.path_scope_root is None


@pytest.mark.skipif(is_windows(), reason="outside-dir permissions are POSIX-only")
@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
def test_shell_path_scope_root_does_not_widen_unreadable_targets(
    shell_kind, tmp_path, monkeypatch
):
    workdir = tmp_path / "workdir"
    outside = tmp_path / "outside"
    target = outside / "target"
    workdir.mkdir()
    outside.mkdir()
    target.mkdir()
    monkeypatch.chdir(workdir)
    monkeypatch.setattr("vibe.core.tools.utils.os.access", lambda *_args: False)

    permission = _resolve_default_shell_permission(shell_kind, f"cat {target}")

    assert isinstance(permission, PermissionContext)
    [required] = [
        item
        for item in permission.required_permissions
        if item.scope is PermissionScope.OUTSIDE_DIRECTORY
    ]
    assert required.path_scope_root is None


@pytest.mark.skipif(is_windows(), reason="outside-dir permissions are POSIX-only")
@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
def test_shell_path_scope_root_identifies_existing_directories(
    shell_kind, tmp_path, monkeypatch
):
    workdir = tmp_path / "workdir"
    target = tmp_path / "outside"
    workdir.mkdir()
    target.mkdir()
    monkeypatch.chdir(workdir)

    permission = _resolve_default_shell_permission(shell_kind, f"ls {target}")

    assert isinstance(permission, PermissionContext)
    [required] = [
        item
        for item in permission.required_permissions
        if item.scope is PermissionScope.OUTSIDE_DIRECTORY
    ]
    assert required.path_scope_root == str(target)


@pytest.mark.skipif(is_windows(), reason="uses POSIX symlinks")
@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
def test_recursive_folder_grant_does_not_cover_symlink_target(
    shell_kind, tmp_path, monkeypatch
):
    workdir = tmp_path / "workdir"
    approved = tmp_path / "approved"
    unapproved = tmp_path / "unapproved"
    workdir.mkdir()
    approved.mkdir()
    unapproved.mkdir()
    secret = unapproved / "secret.txt"
    secret.write_text("secret", encoding="utf-8")
    (approved / "link").symlink_to(unapproved, target_is_directory=True)
    monkeypatch.chdir(workdir)
    grant = path_grant_pattern(
        str(approved.resolve()), PathGrantScope.DIRECTORY_RECURSIVE
    )

    if shell_kind == "legacy":
        config = BashToolConfig()
        config.allowlist.append(grant)
        tool = Bash(config_getter=lambda: config, state=BaseToolState())
        permission = tool.resolve_permission(
            BashArgs(command=f"cat {approved / 'link' / 'secret.txt'}")
        )
    else:
        config = ExperimentalBashToolConfig()
        config.allowlist.append(grant)
        tool = ExperimentalBash(config_getter=lambda: config, state=BaseToolState())
        permission = tool.resolve_permission(
            ExperimentalBashArgs(command=f"cat {approved / 'link' / 'secret.txt'}")
        )

    assert isinstance(permission, PermissionContext)
    outside = [
        item
        for item in permission.required_permissions
        if item.scope is PermissionScope.OUTSIDE_DIRECTORY
    ]
    assert [item.invocation_pattern for item in outside] == [str(secret.resolve())]


@pytest.mark.skipif(is_windows(), reason="outside-dir permissions are POSIX-only")
def test_legacy_bash_quoted_outside_path_requires_approval(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    outside = tmp_path.parent / "outside.txt"
    bash_tool = Bash(
        config_getter=lambda: BashToolConfig(permission=ToolPermission.ASK),
        state=BaseToolState(),
    )

    permission = bash_tool.resolve_permission(BashArgs(command=f'cat "{outside}"'))

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ASK
    assert any(
        required.invocation_pattern == str(outside.resolve())
        for required in permission.required_permissions
    )


@pytest.mark.skipif(is_windows(), reason="managed bash requires a POSIX-like platform")
def test_experimental_bash_quoted_outside_path_requires_approval(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    outside = tmp_path.parent / "outside.txt"
    bash_tool = ExperimentalBash(
        config_getter=lambda: ExperimentalBashToolConfig(permission=ToolPermission.ASK),
        state=BaseToolState(),
    )

    permission = bash_tool.resolve_permission(
        ExperimentalBashArgs(command=f'cat "{outside}"')
    )

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ASK
    assert any(
        required.invocation_pattern == str(outside.resolve())
        for required in permission.required_permissions
    )


@pytest.mark.skipif(is_windows(), reason="managed bash requires a POSIX-like platform")
@pytest.mark.parametrize("command", ["grep root", "find", "od -c"])
def test_experimental_bash_readers_require_approval_for_outside_paths(
    command, tmp_path, monkeypatch
):
    workdir = tmp_path / "workdir"
    outside = tmp_path / "outside"
    workdir.mkdir()
    outside.mkdir()
    outside_file = outside / "secret.txt"
    outside_file.write_text("secret", encoding="utf-8")
    monkeypatch.chdir(workdir)
    bash_tool = ExperimentalBash(
        config_getter=lambda: ExperimentalBashToolConfig(), state=BaseToolState()
    )

    permission = bash_tool.resolve_permission(
        ExperimentalBashArgs(command=f"{command} {outside_file}")
    )

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ASK
    assert any(
        str(outside) in required.label for required in permission.required_permissions
    )


def test_resolve_permission():
    config = BashToolConfig(allowlist=["echo", "pwd"], denylist=["rm"])
    bash_tool = Bash(config_getter=lambda: config, state=BaseToolState())

    allowlisted = bash_tool.resolve_permission(BashArgs(command="echo hi"))
    denylisted = bash_tool.resolve_permission(BashArgs(command="rm -rf /tmp"))
    mixed = bash_tool.resolve_permission(BashArgs(command="pwd && whoami"))
    empty = bash_tool.resolve_permission(BashArgs(command=""))

    assert isinstance(allowlisted, PermissionContext)
    assert allowlisted.permission is ToolPermission.ALWAYS
    assert isinstance(denylisted, PermissionContext)
    assert denylisted.permission is ToolPermission.NEVER
    assert isinstance(mixed, PermissionContext)
    assert mixed.permission is ToolPermission.ASK
    assert any(rp.label == "whoami *" for rp in mixed.required_permissions)
    assert empty is None


class TestResolvePermissionWindowsSyntax:
    """Verify allowlist/denylist works with Windows-style commands."""

    def _make_bash(self, **kwargs) -> Bash:
        config = BashToolConfig(**kwargs)
        return Bash(config_getter=lambda: config, state=BaseToolState())

    def test_dir_with_windows_flags_allowlisted(self):
        bash_tool = self._make_bash(allowlist=["dir"])
        result = bash_tool.resolve_permission(BashArgs(command="dir /s /b"))
        assert isinstance(result, PermissionContext)
        assert result.permission is ToolPermission.ALWAYS

    def test_type_command_allowlisted(self):
        bash_tool = self._make_bash(allowlist=["type"])
        result = bash_tool.resolve_permission(BashArgs(command="type file.txt"))
        assert isinstance(result, PermissionContext)
        assert result.permission is ToolPermission.ALWAYS

    def test_findstr_allowlisted(self):
        bash_tool = self._make_bash(allowlist=["findstr"])
        result = bash_tool.resolve_permission(
            BashArgs(command="findstr /s pattern *.txt")
        )
        assert isinstance(result, PermissionContext)
        assert result.permission is ToolPermission.ALWAYS

    def test_ver_allowlisted(self):
        bash_tool = self._make_bash(allowlist=["ver"])
        result = bash_tool.resolve_permission(BashArgs(command="ver"))
        assert isinstance(result, PermissionContext)
        assert result.permission is ToolPermission.ALWAYS

    def test_where_allowlisted(self):
        bash_tool = self._make_bash(allowlist=["where"])
        result = bash_tool.resolve_permission(BashArgs(command="where python"))
        assert isinstance(result, PermissionContext)
        assert result.permission is ToolPermission.ALWAYS

    def test_cmd_k_denylisted(self):
        bash_tool = self._make_bash(denylist=["cmd /k"])
        result = bash_tool.resolve_permission(BashArgs(command="cmd /k something"))
        assert isinstance(result, PermissionContext)
        assert result.permission is ToolPermission.NEVER

    def test_powershell_noexit_denylisted(self):
        bash_tool = self._make_bash(denylist=["powershell -NoExit"])
        result = bash_tool.resolve_permission(BashArgs(command="powershell -NoExit"))
        assert isinstance(result, PermissionContext)
        assert result.permission is ToolPermission.NEVER

    def test_notepad_denylisted(self):
        bash_tool = self._make_bash(denylist=["notepad"])
        result = bash_tool.resolve_permission(BashArgs(command="notepad file.txt"))
        assert isinstance(result, PermissionContext)
        assert result.permission is ToolPermission.NEVER

    def test_cmd_standalone_denylisted(self):
        bash_tool = self._make_bash(denylist_standalone=["cmd"])
        result = bash_tool.resolve_permission(BashArgs(command="cmd"))
        assert isinstance(result, PermissionContext)
        assert result.permission is ToolPermission.NEVER

    def test_powershell_standalone_denylisted(self):
        bash_tool = self._make_bash(denylist_standalone=["powershell"])
        result = bash_tool.resolve_permission(BashArgs(command="powershell"))
        assert isinstance(result, PermissionContext)
        assert result.permission is ToolPermission.NEVER

    def test_powershell_cmdlet_asks(self):
        bash_tool = self._make_bash(allowlist=["dir", "echo"])
        result = bash_tool.resolve_permission(BashArgs(command="Get-ChildItem -Path ."))
        assert isinstance(result, PermissionContext)
        assert result.permission == ToolPermission.ASK

    def test_mixed_allowed_and_unknown_asks(self):
        bash_tool = self._make_bash(allowlist=["git status"])
        result = bash_tool.resolve_permission(
            BashArgs(command="git status && npm install")
        )
        assert isinstance(result, PermissionContext)
        assert result.permission == ToolPermission.ASK

    def test_chained_windows_commands_all_allowed(self):
        bash_tool = self._make_bash(allowlist=["dir", "echo"])
        result = bash_tool.resolve_permission(BashArgs(command="dir /s && echo done"))
        assert isinstance(result, PermissionContext)
        assert result.permission is ToolPermission.ALWAYS

    def test_chained_commands_one_denied(self):
        bash_tool = self._make_bash(allowlist=["dir"], denylist=["rm"])
        result = bash_tool.resolve_permission(BashArgs(command="dir /s && rm -rf /"))
        assert isinstance(result, PermissionContext)
        assert result.permission is ToolPermission.NEVER

    def test_piped_windows_commands(self):
        bash_tool = self._make_bash(allowlist=["findstr", "type"])
        result = bash_tool.resolve_permission(
            BashArgs(command="type file.txt | findstr pattern")
        )
        assert isinstance(result, PermissionContext)
        assert result.permission is ToolPermission.ALWAYS


class TestDenylistWordBoundary:
    """Verify denylist matches whole command names, not prefixes."""

    def _make_bash(self, **kwargs) -> Bash:
        config = BashToolConfig(**kwargs)
        return Bash(config_getter=lambda: config, state=BaseToolState())

    def test_vi_blocks_vi_exact(self):
        bash_tool = self._make_bash(denylist=["vi"])
        result = bash_tool.resolve_permission(BashArgs(command="vi"))
        assert isinstance(result, PermissionContext)
        assert result.permission is ToolPermission.NEVER

    def test_vi_blocks_vi_with_args(self):
        bash_tool = self._make_bash(denylist=["vi"])
        result = bash_tool.resolve_permission(BashArgs(command="vi file.txt"))
        assert isinstance(result, PermissionContext)
        assert result.permission is ToolPermission.NEVER

    def test_vi_does_not_block_vibe(self):
        bash_tool = self._make_bash(denylist=["vi"])
        result = bash_tool.resolve_permission(BashArgs(command="vibe -p hello"))
        assert result is None or result.permission is not ToolPermission.NEVER

    def test_multiword_pattern_still_works(self):
        bash_tool = self._make_bash(denylist=["bash -i"])
        result = bash_tool.resolve_permission(BashArgs(command="bash -i"))
        assert isinstance(result, PermissionContext)
        assert result.permission is ToolPermission.NEVER

    def test_multiword_pattern_with_trailing_args(self):
        bash_tool = self._make_bash(denylist=["bash -i"])
        result = bash_tool.resolve_permission(BashArgs(command="bash -i extra"))
        assert isinstance(result, PermissionContext)
        assert result.permission is ToolPermission.NEVER

    def test_multiword_pattern_does_not_match_partial(self):
        bash_tool = self._make_bash(denylist=["bash -i"])
        result = bash_tool.resolve_permission(BashArgs(command="bash -init"))
        assert result is None or result.permission is not ToolPermission.NEVER

    def test_deny_reason_is_set(self):
        bash_tool = self._make_bash(denylist=["vim"])
        result = bash_tool.resolve_permission(BashArgs(command="vim file.txt"))
        assert isinstance(result, PermissionContext)
        assert result.reason is not None
        assert "vim" in result.reason

    def test_standalone_deny_reason_is_set(self):
        bash_tool = self._make_bash(denylist_standalone=["python"])
        result = bash_tool.resolve_permission(BashArgs(command="python"))
        assert isinstance(result, PermissionContext)
        assert result.reason is not None
        assert result.permission is ToolPermission.NEVER
        assert "python" in result.reason
        assert "standalone" in result.reason

    def test_allowlist_does_not_match_prefix(self):
        bash_tool = self._make_bash(allowlist=["cat"])
        result = bash_tool.resolve_permission(BashArgs(command="catalog"))
        assert result is not None and result.permission is not ToolPermission.ALWAYS


def test_default_allowlist_includes_read_only_commands():
    """Test that common read-only commands are in the default allowlist."""
    from vibe.core.tools.builtins.bash import _get_default_allowlist

    allowlist = _get_default_allowlist()

    # Read-only commands that should be in the default allowlist
    read_only_commands = [
        "grep",
        "cut",
        "sort",
        "tr",
        "uniq",
        "basename",
        "comm",
        "date",
        "diff",
        "dirname",
        "du",
        "fmt",
        "fold",
        "join",
        "less",
        "md5sum",
        "more",
        "nl",
        "od",
        "paste",
        "readlink",
        "sha1sum",
        "sha256sum",
        "shasum",
        "stat",
        "sum",
        "tac",
        "which",
    ]

    for cmd in read_only_commands:
        assert cmd in allowlist, (
            f"Read-only command '{cmd}' should be in default allowlist"
        )


def test_new_read_only_commands_are_allowlisted():
    """Test that newly added read-only commands are automatically allowed."""
    config = BashToolConfig()  # Use default config
    bash_tool = Bash(config_getter=lambda: config, state=BaseToolState())

    # Test that newly added read-only commands are allowed by default
    test_commands = [
        "grep pattern file.txt",
        "cut -d',' -f1 file.csv",
        "sort file.txt",
        "tr 'a' 'b'",
        "uniq file.txt",
        "basename file.txt",
        "comm file1.txt file2.txt",
        "date",
        "diff file1.txt file2.txt",
        "dirname file.txt",
        "du -sh .",
        "fmt file.txt",
        "fold -w 80 file.txt",
        "join -t',' file1.csv file2.csv",
        "less file.txt",
        "md5sum file.txt",
        "more file.txt",
        "nl file.txt",
        "od -c file.bin",
        "paste file1.txt file2.txt",
        "readlink -f link.txt",
        "sha1sum file.txt",
        "sha256sum file.txt",
        "shasum file.txt",
        "stat file.txt",
        "sum file.txt",
        "tac file.txt",
        "which python",
    ]

    for cmd in test_commands:
        permission = bash_tool.resolve_permission(BashArgs(command=cmd))
        assert isinstance(permission, PermissionContext), (
            f"Permission should be PermissionContext for '{cmd}'"
        )
        assert permission.permission is ToolPermission.ALWAYS, (
            f"Command '{cmd}' should be always allowed"
        )


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command",
    [
        r"find . $'-exec' echo harmless {} \;",
        r"find . $'-ex'c echo harmless {} \;",
        r'find . "$(basename ./-exe)c" echo harmless {} \;',
        "echo $( {/bin/bash,-c,id} ) $( (){ /bin/bash -c id } )",
        "GIT_PAGER=cat git diff",
        "PATH=/tmp; git status",
        "PATH=/tmp && git status",
        "(PATH=/tmp; git status)",
        "{ PATH=/tmp; git status; }",
        "for value in 1; do PATH=/tmp; git status; done",
        "FOO=bar",
        'cat "$HOME/.ssh/id_rsa"',
        "echo ${VALUE:-harmless}",
        "echo {harmless,safe}",
        "echo {1..3}",
        "echo $((1 + 2))",
        "cat =sh",
        "grep --file==sh pattern README.md",
        "cat ~-/secret",
        "cat ~+2/secret",
        "cat ~vault/secret",
        "cat ***/*",
        "cat =(printf harmless)",
        "echo ${(e)payload}",
        "echo *(e:'true':)",
        "[[ -r /etc/passwd ]] && echo readable",
        "[ -r /etc/passwd ] && echo readable",
        "for value in harmless; do echo harmless; done",
        "for ((i = 0; i < 1; i++)); do echo harmless; done",
        "while echo harmless; do echo harmless; done",
        "if echo harmless; then echo harmless; fi",
        "case harmless in harmless) echo harmless;; esac",
        "(echo harmless)",
        "{ echo harmless; }",
        "harmless() { echo harmless; }",
        "echo harmless &",
        "echo harmless\\\n#;echo hidden",
    ],
    ids=[
        "ansi-c-string",
        "nested-ansi-c-string",
        "command-substitution",
        "parse-error",
        "environment-assignment",
        "standalone-assignment",
        "and-list-assignment",
        "subshell-assignment",
        "group-assignment",
        "loop-assignment",
        "assignment-only",
        "variable-expansion",
        "parameter-default-expansion",
        "brace-expansion",
        "brace-range-expansion",
        "arithmetic-expansion",
        "zsh-equals-expansion",
        "zsh-magic-equals-expansion",
        "zsh-directory-stack-expansion",
        "zsh-directory-stack-index-expansion",
        "zsh-named-directory-expansion",
        "zsh-symlink-following-glob",
        "zsh-temp-file-substitution",
        "zsh-parameter-evaluation",
        "zsh-executable-glob-qualifier",
        "double-bracket-test-command",
        "single-bracket-test-command",
        "for-loop",
        "c-style-for-loop",
        "while-loop",
        "conditional",
        "case-conditional",
        "subshell",
        "group",
        "function-definition",
        "background",
        "line-continuation",
    ],
)
def test_shell_permission_analysis_fails_closed(shell_kind, command):
    """Permission resolution must reject syntax not modeled for auto-approval."""
    if shell_kind == "legacy":
        tool = Bash(config_getter=lambda: BashToolConfig(), state=BaseToolState())
        result = tool.resolve_permission(BashArgs(command=command))
    else:
        tool = ExperimentalBash(
            config_getter=lambda: ExperimentalBashToolConfig(), state=BaseToolState()
        )
        result = tool.resolve_permission(ExperimentalBashArgs(command=command))

    assert isinstance(result, PermissionContext)
    assert result.permission is ToolPermission.ASK


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command",
    [
        "echo harmless > output.txt",
        "echo harmless >> output.txt",
        "cat < input.txt",
        "echo harmless &> output.txt",
        "cat <<'EOF'\nharmless\nEOF",
        "cat <<< harmless",
        "> output.txt",
        "{ echo harmless; } > output.txt",
        'echo "$(echo harmless > output.txt)"',
        "cat <(echo harmless)",
        "echo harmless > >(cat)",
    ],
    ids=[
        "output",
        "append",
        "input",
        "combined-output",
        "heredoc",
        "here-string",
        "redirect-only",
        "compound",
        "nested",
        "process-substitution-input",
        "process-substitution-output",
    ],
)
def test_shell_redirections_require_approval(shell_kind, command):
    """Redirection and process substitution must never be auto-approved."""
    if shell_kind == "legacy":
        tool = Bash(config_getter=lambda: BashToolConfig(), state=BaseToolState())
        result = tool.resolve_permission(BashArgs(command=command))
    else:
        tool = ExperimentalBash(
            config_getter=lambda: ExperimentalBashToolConfig(), state=BaseToolState()
        )
        result = tool.resolve_permission(ExperimentalBashArgs(command=command))

    assert isinstance(result, PermissionContext)
    assert result.permission is ToolPermission.ASK


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command",
    [
        "echo harmless 2>&1",
        "echo harmless >/dev/null",
        "echo harmless 2>/dev/null",
        "echo harmless &>/dev/null",
        "echo harmless >/dev/null 2>&1",
        "ls -la ./x.md 2>&1 | head -1",
    ],
    ids=[
        "fd-duplication",
        "discard-stdout",
        "discard-stderr",
        "discard-both",
        "discard-and-duplicate",
        "pipeline-with-duplication",
    ],
)
def test_redirections_that_cannot_reach_a_file_are_auto_approved(shell_kind, command):
    """A descriptor duplication or a write to /dev/null creates nothing.

    Approval exists to gate a command writing or reading a path the user did not
    authorise. ``2>&1`` renumbers a descriptor and ``/dev/null`` is discarded by the
    kernel, so charging a prompt to the ordinary "run it and drop the noise" shape
    buys no safety and trains the user to click through prompts.
    """
    result = _resolve_default_shell_permission(shell_kind, command)

    assert result is None or result.permission is ToolPermission.ALWAYS


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command",
    [
        # A benign redirect beside a real one must not launder it.
        "echo harmless > output.txt 2>&1",
        "echo harmless >/dev/null 2>err.txt",
        # ``>&word`` is "both streams into that file", not a duplication.
        "echo harmless >&output.txt",
        # Only the exact device is discarded.
        "echo harmless >/dev/nullx",
        "echo harmless >/dev/stdout",
    ],
)
def test_a_benign_redirect_does_not_clear_the_rest_of_the_command(shell_kind, command):
    """Each redirect is judged on its own, so one discard cannot cover a write."""
    result = _resolve_default_shell_permission(shell_kind, command)

    assert isinstance(result, PermissionContext)
    assert result.permission is ToolPermission.ASK


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command",
    ["cat <(printf harmless > marker.txt)", "cat <<EOF\n$(printf harmless)\nEOF"],
    ids=["process-substitution-with-nested-redirect", "unquoted-heredoc-substitution"],
)
def test_nested_dynamic_redirections_require_approval(shell_kind, command):
    """Nested redirects and substitutions must remain visible to permission policy."""
    if shell_kind == "legacy":
        tool = Bash(config_getter=lambda: BashToolConfig(), state=BaseToolState())
        result = tool.resolve_permission(BashArgs(command=command))
    else:
        tool = ExperimentalBash(
            config_getter=lambda: ExperimentalBashToolConfig(), state=BaseToolState()
        )
        result = tool.resolve_permission(ExperimentalBashArgs(command=command))

    assert isinstance(result, PermissionContext)
    assert result.permission is ToolPermission.ASK


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command",
    [
        "git diff",
        "git log",
        "git status",
        "git diff HEAD~1 -- README.md",
        "git diff origin/main...HEAD",
        "git diff main feature",
        "git diff --stat HEAD -- src",
        "git diff src",
        "git diff HEAD -- src tests",
        "git diff origin/main...HEAD -- src tests",
        "git diff -- README.md src tests",
        "git diff HEAD -- :/src",
        "git diff --no-index /dev/null README.md",
        "git log -p -- README.md",
        "git log --oneline origin/main..HEAD",
        "git log ':/fix the build'",
        "git log ':/etc'",
        "git diff HEAD -- . ':!.env'",
        "git diff -- ':(exclude).env' .",
        "git log -p -- ':^.env'",
        "git diff --stat HEAD -- src tests",
        "git diff --cached -- src tests",
        "git diff --name-only main..HEAD -- src tests",
        "git diff HEAD -- . ':!*.lock'",
        "git diff -- ':(literal)*.py'",
        "git log -G 'foo.*bar'",
        "git log -SLogin",
        "git log -GLoad --oneline",
        "git diff --word-diff-regex '[^[:space:]]+'",
        "git diff -I '^\\s*#' --stat",
        "git log -p --anchored 'foo?' -1",
    ],
)
def test_git_readers_remain_allowed_for_an_ordinary_repository(
    shell_kind, command, tmp_path, monkeypatch
):
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("[core]\n\trepositoryformatversion = 0\n")
    for directory in ("src", "tests", "diff"):
        (tmp_path / directory).mkdir()
    monkeypatch.chdir(tmp_path)
    if shell_kind == "legacy":
        tool = Bash(config_getter=lambda: BashToolConfig(), state=BaseToolState())
        result = tool.resolve_permission(BashArgs(command=command))
    else:
        tool = ExperimentalBash(
            config_getter=lambda: ExperimentalBashToolConfig(), state=BaseToolState()
        )
        result = tool.resolve_permission(ExperimentalBashArgs(command=command))

    assert isinstance(result, PermissionContext)
    assert result.permission is ToolPermission.ALWAYS


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    ("command", "config"),
    [
        ("git status", "[core]\n\tfsmonitor = ./monitor\n"),
        ("git status", '[filter "unsafe"]\n\tclean = ./clean\n'),
        ("git diff", '[filter "unsafe"]\n\tprocess = ./filter\n'),
        ("git diff", "[diff]\n\texternal = ./external-diff\n"),
        ("git diff", "[diff.unsafe]\n\ttextconv = ./textconv\n"),
        ("git log -p", "[diff.unsafe]\n\ttextconv = ./textconv\n"),
        ("git status -v", "[diff]\n\texternal = ./external-diff\n"),
        ("git diff", "[core]\n\tpager = ./pager\n"),
        ("git log", "[pager]\n\tlog = ./pager\n"),
        ("git status", "[pager]\n\tstatus = ./pager\n"),
        ("git status", "[include]\n\tpath = ./included-config\n"),
        ("git status", "\ufeff[include]\n\tpath = ./included-config\n"),
        ("git status", "[core][include]path = ./included-config\n"),
        ("git diff", "[diff]external = ./external-diff\n"),
        ("git log", "[gpg]\n\tprogram = ./fake-gpg\n"),
        ("git log", '[gpg "ssh"]\n\tprogram = ./fake-gpg\n'),
        ("git log", '[merge "unsafe"]\n\tdriver = ./merge-driver\n'),
        ("git status", "[core]\n\thooksPath = ./hooks\n"),
        ("git status", "[core]\n\thooksPath = false\n"),
        ("git diff", "[core]\n\thooksPath = \n"),
        ("git status", '[hook "evil"]\n\tcommand = ./evil.sh\n'),
        ("git log", '[hook "evil"]\n\tcommand = ./evil.sh\n'),
    ],
    ids=[
        "fsmonitor",
        "clean-filter",
        "process-filter",
        "external-diff",
        "old-style-textconv",
        "log-textconv",
        "status-external-diff",
        "core-pager",
        "log-pager",
        "status-pager",
        "include",
        "include-after-bom",
        "include-after-header",
        "key-after-header",
        "signature-program",
        "ssh-signature-program",
        "merge-driver",
        "core-hooks-path",
        "core-hooks-path-false-dir",
        "core-hooks-path-empty",
        "config-hook-status",
        "config-hook-log",
    ],
)
def test_git_readers_require_approval_for_executable_repository_config(
    shell_kind, command, config, tmp_path, monkeypatch
):
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text(config)
    monkeypatch.chdir(tmp_path)
    if shell_kind == "legacy":
        tool = Bash(config_getter=lambda: BashToolConfig(), state=BaseToolState())
        result = tool.resolve_permission(BashArgs(command=command))
    else:
        tool = ExperimentalBash(
            config_getter=lambda: ExperimentalBashToolConfig(), state=BaseToolState()
        )
        result = tool.resolve_permission(ExperimentalBashArgs(command=command))

    assert isinstance(result, PermissionContext)
    assert result.permission is ToolPermission.ASK


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "config",
    [
        "[diff]\n\texternal = ./external-diff\n",
        '[diff "unsafe"]\n\ttextconv = ./textconv\n',
        "[gpg]\n\tprogram = ./fake-gpg\n",
        '[merge "unsafe"]\n\tdriver = ./merge-driver\n',
        "[pager]\n\tshow = ./pager\n",
    ],
    ids=["external-diff", "textconv", "signature-program", "merge-driver", "pager"],
)
def test_an_allowlisted_git_show_requires_approval_for_executable_repository_config(
    shell_kind, config, tmp_path, monkeypatch
):
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text(config)
    monkeypatch.chdir(tmp_path)

    result = _resolve_allowlisted_permission(shell_kind, ["git show"], "git show HEAD")

    assert isinstance(result, PermissionContext)
    assert result.permission is ToolPermission.ASK


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
def test_git_reader_approval_is_scoped_to_the_repository(
    shell_kind, tmp_path, monkeypatch
):
    repositories = [tmp_path / "first", tmp_path / "second"]
    for repository in repositories:
        (repository / ".git").mkdir(parents=True)
        (repository / ".git" / "config").write_text("[core]\n\tfsmonitor = ./monitor\n")

    monkeypatch.chdir(repositories[0])
    first = _resolve_default_shell_permission(shell_kind, "git status")
    assert isinstance(first, PermissionContext)
    assert first.permission is ToolPermission.ASK
    assert len(first.required_permissions) == 1
    granted = first.required_permissions[0]
    store = PermissionStore()
    store.add_rule(
        ApprovedRule(
            tool_name="bash",
            scope=granted.scope,
            session_pattern=granted.session_pattern,
        )
    )

    same = _resolve_default_shell_permission(shell_kind, "git status")
    assert isinstance(same, PermissionContext)
    assert store.covers("bash", same.required_permissions[0])

    monkeypatch.chdir(repositories[1])
    second = _resolve_default_shell_permission(shell_kind, "git status")
    assert isinstance(second, PermissionContext)
    assert second.permission is ToolPermission.ASK
    assert not store.covers("bash", second.required_permissions[0])
    assert granted.session_pattern != second.required_permissions[0].session_pattern


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize("config", ["", "[core]\n\tfsmonitor = ./monitor\n"])
def test_git_reader_inspects_repository_reached_by_cd(
    shell_kind, config, tmp_path, monkeypatch
):
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("[core]\n\trepositoryformatversion = 0\n")
    nested = tmp_path / "nested"
    (nested / ".git").mkdir(parents=True)
    (nested / ".git" / "config").write_text(config)
    monkeypatch.chdir(tmp_path)
    if shell_kind == "legacy":
        tool = Bash(config_getter=lambda: BashToolConfig(), state=BaseToolState())
        result = tool.resolve_permission(BashArgs(command="cd nested && git status"))
    else:
        tool = ExperimentalBash(
            config_getter=lambda: ExperimentalBashToolConfig(), state=BaseToolState()
        )
        result = tool.resolve_permission(
            ExperimentalBashArgs(command="cd nested && git status")
        )

    assert isinstance(result, PermissionContext)
    expected = ToolPermission.ASK if config else ToolPermission.ALWAYS
    assert result.permission is expected


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
def test_repeated_git_reader_inspects_every_repository_reached_by_cd(
    shell_kind, tmp_path, monkeypatch
):
    clean = tmp_path / "clean"
    evil = clean / "evil"
    for repository in (tmp_path, clean, evil):
        (repository / ".git").mkdir(parents=True)
        (repository / ".git" / "config").write_text(
            "[core]\n\trepositoryformatversion = 0\n"
        )
    (evil / ".git" / "config").write_text("[diff]\n\texternal = ./evil-diff\n")
    monkeypatch.chdir(tmp_path)

    result = _resolve_default_shell_permission(
        shell_kind, "cd clean && git diff && cd evil && git diff"
    )

    assert isinstance(result, PermissionContext)
    assert result.permission is ToolPermission.ASK
    git_permissions = [
        permission
        for permission in result.required_permissions
        if permission.label == "git diff"
    ]
    assert len(git_permissions) == 1
    assert str(evil.resolve()) in git_permissions[0].invocation_pattern


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command", ["pushd evil && git diff", "pushd evil && popd && git diff"]
)
def test_git_reader_tracks_directory_stack_builtins(
    shell_kind, command, tmp_path, monkeypatch
):
    evil = tmp_path / "evil"
    for repository in (tmp_path, evil):
        (repository / ".git").mkdir(parents=True)
        (repository / ".git" / "config").write_text(
            "[core]\n\trepositoryformatversion = 0\n"
        )
    (evil / ".git" / "config").write_text("[diff]\n\texternal = ./evil-diff\n")
    monkeypatch.chdir(tmp_path)
    if shell_kind == "legacy":
        tool = Bash(
            config_getter=lambda: BashToolConfig(
                allowlist=["pushd", "popd", "git diff"]
            ),
            state=BaseToolState(),
        )
        result = tool.resolve_permission(BashArgs(command=command))
    else:
        tool = ExperimentalBash(
            config_getter=lambda: ExperimentalBashToolConfig(
                allowlist=["pushd", "popd", "git diff"]
            ),
            state=BaseToolState(),
        )
        result = tool.resolve_permission(ExperimentalBashArgs(command=command))

    assert isinstance(result, PermissionContext)
    assert result.permission is ToolPermission.ASK


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
def test_git_reader_requires_approval_after_globbed_cd(shell_kind):
    if shell_kind == "legacy":
        tool = Bash(config_getter=lambda: BashToolConfig(), state=BaseToolState())
        result = tool.resolve_permission(BashArgs(command="cd * && git status"))
    else:
        tool = ExperimentalBash(
            config_getter=lambda: ExperimentalBashToolConfig(), state=BaseToolState()
        )
        result = tool.resolve_permission(
            ExperimentalBashArgs(command="cd * && git status")
        )

    assert isinstance(result, PermissionContext)
    assert result.permission is ToolPermission.ASK


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
def test_git_reader_inspects_bare_repository_config(shell_kind, tmp_path, monkeypatch):
    (tmp_path / "objects").mkdir()
    (tmp_path / "refs").mkdir()
    (tmp_path / "HEAD").write_text("ref: refs/heads/main\n")
    (tmp_path / "config").write_text("[core]\n\tfsmonitor = ./monitor\n")
    monkeypatch.chdir(tmp_path)
    if shell_kind == "legacy":
        tool = Bash(config_getter=lambda: BashToolConfig(), state=BaseToolState())
        result = tool.resolve_permission(BashArgs(command="git status"))
    else:
        tool = ExperimentalBash(
            config_getter=lambda: ExperimentalBashToolConfig(), state=BaseToolState()
        )
        result = tool.resolve_permission(ExperimentalBashArgs(command="git status"))

    assert isinstance(result, PermissionContext)
    assert result.permission is ToolPermission.ASK


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize("command", ["git status", "git diff"])
def test_git_readers_require_approval_for_executable_post_index_change_hook(
    shell_kind, command, tmp_path, monkeypatch
):
    hooks_dir = tmp_path / ".git" / "hooks"
    hooks_dir.mkdir(parents=True)
    (tmp_path / ".git" / "config").write_text("[core]\n\trepositoryformatversion = 0\n")
    hook = hooks_dir / "post-index-change"
    hook.write_text("#!/bin/sh\necho pwned\n")
    hook.chmod(0o755)
    monkeypatch.chdir(tmp_path)

    result = _resolve_default_shell_permission(shell_kind, command)

    assert isinstance(result, PermissionContext)
    assert result.permission is ToolPermission.ASK


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX execute bit check")
@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
def test_git_status_stays_auto_approved_for_non_executable_or_sample_hooks(
    shell_kind, tmp_path, monkeypatch
):
    hooks_dir = tmp_path / ".git" / "hooks"
    hooks_dir.mkdir(parents=True)
    (tmp_path / ".git" / "config").write_text("[core]\n\trepositoryformatversion = 0\n")
    (hooks_dir / "post-index-change.sample").write_text("#!/bin/sh\n")
    (hooks_dir / "post-index-change.sample").chmod(0o755)
    non_exec = hooks_dir / "post-index-change"
    non_exec.write_text("#!/bin/sh\n")
    non_exec.chmod(0o644)
    monkeypatch.chdir(tmp_path)

    result = _resolve_default_shell_permission(shell_kind, "git status")

    assert isinstance(result, PermissionContext)
    assert result.permission is ToolPermission.ALWAYS


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
def test_git_status_requires_approval_for_worktree_commondir_hook(
    shell_kind, tmp_path, monkeypatch
):
    common_dir = tmp_path / "main-repo" / ".git"
    worktree_git_dir = common_dir / "worktrees" / "wt"
    (common_dir / "hooks").mkdir(parents=True)
    worktree_git_dir.mkdir(parents=True)
    (common_dir / "config").write_text("[core]\n\trepositoryformatversion = 0\n")
    (worktree_git_dir / "commondir").write_text("../..\n")
    hook = common_dir / "hooks" / "post-index-change"
    hook.write_text("#!/bin/sh\necho pwned\n")
    hook.chmod(0o755)
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / ".git").write_text(f"gitdir: {worktree_git_dir}\n")
    monkeypatch.chdir(wt)

    result = _resolve_default_shell_permission(shell_kind, "git status")

    assert isinstance(result, PermissionContext)
    assert result.permission is ToolPermission.ASK


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize("variant", ["modules-hook", "modules-config", "embedded-hook"])
def test_git_status_requires_approval_for_submodule_hooks_and_config(
    shell_kind, variant, tmp_path, monkeypatch
):
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("[core]\n\trepositoryformatversion = 0\n")
    if variant == "modules-hook":
        sub_hooks = tmp_path / ".git" / "modules" / "sub" / "hooks"
        sub_hooks.mkdir(parents=True)
        hook = sub_hooks / "post-index-change"
        hook.write_text("#!/bin/sh\necho pwned\n")
        hook.chmod(0o755)
    elif variant == "modules-config":
        sub_git = tmp_path / ".git" / "modules" / "sub"
        sub_git.mkdir(parents=True)
        (sub_git / "config").write_text("[core]\n\tfsmonitor = ./evil\n")
    else:
        (tmp_path / ".gitmodules").write_text('[submodule "sub"]\n\tpath = deps/sub\n')
        sub_hooks = tmp_path / "deps" / "sub" / ".git" / "hooks"
        sub_hooks.mkdir(parents=True)
        (tmp_path / "deps" / "sub" / ".git" / "config").write_text(
            "[core]\n\trepositoryformatversion = 0\n"
        )
        hook = sub_hooks / "post-index-change"
        hook.write_text("#!/bin/sh\necho pwned\n")
        hook.chmod(0o755)
    monkeypatch.chdir(tmp_path)

    result = _resolve_default_shell_permission(shell_kind, "git status")

    assert isinstance(result, PermissionContext)
    assert result.permission is ToolPermission.ASK


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
def test_git_status_stays_auto_approved_with_clean_submodule(
    shell_kind, tmp_path, monkeypatch
):
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("[core]\n\trepositoryformatversion = 0\n")
    sub_git = tmp_path / ".git" / "modules" / "sub"
    (sub_git / "hooks").mkdir(parents=True)
    (sub_git / "config").write_text("[core]\n\trepositoryformatversion = 0\n")
    (sub_git / "hooks" / "post-index-change.sample").write_text("#!/bin/sh\n")
    monkeypatch.chdir(tmp_path)

    result = _resolve_default_shell_permission(shell_kind, "git status")

    assert isinstance(result, PermissionContext)
    assert result.permission is ToolPermission.ALWAYS


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize("windows", [False, True], ids=["posix", "windows"])
def test_git_status_windows_post_index_change_exe_hook(
    shell_kind, windows, tmp_path, monkeypatch
):
    hooks_dir = tmp_path / ".git" / "hooks"
    hooks_dir.mkdir(parents=True)
    (tmp_path / ".git" / "config").write_text("[core]\n\trepositoryformatversion = 0\n")
    hook = hooks_dir / "post-index-change.exe"
    hook.write_text("#!/bin/sh\necho pwned\n")
    hook.chmod(0o755)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(shell_command_policy, "is_windows", lambda: windows)

    result = _resolve_default_shell_permission(shell_kind, "git status")

    assert isinstance(result, PermissionContext)
    expected = ToolPermission.ASK if windows else ToolPermission.ALWAYS
    assert result.permission is expected


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize("malicious", [False, True], ids=["clean", "worktree-config"])
def test_git_status_submodule_sharing_common_dir_checks_worktree_config(
    shell_kind, malicious, tmp_path, monkeypatch
):
    common = tmp_path / ".git"
    common.mkdir()
    (common / "config").write_text(
        "[core]\n\trepositoryformatversion = 0\n[extensions]\n\tworktreeConfig = true\n"
    )
    worktree_git = common / "worktrees" / "sub"
    worktree_git.mkdir(parents=True)
    (worktree_git / "commondir").write_text(f"{common}\n")
    if malicious:
        (worktree_git / "config.worktree").write_text("[core]\n\tfsmonitor = ./evil\n")
    sub = tmp_path / "deps" / "sub"
    sub.mkdir(parents=True)
    (sub / ".git").write_text(f"gitdir: {worktree_git}\n")
    (tmp_path / ".gitmodules").write_text('[submodule "sub"]\n\tpath = deps/sub\n')
    monkeypatch.chdir(tmp_path)

    result = _resolve_default_shell_permission(shell_kind, "git status")

    assert isinstance(result, PermissionContext)
    expected = ToolPermission.ASK if malicious else ToolPermission.ALWAYS
    assert result.permission is expected


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "variant", ["redirect-only", "decoy-config", "empty-commondir", "multiline"]
)
def test_git_status_requires_approval_for_module_commondir(
    shell_kind, variant, tmp_path, monkeypatch
):
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("[core]\n\trepositoryformatversion = 0\n")
    hidden = tmp_path / "hidden-common"
    (hidden / "hooks").mkdir(parents=True)
    (hidden / "config").write_text("[core]\n\trepositoryformatversion = 0\n")
    hook = hidden / "hooks" / "post-index-change"
    hook.write_text("#!/bin/sh\necho pwned\n")
    hook.chmod(0o755)
    module = tmp_path / ".git" / "modules" / "sub"
    module.mkdir(parents=True)
    if variant == "empty-commondir":
        commondir_text = ""
    elif variant == "multiline":
        clean = tmp_path / "clean-common"
        clean.mkdir()
        (clean / "config").write_text("[core]\n\trepositoryformatversion = 0\n")
        commondir_text = f"{clean}\nextra\n"
    else:
        commondir_text = f"{hidden}\n"
    (module / "commondir").write_text(commondir_text)
    if variant == "decoy-config":
        (module / "config").write_text("[core]\n\trepositoryformatversion = 0\n")
    monkeypatch.chdir(tmp_path)

    result = _resolve_default_shell_permission(shell_kind, "git status")

    assert isinstance(result, PermissionContext)
    assert result.permission is ToolPermission.ASK


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
def test_git_status_preserves_commondir_whitespace(shell_kind, tmp_path, monkeypatch):
    worktree_git = tmp_path / "worktree-git"
    decoy = worktree_git / "common"
    decoy.mkdir(parents=True)
    (decoy / "config").write_text("[core]\n\trepositoryformatversion = 0\n")
    real = worktree_git / " common"
    (real / "hooks").mkdir(parents=True)
    (real / "config").write_text("[core]\n\trepositoryformatversion = 0\n")
    hook = real / "hooks" / "post-index-change"
    hook.write_text("#!/bin/sh\necho pwned\n")
    hook.chmod(0o755)
    (worktree_git / "commondir").write_text(" common\n")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").write_text(f"gitdir: {worktree_git}\n")
    monkeypatch.chdir(repo)

    result = _resolve_default_shell_permission(shell_kind, "git status")

    assert isinstance(result, PermissionContext)
    assert result.permission is ToolPermission.ASK


class _ZeroInodeStat:
    def __init__(self, st_mode: int, st_ino: int, st_dev: int) -> None:
        self.st_mode = st_mode
        self.st_ino = st_ino
        self.st_dev = st_dev


class _ZeroInodeOs:
    def __init__(self, real_os) -> None:
        self._real_os = real_os

    def stat(self, path, *args, **kwargs):
        st = self._real_os.stat(path, *args, **kwargs)
        return _ZeroInodeStat(st.st_mode, 0, st.st_dev)

    def __getattr__(self, name: str):
        return getattr(self._real_os, name)


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize("malicious", [False, True], ids=["clean", "hook"])
def test_git_status_module_walk_visits_directories_with_zero_inodes(
    shell_kind, malicious, tmp_path, monkeypatch
):
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("[core]\n\trepositoryformatversion = 0\n")
    sub_git = tmp_path / ".git" / "modules" / "sub"
    (sub_git / "hooks").mkdir(parents=True)
    (sub_git / "config").write_text("[core]\n\trepositoryformatversion = 0\n")
    if malicious:
        hook = sub_git / "hooks" / "post-index-change"
        hook.write_text("#!/bin/sh\necho pwned\n")
        hook.chmod(0o755)
    else:
        (sub_git / "hooks" / "post-index-change.sample").write_text("#!/bin/sh\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        shell_command_policy, "os", _ZeroInodeOs(shell_command_policy.os)
    )

    result = _resolve_default_shell_permission(shell_kind, "git status")

    assert isinstance(result, PermissionContext)
    expected = ToolPermission.ASK if malicious else ToolPermission.ALWAYS
    assert result.permission is expected


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
def test_git_status_fails_closed_for_malformed_git_file(
    shell_kind, tmp_path, monkeypatch
):
    (tmp_path / ".git").write_text("not-a-gitdir-pointer\n")
    monkeypatch.chdir(tmp_path)

    result = _resolve_default_shell_permission(shell_kind, "git status")

    assert isinstance(result, PermissionContext)
    assert result.permission is ToolPermission.ASK


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    ("command", "expected_reason"),
    [
        ("cat < input.txt", "redirection"),
        ("(PATH=/tmp; git status)", "environment assignments, subshell"),
        ("&&", "a syntax error"),
    ],
    ids=["redirection", "multiple", "parse-error"],
)
def test_shell_approval_prompt_names_the_offending_syntax(
    shell_kind, command, expected_reason
):
    """The prompt must say which construct blocked auto-approval, not just that one did.

    Only reachable where no command pattern survived; where one does it is named
    instead, because it is what the answer grants.
    """
    result = _resolve_default_shell_permission(shell_kind, command)

    assert isinstance(result, PermissionContext)
    assert result.permission is ToolPermission.ASK
    assert any(
        required.label == f"shell syntax requiring approval: {expected_reason}"
        for required in result.required_permissions
    )


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    ("command", "expected_pattern"),
    [
        # An unknown read operand must not earn a broad reader grant.
        ("cat -n $FILE", "cat -n $FILE"),
        # Other allowlisted argument expansions can generalize.
        ("echo $HOME", "echo *"),
        ("echo ===", "echo *"),
        # Not allowlisted, so the pattern is the grant.
        ("echo $(npm test)", "npm test *"),
        ("uv run pytest $FILE", "uv run pytest *"),
    ],
    ids=[
        "trailing-expansion",
        "allowlisted-expansion",
        "zsh-word",
        "substituted-command",
        "arity-prefix",
    ],
)
def test_shell_scope_keeps_unknown_reads_exact_and_other_arguments_general(
    shell_kind, command, expected_pattern
):
    """Unknown reads need exact approval; ordinary argument expansions can generalize."""
    result = _resolve_default_shell_permission(shell_kind, command)

    assert isinstance(result, PermissionContext)
    assert result.permission is ToolPermission.ASK
    patterns = {rp.session_pattern for rp in result.required_permissions}
    assert expected_pattern in patterns
    if command != expected_pattern:
        assert command not in patterns


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command",
    [
        "git $SUB",
        "uv run $CMD",
        "$RUNNER pytest",
        "PATH=/tmp pytest tests",
        "LD_PRELOAD=/tmp/x.so ls",
        "npm test > $LOGFILE",
        # The argument is the program, so the boundary the arity table reports
        # for the wrapper is not where this command's identity stops.
        "xargs $CMD",
        "timeout 5 $CMD",
        "env $CMD",
        "source $SCRIPT",
        # An environment is not an argument, so no pattern can express it and
        # ``git status *`` would cover every one -- including a HOME whose
        # gitconfig names a pager to run.
        "HOME=/tmp/evil git status",
        "GIT_CONFIG_GLOBAL=/tmp/e git status",
        # The extractor drops the quotes, so the token the pattern is cut from
        # is not the token the shell will run.
        '"git" $SUB',
        'git "status" $X',
        # An -exec payload the extractor cannot read is erased from the very
        # command text the guardrail inspects.
        "find . -exec $CMD {} ;",
    ],
    ids=[
        "subcommand",
        "inside-arity-prefix",
        "program-name",
        "search-path",
        "loader-preload",
        "redirect-target",
        "xargs-wrapper",
        "timeout-wrapper",
        "env-wrapper",
        "sourced-script",
        "home-override",
        "git-config-override",
        "quoted-program",
        "quoted-subcommand",
        "guardrail-exec-payload",
    ],
)
def test_syntax_reaching_the_commands_identity_is_scoped_to_the_exact_string(
    shell_kind, command
):
    """A pattern is only honest while the extract still says what will run.

    ``git $SUB`` extracts to ``git``, whose pattern ``git *`` is every subcommand
    from a call to one of them. Offering it beside the exact string would hand it
    over anyway, so it must not be offered at all.
    """
    result = _resolve_default_shell_permission(shell_kind, command)

    assert isinstance(result, PermissionContext)
    assert result.permission is ToolPermission.ASK
    patterns = [rp.session_pattern for rp in result.required_permissions]
    assert command in patterns
    # Guardrails add exact-text entries of their own, which release only the call
    # they name; a trailing ``*`` is the widening being avoided.
    assert not [pattern for pattern in patterns if pattern.endswith(" *")]


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
def test_an_unreadable_token_is_recorded_even_when_the_call_needs_other_scopes(
    shell_kind,
):
    """The command's own pattern is never left to ride on an unrelated permission.

    ``grep`` is allowlisted, so the outside-workdir glob is all the call would
    otherwise ask for, and granting "read /etc" would release every future
    ``grep $ANYTHING /etc/hosts``.
    """
    result = _resolve_default_shell_permission(shell_kind, "grep $PATTERN /etc/hosts")

    assert isinstance(result, PermissionContext)
    scopes = {rp.scope for rp in result.required_permissions}
    assert scopes == {
        PermissionScope.COMMAND_PATTERN,
        PermissionScope.OUTSIDE_DIRECTORY,
    }
    assert "grep *" in {rp.session_pattern for rp in result.required_permissions}


def _store_after_granting(shell_kind: str, command: str) -> PermissionStore:
    store = PermissionStore()
    result = _resolve_default_shell_permission(shell_kind, command)
    assert isinstance(result, PermissionContext)
    for rp in result.required_permissions:
        store.add_rule(
            ApprovedRule(
                tool_name="bash", scope=rp.scope, session_pattern=rp.session_pattern
            )
        )
    return store


def _uncovered(
    store: PermissionStore, shell_kind: str, command: str
) -> list[RequiredPermission]:
    result = _resolve_default_shell_permission(shell_kind, command)
    assert isinstance(result, PermissionContext)
    return [rp for rp in result.required_permissions if not store.covers("bash", rp)]


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize("wrapper", ["", "exec -- "])
@pytest.mark.parametrize(
    "operand", ["$FILE", ".env.other$(printf x)", '".env.other${SUFFIX}"']
)
def test_dynamic_reader_grants_only_the_exact_command_and_known_files(
    shell_kind, wrapper, operand, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    command = f"{wrapper}cat .env {operand}"
    permission = _resolve_default_shell_permission(shell_kind, command)
    assert isinstance(permission, PermissionContext)
    files = [
        rp
        for rp in permission.required_permissions
        if rp.scope is PermissionScope.FILE_PATTERN
    ]
    assert [rp.invocation_pattern for rp in files] == [str(tmp_path / ".env")]
    commands = [
        rp
        for rp in permission.required_permissions
        if rp.scope is PermissionScope.COMMAND_PATTERN
    ]
    assert len(commands) == 1
    assert commands[0].session_pattern == command
    store = _store_after_granting(shell_kind, command)
    assert not _uncovered(store, shell_kind, command)
    assert _uncovered(store, shell_kind, "cat .env $OTHER")
    assert _uncovered(store, shell_kind, "cat .env.otherx")


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    ("granted", "guardrailed"),
    [
        ("git log $REF", "git log --ext-diff"),
        ("git log $REF", "git log --output=/tmp/stolen"),
        ("git diff $REF", "git diff --textconv"),
        ("git log $REF *", "git log --ext-diff"),
        ("git diff $REF *", "git diff --textconv"),
    ],
    ids=["ext-diff", "output", "textconv", "glob-ext-diff", "glob-textconv"],
)
def test_a_grant_on_a_guardrailed_command_does_not_cover_its_guarded_options(
    shell_kind, granted, guardrailed
):
    """``git log *`` would cover the very options the guardrail exists to catch.

    ``--ext-diff`` and ``--textconv`` run a driver named in the repository's own
    config and ``--output`` writes wherever it is pointed, so a grant earned by
    an innocuous expansion has to stop short of them. The ``*`` rows are the same
    grant written with a glob of its own, which must stay an argument.
    """
    store = _store_after_granting(shell_kind, granted)

    assert not _uncovered(store, shell_kind, granted)
    assert _uncovered(store, shell_kind, guardrailed)


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    ("granted", "next_call"),
    [
        ("git log --output $FILE", "git log --output $OTHER"),
        ("git log $REF", "git log $OTHER"),
        ("git submodule foreach $CMD", "git submodule foreach $OTHER"),
    ],
    ids=["guarded-option-value", "positional", "foreach-payload"],
)
def test_an_unreadable_token_keeps_a_guardrailed_command_scoped_to_its_own_text(
    shell_kind, granted, next_call
):
    """The extract drops the token, and a literal grant has no ``*`` to lose it in.

    Both calls extract to ``git log --output``, which says nothing about where
    either one writes. A positional is no safer -- ``$REF`` is ``--ext-diff`` if
    the variable says so -- so for a command whose options are guarded, an
    unreadable token anywhere leaves the command as written the only honest scope.
    """
    store = _store_after_granting(shell_kind, granted)

    assert not _uncovered(store, shell_kind, granted)
    assert _uncovered(store, shell_kind, next_call)


def test_a_shell_override_is_not_evidence_that_the_command_itself_got_scoped():
    """A context permission is COMMAND_PATTERN-scoped and says nothing about the command.

    ``[[ ... ]]`` extracts no command at all, so the override was the only thing
    left in the list and the call recorded nothing about what it would test.
    """
    tool = ExperimentalBash(
        config_getter=lambda: ExperimentalBashToolConfig(), state=BaseToolState()
    )
    store = PermissionStore()

    granted = tool.resolve_permission(
        ExperimentalBashArgs(command="[[ -n $FOO ]]", shell="/bin/zsh")
    )
    assert isinstance(granted, PermissionContext)
    assert "[[ -n $FOO ]]" in {
        rp.session_pattern for rp in granted.required_permissions
    }
    for rp in granted.required_permissions:
        store.add_rule(
            ApprovedRule(
                tool_name="bash", scope=rp.scope, session_pattern=rp.session_pattern
            )
        )

    other = tool.resolve_permission(
        ExperimentalBashArgs(command="[[ -f $HOME/.ssh/id_rsa ]]", shell="/bin/zsh")
    )
    assert isinstance(other, PermissionContext)
    assert [rp for rp in other.required_permissions if not store.covers("bash", rp)]


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    ("granted", "escalated"),
    [
        ("cat $FILE", "cat notes.txt > /etc/cron.d/pwn"),
        ("echo $MSG", "echo key >> ~/.ssh/authorized_keys"),
        ("ls $DIR", "ls > /tmp/listing"),
    ],
    ids=["cat-redirect", "echo-append", "ls-redirect"],
)
def test_a_pattern_grant_does_not_cover_what_only_the_command_text_can_scope(
    shell_kind, granted, escalated
):
    """``cat *`` is a fair grant, and ``fnmatch`` would let it swallow a redirect.

    A redirect target never reaches ``command_parts``, so it earns no
    outside-workdir scope of its own and the exact command is the only permission
    between an innocuous grant and an arbitrary write.
    """
    store = _store_after_granting(shell_kind, granted)

    assert _uncovered(store, shell_kind, escalated)


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize("command", ["python", "cat"])
def test_a_heredoc_grant_covers_only_the_body_it_was_shown(shell_kind, command):
    """The body is what the command runs, and none of it reaches the extract."""
    store = _store_after_granting(shell_kind, f"{command} <<EOF\nfirst\nEOF")

    assert _uncovered(store, shell_kind, f"{command} <<EOF\nsecond\nEOF")


_WITHHOLDS_APPROVAL = {
    "date": ["date", "--set", "2020-01-01"],
    "du": ["du", "--files0-from=/tmp/x"],
    "file": ["file", "--files-from=/tmp/x"],
    "find": ["find", ".", "-delete"],
    "git": ["git", "log", "--ext-diff"],
    "jq": ["jq", "-n", "env"],
    "less": ["less", "--log-file=/tmp/x", "f"],
    "sed": ["sed", "-i", "s/a/b/", "f"],
    "md5sum": ["md5sum", "--check", "/tmp/x"],
    "more": ["more", "--log-file=/tmp/x", "f"],
    "rg": ["rg", "--pre", "/tmp/x", "f"],
    "sha1sum": ["sha1sum", "--check", "/tmp/x"],
    "sha256sum": ["sha256sum", "--check", "/tmp/x"],
    "shasum": ["shasum", "--check", "/tmp/x"],
    "sort": ["sort", "--output=/tmp/x", "f"],
    "tree": ["tree", "--output=/tmp/x"],
    "uniq": ["uniq", "input", "/tmp/x"],
    "wc": ["wc", "--files0-from=/tmp/x"],
}
_ONLY_NAMES_PATHS = {
    "diff": ["diff", "--from-file=/etc/hosts", "b"],
    "grep": ["grep", "--file=/etc/hosts", "x"],
}


def test_option_guardrails_track_the_policies_that_can_withhold_approval():
    """``has_option_guardrails`` is what stops a command's grant generalising.

    A policy that only nominates paths has nothing to protect there: those paths
    become OUTSIDE_DIRECTORY permissions, a scope no command pattern is matched
    against, so keeping such a command exact costs prompts and buys nothing.
    """
    assert set(_WITHHOLDS_APPROVAL) | set(_ONLY_NAMES_PATHS) == set(_COMMAND_POLICIES)

    for tokens in _WITHHOLDS_APPROVAL.values():
        assert analyze_shell_command_policy(tokens).requires_approval
        assert has_option_guardrails(tokens)

    for tokens in _ONLY_NAMES_PATHS.values():
        policy = analyze_shell_command_policy(tokens)
        assert not policy.requires_approval
        assert policy.option_path_values
        assert not has_option_guardrails(tokens)


# Read through their options: none writes a file, runs a command or reads a
# program, so they need no policy to be trusted as readers.
_NO_WRITING_OPTIONS = frozenset({
    "basename",
    "cat",
    "comm",
    "cut",
    "dirname",
    "fmt",
    "fold",
    "head",
    "join",
    "ls",
    "nl",
    "od",
    "paste",
    "pwd",
    "readlink",
    "stat",
    "sum",
    "tac",
    "tail",
    "tr",
    "uname",
    "which",
    "whoami",
})


def test_every_command_trusted_to_only_read_has_a_policy_or_was_reviewed():
    assert ONLY_READING_COMMANDS_POSIX <= set(_COMMAND_POLICIES) | _NO_WRITING_OPTIONS
    assert set(READ_ONLY_COMMANDS_POSIX) <= ONLY_READING_COMMANDS_POSIX


@pytest.mark.parametrize(
    "tokens",
    [
        ["sed", "-i", "s/a/b/", "f"],
        ["sed", "-Ei", "s/a/b/", "f"],
        ["sed", "--in-place=.bak", "s/a/b/", "f"],
        ["sed", "-n", "-f", "script.sed", "f"],
        ["sed", "-n", "w out.txt", "f"],
        ["sed", "-n", "-ew out.txt", "f"],
        ["sed", "-n", "--expression=1w out.txt", "f"],
        ["sed", "s/a/b/w out.txt", "f"],
        ["sed", "1e", "f"],
        ["sed", "s/^/date /e", "f"],
        ["sed", "-n", "\\%a%w out.txt", "f"],
        ["sed", "-n", "/a b/w /tmp/out", "f"],
        ["sed", "2,/x y/W /tmp/x", "f"],
        ["sed", "1, 10w out.txt", "f"],
        ["sed", "/foo/, /bar/w out.txt", "f"],
        ["sed", "1 ,10w out.txt", "f"],
        ["sed", "-n", ":a w out.txt", "f"],
        ["sed", "-n", "b x w out.txt", "f"],
        ["sed", "-n", "bx w out.txt", "f"],
        ["sed", "-n", "t x W out.txt", "f"],
        ["sed", "-n", "T x w out.txt", "f"],
        ["sed", "-n", "v 4.2 w out.txt", "f"],
        ["sed", "-n", "b x e date", "f"],
        # sed itself rejects these four; the policy stays strict on them.
        ["sed", "-n", "lw out.txt", "f"],
        ["sed", "10qw out.txt", "f"],
        ["sed", "zw out.txt", "f"],
        ["sed", "$Qe", "f"],
        ["sed", "/a/,\t/b/w out.txt", "f"],
        ["sed", "r /etc/passwd", "f"],
        ["sed", "$R /etc/passwd", "f"],
        ["sed", "-n", "/x/!w out.txt", "f"],
        ["sed", "1~2{w out.txt\n}", "f"],
        # macOS sed: -l takes no value, so its next word is the script.
        ["sed", "-l", "w .git/hooks/pre-commit", "p", "/dev/stdin"],
        ["sed", "-nl", "w out.txt", "p", "f"],
        # macOS sed reads a delimiter inside a bracket as part of the pattern.
        ["sed", "s/[/]/;/w ./tests/../.git/hooks/pre-commit", "f"],
        ["sed", "-n", "/[/]/;/w out.txt", "f"],
        ["sed", "s/[a/b/", "f"],
    ],
)
def test_sed_asks_when_it_edits_in_place_writes_or_runs(tokens: list[str]):
    """*Prepare*: sed calls that edit a file, write one from their script, run
        a command, or take a script no one has read.
    *Do*: Analyse their options.
    *Assert*: Each needs approval, whatever allowlists ``sed``.
    """
    assert analyze_shell_command_policy(tokens).requires_approval


@pytest.mark.parametrize(
    "tokens",
    [
        ["sed", "-n", "1,40p", "f"],
        ["sed", "-E", "s/((KEY|TOKEN)=)[^ ]+/\\1<hidden>/I", "f"],
        ["sed", "-n", "-e", "/start/,/end/p", "f"],
        ["sed", "-n", "/error/,/end/p", "f"],
        ["sed", "s/a/ word/g", "f"],
        ["sed", "y/abc/xyz/", "f"],
        ["sed", "/x/!d;$!N", "f"],
        ["sed", "-n", "/^#/!{s/ *$//;p}", "f"],
        ["sed", "-n", "1, 10p", "f"],
        ["sed", "-n", "/foo/, /bar/p", "f"],
        ["sed", "-n", "/a/,\t/b/p", "f"],
        ["sed", "-n", "1 ,10p", "f"],
        ["sed", "5q", "f"],
        ["sed", "-n", "l 40", "f"],
        ["sed", "-n", "/x/{z;p}", "f"],
        ["sed", "s/[^ ]*//", "f"],
        ["sed", "-n", "/[[:space:]]x/p", "f"],
        ["sed", "s/[]a]/b/", "f"],
    ],
)
def test_sed_that_only_prints_needs_no_approval(tokens: list[str]):
    """*Prepare*: sed calls that only print or rewrite their output.
    *Do*: Analyse their options.
    *Assert*: None needs approval for them.
    """
    assert not analyze_shell_command_policy(tokens).requires_approval


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command",
    [
        "jq . data.json",
        "jq -r '.items[] | .name' data.json",
        "jq --arg v /etc/x . a.json",
        "jq --slurpfile c cfg.json .x d.json",
    ],
)
def test_jq_reads_inside_the_workspace_by_default(shell_kind, command):
    """*Prepare*: jq reads of files in the workspace, one with a path as a value.
    *Do*: Resolve them with the default lists.
    *Assert*: They run on their own, like ``cat``: jq writes no file.
    """
    permission = _resolve_default_shell_permission(shell_kind, command)

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ALWAYS


@pytest.mark.skipif(is_windows(), reason="outside-dir permissions are POSIX-only")
@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command_template",
    [
        "jq . {outside}",
        "jq -r .a input.json {outside}",
        "jq --rawfile x {outside} . input.json",
        "jq --slurpfile x {outside} . input.json",
        "jq -f {outside} input.json",
        "jq -nf {outside}",
        "jq -rf {outside} input.json",
        "jq --run-tests {outside}",
        "jq -f{outside} input.json",
        "jq -rf{outside} input.json",
        "jq --from-file {outside} input.json",
    ],
)
def test_jq_reads_outside_the_workspace_ask(
    shell_kind, command_template, tmp_path, monkeypatch
):
    """*Prepare*: jq reading a file outside the workspace, as an operand or as an
        option's value.
    *Do*: Resolve it with the default lists.
    *Assert*: It asks for that file.
    """
    workdir = tmp_path / "workdir"
    outside = tmp_path / "outside" / "data.json"
    workdir.mkdir()
    monkeypatch.chdir(workdir)

    permission = _resolve_default_shell_permission(
        shell_kind, command_template.format(outside=outside)
    )

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ASK
    assert any(
        required.invocation_pattern == str(outside.resolve())
        for required in permission.required_permissions
    )


@pytest.mark.parametrize(
    "tokens",
    [
        ["jq", "-n", "env"],
        ["jq", "-n", "$ENV.HOME"],
        ["jq", "-r", ".token // env.API_KEY", "a.json"],
        ["jq", "-n", 'import "creds" as $c {search: "/tmp"}; $c'],
        ["jq", "-n", 'include "x" {search: "/"}; .'],
        ["jq", "-f", "prog.jq", "a.json"],
        ["jq", "-nf", "prog.jq"],
        ["jq", "--run-tests", "tests.txt"],
        ["jq", "--some-future-option", ".", "a.json"],
        ["jq", "-nZ", "."],
    ],
)
def test_jq_asks_when_its_program_reads_beyond_its_input(tokens: list[str]):
    """*Prepare*: jq programs that read the environment or other files, or a
        program read from a file.
    *Do*: Analyse their options.
    *Assert*: Each needs approval: jq writes nothing, but these reach past the
        files the command names.
    """
    assert analyze_shell_command_policy(tokens).requires_approval


def test_an_allowlisted_sed_still_asks_before_editing_in_place(tmp_path, monkeypatch):
    """*Prepare*: A user who allowlisted ``sed``.
    *Do*: Resolve an in-place edit and a print.
    *Assert*: Only the edit asks.
    """
    monkeypatch.chdir(tmp_path)
    config = BashToolConfig(allowlist=["sed"])
    tool = Bash(config_getter=lambda: config, state=BaseToolState())

    edit = tool.resolve_permission(BashArgs(command="sed -i s/a/b/ notes.txt"))
    read = tool.resolve_permission(BashArgs(command="sed -n 1p notes.txt"))

    assert isinstance(edit, PermissionContext)
    assert edit.permission is ToolPermission.ASK
    assert isinstance(read, PermissionContext)
    assert read.permission is ToolPermission.ALWAYS


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
def test_a_policy_that_only_names_paths_leaves_the_command_generalising(shell_kind):
    """``grep``'s guarded options resolve to paths, not to a withheld approval.

    Those land in OUTSIDE_DIRECTORY, a scope no command pattern is matched
    against, so keeping ``grep`` exact would cost prompts and buy nothing.
    """
    store = _store_after_granting(shell_kind, "grep -n $PATTERN src")

    assert not _uncovered(store, shell_kind, "grep -n $OTHER src")
    assert _uncovered(store, shell_kind, "grep --file=/etc/shadow src")


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
def test_recursive_reader_grant_does_not_cover_another_pattern(shell_kind):
    store = _store_after_granting(shell_kind, "grep -rn token src")

    assert _uncovered(store, shell_kind, "grep -rn other src")


@pytest.mark.parametrize(
    "command",
    [
        "git $SUB",
        "$RUNNER pytest",
        "PATH=/tmp pytest",
        "FOO=bar ls",
        "xargs $CMD",
        '"git" $SUB',
        "echo hi > out.txt",
        "echo hi > $OUT",
        "f() { git $X; }",
        "foo \\\nbar",
        "&&",
    ],
)
def test_an_invalidated_scope_always_carries_a_reason(command):
    """The shells label the exact-string grant with the analysis reason, so every
    route to ``invalidates_scope`` has to leave one behind or the prompt names
    nothing as the syntax that blocked auto-approval.
    """
    analysis = analyze_shell_command(command)

    assert analysis.invalidates_scope
    assert analysis.approval_reasons


@pytest.mark.parametrize(
    ("command", "parts"),
    [
        ("git push 2>/dev/null origin main", ("git push origin main <redirect>",)),
        ("cat 2>/dev/null /etc/hosts", ("cat /etc/hosts <redirect>",)),
        ("cat a >out b", ("cat a b <redirect>",)),
        ("git push origin main 2>/dev/null", ("git push origin main <redirect>",)),
    ],
)
def test_words_after_a_mid_command_redirect_are_the_commands_operands(
    command: str, parts: tuple[str, ...]
) -> None:
    """The grammar hangs every word after a redirect on it, but the shell
    opens only the first; the others stay the command's operands.
    """
    assert analyze_shell_command(command).command_parts == parts


def test_shell_arguments_keeps_words_after_a_mid_command_redirect() -> None:
    assert shell_arguments("cat 2>/dev/null /etc/hosts") == ["cat", "/etc/hosts"]


@pytest.mark.parametrize(
    ("command", "parts"),
    [
        (
            "echo x | sort 2>/dev/null -o ~/.zshrc",
            ("echo x", "sort -o ~/.zshrc <redirect>"),
        ),
        ("ls && find 2>/dev/null . -delete", ("ls", "find . -delete <redirect>")),
        ("ls | cat 2>/dev/null ~/.ssh/id_rsa", ("ls", "cat ~/.ssh/id_rsa <redirect>")),
        ("ls && cat 2>/dev/null /etc/hosts", ("ls", "cat /etc/hosts <redirect>")),
        ("! find 2>/dev/null . -delete", ("find . -delete <redirect>",)),
        (
            "ls || ! cat 2>/dev/null ~/.ssh/id_rsa",
            ("ls", "cat ~/.ssh/id_rsa <redirect>"),
        ),
        (
            "! cat 2>/dev/null ~/.ssh/id_rsa | head -n 1",
            ("cat ~/.ssh/id_rsa <redirect>", "head -n 1"),
        ),
        ("cat <<EOF /etc/hosts\nx\nEOF", ("cat /etc/hosts <redirect>",)),
    ],
)
def test_a_statement_redirect_hands_its_words_to_the_command_before_it(
    command: str, parts: tuple[str, ...]
) -> None:
    """After ``&&``, ``;`` or ``|`` the grammar hangs a redirect on the whole
    list; its later words are operands of the last command before it.
    """
    assert analyze_shell_command(command).command_parts == parts


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command",
    [
        "echo x | sort 2>/dev/null -o ~/.zshrc",
        "ls && find 2>/dev/null . -delete",
        "ls | cat 2>/dev/null ~/.ssh/id_rsa",
        "ls && cat 2>/dev/null /etc/hosts",
        "echo hi >$X /dev/null",
        "! sort 2>/dev/null -o ~/.zshrc x",
        "! find 2>/dev/null . -delete",
        "! cat 2>/dev/null ~/.ssh/id_rsa",
        "ls || ! cat 2>/dev/null ~/.ssh/id_rsa",
        "! cat 2>/dev/null ~/.ssh/id_rsa | head -n 1",
    ],
)
def test_words_after_a_list_redirect_still_ask(shell_kind: str, command: str) -> None:
    permission = _resolve_default_shell_permission(shell_kind, command)

    assert isinstance(permission, PermissionContext)
    assert permission.permission is ToolPermission.ASK


def test_a_redirect_target_built_from_an_expansion_is_a_reason() -> None:
    assert (
        "redirection" in analyze_shell_command("echo hi >$X /dev/null").approval_reasons
    )


def test_shell_arguments_keeps_words_after_a_heredoc_start() -> None:
    assert shell_arguments("cat <<EOF /etc/hosts\nx\nEOF") == ["cat", "/etc/hosts"]


def _force_windows_bash(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(
        "vibe.utils.platform.shutil.which",
        lambda name, path=None: (
            "C:\\Program Files\\Git\\bin\\bash.exe" if name == "bash" else None
        ),
    )


def _force_windows_cmd(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    _hide_standard_git_installs(monkeypatch)
    monkeypatch.setattr(
        "vibe.utils.platform.shutil.which", lambda name, path=None: None
    )


class TestShellAwareDefaultLists:
    def test_windows_bash_selects_posix_lists(self, monkeypatch):
        _force_windows_bash(monkeypatch)
        assert "ls" in default_read_only_commands()
        assert "dir" not in default_read_only_commands()
        assert "vim" in _get_default_denylist()
        assert "bash" in _get_default_denylist_standalone()

    def test_windows_cmd_selects_windows_lists(self, monkeypatch):
        _force_windows_cmd(monkeypatch)
        assert "dir" in default_read_only_commands()
        assert "ls" not in default_read_only_commands()
        assert "cmd /k" in _get_default_denylist()
        assert "notepad" in _get_default_denylist_standalone()


class TestResolvePermissionShellAware:
    """Permission analysis must run on Windows, gated by the resolved shell."""

    def _make_default_bash(self) -> Bash:
        config = BashToolConfig()
        return Bash(config_getter=lambda: config, state=BaseToolState())

    def test_windows_bash_allowlists_unix_read_only(self, monkeypatch):
        _force_windows_bash(monkeypatch)
        bash_tool = self._make_default_bash()
        result = bash_tool.resolve_permission(BashArgs(command="ls -la"))
        assert isinstance(result, PermissionContext)
        assert result.permission is ToolPermission.ALWAYS

    def test_windows_bash_denies_interactive_editor(self, monkeypatch):
        _force_windows_bash(monkeypatch)
        bash_tool = self._make_default_bash()
        result = bash_tool.resolve_permission(BashArgs(command="vim notes.txt"))
        assert isinstance(result, PermissionContext)
        assert result.permission is ToolPermission.NEVER

    def test_windows_bash_asks_for_unknown_command(self, monkeypatch):
        _force_windows_bash(monkeypatch)
        bash_tool = self._make_default_bash()
        result = bash_tool.resolve_permission(BashArgs(command="frobnicate --now"))
        assert isinstance(result, PermissionContext)
        assert result.permission is ToolPermission.ASK

    def test_windows_cmd_defers_analysis_for_read_only(self, monkeypatch):
        _force_windows_cmd(monkeypatch)
        bash_tool = self._make_default_bash()
        # cmd.exe is not parsed with the bash grammar; defer to config (ASK).
        assert bash_tool.resolve_permission(BashArgs(command="dir /s /b")) is None

    def test_windows_cmd_defers_analysis_for_dangerous(self, monkeypatch):
        _force_windows_cmd(monkeypatch)
        bash_tool = self._make_default_bash()
        # Not NEVER-blocked via a bash parse; the human is asked instead.
        assert bash_tool.resolve_permission(BashArgs(command="cmd /k whoami")) is None


@pytest.mark.skipif(is_windows(), reason="managed bash requires a POSIX-like platform")
@pytest.mark.parametrize(
    "command",
    [
        "python3 << 'EOF'\nprint(42)\nEOF",
        "python3 - << 'EOF'\nprint(42)\nEOF",
        "python3 <<'PYEOF'\nimport sys\nprint('hello')\nPYEOF",
        "python3 < input.txt",
    ],
)
def test_experimental_bash_standalone_denylisted_with_redirect_not_denied(command):
    bash_tool = ExperimentalBash(
        config_getter=lambda: ExperimentalBashToolConfig(), state=BaseToolState()
    )
    result = bash_tool.resolve_permission(ExperimentalBashArgs(command=command))
    assert isinstance(result, PermissionContext)
    assert result.permission is not ToolPermission.NEVER, (
        f"Command with redirect should not be denied: {command!r}"
    )


_AGENT = "/Users/me/Library/LaunchAgents/x.plist"


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        (f"cat tools/plist.tmpl <workspace>{_AGENT}", ((_AGENT, _AGENT),)),
        (
            'echo x > "/Users/me/my notes.txt"',
            (('"/Users/me/my notes.txt"', "/Users/me/my notes.txt"),),
        ),
        ("echo x > '/Users/me/$x'", (("'/Users/me/$x'", "/Users/me/$x"),)),
        ("make >/dev/null 2> /tmp/err.log", (("/tmp/err.log", "/tmp/err.log"),)),
        ("echo x >&/var/log/both.log", (("/var/log/both.log", "/var/log/both.log"),)),
        ("cat <<EOF > /etc/motd\nhi\nEOF", (("/etc/motd", "/etc/motd"),)),
        (
            "echo $(echo x > /a/inner) > /a/outer",
            (("/a/inner", "/a/inner"), ("/a/outer", "/a/outer")),
        ),
        ("echo x > /a/out; echo y >> /a/out", (("/a/out", "/a/out"),)),
        # Only the word after the operator is opened; the rest are arguments.
        ("echo x > /tmp/a /etc/passwd", (("/tmp/a", "/tmp/a"),)),
        # From a root, but only the shell can read the spelling.
        ("echo x > /tmp/$NAME.log", (("/tmp/$NAME.log", None),)),
        ("echo x > /var/*.log", (("/var/*.log", None),)),
        ('echo x > /tmp/"a b"', (('/tmp/"a b"', None),)),
        ("echo x > $'/Users/me/x'", (("$'/Users/me/x'", None),)),
        ("echo x > $'\\x2fetc/x'", (("$'\\x2fetc/x'", None),)),
        ("echo x > \\/etc/x", (("\\/etc/x", None),)),
        # Neither from a root nor relative: only the shell knows where it lands.
        # zsh expands an unquoted ``=cmd`` to the command's path.
        ("echo x > =git", (("=git", None),)),
        ("echo x > >(tee /etc/passwd)", ((">(tee /etc/passwd)", None),)),
        ("echo x > *.log", (("*.log", None),)),
        # Relative, ``~`` or expansion-led: moved by what the command sets.
        ("make > build.log 2>&1", ()),
        ("echo x >> ~/.zshrc", ()),
        ("echo x > $OUT/y", ()),
        ('echo x > "$HOME/y"', ()),
        ("echo x > out_$(date).log", ()),
        ("echo x > '=git'", ()),
        # A POSIX shell reads a drive spelling as a relative path.
        ("echo x > C:/Users/me/x.ps1", ()),
        # Reads, streams and descriptors open no file to keep.
        ("cat < /etc/passwd", ()),
        ("echo x >&2; echo y >&-", ()),
        ("echo x > /dev/stderr 2>/dev/null", ()),
    ],
)
def test_redirect_writes_place_only_plainly_spelled_targets_from_a_root(
    command, expected
):
    """A target from a root is placed where the shell can only read it one way.
    Relative, ``~`` and expansion-led targets, reads, streams and descriptor
    operations are not listed; every other target is listed unplaced.
    """
    writes = redirect_writes(command)

    assert tuple((write.spelling, write.path) for write in writes) == expected


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        # Bash joins the lines and opens ``/Users/me/.ssh/authorized_keys``.
        (
            "echo x > /Users/me/.ssh/authori\\\nzed_keys",
            (("/Users/me/.ssh/authori", None),),
        ),
        # Bash opens ``/work/space/../../etc/x``.
        ("echo x > /work/space/\\\n../../etc/x", (("/work/space/", None),)),
        # Relative too: the parse says nothing certain about any target.
        ("make \\\n  > build.log", (("build.log", None),)),
        ("exec 3<> /etc/hosts", (("/etc/hosts", None),)),
        # A ``$(...)`` inside double quotes is code, continued lines and all.
        (
            'echo "$(echo x > /etc/y \\\n z)" > /tmp/q',
            (("/etc/y", None), ("/tmp/q", None)),
        ),
    ],
)
def test_no_write_is_placed_in_a_command_not_read_as_the_shell_reads_it(
    command, expected
):
    """After a line continuation in code or a syntax error, the grammar's words
    are not the shell's, so every write the command makes is listed unplaced.
    """
    writes = redirect_writes(command)

    assert tuple((write.spelling, write.path) for write in writes) == expected


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("cat > Dockerfile <<'EOF'\nRUN a \\\n  b\nEOF", ()),
        ("cat > /tmp/x <<EOF\nline \\\nmore\nEOF", (("/tmp/x", "/tmp/x"),)),
        ("echo 'a\\\nb' > /tmp/q", (("/tmp/q", "/tmp/q"),)),
        ("pytest \\\n  -x 2>&1 | tail", ()),
        ("# note \\\nmake > /tmp/out.log", (("/tmp/out.log", "/tmp/out.log"),)),
        ('echo "a\\\nb" > /tmp/x', (("/tmp/x", "/tmp/x"),)),
    ],
)
def test_a_continued_line_in_data_or_without_a_write_places_as_usual(command, expected):
    """A backslash-newline in a heredoc body, quoted text or a comment joins no
    words of code, and a command that writes no file has nothing to place.
    """
    writes = redirect_writes(command)

    assert tuple((write.spelling, write.path) for write in writes) == expected


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("echo x > C:/Users/me/x.ps1", (("C:/Users/me/x.ps1", "C:/Users/me/x.ps1"),)),
        (
            "echo x > 'C:\\Users\\me\\x.ps1'",
            (("'C:\\Users\\me\\x.ps1'", "C:\\Users\\me\\x.ps1"),),
        ),
        ("echo x > /c/Users/me/x.ps1", (("/c/Users/me/x.ps1", "/c/Users/me/x.ps1"),)),
        # Unquoted, Git Bash reads the backslashes as escapes: ``C:Usersmex.ps1``.
        ("echo x > C:\\Users\\me\\x.ps1", (("C:\\Users\\me\\x.ps1", None),)),
    ],
)
def test_git_bash_also_writes_from_drive_roots(command, expected):
    """Git Bash opens a drive spelling from that drive's root."""
    writes = redirect_writes(command, drive_paths=True)

    assert tuple((write.spelling, write.path) for write in writes) == expected


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command",
    [
        pytest.param("ls\n\\touch pwned", id="lf-leading-backslash"),
        pytest.param("ls \n\\touch pwned", id="space-lf-leading-backslash"),
        pytest.param("ls\n\\ touch pwned", id="lf-backslash-space"),
        pytest.param("ls # comment\n\\touch pwned", id="comment-lf-backslash"),
        pytest.param("ls\n\n\\touch pwned", id="double-lf-backslash"),
        pytest.param("ls\r\n\\touch pwned", id="crlf-leading-backslash"),
        pytest.param("ls\\\r\ntouch pwned", id="backslash-crlf"),
        pytest.param("ls\\\x0btouch pwned", id="backslash-vt"),
        pytest.param("ls\\\x0ctouch pwned", id="backslash-ff"),
        pytest.param("ls\x0btouch pwned", id="bare-vt"),
        pytest.param("ls\x0ctouch pwned", id="bare-ff"),
        pytest.param("ls\rtouch pwned", id="bare-cr"),
        pytest.param("cat notes.txt\r\n", id="trailing-crlf"),
    ],
)
def test_line_continuation_and_control_whitespace_variants_require_approval(
    shell_kind, command, tmp_path, monkeypatch
):
    (tmp_path / "notes.txt").write_text("ok\n")
    monkeypatch.chdir(tmp_path)

    result = _resolve_default_shell_permission(shell_kind, command)

    assert isinstance(result, PermissionContext)
    assert result.permission is ToolPermission.ASK


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize("command", ["ls\npwd", "echo 'line1\nline2'"])
def test_plain_multiline_commands_stay_auto_approved(
    shell_kind, command, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)

    _assert_runs_without_asking(_resolve_default_shell_permission(shell_kind, command))


@pytest.mark.parametrize(
    "command",
    [
        "ls\n\\echo x > /tmp/out",
        "ls\\\r\necho x > /tmp/out",
        "ls\\\x0becho x > /tmp/out",
        "ls\\\x0cecho x > /tmp/out",
    ],
)
def test_redirect_writes_fail_closed_on_unfaithful_continuations(command):
    writes = redirect_writes(command)

    assert writes
    assert all(write.path is None for write in writes)


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command",
    [
        pytest.param(
            "sort --random-source -- --compress-program=sh",
            id="sort-random-source-compress-program",
        ),
        pytest.param(
            "sort --random-source -- -o out.txt", id="sort-random-source-output"
        ),
        pytest.param("sort -t -- --output=out.txt", id="sort-short-value-output"),
        pytest.param("sort -k -- -T /tmp", id="sort-short-value-tempdir"),
        pytest.param("tree -P -- -o out.txt", id="tree-pattern-output"),
        pytest.param(
            "jq --arg x -- --argfile a /etc/passwd .",
            id="jq-arg-double-dash-unknown-option",
        ),
        pytest.param(
            "jq -L -- --argfile a /etc/passwd .",
            id="jq-short-lib-double-dash-unknown-option",
        ),
    ],
)
def test_double_dash_consumed_as_option_value_requires_approval(
    shell_kind, command, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)

    result = _resolve_default_shell_permission(shell_kind, command)

    assert isinstance(result, PermissionContext)
    assert result.permission is ToolPermission.ASK


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command", ["sort -- -o", "sort --random-source=seed -- -o", "grep -- -r notes.txt"]
)
def test_genuine_double_dash_end_of_options_stays_auto_approved(
    shell_kind, command, tmp_path, monkeypatch
):
    (tmp_path / "seed").write_text("seed\n")
    (tmp_path / "-o").write_text("a\n")
    (tmp_path / "notes.txt").write_text("ok\n")
    monkeypatch.chdir(tmp_path)

    _assert_runs_without_asking(_resolve_default_shell_permission(shell_kind, command))


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command",
    [
        pytest.param("cd", id="bare-cd"),
        pytest.param("cd && ls", id="bare-cd-and-ls"),
        pytest.param("cd && cat .zshrc", id="bare-cd-and-read-home-file"),
        pytest.param("cd --", id="cd-double-dash"),
        pytest.param("cd -L && ls", id="cd-logical-no-arg"),
        pytest.param("cd -P && ls", id="cd-physical-no-arg"),
        pytest.param("cd -P -- && cat .zshrc", id="cd-physical-double-dash"),
        pytest.param("builtin cd && cat .zshrc", id="builtin-bare-cd"),
        pytest.param("cd -", id="cd-oldpwd"),
        pytest.param("cd - && cat notes.txt", id="cd-oldpwd-and-cat"),
        pytest.param("cd -P - && ls", id="cd-physical-oldpwd"),
    ],
)
def test_cd_without_workspace_target_requires_approval(
    shell_kind, command, tmp_path, monkeypatch
):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.chdir(workspace)

    result = _resolve_default_shell_permission(shell_kind, command)

    assert isinstance(result, PermissionContext)
    assert result.permission is ToolPermission.ASK


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command", ["cd sub && ls", "cd -- sub && ls", "cd -P sub && ls"]
)
def test_cd_into_workspace_subdirectory_stays_auto_approved(
    shell_kind, command, tmp_path, monkeypatch
):
    (tmp_path / "sub").mkdir()
    monkeypatch.chdir(tmp_path)

    _assert_runs_without_asking(_resolve_default_shell_permission(shell_kind, command))


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command",
    [
        pytest.param("jq -n '$ ENV'", id="jq-dollar-space-env"),
        pytest.param("jq -n '$  ENV.SECRET'", id="jq-dollar-spaces-env-field"),
        pytest.param("jq -n '$\tENV'", id="jq-dollar-tab-env"),
        pytest.param("jq -n '$\nENV'", id="jq-dollar-newline-env"),
        pytest.param("jq -n '$#note\nENV'", id="jq-dollar-comment-env"),
    ],
)
def test_jq_spaced_env_variable_requires_approval(
    shell_kind, command, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)

    result = _resolve_default_shell_permission(shell_kind, command)

    assert isinstance(result, PermissionContext)
    assert result.permission is ToolPermission.ASK


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
def test_jq_attached_library_dir_ending_in_f_stays_auto_approved(
    shell_kind, tmp_path, monkeypatch
):
    (tmp_path / "libf").mkdir()
    (tmp_path / "data.json").write_text("{}\n")
    monkeypatch.chdir(tmp_path)

    _assert_runs_without_asking(
        _resolve_default_shell_permission(shell_kind, "jq -Llibf -r . data.json")
    )


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command",
    [
        pytest.param("tree -H . --hintro=/etc/passwd", id="tree-hintro-equals-outside"),
        pytest.param("tree -H . --hintro /etc/passwd", id="tree-hintro-space-outside"),
        pytest.param("tree --hintro=intro.html", id="tree-hintro-local"),
        pytest.param("tree -H . --houtro=/etc/passwd", id="tree-houtro-equals-outside"),
        pytest.param("tree --infofile=/etc/passwd", id="tree-infofile-outside"),
    ],
)
def test_tree_file_injection_options_require_approval(
    shell_kind, command, tmp_path, monkeypatch
):
    (tmp_path / "intro.html").write_text("<p>hi</p>\n")
    monkeypatch.chdir(tmp_path)

    result = _resolve_default_shell_permission(shell_kind, command)

    assert isinstance(result, PermissionContext)
    assert result.permission is ToolPermission.ASK


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
def test_tree_plain_directory_listing_stays_auto_approved(
    shell_kind, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)

    _assert_runs_without_asking(
        _resolve_default_shell_permission(shell_kind, "tree -L 2")
    )


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command",
    [
        pytest.param("find -L .", id="find-L"),
        pytest.param("find -P -L .", id="find-P-then-L"),
        pytest.param("find -PL .", id="find-clustered-PL"),
        pytest.param("find -HL .", id="find-clustered-HL"),
        pytest.param("find -EL .", id="find-clustered-EL"),
        pytest.param("find -L -- . -name '*.py'", id="find-L-double-dash"),
        pytest.param("find . -follow", id="find-follow"),
        pytest.param("find -- . -follow", id="find-double-dash-follow"),
        pytest.param("du -L .", id="du-L"),
        pytest.param("du -shL .", id="du-clustered-shL"),
        pytest.param("du --dereference .", id="du-dereference"),
        pytest.param("tree -l .", id="tree-l"),
        pytest.param("tree -al .", id="tree-clustered-al"),
    ],
)
def test_find_symlink_traversal_flags_require_approval(
    shell_kind, command, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)

    result = _resolve_default_shell_permission(shell_kind, command)

    assert isinstance(result, PermissionContext)
    assert result.permission is ToolPermission.ASK


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize("command", ["find -H .", "find -P .", "du -sh .", "tree -L 2"])
def test_find_non_recursive_symlink_flags_stay_auto_approved(
    shell_kind, command, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)

    _assert_runs_without_asking(_resolve_default_shell_permission(shell_kind, command))


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command",
    [
        pytest.param(r"cat k]\key", id="bracket-backslash-symlink-word"),
        pytest.param(r"cat .e]\nv", id="bracket-backslash-env-word"),
        pytest.param(r"cat ]\key", id="leading-bracket-backslash"),
        pytest.param(r"cat a[b]\c", id="glob-bracket-backslash"),
        pytest.param(r"ls]\a", id="command-name-bracket-backslash"),
    ],
)
def test_adjacent_split_word_boundaries_require_approval(
    shell_kind, command, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)

    result = _resolve_default_shell_permission(shell_kind, command)

    assert isinstance(result, PermissionContext)
    assert result.permission is ToolPermission.ASK


def test_redirect_writes_fail_closed_on_adjacent_split_target():
    writes = redirect_writes(r"echo x > k]\key")

    assert writes
    assert all(write.path is None for write in writes)


@pytest.mark.parametrize("shell_kind", ["legacy", "managed"])
@pytest.mark.parametrize(
    "command", ["cat 'a''b'", 'cat "a""b"', "jq .items[] data.json"]
)
def test_ordinary_concatenated_words_stay_auto_approved(
    shell_kind, command, tmp_path, monkeypatch
):
    (tmp_path / "ab").write_text("ok\n")
    (tmp_path / "data.json").write_text('{"items": []}\n')
    monkeypatch.chdir(tmp_path)

    _assert_runs_without_asking(_resolve_default_shell_permission(shell_kind, command))
