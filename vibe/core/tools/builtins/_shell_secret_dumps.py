"""Whether a POSIX shell line prints or changes a file that often holds
secrets, or a file read or PowerShell line returns one whole: the closed-world
rule for the secret-print hold.

Covered files are shell startup files, git config (including worktree config),
``.git-credentials`` and ``.netrc``, Vibe's ``.env``, its logs and prompt
history in ``VIBE_HOME``, and the user's sensitive patterns (templates such as
``.env.example`` hold no secrets). A line that mentions one anywhere is held,
unless the whole line is literal (``literal_line``), read-allowlist shaped, and
every command mentioning a covered file names it only, selects bounded parts of
it (``grep``/``rg``/``git grep`` with an explicit alnum-requiring pattern,
``head``/``tail`` <= 50 lines, ``sed -n`` <= 50 lines or ``/re/p``, or flat
field-picking ``jq``), copies it safely as a lone command, or loads it via an
allowlisted ``source``/``.`` or lone ``--env-file`` command.

``.git-credentials`` and ``.netrc`` may only be named. Git prints credentials
without naming a file via credentialed remote URLs or whole-config listings.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
import fnmatch
import itertools
import math
from pathlib import Path, PurePath, PurePosixPath
import posixpath
import re
import shlex
from typing import Literal, NamedTuple

from tree_sitter import Node

from vibe.core.scratchpad import is_link_free_scratchpad_path
from vibe.core.tools.builtins._shell_command_policy import (
    GIT_INCLUDE_SECTIONS,
    ONLY_READING_COMMANDS_POSIX,
    git_config_location,
    git_reads_only,
    read_git_config,
    reads_only,
)
from vibe.core.tools.builtins._shell_literal_words import (
    decoded_word,
    literal_line,
    parsed_line,
    program_chain,
)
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
from vibe.core.tools.builtins._shell_read_allowlist import (
    ALLOWLIST_SHAPES,
    command_reads_only,
    harmless_redirect,
    line_structure,
    program_words,
    shell_line_writes_nothing,
)
from vibe.core.tools.secret_files import SECRET_FILE_SUFFIXES, suffix_names
from vibe.core.tools.utils import matches_sensitive_pattern
from vibe.core.utils.bash_parser import bash_parser, walk
from vibe.utils.vibe_home import get_vibe_home

_NAMING_ONLY = frozenset({(".git-credentials",), (".netrc",)})
_SECRET_SUFFIXES = (*SECRET_FILE_SUFFIXES, (".vibe", "logs"), (".vibe", "vibehistory"))
_SECRET_FILE = suffix_names(s for s in _SECRET_SUFFIXES if s not in _NAMING_ONLY)
_CREDENTIAL_STORE = suffix_names(sorted(_NAMING_ONLY))
_TEMPLATE_SUFFIX = re.compile(r"\.(?:example|sample|template|dist)$", re.IGNORECASE)
_CD_INTO_SECRET_DIRECTORY = re.compile(
    r"\b(?:cd|pushd)(?:\s+-\S*)*\s+[^\s;&|]*(?<![\w.-])"
    r"(?:\.git(?:/worktrees/[^\s;&|/]+)?|\.config(?:/git)?|\.vibe|\.claude|\.codex)/?"
    r"(?=[\s;&|)]|$)",
    re.IGNORECASE,
)
_SECRET_BASENAME = re.compile(
    r"(?<![\w./-])(?:\./)?(?:git/config|worktrees/[^/\s'\"]+/config\.worktree|"
    r"config(?:\.worktree)?|\.env|vibehistory|logs|\.credentials\.json|auth\.json)(?![\w.-])",
    re.IGNORECASE,
)
_SECRET_BASENAME_SUFFIXES = (
    ("config",),
    ("config.worktree",),
    (".env",),
    ("vibehistory",),
    ("logs",),
    ("git", "config"),
    ("worktrees", "*", "config.worktree"),
    (".credentials.json",),
    ("auth.json",),
)
_SECRET_DIRECTORY = re.compile(
    r"(?:^|/)(?:\.git(?:/worktrees(?:/[^/\s'\"]+)?)?|\.config(?:/git)?|\.vibe(?:/logs(?:/.*)?)?|\.claude|\.codex)$",
    re.IGNORECASE,
)
_SECRET_CD_SUBTREE = re.compile(
    r"(?:^|/)(?:\.git(?:/.*)?|\.config(?:/.*)?|\.vibe(?:/(?!worktrees(?:/|$)).*)?|\.claude(?:/.*)?|\.codex(?:/.*)?)$",
    re.IGNORECASE,
)
_VIBE_HOME_PREFIX = re.compile(r"^(?:\$VIBE_HOME\b|\$\{VIBE_HOME\})")
# A word naming a file in a session's scratchpad, bare or in one pair of
# quotes, and what it is judged as: a folder that holds only the agent's files.
_SCRATCHPAD_WORD = re.compile(
    r"(?<![^\s;&|()<>=])(['\"]?)((?:~/|/)[\w.@%+/-]*/scratchpad(?:/[\w.@%+-]*)*)\1"
    r"(?![^\s;&|()<>])"
)
_SCRATCHPAD_SESSION = re.compile(r"(?P<id>[\w-][\w.-]*)/scratchpad(?P<rest>(?:/.*)?)")
_SCRATCHPAD_STANDIN = "/session-scratchpad"
# A word naming an absolute or home path, bare or in one pair of quotes.
_PATH_WORD = re.compile(
    r"(?<![^\s;&|()<>=])(['\"]?)((?:~/|/)[\w.@%+/-]*)\1(?![^\s;&|()<>])"
)
_TOOL_RESULTS_STANDIN = "/session-tool-results"
# What may take a line out of a scratchpad: a ``..`` in any spelling, a glob,
# brace, expansion or escape, or a variable that moves ``~`` or ``cd``.
_LEAVES_SCRATCHPAD = re.compile(
    r"\.\.|[*?\[{$`\\]|\b(?:HOME|CDPATH|OLDPWD|VIBE_HOME)\b"
)
# What may take a line's words out of a scratchpad they name: a link made
# with ``ln``, a ``cd``, ``pushd`` or ``popd``, ``xargs`` splitting a word into
# others, or a second command, which may make a link the first one then reads
# through (``git clone`` or ``tar x`` into the scratchpad, then a read in it).
# ``2>&1``, ``&>`` and ``>&`` are one command's redirections.
_MAY_LEAD_OUT = re.compile(
    r"(?<![\w.-])(?:ln|cd|pushd|popd|xargs)(?![\w.-])|[;\n\r`|]|\$\(|[<>]\(|(?<!>)&(?!>)"
)
_PATH_DELIMITERS = frozenset(" \t\n'\"`()<>|&;=,\\[]")
_GLOB_FILLER = re.compile(r"[*?]")
_SOMEWHERE = "/unknown"
_DRIVE = re.compile(r"[A-Za-z]:[\\/]")
_HOME_PREFIX = re.compile(rf"^(?:~|{HOME_EXPANSION.pattern})")
_DRIVE_WORD = re.compile(r"(?<![\w.$-])[A-Za-z]:[\\/][^\s'\"`()<>|&;,]*")
_PATH_SPLIT = re.compile(r"[\s'\"`()<>|&;=,:\\]+")
_BRACES = re.compile(
    r"\{([^{}]*,[^{}]*|(?:[\x21-\x7a\x7c\x7e]\.\.[\x21-\x7a\x7c\x7e]|-?\d+\.\.-?\d+)(?:\.\.-?\d+)?)\}"
)
_MAX_BRACE_FORMS = 64
_MAX_UNICODE = 0x10FFFF
_ANSI_C_STRING = re.compile(r"\$'((?:\\.|[^'\\])*)'")
_ANSI_C_ESCAPE = re.compile(
    r"\\(?:x([0-9A-Fa-f]{1,2})|u([0-9A-Fa-f]{1,4})|U([0-9A-Fa-f]{1,8})|([0-7]{1,3})|(.))"
)
_ANSI_C_SIMPLE = dict(zip("abefnrtv\\'\"E", "\a\b\x1b\f\n\r\t\v\\'\"\x1b", strict=True))

_WRITE_OPERATORS = frozenset("> >> >| &> &>>".split())
_SUBSTITUTIONS = frozenset({"command_substitution", "process_substitution"})
_WRITE_ONLY = frozenset("chmod chown rm tee touch truncate unlink".split())
_MASK_COMMAND = b"ls"
_RUNS_CODE = SHELLS | {"eval", "fish"}
_SOURCES = frozenset({"source", "."})
_DISALLOWED_OTHER = _RUNS_CODE | {"exec", "trap", *_SOURCES}
_INTERPRETER = re.compile(r"(python|pypy)[\d.]*|node(js)?|deno|bun|ruby|perl|php")

_NAMING = frozenset(
    "[ basename cd cksum dirname du file find ls md5sum readlink realpath "
    "sha1sum sha224sum sha256sum sha384sum sha512sum shasum stat test wc".split()
)
_TEST_SHAPES = frozenset(
    "test_command unary_expression test_operator [ ] [[ ]] ~".split()
)
_FILE_TEST_OPERATORS = frozenset(
    "-a -b -c -d -e -f -g -G -h -k -L -N -O -p -r -s -S -u -w -x".split()
)
_READS_CONTENT = {
    "du": re.compile(r"--(?:files0-from|exclude-from)\b|-[A-Za-z]*X"),
    "file": re.compile(r"--(?:files-from|magic-file)\b|-[A-Za-z]*[fm]"),
    "wc": re.compile(r"--files0-from\b"),
    "find": re.compile(
        r"-(?!(?:i?name|i?path|i?wholename|i?regex|type|x?type|maxdepth|mindepth"
        r"|print0?|not|o|a|or|and|prune|empty|size|[acm]time|[acm]min|depth|xdev|mount)$)"
    ),
    **dict.fromkeys(
        "cksum md5sum sha1sum sha224sum sha256sum sha384sum sha512sum shasum".split(),
        re.compile(r"--check\b|-[A-Za-z]*c"),
    ),
}

_COPIES = frozenset("cp install ln mv".split())
_TERMINAL = re.compile(
    r"-|/dev/(?:stdout|stderr|console|tty\w*|pts(?:/.*)?|fd(?:/.*)?)|/proc/[^/]+/fd(?:/.*)?"
)

_ENV_FILE_OPTIONS = frozenset({"--env-file", "--env-files"})
_ENV_FILE_PROGRAMS = frozenset("bun deno docker docker-compose node podman uv".split())
_ENV_PKG_FORBIDDEN = frozenset(
    "dlx env exec explore node printenv x -exec --exec".split()
)
_ENV_PKG_SHELL = re.compile(
    r"(?:^|/|=)(?:env|printenv|sh|bash|zsh|dash|ash|ksh|fish|node|python[\d.]*)$"
)
_DOCKER_RUN_BOOL = frozenset("--detach --init --read-only --rm --tty -d -t".split())
_DOCKER_RUN_VAL = frozenset(
    "--hostname --label --mount --name --net --network --platform --publish "
    "--pull --restart --user --volume --workdir -h -l -u -v -w".split()
)
_UV_RUN_BOOL = frozenset(
    "--active --all-extras --frozen --isolated --locked --no-active --no-dev "
    "--no-project --no-sync --offline --quiet --verbose -q -v".split()
)
_CODE_OPTION_LONG = re.compile(
    r"--(?:eval|experimental-loader|import|loader|preload|print|require|test-reporter)(?:=.*)?",
    re.DOTALL,
)
_CODE_OPTION_SHORT = re.compile(r"-[A-Za-z]*[cEempr]")
_ENV_BAD_PATH = re.compile(r"/proc(?![\w.-])|/dev/(?:stdin|fd\b)|data:", re.IGNORECASE)

_JQ_STRING = r'"(?:[^"\\]|\\[^(])*"'
_JQ_KEY = rf"\.(?:[A-Za-z_]\w*|{_JQ_STRING})"
_JQ_INDEX = rf"\[\s*(?:{_JQ_STRING}|-?\d+|-?\d+\s*:\s*-?\d+|:\s*-?\d+)\s*\]"
_JQ_NUM_INDEX = re.compile(r"\[\s*-?\d+\s*\]")
_JQ_SLICE = re.compile(r"\[\s*(-?\d*)\s*:\s*(-?\d*)\s*\]")
_JQ_BOUNDED = re.compile(r"\[\s*(?:-?\d+|-?\d+\s*:\s*-?\d*|:\s*-?\d+)\s*\]")
_JQ_EACH_RE = re.compile(r"\[\s*(?::\s*)?\]")
_JQ_NAMED_KEY = re.compile(rf"{_JQ_KEY}|\[\s*{_JQ_STRING}\s*\]")
_JQ_SEGMENT = re.compile(rf"{_JQ_KEY}|{_JQ_INDEX}|\[\s*(?::\s*)?\]")
_JQ_PATH = (
    rf"(?:{_JQ_KEY}|\.{_JQ_INDEX}|\.\[\s*(?::\s*)?\])\??"
    rf"(?:(?:{_JQ_KEY}|\.?{_JQ_INDEX}|\.?\[\s*(?::\s*)?\])\??)*"
)
_JQ_IDENT = r"[A-Za-z_]\w*"
_JQ_SELECT = re.compile(
    rf"select\(\s*({_JQ_PATH})\s*(?:==|!=|<=|>=|<|>)\s*(?:{_JQ_STRING}|-?\d+(?:\.\d+)?|true|false|null|({_JQ_PATH}))\s*\)"
)
_JQ_FORMAT = re.compile(
    rf"@(?:tsv|csv|text)|tostring|ascii_downcase|ascii_upcase|[lr]trimstr\(\s*{_JQ_STRING}\s*\)"
)

_GREPS = frozenset("grep egrep fgrep rg".split())
_MAX_LINES = 50
_MAX_CONTEXT = 10
_GREP_FLAGS = {
    "grep": frozenset("abcEFGhHiIlLnoPqrRsTUwxyZ"),
    "rg": frozenset("cFhHilLnNoPqsSuwx"),
}
_GREP_VALUE_FLAGS = {"grep": frozenset("eABCmdD"), "rg": frozenset("eABCmgtT")}
_GREP_LONG_FLAGS = frozenset(
    "basic-regexp count dereference-recursive extended-regexp "
    "files-with-matches files-without-match fixed-strings hidden ignore-case "
    "line-number line-regexp no-filename no-heading no-messages only-matching "
    "perl-regexp quiet recursive silent smart-case with-filename word-regexp".split()
)
_GREP_LONG_VALUES = frozenset(
    "after-context before-context context exclude exclude-dir glob include max-count regexp type".split()
)
_GREP_CONTEXT = frozenset("A B C after-context before-context context".split())
_GREP_NAMING = frozenset(
    "c H l L count files-with-matches files-without-match with-filename".split()
)
_GREP_RECURSIVE = frozenset("r R recursive dereference-recursive".split())

_LINE_COUNT = re.compile(r"\d+")
_SED_CLUSTER = re.compile(r"-([nEr]*)(?:(e)(.*))?", re.DOTALL)
_SED_LINE = re.compile(r"(\d+)p")
_SED_RANGE = re.compile(r"(\d+),(\d+)p")
_SED_MATCH = re.compile(r"/((?:\\.|[^/\\])+)/p")
_REGEX_ALTERNATIVE = re.compile(r"\\?\|")
_POSIX_CLASS = re.compile(r"\[:[A-Za-z]+:\]|\[=(?:\]|[^\]]+)=\]|\[\.(?:\]|[^\]]+)\.\]")
_REGEX_MULTI_ESCAPE = re.compile(r"\\(?:c|E|g|k|p|P|Q|x|u|U|[0-9])")
_OPTIONAL_GROUP = re.compile(r"\)(?:[?*]|\{0)")

_NAME_STAGE_VALUES = {
    k: frozenset(v)
    for k, v in (
        pair.split(":")
        for pair in "cat: cut:bcdf head:cn sort:koStT tail:cn tr: uniq:fs wc:".split()
    )
}
_TR_SETS = 2
_PLAIN_HEREDOC_PARTS = frozenset(
    "file_redirect heredoc_body heredoc_end heredoc_start word".split()
)
_BRACE_DATA_PROGRAMS = frozenset("egrep fgrep gh grep jq rg".split())
_CAT_HEREDOC_SAFE_OTHERS = frozenset(
    "cd mkdir ls stat wc echo head tail grep rg cat true false :".split()
)

_GIT_GLOBAL_VALUES = frozenset(
    "-C -c --attr-source --config-env --git-dir --work-tree --namespace".split()
)
_COMMAND_LINE_URL_KEY = re.compile(
    r"include\.path|includeif\..*\.path|url\..*\.(push)?insteadof|remote\..*\.(push)?url",
    re.IGNORECASE | re.DOTALL,
)
_GIT_GLOBAL_FLAGS = frozenset("--no-optional-locks --no-pager --paginate -P -p".split())
_GIT_CONFIG_WRITES: frozenset[str] = frozenset(
    "--add --edit --remove-section --rename-section --replace-all --unset "
    "--unset-all -e edit remove-section rename-section set unset".split()
)
_GIT_CONFIG_FLAGS = frozenset(
    "--all --bool --bool-or-int --global --includes --int --local --name-only "
    "--no-includes --null --path --show-origin --show-names --show-scope --system --worktree -z".split()
)
_GIT_CONFIG_VALUES = frozenset("--default --file --type -f".split())
ConfigRead = Literal["list", "get", "regexp"]
_GIT_CONFIG_ACTIONS: dict[str, ConfigRead] = {
    "--get": "get",
    "--get-all": "get",
    "--get-regexp": "regexp",
    "--list": "list",
    "-l": "list",
}
_REMOTE_KEYS = (
    "remote.origin.url",
    "remote.origin.pushurl",
    "url.https://h/.insteadof",
)
_UNKNOWN = "\0"
_REMOTE_PRINTS = frozenset({"-v", "--verbose", "get-url", "show", _UNKNOWN})
_REMOTE_WRITES = frozenset(
    "add prune remove rename rm set-branches set-head set-url update".split()
)
_WRAPPERS = frozenset(
    "builtin command env exec nice nocorrect noglob nohup setsid stdbuf sudo time timeout xargs".split()
)
_GIT_PLACE = re.compile(r"GIT_\w*|HOME|XDG_CONFIG_HOME")
_URL_KEY_WORD = re.compile(r"url|insteadof", re.IGNORECASE)
_REMOTE_KEY = re.compile(
    r"remote\..+\.(?:push)?url|url\..+\.(?:push)?insteadof", re.IGNORECASE
)
_URL_CREDENTIALS = re.compile(r"https?://[^/@\s\"]+@", re.IGNORECASE)

_POWERSHELL_HOME = re.compile(
    r"\$\{env:(?:HOME|USERPROFILE)\}|\$env:(?:HOME|USERPROFILE)\b|\$HOME\b",
    re.IGNORECASE,
)
_POWERSHELL_VIBE_HOME = re.compile(
    r"\$\{env:VIBE_HOME\}|\$env:VIBE_HOME\b", re.IGNORECASE
)
_POWERSHELL_WORDS = re.compile(r"[\s'\"`;|(),]+")
_KEY_AND_VALUE = 2
_REMOTE_KEY_NAME = re.compile(r"remote\.|url\.|insteadof|pushurl", re.IGNORECASE)
_SECRET_KEY_NAME = re.compile(
    r"credential|password|token|http\..*extraheader", re.IGNORECASE
)


def shell_secret_dump(
    command: str,
    *,
    cwd: Path | None,
    home: Path | None = None,
    sensitive_patterns: Sequence[str] = (),
    tool_results: Path | None = None,
) -> str | None:
    """What ``command`` prints or changes that often holds secrets, as a phrase
    for the user; ``None`` when it mentions no covered file or only in the
    closed-world shapes, and prints no git credentials. A line that only
    reads a file in ``tool_results``, where this session's tool outputs are
    saved, reads the agent's own file, not Vibe's logs.
    """
    home = home or Path.home()
    sensitive = _Sensitive(tuple(sensitive_patterns), cwd, home, get_vibe_home())
    command = _without_tool_results_reads(command, tool_results, home)
    command = _without_scratchpad_words(command, sensitive.vibe_home, home)
    if not _skips_the_scan(command, sensitive, cwd=cwd):
        found = _line_mention(command, sensitive)
        if found is not None:
            return _phrase(command, found, sensitive, cwd=cwd, home=home)
    return _git_print(command, cwd, home)


def file_read_secret_dump(
    path: str,
    *,
    limit: object,
    resolved: Path | None,
    sensitive_patterns: Sequence[str] = (),
    tool_results: Path | None = None,
) -> str | None:
    """What a file read of ``path`` returns whole that often holds secrets."""
    given, opened = path.replace("\\", "/"), (resolved.as_posix() if resolved else None)
    if (
        isinstance(limit, int)
        and not isinstance(limit, bool)
        and 0 < limit <= _MAX_LINES
        and not any(_CREDENTIAL_STORE.search(s) for s in (given, opened or ""))
    ):
        return None
    vibe_home = get_vibe_home()
    placed = (
        path if path.startswith("/") or _DRIVE.match(path) else f"{_SOMEWHERE}/{path}"
    )
    for spelling, full, label in (
        (given, placed, path),
        *([(opened, str(resolved), f"{path} ({resolved})")] if opened else []),
    ):
        if standin := _scratchpad_standin(
            spelling, vibe_home, Path.home()
        ) or _tool_results_standin(spelling, tool_results, Path.home()):
            spelling = full = standin
        if (
            _SECRET_FILE.search(spelling)
            or _CREDENTIAL_STORE.search(spelling)
            or _in_vibe_secrets(spelling, vibe_home)
            or matches_sensitive_pattern(full, _patterns_for(full, sensitive_patterns))
        ):
            return _dump_phrase(label, read=True)
    return None


def powershell_secret_dump(
    command: str,
    *,
    cwd: Path | None,
    home: Path | None = None,
    sensitive_patterns: Sequence[str] = (),
) -> str | None:
    """What a PowerShell ``command`` may print whole that often holds secrets."""
    sensitive = _Sensitive(
        tuple(sensitive_patterns), cwd, home or Path.home(), get_vibe_home()
    )
    text = _POWERSHELL_HOME.sub(
        "~", _POWERSHELL_VIBE_HOME.sub("$VIBE_HOME", command)
    ).replace("\\", "/")
    words = [w for w in _POWERSHELL_WORDS.split(text) if w]
    for w in words:
        if _SECRET_FILE.search(w) or _CREDENTIAL_STORE.search(w) or sensitive.covers(w):
            return _dump_phrase(w)
    for idx, w in enumerate(words):
        if _command_name(w) != "git":
            continue
        vals, sub, args = iter(words[idx + 1 :]), None, []
        for tok in vals:
            if tok in "-c -C --attr-source --git-dir --work-tree --namespace".split():
                next(vals, None)
            elif not tok.startswith("-"):
                sub, args = tok.lower(), list(vals)
                break
        if sub == "config":
            return _powershell_config_print(args)
        rest = {a.lower() for a in args}
        if (
            sub == "remote" and bool(rest & set("-v --verbose get-url show".split()))
        ) or (sub == "ls-remote" and "--get-url" in rest):
            return "prints a git remote URL with the credentials in it"
    return None


def _powershell_config_print(arguments: list[str]) -> str | None:
    whole = "prints all of your git config, which often holds API keys"
    subcmds = "get list set unset rename-section remove-section edit".split()
    flags = "--get --get-all --global --local --system --worktree --bool --int --path".split()
    operands, writes, values = [], False, iter(arguments)
    for word in values:
        low, opt = word.lower(), word.lower().partition("=")[0]
        if low in subcmds and not operands:
            if low == "list":
                return whole
            writes = writes or low != "get"
        elif opt in "--file -f --type --blob".split():
            if "=" not in word:
                next(values, None)
        elif opt in "--unset --unset-all --add --replace-all".split():
            writes = True
        elif word.startswith("-"):
            if opt not in flags:
                return whole
        else:
            operands.append(word)
    if writes or len(operands) == _KEY_AND_VALUE:
        return None if operands else whole
    if len(operands) != 1:
        return whole
    if _REMOTE_KEY_NAME.search(operands[0]):
        return "prints a git remote URL with the credentials in it"
    return whole if _SECRET_KEY_NAME.search(operands[0]) else None


def _dump_phrase(file: str, *, write: bool = False, read: bool = False) -> str:
    cred = bool(_CREDENTIAL_STORE.search(file.replace("\\", "/")))
    if write:
        return f"changes {file}, which {'holds credentials' if cred else 'often holds API keys'}"
    verb = "reads" if read else "prints"
    return (
        f"{verb} lines of {file}, each of which is a credential"
        if cred
        else f"{verb} all of {file}, which often holds API keys"
    )


def _patterns_for(path: str, patterns: Sequence[str]) -> list[str]:
    if (template := _TEMPLATE_SUFFIX.search(path.rstrip("/"))) is None:
        return list(patterns)
    return [p for p in patterns if p.lower().endswith(template.group().lower())]


def _scratchpad_standin(path: str, vibe_home: PurePath, home: Path) -> str | None:
    """``path`` with its session scratchpad
    (``<VIBE_HOME>/logs/session/unified/<id>/scratchpad``, any session) written
    as ``_SCRATCHPAD_STANDIN``, when no link can take it elsewhere: the
    agent's own files, not Vibe's logs. ``None`` otherwise.
    """
    if _LEAVES_SCRATCHPAD.search(path) or _DRIVE.match(path):
        return None
    full = f"{home.as_posix().rstrip('/')}{path[1:]}" if path.startswith("~/") else path
    root = f"{vibe_home.as_posix().rstrip('/')}/logs/session/unified/"
    if not full.startswith(root) or not (
        match := _SCRATCHPAD_SESSION.fullmatch(full.removeprefix(root))
    ):
        return None
    scratchpad = Path(f"{root}{match['id']}/scratchpad")
    if not is_link_free_scratchpad_path(full, scratchpad_dir=scratchpad):
        return None
    return f"{_SCRATCHPAD_STANDIN}{match['rest']}"


def _tool_results_standin(
    path: str, tool_results: Path | None, home: Path
) -> str | None:
    """``path`` written as ``_TOOL_RESULTS_STANDIN`` when it is a file or
    folder below ``tool_results`` that no link takes elsewhere: a saved
    output, not Vibe's logs. ``None`` otherwise, also for ``tool_results``
    itself.
    """
    if tool_results is None or _LEAVES_SCRATCHPAD.search(path) or _DRIVE.match(path):
        return None
    full = Path(
        f"{home.as_posix().rstrip('/')}{path[1:]}" if path.startswith("~/") else path
    )
    if (
        not full.is_absolute()
        or full == tool_results
        or not full.is_relative_to(tool_results)
        or not is_link_free_scratchpad_path(str(full), scratchpad_dir=tool_results)
    ):
        return None
    return "/".join((_TOOL_RESULTS_STANDIN, *full.relative_to(tool_results).parts))


def _without_tool_results_reads(
    command: str, tool_results: Path | None, home: Path
) -> str:
    """``command`` with each word naming a file in ``tool_results`` written as
    ``_TOOL_RESULTS_STANDIN``; unchanged unless the whole line is on the
    read-only allowlist and writes nothing, and is one command that cannot
    leave the folder.
    """
    if (
        tool_results is None
        or tool_results.name not in command
        or any(
            _MAY_LEAD_OUT.search(form) or _LEAVES_SCRATCHPAD.search(form)
            for form in _plain_forms(command)
        )
        or not shell_line_writes_nothing(command)
    ):
        return command
    pieces: list[str] = []
    end = 0
    for match in _PATH_WORD.finditer(command):
        quote, word = match.groups()
        standin = (
            None
            if quote and word[0] == "~"
            else _tool_results_standin(word, tool_results, home)
        )
        if standin is None:
            continue
        pieces += [command[end : match.start()], quote, standin, quote]
        end = match.end()
    return "".join(pieces) + command[end:]


def _without_scratchpad_words(command: str, vibe_home: PurePath, home: Path) -> str:
    """``command`` with each word naming a file in a session's scratchpad
    written as ``_SCRATCHPAD_STANDIN``; unchanged when the line is more than
    one command or may leave the scratchpad.
    """
    if any(
        _MAY_LEAD_OUT.search(form) or _LEAVES_SCRATCHPAD.search(form)
        for form in _plain_forms(command)
    ):
        return command
    pieces: list[str] = []
    end = 0
    for match in _SCRATCHPAD_WORD.finditer(command):
        quote, word = match.groups()
        standin = (
            None
            if quote and word[0] == "~"
            else _scratchpad_standin(word, vibe_home, home)
        )
        if standin is None:
            continue
        pieces += [command[end : match.start()], quote, standin, quote]
        end = match.end()
    return "".join(pieces) + command[end:]


def _in_vibe_secrets(path: str, vibe_home: PurePath) -> bool:
    path, root = (
        path.replace("\\", "/"),
        vibe_home.as_posix().replace("\\", "/").rstrip("/"),
    )
    if _DRIVE.match(path):
        path, root = path.casefold(), root.casefold()
    elif not path.startswith("/"):
        return False
    normal = posixpath.normpath(path)
    return normal in {f"{root}/vibehistory", f"{root}/logs"} or normal.startswith(
        f"{root}/logs/"
    )


class _Sensitive(NamedTuple):
    patterns: tuple[str, ...]
    cwd: Path | None
    home: Path
    vibe_home: PurePath

    def covers(self, word: str) -> bool:
        path = _HOME_PREFIX.sub(
            lambda _: str(self.home),
            _VIBE_HOME_PREFIX.sub(lambda _: self.vibe_home.as_posix(), word, count=1),
            count=1,
        )
        if not path.startswith("/") and not _DRIVE.match(path):
            path = f"{self.cwd or _SOMEWHERE}/{path}"
        if _in_vibe_secrets(path, self.vibe_home):
            return True
        pats = _patterns_for(path, self.patterns)
        return bool(pats) and matches_sensitive_pattern(path, pats)

    def glob_covers(self, segment: str) -> bool:
        return any(
            _segment_matches(segment, _GLOB_FILLER.sub("x", p.rsplit("/", 1)[-1]))
            for p in self.patterns
        )


def _phrase(
    command: str, found: str, sensitive: _Sensitive, *, cwd: Path | None, home: Path
) -> str:
    git_print = _git_print(command, cwd, home)
    root = bash_parser().parse(command.encode("utf-8")).root_node
    if root.has_error:
        return _dump_phrase(found)
    nodes = walk(root)
    if not (spans := _write_only_spans(nodes, sensitive, cwd=cwd)):
        return _dump_phrase(found)
    masked = bytearray(command.encode("utf-8"))
    for start, end, repl in spans:
        masked[start:end] = repl.ljust(end - start, b" ")
    masked_text = masked.decode("utf-8", errors="replace")
    if not _skips_the_scan(masked_text, sensitive, cwd=cwd) and (
        remaining := _line_mention(masked_text, sensitive)
    ):
        return _dump_phrase(remaining)
    return git_print if git_print is not None else _dump_phrase(found, write=True)


def _write_only_spans(
    nodes: list[Node], sensitive: _Sensitive, *, cwd: Path | None
) -> list[tuple[int, int, bytes]]:
    spans: list[tuple[int, int, bytes]] = []
    for node in nodes:
        if node.type == "file_redirect":
            ops = {c.type for c in node.children if not c.is_named}
            target = redirect_target(node) if ops and ops <= _WRITE_OPERATORS else None
            if (
                target is not None
                and (text := _word(target)) is not None
                and target.end_byte > node.start_byte
                and _target_is_covered(nodes, node.start_byte, text, sensitive, cwd=cwd)
            ):
                spans.append((node.start_byte, target.end_byte, b""))
        elif (
            node.type == "command"
            and (words := program_words(node))
            and words[0] in _WRITE_ONLY
        ):
            covered, uncovered = [], False
            for arg in command_arguments(node):
                if (text := _word(arg)) is None or text.startswith("-"):
                    continue
                if arg.end_byte > arg.start_byte and _target_is_covered(
                    nodes, node.start_byte, text, sensitive, cwd=cwd
                ):
                    covered.append((arg.start_byte, arg.end_byte, b""))
                else:
                    uncovered = True
            if (
                covered
                and not uncovered
                and words[0] != "tee"
                and not _read_targets(node)
                and node.end_byte - node.start_byte >= len(_MASK_COMMAND)
            ):
                spans.append((node.start_byte, node.end_byte, _MASK_COMMAND))
            else:
                spans.extend(covered)
    return spans


def _target_is_covered(
    nodes: list[Node],
    before: int,
    text: str,
    sensitive: _Sensitive,
    *,
    cwd: Path | None,
) -> bool:
    if _names_secret(text, sensitive):
        return True
    if text.startswith(("/", "~", "$")):
        return False
    cur, envs = (
        (cwd.as_posix() if cwd is not None else "."),
        {"VIBE_HOME": "$VIBE_HOME"},
    )
    for n in nodes:
        if n.start_byte >= before:
            break
        if n.type == "command" and n.end_byte <= before and (t := _cd_move(n, envs)):
            cur = posixpath.normpath(_join(cur, t))
    return _names_secret(posixpath.normpath(_join(cur, text)), sensitive)


_MAX_CODE_DEPTH = 4


def _line_mention(
    command: str,
    sensitive: _Sensitive,
    *,
    unknown_dir: bool = False,
    depth: int = 0,
    seen: frozenset[str] = frozenset(),
) -> str | None:
    source = command.encode("utf-8")
    root = bash_parser().parse(source).root_node
    nodes = [] if root.has_error else walk(root)
    moved, moved_unknown = _moved_words(nodes, sensitive, unknown_dir=unknown_dir)
    braces = None if root.has_error else _brace_text(source, root, nodes)
    explicit = next(
        (p for cid, ps in moved.items() for n, p in ps if n.id != cid), None
    )
    implicit = next(
        (p for cid, ps in moved.items() for n, p in ps if n.id == cid), None
    )
    if found := (
        explicit
        or _mention(
            command,
            line=command,
            sensitive=sensitive,
            braces=braces,
            unknown_dir=moved_unknown,
        )
        or implicit
    ):
        return found
    words = (
        [w for f in _forms(command) for w in f.split()]
        if root.has_error
        else [node_text(n) for n in nodes if n.type in {"word", "concatenation"}]
    )
    for w in words:
        if GLOB & set(w):
            last = re.sub(r"['\"]", "", w).rstrip("/").rsplit("/", 1)[-1]
            if _glob_reaches_secret(w) or sensitive.glob_covers(last):
                return w
    if depth >= _MAX_CODE_DEPTH:
        return None
    next_seen = seen | {command}
    return next(
        (
            h
            for c in _shell_code(nodes)
            if c not in next_seen
            and (
                h := _line_mention(
                    c,
                    sensitive,
                    unknown_dir=moved_unknown,
                    depth=depth + 1,
                    seen=next_seen,
                )
            )
        ),
        None,
    )


def _brace_text(source: bytes, root: Node, nodes: list[Node]) -> str:
    text = bytearray(source)
    simple_line = all(n.type in ALLOWLIST_SHAPES for n in line_structure(root)) and all(
        literal_heredoc(n) for n in nodes if n.type == "heredoc_redirect"
    )
    for cmd in nodes:
        if cmd.type != "command" or _piped_or_substituted(cmd):
            continue
        prog, spans = _program(cmd), []
        if prog in _BRACE_DATA_PROGRAMS:
            args = command_arguments(cmd)
            if prog == "gh":
                spans = [
                    args[i]
                    for i in range(1, len(args))
                    if args[i].type == "raw_string"
                    and _word(args[i - 1]) in {"--jq", "-q", "--template", "-t"}
                ]
            else:
                spans = [a for a in args if a.type == "raw_string"]
        elif (
            prog == "cat"
            and simple_line
            and not command_arguments(cmd)
            and all(
                _cat_heredoc_safe_other(n)
                for n in nodes
                if n.type == "command" and n.id != cmd.id
            )
        ):
            spans = _plain_heredocs(cmd) or []
        for s in spans:
            text[s.start_byte : s.end_byte] = b" " * (s.end_byte - s.start_byte)
    return text.decode("utf-8", errors="replace")


def _cat_heredoc_safe_other(command: Node) -> bool:
    prog = _program(command)
    if prog not in _CAT_HEREDOC_SAFE_OTHERS:
        return False
    if prog == "rg":
        words = program_words(command)
        return bool(words) and _passes(reads_only, words)
    return True


def _git_token_tails(words: list[str]) -> list[list[str]]:
    if not words:
        return []
    cmd = _command_name(words[0])
    if cmd == "git":
        return [words[1:]]
    if cmd not in _WRAPPERS:
        return []
    return [
        words[i + 1 :] for i in range(1, len(words)) if _command_name(words[i]) == "git"
    ]


def _git_has_config_option(words: list[str]) -> bool:
    for tokens in _git_token_tails(words):
        values = iter(tokens)
        for tok in values:
            if not tok.startswith("-"):
                break
            name, has_val, _ = tok.partition("=")
            if name in {"-c", "--config-env"} or (
                tok.startswith("-c") and bool(tok[2:])
            ):
                return True
            if name in _GIT_GLOBAL_VALUES and not has_val:
                next(values, None)
    return False


def _raw_word(node: Node) -> str:
    if (w := _word(node)) is not None:
        return w
    return _strip_outer_quotes(node_text(node))


def _line_env_values(nodes: list[Node]) -> dict[str, list[str]]:
    env_vals: dict[str, list[str]] = {}
    for n in nodes:
        if n.type == "variable_assignment":
            name_n = n.child_by_field_name("name")
            val_n = n.child_by_field_name("value")
            if name_n is not None and val_n is not None:
                env_vals.setdefault(node_text(name_n), []).append(_raw_word(val_n))
        elif (
            n.type == "command"
            and (name_n := n.child_by_field_name("name")) is not None
            and _command_name(_raw_word(name_n)) in _WRAPPERS
        ):
            for arg in command_arguments(n):
                raw = _raw_word(arg)
                if not raw.startswith("-") and "=" in raw:
                    k, _, v = raw.partition("=")
                    if k:
                        env_vals.setdefault(k, []).append(v)
    return env_vals


def _strip_outer_quotes(text: str) -> str:
    if text[1:] and text[0] == text[-1] and text[0] in "'\"":
        return text[1:-1]
    return text


def _git_config_code(raw_words: list[str], env_vals: dict[str, list[str]]) -> list[str]:
    code: list[str] = []
    for tokens in _git_token_tails(raw_words):
        values = iter(tokens)
        for tok in values:
            if not tok.startswith("-"):
                break
            name, has_val, val = tok.partition("=")
            if name == "-c" or (tok.startswith("-c") and bool(tok[2:])):
                entry = (
                    tok[2:] if name != "-c" else (val if has_val else next(values, ""))
                )
                _, sep, rhs = entry.partition("=")
                if sep and (body := rhs.lstrip("!").strip()):
                    code.append(body)
            elif name == "--config-env":
                entry = val if has_val else next(values, "")
                _, sep, var_name = entry.partition("=")
                if sep:
                    code.extend(
                        body
                        for rhs in env_vals.get(var_name, ())
                        if (body := rhs.lstrip("!").strip())
                    )
            elif name in _GIT_GLOBAL_VALUES and not has_val:
                next(values, None)
    return code


_ENV_LONG_VALUE_OPTS = ("--argv0", "--chdir", "--unset")
_ENV_SHORT_VALUE_OPTS = frozenset("uCPa")


def _format_env_split(val: str, rest: Sequence[str]) -> list[str]:
    unescaped = re.sub(r"\\[_tfvrn]", " ", val)
    unescaped = re.split(r"(?:^|\s)#|\\c", unescaped, maxsplit=1)[0]
    joined = " ".join([unescaped, *(shlex.quote(t) for t in rest)]).strip()
    return [f"env {joined}"] if joined else []


def _env_split_commands(tokens: list[str]) -> list[str]:
    j = 0
    while j < len(tokens):
        tok = tokens[j]
        if tok == "--" or (not tok.startswith("-") and "=" not in tok):
            break
        if not tok.startswith("-"):
            j += 1
            continue
        if tok.startswith("--"):
            opt, has_val, val = tok.partition("=")
            if opt != "--" and "--split-string".startswith(opt):
                if not has_val:
                    if j + 1 >= len(tokens):
                        break
                    val, j = tokens[j + 1], j + 1
                return _format_env_split(val, tokens[j + 1 :])
            if (
                not has_val
                and opt != "--"
                and any(long.startswith(opt) for long in _ENV_LONG_VALUE_OPTS)
            ):
                j += 1
        else:
            for k, ch in enumerate(tok[1:]):
                if ch == "S":
                    if rest_ch := tok[k + 2 :]:
                        return _format_env_split(rest_ch, tokens[j + 1 :])
                    return (
                        _format_env_split(tokens[j + 1], tokens[j + 2 :])
                        if j + 1 < len(tokens)
                        else []
                    )
                if ch in _ENV_SHORT_VALUE_OPTS:
                    if not tok[k + 2 :]:
                        j += 1
                    break
        j += 1
    return []


def _eval_and_env_split_code(raw_words: list[str]) -> list[str]:
    if not raw_words:
        return []
    first = _command_name(raw_words[0])
    if first != "eval" and first not in _WRAPPERS:
        return []
    out: list[str] = []
    for i, w in enumerate(raw_words):
        cmd = _command_name(w)
        if cmd == "eval":
            k = i + 1
            while k < len(raw_words) and (
                _command_name(raw_words[k]) == "eval" or raw_words[k] == "--"
            ):
                k += 1
            if k < len(raw_words):
                out.append(" ".join(raw_words[k:]))
            break
        if cmd == "env":
            out.extend(_env_split_commands(raw_words[i + 1 :]))
    return out


def _shell_code(nodes: list[Node]) -> list[str]:
    code: list[str] = []
    env_vals = _line_env_values(nodes)
    for cmd in nodes:
        if cmd.type != "command":
            continue
        args = command_arguments(cmd)
        if (name_node := cmd.child_by_field_name("name")) is not None:
            raw_words = [_raw_word(w) for w in (name_node, *args)]
            code.extend(_git_config_code(raw_words, env_vals))
            code.extend(_eval_and_env_split_code(raw_words))
        progs = {
            posixpath.basename(t)
            for w in (cmd.child_by_field_name("name"), *args)
            if w is not None and (t := decoded_word(w) or node_text(w))
        }
        if not progs & _RUNS_CODE:
            continue
        code.extend(
            t
            for w in args
            if w.type in {"string", "raw_string"} and (t := decoded_word(w)) is not None
        )
        code.extend(
            node_text(b)
            for h in stdin_heredocs(cmd)
            if (b := heredoc_body(h)) is not None
        )
    return code


def _cd_move(
    command: Node, variables: dict[str, str], base: str | None = None
) -> str | None:
    move = shell_move(command)
    if move is None:
        name, args = command.child_by_field_name("name"), command_arguments(command)
        if name is not None and _command_name(node_text(name)) == "env":
            for i, arg in enumerate(args):
                tok = _command_name(node_text(arg))
                if tok in {"cd", "pushd", "popd"}:
                    move = (tok, args[i + 1 :])
                    break
                if tok not in {"builtin", "command", "--", "-p"}:
                    break
    if move is None:
        return None
    program, args = move
    if program == "cd" and not args:
        return "~"
    if program == "popd" or not args:
        return ""
    idx = 0
    while idx < len(args):
        tok = _word(args[idx], variables) or ""
        if tok == "--":
            idx += 1
            break
        if tok in {"-", "~-"} or not tok.startswith("-"):
            break
        idx += 1
    targets = args[idx:]
    if program in {"cd", "pushd"} and base and targets[1:] and not targets[2:]:
        raw_old, raw_new = _word(targets[0], variables), _word(targets[1], variables)
        if raw_old is not None and raw_new is not None:
            old_s = (
                raw_old if _DRIVE.match(raw_old) else re.sub(r"\\(.)", r"\1", raw_old)
            )
            new_s = (
                raw_new if _DRIVE.match(raw_new) else re.sub(r"\\(.)", r"\1", raw_new)
            )
            if old_s and old_s in base:
                return base.replace(old_s, new_s, 1)
    target = (
        None
        if len(targets) != 1 or _has_unquoted_glob(targets[0])
        else _word(targets[0], variables)
    )
    if target is None or target in {"-", "~-"} or target.startswith(("~-/", "+")):
        return ""
    return target if _DRIVE.match(target) else re.sub(r"\\(.)", r"\1", target)


def _has_unquoted_glob(node: Node) -> bool:
    return any(
        n.type == "word" and bool(GLOB & set(re.sub(r"\\.", "", node_text(n))))
        for n in walk(node)
    )


def _is_secret_directory(
    directory: str, sensitive: _Sensitive, *, include_subdirs: bool = False
) -> bool:
    if not (raw := directory.replace("\\", "/").rstrip("/")):
        return False
    pattern = _SECRET_CD_SUBTREE if include_subdirs else _SECRET_DIRECTORY
    cleaned = posixpath.normpath(raw)
    if pattern.search(cleaned) or sensitive.covers(cleaned):
        return True
    vibe_str = sensitive.vibe_home.as_posix().replace("\\", "/").rstrip("/")
    path = _HOME_PREFIX.sub(
        lambda _: str(sensitive.home),
        _VIBE_HOME_PREFIX.sub(lambda _: vibe_str, cleaned, count=1),
        count=1,
    )
    if (
        not path.startswith("/")
        and not _DRIVE.match(path)
        and sensitive.cwd is not None
    ):
        path = f"{sensitive.cwd.as_posix().rstrip('/')}/{path}"
    normal = posixpath.normpath(path.replace("\\", "/"))
    home_str = sensitive.home.as_posix().replace("\\", "/").rstrip("/")
    rel = (
        normal[len(home_str) + 1 :]
        if home_str and normal.startswith(home_str + "/")
        else normal
    )
    if pattern.search(rel) or sensitive.covers(normal):
        return True
    return (
        normal.casefold() == vibe_str.casefold()
        if _DRIVE.match(normal)
        else normal == vibe_str
    )


def _direct_secret_dir(text: str, sensitive: _Sensitive) -> str | None:
    if not (
        cand := text
        if not text.startswith("-")
        else text.partition("=")[2]
        if "=" in text
        else text[1:].partition("C")[2]
        if not text.startswith("--") and "C" in text[1:]
        else ""
    ):
        return None
    cleaned = re.sub(r"\\(.)", r"\1", cand)
    if _is_secret_directory(cleaned, sensitive):
        return cleaned
    return (
        next((f for f in _forms(cleaned) if _is_secret_directory(f, sensitive)), None)
        if "{" in cleaned
        else None
    )


def _git_dir_option_indices(
    arguments: list[Node], variables: dict[str, str]
) -> set[int]:
    if any(_word(a, variables) == "--no-index" for a in arguments):
        return set()
    skip, i = set(), 0
    while i < len(arguments) and (
        tok := _word(arguments[i], variables) or ""
    ).startswith("-"):
        name, has_val, _ = tok.partition("=")
        if name in {"-C", "--git-dir"} or (tok.startswith("-C") and bool(tok[2:])):
            skip.add(i)
            if name in {"-C", "--git-dir"} and not has_val and i + 1 < len(arguments):
                skip.add(i + 1)
                i += 1
        elif name in _GIT_GLOBAL_VALUES and not has_val:
            i += 1
        i += 1
    return skip


def _moved_words(
    nodes: list[Node], sensitive: _Sensitive, *, unknown_dir: bool = False
) -> tuple[dict[int, list[tuple[Node, str]]], bool]:
    variables, found, current, sticky = ({"VIBE_HOME": "$VIBE_HOME"}, {}, None, None)
    for command in nodes:
        if command.type != "command":
            continue
        base = current or (
            sensitive.cwd.as_posix() if sensitive.cwd is not None else None
        )
        if (target := _cd_move(command, variables, base)) is not None:
            if target:
                current = posixpath.normpath(_join(base or ".", target))
                candidates = (
                    [posixpath.normpath(_join(current, "..")), *_forms(current)]
                    if "{" in target
                    else [current]
                )
                if (
                    hit := next(
                        (
                            c
                            for c in candidates
                            if _is_secret_directory(c, sensitive, include_subdirs=True)
                        ),
                        None,
                    )
                ) is not None:
                    sticky = hit
                    found.setdefault(command.id, []).append((command, hit))
            else:
                unknown_dir = True
                _check_moved_command(
                    command, variables, current, sticky, sensitive, found
                )
                if command.id in found:
                    sticky = found[command.id][0][1]
            continue
        _check_moved_command(
            command,
            variables,
            current,
            sticky,
            sensitive,
            found,
            unknown_dir=unknown_dir,
        )
    return found, unknown_dir


def _basename_glob_reaches_secret(word: str) -> bool:
    cleaned = posixpath.normpath(re.sub(r"['\"]", "", word).replace("\\", "/"))
    segs = [s for s in cleaned.split("/") if s and s != "."]
    if segs and _segment_matches(segs[0], "logs"):
        return True
    return any(
        len(segs) == len(s)
        and all(_segment_matches(p, n) for p, n in zip(segs, s, strict=True))
        for s in _SECRET_BASENAME_SUFFIXES
    )


def _check_moved_command(
    command: Node,
    variables: dict[str, str],
    current: str | None,
    sticky: str | None,
    sensitive: _Sensitive,
    found: dict[int, list[tuple[Node, str]]],
    *,
    unknown_dir: bool = False,
) -> None:
    name_node = command.child_by_field_name("name")
    args = command_arguments(command)
    scripts = (
        set(range(len(args)))
        if _stdin_filter(command)
        else set(range(len(args) - max(use[1], 0)))
        if (use := _selects_use(command)) is not None
        else set()
    )
    git_skip = (
        _git_dir_option_indices(args, variables)
        if name_node is not None and _command_name(node_text(name_node)) == "git"
        else set()
    )
    cands = [
        *((w, i in git_skip) for i, w in enumerate(args) if i not in scripts),
        *((w, False) for w in _read_targets(command)),
    ]
    bases = [d for d in (current, sticky) if d is not None]
    for word, skip_direct in reversed(cands):
        if (text := _word(word, variables)) is None:
            continue
        rels: list[str] = []
        if bases or unknown_dir:
            raws = (
                [text]
                if not text.startswith("-")
                else ([text.partition("=")[2]] if "=" in text else [])
                + (
                    [text[1:].partition("f")[2]]
                    if not text.startswith("--") and "f" in text[1:]
                    else []
                )
            )
            rels = [v for v in raws if v and not v.startswith(("/", "~", "$"))]
        hit = next(
            (
                p
                for rel in rels
                for d in bases
                if _names_secret(p := posixpath.normpath(_join(d, rel)), sensitive)
                or _is_secret_directory(p, sensitive)
            ),
            None,
        )
        if hit is None and unknown_dir:
            hit = next(
                (
                    m.group()
                    for rel in rels
                    for f in _forms(posixpath.normpath(rel.replace("\\", "/")))
                    if (m := _SECRET_BASENAME.search(f)) is not None
                ),
                None,
            ) or next(
                (
                    rel
                    for rel in rels
                    if GLOB & set(rel) and _basename_glob_reaches_secret(rel)
                ),
                None,
            )
        if hit is not None:
            found.setdefault(command.id, []).append((word, hit))
        elif not skip_direct and (direct := _direct_secret_dir(text, sensitive)):
            found.setdefault(command.id, []).append((word, direct))
    if sticky and command.id not in found and not _stdin_filter(command):
        w = program_words(command)
        if not (
            current == sticky
            and w[:1] == ["cat"]
            and any(not a.startswith("-") for a in w[1:])
            and "-" not in w[1:]
            and not _read_targets(command)
            and _passes(reads_only, w)
        ):
            found.setdefault(command.id, []).append((command, sticky))


def _names_secret(path: str, sensitive: _Sensitive) -> bool:
    return sensitive.covers(path) or any(
        p.search(f) for f in _forms(path) for p in (_SECRET_FILE, _CREDENTIAL_STORE)
    )


def _skips_the_scan(command: str, sensitive: _Sensitive, *, cwd: Path | None) -> bool:
    root = parsed_line(command)
    if root is None or not literal_line(root):
        return False
    nodes = walk(root)
    structure = line_structure(nodes[0])
    if (
        not all(n.type in ALLOWLIST_SHAPES | _TEST_SHAPES for n in structure)
        or any(n.type == "word" and GLOB & set(node_text(n)) for n in structure)
        or not all(
            harmless_redirect(n)
            for n in nodes
            if n.type in {"file_redirect", "heredoc_redirect"}
        )
    ):
        return False
    heredocs_ok = all(
        (chain := program_chain(n)) is not None
        and not any(p in _DISALLOWED_OTHER or _INTERPRETER.fullmatch(p) for p in chain)
        for n in nodes
        if n.type == "command"
    )
    moved, _ = _moved_words(nodes, sensitive)
    command_count = sum(n.type in {"command", "test_command"} for n in nodes)
    rest = bytearray(command.encode("utf-8"))
    for node in nodes:
        if node.type == "test_command":
            if [c.type for c in node.named_children] != ["unary_expression"]:
                return False
            op = node.named_children[0].child_by_field_name("operator")
            if op is None or node_text(op) not in _FILE_TEST_OPERATORS:
                return False
            rest[node.start_byte : node.end_byte] = b" " * (
                node.end_byte - node.start_byte
            )
        elif node.type == "command":
            if not _command_passes(
                node,
                command,
                nodes,
                sensitive,
                moved.get(node.id, ()),
                command_count=command_count,
                cwd=cwd,
            ):
                return False
            for span in (node, *_text_bodies(node, heredocs_ok=heredocs_ok)):
                rest[span.start_byte : span.end_byte] = b" " * (
                    span.end_byte - span.start_byte
                )
    return (
        _mention(
            rest.decode("utf-8", errors="replace"), line=command, sensitive=sensitive
        )
        is None
    )


def _command_passes(
    command: Node,
    line: str,
    nodes: list[Node],
    sensitive: _Sensitive,
    moved_words: Sequence[tuple[Node, str]],
    *,
    command_count: int,
    cwd: Path | None,
) -> bool:
    text = node_text(command)
    if not moved_words and _mention(text, line=line, sensitive=sensitive) is None:
        words = program_words(command)
        return (
            bool(words)
            and words[0] not in _DISALLOWED_OTHER
            and not _git_has_config_option(words)
        )
    if _env_file_passes(
        command, line, nodes, sensitive, moved_words, command_count=command_count
    ):
        return True
    names = _names_only(command) and _names_stay_names(command)
    if any(
        _CREDENTIAL_STORE.search(form)
        for s in (text, *(p for _, p in moved_words))
        for form in _forms(s)
    ):
        return names
    use = _selects_use(command)
    selects = use is not None and (use[0] == "selects" or _names_stay_names(command))
    return (
        names
        or selects
        or _sources(command, nodes, line)
        or _copies(command, command_count=command_count, cwd=cwd)
    )


def _is_plain_env_arg(token: str) -> bool:
    return (
        bool(token)
        and not token.startswith(("-", "/dev/", "/proc/"))
        and not _ENV_BAD_PATH.search(token)
    )


def _env_safe_other_command(words: list[str]) -> bool:
    if not words or any(_ENV_BAD_PATH.search(a) for a in words[1:]):
        return False
    prog, *args = words
    if prog == "set":
        it = iter(args)
        return bool(args) and all(
            next(it, None) == "pipefail"
            if tok in {"-o", "+o"}
            else len(tok) > 1 and tok[0] in "-+" and set(tok[1:]) <= set("aeu")
            for tok in it
        )
    if any(_CODE_OPTION_LONG.fullmatch(a) for a in args):
        return False
    ok = False
    if prog in "npm pnpm yarn".split():
        ok = (
            bool(args)
            and args[0] in "build check dev lint run start test typecheck".split()
            and not any(
                a in _ENV_PKG_FORBIDDEN
                or a.startswith("--script-shell")
                or _ENV_PKG_SHELL.search(a)
                for a in args
            )
        )
    elif prog == "go":
        ok = (
            bool(args)
            and args[0] in "build run test vet".split()
            and not any(
                a.startswith((
                    "-exec",
                    "--exec",
                    "-toolexec",
                    "--toolexec",
                    "-vettool",
                    "--vettool",
                ))
                for a in args
            )
        )
    elif prog == "cargo":
        ok = (
            bool(args)
            and args[0] in "bench build check clippy fmt run test".split()
            and not any(
                a.startswith(("--config", "-Z", "-exec", "--exec"))
                or (a.startswith("-") and not a.startswith("--") and "Z" in a[1:])
                for a in args
            )
        )
    elif prog in "echo false jest pytest true vitest which :".split():
        ok = not any(a.startswith(("-exec", "--exec")) for a in args)
    return ok


def _take_flags(
    tokens: list[str], bools: frozenset[str], vals: frozenset[str]
) -> list[str] | None:
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--":
            return tokens[i + 1 :]
        if not tok.startswith("-") or tok == "-":
            return tokens[i:]
        name, has_val, _ = tok.partition("=")
        if tok in bools:
            i += 1
        elif name in vals and (has_val or i + 1 < len(tokens)):
            i += 1 if has_val else 2
        else:
            return None
    return []


def _env_file_rest_safe(program: str, rest: list[str]) -> bool:
    if any(_ENV_BAD_PATH.search(t) or _CODE_OPTION_LONG.fullmatch(t) for t in rest):
        return False
    if program in {"node", "bun", "deno"} and any(
        _CODE_OPTION_SHORT.fullmatch(t) for t in rest
    ):
        return False
    ok = False
    if program == "docker-compose" or (
        program in {"docker", "podman"} and rest[:1] == ["compose"]
    ):
        compose_vals = frozenset(
            "--file --profile --progress --project-directory --project-name -f".split()
        )
        pos = _take_flags(
            rest if program == "docker-compose" else rest[1:], frozenset(), compose_vals
        )
        ok = (
            bool(pos)
            and pos[0] in "build down logs ps pull restart start stop up".split()
        )
    elif program in {"docker", "podman"} and rest[:1] == ["run"]:
        pos = _take_flags(rest[1:], _DOCKER_RUN_BOOL, _DOCKER_RUN_VAL)
        ok = pos is not None and len(pos) == 1 and _is_plain_env_arg(pos[0])
    elif program == "uv" and rest[:1] == ["run"]:
        uv_vals = frozenset(
            "--directory --extra --group --package --project --python".split()
        )
        pos = _take_flags(rest[1:], _UV_RUN_BOOL, uv_vals)
        flags = rest[1 : len(rest) - len(pos)] if pos is not None else []
        if pos is not None and not any(_ENV_PKG_SHELL.search(f) for f in flags):
            match pos:
                case ["pytest", *pargs]:
                    ok = not any(
                        a.startswith(("-exec", "--exec")) or _ENV_PKG_SHELL.search(a)
                        for a in pargs
                    )
                case ["python" | "python3", script]:
                    ok = (
                        _is_plain_env_arg(script)
                        and script.endswith(".py")
                        and not _CODE_OPTION_SHORT.fullmatch(script)
                    )
    elif program == "node":
        ok = bool(rest) and _is_plain_env_arg(rest[0])
    elif program == "bun":
        match rest:
            case ["run", script, *tail]:
                ok = (
                    _is_plain_env_arg(script)
                    and script not in _ENV_PKG_FORBIDDEN
                    and not any(_ENV_PKG_SHELL.search(a) for a in (script, *tail))
                )
            case [script, *tail]:
                ok = (
                    script not in (_ENV_PKG_FORBIDDEN | {"eval", "repl"})
                    and _is_plain_env_arg(script)
                    and not any(_ENV_PKG_SHELL.search(a) for a in (script, *tail))
                )
    elif program == "deno" and rest[:1] and rest[0] in "bench run task test".split():
        pos = [
            t
            for t in rest[1:]
            if not (t in {"-A", "-q", "--quiet"} or t.startswith("--allow-"))
        ]
        ok = (
            bool(pos)
            and _is_plain_env_arg(pos[0])
            and not any(t.startswith("-") for t in pos)
        )
    return ok


def _env_bad_line(nodes: list[Node], line: str) -> bool:
    return any(
        n.type in {"pipeline", "declaration_command", "heredoc_redirect"} for n in nodes
    ) or any(_ENV_BAD_PATH.search(f) for f in _plain_forms(line))


def _env_file_passes(
    command: Node,
    line: str,
    nodes: list[Node],
    sensitive: _Sensitive,
    moved_words: Sequence[tuple[Node, str]],
    *,
    command_count: int,
) -> bool:
    words = program_words(command)
    if (
        command_count != 1
        or not words
        or words[0] not in _ENV_FILE_PROGRAMS
        or _env_bad_line(nodes, line)
    ):
        return False
    args = command_arguments(command)
    raw = [w for a in args if (w := _word(a)) is not None]
    if len(raw) != len(args):
        return False
    values: list[Node] = []
    rest_tokens: list[str] = []
    i = 0
    while i < len(raw):
        w, prev = raw[i], (raw[i - 1] if i > 0 else "")
        if w == "--":
            rest_tokens.extend(raw[i:])
            break
        prev_val = (
            prev.startswith("-")
            and prev != "-"
            and "=" not in prev
            and prev not in (_DOCKER_RUN_BOOL | _UV_RUN_BOOL)
        )
        if not prev_val and w in _ENV_FILE_OPTIONS and i + 1 < len(args):
            values.append(args[i + 1])
            i += 2
        elif not prev_val and w.partition("=")[0] in _ENV_FILE_OPTIONS:
            values.append(args[i])
            i += 1
        else:
            rest_tokens.append(w)
            i += 1
    if not values or not _env_file_rest_safe(words[0], rest_tokens):
        return False
    moved_by_id, value_ids = dict(moved_words), {v.id for v in values}
    if any(n.id not in value_ids for n, _ in moved_words) or any(
        _CREDENTIAL_STORE.search(f)
        for v in values
        for s in (node_text(v), moved_by_id.get(v, ""))
        for f in _forms(s)
    ):
        return False
    base, rest = command.start_byte, bytearray(command.text or b"")
    for v in values:
        rest[v.start_byte - base : v.end_byte - base] = b" " * (
            v.end_byte - v.start_byte
        )
    return (
        _mention(rest.decode("utf-8", errors="replace"), line=line, sensitive=sensitive)
        is None
    )


def _sources(command: Node, nodes: list[Node], line: str) -> bool:
    match program_words(command):
        case [prog, target] if prog in _SOURCES and _is_plain_env_arg(target):
            return not _env_bad_line(nodes, line) and all(
                _env_safe_other_command(program_words(n))
                for n in nodes
                if n.type == "command" and n.id != command.id
            )
        case _:
            return False


def _copies(command: Node, *, command_count: int, cwd: Path | None) -> bool:
    words = program_words(command)
    if (
        command_count != 1
        or _piped_or_substituted(command)
        or not words
        or words[0] not in _COPIES
    ):
        return False
    longs = "--archive --force --no-clobber --recursive --symbolic --verbose".split()
    operands, ended = [], False
    for tok in words[1:]:
        if ended or not tok.startswith("-"):
            operands.append(tok)
        elif tok == "--":
            ended = True
        elif operands or (
            tok not in longs
            and (
                tok.startswith("--")
                or not tok[1:]
                or not set(tok[1:]) <= set("finprRasv")
            )
        ):
            return False
    if len(operands) != _KEY_AND_VALUE:
        return False
    dst = operands[1].replace("\\", "/")
    if dst == "-" or ".." in PurePosixPath(dst).parts:
        return False
    cands = [dst] + (
        [_join(cwd.as_posix(), dst)]
        if cwd and not dst.startswith(("/", "~", "$"))
        else []
    )
    return not any(
        p == "-"
        or (
            p.startswith("/")
            and (
                _TERMINAL.fullmatch(norm := posixpath.normpath("/" + p.lstrip("/")))
                or norm in {"/dev", "/proc"}
                or norm.startswith(("/dev/", "/proc/"))
            )
        )
        for p in cands
    )


def _text_bodies(command: Node, *, heredocs_ok: bool) -> list[Node]:
    if (
        not heredocs_ok
        or program_words(command) != ["cat"]
        or _piped_or_substituted(command)
    ):
        return []
    writes = [
        n
        for r in statement_redirects(command)
        for n in walk(r)
        if n.type == "file_redirect" and not opens_for_reading(n)
    ]
    if any(
        (t := redirect_target(r)) is None or decoded_word(t) != "/dev/null"
        for r in writes
    ):
        return []
    return _plain_heredocs(command) or []


def _names_stay_names(command: Node) -> bool:
    stage = command
    while (parent := stage.parent) is not None:
        if parent.type == "pipeline":
            if later := [
                n for n in parent.named_children if n.start_byte > stage.end_byte
            ]:
                node: Node | None = parent
                while node is not None:
                    if (
                        node.type == "redirected_statement"
                        and node.children_by_field_name("redirect")
                    ):
                        return False
                    node = node.parent
                if not all(
                    c.type == "command"
                    and _names_only_stage(c)
                    and _passes(reads_only, program_words(c))
                    for c in later
                ):
                    return False
        elif parent.type == "list" and parent.named_children[-1].id != stage.id:
            return True
        stage = parent
    return True


def _names_only_stage(stage: Node, *, invert: bool = False) -> bool:
    program = _program(stage) if stage.type == "command" else None
    args = command_arguments(stage) if program is not None else []
    tokens = [w for a in args if (w := _word(a)) is not None]
    if program is None or len(tokens) != len(args):
        return False
    if program in _GREPS:
        read = _grep_read("rg" if program == "rg" else "grep", tokens, invert=invert)
        return read is not None and (
            len(read[2]) == (0 if read[1] else 1) and not read[0] & _GREP_RECURSIVE
        )
    if (values := _NAME_STAGE_VALUES.get(program)) is None:
        return False
    operands, rest = [], iter(tokens)
    for tok in rest:
        if tok.startswith("--"):
            return False
        if tok == "-" or not tok.startswith("-"):
            operands.append(tok)
        else:
            opts = _short_options(tok, values)
            if any(n == "o" and program == "sort" for n, _ in opts):
                return False
            if any(n in values and v is None for n, v in opts):
                next(rest, None)
    return not operands or (program == "tr" and len(operands) <= _TR_SETS)


def _names_only(command: Node) -> bool:
    words = program_words(command)
    if not words or words[0] not in _NAMING:
        return False
    program, *tokens = words
    if program == "cd":
        return command_reads_only(command)
    if program in {"test", "["}:
        inner = (
            tokens[:-1]
            if program == "[" and tokens[-1:] == ["]"]
            else (tokens if program == "test" else [])
        )
        return len(inner) == _KEY_AND_VALUE and inner[0] in _FILE_TEST_OPERATORS
    reads = _READS_CONTENT.get(program)
    if reads is not None and any(reads.match(t) for t in tokens if t[:1] == "-"):
        return False
    return program not in ONLY_READING_COMMANDS_POSIX or _passes(reads_only, words)


def _selects_use(command: Node) -> tuple[str, int] | None:
    if not (words := program_words(command)):
        return None
    prog, *toks = words
    use: tuple[str, int] | None = None
    if prog in {"grep", "rg"} and _passes(reads_only, words):
        use = _grep_use(prog, toks)
    elif prog in {"head", "tail"} and _passes(reads_only, words):
        use = _head_use(toks)
    elif prog == "sed" and _passes(reads_only, words):
        use = _sed_use(toks)
    elif prog == "jq" and _passes(reads_only, words):
        use = _jq_use(toks)
    elif prog == "git" and toks[:1] == ["grep"] and _passes(git_reads_only, words):
        use = _grep_use("grep", toks[1:])
    return use


def _passes(check: Callable[[list[str]], bool], words: list[str]) -> bool:
    return all(check(c) for c in (words, [w for w in words if w != "--"]))


def _stdin_filter(command: Node) -> bool:
    stage = command
    while stage.parent is not None and stage.parent.type == "redirected_statement":
        stage = stage.parent
    if (
        stage.parent is None
        or stage.parent.type != "pipeline"
        or stage.prev_named_sibling is None
        or _read_targets(command)
    ):
        return False
    words = program_words(command)
    return (
        _sed_use(words[1:], stdin_only=True) is not None
        if words[:1] == ["sed"]
        else _names_only_stage(command, invert=True)
    )


def _jq_use(tokens: list[str]) -> tuple[str, int] | None:
    longs = "--compact-output --exit-status --monochrome-output --null-input --raw-output".split()
    operands, ended = [], False
    for tok in tokens:
        if ended or not tok.startswith("-") or tok == "-":
            operands.append(tok)
        elif tok == "--":
            ended = True
        elif operands or (
            tok not in longs
            and (tok.startswith("--") or not set(tok[1:]) <= set("ceMnr"))
        ):
            return None
    if not operands:
        return None
    prog = operands[0]
    total = len(_JQ_NUM_INDEX.findall(prog))
    for s_s, e_s in _JQ_SLICE.findall(prog):
        if not s_s and not e_s:
            continue
        if not e_s or (s := int(s_s) if s_s else 0) < 0 or (e := int(e_s)) <= s:
            return None
        total += e - s
    if total > _MAX_LINES or not (stages := _jq_split_top(prog, "|")):
        return None
    state = (False, False, False)
    for raw in stages:
        if not (st := raw.strip()) or (nxt := _jq_stage_ok(st, *state)) is None:
            return None
        state = nxt
    return ("selects", len(operands) - 1) if (state[0] or state[1]) else None


def _jq_split_top(text: str, sep: str) -> list[str] | None:
    parts, stack, start, i, in_str = [], [], 0, 0, False
    while i < len(text):
        ch = text[i]
        if in_str:
            if ch == "\\":
                if i + 1 >= len(text) or text[i + 1] == "(":
                    return None
                i += 2
                continue
            in_str = ch != '"'
        elif ch == '"':
            in_str = True
        elif ch in "([{":
            stack.append(")]}"["([{".index(ch)])
        elif ch in ")]}":
            if not stack or stack.pop() != ch:
                return None
        elif ch == sep and not stack:
            parts.append(text[start:i])
            start = i + 1
        i += 1
    return None if in_str or stack else [*parts, text[start:]]


def _jq_path_check(
    path: str, named: bool, unkeyed: bool
) -> tuple[bool, bool, bool] | None:
    if not re.fullmatch(_JQ_PATH, path):
        return None
    p_named, p_slice, p_unkeyed = False, False, unkeyed
    for m in _JQ_SEGMENT.finditer(path):
        seg = m.group()
        if _JQ_NAMED_KEY.fullmatch(seg):
            p_named, p_unkeyed = True, False
        elif _JQ_EACH_RE.fullmatch(seg):
            p_unkeyed = p_unkeyed or not (named or p_named)
        elif _JQ_BOUNDED.fullmatch(seg):
            if p_unkeyed:
                return None
            p_slice = True
    return p_named, p_slice, p_unkeyed


def _jq_stage_ok(
    stage: str, named: bool, sliced: bool, unkeyed: bool
) -> tuple[bool, bool, bool] | None:
    def is_named(expr: str) -> bool:
        return bool(re.fullmatch(_JQ_PATH, expr) and _JQ_NAMED_KEY.search(expr))

    result: tuple[bool, bool, bool] | None = None
    if stage in "keys keys_unsorted length type".split():
        result = (True, sliced, False)
    elif stage == "to_entries":
        result = (named, sliced, unkeyed) if named else None
    elif _JQ_FORMAT.fullmatch(stage):
        result = (named, sliced, unkeyed)
    elif (sel := _JQ_SELECT.fullmatch(stage)) is not None:
        if all(is_named(p) for p in sel.groups() if p is not None):
            result = (named, sliced, unkeyed)
    elif stage[:1] + stage[-1:] == "[]":
        if (items := _jq_split_top(stage[1:-1], ",")) and all(
            is_named(x.strip()) for x in items
        ):
            result = (True, sliced, False)
    elif stage[:1] + stage[-1:] == "{}":
        if (fields := _jq_split_top(stage[1:-1], ",")) and all(
            re.fullmatch(_JQ_IDENT, (p := f.partition(":"))[0].strip())
            and (not p[1] or is_named(p[2].strip()))
            for f in fields
        ):
            result = (True, sliced, False)
    elif (parts := _jq_split_top(stage, ",")) and len(parts) <= _MAX_LINES:
        orig_named = named
        saw, s_named, s_unkeyed, ok = False, True, False, True
        for raw in parts:
            part = raw.strip()
            if re.fullmatch(_JQ_STRING, part):
                continue
            res = _jq_path_check(part, orig_named, unkeyed)
            if res is None or (len(parts) > 1 and not (res[0] or res[1])):
                ok = False
                break
            saw, sliced = True, sliced or res[1]
            s_named, s_unkeyed = s_named and res[0], s_unkeyed or res[2]
        if ok and saw:
            result = (orig_named or s_named, sliced, False if s_named else s_unkeyed)
    return result


def _grep_use(program: str, tokens: list[str]) -> tuple[str, int] | None:
    if (read := _grep_read(program, tokens)) is None:
        return None
    flags, patterns, operands = read
    if not patterns:
        if not operands:
            return None
        patterns.append(operands.pop(0))
    fixed = bool(flags & {"F", "fixed-strings"})
    return (
        (("names" if flags & _GREP_NAMING else "selects"), len(operands))
        if all(_selects_lines(p, fixed=fixed) for p in patterns)
        else None
    )


def _grep_read(
    program: str, tokens: list[str], *, invert: bool = False
) -> tuple[set[str], list[str], list[str]] | None:
    allowed_short = _GREP_FLAGS[program] | ({"v"} if invert else set())
    allowed_long = _GREP_LONG_FLAGS | ({"invert-match"} if invert else set())
    flags, patterns, operands, ended = set(), [], [], False
    values = iter(tokens)
    for tok in values:
        if ended or tok == "-" or not tok.startswith("-"):
            operands.append(tok)
        elif tok == "--":
            ended = True
        elif operands:
            return None
        else:
            if tok.startswith("--"):
                name, has_val, val = tok[2:].partition("=")
                if name in {"color", "colour"}:
                    if program == "rg" and (
                        name != "color"
                        or (val if has_val else next(values, ""))
                        not in "always ansi auto never".split()
                    ):
                        return None
                    continue
                if name not in _GREP_LONG_VALUES and (
                    name not in allowed_long or has_val
                ):
                    return None
                options = [(name, val if has_val else None)]
            else:
                options = _short_options(tok, _GREP_VALUE_FLAGS[program])
            for name, value in options:
                if name in _GREP_LONG_VALUES or name in _GREP_VALUE_FLAGS[program]:
                    val = next(values, "") if value is None else value
                    if name in {"e", "regexp"}:
                        patterns.append(val)
                    elif name in _GREP_CONTEXT and not (
                        _LINE_COUNT.fullmatch(val) and int(val) <= _MAX_CONTEXT
                    ):
                        return None
                elif name not in allowed_short and name not in allowed_long:
                    return None
                flags.add(name)
    return flags, patterns, operands


def _short_options(
    token: str, value_flags: frozenset[str]
) -> list[tuple[str, str | None]]:
    opts: list[tuple[str, str | None]] = []
    for i, f in enumerate(token[1:], start=1):
        opts.append((f, (token[i + 1 :] or None) if f in value_flags else None))
        if f in value_flags:
            break
    return opts


def _head_use(tokens: list[str]) -> tuple[str, int] | None:
    count, operands, ended, values = None, [], False, iter(tokens)
    for tok in values:
        if ended or tok == "-" or not tok.startswith("-"):
            operands.append(tok)
        elif tok == "--":
            ended = True
        elif operands:
            return None
        elif tok in "-q -v --quiet --silent --verbose".split():
            continue
        elif tok in {"-n", "--lines"}:
            count = next(values, "")
        elif tok.startswith("--lines="):
            count = tok.removeprefix("--lines=")
        elif tok.startswith("-n"):
            count = tok[2:]
        elif _LINE_COUNT.fullmatch(tok[1:]):
            count = tok[1:]
        else:
            return None
    return (
        ("selects", len(operands))
        if count is not None
        and _LINE_COUNT.fullmatch(count)
        and int(count) <= _MAX_LINES
        else None
    )


def _sed_use(tokens: list[str], *, stdin_only: bool = False) -> tuple[str, int] | None:
    read = _sed_read(tokens)
    if read is None or (stdin_only and read[2]):
        return None
    quiet, scripts, operands = read
    cmds = [p.strip() for s in scripts for p in re.split(r"[;\n]", s) if p.strip()]
    total = 0
    for cmd in cmds:
        if _SED_LINE.fullmatch(cmd):
            total += 1
        elif span := _SED_RANGE.fullmatch(cmd):
            first, last = int(span.group(1)), int(span.group(2))
            if first > last:
                return None
            total += last - first + 1
        elif (m := _SED_MATCH.fullmatch(cmd)) is None or (
            not stdin_only and not _selects_lines(m.group(1))
        ):
            return None
    if not quiet or not cmds or (not stdin_only and total > _MAX_LINES):
        return None
    return "selects", len(operands)


def _sed_read(tokens: list[str]) -> tuple[bool, list[str], list[str]] | None:
    quiet, scripts, operands, ended = False, [], [], False
    values = iter(tokens)
    for tok in values:
        if ended or tok == "-" or not tok.startswith("-"):
            operands.append(tok)
        elif tok == "--":
            ended = True
        elif operands:
            return None
        elif tok in {"--quiet", "--silent"}:
            quiet = True
        elif tok in {"-E", "-r", "--regexp-extended"}:
            continue
        elif tok in {"-e", "--expression"}:
            scripts.append(next(values, ""))
        elif tok.startswith("--expression="):
            scripts.append(tok.removeprefix("--expression="))
        elif cluster := _SED_CLUSTER.fullmatch(tok):
            quiet = quiet or "n" in cluster.group(1)
            if cluster.group(2) is not None:
                scripts.append(cluster.group(3) or next(values, ""))
        else:
            return None
    if not scripts and operands:
        scripts.append(operands.pop(0))
    return quiet, scripts, operands


def _strip_optional_regex(pattern: str, *, pcre: bool) -> str | None:
    kept: list[str] = []
    i, n = 0, len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "\\":
            i += 2 if i + 1 < n else 1
        elif ch == "[":
            j = i + 1 + (i + 1 < n and pattern[i + 1] == "^")
            j += j < n and pattern[j] == "]"
            while j < n and pattern[j] != "]":
                if pcre and pattern[j] == "\\" and j + 1 < n:
                    j += 2
                elif pattern[j] == "[":
                    if (m := _POSIX_CLASS.match(pattern, j)) is None:
                        return None
                    j = m.end()
                else:
                    j += 1
            if j >= n:
                return None
            i = j + 1
        elif i + 1 < n and (pattern[i + 1] in "?*" or pattern.startswith("{0", i + 1)):
            i += 2 if pattern[i + 1] in "?*" else 3
        else:
            kept.append(ch)
            i += 1
    return "".join(kept)


def _selects_lines(pattern: str, *, fixed: bool = False) -> bool:
    lines = pattern.split("\n")
    if fixed:
        return all(any(c.isalnum() for c in part) for part in lines)
    if any(
        t in pattern for t in ("(?", "(*", "{", "\\?")
    ) or _REGEX_MULTI_ESCAPE.search(pattern):
        return False
    for part in lines:
        for alt in _REGEX_ALTERNATIVE.split(part):
            if _OPTIONAL_GROUP.search(alt):
                return False
            for pcre in (False, True):
                stripped = _strip_optional_regex(alt, pcre=pcre)
                if stripped is None or not any(c.isalnum() for c in stripped):
                    return False
    return True


def _git_print(command: str, cwd: Path | None, home: Path) -> str | None:
    lists_git_config, remote_dirs = _scan_git(command, placed=True)
    if lists_git_config:
        return "prints all of your git config, which often holds API keys"
    for d in remote_dirs:
        if cwd is None or d is None:
            return "prints a git remote URL with the credentials in it"
        loc = (
            home.joinpath(*d[2:].split("/"))
            if d == "~" or d.startswith("~/")
            else Path(d)
            if d.startswith("/") or _DRIVE.match(d)
            else cwd.joinpath(*d.split("/"))
        )
        if _holds_url_credentials(loc, home):
            return "prints a git remote URL with the credentials in it"
    return None


def _scan_git(
    command: str, *, placed: bool, depth: int = 0, seen: frozenset[str] = frozenset()
) -> tuple[bool, list[str | None]]:
    root = bash_parser().parse(command.encode("utf-8")).root_node
    if root.has_error:
        return False, []
    nodes, lists_cfg, remotes = walk(root), False, []
    dirs: list[str | None] = ["."] if placed else [None]
    for node in nodes:
        if node.type != "command":
            continue
        args = command_arguments(node)
        if unplaced := _unplaced_git(node, args):
            for tail in unplaced:
                l_hit, r_hit = _visit_git(tail, dirs, placed=False)
                lists_cfg, _ = lists_cfg or l_hit, remotes.extend(r_hit)
        elif (target := _cd_move(node, {})) is not None:
            prev = dirs[-1]
            dirs.append(
                "~"
                if target == "~"
                else None
                if not target or prev is None
                else _join(prev, target)
            )
        elif _program(node) == "git":
            words = [w for a in args if (w := _word(a)) is not None]
            if len(words) == len(args):
                l_hit, r_hit = _visit_git(words, dirs, placed=placed)
                lists_cfg, _ = lists_cfg or l_hit, remotes.extend(r_hit)
    if remotes and any(
        n.type == "variable_assignment"
        and (nm := n.child_by_field_name("name")) is not None
        and _GIT_PLACE.fullmatch(node_text(nm))
        for n in nodes
    ):
        remotes.append(None)
    next_seen = seen | {command}
    pending = [c for c in _shell_code(nodes) if c not in next_seen]
    if pending:
        if depth >= _MAX_CODE_DEPTH:
            lists_cfg = True
        else:
            for code in pending:
                sl, sr = _scan_git(code, placed=False, depth=depth + 1, seen=next_seen)
                lists_cfg, _ = lists_cfg or sl, remotes.extend(sr)
    return lists_cfg, remotes


def _visit_git(
    tokens: list[str], directories: list[str | None], *, placed: bool
) -> tuple[bool, list[str | None]]:
    directory, rest = _git_subcommand(tokens)
    if not rest:
        return False, []
    subcommand, arguments = rest[0], rest[1:]
    prints_remote = False
    if subcommand == "config":
        if (read := _config_read(arguments)) is None:
            return False, []
        kind, names = read
        if kind == "list" or (kind == "regexp" and not all(map(_selects_lines, names))):
            return True, []
        for name in names:
            if _UNKNOWN in name or (
                _REMOTE_KEY.fullmatch(name)
                if kind == "get"
                else _URL_KEY_WORD.search(re.sub(r"\\(.)", r"\1", name))
            ):
                prints_remote = True
            elif kind != "get":
                try:
                    c = re.compile(name, re.IGNORECASE)
                    prints_remote = prints_remote or any(
                        c.search(k) for k in _REMOTE_KEYS
                    )
                except re.error:
                    prints_remote = True
    elif subcommand == "remote":
        prints_remote = (
            bool(arguments)
            and arguments[0] not in _REMOTE_WRITES
            and bool(_REMOTE_PRINTS & set(arguments))
        )
    elif subcommand == "ls-remote":
        prints_remote = bool({"--get-url", _UNKNOWN} & set(arguments))
    if not prints_remote:
        return False, []
    other_cfg = any(
        t in {"--file", "-f", "--blob", "--system"}
        or t.startswith(("--file=", "--blob="))
        for t in arguments
    )
    if directory is None or not placed or other_cfg:
        return False, [None]
    return False, [
        None if base is None else _join(base, directory) for base in directories
    ]


def _unplaced_git(command: Node, arguments: list[Node]) -> list[list[str]]:
    if (name := command.child_by_field_name("name")) is None:
        return []
    words = [_word(w) for w in arguments]
    tokens = [_UNKNOWN if w is None else w for w in words]
    cmd = _command_name(_raw_word(name))
    if cmd == "git":
        plain = node_text(name) == "git" and None not in words
        has_var = any(c.type == "variable_assignment" for c in command.children)
        return [] if plain and not has_var else [tokens]
    return _git_token_tails([cmd, *tokens])


def _git_subcommand(tokens: list[str]) -> tuple[str | None, list[str]]:
    directory: str | None = "."
    values = iter(tokens)
    for tok in values:
        if not tok.startswith("-"):
            return directory, [tok, *values]
        name, has_val, val = tok.partition("=")
        if name in _GIT_GLOBAL_VALUES:
            val = val if has_val else next(values, "")
            if name in {"-C", "--git-dir"} and directory is not None:
                directory = _join(directory, val)
            elif name in {"-c", "--config-env"} and (
                _COMMAND_LINE_URL_KEY.fullmatch(key := val.partition("=")[0])
                and (
                    name == "--config-env"
                    or key.casefold().startswith("include")
                    or _URL_CREDENTIALS.search(val) is not None
                )
            ):
                directory = None
        elif tok not in _GIT_GLOBAL_FLAGS:
            directory = None
    return directory, []


def _config_read(arguments: list[str]) -> tuple[ConfigRead, list[str]] | None:
    if not _GIT_CONFIG_WRITES.isdisjoint(arguments) or "--name-only" in arguments:
        return None
    kind: ConfigRead | None = None
    names, values = [], iter(arguments)
    if arguments[:1] and arguments[0] in {"get", "list"}:
        kind = "list" if next(values) == "list" else "get"
    for tok in values:
        if tok in _GIT_CONFIG_ACTIONS:
            kind = _GIT_CONFIG_ACTIONS[tok]
        elif tok == "--regexp":
            kind = "regexp"
        elif tok in _GIT_CONFIG_VALUES:
            next(values, None)
        elif (
            tok.startswith(("--file=", "--type=", "--default="))
            or tok in _GIT_CONFIG_FLAGS
        ):
            continue
        elif tok.startswith("-"):
            return "list", []
        else:
            names.append(tok)
    kind = kind or ("get" if len(names) == 1 else None)
    return (
        None if (kind is None or (kind != "list" and not names)) else (kind, names[:1])
    )


def _join(base: str, target: str) -> str:
    target = _HOME_PREFIX.sub("~", target, count=1).replace("\\", "/")
    return (
        target
        if target.startswith(("/", "~"))
        or _DRIVE.match(target)
        or _VIBE_HOME_PREFIX.match(target)
        else str(PurePosixPath(base.replace("\\", "/")) / target)
    )


def _holds_url_credentials(directory: Path, home: Path) -> bool:
    if (located := git_config_location(directory)) is None:
        return True
    for path in (*located, home / ".gitconfig", home / ".config" / "git" / "config"):
        entries = read_git_config(path)
        if entries is None or any(
            e.section in GIT_INCLUDE_SECTIONS
            or (
                e.section in {"remote", "url"}
                and any(_URL_CREDENTIALS.search(t) for t in (e.subsection, e.value))
            )
            for e in entries
        ):
            return True
    return False


def _mention(
    text: str,
    *,
    line: str,
    sensitive: _Sensitive,
    braces: str | None = None,
    unknown_dir: bool = False,
) -> str | None:
    patterns = [_SECRET_FILE, _CREDENTIAL_STORE]
    cd_forms: Iterator[str] = (
        _forms(line)
        if braces is None
        else itertools.chain(_plain_forms(line), _forms(braces))
    )
    if unknown_dir or any(_CD_INTO_SECRET_DIRECTORY.search(f) for f in cd_forms):
        patterns.append(_SECRET_BASENAME)
    forms: Iterator[str] = (
        _forms(text)
        if braces is None
        else itertools.chain(_plain_forms(text), _forms(braces))
    )
    for form in forms:
        for pat in patterns:
            if m := pat.search(form):
                s, e = m.start(), m.end()
                while s > 0 and form[s - 1] not in _PATH_DELIMITERS:
                    s -= 1
                while e < len(form) and form[e] not in _PATH_DELIMITERS:
                    e += 1
                return form[s:e]
        for word in [*_PATH_SPLIT.split(form), *_DRIVE_WORD.findall(form)]:
            if word and sensitive.covers(word):
                return word
    src = text if braces is None else braces
    unquoted = _unquoted_form(src)
    if (
        _BRACES.search(unquoted)
        and _expand_all_braces(unquoted)[1]
        and (w := re.search(r"\S*\{\S*", src))
    ):
        return f"the files {w.group()} may expand to, too many to check"
    return None


def _decode_ansi_c_body(body: str) -> str:
    def repl(m: re.Match[str]) -> str:
        hx, u4, u8, oct_s, ch = m.groups()
        if hx or u4 or u8:
            return (
                chr(c)
                if 0 <= (c := int(hx or u4 or u8, 16)) <= _MAX_UNICODE
                else m.group(0)
            )
        return (
            chr(int(oct_s, 8) & 0xFF) if oct_s else _ANSI_C_SIMPLE.get(ch, m.group(0))
        )

    return _ANSI_C_ESCAPE.sub(repl, body)


def _unquoted_form(text: str) -> str:
    decoded = _ANSI_C_STRING.sub(lambda m: _decode_ansi_c_body(m.group(1)), text)
    return re.sub(r"\\(.)", r"\1", decoded.replace("''", "").replace('""', ""))


def _plain_forms(text: str) -> Iterator[str]:
    yield text
    u = _unquoted_form(text)
    yield u
    yield re.sub(r"['\"]", "", u.replace("$'", "'").replace('$"', '"'))


_BRACE_RANGE = re.compile(
    r"(-?\d+)\.\.(-?\d+)(?:\.\.(-?\d+))?|([\x21-\x7a\x7c\x7e])\.\.([\x21-\x7a\x7c\x7e])(?:\.\.(-?\d+))?"
)


def _brace_choices(group: str) -> tuple[list[str], bool]:
    if "," in group:
        return group.split(","), False
    if (m := _BRACE_RANGE.fullmatch(group)) is None:
        return [f"{{{group}}}"], False
    num_a, num_b, num_step, ch_a, ch_b, ch_step = m.groups()
    try:
        step = max(abs(int(num_step or ch_step)), 1) if (num_step or ch_step) else 1
        a, b = (int(num_a), int(num_b)) if num_a is not None else (ord(ch_a), ord(ch_b))
    except ValueError:
        return [], True
    d = 1 if a <= b else -1
    if num_a is None:
        fmt: Callable[[int], str] = chr
    else:
        parts = [p for p in (num_a, num_b, num_step) if p is not None]
        width = (
            max(len(s) for s in parts)
            if any(re.fullmatch(r"-?0\d+", s) for s in parts)
            else 0
        )
        fmt = (lambda v: f"{v:0{width}d}") if width else str
    if abs(b - a) // step + 1 > _MAX_BRACE_FORMS:
        return [fmt(a + d * step * i) for i in range(_MAX_BRACE_FORMS + 1)], True
    return [fmt(c) for c in range(a, b + d, d * step)], False


def _expand_all_braces(text: str) -> tuple[list[str], bool]:
    current, truncated = [text], False
    while any(_BRACES.search(f) for f in current):
        nxt: list[str] = []
        for form in current:
            if not (groups := _BRACES.findall(form)):
                nxt.append(form)
                continue
            parsed = [_brace_choices(g) for g in groups]
            choices = [c for c, _ in parsed]
            if any(tr for _, tr in parsed):
                truncated = True
            if (
                not truncated
                and len(nxt) + math.prod(map(len, choices)) <= _MAX_BRACE_FORMS
            ):
                for combo in itertools.product(*choices):
                    it = iter(combo)
                    nxt.append(_BRACES.sub(lambda _, p=it: next(p), form))
            else:
                kept = [f"{{{g}}}" for g in groups]
                for idx, grp in enumerate(choices):
                    for ch in grp:
                        it = iter((*kept[:idx], ch, *kept[idx + 1 :]))
                        nxt.append(_BRACES.sub(lambda _, p=it: next(p), form))
                return nxt, (
                    truncated
                    or not (
                        len(groups) == 1
                        and len(current) == 1
                        and not any(_BRACES.search(f) for f in nxt)
                    )
                )
        current = nxt
    return current, truncated


def _forms(text: str) -> Iterator[str]:
    yield from _plain_forms(text)
    for src in (text, _unquoted_form(text)):
        if _BRACES.search(src):
            for f in _expand_all_braces(src)[0]:
                yield from (
                    f,
                    re.sub(r"['\"]", "", f.replace("$'", "'").replace('$"', '"')),
                )


def _glob_reaches_secret(word: str) -> bool:
    segs = re.sub(r"['\"]", "", word).rstrip("/").split("/")
    return any(
        len(segs) >= len(s)
        and all(
            n == "*" or _segment_matches(p, n)
            for p, n in zip(segs[-len(s) :], s, strict=True)
        )
        for s in _SECRET_SUFFIXES
    )


def _segment_matches(pattern: str, name: str) -> bool:
    return not (name.startswith(".") and pattern[:1] in GLOB) and fnmatch.fnmatchcase(
        name.casefold(), pattern.casefold()
    )


def _piped_or_substituted(command: Node) -> bool:
    node, can_pipe = command, True
    while (p := node.parent) is not None:
        if p.type in _SUBSTITUTIONS or (
            can_pipe and p.type == "pipeline" and p.named_children[-1].id != node.id
        ):
            return True
        can_pipe = can_pipe and not (
            p.type == "list" and p.named_children[-1].id != node.id
        )
        node = p
    return False


def _plain_heredocs(command: Node) -> list[Node] | None:
    rs = stdin_heredocs(command)
    if any(c.type not in _PLAIN_HEREDOC_PARTS for h in rs for c in h.named_children):
        return None
    return [b for h in rs if literal_heredoc(h) and (b := heredoc_body(h)) is not None]


def _command_name(text: str) -> str:
    name = text.lstrip("\\").strip("'\"").replace("\\", "/").rsplit("/", 1)[-1].lower()
    for suffix in (".exe", ".cmd", ".bat", ".com"):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def _program(command: Node) -> str | None:
    node = command.child_by_field_name("name")
    name = plain_text(node.named_children[0]) if node and node.named_children else None
    return None if name is None or "/" in name else name


def _word(word: Node, variables: dict[str, str] | None = None) -> str | None:
    result: str | None = None
    match word.type:
        case "command_name":
            result = (
                _word(word.named_children[0], variables)
                if word.named_children
                else None
            )
        case "word":
            text = node_text(word).replace("\\\n", "")
            result = re.sub(r"\\(.)", r"\1", text, flags=re.DOTALL)
        case "number":
            result = node_text(word)
        case "raw_string":
            result = node_text(word)[1:-1]
        case "ansi_c_string":
            result = _decode_ansi_c_body(node_text(word)[2:-1])
        case "simple_expansion" | "expansion":
            text = node_text(word)
            name = (
                text[2:-1] if text.startswith("${") and text.endswith("}") else text[1:]
            )
            if text in {"$HOME", "${HOME}"}:
                result = text
            elif re.fullmatch(r"[A-Za-z_]\w*", name):
                result = (variables or {}).get(name)
        case "string" | "concatenation":
            parts = [
                node_text(c) if c.type == "string_content" else _word(c, variables)
                for c in word.named_children
            ]
            if None not in parts:
                result = "".join(p for p in parts if p)
    return result


def _read_targets(command: Node) -> list[Node]:
    return [
        t
        for r in statement_redirects(command)
        if r.type == "file_redirect"
        and opens_for_reading(r)
        and (t := redirect_target(r))
    ]


__all__ = ["file_read_secret_dump", "powershell_secret_dump", "shell_secret_dump"]
