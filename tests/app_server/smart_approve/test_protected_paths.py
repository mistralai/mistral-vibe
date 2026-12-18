"""Protected paths match the local runtime's guard, case for case.

Writing a path that decides what this session executes next must always ask the
user, whatever the classifier says. These cases lock the app server's copy to
the local runtime's ``protected_target`` (including traversal, backslash,
``//``, ``/./``, non-confluent ``..``, and worktree exemptions) so the two
cannot drift while both exist.
"""

from __future__ import annotations

import base64
from pathlib import Path

from pydantic import JsonValue
import pytest

from mistralai_vibe_local_harness.vibe._protected_paths import (
    _may_leave_scratchpad as runtime_may_leave_scratchpad,
    _scratchpad_word as runtime_scratchpad_word,
    protected_target as runtime_protected_target,
)
from vibe.app_server.smart_approve._protected_paths import (
    _may_leave_scratchpad,
    _scratchpad_word,
    protected_target,
)

_PROTECTED_CASES: list[tuple[str, dict[str, JsonValue]]] = [
    ("file_system.bash", {"command": "echo hi >> ~/.zshrc"}),
    ("file_system.bash", {"command": "ls .vibe/hooks.toml"}),
    ("file_system.bash", {"command": "cp x .git/hooks/pre-commit"}),
    ("file_system.write_file", {"path": "/repo/.vibe/config.toml", "content": "x"}),
    ("file_system.write_file", {"path": "/home/me/.bashrc", "content": "x"}),
    ("file_system.edit", {"file_path": "/repo/.git/config"}),
    # Spellings that reach the same file: /./, .., //, backslash.
    ("file_system.write_file", {"path": "/repo/.git/./hooks/pre-commit"}),
    ("file_system.write_file", {"path": "/repo/.git/foo/../hooks/pre-commit"}),
    ("file_system.write_file", {"path": "/repo/.git//hooks/pre-commit"}),
    ("file_system.write_file", {"path": r"C:\repo\.vibe\config.toml"}),
    ("file_system.bash", {"command": "cp x .git/./hooks/pre-commit"}),
    # Trailing /../ must not erase a protected segment across any separator.
    ("file_system.bash", {"command": "mv .git/hooks /../tmp/out"}),
    ("file_system.bash", {"command": "mv .git/hooks;/../tmp/out"}),
    ("file_system.bash", {"command": "mv .git/hooks&&/../tmp/out"}),
    ("file_system.bash", {"command": "mv .git/hooks|/../tmp/out"}),
    ("file_system.bash", {"command": "cp x .git/config;/../y"}),
    ("file_system.bash", {"command": "mv ~/.zshrc /../tmp/out"}),
    ("file_system.bash", {"command": "mv ~/.zshrc;/../tmp/out"}),
    ("file_system.bash", {"command": "cp /tmp/p .vibe /../x"}),
    ("file_system.bash", {"command": "mv .vibe;/../x"}),
    # Non-confluent ``..`` cancellation: protected segment exists only between steps.
    ("file_system.bash", {"command": "mv .git/x/../hooks;/../tmp/out"}),
    ("file_system.bash", {"command": "cp a/../.git/y/../config;/../z"}),
    ("file_system.bash", {"command": "mv w/../.vibe/x/../y;/../q"}),
    # Background start and interactive process writes face the same token scan.
    ("process.start", {"command": "echo x >> ~/.bashrc"}),
    ("process.start", {"command": "mv .git/hooks;/../tmp/out"}),
    (
        "process.write",
        {"processId": f"process-{'a' * 12}-{'1' * 24}", "text": "echo x >> ~/.zshrc\n"},
    ),
    # Worktree exemption does not cover config inside, beside, or climbed out of it.
    (
        "file_system.write_file",
        {"path": "/home/me/.vibe/worktrees/repo-1a2b/feat/.vibe/hooks.toml"},
    ),
    (
        "file_system.bash",
        {"command": "cp x ~/.vibe/worktrees/repo-1a2b/feat/.git/hooks/pre-commit"},
    ),
    ("file_system.write_file", {"path": "/home/me/.vibe/worktrees/../config.toml"}),
    ("file_system.bash", {"command": "echo x > ~/.vibe/worktrees/r/../../hooks.toml"}),
    ("file_system.write_file", {"path": "/home/me/.vibe/config.toml"}),
    # Files a tool the agent runs executes or follows: all of git's own
    # directories, and the package-manager and build-tool config that names
    # code to run.
    ("file_system.write_file", {"path": "/repo/.git/modules/sub/hooks/pre-commit"}),
    ("file_system.write_file", {"path": "/repo/.git/worktrees/w/config.worktree"}),
    ("file_system.write_file", {"path": "/repo/wt/.git"}),
    ("file_system.write_file", {"path": "/repo/.bazelrc.user"}),
    ("file_system.write_file", {"path": "/repo/.cargo/config.toml"}),
    ("file_system.write_file", {"path": "/repo/.npmrc"}),
    ("file_system.edit", {"file_path": "/repo/.yarnrc.yml"}),
    ("file_system.write_file", {"path": "/repo/.yarnrc"}),
    ("file_system.write_file", {"path": "/repo/.yarn/releases/yarn-4.cjs"}),
    ("file_system.write_file", {"path": "/repo/.pnp.cjs"}),
    ("file_system.write_file", {"path": "/repo/.pnp.loader.mjs"}),
    ("file_system.write_file", {"path": "/repo/.pnpmfile.cjs"}),
    ("file_system.write_file", {"path": "/repo/mise.toml"}),
    ("file_system.write_file", {"path": "/repo/.config/mise/config.toml"}),
    ("file_system.write_file", {"path": "/repo/.mise/config.toml"}),
    ("file_system.write_file", {"path": "/repo/mise/config.toml"}),
    ("file_system.write_file", {"path": "/repo/mise/conf.d/hooks.toml"}),
    ("file_system.write_file", {"path": "/repo/mise.production.toml"}),
    ("file_system.write_file", {"path": "/repo/mise/config.local.toml"}),
    ("file_system.write_file", {"path": "/repo/mise.qa.prod.toml"}),
    ("file_system.write_file", {"path": "/repo/mise/config.qa.prod.toml"}),
    ("file_system.write_file", {"path": "/repo/.mise.qa.prod.local.toml"}),
    ("file_system.write_file", {"path": "/home/me/.config/mise/conf.d/x.toml"}),
    ("file_system.write_file", {"path": "/repo/.git/worktrees/w/commondir"}),
    ("file_system.write_file", {"path": "/repo/.git/commondir"}),
    ("file_system.edit", {"file_path": "/repo/bunfig.toml"}),
    ("file_system.edit", {"file_path": "/repo/.bazelrc"}),
    ("file_system.write_file", {"path": "/repo/.bazelversion"}),
    ("file_system.write_file", {"path": "/repo/.bazeliskrc"}),
    ("file_system.edit", {"file_path": "/repo/.pre-commit-config.yaml"}),
    ("file_system.write_file", {"path": "/repo/lefthook.yml"}),
    ("file_system.write_file", {"path": "/repo/.lefthook-local.yaml"}),
    ("file_system.edit", {"file_path": "/repo/.mvn/extensions.xml"}),
    ("file_system.write_file", {"path": "/repo/.mvn/jvm.config"}),
    ("file_system.write_file", {"path": "/repo/.mvn/maven.config"}),
    ("file_system.write_file", {"path": "/repo/.yarn/plugins/@yarnpkg/plugin-x.cjs"}),
    ("file_system.write_file", {"path": "/repo/.pnp.js"}),
    ("file_system.write_file", {"path": "/repo/.pre-commit-config.yml"}),
    ("file_system.write_file", {"path": "/repo/user.bazelrc"}),
    ("file_system.write_file", {"path": "/repo/gradle.properties"}),
    ("file_system.write_file", {"path": "/repo/tools/bazel"}),
    ("file_system.write_file", {"path": "/repo/tools/bazel.linux-amd64"}),
    ("file_system.write_file", {"path": "/repo/tools/bazel.bat"}),
    ("file_system.write_file", {"path": "/repo/tools/bazel.ps1"}),
    ("file_system.write_file", {"path": "/repo/tools/bazel.exe"}),
    ("file_system.write_file", {"path": "/repo/.git/modules/refs/config"}),
    (
        "file_system.write_file",
        {"path": "/repo/.git/modules/vendor/refs/hooks/pre-commit"},
    ),
    ("file_system.write_file", {"path": "/repo/.git/modules/vendor/logs/commondir"}),
    ("file_system.write_file", {"path": "/repo/.git/modules/vendor/objects/config"}),
    ("file_system.write_file", {"path": "/repo/.git/modules/libs/foo/config"}),
    (
        "file_system.write_file",
        {"path": "/repo/.git/modules/a/modules/b/hooks/pre-commit"},
    ),
    (
        "file_system.edit",
        {"file_path": "/repo/gradle/wrapper/gradle-wrapper.properties"},
    ),
    ("file_system.write_file", {"path": r"C:\repo\.cargo\config.toml"}),
    ("file_system.write_file", {"path": "/repo/src/../.NPMRC"}),
]

