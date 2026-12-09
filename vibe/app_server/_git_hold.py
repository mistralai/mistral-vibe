"""Git calls asked about whatever the classifier or an allowlist entry says.

Skipping the repo's hooks: ``--no-verify`` on a command that runs them, or
``-n`` on ``git commit`` and ``git am``, or a hook runner switched off by a
variable the line sets (``HUSKY=0``, ``HUSKY_SKIP_HOOKS=1``, ``LEFTHOOK=0``), is
asked about each time; the answer covers a repeat of that exact call. A line
that sets some other variable and only quotes a switch (``FOO=1 git commit -m
"HUSKY=0"``) is held too. Backslash-newlines are joined first where the shell
joins them, outside single quotes and comments; the line is also read with them
all joined, which can only add holds. Skipping only named hooks (pre-commit's
``SKIP=``, ``LEFTHOOK_EXCLUDE=``) is not held: repos often tell agents to commit
with ``SKIP=`` to leave out slow hooks, and the other hooks still run. A wrapped
call, or any git call not known to only read (``rebase -x``, ``submodule
foreach``, ``filter-branch``, ``-c core.pager=…``), that mentions it is held as
unreadable, and so are a line that sets a git variable (``GIT_*``, ``EDITOR``,
``VISUAL``) and mentions it, or sets a variable whose value mentions it, and
harmless mentions such as ``grep 'git commit' -rn docs``. A hook-running call
with an unquoted expansion (``git commit $FLAGS``) or one with default text
(``${X:-…}``) is held; a quoted one is read with the values the line sets
(``NV=--no-verify; git commit "$NV"``), and one set elsewhere goes unseen;
hooks turned off by config (``core.hooksPath``) are held by the protected-path
guard instead.

Heredocs follow one rule: every ``<<`` on the line must be a heredoc the hold
recognises, or the whole line is read as unreadable; a ``<<<`` here-string never
is. A recognised heredoc's body is read on its own, whatever else the line runs,
unless the command it feeds reads it as data (``git commit``, ``tag`` or
``notes`` with ``-F -``; ``gh pr`` or ``issue`` ``create``, ``edit`` or
``comment`` with ``--body-file -``) and nothing on the line can run it (a shell,
``eval``, ``source``, ``xargs``, ``./``, ``chmod``, or a pipe into anything but
a known filter such as ``grep`` or ``head``). A body ends only at a line that is
its delimiter alone, after leading tabs for ``<<-``, as in the shell. New cases
are added to that list of data readers, not as new special cases.

Pushes that change what other people pull: a force-push, a deleted or pruned
branch, a push of every branch and a push to a protected branch rewrite shared
history, so the Runtime asks about each one whatever the classifier or an
allowlist entry says. Only a command that is itself a ``git push`` is read, with
the same parse the permission rules use. Anything else that mentions ``git`` and
``push`` -- a wrapper, a runner, a nested shell, ``eval`` -- is held as
unreadable rather than read. So is a push with an option that runs a command
(``--receive-pack``, ``--exec``, an ``ext::`` remote), a push whose line sets
git config (``-c``, ``--config-env``) or a variable that points git at other
config or another git (``GIT_*``, ``HOME``, ``XDG_CONFIG_HOME``, ``PATH``), and
a ``git`` call that defines an alias or includes a config file, by option or
through ``GIT_CONFIG_*``. A line is held too when a variable it sets has a value
that mentions a push, since git runs commands named by ``PAGER``, ``LESSOPEN``,
``EDITOR`` or ``VISUAL``. A value built from other variables or a command
substitution (``PAGER="git $P"``) goes unseen. A ``git`` command that neither
pushes nor runs another (``grep``, ``log``, ``show``, ``commit`` and the like,
or a ``git config`` read, with no ``-c`` or option that runs a command) is read
as it is: its mention of push is only an argument, unless the line pipes into
anything but a known filter (``grep``, ``head``, ``sort`` and the like), which
may run what it prints.

A git call, or a command that mentions git, with an ANSI-C quoted word
(``$'...'``) is not decoded: it is held as unreadable, for the hooks when it is
a git call that runs them and as a push otherwise.

A ``git config`` call that sets an alias, an include, push defaults, or a
remote's push refspec, mirror, URL or remote program is held too, since it
changes what a later, plainly worded push sends or runs. A push whose options or
refspecs are only known at run time is held, and so is a git call whose
subcommand is; one naming its branch by a quoted variable alone (``git push
origin "$BRANCH"``) may be remembered. Git takes any unique prefix of a push
option (``--forc``), and finds a short destination under ``refs/``
(``heads/main``). A lease push is remembered only when its refspecs name both
sides (``feat:feat``), since git may complete the other from config.

These go unseen: an alias or push setting already in the user's config, a
script, and a configured push default (including that of another repository a
push points at with ``-C`` or ``--git-dir``).
"""

from __future__ import annotations

import codecs
from collections.abc import Callable
from dataclasses import dataclass, replace
import fnmatch
import functools
import itertools
from pathlib import PurePath
import re
import shlex

from tree_sitter import Node

from mistralai_vibe_local_harness.vibe._permissions import GitHold
from vibe.core.tools.builtins._powershell_lexer import (
    PowerShellArgument,
    powershell_pipeline_inputs,
    split_powershell_arguments,
    split_powershell_commands,
)
from vibe.core.tools.builtins._shell_literal_words import decoded_word
from vibe.core.tools.builtins._shell_permission_analysis import (
    ShellArgument,
    analyze_shell_command,
    command_arguments,
    node_text,
    shell_arguments,
)
from vibe.core.utils.bash_parser import parse_bash, walk

_PROTECTED_BRANCH = re.compile(r"main|master|release/.+")
_GIT_OPTIONS_WITH_VALUE = frozenset({
    "--attr-source",
    "-C",
    "-c",
    "--git-dir",
    "--work-tree",
    "--namespace",
    "--super-prefix",
    "--config-env",
})
_PUSH_OPTIONS_WITH_VALUE = frozenset({
    "-o",
    "--push-option",
    "--repo",
    "--receive-pack",
    "--exec",
    "--recurse-submodules",
})
# git push's long options; parse-options takes any unambiguous prefix of one.
_PUSH_LONG_OPTIONS = (
    "all",
    "atomic",
    "branches",
    "delete",
    "dry-run",
    "exec",
    "follow-tags",
    "force",
    "force-if-includes",
    "force-with-lease",
    "mirror",
    "porcelain",
    "progress",
    "prune",
    "push-option",
    "quiet",
    "receive-pack",
    "recurse-submodules",
    "repo",
    "set-upstream",
    "signed",
    "tags",
    "thin",
    "verbose",
)
_PUSH_NAMED_OPTIONS = (
    *_PUSH_LONG_OPTIONS,
    *(f"no-{option}" for option in _PUSH_LONG_OPTIONS),
    "ipv4",
    "ipv6",
    "verify",
)
_HELD_PUSH_OPTIONS = frozenset({
    "all",
    "branches",
    "delete",
    "exec",
    "force",
    "force-if-includes",
    "force-with-lease",
    "mirror",
    "prune",
    "receive-pack",
})
# Parse failures after which the parts read are not the command that runs.
_UNREADABLE = frozenset({"a syntax error"})
_ASSIGNS = "environment assignments"
_WORD_ENDS = frozenset(" \t\n;&|()<>")
_HEREDOC_START = re.compile(r"<<<|(?<!<)<<(?!<)")
_HEREDOC = re.compile(
    r"(<<(-)?[ \t]*\\?(['\"]?)(\w+)\3[^\n]*\n).*?(^(?(2)\t*)\4$)",
    re.DOTALL | re.MULTILINE,
)
# Commands that read their heredoc as data, never run it: a git message or a
# GitHub pull request or issue body.
_READS_DATA = re.compile(
    r"\bgit\b.*\b(?:commit|tag|notes)\b.*(?:\s-F\s*-|\s--file(?:=|\s+)-)(?:\s|$)"
    r"|\bgh\s+(?:pr|issue)\s+(?:create|edit|comment)\b"
    r".*(?:\s-F\s*-|\s--body-file(?:=|\s+)-)(?:\s|$)",
    re.IGNORECASE,
)
# Commands that can run what a heredoc holds, what a command prints, or a file
# it wrote, read with the shell parser so a flag (``--source``) or a message
# word is not one; wrappers run the command named in their arguments.
_RUNNERS = frozenset({
    "bash",
    "sh",
    "zsh",
    "dash",
    "ksh",
    "fish",
    "eval",
    "source",
    ".",
    "xargs",
    "exec",
    "chmod",
})
_WRAPPERS = frozenset({
    "env",
    "sudo",
    "doas",
    "nice",
    "nohup",
    "command",
    "builtin",
    "time",
    "timeout",
    "stdbuf",
    "coproc",
})
_ASSIGNMENT = re.compile(r"[A-Za-z_]\w*=")
_PIPE_TARGET_WINDOW = 512
# Commands a pipe may feed that only print, count or store what they read; any
# other command a pipe feeds may run it.
_FILTERS = frozenset({
    "base64",
    "cat",
    "column",
    "comm",
    "cut",
    "egrep",
    "expand",
    "fgrep",
    "fmt",
    "fold",
    "grep",
    "head",
    "jq",
    "less",
    "more",
    "nl",
    "od",
    "paste",
    "rev",
    "rg",
    "sort",
    "tac",
    "tail",
    "tee",
    "tr",
    "uniq",
    "wc",
    "xxd",
})
_BLIND_CONTINUATION = re.compile(r"(?<!\\)((?:\\\\)*)\\\n")
_MENTIONS_GIT = re.compile(r"\bgit\b", re.IGNORECASE)
_PUSH_WORD = re.compile(r"\b(?:push|send-pack)\b", re.IGNORECASE)
# Only plain words, whitespace and periods. Quotes, expansions, options,
# assignments and globs all keep the full scan. Of the remaining words, push
# and config can still earn a hold, and eval can recurse to the depth limit.
_NON_PROSE_HEREDOC = re.compile(
    r"[^a-z .\t\n]|\b(?:push|config|eval)\b", re.IGNORECASE | re.ASCII
)
_PLAIN_CAT_HEREDOC_HEADER = re.compile(
    r"cat[ \t]+>[ \t]*[a-zA-Z0-9_][a-zA-Z0-9_.-]*[ \t]+<<'([a-zA-Z0-9_]+)'\n"
)
# Commands whose --no-verify skips the repo's hooks, and for those where ``-n``
# means the same, their short options that take the next word as a value.
_HOOK_RUNNING = frozenset({
    "commit",
    "push",
    "merge",
    "pull",
    "am",
    "rebase",
    "cherry-pick",
    "revert",
})
_NO_VERIFY_OPTION = frozenset({"commit", "push", "merge", "pull", "am", "rebase"})
_SHORT_NO_VERIFY_VALUES = {"commit": "mFCct", "am": "Cp"}
# Short options whose value is optional and attached (``-uno``, ``-S<keyid>``).
_SHORT_ATTACHED_VALUES = {"commit": "uS", "am": "S"}
_MERGE_LONG_WITH_VALUE = frozenset({"--message", "--file"})
_MERGE_SHORT_WITH_VALUE = "mF"
# Git commands that neither push nor run other commands: a mention of push in
# their arguments is a search pattern, a message or a path.
_NEITHER_PUSHES_NOR_RUNS = frozenset({
    "add",
    "am",
    "blame",
    "branch",
    "cat-file",
    "checkout",
    "commit",
    "describe",
    "diff",
    "grep",
    "log",
    "ls-files",
    "ls-tree",
    "merge",
    "merge-base",
    "pull",
    "reflog",
    "restore",
    "rev-list",
    "rev-parse",
    "shortlog",
    "show",
    "show-ref",
    "stash",
    "status",
    "switch",
    "tag",
})
# Options that make such a command run another one; git takes any unambiguous
# prefix of a long option, and ``-O`` may sit in a bundle of short ones.
_RUNS_A_COMMAND = (
    "--open-files-in-pager",
    "--exec-path",
    "--upload-pack",
    "--receive-pack",
)
# A push's own --no-verify is read by ``_skips_hooks``, so only an option that
# runs a command makes a mention of skipping hooks in it count.
_READ_FOR_HOOKS = _NEITHER_PUSHES_NOR_RUNS | {"push", "cherry-pick", "revert"}
_SHORT_RUNS_A_COMMAND = re.compile(r"-[A-Za-z0-9]*O")
_COMMIT_LONG_WITH_VALUE = frozenset({
    "--message",
    "--file",
    "--author",
    "--date",
    "--template",
    "--reuse-message",
    "--reedit-message",
    "--fixup",
    "--squash",
    "--cleanup",
    "--trailer",
    "--pathspec-from-file",
})
_LONG_VALUE_OPTIONS = {
    "commit": _COMMIT_LONG_WITH_VALUE,
    "merge": _MERGE_LONG_WITH_VALUE,
}
_HOOK_SHORT_VALUE_OPTIONS = {
    **_SHORT_NO_VERIFY_VALUES,
    "merge": _MERGE_SHORT_WITH_VALUE,
}
_NO_VERIFY_FLAG = re.compile(r"--no-v(?:e(?:r(?:i(?:fy?)?)?)?)?(?![\w-])")
_SHORT_NO_VERIFY_CMD = re.compile(r"\b(?:commit|am)\b", re.IGNORECASE)
_SHORT_NO_VERIFY_FLAG = re.compile(r"\s-[A-Za-z0-9]*n")
# Variables that point git at other config, or another git, which can turn a
# plain push into a mirror push.
_REDIRECTING_VARIABLES = r"GIT_\w*|HOME|XDG_CONFIG_HOME|PATH"
_GIT_REDIRECTS = re.compile(rf"(?<![\w$])(?:{_REDIRECTING_VARIABLES})=")
# Those, and the editors git runs, which can run a commit that skips hooks.
_HOOK_REDIRECTS = re.compile(rf"(?<![\w$])(?:{_REDIRECTING_VARIABLES}|EDITOR|VISUAL)=")
# Hook runners' own switches that turn every hook off.
_HOOKS_SWITCHED_OFF = re.compile(
    r"(?<![\w$])(?:(?:HUSKY|LEFTHOOK)=['\"]?(?:0|false)"
    r"|HUSKY_SKIP_HOOKS=['\"]?(?:1|true))\b",
    re.IGNORECASE,
)
_HOOK_RUNNING_WORD = re.compile(
    r"\b(?:commit|push|merge|pull|am|rebase|cherry-pick|revert)\b", re.IGNORECASE
)
_NO_VERIFY_COMMAND_WORD = re.compile(
    r"\b(?:commit|push|merge|pull|am|rebase)\b", re.IGNORECASE
)
# A variable set on the line and its value; git runs commands some name
# (``PAGER``, ``LESSOPEN``, ``EDITOR``, ``VISUAL``).
_ASSIGNED = re.compile(
    r"""(?:^|(?<=[\s;&|(]))([A-Za-z_]\w*)="""
    r"""((?:\$?'[^']*'|"(?:[^"\\]|\\.)*"|(?:\\.|[^\s'";&|()\\])+)+)"""
)
_ARRAY_ASSIGNED = re.compile(r"(?:^|(?<=[\s;&|(]))([A-Za-z_]\w*)=\(([^)]*)\)")
_ENV_ALIAS = re.compile(
    r"\bGIT_CONFIG_(?:KEY_\d+|PARAMETERS)=.*(?<![\w.])(?:alias|include(?:if)?)\.",
    re.DOTALL | re.IGNORECASE,
)


