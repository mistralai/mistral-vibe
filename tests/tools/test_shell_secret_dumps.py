from __future__ import annotations

import os
from pathlib import Path, PureWindowsPath

import pytest

from vibe.core.tools.builtins import _shell_secret_dumps
from vibe.core.tools.builtins._shell_secret_dumps import (
    file_read_secret_dump,
    powershell_secret_dump,
    shell_secret_dump,
)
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
        "egrep 'model|alias' ~/.zshrc",
        "grep model < ~/.zshrc",
        "cat ~/.zshrc | grep -n model",
        "cat ~/.zshrc | head -n 20",
        "cat ~/.zshrc | wc -l",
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
        "echo 'add it to ~/.zshrc'",
        "git config --get user.email",
        "git config user.email",
        "git config --global --get user.name",
        "git config --file ~/.gitconfig --get user.email",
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
        "cat ~/.zshrc 2>/dev/null | grep model",
        "cd ~/.vibe/worktrees/d/feature && cat config",
        "cd ~/.vibe/worktrees/d/feature && git commit -m 'read config once'",
        "git commit -m 'stop printing ~/.zshrc whole'",
        "git commit -am 'stop printing ~/.zshrc whole'",
        "git commit -amstop-printing-~/.zshrc",
        "git add .env.example && git commit -m 'document .env'",
        "echo 'alias ll=\"ls -la\"' >> ~/.zshrc",
        "cat ~/.zshrc 2>&1 | grep -n model",
    ],
)
def test_allows_a_read_that_selects_lines_or_only_names_the_file(command: str) -> None:
    assert shell_secret_dump(command, cwd=Path("/nowhere")) is None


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
        "cat .env | grep -n PORT",
        "head -n 5 .env",
        "ls -la .env .env.local",
        "test -f .env && echo present",
        "cat environment.md",
        "cat src/env.py",
        "cat docs/.environment",
        "cat > .env <<'EOF'\nPORT=1\nEOF",
        "echo 'PORT=1' >> .env",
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
        ("install -m 600 .env build/.env", "install .env /proc/self/fd/1"),
        ("cp -v ~/.zshrc ~/.zshrc.bak", "cp ~/.zshrc -"),
        ("cp .env .env.local && npm start", "cp .env .env.local && cat .env"),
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
        (". .env; ./run.sh", "source .env; env"),
        ("set -a; source .env; set +a; pytest", "set -ex; . .env"),
        ("source ~/.zshrc && which node", "set -o xtrace; source .env"),
        ("set -e; source .env", "set -v; source .env"),
        ("bash -c 'source .env && npm test'", "bash -xc 'source .env && npm test'"),
        ("sh -ec '. .env; make'", "bash -c 'source .env; printenv'"),
        ("source .env && echo done", "source .env; export -p"),
        ("source .env && go test ./...", "source .env; declare -p"),
        ("source .env; set -o pipefail", "source .env && set"),
        ("source .env && pytest", "source .env; typeset -p"),
        (
            "bash <<'EOF'\nsource .env\nmake\nEOF",
            "bash <<'EOF'\nset -x\nsource .env\nEOF",
        ),
        ("source .env", "source .env; bash -c 'env'"),
        ("source .env", "set -o verbose; source .env"),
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
            "jq -r '.title' $HOME/.vibe/logs/session/x/meta.json",
            "jq -c . $HOME/.vibe/logs/session/x/meta.json",
        ),
        (
            "jq '.[0].role' /Users/me/.vibe/logs/session/x/messages.json",
            "jq '.[]' /Users/me/.vibe/logs/session/x/messages.json",
        ),
        (
            "jq 'select(.role == \"user\")' ~/.vibe/logs/s/m.jsonl",
            "jq '..' ~/.vibe/logs/s/m.jsonl",
        ),
        ("jq '.[]? | .id' ~/.vibe/logs/s/m.json", "jq '.[]?' ~/.vibe/logs/s/m.json"),
        ("tail -n 20 ~/.vibe/vibehistory", "cat ~/.vibe/vibehistory"),
        ("head -n 5 ~/.vibe/vibehistory", "tail -n 500 ~/.vibe/vibehistory"),
        ("sed -n '1,20p' ~/.vibe/logs/vibe.log", "sed -n p ~/.vibe/logs/vibe.log"),
        ("ls -la ~/.vibe/logs/session", "cat ~/.vibe/logs/session/*/meta.json"),
        (
            "ls -t ~/.vibe/logs/session | head -n 5",
            "ls -t ~/.vibe/logs/session/x/* | head -n 1 | xargs cat",
        ),
        ("cat ~/.vibe/logs/x.json | jq '.id'", "cat ~/.vibe/logs/x.json | jq ."),
        ("cat ~/.vibe/config.toml", "cd ~/.vibe && cat vibehistory"),
        ("ls ~/.vibe", "cat ~/.vibe/*"),
        (
            "F=/Users/me/.vibe/logs/session/unified/f36f58a1-31c1-6312-009c-226a12c460e5/"
            "tool-results/run_typescript-toolu_016Z8MGPWse2eaWPjTM6Ze77.json; "
            "jq -r '.rel[] | [.step_key, .name, .state, .id] | @tsv' $F",
            "F=/Users/me/.vibe/logs/session/x/meta.json; jq . $F",
        ),
        (
            'F=~/.vibe/logs/vibe.log; grep -n error "$F" && tail -n 5 ${F}',
            'F=~/.vibe/logs/vibe.log; grep -n error "$F" && cat ${F}',
        ),
        ("F=~/.vibe/vibehistory; wc -l $F", "F=~/.vibe/vibehistory; bash -c 'cat $F'"),
        ("F=~/.zshrc; grep -n model $F", "F=~/.vibe/vibehistory; F=x; cat $F"),
        ("grep -n error $VIBE_HOME/logs/vibe.log", "cat $VIBE_HOME/logs/vibe.log"),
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
    assert _dump("grep -n error $VIBE_HOME/logs/vibe.log") is None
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
        "cd ~/.vibe/logs && cd /repo && cat README.md",
        "cd ~/.vibe/logs && cat ../config.toml",
        "jq '.messages' ~/.vibe/logs/s/meta.json",
        "jq '.messages[]' ~/.vibe/logs/s/meta.json",
        "jq '.messages[0].content' ~/.vibe/logs/s/meta.json",
        "jq '.[\"key\"]' ~/.vibe/logs/s/meta.json",
        "jq '.items[2:5]' ~/.vibe/logs/s/meta.json",
        "jq -c '.[] | [.id, .name]' ~/.vibe/logs/s/meta.json",
        "jq '.[] | select(.role == \"user\") | .content' ~/.vibe/logs/s/m.json",
        "jq 'select(.level == \"error\")' ~/.vibe/logs/s/m.jsonl",
        "jq '.messages | length' ~/.vibe/logs/s/meta.json",
        "jq 'keys' ~/.vibe/logs/s/meta.json",
        "jq '.a | type' ~/.vibe/logs/s/meta.json",
        "jq -r '.rows[] | [.a, .b] | @csv' ~/.vibe/logs/s/meta.json",
        "source .env && env -u FOO npm start",
        "source .env && echo done",
        "docker run --env-file .env img",
        "docker compose --env-file .env up -d",
        "cp .env.example .env && npm start",
        "cp .env /tmp/backup && echo copied",
        "cp .env x && cat y",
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
        "cd ~/.vibe/logs && npm test",
        "cd ~/.vibe/logs && git status",
        "cd ~/.vibe/logs && find . -name '*.json'",
        "cd ~/.vibe/logs && ls -la session",
        "source .env && npm start",
        "source .venv/bin/activate && pytest",
        "set -a; source .env; set +a; npm run dev",
        "docker run --env-file .env img",
        "uv run --env-file .env pytest",
        'F=/tmp/out; source .env && npm run build > "$F"',
        "source .env && ls $HOME",
        "cp .env /tmp/x && cat /tmp/y",
        "jq '.items[] | .name, .state' ~/.vibe/logs/x.json",
        "jq '.items[] | {name, state}' ~/.vibe/logs/x.json",
        "jq '.items[] | {n: .name}' ~/.vibe/logs/x.json",
        "jq '.items[] | {n: .name, s: .state}' ~/.vibe/logs/x.json",
        "jq '.a | tostring' ~/.vibe/logs/x.json",
        "jq '.a | ascii_downcase' ~/.vibe/logs/x.json",
        "jq '.a | ltrimstr(\"x\")' ~/.vibe/logs/x.json",
        "jq 'select(.a == .b)' ~/.vibe/logs/x.json",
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
    ("allowed", "held"),
    [
        ("grep 2>/dev/null -n model ~/.zshrc", "cat 2>/dev/null ~/.zshrc"),
        ("head 2>/dev/null -n 5 ~/.zshrc", "head 2>/dev/null -n 9999 ~/.zshrc"),
        ("grep 2>/dev/null -n PORT ~/.vibe/.env", "grep 2>/dev/null -v x ~/.vibe/.env"),
        ("sed 2>/dev/null -n '1,5p' ~/.zshrc", "sed 2>/dev/null -n p ~/.zshrc"),
    ],
)
def test_words_after_a_mid_command_redirect_are_read_as_operands(
    allowed: str, held: str
) -> None:
    assert _dump(allowed) is None
    assert _dump(held) is not None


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


