from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import posixpath
import re
import stat
import sys
from typing import NamedTuple
import unicodedata

from vibe.utils.platform import is_windows

# Commands that only read the files they are given, unless an option their
# policy below flags makes them write. Smart approve's protected-path guard
# trusts them, so a command joins only if every option that writes, runs a
# command or reads a program has a policy.
ONLY_READING_COMMANDS_POSIX: frozenset[str] = frozenset({
    "basename",
    "cat",
    "comm",
    "cut",
    "date",
    "diff",
    "dirname",
    "du",
    "file",
    "find",
    "fmt",
    "fold",
    "grep",
    "head",
    "join",
    "jq",
    "less",
    "ls",
    "md5sum",
    "more",
    "nl",
    "od",
    "paste",
    "pwd",
    "readlink",
    "rg",
    "sed",
    "sha1sum",
    "sha256sum",
    "shasum",
    "sort",
    "stat",
    "sum",
    "tac",
    "tail",
    "tr",
    "tree",
    "uname",
    "uniq",
    "wc",
    "which",
    "whoami",
})
# Readers the guard trusts that still ask by default: allowing a command
# without approval is a separate decision from knowing it only reads.
_READERS_THAT_ASK = frozenset({"rg", "sed", "tree", "whoami"})
# The bash tools allow these by default.
READ_ONLY_COMMANDS_POSIX: tuple[str, ...] = tuple(
    sorted(ONLY_READING_COMMANDS_POSIX - _READERS_THAT_ASK)
)
READ_ONLY_COMMANDS_WINDOWS: tuple[str, ...] = (
    "dir",
    "findstr",
    "more",
    "type",
    "ver",
    "where",
)

# Short options that take a value, which ends an option cluster.
_SED_VALUE_OPTIONS = frozenset("efl")
# A field end that GNU and macOS sed read differently.
_SED_AMBIGUOUS = -2
_SED_SCRIPT_OPTIONS = frozenset("ef")
_SED_IN_PLACE_SHORT = frozenset("iI")
# sed commands that read or write a file they name, or run a command.
_SED_FILE_COMMANDS = frozenset("ewWrR")
# ``s`` flags that write a file or run the pattern space.
_SED_FILE_FLAGS = frozenset("ew")
# sed commands whose argument runs to the end of the line.
_SED_LINE_COMMANDS = frozenset("aic")
# sed commands that take a label, which GNU sed ends at a blank, ``;`` or a
# newline; the next command may follow it.
_SED_LABEL_COMMANDS = frozenset(":btTv")
# sed commands that take an optional number; the next command may follow it.
_SED_NUMBER_COMMANDS = frozenset("lqQL")
# sed commands that take no argument, and the block an address can open.
_SED_PLAIN_COMMANDS = frozenset("{=dDgGhHnNpPxFz")


@dataclass(frozen=True)
class ShellCommandPolicy:
    requires_approval: bool = False
    inspect_positional_paths: bool = False
    inspect_git_repository: bool = False
    option_path_values: tuple[str, ...] = ()
    reads_recursively: bool = False
    """Whether the reader descends into directories, where it can open files the
    command never names. Only the sensitive-file check acts on this."""
    compares_directories: bool = False
    first_compared_path: str | None = None


def _matches_long_option(token: str, option: str) -> bool:
    option_token = token.partition("=")[0]
    return option_token == option or (
        option_token.startswith("--")
        and option_token != "--"
        and option.startswith(option_token)
    )


def _contains_short_option(
    token: str, options: frozenset[str], *, preceding_value_options: frozenset[str]
) -> bool:
    if not token.startswith("-") or token.startswith("--"):
        return False
    for option in token[1:]:
        if option in options:
            return True
        if option in preceding_value_options:
            return False
    return False


def _long_option_values(args: list[str], options: frozenset[str]) -> tuple[str, ...]:
    option_tokens = _option_tokens(args)
    values: list[str] = []
    for index, token in enumerate(option_tokens):
        _, separator, attached_value = token.partition("=")
        if not any(_matches_long_option(token, option) for option in options):
            continue
        if separator and attached_value:
            values.append(attached_value)
        elif not separator and index + 1 < len(option_tokens):
            values.append(option_tokens[index + 1])
    return tuple(values)


def _short_option_values(
    args: list[str], options: frozenset[str], *, preceding_value_options: frozenset[str]
) -> tuple[str, ...]:
    option_tokens = _option_tokens(args)
    values: list[str] = []
    for token_index, token in enumerate(option_tokens):
        if not token.startswith("-") or token.startswith("--"):
            continue
        for option_index, option in enumerate(token[1:]):
            if option in options:
                attached_value = token[option_index + 2 :]
                if attached_value:
                    values.append(attached_value)
                elif token_index + 1 < len(option_tokens):
                    values.append(option_tokens[token_index + 1])
                break
            if option in preceding_value_options:
                break
    return tuple(values)


def _option_tokens(args: list[str]) -> tuple[str, ...]:
    """Return tokens that may still be parsed as options.

    A ``--`` immediately after a flag without an attached ``=value`` may be
    consumed as that option's argument (for example
    ``sort --random-source -- --compress-program=sh``), so it cannot be
    trusted to end option parsing.
    """
    for index, token in enumerate(args):
        if token != "--":
            continue
        previous = args[index - 1] if index > 0 else ""
        if (
            previous.startswith("-")
            and previous not in {"-", "--"}
            and "=" not in previous
        ):
            continue
        return tuple(args[:index])
    return tuple(args)


def _sort_policy(args: list[str]) -> ShellCommandPolicy:
    options = _option_tokens(args)
    side_effecting_long = {
        "--compress-program",
        "--files0-from",
        "--output",
        "--temporary-directory",
    }
    requires_approval = any(
        any(_matches_long_option(token, option) for option in side_effecting_long)
        or _contains_short_option(
            token,
            frozenset({"o", "T"}),
            preceding_value_options=frozenset({"k", "S", "t"}),
        )
        for token in options
    )
    return ShellCommandPolicy(
        requires_approval=requires_approval,
        option_path_values=_long_option_values(args, frozenset({"--random-source"})),
    )


def _grep_policy(args: list[str]) -> ShellCommandPolicy:
    directory_actions = (
        *_long_option_values(args, frozenset({"--directories"})),
        *_short_option_values(
            args,
            frozenset({"d"}),
            preceding_value_options=frozenset({"A", "B", "C", "D", "e", "f", "m"}),
        ),
    )
    recursive = any(
        [action for action in ("read", "recurse", "skip") if action.startswith(value)]
        == ["recurse"]
        for value in directory_actions
    ) or any(
        _matches_long_option(option, "--recursive")
        or _matches_long_option(option, "--dereference-recursive")
        or _contains_short_option(
            option,
            frozenset({"r", "R"}),
            preceding_value_options=frozenset({"A", "B", "C", "D", "d", "e", "f", "m"}),
        )
        for option in _option_tokens(args)
    )
    return ShellCommandPolicy(
        reads_recursively=recursive,
        option_path_values=(
            *_long_option_values(args, frozenset({"--exclude-from", "--file"})),
            *_short_option_values(
                args,
                frozenset({"f"}),
                preceding_value_options=frozenset({"A", "B", "C", "D", "d", "e", "m"}),
            ),
        ),
    )


def _grep_positional_paths(
    args: list[str], *, pattern_may_be_omitted: bool
) -> tuple[str, ...]:
    """Return grep's file operands without mistaking its pattern for a path."""
    value_options = frozenset({"A", "B", "C", "D", "d", "e", "f", "m"})
    long_value_options = frozenset({
        "--after-context",
        "--before-context",
        "--binary-files",
        "--context",
        "--devices",
        "--directories",
        "--exclude",
        "--exclude-dir",
        "--exclude-from",
        "--file",
        "--group-separator",
        "--include",
        "--include-dir",
        "--label",
        "--max-count",
        "--regexp",
    })
    long_options = long_value_options | frozenset({
        "--basic-regexp",
        "--binary",
        "--byte-offset",
        "--color",
        "--colour",
        "--count",
        "--dereference-recursive",
        "--extended-regexp",
        "--files-with-matches",
        "--files-without-match",
        "--fixed-strings",
        "--help",
        "--ignore-case",
        "--initial-tab",
        "--invert-match",
        "--line-buffered",
        "--line-number",
        "--line-regexp",
        "--mmap",
        "--no-filename",
        "--no-group-separator",
        "--no-ignore-case",
        "--no-messages",
        "--null",
        "--null-data",
        "--only-matching",
        "--perl-regexp",
        "--quiet",
        "--recursive",
        "--silent",
        "--text",
        "--unix-byte-offsets",
        "--version",
        "--with-filename",
        "--word-regexp",
    })
    explicit_pattern = False
    pattern_is_uncertain = False
    positional: list[str] = []
    index = 0
    options_ended = False

    while index < len(args):
        token = args[index]
        if not options_ended and token == "--":
            options_ended = True
            index += 1
            continue
        if not options_ended and token.startswith("--"):
            option_name, separator, _ = token.partition("=")
            matching_options = (
                (option_name,)
                if option_name in long_options
                else tuple(
                    option
                    for option in long_options
                    if _matches_long_option(token, option)
                )
            )
            if any(option in {"--regexp", "--file"} for option in matching_options):
                explicit_pattern = True
            if len(matching_options) > 1:
                pattern_is_uncertain = True
            # --context has an optional attached value; a following token is
            # still a possible pattern. Ambiguous prefixes must not hide paths.
            if (
                not separator
                and len(matching_options) == 1
                and matching_options[0] in long_value_options
                and matching_options[0] != "--context"
            ):
                index += 1
            index += 1
            continue
        if not options_ended and token.startswith("-") and token != "-":
            for option_index, option in enumerate(token[1:]):
                if option not in value_options:
                    continue
                if option in {"e", "f"}:
                    explicit_pattern = True
                if not token[option_index + 2 :]:
                    index += 1
                break
            index += 1
            continue
        positional.append(token)
        index += 1

    if (
        not explicit_pattern
        and not pattern_is_uncertain
        and positional
        and not (pattern_may_be_omitted and len(positional) == 1)
    ):
        positional.pop(0)
    return tuple(positional)


def _file_policy(args: list[str]) -> ShellCommandPolicy:
    options = _option_tokens(args)
    files_from = (
        *_long_option_values(args, frozenset({"--files-from"})),
        *_short_option_values(
            args, frozenset({"f"}), preceding_value_options=frozenset({"e", "F", "P"})
        ),
    )
    magic_files = (
        *_long_option_values(args, frozenset({"--magic-file"})),
        *_short_option_values(
            args, frozenset({"m"}), preceding_value_options=frozenset({"e", "F", "P"})
        ),
    )
    return ShellCommandPolicy(
        requires_approval=any(
            any(
                _matches_long_option(token, option)
                for option in {
                    "--compile",
                    "--files-from",
                    "--uncompress",
                    "--uncompress-noreport",
                }
            )
            or _contains_short_option(
                token,
                frozenset({"C", "f", "z", "Z"}),
                preceding_value_options=frozenset({"e", "F", "m", "P"}),
            )
            for token in options
        ),
        option_path_values=files_from
        + tuple(path for value in magic_files for path in value.split(":")),
    )


