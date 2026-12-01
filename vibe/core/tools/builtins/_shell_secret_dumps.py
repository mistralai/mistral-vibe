"""Whether a POSIX shell command prints, or a file read returns, a whole file
that often holds secrets.

Shell startup files, git config, credential files and Vibe's own ``.env`` often
hold API keys or tokens. A command that prints one of them whole puts those keys
in the transcript, so a guard sends it to the user. Reading these files is otherwise
ordinary, so the answer fails closed in one direction only: every mention of
such a file must sit where it clearly selects lines or fields (a ``grep`` with
a real pattern, ``head -n 20``, ``sed -n '1,40p'``) or only names the file
(``ls``, ``wc``, ``test -f``). Any other mention, and any line the parser cannot
read, counts as a print of the whole file.

What uses a file without printing it is harmless too: a copy that does not
target the terminal, an ``--env-file`` option, and a ``source`` on a line that
neither traces nor prints the environment. Templates such as ``.env.example``
hold no secrets. In ``.git-credentials`` and ``.netrc`` every line is a
credential, so only naming them is harmless. Vibe's logs and prompt history
count, in its ``VIBE_HOME``.

A quoted heredoc's body is literal text, not a mention, only when ``cat``
prints it to the terminal or drops it, on a line that passes one gate: no
command on it runs, in command position behind any runner or wrapper
(``env``, ``command``, ``builtin``, ``timeout``…), ``exec``, ``eval``,
``trap``, ``source``, ``.``, a shell or another language's interpreter; and
every word on the line is literal (``literal_line``). Every other body
is judged as written.

Only mentions spelled in the command are read: literally, quoted, escaped, as
``$HOME``, in brace expansions or unquoted globs, or in literal shell code. A
path the shell builds at run time (``~/.zsh${E}rc``, ``find -exec``) is the
classifier's to judge.

Git also prints credentials from its config when a remote URL embeds them, so a
command that prints remote URLs counts when the config it reads holds one.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
import fnmatch
import itertools
import math
from pathlib import Path, PurePath, PurePosixPath
import posixpath
import re
from typing import Literal, NamedTuple

from tree_sitter import Node

from vibe.core.tools.builtins._shell_command_policy import (
    GIT_INCLUDE_SECTIONS,
    GitConfigEntry,
    git_config_location,
    read_git_config,
)
from vibe.core.tools.builtins._shell_literal_words import literal_line, program_chain
from vibe.core.tools.builtins._shell_permission_analysis import (
    GLOB,
    HOME_EXPANSION,
    SHELLS,
    command_arguments,
    heredoc_body,
    literal_heredoc,
    node_text,
    opens_for_reading,
    plain_text,
    redirect_target,
    shell_move,
    statement_redirects,
    stdin_heredocs,
)
from vibe.core.tools.utils import matches_sensitive_pattern
from vibe.core.utils.bash_parser import bash_parser, walk
from vibe.utils.vibe_home import get_vibe_home

_SECRET_FILE = re.compile(
    r"(?<![\w.-])(?:\.(?:zshrc|zshenv|zprofile|zlogin|bashrc|bash_profile|"
    r"bash_login|profile|gitconfig)|\.git/config(?:\.worktree)?|"
    r"\.git/worktrees/[^/\s'\"]+/config\.worktree|"
    r"\.config/git/config|\.vibe/(?:\.env|logs|vibehistory))"
    r"(?![\w.-])",
    re.IGNORECASE,
)
# Every line of these is a whole credential, so only naming them is harmless.
_CREDENTIAL_STORE = re.compile(
    r"(?<![\w.-])\.(?:git-credentials|netrc)(?![\w.-])", re.IGNORECASE
)
_TEMPLATE_SUFFIX = re.compile(r"\.(?:example|sample|template|dist)$", re.IGNORECASE)
_SECRET_SUFFIXES = (
    *(
        (name,)
        for name in (
            ".zshrc",
            ".zshenv",
            ".zprofile",
            ".zlogin",
            ".bashrc",
            ".bash_profile",
            ".bash_login",
            ".profile",
            ".gitconfig",
            ".git-credentials",
            ".netrc",
        )
    ),
    (".git", "config"),
    (".git", "config.worktree"),
    # ``*`` stands for any worktree's name.
    (".git", "worktrees", "*", "config.worktree"),
    (".config", "git", "config"),
    (".vibe", ".env"),
    (".vibe", "logs"),
    (".vibe", "vibehistory"),
)
# A line that moves into a directory holding one of the files may reach it by
# its bare name (``cd .git && cat config``).
_CD_INTO_SECRET_DIRECTORY = re.compile(
    r"\b(?:cd|pushd)(?:\s+-\S*)*\s+[^\s;&|]*(?<![\w.-])"
    r"(?:\.git(?:/worktrees/[^\s;&|/]+)?|\.config(?:/git)?|\.vibe)/?"
    r"(?=[\s;&|)]|$)",
    re.IGNORECASE,
)
_SECRET_BASENAME = re.compile(
    r"(?<![\w./-])(?:\./)?(?:git/config|config(?:\.worktree)?|\.env)(?![\w.-])",
    re.IGNORECASE,
)
_VIBE_HOME_PREFIX = re.compile(r"^(?:\$VIBE_HOME\b|\$\{VIBE_HOME\})")
_PATH_DELIMITERS = frozenset(" \t\n'\"`()<>|&;=,\\[]")
_GLOB_FILLER = re.compile(r"[*?]")
# A directory to place a relative name in when the real one is unknown:
# patterns such as ``**/.env`` match a name only below some directory.
_SOMEWHERE = "/unknown"
_DRIVE = re.compile(r"[A-Za-z]:[\\/]")
_HOME_PREFIX = re.compile(rf"^(?:~|{HOME_EXPANSION.pattern})")
# ``_PATH_SPLIT`` cuts a Windows path at its drive's colon.
_DRIVE_WORD = re.compile(r"(?<![\w.$-])[A-Za-z]:[\\/][^\s'\"`()<>|&;,]*")
_PATH_SPLIT = re.compile(r"[\s'\"`()<>|&;=,:\\]+")
_BRACES = re.compile(r"\{([^{}]*,[^{}]*)\}")
_MAX_BRACE_FORMS = 64

_WRITE_OPERATORS = frozenset({">", ">>", ">|", "&>", "&>>"})
_SUBSTITUTIONS = frozenset({"command_substitution", "process_substitution"})

# Commands whose output is the names they are given, or nothing at all.
_NAMING = frozenset({
    "[",
    "basename",
    "cd",
    "cksum",
    "dirname",
    "du",
    "echo",
    "file",
    "find",
    "ls",
    "md5sum",
    "printf",
    "readlink",
    "realpath",
    "rm",
    "rmdir",
    "sha1sum",
    "sha256sum",
    "sha512sum",
    "shasum",
    "stat",
    "test",
    "unlink",
    "wc",
})
# Options with which a naming command reads a file's content and may print
# it, or keeps a name where a later command can open it (``printf -v``).
_CHECKSUM_READS = re.compile(r"--check\b|-[A-Za-z]*c")
_READS_CONTENT = {
    "printf": re.compile(r"-v"),
    "du": re.compile(r"--(?:files0-from|exclude-from)\b|-[A-Za-z]*X"),
    "file": re.compile(r"--(?:files-from|magic-file)\b|-[A-Za-z]*[fm]"),
    "wc": re.compile(r"--files0-from\b"),
    # Any test but those that only match names, types, times and sizes.
    "find": re.compile(
        r"-(?!(?:i?name|i?path|i?wholename|i?regex|type|x?type|maxdepth|mindepth"
        r"|print0?|not|o|a|or|and|prune|empty|size|[acm]time|[acm]min|depth"
        r"|xdev|mount)$)"
    ),
    **dict.fromkeys(
        ("rm", "rmdir", "unlink"),
        re.compile(r"-(?![rRfd]+$|-force$|-recursive$|-dir$)"),
    ),
    **dict.fromkeys(
        ("cksum", "md5sum", "sha1sum", "sha256sum", "sha512sum", "shasum"),
        _CHECKSUM_READS,
    ),
}
# Commands that place a file elsewhere and print nothing of it, unless the
# place is the terminal or the line reads it there.
_COPIES = frozenset({"cp", "install", "ln", "mv"})
_TARGET_OPTIONS = frozenset({"-t", "--target-directory"})
_SPECIAL_ROOTS = ("/dev/", "/proc/")
_TERMINAL = re.compile(
    r"-|/dev/(?:stdout|stderr|console|tty\w*|pts(?:/.*)?|fd(?:/.*)?)"
    r"|/proc/[^/]+/fd(?:/.*)?"
)
_ENV_FILE_OPTIONS = frozenset({"--env-file", "--env-files"})
# Commands whose operands are files they print some of: after a ``cd`` into a
# secret directory, only their operands and ``<`` targets name files there.
_READERS = frozenset({
    "awk",
    "base64",
    "bat",
    "cat",
    "cp",
    "cut",
    "diff",
    "egrep",
    "fgrep",
    "gawk",
    "grep",
    "head",
    "hexdump",
    "install",
    "jq",
    "less",
    "ln",
    "more",
    "mv",
    "nl",
    "od",
    "rg",
    "sed",
    "sort",
    "strings",
    "tac",
    "tail",
    "uniq",
    "xxd",
})
_SOURCES = frozenset({"source", "."})
_TRACE_CLUSTER = re.compile(r"-[A-Za-z]*[xv][A-Za-z]*")
_TRACE_OPTIONS = frozenset({"xtrace", "verbose"})
_REVEALERS = frozenset({"env", "printenv", "set", "export", "declare", "typeset"})
_LISTERS = frozenset({"alias", "compgen"})
_AWK = re.compile(r"[gmn]?awk")
_CODE_RUNNER = re.compile(
    r"(?:python|pypy)[\d.]*|node(?:js)?|deno|bun|ruby|perl|php|bash|sh|zsh|dash|ksh|fish"
)
_CODE_OPTION = re.compile(r"-[A-Za-z]*[ceEpr]|--eval(?:=.*)?|--print|-")
_ENVIRONMENT_FILE = re.compile(r"/proc/[^/\s'\"]+/environ\b")
# Inline code of another language that reads its whole environment or a value.
_ENVIRONMENT_CODE = re.compile(
    r"process\.env|os\.environ|getenv|\bENV(?:\[|\.)|Deno\.env|\$_ENV|printenv"
)
_DECLARATIONS = frozenset({"declare", "typeset"})
_JQ_FLAGS = frozenset("acCejMrsS")
_JQ_LONG_FLAGS = frozenset({
    "--ascii-output",
    "--color-output",
    "--compact-output",
    "--exit-status",
    "--join-output",
    "--monochrome-output",
    "--raw-output",
    "--raw-output0",
    "--seq",
    "--slurp",
    "--sort-keys",
    "--tab",
})
_JQ_VALUES = {"--arg": 2, "--argjson": 2, "--indent": 1, "--library-path": 1, "-L": 1}
_JQ_STRING = r'"(?:[^"\\]|\\.)*"'
_JQ_KEY = rf"\.(?:[A-Za-z_]\w*|{_JQ_STRING})"
_JQ_INDEX = rf"\[\s*(?:{_JQ_STRING}|-?\d+|-?\d+\s*:\s*-?\d*|:\s*-?\d+)\s*\]"
_JQ_EACH = r"\[\s*(?::\s*)?\]"
_JQ_PATH = (
    rf"(?:{_JQ_KEY}|\.{_JQ_INDEX}|\.{_JQ_EACH})\??"
    rf"(?:(?:{_JQ_KEY}|\.?{_JQ_INDEX}|\.?{_JQ_EACH})\??)*"
)
_JQ_PICKS = re.compile(rf"{_JQ_KEY}|{_JQ_INDEX}")
_JQ_LITERAL = rf"{_JQ_STRING}|-?\d+(?:\.\d+)?|true|false|null"
# A string without insertions, which may print the input.
_JQ_TEXT = r'"(?:[^"\\]|\\[^(])*"'
_JQ_DEFAULT = re.compile(
    rf"({_JQ_PATH})\s*//\s*(?:{_JQ_TEXT}|-?\d+(?:\.\d+)?|true|false|null)"
)
_JQ_SELECT = re.compile(
    rf"select\(\s*({_JQ_PATH})\s*(?:==|!=|<=|>=|<|>)\s*"
    rf"(?:{_JQ_LITERAL}|({_JQ_PATH}))\s*\)"
)
_JQ_IDENT = r"[A-Za-z_]\w*"
_JQ_BINDING = re.compile(rf"(.+?)\s+as\s+\$({_JQ_IDENT})", re.DOTALL)
# Steps that turn a value into text without adding to it.
_JQ_PASS_THROUGH = re.compile(
    rf"tostring|tojson|ascii_downcase|ascii_upcase|[lr]trimstr\(\s*{_JQ_STRING}\s*\)"
)
_JQ_REDUCERS = frozenset({"length", "keys", "type"})
_JQ_FORMATS = frozenset({"@tsv", "@csv", "@json", "@text"})
_JQ_BRACKETS = {"(": ")", "[": "]", "{": "}"}
_GREPS = frozenset({"grep", "egrep", "fgrep", "rg"})
_MAX_LINES = 50
_MAX_CONTEXT = 10

# Short options by program: ``rg`` reuses letters with other meanings
# (``-r`` replaces, ``-E`` takes an encoding, ``-U`` spans lines).
_GREP_FLAGS = {
    "grep": frozenset("abcEFGhHiIlLnoPqrRsTUwxyZ"),
    "rg": frozenset("cFhHilLnNoPqsSuwx"),
}
_GREP_VALUE_FLAGS = {"grep": frozenset("eABCmdD"), "rg": frozenset("eABCmgtT")}
_GREP_LONG_FLAGS = frozenset({
    "basic-regexp",
    "count",
    "dereference-recursive",
    "extended-regexp",
    "files-with-matches",
    "files-without-match",
    "fixed-strings",
    "hidden",
    "ignore-case",
    "line-number",
    "line-regexp",
    "no-filename",
    "no-heading",
    "no-messages",
    "only-matching",
    "perl-regexp",
    "quiet",
    "recursive",
    "silent",
    "smart-case",
    "with-filename",
    "word-regexp",
})
_GREP_LONG_VALUES = frozenset({
    "after-context",
    "before-context",
    "color",
    "colour",
    "context",
    "exclude",
    "exclude-dir",
    "glob",
    "include",
    "max-count",
    "regexp",
    "type",
})
_GREP_CONTEXT = {"A", "B", "C", "after-context", "before-context", "context"}
_GREP_NAMING = frozenset("cHlL") | {
    "count",
    "files-with-matches",
    "files-without-match",
    "with-filename",
}
_FIXED_FLAGS = frozenset({"F", "fixed-strings"})

_LINE_COUNT = re.compile(r"\d+")
# Flags that take no value, then optionally ``e`` with its script inline or next.
_SED_CLUSTER = re.compile(r"-([nEr]*)(?:(e)(.*))?", re.DOTALL)
_SED_LINE = re.compile(r"(\d+)p")
_SED_RANGE = re.compile(r"(\d+),(\d+)p")
_SED_MATCH = re.compile(r"/((?:\\.|[^/\\])+)/p")
_REGEX_ALTERNATIVE = re.compile(r"\\?\|")
_REGEX_OPTIONAL = re.compile(r"\\.|\[[^\]]*\]|.(?:[?*]|\{0)")
_OPTIONAL_GROUP = re.compile(r"\)(?:[?*]|\{0)")

_GIT_GLOBAL_VALUES = frozenset({
    "-C",
    "-c",
    "--config-env",
    "--git-dir",
    "--work-tree",
    "--namespace",
})
# Settings given on git's command line that may put credentials in a remote
# URL: an include, a URL rewrite, a remote's URL.
_COMMAND_LINE_URL_KEY = re.compile(
    r"include\.path|includeif\..*\.path|url\..*\.(push)?insteadof"
    r"|remote\..*\.(push)?url",
    re.IGNORECASE | re.DOTALL,
)
_GIT_MESSAGE_SUBCOMMANDS = frozenset({"commit", "tag"})
# ``-m`` alone or last in a cluster of flags that take no value (``-am``)
# takes the next word; followed by text, it carries the message inline.
_GIT_MESSAGE_NEXT = re.compile(r"--message|-[aenqsv]*m")
_GIT_MESSAGE_INLINE = re.compile(r"--message=.*|-[aenqsv]*m.+", re.DOTALL)
_GIT_GLOBAL_FLAGS = frozenset({
    "--no-optional-locks",
    "--no-pager",
    "--paginate",
    "-P",
    "-p",
})
_GIT_CONFIG_WRITES = frozenset({
    "--add",
    "--edit",
    "--remove-section",
    "--rename-section",
    "--replace-all",
    "--unset",
    "--unset-all",
    "-e",
    "edit",
    "remove-section",
    "rename-section",
    "set",
    "unset",
})
_GIT_CONFIG_FLAGS = frozenset({
    "--bool",
    "--bool-or-int",
    "--global",
    "--includes",
    "--int",
    "--local",
    "--name-only",
    "--no-includes",
    "--null",
    "--path",
    "--show-origin",
    "--show-names",
    "--show-scope",
    "--system",
    "--worktree",
    "-z",
})
_GIT_OTHER_CONFIG = frozenset({"--file", "-f", "--blob", "--system"})
_GIT_CONFIG_VALUES = frozenset({"--default", "--file", "--type", "-f"})
ConfigRead = Literal["list", "get", "regexp"]
_GIT_CONFIG_ACTIONS: dict[str, ConfigRead] = {
    "--get": "get",
    "--get-all": "get",
    "--get-regexp": "regexp",
    "--list": "list",
    "-l": "list",
}
_GIT_CONFIG_SUBCOMMANDS = frozenset({"get", "list"})
_REMOTE_KEYS = (
    "remote.origin.url",
    "remote.origin.pushurl",
    "url.https://h/.insteadof",
)
_UNKNOWN = "\0"
"""A git argument the shell expands when it runs."""
_REMOTE_PRINTS = frozenset({"-v", "--verbose", "get-url", "show", _UNKNOWN})
_REMOTE_WRITES = frozenset({
    "add",
    "prune",
    "remove",
    "rename",
    "rm",
    "set-branches",
    "set-head",
    "set-url",
    "update",
})
# Programs that run the command they are given.
_WRAPPERS = frozenset({
    "builtin",
    "command",
    "env",
    "exec",
    "nice",
    "nohup",
    "sudo",
    "time",
    "timeout",
    "xargs",
})
_GIT_PLACE = re.compile(r"GIT_\w*|HOME|XDG_CONFIG_HOME")
_URL_KEY_WORD = re.compile(r"url|insteadof", re.IGNORECASE)
_REMOTE_KEY = re.compile(
    r"remote\..+\.(?:push)?url|url\..+\.(?:push)?insteadof", re.IGNORECASE
)
_URL_CREDENTIALS = re.compile(r"https?://[^/@\s\"]+@", re.IGNORECASE)


def shell_secret_dump(
    command: str,
    *,
    cwd: Path | None,
    home: Path | None = None,
    sensitive_patterns: Sequence[str] = (),
) -> str | None:
    """What ``command`` prints that often holds secrets, as a phrase for the
    user; ``None`` when it prints none of it whole.

    ``cwd`` is where the command runs, ``None`` when unknown, and ``home`` the
    user's home: git remote URLs are checked for credentials in the config files
    they locate. A remote print whose repository cannot be placed counts.
    ``sensitive_patterns`` are the user's globs of further files to treat as
    secrets, matched as ``matches_sensitive_pattern`` matches them. Vibe's logs
    and prompt history count under ``VIBE_HOME`` as Vibe resolves it.
    """
    home = home or Path.home()
    sensitive = _Sensitive(tuple(sensitive_patterns), cwd, home, get_vibe_home())
    found = _scan(command, sensitive)
    if found.file is not None:
        return _dump_phrase(found.file)
    if found.lists_git_config:
        return "all of your git config, which often holds API keys"
    if found.remote_directories and any(
        cwd is None
        or directory is None
        or _holds_url_credentials(_place(cwd, directory, home), home)
        for directory in found.remote_directories
    ):
        return "a git remote URL with the credentials in it"
    return None


def file_read_secret_dump(
    path: str,
    *,
    limit: object,
    resolved: Path | None,
    sensitive_patterns: Sequence[str] = (),
) -> str | None:
    """What a file read of ``path`` returns whole that often holds secrets, as
    a phrase for the user; ``None`` when it does not, or ``limit`` keeps it to a
    few lines of a file other than a credential store. ``resolved`` is the file
    the read opens, when known.

    ``sensitive_patterns`` are the user's globs of further files to treat as
    secrets.
    """
    given = path.replace("\\", "/")
    opened = None if resolved is None else resolved.as_posix()
    small = (
        isinstance(limit, int)
        and not isinstance(limit, bool)
        and 0 < limit <= _MAX_LINES
    )
    if small and not any(
        _CREDENTIAL_STORE.search(spelling) for spelling in (given, opened or "")
    ):
        return None
    vibe_home = get_vibe_home()
    placed = (
        path if path.startswith("/") or _DRIVE.match(path) else f"{_SOMEWHERE}/{path}"
    )
    if _read_covers(given, placed, sensitive_patterns, vibe_home):
        return _dump_phrase(path)
    if opened is not None and _read_covers(
        opened, str(resolved), sensitive_patterns, vibe_home
    ):
        return _dump_phrase(f"{path} ({resolved})")
    return None


def _read_covers(
    spelling: str, placed: str, patterns: Sequence[str], vibe_home: PurePath
) -> bool:
    """Whether a file read names a secret file: ``spelling`` with ``/``
    separators, ``placed`` as the sensitive patterns match it.
    """
    return bool(
        _SECRET_FILE.search(spelling)
        or _CREDENTIAL_STORE.search(spelling)
        or _in_vibe_secrets(spelling, vibe_home)
        or matches_sensitive_pattern(placed, _patterns_for(placed, patterns))
    )


_POWERSHELL_HOME = re.compile(
    r"\$\{env:(?:HOME|USERPROFILE)\}|\$env:(?:HOME|USERPROFILE)\b|\$HOME\b",
    re.IGNORECASE,
)
_POWERSHELL_VIBE_HOME = re.compile(
    r"\$\{env:VIBE_HOME\}|\$env:VIBE_HOME\b", re.IGNORECASE
)
_POWERSHELL_WORDS = re.compile(r"[\s'\"`;|(),]+")
_POWERSHELL_REMOTE_PRINTS = frozenset({"-v", "--verbose", "get-url", "show"})
_POWERSHELL_GIT_VALUES = frozenset({
    "-c",
    "-C",
    "--git-dir",
    "--work-tree",
    "--namespace",
})
# Options of a ``git config`` that reads or writes one named key.
_POWERSHELL_CONFIG_FLAGS = frozenset({
    "--get",
    "--get-all",
    "--global",
    "--local",
    "--system",
    "--worktree",
    "--bool",
    "--int",
    "--path",
})
_POWERSHELL_CONFIG_VALUES = frozenset({"--file", "-f", "--type", "--blob"})
_POWERSHELL_CONFIG_WRITES = frozenset({
    "--unset",
    "--unset-all",
    "--add",
    "--replace-all",
})
_POWERSHELL_CONFIG_SUBCOMMANDS = frozenset({
    "get",
    "list",
    "set",
    "unset",
    "rename-section",
    "remove-section",
    "edit",
})
_KEY_AND_VALUE = 2
_REMOTE_KEY_NAME = re.compile(r"remote\.|url\.|insteadof|pushurl", re.IGNORECASE)
_SECRET_KEY_NAME = re.compile(
    r"credential|password|token|http\..*extraheader", re.IGNORECASE
)


def powershell_secret_dump(
    command: str,
    *,
    cwd: Path | None,
    home: Path | None = None,
    sensitive_patterns: Sequence[str] = (),
) -> str | None:
    """What a PowerShell ``command`` may print whole that often holds secrets,
    as the POSIX reader phrases it; ``None`` when it names none of it.

    PowerShell is not parsed, so this fails closed: any word naming a file the
    POSIX reader covers counts, even in a filtered read (``Select-String KEY
    .env``), and so does any git print of the whole config or of remote URLs,
    whose repository is not placed.
    """
    home = home or Path.home()
    sensitive = _Sensitive(tuple(sensitive_patterns), cwd, home, get_vibe_home())
    text = _POWERSHELL_VIBE_HOME.sub("$VIBE_HOME", command)
    text = _POWERSHELL_HOME.sub("~", text).replace("\\", "/")
    words = [word for word in _POWERSHELL_WORDS.split(text) if word]
    for word in words:
        if (
            _SECRET_FILE.search(word)
            or _CREDENTIAL_STORE.search(word)
            or sensitive.covers(word)
        ):
            return _dump_phrase(word)
    return _powershell_git_print(words)


def _powershell_git_print(words: list[str]) -> str | None:
    """What a git command on a PowerShell line prints whole. Not parsed, a
    ``git config`` holds unless it reads one plain named key or writes one.
    """
    for index, word in enumerate(words):
        if word.lower().rsplit("/", 1)[-1] not in {"git", "git.exe"}:
            continue
        subcommand, arguments = _powershell_git_subcommand(words[index + 1 :])
        if subcommand == "config":
            return _powershell_config_print(arguments)
        rest = {argument.lower() for argument in arguments}
        if (subcommand == "remote" and _POWERSHELL_REMOTE_PRINTS & rest) or (
            subcommand == "ls-remote" and "--get-url" in rest
        ):
            return "a git remote URL with the credentials in it"
    return None


def _powershell_git_subcommand(words: list[str]) -> tuple[str | None, list[str]]:
    values = iter(words)
    for word in values:
        if word in _POWERSHELL_GIT_VALUES:
            next(values, None)
        elif not word.startswith("-"):
            return word.lower(), list(values)
    return None, []


def _powershell_config_print(arguments: list[str]) -> str | None:
    whole = "all of your git config, which often holds API keys"
    operands: list[str] = []
    writes = False
    values = iter(arguments)
    for word in values:
        option = word.lower().partition("=")[0]
        if word.lower() in _POWERSHELL_CONFIG_SUBCOMMANDS and not operands:
            if word.lower() == "list":
                return whole
            writes = writes or word.lower() != "get"
        elif option in _POWERSHELL_CONFIG_VALUES:
            if "=" not in word:
                next(values, None)
        elif option in _POWERSHELL_CONFIG_WRITES:
            writes = True
        elif word.startswith("-"):
            if option not in _POWERSHELL_CONFIG_FLAGS:
                return whole
        else:
            operands.append(word)
    # ``git config <key> <value>`` sets a key.
    if writes or len(operands) == _KEY_AND_VALUE:
        return None if operands else whole
    if len(operands) != 1:
        return whole
    if _REMOTE_KEY_NAME.search(operands[0]):
        return "a git remote URL with the credentials in it"
    return whole if _SECRET_KEY_NAME.search(operands[0]) else None


def _dump_phrase(file: str) -> str:
    if _CREDENTIAL_STORE.search(file.replace("\\", "/")):
        return f"lines of {file}, each of which is a credential"
    return f"all of {file}, which often holds API keys"


def _patterns_for(path: str, patterns: Sequence[str]) -> list[str]:
    """The patterns that cover ``path``: a template such as ``.env.example``
    holds no secrets, so only a pattern naming its kind of template covers it.
    """
    template = _TEMPLATE_SUFFIX.search(path.rstrip("/"))
    if template is None:
        return list(patterns)
    suffix = template.group().lower()
    return [pattern for pattern in patterns if pattern.lower().endswith(suffix)]


def _in_vibe_secrets(path: str, vibe_home: PurePath) -> bool:
    """Whether ``path`` is Vibe's prompt history or under its logs."""
    path = path.replace("\\", "/")
    root = vibe_home.as_posix().replace("\\", "/").rstrip("/")
    if _DRIVE.match(path):
        # Windows paths compare case-insensitively.
        path, root = path.casefold(), root.casefold()
    elif not path.startswith("/"):
        return False
    normal = posixpath.normpath(path)
    return normal in {f"{root}/vibehistory", f"{root}/logs"} or normal.startswith(
        f"{root}/logs/"
    )


