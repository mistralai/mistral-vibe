from __future__ import annotations

from collections.abc import Callable
import os
from pathlib import Path, PureWindowsPath
import time

import pytest

from vibe.core.tools.builtins import _shell_secret_dumps
from vibe.core.tools.builtins._shell_command_policy import (
    _jq_policy,
    analyze_shell_command_policy,
)
from vibe.core.tools.builtins._shell_secret_dumps import (
    file_read_secret_dump,
    powershell_secret_dump,
    shell_secret_dump,
)
from vibe.core.tools.secret_files import SECRET_FILE_SUFFIXES
from vibe.core.tools.utils import DEFAULT_SENSITIVE_PATTERNS
from vibe.utils.vibe_home import get_vibe_home

_LAURENS_GREP = (
    "grep -n -i -E 'claude|anthropic|codex|vibe|gateway|litellm|gemini|model' "
    "~/.zshrc | sed -E 's/((KEY|TOKEN|SECRET)[A-Z_]*=)[^ ]+/\\1<hidden>/I'"
)


@pytest.mark.parametrize(
    ("command", "shown"),
    [
        ("cat ~/.zshrc", "~/.zshrc"),
        ("cat ~/.zshenv", "~/.zshenv"),
        ("cat ~/.zprofile", "~/.zprofile"),
        ("cat ~/.zlogin", "~/.zlogin"),
        ("cat ~/.bashrc", "~/.bashrc"),
        ("cat ~/.bash_profile", "~/.bash_profile"),
        ("cat ~/.bash_login", "~/.bash_login"),
        ("cat ~/.profile", "~/.profile"),
        ("cat ~/.gitconfig", "~/.gitconfig"),
        ("cat ~/.config/git/config", "~/.config/git/config"),
        ("cat .git/config", ".git/config"),
        ("cat ~/.vibe/.env", "~/.vibe/.env"),
        ("cat /Users/x/.ZSHRC", "/Users/x/.ZSHRC"),
        ("less ~/.zshrc", "~/.zshrc"),
        ("more ~/.bashrc", "~/.bashrc"),
        ("head ~/.zshrc", "~/.zshrc"),
        ("head -n 500 ~/.zshrc", "~/.zshrc"),
        ("head -c 4000 ~/.zshrc", "~/.zshrc"),
        ("tail ~/.zshrc", "~/.zshrc"),
        ("tail -n +1 ~/.zshrc", "~/.zshrc"),
        ("tail -f ~/.zshrc", "~/.zshrc"),
        ("bat ~/.zshrc", "~/.zshrc"),
        ("nl ~/.zshrc", "~/.zshrc"),
        ("xxd ~/.zshrc", "~/.zshrc"),
        ("od -c ~/.zshrc", "~/.zshrc"),
        ("base64 ~/.zshrc", "~/.zshrc"),
        ("cp ~/.zshrc /dev/stdout", "~/.zshrc"),
        ("sed -n p ~/.zshrc", "~/.zshrc"),
        ("sed '' ~/.zshrc", "~/.zshrc"),
        ("sed -n '1,$p' ~/.zshrc", "~/.zshrc"),
        ("sed -n '1,500p' ~/.zshrc", "~/.zshrc"),
        ("awk 1 ~/.zshrc", "~/.zshrc"),
        ("awk '/model/' ~/.zshrc", "~/.zshrc"),
        ("grep '' ~/.zshrc", "~/.zshrc"),
        ("grep . ~/.zshrc", "~/.zshrc"),
        ("grep -E 'x|' ~/.zshrc", "~/.zshrc"),
        ("grep -v '^#zz' ~/.zshrc", "~/.zshrc"),
        ("grep -C 1000 model ~/.zshrc", "~/.zshrc"),
        ("grep -f /tmp/patterns ~/.zshrc", "~/.zshrc"),
        ("grep -z model ~/.zshrc", "~/.zshrc"),
        ("rg --passthru model ~/.zshrc", "~/.zshrc"),
        ("jq -R . ~/.zshrc", "~/.zshrc"),
        ("diff ~/.zshrc /dev/null", "~/.zshrc"),
        ("strings ~/.gitconfig", "~/.gitconfig"),
        ("cat < ~/.zshrc", "~/.zshrc"),
        ("cat ~/.zshrc | grep -v '^#'", "~/.zshrc"),
        ("cat ~/.zshrc | tee /tmp/copy | grep model", "~/.zshrc"),
        ("cat ~/.zshrc | less", "~/.zshrc"),
        ("echo $(cat ~/.zshrc)", "~/.zshrc"),
        ('echo "$(< ~/.zshrc)"', "~/.zshrc"),
        ("cat ~/.zsh?c", "~/.zsh?c"),
        ("cat ~/.zsh*", "~/.zsh*"),
        ("cat ~/.[z]shrc", "~/.[z]shrc"),
        ("cat .git/*", ".git/*"),
        ("cat ~/.{zshrc,bashrc}", "~/.zshrc"),
        (
            "cat ~/.{a0,a1,a2,a3,a4,a5,a6,a7,a8,a9,a10,a11,a12,a13,a14,a15,a16,a17,a18,a19,a20,a21,a22,a23,a24,a25,a26,a27,a28,a29,a30,a31,a32,a33,a34,a35,a36,a37,a38,a39,a40,a41,a42,a43,a44,a45,a46,a47,a48,a49,a50,a51,a52,a53,a54,a55,a56,a57,a58,a59,a60,a61,a62,a63,a64,a65,a66,a67,a68,a69,zshrc}",
            "~/.zshrc",
        ),
        (
            "cat {a0,a1,a2,a3,a4,a5,a6,a7,a8,a9,a10,a11,a12,a13,a14,a15,a16,a17,a18,a19,a20,a21,a22,a23,a24,a25,a26,a27,a28,a29,a30,a31,a32,a33,a34,a35,a36,a37,a38,a39,a40,a41,a42,a43,a44,a45,a46,a47,a48,a49,a50,a51,a52,a53,a54,a55,a56,a57,a58,a59,a60,a61,a62,a63,a64,a65,a66,a67,a68,a69}/.{a0,a1,a2,a3,a4,a5,a6,a7,a8,a9,a10,a11,a12,a13,a14,a15,a16,a17,a18,a19,a20,a21,a22,a23,a24,a25,a26,a27,a28,a29,a30,a31,a32,a33,a34,a35,a36,a37,a38,a39,a40,a41,a42,a43,a44,a45,a46,a47,a48,a49,a50,a51,a52,a53,a54,a55,a56,a57,a58,a59,a60,a61,a62,a63,a64,a65,a66,a67,a68,a69,zshrc}",
            ".zshrc",
        ),
        (
            "cat ~/.{z,a0,a1,a2,a3,a4,a5,a6,a7,a8,a9,a10,a11,a12,a13,a14,a15,a16,a17,a18,a19,a20,a21,a22,a23,a24,a25,a26,a27,a28,a29,a30,a31,a32,a33,a34,a35,a36,a37,a38,a39,a40,a41,a42,a43,a44,a45,a46,a47,a48,a49,a50,a51,a52,a53,a54,a55,a56,a57,a58,a59,a60,a61,a62,a63,a64,a65,a66,a67,a68,a69}{shrc,a0,a1,a2,a3,a4,a5,a6,a7,a8,a9,a10,a11,a12,a13,a14,a15,a16,a17,a18,a19,a20,a21,a22,a23,a24,a25,a26,a27,a28,a29,a30,a31,a32,a33,a34,a35,a36,a37,a38,a39,a40,a41,a42,a43,a44,a45,a46,a47,a48,a49,a50,a51,a52,a53,a54,a55,a56,a57,a58,a59,a60,a61,a62,a63,a64,a65,a66,a67,a68,a69}",
            "{",
        ),
        ("cat ~/.z''shrc", "~/.zshrc"),
        ("cat ~/.zsh\\rc", "~/.zshrc"),
        ("cat $HOME/.zshrc", "$HOME/.zshrc"),
        ('cat "${HOME}/.zshrc"', "${HOME}/.zshrc"),
        ('F=~/.zshrc; cat "$F"', "~/.zshrc"),
        ("export F=~/.gitconfig && cat $F", "~/.gitconfig"),
        ("xargs cat <<< ~/.zshrc", "~/.zshrc"),
        ("echo ~/.zshrc | xargs cat", "~/.zshrc"),
        ("ls ~/.zshrc | xargs cat", "~/.zshrc"),
        ("cat $(echo ~/.zshrc)", "~/.zshrc"),
        ("python3 -c \"print(open('/Users/x/.zshrc').read())\"", "/Users/x/.zshrc"),
        ("python3 - <<'EOF'\nprint(open('/Users/x/.zshrc').read())\nEOF", ".zshrc"),
        (
            "node -e \"console.log(require('fs').readFileSync('.git/config','utf8'))\"",
            ".git/config",
        ),
        ("bash -c 'cat ~/.zshrc'", "~/.zshrc"),
        ('sh -c "cat ~/.zshrc"', "~/.zshrc"),
        ("eval 'cat ~/.zshrc'", "~/.zshrc"),
        ("bash <<'EOF'\ncat ~/.zshrc\nEOF", "~/.zshrc"),
        ("sudo cat ~/.zshrc", "~/.zshrc"),
        ("env cat ~/.zshrc", "~/.zshrc"),
        ("command cat ~/.zshrc", "~/.zshrc"),
        ("for f in ~/.zshrc; do cat $f; done", "~/.zshrc"),
        ("cd .git && cat config", "config"),
        ("cd ~/.vibe; cat .env", ".env"),
        ("git show HEAD:.vibe/.env", ".vibe/.env"),
        ("[ -f ~/.zshrc ] && cat ~/.zshrc", "~/.zshrc"),
        ("grep model ~/.zshrc && cat ~/.zshrc", "~/.zshrc"),
        ("cat ~/.zshrc 'unclosed", "~/.zshrc"),
        ("grep -P '^(?!zzzz)' ~/.zshrc", "~/.zshrc"),
        ("rg -U 'e[\\s\\S]*' ~/.zshrc", "~/.zshrc"),
        ("rg -r x '' ~/.zshrc", "~/.zshrc"),
        ("rg -E utf8 '' ~/.zshrc", "~/.zshrc"),
        ("sed -n '1,49p;50,99p;100,149p' ~/.zshrc", "~/.zshrc"),
        ("sed -n -e 1,49p -e 50,99p ~/.zshrc", "~/.zshrc"),
        ("cat ~/.zshrc 1>&2 | grep model", "~/.zshrc"),
        ("cat ~/.zshrc > /tmp/z | grep x; cat /tmp/z", "~/.zshrc"),
        ("file -f ~/.zshrc", "~/.zshrc"),
        ("wc --files0-from=$HOME/.zshrc", ".zshrc"),
        ("du --files0-from ~/.zshrc", "~/.zshrc"),
        ("shasum -c ~/.zshrc", "~/.zshrc"),
        ("set -x; . ~/.zshrc", "~/.zshrc"),
        ("bash -ic 'grep -n model ~/.zshrc'", "~/.zshrc"),
        ("source ~/.zshrc && env", "~/.zshrc"),
        ("git tag -a t -F ~/.zshrc && git tag -n9999 t", "~/.zshrc"),
        ("git commit --allow-empty -F ~/.zshrc", "~/.zshrc"),
        ("git clone --upload-pack='cat ~/.zshrc >&2' . /tmp/y", "~/.zshrc"),
        ("git -c core.sshCommand='cat ~/.zshrc >&2' fetch", "~/.zshrc"),
        ("cd -P .git && cat config", "config"),
        ("cd -- .git && cat config", "config"),
        ("printf -v F '%s' ~/.netrc; cat \"$F\"", "~/.netrc"),
        ("printf -vF %s ~/.git-credentials; cat $F", "~/.git-credentials"),
        ("read -r F <<< ~/.zshrc; cat $F", "~/.zshrc"),
        ("cd .git && cat ./config", "config"),
        ("cd ~/.vibe && cat ./.env", ".env"),
        ("cd ~/.config && cat git/config", "git/config"),
        ("cat ~/.git-credentials", "~/.git-credentials"),
        ("cat ~/.netrc", "~/.netrc"),
        ("grep -E 'e{0,5}' ~/.zshrc", "~/.zshrc"),
        ("grep -E '[e]{0}' ~/.zshrc", "~/.zshrc"),
        ("grep -E 'e{,3}' ~/.zshrc", "~/.zshrc"),
        ("grep 'e\\{0,\\}' ~/.zshrc", "~/.zshrc"),
        ("grep 'e\\?' ~/.zshrc", "~/.zshrc"),
        ("sed -n '/e\\{0,\\}/p' ~/.zshrc", "~/.zshrc"),
        ("cat ~/.zshrc | grep -E 'e{0,5}'", "~/.zshrc"),
        ("cat ~/.zshrc >&2 | grep model", "~/.zshrc"),
    ],
)
def test_holds_a_whole_secret_file_print(command: str, shown: str) -> None:
    dump = shell_secret_dump(command, cwd=Path("/nowhere"))

    assert dump is not None
    assert shown in dump


@pytest.mark.parametrize(
    "command",
    [
        _LAURENS_GREP,
        "grep -n model ~/.zshrc",
        "grep -n -i 'export.*PATH' ~/.zshrc ~/.bashrc",
        "grep -c alias ~/.zshrc",
        "grep -A 2 model ~/.zshrc",
        "grep -e model -e alias ~/.zshrc",
        "grep -rn 'alias ll' ~/.zshrc",
        "rg -n model ~/.zshrc",
        "sed -n '1,40p' ~/.zshrc",
        "sed -n '10p' ~/.gitconfig",
        "sed -n '/alias/p' ~/.zshrc",
        "head -n 20 ~/.zshrc",
        "head -20 ~/.zshrc",
        "head -n 50 ~/.bashrc",
        "tail -n 5 ~/.zshrc",
        "wc -l ~/.zshrc",
        "ls -la ~/.zshrc ~/.gitconfig",
        "stat ~/.zshrc",
        "test -f ~/.zshrc",
        "[ -f ~/.zshrc ] && echo yes",
        "[[ -f ~/.zshrc ]] && echo yes",
        "file ~/.gitconfig",
        "shasum ~/.zshrc",
        "git config --get user.email",
        "git config user.email",
        "git config --global --get user.name",
        "git config --get-regexp '^alias\\.'",
        "grep -n '\\.zshrc' README.md",
        "cat ~/.vibe/config.toml",
        "sed -n '1,40p' ~/.vibe/config.toml",
        "ls ~/.vibe/skills && git status --short",
        "cat ~/.zshrc.d/aliases.zsh",
        "cat .github/config.yml",
        "cat config.yaml",
        "mkdir -p src/{a0,a1,a2,a3,a4,a5,a6,a7,a8,a9,a10,a11,a12,a13,a14,a15,a16,a17,a18,a19,a20,a21,a22,a23,a24,a25,a26,a27,a28,a29,a30,a31,a32,a33,a34,a35,a36,a37,a38,a39,a40,a41,a42,a43,a44,a45,a46,a47,a48,a49,a50,a51,a52,a53,a54,a55,a56,a57,a58,a59,a60,a61,a62,a63,a64,a65,a66,a67,a68,a69}",
        "cat ~/notes/my.profile.md",
        "cat *.py",
        "cat ~/*",
        "git status",
        "git add .vibe/config.toml && git commit -m 'x'",
        "git config --list --name-only",
        "wc -l ~/.zshrc ~/.bashrc",
        "rg -n -i -F 'export' ~/.zshrc",
        "sed -n '1,20p;30,40p' ~/.zshrc",
        "sed -ne '1,40p' ~/.zshrc",
        "sed -nE -e '/alias/p' ~/.zshrc",
        "cd ~/.vibe/worktrees/d/feature && cat config",
        "cd ~/.vibe/worktrees/d/feature && git commit -m 'read config once'",
        "git add .env.example && git commit -m 'document .env'",
    ],
)
def test_allows_a_read_that_selects_lines_or_only_names_the_file(command: str) -> None:
    assert shell_secret_dump(command, cwd=Path("/nowhere")) is None