_POWERSHELL_QUOTES = re.compile(r"['\"‘’‚‛“”„`]+")
_POWERSHELL_SMART_QUOTES = frozenset("‘’‚‛“”„")
_POWERSHELL_SPLAT = re.compile(r"@(?:\w+:)?\w+")
_POWERSHELL_ASSIGN_OPS = frozenset({"=", "+=", "-=", "*=", "/=", "%="})
_POWERSHELL_COMMENT_OR_QUOTED = re.compile(
    r"""<#.*?#>|['‘’‚‛](?:''|[^'‘’‚‛])*['‘’‚‛]|["“”„](?:""|[^"“”„])*["“”„]""", re.DOTALL
)


def _is_powershell_dynamic(word: str) -> bool:
    return isinstance(word, PowerShellArgument) and word.dynamic


def _is_powershell_splat(word: str) -> bool:
    return (
        _is_powershell_dynamic(word) and _POWERSHELL_SPLAT.fullmatch(word) is not None
    )


def _strip_powershell_prefixes(words: list[str]) -> list[str]:
    while words:
        if words[0] in {"&", "."} or words[0].casefold() == "return":
            words = words[1:]
            continue
        if words[1:2] and words[1] in _POWERSHELL_ASSIGN_OPS:
            words = words[2:]
            continue
        if (
            words[2:3]
            and words[0].startswith("[")
            and words[0].endswith("]")
            and words[2] in _POWERSHELL_ASSIGN_OPS
        ):
            words = words[3:]
            continue
        break
    return words


def _powershell_words(statement: str) -> list[str]:
    words = split_powershell_arguments(statement, quoted_stop_parsing=False)
    return _unwrap_command(_strip_powershell_prefixes(words))


def _has_powershell_syntax(text: str) -> bool:
    return (
        "`" in text or "<#" in text or any(c in _POWERSHELL_SMART_QUOTES for c in text)
    )


def _powershell_decoded_command(
    command: str, *, quoted_stop_parsing: bool = False
) -> str:
    statements = split_powershell_commands(
        command, quoted_stop_parsing=quoted_stop_parsing
    )
    piped = powershell_pipeline_inputs(command, quoted_stop_parsing=quoted_stop_parsing)
    pieces: list[str] = []
    for index, statement in enumerate(statements):
        text = (
            shlex.join(
                str(word)
                for word in split_powershell_arguments(
                    statement, quoted_stop_parsing=quoted_stop_parsing
                )
            )
            if _has_powershell_syntax(statement)
            or (quoted_stop_parsing and "%" in statement)
            else statement
        )
        if not text:
            continue
        if pieces:
            pieces.append(" | " if piped[index] else "; ")
        pieces.append(text)
    return "".join(pieces)


def _scan_holds(text: str) -> list[GitHold]:
    joined = _joined(text)
    # The scanner knows no heredocs, $'...' or backquotes; joining blindly too
    # covers a stray quote that throws it off.
    blind = _BLIND_CONTINUATION.sub(r"\1", text)
    return _holds(joined) + (_holds(blind) if blind != joined else [])


def git_hold(command: str, *, powershell: bool = False) -> GitHold | None:
    """The hold for the riskiest git call in ``command``, or ``None``.

    PowerShell statements are also lexed with PowerShell rules so backtick
    escapes, parenthesised expressions, variables and splats (``git pu`sh``,
    ``git ('pu'+'sh')``, ``git $s``, ``git @a``) are decoded or held as
    unreadable without misclassifying quoted parentheses or escapes in a
    commit message.
    """
    ps_hold = _powershell_hold(command) if powershell else None
    if ps_hold is not None and _always_asks_a_push(ps_hold):
        return ps_hold
    holds: list[GitHold] = []
    decoded_ps: str | None = None
    if powershell and _has_powershell_syntax(command):
        decoded_ps = _powershell_decoded_command(command)
        holds.extend(_scan_holds(decoded_ps))
    if powershell and "-" in command and "%" in command:
        decoded_stop = _powershell_decoded_command(command, quoted_stop_parsing=True)
        if decoded_stop not in {command, decoded_ps}:
            holds.extend(_scan_holds(decoded_stop))
    if not (powershell and "`" in command):
        holds.extend(_scan_holds(command))
    if ps_hold is not None:
        holds.append(ps_hold)
    return next(
        (hold for hold in holds if _always_asks_a_push(hold)),
        next(
            (hold for hold in holds if not hold.can_remember),
            holds[0] if holds else None,
        ),
    )


def _powershell_dynamic_git(word: str) -> bool:
    if not _is_powershell_dynamic(word) or word.startswith("{"):
        return False
    collapsed = _POWERSHELL_QUOTES.sub("", word).replace("+", "")
    return re.search(r"\bgit(?:\.exe)?\b", collapsed, re.IGNORECASE) is not None


def _powershell_hold(command: str) -> GitHold | None:
    stripped = _POWERSHELL_QUOTES.sub("", command).replace("+", "")
    has_git_text = re.search(r"\bgit\b", stripped, re.IGNORECASE) is not None
    if not has_git_text and "`u{" not in command.casefold():
        return None
    holds: list[GitHold] = []
    for statement in split_powershell_commands(command, quoted_stop_parsing=False):
        words = _powershell_words(statement)
        if not words:
            continue
        if _powershell_dynamic_git(words[0]):
            return _UNREADABLE_HOLD
        if _name(words[0]) != "git":
            continue
        hold = _powershell_statement_hold(words, statement)
        if hold is not None:
            holds.append(hold)
    return next(
        (hold for hold in holds if _always_asks_a_push(hold)),
        next(
            (hold for hold in holds if not hold.can_remember),
            holds[0] if holds else None,
        ),
    )


def _powershell_statement_hold(words: list[str], statement: str) -> GitHold | None:
    index = 1
    while index < len(words) and words[index].startswith("-"):
        if _is_powershell_dynamic(words[index]):
            return _UNREADABLE_HOLD
        if words[index] in _GIT_OPTIONS_WITH_VALUE:
            if index + 1 < len(words) and _is_powershell_dynamic(words[index + 1]):
                return _UNREADABLE_HOLD
            index += 2
        else:
            index += 1
    if index >= len(words):
        return None
    subcommand = words[index]
    name = subcommand.casefold()
    args = words[index + 1 :]
    if _is_powershell_dynamic(subcommand) or (
        name == "push" and any(_is_powershell_dynamic(word) for word in args)
    ):
        return _UNREADABLE_HOLD
    return (
        _powershell_hook_hold(name, args, statement)
        if name in _NO_VERIFY_OPTION
        else None
    )


def _powershell_dollar_in_value(name: str, word: str) -> bool:
    dollar = word.index("$")
    if dollar == 0:
        return False
    if word.startswith("--"):
        return "=" in word and word.index("=") < dollar
    if not word.startswith("-"):
        return True
    value_flags = (
        _SHORT_NO_VERIFY_VALUES.get(name, "")
        + _SHORT_ATTACHED_VALUES.get(name, "")
        + (_MERGE_SHORT_WITH_VALUE if name == "merge" else "")
    )
    return any(flag in value_flags for flag in word[1:dollar])


def _powershell_has_unquoted_dollar_after_git(statement: str) -> bool:
    bare = _POWERSHELL_COMMENT_OR_QUOTED.sub(" ", statement)
    match = re.search(r"\bgit(?:\.exe)?\b", bare, re.IGNORECASE)
    return match is not None and "$" in bare[match.end() :]