class _Sensitive(NamedTuple):
    """The user's further secret files, where a relative name lands, and
    Vibe's home.
    """

    patterns: tuple[str, ...]
    cwd: Path | None
    home: Path
    vibe_home: PurePath

    def covers(self, word: str) -> bool:
        path = _VIBE_HOME_PREFIX.sub(lambda _: self.vibe_home.as_posix(), word, count=1)
        path = _HOME_PREFIX.sub(lambda _: str(self.home), path, count=1)
        if not path.startswith("/") and not _DRIVE.match(path):
            path = f"{self.cwd or _SOMEWHERE}/{path}"
        if _in_vibe_secrets(path, self.vibe_home):
            return True
        patterns = _patterns_for(path, self.patterns)
        return bool(patterns) and matches_sensitive_pattern(path, patterns)

    def glob_covers(self, segment: str) -> bool:
        return any(
            _segment_matches(segment, _GLOB_FILLER.sub("x", pattern.rsplit("/", 1)[-1]))
            for pattern in self.patterns
        )


class _Found(NamedTuple):
    file: str | None = None
    lists_git_config: bool = False
    remote_directories: tuple[str | None, ...] = ()
    """Where each command printing remote URLs may run, relative to the
    line's; ``None`` where the line moves it somewhere unknown.
    """