def _files0_from_policy(args: list[str]) -> ShellCommandPolicy:
    values = _long_option_values(args, frozenset({"--files0-from"}))
    return ShellCommandPolicy(
        requires_approval=any(
            _matches_long_option(token, "--files0-from")
            for token in _option_tokens(args)
        ),
        option_path_values=values,
    )


def _du_policy(args: list[str]) -> ShellCommandPolicy:
    files0_from = _long_option_values(args, frozenset({"--files0-from"}))
    exclude_from = (
        *_long_option_values(args, frozenset({"--exclude-from"})),
        *_short_option_values(
            args, frozenset({"X"}), preceding_value_options=frozenset({"B", "d", "t"})
        ),
    )
    return ShellCommandPolicy(
        requires_approval=any(
            _matches_long_option(token, "--files0-from")
            or _matches_long_option(token, "--dereference")
            or _contains_short_option(
                token,
                frozenset({"L"}),
                preceding_value_options=frozenset({"B", "I", "X", "d", "t"}),
            )
            for token in _option_tokens(args)
        ),
        option_path_values=files0_from + exclude_from,
    )


_BSD_DATE_COMPONENT_LENGTHS = frozenset({2, 4, 6, 8, 10, 12})
_BSD_DATE_SECONDS_LENGTH = 2


def _date_short_option_state(token: str) -> tuple[bool, bool, bool]:
    """Return -j seen, -f seen, and whether the next argument is consumed."""
    has_no_set = False
    has_input_format = False
    value_options = frozenset({"d", "f", "r", "v", "z"})
    for index, option in enumerate(token[1:]):
        has_no_set = has_no_set or option == "j"
        has_input_format = has_input_format or option == "f"
        if option == "I":
            break
        if option in value_options:
            return has_no_set, has_input_format, index + 2 == len(token)
    return has_no_set, has_input_format, False


def _matches_bsd_date_setting_operand(value: str) -> bool:
    date_part, separator, seconds = value.partition(".")
    return (
        date_part.isdigit()
        and len(date_part) in _BSD_DATE_COMPONENT_LENGTHS
        and (
            not separator
            or (len(seconds) == _BSD_DATE_SECONDS_LENGTH and seconds.isdigit())
        )
    )


def _date_has_setting_operand(args: list[str]) -> bool:
    """Detect BSD date's positional clock-setting forms.

    GNU date has no valid non-option operand other than an output format, so
    conservatively applying this grammar on every POSIX platform only turns
    otherwise-invalid GNU invocations into approval prompts.
    """
    has_no_set = False
    has_input_format = False
    positional: list[str] = []
    skip_next = False
    options_ended = False
    long_value_options = frozenset({"--date", "--file", "--reference", "--rfc-3339"})

    for token in args:
        if skip_next:
            skip_next = False
            continue
        if options_ended:
            if not token.startswith("+"):
                positional.append(token)
            continue
        if token == "--":
            options_ended = True
            continue
        if token.startswith("+"):
            continue
        if token.startswith("--"):
            option, separator, _value = token.partition("=")
            if not separator and option in long_value_options:
                skip_next = True
            continue
        if token.startswith("-") and token != "-":
            token_no_set, token_input_format, skip_next = _date_short_option_state(
                token
            )
            has_no_set = has_no_set or token_no_set
            has_input_format = has_input_format or token_input_format
            continue
        positional.append(token)

    if has_no_set or not positional:
        return False
    if has_input_format:
        return True

    # BSD's positional setter uses [[[[[cc]yy]mm]dd]HH]MM[.ss]. Avoid asking
    # for arbitrary invalid GNU operands merely because they are positional.
    return any(_matches_bsd_date_setting_operand(value) for value in positional)


def _date_policy(args: list[str]) -> ShellCommandPolicy:
    # --set/-s writes the system clock. -I takes an optional attached value, so it
    # terminates a short cluster and keeps `date -Iseconds` out of the -s match.
    requires_approval = _date_has_setting_operand(args) or any(
        _matches_long_option(token, "--set")
        or _contains_short_option(
            token,
            frozenset({"s"}),
            preceding_value_options=frozenset({"d", "f", "I", "r"}),
        )
        for token in _option_tokens(args)
    )
    return ShellCommandPolicy(
        requires_approval=requires_approval,
        option_path_values=(
            *_long_option_values(args, frozenset({"--file"})),
            *_short_option_values(
                args, frozenset({"f"}), preceding_value_options=frozenset({"d", "s"})
            ),
        ),
    )


def _diff_policy(args: list[str]) -> ShellCommandPolicy:
    recursive = any(
        _matches_long_option(option, "--recursive")
        or _contains_short_option(
            option,
            frozenset({"r"}),
            preceding_value_options=frozenset({
                "C",
                "D",
                "F",
                "I",
                "L",
                "S",
                "U",
                "W",
                "X",
                "x",
            }),
        )
        for option in _option_tokens(args)
    )
    return ShellCommandPolicy(
        reads_recursively=recursive,
        compares_directories=True,
        option_path_values=(
            *_long_option_values(
                args, frozenset({"--exclude-from", "--from-file", "--to-file"})
            ),
            *_short_option_values(
                args,
                frozenset({"X"}),
                preceding_value_options=frozenset({
                    "C",
                    "D",
                    "F",
                    "I",
                    "L",
                    "S",
                    "U",
                    "W",
                    "x",
                }),
            ),
        ),
    )


_FIND_LEADING_SHORT_FLAGS = frozenset("EHLPXdsx")


def _find_token_follows_symlinks(token: str) -> bool:
    if token == "-follow":
        return True
    if not token.startswith("-") or token.startswith("--"):
        return False
    # BSD/macOS find accepts clustered leading options before starting points
    # (e.g. ``-PL``, ``-HL``, ``-EL``); ``-f`` takes a path value and ends the
    # flag cluster.
    flags = token[1:].partition("f")[0]
    return "L" in flags and set(flags) <= _FIND_LEADING_SHORT_FLAGS


def _find_policy(args: list[str]) -> ShellCommandPolicy:
    # find's "--" ends only leading options (-H/-L/-P/-D/-O), not expression
    # predicates such as -exec/-delete, and "--" may also appear as a pattern
    # operand before a predicate (e.g. `find . -name -- -exec ...`).
    side_effecting_predicates = {
        "-delete",
        "-exec",
        "-execdir",
        "-fls",
        "-fprint",
        "-fprintf",
        "-fprint0",
        "-ok",
        "-okdir",
    }
    return ShellCommandPolicy(
        requires_approval=any(
            token in side_effecting_predicates
            or _find_token_follows_symlinks(token)
            or token == "-files0-from"
            or token.startswith("-files0-from=")
            for token in args
        )
    )


def _checksum_policy(args: list[str]) -> ShellCommandPolicy:
    return ShellCommandPolicy(
        requires_approval=any(
            _matches_long_option(token, "--check")
            or _contains_short_option(
                token, frozenset({"c"}), preceding_value_options=frozenset({"a"})
            )
            for token in _option_tokens(args)
        )
    )


_LESS_LONG_VALUE_OPTIONS = frozenset({
    "--autosave",
    "--buffers",
    "--cmd",
    "--color",
    "--emouse",
    "--end-prompt",
    "--jump-target",
    "--lesskey-content",
    "--lesskey-context",
    "--lesskey-file",
    "--lesskey-src",
    "--log-file",
    "--max-back-scroll",
    "--max-forw-scroll",
    "--pattern",
    "--prompt",
    "--quotes",
    "--rscroll",
    "--shift",
    "--tabs",
    "--tag",
    "--tag-file",
    "--window",
})
_LESS_APPROVAL_LONG_OPTIONS = frozenset({
    "--autosave",
    "--cmd",
    "--lesskey-content",
    "--lesskey-context",
    "--lesskey-file",
    "--lesskey-src",
    "--log-file",
    "--tag",
    "--tag-file",
})
_LESS_SHORT_VALUE_OPTIONS = frozenset('"#DbhjkopPtTxyz')
_LESS_SHORT_NUMERIC_VALUE_OPTIONS = frozenset("#bhjxyz")
_LESS_LONG_NUMERIC_VALUE_OPTIONS = frozenset({
    "--buffers",
    "--header",
    "--jump-target",
    "--line-num-width",
    "--match-shift",
    "--max-back-scroll",
    "--max-forw-scroll",
    "--modelines",
    "--shift",
    "--status-col-width",
    "--tabs",
    "--wheel-lines",
    "--window",
})
_LESS_LONG_STRING_VALUE_OPTIONS = _LESS_LONG_VALUE_OPTIONS | frozenset({
    "--intr",
    "--search-options",
})
_LESS_APPROVAL_SHORT_OPTIONS = frozenset({"k", "o", "O", "t", "T"})


def _normalize_less_long_option(token: str) -> str:
    # less accepts ``--+name`` as its long reset/default spelling. String-valued
    # option handlers can still consume their supplied configuration value.
    if token.startswith("--+"):
        token = "--" + token[3:]
    option, separator, value = token.partition("=")
    return option.lower() + separator + value


def _less_startup_requires_approval(token: str) -> bool:
    command = token[2:] if token.startswith("++") else token[1:]
    if command in {"g", "G"} or (
        command and all("0" <= character <= "9" for character in command)
    ):
        return False
    if not (command.startswith(("/", "?")) and command.isprintable()):
        return True
    return _less_string_value_requires_approval(command[1:])


def _less_numeric_value_requires_approval(value: str) -> bool:
    """Check options that less resumes parsing after a numeric value."""
    index = 0
    if (
        len(value) > 1
        and value[0] == "-"
        and ("0" <= value[1] <= "9" or value[1] == ".")
    ):
        index = 1
    while index < len(value) and (
        "0" <= value[index] <= "9" or value[index] in {".", ","}
    ):
        index += 1
    suffix = value[index:]
    if not suffix:
        return False
    if not suffix.startswith(("-", "+")):
        suffix = "-" + suffix
    return _less_policy([suffix]).requires_approval


def _less_string_value_requires_approval(value: str) -> bool:
    """Check the option suffix after less's attached-string ``$`` terminator."""
    _, separator, suffix = value.partition("$")
    if not separator or not suffix:
        return False
    if not suffix.startswith(("-", "+")):
        suffix = "-" + suffix
    return _less_policy([suffix]).requires_approval