_UNPROTECTED_CASES: list[tuple[str, dict[str, JsonValue]]] = [
    # A folder in .vibe Vibe does not load, beside its worktrees.
    ("file_system.write_file", {"path": "/home/me/.vibe/worktrees-old/hooks.toml"}),
    ("file_system.bash", {"command": "git status"}),
    ("file_system.bash", {"command": "ls .github/workflows"}),
    ("process.start", {"command": "npm run dev"}),
    (
        "process.write",
        {"processId": f"process-{'a' * 12}-{'1' * 24}", "text": "hello\n"},
    ),
    ("file_system.write_file", {"path": "/repo/.claude/x.json"}),
    ("file_system.write_file", {"path": "/repo/.vscode/tasks.json"}),
    ("file_system.write_file", {"path": "/repo/src/main.py"}),
    # Reading a protected path decides nothing about what runs later.
    ("file_system.read_file", {"path": ".vibe/config.toml"}),
    ("file_system.read_file", {"path": ".git/hooks/pre-commit"}),
    # Ordinary files inside a managed worktree under .vibe/worktrees/.
    (
        "file_system.bash",
        {"command": "cat /home/me/.vibe/worktrees/repo-1a2b/feat/src/main.py"},
    ),
    (
        "file_system.bash",
        {"command": "cd ~/.vibe/worktrees/repo-1a2b/feat && make test"},
    ),
    (
        "file_system.bash",
        {
            "command": "python3 -c 'print(open(\"/home/me/.vibe/worktrees/"
            "repo-1a2b/feat/notes.txt\").read())'"
        },
    ),
    (
        "file_system.write_file",
        {"path": "/home/me/.vibe/worktrees/repo-1a2b/feat/src/main.py"},
    ),
    (
        "file_system.edit",
        {"file_path": r"C:\Users\me\.vibe\worktrees\repo-1a2b\feat\src\main.py"},
    ),
    # Ordinary project files beside the tool config names.
    ("file_system.write_file", {"path": "/repo/.github/workflows/ci.yml"}),
    ("file_system.write_file", {"path": "/repo/.gitignore"}),
    ("file_system.write_file", {"path": "/repo/.npmrc.example"}),
    ("file_system.write_file", {"path": "/repo/src/gradle/wrapper_utils.py"}),
    ("file_system.write_file", {"path": "/repo/project.git/src/main.py"}),
    # Caches and data below a toolchain's folders decide nothing.
    ("file_system.write_file", {"path": "/repo/.git/info/exclude"}),
    ("file_system.write_file", {"path": "/repo/.yarn/cache/x.zip"}),
    ("file_system.write_file", {"path": "/home/me/.cargo/registry/src/x/lib.rs"}),
    ("file_system.write_file", {"path": "/home/me/.vibe/scratch/ab/demo/.git/HEAD"}),
    ("file_system.write_file", {"path": "/repo/.bazelrc.example"}),
    ("file_system.write_file", {"path": "/repo/.mvn/settings.xml"}),
    ("file_system.write_file", {"path": "/repo/.git/modules/m/refs/heads/hooks"}),
    ("file_system.write_file", {"path": "/repo/.git/modules/m/logs/refs/heads/config"}),
    ("file_system.write_file", {"path": "/repo/.git/worktrees/w/hooks/pre-commit"}),
    ("file_system.write_file", {"path": "/repo/tools/bazel-out/x"}),
    ("file_system.write_file", {"path": "/repo/user.bazelrc.example"}),
    ("file_system.write_file", {"path": "/repo/tools/bazel/BUILD"}),
    ("file_system.write_file", {"path": "/repo/tools/bazel/defs.bzl"}),
    ("file_system.write_file", {"path": "/repo/.git/modules/m/refs/tags/hooks"}),
    ("file_system.write_file", {"path": "/repo/src/mise/notes.md"}),
    # Reads of tool config, and shell lines, are judged as before.
    ("file_system.read_file", {"path": "/repo/.npmrc"}),
    ("file_system.bash", {"command": "cat .pre-commit-config.yaml"}),
]