def _scan(command: str, sensitive: _Sensitive, *, reveals: bool = False) -> _Found:
    """``reveals`` says the line around this code traces or prints the
    environment, so a file it sources shows.
    """
    source = command.encode("utf-8")
    root = bash_parser().parse(source).root_node
    if root.has_error:
        return _Found(file=_mention(command, line=command, sensitive=sensitive))
    nodes = walk(root)
    paths = _path_variables(nodes)
    line = _Line(
        source,
        sensitive,
        reveals=reveals or _reveals_environment(root),
        variables={name: path.value for name, path in paths.items()},
        root=root,
    )
    for node in nodes:
        line.visit(node)
    for path in paths.values():
        if all(line.blanked(use) for use in path.uses):
            line.blank(path.assignment)
    if line.remote_directories and any(
        node.type == "variable_assignment"
        and (name := node.child_by_field_name("name")) is not None
        and _GIT_PLACE.fullmatch(node_text(name))
        for node in nodes
    ):
        line.remote_directories.append(None)
    return _Found(
        file=_mention(
            line.remaining(),
            line=command,
            sensitive=sensitive,
            braces=line.brace_text(nodes),
        )
        or line.glob(nodes)
        or line.moved_mention(nodes),
        lists_git_config=line.lists_git_config,
        remote_directories=tuple(line.remote_directories),
    )