def _less_long_option_requires_approval(token: str) -> bool:
    if any(
        _matches_long_option(token, option) for option in _LESS_APPROVAL_LONG_OPTIONS
    ):
        return True
    option, separator, attached_value = token.partition("=")
    if not separator:
        return False
    if any(
        _matches_long_option(option, numeric_option)
        for numeric_option in _LESS_LONG_NUMERIC_VALUE_OPTIONS
    ):
        return _less_numeric_value_requires_approval(attached_value)
    if any(
        _matches_long_option(option, string_option)
        for string_option in _LESS_LONG_STRING_VALUE_OPTIONS
    ):
        return _less_string_value_requires_approval(attached_value)
    # New less releases may add string-valued options. Their attached values
    # share the `$` terminator grammar, so fail closed on a risky resumed suffix
    # even before the option name is added to the version-specific table.
    if "$" in attached_value:
        return _less_string_value_requires_approval(attached_value)
    return False


def _less_short_option_action(token: str) -> tuple[bool, bool]:
    """Return whether this token requires approval and consumes the next token."""
    index = 1
    while index < len(token):
        remainder = token[index:]
        if remainder.startswith("--"):
            normalized = _normalize_less_long_option(remainder)
            return _less_long_option_requires_approval(normalized), False

        option = token[index]
        if option == "$":
            index += 1
            continue
        if option == "+":
            return _less_startup_requires_approval(remainder), False
        if "0" <= option <= "9":
            return _less_numeric_value_requires_approval(remainder), False
        if option in _LESS_APPROVAL_SHORT_OPTIONS:
            return True, False
        if option not in _LESS_SHORT_VALUE_OPTIONS:
            index += 1
            continue
        attached_value = token[index + 1 :]
        if option in _LESS_SHORT_NUMERIC_VALUE_OPTIONS:
            requires_approval = bool(
                attached_value and _less_numeric_value_requires_approval(attached_value)
            )
        else:
            requires_approval = bool(
                attached_value and _less_string_value_requires_approval(attached_value)
            )
        return requires_approval, not attached_value
    return False, False


def _less_policy(args: list[str]) -> ShellCommandPolicy:
    if any(not argument.isprintable() for argument in args):
        return ShellCommandPolicy(requires_approval=True)

    for argument in args:
        _, separator, resumed = argument.partition("$")
        if not separator or not (resumed := resumed.lstrip()):
            continue
        if not resumed.startswith(("-", "+")):
            resumed = "-" + resumed
        if _less_policy([resumed]).requires_approval:
            return ShellCommandPolicy(requires_approval=True)

    skip_next = False
    option_tokens = [
        (token, argument == "--") for argument in args for token in argument.split()
    ]
    for token, ends_options in option_tokens:
        if skip_next:
            skip_next = False
            continue
        if token == "--" and ends_options:
            break
        if token.startswith("+") and _less_startup_requires_approval(token):
            return ShellCommandPolicy(requires_approval=True)
        if token.startswith("--"):
            normalized = _normalize_less_long_option(token)
            if _less_long_option_requires_approval(normalized):
                return ShellCommandPolicy(requires_approval=True)
            # Only exact, version-stable spellings may hide the following token.
            # An ambiguous abbreviation or an option unknown to an older less
            # release does not consume its apparent value, which can expose a
            # following -k/--lesskey-* option to less instead.
            if "=" not in normalized and normalized in _LESS_LONG_VALUE_OPTIONS:
                skip_next = True
            continue
        if not token.startswith("-"):
            continue
        requires_approval, skip_next = _less_short_option_action(token)
        if requires_approval:
            return ShellCommandPolicy(requires_approval=True)
    return ShellCommandPolicy()


def _tree_policy(args: list[str]) -> ShellCommandPolicy:
    # --hintro/--houtro read an arbitrary file into stdout verbatim (and tree
    # parses long options with a custom prefix matcher); require approval and
    # inspect their path operands too.
    risky_long = ("--output", "--hintro", "--houtro")
    requires_approval = any(
        any(_matches_long_option(token, option) for option in risky_long)
        # tree uses a custom parser which resumes scanning the same cluster
        # after options such as -H/-I/-L/-P/-T/-X. Any `o` in a short cluster
        # therefore reaches the output-file option; `R` writes 00Tree.html
        # into each directory it lists; `l` follows symlinks out of the workdir.
        or (
            token.startswith("-")
            and not token.startswith("--")
            and bool({"l", "o", "R"} & set(token[1:]))
        )
        for token in _option_tokens(args)
    )
    return ShellCommandPolicy(
        requires_approval=requires_approval,
        inspect_positional_paths=True,
        option_path_values=_long_option_values(
            args, frozenset({"--gitfile", "--hintro", "--houtro", "--infofile"})
        ),
    )


# rg options that read the next word as their value.
_RG_VALUE_SHORT = frozenset("ABCEMTdefgjmrt")
_RG_VALUE_LONG = frozenset({
    "--after-context",
    "--before-context",
    "--color",
    "--colors",
    "--context",
    "--context-separator",
    "--dfa-size-limit",
    "--encoding",
    "--engine",
    "--field-context-separator",
    "--field-match-separator",
    "--file",
    "--glob",
    "--hostname-bin",
    "--hyperlink-format",
    "--iglob",
    "--ignore-file",
    "--max-columns",
    "--max-count",
    "--max-depth",
    "--max-filesize",
    "--path-separator",
    "--pre",
    "--pre-glob",
    "--regex-size-limit",
    "--regexp",
    "--replace",
    "--sort",
    "--sortr",
    "--threads",
    "--type",
    "--type-add",
    "--type-clear",
    "--type-not",
})
# rg skips hidden and ignored files unless one of these asks it not to, or
# any ``--no-ignore*`` option.
_RG_REACHES_HIDDEN_LONG = frozenset({
    "--hidden",
    "--follow",
    "--glob",
    "--iglob",
    "--unrestricted",
})
_RG_REACHES_HIDDEN_SHORT = frozenset("u.Lg")
# Options whose value is a file rg reads.
_RG_FILE_LONG = frozenset({"--file", "--ignore-file"})
# Options after which rg takes no pattern, so every operand is a path.
_RG_NO_PATTERN_LONG = frozenset({"--files", "--type-list"})


class _RgArguments(NamedTuple):
    files: list[str]
    reaches_hidden: bool


def _rg_arguments(args: list[str]) -> _RgArguments:
    """The files and directories rg reads, and whether it may read hidden or
    ignored files.
    """
    positionals: list[str] = []
    read_files: list[str] = []
    pattern_given = False
    reaches_hidden = False
    pending: str | None = None
    options_ended = False
    for token in args:
        if pending is not None:
            if pending == "file":
                read_files.append(token)
            pending = None
        elif options_ended or not token.startswith("-") or token == "-":
            positionals.append(token)
        elif token == "--":
            options_ended = True
        elif token.startswith("--"):
            name, has_value, value = token.partition("=")
            reaches_hidden |= name in _RG_REACHES_HIDDEN_LONG or name.startswith(
                "--no-ignore"
            )
            pattern_given |= name in {"--regexp", "--file"} | _RG_NO_PATTERN_LONG
            if name in _RG_FILE_LONG and has_value:
                read_files.append(value)
            elif name in _RG_VALUE_LONG and not has_value:
                pending = "file" if name in _RG_FILE_LONG else "value"
        else:
            for offset, letter in enumerate(token[1:], start=1):
                reaches_hidden |= letter in _RG_REACHES_HIDDEN_SHORT
                pattern_given |= letter in "ef"
                if letter in _RG_VALUE_SHORT:
                    # rg drops the ``=`` of ``-f=file``.
                    attached = token[offset + 1 :].removeprefix("=")
                    if letter == "f" and attached:
                        read_files.append(attached)
                    elif not attached:
                        pending = "file" if letter == "f" else "value"
                    break
    files = positionals if pattern_given else positionals[1:]
    return _RgArguments(files=[*read_files, *files], reaches_hidden=reaches_hidden)


def _rg_policy(args: list[str]) -> ShellCommandPolicy:
    """``--pre`` and ``--hostname-bin`` run a program of the caller's choice.
    ``rg`` searches the directories it is given, the current one by default,
    but reaches hidden and ignored files only when told to.
    """
    return ShellCommandPolicy(
        requires_approval=any(
            _matches_long_option(token, option)
            for token in _option_tokens(args)
            for option in ("--pre", "--hostname-bin")
        ),
        reads_recursively=_rg_arguments(args).reaches_hidden,
    )


def _git_policy(args: list[str]) -> ShellCommandPolicy:
    global_flags = args[: len(args) - len(_without_git_global_flags(args))]
    args = _without_git_global_flags(args)
    if not args or args[0] not in {"diff", "log", "show", "status"}:
        return ShellCommandPolicy()
    subcommand = args[0]
    subcommand_args = args[1:]
    # A "--" may be an option's value (--grep --), so every word is checked.
    options = subcommand_args
    risky_options = {
        "--ext-diff",
        "--help",
        "--output",
        "--remerge-diff",
        "--show-signature",
        "--stdin",
        "--textconv",
    }
    requires_approval = any(
        any(_matches_long_option(token, option) for option in risky_options)
        # git-log(1): -L<start>,<end>:<file> and -L:<funcname>:<file> read a file.
        or _contains_short_option(
            token, frozenset("L"), preceding_value_options=frozenset("GIOSUX")
        )
        for token in options
    )
    diff_merge_values = {
        value.casefold()
        for value in _long_option_values(subcommand_args, frozenset({"--diff-merges"}))
    }
    requires_approval = requires_approval or bool(diff_merge_values & {"r", "remerge"})
    option_paths = _long_option_values(
        subcommand_args, frozenset({"--pathspec-from-file"})
    )
    if subcommand in {"diff", "log", "show"}:
        option_paths += _short_option_values(
            subcommand_args, frozenset({"O"}), preceding_value_options=frozenset()
        )
    return ShellCommandPolicy(
        requires_approval=requires_approval,
        # git-diff(1): git diff compares two paths outside the index without
        # --no-index too, when one is outside the work tree or no work tree
        # holds the cwd. Given two directories it prints every file under them.
        # Option values are not parsed: every other word counts as a path, and
        # the first word is git's first path only when no option precedes it.
        inspect_positional_paths=subcommand in {"diff", "log", "show"},
        reads_recursively=subcommand in {"diff", "log", "show"}
        and (
            bool(set(global_flags) & _GIT_PATHSPEC_GLOBAL_FLAGS)
            or any(
                _git_pathspec_matches_many(word)
                for word in _git_pathspec_words(subcommand_args)
            )
        ),
        compares_directories=subcommand == "diff"
        and not _git_diff_reads_the_index(subcommand_args),
        first_compared_path=(
            _git_diff_first_path(subcommand_args) if subcommand == "diff" else None
        ),
        # Plain commands stay auto-approved for ordinary repositories. The
        # permission resolver separately checks local Git configuration for
        # executable helpers before granting ALWAYS.
        inspect_git_repository=True,
        option_path_values=option_paths,
    )


