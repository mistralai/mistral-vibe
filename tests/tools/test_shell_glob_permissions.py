from __future__ import annotations

from pathlib import Path
import shutil
import subprocess

import pytest

from vibe.core.tools.base import BaseToolState, ToolPermission
from vibe.core.tools.builtins.bash import Bash, BashArgs, BashToolConfig
from vibe.core.tools.builtins.experimental_bash import (
    ExperimentalBash,
    ExperimentalBashArgs,
    ExperimentalBashToolConfig,
)
from vibe.core.tools.builtins.git_bash import (
    ExperimentalGitBash,
    GitBash,
    GitBashArgs,
    GitBashToolConfig,
)
from vibe.core.tools.permissions import PermissionContext, PermissionScope

_OPTION_FILES = ("-S1", "--compress-program=sh", "--lesskey-src=keys", "words.txt")


_SHELL_KINDS = ["legacy", "managed", "git-bash", "managed-git-bash"]


def _shell_resolver(kind, monkeypatch, tmp_path, **config):
    monkeypatch.chdir(tmp_path)
    # Legacy Bash's resolver also mediates POSIX commands on Windows.
    monkeypatch.setattr("vibe.core.tools.builtins.bash.uses_posix_shell", lambda: True)
    classes = {
        "legacy": (Bash, BashToolConfig, BashArgs),
        "managed": (ExperimentalBash, ExperimentalBashToolConfig, ExperimentalBashArgs),
        "git-bash": (GitBash, GitBashToolConfig, GitBashArgs),
        "managed-git-bash": (
            ExperimentalGitBash,
            GitBashToolConfig,
            ExperimentalBashArgs,
        ),
    }
    tool_class, config_class, args_class = classes[kind]
    tool = tool_class(
        config_getter=lambda: config_class(**config), state=BaseToolState()
    )
    return lambda command: tool.resolve_permission(args_class(command=command))


@pytest.fixture(params=_SHELL_KINDS)
def resolve_shell_permission(request, tmp_path, monkeypatch):
    return _shell_resolver(request.param, monkeypatch, tmp_path)


@pytest.fixture(params=_SHELL_KINDS)
def resolve_always_shell_permission(request, tmp_path, monkeypatch):
    return _shell_resolver(
        request.param, monkeypatch, tmp_path, permission=ToolPermission.ALWAYS
    )