class _Line:
    """A command line, with the spans whose mentions are known to be harmless
    blanked out.
    """

    def __init__(
        self,
        source: bytes,
        sensitive: _Sensitive,
        *,
        reveals: bool,
        variables: dict[str, str],
        root: Node,
    ) -> None:
        self._source = source
        self._sensitive = sensitive
        self._reveals = reveals
        self._variables = {**variables, "VIBE_HOME": "$VIBE_HOME"}
        self._root = root
        self._moves: list[tuple[int, str]] = []
        self._blanked = bytearray(source)
        self.lists_git_config = False
        self.remote_directories: list[str | None] = []
        self._directories: list[str | None] = ["."]
        self._heredocs_may_be_text = _heredocs_may_be_text(root)

    def remaining(self) -> str:
        return self._blanked.decode("utf-8", errors="replace")

    def moved_mention(self, nodes: list[Node]) -> str | None:
        """The secret file a relative word left names from a directory the
        line moved to before it, as the path it reaches there. Only a reader's
        file operands count: its script or pattern names no file.
        """
        for node in nodes:
            if node.type != "command" or shell_move(node) is not None:
                continue
            arguments = command_arguments(node) if _reads(node) else []
            scripts = _script_positions(node, arguments)
            words = list(enumerate([*arguments, *_read_targets(node)]))
            for index, word in reversed(words):
                if index in scripts:
                    continue
                text = None if self.blanked(word) else _word(word, self._variables)
                if text is None or text.startswith(("/", "~", "$", "-")):
                    continue
                directory = next(
                    (
                        directory
                        for end, directory in reversed(self._moves)
                        if end <= node.start_byte
                    ),
                    None,
                )
                path = (
                    None
                    if directory is None
                    else posixpath.normpath(_join(directory, text))
                )
                if path is not None and self._names_secret(path):
                    return path
        return None

    def _names_secret(self, path: str) -> bool:
        return self._sensitive.covers(path) or any(
            pattern.search(form)
            for form in _forms(path)
            for pattern in (_SECRET_FILE, _CREDENTIAL_STORE)
        )

    def brace_text(self, nodes: list[Node]) -> str:
        """The line left, without the spans no shell brace-expands."""
        text = bytearray(self._blanked)
        for command in nodes:
            if command.type != "command":
                continue
            for node in self._braces_data(command):
                text[node.start_byte : node.end_byte] = b" " * (
                    node.end_byte - node.start_byte
                )
        return text.decode("utf-8", errors="replace")

    def blanked(self, node: Node) -> bool:
        return not self._blanked[node.start_byte : node.end_byte].strip()

    def glob(self, nodes: list[Node]) -> str | None:
        """The first word left that the shell may glob into a secret file."""
        for node in nodes:
            if node.type not in {"word", "concatenation"}:
                continue
            text = self._blanked[node.start_byte : node.end_byte].decode(
                "utf-8", errors="replace"
            )
            if not (GLOB & set(text) and text.strip()):
                continue
            last = re.sub(r"['\"]", "", text).rstrip("/").rsplit("/", 1)[-1]
            if _glob_reaches_secret(text) or self._sensitive.glob_covers(last):
                return text
        return None

    def visit(self, node: Node) -> None:
        match node.type:
            case "test_command":
                for child in node.named_children:
                    self.blank(child)
            case "command":
                self._visit_command(node)
                self._blank_text_heredocs(node)
            case "file_redirect" if _only_writes(node):
                target = redirect_target(node)
                if target is not None:
                    self.blank(target)

    def _visit_command(self, command: Node) -> None:  # noqa: PLR0911 - one exit per kind of command
        program = _program(command)
        arguments = command_arguments(command)
        unplaced = _unplaced_git(command, arguments)
        if unplaced is not None:
            self._visit_git(unplaced, placed=False)
            return
        move = shell_move(command)
        if move is not None:
            self._move(command, *move)
        self._blank_env_files(arguments)
        words = [_word(argument, self._variables) for argument in arguments]
        if program is None or _assigns(command):
            return
        if program in SHELLS:
            self._visit_shell(command, arguments)
            return
        if program == "eval":
            self._blank_code(arguments, [_literal(word) for word in arguments])
            return
        if program in _SOURCES and not self._may_show(command.end_byte):
            for argument in arguments:
                if not _names_a_credential_store(node_text(argument)):
                    self.blank(argument)
            return
        if None in words:
            return
        tokens = [word for word in words if word is not None]
        if program == "git":
            self._visit_git(tokens, placed=True)
            for index in _git_message_words(tokens):
                self.blank(arguments[index])
        if not self._prints_only_selected(command, program, tokens):
            return
        if program in _COPIES and self._read_later(command, tokens):
            return
        naming = program in _NAMING
        for node in [*arguments, *_read_targets(command)]:
            if naming or not _names_a_credential_store(node_text(node)):
                self.blank(node)

    def _may_show(self, after: int) -> bool:
        """Whether the line may print a value a file loaded at ``after`` sets:
        it traces or prints the environment, or later expands a variable, runs
        inline code, or runs a command that lists variables.
        """
        return self._reveals or _shows_variables(self._root, after)

    def _blank_text_heredocs(self, command: Node) -> None:
        """Clear a quoted heredoc's body that ``cat`` prints to the terminal or
        drops: it is literal text. A body written to a file may be run later.
        """
        bodies = _plain_heredocs(command)
        if not (bodies and self._heredocs_may_be_text) or (
            _program(command) != "cat"
            or self._operands(command)
            or _piped_or_substituted(command)
            or self._sends_elsewhere(command)
        ):
            return
        targets = [redirect_target(redirect) for redirect in _write_redirects(command)]
        if all(
            target is not None and _word(target, self._variables) == "/dev/null"
            for target in targets
        ):
            for body in bodies:
                self.blank(body)

    def _sends_elsewhere(self, command: Node) -> bool:
        """Whether ``command``'s output goes to a file through a statement
        around it.
        """
        return _enclosing_write(command)

    def _operands(self, command: Node) -> list[str | None]:
        words = [_word(word, self._variables) for word in command_arguments(command)]
        return [word for word in words if word is None or not word.startswith("-")]

    def _braces_data(self, command: Node) -> list[Node]:
        """The spans of ``command`` whose brace words no shell expands: the
        single-quoted arguments of a data program, a quoted heredoc ``cat``
        writes to a file nothing on the line names again, or Python code that
        calls no shell. Nothing the shell may run counts.
        """
        program = _program(command)
        if _piped_or_substituted(command):
            return []
        if program in _BRACE_DATA_PROGRAMS:
            return [
                node
                for argument in command_arguments(command)
                for node in [argument, *argument.named_children]
                if node.type == "raw_string"
            ]
        if program in _PYTHONS:
            if self._operands(command) not in ([], ["-"]):
                return []
            return [
                body
                for body in _plain_heredocs(command) or []
                if not _PYTHON_RUNS_SHELL.search(node_text(body))
            ]
        return self._cat_data(command) if program == "cat" else []

    def _cat_data(self, command: Node) -> list[Node]:
        """The quoted heredocs ``cat`` writes to files nothing later names."""
        bodies = _plain_heredocs(command) or []
        if (
            not self._heredocs_may_be_text
            or self._operands(command)
            or self._sends_elsewhere(command)
        ):
            return []
        end = max((body.end_byte for body in bodies), default=command.end_byte)
        for redirect in _write_redirects(command):
            target = redirect_target(redirect)
            text = None if target is None else _word(target, self._variables)
            if text is None or self._named_later(end, text):
                return []
        return bodies

    def _read_later(self, command: Node, tokens: list[str]) -> bool:
        """Whether a later command on the line names where a copy lands."""
        destination = _copy_destination(tokens)
        return destination is None or self._named_later(command.end_byte, destination)

    def _named_later(self, start: int, destination: str) -> bool:
        """Whether the line after ``start`` moves, or names ``destination``."""
        landed = posixpath.normpath(destination)
        if any(
            node.type == "command"
            and node.start_byte >= start
            and shell_move(node) is not None
            for node in walk(self._root)
        ):
            return True
        statement = self._source[start:].decode("utf-8", errors="replace")
        return any(
            word and _may_name(word, landed)
            for form in _forms(statement)
            for word in _PATH_SPLIT.split(form)
        )

    def _blank_env_files(self, arguments: list[Node]) -> None:
        """Blank the files ``--env-file`` hands a program: it loads them
        without printing them.
        """
        words = [_word(argument) for argument in arguments]
        for index, word in enumerate(words):
            if word in _ENV_FILE_OPTIONS and index + 1 < len(arguments):
                value = arguments[index + 1]
            elif word is not None and word.partition("=")[0] in _ENV_FILE_OPTIONS:
                value = arguments[index]
            else:
                continue
            if not _names_a_credential_store(node_text(value)) and not self._may_show(
                value.end_byte
            ):
                self.blank(value)

    def _prints_only_selected(
        self, command: Node, program: str, tokens: list[str]
    ) -> bool:
        if program == "cat":
            return all(
                token in {"-n", "--"} for token in tokens if token[:1] == "-"
            ) and (_feeds_a_filter(command))
        use = _use(program, tokens)
        if use is None:
            return False
        kind, _ = use
        return (
            kind == "selects"
            or not _output_consumed(command)
            or _feeds_only_filters(command)
            or (kind == "names" and _names_stay_names(command))
        )

    def _visit_shell(self, command: Node, arguments: list[Node]) -> None:
        """Read literal shell code as a line of its own. A shell that first
        runs a startup file may print anything or move anywhere before it, so
        its code is still read for git prints but never cleared.
        """
        run = shell_run(arguments)
        if run.script is not None:
            return
        startup = run.runs_startup_file
        if run.code is not None:
            self._blank_code([run.code], [_literal(run.code)], startup=startup)
            return
        for heredoc in stdin_heredocs(command):
            body = heredoc_body(heredoc)
            if body is not None and literal_heredoc(heredoc):
                self._blank_code([body], [node_text(body)], startup=startup)

    def _blank_code(
        self, nodes: list[Node], codes: list[str | None], *, startup: bool = False
    ) -> None:
        if None in codes:
            return
        found = _scan(
            " ".join(code for code in codes if code is not None),
            self._sensitive,
            reveals=self._reveals,
        )
        self.lists_git_config = self.lists_git_config or found.lists_git_config
        self.remote_directories.extend(
            None if startup else directory for directory in found.remote_directories
        )
        if found.file is None and not startup:
            for node in nodes:
                self.blank(node)

    def _move(self, command: Node, program: str, arguments: list[Node]) -> None:
        """Follow a ``cd``: a remote print after it may run in any directory
        the line has been in, and a relative name after it names a file there.
        """
        targets = [word for word in arguments if (_word(word) or "")[:1] != "-"]
        target = _word(targets[0]) if len(targets) == 1 else None
        if program in {"cd", "pushd"}:
            previous = self._directories[-1]
            self._directories.append(
                None if target is None or previous is None else _join(previous, target)
            )
        place = _word(targets[0], self._variables) if len(targets) == 1 else None
        if program != "popd" and place is not None and place != "-":
            base = self._moves[-1][1] if self._moves else "."
            self._moves.append((
                command.end_byte,
                posixpath.normpath(_join(base, place)),
            ))

    def _visit_git(self, tokens: list[str], *, placed: bool) -> None:
        directory, rest = _git_subcommand(tokens)
        if not rest:
            return
        subcommand, arguments = rest[0], rest[1:]
        prints_remote = False
        if subcommand == "config":
            read = _config_read(arguments)
            if read is None:
                return
            kind, names = read
            if kind == "list" or (
                kind == "regexp" and not all(map(_selects_lines, names))
            ):
                self.lists_git_config = True
                return
            prints_remote = any(
                _UNKNOWN in name
                or (
                    _REMOTE_KEY.fullmatch(name)
                    if kind == "get"
                    else _reaches_remote(name)
                )
                for name in names
            )
        elif subcommand == "remote":
            prints_remote = arguments[:1] != [] and arguments[0] not in _REMOTE_WRITES
            prints_remote = prints_remote and bool(_REMOTE_PRINTS & set(arguments))
        elif subcommand == "ls-remote":
            prints_remote = bool({"--get-url", _UNKNOWN} & set(arguments))
        if not prints_remote:
            return
        if directory is None or not placed or _reads_other_config(arguments):
            self.remote_directories.append(None)
            return
        self.remote_directories.extend(
            None if base is None else _join(base, directory)
            for base in self._directories
        )

    def blank(self, node: Node) -> None:
        start, end = node.start_byte, node.end_byte
        self._blanked[start:end] = b" " * (end - start)
        for inner in walk(node):
            if inner.type in _SUBSTITUTIONS:
                self._blanked[inner.start_byte : inner.end_byte] = self._source[
                    inner.start_byte : inner.end_byte
                ]


def _use(program: str, tokens: list[str]) -> tuple[str, int] | None:
    """How a command uses the files it is given: ``selects`` lines from them,
    or ``names`` them; and how many file operands it has. ``None`` when it may
    print one whole.
    """
    if program in _NAMING:
        return _naming_use(program, tokens)
    if program in _GREPS:
        return _grep_use("rg" if program == "rg" else "grep", tokens)
    uses = {
        "git": _git_use,
        "head": _head_use,
        "jq": _jq_use,
        "sed": _sed_use,
        "tail": _head_use,
        **dict.fromkeys(_COPIES, _copy_use),
    }
    use = uses.get(program)
    return None if use is None else use(tokens)


def _copy_use(tokens: list[str]) -> tuple[str, int] | None:
    if any(
        _to_terminal(token) or _to_terminal(token.partition("=")[2]) for token in tokens
    ):
        return None
    return "names", sum(not token.startswith("-") for token in tokens)


def _to_terminal(path: str) -> bool:
    """Whether a copy's target may be the terminal: a known stream, or a
    pattern under ``/dev`` or ``/proc``.
    """
    if not path.startswith("/"):
        return path == "-"
    normal = posixpath.normpath("/" + path.lstrip("/"))
    if _TERMINAL.fullmatch(normal):
        return True
    return (bool(GLOB & set(path)) or "{" in path) and normal.startswith(_SPECIAL_ROOTS)


def _may_name(word: str, landed: str) -> bool:
    """Whether a later word spells, or may glob into, a copy's destination."""
    path = posixpath.normpath(word)
    if path == landed or path.startswith(landed.rstrip("/") + "/"):
        return True
    if not GLOB & set(word):
        return False
    return fnmatch.fnmatchcase(landed, path) or fnmatch.fnmatchcase(
        posixpath.basename(landed), posixpath.basename(path)
    )


def _copy_destination(tokens: list[str]) -> str | None:
    values = iter(tokens)
    operands: list[str] = []
    for token in values:
        name, has_value, value = token.partition("=")
        if token in _TARGET_OPTIONS:
            return next(values, None)
        if has_value and name in _TARGET_OPTIONS:
            return value
        if not token.startswith("-") or token == "-":
            operands.append(token)
    return operands[-1] if len(operands) > 1 else None


def _jq_use(tokens: list[str]) -> tuple[str, int] | None:
    """A ``jq`` whose filter picks parts of its input; ``None`` for one that
    may print it whole, or reads its filter or raw text from elsewhere.
    """
    operands = _jq_operands(tokens)
    if not operands or not _jq_selects(operands[0]):
        return None
    return "selects", len(operands) - 1


