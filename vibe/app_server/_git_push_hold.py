"""Git pushes that change what other people pull.

A force-push, a deleted or pruned branch, a push of every branch and a push to a
protected branch rewrite shared history, so the Runtime asks about each one
whatever the classifier or an allowlist entry says. Only a command that is
itself a ``git push`` is read, with the same parse the permission rules use.
Anything else that mentions ``git`` and ``push`` -- a wrapper, a runner, a nested
shell, ``eval`` -- is held as unreadable rather than read. So is a push whose
line sets git config (``-c``, ``--config-env``) or a variable that points git at
other config or another git (``GIT_*``, ``HOME``, ``XDG_CONFIG_HOME``, ``PATH``),
and a ``git`` call that defines an alias or includes a config file.

A push that runs another program for the remote (``--receive-pack``,
``--exec``) is held. A ``git config`` call that sets an alias, an include, push
defaults, or a remote's push refspec, mirror, URL or remote program is held
too, since it changes what a later, plainly worded push sends or runs. A push
whose options or refspecs are only known at run time is held; one naming its
branch by a quoted variable alone (``git push origin "$BRANCH"``) may be
remembered.

These go unseen: an alias or push setting already in the user's config, a
script, and a configured push default (including that of another repository a
push points at with ``-C`` or ``--git-dir``).
"""

from __future__ import annotations

import codecs
from dataclasses import dataclass, replace
import fnmatch
from pathlib import PurePath
import re

from tree_sitter import Node

from mistralai_vibe_local_harness.vibe._permissions import PushHold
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
_UNREADABLE = frozenset({"a syntax error", "line continuation"})
_MENTIONS_PUSH = re.compile(
    r"\bgit\b.*\b(?:push|send-pack)\b", re.DOTALL | re.IGNORECASE
)
# Variables that point git at other config, or another git, which can turn a
# plain push into a mirror push.
_GIT_REDIRECTS = re.compile(r"(?<![\w$])(?:GIT_\w*|HOME|XDG_CONFIG_HOME|PATH)=")


def push_hold(command: str, *, powershell: bool = False) -> PushHold | None:
    """The hold for the riskiest git push in ``command``, or ``None``.

    PowerShell is read with bash grammar, which misses its backtick escapes,
    parenthesised arguments, variables and splats (``git pu`sh``,
    ``git ('pu'+'sh')``, ``git $s``, ``git @a``); a PowerShell line naming git
    with an escape or a parenthesis, or with a variable or splat that can name
    git's subcommand or a push's options, is held as unreadable.
    """
    if (
        powershell
        and re.search(r"\bgit\b", command, re.IGNORECASE)
        and ("`" in command or "(" in command or _powershell_names_at_run_time(command))
    ):
        return _UNREADABLE_HOLD
    holds = _holds(command)
    return next(
        (hold for hold in holds if not hold.can_remember), holds[0] if holds else None
    )


def _powershell_names_at_run_time(command: str) -> bool:
    """Whether a ``git`` call on a PowerShell line has a ``$`` or ``@`` word
    where it can name the subcommand, or anywhere in a push.
    """
    for segment in re.split(r"[;|&\n]+", command):
        words = segment.split()
        starts = [i for i, word in enumerate(words) if _name(word) == "git"]
        for start in starts:
            index = start + 1
            while index < len(words) and words[index].startswith("-"):
                if re.search(r"[$@]", words[index]):
                    return True
                index += 2 if words[index] in _GIT_OPTIONS_WITH_VALUE else 1
            if index >= len(words):
                continue
            subcommand = words[index]
            if re.search(r"[$@]", subcommand) or (
                subcommand.strip("'\"").casefold() == "push"
                and any(re.search(r"[$@]", word) for word in words[index + 1 :])
            ):
                return True
    return False


@dataclass(frozen=True, slots=True)
class _Push:
    force: bool = False
    lease: bool = False
    every_branch: str | None = None
    prune: bool = False
    delete: bool = False
    program: bool = False
    glob: bool = False
    refspecs: tuple[ShellArgument | str, ...] = ()