_FALSE_GIT_CONFIG_VALUES = frozenset({"", "0", "false", "no", "off"})
_GIT_PATHSPEC_GLOBAL_FLAGS = frozenset({"--glob-pathspecs", "--icase-pathspecs"})
_GIT_GLOBAL_FLAGS = _GIT_PATHSPEC_GLOBAL_FLAGS | {
    "-P",
    "-p",
    "--literal-pathspecs",
    "--no-advice",
    "--no-lazy-fetch",
    "--no-optional-locks",
    "--no-pager",
    "--no-replace-objects",
    "--noglob-pathspecs",
    "--paginate",
}


def _without_git_global_flags(args: list[str]) -> list[str]:
    index = 0
    # PowerShell drops its stop-parsing word "--%" before git runs.
    while index < len(args) and args[index] in _GIT_GLOBAL_FLAGS | {"--%"}:
        index += 1
    return args[index:]


_WINDOWS_EXECUTABLE_SUFFIXES = (".exe", ".cmd", ".bat", ".com")


def _command_name(token: str) -> str:
    name = token.strip("\"'").replace("\\", "/").rsplit("/", 1)[-1].casefold()
    for suffix in _WINDOWS_EXECUTABLE_SUFFIXES:
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def git_config_paths(cwd: Path) -> tuple[Path, ...]:
    """Locate repository-owned config without invoking Git."""
    return git_config_location(cwd) or ()


def _git_dir_config_paths(git_dir: Path) -> tuple[Path, Path] | None:
    """``(common config, config.worktree)`` for a git dir, following ``commondir``.

    Git reads the full ``commondir`` file and strips only trailing CR/LF while
    preserving spaces. Returns ``None`` when ``commondir`` exists but is empty,
    multiline, contains a NUL byte, or cannot be read.
    """
    common_dir = git_dir
    try:
        raw = (git_dir / "commondir").read_bytes()
    except (FileNotFoundError, NotADirectoryError):
        pass
    except OSError:
        return None
    else:
        common_bytes = raw.rstrip(b"\r\n")
        if (
            not common_bytes
            or b"\x00" in common_bytes
            or b"\n" in common_bytes
            or b"\r" in common_bytes
        ):
            return None
        redirected = Path(os.fsdecode(common_bytes))
        if not redirected.is_absolute():
            redirected = git_dir / redirected
        common_dir = redirected
    return common_dir / "config", git_dir / "config.worktree"


def git_config_location(cwd: Path) -> tuple[Path, ...] | None:
    """The repository-owned config files for ``cwd``: none outside a
    repository, ``None`` when a ``.git`` file names its directory in a way
    this cannot follow (unreadable, or not ``gitdir: <path>``).
    """
    for directory in (cwd, *cwd.parents):
        marker = directory / ".git"
        if marker.is_dir():
            return _git_dir_config_paths(marker)
        if (
            (directory / "HEAD").is_file()
            and (directory / "config").is_file()
            and (directory / "objects").is_dir()
            and (directory / "refs").is_dir()
        ):
            return _git_dir_config_paths(directory)
        if not marker.is_file():
            continue
        try:
            marker_value = marker.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            return None
        prefix, separator, value = marker_value.partition(":")
        if not separator or prefix.casefold() != "gitdir":
            return None
        git_dir = Path(value.strip()).expanduser()
        if not git_dir.is_absolute():
            git_dir = directory / git_dir
        return _git_dir_config_paths(git_dir)
    return ()


class GitConfigEntry(NamedTuple):
    """One section header or variable of a git config file."""

    section: str
    """Lower-cased."""
    subsection: str
    """As written; empty for none."""
    key: str
    """Lower-cased; empty for a section header."""
    value: str


# Sections through which git reads another file this parser does not follow.
GIT_INCLUDE_SECTIONS = frozenset({"include", "includeif"})
_GIT_NAME_CHARS = re.compile(r"[A-Za-z0-9.-]+")
_GIT_KEY = re.compile(r"[A-Za-z][A-Za-z0-9-]*")


def read_git_config(path: Path) -> tuple[GitConfigEntry, ...] | None:
    """The headers and variables of a git config file, read the way git
    reads it: a leading byte order mark skipped, CR or CRLF line ends, several
    headers and a variable on one line, comments, quoted and continued
    values. Empty for a missing file; ``None`` for one that exists but cannot
    be read, or that git would refuse to parse.
    """
    try:
        data = path.read_bytes()
    except (FileNotFoundError, NotADirectoryError):
        return ()
    except OSError:
        return None
    text = data.decode("utf-8", errors="replace").removeprefix("\ufeff")
    return _parse_git_config(text.replace("\r\n", "\n").replace("\r", "\n"))


def _parse_git_config(text: str) -> tuple[GitConfigEntry, ...] | None:
    entries: list[GitConfigEntry] = []
    section: tuple[str, str] | None = None
    index, end = 0, len(text)
    while index < end:
        char = text[index]
        if char in " \t\n":
            index += 1
        elif char in "#;":
            newline = text.find("\n", index)
            index = end if newline < 0 else newline
        elif char == "[":
            header = _git_config_header(text, index + 1)
            if header is None:
                return None
            name, subsection, index = header
            section = (name, subsection)
            entries.append(GitConfigEntry(name, subsection, "", ""))
        elif section is not None and (key := _GIT_KEY.match(text, index)):
            index = key.end()
            while index < end and text[index] in " \t":
                index += 1
            value = "true"
            if index < end and text[index] == "=":
                value, index = _git_config_value(text, index + 1)
            elif index < end and text[index] not in "\n#;":
                return None
            entries.append(GitConfigEntry(*section, key.group().casefold(), value))
        else:
            return None
    return tuple(entries)


def _git_config_header(text: str, index: int) -> tuple[str, str, int] | None:
    """A ``[section]``, ``[section "sub"]`` or ``[section.sub]`` header from
    just after its ``[``: the section, the subsection and where it ends.
    """
    name_match = _GIT_NAME_CHARS.match(text, index)
    if name_match is None or not name_match.group():
        return None
    name, index = name_match.group(), name_match.end()
    if index < len(text) and text[index] == "]":
        section, _, dotted = name.partition(".")
        return section.casefold(), dotted.casefold(), index + 1
    while index < len(text) and text[index] in " \t":
        index += 1
    if index >= len(text) or text[index] != '"' or "." in name:
        return None
    index += 1
    subsection: list[str] = []
    while index < len(text) and text[index] not in '"\n':
        if text[index] == "\\" and index + 1 < len(text):
            index += 1
        subsection.append(text[index])
        index += 1
    if text[index : index + 2] != '"]':
        return None
    return name.casefold(), "".join(subsection), index + 2


def _git_config_value(text: str, index: int) -> tuple[str, int]:
    """A variable's value from just after its ``=``, and where it ends."""
    value: list[str] = []
    quoted = False
    kept = 0
    while index < len(text):
        char = text[index]
        if char == "\n" and not quoted:
            break
        if char == "\\" and index + 1 < len(text):
            index += 1
            if text[index] != "\n":
                value.append(
                    {"n": "\n", "t": "\t", "b": "\b"}.get(text[index], text[index])
                )
                kept = len(value)
        elif char == '"':
            quoted = not quoted
            kept = len(value)
        elif char in "#;" and not quoted:
            index = text.find("\n", index)
            index = len(text) if index < 0 else index
            break
        elif char in " \t" and not quoted:
            if value:
                value.append(char)
        else:
            value.append(char)
            kept = len(value)
        index += 1
    return "".join(value[:kept]), index


def git_repository_identity(cwd: Path) -> str | None:
    """Return a stable identity for the repository governing ``cwd``.

    The worktree-specific Git directory is used instead of the checkout path so
    symlinked paths resolve to the same approval scope while linked worktrees,
    whose ``config.worktree`` files may execute different helpers, remain
    distinct.
    """
    config_paths = git_config_paths(cwd)
    if not config_paths:
        return None
    try:
        return str(config_paths[-1].parent.resolve())
    except OSError:
        return str(config_paths[-1].parent.absolute())


_MAX_SUBMODULE_DIRS = 256
# Hooks Git can invoke directly from ``.git/hooks/`` during otherwise read-only
# index refresh commands (``git status``, ``git diff``), without any entry in
# ``.git/config``.
_READ_TRIGGERED_GIT_HOOKS = ("post-index-change",)


def _git_config_entries_from_paths(
    config_paths: tuple[Path, ...],
) -> tuple[tuple[str, str, str], ...]:
    entries: list[tuple[str, str, str]] = []
    for config_path in config_paths:
        read = read_git_config(config_path)
        if read is None:
            # A config it cannot read may hold anything, as an include may.
            entries.append(("include", "", ""))
            continue
        entries.extend(
            (entry.section, entry.key, entry.value or "true") for entry in read
        )
    return tuple(entries)


def _git_value_is_active(value: str) -> bool:
    return value.casefold() not in _FALSE_GIT_CONFIG_VALUES


def _git_config_entries_require_approval(
    entries: tuple[tuple[str, str, str], ...], *, subcommand: str
) -> bool:
    if any(
        # Includes can hide any of the executable settings checked below.
        # core.hooksPath is a filesystem path, not a boolean: any setting
        # (even "false" or "") redirects hook lookup into a repo-controlled
        # directory. [hook "..."] declares Git config-based hooks.
        section in GIT_INCLUDE_SECTIONS
        or section == "hook"
        or (section == "core" and key == "hookspath")
        or (section == "core" and key == "pager" and _git_value_is_active(value))
        or (section == "pager" and key == subcommand and _git_value_is_active(value))
        for section, key, value in entries
    ):
        return True

    if subcommand in {"diff", "status"} and any(
        (section == "core" and key == "fsmonitor" and _git_value_is_active(value))
        or (
            section == "filter"
            and key in {"clean", "process"}
            and _git_value_is_active(value)
        )
        for section, key, value in entries
    ):
        return True

    if subcommand in {"diff", "log", "show", "status"} and any(
        section == "diff"
        and key in {"command", "external", "textconv"}
        and _git_value_is_active(value)
        for section, key, value in entries
    ):
        return True

    if subcommand in {"log", "show"}:
        # Remerge output can invoke repository-owned merge drivers. A verifier
        # can likewise be activated by local options/config or a user's global
        # log.showSignature setting.
        return any(
            (section == "merge" and key == "driver" and _git_value_is_active(value))
            or (section == "gpg" and key == "program" and _git_value_is_active(value))
            for section, key, value in entries
        )

    return False