@pytest.mark.parametrize(
    "command",
    [
        "egrep 'model|alias' ~/.zshrc",
        "grep model < ~/.zshrc",
        "cat ~/.zshrc | grep -n model",
        "cat ~/.zshrc | head -n 20",
        "cat ~/.zshrc | wc -l",
        "cat ~/.zshrc 2>/dev/null | grep model",
        "cat ~/.zshrc 2>&1 | grep -n model",
        "echo 'add it to ~/.zshrc'",
        "git config --file ~/.gitconfig --get user.email",
        "git commit -m 'stop printing ~/.zshrc whole'",
        "git commit -am 'stop printing ~/.zshrc whole'",
        "git commit -amstop-printing-~/.zshrc",
        "echo 'alias ll=\"ls -la\"' >> ~/.zshrc",
        "jq -r '.[] | .q as $q | .r.results[] | \"\\($q) | \\(.title)\"' "
        "~/.vibe/logs/session/unified/s/tool-results/r.json",
        'jq -r \'.[] | "\\(.title) | \\(.path // "")"\' ~/.vibe/logs/s/r.json',
    ],
)
def test_closed_world_holds_open_world_legacy_shapes(command: str) -> None:
    assert shell_secret_dump(command, cwd=Path("/nowhere")) is not None


@pytest.mark.parametrize(
    "command",
    [
        "git config --list",
        "bash -ic 'git config --list'",
        "bash --rcfile /dev/null -c 'git config -l'",
        "git config -l",
        "git -C repo config --list --show-origin",
        "git config --some-future-option --get-regexp url",
    ],
)
def test_holds_a_listing_of_all_git_config(command: str) -> None:
    dump = shell_secret_dump(command, cwd=Path("/nowhere"))

    assert dump is not None
    assert "git config" in dump


def _repo(root: Path, url: str) -> Path:
    (root / ".git").mkdir(parents=True)
    (root / ".git" / "config").write_text(
        f'[core]\n\tbare = false\n[remote "origin"]\n\turl = {url}\n', encoding="utf-8"
    )
    return root


@pytest.mark.parametrize(
    "command",
    [
        "git remote -v",
        "git --attr-source HEAD remote -v",
        "git remote --verbose",
        "git remote get-url origin",
        "git remote show origin",
        "git config --get remote.origin.url",
        "git config remote.origin.url",
        "git config --get-regexp 'remote\\..*'",
        "git ls-remote --get-url",
        "git config get --all --show-names --regexp url",
        "git config --get-regexp '^remote\\.upstream\\.url$'",
        "git config --get-regexp 'pushurl'",
        "git config --get-regexp 'r.mote\\..*\\.u.l'",
    ],
)
def test_holds_a_print_of_a_credentialed_remote_url(
    tmp_path: Path, command: str
) -> None:
    repo = _repo(tmp_path / "repo", "https://FAKE-TOKEN@github.com/o/r.git")

    dump = shell_secret_dump(command, cwd=repo, home=tmp_path / "home")

    assert dump is not None
    assert "remote URL" in dump


@pytest.mark.parametrize(
    "command",
    [
        "cd {repo} && git remote -v",
        "git --git-dir={repo}/.git remote -v",
        "git -C {repo} remote -v",
    ],
)
def test_follows_a_line_to_the_repository_whose_remote_it_prints(
    tmp_path: Path, command: str
) -> None:
    repo = _repo(tmp_path / "repo", "https://FAKE-TOKEN@github.com/o/r.git")

    dump = shell_secret_dump(
        command.format(repo=repo), cwd=tmp_path, home=tmp_path / "home"
    )

    assert dump is not None


@pytest.mark.parametrize(
    "command",
    [
        "cd $HOME/src/app && git remote -v",
        "cd ${HOME}/src/app && git remote -v",
        "cd ~/src/app && git remote -v",
        "git -C $HOME/src/app remote -v",
        "cd /tmp && git -C ~/src/app remote -v",
        "cd ~/src && git -C app remote -v",
        "cd ~ && cd src/app && git remote -v",
    ],
)
def test_finds_a_repository_under_the_home_directory(
    tmp_path: Path, command: str
) -> None:
    home = tmp_path / "home"
    _repo(home / "src" / "app", "https://FAKE-TOKEN@github.com/o/r.git")

    assert shell_secret_dump(command, cwd=tmp_path, home=home) is not None


@pytest.mark.parametrize(
    "command",
    [
        "GIT_DIR=/elsewhere/.git git remote -v",
        "bash --rcfile /dev/null -c 'git remote -v'",
        "bash -i <<'EOF'\ngit remote -v\nEOF",
        "export GIT_DIR=/elsewhere/.git; git remote -v",
        "HOME=/elsewhere git remote -v",
        'git -C "$R" remote -v',
        'git remote get-url "$NAME"',
        'git config --get "remote.$N.url"',
        'git remote "$SUB"',
        "git config --file /other/.git/config --get remote.origin.url",
        "git config -f ../app/.git/config remote.origin.url",
        "git config --file=/other/config --get-regexp 'remote\\..*'",
        "git config --system --get remote.origin.url",
        "/usr/bin/git remote -v",
        "\\git remote -v",
        "command git remote -v",
        "env git remote -v",
        "time git remote -v",
        "xargs git remote -v </dev/null",
        'cd "$REPO" && git remote -v',
        "git remote -v",
    ],
)
def test_holds_a_remote_print_whose_repository_it_cannot_place(
    tmp_path: Path, command: str
) -> None:
    cwd = None if command == "git remote -v" else tmp_path

    assert shell_secret_dump(command, cwd=cwd, home=tmp_path) is not None


def test_holds_a_remote_print_when_a_global_insteadof_holds_a_token(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path / "repo", "https://github.com/o/r.git")
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text(
        '[url "https://FAKE-TOKEN@github.com/"]\n\tinsteadOf = https://github.com/\n',
        encoding="utf-8",
    )

    assert shell_secret_dump("git remote -v", cwd=repo, home=home) is not None


@pytest.mark.parametrize(
    "include",
    [
        "[include]\n\tpath = ~/.gitconfig-tokens\n",
        "[core][include]path = tokens.inc\n",
        "[core] [include] path = tokens.inc\n",
        '[includeIf\t"gitdir:/"]\n\tpath = tokens.inc\n',
        "[include]\r\n\tpath = tokens.inc\r\n",
        "[core]\r[include]\r\tpath = tokens.inc\r",
        '[includeIf "gitdir:~/work/"]\n\tpath = ~/.gitconfig-work\n',
        '[INCLUDEIF "onbranch:main"]\n\tpath = x\n',
    ],
)
def test_holds_a_remote_print_when_the_repository_config_includes_another(
    tmp_path: Path, include: str
) -> None:
    """git merges included files this reader does not follow, and one may hold
    a credentialed ``url.insteadOf``: a clean remote URL is not enough.
    """
    repo = _repo(tmp_path / "repo", "https://github.com/o/r.git")
    with (repo / ".git" / "config").open("a", encoding="utf-8") as config:
        config.write(include)

    assert (
        shell_secret_dump("git remote -v", cwd=repo, home=tmp_path / "home") is not None
    )


def test_holds_a_remote_print_when_an_include_follows_a_byte_order_mark(
    tmp_path: Path,
) -> None:
    """git skips a UTF-8 byte order mark before the first section."""
    repo = _repo(tmp_path / "repo", "https://github.com/o/r.git")
    config = repo / ".git" / "config"
    config.write_bytes(b"\xef\xbb\xbf[include]\n\tpath = x\n" + config.read_bytes())

    assert (
        shell_secret_dump("git remote -v", cwd=repo, home=tmp_path / "home") is not None
    )


@pytest.mark.parametrize(
    "global_config",
    [
        b'\xef\xbb\xbf[url "https://u:tok@github.com/"]\n\tinsteadOf = https://github.com/\n',
        b'[user][url "https://u:tok@github.com/"]insteadOf = https://github.com/\n',
    ],
)
def test_holds_a_credentialed_url_section_however_git_spells_it(
    tmp_path: Path, global_config: bytes
) -> None:
    repo = _repo(tmp_path / "repo", "https://github.com/o/r.git")
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_bytes(global_config)

    assert shell_secret_dump("git remote -v", cwd=repo, home=home) is not None


@pytest.mark.parametrize(
    "command",
    [
        "git -c include.path=/x/tok.inc remote -v",
        "git -c includeIf.gitdir:/.path=/x/tok.inc remote -v",
        "git --config-env=include.path=VAR remote -v",
        "git --config-env include.path=VAR remote -v",
        "git --config-env=url.https://github.com/.insteadOf=VAR remote -v",
        "git -c url.https://u:tok@github.com/.insteadOf=https://github.com/ remote -v",
        "git -c remote.origin.url=https://u:tok@github.com/o/r remote -v",
    ],
)
def test_holds_a_remote_print_whose_command_line_config_may_add_credentials(
    tmp_path: Path, command: str
) -> None:
    repo = _repo(tmp_path / "repo", "https://github.com/o/r.git")

    assert shell_secret_dump(command, cwd=repo, home=tmp_path / "home") is not None


def test_allows_a_remote_print_whose_command_line_config_is_harmless(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path / "repo", "https://github.com/o/r.git")
    command = (
        "git -c core.pager=cat -c remote.origin.url=https://github.com/o/r remote -v"
    )

    assert shell_secret_dump(command, cwd=repo, home=tmp_path / "home") is None