def _jq_operands(tokens: list[str]) -> list[str] | None:
    """A ``jq``'s filter and files; ``None`` when an option may read its
    filter or text from elsewhere, or take the operands as values.
    """
    operands: list[str] = []
    values = iter(tokens)
    for token in values:
        if operands or not token.startswith("-") or token == "-":
            operands.append(token)
        elif token == "--":
            operands.extend(values)
        elif token in _JQ_VALUES:
            for _ in range(_JQ_VALUES[token]):
                next(values, None)
        elif token in _JQ_LONG_FLAGS or token == "--null-input":
            continue
        elif token[1:2] == "-" or not set(token[1:]) <= _JQ_FLAGS | {"n"}:
            return None
    return operands


def _jq_selects(
    program: str, bound: frozenset[str] = frozenset(), *, after_pick: bool = False
) -> bool:
    """Whether a jq program is a pipeline of paths into the input, arrays of
    such paths, formats and reducers, with at least one step that picks a
    part: nothing in it can reach the whole input. ``<path> as $name`` binds a
    picked part to a variable the later steps may print.
    """
    terms = _jq_split(program, "|")
    kinds: list[bool | None] = []
    for term in terms or [None]:
        picked = after_pick or any(kinds)
        binding = None if term is None else _JQ_BINDING.fullmatch(term.strip())
        if binding is not None:
            source, name = binding.groups()
            fresh = name not in bound and not name.startswith("__")
            kinds.append(False if fresh and _jq_step(source, bound, picked) else None)
            bound |= {name}
        else:
            kinds.append(None if term is None else _jq_step(term, bound, picked))
    return None not in kinds and any(kinds)


def _jq_step(step: str, bound: frozenset[str], picked: bool) -> bool | None:
    """A pipeline step: each of its ``,`` alternatives must be read alike."""
    parts = _jq_split(step, ",")
    kinds = [
        None if parts is None else _jq_term(part.strip(), bound, picked)
        for part in parts or []
    ]
    if not kinds or None in kinds:
        return None
    return all(kinds)


def _jq_term(term: str, bound: frozenset[str], picked: bool) -> bool | None:
    """Whether one step of a jq pipeline picks a part of its input (``True``)
    or passes it on (``False``); ``None`` for a step that may print it whole.
    """
    default = _JQ_DEFAULT.fullmatch(term)
    if default or re.fullmatch(_JQ_PATH, term):
        return _JQ_PICKS.search(default[1] if default else term) is not None
    if term in _JQ_FORMATS or _JQ_PASS_THROUGH.fullmatch(term):
        return False
    if term[:1] in {"$", '"'}:
        return True if _jq_text_picks(term, bound, picked) else None
    if term[:1] + term[-1:] == "{}":
        return _jq_object(term[1:-1], bound)
    if term[:1] + term[-1:] == "[]":
        items = _jq_split(term[1:-1], ",")
        selects = items and all(_jq_selects(item, bound) for item in items)
        return True if selects else None
    select = _JQ_SELECT.fullmatch(term)
    picks = select is not None and all(
        path is None or _JQ_PICKS.search(path) for path in select.groups()[:2]
    )
    return True if picks or term in _JQ_REDUCERS else None


def _jq_text_picks(term: str, bound: frozenset[str], picked: bool) -> bool:
    """Whether a string, or a variable, prints only text and picked parts: a
    variable bound to one once an earlier step has picked a part of the
    input, or a string inserting only such parts.
    """
    if term[:1] == "$":
        return picked and term[1:] in bound
    inserted = _jq_interpolations(term)
    return inserted is not None and all(
        _jq_selects(part, bound, after_pick=picked) for part in inserted
    )


def _jq_interpolations(text: str) -> list[str] | None:
    """The expressions a jq string inserts with ``\\(...)``; ``None`` when
    ``text`` is not one whole string.
    """
    inserted: list[str] = []
    if _jq_string_end(text, 0, inserted) != len(text):
        return None
    return inserted


def _jq_string_end(
    text: str, start: int, inserted: list[str] | None = None
) -> int | None:
    """Where the jq string opening at ``start`` ends, past its insertions and
    the strings in them; ``None`` when it does not close.
    """
    index = start + 1
    while index < len(text):
        char = text[index]
        if char == '"':
            return index + 1
        if text.startswith("\\(", index):
            depth, begin = 1, index + 2
            index = begin
            while depth:
                if index >= len(text):
                    return None
                if text[index] == '"':
                    end = _jq_string_end(text, index)
                    if end is None:
                        return None
                    index = end
                    continue
                depth += {"(": 1, ")": -1}.get(text[index], 0)
                index += 1
            if inserted is not None:
                inserted.append(text[begin : index - 1])
            continue
        index += 2 if char == "\\" else 1
    return None


def _jq_object(body: str, bound: frozenset[str]) -> bool | None:
    """``{name, state}`` or ``{n: .name}``: each field picks a part."""
    fields = _jq_split(body, ",")
    if not fields or not all(field.strip() for field in fields):
        return None
    for field in fields:
        key, colon, value = field.partition(":")
        if not re.fullmatch(_JQ_IDENT, key.strip()):
            return None
        if colon and not _jq_selects(value.strip(), bound):
            return None
    return True


def _jq_split(text: str, separator: str) -> list[str] | None:
    """``text`` split at each top-level ``separator``; ``None`` when its
    strings or brackets do not close.
    """
    parts: list[str] = []
    closing: list[str] = []
    start = index = 0
    while index < len(text):
        char = text[index]
        if char == '"':
            end = _jq_string_end(text, index)
            if end is None:
                return None
            index = end
            continue
        if char in _JQ_BRACKETS:
            closing.append(_JQ_BRACKETS[char])
        elif char in _JQ_BRACKETS.values():
            if not closing or closing.pop() != char:
                return None
        elif char == separator and not closing:
            parts.append(text[start:index])
            start = index + 1
        index += 1
    if closing:
        return None
    return [*parts, text[start:]]


def _git_message_words(tokens: list[str]) -> list[int]:
    """Where a ``git commit`` or ``git tag`` line gives its message, which is
    text, not a file.
    """
    _, rest = _git_subcommand(tokens)
    if rest[:1] == [] or rest[0] not in _GIT_MESSAGE_SUBCOMMANDS:
        return []
    start = len(tokens) - len(rest)
    indexes: list[int] = []
    for index in range(start + 1, len(tokens)):
        token = tokens[index]
        if _GIT_MESSAGE_NEXT.fullmatch(tokens[index - 1]):
            indexes.append(index)
        elif _GIT_MESSAGE_INLINE.fullmatch(token):
            indexes.append(index)
    return indexes


def _naming_use(program: str, tokens: list[str]) -> tuple[str, int] | None:
    reads = _READS_CONTENT.get(program)
    if reads is not None and any(
        reads.match(token) for token in tokens if token[:1] == "-"
    ):
        return None
    return "names", sum(not token.startswith("-") for token in tokens)


def _git_use(tokens: list[str]) -> tuple[str, int] | None:
    _, rest = _git_subcommand(tokens)
    if rest[:1] == ["grep"]:
        return _grep_use("grep", rest[1:])
    read = _config_read(rest[1:]) if rest[:1] == ["config"] else None
    selects = read is not None and (
        read[0] == "get" or (read[0] == "regexp" and _selects_lines(read[1][0]))
    )
    return ("selects", 0) if selects else None


def _grep_use(program: str, tokens: list[str]) -> tuple[str, int] | None:
    read = _grep_read(program, tokens)
    if read is None:
        return None
    flags, patterns, operands = read
    if not patterns:
        if not operands:
            return None
        patterns.append(operands.pop(0))
    fixed = bool(flags & _FIXED_FLAGS)
    if not all(_selects_lines(pattern, fixed=fixed) for pattern in patterns):
        return None
    return ("names" if flags & _GREP_NAMING else "selects"), len(operands)


def _grep_read(
    program: str, tokens: list[str]
) -> tuple[set[str], list[str], list[str]] | None:
    """A search's flags, patterns and operands; ``None`` for an option that may
    print more than a few lines around each match.
    """
    flags: set[str] = set()
    patterns: list[str] = []
    operands: list[str] = []
    values = iter(tokens)
    for token in values:
        if operands or token == "-" or not token.startswith("-"):
            operands.append(token)
            continue
        if token == "--":
            operands.extend(values)
            continue
        if token.startswith("--"):
            name, has_value, value = token[2:].partition("=")
            options = [(name, (value if has_value else None))]
            if name not in _GREP_LONG_VALUES and (
                name not in _GREP_LONG_FLAGS or has_value
            ):
                return None
        else:
            options = _short_options(token, _GREP_VALUE_FLAGS[program])
        for name, value in options:
            if name in _GREP_LONG_VALUES or name in _GREP_VALUE_FLAGS[program]:
                value = next(values, "") if value is None else value
                if name in {"e", "regexp"}:
                    patterns.append(value)
                elif name in _GREP_CONTEXT and not _small(value, _MAX_CONTEXT):
                    return None
            elif name not in _GREP_FLAGS[program] and name not in _GREP_LONG_FLAGS:
                return None
            flags.add(name)
    return flags, patterns, operands


def _short_options(
    token: str, value_flags: frozenset[str]
) -> list[tuple[str, str | None]]:
    """``-niA3`` as ``n``, ``i`` and ``A`` with ``3``; a value flag last in its
    token takes the next word.
    """
    options: list[tuple[str, str | None]] = []
    for index, flag in enumerate(token[1:], start=1):
        if flag in value_flags:
            options.append((flag, token[index + 1 :] or None))
            break
        options.append((flag, None))
    return options


def _head_use(tokens: list[str]) -> tuple[str, int] | None:
    count: str | None = None
    operands: list[str] = []
    values = iter(tokens)
    for token in values:
        if operands or not token.startswith("-") or token == "-":
            operands.append(token)
        elif token in {"-q", "-v", "--quiet", "--silent", "--verbose"}:
            continue
        elif token in {"-n", "--lines"}:
            count = next(values, "")
        elif token.startswith("--lines="):
            count = token.removeprefix("--lines=")
        elif token.startswith("-n"):
            count = token[2:]
        elif token == "--":
            operands.extend(values)
        elif _LINE_COUNT.fullmatch(token[1:]):
            count = token[1:]
        else:
            return None
    if count is None or not _small(count, _MAX_LINES):
        return None
    return "selects", len(operands)


def _sed_use(tokens: list[str]) -> tuple[str, int] | None:
    read = _sed_read(tokens)
    if read is None:
        return None
    quiet, scripts, operands = read
    commands = [
        part.strip()
        for script in scripts
        for part in re.split(r"[;\n]", script)
        if part.strip()
    ]
    lines = [_sed_lines(command) for command in commands]
    if not quiet or not lines or None in lines:
        return None
    if sum(count for count in lines if count is not None) > _MAX_LINES:
        return None
    return "selects", len(operands)