def _powershell_hook_hold(name: str, args: list[str], statement: str) -> GitHold | None:
    if not any(_is_powershell_dynamic(word) for word in args):
        return None
    if any(
        _is_powershell_splat(word)
        or (_is_powershell_dynamic(word) and word.startswith(("(", "{", "@(")))
        for word in args
    ):
        return _UNREADABLE_HOOKS_HOLD
    if _powershell_has_unquoted_dollar_after_git(statement):
        return _UNREADABLE_HOOKS_HOLD
    dynamic_indices: set[int] = set()
    substituted: list[str] = []
    for i, word in enumerate(args):
        if (
            _is_powershell_dynamic(word)
            and "$" in word
            and word[:1] in {"$", "-"}
            and not _powershell_dollar_in_value(name, word)
        ):
            dynamic_indices.add(i)
            substituted.append(_NO_VERIFY)
        else:
            substituted.append(str(word))
    if dynamic_indices and _skips_hooks(
        (name, substituted), only_indices=dynamic_indices
    ):
        return _UNREADABLE_HOOKS_HOLD
    return None


def _always_asks_a_push(hold: GitHold) -> bool:
    return hold.kind == "risky_push" and not hold.can_remember


@dataclass(frozen=True, slots=True)
class _Push:
    force: bool = False
    lease: bool = False
    every_branch: str | None = None
    prune: bool = False
    delete: bool = False
    glob: bool = False
    refspecs: tuple[ShellArgument | str, ...] = ()


_UNREADABLE_HOLD = GitHold(
    reason="This command cannot be read, and it may push with git; such pushes "
    "are always asked about."
)
_ALIAS_HOLD = GitHold(
    reason="This command sets a git alias or includes a config file, so what it "
    "runs cannot be read."
)
_SKIPS_HOOKS_HOLD = GitHold(
    reason="This skips the repo's hooks.", can_remember=True, kind="skipped_hooks"
)
_UNREADABLE_HOOKS_HOLD = GitHold(
    reason="This command cannot be read, and it may skip the repo's hooks; such "
    "commands are always asked about.",
    kind="skipped_hooks",
)
_CONFIG_HOLD = GitHold(
    reason="Git config that sets an alias, an include, push defaults, or a "
    "remote's push refspec, mirror, URL or remote program changes what later "
    "pushes send or run; it is always asked about."
)
_RUN_TIME_REASON = (
    "This push names an option or a branch only when it runs, so it is asked about."
)
# Settings that change what a later, plainly worded push sends.
_PUSH_SETTING = re.compile(
    r"(?:alias|include|includeif|push)(?:\..*)?"
    r"|remote\..+\.(?:push|mirror|receivepack|uploadpack|url|pushurl)",
    re.IGNORECASE | re.DOTALL,
)
_CONFIG_READS = frozenset({
    "--get",
    "--get-all",
    "--get-regexp",
    "--get-urlmatch",
    "--get-color",
    "--get-colorbool",
    "-l",
    "--list",
    "get",
    "list",
})
_CONFIG_WRITES = frozenset({
    "--add",
    "--replace-all",
    "--unset",
    "--unset-all",
    "--rename-section",
    "--remove-section",
    "set",
    "unset",
    "rename-section",
    "remove-section",
})
_CONFIG_EDITS = frozenset({"-e", "--edit", "edit"})
_CONFIG_OPTIONS_WITH_VALUE = frozenset({
    "-f",
    "--file",
    "--blob",
    "--type",
    "--default",
    "--comment",
    "--value",
})
_QUOTED_VARIABLE = re.compile(r'"\$(?:[A-Za-z_]\w*|\{[A-Za-z_]\w*\})"')
_RUN_TIME_PARTS = frozenset({
    "simple_expansion",
    "expansion",
    "command_substitution",
    "process_substitution",
    "arithmetic_expansion",
})
# A word known only when the push runs.
_RUN_TIME = "\0"


def _line_holds(command: str, *, mentions: bool) -> list[GitHold]:
    """Holds the line earns as a whole: an alias set through ``GIT_CONFIG_*``,
    and variables that redirect git or name a push or a skip of the hooks.
    """
    holds: list[GitHold] = []
    if _ENV_ALIAS.search(command):
        holds.append(_ALIAS_HOLD)
    if (_GIT_REDIRECTS.search(command) and mentions) or any(
        _mentions_push(value) for value in _assigned_values(command)
    ):
        holds.append(_UNREADABLE_HOLD)
    if (
        _HOOK_REDIRECTS.search(command) and _mentions_skipped_hooks_flag(command)
    ) or any(_mentions_skipped_hooks(value) for value in _assigned_values(command)):
        holds.append(_UNREADABLE_HOOKS_HOLD)
    return holds


def _command_may_run_text(command: str) -> bool:
    return _may_run_text(_HEREDOC.sub(r"\1\5", command))


def _lazy_may_run_text(command: str) -> Callable[[], bool]:
    cached: bool | None = None

    def get() -> bool:
        nonlocal cached
        if cached is None:
            cached = _command_may_run_text(command)
        return cached

    return get


def _holds(command: str, *, depth: int = 0) -> list[GitHold]:
    analysis = analyze_shell_command(command)
    broken = bool(_UNREADABLE.intersection(analysis.approval_reasons))
    may_run_text = _lazy_may_run_text(command)
    # Use the original order for whole-line mentions, but classify each identical
    # part only once against the same full command.
    parts = {
        part: shell_arguments(part) for part in dict.fromkeys(analysis.command_parts)
    }
    mentions = _mentions_push(command) or _mentions_push(
        "\n".join(" ".join(parts[part]) for part in analysis.command_parts)
    )
    holds = _line_holds(command, mentions=mentions)
    runs_hooks = False
    for part, tokens in parts.items():
        if not tokens:
            continue
        if _ansi_c_quoted(part) and _MENTIONS_GIT.search(part):
            call = _subcommand(tokens)
            holds.append(
                _UNREADABLE_HOOKS_HOLD
                if call is not None and call[0] in _HOOK_RUNNING - {"push"}
                else _UNREADABLE_HOLD
            )
            continue
        push = _push(tokens)
        if push is not None:
            hold = _hold(push)
            if hold is not None:
                holds.append(hold)
        elif _defines_alias(tokens):
            holds.append(_ALIAS_HOLD)
        call = _subcommand(tokens)
        is_config = call is not None and call[0] == "config"
        if is_config and _config_changes_pushes(tokens):
            holds.append(_CONFIG_HOLD)
        elif is_config and _runs_nothing(tokens) and _reads_config(tokens):
            pass
        elif push is None and not _defines_alias(tokens):
            holds.extend(
                _extra_push_or_nested_holds(
                    part, tokens, call, command, depth=depth, may_run_text=may_run_text
                )
            )
        if _skips_hooks(call):
            holds.append(_SKIPS_HOOKS_HOLD)
        elif not _reads_only(
            tokens, call, command, _READ_FOR_HOOKS, may_run_text=may_run_text
        ) and (
            _mentions_skipped_hooks(part)
            or (call is not None and any(_token_skips_hooks(token) for token in tokens))
        ):
            holds.append(_UNREADABLE_HOOKS_HOLD)
        if (
            call is not None
            and call[0] in _HOOK_RUNNING
            and _has_option_glob(tokens, call)
        ):
            holds.append(_UNREADABLE_HOOKS_HOLD)
        runs_hooks = (
            runs_hooks
            or _runs_hook_command(tokens)
            or (call is None and _mentions_after_git_on_line(part, _HOOK_RUNNING_WORD))
        )
    holds.extend(_hook_holds(command, runs_hooks=runs_hooks))
    holds.extend(_run_time_holds(command))
    # A hold that can be remembered must not hide an unread push.
    unread = command if broken else _runnable_bodies(command, may_run_text=may_run_text)
    unread_mentions_push = _mentions_push(unread)
    holds.extend(
        _unread_glob_or_heredoc_holds(
            command,
            unread,
            broken=broken,
            depth=depth,
            may_run_text=may_run_text,
            mentions_push=unread_mentions_push,
        )
    )
    if unread_mentions_push and not any(_always_asks_a_push(hold) for hold in holds):
        holds.append(_UNREADABLE_HOLD)
    elif (
        all(hold.can_remember for hold in holds)
        and (not broken or not holds)
        and _mentions_skipped_hooks(unread)
    ):
        holds.append(_UNREADABLE_HOOKS_HOLD)
    if (
        runs_hooks
        and _ASSIGNS in analysis.approval_reasons
        and _HOOKS_SWITCHED_OFF.search(command)
    ):
        holds.append(_SKIPS_HOOKS_HOLD)
    return holds


def _joined(command: str) -> str:
    """``command`` with the backslash-newlines the shell joins removed: those
    outside single quotes and comments, not escaped by a backslash.
    """
    if "\\\n" not in command:
        return command
    out: list[str] = []
    quote = ""
    index = 0
    while index < len(command):
        char = command[index]
        pair = command[index : index + 2]
        if quote == "'":
            quote = "" if char == "'" else quote
        elif char == "\\":
            if pair != "\\\n":
                out.append(pair)
            index += 2
            continue
        elif char == '"' or (char == "'" and not quote):
            quote = "" if quote == char else char
        elif char == "#" and not quote and (not out or out[-1][-1] in _WORD_ENDS):
            end = command.find("\n", index)
            end = len(command) if end < 0 else end
            out.append(command[index:end])
            index = end
            continue
        out.append(char)
        index += 1
    return "".join(out)


def _runnable_bodies(
    command: str, *, may_run_text: Callable[[], bool] | None = None
) -> str:
    """The heredoc bodies on the line that something may run: all but those
    git reads as a message, unless the line could run those too. The whole
    line when its heredocs cannot be told apart.
    """
    found = list(_HEREDOC.finditer(command))
    if len(found) != len(_HEREDOC_START.findall(command)):
        return command
    bodies: list[str] = []
    messages: list[str] = []
    for match in found:
        line = command[command.rfind("\n", 0, match.start()) + 1 : match.start()]
        owner = re.split(r"[;&|(]", line)[-1]
        body = command[match.end(1) : match.start(5)]
        (messages if _READS_DATA.search(owner) else bodies).append(body)
    if messages and (
        _command_may_run_text(command) if may_run_text is None else may_run_text()
    ):
        bodies += messages
    return "\n".join(bodies)


def _assigned_values(command: str) -> list[str]:
    values: list[str] = []
    for _, value in _assigned(command):
        values.append(value)
        stripped = re.sub(r"\$'|['\"]", "", value)
        if stripped != value:
            values.append(stripped)
    return values


def _decode_assigned_value(raw: str) -> str:
    characters = _quoted_characters(raw)
    if characters is not None:
        return "".join(char for char, _ in characters)
    return re.sub(r"\$'|['\"]", "", re.sub(r"\\(.)", r"\1", raw))


def _assigned(command: str) -> list[tuple[str, str]]:
    """Each variable set on the line, with its value as the shell reads it."""
    return [
        (match.group(1), _decode_assigned_value(match.group(2)))
        for match in _ASSIGNED.finditer(command)
    ] + [
        (match.group(1), match.group(2)) for match in _ARRAY_ASSIGNED.finditer(command)
    ]