def _git_hook_file_requires_approval(hook_path: Path) -> bool:
    """Whether this one hook file is something read-only Git can run."""
    try:
        st = os.stat(hook_path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True
    if not stat.S_ISREG(st.st_mode) or is_windows():
        return True
    return bool(st.st_mode & 0o111) or os.access(hook_path, os.X_OK)


def _git_hooks_dir_requires_approval(common_dir: Path) -> bool:
    """Whether ``common_dir/hooks`` holds a hook that read-only Git can run.

    Git for Windows looks up the bare hook name and then the same name with
    ``STRIP_EXTENSION`` (``.exe``) when the bare name is absent.
    """
    hooks_dir = common_dir / "hooks"
    suffixes = ("", ".exe") if is_windows() else ("",)
    for hook_name in _READ_TRIGGERED_GIT_HOOKS:
        for suffix in suffixes:
            if _git_hook_file_requires_approval(hooks_dir / f"{hook_name}{suffix}"):
                return True
    return False


def _git_dir_requires_approval(
    config_paths: tuple[Path, ...], *, subcommand: str
) -> bool:
    entries = _git_config_entries_from_paths(config_paths)
    if _git_config_entries_require_approval(entries, subcommand=subcommand):
        return True
    return subcommand in {"diff", "status"} and _git_hooks_dir_requires_approval(
        config_paths[0].parent
    )


def _git_worktree_root(cwd: Path) -> Path | None:
    for directory in (cwd, *cwd.parents):
        marker = directory / ".git"
        if marker.is_dir() or marker.is_file():
            return directory
        if (
            (directory / "HEAD").is_file()
            and (directory / "config").is_file()
            and (directory / "objects").is_dir()
            and (directory / "refs").is_dir()
        ):
            return None
    return None


_SUBMODULE_SKIP_DIRS = frozenset({
    "objects",
    "refs",
    "logs",
    "info",
    "hooks",
    "branches",
})


def _git_dir_requires_approval_for_any(
    sub_configs: tuple[Path, ...], subcommands: tuple[str, ...]
) -> bool:
    return any(
        _git_dir_requires_approval(sub_configs, subcommand=sub) for sub in subcommands
    )


def _git_directory_identity(
    path: Path, st: os.stat_result
) -> tuple[int, int] | tuple[str, str]:
    """Cycle key for a directory.

    FAT and exFAT report ``st_ino`` as 0 for every directory, so ``(st_dev, st_ino)``
    cannot tell a submodule git dir from ``.git/modules`` itself.
    """
    if st.st_ino:
        return (st.st_dev, st.st_ino)
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError):
        resolved = path.absolute()
    return ("path", str(resolved))


def _git_module_dir_requires_approval(
    git_dir: Path, subcommands: tuple[str, ...]
) -> bool:
    """Whether one directory under ``.git/modules`` can run repository code."""
    if not (
        (git_dir / "config").exists()
        or (git_dir / "hooks").exists()
        or (git_dir / "commondir").exists()
    ):
        return False
    config_paths = _git_dir_config_paths(git_dir)
    if config_paths is None:
        return True
    return _git_dir_requires_approval_for_any(config_paths, subcommands)


def _git_modules_dir_requires_approval(
    modules_dir: Path, subcommands: tuple[str, ...]
) -> bool:
    try:
        if not modules_dir.is_dir():
            return False
        visited: set[tuple[int, int] | tuple[str, str]] = set()
        pending = [modules_dir]
        while pending:
            if len(visited) >= _MAX_SUBMODULE_DIRS:
                return True
            current = pending.pop()
            st = os.stat(current)
            key = _git_directory_identity(current, st)
            if key in visited:
                continue
            visited.add(key)
            if _git_module_dir_requires_approval(current, subcommands):
                return True
            for entry in os.scandir(current):
                if entry.name not in _SUBMODULE_SKIP_DIRS and entry.is_dir():
                    pending.append(Path(entry.path))
    except OSError:
        return True
    return False


def _gitmodules_checkout_requires_approval(
    sub_root: Path, common_dir: Path, subcommands: tuple[str, ...]
) -> bool:
    """Whether a ``.gitmodules`` checkout can run repository-owned code.

    Equality of the common-dir path only means the shared ``config`` and hooks
    were already read; a linked worktree sharing that ``commondir`` can still
    hold its own ``config.worktree``.
    """
    sub_configs = git_config_location(sub_root)
    if sub_configs is None:
        return True
    if not sub_configs:
        return False
    if sub_configs[0].parent != common_dir:
        return _git_dir_requires_approval_for_any(sub_configs, subcommands)
    worktree_configs = tuple(
        path for path in sub_configs[1:] if path.parent != common_dir
    )
    return bool(worktree_configs) and _git_dir_requires_approval_for_any(
        worktree_configs, subcommands
    )


def _gitmodules_worktrees_require_approval(
    common_dir: Path, worktree_root: Path, subcommands: tuple[str, ...]
) -> bool:
    gitmodules = worktree_root / ".gitmodules"
    try:
        if not gitmodules.is_file():
            return False
        parsed = read_git_config(gitmodules)
        if parsed is None:
            return True
        for entry in parsed:
            if entry.section != "submodule" or entry.key != "path":
                continue
            raw_path = entry.value.strip()
            if not raw_path:
                continue
            sub_root = worktree_root / raw_path
            sub_marker = sub_root / ".git"
            if not (sub_marker.exists() or sub_marker.is_symlink()):
                continue
            if _gitmodules_checkout_requires_approval(
                sub_root, common_dir, subcommands
            ):
                return True
    except OSError:
        return True
    return False


def _git_submodules_require_approval(
    common_dir: Path, worktree_root: Path | None, *, subcommand: str
) -> bool:
    """Inspect submodule gitdirs and ``.gitmodules`` worktrees for hooks/config.

    ``git status`` and ``git diff`` recurse into dirty submodules by default,
    running index refresh and config helpers inside each submodule.
    """
    subcommands = (subcommand, "status") if subcommand == "diff" else (subcommand,)
    if _git_modules_dir_requires_approval(common_dir / "modules", subcommands):
        return True
    return worktree_root is not None and _gitmodules_worktrees_require_approval(
        common_dir, worktree_root, subcommands
    )


def git_repository_requires_approval(tokens: list[str], *, cwd: Path) -> bool:
    """Whether an otherwise-benign Git reader can run repository-owned code."""
    policy = analyze_shell_command_policy(tokens)
    git_args = _without_git_global_flags(tokens[1:])
    if not policy.inspect_git_repository or not git_args:
        return False

    config_paths = git_config_location(cwd)
    if config_paths is None:
        # Unreadable or unfollowable .git file: fail closed.
        return True
    if not config_paths:
        return False

    subcommand = git_args[0].casefold()
    if _git_dir_requires_approval(config_paths, subcommand=subcommand):
        return True

    return _git_submodules_require_approval(
        config_paths[0].parent, _git_worktree_root(cwd), subcommand=subcommand
    )


def _uniq_policy(args: list[str]) -> ShellCommandPolicy:
    operand_count_with_output = 2
    positional_count = 0
    skip_next = False
    options_ended = False
    for token in args:
        if skip_next:
            skip_next = False
            continue
        # BSD ``uniq`` ends its options at the first operand: a later word,
        # however it is spelled, is the file it writes.
        if options_ended or positional_count:
            positional_count += 1
            continue
        if token == "--":
            options_ended = True
            continue
        if token.startswith("--"):
            option, separator, _value = token.partition("=")
            if not separator and option in {
                "--check-chars",
                "--skip-chars",
                "--skip-fields",
            }:
                skip_next = True
            continue
        is_legacy_plus_option = token.startswith("+") and token[1:].isdigit()
        if (token.startswith("-") and token != "-") or is_legacy_plus_option:
            for index, option in enumerate(token[1:]):
                if option in {"f", "s", "w"}:
                    if index + 2 == len(token):
                        skip_next = True
                    break
            continue
        positional_count += 1
    return ShellCommandPolicy(
        requires_approval=positional_count >= operand_count_with_output
    )


def _sed_policy(args: list[str]) -> ShellCommandPolicy:
    """sed asks when it edits in place, takes its script from a file, or its
    script writes a file or runs a command.
    """
    scripts = _sed_scripts(args)
    return ShellCommandPolicy(
        requires_approval=scripts is None
        or not all(_sed_script_stays_in_its_input(script) for script in scripts)
    )


def _sed_script_stays_in_its_input(script: str) -> bool:
    """Whether a sed script only edits the text it is given: no command or
    ``s`` flag reads or writes a file or runs a command, and every part of it
    is one this reader knows.
    """
    index: int | None = 0
    while index is not None and index < len(script):
        char = script[index]
        if char in " \t\n;{}":
            index += 1
        elif char == "#":
            index = _sed_line_end(script, index)
        else:
            address = _sed_skip_address(script, index)
            if address is None:
                return False
            index = address
            comma = _sed_skip_blanks(script, index)
            if comma < len(script) and script[comma] == ",":
                address = _sed_skip_address(script, _sed_skip_blanks(script, comma + 1))
                if address is None:
                    return False
                index = address
            while index < len(script) and script[index] in " \t!":
                index += 1
            index = _sed_skip_command(script, index)
    return index is not None


def _sed_skip_command(script: str, index: int) -> int | None:
    """The index after the command at ``index``; ``None`` when it reads or
    writes a file, runs a command, or is not one this reader knows.
    """
    command = script[index : index + 1]
    end: int | None = None
    if command and command in "sy":
        delimiter = script[index + 1 : index + 2]
        closed = (
            _sed_skip_delimited(
                script, index + 1, delimiter, parts=2, regex=command == "s"
            )
            if delimiter and delimiter not in "\\\n"
            else -1
        )
        if closed >= 0:
            end = _sed_command_end(script, closed) if command == "s" else closed
            if _SED_FILE_FLAGS & set(script[closed:end]):
                end = None
    elif command and command in _SED_LINE_COMMANDS:
        end = _sed_line_end(script, index)
    elif command and command in _SED_LABEL_COMMANDS:
        end = _sed_skip_blanks(script, index + 1)
        while end < len(script) and script[end] not in " \t;\n}":
            end += 1
    elif command and command in _SED_NUMBER_COMMANDS:
        end = _sed_skip_blanks(script, index + 1)
        while end < len(script) and script[end].isdigit():
            end += 1
    elif command and command in _SED_PLAIN_COMMANDS:
        end = index + 1
    return end


def _sed_skip_blanks(script: str, index: int) -> int:
    while index < len(script) and script[index] in " \t":
        index += 1
    return index


def _sed_skip_address(script: str, index: int) -> int | None:
    """The index after an address at ``index``, or ``index`` if there is none;
    ``None`` when sed implementations read its end differently.
    """
    if index >= len(script):
        return index
    char = script[index]
    if char.isdigit() or char in "+~":
        index += 1
        while index < len(script) and (script[index].isdigit() or script[index] == "~"):
            index += 1
        return index
    if char == "$":
        return index + 1
    if char == "/":
        end = _sed_skip_delimited(script, index, "/", parts=1, regex=True)
    elif char == "\\" and index + 1 < len(script):
        end = _sed_skip_delimited(
            script, index + 1, script[index + 1], parts=1, regex=True
        )
    else:
        return index
    if end < 0:
        return None if end == _SED_AMBIGUOUS else len(script)
    while end < len(script) and script[end] in "IM":
        end += 1
    return end