def _sed_read(tokens: list[str]) -> tuple[bool, list[str], list[str]] | None:
    """A ``sed``'s quiet flag, scripts and files; ``None`` for an option it
    does not know, such as a script file.
    """
    quiet = False
    scripts: list[str] = []
    operands: list[str] = []
    values = iter(tokens)
    for token in values:
        if operands or not token.startswith("-") or token == "-":
            operands.append(token)
        elif token in {"--quiet", "--silent"}:
            quiet = True
        elif token in {"-E", "-r", "--regexp-extended"}:
            continue
        elif token in {"-e", "--expression"}:
            scripts.append(next(values, ""))
        elif token.startswith("--expression="):
            scripts.append(token.removeprefix("--expression="))
        elif token == "--":
            operands.extend(values)
        elif cluster := _SED_CLUSTER.fullmatch(token):
            quiet = quiet or "n" in cluster.group(1)
            if cluster.group(2) is not None:
                scripts.append(cluster.group(3) or next(values, ""))
        else:
            return None
    if not scripts and operands:
        scripts.append(operands.pop(0))
    return quiet, scripts, operands


def _sed_lines(command: str) -> int | None:
    """How many lines a ``sed -n`` command prints by number (0 for one that
    prints matching lines); ``None`` unless it only prints.
    """
    if _SED_LINE.fullmatch(command):
        return 1
    if span := _SED_RANGE.fullmatch(command):
        first, last = int(span.group(1)), int(span.group(2))
        return last - first + 1 if first <= last else None
    match = _SED_MATCH.fullmatch(command)
    return 0 if match is not None and _selects_lines(match.group(1)) else None


def _selects_lines(pattern: str, *, fixed: bool = False) -> bool:
    """Whether a search pattern clearly matches only some lines: every one of
    its alternatives needs a letter or digit that must be there.
    """
    if fixed:
        return all(any(char.isalnum() for char in part) for part in pattern.split("\n"))
    if any(token in pattern for token in ("(?", "{", "\\?")):
        return False
    return all(
        not _OPTIONAL_GROUP.search(alternative)
        and any(char.isalnum() for char in _REGEX_OPTIONAL.sub("", alternative))
        for alternative in _REGEX_ALTERNATIVE.split(pattern)
    )


def _small(count: str, limit: int) -> bool:
    return _LINE_COUNT.fullmatch(count) is not None and int(count) <= limit


def _git_subcommand(tokens: list[str]) -> tuple[str | None, list[str]]:
    """The directory whose config git reads, relative to the line's, and the
    words from its subcommand on; ``None`` for an option it does not know.
    """
    directory: str | None = "."
    values = iter(tokens)
    for token in values:
        if not token.startswith("-"):
            return directory, [token, *values]
        name, has_value, value = token.partition("=")
        if name in _GIT_GLOBAL_VALUES:
            value = value if has_value else next(values, "")
            if name in {"-C", "--git-dir"} and directory is not None:
                directory = _join(directory, value)
            elif name in {"-c", "--config-env"} and _may_add_url_credentials(
                name, value
            ):
                directory = None
        elif token not in _GIT_GLOBAL_FLAGS:
            directory = None
    return directory, []


def _may_add_url_credentials(option: str, setting: str) -> bool:
    """Whether a ``-c`` or ``--config-env`` setting may put credentials in a
    remote URL: an include, or a URL key whose value, for ``--config-env``,
    comes from the environment.
    """
    key = setting.partition("=")[0]
    if not _COMMAND_LINE_URL_KEY.fullmatch(key):
        return False
    return (
        option == "--config-env"
        or key.casefold().startswith("include")
        or _URL_CREDENTIALS.search(setting) is not None
    )


def _config_read(arguments: list[str]) -> tuple[ConfigRead, list[str]] | None:
    """How ``git config`` reads values, and the names or patterns it reads;
    ``None`` when it writes or prints names only. An option this reader does
    not know counts as listing everything.
    """
    if _GIT_CONFIG_WRITES & set(arguments) or "--name-only" in arguments:
        return None
    kind: ConfigRead | None = None
    names: list[str] = []
    values = iter(arguments)
    if arguments and arguments[0] in _GIT_CONFIG_SUBCOMMANDS:
        kind = "list" if next(values) == "list" else "get"
    for token in values:
        if token in _GIT_CONFIG_ACTIONS:
            kind = _GIT_CONFIG_ACTIONS[token]
        elif token == "--regexp":
            kind = "regexp"
        elif token in _GIT_CONFIG_VALUES:
            next(values, None)
        elif token.startswith(("--file=", "--type=", "--default=")) or (
            token in _GIT_CONFIG_FLAGS or token == "--all"
        ):
            continue
        elif token.startswith("-"):
            return "list", []
        else:
            names.append(token)
    if kind is None:
        kind = "get" if len(names) == 1 else None
    if kind is None or (kind != "list" and not names):
        return None
    return kind, names[:1]


def _reads_other_config(arguments: list[str]) -> bool:
    """Whether ``git config`` reads a file other than the ones this module
    checks for credentials.
    """
    return any(
        token in _GIT_OTHER_CONFIG or token.startswith(("--file=", "--blob="))
        for token in arguments
    )


def _reaches_remote(pattern: str) -> bool:
    """Whether a key pattern may match a remote URL or URL rewrite of any
    remote name: it spells ``url`` or ``insteadof``, or matches a sample key.
    """
    if _URL_KEY_WORD.search(re.sub(r"\\(.)", r"\1", pattern)):
        return True
    try:
        compiled = re.compile(pattern, re.IGNORECASE)
    except re.error:
        return True
    return any(compiled.search(key) for key in _REMOTE_KEYS)


def _join(base: str, target: str) -> str:
    """``target`` reached from ``base``, keeping a home-relative target as
    ``~`` so the user's home is filled in last.
    """
    target = _HOME_PREFIX.sub("~", target, count=1).replace("\\", "/")
    if target.startswith(("/", "~")) or _DRIVE.match(target):
        return target
    return str(PurePosixPath(base.replace("\\", "/")) / target)


def _place(cwd: Path, directory: str, home: Path) -> Path:
    """Where a directory the line names sits on this host; shell spellings
    are kept with ``/`` so a home-relative one is told apart on every host.
    """
    if directory == "~" or directory.startswith("~/"):
        return home.joinpath(*directory[2:].split("/"))
    if directory.startswith("/") or _DRIVE.match(directory):
        return Path(directory)
    return cwd.joinpath(*directory.split("/"))


def _holds_url_credentials(directory: Path, home: Path) -> bool:
    """Whether the configs git reads for ``directory`` may give a remote URL
    credentials; a config this cannot read or follow may.
    """
    located = git_config_location(directory)
    if located is None:
        return True
    for path in (*located, home / ".gitconfig", home / ".config" / "git" / "config"):
        entries = read_git_config(path)
        if entries is None or any(map(_may_give_url_credentials, entries)):
            return True
    return False


def _may_give_url_credentials(entry: GitConfigEntry) -> bool:
    """An include of a file this does not read, or a remote or URL rewrite
    with credentials in it.
    """
    return entry.section in GIT_INCLUDE_SECTIONS or (
        entry.section in {"remote", "url"}
        and any(
            _URL_CREDENTIALS.search(text) for text in (entry.subsection, entry.value)
        )
    )


def _mention(
    text: str, *, line: str, sensitive: _Sensitive, braces: str | None = None
) -> str | None:
    """The first secret file ``text`` names in any spelling this module reads,
    as written there. A bare ``config`` or ``.env`` counts when the whole
    ``line`` names a directory that holds one.
    """
    patterns = [_SECRET_FILE, _CREDENTIAL_STORE]
    if any(_CD_INTO_SECRET_DIRECTORY.search(form) for form in _forms(line)):
        patterns.append(_SECRET_BASENAME)
    for form in _forms(text):
        for pattern in patterns:
            if match := pattern.search(form):
                return _path_around(form, match.start(), match.end())
        for word in [*_PATH_SPLIT.split(form), *_DRIVE_WORD.findall(form)]:
            if word and sensitive.covers(word):
                return word
    return _too_many_braces(text if braces is None else braces)


def _forms(text: str) -> Iterator[str]:
    """Spellings of ``text`` that only join what quoting and escapes split, and
    each alternative of its brace expansions.
    """
    yield text
    unquoted = re.sub(r"\\(.)", r"\1", text.replace("''", "").replace('""', ""))
    yield unquoted
    yield re.sub(r"['\"]", "", unquoted)
    groups = _BRACES.findall(unquoted)
    if not groups:
        return
    choices = [group.split(",") for group in groups]
    if math.prod(map(len, choices)) <= _MAX_BRACE_FORMS:
        for combination in itertools.product(*choices):
            yield _expand_braces(unquoted, combination)
        return
    kept = [f"{{{group}}}" for group in groups]
    for index, group in enumerate(choices):
        for choice in group:
            yield _expand_braces(unquoted, (*kept[:index], choice, *kept[index + 1 :]))


def _too_many_braces(text: str) -> str | None:
    """The first brace word of ``text`` when its expansions, across several
    groups, are too many to read one by one.
    """
    groups = _BRACES.findall(re.sub(r"\\(.)", r"\1", text))
    if (
        len(groups) <= 1
        or math.prod(len(g.split(",")) for g in groups) <= _MAX_BRACE_FORMS
    ):
        return None
    word = re.search(r"\S*\{\S*", text)
    if word is None:
        return None
    return f"the files {word.group()} may expand to, too many to check"


def _expand_braces(text: str, choices: tuple[str, ...]) -> str:
    parts = iter(choices)
    return _BRACES.sub(lambda _: next(parts), text)


def _path_around(text: str, start: int, end: int) -> str:
    while start > 0 and text[start - 1] not in _PATH_DELIMITERS:
        start -= 1
    while end < len(text) and text[end] not in _PATH_DELIMITERS:
        end += 1
    return text[start:end]


def _glob_reaches_secret(word: str) -> bool:
    segments = re.sub(r"['\"]", "", word).rstrip("/").split("/")
    return any(
        len(segments) >= len(suffix)
        and all(
            name == "*" or _segment_matches(pattern, name)
            for pattern, name in zip(segments[-len(suffix) :], suffix, strict=True)
        )
        for suffix in _SECRET_SUFFIXES
    )


def _segment_matches(pattern: str, name: str) -> bool:
    """Whether a glob segment matches ``name`` as the shell globs it: a leading
    dot is only matched by a literal one.
    """
    if name.startswith(".") and pattern[:1] in GLOB:
        return False
    return fnmatch.fnmatchcase(name.casefold(), pattern.casefold())


def _feeds_a_filter(command: Node) -> bool:
    """Whether ``command``'s output goes straight into a command that selects
    lines from its input.
    """
    stage = (
        command.parent
        if command.parent and command.parent.type == "redirected_statement"
        else command
    )
    if stage is not command and any(
        map(_moves_stdout, stage.children_by_field_name("redirect"))
    ):
        return False
    following = stage.next_named_sibling
    if stage.parent is None or stage.parent.type != "pipeline" or following is None:
        return False
    program = _program(following) if following.type == "command" else None
    if program is None:
        return False
    words = [_word(word) for word in command_arguments(following)]
    if None in words:
        return False
    use = _use(program, [word for word in words if word is not None])
    return use is not None and use[1] == 0 and (use[0] == "selects" or program == "wc")


def _feeds_only_filters(command: Node) -> bool:
    """Whether ``command``'s output only goes through commands that select
    lines from their input, to the terminal: names it prints stay names.
    """
    stage = command
    while _feeds_a_filter(stage) and stage.parent is not None:
        wrapped = stage.parent if stage.parent.type == "redirected_statement" else stage
        if wrapped.next_named_sibling is None:
            return False
        stage = wrapped.next_named_sibling
    return stage is not command and not _output_consumed(stage)