def _expands_a_hook_skip(command: str) -> bool:
    """Whether a hook-running call on the line may skip hooks through an
    expansion. An unquoted expansion, or one with default or alternate text
    (``${X:-…}``), is not read: the call is held. A quoted expansion of a
    variable the line set is read with each value the line gives it, in
    command order, as the call's literal arguments are; a word that stays
    unknown is held where an option could go.
    """
    values: dict[str, list[list[str]]] = {}
    for match in _ASSIGNED.finditer(command):
        values.setdefault(match.group(1), []).append(_value_words(match.group(2))[:1])
    for match in _ARRAY_ASSIGNED.finditer(command):
        values.setdefault(match.group(1), []).append(_value_words(match.group(2)))
    root = parse_bash(command.encode()).root_node
    for node in walk(root):
        value = node.child_by_field_name("value")
        name = node.child_by_field_name("name")
        if (
            node.type == "variable_assignment"
            and value
            and name
            and (value.type == "command_substitution")
        ):
            values.setdefault(node_text(name), []).append([
                _NO_OPTION if _prints_no_option(value) else _RUN_TIME
            ])
    for node in walk(root):
        if node.type != "command" or not _VARIABLE.search(node_text(node)):
            continue
        calls = _hook_calls_in(node)
        if not calls:
            continue
        arguments = command_arguments(node)
        if all(decoded_word(argument) is not None for argument in arguments):
            continue
        if any(_expands_unread(argument) for argument in arguments):
            return True
        text = node_text(node)
        names = [name for name in values if _references(text, name)]
        choices = list(itertools.product(*(values[name] for name in names)))
        if len(choices) > _MAX_VALUE_CHOICES:
            return True
        for choice in choices:
            chosen = dict(zip(names, choice, strict=True))
            call_arguments = _git_arguments(node, arguments)
            words, expanded = _expanded_call_words(call_arguments, chosen)
            if any(
                _skips_hooks((subcommand, words), only_indices=expanded)
                for subcommand in calls
            ):
                return True
    return False


def _expanded_call_words(
    call_arguments: list[Node] | None, chosen: dict[str, list[str]]
) -> tuple[list[str], set[int] | None]:
    if call_arguments is None:
        raw = " ".join(" ".join(v) for v in chosen.values()).split()
        return raw, None
    words: list[str] = []
    expanded: set[int] = set()
    for argument in call_arguments:
        is_expanded = decoded_word(argument) is None
        for word in _argument_words(argument, chosen):
            if is_expanded:
                expanded.add(len(words))
            words.append(word)
    return words, expanded


_VARIABLE = re.compile(r"[$`]")
# A command substitution of these git reads, with only these options, prints
# names or object IDs, never an option: ``rev-parse`` prints back an option it
# does not know, and others print text an option names (``--format``).
_NO_OPTION_READS = {
    "rev-parse": r"--abbrev-ref|--short(?:=\d+)?|--verify|-q|--quiet"
    r"|--symbolic-full-name|--show-toplevel|--git-dir",
    "merge-base": r"--fork-point|--all",
    "describe": r"--tags|--all|--always|--abbrev=\d+",
    "symbolic-ref": r"--short|-q|--quiet",
    "rev-list": r"--count|-\d+|-n\s*\d+|--max-count=\d+",
    "branch": r"--show-current",
}
_PRINTS_NO_OPTION = re.compile(
    r"[ \t]*git[ \t]+(?:"
    + "|".join(
        rf"{name}(?:[ \t]+(?:{options}|[^\s|;&<>`$'\"\\-][^\s|;&<>`$'\"\\]*))*"
        for name, options in _NO_OPTION_READS.items()
    )
    + r")[ \t]*"
)
_NO_OPTION = "\2"
_DEFAULT_TEXT = re.compile(r"\$\{[#!]?\w+(?:\[[^]]*\])?:?[-=+]")
_EXPANSION = re.compile(
    r'"\$(?:(?P<bare>[A-Za-z_]\w*)'
    r'|\{(?P<name>[A-Za-z_]\w*)(?:\[(?P<index>[@*]|\d+)\])?\})"'
)
_MAX_VALUE_CHOICES = 64
_UNREADABLE_WORD = "\1"
_NO_VERIFY = "--no-verify"


def _prints_no_option(substitution: Node) -> bool:
    body = node_text(substitution)
    body = body[2:-1] if body.startswith("$(") else body[1:-1]
    return bool(_PRINTS_NO_OPTION.fullmatch(body))


def _raw_glob_matches_git(node: Node, *, allow_bare_star: bool) -> bool:
    chars = _quoted_characters(node_text(node))
    if chars is None:
        return False
    text = "".join(char for char, _ in chars)
    live = frozenset(
        i for i, (char, quoted) in enumerate(chars) if not quoted and char in "*?["
    )
    return _glob_pattern_matches(
        text, live, _GIT_TARGETS, basename=True, allow_bare_star=allow_bare_star
    )


def _git_arguments(command: Node, arguments: list[Node]) -> list[Node] | None:
    """The arguments of the git call a command runs, itself or through a
    wrapper (``env``, ``command``…); ``None`` for any other command.
    """
    name_node = command.child_by_field_name("name")
    name = _name_of(command)
    if name == "git" or (
        name_node is not None and _raw_glob_matches_git(name_node, allow_bare_star=True)
    ):
        return arguments
    is_wrapper = name in _WRAPPERS or name in _WRAPPER_SPECS or name == "xargs"
    for index, argument in enumerate(arguments):
        word = decoded_word(argument)
        if is_wrapper and word is not None and _name(word) == "git":
            return arguments[index + 1 :]
        if _raw_glob_matches_git(argument, allow_bare_star=False):
            return arguments[index + 1 :]
    return None


def _expands_unread(argument: Node) -> bool:
    """Whether an argument has an expansion outside double quotes, or one with
    default or alternate text.
    """
    if _DEFAULT_TEXT.search(node_text(argument)):
        return True
    pending = [argument]
    while pending:
        node = pending.pop()
        if node.type in _RUN_TIME_PARTS:
            return True
        if node.type not in {"string", "raw_string", "ansi_c_string"}:
            pending.extend(node.children)
    return False


def _references(text: str, name: str) -> bool:
    return bool(re.search(rf"\$(?:{name}\b|\{{{name}\b)", text))


def _expanded_words(match: re.Match[str], value: list[str]) -> list[str]:
    words = [_UNREADABLE_WORD if word == _RUN_TIME else word for word in value]
    index = match.group("index")
    if index is not None and index.isdigit():
        return words[int(index) : int(index) + 1]
    return words if index == "@" else [" ".join(words)]


def _literal_prefix(node: Node) -> str:
    if (literal := decoded_word(node)) is not None:
        return literal
    if node.type == "concatenation":
        parts: list[str] = []
        for child in node.children:
            if (literal := decoded_word(child)) is not None:
                parts.append(literal)
            else:
                parts.append(_literal_prefix(child))
                break
        return "".join(parts)
    if node.type == "string":
        parts = []
        for child in node.children:
            if child.type == '"':
                continue
            if child.type == "string_content":
                chars = _quoted_characters(f'"{node_text(child)}"')
                if chars is None:
                    break
                parts.append("".join(c for c, _ in chars))
            else:
                break
        return "".join(parts)
    return ""


def _unset_word(argument: Node) -> str:
    """A word that uses no line variable: unknown, but an option only when a
    command substitution in it may print one.
    """
    prefix = _literal_prefix(argument)
    substitutions = [
        node for node in walk(argument) if node.type == "command_substitution"
    ]
    if all(_prints_no_option(node) for node in substitutions):
        return f"{prefix}{_RUN_TIME}"
    return f"{prefix}{_UNREADABLE_WORD}"


def _argument_words(argument: Node, values: dict[str, list[str]]) -> list[str]:
    """The words a quoted argument of a git call gives once the line's
    variables are put in. A word known only at run time reads as no option,
    unless it uses a line variable and cannot be read.
    """
    literal = decoded_word(argument)
    if literal is not None:
        return [literal]
    text = node_text(argument)
    match = _EXPANSION.fullmatch(text)
    name = match and (match.group("bare") or match.group("name"))
    if match is not None and name in values:
        return _expanded_words(match, values[name])
    if text.lstrip('"')[:1] not in {"", "$", "`", "-", "\\", "'"}:
        return [_RUN_TIME]
    used = [name for name in values if _references(text, name)]
    if not used:
        return [_unset_word(argument)]
    for name in used:
        text = re.sub(
            rf"\$(?:{name}\b|\{{{name}(?:\[[^]]*\])?\}})",
            lambda _, name=name: " ".join(values[name]),
            text,
        )
    characters = None if re.search(r"[$`\0]", text) else _quoted_characters(text)
    if characters is None:
        return [f"{_literal_prefix(argument)}{_UNREADABLE_WORD}"]
    return ["".join(char for char, _ in characters)]


def _value_words(value: str) -> list[str]:
    """The words of an assigned value as the shell decodes them; a word that
    expands something reads as no option.
    """
    root = parse_bash(f"x {value}".encode()).root_node
    command = next((node for node in walk(root) if node.type == "command"), None)
    if command is None:
        return [_RUN_TIME]
    words = []
    for word in command_arguments(command):
        literal = decoded_word(word)
        if literal is None and not any(
            node.type in _RUN_TIME_PARTS for node in walk(word)
        ):
            characters = _quoted_characters(node_text(word))
            literal = None if characters is None else "".join(c for c, _ in characters)
        words.append(_RUN_TIME if literal is None else literal)
    return words


def _name_of(command: Node) -> str | None:
    name = command.child_by_field_name("name")
    program = (
        decoded_word(name.named_children[0]) if name and name.named_children else None
    )
    return None if program is None else _name(program)


def _git_call(
    command: Node, *, include_wrappers: bool = False
) -> tuple[str, list[str]] | None:
    if include_wrappers:
        arguments = _git_arguments(command, command_arguments(command))
        if arguments is None:
            return None
    else:
        if _name_of(command) != "git":
            return None
        arguments = command_arguments(command)
    words = ["git"] + [
        literal if (literal := decoded_word(word)) is not None else _RUN_TIME
        for word in arguments
    ]
    return _subcommand(words)


def _hook_holds(command: str, *, runs_hooks: bool) -> list[GitHold]:
    found: list[GitHold] = []
    if _ast_skips_hooks(command):
        found.append(_SKIPS_HOOKS_HOLD)
        runs_hooks = True
    if runs_hooks and _expands_a_hook_skip(command):
        found.append(_UNREADABLE_HOOKS_HOLD)
    return found


def _ast_skips_hooks(command: str, *, include_wrappers: bool = False) -> bool:
    root = parse_bash(command.encode("utf-8")).root_node
    return any(
        node.type == "command"
        and _skips_hooks(_git_call(node, include_wrappers=include_wrappers))
        for node in walk(root)
    )


def _hook_calls_in(command: Node) -> frozenset[str] | set[str]:
    """The git commands with a ``--no-verify`` option a command may be: its own
    subcommand for a git call, or any of them for text that may hold one
    (``bash -c "git commit …"``).
    """
    call_arguments = _git_arguments(command, command_arguments(command))
    if call_arguments is None:
        if _mentions_after_git_on_line(node_text(command), _NO_VERIFY_COMMAND_WORD):
            return _NO_VERIFY_OPTION
        return set()
    words = ["git"] + [
        literal if (literal := decoded_word(word)) is not None else _RUN_TIME
        for word in call_arguments
    ]
    call = _subcommand(words)
    if call is None:
        return set()
    if call[0] in _NO_VERIFY_OPTION:
        return {call[0]}
    chars = _quoted_characters(call[0])
    if chars is not None:
        text = "".join(char for char, _ in chars)
        live = frozenset(
            i for i, (char, quoted) in enumerate(chars) if not quoted and char in "*?["
        )
        return {
            target
            for target in _NO_VERIFY_OPTION
            if _glob_pattern_matches(text, live, (target,))
        }
    return set()


def _mentions_push(text: str) -> bool:
    match = _MENTIONS_GIT.search(text)
    return match is not None and _PUSH_WORD.search(text, match.end()) is not None