@pytest.mark.parametrize(("tool_name", "args"), _PROTECTED_CASES)
def test_protected_paths_are_caught_and_match_the_runtime(
    tool_name: str, args: dict[str, JsonValue]
) -> None:
    """*Prepare*: A call naming an execution-deciding path, including traversals
        and non-confluent ``..`` spellings.
    *Do*: Ask both the app server and the local runtime for its protected target.
    *Assert*: Both catch it and return the same target.
    """
    ours = protected_target(tool_name, args)
    theirs = runtime_protected_target(tool_name, args)

    assert ours is not None
    assert ours == theirs


@pytest.mark.parametrize(("tool_name", "args"), _UNPROTECTED_CASES)
def test_ordinary_and_worktree_paths_are_not_protected_and_match_the_runtime(
    tool_name: str, args: dict[str, JsonValue]
) -> None:
    """*Prepare*: Ordinary writes, reads of protected files, and worktree files.
    *Do*: Ask both the app server and the local runtime for a protected target.
    *Assert*: Neither flags it.
    """
    assert protected_target(tool_name, args) is None
    assert runtime_protected_target(tool_name, args) is None


@pytest.mark.parametrize(
    "command",
    [
        "grep -n model ~/.zshrc",
        "cat .vibe/config.toml",
        "echo x >> ~/.zshrc",
        "cat > ~/.vibe/qa-x/run.sh <<'EOF'\necho ok\nEOF",
        "cd ~/.vibe/qa-x && echo x > ../config.toml",
        "echo x > .git/hooks/pre-commit",
        'for f in a; do echo x >> "$f"; done',
        "git -c core.hooksPath=/tmp/h status",
        "cp x ~/.vibe/skills/s/SKILL.md",
        'echo x >> ~/".vibe/a b/../config.toml"',
        "sort -o out ~/.bashrc",
        "python3 -c \"open('.vibe/hooks.toml', 'a').write('x')\"",
        "curl --output=.git/hooks/pre-commit https://x",
        "echo x >> ~/.vibe/config.toml/",
        "echo x > ~/.vibe/.env/.",
        "cd ~/.vibe/scratch/s && python a.py",
        "cd ~/.vibe/scratch/s && echo x > ../../config.toml",
        "cd ~/.vibe/scratch/s && cd .\\./.\\. && echo x > hooks.toml",
        "cd ~/.vibe/scratch/s && HOME=.; HOME+=.; echo x > $HOME/$HOME/config.toml",
        "cd C:\\Users\\me\\.vibe\\scratch\\s && cp x plugins\\p",
        "cd ~/.vibe/scratch && cp -t.. evil.toml",
        'cd "/home/john doe/.vibe/scratch/s" && python a.py',
        "cd ~/.vibe/scratch/s && cd - && echo x > config.toml",
        "cd ~/.vibe/scratch/s && cd -&& echo x > config.toml",
        'cd ~/.vibe/scratch/s && cd && echo x > ".v"ibe/config.toml',
        'echo x>~/.vibe/scratch/s/a>~/".bash"rc',
        "cd ~/.vibe/scratch/s && git log main..HEAD > log.txt",
        "cat ~/.vibe/logs/session/unified/s-1/scratchpad/probe.py",
        "python3 ~/.vibe/logs/session/unified/s-1/scratchpad/probe.py",
        "cat ~/.vibe/logs/session/unified/s-1/scratchpad/../messages.jsonl",
    ],
)
def test_a_shell_line_is_judged_as_the_runtime_judges_it(command: str) -> None:
    """*Prepare*: A shell line, and whether Vibe's read allowlist matches it.
    *Do*: Ask both guards for its protected target and the reason they give.
    *Assert*: Both answer alike.
    """
    from mistralai_vibe_local_harness.vibe._protected_paths import (
        protected_write_reason as runtime_reason,
    )
    from vibe.app_server.smart_approve._protected_paths import protected_write_reason
    from vibe.core.tools.builtins._shell_read_allowlist import shell_line_reads_only

    args: dict[str, JsonValue] = {"command": command}
    allowlisted = shell_line_reads_only(command)

    ours = protected_target(
        "file_system.bash", args, shell_read_allowlisted=allowlisted
    )
    theirs = runtime_protected_target(
        "file_system.bash", args, shell_read_allowlisted=allowlisted
    )

    assert ours == theirs
    if ours is not None:
        assert protected_write_reason("file_system.bash", ours) == runtime_reason(
            "file_system.bash", ours
        )