# Commands that only pass on, cut or count lines they read: names fed through
# them reach the terminal as names.
# Commands that only pass on, cut or count lines they read, with the options
# that take a value: names fed through them stay names.
_NAME_STAGE_VALUES = {
    "cat": frozenset(),
    "cut": frozenset("bcdf"),
    "head": frozenset("cn"),
    "sort": frozenset("kostT"),
    "tail": frozenset("cn"),
    "tr": frozenset(),
    "uniq": frozenset("fs"),
    "wc": frozenset(),
}
# Options with which a stage writes its input to a file (``sort -o f``).
_NAME_STAGE_WRITES = {"sort": "o"}
_TR_SETS = 2
_GREP_RECURSIVE = frozenset({"r", "R", "recursive", "dereference-recursive"})


def _names_stay_names(command: Node) -> bool:
    """Whether the names ``command`` prints only go through later stages of
    its pipeline that read nothing else, to the terminal.
    """
    stage = command
    # The grammar may hang the pipe on a list ending in ``command``.
    while (parent := stage.parent) is not None and parent.type in {
        "list",
        "redirected_statement",
    }:
        if parent.type == "list" and parent.named_children[-1].id != stage.id:
            return False
        if any(map(_moves_stdout, parent.children_by_field_name("redirect"))):
            return False
        stage = parent
    pipeline = stage.parent
    if pipeline is None or pipeline.type != "pipeline":
        return False
    following = pipeline.named_children[
        [child.id for child in pipeline.named_children].index(stage.id) + 1 :
    ]
    if not following:
        return False
    return all(map(_names_only_stage, following)) and not _output_consumed(
        following[-1]
    )


def _names_only_stage(stage: Node) -> bool:
    """Whether a later pipeline stage reads only its input and prints to the
    terminal: no file operand, reading option or redirect.
    """
    program = _program(stage) if stage.type == "command" else None
    if program is None:
        return False
    words = [_word(word) for word in command_arguments(stage)]
    if None in words:
        return False
    tokens = [word for word in words if word is not None]
    if program in _GREPS:
        read = _grep_read("rg" if program == "rg" else "grep", tokens)
        return read is not None and (
            len(read[2]) == (0 if read[1] else 1) and not read[0] & _GREP_RECURSIVE
        )
    values = _NAME_STAGE_VALUES.get(program)
    return values is not None and _reads_only_input(program, tokens, values)


def _reads_only_input(program: str, tokens: list[str], values: frozenset[str]) -> bool:
    operands: list[str] = []
    rest = iter(tokens)
    for token in rest:
        if token.startswith("--"):
            return False
        if token == "-" or not token.startswith("-"):
            operands.append(token)
        else:
            options = _short_options(token, values)
            if any(name in _NAME_STAGE_WRITES.get(program, "") for name, _ in options):
                return False
            if any(name in values and value is None for name, value in options):
                next(rest, None)
    return not operands or (program == "tr" and len(operands) <= _TR_SETS)


def _output_consumed(command: Node) -> bool:
    """Whether another command, or a file, may read what ``command`` prints."""
    return _consumed(command, by_files=True)


def _piped_or_substituted(command: Node) -> bool:
    return _consumed(command, by_files=False)


def _consumed(command: Node, *, by_files: bool) -> bool:
    node = command
    while (parent := node.parent) is not None:
        if parent.type in _SUBSTITUTIONS:
            return True
        if (
            parent.type == "pipeline"
            and parent.named_children[-1].id != node.id
            and _acts_on(_body(node), node.end_byte, command)
        ):
            return True
        if (
            by_files
            and parent.type == "redirected_statement"
            and any(
                redirect.type == "file_redirect"
                and not opens_for_reading(redirect)
                and _writes_stdout_to_file(redirect)
                and _acts_on(node, redirect.start_byte, command)
                for redirect in parent.children_by_field_name("redirect")
            )
        ):
            return True
        node = parent
    return False


_PLAIN_HEREDOC_PARTS = frozenset({
    "file_redirect",
    "heredoc_body",
    "heredoc_end",
    "heredoc_start",
    "word",
})
# Programs whose single-quoted arguments are data: brace words in them are
# never expanded by a shell, as long as their output reaches none.
_BRACE_DATA_PROGRAMS = frozenset({"egrep", "fgrep", "gh", "grep", "jq", "rg"})
_PYTHONS = frozenset({"python", "python3"})
# Python code that may hand a string to a shell, which brace-expands it.
_PYTHON_RUNS_SHELL = re.compile(
    r"subprocess|\bos\.(?:system|popen|exec|spawn)|\bpty\b|shell\s*="
)


# Programs that may redirect the shell's own output, or run text as code now
# or later: a heredoc body on a line running one may be a script, not text.
_RUNS_TEXT = frozenset({"exec", "eval", "trap", *_SOURCES, *SHELLS, "fish"})


def _heredocs_may_be_text(root: Node) -> bool:
    """Whether a quoted heredoc body on the line may count as text: no command
    on it runs, behind any runner, a program in ``_RUNS_TEXT`` or another
    language, and every word on the line is literal (``literal_line``).
    """
    for command in walk(root):
        if command.type != "command":
            continue
        chain = program_chain(command)
        if chain is None or any(
            program in _RUNS_TEXT or INTERPRETER.fullmatch(program) for program in chain
        ):
            return False
    return literal_line(root)


def _plain_heredocs(command: Node) -> list[Node] | None:
    """The bodies of the quoted heredocs ``command`` reads; ``None`` when one
    is followed on its line by more of it (``| bash``, ``&& sh f``), which the
    grammar nests in the redirect before the body.
    """
    redirects = stdin_heredocs(command)
    if any(
        child.type not in _PLAIN_HEREDOC_PARTS
        for heredoc in redirects
        for child in heredoc.named_children
    ):
        return None
    return [
        body
        for heredoc in redirects
        if literal_heredoc(heredoc) and (body := heredoc_body(heredoc)) is not None
    ]


def _enclosing_write(command: Node) -> bool:
    """Whether a statement around ``command`` (a group, subshell, loop or
    list) sends its output to a file, beyond ``command``'s own redirects.
    """
    own = {redirect.id for redirect in statement_redirects(command)}
    node = command
    while (node := node.parent) is not None:
        if node.type == "redirected_statement" and any(
            redirect.type == "file_redirect"
            and redirect.id not in own
            and not opens_for_reading(redirect)
            and _writes_stdout_to_file(redirect)
            for redirect in node.children_by_field_name("redirect")
        ):
            return True
    return False


def _write_redirects(command: Node) -> list[Node]:
    """The file redirects that write ``command``'s output, including those the
    grammar nests in a heredoc redirect.
    """
    return [
        node
        for redirect in statement_redirects(command)
        for node in walk(redirect)
        if node.type == "file_redirect" and not opens_for_reading(node)
    ]


def _body(node: Node) -> Node:
    body = (
        node.child_by_field_name("body")
        if node.type == "redirected_statement"
        else None
    )
    return node if body is None else body


def _acts_on(body: Node, end: int, command: Node) -> bool:
    """Whether a redirect or pipe at ``end`` after ``body`` acts on ``command``:
    the grammar may hang it on a whole list or pipeline (``a && b 2>x | c``),
    but the shell applies it only to the last command before it.
    """
    chain = {"list", "pipeline", "negated_command"}
    if body.type not in chain:
        return True
    commands = [
        node for node in walk(body) if node.type == "command" and node.end_byte <= end
    ]
    if not commands:
        return True
    unit = max(commands, key=lambda node: node.end_byte)
    while (parent := unit.parent) is not None and parent.type not in chain:
        unit = parent
    return unit.start_byte <= command.start_byte and command.end_byte <= unit.end_byte


def _moves_stdout(redirect: Node) -> bool:
    if redirect.type != "file_redirect":
        return True
    if opens_for_reading(redirect):
        return False
    descriptor = next(
        (child for child in redirect.children if child.type == "file_descriptor"), None
    )
    return descriptor is None or node_text(descriptor) == "1"


def _writes_stdout_to_file(redirect: Node) -> bool:
    descriptor = next(
        (child for child in redirect.children if child.type == "file_descriptor"), None
    )
    if descriptor is not None and node_text(descriptor) != "1":
        return False
    target = redirect_target(redirect)
    return target is None or node_text(target) != "/dev/null"


def _unplaced_git(command: Node, arguments: list[Node]) -> list[str] | None:
    """The words git is given when this reader cannot tell what it runs on:
    by a path, escaped, under a wrapper, with a variable set for it, or with
    an argument the shell expands; ``None`` otherwise.
    """
    name = command.child_by_field_name("name")
    if name is None:
        return None
    words = [_word(word) for word in arguments]
    tokens = [_UNKNOWN if word is None else word for word in words]
    if _command_name(node_text(name)) == "git":
        plain = node_text(name) == "git" and None not in words
        return None if plain and not _assigns(command) else tokens
    if _command_name(node_text(name)) not in _WRAPPERS:
        return None
    start = next(
        (index for index, token in enumerate(tokens) if _command_name(token) == "git"),
        None,
    )
    return None if start is None else tokens[start + 1 :]


def _assigns(command: Node) -> bool:
    return any(child.type == "variable_assignment" for child in command.children)


def _command_name(text: str) -> str:
    return text.lstrip("\\").strip("'\"").rsplit("/", 1)[-1]


def _program(command: Node) -> str | None:
    name_node = command.child_by_field_name("name")
    if name_node is None or not name_node.named_children:
        return None
    name = plain_text(name_node.named_children[0])
    return None if name is None or "/" in name else name


def _word(word: Node, variables: dict[str, str] | None = None) -> str | None:
    """A word's text when no expansion but ``$HOME`` or one of ``variables``
    can change it.
    """
    match word.type:
        case "word" | "number":
            return node_text(word)
        case "raw_string":
            return node_text(word)[1:-1]
        case "simple_expansion" | "expansion":
            text = node_text(word)
            if text in {"$HOME", "${HOME}"}:
                return text
            name = _expanded_name(word)
            return None if name is None else (variables or {}).get(name)
        case "string" | "concatenation":
            parts = [
                node_text(child)
                if child.type == "string_content"
                else _word(child, variables)
                for child in word.named_children
            ]
            return None if None in parts else "".join(p for p in parts if p)
    return None


def _expanded_name(word: Node) -> str | None:
    """The variable ``$NAME`` or ``${NAME}`` expands, with nothing else."""
    text = node_text(word)
    name = text[2:-1] if text.startswith("${") and text.endswith("}") else text[1:]
    return name if re.fullmatch(r"[A-Za-z_]\w*", name) else None


class _PathVariable(NamedTuple):
    value: str
    assignment: Node
    uses: list[Node]


def _path_variables(nodes: list[Node]) -> dict[str, _PathVariable]:
    """Variables a line sets once, on their own, to a literal path, and later
    only expands: each use stands for the path.
    """
    found: dict[str, _PathVariable] = {}
    for node in nodes:
        name = node.child_by_field_name("name")
        value = node.child_by_field_name("value")
        if (
            node.type != "variable_assignment"
            or node.parent is None
            or node.parent.type not in {"program", "list"}
            or name is None
            or value is None
        ):
            continue
        path = _word(value)
        if path is None or _names_a_credential_store(path):
            continue
        uses = [
            use
            for use in nodes
            if use.type in {"simple_expansion", "expansion"}
            and _expanded_name(use) == node_text(name)
        ]
        root = nodes[0]
        mentions = len(re.findall(rf"\b{node_text(name)}\b", node_text(root)))
        if (
            uses
            and mentions == 1 + len(uses)
            and all(use.start_byte >= node.end_byte for use in uses)
        ):
            found[node_text(name)] = _PathVariable(path, node, uses)
    return found