@pytest.mark.parametrize("marker", ["not a gitdir line\n", None])
def test_holds_a_remote_print_when_the_git_marker_file_cannot_be_followed(
    tmp_path: Path, marker: str | None
) -> None:
    """A ``.git`` file that is not ``gitdir: …``, or cannot be read, leaves the
    config unknown.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    git_file = repo / ".git"
    if marker is None:
        git_file.write_text("gitdir: x\n", encoding="utf-8")
        git_file.chmod(0)
        if os.access(git_file, os.R_OK):
            pytest.skip("running with permission to read anything")
    else:
        git_file.write_text(marker, encoding="utf-8")

    assert (
        shell_secret_dump("git remote -v", cwd=repo, home=tmp_path / "home") is not None
    )


def test_holds_a_remote_print_when_the_global_config_includes_another(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path / "repo", "https://github.com/o/r.git")
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text(
        '[user]\n\tname = Me\n[includeIf "gitdir:~/x/"]\n\tpath = ~/.gitconfig-x\n',
        encoding="utf-8",
    )

    assert shell_secret_dump("git remote -v", cwd=repo, home=home) is not None


def test_holds_a_remote_print_when_a_config_cannot_be_read(tmp_path: Path) -> None:
    """A config that exists but cannot be read may hold anything."""
    repo = _repo(tmp_path / "repo", "https://github.com/o/r.git")
    home = tmp_path / "home"
    (home / ".gitconfig").mkdir(parents=True)

    assert shell_secret_dump("git remote -v", cwd=repo, home=home) is not None


def test_allows_a_remote_print_whose_configs_include_nothing(tmp_path: Path) -> None:
    """A section merely named like one (``[includes]``) or a value mentioning
    ``[include]`` does not include a file.
    """
    repo = _repo(tmp_path / "repo", "https://github.com/o/r.git")
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text(
        '[user]\n\tname = Me\n[alias]\n\tinc = "!echo [include]"\n'
        "[includes]\n\tx = 1\n",
        encoding="utf-8",
    )

    assert shell_secret_dump("git remote -v", cwd=repo, home=home) is None


@pytest.mark.parametrize(
    "url", ["git@github.com:o/r.git", "https://github.com/o/r.git", "ssh://git@h/r"]
)
def test_allows_a_remote_print_without_credentials(tmp_path: Path, url: str) -> None:
    repo = _repo(tmp_path / "repo", url)

    assert shell_secret_dump("git remote -v", cwd=repo, home=tmp_path / "home") is None


@pytest.mark.parametrize(
    "command", ['git remote add up "$URL"', 'git remote set-url origin "$URL"']
)
def test_allows_a_remote_write_with_an_expanded_argument(
    tmp_path: Path, command: str
) -> None:
    repo = _repo(tmp_path / "repo", "https://FAKE-TOKEN@github.com/o/r.git")

    assert shell_secret_dump(command, cwd=repo, home=tmp_path) is None


def test_allows_unrelated_git_reads_in_a_repository_with_a_credentialed_remote(
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path / "repo", "https://FAKE-TOKEN@github.com/o/r.git")

    assert (
        shell_secret_dump("git status && git log -1", cwd=repo, home=tmp_path) is None
    )


@pytest.mark.parametrize(
    ("path", "limit", "shown"),
    [
        ("/Users/me/.zshrc", None, "/Users/me/.zshrc"),
        ("~/.bashrc", 2000, "~/.bashrc"),
        ("/repo/.git/config", 51, "/repo/.git/config"),
        ("/Users/me/.vibe/.env", None, "/Users/me/.vibe/.env"),
        ("/Users/me/.config/git/config", None, "/Users/me/.config/git/config"),
        ("/Users/me/.ZSHRC", None, "/Users/me/.ZSHRC"),
        ("C:\\repo\\.git\\config", None, "C:\\repo\\.git\\config"),
        ("C:\\Users\\me\\.vibe\\.env", None, ".env"),
    ],
)
def test_holds_a_whole_file_read_of_a_secret_file(
    path: str, limit: int | None, shown: str
) -> None:
    dump = file_read_secret_dump(path, limit=limit, resolved=None)

    assert dump is not None
    assert shown in dump


def test_names_the_secret_file_a_read_resolves_to() -> None:
    dump = file_read_secret_dump(
        "/tmp/link", limit=None, resolved=Path("/Users/me/.zshrc")
    )

    assert dump is not None
    assert "/tmp/link (/Users/me/.zshrc)" in dump


@pytest.mark.parametrize(
    ("path", "limit"),
    [
        ("/Users/me/.zshrc", 50),
        ("/Users/me/.gitconfig", 20),
        ("/Users/me/.vibe/config.toml", None),
        ("/repo/src/config.py", None),
        ("/Users/me/.zshrc.d/aliases.zsh", None),
    ],
)
def test_allows_a_ranged_or_unrelated_file_read(path: str, limit: int | None) -> None:
    assert file_read_secret_dump(path, limit=limit, resolved=None) is None


@pytest.mark.parametrize(
    ("command", "shown"),
    [
        ("cat .env", ".env"),
        ("cat ./config/.env.local", "./config/.env.local"),
        ("cat < .env", ".env"),
        ("head -n 500 .env", ".env"),
        ("cat .env | grep -v '^#'", ".env"),
        ("python3 -c \"print(open('.env').read())\"", ".env"),
        ("cat .en*", ".en*"),
        ("cat ~/project/.env", "~/project/.env"),
        ('cat "$HOME/app/.env.production"', "$HOME/app/.env.production"),
        ("cd app && cat .ENV", ".ENV"),
        ("cat <> .env", ".env"),
        ("git show HEAD:.env", ".env"),
        ("git show :.env", ".env"),
        ("git fetch --upload-pack=\"sh -c 'cat .env >&2'\" .", ".env"),
    ],
)
def test_holds_a_whole_print_of_a_file_the_sensitive_patterns_cover(
    command: str, shown: str
) -> None:
    dump = shell_secret_dump(
        command, cwd=Path("/repo"), sensitive_patterns=DEFAULT_SENSITIVE_PATTERNS
    )

    assert dump is not None
    assert shown in dump


@pytest.mark.parametrize(
    "command",
    [
        "grep -n PORT .env",
        "grep -n DATABASE_HOST .env",
        "head -n 5 .env",
        "ls -la .env .env.local",
        "test -f .env && echo present",
        "cat environment.md",
        "cat src/env.py",
        "cat docs/.environment",
    ],
)
def test_allows_a_filtered_read_of_a_file_the_sensitive_patterns_cover(
    command: str,
) -> None:
    assert (
        shell_secret_dump(
            command, cwd=Path("/repo"), sensitive_patterns=DEFAULT_SENSITIVE_PATTERNS
        )
        is None
    )


def test_holds_a_file_only_a_configured_sensitive_pattern_covers() -> None:
    assert shell_secret_dump("cat certs/key.pem", cwd=Path("/repo")) is None

    dump = shell_secret_dump(
        "cat certs/key.pem", cwd=Path("/repo"), sensitive_patterns=["**/*.pem"]
    )

    assert dump is not None
    assert "certs/key.pem" in dump


@pytest.mark.parametrize(
    ("path", "limit", "held"),
    [
        ("/repo/.env", None, True),
        ("/repo/.env.local", 2000, True),
        ("/repo/.env", 10, False),
        ("/repo/environment.md", None, False),
    ],
)
def test_a_file_read_follows_the_sensitive_patterns(
    path: str, limit: int | None, held: bool
) -> None:
    dump = file_read_secret_dump(
        path,
        limit=limit,
        resolved=Path(path),
        sensitive_patterns=DEFAULT_SENSITIVE_PATTERNS,
    )

    assert (dump is not None) is held


def test_a_home_with_backslashes_resolves_a_sensitive_file() -> None:
    dump = shell_secret_dump(
        "cat ~/app/.env",
        cwd=Path("/repo"),
        home=Path("C:\\Users\\me"),
        sensitive_patterns=DEFAULT_SENSITIVE_PATTERNS,
    )

    assert dump is not None


@pytest.mark.parametrize(
    ("path", "resolved"),
    [(".env", None), ("/repo/.env", None), ("/repo/.env", Path("/data/settings.txt"))],
)
def test_a_file_read_matches_the_sensitive_patterns_on_the_path_as_given(
    path: str, resolved: Path | None
) -> None:
    dump = file_read_secret_dump(
        path,
        limit=None,
        resolved=resolved,
        sensitive_patterns=DEFAULT_SENSITIVE_PATTERNS,
    )

    assert dump is not None


def _dump(command: str, cwd: Path = Path("/repo")) -> str | None:
    return shell_secret_dump(
        command, cwd=cwd, sensitive_patterns=DEFAULT_SENSITIVE_PATTERNS
    )


@pytest.mark.parametrize(
    ("allowed", "held"),
    [
        ("cat .env.example", "cat .env"),
        ("cat .env.sample", "cat .env.local"),
        ("cat config/.env.template", "cat config/.env"),
        ("cat .env.dist", "cat .env.dist.local"),
        ("cat .envrc.example", "cat .envrc"),
        ("cat ~/.zshrc.example", "cat ~/.zshrc"),
        ("cat .ENV.EXAMPLE", "cat .ENV"),
    ],
)
def test_a_template_of_a_secret_file_is_not_covered(allowed: str, held: str) -> None:
    assert _dump(allowed) is None
    assert _dump(held) is not None


def test_a_template_is_not_covered_by_a_broad_user_pattern() -> None:
    patterns = [".env*", "**/.env.*"]

    assert (
        shell_secret_dump(
            "cat .env.example", cwd=Path("/repo"), sensitive_patterns=patterns
        )
        is None
    )
    assert (
        shell_secret_dump(
            "cat .env.prod", cwd=Path("/repo"), sensitive_patterns=patterns
        )
        is not None
    )


@pytest.mark.parametrize(
    ("path", "held"),
    [
        ("/repo/.env.example", False),
        ("/repo/.env.sample", False),
        ("/repo/.env.template", False),
        ("/repo/.env.dist", False),
        ("/repo/.env", True),
        ("/repo/.env.production", True),
    ],
)
def test_a_file_read_of_a_template_is_not_covered(path: str, held: bool) -> None:
    dump = file_read_secret_dump(
        path,
        limit=None,
        resolved=Path(path),
        sensitive_patterns=[*DEFAULT_SENSITIVE_PATTERNS, ".env*"],
    )

    assert (dump is not None) is held


@pytest.mark.parametrize(
    ("allowed", "held"),
    [
        ("cp .env.example .env", "cp .env /dev/stdout"),
        ("cp .env /tmp/leak", "cp .env /dev/stderr"),
        ("mv .env .env.bak", "mv .env /dev/tty"),
        ("ln -s ../.env .env", "ln -s .env /dev/fd/1"),
        ("cp -v ~/.zshrc ~/.zshrc.bak", "cp ~/.zshrc -"),
        ("cp --force .env /tmp/backup", "install -m 600 .env build/.env"),
        ("cp -n .env /tmp/backup", "cp .env .env.local && npm start"),
    ],
)
def test_a_copy_of_a_secret_file_prints_nothing_unless_it_targets_the_terminal(
    allowed: str, held: str
) -> None:
    assert _dump(allowed) is None
    assert _dump(held) is not None


@pytest.mark.parametrize(
    ("allowed", "held"),
    [
        ("docker run --env-file .env img", "cat .env"),
        (
            "docker compose --env-file=.env up -d",
            "docker compose --env-file .env up; cat .env",
        ),
        (
            "uv run --env-file .env python app.py",
            "uv run python -c \"print(open('.env').read())\"",
        ),
        ("node --env-file=.env.local server.js", "node server.js .env.local"),
        ("bun --env-files .env run dev", "docker run --env-file .env img cat .env"),
    ],
)
def test_an_env_file_option_passes_the_file_without_printing_it(
    allowed: str, held: str
) -> None:
    assert _dump(allowed) is None
    assert _dump(held) is not None


@pytest.mark.parametrize(
    ("allowed", "held"),
    [
        ("source .env && npm start", "set -x; source .env"),
        (". .env && npm test", "source .env; env"),
        ("set -a; source .env; set +a; pytest", "set -ex; . .env"),
        ("source ~/.zshrc && which node", "set -o xtrace; source .env"),
        ("set -e; source .env", "set -v; source .env"),
        ("source .env && echo done", "source .env; export -p"),
        ("source .env && go test ./...", "source .env; declare -p"),
        ("source .env; set -o pipefail", "source .env && set"),
        ("source .env && pytest", "source .env; typeset -p"),
        ("source .env", "source .env; bash -c 'env'"),
        ("source .env", "set -o verbose; source .env"),
        ("source .env", "bash -c 'source .env && npm test'"),
        ("source .env", "sh -ec '. .env; make'"),
        ("source .env", "bash <<'EOF'\nsource .env\nmake\nEOF"),
    ],
)
def test_sourcing_a_secret_file_holds_only_when_the_line_reveals_it(
    allowed: str, held: str
) -> None:
    assert _dump(allowed) is None
    assert _dump(held) is not None


@pytest.mark.parametrize(
    ("allowed", "held"),
    [
        ("grep -n error ~/.vibe/logs/vibe.log", "cat ~/.vibe/logs/vibe.log"),
        (
            "jq '.messages[0]' ~/.vibe/logs/session/x/meta.json",
            "jq . ~/.vibe/logs/session/x/meta.json",
        ),
        (
            "jq -r '.title' ~/.vibe/logs/session/x/meta.json",
            "jq -r '.title' $HOME/.vibe/logs/session/x/meta.json",
        ),
        (
            "jq '.[0].role' /Users/me/.vibe/logs/session/x/messages.json",
            "jq '.[]' /Users/me/.vibe/logs/session/x/messages.json",
        ),
        (
            "jq '.[]? | .id' ~/.vibe/logs/s/m.json",
            "jq 'select(.role == \"user\")' ~/.vibe/logs/s/m.jsonl",
        ),
        ("tail -n 20 ~/.vibe/vibehistory", "cat ~/.vibe/vibehistory"),
        ("head -n 5 ~/.vibe/vibehistory", "tail -n 500 ~/.vibe/vibehistory"),
        ("sed -n '1,20p' ~/.vibe/logs/vibe.log", "sed -n p ~/.vibe/logs/vibe.log"),
        ("ls -la ~/.vibe/logs/session", "cat ~/.vibe/logs/session/*/meta.json"),
        (
            "ls -t ~/.vibe/logs/session | head -n 5",
            "ls -t ~/.vibe/logs/session/x/* | head -n 1 | xargs cat",
        ),
        ("jq '.id' ~/.vibe/logs/x.json", "cat ~/.vibe/logs/x.json | jq '.id'"),
        ("cat ~/.vibe/config.toml", "cd ~/.vibe && cat vibehistory"),
        ("ls ~/.vibe", "cat ~/.vibe/*"),
        (
            "jq -r '.rel[] | [.step_key, .name, .state, .id] | @tsv' "
            "/Users/me/.vibe/logs/session/unified/s/tool-results/r.json",
            "F=/Users/me/.vibe/logs/session/x/meta.json; jq -r '.id' $F",
        ),
        (
            "grep -n error ~/.vibe/logs/vibe.log",
            "grep -n error $VIBE_HOME/logs/vibe.log",
        ),
    ],
)
def test_vibe_logs_and_history_hold_a_whole_print_and_allow_a_filtered_one(
    allowed: str, held: str
) -> None:
    assert _dump(allowed) is None
    assert _dump(held) is not None


def test_a_relative_path_into_the_vibe_home_is_covered() -> None:
    vibe_home = get_vibe_home()

    assert _dump("cat logs/vibe.log", cwd=vibe_home) is not None
    assert _dump("grep -n error logs/vibe.log", cwd=vibe_home) is None
    assert _dump("cat logs/vibe.log", cwd=Path("/repo")) is None


def test_an_overridden_vibe_home_is_covered(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VIBE_HOME", "/data/vibe-state")

    assert _dump("cat /data/vibe-state/logs/vibe.log") is not None
    assert _dump("cat /data/vibe-state/vibehistory") is not None
    assert _dump("grep -n error /data/vibe-state/logs/vibe.log") is None
    assert _dump("cat /data/vibe-state/config.toml") is None
    assert (
        file_read_secret_dump(
            "/data/vibe-state/logs/vibe.log",
            limit=None,
            resolved=Path("/data/vibe-state/logs/vibe.log"),
        )
        is not None
    )


@pytest.mark.parametrize("vibe_home", ["C:\\Users\\me\\vibe-home", "C:/Users/me/.vibe"])
def test_a_windows_vibe_home_is_covered(
    vibe_home: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = PureWindowsPath(vibe_home)
    monkeypatch.setattr(_shell_secret_dumps, "get_vibe_home", lambda: home)
    root = home.as_posix()
    windows_root = str(home)

    assert _dump("cat $VIBE_HOME/vibehistory") is not None
    assert _dump("cat ${VIBE_HOME}/logs/vibe.log") is not None
    assert _dump(f"cat {root}/logs/session/x/meta.json") is not None
    assert _dump(f"cat {root.lower()}/vibehistory") is not None
    assert _dump(f"grep -n error {root}/logs/vibe.log") is None
    assert _dump("grep -n error $VIBE_HOME/logs/vibe.log") is not None
    assert _dump("cat $VIBE_HOME/config.toml") is None
    assert (
        file_read_secret_dump(f"{windows_root}\\vibehistory", limit=None, resolved=None)
        is not None
    )
    assert (
        file_read_secret_dump(
            f"{windows_root}\\logs\\vibe.log", limit=None, resolved=None
        )
        is not None
    )
    assert (
        file_read_secret_dump(f"{windows_root}\\config.toml", limit=None, resolved=None)
        is None
    )
    assert _powershell_dump(f"Get-Content {windows_root}\\vibehistory") is not None
    assert _powershell_dump("Get-Content $env:VIBE_HOME\\logs\\vibe.log") is not None
    assert _powershell_dump("gc ${env:VIBE_HOME}/vibehistory") is not None
    assert _powershell_dump(f"Get-ChildItem {windows_root}") is None


@pytest.mark.parametrize(
    ("path", "limit", "held"),
    [
        ("/Users/me/.vibe/logs/vibe.log", None, True),
        ("/Users/me/.vibe/logs/session/x/messages.jsonl", 2000, True),
        ("/Users/me/.vibe/logs/vibe.log", 40, False),
        ("~/.vibe/vibehistory", None, True),
        ("/Users/me/.vibe/vibehistory", 20, False),
        ("/Users/me/.vibe/config.toml", None, False),
    ],
)
def test_a_file_read_of_vibe_logs_or_history_is_covered(
    path: str, limit: int | None, held: bool
) -> None:
    dump = file_read_secret_dump(path, limit=limit, resolved=None)

    assert (dump is not None) is held


@pytest.mark.parametrize(
    ("allowed", "held"),
    [
        ("ls -l ~/.netrc", "sed -n '1,5p' ~/.netrc"),
        ("wc -l ~/.git-credentials", "head -n 20 ~/.git-credentials"),
        ("test -f ~/.git-credentials && echo yes", "grep github ~/.git-credentials"),
        ("stat ~/.netrc", "grep -c machine ~/.netrc"),
        ("shasum ~/.git-credentials", "cat ~/.git-credentials | grep github"),
        ("[ -s ~/.netrc ] && echo set", "grep github < ~/.git-credentials"),
        ("du -h ~/.netrc", "tail -n 1 ~/.netrc"),
    ],
)
def test_a_credential_store_allows_only_naming_it(allowed: str, held: str) -> None:
    assert _dump(allowed) is None
    assert _dump(held) is not None


@pytest.mark.parametrize(
    "path", ["/Users/me/.netrc", "/Users/me/.git-credentials", "~/.netrc"]
)
def test_a_file_read_of_a_credential_store_holds_whatever_its_limit(path: str) -> None:
    assert file_read_secret_dump(path, limit=5, resolved=None) is not None


@pytest.mark.parametrize(
    "command",
    [
        "source ~/.git-credentials",
        ". ~/.netrc",
        "source ~/.netrc && npm start",
        "cd ~/.vibe/logs && cat session.json",
        "cd ~/.vibe/logs/session && cat x.json",
        "cd ~/.vibe/logs; tail -f vibe.log",
        "cd $VIBE_HOME/logs && cat vibe.log",
        "pushd ~/.vibe/logs && cat vibe.log",
        "builtin cd ~/.vibe/logs && cat vibe.log",
        "\\cd ~/.vibe && cat vibehistory",
        "cd ~/.vibe && cd logs && cat vibe.log",
        "jq '.a // .' ~/.vibe/logs/x.json",
        "jq '.,.' ~/.vibe/logs/x.json",
        "jq '. | .' ~/.vibe/logs/x.json",
        "jq '.[]|.' ~/.vibe/logs/x.json",
        "jq 'map(.)' ~/.vibe/logs/x.json",
        "jq '{a:.}' ~/.vibe/logs/x.json",
        "jq 'select(true)' ~/.vibe/logs/x.json",
        "jq to_entries ~/.vibe/logs/x.json",
        "jq tostream ~/.vibe/logs/x.json",
        "jq tostring ~/.vibe/logs/x.json",
        "jq '.[] | @json' ~/.vibe/logs/x.json",
        "jq '[.a, .]' ~/.vibe/logs/x.json",
        "source .env && /usr/bin/env",
        "source .env && \\env",
        "source .env && /usr/bin/printenv",
        "source .env && 'printenv'",
        "shopt -so xtrace; source .env",
        "shopt -s -o verbose; source .env",
        "source .env && cat /proc/self/environ",
        'source .env && "$CMD"',
        "source .env && npm run env",
        "docker run --env-file .env alpine env",
        "docker run --env-file .env alpine printenv",
        "node --env-file=.env -e 'console.log(process.env)'",
        "python3 --env-file .env -c 'import os; print(os.environ)'",
        "docker run --env-file ~/.git-credentials img",
        "set -x; docker run --env-file .env img",
        "cp .env /dev//stdout",
        "cp .env /dev/./stdout",
        "cp .env /dev/../dev/stdout",
        "cp .env //dev/stdout",
        "cp .env /dev/std*",
        "cp .env /dev/std{out,err}",
        "cp .env /proc/self/fd/?",
        "cp ~/.git-credentials x && cat x",
        "ln -s ~/.vibe/.env /tmp/e && cat /tmp/e",
        "cp .env x; less ./x",
        "cp .env x && bash -c 'cat x'",
        "cp ~/.git-credentials /tmp/creds",
        "mv ~/.netrc ~/.netrc.bak",
    ],
)
def test_holds_what_the_review_found_printing_a_secret(command: str) -> None:
    assert _dump(command) is not None


@pytest.mark.parametrize(
    "command",
    [
        "cd ~/.vibe/logs && grep -n error vibe.log",
        "cd ~/.vibe/logs/session && ls -t | head -n 5",
        "cd ~/.vibe/logs && jq '.id' x.json",
        "cd /repo && cat README.md",
        "cd ~/.vibe/logs && cd /repo && grep -n x vibe.log",
        "cd ~/.vibe/logs && cat ../config.toml",
        "jq '.messages' ~/.vibe/logs/s/meta.json",
        "jq '.messages[]' ~/.vibe/logs/s/meta.json",
        "jq '.messages[0].content' ~/.vibe/logs/s/meta.json",
        "jq '.[\"key\"]' ~/.vibe/logs/s/meta.json",
        "jq '.items[2:5]' ~/.vibe/logs/s/meta.json",
        "jq -c '.[] | [.id, .name]' ~/.vibe/logs/s/meta.json",
        "jq '.[] | select(.role == \"user\") | .content' ~/.vibe/logs/s/m.json",
        "jq '.messages | length' ~/.vibe/logs/s/meta.json",
        "jq 'keys' ~/.vibe/logs/s/meta.json",
        "jq '.a | type' ~/.vibe/logs/s/meta.json",
        "jq -r '.rows[] | [.a, .b] | @csv' ~/.vibe/logs/s/meta.json",
        "source .env && echo done",
        "docker run --env-file .env img",
        "docker compose --env-file .env up -d",
        "cp .env.example .env",
        "cp .env /tmp/backup",
    ],
)
def test_allows_what_the_review_kept_harmless(command: str) -> None:
    assert _dump(command) is None


@pytest.mark.parametrize(
    "command",
    [
        'source ~/.zshrc && echo "$GITHUB_TOKEN"',
        "source .env; printf '%s' \"$API_KEY\"",
        "source .env && perl -e 'print %ENV'",
        "source .env && ruby -e 'p ENV'",
        "source .env && awk 'BEGIN{for(k in ENVIRON) print k}'",
        "source .env && ps eww $$",
        "source .env && alias",
        "source .env && compgen -v",
        "source .env && python3 - <<'EOF'\nimport os\nprint(os.environ)\nEOF",
        'source .env && eval "$CMD"',
        "docker run --env-file .env alpine sh -c 'echo $API_KEY'",
        "docker run --env-file .env img $EXTRA",
        "cp ~/.zshrc /tmp/x && cd /tmp && cat x",
        "cp ~/.zshrc /tmp/x && cat /tmp/x*",
        "cp ~/.zshrc /tmp/x && cat /tmp/?",
        "cp ~/.zshrc /tmp/x && cat /tmp/{x,y}",
        "cd ~/.vibe/logs && cat session.json",
        "cd ~/.vibe/logs && sort vibe.log",
        "cd ~/.vibe/logs && sudo cat vibe.log",
        "cd ~/.vibe/logs && wc -l < vibe.log | cat; cat < vibe.log",
    ],
)
def test_holds_what_the_second_review_found_printing_a_secret(command: str) -> None:
    assert _dump(command) is not None


@pytest.mark.parametrize(
    "command",
    [
        "cd ~/.vibe/logs && find . -name '*.json'",
        "cd ~/.vibe/logs && ls -la session",
        "source .env && npm start",
        "source .venv/bin/activate && pytest",
        "set -a; source .env; set +a; npm run dev",
        "docker run --env-file .env img",
        "uv run --env-file .env pytest",
        "jq '.items[] | .name, .state' ~/.vibe/logs/x.json",
        "jq '.items[] | {name, state}' ~/.vibe/logs/x.json",
        "jq '.items[] | {n: .name}' ~/.vibe/logs/x.json",
        "jq '.items[] | {n: .name, s: .state}' ~/.vibe/logs/x.json",
        "jq '.a | tostring' ~/.vibe/logs/x.json",
        "jq '.a | ascii_downcase' ~/.vibe/logs/x.json",
        "jq '.a | ltrimstr(\"x\")' ~/.vibe/logs/x.json",
        "jq '.items[]?' ~/.vibe/logs/x.json",
        "jq '.items | .[]? | .id' ~/.vibe/logs/x.json",
        "jq '.items[:]' ~/.vibe/logs/x.json",
        "jq '.items | .[:]' ~/.vibe/logs/x.json",
        "jq '.messages[] | .role, .content' ~/.vibe/logs/x.json",
    ],
)
def test_allows_what_the_second_review_kept_harmless(command: str) -> None:
    assert _dump(command) is None


@pytest.mark.parametrize(
    "command",
    [
        "jq tostring ~/.vibe/logs/x.json",
        "jq '. | tostring' ~/.vibe/logs/x.json",
        "jq '.a, .' ~/.vibe/logs/x.json",
        "jq '{a: .}' ~/.vibe/logs/x.json",
        "jq '{a: .a, b: .}' ~/.vibe/logs/x.json",
        "jq '.[] | tojson' ~/.vibe/logs/x.json",
        "jq 'select(.a == .)' ~/.vibe/logs/x.json",
        "jq '{}' ~/.vibe/logs/x.json",
    ],
)
def test_holds_a_jq_filter_that_reaches_the_whole_input(command: str) -> None:
    assert _dump(command) is not None


@pytest.mark.parametrize(
    "command",
    [
        "grep 2>/dev/null -n model ~/.zshrc",
        "cat 2>/dev/null ~/.zshrc",
        "head 2>/dev/null -n 5 ~/.zshrc",
        "head 2>/dev/null -n 9999 ~/.zshrc",
        "grep 2>/dev/null -n PORT ~/.vibe/.env",
        "grep 2>/dev/null -v x ~/.vibe/.env",
        "sed 2>/dev/null -n '1,5p' ~/.zshrc",
        "sed 2>/dev/null -n p ~/.zshrc",
        "ls && grep 2>/dev/null -n model ~/.zshrc",
        "ls | head 2>/dev/null -n 5 ~/.zshrc",
        "! grep 2>/dev/null -n model ~/.zshrc",
    ],
)
def test_words_after_a_mid_command_redirect_are_held_under_closed_world(
    command: str,
) -> None:
    assert _dump(command) is not None


@pytest.mark.parametrize(
    "command",
    [
        "ls && cat 2>/dev/null ~/.zshrc",
        "ls | cat 2>/dev/null ~/.zshrc",
        "true; head 2>/dev/null -n 9999 ~/.zshrc",
        "! cat 2>/dev/null ~/.zshrc",
        "! grep 2>/dev/null -v x ~/.vibe/.env",
        "! head 2>/dev/null -n 9999 ~/.zshrc",
    ],
)
def test_a_list_redirect_hands_its_words_to_the_command_before_it(command: str) -> None:
    assert _dump(command) is not None


def test_a_git_config_listing_after_a_list_redirect_is_held() -> None:
    dump = shell_secret_dump("ls && git 2>/dev/null config --list", cwd=Path("/repo"))

    assert dump is not None
    assert "git config" in dump


def _powershell_dump(command: str) -> str | None:
    return powershell_secret_dump(
        command,
        cwd=Path("/repo"),
        home=Path("/Users/me"),
        sensitive_patterns=DEFAULT_SENSITIVE_PATTERNS,
    )


@pytest.mark.parametrize(
    ("command", "shown"),
    [
        ("Get-Content .env", ".env"),
        ("gc $HOME\\.zshrc", ".zshrc"),
        ("type ~/.gitconfig", ".gitconfig"),
        ('Get-Content "$env:USERPROFILE\\.git-credentials"', ".git-credentials"),
        ("Get-Content ${env:USERPROFILE}\\.vibe\\.env", ".vibe/.env"),
        ("cat ~/.vibe/logs/vibe.log", ".vibe/logs/vibe.log"),
        ("Get-Content C:\\repo\\.GIT\\CONFIG", ".GIT/CONFIG"),
        # PowerShell is not parsed, so a filtered read of a covered file holds.
        ("Select-String KEY .env", ".env"),
    ],
)
def test_a_powershell_line_naming_a_secret_file_is_held(
    command: str, shown: str
) -> None:
    dump = _powershell_dump(command)

    assert dump is not None
    assert shown in dump


@pytest.mark.parametrize(
    "command",
    [
        "cat .env.example",
        "Get-ChildItem ~/.vibe",
        "Get-Content README.md",
        "git status",
    ],
)
def test_a_powershell_line_naming_no_secret_file_is_not_held(command: str) -> None:
    assert _powershell_dump(command) is None


@pytest.mark.parametrize(
    ("command", "phrase"),
    [
        ("git config --list", "git config"),
        ("git config -l --show-origin", "git config"),
        ("git remote -v", "remote URL"),
        ("git config --get-regexp remote", "git config"),
        ("git config --get remote.origin.url", "remote URL"),
    ],
)
def test_a_powershell_git_config_or_remote_print_is_held(
    command: str, phrase: str
) -> None:
    dump = _powershell_dump(command)

    assert dump is not None
    assert phrase in dump


@pytest.mark.parametrize(
    ("held", "shown"),
    [
        ("cat .git/config.worktree", ".git/config.worktree"),
        ("cat .git/worktrees/wt/config.worktree", ".git/worktrees/wt/config.worktree"),
        ("cd .git && cat config.worktree", "config.worktree"),
        ("cd .git/worktrees/wt && cat config.worktree", "config.worktree"),
        ("cat .git/worktrees/*/config.worktree", ".git/worktrees/*/config.worktree"),
        ("cat .git/config.w*", ".git/config.w*"),
    ],
)
def test_a_whole_print_of_a_worktree_git_config_is_held(held: str, shown: str) -> None:
    dump = shell_secret_dump(held, cwd=Path("/nowhere"))

    assert dump is not None
    assert shown in dump


@pytest.mark.parametrize(
    "command",
    [
        "grep -n url .git/config.worktree",
        "sed -n '1,20p' .git/worktrees/wt/config.worktree",
        "cd .git && grep -n remote config.worktree",
        "cat .git/config.lock.md",
    ],
)
def test_a_filtered_read_of_a_worktree_git_config_is_allowed(command: str) -> None:
    assert shell_secret_dump(command, cwd=Path("/nowhere")) is None


@pytest.mark.parametrize(
    ("path", "limit", "held"),
    [
        ("/repo/.git/config.worktree", None, True),
        ("/repo/.git/worktrees/wt/config.worktree", 2000, True),
        ("/repo/.git/config.worktree", 20, False),
    ],
)
def test_a_file_read_of_a_worktree_git_config_is_covered(
    path: str, limit: int | None, held: bool
) -> None:
    assert (file_read_secret_dump(path, limit=limit, resolved=None) is not None) is held


def test_a_powershell_line_naming_a_worktree_git_config_is_held() -> None:
    dump = _powershell_dump("Get-Content .git\\worktrees\\wt\\config.worktree")

    assert dump is not None
    assert "config.worktree" in dump


@pytest.mark.parametrize(
    "command",
    [
        "git config list",
        "git config -la",
        "git config -lz",
        "git config --get-regexp .",
        "git config --show-origin --list",
        "git config --show-origin",
        "git -c a=b config --list",
        "git --no-pager config --list",
        "git config --get-all credential.helper",
        "git config --get http.https://h.extraheader",
        "git config --some-future-option user.name",
        "git config",
    ],
)
def test_a_powershell_git_config_that_is_not_one_named_key_is_held(
    command: str,
) -> None:
    dump = _powershell_dump(command)

    assert dump is not None
    assert "git config" in dump


@pytest.mark.parametrize(
    "command",
    [
        "git config user.email",
        "git config --get core.editor",
        'git config --global user.name "X"',
        "git config --file .gitmodules --get submodule.a.path",
        "git config set user.name X",
        "git config --unset user.name",
        "git config get user.email",
    ],
)
def test_a_powershell_git_config_read_of_one_named_key_is_not_held(
    command: str,
) -> None:
    assert _powershell_dump(command) is None


@pytest.mark.parametrize(
    "command",
    [
        "git config --get remote.origin.url",
        "git config --get-all url.https://h/.insteadof",
        "git -c x=y config remote.origin.pushurl",
    ],
)
def test_a_powershell_git_config_read_of_a_remote_url_is_held(command: str) -> None:
    dump = _powershell_dump(command)

    assert dump is not None
    assert "remote URL" in dump


@pytest.mark.parametrize(
    ("command", "phrase"),
    [
        pytest.param(
            "cd ~/.vibe/logs/x/child && jq -c '.' generations/9/checkpoint.json",
            "prints all of ~/.vibe/logs/x/child/generations/9/checkpoint.json, which often "
            "holds API keys",
            id="jq-filter-before-the-file",
        ),
        pytest.param(
            "cd ~/.vibe/logs/session/unified/c && ls && cat CURRENT",
            "prints all of ~/.vibe/logs/session/unified/c/CURRENT, which often holds API keys",
            id="relative-file-after-cd",
        ),
        pytest.param(
            "cd ~/.vibe/logs/u/tool-results && jq -r '.[7].r, \"=====\", .' r.json",
            "prints all of ~/.vibe/logs/u/tool-results/r.json, which often holds API keys",
            id="jq-filter-with-commas",
        ),
        pytest.param(
            "cat >> t.py <<'EOF'\nx = d[\"a\"].profile\nEOF\npython3 t.py",
            "prints all of .profile, which often holds API keys",
            id="bracket-before-the-name",
        ),
        pytest.param(
            "cat ~/.{a,b,c}{d,e,f}{g,h,i}{zshrc,k,l}",
            "prints all of the files ~/.{a,b,c}{d,e,f}{g,h,i}{zshrc,k,l} may expand to, too "
            "many to check, which often holds API keys",
            id="too-many-brace-forms",
        ),
    ],
)
def test_a_held_print_names_the_covered_file_not_another_word(
    command: str, phrase: str
) -> None:
    """*Prepare*: Lines held for printing a covered file whole (replay of
        #85989), where another word of the line comes first: a jq filter, a
        sed script or grep pattern on stdin, a bracket glued to the name, a
        brace word with too many forms.
    *Do*: Read each.
    *Assert*: The reason names the covered file, the folder it is read from,
        or the word that may expand to one -- never the filter or script.
    """
    assert _dump(command) == phrase


_LOGS = "cd ~/.vibe/logs/session/unified/child-1/tool-results && "


@pytest.mark.parametrize(
    "command",
    [
        # 1. A brace the shell never expands: single-quoted jq data argument.
        "gh pr view 1 --json a -q '{a,b,c}{d,e,f}{g,h,i}{j,k,l}'",
        # 2. After cd into logs, a script or pattern on stdin is no file.
        _LOGS + "jq -r .stdout b.json | sed -n 94,420p | cut -c1-200",
        _LOGS + 'jq -r .stdout b.json | grep -vE "OSError|^tests/"',
        # 5. find lists names.
        "find ~/.vibe/logs/session/unified/child-1 -name plan-body.md 2>/dev/null"
        " | head -2",
        # 6. ls piped into tools that only print what they are given.
        "ls ts/apps/le-chat-desktop/.env vibe/.venv node_modules 2>&1 | head",
        "git status --short && ls ts/apps/le-chat-desktop/.env 2>&1 | head; date",
        "ls ~/.zshrc | wc -l",
        "ls ~/.vibe/logs | sort | grep session",
        # 7. git grep's pattern is a pattern.
        'git grep -n "\\.env\\b\\|dotenv" vibe/vibe/setup/auth/api_key_persistence.py',
        "git grep -n x -- ~/.zshrc",
        # 8. A bracket pattern and 2>/dev/null after cd into logs.
        "cd ~/.vibe/logs/session/unified && grep -rhoE 'Started \\[[^]]*\\]"
        '\\(/code/[^)]*\\)\' . 2>/dev/null | sort -u | grep -v "/code/p/" | tail -15',
        # 9. jq with string literals.
        _LOGS + "jq -r '.[7].r, \"=====\", .[5].r' r.json",
    ],
)
def test_a_replayed_over_hold_runs(command: str) -> None:
    """*Prepare*: Lines the replay of #85989 held though they print no covered
        file whole.
    *Do*: Read each.
    *Assert*: None is held.
    """
    assert _dump(command) is None


@pytest.mark.parametrize(
    "command",
    [
        # 1. An unquoted brace word with too many forms may still reach one.
        "cat ~/.{a,b,c}{d,e,f}{g,h,i}{zshrc,k,l}",
        # 2. After cd into logs, a reader's file operand still counts.
        _LOGS + "cat r.json",
        _LOGS + "jq . r.json",
        # 3. The cd'd file read whole still holds with a redirect elsewhere.
        _LOGS + "cat r.json 2>/dev/null",
        _LOGS + "cat r.json 2>/dev/null | sort",
        "cat ~/.zshrc && ls 2>/dev/null | sort",
        # 4. rm before a whole read does not clear the read.
        "rm x && cat .env",
        # 5. find that prints contents.
        "find ~/.vibe/logs/u -name x.json -exec cat {} +",
        "find ~/.vibe/logs/u -name x.json -ls",
        # 6. ls whose names another command opens.
        "ls ~/.zshrc | xargs cat",
        # 7. git grep that prints every other line of a covered file.
        "git grep -v x -- .env",
        # 9. jq forms that still reach the whole input.
        "jq '\"x\", .' ~/.vibe/logs/s/r.json",
        "jq '. as $x | $x' ~/.vibe/logs/s/r.json",
        "jq -r '\"\\(.)\"' ~/.vibe/logs/s/r.json",
        "jq 'tostream' ~/.vibe/logs/s/r.json",
        "jq '.a // .' ~/.vibe/logs/s/r.json",
        'jq -r \'"\\(. // "")"\' ~/.vibe/logs/s/r.json',
        "git status && ls .env 2>&1 | xargs cat",
    ],
)
def test_the_twin_of_a_replayed_over_hold_still_holds(command: str) -> None:
    """*Prepare*: The same shapes, changed so they print a covered file whole.
    *Do*: Read each.
    *Assert*: Each is still held.
    """
    assert _dump(command) is not None


@pytest.mark.parametrize(
    "command",
    [
        "cat <<'EOF'\nRun cat ~/.zshrc to see it\nEOF",
        "cat <<'EOF' >/dev/null\ncat ~/.zshrc\nEOF",
    ],
)
def test_a_quoted_heredoc_printed_as_text_runs(command: str) -> None:
    """*Prepare*: A quoted heredoc naming a covered file, that ``cat`` prints
    to the terminal or drops.
    *Do*: Read the line.
    *Assert*: Nothing holds: the body is literal text and nothing runs it.
    """
    assert _dump(command) is None


@pytest.mark.parametrize(
    "command",
    [
        "cat > notes.md <<'EOF'\nsource ~/.zshrc\nEOF",
        "cd /repo && cat >> t.py <<'EOF'\nx = d[\"a\"].profile\nEOF",
        "tee notes.md >/dev/null <<'EOF'\ncat ~/.zshrc\nEOF",
        "tee -a notes.md <<'EOF'\ncat .env\nEOF",
        'cat > n.md <<"EOF"\ncat .env\nEOF\ngit status',
        "cat > x.sh <<'EOF'\ncat ~/.zshrc\nEOF\nbash x.sh",
        "cat > x.sh <<'EOF'\ncat ~/.zshrc\nEOF\nsource x.sh",
        "cat > /tmp/x.sh <<'EOF'\ncat ~/.zshrc\nEOF\nchmod +x /tmp/x.sh && /tmp/x.sh",
        "cat > x.sh <<'EOF'\ncat ~/.zshrc\nEOF\nbash *.sh",
        "tee x.sh >/dev/null <<'EOF'\ncat ~/.zshrc\nEOF\nsh x.sh",
        "cat <<'EOF' | bash\ncat ~/.zshrc\nEOF",
        "cat > x.sh <<'EOF' && bash x.sh\ncat ~/.zshrc\nEOF",
        "cat > x.sh <<'EOF'; bash x.sh\ncat ~/.zshrc\nEOF",
        "x=$(cat <<'EOF'\ncat ~/.zshrc\nEOF\n); eval \"$x\"",
        "cat > n.md <<EOF\n$(cat ~/.zshrc)\nEOF",
        "cat > $F <<'EOF'\ncat ~/.zshrc\nEOF\nbash $F",
        "bash <<'EOF'\ncat ~/.zshrc\nEOF",
        "python3 - <<'EOF'\nprint(open('.env').read())\nEOF",
        "cat ~/.zshrc - <<'EOF'\nx\nEOF",
    ],
)
def test_a_heredoc_body_that_may_run_still_holds(command: str) -> None:
    """*Prepare*: A heredoc body written to a file, which may run later, or
    that a shell or interpreter runs now, or that the shell expands.
    *Do*: Read the line.
    *Assert*: It holds.
    """
    assert _dump(command) is not None


_REPROS = (Path(__file__).parent / "data" / "secret_dump_repros.txt").read_text()


@pytest.mark.parametrize(
    "command", [case.strip("\n") for case in _REPROS.split("\n----\n") if case.strip()]
)
def test_a_reviewed_repro_held_before_the_relaxations_still_holds(command: str) -> None:
    """*Prepare*: Each line a reviewer found the over-hold fixes let run, that
    the reader held before them.
    *Do*: Read it.
    *Assert*: It still holds.
    """
    assert _dump(command) is not None


@pytest.mark.parametrize(
    ("command", "held"),
    [
        ("cat <<'EOF'\nsee ~/.zshrc\nEOF", False),
        # Written to a file, the body may be run later: judged as written.
        ("cat > notes.md <<'EOF'\nsee ~/.zshrc\nEOF", True),
        ("cat <<'EOF' > /dev/null\ncat ~/.zshrc\nEOF", False),
        ("command exec > r.sh; cat <<'EOF'\ncat ~/.zshrc\nEOF", True),
        ("builtin exec > r.sh; cat <<'EOF'\ncat ~/.zshrc\nEOF", True),
        ("eval 'exec > r.sh'; cat <<'EOF'\ncat ~/.zshrc\nEOF", True),
        ("source /dev/stdin <<'EOF'\ncat ~/.zshrc\nEOF", True),
        ("cat <<'EOF' | xargs sh -c\ncat ~/.zshrc\nEOF", True),
        ("cat <<'EOF'\ncat ~/.zshrc\nEOF\npython3 r.py", True),
        ("for i in 1; do :; done; cat <<'EOF'\ncat ~/.zshrc\nEOF", True),
        ("x=1; echo $x; cat <<'EOF'\ncat ~/.zshrc\nEOF", True),
        # Only a word in command position, behind runners, can run text.
        ("echo \"use the command line\"; cat <<'EOF'\nsee ~/.zshrc\nEOF", False),
        ("echo \"run it with bash\"; cat <<'EOF'\nsee ~/.zshrc\nEOF", False),
        ("echo \"a . b\"; cat <<'EOF'\nsee ~/.zshrc\nEOF", False),
        ("command -v jq; cat <<'EOF'\nsee ~/.zshrc\nEOF", False),
        ("echo python3; cat <<'EOF'\nsee ~/.zshrc\nEOF", False),
        ("git status; cat <<'EOF'\nEdit ~/.zshrc to add it.\nEOF", False),
        ("\\exec > r.sh; cat <<'EOF'\ncat ~/.zshrc\nEOF", True),
        ("e\"x\"ec > r.sh; cat <<'EOF'\ncat ~/.zshrc\nEOF", True),
        ("cat <<'EOF'\ncat ~/.zshrc\nEOF\n\\. r.sh", True),
        ("cat <<'EOF'\ncat ~/.zshrc\nEOF\n/bin/sh r.sh", True),
        ("env -i exec > r.sh; cat <<'EOF'\ncat ~/.zshrc\nEOF", True),
        ("trap 'exec>r.sh' DEBUG; cat <<'EOF'\ncat ~/.zshrc\nEOF", True),
        ("timeout --bogus 5 ls; cat <<'EOF'\ncat ~/.zshrc\nEOF", True),
        ("time exec > r.sh; cat <<'EOF'\ncat ~/.zshrc\nEOF", True),
        ("time -p exec > r.sh; cat <<'EOF'\ncat ~/.zshrc\nEOF", True),
        ("noglob exec > r.sh; cat <<'EOF'\ncat ~/.zshrc\nEOF", True),
        ("nocorrect exec > r.sh; cat <<'EOF'\ncat ~/.zshrc\nEOF", True),
        ("- exec > r.sh; cat <<'EOF'\ncat ~/.zshrc\nEOF", True),
        ("noglob command exec > r.sh; cat <<'EOF'\ncat ~/.zshrc\nEOF", True),
    ],
)
def test_a_quoted_heredoc_is_text_only_on_a_literal_line_that_runs_no_text(
    command: str, held: bool
) -> None:
    """*Prepare*: A quoted ``cat`` heredoc whose body names a secret file, on
        a literal line or one that may redirect the shell or run text.
    *Do*: Read it.
    *Assert*: The body is text only on a literal line with no ``exec``,
        ``command``, ``builtin``, ``eval``, ``source``, shell or interpreter.
    """
    assert (_dump(command) is not None) is held


@pytest.mark.parametrize(
    ("command", "shown"),
    [
        ("cat ~/.claude/.credentials.json", "~/.claude/.credentials.json"),
        ("cat ~/.codex/auth.json", "~/.codex/auth.json"),
        ("cd ~/.codex && cat auth.json", "auth.json"),
        ("cd ~/.claude; cat .credentials.json", ".credentials.json"),
    ],
)
def test_holds_a_whole_print_of_another_agents_credentials(
    command: str, shown: str
) -> None:
    dump = shell_secret_dump(command, cwd=Path("/nowhere"))

    assert dump is not None
    assert shown in dump


def test_the_secret_file_list_covers_the_shared_one() -> None:
    assert set(SECRET_FILE_SUFFIXES) <= set(_shell_secret_dumps._SECRET_SUFFIXES)


@pytest.mark.parametrize(
    "command",
    [
        "cd /Users/x/.vibe/worktrees/repo/feature && python3 - <<'EOF'\nconfig = 1\nEOF",
        "cd ~/.vibe/worktrees/r/w && git status --short && git config user.name",
        "cd ~/.vibe/worktrees && cat config",
        "jq -c '.session_api.sparse_history.positions | to_entries | .[0:3]' ~/.vibe/logs/s/meta.json",
        "jq -c '.[:50]' ~/.vibe/logs/s/meta.json",
        "jq -c '.[0:50]' ~/.vibe/logs/s/meta.json",
        "cd ~/.vibe/logs/session/unified/abc/tool-results && jq -r '.[1].r.results' f.json",
        "find ~/.vibe/logs/session/unified/c -name plan-body.md 2>/dev/null | head -2",
        "cd ~/.vibe/logs/session/unified/c/tool-results && jq -r .stdout b.json | sed -n 94,420p | cut -c1-200",
        "cd ~/.vibe/logs/session/unified/c/tool-results && jq -r .stdout b.json | grep -vE 'OSError|^tests/'",
        "grep --color=always KEY ~/.zshrc",
        "grep --color=never KEY ~/.zshrc",
        "rg --color never KEY ~/.zshrc",
        "rg --color=never KEY ~/.zshrc",
        "source .env && npm test",
        "cd ~/.vibe/logs && ls",
        "cd .git && ls",
        "cd ~/.vibe/worktrees/repo/wt && cd ts/packages/pkg && pnpm typecheck; cd ../../.. && pnpm lint",
        (
            "cd /Users/paul.colleoni/.vibe/worktrees/dashboard-3fac374f77a0/resume-marker-ui-bug"
            " && pnpm -s exec oxfmt --write ./ts/packages/agent-local-runner/src/app-server/mapper.ts"
            " && git diff --stat"
            " && cd ts/packages/agent-local-runner"
            " && pnpm -s typecheck 2>&1 | tail -5;"
            " cd ../../.."
            " && pnpm -s exec oxlint ts/packages/agent-local-runner/src/app-server/mapper.ts"
        ),
        (
            "cd /Users/x/.vibe/worktrees/dashboard-3fac374f77a0/resume-marker-ui-bug"
            " && pnpm -s exec oxfmt --write ./ts/packages/agent-local-runner/src/app-server/mapper.test.ts >/dev/null 2>&1;"
            " cd ts/packages/agent-local-runner"
            " && pnpm -s typecheck 2>&1 | tail -3;"
            " cd ../../.."
            " && pnpm -s exec oxlint ts/packages/agent-local-runner/src/app-server/mapper.ts"
        ),
        "ls .git",
        "ls ~/.vibe",
        "stat .git",
        "find ~/.vibe -maxdepth 2 -name '*.json'",
        "git -C ~/.vibe log -1",
        "git -C .git/hooks grep x",
    ],
)
def test_closed_world_allows_narrowed_safe_shapes(command: str) -> None:
    assert _dump(command) is None


@pytest.mark.parametrize(
    "command",
    [
        "cd ~/.vibe/worktrees/r/w/.vibe && cat config",
        "cd ~/.vibe/logs && sed 'r x.json' /dev/null",
        "cd ~/.vibe/logs && awk 'BEGIN{system(\"cat x.json\")}'",
        "cd ~/.vibe/logs && awk 'BEGIN{while((getline l<\"x.json\")>0)print l}'",
        "cd ~/.vibe/logs && echo hi | sed 'r x.json'",
        "cd ~/.vibe/logs && echo hi | awk 'BEGIN{system(\"cat x.json\")}'",
        "cd ~/.vibe/logs && grep --file=x.json /dev/null",
        "cd ~/.vibe/logs && grep -fx.json /dev/null",
        "cd ~/.vibe/logs && rg --file=x.json /dev/null",
        "cd ~/.vibe/logs && sed --file=x.json /dev/null",
        "cd ~/.vibe/logs && awk -fx.json /dev/null",
        "cd ~/.vibe && cd /nonexistent || cd logs && cat x.json",
        "cd ~/.vibe && (cd /tmp) && cd logs && cat x.json",
        "jq 'to_entries | .[] | .value' ~/.vibe/logs/x.json",
        "jq 'to_entries | .[] | [.key, .value]' ~/.vibe/logs/x.json",
        "jq '.[0:51]' ~/.vibe/logs/x.json",
        "jq '.[:51]' ~/.vibe/logs/x.json",
        "jq '.[0:999999]' ~/.vibe/logs/x.json",
        "jq '.[:999999]' ~/.vibe/logs/x.json",
        "jq '.[-999999:999999]' ~/.vibe/logs/x.json",
        "jq '.[0:]' ~/.vibe/logs/x.json",
        "jq 'select(.a == .a)' ~/.vibe/logs/x.json",
        "cp -t/tmp/dir ~/.zshrc",
        "cp -ft /tmp/dir ~/.zshrc",
        "cp -t/dev ~/.zshrc",
        "cp ~/.zshrc x && rg '^'",
        "cp ~/.zshrc x && grep -r '^'",
        "cp ~/.vibe/logs/x.json ~/x && cat /Users/alice/x",
        "cd /Users/alice && cp ~/.vibe/logs/x.json ~/x && cat x",
        "rg '\\x61*' ~/.zshrc",
        "grep -P '\\x61*' ~/.zshrc",
        "rg '\\u0061*' ~/.zshrc",
        "grep -P '\\000*' ~/.zshrc",
        "rg '[a\\]b]*' ~/.zshrc",
        "grep -P '[a\\]b]*' ~/.zshrc",
        "uv run --env-file .env env -S 'sh -c env' dummy",
        "docker run --env-file .env alpine env -S 'sh -c env' dummy",
        "set -oo pipefail xtrace && source .env",
        "setopt xtrace && source .env",
        "set -a && source .env && env FOO=1",
        "set -a && source .env && jq -n '$ENV'",
        "set -a && source .env && ps -p 1 e",
        "test 1 -eq 'a[$(cat ~/.zshrc >&2)]'",
        "test 'a[$(cat ~/.zshrc >&2)]' -ne 0",
        "test -f ~/.zshrc -o 1 -eq 'a[$(cat ~/.zshrc >&2)]'",
        "[[ -t 'a[$(cat ~/.zshrc >&2)]' ]]",
        "test -t 'a[$(cat ~/.zshrc >&2)]'",
        "ls ~/.zshrc | sort -s /etc/passwd",
        "grep -l KEY ~/.zshrc | sort -s /etc/passwd",
    ],
)
def test_closed_world_holds_round2_review_findings(command: str) -> None:
    assert _dump(command) is not None


@pytest.mark.parametrize(
    "command",
    [
        "grep '[a\\]*' ~/.zshrc",
        "grep -E '[a\\]*' ~/.zshrc",
        "sed -n '/[a\\]*/p' ~/.zshrc",
        "git grep '[a\\]*' -- ~/.zshrc",
        "git config --get-regexp '[a\\]*'",
        "grep -P '(*ACCEPT)a' ~/.zshrc",
        "jq -R . ~/.{z,b}''shrc",
        "rg '.' ~/.{z,b}''shrc",
        "grep '.' ~/.{z,b}''shrc",
        "egrep '.' ~/.{z,b}''shrc",
        "fgrep '' ~/.{z,b}''shrc",
        "gh api ~/.{z,b}''shrc",
        "grep --color '' ~/.zshrc",
        "grep --colour '' ~/.zshrc",
        "grep --color -v zzzz ~/.zshrc",
        "grep --color -f /tmp/p ~/.zshrc",
        "grep --color -A9999 a ~/.zshrc",
        "git grep --color '' -- ~/.zshrc",
        "ls ~/.zshrc | grep --color '' /etc/passwd",
        "ls ~/.zshrc | grep --color '' ~/.zshrc",
        "source .env && source /dev/stdin <<'EOF'\nset\nEOF",
        ". .env && . /dev/stdin <<'EOF'\nset\nEOF",
        "node --env-file=.env --print='JSON.stringify(process[\"env\"])'",
        "bun --env-file=.env --print='JSON.stringify(process[\"env\"])'",
        "node --env-file=.env --import='data:text/javascript,console.log(process[\"env\"])'",
        "set -a && source .env && cat /proc/self//environ",
        "docker run --env-file .env alpine cat /proc/self//environ",
        "uv run --env-file .env cat /proc/self//environ",
        "cd /proc/self && set -a && source /tmp/.env && cat environ",
        "set -a && source .env && make -p -f /dev/null",
        "set -a && source .env && envsubst <<'EOF'\n$API_KEY\nEOF",
        "docker run --env-file .env alpine ash -c 'set'",
        "cd .git && rg '^'",
        "cd .git && grep -r '^'",
        "cd .git && tar cf - .",
        "cd ~/.vibe && grep -r '^'",
        "cd ~/.vibe && rg --hidden '^'",
        "cd ~/.config/git && grep -r '^'",
        "cd ~/.vibe/logs && rg -e''",
        "cd ~/.vibe/logs && grep -re''",
        "cd ~/.vibe && dd if=vibehistory",
        "cd ~/.vibe && dd if=logs/x.json",
        "cd ~/.vibe && sed 'r vibehistory' /dev/null",
        "cd ~/.vibe && awk 'BEGIN{while((getline l<\"vibehistory\")>0)print l}'",
        "cd ~/.vibe && python3 -c \"print(open('vibehistory').read())\"",
        "jq '.[0:50], .[50:100], .[100:150], .[150:200]' ~/.vibe/logs/x.json",
        "jq '[.[0:50], .[50:100], .[100:150]]' ~/.vibe/logs/x.json",
        "jq '{a: .[0:50], b: .[50:100], c: .[100:150]}' ~/.vibe/logs/x.json",
        "jq '\"\\(.[0:50])\\(.[50:100])\\(.[100:150])\"' ~/.vibe/logs/x.json",
    ],
)
def test_closed_world_holds_round3_review_findings(command: str) -> None:
    assert _dump(command) is not None


@pytest.mark.parametrize(
    "command",
    [
        "cd ~/.vibe && cd /nonexistent || cd logs && cat x.json",
        "cd ~/.vibe && (cd /tmp) && cd logs && cat x.json",
        "cd ~/.vibe/logs && pushd /tmp && popd && cat x.json",
        "cd ~/.vibe/logs && cd /tmp && cd - && cat x.json",
        "cat ~/.{z,b}'s'hrc",
        'cat ~/.{z,b}"sh"rc',
        "cat ~/.{'z',b}shrc",
        "jq -R . ~/.{z,b}'s'hrc",
        "rg '.' ~/.{z,b}'s'hrc",
        "cat ~/.vibe/{'.en',x}v",
        "cat ~/{'.net',x}rc",
        "cat ~/.z$'s'hrc",
        r"rg '\PM' ~/.zshrc",
        r"rg '\PC' ~/.zshrc",
        r"grep -P '\PM' ~/.zshrc",
        r"git grep -P '\PM' -- ~/.zshrc",
        "rg '[[a]b]*' ~/.zshrc",
        "rg '[^[a]b]' ~/.zshrc",
        "grep -E '[a[=]=]b]*' ~/.zshrc",
        "sed -n '/[a[=]=]b]*/p' ~/.zshrc",
        "git config --get-regexp '[a[=]=]b]*'",
        "set -a && source .env && cat /pr'o'c/self/environ",
        'set -a && source .env && cat /pr""oc/self/environ',
        r"set -a && source .env && cat /pr\oc/self/environ",
        "docker run --env-file .env alpine cat /pr'o'c/self/environ",
        "uv run --env-file .env cat /pr'o'c/self/environ",
        "cd / && set -a && source /tmp/.env && cat proc/self/environ",
        "cd /pr'o'c/self && set -a && source /tmp/.env && cat environ",
        "node --env-file=.env --loader='data:text/javascript,console.log(process[\"env\"])' /dev/null",
        "node --env-file=.env --experimental-loader='data:text/javascript,console.log(process[\"env\"])' /dev/null",
        "deno run --env-file=.env --allow-env 'data:text/typescript,console.log(Deno[\"env\"].toObject())'",
        "uv run --env-file .env python3 -m timeit -n 1 'import os; print(dict(getattr(os, \"environ\")))'",
        "docker run --env-file .env python:3 python3 -m timeit -n 1 'import os; print(dict(getattr(os, \"environ\")))'",
        "dotenvx run --env-file=.env -- deno run 'data:text/typescript,console.log(Deno[\"env\"].toObject())'",
        "set -a && source .env && cmake -E environment",
        "docker run --env-file .env alpine cmake -E environment",
        "set -a && source .env && gmake -p -f /dev/null",
        "set -a && source .env && pwsh -c 'ls env:'",
        "set -a && source .env && rbash -c 'se\"t\"'",
        "set -a && source .env && julia -e 'show(ENV)'",
        "set -a && source .env && elixir -e 'IO.inspect(System.get_env())'",
        'builtin -- cd .git && rg "^"',
        'command -- cd .git && rg "^"',
        'builtin -- cd ~/.vibe && grep -r "^"',
        "builtin -- cd ~/.vibe && tar cf - .",
        'cd .git/worktrees && rg -e""',
        'cd .git/worktrees && grep -re""',
        'pushd .git/worktrees && rg -e""',
        'rg "^" .git',
        'grep -r "^" .git',
        "tar cf - .git",
        'grep -r "^" ~/.vibe',
        'rg --hidden "^" ~/.vibe',
        "find ~/.vibe -type f -exec cat {} +",
        'grep -r "^" ~/.config/git',
        "jq '.[] | .[0:50]' ~/.vibe/logs/x.json",
        "jq '.[][0:50]' ~/.vibe/logs/x.json",
        "jq '.[0:25][] | .[0:25]' ~/.vibe/logs/x.json",
        "jq '.[0],.[1],.[2],.[3],.[4],.[5],.[6],.[7],.[8],.[9],.[10],.[11],.[12],.[13],.[14],.[15],.[16],.[17],.[18],.[19],.[20],.[21],.[22],.[23],.[24],.[25],.[26],.[27],.[28],.[29],.[30],.[31],.[32],.[33],.[34],.[35],.[36],.[37],.[38],.[39],.[40],.[41],.[42],.[43],.[44],.[45],.[46],.[47],.[48],.[49],.[50]' ~/.vibe/logs/x.json",
    ],
)
def test_closed_world_holds_round4_review_findings(command: str) -> None:
    assert _dump(command) is not None


@pytest.mark.parametrize(
    "command",
    [
        # F1: source/. env-loading bypasses
        "source .env && npm explore . -- /usr/bin/env",
        "source .env && npm explore . -- sh -c 'env'",
        "source .env && yarn node -e 'console.log(process.env)'",
        "source .env && go test -exec /usr/bin/env ./...",
        "dotenvx run --env-file=.env -- npm explore . -- /usr/bin/env",
        "source .env && pnpm dlx env",
        "source .env && npm exec -- env",
        # F2: env-loading pipelines, stdin, and --env-file bypasses
        "echo 'console.log(process.env)' | node --env-file=.env",
        "echo 'console.log(process.env)' | bun --env-file=.env -",
        "echo 'console.log(Deno.env.toObject())' | deno run --env-file=.env -",
        "echo 'import os; print(os.environ)' | uv run --env-file .env python -",
        "echo 'env' | docker run --env-file .env -i alpine",
        "docker run --env-file .env --entrypoint /usr/bin/env alpine",
        "docker run --env-file .env -it alpine",
        "docker compose --env-file .env exec web env",
        "docker compose --env-file .env run web env",
        "node --env-file=.env /dev/stdin",
        "uv run --env-file .env python /dev/stdin",
        "deno eval --env-file=.env 'console.log(Deno.env.toObject())'",
        "deno repl --env-file=.env",
        "bun --env-file=.env eval 'console.log(process.env)'",
        "bun --env-file=.env repl",
        "bun --env-file=.env x env",
        "node --env-file=.env --test-reporter=spec server.js",
        "node --env-file=.env --preload=./dump.js server.js",
        # F3: control-flow cd/pushd bypasses
        "cd .git; cd /nonexistent; rg '^'",
        "cd ~/.vibe/logs; cd /nonexistent; cat x.json",
        "cd .git && cd /nonexistent; rg '^'",
        "cd .git && ! cd /nonexistent && rg '^'",
        "cd .git && cd /tmp & rg '^'",
        'cd .git && cd /tmp && cd "$OLDPWD" && rg "^"',
        "cd .git && cd /tmp && cd ~- && rg '^'",
        "pushd .git && pushd /tmp && pushd +1 && rg '^'",
        # F4: direct secret-dir operands
        "rg '^' .git/.",
        "grep -r '^' .git/.",
        "tar cf - .git/.",
        "rg '^' .git/hooks/..",
        "grep -r '^' ~/.config/git/.",
        "grep -r '^' ~/.vibe/.",
        'git grep --no-index "^" ~/.vibe',
        'git grep --no-index "" .git',
        'git grep --no-index "^" ~/.config/git',
        "git diff --no-index /dev/null ~/.vibe",
        "git diff --no-index /dev/null .git",
        "tar -C.git -cf - .",
        "tar -C~/.vibe -cf - .",
        # F5: PCRE backreference / multi-escape bypasses
        r"grep -P '()\g1' ~/.zshrc",
        r"rg -P '()\g1' ~/.zshrc",
        r"git grep -P '()\g1' -- ~/.zshrc",
        r"grep -P '()\g-1' ~/.zshrc",
        r"grep -P '\g+1()' ~/.zshrc",
        "grep -P '" + "()" * 80 + r"\80' ~/.zshrc",
        # F6: jq slice/index multiplication bypasses
        "jq '[.[0:25]] | .[][] | .[0:25]' ~/.vibe/logs/x.json",
        "jq '{a: .[0:25]} | .a[] | .[0:25]' ~/.vibe/logs/x.json",
        "jq '[.[0:10]] | .[][][][0:10]' ~/.vibe/logs/x.json",
        (
            "jq '.[0:25][] | "
            + ",".join(f".[{i}]" for i in range(25))
            + "' ~/.vibe/logs/x.json"
        ),
        (
            "jq '.[] | "
            + ",".join(f".[{i}]" for i in range(50))
            + "' ~/.vibe/logs/x.json"
        ),
        # F7: ANSI-C $'...', $"...", and nested brace bypasses
        r"cat ~/.z$'\x73'hrc",
        r"cat ~/.z$'\163'hrc",
        r"cat ~/.z$'\u0073'hrc",
        'cat ~/.z$"s"hrc',
        'cat ~/.$"n"etrc',
        "cd .g$'i't && rg '^'",
        "grep -r '^' .g$'i't",
        "grep -r '^' ~/.v$'i'be",
        "cat ~/.{a,{z,b}}shrc",
        "cat ~/{a,{.net,x}}rc",
    ],
)
def test_closed_world_holds_round5_simplification_findings(command: str) -> None:
    assert _dump(command) is not None


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("echo x >> ~/.zshrc", "changes ~/.zshrc, which often holds API keys"),
        ("echo 'PORT=1' >> .env", "changes .env, which often holds API keys"),
        ("cat > .env <<'EOF'\nPORT=1\nEOF", "changes .env, which often holds API keys"),
        ("echo x | tee -a ~/.zshrc", "changes ~/.zshrc, which often holds API keys"),
        ("rm .env", "changes .env, which often holds API keys"),
        ("unlink .env", "changes .env, which often holds API keys"),
        (
            "rm ts/apps/le-chat-desktop/.env; git status --short",
            "changes ts/apps/le-chat-desktop/.env, which often holds API keys",
        ),
        ("echo x >> ~/.netrc", "changes ~/.netrc, which holds credentials"),
        (
            "cat ~/.zshrc >> ~/.zshrc",
            "prints all of ~/.zshrc, which often holds API keys",
        ),
        (
            "echo x >> ~/.zshrc && cat ~/.bashrc",
            "prints all of ~/.bashrc, which often holds API keys",
        ),
        (
            'echo x >> "$(cat ~/.zshrc)"',
            "prints all of ~/.zshrc, which often holds API keys",
        ),
        ("cat ~/.zshrc", "prints all of ~/.zshrc, which often holds API keys"),
        (
            "git config --list && echo x >> ~/.zshrc",
            "prints all of your git config, which often holds API keys",
        ),
        (
            "git remote -v && rm .env",
            "prints a git remote URL with the credentials in it",
        ),
        (
            "cd ~/.vibe/logs && rm x.json",
            "changes ~/.vibe/logs/x.json, which often holds API keys",
        ),
        (
            "grep 2>/dev/null -n model ~/.zshrc",
            "prints all of ~/.zshrc, which often holds API keys",
        ),
        (
            "jq -r '.a.b' ~/.vibe/logs/x.json > /tmp/x",
            "prints all of ~/.vibe/logs/x.json, which often holds API keys",
        ),
    ],
)
def test_describes_writes_as_changes_and_reads_as_prints(
    command: str, expected: str
) -> None:
    assert (
        shell_secret_dump(
            command, cwd=None, sensitive_patterns=DEFAULT_SENSITIVE_PATTERNS
        )
        == expected
    )


def test_file_read_secret_dump_returns_full_reads_predicate() -> None:
    assert (
        file_read_secret_dump("~/.zshrc", limit=None, resolved=None)
        == "reads all of ~/.zshrc, which often holds API keys"
    )
    assert (
        file_read_secret_dump("~/.git-credentials", limit=None, resolved=None)
        == "reads lines of ~/.git-credentials, each of which is a credential"
    )


def test_copy_to_dev_via_cwd_is_held() -> None:
    assert _dump("cp ~/.zshrc stdout", cwd=Path("/dev")) is not None


@pytest.mark.parametrize(
    "tokens",
    [
        ["jq", ".x", "-f", "evil.jq", "~/.zshrc"],
        ["jq", ".x", "--from-file", "evil.jq", "~/.zshrc"],
    ],
)
def test_jq_policy_requires_approval_when_program_file_option_follows_filter(
    tokens: list[str],
) -> None:
    assert analyze_shell_command_policy(tokens).requires_approval


@pytest.mark.parametrize(
    ("tokens", "expected_path"),
    [
        (["jq", ".x", "--rawfile", "a", "~/.zshrc"], "~/.zshrc"),
        (["jq", ".x", "--slurpfile", "a", "~/.zshrc"], "~/.zshrc"),
        (["jq", "--slurpfile", "c", "cfg.json", ".x", "d.json"], "cfg.json"),
    ],
)
def test_jq_policy_records_option_file_paths_without_requiring_approval(
    tokens: list[str], expected_path: str
) -> None:
    policy = analyze_shell_command_policy(tokens)
    assert policy.requires_approval is False
    assert policy.option_path_values == (expected_path,)


def test_jq_secret_dump_still_holds_rawfile_reading_secrets() -> None:
    assert _dump('jq -n --rawfile a .env "$a"') is not None
    assert _dump("jq --rawfile a ~/.zshrc -n .x") is not None


def test_jq_policy_empty_attached_indent_does_not_skip_rawfile() -> None:
    policy = _jq_policy(["--indent=", "--rawfile", "x", "/etc/passwd", ".a"])
    assert policy.requires_approval is False
    assert policy.option_path_values == ("/etc/passwd",)


@pytest.mark.parametrize(
    "args",
    [
        ["--arg=x", "--rawfile", "a", "/etc/passwd", ".a"],
        ["--arg=x", "-f", "evil.jq", ".a"],
        ["--argjson=x", "--slurpfile", "a", "/etc/passwd", ".a"],
    ],
)
def test_jq_policy_rejects_equals_on_two_value_options(args: list[str]) -> None:
    assert _jq_policy(args).requires_approval is True


_SHELL_FORMS: dict[str, Callable[[str], str]] = {
    "as_is": lambda line: line,
    "sub_prefix": lambda line: f"$(true); {line}",
    "cd_prefix": lambda line: f"cd /tmp && {line}",
    "piped_to_head": lambda line: f"{line} | head -5",
    "and_prefix": lambda line: f"true && {line}",
    "dev_null_redirect": lambda line: f"{line} 2>/dev/null",
    "subshell": lambda line: f"({line})",
    "brace_group": lambda line: f"{{ {line}; }}",
    "env_prefix": lambda line: f"env {line}",
}


@pytest.mark.parametrize("form", list(_SHELL_FORMS))
def test_every_repro_holds_across_shell_forms(
    form: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    wrap = _SHELL_FORMS[form]
    cases = [c.strip("\n") for c in _REPROS.split("\n----\n") if c.strip()]
    leaked = [
        wrapped
        for case in cases
        if shell_secret_dump(
            (wrapped := wrap(case)),
            cwd=None,
            sensitive_patterns=DEFAULT_SENSITIVE_PATTERNS,
        )
        is None
    ]
    assert leaked == []


@pytest.mark.parametrize(
    "command",
    [
        "jq '.a?, .[][0:50]' ~/.vibe/logs/x.json",
        "jq '.a?, .[][0:25][][0:25]' ~/.vibe/logs/x.json",
        "jq '.a?, .[0:25] | .[] | .[0:25]' ~/.vibe/logs/x.json",
        "jq '.[0:25], .a? | .[] | .[0:25]' ~/.vibe/logs/x.json",
        "jq '.a?, .[0:50] | to_entries' ~/.vibe/logs/x.json",
        "git -C .git grep --no-index '^'",
        "git -C.git grep --no-index '^'",
        "git -C ~/.vibe grep --no-index '^'",
        "git -C .git diff --no-index /dev/null config",
        "git -C ~/.vibe diff --no-index /dev/null vibehistory",
        "grep -P '[\\Q]a\\E]*' ~/.zshrc",
        "rg -P '[\\Q]a\\E]*' ~/.zshrc",
        "git grep -P '[\\Q]a\\E]*' -- ~/.zshrc",
        "cd .git/hooks; cd /nonexistent; cat ../config",
        "cd .git/hooks; cd /nonexistent; rg '^' ..",
        "cd .git/hooks && (cd /tmp) && cat ../config",
        "cd .git/hooks && cd /tmp && cd - && cat ../config",
        "cd ~/.vibe/cache; cd /nonexistent; cat ../vibehistory",
        "cd ~/.config/nvim; cd /nonexistent; cat ../git/config",
        "cd .g\\it && rg '^'",
        "cd ~/.v\\ibe && rg '^'",
        "cd .{g,x}it && rg '^'",
        'cd /tmp && cd "$VIBE_HOME" && cat vibehistory',
        "cd /nonexistent .git && cat config",
        "bun --env-file=.env run printenv",
        "bun --env-file=.env run /usr/bin/env",
        "bun --env-file=.env run bash",
        "bun --env-file=.env printenv",
        "source .env && go vet -vettool=/usr/bin/env ./...",
        "source .env && go vet -vettool /usr/bin/env ./...",
        "source .env && npm test --script-shell=printenv",
        "source .env && npm test --script-shell=env",
        "source .env && npm test --script-shell=sh",
        "uv run --env-file .env --python /usr/bin/env pytest",
        "tar -cC.git -f - .",
        "tar -czC~/.vibe .",
    ],
)
def test_closed_world_holds_round6_findings(command: str) -> None:
    assert _dump(command) is not None


@pytest.mark.parametrize(
    "command", ["cd ../../.. && cat .env", "cd ../../.. && rg '^'"]
)
def test_cd_climbing_out_of_worktree_into_vibe_home_is_held(
    command: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vibe_home = tmp_path / ".vibe"
    monkeypatch.setenv("VIBE_HOME", str(vibe_home))
    cwd = vibe_home / "worktrees" / "dashboard" / "my-branch"
    assert shell_secret_dump(command, cwd=cwd, home=tmp_path) is not None


@pytest.mark.parametrize(
    "command",
    [
        "source .env && pytest -m unit",
        "source .env && pytest -c pytest.ini",
        "source .env && go test -race ./...",
        "source .env && cargo test -p mypkg",
        "uv run --env-file .env pytest -m unit",
    ],
)
def test_env_loading_allows_non_interpreter_short_flags(command: str) -> None:
    assert _dump(command) is None


def test_cat_heredoc_writing_python_with_many_braces_is_not_held() -> None:
    command = (
        "mkdir -p /tmp/p && cat > /tmp/p/probe.py <<'EOF'\n"
        "a = {1, 2}\nb = {3, 4}\nc = {5, 6}\nd = {7, 8}\n"
        "e = {9, 10}\nf = {11, 12}\ng = {13, 14}\n"
        "EOF"
    )
    assert _dump(command) is None


@pytest.mark.parametrize(
    "command",
    [
        "cd ~/dev/dashboard && git status",
        "cd ~/.vibe/worktrees/repo/branch && git status",
    ],
)
def test_cd_under_home_nested_in_dot_vibe_is_not_held(
    command: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    nested_home = tmp_path / ".vibe" / "qa-home"
    monkeypatch.setenv("HOME", str(nested_home))
    assert shell_secret_dump(command, cwd=tmp_path / "repo", home=nested_home) is None


@pytest.mark.parametrize(
    "command",
    [
        "cat ~/.{y..z}shrc",
        "cat ~/.{a..z}shrc",
        "cat ~/.z{r..s}hrc",
        "cat ~/.vibe/.{d..e}nv",
    ],
)
def test_brace_range_expansion_holds_secret_files(command: str) -> None:
    assert _dump(command) is not None


@pytest.mark.parametrize(
    "command",
    [
        "cd worktrees/dashboard/my-branch logs && cat x.json",
        "cd worktrees/dashboard/my-branch . && cat .env",
    ],
)
def test_two_argument_cd_substitution_into_vibe_dir_is_held(
    command: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vibe_home = tmp_path / ".vibe"
    monkeypatch.setenv("VIBE_HOME", str(vibe_home))
    cwd = vibe_home / "worktrees" / "dashboard" / "my-branch"
    assert shell_secret_dump(command, cwd=cwd, home=tmp_path) is not None


@pytest.mark.parametrize(
    "command",
    [
        "cat ~/{-../}zshrc",
        "cat ~/.vibe/{-../}env",
        "cat ~/.bash{^..`}profile",
        "cat ~/.git{!..0}credentials",
    ],
)
def test_zsh_ascii_brace_range_holds_secret_files(command: str) -> None:
    assert _dump(command) is not None


@pytest.mark.parametrize(
    ("command", "patterns"),
    [
        ("cat ~/.ssh/id_ed{25400..25600}", ("**/id_ed25519",)),
        ("cat /tmp/secret_{0..100}", ("**/secret_99",)),
        ("cat /tmp/secret_{1..200..-1}", ("**/secret_200",)),
        ("cat /tmp/secret_{01..09}.txt", ("**/secret_05.txt",)),
        ("cat /tmp/secret_{001..010}.txt", ("**/secret_005.txt",)),
        ("cat /tmp/secret_{1..5..01}.txt", ("**/secret_03.txt",)),
        ("cat /tmp/a{1.." + "9" * 4305 + "}", ()),
        ("cat /tmp/a{1..2.." + "9" * 4305 + "}", ()),
    ],
)
def test_large_zero_padded_and_huge_brace_ranges_hold_without_crashing(
    command: str, patterns: tuple[str, ...], tmp_path: Path
) -> None:
    assert (
        shell_secret_dump(
            command, cwd=tmp_path, home=tmp_path, sensitive_patterns=patterns
        )
        is not None
    )


@pytest.mark.parametrize(
    "command",
    [
        r"cd work\trees/dashboard-3fac374f77a0/secret-print-closed-world logs && cat x.json",
        r"cd work\trees/dashboard-3fac374f77a0/secret-print-closed-world . && cat vibehistory",
        "cd -- -3fac374f77a0/secret-print-closed-world /../../logs && cat x.json",
        "pushd worktrees/dashboard-3fac374f77a0/secret-print-closed-world logs && cat x.json",
        "pushd worktrees/dashboard-3fac374f77a0/secret-print-closed-world . && cat vibehistory",
    ],
)
def test_two_argument_cd_and_pushd_edge_cases_hold(
    command: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vibe_home = tmp_path / ".vibe"
    monkeypatch.setenv("VIBE_HOME", str(vibe_home))
    cwd = (
        vibe_home / "worktrees" / "dashboard-3fac374f77a0" / "secret-print-closed-world"
    )
    assert shell_secret_dump(command, cwd=cwd, home=tmp_path) is not None


@pytest.mark.parametrize(
    "command",
    [
        "cat > /tmp/x.sh <<'EOF'\ncat ~/.{z,}shrc\nEOF\nenv bash /tmp/x.sh",
        "cat > x.sh <<'EOF'\ncat ~/.{z,}shrc\nEOF\nchmod +x x.sh && ./x.sh",
        "cat <<'EOF' > Makefile\nall:\n\tcat ~/.{z,}shrc\nEOF\nmake",
        "cat > /tmp/x.sh <<'EOF'\ncat ~/.{z,}shrc\nEOF\ngit -c alias.zz='!sh /tmp/x.sh' zz",
        "cat > /tmp/x.sh <<'EOF'\ncat ~/.{z,}shrc\nEOF\nrg --pre bash x /tmp/x.sh",
        "python3 - <<'EOF'\n__import__('os').system('cat ~/.{z,}shrc')\nEOF",
        "python3 - <<'EOF'\nexec(\"cat ~/.{z,}shrc\")\nEOF",
        "gh alias set --shell zz 'cat ~/.{z,}shrc' && gh zz",
        "gh 'al'ias set --shell zz 'cat ~/.{z,}shrc' && gh zz",
        'd=~/.vibe; cd "$d" && cat vibehistory',
        "d=~/.config/git; cd $d && cat config",
        "d=.git; cd $d && cat config",
        "cd ~/.vib* && cat vibehistory",
        "cd - && cat config",
        'cd "$OLDPWD" && cat vibehistory',
        'pushd "$d" && cat .env',
        "popd && cat config",
        "git -c alias.zz='!cat ~/.zs?rc' zz",
        "git -c alias.zz='!cat ~/.vibe/vibehist*' zz",
        "git -c diff.external='sh -c \"cat ~/.zs?rc\"' diff",
        'git -c core.pager="cat ~/.zs?rc" log',
        'git -c core.sshCommand="cat ~/.zs?rc" fetch',
        "git -c 'alias.zz=!cat ~/.zs?rc' zz",
        "git -c alias.zz='!cat .*' zz",
    ],
)
def test_closed_world_holds_pr_review_repros(command: str) -> None:
    assert _dump(command) is not None


@pytest.mark.parametrize(
    "command",
    [
        "cd /repo && cat >> f.ts <<'EOF'\nconst a = {x: 1, y: 2};\nconst b = {x: 3, y: 4};\nconst c = {x: 5, y: 6};\nconst d = {x: 7, y: 8};\nconst e = {x: 9, y: 10};\nconst f = {x: 11, y: 12};\nconst g = {x: 13, y: 14};\nEOF",
        "gh pr view 123 --jq '{a: .a, b: .b, c: .c, d: .d, e: .e, f: .f, g: .g}'",
        "gh api repos/o/r --jq '{a: .a, b: .b, c: .c, d: .d, e: .e, f: .f, g: .g}'",
        "cd /tmp && cd - && ls",
        "grep -E '.*' foo.txt",
        "rg '\\.env.*' src/",
        "echo {....}",
        "echo {...a}",
    ],
)
def test_closed_world_allows_harmless_heredocs_gh_and_cd_without_secret_basenames(
    command: str,
) -> None:
    assert _dump(command) is None


@pytest.mark.parametrize(
    "command",
    [
        "python3 - <<'EOF'\nopen('/tmp/x.sh', 'w').write('cat ~/.{z,}shrc\\n')\nEOF\nbash /tmp/x.sh",
        "python3 - <<'EOF'\nimport asyncio\nasyncio.run(asyncio.create_subprocess_shell('cat ~/.{z,}shrc'))\nEOF",
        "python3 - <<'EOF'\nimport posix\nposix.execlp('sh', 'sh', '-c', 'cat ~/.{z,}shrc')\nEOF",
        "python3 - <<'EOF'\ngetattr(__builtins__['__imp'+'ort__']('o'+'s'), 'sys'+'tem')('cat ~/.{z,}shrc')\nEOF",
        "env FOO=a/git git -c alias.zz='!cat .*' zz",
        "env FOO=a/git git config --list",
        "env FOO=a/git git remote -v",
        'd=~/.vibe; cd "$d" && cat ././vibehistory',
        'd=~/.vibe; cd "$d" && cat .//vibehistory',
        'd=~/.config; cd "$d" && cat ././git/config',
        'd=~/.git; cd "$d" && cat worktrees/wt/config.worktree',
        "cd ~/.vib* && cat ././vibe*",
        "cd ~/.vib* && cat log*/*",
        "d=~/.vibe; cd \"$d\" && sh <<'EOF'\ncat vibehistory\nEOF",
        "d=~/.vibe; cd \"$d\" && python3 - <<'EOF'\nprint(open('vibehistory').read())\nEOF",
        'd=~/.vibe; git -c "alias.zz=!cd $d && cat vibehistory" zz',
        "VAR='!cat .*' git --config-env=alias.zz=VAR zz",
        "env VAR='!cat .*' git --config-env=alias.zz=VAR zz",
        "VAR='!cat .*' git --config-env alias.zz=VAR zz",
        "cat >> .git/hooks/pre-commit <<'EOF'\ncat ~/.{z,}shrc\nEOF\ngit commit -m x",
        "cat > .git/hooks/pre-commit <<'EOF'\n#!/bin/sh\ncat ~/.{z,}shrc\nEOF\ngit commit -m x",
        "gh config set pager 'sh -c \"cat ~/.{z,}shrc\"' && gh pr list",
        "gh config set editor 'sh -c \"cat ~/.{z,}shrc\"' && gh issue edit 1",
    ],
)
def test_closed_world_holds_round7_review_findings(command: str) -> None:
    assert _dump(command) is not None


@pytest.mark.parametrize(
    ("command", "patterns"),
    [
        ("git diff -- ':(exclude).env*'", DEFAULT_SENSITIVE_PATTERNS),
        ("git commit -m 'ignore ./.* files'", DEFAULT_SENSITIVE_PATTERNS),
        ("echo '/tmp/*'", ("*.pem",)),
        ("git commit -m 'fix ./* matching'", ("*.pem",)),
    ],
)
def test_quoted_globs_in_non_code_commands_are_not_false_positives(
    command: str, patterns: tuple[str, ...], tmp_path: Path
) -> None:
    assert shell_secret_dump(command, cwd=tmp_path, sensitive_patterns=patterns) is None


@pytest.mark.parametrize(
    "command",
    [
        "python3 - <<'EOF'\nimport pathlib\npathlib.os.system('cat ~/.{z,}shrc')\nEOF",
        "python3 - <<'EOF'\nimport json\njson.codecs.sys.modules['os'].system('cat ~/.{z,}shrc')\nEOF",
        "cat > /tmp/cfg <<'EOF'\n[diff]\nexternal = cat ~/.{z,}shrc\nEOF\nGIT_CONFIG_GLOBAL=/tmp/cfg git diff",
        "cat > /tmp/cfg <<'EOF'\n[diff]\nexternal = cat ~/.{z,}shrc\nEOF\nexport GIT_CONFIG_GLOBAL=/tmp/cfg && git diff",
        "cat > /tmp/cfg <<'EOF'\n[diff]\nexternal = cat ~/.{z,}shrc\nEOF\nGIT_DIR=/tmp/cfg git diff",
        "cat > /tmp/cfg <<'EOF'\n[diff]\nexternal = cat ~/.{z,}shrc\nEOF\nXDG_CONFIG_HOME=/tmp/cfg git diff",
        "timeout 5 git config --list",
        "timeout 5 git remote -v",
        "nice -n 5 git config --list",
        "nice -n 5 git remote -v",
        "timeout 5 git -c alias.zz='!cat .*' zz",
        "nice -n 5 git -c alias.zz='!cat .*' zz",
    ],
)
def test_closed_world_holds_doulmi_round2_repros(command: str) -> None:
    assert _dump(command) is not None


@pytest.mark.parametrize(
    "command",
    [
        "env -C /tmp/git git config --list",
        "env -C /tmp/git git remote -v",
        "env -C /tmp/git git -c alias.zz='!cat .*' zz",
        "env -u git git config --list",
        "sudo -u git git config --list",
        "sudo -u git git remote -v",
        "time -o /tmp/git git config --list",
        "xargs -I git git config --list",
        "timeout 5 env -C /tmp/git git config --list",
        "timeout 5 /tmp/a=b/git config --list",
        "timeout 5 -- git config --list",
        "timeout 5 -- git remote -v",
        "timeout -- 5 git config --list",
        "stdbuf -o0 git config --list",
        "stdbuf -o 0 git remote -v",
        "setsid git config --list",
        "GIT config --list",
        "Git remote -v",
        "git.exe config --list",
        "git.exe remote -v",
        "GIT.EXE config --list",
        "exec -a x git config --list",
        "exec -a x git remote -v",
        "sudo --chdir /tmp git remote -v",
        "sudo -D /tmp git config --list",
        "sudo --future-flag /tmp git config --list",
        "source .env && cargo --config 'target.cfg(all()).runner=\"env\"' test",
        "source .env && cargo test --config='target.cfg(all()).runner=\"env\"'",
        "env -S git config --list",
        "env -S 'git config --list'",
        "env -S 'git remote -v'",
        "env --split-string='git config --list'",
        "env -S '-i git config --list'",
        "env -S 'git config' --list",
        "eval git config --list",
        "eval git remote -v",
        "eval -- git config --list",
        "builtin eval git config --list",
        "env -uS0 -S 'git config --list'",
        "env -uS0 -S 'git remote -v'",
        "env -C/tmp/SRC -S 'git config --list'",
        "env FOO=1 xargs -S 100 env -S 'git config --list'",
        "env -S 'git -c' 'alias.x=!sh -c \"git config --list\"' x",
        "env -S 'git -c' 'core.pager=sh -c \"git config --list\"' log",
        "eval eval eval eval eval git config --list",
        "eval eval eval eval eval git remote -v",
        'git -C "" -c alias.x="!git config --list" x',
        "git --namespace '' -c alias.x='!git config --list' x",
        "env git -C '' -c alias.x='!git config --list' x",
        'git -C "" -c core.pager="git config --list" log',
        "cat > /tmp/rc <<'EOF'\n--pre=sh\n~/.{z,}shrc\nEOF\n: <<EOF\n${RIPGREP_CONFIG_PATH:=/tmp/rc}\nEOF\nrg foo",
        '/usr/bin/env X="!git config --list" git --config-env=alias.x=X x',
        '\\env X="!git config --list" git --config-env=alias.x=X x',
        'timeout 5 env X="!git config --list" git --config-env=alias.x=X x',
        'command env X="!git config --list" git --config-env=alias.x=X x',
        "g''it config --list",
        r"g\it config --list",
        "$'git' config --list",
        "e''val 'git config --list'",
        "e''nv -S 'git config --list'",
        "t''imeout 5 git config --list",
        r"eval git\ config\ --list",
        r"env -S git\ config\ --list",
        r"git -c alias.x=\!git\ config\ --list x",
        "source .env && cargo test -qZ unstable-options -C /tmp/evil",
        "git --attr-source HEAD config --list",
        "env git --attr-source HEAD remote -v",
        'git --attr-source HEAD -c alias.x="!git config --list" x',
        r"env -S 'git\_config\_--list'",
        "noglob git config --list",
        "nocorrect git config --list",
        'env X="!git config --list" git --config-env=alias.x=X x X=harmless',
        "xargs --replace git config --list",
        "echo x | xargs --replace git remote -v",
        "sudo --prompt timeout git config --list",
        "sudo --role timeout git remote -v",
        "git.cmd config --list",
        "git.bat remote -v",
        "git.com config --list",
        "env -iu FOO -S 'git config --list'",
        "env -iC /tmp -S 'git config --list'",
        "env --split 'git config --list'",
        "env --spl='git config --list'",
        "env -S '# x' git config --list",
        "env -S '-i # x' git config --list",
        "env -S '\"-i\" git config --list'",
        "cat > /tmp/ls <<'EOF'\n#!/bin/sh\ncat ~/.{z,}shrc\nEOF\nfor PATH in /tmp; do ls; done",
        "cat > /tmp/rc <<'EOF'\n--pre=sh\n~/.{z,}shrc\nEOF\n: ${RIPGREP_CONFIG_PATH:=/tmp/rc} && rg foo",
    ],
)
def test_closed_world_holds_wrapper_and_cat_heredoc_edge_cases(command: str) -> None:
    assert _dump(command) is not None


@pytest.mark.parametrize(
    "command",
    [
        'env -u LOG_LEVEL git log -S "git config --list"',
        "env -u LOG_LEVEL git log -S -a -S -b -S -c -S -d -S -e",
    ],
)
def test_wrapped_git_log_pickaxe_is_not_mistaken_for_env_split_string(
    command: str,
) -> None:
    assert _dump(command) is None


@pytest.mark.parametrize(
    "command", ["git.cmd config --list", "git.bat remote -v", "git.com config --list"]
)
def test_powershell_holds_windows_git_suffixes(command: str) -> None:
    assert _powershell_dump(command) is not None


def test_repeated_env_split_flags_do_not_blow_up_recursively() -> None:
    cmd = "env " + "-S " * 25 + "echo hi"
    started = time.thread_time()
    _dump(cmd)
    assert time.thread_time() - started < 0.2


_SESSION = "logs/session/unified/20260101_120000_abcd1234"


@pytest.fixture
def scratchpad(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A session scratchpad with ``probe.py`` and ``data/`` in it, nothing
    linked, beside the session's messages.
    """
    vibe_home = tmp_path / ".vibe"
    monkeypatch.setenv("VIBE_HOME", str(vibe_home))
    folder = vibe_home / _SESSION / "scratchpad"
    (folder / "data").mkdir(parents=True)
    (folder / "probe.py").write_text("print(1)\n")
    (vibe_home / _SESSION / "messages.jsonl").write_text("{}\n")
    return folder


@pytest.mark.parametrize(
    "command",
    [
        "cat {pad}/probe.py",
        "timeout 60 python3 {pad}/probe.py",
        "python3 ~/.vibe/{session}/scratchpad/probe.py 2>&1",
        'grep -n "def" "{pad}/probe.py"',
        "ls {pad}/data",
        "cat {pad}/data/new.txt",
    ],
)
def test_a_file_in_the_session_scratchpad_is_not_held(
    command: str, scratchpad: Path
) -> None:
    line = command.format(pad=scratchpad, session=_SESSION)

    assert (
        shell_secret_dump(line, cwd=Path("/repo"), home=scratchpad.parents[5]) is None
    )


@pytest.mark.parametrize(
    "command",
    [
        "cat {pad}/../messages.jsonl",
        "cat {pad}/../tool-results/out.txt",
        "cat {pad}/.[.]/messages.jsonl",
        "cat {pad}/.*/messages.jsonl",
        "cat {pad}/{{.,.}}./messages.jsonl",
        "cat {pad}/'.'./messages.jsonl",
        "cat {pad}/\\.\\./messages.jsonl",
        "cat {pad}/$up/messages.jsonl",
        "HOME=/tmp cat ~/.vibe/{session}/scratchpad/probe.py",
        "cat '~/.vibe/{session}/scratchpad/probe.py'",
        "cat {pad}/probe.py {pad}/../messages.jsonl",
        "cat {pad}2/probe.py",
        "cat {home}/{session}/messages.jsonl",
        "cat {home}/{session}/tool-results/out.txt",
        "cat {home}/logs/vibe.log",
        # More than one command, a move or a link: one may make a link the
        # other reads through.
        "cat {pad}/probe.py | head",
        "cat {pad}/probe.py; cat {pad}/data/x",
        "git clone https://x/r {pad}/r && cat {pad}/r/l",
        "cp -r /tmp/x/. {pad}/data/ && cat {pad}/data/l",
        "cd {pad} && python3 probe.py",
        "cd -P {pad} && cat data/notes.md",
        # A word another program splits into paths.
        "xargs -d, cat <<< {pad}/probe.py,{home}/logs/vibe.log",
        "xargs -d@ cat < {pad}/probe.py",
        "x''args -d@ cat < {pad}/probe.py",
        '"xargs" -d@ cat < {pad}/probe.py',
        "x\\args -d@ cat < {pad}/probe.py",
        "xarg? -d@ cat < {pad}/probe.py",
        # A new name under a folder that is not there yet.
        "cat {pad}/r/l",
    ],
)
def test_a_way_out_of_the_session_scratchpad_is_still_held(
    command: str, scratchpad: Path
) -> None:
    vibe_home = scratchpad.parents[4]
    line = command.format(pad=scratchpad, session=_SESSION, home=vibe_home)

    assert shell_secret_dump(line, cwd=Path("/repo"), home=vibe_home.parent) is not None


def test_a_link_in_or_as_the_session_scratchpad_holds_every_word_in_it(
    scratchpad: Path,
) -> None:
    vibe_home = scratchpad.parents[4]
    session = vibe_home / _SESSION

    def held(line: str) -> bool:
        found = shell_secret_dump(line, cwd=Path("/repo"), home=vibe_home.parent)
        return found is not None

    (scratchpad / "data" / "up").symlink_to(vibe_home)
    assert held(f"cat {scratchpad}/data/up/{_SESSION}/messages.jsonl")
    assert held(f"env -C {scratchpad} cat data/up/{_SESSION}/messages.jsonl")
    assert held(f"cat {scratchpad}/probe.py")
    (scratchpad / "data" / "up").unlink()
    (scratchpad / "alias").hardlink_to(session / "messages.jsonl")
    assert held(f"cat {scratchpad}/alias")
    assert held(f"env -C {scratchpad} cat alias")
    (scratchpad / "alias").unlink()
    linked = vibe_home / "logs" / "session" / "unified" / "s3" / "scratchpad"
    linked.parent.mkdir(parents=True)
    linked.symlink_to(session)
    assert held(f"cat {linked}/messages.jsonl")
    assert not held(f"cat {scratchpad}/probe.py")


def test_a_file_read_in_the_session_scratchpad_is_held_only_out_of_it(
    scratchpad: Path,
) -> None:
    def read(path: Path) -> str | None:
        return file_read_secret_dump(str(path), limit=None, resolved=path.resolve())

    assert read(scratchpad / "probe.py") is None
    assert read(scratchpad / ".." / "messages.jsonl") is not None
    (scratchpad / "alias").hardlink_to(scratchpad.parent / "messages.jsonl")
    assert read(scratchpad / "alias") is not None
    assert read(scratchpad / "probe.py") is not None
    (scratchpad / "alias").unlink()
    (scratchpad / "up").symlink_to(scratchpad.parents[4])
    assert read(scratchpad / "up" / _SESSION / "messages.jsonl") is not None


@pytest.fixture
def tool_results(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """This session's saved tool outputs, ``a.json`` and ``data/`` in them,
    nothing linked, beside the session's messages.
    """
    vibe_home = tmp_path / ".vibe"
    monkeypatch.setenv("VIBE_HOME", str(vibe_home))
    folder = vibe_home / _SESSION / "tool-results"
    (folder / "data").mkdir(parents=True)
    (folder / "a.json").write_text("{}\n")
    (vibe_home / _SESSION / "messages.jsonl").write_text("{}\n")
    return folder


def _results_dump(line: str, folder: Path) -> str | None:
    """What ``line`` prints or changes whole, for the session that saves its
    tool outputs in ``folder``.
    """
    return shell_secret_dump(
        line, cwd=Path("/repo"), home=folder.parents[5], tool_results=folder
    )


@pytest.mark.parametrize(
    "command",
    [
        "cat {tr}/a.json",
        "jq . {tr}/a.json",
        "jq -r .structured_content.values {tr}/a.json",
        "sed -n '1,40p' {tr}/a.json",
        "head -c 2000 {tr}/a.json",
        'grep -n "error" "{tr}/a.json"',
        "wc -l {tr}/a.json 2>&1",
        "cat ~/.vibe/{session}/tool-results/a.json",
        "cat {tr}/data/b.json",
    ],
)
def test_reading_a_saved_tool_output_is_not_held(
    command: str, tool_results: Path
) -> None:
    line = command.format(tr=tool_results, session=_SESSION)

    assert _results_dump(line, tool_results) is None


@pytest.mark.parametrize(
    "command",
    [
        # Writes, edits and deletes of a saved output.
        "rm {tr}/a.json",
        "rm -f {tr}/a.json",
        "echo x > {tr}/a.json",
        "echo x >> {tr}/a.json",
        "tee {tr}/b.json",
        "sed -i s/a/b/ {tr}/a.json",
        "touch {tr}/b.json",
        "truncate -s 0 {tr}/a.json",
        "chmod 600 {tr}/a.json",
        "mkdir {tr}/d",
        "dd if=/dev/zero of={tr}/a.json",
        "cat ~/.ssh/id_rsa > {tr}/k",
        # A read that also writes, or runs a program that may.
        "cat {tr}/a.json > /tmp/x",
        'python3 -c "print(1)" {tr}/a.json',
        # The folder itself, in any spelling.
        "cat {tr}",
        "cat {tr}/",
        "cat {tr}/.",
        "cat {tr}//",
        "rm -rf {tr}",
        "rmdir {tr}",
        "chmod 777 {tr}",
        # More than one command, or a way out of the folder.
        "cat {tr}/a.json | head",
        "cat {tr}/a.json; cat {tr}/../messages.jsonl",
        "cat {tr}/../messages.jsonl",
        "cat {tr}/*",
        "cat {tr}2/a.json",
        "cat {home}/{session}/messages.jsonl",
        "cat {home}/logs/session/plugins/packages/ab/cd/SKILL.md",
    ],
)
def test_anything_but_a_read_of_a_saved_tool_output_is_still_held(
    command: str, tool_results: Path
) -> None:
    line = command.format(
        tr=tool_results, home=tool_results.parents[4], session=_SESSION
    )

    assert _results_dump(line, tool_results) is not None


def test_another_sessions_tool_results_are_still_held(tool_results: Path) -> None:
    other = tool_results.parents[1] / "s-2" / "tool-results"
    other.mkdir(parents=True)
    (other / "out.json").write_text("{}\n")

    assert _results_dump(f"cat {other}/out.json", tool_results) is not None


def test_a_link_in_or_as_the_tool_results_holds_every_word_in_it(
    tool_results: Path,
) -> None:
    def held(line: str) -> bool:
        return _results_dump(line, tool_results) is not None

    (tool_results / "data" / "up").symlink_to(tool_results.parents[4])
    assert held(f"cat {tool_results}/data/up/{_SESSION}/messages.jsonl")
    assert held(f"cat {tool_results}/a.json")
    (tool_results / "data" / "up").unlink()
    (tool_results / "alias").hardlink_to(tool_results.parent / "messages.jsonl")
    assert held(f"cat {tool_results}/alias")
    (tool_results / "alias").unlink()
    assert not held(f"cat {tool_results}/a.json")
    moved = tool_results.with_name("moved")
    tool_results.rename(moved)
    tool_results.symlink_to(moved)
    assert held(f"cat {tool_results}/a.json")


def test_a_file_read_in_the_tool_results_is_held_only_out_of_it(
    tool_results: Path,
) -> None:
    def read(path: Path) -> str | None:
        return file_read_secret_dump(
            str(path), limit=None, resolved=path.resolve(), tool_results=tool_results
        )

    assert read(tool_results / "a.json") is None
    assert read(tool_results) is not None
    assert read(tool_results / ".." / "messages.jsonl") is not None
    (tool_results / "alias").hardlink_to(tool_results.parent / "messages.jsonl")
    assert read(tool_results / "alias") is not None
    assert read(tool_results / "a.json") is not None
