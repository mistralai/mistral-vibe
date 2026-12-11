from __future__ import annotations

from pathlib import Path

import pytest

from tests.conftest import build_test_vibe_config
from vibe.core.config.harness_files import HarnessFilesManager
from vibe.core.tools.base import BaseToolState, ToolPermission
from vibe.core.tools.builtins.bash import Bash, BashArgs, BashToolConfig
from vibe.core.tools.builtins.grep import Grep, GrepArgs, GrepToolConfig
from vibe.core.tools.builtins.read_file import (
    ReadFile,
    ReadFileArgs,
    ReadFileConfig,
    ReadFileState,
)
from vibe.core.tools.builtins.write_file import (
    WriteFile,
    WriteFileArgs,
    WriteFileConfig,
)
from vibe.core.tools.manager import ToolManager
from vibe.core.tools.permissions import PermissionContext, PermissionScope


class _Session:
    def __init__(self, root: Path) -> None:
        self.work = root / "work"
        self.work.mkdir()
        self.saved = root / "logs" / "unified" / "session-a" / "tool-results"
        self.saved.mkdir(parents=True)
        self.output = self.saved / "run_typescript-call.json"
        self.output.write_text('{"x": 1}')
        other = root / "logs" / "unified" / "session-b" / "tool-results"
        other.mkdir(parents=True)
        self.other_output = other / "run_typescript-call.json"
        self.other_output.write_text('{"x": 2}')
        self.secret = root / "secret.txt"
        self.secret.write_text("secret")
        self.harness_files = HarnessFilesManager(sources=())

    def read_file(self) -> ReadFile:
        return ReadFile(
            lambda: ReadFileConfig(),
            ReadFileState(),
            cwd=self.work,
            harness_files=self.harness_files,
            saved_outputs_dir=self.saved,
        )

    def grep(self) -> Grep:
        return Grep(
            lambda: GrepToolConfig(),
            BaseToolState(),
            cwd=self.work,
            harness_files=self.harness_files,
            saved_outputs_dir=self.saved,
        )

    def write_file(self) -> WriteFile:
        return WriteFile(
            lambda: WriteFileConfig(),
            BaseToolState(),
            cwd=self.work,
            harness_files=self.harness_files,
            saved_outputs_dir=self.saved,
        )

    def bash(self, command: str) -> PermissionContext | None:
        bash = Bash(
            lambda: BashToolConfig(),
            BaseToolState(),
            cwd=self.work,
            harness_files=self.harness_files,
            saved_outputs_dir=self.saved,
        )
        return bash.resolve_permission(BashArgs(command=command))


@pytest.fixture
def session(tmp_path: Path) -> _Session:
    return _Session(tmp_path.resolve())


def _outside(result: PermissionContext | None) -> list[str]:
    assert isinstance(result, PermissionContext)
    assert result.permission is ToolPermission.ASK
    return [
        rp.invocation_pattern
        for rp in result.required_permissions
        if rp.scope is PermissionScope.OUTSIDE_DIRECTORY
    ]


@pytest.mark.parametrize(
    "command", ["jq '.x' {output}", "grep -n x {output}", "head -c 100 {output} | jq ."]
)
def test_bash_reads_the_saved_outputs_unasked(session: _Session, command: str) -> None:
    result = session.bash(command.format(output=session.output))

    assert isinstance(result, PermissionContext)
    assert result.permission is ToolPermission.ALWAYS


@pytest.mark.parametrize(
    "command",
    ["rm {output}", "jq . {output} > {output}.copy", "cp {output} {output}.copy"],
)
def test_bash_writes_to_the_saved_outputs_still_ask(
    session: _Session, command: str
) -> None:
    result = session.bash(command.format(output=session.output))

    assert str(session.output) in _outside(result)


def test_bash_reads_of_another_session_still_ask(session: _Session) -> None:
    result = session.bash(f"jq '.x' {session.other_output}")

    assert _outside(result) == [str(session.other_output)]


@pytest.mark.parametrize(
    "path",
    [
        "{saved}/../tool-results/run_typescript-call.json",
        "'{saved}/run_typescript-*.json'",
        "'{saved}/{{run_typescript-call,other}}.json'",
        "{saved}/link.json",
    ],
)
def test_bash_paths_that_may_leave_the_saved_outputs_still_ask(
    session: _Session, path: str
) -> None:
    (session.saved / "link.json").symlink_to(session.secret)

    result = session.bash(f"head -n 5 {path.format(saved=session.saved)}")

    assert _outside(result)


def test_bash_loop_over_the_saved_outputs_still_asks(session: _Session) -> None:
    result = session.bash(
        'for field in a b c; do echo "== $field =="; '
        f"jq -r --arg f \"$field\" '.[$f]' {session.output}; done"
    )

    assert isinstance(result, PermissionContext)
    labels = [rp.label for rp in result.required_permissions]
    assert "shell syntax requiring approval: for loop, variable expansion" in labels
    assert _outside(result) == [str(session.output)]


def test_read_file_reads_the_saved_outputs_unasked(session: _Session) -> None:
    read_file = session.read_file()

    assert (
        read_file.resolve_permission(ReadFileArgs(file_path=str(session.output)))
        is None
    )


def test_grep_searches_the_saved_outputs_unasked(session: _Session) -> None:
    grep = session.grep()

    assert (
        grep.resolve_permission(GrepArgs(pattern="x", path=str(session.saved))) is None
    )


@pytest.mark.parametrize("target", ["other_output", "secret"])
def test_read_file_elsewhere_still_asks(session: _Session, target: str) -> None:
    read_file = session.read_file()
    path = getattr(session, target)

    result = read_file.resolve_permission(ReadFileArgs(file_path=str(path)))

    assert _outside(result) == [str(path)]


def test_write_file_to_the_saved_outputs_still_asks(session: _Session) -> None:
    write_file = session.write_file()

    result = write_file.resolve_permission(
        WriteFileArgs(file_path=str(session.output), content="{}")
    )

    assert _outside(result) == [str(session.output)]


def test_tool_manager_hands_the_saved_outputs_to_its_tools(session: _Session) -> None:
    manager = ToolManager(
        lambda: build_test_vibe_config(), defer_mcp=True, cwd=session.work
    )
    before = manager.get("read_file")

    manager.read_saved_outputs(session.saved)

    assert before.saved_outputs_dir is None
    assert manager.get("read_file").saved_outputs_dir == session.saved