def _sed_skip_delimited(
    script: str, index: int, delimiter: str, *, parts: int, regex: bool = False
) -> int:
    """The index after ``parts`` delimited fields opened at ``index``; -1 when
    one is not closed, ``_SED_AMBIGUOUS`` when the first is a ``regex`` whose
    bracket expression holds the delimiter or is not closed: GNU sed ends the
    field at that delimiter, macOS sed does not.
    """
    index += 1
    for part in range(parts):
        while index < len(script) and script[index] != delimiter:
            if regex and part == 0 and script[index] == "[":
                closed = _sed_bracket_end(script, index, delimiter)
                if closed is None:
                    return _SED_AMBIGUOUS
                index = closed
                continue
            index += 2 if script[index] == "\\" else 1
        if index >= len(script):
            return -1
        index += 1
    return index


def _sed_bracket_end(script: str, index: int, delimiter: str) -> int | None:
    """The index after the bracket expression opened at ``index``; ``None``
    when it holds ``delimiter`` or is not closed.
    """
    index += 1
    if script[index : index + 1] == "^":
        index += 1
    if script[index : index + 1] == "]":
        index += 1
    while index < len(script):
        char = script[index]
        if char == delimiter:
            return None
        if char == "[" and script[index + 1 : index + 2] in {":", ".", "="}:
            close = script.find(script[index + 1] + "]", index + 2)
            if close < 0:
                return None
            index = close + 2
            continue
        if char == "]":
            return index + 1
        index += 1
    return None


def _sed_command_end(script: str, index: int) -> int:
    while index < len(script) and script[index] not in ";\n}":
        index += 1
    return index


def _sed_line_end(script: str, index: int) -> int:
    end = script.find("\n", index)
    return len(script) if end < 0 else end


def _sed_scripts(tokens: list[str]) -> list[str] | None:
    """sed's scripts among ``tokens``; ``None`` when it edits in place or reads
    its script from a file.
    """
    parsed = _sed_arguments(tokens)
    return None if parsed is None else parsed[0]


def _sed_arguments(tokens: list[str]) -> tuple[list[str], list[str]] | None:
    """sed's scripts and the files it reads; ``None`` when it edits in place
    or reads its script from a file.
    """
    scripts: list[str] = []
    operands: list[str] = []
    pending: _SedOption | None = None
    options_ended = False
    for token in tokens:
        if pending is not None:
            if pending.takes_script:
                scripts.append(token)
            pending = None
        elif options_ended or not token.startswith("-") or token == "-":
            operands.append(token)
        elif token == "--":
            options_ended = True
        else:
            option = _sed_option(token)
            if option.in_place or option.from_file:
                return None
            if option.takes_script and option.attached is not None:
                scripts.append(option.attached)
            elif option.takes_value and option.attached is None:
                pending = option
    if scripts:
        return scripts, operands
    return operands[:1], operands[1:]


class _SedOption(NamedTuple):
    in_place: bool = False
    from_file: bool = False
    takes_script: bool = False
    takes_value: bool = False
    attached: str | None = None
    """The value written in the same word, as in ``-e'p'`` or ``--expression=p``."""


def _sed_option(token: str) -> _SedOption:
    if token.startswith("--"):
        return _sed_long_option(token)
    for offset, letter in enumerate(token[1:], start=1):
        # GNU's -l takes a line length, macOS's none: the next word may be
        # the script, so read it as one never read.
        if letter in _SED_IN_PLACE_SHORT or letter == "l":
            return _SedOption(in_place=True)
        if letter in _SED_VALUE_OPTIONS:
            return _SedOption(
                from_file=letter == "f",
                takes_script=letter in _SED_SCRIPT_OPTIONS,
                takes_value=True,
                attached=token[offset + 1 :] or None,
            )
    return _SedOption()


def _sed_long_option(token: str) -> _SedOption:
    """A GNU long option, which may be abbreviated to any unambiguous prefix."""
    name, separator, value = token.partition("=")
    if name == "--":
        return _SedOption()
    if "--in-place".startswith(name):
        return _SedOption(in_place=True)
    from_file = "--file".startswith(name)
    script = from_file or "--expression".startswith(name)
    if script or "--line-length".startswith(name):
        return _SedOption(
            from_file=from_file,
            takes_script=script,
            takes_value=True,
            attached=value if separator else None,
        )
    return _SedOption()


_JQ_TWO_VALUE_OPTIONS = frozenset({"--arg", "--argjson", "--slurpfile", "--rawfile"})
_JQ_FILE_OPTIONS = frozenset({"--slurpfile", "--rawfile"})
_JQ_POSITIONAL_ARGS = frozenset({"--args", "--jsonargs"})
# What a jq program can read beyond its input: the environment, or modules
# found on a search path the program itself can set. A field or string that
# only looks like one (``.env``) asks too; that costs a prompt, not a leak.
# jq 1.6 also allows whitespace/comments between ``$`` and ``ENV``.
_JQ_REACHES = re.compile(r"\b(?:env|import|include)\b|\$(?:\s|#[^\n]*\n)*ENV\b")
# Options that read the program, or programs to run, from a file.
_JQ_PROGRAM_FILE_OPTIONS = frozenset({"--from-file", "--run-tests"})
# Options this reader knows. Any other asks: it may read what nothing here
# checks.
_JQ_LONG_OPTIONS = (
    _JQ_TWO_VALUE_OPTIONS
    | _JQ_POSITIONAL_ARGS
    | _JQ_PROGRAM_FILE_OPTIONS
    | frozenset({
        "--indent",
        "--null-input",
        "--raw-input",
        "--slurp",
        "--compact-output",
        "--tab",
        "--color-output",
        "--monochrome-output",
        "--ascii-output",
        "--unbuffered",
        "--sort-keys",
        "--raw-output",
        "--raw-output0",
        "--join-output",
        "--exit-status",
        "--seq",
        "--stream",
        "--stream-errors",
    })
)
_JQ_SHORT_OPTIONS = frozenset("nRscCMaSrjef")


class _JqOperands(NamedTuple):
    option_paths: tuple[str, ...]
    """Files named by options: data files, the program file, a library path."""
    files: tuple[str, ...]
    """Input files."""
    program: str | None
    """The filter on the command line; ``None`` when read from a file."""


def _jq_policy(args: list[str]) -> ShellCommandPolicy:
    """jq writes nothing, but asks when its program reads past the files the
    command names, or is read from a file no one has seen.
    """
    operands = _jq_operands(args)
    program = operands.program
    return ShellCommandPolicy(
        requires_approval=program is None
        or bool(_JQ_REACHES.search(program))
        or _jq_has_an_unknown_option(args),
        option_path_values=operands.option_paths,
    )


def _jq_option_value_count(token: str) -> int | None:
    """Number of following words a known jq option consumes, or ``None`` if unknown."""
    if token.startswith("--"):
        option, has_value, _ = token.partition("=")
        if option not in _JQ_LONG_OPTIONS or (
            has_value and option in _JQ_TWO_VALUE_OPTIONS
        ):
            return None
        if has_value:
            return 0
        if option in _JQ_TWO_VALUE_OPTIONS:
            return 2
        return int(option in _JQ_PROGRAM_FILE_OPTIONS or option == "--indent")
    flags = token[1:]
    before_lib, has_lib, after_lib = flags.partition("L")
    if not set(before_lib) <= _JQ_SHORT_OPTIONS:
        return None
    return int((has_lib and not after_lib) or (not has_lib and flags.endswith("f")))


def _jq_has_an_unknown_option(args: list[str]) -> bool:
    """Deliberately rough: an option's value that looks like an option
    (``--arg x -1``) asks too, which costs a prompt and never misses one.
    """
    index = 0
    while index < len(args):
        token = args[index]
        if token == "--":
            return False
        if token.startswith("-") and token != "-":
            value_count = _jq_option_value_count(token)
            if value_count is None:
                return True
            if any(
                args[index + offset].startswith("-")
                for offset in range(1, value_count + 1)
                if index + offset < len(args)
            ):
                return True
            index += value_count
        index += 1
    return False


def _jq_operands(args: list[str]) -> _JqOperands:
    option_paths: list[str] = []
    files: list[str] = []
    program: str | None = None
    program_from_file = positional_args = options_ended = False
    index = 0
    while index < len(args):
        token = args[index]
        option, has_value, attached = token.partition("=")
        if options_ended or not token.startswith("-") or token == "-":
            if program is None and not program_from_file:
                program = token
            elif not positional_args:
                files.append(token)
        elif token == "--":
            options_ended = True
        elif option in _JQ_TWO_VALUE_OPTIONS and not has_value:
            if option in _JQ_FILE_OPTIONS and index + 2 < len(args):
                option_paths.append(args[index + 2])
            index += 2
        elif option in _JQ_PROGRAM_FILE_OPTIONS or option == "--indent":
            value = (
                attached
                if has_value
                else (args[index + 1] if index + 1 < len(args) else None)
            )
            index += 0 if has_value else 1
            if option in _JQ_PROGRAM_FILE_OPTIONS:
                program_from_file = True
                if value is not None:
                    option_paths.append(value)
        elif option in _JQ_POSITIONAL_ARGS:
            positional_args = True
        elif not token.startswith("--"):
            index = _jq_short_options(args, index, option_paths)
            program_from_file = program_from_file or "f" in token.partition("L")[0]
        index += 1
    return _JqOperands(
        tuple(option_paths), tuple(files), None if program_from_file else program
    )


def _jq_short_options(args: list[str], index: int, option_paths: list[str]) -> int:
    """Record the paths a cluster such as ``-nf prog.jq``, ``-fprog.jq`` or
    ``-L/lib`` names; the index of its last word.
    """
    token = args[index]
    library = token.find("L")
    program = token.find("f")
    if library > 0 and library + 1 < len(token):
        option_paths.append(token[library + 1 :])
        return index
    if 0 < program < len(token) - 1 and (library < 0 or program < library):
        option_paths.append(token[program + 1 :])
        return index
    if program > 0 or library > 0:
        if index + 1 < len(args):
            option_paths.append(args[index + 1])
        return index + 1
    return index


_COMMAND_POLICIES = {
    "date": _date_policy,
    "diff": _diff_policy,
    "du": _du_policy,
    "file": _file_policy,
    "find": _find_policy,
    "git": _git_policy,
    "grep": _grep_policy,
    "jq": _jq_policy,
    "less": _less_policy,
    "md5sum": _checksum_policy,
    "more": _less_policy,
    "rg": _rg_policy,
    "sed": _sed_policy,
    "sha1sum": _checksum_policy,
    "sha256sum": _checksum_policy,
    "shasum": _checksum_policy,
    "sort": _sort_policy,
    "tree": _tree_policy,
    "uniq": _uniq_policy,
    "wc": _files0_from_policy,
}


