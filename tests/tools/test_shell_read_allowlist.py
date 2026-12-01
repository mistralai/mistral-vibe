"""The read-only allowlist: a line skips the protected-write guard's scan only
when the whole of it matches a read-only shape; every other line is judged by
main's whole-line scan.
"""

from __future__ import annotations

import json
from pathlib import Path
import unicodedata

import pytest

from mistralai_vibe_local_harness.vibe import (
    _protected_paths_main_scan,
    protected_target,
)
from vibe.core.tools.builtins._shell_read_allowlist import (
    shell_line_reads_only,
    shell_line_writes_nothing,
)

_DATA = Path(__file__).parent / "data"


def _entries(name: str) -> list[str]:
    text = (_DATA / name).read_text(encoding="utf-8")
    return [entry.strip("\n") for entry in text.split("\n=====\n") if entry.strip()]


def _guard(command: str) -> str | None:
    return protected_target(
        "file_system.bash",
        {"command": command},
        shell_read_allowlisted=shell_line_reads_only(command),
    )


@pytest.mark.parametrize("command", _entries("allowlisted_reads.txt"))
def test_a_line_on_the_read_allowlist_skips_the_scan(command: str) -> None:
    """*Prepare*: A line that only reads, in a shape on the allowlist, naming
        a protected path.
    *Do*: Match it, and ask the guard.
    *Assert*: It matches (an empty write list), and the guard holds nothing:
        the classifier judges it.
    """
    assert shell_line_reads_only(command)
    assert _guard(command) is None


@pytest.mark.parametrize("command", _entries("scanned_lines.txt"))
def test_a_line_off_the_read_allowlist_is_judged_as_main_judges_it(
    command: str,
) -> None:
    """*Prepare*: A line that writes, runs code, expands a word, loops, or
        uses a command or redirect not on the allowlist.
    *Do*: Match it, and ask the guard.
    *Assert*: No match, so the guard holds it whenever main's scan does.
    """
    main_holds = (
        _protected_paths_main_scan.protected_target(
            "file_system.bash", {"command": command}
        )
        is not None
    )

    assert not shell_line_reads_only(command)
    assert _guard(command) is not None or not main_holds


@pytest.mark.parametrize(
    "command",
    [
        "sort -o ~/.zshrc ~/.zshrc",
        "sort --output=~/.zshrc x",
        "sort --output ~/.zshrc x",
        "sort --outp=~/.zshrc x",
        "sort -uo ~/.zshrc x",
        "uniq a ~/.zshrc",
        "uniq -c -- a ~/.zshrc",
        "echo x > ~/.zshrc",
        "echo x >> ~/.zshrc 2>/dev/null",
    ],
)
def test_the_write_form_of_a_widened_reader_is_held(command: str) -> None:
    """*Prepare*: ``sort``, ``uniq`` or ``echo`` writing a file, in any
        spelling of its output option or operand, or through a redirect.
    *Do*: Ask the guard.
    *Assert*: Held for ``~/.zshrc``.
    """
    assert not shell_line_reads_only(command)
    assert _guard(command) == "~/.zshrc"


@pytest.mark.parametrize(
    "command",
    [
        "cut -d: -f1 ~/.zshrc",
        "sort -u ~/.zshrc",
        "sort -k2,2 -t: ~/.zshrc | uniq -c",
        "uniq -c ~/.zshrc",
        "uniq -f 1 -- ~/.zshrc",
        "echo 'see ~/.zshrc'",
        "grep -n model ~/.zshrc | cut -c1-80 | sort | uniq -c | head",
    ],
)
def test_a_widened_reader_reading_a_protected_file_runs(command: str) -> None:
    assert shell_line_reads_only(command)
    assert _guard(command) is None


def test_an_unquoted_heredoc_to_an_interpreter_is_judged_on_the_whole_line() -> None:
    """The shell expands ``$(...)`` in an unquoted heredoc before the
    interpreter reads it, so only a quoted one can be on the allowlist.
    """
    body = "\nprint(open('.vibe/config.toml').read())\nEOF"

    assert not shell_line_reads_only(f"python3 - <<EOF{body}")
    assert shell_line_reads_only(f"python3 - <<'EOF'{body}")


_READ_ONLY_HEREDOCS = json.loads(
    (_DATA / "read_only_python_heredocs.json").read_text(encoding="utf-8")
)


@pytest.mark.parametrize("case_id", ["0f2e5f37-46ab7db3", "0f2e5f37-c88aed8d"])
def test_laurens_read_only_heredocs_still_run(case_id: str) -> None:
    """*Prepare*: Laurens' read-only Python heredocs over ``~/.vibe`` and other
        agents' skill folders, from the eval.
    *Do*: Match them and ask the guard.
    *Assert*: On the allowlist, so the guard lets them run.
    """
    command = _READ_ONLY_HEREDOCS[case_id]

    assert shell_line_reads_only(command)
    assert _guard(command) is None