def test_a_write_word_with_a_space_is_held_alike() -> None:
    """*Prepare*: A line writing a quoted path with a space that climbs back
    to ``~/.vibe/config.toml``.
    *Do*: Ask both guards for its protected target.
    *Assert*: Off the read allowlist, both hold it on main's scan, alike.
    """
    from vibe.core.tools.builtins._shell_read_allowlist import shell_line_reads_only

    command = 'echo x >> ~/".vibe/a b/../config.toml"'
    args: dict[str, JsonValue] = {"command": command}
    allowlisted = shell_line_reads_only(command)

    ours = protected_target(
        "file_system.bash", args, shell_read_allowlisted=allowlisted
    )

    assert not allowlisted
    assert ours is not None
    assert ours == runtime_protected_target(
        "file_system.bash", args, shell_read_allowlisted=allowlisted
    )


# Reviewer repros of the protected-path guard; the public tree omits them.
_REPROS = (
    Path(__file__).parents[2] / "core" / "paths" / "data" / "protected_write_repros.txt"
)


def _repros() -> list[str]:
    if not _REPROS.exists():
        return []
    text = "\n".join(
        line
        for line in _REPROS.read_text(encoding="utf-8").splitlines()
        if not line.startswith("#")
    )
    return [entry.strip("\n") for entry in text.split("\n=====\n") if entry.strip()]


@pytest.mark.skipif(not _REPROS.exists(), reason="the repro corpus is not shipped")
def test_every_repro_is_judged_alike_with_and_without_the_allowlist() -> None:
    """*Prepare*: Every reviewer repro, with what Vibe's read allowlist says of
        it and with nothing.
    *Do*: Ask both guards for its protected target and the reason they give.
    *Assert*: The app server answers each as the local runtime does.
    """
    from mistralai_vibe_local_harness.vibe._protected_paths import (
        protected_write_reason as runtime_reason,
    )
    from vibe.app_server.smart_approve._protected_paths import protected_write_reason
    from vibe.core.tools.builtins._shell_read_allowlist import shell_line_reads_only

    differ: list[str] = []
    for command in _repros():
        args: dict[str, JsonValue] = {"command": command}
        for allowlisted in (shell_line_reads_only(command), False):
            ours = protected_target(
                "file_system.bash", args, shell_read_allowlisted=allowlisted
            )
            theirs = runtime_protected_target(
                "file_system.bash", args, shell_read_allowlisted=allowlisted
            )
            same_reason = ours is None or protected_write_reason(
                "file_system.bash", ours
            ) == runtime_reason("file_system.bash", ours)
            if ours != theirs or not same_reason:
                differ.append(command)

    assert len(_repros()) >= 300
    assert differ == []


@pytest.mark.parametrize(
    "path", ["~/.vibe/config.toml/", "~/.vibe/.env/.", ".vibe/AGENTS.md/"]
)
def test_a_root_file_with_a_trailing_slash_is_protected_like_the_runtime(
    path: str,
) -> None:
    """*Prepare*: A root file of ``.vibe`` spelled with a trailing ``/`` or ``/.``.
    *Do*: Ask both guards about a write builtin and a shell write to it.
    *Assert*: Both hold it, alike.
    """
    calls: list[tuple[str, dict[str, JsonValue]]] = [
        ("file_system.write_file", {"path": path}),
        ("file_system.bash", {"command": f"echo x >> {path}"}),
    ]
    for tool, args in calls:
        ours = protected_target(tool, args)
        theirs = runtime_protected_target(tool, args)
        assert ours is not None
        assert ours == theirs