_UNREADABLE_HOLD = PushHold(
    reason="This command cannot be read, and it may push with git; such pushes "
    "are always asked about."
)
_CONFIG_HOLD = PushHold(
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


def _holds(command: str, *, depth: int = 0) -> list[PushHold]:
    analysis = analyze_shell_command(command)
    parts = [(part, shell_arguments(part)) for part in analysis.command_parts]
    decoded = "\n".join(" ".join(tokens) for _, tokens in parts)
    mentions = bool(_MENTIONS_PUSH.search(command) or _MENTIONS_PUSH.search(decoded))
    holds: list[PushHold] = []
    if _GIT_REDIRECTS.search(command) and mentions:
        holds.append(_UNREADABLE_HOLD)
    pushed = False
    for part, tokens in parts:
        if not tokens:
            continue
        push = _push(tokens)
        if push is not None:
            pushed = True
            hold = _hold(push)
            if hold is not None:
                holds.append(hold)
        elif _defines_alias(tokens):
            holds.append(_UNREADABLE_HOLD)
        elif _subcommand(tokens) == "config":
            if _config_changes_pushes(tokens):
                holds.append(_CONFIG_HOLD)
        elif _glob_push(tokens):
            holds.append(PushHold(reason=_RUN_TIME_REASON))
        elif _MENTIONS_PUSH.search(part) or _MENTIONS_PUSH.search(" ".join(tokens)):
            holds.append(_UNREADABLE_HOLD)
        elif scripts := _nested_shell_scripts(tokens):
            if depth >= _MAX_NESTED_DEPTH or any(
                _holds(script, depth=depth + 1) for script in scripts
            ):
                holds.append(_UNREADABLE_HOLD)
    holds.extend(_run_time_holds(command))
    unreadable = _UNREADABLE.intersection(analysis.approval_reasons) or (
        "<<" in command and not pushed
    )
    if unreadable and not holds and mentions:
        holds.append(_UNREADABLE_HOLD)
    elif (
        "a syntax error" in analysis.approval_reasons
        and not holds
        and _unreadable_glob_push(command)
    ):
        holds.append(_UNREADABLE_HOLD)
    return holds


def _run_time_holds(command: str) -> list[PushHold]:
    """Holds for a ``git push`` with a word the shell expands: its quoted
    (``$'main'``) and brace (``{main,x}``) words are read as the shell expands
    them; any other is known only at run time. A ``git`` call whose subcommand
    is known only at run time, or a program named at run time with a ``push``
    word, is held as unreadable.
    """
    root = parse_bash(command.encode("utf-8")).root_node
    assigns = any(node.type == "variable_assignment" for node in walk(root))
    holds: list[PushHold] = []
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
        if _subcommand(tokens) == _RUN_TIME:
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
            holds.append(PushHold(reason=_RUN_TIME_REASON, can_remember=memorable))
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


def _name(token: str) -> str:
    # A case-insensitive file system finds git and its subcommands in any case.
    return PurePath(token.replace("\\", "/")).name.casefold().removesuffix(".exe")


def _is_dynamic(token: str) -> bool:
    return isinstance(token, ShellArgument) and token.dynamic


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
_POSIX_CLASS_RE = re.compile(r"\[(?::[^:\]]*:|=[^=\]]*=|\.[^.\]]*\.)\]")
_SHELL_INTERPRETERS = frozenset({"sh", "bash", "dash", "zsh", "ksh"})
_MAX_NESTED_DEPTH = 3


def _has_glob(token: str) -> bool:
    return isinstance(token, ShellArgument) and bool(token.glob_positions)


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
    cursor = start + 2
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
    index = 0
    while index < len(tail):
        char = tail[index]
        if in_bracket:
            if (match := _POSIX_CLASS_RE.match(tail, index)) is not None:
                parts.append(_POSIX_CHAR_CLASSES.get(match.group(0), " -~"))
                index = match.end()
                continue
            parts.append(char.lower())
            if char == "]":
                in_bracket = False
        elif index in tail_live:
            if char == "[" and index + 1 < len(tail) and tail[index + 1] in {"!", "^"}:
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
        elif char in "*?[":
            parts.append(f"[{char}]")
        else:
            parts.append(char.lower())
        index += 1
    return "".join(parts)


def _shell_c_script(tokens: list[str], index: int) -> tuple[str, int] | None:
    saw_c = False
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            index += 1
            break
        if token in {"-o", "+o", "-O", "+O"}:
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
    return (tokens[index], index) if saw_c and index < len(tokens) else None


def _nested_shell_scripts(tokens: list[str]) -> list[str]:
    scripts: list[str] = []
    start = 0
    while start < len(tokens):
        name = _name(tokens[start])
        if name == "eval":
            body = (
                start + 2
                if start + 1 < len(tokens) and tokens[start + 1] == "--"
                else start + 1
            )
            if body < len(tokens):
                scripts.append(" ".join(tokens[body:]))
            start += 1
            continue
        if name in _SHELL_INTERPRETERS:
            found = _shell_c_script(tokens, start + 1)
            if found is not None:
                scripts.append(found[0])
                start = found[1] + 1
                continue
        start += 1
    return scripts


def _words_glob_push(words: list[tuple[str, frozenset[int]]]) -> bool:
    for index, (prog, prog_live) in enumerate(words):
        allow_bare_star = index == 0
        if _name(prog) != "git" and not _glob_pattern_matches(
            prog,
            prog_live,
            _GIT_TARGETS,
            basename=True,
            allow_bare_star=allow_bare_star,
        ):
            continue
        sub_index = index + 1
        while sub_index < len(words) and words[sub_index][0].startswith("-"):
            sub_index += 2 if words[sub_index][0] in _GIT_OPTIONS_WITH_VALUE else 1
        if sub_index >= len(words):
            continue
        sub, sub_live = words[sub_index]
        if sub.casefold() in _PUSH_TARGETS or _glob_pattern_matches(
            sub, sub_live, _PUSH_TARGETS, allow_bare_star=allow_bare_star
        ):
            return True
    return False


def _glob_push(tokens: list[str]) -> bool:
    return _words_glob_push([
        (
            token,
            token.glob_positions if isinstance(token, ShellArgument) else frozenset(),
        )
        for token in tokens
    ])


def _unreadable_glob_push(command: str) -> bool:
    head = command.split("<<", 1)[0].replace("\\\r\n", " ").replace("\\\n", " ")
    for segment in re.split(r"[;|&()\n]+", head):
        words: list[tuple[str, frozenset[int]]] = []
        for raw in segment.split():
            chars = _quoted_characters(raw)
            if chars is None:
                continue
            text = "".join(char for char, _ in chars)
            live = frozenset(
                index
                for index, (char, quoted) in enumerate(chars)
                if not quoted and char in "*?["
            )
            words.append((text, live))
        if words and _words_glob_push(words):
            return True
    return False


def _subcommand(tokens: list[str]) -> str | None:
    if _name(tokens[0]) != "git":
        return None
    index = 1
    while index < len(tokens) and tokens[index].startswith("-"):
        index += 2 if tokens[index] in _GIT_OPTIONS_WITH_VALUE else 1
    return tokens[index].casefold() if index < len(tokens) else None


def _config_changes_pushes(tokens: list[str]) -> bool:
    """Whether a ``git config`` call edits config, or writes a setting that
    changes what a later push sends.
    """
    index = 1
    while tokens[index].startswith("-"):
        index += 2 if tokens[index] in _GIT_OPTIONS_WITH_VALUE else 1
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


def _push(tokens: list[str]) -> _Push | None:
    """The options and refspecs of a ``git push``, or ``None`` for another command."""
    if _name(tokens[0]) != "git" or _sets_config(tokens):
        return None
    index = 1
    while index < len(tokens) and tokens[index].startswith("-"):
        option = tokens[index]
        index += 2 if option in _GIT_OPTIONS_WITH_VALUE else 1
    if index >= len(tokens) or tokens[index].casefold() != "push":
        return None
    short_force = short_delete = False
    options: list[str] = []
    positionals: list[str] = []
    arguments = iter(tokens[index + 1 :])
    for argument in arguments:
        if argument == "--":
            positionals.extend(arguments)
            break
        if argument.startswith("--"):
            option = _long_option(argument)
            options.append(option)
            if option in _PUSH_OPTIONS_WITH_VALUE and "=" not in argument:
                next(arguments, None)
        elif argument.startswith("-") and argument != "-":
            short_force = short_force or "f" in argument
            short_delete = short_delete or "d" in argument
            if argument[-1] == "o":
                next(arguments, None)
        else:
            positionals.append(argument)
    # --repo names the repository, so every positional is a refspec.
    repo = any(
        argument.split("=", 1)[0] == "--repo" for argument in tokens[index + 1 :]
    )
    every_branch = [o for o in options if o in {"--all", "--branches", "--mirror"}]
    return _Push(
        force=short_force or "--force" in options,
        lease=bool({"--force-with-lease", "--force-if-includes"} & set(options)),
        every_branch=every_branch[-1] if every_branch else None,
        prune="--prune" in options,
        delete=short_delete or "--delete" in options,
        program=bool({"--receive-pack", "--exec"} & set(options)),
        glob=any(_has_glob(arg) for arg in tokens[1:]),
        refspecs=tuple(positionals if repo else positionals[1:]),
    )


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


def _hold(push: _Push) -> PushHold | None:  # noqa: PLR0911 - one case per return
    if push.program:
        return PushHold(
            reason="Pushes with --receive-pack or --exec, which run another "
            "program for the remote, are always asked about."
        )
    if push.every_branch is not None:
        return PushHold(
            reason=f"Pushes with {push.every_branch}, which push every branch, "
            "are always asked about."
        )
    if ":" in push.refspecs:
        return PushHold(
            reason="Pushes of every matching branch (:) are always asked about."
        )
    if any("*" in spec for spec in push.refspecs):
        return PushHold(
            reason="Pushes of a wildcard refspec, which push every matching branch, "
            "are always asked about."
        )
    if push.glob or any("?" in spec or "[" in spec for spec in push.refspecs):
        return PushHold(reason=_RUN_TIME_REASON)
    if push.prune:
        return PushHold(
            reason="Pushes with --prune, which delete remote branches, are always "
            "asked about."
        )
    deleted = [spec[1:] for spec in push.refspecs if spec.startswith(":") and spec[1:]]
    if push.delete or deleted:
        branch = (deleted or [*push.refspecs, ""])[0]
        named = f" {_destination(branch)}" if branch else ""
        return PushHold(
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
        return PushHold(reason=f"Force-pushes{target} are always asked about.")
    if push.lease:
        named = (
            bool(destinations)
            and not any(_is_dynamic(spec) for spec in push.refspecs)
            and "HEAD" not in destinations
            and all(_names_both_sides(spec) for spec in push.refspecs)
        )
        target = f" to {', '.join(destinations)}" if destinations else ""
        return PushHold(
            reason=f"Force-pushes with lease{target} are asked about.",
            can_remember=named,
        )
    if protected is not None:
        return PushHold(
            reason=f"Pushes to the protected branch {protected} are always asked about."
        )
    return None


def _names_both_sides(refspec: str) -> bool:
    """``feat:feat``: a refspec git does not complete from config."""
    source, colon, destination = refspec.lstrip("+").partition(":")
    return bool(colon and source and destination)


def _destination(refspec: str) -> str:
    # Git finds a short name under ``refs/``, so ``heads/main`` is ``main``.
    destination = refspec.lstrip("+").rsplit(":", 1)[-1]
    return destination.removeprefix("refs/").removeprefix("heads/")


__all__ = ["push_hold"]