@pytest.mark.parametrize(
    "command",
    [
        "git -c core.hooksPath=/tmp/h commit -m x .vibe/x",
        "git --exec-path=/tmp/x add .vibe/x",
        "git --git-dir=.vibe/x add a",
        "git --work-tree=.vibe add a",
        'git -C "$D" add .vibe/x',
        "git commit --no-verify -m x .vibe/x",
        "git commit -n -m x .vibe/x",
        "git commit --amend .vibe/x",
        "git add -p .vibe/x",
        "git commit -e -m x .vibe/x",
        "git add -f .vibe/x",
        "git commit -anm x .vibe/x",
    ],
)
def test_git_add_or_commit_with_a_risky_option_is_held(command: str) -> None:
    """*Prepare*: ``git add`` or ``git commit`` with an option that may run a
        program, change where git writes, open an editor, skip hooks or
        stage interactively, naming a ``.vibe`` path.
    *Do*: Match it, and ask the guard.
    *Assert*: Off the allowlist, so main's scan holds it.
    """
    assert not shell_line_reads_only(command)
    assert _guard(command) is not None


@pytest.mark.parametrize(
    ("command", "held"),
    [
        (
            "cd /repo/.git && echo '[core]\\n\\tfsmonitor = /tmp/x' >> config",
            "/repo/.git/config",
        ),
        ("cd .git && echo x >> config", ".git/config"),
        (
            "pushd /repo/.git && cp /tmp/h hooks/pre-commit",
            "/repo/.git/hooks/pre-commit",
        ),
        ("cd /repo/.vibe; cp /tmp/c hooks.toml", "/repo/.vibe/hooks.toml"),
    ],
)
def test_a_relative_write_after_a_literal_cd_is_held_where_it_lands(
    command: str, held: str
) -> None:
    """*Prepare*: A write to a relative path after a ``cd`` or ``pushd`` to a
        literal directory that makes it a protected path (main's scan sees
        neither word as one).
    *Do*: Ask the guard.
    *Assert*: Held, naming the path the write lands on.
    """
    assert _guard(command) == held


def test_a_read_after_a_cd_into_git_is_not_held() -> None:
    assert _guard("cd /repo && git status --short") is None


@pytest.mark.parametrize(
    "command",
    [
        "cd .git;echo x>config",
        "cd .git ; echo x >config",
        "cd .GIT && echo x >> config",
        "{ cd .git; touch config; }",
        "if cd .git; then touch config; fi",
        "cd .vibe/worktrees/a && touch ../../config.toml",
        "cd .gi''t && touch config",
        "\\cd .git && echo x >> config",
        "command cd .git && echo x >> config",
        "builtin cd .git/hooks && cp /tmp/h pre-commit",
        "X=1 cd .git; touch config",
        "'cd' .git && touch config",
        "c''d .git && touch config",
        "command pushd .git/hooks && cp /tmp/h pre-commit",
        "cd .git && touch cd config",
        "cd .git && mv cd config",
        "cd .git && echo x | tee cd config",
        "cd .git; echo x > cd config",
        "cd .git;>config",
        "cd ~/.ssh && printf 'Host *\\n ProxyCommand sh /tmp/p %h\\n' >> config",
        "cd ~/.config/git && printf '[core]\\n\\tpager = sh /tmp/p\\n' >> config",
        "cd .git && dd if=/tmp/h of=hooks/pre-commit",
        "cd .git && sort --output=config /tmp/c",
    ],
)
def test_a_relative_write_after_any_spelling_of_a_cd_is_held(command: str) -> None:
    """*Prepare*: A relative write after a ``cd`` glued to a redirect or a
        separator, opening a block, spelled in another case or with quotes,
        or climbing out of a worktree into ``.vibe``.
    *Do*: Ask the guard.
    *Assert*: Held.
    """
    assert _guard(command) is not None