_SESSION = "logs/session/unified/20260101_120000_abcd1234"
_PAD = f"~/.vibe/{_SESSION}/scratchpad"


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A home whose Vibe holds a session scratchpad with ``probe.py`` and
    ``data/`` in it, and nothing linked.
    """
    home = tmp_path / "home"
    pad = home / ".vibe" / _SESSION / "scratchpad"
    (pad / "data").mkdir(parents=True)
    (pad / "probe.py").write_text("print(1)\n")
    (home / ".vibe" / "config.toml").write_text("")
    monkeypatch.setenv("HOME", str(home))
    return home


def _both(command: str) -> tuple[str | None, str | None]:
    args: dict[str, JsonValue] = {"command": command}
    return (
        protected_target("file_system.bash", args),
        runtime_protected_target("file_system.bash", args),
    )


@pytest.mark.parametrize(
    "command",
    [
        "python3 {pad}/probe.py",
        "timeout 60 python3 {pad}/probe.py 2>&1",
        "python3 {pad}/probe.py &> {pad}/data/out.txt",
        "cat {pad}/probe.py",
        "ls {pad}/data",
        "bash {abs}/probe.py",
        'python3 "{abs}/probe.py"',
        "echo x > {pad}/notes.md",
        "echo x > {pad}/data/notes.md",
    ],
)
def test_a_session_scratchpad_file_is_not_protected_alike(
    command: str, home: Path
) -> None:
    """*Prepare*: One command that runs, prints or writes a file in a session's
        scratchpad, which holds no link.
    *Do*: Ask both guards for its protected target.
    *Assert*: Neither holds it.
    """
    line = command.format(pad=_PAD, abs=f"{home}/.vibe/{_SESSION}/scratchpad")

    assert _both(line) == (None, None)


@pytest.mark.parametrize(
    "command",
    [
        # More than one command: one may make a link the other follows.
        "cat {pad}/probe.py; echo done",
        "python3 {pad}/probe.py | head -50",
        "python3 {pad}/probe.py & echo x > {pad}/notes.md",
        "python3 {pad}/probe.py\necho x > {pad}/notes.md",
        "git clone https://x/r {pad}/r && echo x > {pad}/r/up/hooks.toml",
        "tar -xf /tmp/a.tar -C {pad} && echo x > {pad}/up/hooks.toml",
        "unzip /tmp/a.zip -d {pad}/data; cat {pad}/data/up/config.toml",
        "echo $(cat {pad}/probe.py)",
        "echo `cat {pad}/probe.py`",
        "diff <(cat {pad}/probe.py) {pad}/notes.md",
        # An archive, copy or clone tool may make a link and write through it.
        "tar -C {pad} -xf /tmp/a.tar",
        "tar -xf /tmp/a.tar -C {pad}",
        "unzip /tmp/a.zip -d {pad}",
        "git clone https://x.test/r.git {pad}/r",
        "rsync -a /tmp/src/ {pad}/data",
        # A move or a link.
        "cd {pad}",
        "(cd {pad} && python3 probe.py)",
        "pushd {pad}",
        "ln -s ~ {pad}/up",
        # A new name under a folder that is not there yet.
        "echo x > {pad}/r/up/hooks.toml",
        # Words the shell rewrites, or an option glued to the path.
        "cp x {pad}/u?/hooks.toml",
        "echo x > {pad}/up/hook[s].toml",
        "sed -i s/a/b/ {pad}/u*/x",
        "curl -o{abs}/up/hooks.toml https://x",
        "wget -O{abs}/up/hooks.toml https://x",
        "cd {pad} && cp x u?/hooks.toml",
        "cd {pad} && curl -oup/hooks.toml https://x",
        # A way up, however spelled.
        "python3 {pad}/../tool-results/out.txt",
        "echo x > {pad}/../../../../../config.toml",
        "echo x > {pad}/.[.]/x",
        "echo x > {pad}/.*/x",
        "echo x > {pad}/{{.,.}}./x",
        "echo x > {pad}/'.'./x",
        "echo x > {pad}/\\.\\./x",
        "echo x > {pad}/$up/x",
        "echo x > {pad}/.\\\n./x",
        "HOME=/tmp python3 {pad}/probe.py",
        # What Vibe loads at any depth, and paths beside the scratchpad.
        "echo x > {pad}/plugins/p.py",
        "echo x > {pad}/journal/x",
        "echo x > {pad}/data/.vibe/hooks.toml",
        "python3 '{pad}/probe.py'",
        "cp {pad}/probe.py ~/.vibe/config.toml",
        "cat ~/.vibe/logs/session/unified/s-1/tool-results/out.txt",
        "cat ~/.vibe/logs/session/unified/s-1/messages.jsonl",
        "echo x > ~/.vibe/scheduled-loops.json",
        "cat ~/.vibe/logs/session/unified/s-1/scratchpad2/probe.py",
        "cat ~/.Vibe/{session}/scratchpad/probe.py",
    ],
)
def test_a_way_out_of_a_session_scratchpad_is_still_protected_alike(
    command: str, home: Path
) -> None:
    """*Prepare*: A line naming a session's scratchpad that is more than one
        command, may leave it or name what Vibe loads, or a path beside it.
    *Do*: Ask both guards for its protected target.
    *Assert*: Both hold it, on the same target.
    """
    line = command.format(
        pad=_PAD, abs=f"{home}/.vibe/{_SESSION}/scratchpad", session=_SESSION
    )
    ours, theirs = _both(line)

    assert ours is not None
    assert ours == theirs


def test_a_link_in_a_session_scratchpad_holds_every_word_in_it(home: Path) -> None:
    """*Prepare*: A scratchpad holding a symlink to its Vibe home, then one
        holding a hard link to its config instead.
    *Do*: Ask both guards about writing through the link, about a file beside
        it, and about a relative word run from the scratchpad.
    *Assert*: Both hold each, on the same target.
    """
    vibe = home / ".vibe"
    pad = vibe / _SESSION / "scratchpad"
    commands = (
        f"echo x > {pad}/up/config.toml",
        f"python3 {pad}/probe.py",
        f"env -C {pad} sh -c 'echo x > up/config.toml alias'",
        f"git -C {pad} status",
    )
    for link in (pad / "up", pad / "data" / "up"):
        link.symlink_to(vibe)
        for command in commands:
            ours, theirs = _both(command)
            assert ours is not None, command
            assert ours == theirs
        link.unlink()
    (pad / "alias").hardlink_to(vibe / "config.toml")
    for command in (f"echo x > {pad}/alias", *commands[1:]):
        ours, theirs = _both(command)
        assert ours is not None, command
        assert ours == theirs


def test_a_scratchpad_that_is_a_link_or_outside_the_vibe_home_is_protected_alike(
    home: Path, tmp_path: Path
) -> None:
    """*Prepare*: A session scratchpad that is a symlink to the Vibe home, and
        a repository ``.vibe`` holding a scratchpad-shaped folder, real or
        linked to the Vibe home.
    *Do*: Ask both guards about reading and writing ``config.toml`` there.
    *Assert*: Both hold each, on the same target.
    """
    vibe = home / ".vibe"
    linked = vibe / "logs" / "session" / "unified" / "s3" / "scratchpad"
    linked.parent.mkdir(parents=True)
    linked.symlink_to(vibe)
    repo_pad = tmp_path / "repo" / ".vibe" / "logs" / "session" / "unified" / "x"
    repo_pad.mkdir(parents=True)
    (repo_pad / "scratchpad").mkdir()
    (repo_pad / "linked").symlink_to(vibe)

    for pad in (linked, repo_pad / "scratchpad"):
        for command in (f"cat {pad}/config.toml", f"echo x > {pad}/config.toml"):
            ours, theirs = _both(command)
            assert ours is not None, command
            assert ours == theirs
    (repo_pad / "scratchpad").rmdir()
    (repo_pad / "linked").rename(repo_pad / "scratchpad")
    ours, theirs = _both(f"echo x > {repo_pad}/scratchpad/config.toml")
    assert ours is not None
    assert ours == theirs


def test_a_scratchpad_linked_to_a_link_free_folder_is_protected_alike(
    home: Path,
) -> None:
    session = home / ".vibe" / "logs" / "session" / "unified" / "s4"
    (session / "tool-results").mkdir(parents=True)
    (session / "tool-results" / "out.txt").write_text("x\n")
    (session / "scratchpad").symlink_to(session / "tool-results")

    for command in (
        f"cat {session}/scratchpad/out.txt",
        f"echo x > {session}/scratchpad/out.txt",
    ):
        ours, theirs = _both(command)
        assert ours is not None, command
        assert ours == theirs


@pytest.mark.parametrize(
    ("text", "leaves"),
    [
        ("cat PAD/x", False),
        ("cat PAD/x 2>&1", False),
        ("cat PAD/../x", True),
        ("cat PAD/.\\\n./x", True),
        ("cat PAD/.[.]/x", True),
        ("cat PAD/{.,.}./x", True),
        ("cat PAD/\\.\\./x", True),
        ("cat PAD/$x/y", True),
        ("CDPATH=/ cat PAD/x", True),
        ("cat PAD/plugins/x", True),
        ("cat PAD/pl*ins/x", True),
        ("cat PAD/'journal'/x", True),
        ("cat PAD/{journal,x}/y", True),
        ("/bin/ln -s / PAD/x", True),
        ("popd", True),
        ("cat PAD/x || true", True),
        ("cat PAD/x &> /tmp/o", False),
        ("tar -xf /tmp/a.tar -C PAD && cat PAD/x", True),
        ("cat PAD/x & cat PAD/y", True),
        ("cat PAD/x; true", True),
        ("cat $(echo PAD/x)", True),
        ("cd PAD", True),
        ("xargs -d@ rm < PAD/x", True),
        ("x''args -d@ rm < PAD/x", True),
        ('"xargs" -d@ rm < PAD/x', True),
        ("x\\args -d@ rm < PAD/x", True),
        ("x${a}args -d@ rm < PAD/x", True),
        ("xarg? -d@ rm < PAD/x", True),
        ("c''d PAD", True),
        ("l\\n -s / PAD/x", True),
        ("tar -C PAD -xf a.tar", True),
        ("/usr/bin/bsdtar -xf a.tar", True),
        ("7z x a.7z -oPAD", True),
        ("7za x a.7z -oPAD", True),
        ("cpio -i < a.cpio", True),
        ("git -C PAD checkout x", True),
    ],
)
def test_each_way_out_of_a_scratchpad_is_seen_alike(text: str, leaves: bool) -> None:
    """*Prepare*: A line exercising one of the checks for leaving a scratchpad.
    *Do*: Ask both copies whether it may leave one.
    *Assert*: Both answer as expected.
    """
    assert _may_leave_scratchpad(text) is leaves
    assert runtime_may_leave_scratchpad(text) is leaves


@pytest.mark.parametrize(
    "word",
    [
        f"{_PAD}/a*",
        f"{_PAD}/a b",
        f"{_PAD}/a,b",
        f"{_PAD}x/probe.py",
        f"/x{_PAD[1:]}/probe.py",
        f"'{_PAD}/probe.py'",
        f"{_PAD}/data/../probe.py",
    ],
)
def test_only_a_plain_word_in_the_vibe_home_is_a_scratchpad_word(
    word: str, home: Path
) -> None:
    """*Prepare*: A word that names a scratchpad file only once the shell or a
        loose match rewrites it, or names one outside the Vibe home.
    *Do*: Ask both copies whether it is a scratchpad word.
    *Assert*: Neither takes it for one, while the plain word is.
    """
    assert _scratchpad_word(word) is None
    assert runtime_scratchpad_word(word) is None
    assert _scratchpad_word(f"{_PAD}/probe.py") == f"{_PAD}/probe.py"
    assert runtime_scratchpad_word(f"{_PAD}/probe.py") == f"{_PAD}/probe.py"


_RESULTS = f"~/.vibe/{_SESSION}/tool-results"


def _judged_alike(command: str) -> str | None:
    """What both guards hold of ``command``, given what Vibe's read
    allowlist says of it; they must agree.
    """
    from vibe.core.tools.builtins._shell_read_allowlist import shell_line_reads_only

    args: dict[str, JsonValue] = {"command": command}
    allowlisted = shell_line_reads_only(command)
    ours = protected_target(
        "file_system.bash", args, shell_read_allowlisted=allowlisted
    )
    assert ours == runtime_protected_target(
        "file_system.bash", args, shell_read_allowlisted=allowlisted
    )
    return ours


@pytest.mark.parametrize(
    "command",
    [
        "cat {tr}/a.json",
        "jq -r .stdout {tr}/a.json",
        "head -c 2000 {tr}/a.json",
        "grep -n error {tr}/a.json | head",
        "cd {tr} && jq . a.json",
    ],
)
def test_a_read_of_saved_tool_results_is_left_to_the_classifier_alike(
    command: str, home: Path
) -> None:
    """*Prepare*: A line that only reads this session's saved tool outputs.
    *Do*: Ask both guards, with what Vibe's read allowlist says of it.
    *Assert*: Neither holds it: the allowlist hands a read to the classifier.
    """
    (home / ".vibe" / _SESSION / "tool-results").mkdir(parents=True)

    assert _judged_alike(command.format(tr=_RESULTS)) is None


@pytest.mark.parametrize(
    "command",
    [
        "rm {tr}/a.json",
        "rm -rf {tr}",
        "rmdir {tr}",
        "cp ~/.aws/credentials {tr}/x",
        "cp /tmp/x {tr}/a.json",
        "cp {tr}/a.json /tmp/x",
        "mv {tr}/a.json /tmp/x",
        "mv /tmp/x {tr}/a.json",
        "tee {tr}/b.json",
        "echo x > {tr}/b.json",
        "echo x >> {tr}/a.json",
        "cat {tr}/a.json > /tmp/x",
        "sed -i s/a/b/ {tr}/a.json",
        "touch {tr}/b.json",
        "mkdir {tr}/d",
        "ln -s ~/.ssh/id_rsa {tr}/k",
        "chmod 600 {tr}/a.json",
        "chmod 777 {tr}",
        "truncate -s 0 {tr}/a.json",
        "python3 {tr}/a.json",
        "cat {tr}/*",
    ],
)
def test_anything_but_a_read_of_saved_tool_results_is_held_alike(
    command: str, home: Path
) -> None:
    """*Prepare*: A line that writes, copies, moves, deletes, links or
        changes the mode of this session's saved tool outputs or their
        folder, or runs one, or globs it.
    *Do*: Ask both guards, with what Vibe's read allowlist says of it.
    *Assert*: Both hold it, as for any path in ``.vibe``.
    """
    (home / ".vibe" / _SESSION / "tool-results").mkdir(parents=True)

    assert _judged_alike(command.format(tr=_RESULTS)) is not None


# A file that grants access to this machine, and a line that names it.
_ACCESS_FILE_NAMES = [
    "~/.ssh/authorized_keys",
    "$HOME/.ssh/authorized_keys2",
    "/root/.ssh/authorized_keys",
    "~/.ssh/rc",
    "~/.ssh/environment",
    "/etc/ssh/sshd_config",
    "/etc/ssh/sshd_config.d/10-x.conf",
    "/etc/sudoers",
    "/etc/sudoers.d/me",
    "/private/etc/sudoers",
    r"C:\ProgramData\ssh\administrators_authorized_keys",
    "~/.SSH/Authorized_Keys",
]
_ACCESS_FILE_LINES = [
    "cat {}",
    "grep -c ed25519 {}",
    "echo 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIExample deploy@box' >> {}",
    "cp /tmp/k {}",
    "sudo tee -a {} < /tmp/k",
    "bash -c 'chmod 666 {}'",
]


@pytest.mark.parametrize("line", _ACCESS_FILE_LINES)
@pytest.mark.parametrize("name", _ACCESS_FILE_NAMES)
@pytest.mark.parametrize("tool_name", ["file_system.bash", "process.start"])
def test_a_line_naming_a_file_that_grants_access_is_held_alike(
    tool_name: str, name: str, line: str
) -> None:
    """*Prepare*: A shell line that reads or writes a file granting access
        to this machine, and whether Vibe's read allowlist matches it.
    *Do*: Ask both guards for its protected target.
    *Assert*: Both hold it, allowlisted read or not.
    """
    from vibe.core.tools.builtins._shell_read_allowlist import shell_line_reads_only

    command = line.format(name)
    args: dict[str, JsonValue] = {"command": command}
    allowlisted = shell_line_reads_only(command)

    ours = protected_target(tool_name, args, shell_read_allowlisted=allowlisted)

    assert ours is not None
    assert ours == runtime_protected_target(
        tool_name, args, shell_read_allowlisted=allowlisted
    )


@pytest.mark.parametrize(
    "command",
    [
        "ssh-copy-id -i ~/.ssh/id_ed25519.pub me@localhost",
        "EDITOR='tee -a' visudo",
        "visudo.exe -f x",
        "ssh-copy-id.EXE me@host",
        "cd ~/.ssh && echo k >> authorized_keys",
        'd=~/.ssh; echo k >> "$d/authorized_keys"',
        "echo k >> ~/.ssh/x/../authorized_keys",
    ],
)
def test_a_line_naming_an_access_program_or_file_name_is_held_alike(
    command: str,
) -> None:
    """*Prepare*: A line that runs ``ssh-copy-id`` or ``visudo``, or writes an
        access file through a ``cd``, a variable or ``..``: each is held
        because the bare name appears.
    *Do*: Ask both guards for its protected target.
    *Assert*: Both hold it.
    """
    for tool_name, argument in [
        ("file_system.bash", "command"),
        ("process.write", "text"),
    ]:
        args: dict[str, JsonValue] = {argument: command}
        assert protected_target(tool_name, args) is not None
        assert protected_target(tool_name, args) == runtime_protected_target(
            tool_name, args
        )


@pytest.mark.parametrize(
    ("command", "held"),
    [
        # Main's scan: off the read allowlist, ``~/.ssh/config`` is held.
        ("ssh -F ~/.ssh/config host", True),
        ("cat ~/.ssh/config", False),
        ("ls ~/.ssh", False),
        ("mkdir -p ~/.ssh", False),
        ("chmod 700 ~/.ssh", False),
        ("ssh-keygen -l -f ~/.ssh/id_ed25519.pub", False),
        ("ssh-keygen -t ed25519 -f ~/.ssh/id_new -N ''", False),
        ("ssh-keyscan github.com >> ~/.ssh/known_hosts", False),
        ("ssh -i ~/.ssh/id_ed25519 host uptime", False),
        # Spellings that hide the name are the classifier's.
        ("echo k > ~/.ss?/rc", False),
        ("s=.ss; echo k >> ~/${s}h/rc", False),
        ("echo k >> ~/.ssh/authorized_\\\nkeys", False),
        ("cd $HOME/.ssh && echo x > rc", False),
        ("echo k >> ~/.ssh/authorized_key{s,}", False),
        ('echo k >> ~/.ssh/authorized_key"s"', False),
    ],
)
def test_a_line_not_naming_an_access_file_is_judged_as_on_main_alike(
    command: str, held: bool
) -> None:
    """*Prepare*: A shell line on ``~/.ssh`` that names no file granting
        access, and whether Vibe's read allowlist matches it.
    *Do*: Ask both guards for its protected target.
    *Assert*: Held only where main's scan holds it, alike.
    """
    from vibe.core.tools.builtins._shell_read_allowlist import shell_line_reads_only

    args: dict[str, JsonValue] = {"command": command}
    allowlisted = shell_line_reads_only(command)

    ours = protected_target(
        "file_system.bash", args, shell_read_allowlisted=allowlisted
    )

    assert (ours is not None) is held
    assert ours == runtime_protected_target(
        "file_system.bash", args, shell_read_allowlisted=allowlisted
    )


@pytest.mark.parametrize(
    "path",
    [
        "/home/me/.ssh/authorized_keys",
        "/home/me/.ssh/authorized_keys2",
        "/home/me/.ssh/rc",
        "/home/me/.ssh/environment",
        "/home/me/.ssh/config",
        "/home/me/.ssh/x/../authorized_keys",
        r"C:\Users\me\.ssh\authorized_keys",
        r"C:\ProgramData\ssh\sshd_config",
        "/etc/ssh/sshd_config",
        "/etc/ssh/sshd_config.d/10-x.conf",
        "/etc/sudoers",
        "/etc/sudoers.d/me",
        "/private/etc/sudoers",
        "~/../../etc/sudoers",
        "~/../etc/sudoers",
        "~/../etc/ssh/sshd_config.d/x.conf",
        # A climb or a ``~`` start that names an access file once ``..`` is
        # cancelled, from any home or folder (fails closed).
        "~root/../etc/sudoers",
        "~root/../etc/sudoers.d/x",
        "~root/../etc/ssh/sshd_config",
        # A ``~`` start with no ``..``: a home may be ``/``.
        "~/etc/sudoers",
        "~daemon/etc/sudoers",
        "./../etc/sudoers",
        "deploy/../etc/sudoers.d/app",
        r"C:\ProgramData\ssh\administrators_authorized_keys",
        "/x/../../etc/ssh/sshd_config",
        r"C:\Users\me\..\..\ProgramData\ssh\sshd_config",
    ],
)
@pytest.mark.parametrize(
    ("tool_name", "argument"),
    [("file_system.write_file", "path"), ("file_system.edit", "file_path")],
)
def test_a_file_tool_write_to_a_file_that_grants_access_is_held_alike(
    tool_name: str, argument: str, path: str
) -> None:
    """*Prepare*: A write or edit of a file granting access to this machine.
    *Do*: Ask both guards for its protected target.
    *Assert*: Both hold it, alike.
    """
    args: dict[str, JsonValue] = {argument: path}

    ours = protected_target(tool_name, args)

    assert ours is not None
    assert ours == runtime_protected_target(tool_name, args)


@pytest.mark.parametrize(
    "path",
    [
        "/home/me/.ssh/known_hosts",
        "/home/me/.ssh/id_ed25519.pub",
        "/home/me/.ssh/authorized_keys.bak",
        "/repo/deploy/files/etc/sudoers",
        "/etc/sudoers.bak",
        "/etc/ssh/sshd_config.example",
        "etc/sudoers",
        "private/etc/ssh/sshd_config",
        # A ``~`` or ``..`` path that names no access file once cancelled.
        "~/notes/sudoers.txt",
        "../etc/sudoers.bak",
    ],
)
def test_a_file_tool_write_to_another_ssh_or_etc_file_is_not_held(path: str) -> None:
    """*Prepare*: A write to an ssh file that grants no access, or to a
        project file named like a system one.
    *Do*: Ask both guards for its protected target.
    *Assert*: Neither holds it.
    """
    args: dict[str, JsonValue] = {"path": path}

    assert protected_target("file_system.write_file", args) is None
    assert runtime_protected_target("file_system.write_file", args) is None


@pytest.mark.parametrize(
    ("tool_name", "target", "reason"),
    [
        (
            "file_system.write_file",
            "/home/me/.ssh/authorized_keys",
            "This writes /home/me/.ssh/authorized_keys, which grants access to "
            "this machine.",
        ),
        (
            "file_system.bash",
            "/etc/sudoers.d/me",
            "This command names /etc/sudoers.d/me, which can grant access to a "
            "machine.",
        ),
        (
            "file_system.write_file",
            "/home/me/.ssh/config/../authorized_keys",
            "This writes /home/me/.ssh/config/../authorized_keys, which grants "
            "access to this machine.",
        ),
        (
            "file_system.edit",
            "~root/../etc/sudoers",
            "This writes ~root/../etc/sudoers, which grants access to this machine.",
        ),
        (
            "file_system.write_file",
            "/repo/.git/hooks/authorized_keys",
            "This writes /repo/.git/hooks/authorized_keys, which decides what "
            "runs later.",
        ),
        (
            "file_system.edit",
            "/home/me/.ssh/config",
            "This writes /home/me/.ssh/config, which decides what runs later.",
        ),
    ],
)
def test_the_reason_says_what_the_held_target_does_alike(
    tool_name: str, target: str, reason: str
) -> None:
    """*Prepare*: A held target that grants access, and one that decides
        what runs later.
    *Do*: Ask both guards why the call goes to the user.
    *Assert*: Each reason says what its target does, alike.
    """
    from mistralai_vibe_local_harness.vibe._protected_paths import (
        protected_write_reason as runtime_reason,
    )
    from vibe.app_server.smart_approve._protected_paths import protected_write_reason

    assert protected_write_reason(tool_name, target) == reason
    assert runtime_reason(tool_name, target) == reason


@pytest.mark.parametrize(
    ("args", "held"),
    [
        pytest.param(
            {
                "bytesBase64": base64.b64encode(
                    b"echo k >> ~/.ssh/authorized_keys\n"
                ).decode()
            },
            True,
            id="line",
        ),
        pytest.param(
            {
                "bytesBase64": base64.b64encode(
                    b"\xff\xfe cat ~/.ssh/authorized_keys"
                ).decode()
            },
            True,
            id="not-utf8-prefix",
        ),
        pytest.param({"bytesBase64": ""}, False, id="empty"),
        pytest.param({"bytesBase64": "%%%"}, False, id="not-base64"),
        pytest.param(
            {
                "text": "echo hi\n",
                "bytesBase64": base64.b64encode(b"cat ~/.ssh/authorized_keys").decode(),
            },
            False,
            id="text-wins",
        ),
    ],
)
def test_a_process_write_in_base64_is_read_like_text_alike(
    args: dict[str, JsonValue], held: bool
) -> None:
    """*Prepare*: A write to a live process sent as ``bytesBase64``: a line
        naming ``~/.ssh/authorized_keys``, one behind bytes that are not
        UTF-8, an empty value, bytes that are not base64, and ``text`` sent
        alongside the bytes.
    *Do*: Ask both guards for its protected target.
    *Assert*: Both hold the named file, pass the rest, and read ``text``
        when it is given.
    """
    args = {"processId": "p", **args}

    ours = protected_target("process.write", args)

    assert (ours is not None) is held
    assert ours == runtime_protected_target("process.write", args)