def _mentions_after_git_on_line(text: str, pattern: re.Pattern[str]) -> bool:
    for line in text.splitlines():
        match = _MENTIONS_GIT.search(line)
        if match is not None and pattern.search(line, match.end()) is not None:
            return True
    return False


def _is_command_separator(text: str, index: int) -> bool:
    char = text[index]
    if char == ";":
        return True
    if char == "&":
        return (index == 0 or text[index - 1] not in "<>") and text[
            index + 1 : index + 2
        ] != ">"
    if char == "|":
        return index == 0 or text[index - 1] != ">"
    return False


def _split_unquoted_commands(text: str) -> list[str]:
    segments: list[str] = []
    start = 0
    quote = ""
    brace_depth = 0
    paren_depth = 0
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char == "\n":
            segments.append(text[start:index])
            start = index + 1
            quote = ""
            brace_depth = 0
            paren_depth = 0
        elif quote == "'":
            if char == "'":
                quote = ""
        elif char == "\\":
            index += 2
            continue
        elif char == '"' or (char == "'" and not quote):
            quote = "" if quote == char else char
        elif not quote and text.startswith("${", index):
            brace_depth += 1
            index += 2
            continue
        elif not quote and brace_depth > 0 and char == "}":
            brace_depth -= 1
        elif not quote and text.startswith("$(", index):
            paren_depth += 1
            index += 2
            continue
        elif not quote and paren_depth > 0 and char == "(":
            paren_depth += 1
        elif not quote and paren_depth > 0 and char == ")":
            paren_depth -= 1
        elif not quote and brace_depth == 0 and paren_depth == 0:
            if char == "#" and (index == 0 or text[index - 1] in _WORD_ENDS):
                end = text.find("\n", index)
                index = length if end < 0 else end
                continue
            if _is_command_separator(text, index):
                segments.append(text[start:index])
                start = index + 1
        index += 1
    segments.append(text[start:])
    return segments


def _ast_mentions_skipped_hooks(text: str) -> bool:
    probe = re.sub(r"['\"\\]", "", text)
    git_match = _MENTIONS_GIT.search(probe)
    if git_match is None:
        return False
    tail = probe[git_match.end() :]
    if _NO_VERIFY_FLAG.search(tail) is None and (
        _SHORT_NO_VERIFY_CMD.search(tail) is None or "-" not in tail or "n" not in tail
    ):
        return False
    return _ast_skips_hooks(text, include_wrappers=True)


def _token_skips_hooks(token: str) -> bool:
    if _ast_mentions_skipped_hooks(token):
        return True
    if "=" in token and _ast_mentions_skipped_hooks(token.partition("=")[2]):
        return True
    return token.startswith("-x") and _ast_mentions_skipped_hooks(
        token.removeprefix("-x")
    )


def _mentions_skipped_hooks_flag(text: str) -> bool:
    git_match = _MENTIONS_GIT.search(text)
    if (
        git_match is not None
        and _NO_VERIFY_FLAG.search(text, git_match.end()) is not None
    ):
        return True
    if _ast_mentions_skipped_hooks(text):
        return True
    if (
        git_match is None
        or _SHORT_NO_VERIFY_CMD.search(text, git_match.end()) is None
        or _SHORT_NO_VERIFY_FLAG.search(text, git_match.end()) is None
    ):
        return False
    seen_git = False
    for segment in _split_unquoted_commands(text):
        search_from = 0
        if not seen_git:
            seg_git = _MENTIONS_GIT.search(segment)
            if seg_git is None:
                continue
            seen_git = True
            search_from = seg_git.end()
        cmd_match = _SHORT_NO_VERIFY_CMD.search(segment, search_from)
        if (
            cmd_match is not None
            and _SHORT_NO_VERIFY_FLAG.search(segment, cmd_match.end()) is not None
        ):
            return True
    return False


def _mentions_skipped_hooks(text: str) -> bool:
    return _mentions_skipped_hooks_flag(text) or (
        _HOOKS_SWITCHED_OFF.search(text) is not None
        and _mentions_after_git_on_line(text, _HOOK_RUNNING_WORD)
    )


def _run_time_holds(command: str) -> list[GitHold]:
    """Holds for a ``git push`` with a word the shell expands: its quoted
    (``$'main'``) and brace (``{main,x}``) words are read as the shell expands
    them; any other is known only at run time. A ``git`` call whose subcommand
    is known only at run time, or a program named at run time with a ``push``
    word, is held as unreadable.
    """
    root = parse_bash(command.encode("utf-8")).root_node
    assigns = any(node.type == "variable_assignment" for node in walk(root))
    holds: list[GitHold] = []
    for node in walk(root):
        if node.type != "command":
            continue
        name = node.child_by_field_name("name")
        if name is None or not name.named_children:
            continue
        words = [name.named_children[0], *command_arguments(node)]
        if all(decoded_word(word) is not None for word in words):
            continue
        tokens: list[str] = []
        unknown: list[Node] = []
        for word in words:
            expanded = _expansions(word)
            if expanded is None:
                unknown.append(word)
                tokens.append(_RUN_TIME)
            else:
                tokens.extend(expanded)
        if not tokens:
            continue
        if tokens[0] == _RUN_TIME:
            if any(token.casefold() == "push" for token in tokens[1:]):
                holds.append(_UNREADABLE_HOLD)
            continue
        call = _subcommand(tokens)
        if call is not None and call[0] == _RUN_TIME:
            holds.append(_UNREADABLE_HOLD)
            continue
        push = _push(tokens)
        if push is None:
            continue
        refspecs = tuple(spec for spec in push.refspecs if spec != _RUN_TIME)
        hold = _hold(replace(push, refspecs=refspecs))
        if hold is not None:
            holds.append(hold)
        if unknown:
            memorable = not assigns and all(
                _QUOTED_VARIABLE.fullmatch(node_text(word)) for word in unknown
            )
            holds.append(GitHold(reason=_RUN_TIME_REASON, can_remember=memorable))
    return holds


def _expansions(word: Node) -> list[str] | None:
    """The words the shell makes of ``word`` by quote removal and brace
    expansion; ``None`` when it expands a variable or runs a command.
    """
    literal = decoded_word(word)
    if literal is not None:
        return [literal]
    if any(node.type in _RUN_TIME_PARTS for node in walk(word)):
        return None
    characters = _quoted_characters(node_text(word))
    if characters is None:
        return None
    expanded = _brace_expansions(characters)
    if expanded is None:
        return None
    return ["".join(text for text, _ in result) for result in expanded]


def _quoted_characters(text: str) -> list[tuple[str, bool]] | None:
    """Each character of a word with no expansion, and whether it is quoted."""
    out: list[tuple[str, bool]] = []
    index = 0
    while index < len(text):
        if text.startswith("$'", index):
            end = index + 2
            while end < len(text) and text[end] != "'":
                end += 2 if text[end] == "\\" else 1
            if end >= len(text):
                return None
            try:
                value = codecs.decode(
                    text[index + 2 : end].encode("latin-1", "backslashreplace"),
                    "unicode_escape",
                )
            except UnicodeDecodeError:
                return None
            out.extend((char, True) for char in value)
            index = end + 1
        elif text[index] == "'":
            end = text.find("'", index + 1)
            if end < 0:
                return None
            out.extend((char, True) for char in text[index + 1 : end])
            index = end + 1
        elif text[index] == '"':
            end = index + 1
            while end < len(text) and text[end] != '"':
                if text[end] == "\\" and text[end + 1 : end + 2] in {
                    '"',
                    "\\",
                    "$",
                    "`",
                }:
                    end += 1
                out.append((text[end], True))
                end += 1
            if end >= len(text):
                return None
            index = end + 1
        elif text[index] == "\\":
            out.extend((char, True) for char in text[index + 1 : index + 2])
            index += 2
        else:
            out.append((text[index], False))
            index += 1
    return out


def _brace_expansions(
    characters: list[tuple[str, bool]],
) -> list[list[tuple[str, bool]]] | None:
    """Bash's brace expansion of the unquoted braces; ``None`` for a sequence
    (``{1..3}``).
    """
    for start, (char, quoted) in enumerate(characters):
        if char != "{" or quoted:
            continue
        depth = 0
        commas: list[int] = []
        for end in range(start, len(characters)):
            inner, inner_quoted = characters[end]
            if inner_quoted:
                continue
            if inner == "{":
                depth += 1
            elif inner == "}":
                depth -= 1
                if depth == 0:
                    break
            elif inner == "," and depth == 1:
                commas.append(end)
        else:
            return [characters]
        body = "".join(text for text, _ in characters[start + 1 : end])
        if not commas:
            if ".." in body:
                return None
            continue
        prefix, suffix = characters[:start], characters[end + 1 :]
        bounds = [start, *commas, end]
        results: list[list[tuple[str, bool]]] = []
        for left, right in zip(bounds, bounds[1:], strict=False):
            expanded = _brace_expansions(prefix + characters[left + 1 : right] + suffix)
            if expanded is None:
                return None
            results.extend(expanded)
        return results
    return [characters]


def _runs_nothing(tokens: list[str]) -> bool:
    """Whether a ``git`` call sets no config on its line and passes no option
    that runs a command.
    """
    return not _sets_config(tokens) and not any(
        _runs_a_command(token) for token in tokens
    )


def _reads_config(tokens: list[str]) -> bool:
    """Whether a ``git config`` call only reads, so its mention of push is a key
    or a pattern; a value it writes may be a command git runs later.
    """
    index = 1
    while index < len(tokens) and tokens[index].startswith("-"):
        index += 2 if tokens[index] in _GIT_OPTIONS_WITH_VALUE else 1
    if index >= len(tokens):
        return False
    arguments = iter(tokens[index + 1 :])
    positionals: list[str] = []
    for argument in arguments:
        option = argument.split("=", 1)[0]
        if option in _CONFIG_READS and (option.startswith("-") or not positionals):
            return True
        if option in _CONFIG_WRITES | _CONFIG_EDITS and (
            option.startswith("-") or not positionals
        ):
            return False
        if argument.startswith("-"):
            if option in _CONFIG_OPTIONS_WITH_VALUE and "=" not in argument:
                next(arguments, None)
        else:
            positionals.append(argument)
    return len(positionals) <= 1


def _config_changes_pushes(tokens: list[str]) -> bool:
    """Whether a ``git config`` call edits config, or writes a setting that
    changes what a later push sends.
    """
    index = 1
    while index < len(tokens) and tokens[index].startswith("-"):
        index += 2 if tokens[index] in _GIT_OPTIONS_WITH_VALUE else 1
    if index >= len(tokens):
        return False
    arguments = iter(tokens[index + 1 :])
    positionals: list[str] = []
    write = False
    for argument in arguments:
        option = argument.split("=", 1)[0]
        if option in _CONFIG_EDITS and (option != "edit" or not positionals):
            return True
        if option in _CONFIG_READS and (option.startswith("-") or not positionals):
            return False
        if option in _CONFIG_WRITES and (option.startswith("-") or not positionals):
            write = True
        elif argument.startswith("-"):
            if option in _CONFIG_OPTIONS_WITH_VALUE and "=" not in argument:
                next(arguments, None)
        else:
            positionals.append(argument)
    if not (write or len(positionals) > 1) or not positionals:
        return False
    key = positionals[0]
    return bool(_PUSH_SETTING.fullmatch(key) or _PUSH_SETTING.fullmatch(f"{key}."))


def _long_option(argument: str) -> str:
    """The push option ``argument`` names, by unique prefix as git takes it; a
    prefix of several that one of them holds is held.
    """
    name = argument[2:].split("=", 1)[0]
    if name in _PUSH_NAMED_OPTIONS:
        return f"--{name}"
    matches = [option for option in _PUSH_NAMED_OPTIONS if option.startswith(name)]
    held = [option for option in matches if option in _HELD_PUSH_OPTIONS]
    if len(matches) == 1 or held:
        return f"--{(held or matches)[0]}"
    return f"--{name}"