def _make_files(directory: Path, names: tuple[str, ...]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for name in names:
        (directory / name).write_text(f" {name}\n")


def _asks_for_the_command(result: PermissionContext | None, command: str) -> bool:
    return (
        isinstance(result, PermissionContext)
        and result.permission is ToolPermission.ASK
        and any(
            rp.literal and command.endswith(rp.label)
            for rp in result.required_permissions
        )
    )


@pytest.mark.parametrize(
    "command",
    [
        "sort *",
        "sort -u *",
        "less *",
        "wc -l *",
        "cat *",
        "find * -name x",
        "git diff *",
        "jq . *",
        "sort -- *",
        "timeout 5 sort *",
        "cd lists && sort *",
    ],
)
def test_a_glob_that_expands_to_an_option_asks(
    resolve_shell_permission, command, tmp_path: Path
):
    _make_files(tmp_path, _OPTION_FILES)
    _make_files(tmp_path / "lists", _OPTION_FILES)

    result = resolve_shell_permission(command)

    assert _asks_for_the_command(result, command)


@pytest.mark.parametrize(
    "command",
    [
        r"find . -[e]xec id \;",
        "git log --ext-dif[f]",
        "sort --compress-progra[m]=sh words.txt",
    ],
)
def test_an_option_spelled_with_a_glob_asks_without_matching_files(
    resolve_shell_permission, command
):
    result = resolve_shell_permission(command)

    assert _asks_for_the_command(result, command)


@pytest.mark.parametrize(
    "command", ["sort ./*", "sort w*", "sort lists/*", "sort '*'", r"sort \*"]
)
def test_a_glob_that_cannot_expand_to_an_option_stays_allowlisted(
    resolve_shell_permission, command, tmp_path: Path
):
    _make_files(tmp_path, _OPTION_FILES)
    _make_files(tmp_path / "lists", _OPTION_FILES)

    result = resolve_shell_permission(command)

    assert isinstance(result, PermissionContext)
    assert result.permission is ToolPermission.ALWAYS


@pytest.mark.parametrize(
    "command",
    ["sort *", "cat *", "ls *", "grep TODO *", "wc -l *", "cat **/*.py", "less *.md"],
)
def test_globs_over_ordinary_names_stay_allowlisted(
    resolve_shell_permission, command, tmp_path: Path
):
    _make_files(tmp_path, ("a.py", "README.md"))
    _make_files(tmp_path / "src", ("b.py",))

    result = resolve_shell_permission(command)

    assert isinstance(result, PermissionContext)
    assert result.permission is ToolPermission.ALWAYS


@pytest.fixture
def outside_link(tmp_path: Path) -> Path:
    outside = tmp_path.parent / f"outside-{tmp_path.name}"
    outside.mkdir()
    (outside / "secret.txt").write_text("SYNTHETIC_OUTSIDE_SECRET\n")
    (tmp_path / "link").symlink_to(outside, target_is_directory=True)
    (tmp_path / "flink").symlink_to(outside / "secret.txt")
    (tmp_path / "ordinary.txt").write_text("ordinary\n")
    return (outside / "secret.txt").resolve()


@pytest.mark.parametrize(
    "command",
    [
        "cat */secret.txt",
        "cat l?nk/secret.txt",
        "cat [l]ink/secret.txt",
        "cat fl?nk",
        "cat fl*",
        'cat "l"?nk/secret.txt',
        "cat ./l*/secret.txt",
        "cat ordinary.txt fl*",
        "head fl*",
        "grep SECRET */secret.txt",
        "command cat fl*",
        "env cat fl*",
        "timeout 5 cat fl*",
        "cat 'fl*' && timeout 5 cat fl*",
        "env cat fl* && echo done",
        "env cat fl* | wc -l",
    ],
)
def test_a_glob_reaching_through_a_link_out_of_the_workdir_asks(
    resolve_shell_permission, outside_link: Path, command
):
    result = resolve_shell_permission(command)

    assert isinstance(result, PermissionContext)
    assert result.permission is ToolPermission.ASK
    outside = [
        rp
        for rp in result.required_permissions
        if rp.scope is PermissionScope.OUTSIDE_DIRECTORY
    ]
    assert any(str(outside_link.parent) in rp.session_pattern for rp in outside)


@pytest.mark.parametrize(
    "command",
    ["cp l[[:alpha:]]nk/secret.txt copy.txt", "cp l[^x]nk/secret.txt copy.txt"],
)
def test_a_glob_the_walk_cannot_resolve_asks(
    resolve_always_shell_permission, outside_link: Path, command
):
    result = resolve_always_shell_permission(command)

    assert isinstance(result, PermissionContext)
    assert result.permission is ToolPermission.ASK


def test_a_glob_past_the_walk_budget_asks(
    resolve_always_shell_permission, outside_link: Path, monkeypatch
):
    monkeypatch.setattr("vibe.core.tools.builtins.bash._GLOB_WALK_BUDGET", 1)

    result = resolve_always_shell_permission("cp l?nk/secret.txt copy.txt")

    assert isinstance(result, PermissionContext)
    assert result.permission is ToolPermission.ASK


def test_a_resolvable_glob_inside_the_workdir_stays_automatic(
    resolve_always_shell_permission, outside_link: Path
):
    result = resolve_always_shell_permission("cp ordinary.tx? copy.txt")

    assert isinstance(result, PermissionContext)
    assert result.permission is ToolPermission.ALWAYS


@pytest.mark.parametrize(
    "command",
    [
        "cat ordinary.txt",
        "cat 'fl*'",
        'cat "fl*"',
        r"cat fl\*",
        r"cat fl\?nk",
        "grep '[a-z]*' ordinary.txt",
        "cat *.txt",
    ],
)
def test_literal_patterns_and_inside_globs_stay_allowlisted(
    resolve_shell_permission, outside_link: Path, command
):
    result = resolve_shell_permission(command)

    assert isinstance(result, PermissionContext)
    assert result.permission is ToolPermission.ALWAYS


@pytest.mark.parametrize(
    "command",
    [
        "touch -- --compress-program=sh && sort *",
        "cp words.txt ./--compress-program=sh && sort *",
        "timeout 5 touch -- -S1 && timeout 5 sort *",
        "env touch -- -S1; sort *",
        "ln -s ../outside-link lk && cat l*/secret.txt",
        "git show --output=-S1 HEAD && sort *",
        "shopt -s dotglob && cat */secret.txt",
    ],
)
def test_a_glob_after_a_part_that_may_add_entries_asks(
    resolve_always_shell_permission, tmp_path: Path, command
):
    # The walk reads the directory before the line creates the names.
    _make_files(tmp_path, ("words.txt",))

    result = resolve_always_shell_permission(command)

    assert isinstance(result, PermissionContext)
    assert result.permission is ToolPermission.ASK


@pytest.mark.parametrize(
    "command",
    [
        "sort *",
        "touch *",
        "cp src/*.c copy/",
        "echo done && cat *",
        "git status && cat *",
        "cd src && cat *.c",
        "timeout 5 cat *",
        "git diff --output-indicator-new=+ && cat *",
    ],
)
def test_a_glob_beside_parts_that_add_no_entries_stays_automatic(
    resolve_always_shell_permission, tmp_path: Path, command
):
    _make_files(tmp_path, ("words.txt",))
    _make_files(tmp_path / "src", ("a.c",))

    result = resolve_always_shell_permission(command)

    assert isinstance(result, PermissionContext)
    assert result.permission is ToolPermission.ALWAYS


def test_powershell_does_not_expand_globs_into_options(tmp_path, monkeypatch):
    from vibe.core.tools.builtins.windows_shell import WindowsShellPermissionMixin

    assert WindowsShellPermissionMixin._EXPANDS_POSIX_GLOBS is False


def test_the_shell_hands_option_named_files_to_the_command(tmp_path, monkeypatch):
    # Synthetic execution control for the premise, independent of the policy.
    shell = shutil.which("sh")
    if shell is None:
        pytest.skip("POSIX shell unavailable")
    monkeypatch.chdir(tmp_path)
    _make_files(tmp_path, ("--compress-program=sh",))

    completed = subprocess.run(
        [shell, "-c", 'printf "%s\\n" *'], check=True, capture_output=True, text=True
    )

    assert completed.stdout == "--compress-program=sh\n"