def analyze_shell_command_policy(tokens: list[str]) -> ShellCommandPolicy:
    """Describe option semantics that are unsafe to infer from token shape alone."""
    if not tokens:
        return ShellCommandPolicy()
    command = _command_name(tokens[0])
    policy = _COMMAND_POLICIES.get(command)
    return policy(tokens[1:]) if policy else ShellCommandPolicy()


# Policies that can set ``requires_approval``. The rest only nominate path
# candidates, which become OUTSIDE_DIRECTORY permissions of their own -- a scope
# no command pattern is ever matched against, so widening one costs them nothing.
_OPTION_GATED_COMMANDS = frozenset({
    "date",
    "du",
    "file",
    "find",
    "git",
    "jq",
    "less",
    "md5sum",
    "more",
    "rg",
    "sed",
    "sha1sum",
    "sha256sum",
    "shasum",
    "sort",
    "tree",
    "uniq",
    "wc",
})


def reads_only(tokens: list[str]) -> bool:
    """Whether the command only reads: a reader the policy finds no writing
    option in, or ``git grep``, ``log``, ``show``, ``diff`` or ``status``
    with no option that writes a file or runs a program.
    """
    if tokens and _command_name(tokens[0]) == "git":
        return git_reads_only(tokens)
    return (
        bool(tokens)
        and _command_name(tokens[0]) in ONLY_READING_COMMANDS_POSIX
        and not analyze_shell_command_policy(tokens).requires_approval
    )


def git_reads_only(tokens: list[str]) -> bool:
    """``git [-C <dir>]... <read subcommand> ...``, the directory any literal
    path that is not an option.
    """
    split = _git_directories(tokens)
    return split is not None and _git_reads_only(split[1])


def _git_directories(tokens: list[str]) -> tuple[list[str], list[str]] | None:
    """The ``-C <dir>`` directories after ``git`` and the words after them;
    ``None`` when a directory is an option.
    """
    directories: list[str] = []
    index = 1
    while tokens[index : index + 1] == ["-C"]:
        if index + 1 >= len(tokens) or tokens[index + 1].startswith("-"):
            return None
        directories.append(tokens[index + 1])
        index += 2
    return directories, tokens[index:]


_PROTECTED_SEGMENT = re.compile(r"\.(git|husky)", re.IGNORECASE)


def git_writes_in_plain_directory(directories: list[str]) -> bool:
    """Whether the folder the ``-C`` options lead to, joined in turn, is
    neither the home folder, one above it, nor under a protected place
    (git's or Vibe's own folders, as the protected-path guard names them),
    where a write by git may be one Vibe loads. A ``..`` or a ``~user``
    could lead anywhere, so neither is plain. Paths compare as on macOS,
    without case and in one Unicode form; a symlink or a firmlink to home
    is a known limit.
    """
    home_path = os.path.expanduser("~")
    home = _folder_key(home_path)
    path = ""
    for directory in directories:
        if directory == "~" or directory.startswith("~/"):
            directory = home_path + directory[1:]
        elif directory.startswith("~"):
            return False
        path = posixpath.join(path, directory)
    parts = [part.lower() for part in path.split("/")]
    if ".." in parts:
        return False
    if path.startswith("/"):
        folder = _folder_key(path)
        if home == folder or home.startswith(folder + "/"):
            return False
    return not any(
        _PROTECTED_SEGMENT.fullmatch(part)
        or (part == ".vibe" and parts[index + 1 : index + 2] != ["worktrees"])
        for index, part in enumerate(parts)
    )


def _folder_key(path: str) -> str:
    folder = posixpath.normpath("/" + path.lstrip("/")).rstrip("/")
    return unicodedata.normalize("NFC", folder).casefold()


# ``git grep`` options that run a program on what it finds.
_GIT_GREP_RUNNING = re.compile(r"-[^-]*O.*")
# ``git grep`` long options that only change what it searches or prints; any
# other, or a prefix git may expand to ``--open-files-in-pager`` or
# ``--textconv``, may run a program.
_GIT_GREP_SAFE_LONG = (
    "--cached",
    "--no-index",
    "--untracked",
    "--no-exclude-standard",
    "--exclude-standard",
    "--recurse-submodules",
    "--text",
    "--ignore-case",
    "--max-depth",
    "--recursive",
    "--no-recursive",
    "--word-regexp",
    "--invert-match",
    "--full-name",
    "--extended-regexp",
    "--basic-regexp",
    "--perl-regexp",
    "--fixed-strings",
    "--line-number",
    "--column",
    "--files-with-matches",
    "--name-only",
    "--files-without-match",
    "--null",
    "--only-matching",
    "--count",
    "--color",
    "--no-color",
    "--break",
    "--heading",
    "--show-function",
    "--context",
    "--after-context",
    "--before-context",
    "--function-context",
    "--threads",
    "--and",
    "--or",
    "--not",
    "--all-match",
    "--quiet",
    "--max-count",
    "--regexp",
)
_GIT_GREP_RUNNING_LONG = ("--open-files-in-pager", "--textconv")


def git_writes_only_its_data(tokens: list[str]) -> bool:
    """``git [-C <dir>]... <subcommand> ...`` that writes nothing but the
    repository's own data: a read (``grep``, ``log``, ``show``, ``diff``,
    ``status``), or ``add`` or ``commit`` with options from a closed list. No
    other global option (``-c``, ``--exec-path``, ``--git-dir``,
    ``--work-tree``, ``--namespace``) is taken.
    """
    split = _git_directories(tokens)
    if split is None:
        return False
    directories, args = split
    if args[:1] in (["add"], ["commit"]) and not git_writes_in_plain_directory(
        directories
    ):
        return False
    match args[:1]:
        case ["add"]:
            return _git_add_stages_only(args[1:])
        case ["commit"]:
            return _git_commit_records_only(args[1:])
    return _git_reads_only(args)


# ``git add`` options that stage or report, nothing more; ``-p``/``-i`` open an
# interactive session, ``-f`` stages what ``.gitignore`` hides.
_GIT_ADD_FLAGS = frozenset({
    "-A",
    "--all",
    "-u",
    "--update",
    "-N",
    "--intent-to-add",
    "-v",
    "--verbose",
    "-n",
    "--dry-run",
})
_GIT_ADD_SHORT = frozenset("AuNvn")
# ``git commit`` options that only shape the commit. ``--no-verify``/``-n``
# skip the hooks, ``-e``/``--edit``, ``--template`` and a commit without a
# message open an editor, ``-p``/``--interactive`` stage interactively.
_GIT_COMMIT_FLAGS = frozenset({
    "-a",
    "--all",
    "-q",
    "--quiet",
    "-s",
    "--signoff",
    "-S",
    "--gpg-sign",
    "--no-edit",
    "--amend",
})
_GIT_COMMIT_SHORT = frozenset("aqsS")
_GIT_COMMIT_MESSAGE = frozenset({"-m", "--message", "-F", "--file"})
_GIT_COMMIT_VALUED = re.compile(r"--(message|file|gpg-sign|cleanup|fixup)=.*|-S\w+")
# A pathspec git reads as a pattern or with magic: it may name what the
# words do not.
_GIT_PATHSPEC_MAGIC = re.compile(r"^:|[*?\[]")


def _git_add_stages_only(args: list[str]) -> bool:
    ended = False
    for arg in args:
        if ended or not arg.startswith("-"):
            if _GIT_PATHSPEC_MAGIC.search(arg):
                return False
        elif arg == "--":
            ended = True
        elif arg not in _GIT_ADD_FLAGS and not (
            arg[1:2] != "-" and set(arg[1:]) <= _GIT_ADD_SHORT
        ):
            return False
    return True


def _git_commit_records_only(args: list[str]) -> bool:
    """``git commit`` with a message given by ``-m`` or ``-F`` (or ``--amend
    --no-edit``), so no editor opens, and with literal pathspecs.
    """
    messaged = no_edit = False
    ended = takes_value = False
    for arg in args:
        if takes_value:
            takes_value = False
        elif ended or not arg.startswith("-"):
            if _GIT_PATHSPEC_MAGIC.search(arg):
                return False
        elif arg == "--":
            ended = True
        elif arg in _GIT_COMMIT_MESSAGE:
            messaged = takes_value = True
        elif _GIT_COMMIT_VALUED.fullmatch(arg):
            messaged = messaged or arg.startswith(("--message=", "--file="))
        elif arg in _GIT_COMMIT_FLAGS:
            no_edit = no_edit or arg == "--no-edit"
        elif arg[1:2] != "-":
            # A short cluster: flags, then at most one ``m``/``F`` that takes
            # the rest of the word, or the next one, as its value; or ``S``,
            # which takes the rest of the word as a key.
            letters = arg[1:]
            cut = next((i for i, c in enumerate(letters) if c in "mFS"), len(letters))
            if not set(letters[:cut]) <= _GIT_COMMIT_SHORT:
                return False
            if cut < len(letters) and letters[cut] != "S":
                messaged = True
                takes_value = cut == len(letters) - 1
        else:
            return False
    return not takes_value and (messaged or no_edit)


def _git_reads_only(args: list[str]) -> bool:
    """``git <subcommand> ...`` for a subcommand that writes no worktree file,
    named first: no global option, ``-c`` included.
    """
    if not args:
        return False
    subcommand, rest = args[0], args[1:]
    match subcommand:
        case "status" | "diff" | "log" | "show":
            return not _git_policy([subcommand, *rest]).requires_approval
        case "grep":
            return not any(map(_git_grep_runs_program, rest))
    return False


def _git_grep_runs_program(arg: str) -> bool:
    if _GIT_GREP_RUNNING.fullmatch(arg):
        return True
    if not arg.startswith("--") or arg == "--":
        return False
    return any(
        _matches_long_option(arg, option) for option in _GIT_GREP_RUNNING_LONG
    ) or not any(_matches_long_option(arg, option) for option in _GIT_GREP_SAFE_LONG)


def has_option_guardrails(tokens: list[str]) -> bool:
    return bool(tokens) and _command_name(tokens[0]) in _OPTION_GATED_COMMANDS


def _parsed_file_operands(command: str, args: list[str]) -> list[str] | None:
    """The files a reader whose first operand may be code is given, or
    ``None`` for any other command.
    """
    match command:
        case "git":
            return git_operands(args)
        case "jq":
            return list(_jq_operands(args).files)
        case "rg":
            return _rg_arguments(args).files
        case "sed":
            parsed = _sed_arguments(args)
            return None if parsed is None else parsed[1]
    return None


def git_operands(args: list[str]) -> list[str]:
    operands: list[str] = []
    options_ended = False
    for token in _without_git_global_flags(args)[1:]:
        if token == "--" and not options_ended:
            options_ended = True
        elif options_ended or not token.startswith("-"):
            operands.append(token)
            operands.extend(_git_revision_paths(token))
    return operands