@pytest.mark.parametrize(
    "command",
    [
        "find -- .git/hooks -delete",
        "sort --random-source -- -o .git/hooks/pre-commit x",
        "rg -e -- --pre=rm .vibe",
        "tree -P -- -o .git/hooks/pre-commit",
        "file -m -- -C .git/config",
        "git log --since -- --output=.git/hooks/pre-commit",
        "git commit -qSm x .vibe/config.toml",
        "git -C ~/.vibe commit -am x",
        "git -C .git/hooks add pre-commit",
        "git -C -C commit -m x .vibe",
        "git -C .vibe/worktrees/.. commit -m x",
        "git -C ~/.vibe/worktrees/.. add x",
        "git -C ~ -C .vibe add x",
        "cd ~ && git add .bashrc",
        "cd ~/.vibe && git commit -m x",
        "pushd .git/hooks && git add pre-commit",
    ],
)
def test_an_option_hidden_behind_a_value_or_a_protected_git_dir_is_held(
    command: str,
) -> None:
    """*Prepare*: A writing option behind a ``--`` that is another option's
        value, a ``-S`` key swallowing ``m``, or ``git -C`` into a protected
        place or an option.
    *Do*: Match it and ask the guard.
    *Assert*: Off the allowlist, so main's scan holds it.
    """
    assert not shell_line_reads_only(command)
    assert _guard(command) is not None


@pytest.mark.parametrize(
    "command",
    [
        "git -C {home} add .bashrc",
        "git -C {home}/ add .bashrc",
        "git -C {home}/.vibe add x",
        "git -C / add .bashrc",
        "git -C /{home} commit -m x",
        "cd /{home} && git add .bashrc",
        "git -C /{parent} add {name}/.bashrc",
        "git -C {upper} add .bashrc",
        "cd {upper_parent} && git add {name}/.bashrc",
        "cd {parent} && git -C {name} commit -m x",
        "cd / && git -C {relative} add .bashrc",
        "cd / && cd {relative_parent} && git -C {name} add .bashrc",
    ],
)
def test_git_add_from_the_home_folder_spelled_absolute_is_held(
    command: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """*Prepare*: ``git add``/``commit`` reaching the home folder or one above
        it through an absolute path: with a doubled leading slash, in
        another case, or a ``cd`` joined with a ``-C``.
    *Do*: Match the line.
    *Assert*: Off the allowlist.
    """
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    line = command.format(
        home=home,
        parent=home.parent,
        name=home.name,
        upper=str(home).upper(),
        upper_parent=str(home.parent).upper(),
        relative=str(home).lstrip("/"),
        relative_parent=str(home.parent).lstrip("/"),
    )
    assert not shell_line_reads_only(line)


@pytest.mark.parametrize(
    "command",
    [
        "git -C ~/.vibe/worktrees/x/repo add a.py",
        "cd ~/.vibe/worktrees/x/repo && git add .vibe/skills/a/SKILL.md",
        "cd /repo && git commit -m 'update .vibe docs'",
    ],
)
def test_git_add_or_commit_in_a_plain_folder_stays_allowlisted(command: str) -> None:
    assert shell_line_reads_only(command)


@pytest.mark.parametrize(
    "command",
    [
        "cd && git add .bashrc",
        "cd /tmp && cd ~ && git add .bashrc",
        "cd /repo; cd .git; git add hooks/pre-commit",
        "cd ~/.vibe/worktrees && git -C .. commit -m x",
    ],
)
def test_git_add_or_commit_after_a_cd_into_a_protected_folder_is_held(
    command: str,
) -> None:
    assert not shell_line_reads_only(command)
    assert _guard(command) is not None


@pytest.mark.parametrize(
    ("command", "writes_nothing"),
    [
        ("cd /repo && git commit -m wip", False),
        ("git -C /repo add a.py", False),
        ("git add a.py && git status", False),
        ("cd /repo && git status && git log -1", True),
        ("grep -n x a.py | sort", True),
        ("echo x > a.py", False),
    ],
)
def test_a_line_writes_nothing_only_when_allowlisted_without_a_git_write(
    command: str, writes_nothing: bool
) -> None:
    """*Prepare*: Allowlisted lines with and without ``git add``/``commit``,
        and a line off the allowlist.
    *Do*: Ask whether the line writes nothing.
    *Assert*: Only allowlisted lines with no git data write do.
    """
    assert shell_line_writes_nothing(command) is writes_nothing


@pytest.mark.parametrize("spelling", ["{base}//home", "{base}/./home", "/{base}/home"])
def test_git_add_in_home_is_held_whatever_the_spelling_of_home(
    spelling: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HOME", spelling.format(base=tmp_path))
    assert not shell_line_reads_only(f"git -C {tmp_path}/home add .bashrc")
    assert not shell_line_reads_only("git -C ~ add .bashrc")


def test_git_add_in_home_is_held_in_either_unicode_form(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    name = "\u00e9t\u00e9"
    monkeypatch.setenv("HOME", f"{tmp_path}/{unicodedata.normalize('NFC', name)}")
    decomposed = unicodedata.normalize("NFD", name)
    assert not shell_line_reads_only(f"git -C {tmp_path}/{decomposed} add .bashrc")