@pytest.mark.parametrize(
    "command",
    [
        "ls && grep 2>/dev/null -n model ~/.zshrc",
        "ls | head 2>/dev/null -n 5 ~/.zshrc",
        "! grep 2>/dev/null -n model ~/.zshrc",
    ],
)
def test_a_filtered_read_after_a_list_redirect_is_allowed(command: str) -> None:
    assert _dump(command) is None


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
            "all of ~/.vibe/logs/x/child/generations/9/checkpoint.json, which often "
            "holds API keys",
            id="jq-filter-before-the-file",
        ),
        pytest.param(
            "cd ~/.vibe/logs/session/unified/c && ls && cat CURRENT",
            "all of ~/.vibe/logs/session/unified/c/CURRENT, which often holds API keys",
            id="relative-file-after-cd",
        ),
        pytest.param(
            "cd ~/.vibe/logs/u/tool-results && jq -r '.[7].r, \"=====\", .' r.json",
            "all of ~/.vibe/logs/u/tool-results/r.json, which often holds API keys",
            id="jq-filter-with-commas",
        ),
        pytest.param(
            "cat >> t.py <<'EOF'\nx = d[\"a\"].profile\nEOF\npython3 t.py",
            "all of .profile, which often holds API keys",
            id="bracket-before-the-name",
        ),
        pytest.param(
            "cat ~/.{a,b,c}{d,e,f}{g,h,i}{zshrc,k,l}",
            "all of the files ~/.{a,b,c}{d,e,f}{g,h,i}{zshrc,k,l} may expand to, too "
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
        # 1. A brace the shell never expands: quoted, or in a heredoc body.
        "python3 - <<'EOF'\nx = {a, b, c}\ny = {d, e, f}\nz = {g, h, i}\nw = {j, k, l}\nEOF",
        "gh pr view 1 --json a -q '{a,b,c}{d,e,f}{g,h,i}{j,k,l}'",
        # 2. After cd into logs, a script or pattern on stdin is no file.
        _LOGS + "jq -r .stdout b.json | sed -n 94,420p | cut -c1-200",
        _LOGS + 'jq -r .stdout b.json | grep -vE "OSError|^tests/"',
        # 3. A write redirect elsewhere on the line does not expose the cd.
        _LOGS + "jq -r '.a.b' r.json > /tmp/x 2>/dev/null; wc -l /tmp/x",
        # 4. rm and unlink print nothing.
        "rm ts/apps/le-chat-desktop/.env; git status --short",
        "unlink .env",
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
        # 9. jq with string literals, as $x and string interpolation.
        _LOGS + "jq -r '.[7].r, \"=====\", .[5].r' r.json",
        "jq -r '.[] | .q as $q | .r.results[] | \"\\($q) | \\(.title)\"' "
        "~/.vibe/logs/session/unified/s/tool-results/r.json",
        'jq -r \'.[] | "\\(.title) | \\(.path // "")"\' ~/.vibe/logs/s/r.json',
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