_GIT_PATTERN_VALUE_OPTIONS = frozenset({
    "-G",
    "-I",
    "-S",
    "--after",
    "--anchored",
    "--author",
    "--before",
    "--committer",
    "--date",
    "--find-object",
    "--grep",
    "--ignore-matching-lines",
    "--line-prefix",
    "--since",
    "--until",
    "--word-diff-regex",
})
# Git for Windows reads a backslash in a pathspec as a directory separator.
_GIT_WILDCARD = re.compile(r"[*?\[]" if sys.platform == "win32" else r"[*?\[\\]")


def _git_pathspec_words(args: list[str]) -> list[str]:
    words: list[str] = []
    options_ended = False
    pattern_follows = False
    for token in args:
        if pattern_follows:
            pattern_follows = False
        elif token == "--" and not options_ended:
            options_ended = True
        elif options_ended or not token.startswith("-"):
            words.append(token)
        else:
            pattern_follows = token in _GIT_PATTERN_VALUE_OPTIONS
    return words


def _git_pathspec_matches_many(token: str) -> bool:
    # gitglossary(7): git matches wildcards in a pathspec itself, after the
    # shell, and attr: magic selects files by attribute, not by name.
    if token.startswith(":"):
        magic = _GIT_PATHSPEC_PREFIX.match(token)
        assert magic is not None
        long_magic = [word.strip() for word in (magic["long"] or "").split(",")]
        if set(magic["short"] or "") & {"!", "^"} or "exclude" in long_magic:
            return False
        if any(word.startswith("attr") or word == "icase" for word in long_magic):
            return True
        if "literal" in long_magic:
            return False
    return bool(_GIT_WILDCARD.search(token))


_GIT_INDEX_STAGE = re.compile(r":[0-3]:")
_GIT_PATHSPEC_PREFIX = re.compile(r":(?:\((?P<long>[^)]*)\)|(?P<short>[/!^]*):?)")


def _git_revision_paths(token: str) -> list[str]:
    # gitrevisions(7): <rev>:<path> and :[<n>:]<path> name a file's committed
    # or staged copy, and <rev> may hold colons itself (HEAD@{<date>}, ^{/<text>}).
    # gitglossary(7): a pathspec may start with magic, :/:<path> or
    # :(top)<path>, while !, ^ and exclude magic leave the path out.
    if not token.startswith(":"):
        return [
            token[index + 1 :]
            for index, char in enumerate(token)
            if char == ":" and token[index + 1 :]
        ]
    if stage := _GIT_INDEX_STAGE.match(token):
        start = stage.end()
    else:
        magic = _GIT_PATHSPEC_PREFIX.match(token)
        assert magic is not None
        if set(magic["short"] or "") & {"!", "^"} or "exclude" in (
            magic["long"] or ""
        ).split(","):
            return []
        start = magic.end()
    return [token[start:]] if token[start:] else []


_GIT_DIFF_FLAGS = frozenset({
    "--cached",
    "--name-only",
    "--name-status",
    "--staged",
    "--stat",
    "-p",
    "-w",
})


def _git_diff_reads_the_index(args: list[str]) -> bool:
    if "--no-index" in args:
        return False
    for token in args:
        if token not in _GIT_DIFF_FLAGS:
            return False
        if token in {"--cached", "--staged"}:
            return True
    return False


def _git_diff_first_path(args: list[str]) -> str | None:
    while args[:1] and args[0] in _GIT_DIFF_FLAGS:
        args = args[1:]
    if args[:1] == ["--"]:
        return args[1] if len(args) > 1 else None
    if args and not args[0].startswith("-"):
        return args[0]
    return None


def path_candidates(
    tokens: list[str],
    *,
    inspect_positional_paths: bool,
    grep_pattern_may_be_omitted: bool = False,
) -> tuple[str, ...]:
    """Return operands and known option values that may name filesystem paths."""
    if not tokens:
        return ()

    policy = analyze_shell_command_policy(tokens)
    candidates = list(policy.option_path_values)
    if not (inspect_positional_paths or policy.inspect_positional_paths):
        return tuple(candidates)

    command = _command_name(tokens[0])
    parsed = _parsed_file_operands(command, tokens[1:])
    if parsed is not None:
        return (*candidates, *parsed)
    if command == "grep":
        return (
            *candidates,
            *_grep_positional_paths(
                tokens[1:], pattern_may_be_omitted=grep_pattern_may_be_omitted
            ),
        )

    options_ended = False
    for token in tokens[1:]:
        if token == "--":
            options_ended = True
            continue
        if not options_ended and token.startswith("-"):
            continue
        if command == "chmod" and token.startswith("+"):
            continue
        candidates.append(token)
    # Bare ``cd`` (or ``cd -L`` / ``cd -P`` / ``cd --``) targets ``$HOME``;
    # validate ``~`` so it cannot silently leave the workspace.
    if command in {"cd", "chdir"} and not candidates and "-" not in tokens[1:]:
        candidates.append("~")
    return tuple(candidates)


_GH_READ_SUBCOMMANDS = {
    "pr": frozenset({"view", "checks", "list", "diff", "status"}),
    "run": frozenset({"view", "list"}),
    "issue": frozenset({"view", "list"}),
    "repo": frozenset({"view"}),
}
_GH_BROWSER_OPTIONS = frozenset({"-w", "--web"})
_GH_API_VALUE_OPTIONS = frozenset({
    "-X",
    "--method",
    "-H",
    "--header",
    "-f",
    "--raw-field",
    "-F",
    "--field",
    "-q",
    "--jq",
    "-t",
    "--template",
    "--cache",
    "-p",
    "--preview",
    "--input",
})
_GH_API_FLAGS = frozenset({
    "--paginate",
    "--slurp",
    "-i",
    "--include",
    "--silent",
    "--verbose",
})
_GH_GROUP_AND_SUBCOMMAND = 2
_GRAPHQL_READ = re.compile(r"\s*(?:#[^\n]*\n\s*)*(?:query\b|\{)")
_GRAPHQL_WRITE = re.compile(r"\b(?:mutation|subscription)\b")


_SHELL_SPECIAL = frozenset("$`\\{}*?[]~<>()|;&!\n")
_DOUBLE_QUOTE_SPECIAL = frozenset("$`\\")


def plain_shell_words(text: str) -> bool:
    """Whether the shell passes these words on as written: nothing outside
    single quotes expands, globs or redirects.
    """
    quote: str | None = None
    for char in text:
        if quote == "'":
            if char == "'":
                quote = None
        elif quote == '"':
            if char == '"':
                quote = None
            elif char in _DOUBLE_QUOTE_SPECIAL:
                return False
        elif char in "'\"":
            quote = char
        elif char in _SHELL_SPECIAL:
            return False
    return quote is None


def _off_host(arg: str) -> bool:
    return "://" in arg or arg.startswith("//")


def _repo_on_another_host(args: list[str]) -> bool:
    for index, arg in enumerate(args):
        if arg in {"-R", "--repo"}:
            value = args[index + 1] if index + 1 < len(args) else ""
        elif arg.startswith("--repo="):
            value = arg.removeprefix("--repo=")
        elif arg.startswith("-R") and len(arg) > len("-R"):
            value = arg.removeprefix("-R")
        else:
            continue
        if value.count("/") > 1:
            return True
    return False


def runs_gh(command: str) -> bool:
    """Whether ``command``'s first word is the GitHub CLI, by any path."""
    first = command.split(maxsplit=1)[:1]
    if not first:
        return False
    name = first[0].replace("\\", "/").rsplit("/", 1)[-1].lower()
    return name.removesuffix(".exe") == "gh"


def gh_reads(args: list[str]) -> bool:
    """Whether ``gh <args>`` only reads from GitHub.

    ``gh api`` reads when nothing sets a method other than GET, sends a body,
    or overrides the method in a header. Fields are a body except on
    ``graphql``, where the one ``query`` must be a query, read inline.
    """
    if len(args) < _GH_GROUP_AND_SUBCOMMAND:
        return False
    group, subcommand = args[0], args[1]
    # A read stays on the user's GitHub host: a URL or another host is a channel out.
    if any(_off_host(arg) for arg in args) or _repo_on_another_host(args):
        return False
    if group == "repo" and any(arg.count("/") > 1 for arg in args[2:]):
        return False
    if group == "api":
        return _gh_api_reads(args[1:])
    if subcommand not in _GH_READ_SUBCOMMANDS.get(group, frozenset()):
        return False
    return not any(_gh_opens_browser(arg) for arg in args[2:])


def _gh_opens_browser(arg: str) -> bool:
    """``--web``, or ``-w`` alone or bundled with other shorthands (``-cw``)."""
    if arg.startswith("--"):
        return arg in _GH_BROWSER_OPTIONS or arg.startswith("--web=")
    return arg.startswith("-") and "w" in arg[1:]


def _gh_api_reads(args: list[str]) -> bool:
    parsed = _gh_api_arguments(args)
    if parsed is None:
        return False
    options, endpoint = parsed
    fields: list[str] = []
    for name, value in options:
        if (
            (name in {"-X", "--method"} and value.upper() != "GET")
            or name == "--input"
            or (name in {"-H", "--header"} and "override" in value.casefold())
        ):
            return False
        if name in {"-f", "--raw-field", "-F", "--field"}:
            fields.append(value)
    if not fields:
        return endpoint != "graphql"
    return endpoint == "graphql" and _graphql_reads(fields)


def _gh_api_arguments(args: list[str]) -> tuple[list[tuple[str, str]], str] | None:
    """``gh api``'s options with their values, and its one endpoint."""
    options: list[tuple[str, str]] = []
    endpoints: list[str] = []
    index = 0
    while index < len(args):
        arg = args[index]
        index += 1
        if arg in _GH_API_FLAGS:
            continue
        name, value = _gh_option(arg)
        if name is None:
            endpoints.append(arg)
            continue
        if name not in _GH_API_VALUE_OPTIONS:
            return None
        if value is None:
            if index >= len(args):
                return None
            value = args[index]
            index += 1
        options.append((name, value))
    return (options, endpoints[0]) if len(endpoints) == 1 else None


def _gh_option(arg: str) -> tuple[str | None, str | None]:
    if arg.startswith("--"):
        name, sep, value = arg.partition("=")
        return name, value if sep else None
    if arg.startswith("-") and len(arg) > 1:
        return arg[:2], arg[2:] or None
    return None, None


def _graphql_reads(fields: list[str]) -> bool:
    queries = 0
    for field in fields:
        key, _, value = field.partition("=")
        if value.startswith("@"):
            return False
        if key == "query":
            queries += 1
            if not _GRAPHQL_READ.match(value) or _GRAPHQL_WRITE.search(value):
                return False
    return queries == 1