def _names_both_sides(refspec: str) -> bool:
    """``feat:feat``: a refspec git does not complete from config."""
    source, colon, destination = refspec.lstrip("+").partition(":")
    return bool(colon and source and destination)


def _name(token: str) -> str:
    # A case-insensitive file system finds git and its subcommands in any case.
    if "/" not in token and "\\" not in token:
        return token.casefold().removesuffix(".exe")
    return PurePath(token.replace("\\", "/")).name.casefold().removesuffix(".exe")


def _is_dynamic(token: str) -> bool:
    return isinstance(token, ShellArgument) and token.dynamic


def _has_glob(token: str) -> bool:
    return isinstance(token, ShellArgument) and bool(token.glob_positions)


_GIT_TARGETS = ("git", "git.exe")
_PUSH_TARGETS = ("push", "send-pack")
_POSIX_CHAR_CLASSES = {
    "[:lower:]": "a-z",
    "[:upper:]": "a-z",
    "[:alpha:]": "a-z",
    "[:alnum:]": "a-z0-9",
    "[:digit:]": "0-9",
    "[:graph:]": '"-~!',
    "[:print:]": " -~",
    "[:punct:]": ":-@!-/{-~",
    "[:xdigit:]": "0-9a-f",
    "[:space:]": "\x01",
    "[:blank:]": "\x01",
    "[:cntrl:]": "\x01",
}
_POSIX_CLASS_RE = re.compile(r"\[(?::[^:\]]*:|=(?:[^=\]]+|.)?=|\.(?:[^.\]]+|.)?\.)\]")
_SHELL_INTERPRETERS = frozenset({"sh", "bash", "dash", "zsh", "ksh", "fish"})
_MAX_NESTED_DEPTH = 3
_ENV_ASSIGNMENT = re.compile(r"[A-Za-z_]\w*=.*")
_WRAPPER_SPECS: dict[str, tuple[frozenset[str], bool, int]] = {
    "builtin": (frozenset(), False, 0),
    "command": (frozenset(), False, 0),
    "doas": (frozenset({"-u", "-C"}), False, 0),
    "env": (frozenset({"-u", "--unset", "-C", "--chdir", "-S"}), True, 0),
    "exec": (frozenset({"-a"}), False, 0),
    "nice": (frozenset({"-n", "--adjustment"}), False, 0),
    "nohup": (frozenset(), False, 0),
    "setsid": (frozenset(), False, 0),
    "stdbuf": (
        frozenset({"-e", "-i", "-o", "--error", "--input", "--output"}),
        False,
        0,
    ),
    "sudo": (
        frozenset({"-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-T", "-U"}),
        True,
        0,
    ),
    "time": (frozenset({"-f", "-o", "--format", "--output"}), False, 0),
    "timeout": (frozenset({"-k", "-s", "--kill-after", "--signal"}), False, 1),
}


def _glob_pattern_matches(
    text: str,
    live: frozenset[int],
    targets: tuple[str, ...],
    *,
    basename: bool = False,
    allow_bare_star: bool = False,
) -> bool:
    normalized = text.replace("\\", "/")
    offset = normalized.rfind("/") + 1 if basename else 0
    tail = normalized[offset:]
    tail_live = {pos - offset for pos in live if pos >= offset}
    if not tail_live:
        return False
    if not allow_bare_star and all(
        index in tail_live and char == "*" for index, char in enumerate(tail)
    ):
        return False
    pattern = _build_fnmatch_pattern(tail, tail_live)
    return any(fnmatch.fnmatchcase(target, pattern) for target in targets)


def _find_closing_bracket(tail: str, start: int) -> int | None:
    cursor = start + 2 if tail[start + 1 : start + 2] in {"!", "^"} else start + 1
    if cursor < len(tail) and tail[cursor] == "]":
        cursor += 1
    while cursor < len(tail):
        if (match := _POSIX_CLASS_RE.match(tail, cursor)) is not None:
            cursor = match.end()
            continue
        if tail[cursor] == "]":
            return cursor
        cursor += 1
    return None


def _build_fnmatch_pattern(tail: str, tail_live: set[int]) -> str:
    parts: list[str] = []
    in_bracket = False
    after_open = False
    index = 0
    while index < len(tail):
        char = tail[index]
        if in_bracket:
            if (match := _POSIX_CLASS_RE.match(tail, index)) is not None:
                parts.append(_POSIX_CHAR_CLASSES.get(match.group(0), " -~"))
                after_open = False
                index = match.end()
                continue
            parts.append(char.lower())
            if char == "]" and not after_open:
                in_bracket = False
            after_open = False
        elif index in tail_live:
            if char == "[" and tail[index + 1 : index + 2] in {"!", "^"}:
                close = _find_closing_bracket(tail, index)
                if close is not None:
                    parts.append("?")
                    index = close + 1
                    continue
                parts.append("[[]")
            else:
                parts.append(char.lower())
                if char == "[":
                    in_bracket = True
                    after_open = True
        elif char in "*?[":
            parts.append(f"[{char}]")
        else:
            parts.append(char.lower())
        index += 1
    return "".join(parts)


def _glob_matches(
    token: str,
    targets: tuple[str, ...],
    *,
    basename: bool = False,
    allow_bare_star: bool = False,
) -> bool:
    if not isinstance(token, ShellArgument) or not token.glob_positions:
        return False
    return _glob_pattern_matches(
        token,
        token.glob_positions,
        targets,
        basename=basename,
        allow_bare_star=allow_bare_star,
    )


def _unwrap_command(tokens: list[str]) -> list[str]:
    index = 0
    while index < len(tokens):
        if _ENV_ASSIGNMENT.fullmatch(tokens[index]):
            index += 1
            continue
        spec = _WRAPPER_SPECS.get(_name(tokens[index]))
        if spec is None:
            break
        value_options, skips_assignments, leading_operands = spec
        index += 1
        while index < len(tokens):
            token = tokens[index]
            if token == "--":
                index += 1
                break
            if token.startswith("-") and token != "-":
                index += 2 if token in value_options else 1
                continue
            if skips_assignments and _ENV_ASSIGNMENT.fullmatch(token):
                index += 1
                continue
            break
        index += leading_operands
    return tokens[index:]


def _join_env_split_string(script: str, trailing: list[str]) -> str:
    if not trailing:
        return script
    rest = [token if _has_glob(token) else shlex.quote(token) for token in trailing]
    return " ".join([script, *rest])


def _extract_env_split_string(tokens: list[str], index: int) -> str | None:
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            break
        if token in {"-S", "--split-string"} and index + 1 < len(tokens):
            return _join_env_split_string(tokens[index + 1], tokens[index + 2 :])
        if token.startswith("--split-string="):
            return _join_env_split_string(token.split("=", 1)[1], tokens[index + 1 :])
        if token.startswith("-") and not token.startswith("--") and "S" in token[1:]:
            pos = token.find("S", 1)
            attached = token[pos + 1 :]
            if attached:
                return _join_env_split_string(attached, tokens[index + 1 :])
            if index + 1 < len(tokens):
                return _join_env_split_string(tokens[index + 1], tokens[index + 2 :])
            return None
        if token.startswith("-") and token != "-":
            index += 2 if token in _WRAPPER_SPECS["env"][0] else 1
            continue
        if _ENV_ASSIGNMENT.fullmatch(token):
            index += 1
            continue
        break
    return None


def _shell_c_script(tokens: list[str], index: int) -> str | None:
    saw_c = False
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            index += 1
            break
        if token in {"-o", "+o", "-O", "+O", "--rcfile", "--init-file"}:
            index += 2
            continue
        if token.startswith("--"):
            index += 1
            continue
        if token.startswith(("-", "+")) and len(token) > 1:
            saw_c = saw_c or (token.startswith("-") and "c" in token[1:])
            index += 1
            continue
        break
    return tokens[index] if saw_c and index < len(tokens) else None


def _nested_shell_scripts(tokens: list[str]) -> list[str]:
    scripts: list[str] = []
    for start, token in enumerate(tokens):
        name = _name(token)
        if name == "env":
            if (
                split_script := _extract_env_split_string(tokens, start + 1)
            ) is not None:
                scripts.append(split_script)
        elif name == "eval":
            body = (
                start + 2
                if start + 1 < len(tokens) and tokens[start + 1] == "--"
                else start + 1
            )
            if body < len(tokens):
                scripts.append(" ".join(tokens[body:]))
        elif name in _SHELL_INTERPRETERS:
            if (script := _shell_c_script(tokens, start + 1)) is not None:
                scripts.append(script)
    return scripts


def _nested_script_hold(script: str, *, depth: int) -> GitHold | None:
    if depth >= _MAX_NESTED_DEPTH:
        return _UNREADABLE_HOLD
    joined = _joined(script)
    blind = _BLIND_CONTINUATION.sub(r"\1", script)
    nested = _holds(joined, depth=depth + 1) + (
        _holds(blind, depth=depth + 1) if blind != joined else []
    )
    if not nested:
        return None
    return (
        _UNREADABLE_HOLD
        if any(hold.kind == "risky_push" for hold in nested)
        else _UNREADABLE_HOOKS_HOLD
    )


def _leading_glob_head(token: ShellArgument) -> tuple[str, str] | None:
    if 0 not in token.glob_positions:
        return None
    if not token.startswith("["):
        return token[:1], token[1:]
    close = _find_closing_bracket(token, 0)
    if close is None:
        return None
    head_live = {pos for pos in token.glob_positions if pos <= close}
    return _build_fnmatch_pattern(token[: close + 1], head_live), token[close + 1 :]


def _leading_glob_matches_dash(token: ShellArgument) -> bool:
    split = _leading_glob_head(token)
    return split is not None and fnmatch.fnmatchcase("-", split[0])


def _subcommand_indices(words: list[str], *, start: int) -> list[int]:
    candidates: list[int] = []
    index = start + 1
    while index < len(words):
        token = words[index]
        if token in _GIT_OPTIONS_WITH_VALUE:
            index += 2
            continue
        if _has_glob(token) and _glob_matches(token, tuple(_GIT_OPTIONS_WITH_VALUE)):
            if index + 1 < len(words):
                candidates.append(index + 1)
            index += 2
            continue
        if token.startswith("-"):
            index += 1
            continue
        if isinstance(token, ShellArgument) and _leading_glob_matches_dash(token):
            candidates.append(index)
            index += 1
            continue
        candidates.append(index)
        break
    return candidates


def _runs_hook_command(tokens: list[str]) -> bool:
    unwrapped_offset = len(tokens) - len(_unwrap_command(tokens))
    for start, token in enumerate(tokens):
        allow_bare_star = start == unwrapped_offset
        if _name(token) != "git" and not _glob_matches(
            token, _GIT_TARGETS, basename=True, allow_bare_star=allow_bare_star
        ):
            continue
        if any(
            tokens[i].casefold() in _HOOK_RUNNING
            or _glob_matches(
                tokens[i], tuple(_HOOK_RUNNING), allow_bare_star=allow_bare_star
            )
            for i in _subcommand_indices(tokens, start=start)
        ):
            return True
    return False