def _reveals_environment(root: Node) -> bool:
    """Whether a line traces what it runs, or prints its variables, so what
    it sources shows: in its own commands, the commands they are given, or
    literal shell code they run. A program whose name cannot be read counts.
    """
    if _ENVIRONMENT_FILE.search(node_text(root)):
        return True
    for node in walk(root):
        if node.type == "declaration_command" and node.children:
            words = [_word(child) or "" for child in node.children[1:]]
            if _reveals(node_text(node.children[0]), words):
                return True
        name = node.child_by_field_name("name")
        if node.type != "command" or name is None:
            continue
        if any(char in node_text(name) for char in "$`"):
            return True
        arguments = command_arguments(node)
        tokens = [_word(argument) or "" for argument in arguments]
        program, unwrapped = _unwrapped(_command_name(node_text(name)), tokens)
        if (
            _reveals(program, unwrapped)
            or _runs_a_revealer(tokens)
            or any(_ENVIRONMENT_CODE.search(node_text(word)) for word in arguments)
        ):
            return True
        if any(
            _reveals_environment(bash_parser().parse(code.encode("utf-8")).root_node)
            for code in _shell_code(node, program, arguments)
        ):
            return True
    return False


def _shows_variables(root: Node, after: int) -> bool:
    nodes = walk(root)
    assigned = {
        node_text(name)
        for node in nodes
        if node.type == "variable_assignment"
        and (name := node.child_by_field_name("name")) is not None
        and (value := node.child_by_field_name("value")) is not None
        and _word(value) is not None
    }
    for node in nodes:
        if node.start_byte < after and node.end_byte <= after:
            continue
        if node.type in {"simple_expansion", "expansion"} and (
            node.start_byte >= after
        ):
            name = _expanded_name(node)
            if name is None or name not in {"HOME", *assigned}:
                return True
        if node.type == "command" and _runs_code_or_lists(node, after):
            return True
    return False


def _runs_code_or_lists(command: Node, after: int) -> bool:
    """Whether a command, in its words from ``after`` on, runs inline code
    (an interpreter's ``-c``/``-e`` code, an awk program, ``eval``, a heredoc
    to an interpreter) or a command that lists variables.
    """
    name = command.child_by_field_name("name")
    words = [
        word
        for word in (*([name] if name is not None else []), *command_arguments(command))
        if word.start_byte >= after
    ]
    tokens = [_command_name(_word(word) or node_text(word)) for word in words]
    for index, token in enumerate(tokens):
        rest = [_word(word) or "" for word in words[index + 1 :]]
        if token in _LISTERS or (token == "ps" and any("e" in t for t in rest[:1])):
            return True
        if token == "eval" or _AWK.fullmatch(token):
            return True
        if _CODE_RUNNER.fullmatch(token) and (
            any(_CODE_OPTION.fullmatch(t) for t in rest) or _fed_a_heredoc(command)
        ):
            return True
    return False


def _fed_a_heredoc(command: Node) -> bool:
    """Whether a heredoc reaches the command's stdin; the grammar may hang it
    on the list the command ends (``a && python3 - <<EOF``).
    """
    node = command
    while (parent := node.parent) is not None and parent.type in {
        "list",
        "pipeline",
        "redirected_statement",
    }:
        if parent.type == "redirected_statement" and any(
            redirect.type == "heredoc_redirect"
            for redirect in parent.children_by_field_name("redirect")
        ):
            return True
        node = parent
    return False


def _runs_a_revealer(tokens: list[str]) -> bool:
    """Whether a command's words name a command that prints the environment
    (``docker run img env``, ``npm run env``).
    """
    return any(
        _command_name(token) in _REVEALERS
        and _reveals(_command_name(token), tokens[index + 1 :])
        for index, token in enumerate(tokens)
    )


def _unwrapped(program: str, tokens: list[str]) -> tuple[str, list[str]]:
    """The command a wrapper such as ``sudo`` runs, and its words."""
    while program in _WRAPPERS:
        rest = [
            token for token in tokens if not token.startswith("-") and "=" not in token
        ]
        if not rest:
            break
        start = tokens.index(rest[0])
        program, tokens = _command_name(rest[0]), tokens[start + 1 :]
    return program, tokens


def _reveals(program: str, tokens: list[str]) -> bool:
    options = [token for token in tokens if token[:1] == "-"]
    names = [token for token in tokens if token[:1] not in {"-", "+"}]
    return (
        program == "printenv"
        or (program == "env" and not names)
        or (program == "export" and (not names or "-p" in options))
        or (
            program in _DECLARATIONS
            and (not names or any("p" in option[1:] for option in options))
        )
        or (program == "set" and (not tokens or _traces(tokens)))
        or (program == "shopt" and _shopt_traces(tokens))
        or (program in SHELLS and (_traces(tokens) or "--verbose" in tokens))
    )


def _shopt_traces(tokens: list[str]) -> bool:
    options = "".join(token[1:] for token in tokens if token[:1] == "-")
    return (
        "s" in options
        and "o" in options
        and any(token in _TRACE_OPTIONS for token in tokens)
    )


def _traces(tokens: list[str]) -> bool:
    """Whether shell options turn on tracing or verbose output."""
    for index, token in enumerate(tokens):
        if token == "-o" and tokens[index + 1 : index + 2] in (["xtrace"], ["verbose"]):
            return True
        if token[:1] not in {"-", "+"} or token == "--":
            return False
        if _TRACE_CLUSTER.fullmatch(token):
            return True
    return False


def _shell_code(command: Node, program: str, arguments: list[Node]) -> list[str]:
    """Literal shell code a command runs: a shell's ``-c`` code or stdin
    heredoc, or what ``eval`` is given.
    """
    if program == "eval":
        words = [_literal(word) for word in arguments]
        return [] if None in words else [" ".join(w for w in words if w is not None)]
    if program not in SHELLS:
        return []
    run = shell_run(arguments)
    if run.code is not None:
        code = _literal(run.code)
        return [] if code is None else [code]
    if run.script is not None:
        return []
    return [
        node_text(body)
        for heredoc in stdin_heredocs(command)
        if (body := heredoc_body(heredoc)) is not None and literal_heredoc(heredoc)
    ]


_AWKS = frozenset({"awk", "gawk", "mawk", "nawk"})


def _script_positions(command: Node, arguments: list[Node]) -> set[int]:
    """Where a reader's script, pattern or option values are among its
    arguments: all but the files its own parser finds last. None when the
    parser is unsure.
    """
    name = command.child_by_field_name("name")
    if name is None:
        return set()
    tokens = [_word(argument) or "" for argument in arguments]
    program, words = _unwrapped(_command_name(node_text(name)), tokens)
    files = _file_count(program, words)
    return set() if files is None else set(range(len(tokens) - max(files, 0)))


def _file_count(program: str, tokens: list[str]) -> int | None:
    """How many of a reader's last words are files, by its own parser."""
    if program in _GREPS:
        return _grep_file_count("rg" if program == "rg" else "grep", tokens)
    if program == "sed":
        sed = _sed_read(tokens)
        return None if sed is None else len(sed[2])
    if program == "jq":
        operands = _jq_operands(tokens)
        return None if not operands else len(operands) - 1
    if program in _AWKS:
        return _awk_file_count(tokens)
    return None


# Short options of a search that take a value, beyond those it may run with.
_GREP_POSITION_VALUES = {
    "grep": _GREP_VALUE_FLAGS["grep"] | {"f"},
    "rg": _GREP_VALUE_FLAGS["rg"] | set("fjMrE"),
}


def _grep_file_count(program: str, tokens: list[str]) -> int | None:
    """How many of a search's last words are files, whatever its flags print;
    ``None`` for a long option it does not know.
    """
    values = _GREP_POSITION_VALUES[program]
    patterns = False
    operands: list[str] = []
    rest = iter(tokens)
    for token in rest:
        if operands or token == "-" or not token.startswith("-"):
            operands.append(token)
        elif token == "--":
            operands.extend(rest)
        elif token.startswith("--"):
            name, has_value, _ = token[2:].partition("=")
            if name not in _GREP_LONG_FLAGS | _GREP_LONG_VALUES | {"file"}:
                return None
            if name in _GREP_LONG_VALUES | {"file"} and not has_value:
                next(rest, None)
            patterns = patterns or name in {"regexp", "file"}
        else:
            for name, value in _short_options(token, frozenset(values)):
                if name in values and value is None:
                    next(rest, None)
                patterns = patterns or name in {"e", "f"}
    return len(operands) - (0 if patterns else 1)


def _awk_file_count(tokens: list[str]) -> int | None:
    """How many of an ``awk``'s last words are files: those after its program;
    ``None`` when an option gives the program, or is unknown.
    """
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            return max(len(tokens) - index - 2, 0)
        if not token.startswith("-") or token == "-":
            return len(tokens) - index - 1
        if token in {"-F", "-v"}:
            index += 1
        elif not token.startswith(("-F", "-v")):
            return None
        index += 1
    return 0


def _reads(command: Node) -> bool:
    """Whether a command, or the one a wrapper runs, prints files it is given."""
    name = command.child_by_field_name("name")
    if name is None:
        return False
    tokens = [_word(argument) or "" for argument in command_arguments(command)]
    program, _ = _unwrapped(_command_name(node_text(name)), tokens)
    return program in _READERS


def _read_targets(command: Node) -> list[Node]:
    return [
        target
        for redirect in statement_redirects(command)
        if redirect.type == "file_redirect"
        and opens_for_reading(redirect)
        and (target := redirect_target(redirect)) is not None
    ]


def _names_a_credential_store(text: str) -> bool:
    return any(_CREDENTIAL_STORE.search(form) for form in _forms(text))


_SHELL_STARTUP_OPTIONS = frozenset({"--rcfile", "--init-file"})
_SHELL_VALUE_OPTIONS = frozenset({"-o", "+o", "-O", "+O"}) | _SHELL_STARTUP_OPTIONS
# Programs in another language: a heredoc body on a line running one may
# be code, not text.
INTERPRETER = re.compile(r"(python|pypy)[\d.]*|node(js)?|deno|bun|ruby|perl|php")


class ShellRun(NamedTuple):
    """What a shell's arguments make it run."""

    code: Node | None
    """The ``-c`` code."""
    script: Node | None
    """The script file it runs; with no code either, it runs its stdin."""
    runs_startup_file: bool = False
    """Interactive, or given a startup file: it runs a file first."""


def shell_run(arguments: list[Node]) -> ShellRun:
    runs_code = reads_stdin = startup = takes_value = ended = False
    for word in arguments:
        token = _literal(word) or node_text(word)
        if takes_value:
            takes_value = False
        elif ended or not token.startswith(("-", "+")) or token == "-":
            if runs_code:
                return ShellRun(word, None, startup)
            script = None if reads_stdin or token == "-" else word
            return ShellRun(None, script, startup)
        else:
            ended = token == "--"
            takes_value = token in _SHELL_VALUE_OPTIONS
            startup = startup or token in _SHELL_STARTUP_OPTIONS
            if token[:1] == "-" and token[1:2] != "-":
                runs_code = runs_code or "c" in token[1:]
                reads_stdin = reads_stdin or "s" in token[1:]
                startup = startup or "i" in token[1:]
    return ShellRun(None, None, startup)


def _literal(word: Node) -> str | None:
    if word.type == "raw_string":
        return node_text(word)[1:-1]
    return plain_text(word)


def _only_writes(redirect: Node) -> bool:
    """Whether a redirect opens its target for writing only, so the command
    cannot print what it holds.
    """
    operators = {child.type for child in redirect.children if not child.is_named}
    return bool(operators) and operators <= _WRITE_OPERATORS


__all__ = ["file_read_secret_dump", "powershell_secret_dump", "shell_secret_dump"]