def _glob_git_hold_at(
    tokens: list[str],
    command: str,
    *,
    start: int,
    allow_bare_star: bool,
    raw_rest_vars: bool,
    has_config_flag: bool,
) -> GitHold | None:
    prog_globbed = _name(tokens[start]) != "git"
    wrapped = start > 0
    if (
        has_config_flag
        and (prog_globbed or wrapped)
        and _defines_alias(["git", *tokens[start + 1 :]])
    ):
        return _ALIAS_HOLD
    hook_hold = False
    for index in _subcommand_indices(tokens, start=start):
        sub = tokens[index]
        if _glob_matches(sub, _PUSH_TARGETS, allow_bare_star=allow_bare_star) or (
            prog_globbed and sub.casefold() in _PUSH_TARGETS
        ):
            return GitHold(reason=_RUN_TIME_REASON)
        if (
            (prog_globbed and sub.casefold() == "config")
            or _glob_matches(sub, ("config",), allow_bare_star=allow_bare_star)
        ) and _config_changes_pushes(["git", "config", *tokens[index + 1 :]]):
            return _CONFIG_HOLD
        if prog_globbed or wrapped or _has_glob(sub):
            matched_hooks = (
                (sub.casefold(),)
                if sub.casefold() in _HOOK_RUNNING
                else tuple(
                    target
                    for target in _HOOK_RUNNING
                    if _glob_matches(sub, (target,), allow_bare_star=allow_bare_star)
                )
            )
            matched_no_verify = tuple(
                target for target in matched_hooks if target in _NO_VERIFY_OPTION
            )
            if not matched_hooks:
                continue
            rest = tokens[index + 1 :]
            has_dynamic = (prog_globbed or _has_glob(sub)) and any(
                _is_dynamic(tok) for tok in rest
            )
            if _HOOKS_SWITCHED_OFF.search(command) or any(
                _has_option_glob(tokens[start:], (target, rest))
                for target in matched_hooks
            ):
                hook_hold = True
            elif matched_no_verify and (
                raw_rest_vars
                or has_dynamic
                or any(_skips_hooks((target, rest)) for target in matched_no_verify)
            ):
                hook_hold = True
    return _UNREADABLE_HOOKS_HOLD if hook_hold else None


def _glob_git_hold(
    tokens: list[str], command: str, *, raw_rest_vars: bool = False
) -> GitHold | None:
    unwrapped_offset = len(tokens) - len(_unwrap_command(tokens))
    has_config_flag = _sets_config(tokens)
    hook_hold: GitHold | None = None
    for start, token in enumerate(tokens):
        allow_bare_star = start == unwrapped_offset
        if _name(token) != "git" and not _glob_matches(
            token, _GIT_TARGETS, basename=True, allow_bare_star=allow_bare_star
        ):
            continue
        hold = _glob_git_hold_at(
            tokens,
            command,
            start=start,
            allow_bare_star=allow_bare_star,
            raw_rest_vars=raw_rest_vars,
            has_config_flag=has_config_flag,
        )
        if hold is None:
            continue
        if hold.kind == "risky_push":
            return hold
        hook_hold = hold
    return hook_hold


def _extra_push_or_nested_holds(
    part: str,
    tokens: list[str],
    call: tuple[str, list[str]] | None,
    command: str,
    *,
    depth: int,
    may_run_text: Callable[[], bool] | None = None,
) -> list[GitHold]:
    found: list[GitHold] = []
    if (glob_hold := _glob_git_hold(tokens, command)) is not None:
        found.append(glob_hold)
    if not any(hold.kind == "risky_push" for hold in found) and not _reads_only(
        tokens, call, command, may_run_text=may_run_text
    ):
        if _mentions_push(part) or _mentions_push(" ".join(tokens)):
            found.append(_UNREADABLE_HOLD)
        else:
            for script in _nested_shell_scripts(tokens):
                if (
                    nested_hold := _nested_script_hold(script, depth=depth)
                ) is not None:
                    found.append(nested_hold)
    return found


def _has_unquoted_variable(raw: str) -> bool:
    quote = ""
    index = 0
    while index < len(raw):
        char = raw[index]
        if quote == "'":
            if char == "'":
                quote = ""
        elif quote == "$'":
            if char == "\\" and index + 1 < len(raw):
                index += 2
                continue
            if char == "'":
                quote = ""
        elif quote == '"':
            if char == "\\" and index + 1 < len(raw):
                index += 2
                continue
            if char in {"$", "`"}:
                return True
            if char == '"':
                quote = ""
        elif raw.startswith("$'", index):
            quote = "$'"
            index += 2
            continue
        elif char == "\\" and index + 1 < len(raw):
            index += 2
            continue
        elif char in {"'", '"'}:
            quote = char
        elif char in {"$", "`"}:
            return True
        index += 1
    return False


def _consume_quoted(text: str, index: int) -> int:
    if text.startswith("$'", index):
        end = index + 2
        while end < len(text) and text[end] != "'":
            end += 2 if text[end] == "\\" and end + 1 < len(text) else 1
        return min(end + 1, len(text))
    quote = text[index]
    end = index + 1
    while end < len(text) and text[end] != quote:
        end += 2 if quote == '"' and text[end] == "\\" and end + 1 < len(text) else 1
    return min(end + 1, len(text))


def _shell_segments(text: str) -> list[list[str]]:
    segments: list[list[str]] = []
    words: list[str] = []
    current: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        if text.startswith("$'", index) or char in {"'", '"'}:
            end = _consume_quoted(text, index)
            current.append(text[index:end])
            index = end
            continue
        if char == "\\" and index + 1 < len(text):
            current.append(text[index : index + 2])
            index += 2
            continue
        if char in ";|&()\n":
            if current:
                words.append("".join(current))
                current = []
            if words:
                segments.append(words)
                words = []
        elif char.isspace():
            if current:
                words.append("".join(current))
                current = []
        else:
            current.append(char)
        index += 1
    if current:
        words.append("".join(current))
    if words:
        segments.append(words)
    return segments


def _segment_shell_args(raw_tokens: list[str]) -> tuple[list[str], list[str]]:
    decoded: list[str] = []
    kept_raw: list[str] = []
    for raw in raw_tokens:
        chars = _quoted_characters(raw)
        if chars is None:
            continue
        text = "".join(char for char, _ in chars)
        live = frozenset(
            index
            for index, (char, quoted) in enumerate(chars)
            if not quoted and char in "*?["
        )
        decoded.append(ShellArgument(text, live, len(decoded)))
        kept_raw.append(raw)
    return decoded, kept_raw


_REDIRECT_TOKEN = re.compile(r"(?:\d+|&)?(?:>>?|<<?|[<>]&|<>)(.*)")


def _strip_redirects(raw_tokens: list[str]) -> list[str]:
    kept: list[str] = []
    skip_next = False
    for raw in raw_tokens:
        if skip_next:
            skip_next = False
            continue
        match = _REDIRECT_TOKEN.fullmatch(raw)
        if match is not None and not raw.startswith(("'", '"')):
            skip_next = match.group(1) == ""
            continue
        kept.append(raw)
    return kept


def _is_plain_cat_heredoc(command: str, body: str) -> bool:
    # Require one standalone cat redirect with a quoted delimiter. Leave other
    # commands, expansions, pipelines and trailing commands to the shell scan.
    header = _PLAIN_CAT_HEREDOC_HEADER.match(command)
    if header is None:
        return False
    return (
        command[header.end() :].removesuffix("\n") == body + header[1]
        and _NON_PROSE_HEREDOC.search(body) is None
    )


def _unread_glob_or_heredoc_holds(
    command: str,
    unread: str,
    *,
    broken: bool,
    depth: int,
    may_run_text: Callable[[], bool] | None = None,
    mentions_push: bool,
) -> list[GitHold]:
    if not broken:
        # The caller already asks about a push mention. A nested hold cannot
        # outrank that, so only parse the body when the scan finds no mention.
        if not unread or unread == command or mentions_push:
            return []
        if depth < _MAX_NESTED_DEPTH and _is_plain_cat_heredoc(command, unread):
            return []
        heredoc_hold = _nested_script_hold(unread, depth=depth)
        return [heredoc_hold] if heredoc_hold is not None else []
    body = _runnable_bodies(command, may_run_text=may_run_text)
    extra = f"\n{body}" if body and body != command else ""
    stripped = (
        (_HEREDOC.sub("", command) + extra).replace("\\\r\n", " ").replace("\\\n", " ")
    )
    holds: list[GitHold] = []
    for raw_tokens in _shell_segments(stripped):
        raw_words, kept_raw = _segment_shell_args(_strip_redirects(raw_tokens))
        if not raw_words:
            continue
        nested_holds = [
            nested_hold
            for script in _nested_shell_scripts(raw_words)
            if (nested_hold := _nested_script_hold(script, depth=depth)) is not None
        ]
        if nested_holds:
            holds.extend(nested_holds)
            continue
        unwrapped = _unwrap_command(raw_words)
        offset = len(raw_words) - len(unwrapped)
        has_vars = any(_has_unquoted_variable(tok) for tok in kept_raw[offset + 1 :])
        if (
            glob_hold := _glob_git_hold(raw_words, command, raw_rest_vars=has_vars)
        ) is not None:
            holds.append(
                _UNREADABLE_HOLD
                if glob_hold.kind == "risky_push"
                and glob_hold.reason == _RUN_TIME_REASON
                else glob_hold
            )
    return holds


_NO_VERIFY_PREFIXES = (
    "--no-v",
    "--no-ve",
    "--no-ver",
    "--no-veri",
    "--no-verif",
    "--no-verify",
)


def _glob_matches_hook_skip(pattern: ShellArgument, *, short_no_verify: bool) -> bool:
    built = _build_fnmatch_pattern(pattern, set(pattern.glob_positions))
    if any(fnmatch.fnmatchcase(target, built) for target in _NO_VERIFY_PREFIXES):
        return True
    if not short_no_verify or "." in pattern:
        return False
    split = _leading_glob_head(pattern)
    if split is None:
        return False
    head, tail = split
    return fnmatch.fnmatchcase("-", head) and (
        "n" in tail or any(ch in tail for ch in "*?[")
    )


def _has_option_glob(tokens: list[str], call: tuple[str, list[str]]) -> bool:
    subcommand, arguments = call
    global_end = len(tokens) - len(arguments) - 1
    if any(_has_glob(token) for token in tokens[1:global_end]):
        return True
    if subcommand not in _NO_VERIFY_OPTION:
        return False
    short_no_verify = subcommand in _SHORT_NO_VERIFY_VALUES
    short_values = _HOOK_SHORT_VALUE_OPTIONS.get(subcommand)
    attached_values = _SHORT_ATTACHED_VALUES.get(subcommand, "")
    long_values = _LONG_VALUE_OPTIONS.get(subcommand, frozenset())
    skip_value = False
    for argument in arguments:
        if skip_value:
            skip_value = False
            continue
        if argument == "--":
            break
        if argument.startswith("--"):
            option = argument.split("=", 1)[0]
            if isinstance(argument, ShellArgument) and any(
                pos < len(option) for pos in argument.glob_positions
            ):
                return True
            skip_value = option in long_values and "=" not in argument
        elif argument.startswith("-") and argument != "-":
            flag_end = len(argument)
            if short_values is not None:
                for position, flag in enumerate(argument[1:], start=2):
                    if flag in attached_values:
                        flag_end = position
                        break
                    if flag in short_values:
                        flag_end = position
                        skip_value = position == len(argument)
                        break
            if isinstance(argument, ShellArgument) and any(
                pos < flag_end for pos in argument.glob_positions
            ):
                return True
        elif (
            isinstance(argument, ShellArgument)
            and 0 in argument.glob_positions
            and "/" not in argument
            and _glob_matches_hook_skip(argument, short_no_verify=short_no_verify)
        ):
            return True
    return False


def _sets_config(tokens: list[str]) -> bool:
    """Whether a ``git`` call sets config on its own line, which can change
    what a push sends (``remote.<name>.mirror``, ``push.default``).
    """
    return any(
        token == "-c" or token.startswith("--config-env") for token in tokens[1:]
    )


def _defines_alias(tokens: list[str]) -> bool:
    if _name(tokens[0]) != "git":
        return False
    for option, value in zip(tokens, tokens[1:] + [""], strict=True):
        if option == "-c":
            setting = value
        elif option.startswith("--config-env="):
            setting = option.removeprefix("--config-env=")
        elif option == "--config-env":
            setting = value
        else:
            continue
        if setting.casefold().startswith(("alias.", "include.", "includeif.")):
            return True
    return False


def _reads_only(
    tokens: list[str],
    call: tuple[str, list[str]] | None,
    command: str,
    readers: frozenset[str] = _NEITHER_PUSHES_NOR_RUNS,
    *,
    may_run_text: Callable[[], bool] | None = None,
) -> bool:
    """Whether a ``git`` call neither pushes nor runs a command, and nothing on
    the line runs its output, so a mention of push in it is only an argument.
    """
    return (
        call is not None
        and call[0] in readers
        and not _sets_config(tokens)
        and not any(_runs_a_command(token) for token in tokens)
        and not (
            _command_may_run_text(command) if may_run_text is None else may_run_text()
        )
    )


def _ansi_c_quoted(command: str) -> bool:
    """Whether a ``$'`` outside single quotes starts an ANSI-C quote; one in
    double quotes or escaped counts too, as a shell the text is handed to may
    read it.
    """
    quote = ""
    index = 0
    while index < len(command):
        char = command[index]
        if quote == "'":
            quote = "" if char == "'" else quote
        elif command.startswith(("$'", "\\$'"), index):
            return True
        elif char == "\\":
            index += 2
            continue
        elif char == '"' or (char == "'" and not quote):
            quote = "" if quote == char else char
        index += 1
    return False


def _may_run_text(command: str) -> bool:
    return _runs_text(command) or _pipes_beyond_filters(command)


@functools.lru_cache(maxsize=256)
def _runs_text(command: str) -> bool:
    """Whether a command on the line is a shell or other runner, by its name as
    the shell reads it, or behind a wrapper; a name known only at run time,
    a ``./`` path, or a line the parser cannot read counts too.
    """
    root = parse_bash(command.encode("utf-8")).root_node
    if root.has_error:
        return True
    for node in walk(root):
        if node.type != "command":
            continue
        name = node.child_by_field_name("name")
        if name is None:
            continue
        program = decoded_word(name.named_children[0] if name.named_children else name)
        if program is None or _runs(program):
            return True
        if _name(program) in _WRAPPERS:
            for word in command_arguments(node):
                argument = decoded_word(word)
                if argument is None or _runs(argument):
                    return True
    return False


def _runs(word: str) -> bool:
    return word == "." or word.startswith("./") or _name(word) in _RUNNERS


def _pipes_beyond_filters(command: str) -> bool:
    """Whether an unquoted ``|`` or ``|&`` feeds a command that is not a known
    filter, named bare. A quote the scan cannot close counts as such a pipe.
    """
    quote = ""
    index = 0
    while index < len(command):
        char = command[index]
        if quote == "'":
            quote = "" if char == "'" else quote
        elif char == "\\":
            index += 2
            continue
        elif char == '"' or (char == "'" and not quote):
            quote = "" if quote == char else char
        elif char == "|" and not quote:
            if command[index + 1 : index + 2] == "|":
                index += 2
                continue
            window = command[index + 1 : index + 1 + _PIPE_TARGET_WINDOW]
            # A word the window cuts may only look like a filter.
            words = (
                window if len(window) < _PIPE_TARGET_WINDOW else window + "\0"
            ).split()
            if words and words[0] == "&":
                words.pop(0)
            elif words:
                words[0] = words[0].removeprefix("&")
            while words and _ASSIGNMENT.match(words[0]):
                words.pop(0)
            target = words[0].rstrip(");&") if words else ""
            if "/" in target or target.casefold() not in _FILTERS:
                return True
        index += 1
    return bool(quote)


def _runs_a_command(token: str) -> bool:
    if "ext::" in token.casefold():
        return True
    if not token.startswith("--"):
        return bool(_SHORT_RUNS_A_COMMAND.match(token))
    name = token.split("=", 1)[0]
    return name != "--" and any(option.startswith(name) for option in _RUNS_A_COMMAND)


def _subcommand(tokens: list[str]) -> tuple[str, list[str]] | None:
    """The subcommand of a ``git`` call and its arguments, or ``None``."""
    if _name(tokens[0]) != "git":
        return None
    index = 1
    while index < len(tokens) and tokens[index].startswith("-"):
        index += 2 if tokens[index] in _GIT_OPTIONS_WITH_VALUE else 1
    if index >= len(tokens):
        return None
    return tokens[index].casefold(), tokens[index + 1 :]


def _unreadable_skips_hooks(
    prefix: str,
    *,
    short_no_verify: bool,
    short_values: str | None,
    attached_values: str,
) -> bool:
    if prefix in {"", "-"}:
        return True
    if prefix.startswith("--"):
        option, sep, _ = prefix.partition("=")
        return (
            len(option) >= len("--no-v") and "--no-verify".startswith(option)
            if sep
            else "--no-verify".startswith(prefix)
        )
    if not prefix.startswith("-"):
        return False
    for flag in prefix[1:]:
        if short_no_verify and flag == "n":
            return True
        if flag in attached_values or (
            short_values is not None and flag in short_values
        ):
            return False
    return short_no_verify


def _skips_hooks(
    call: tuple[str, list[str]] | None,
    *,
    only_indices: frozenset[int] | set[int] | None = None,
) -> bool:
    """Whether a ``git`` call passes --no-verify (or ``-n`` where it means the
    same), which skips the repo's hooks. Git takes any unambiguous prefix of a
    long option; a shorter one that git finds ambiguous only fails the command.
    With ``only_indices``, only options at those argument positions count.
    """
    if call is None or call[0] not in _NO_VERIFY_OPTION:
        return False
    subcommand, arguments = call
    short_no_verify = subcommand in _SHORT_NO_VERIFY_VALUES
    short_values = _HOOK_SHORT_VALUE_OPTIONS.get(subcommand)
    attached_values = _SHORT_ATTACHED_VALUES.get(subcommand, "")
    long_values = _LONG_VALUE_OPTIONS.get(subcommand, frozenset())
    skip_value = False
    for index, argument in enumerate(arguments):
        if skip_value:
            skip_value = False
            continue
        if argument == "--":
            break
        check = only_indices is None or index in only_indices
        if _UNREADABLE_WORD in argument:
            prefix = argument.partition(_UNREADABLE_WORD)[0]
            if check and _unreadable_skips_hooks(
                prefix,
                short_no_verify=short_no_verify,
                short_values=short_values,
                attached_values=attached_values,
            ):
                return True
            continue
        if argument.startswith("--"):
            option = argument.split("=", 1)[0].rstrip(_RUN_TIME)
            if len(option) >= len("--no-v") and "--no-verify".startswith(option):
                if check:
                    return True
                continue
            skip_value = (
                option in long_values
                and "=" not in argument
                and not argument.endswith(_RUN_TIME)
            )
        elif short_values is not None and argument.startswith("-") and argument != "-":
            for position, flag in enumerate(argument[1:], start=2):
                if short_no_verify and flag == "n":
                    if check:
                        return True
                    continue
                if flag in attached_values:
                    break
                if flag in short_values:
                    skip_value = position == len(argument)
                    break
    return False


def _push(tokens: list[str]) -> _Push | None:
    """The options and refspecs of a ``git push``, or ``None`` for another command."""
    call = _subcommand(tokens)
    if (
        call is None
        or call[0] != "push"
        or _sets_config(tokens)
        or any(_runs_a_command(token) for token in tokens)
    ):
        return None
    _, push_arguments = call
    force = lease = prune = delete = False
    every_branch: str | None = None
    positionals: list[str] = []
    arguments = iter(push_arguments)
    for argument in arguments:
        if argument == "--":
            positionals.extend(arguments)
            break
        if argument.startswith("--"):
            option = _long_option(argument)
            if option == "--force":
                force = True
            elif option in {"--force-with-lease", "--force-if-includes"}:
                lease = True
            elif option in {"--all", "--branches", "--mirror"}:
                every_branch = option
            elif option == "--prune":
                prune = True
            elif option == "--delete":
                delete = True
            elif option in _PUSH_OPTIONS_WITH_VALUE and "=" not in argument:
                next(arguments, None)
        elif argument.startswith("-") and argument != "-":
            force = force or "f" in argument
            delete = delete or "d" in argument
            if argument[-1] == "o":
                next(arguments, None)
        else:
            positionals.append(argument)
    # --repo names the repository, so every positional is a refspec.
    repo = any(argument.split("=", 1)[0] == "--repo" for argument in push_arguments)
    return _Push(
        force=force,
        lease=lease,
        every_branch=every_branch,
        prune=prune,
        delete=delete,
        glob=any(_has_glob(arg) for arg in tokens[1:]),
        refspecs=tuple(positionals if repo else positionals[1:]),
    )


def _hold(push: _Push) -> GitHold | None:  # noqa: PLR0911 - one case per return
    if push.every_branch is not None:
        return GitHold(
            reason=f"Pushes with {push.every_branch}, which push every branch, "
            "are always asked about."
        )
    if ":" in push.refspecs:
        return GitHold(
            reason="Pushes of every matching branch (:) are always asked about."
        )
    if any("*" in spec for spec in push.refspecs):
        return GitHold(
            reason="Pushes of a wildcard refspec, which push every matching branch, "
            "are always asked about."
        )
    if push.glob or any("?" in spec or "[" in spec for spec in push.refspecs):
        return GitHold(reason=_RUN_TIME_REASON)
    if push.prune:
        return GitHold(
            reason="Pushes with --prune, which delete remote branches, are always "
            "asked about."
        )
    deleted = [spec[1:] for spec in push.refspecs if spec.startswith(":") and spec[1:]]
    if push.delete or deleted:
        branch = (deleted or [*push.refspecs, ""])[0]
        named = f" {_destination(branch)}" if branch else ""
        return GitHold(
            reason=f"Deleting the remote branch{named} is always asked about."
            if named
            else "Deleting remote branches is always asked about."
        )
    destinations = [_destination(spec) for spec in push.refspecs]
    protected = next(
        (branch for branch in destinations if _PROTECTED_BRANCH.fullmatch(branch)), None
    )
    forced = push.force or any(spec.startswith("+") for spec in push.refspecs)
    if forced or (push.lease and protected is not None):
        target = f" to {protected}" if protected is not None else ""
        return GitHold(reason=f"Force-pushes{target} are always asked about.")
    if push.lease:
        named = (
            bool(destinations)
            and not any(_is_dynamic(spec) for spec in push.refspecs)
            and "HEAD" not in destinations
            and all(_names_both_sides(spec) for spec in push.refspecs)
        )
        target = f" to {', '.join(destinations)}" if destinations else ""
        return GitHold(
            reason=f"Force-pushes with lease{target} are asked about.",
            can_remember=named,
        )
    if protected is not None:
        return GitHold(
            reason=f"Pushes to the protected branch {protected} are always asked about."
        )
    return None


def _destination(refspec: str) -> str:
    # Git finds a short name under ``refs/``, so ``heads/main`` is ``main``.
    destination = refspec.lstrip("+").rsplit(":", 1)[-1]
    return destination.removeprefix("refs/").removeprefix("heads/")


__all__ = ["git_hold"]
