from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field, replace
import fnmatch
import glob
import os
from pathlib import Path
import posixpath
import re
import shlex
from typing import ClassVar, NamedTuple

from pydantic import BaseModel, Field, ValidationInfo, computed_field, field_validator

from vibe.core.config.shell_timeouts import shell_timeout_seconds
from vibe.core.scratchpad import is_scratchpad_path
from vibe.core.tools.arity import build_session_pattern
from vibe.core.tools.base import BaseTool, BaseToolConfig, BaseToolState, ToolPermission
from vibe.core.tools.builtins._shell_command_policy import (
    ONLY_READING_COMMANDS_POSIX,
    READ_ONLY_COMMANDS_POSIX,
    READ_ONLY_COMMANDS_WINDOWS,
    analyze_shell_command_policy,
    git_repository_identity,
    git_repository_requires_approval,
    has_option_guardrails,
    path_candidates,
    reads_only,
)
from vibe.core.tools.builtins._shell_permission_analysis import (
    ShellArgument,
    ShellPermissionAnalysis,
    analyze_shell_command,
    shell_arguments,
    shell_read_commands,
)
from vibe.core.tools.builtins._shell_read_allowlist import shell_line_writes_nothing
from vibe.core.tools.permissions import (
    PermissionContext,
    PermissionScope,
    RequiredPermission,
)
from vibe.core.tools.utils import (
    DEFAULT_SENSITIVE_PATTERNS,
    ambient_workspace,
    is_path_within_workdir,
    is_saved_output_path,
    is_stream_device_path,
    matches_sensitive_pattern,
    names_a_link,
    resolve_tool_path,
    shell_path_scope_root,
    ungranted_paths,
)
from vibe.core.utils.bash_parser import parse_bash
from vibe.core.utils.shell import uses_posix_shell
from vibe.core.workspace import Workspace
from vibe.permissions import PathGrantScope, path_grant_pattern
from vibe.utils.paths import normalize_windows_path


def _extract_commands(command: str) -> list[str]:
    return list(analyze_shell_command(command).command_parts)


def default_read_only_commands() -> list[str]:
    return list(
        READ_ONLY_COMMANDS_POSIX if uses_posix_shell() else READ_ONLY_COMMANDS_WINDOWS
    )


def _get_default_allowlist() -> list[str]:
    common = ["cd", "echo", "git diff", "git log", "git status", "tree", "whoami"]
    return common + default_read_only_commands()


def _get_default_denylist() -> list[str]:
    common = ["gdb", "pdb", "passwd"]

    if not uses_posix_shell():
        return common + ["cmd /k", "powershell -NoExit", "pwsh -NoExit", "notepad"]

    return common + [
        "nano",
        "vim",
        "vi",
        "emacs",
        "bash -i",
        "sh -i",
        "zsh -i",
        "fish -i",
        "dash -i",
        "screen",
        "tmux",
    ]


def _get_default_denylist_standalone() -> list[str]:
    common = ["python", "python3", "ipython"]

    if not uses_posix_shell():
        return common + ["cmd", "powershell", "pwsh", "notepad"]

    return common + ["bash", "sh", "nohup", "vi", "vim", "emacs", "nano", "su"]


_MUTATING_PATH_COMMANDS = {
    "cd",
    "chmod",
    "chown",
    "cp",
    "mkdir",
    "mv",
    "rm",
    "tee",
    "touch",
}

# Every command whose path arguments must be checked against the workdir
# boundary. This must stay a superset of the read-only allowlist: any command
# that can be auto-allowed (see _is_unconditionally_allowed) has to have its
# paths inspected first, otherwise `grep root /etc/passwd`, `od -c ~/.ssh/id_rsa`
# and friends would read outside the workdir without ever requiring the
# OUTSIDE_DIRECTORY permission.
_PATH_COMMANDS = _MUTATING_PATH_COMMANDS | ONLY_READING_COMMANDS_POSIX


def _split_command_tokens(command: str) -> list[str]:
    # Windows needs no special case: Git Bash honours backslash escapes like any
    # POSIX shell, so keeping them literal would read `\"` as an opening quote.
    try:
        return shlex.split(command)
    except ValueError:
        return command.split()


def _wrapped_guardrail_commands(command: str) -> list[str]:
    """Extract statically visible commands run by shell builtins and wrappers."""
    tokens = _split_command_tokens(command)
    if not tokens:
        return []

    if tokens[0] == "eval":
        evaluated = " ".join(tokens[1:])
        if not evaluated:
            return []
        return list(analyze_shell_command(evaluated).command_parts)

    arguments: list[str] = []
    if Path(tokens[0]).name in _POSIX_COMMAND_WRAPPERS:
        # env, timeout and friends run their operand: an allowlisted wrapper
        # must not carry the operand past its own guardrails. An unreadable
        # operand is not guessed: the wrapper is asked for as written.
        arguments = _wrapper_operand(command) or []
    elif tokens[0] in {"builtin", "command"}:
        arguments = _builtin_arguments(tokens)
    elif tokens[0] == "exec":
        arguments = _exec_arguments(tokens)
    return [shlex.join(arguments)] if arguments else []


def _wrapper_operand(command: str) -> list[str] | None:
    """The command a POSIX wrapper runs, ``None`` when unreadable, else empty."""
    tokens = _split_command_tokens(command)
    grammar = _POSIX_COMMAND_WRAPPERS.get(Path(tokens[0]).name) if tokens else None
    if grammar is None:
        return []
    # Passing tokens keeps _read_command's <redirect> marker on the operand.
    return _wrapped_command(shell_arguments(command, tokens), grammar)


def _unreadable_wrapper_needs_approval(
    part: str, sensitive_file_patterns: list[str]
) -> bool:
    """Whether the guardrails must approve a wrapper as written.

    A wrapper whose command cannot be read is approved as written. With
    sensitive-file patterns, that check already requires the exact command
    (session pattern ``part``) for it, so asking again would only repeat it.
    """
    return not sensitive_file_patterns and _wrapper_operand(part) is None


def _builtin_arguments[T: str](tokens: list[T]) -> list[T]:
    """The command ``builtin`` or ``command`` runs, empty when it runs none."""
    if tokens[0] == "builtin":
        return tokens[2:] if tokens[1:2] == ["--"] else tokens[1:]
    arguments = tokens[1:]
    while arguments and arguments[0] in {"-p", "--"}:
        arguments = arguments[1:]
    # ``command -v``/``-V`` only describes its operand.
    return [] if arguments[:1] in (["-v"], ["-V"]) else arguments


def _exec_arguments(tokens: list[str]) -> list[str]:
    """The exec operand boundary shared by command and sensitive-path discovery."""
    index = 1
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            index += 1
            break
        if token == "-a":
            index += 2
            continue
        if token.startswith("-"):
            index += 1
            continue
        break
    if index >= len(tokens):
        return []
    return tokens[index:]


def _expand_guardrail_commands(command_parts: list[str]) -> list[str]:
    """Expand shell wrappers without dropping repeated command occurrences."""
    return [part for part, _ in _expand_guardrail_command_inputs(command_parts)]


def _expand_guardrail_command_inputs(
    command_parts: list[str],
) -> list[tuple[str, bool]]:
    """Each expanded command, and whether a wrapper appends input operands to it."""
    return [
        (part, operands_from_input)
        for part, operands_from_input, _ in _expand_guardrail_command_tree(
            command_parts
        )
    ]


def _expand_guardrail_command_origins(
    command_parts: list[str],
) -> list[tuple[str, bool]]:
    """Each expanded command, and whether a wrapper re-quoted it."""
    return [
        (part, from_wrapper)
        for part, _, from_wrapper in _expand_guardrail_command_tree(command_parts)
    ]


def _expand_guardrail_command_tree(
    command_parts: list[str],
) -> list[tuple[str, bool, bool]]:
    """Each expanded command, whether a wrapper appends input operands to it,
    and whether it comes from a wrapper.

    Repository guardrails depend on the directory reached at each occurrence,
    so equal command text cannot be deduplicated globally. The ancestry set only
    prevents a pathological wrapper expansion from cycling within one branch.
    """
    expanded: list[tuple[str, bool, bool]] = []
    pending = [(part, frozenset[str](), False, False) for part in command_parts]
    while pending:
        part, ancestors, operands_from_input, under_xargs = pending.pop(0)
        expanded.append((part, operands_from_input, bool(ancestors)))
        if part in ancestors:
            continue
        next_ancestors = ancestors | {part}
        tokens = _split_command_tokens(part)
        name = Path(tokens[0]).name if tokens else ""
        if name in _INPUT_OPERAND_WRAPPERS:
            # xargs gives its command /dev/null as stdin, so a nested xargs
            # that reads stdin only passes on the operands its outer one
            # appended; one that reads an argument file appends its own.
            options = _xargs_options(tokens)
            arg_file = _xargs_arg_file(options)
            # Operands an outer xargs appended still reach the command.
            operands_from_input = _appends_input_operands(options) and (
                operands_from_input
                or (
                    arg_file != "/dev/null"
                    and (not under_xargs or arg_file not in {None, *_STDIN_FILES})
                )
            )
            # Set at any depth below an xargs, through the other wrappers too.
            under_xargs = True
        else:
            # Only a wrapper passes the appended operands on: eval would read
            # them as more script.
            operands_from_input &= name in _OPERAND_PASSING_COMMANDS
        # Depth first: a wrapped command runs before the next outer one, so a
        # later cd must not move the directory its operands resolve from.
        pending[0:0] = [
            (wrapped, next_ancestors, operands_from_input, under_xargs)
            for wrapped in _wrapped_guardrail_commands(part)
        ]
    return expanded


_WORKING_DIRECTORY_COMMANDS = {
    "cd",
    "chdir",
    "pushd",
    "push-location",
    "pushl",
    "set-location",
    "sl",
}
_WORKING_DIRECTORY_POP_COMMANDS = {"popd", "pop-location", "popl"}
_CD_HOME_COMMANDS = {"cd", "chdir"}
_CD_ALLOWED_SHORT_FLAGS = frozenset("LPe@")
_SHELL_GLOB_CHARACTERS = frozenset("*?[")


def _is_working_directory_command(command: str) -> bool:
    return command.casefold() in (
        _WORKING_DIRECTORY_COMMANDS | _WORKING_DIRECTORY_POP_COMMANDS
    )


def _working_directory_target(command: str, args: list[str]) -> tuple[str | None, bool]:
    """Return ``(target, is_unknown)`` for a working-directory command."""
    operands: list[str] = []
    options_ended = False
    for token in args:
        if not options_ended and token == "--":
            options_ended = True
            continue
        if not options_ended and token.startswith("-"):
            if (
                token != "-"
                and command in _CD_HOME_COMMANDS
                and set(token[1:]) <= _CD_ALLOWED_SHORT_FLAGS
            ):
                continue
            return None, True
        operands.append(token)

    if not operands:
        if command in _CD_HOME_COMMANDS:
            return "~", False
        # Swapping an existing directory stack cannot introduce a new path.
        return None, command not in {"pushd", "push-location"}
    if len(operands) != 1 or any(
        character in operands[0] for character in _SHELL_GLOB_CHARACTERS
    ):
        return None, True
    return operands[0], False


def _update_guardrail_cwds(tokens: list[str], possible_cwds: set[Path]) -> bool:
    """Track every statically possible cwd; return whether it became unknown."""
    if not tokens:
        return False
    command = tokens[0].replace("\\", "/").rsplit("/", 1)[-1].casefold()
    if command in _WORKING_DIRECTORY_POP_COMMANDS:
        # The cwd set is monotonic, so a plain pop can only return to a location
        # already recorded by an earlier push. Named/option-bearing stacks are
        # not statically knowable and therefore fail closed.
        return len(tokens) != 1
    if command not in _WORKING_DIRECTORY_COMMANDS:
        return False
    target, is_unknown = _working_directory_target(command, tokens[1:])
    if is_unknown:
        return True
    if target is not None:
        possible_cwds.update(
            resolve_tool_path(target, cwd) for cwd in tuple(possible_cwds)
        )
    return False


def _git_repository_permission_pattern(
    command: str, possible_cwds: set[Path], *, cwd_is_unknown: bool
) -> str:
    """Key a Git-reader approval to every repository it may inspect."""
    identities: set[str] = set()
    for cwd in possible_cwds:
        identity = git_repository_identity(cwd)
        if identity is None:
            try:
                identity = f"directory:{cwd.resolve()}"
            except OSError:
                identity = f"directory:{cwd.absolute()}"
        identities.add(identity)
    if cwd_is_unknown:
        identities.add("dynamic-directory")
    return f"{command} [git repositories: {' | '.join(sorted(identities))}]"


def _collect_outside_paths(
    command_parts: list[str],
    *,
    workspace: Workspace | None = None,
    scratchpad_dir: Path | None = None,
    saved_outputs_dir: Path | None = None,
    grep_pattern_may_be_omitted: bool = False,
) -> dict[str, str]:
    """Collect canonical paths referenced outside the workdir.

    Maps each canonical path to the token that named it, the spelling a refusal
    reports. Iterates file-manipulating commands (see _PATH_COMMANDS) and
    inspects their arguments as candidate paths. Skips flags (-r, --recursive)
    and chmod mode strings (+x).

    Only invoked under POSIX-shell semantics (see resolve_permission), where "/"
    is a valid path separator — including Git Bash on Windows, whose paths can
    look like /c/Users/... even though os.sep is "\\" there. Git Bash also
    accepts backslash-separated Windows paths.
    """
    workspace = workspace or ambient_workspace()
    # A relative operand is read from every directory an earlier ``cd`` may
    # have moved to, as the Git guardrail does, not only from the workdir.
    possible_cwds = {workspace.cwd}

    def is_within_workdir(path: str) -> bool:
        return is_path_within_workdir(path, workspace=workspace)

    def is_outside(path: str) -> bool:
        return not (
            is_within_workdir(path)
            or is_scratchpad_path(path, scratchpad_dir=scratchpad_dir)
        )

    paths: dict[str, str] = {}
    budget = _new_walk_budget()
    entries_change_elsewhere = _entries_change_elsewhere(
        _expand_guardrail_commands(command_parts)
    )
    for part, from_wrapper in _expand_guardrail_command_origins(command_parts):
        tokens = _split_command_tokens(part)
        command = Path(tokens[0]).name if tokens else None
        if not command:
            continue
        cwds = tuple(possible_cwds)
        moves = _is_working_directory_command(command)
        # A bare name is a path when it is a cd's operand, or once a cd may
        # have left the workdir: there it names something outside.
        bare_is_path = moves or any(cwd != workspace.cwd for cwd in cwds)
        candidates = path_candidates(
            tokens,
            inspect_positional_paths=command in _PATH_COMMANDS or moves,
            grep_pattern_may_be_omitted=grep_pattern_may_be_omitted,
        )
        for word in _live_glob_words(part, from_wrapper=from_wrapper):
            if word in candidates:
                for path, supplied in _glob_outside_matches(
                    word,
                    cwds,
                    budget,
                    is_outside,
                    entries_may_change=entries_change_elsewhere(part),
                ).items():
                    paths.setdefault(path, supplied)
        for token in candidates:
            # Only consider tokens that look like paths
            if not (
                bare_is_path
                or token.startswith("/")
                or token.startswith("~")
                or token.startswith(".")
                or "/" in token
                or "\\" in token
                or any(names_a_link(token, cwd) for cwd in cwds)
            ):
                continue
            path_token = normalize_windows_path(token)
            if is_stream_device_path(path_token):
                continue
            for cwd in cwds:
                resolved = resolve_tool_path(path_token, cwd)
                # From the workdir, the token is checked as the shell runs it.
                probe = path_token if cwd == workspace.cwd else str(resolved)
                if (
                    is_within_workdir(probe)
                    or is_scratchpad_path(probe, scratchpad_dir=scratchpad_dir)
                    or is_saved_output_path(path_token, cwd, saved_outputs_dir)
                ):
                    continue
                paths.setdefault(str(resolved), path_token)
        # A cd may fail, or run in a pipeline's subshell: its target only
        # joins the places the shell may stand.
        _update_guardrail_cwds(tokens, possible_cwds)
    return paths


def _collect_outside_dirs(
    command_parts: list[str],
    *,
    workspace: Workspace | None = None,
    scratchpad_dir: Path | None = None,
) -> set[str]:
    """Compatibility helper returning parents for outside paths."""
    paths = _collect_outside_paths(
        command_parts, workspace=workspace, scratchpad_dir=scratchpad_dir
    )
    return {
        str(Path(path) if Path(path).is_dir() else Path(path).parent) for path in paths
    }


@dataclass(frozen=True)
class SensitiveReadPaths:
    files: set[str]
    requires_exact_command: bool = False


_POSIX_OPAQUE_INTERPRETERS = frozenset({
    "bash",
    "sh",
    "dash",
    "zsh",
    "ksh",
    "fish",
    "csh",
    "tcsh",
})
# Shell options such as dotglob, nocaseglob or extglob let a later glob match
# names Python's glob does not.
_GLOB_OPTION_COMMANDS = frozenset({"shopt", "setopt", "unsetopt"})
# Bracket forms Bash and Zsh expand that Python's glob reads differently.
_UNSUPPORTED_BRACKET_FORMS = ("[^", "[[:", "[[=", "[[.")


@dataclass(frozen=True)
class _WrapperGrammar:
    """Options a command-running wrapper accepts before the command it runs.

    An option outside the grammar, including an abbreviated long option, makes
    the wrapped command unknown rather than guessed.
    """

    short_flags: frozenset[str] = frozenset()
    short_values: frozenset[str] = frozenset()
    short_optional_values: frozenset[str] = frozenset()
    long_flags: frozenset[str] = frozenset()
    long_values: frozenset[str] = frozenset()
    long_optional_values: frozenset[str] = frozenset()
    numeric_short_option: bool = False
    leading_operands: int = 0
    skips_assignments: bool = False
    dash_is_flag: bool = False
    short_optional_values_take_next_operand: bool = False
    assignments_between_options: re.Pattern[str] | None = None


_POSIX_COMMAND_WRAPPERS = {
    "env": _WrapperGrammar(
        short_flags=frozenset("0iv"),
        short_values=frozenset("u"),
        long_flags=frozenset({"--debug", "--ignore-environment", "--null"}),
        long_values=frozenset({"--unset"}),
        skips_assignments=True,
        # A lone - is the POSIX spelling of -i.
        dash_is_flag=True,
    ),
    "nice": _WrapperGrammar(
        short_values=frozenset("n"),
        long_values=frozenset({"--adjustment"}),
        numeric_short_option=True,
    ),
    "nohup": _WrapperGrammar(),
    "setsid": _WrapperGrammar(
        short_flags=frozenset("cfw"),
        long_flags=frozenset({"--ctty", "--fork", "--wait"}),
    ),
    "stdbuf": _WrapperGrammar(
        short_values=frozenset("eio"),
        long_values=frozenset({"--error", "--input", "--output"}),
    ),
    "time": _WrapperGrammar(
        short_flags=frozenset("apqv"),
        short_values=frozenset("of"),
        long_flags=frozenset({"--append", "--portability", "--quiet", "--verbose"}),
        long_values=frozenset({"--format", "--output"}),
    ),
    "timeout": _WrapperGrammar(
        short_flags=frozenset("fpv"),
        short_values=frozenset("ks"),
        long_flags=frozenset({"--foreground", "--preserve-status", "--verbose"}),
        long_values=frozenset({"--kill-after", "--signal"}),
        leading_operands=1,
    ),
    "xargs": _WrapperGrammar(
        short_flags=frozenset("0oprtx"),
        short_values=frozenset("adEIJLnPRsS"),
        short_optional_values=frozenset("eil"),
        long_flags=frozenset({
            "--exit",
            "--interactive",
            "--no-run-if-empty",
            "--null",
            "--open-tty",
            "--show-limits",
            "--verbose",
        }),
        long_values=frozenset({
            "--arg-file",
            "--delimiter",
            "--max-args",
            "--max-chars",
            "--max-procs",
            "--process-slot-var",
        }),
        long_optional_values=frozenset({"--eof", "--max-lines", "--replace"}),
    ),
}
# These wrappers append operands read from input to the command they run.
_INPUT_OPERAND_WRAPPERS = frozenset({"xargs"})
# These pass the operands appended to them on to the command they run.
_OPERAND_PASSING_COMMANDS = frozenset(_POSIX_COMMAND_WRAPPERS) | {
    "builtin",
    "command",
    "exec",
}
# Argument files that name the stdin xargs would otherwise read.
_STDIN_FILES = frozenset({"-", "/dev/stdin", "/dev/fd/0", "/proc/self/fd/0"})


def _wrapper_long_option_width(token: str, grammar: _WrapperGrammar) -> int | None:
    name, separator, _ = token.partition("=")
    if name in grammar.long_optional_values or (
        name in grammar.long_flags and not separator
    ):
        return 1
    if name in grammar.long_values:
        return 1 if separator else 2
    return None


def _xargs_options(tokens: list[str]) -> dict[str, str]:
    """The short option letters and long option names xargs is given, with values.

    An option without a value maps to an empty string.
    """
    grammar = _POSIX_COMMAND_WRAPPERS[Path(tokens[0]).name]
    options: dict[str, str] = {}
    index = 1
    while index < len(tokens) and tokens[index] not in {"-", "--"}:
        token = tokens[index]
        if not token.startswith("-"):
            break
        width = _wrapper_option_width(token, grammar) or 1
        following = tokens[index + 1] if width > 1 and index + 1 < len(tokens) else ""
        if token.startswith("--"):
            name, _, value = token.partition("=")
            # One key per option, so the last spelling given wins.
            options[{"--arg-file": "a"}.get(name, name)] = value or following
        else:
            for position, option in enumerate(token[1:], start=2):
                options[option] = ""
                if option in grammar.short_values | grammar.short_optional_values:
                    options[option] = token[position:] or following
                    break
        index += width
    return options


def _xargs_arg_file(options: dict[str, str]) -> str | None:
    """The argument file xargs reads, with an absolute path normalised."""
    arg_file = options.get("a")
    if arg_file and arg_file.startswith("/"):
        # POSIX normpath keeps a leading ``//``, which names the same file here.
        return "/" + posixpath.normpath(arg_file).lstrip("/")
    return arg_file


def _appends_input_operands(options: dict[str, str]) -> bool:
    """Whether xargs gives its command operands read from input, and no terminal.

    With ``-I``/``-i``/``--replace`` input only fills a placeholder, so the
    command can run bare; ``-o``/``--open-tty`` hands it the terminal.
    """
    return not options.keys() & {"I", "i", "o", "--open-tty", "--replace"}


def _wrapper_option_width(
    token: str, grammar: _WrapperGrammar, following: str | None = None
) -> int | None:
    """Tokens one wrapper option occupies, or ``None`` outside the grammar."""
    if token.startswith("--"):
        return _wrapper_long_option_width(token, grammar)
    if grammar.numeric_short_option and token[1:].isdigit():
        return 1
    for position, option in enumerate(token[1:], start=2):
        if option in grammar.short_flags:
            continue
        if option in grammar.short_optional_values:
            takes_next_operand = (
                grammar.short_optional_values_take_next_operand
                and position == len(token)
                and following is not None
                and not following.startswith("-")
            )
            return 2 if takes_next_operand else 1
        if option in grammar.short_values:
            return 1 if position < len(token) else 2
        return None
    return 1


def _word_after(tokens: list[str], index: int) -> str | None:
    return tokens[index + 1] if index + 1 < len(tokens) else None


def _assignment_between_options(token: str, grammar: _WrapperGrammar) -> bool:
    pattern = grammar.assignments_between_options
    return pattern is not None and pattern.match(token) is not None


def _wrapped_command(tokens: list[str], grammar: _WrapperGrammar) -> list[str] | None:
    """The command a wrapper runs, or ``None`` when it cannot be read with certainty."""
    index = 1
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            index += 1
            break
        if _assignment_between_options(token, grammar):
            index += 1
            continue
        if not token.startswith("-") or (token == "-" and not grammar.dash_is_flag):
            break
        width = _wrapper_option_width(token, grammar, _word_after(tokens, index))
        if width is None:
            return None
        index += width
    index += grammar.leading_operands
    while grammar.skips_assignments and index < len(tokens) and "=" in tokens[index]:
        index += 1
    # An expansion before the command can split into further options or
    # into the command itself.
    if any(
        not isinstance(token, ShellArgument) or token.dynamic
        for token in tokens[1:index]
    ):
        return None
    return tokens[index:]


class _SensitiveCommand(NamedTuple):
    arguments: list[str]
    continuation_uncertain: bool = False
    operands_from_input: bool = False


def _posix_cwd_is_opaque(tokens: list[str]) -> bool:
    """Whether a command may move the shell to a directory it does not name."""
    command = Path(tokens[0]).name
    return (
        tokens[0] in {".", "source"}
        or (isinstance(tokens[0], ShellArgument) and tokens[0].dynamic)
        or (
            (command == "eval" or _is_working_directory_command(command))
            and any(
                not isinstance(token, ShellArgument) or token.dynamic
                for token in tokens[1:]
            )
        )
    )


def _sensitive_command_arguments(
    command_parts: list[str],
    read_commands: Callable[[str], list[str]] = shell_read_commands,
) -> tuple[list[_SensitiveCommand], bool]:
    commands: list[_SensitiveCommand] = []
    unknown = False
    pending = [_SensitiveCommand(shell_arguments(part)) for part in command_parts]
    while pending:
        queued = pending.pop(0)
        tokens = queued.arguments
        if not tokens:
            continue
        commands.append(queued)
        name = Path(tokens[0]).name
        if name in _POSIX_OPAQUE_INTERPRETERS:
            # Child interpreter operands are opaque. Their exact script can be
            # approved, but it cannot grant guessed files or a broader wrapper.
            unknown = True
        if name in _POSIX_COMMAND_WRAPPERS:
            wrapped = _wrapped_command(tokens, _POSIX_COMMAND_WRAPPERS[name])
            if wrapped is None:
                unknown = True
            elif wrapped:
                pending.insert(
                    0,
                    queued._replace(
                        arguments=wrapped,
                        operands_from_input=queued.operands_from_input
                        or name in _INPUT_OPERAND_WRAPPERS,
                    ),
                )
        elif tokens[0] == "exec":
            arguments = _exec_arguments(tokens)
            if arguments:
                # A successful exec replaces the shell. Its own operand can
                # be understood, but later outer reads may never execute.
                pending = [
                    following._replace(continuation_uncertain=True)
                    for following in pending
                ]
                pending.insert(0, queued._replace(arguments=arguments))
        elif tokens[0] in {"builtin", "command"}:
            if arguments := _builtin_arguments(tokens):
                pending.insert(0, queued._replace(arguments=arguments))
        elif tokens[0] == "eval":
            if any(
                not isinstance(token, ShellArgument) or token.dynamic
                for token in tokens[1:]
            ):
                unknown = True
            else:
                # eval reparses its decoded argument text; exec does not.
                # eval runs before the next outer command and can change its
                # working directory. Keep that order when binding operands.
                pending[0:0] = [
                    queued._replace(arguments=shell_arguments(part))
                    for part in read_commands(" ".join(tokens[1:]))
                ]
    return commands, unknown


# sudo's is_envar test for a word between its options.
_POSSIBLE_SUDO_ASSIGNMENT = re.compile(r"(?![-/]).*=", re.DOTALL)
_CERTAIN_SUDO_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_SUDO_OPTIONS = _WrapperGrammar(
    short_flags=frozenset("ABbEeHiKklNnPSsVv"),
    short_values=frozenset("aCcDgpRrTtUu"),
    short_optional_values=frozenset("h"),
    long_flags=frozenset({
        "--askpass",
        "--background",
        "--bell",
        "--edit",
        "--help",
        "--list",
        "--login",
        "--no-update",
        "--non-interactive",
        "--preserve-groups",
        "--remove-timestamp",
        "--reset-timestamp",
        "--set-home",
        "--shell",
        "--stdin",
        "--validate",
        "--version",
    }),
    long_values=frozenset({
        "--auth-type",
        "--chdir",
        "--chroot",
        "--close-from",
        "--command-timeout",
        "--group",
        "--host",
        "--login-class",
        "--other-user",
        "--prompt",
        "--role",
        "--type",
        "--user",
    }),
    long_optional_values=frozenset({"--preserve-env"}),
    skips_assignments=True,
    short_optional_values_take_next_operand=True,
    assignments_between_options=_POSSIBLE_SUDO_ASSIGNMENT,
)
_SUDO_CERTAIN_OPTIONS = replace(
    _SUDO_OPTIONS, assignments_between_options=_CERTAIN_SUDO_ASSIGNMENT
)
_DOAS_OPTIONS = _WrapperGrammar(
    short_flags=frozenset("Lns"), short_values=frozenset("Cu")
)
_PKEXEC_OPTIONS = _WrapperGrammar(
    short_values=frozenset("u"),
    long_flags=frozenset({
        "--disable-internal-agent",
        "--help",
        "--keep-cwd",
        "--version",
    }),
    long_values=frozenset({"--user"}),
)
_RUN0_OPTIONS = _WrapperGrammar(
    short_flags=frozenset("hV"),
    short_values=frozenset("Dgu"),
    long_flags=frozenset({"--help", "--no-ask-password", "--version"}),
    long_values=frozenset({
        "--area",
        "--background",
        "--chdir",
        "--description",
        "--group",
        "--lightweight",
        "--machine",
        "--nice",
        "--property",
        "--setenv",
        "--shell-prompt-prefix",
        "--slice",
        "--unit",
        "--user",
    }),
)
_SU_OPTIONS = _WrapperGrammar(
    short_flags=frozenset("PVfhlmp"),
    short_values=frozenset("Gcgsw"),
    long_flags=frozenset({
        "--fast",
        "--help",
        "--login",
        "--preserve-environment",
        "--pty",
        "--version",
    }),
    long_values=frozenset({
        "--command",
        "--group",
        "--session-command",
        "--shell",
        "--supp-group",
        "--whitelist-environment",
    }),
)
_FISH_OPTIONS = _WrapperGrammar(
    short_flags=frozenset("hilNnPv"),
    short_values=frozenset("CcDdfop"),
    long_flags=frozenset({
        "--help",
        "--interactive",
        "--login",
        "--no-config",
        "--no-execute",
        "--print-debug-categories",
        "--print-rusage-self",
        "--private",
        "--version",
    }),
    long_values=frozenset({
        "--command",
        "--debug",
        "--debug-output",
        "--debug-stack-frames",
        "--features",
        "--init-command",
        "--profile",
        "--profile-startup",
    }),
)
_FISH_SCRIPT_OPTIONS = frozenset({"-C", "-c", "--command", "--init-command"})
_PRIVILEGE_COMMANDS = {"sudo": _SUDO_OPTIONS, "doas": _DOAS_OPTIONS}
_SUDO_NAMES = frozenset({"sudo", "sudoedit"})
_SHELL_LONG_OPTIONS_WITH_VALUE = frozenset({"--init-file", "--rcfile"})
_SUDO_STDIN_PASSWORD = frozenset({"-S", "--stdin"})
_SUDO_ASKPASS_ASSIGNMENT = re.compile(r"(?<![\w${])SUDO_ASKPASS\+?=[^\s;&|]*")
_SUDO_ASKPASS_NAME = re.compile(r"(?<![\w${])SUDO_ASKPASS\b")
_DECLARATION = re.compile(r"\b(?:declare|export|local|readonly|set|setenv|typeset)\b")
_SIMPLE_COMMAND_END = re.compile(r"[\n;&|]")
_NO_TERMINAL_PROMPT = frozenset({"-A", "--askpass", "-n", "--non-interactive"})


class _PromptingCommand(NamedTuple):
    options: _WrapperGrammar
    options_without_prompt: frozenset[str]
    silent_form: str | None


_PROMPTING_COMMANDS = {
    "doas": _PromptingCommand(_DOAS_OPTIONS, frozenset({"-C", "-L", "-n"}), "doas -n"),
    "pkexec": _PromptingCommand(
        _PKEXEC_OPTIONS,
        frozenset({"--disable-internal-agent", "--help", "--version"}),
        "pkexec --disable-internal-agent",
    ),
    "run0": _PromptingCommand(
        _RUN0_OPTIONS,
        frozenset({"--no-ask-password", "-h", "--help", "-V", "--version"}),
        "run0 --no-ask-password",
    ),
    "su": _PromptingCommand(
        _SU_OPTIONS, frozenset({"-h", "--help", "-V", "--version"}), None
    ),
    "sudo": _PromptingCommand(_SUDO_CERTAIN_OPTIONS, _NO_TERMINAL_PROMPT, "sudo -n"),
    "sudoedit": _PromptingCommand(
        _SUDO_CERTAIN_OPTIONS, _NO_TERMINAL_PROMPT, "sudoedit -n"
    ),
}
_SUDO_OPTIONS_WITHOUT_PROMPT = frozenset({
    "-K",
    "-V",
    "-h",
    "-k",
    "--help",
    "--remove-timestamp",
    "--reset-timestamp",
    "--version",
})
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\[[^]]*\])?\+?=")
_EXPANSION_MARKS = frozenset("$`{")
_EXPANSION_PUNCTUATION = str.maketrans("", "", "$`{}()'\",")


def _expands(word: str) -> bool:
    return not _EXPANSION_MARKS.isdisjoint(word)


def _expansion_text(word: str) -> str:
    return word.translate(_EXPANSION_PUNCTUATION)


def _read_options(
    tokens: list[str], grammar: _WrapperGrammar
) -> tuple[set[str], list[str]]:
    spelled: set[str] = set()
    index = 1
    while index < len(tokens):
        token = tokens[index]
        if _assignment_between_options(token, grammar):
            index += 1
            continue
        if token in {"-", "--"}:
            break
        if not token.startswith("-"):
            return spelled, (tokens[index:] if _expands(token) else [])
        width = _wrapper_option_width(token, grammar, _word_after(tokens, index))
        if width is None:
            return spelled, tokens[index:]
        if token.startswith("--"):
            spelled.add(token.partition("=")[0])
        else:
            for option in token[1:]:
                spelled.add(f"-{option}")
                if option in grammar.short_values | grammar.short_optional_values:
                    break
        index += width
    return spelled, []


def _spelled_options(tokens: list[str], grammar: _WrapperGrammar) -> set[str]:
    return _read_options(tokens, grammar)[0]


def _may_spell_sudo_stdin(word: str) -> bool:
    if not word.startswith("-"):
        return _expands(word) and any(
            _may_spell_sudo_stdin(part) for part in _expansion_text(word).split()
        )
    if _expands(word):
        return True
    if word.startswith("--"):
        return len(word) > len("--") and "--stdin".startswith(word)
    return "S" in word


def _hands_sudo_stdin(tokens: list[str]) -> bool:
    spelled, unread = _read_options(tokens, _SUDO_OPTIONS)
    return bool(spelled & _SUDO_STDIN_PASSWORD) or any(
        _may_spell_sudo_stdin(word) for word in unread
    )


def _names_sudo(word: str) -> bool:
    return _expands(word) and "sudo" in _expansion_text(word).lower()


def _last_path_part(word: str) -> str:
    start = 0
    closers: list[str] = []
    quote = ""
    index = 0
    while index < len(word):
        character = word[index]
        if quote:
            if character == "\\" and quote != "'":
                index += 1
            elif character == quote[-1]:
                quote = ""
        elif closers and word.startswith("$'", index):
            quote = "$'"
            index += 1
        elif closers and character in "'\"":
            quote = character
        elif closers and character == "\\":
            index += 1
        elif character == "`" and closers[-1:] == ["`"]:
            closers.pop()
        elif character == "`":
            closers.append("`")
        elif character == "$" and word[index + 1 : index + 2] in {"(", "{"}:
            closers.append(")" if word[index + 1] == "(" else "}")
            index += 1
        elif closers and character in "({":
            closers.append(")" if character == "(" else "}")
        elif closers and character == closers[-1]:
            closers.pop()
        elif character == "/" and not closers:
            start = index + 1
        index += 1
    if (quote or closers) and not _names_sudo(word[start:]):
        return posixpath.basename(word)
    return word[start:]


def _command_name(word: str) -> str:
    name = _last_path_part(word)
    return "sudo" if _names_sudo(name) else name.lower()


def _option_values(
    tokens: list[str], grammar: _WrapperGrammar, wanted: frozenset[str]
) -> list[str]:
    values: list[str] = []
    index = 1
    while index < len(tokens):
        token = tokens[index]
        if token == "--" or not token.startswith("-") or token == "-":
            break
        width = _wrapper_option_width(token, grammar, _word_after(tokens, index))
        if width is None:
            break
        following = tokens[index + 1] if width > 1 and index + 1 < len(tokens) else ""
        if token.startswith("--"):
            name, _, attached = token.partition("=")
            if name in wanted:
                values.append(attached or following)
        else:
            for position, option in enumerate(token[1:], start=2):
                if option in grammar.short_values:
                    if f"-{option}" in wanted:
                        values.append(token[position:] or following)
                    break
        index += width
    return values


def _shell_scripts(tokens: list[str]) -> list[str]:
    interpreter = _command_name(tokens[0])
    if interpreter == "fish":
        return _option_values(tokens, _FISH_OPTIONS, _FISH_SCRIPT_OPTIONS)
    if interpreter not in _POSIX_OPAQUE_INTERPRETERS:
        return []
    reads_script = False
    index = 1
    while index < len(tokens) and tokens[index][:1] in {"-", "+"}:
        token = tokens[index]
        index += 1
        if token in {"-", "--"}:
            break
        if token.startswith("--"):
            name, equals, value = token.partition("=")
            if name == "--command" and equals:
                return [value]
            reads_script = reads_script or name == "--command"
            index += name in _SHELL_LONG_OPTIONS_WITH_VALUE
            continue
        reads_script = reads_script or (token[0] == "-" and "c" in token)
        index += sum(option in "oO" for option in token[1:])
    return [tokens[index]] if reads_script and index < len(tokens) else []


_ENV_READ_OPTIONS = replace(
    _POSIX_COMMAND_WRAPPERS["env"],
    short_values=_POSIX_COMMAND_WRAPPERS["env"].short_values | {"C", "S"},
    long_values=_POSIX_COMMAND_WRAPPERS["env"].long_values
    | {"--chdir", "--split-string"},
)


def _env_option_value(token: str, following: str, short: str, long: str) -> str | None:
    if token.startswith("--"):
        name, _, attached = token.partition("=")
        return (attached or following) if name == long else None
    letters = token[1:].lstrip("".join(_ENV_READ_OPTIONS.short_flags))
    return (letters[1:] or following) if letters.startswith(short) else None


def _env_split_command(tokens: list[str]) -> list[str] | None:
    if _command_name(tokens[0]) != "env":
        return None
    changes_directory = False
    index = 1
    while index < len(tokens) and tokens[index][:1] == "-" and tokens[index] != "--":
        token = tokens[index]
        width = _wrapper_option_width(token, _ENV_READ_OPTIONS)
        if width is None or index + width > len(tokens):
            return None
        following = tokens[index + 1] if width > 1 else ""
        index += width
        if _env_option_value(token, following, "C", "--chdir") is not None:
            changes_directory = True
            continue
        text = _env_option_value(token, following, "S", "--split-string")
        if text is None:
            continue
        # env -S also expands ${VAR} and its own backslash escapes, which
        # shlex would read differently.
        if (
            "$" in text
            or "\\" in text
            or any(
                not isinstance(argument, ShellArgument) or argument.dynamic
                for argument in tokens[1:index]
            )
        ):
            return None
        try:
            return ["env", *shlex.split(text), *tokens[index:]]
        except ValueError:
            return None
    return ["env", *tokens[index:]] if changes_directory else None


_COMMAND_READ_BUDGET_PER_CHARACTER = 16
_MINIMUM_COMMAND_READ_BUDGET = 4096
_MAX_COMMAND_SYNTAX_DEPTH = 64


class _CommandReadBudgetSpent(Exception):
    pass


def _nests_deeper_than(text: str, depth_limit: int) -> bool:
    pending = [(parse_bash(text.encode("utf-8")).root_node, 1)]
    while pending:
        node, depth = pending.pop()
        if depth > depth_limit:
            return True
        pending.extend((child, depth + 1) for child in node.children)
    return False


@dataclass
class _CommandReader:
    remaining: int
    seen: set[str] = field(default_factory=set)

    def spend(self, text: str) -> str:
        self.remaining -= len(text)
        if self.remaining < 0:
            raise _CommandReadBudgetSpent
        return text

    def read(self, text: str) -> list[str]:
        commands = [
            command
            for command in dict.fromkeys(shell_read_commands(self.spend(text)))
            if command not in self.seen
        ]
        for command in commands:
            if _nests_deeper_than(self.spend(command), _MAX_COMMAND_SYNTAX_DEPTH):
                raise _CommandReadBudgetSpent
        self.seen.update(commands)
        return commands


def _read_commands(text: str, reader: _CommandReader) -> list[str]:
    return [shlex.join(shell_arguments(command)) for command in reader.read(text)]


def _without_assignments(tokens: list[str]) -> list[str]:
    index = 0
    while index < len(tokens) and _ASSIGNMENT.match(tokens[index]):
        index += 1
    return tokens[index:] if index else tokens


def _elevated_command(tokens: list[str]) -> list[str]:
    grammar = _PRIVILEGE_COMMANDS.get(_command_name(tokens[0]))
    return (_wrapped_command(tokens, grammar) or []) if grammar else []


_COMMANDS_FOLLOWED = frozenset({"builtin", "command", "exec"})
_COMMANDS_READ = frozenset({
    *_SUDO_NAMES,
    *_PRIVILEGE_COMMANDS,
    *_POSIX_OPAQUE_INTERPRETERS,
    *_POSIX_COMMAND_WRAPPERS,
    *_COMMANDS_FOLLOWED,
    "eval",
})
_COMMANDS_UNWRAPPED = frozenset({*_POSIX_COMMAND_WRAPPERS, *_COMMANDS_FOLLOWED, "eval"})


def _follows_its_command(tokens: list[str]) -> bool:
    name = _command_name(tokens[0])
    wrapper = _POSIX_COMMAND_WRAPPERS.get(name)
    if wrapper is not None:
        return _wrapped_command(tokens, wrapper) is not None
    if name == "eval":
        return all(
            isinstance(token, ShellArgument) and not token.dynamic
            for token in tokens[1:]
        )
    return name in _COMMANDS_FOLLOWED


def _next_command_read(tokens: list[str]) -> list[str]:
    for index in range(1, len(tokens)):
        name = _command_name(tokens[index])
        if name in _COMMANDS_READ:
            word = name if _expands(tokens[index]) else tokens[index]
            return [word, *tokens[index + 1 :]]
    return []


def _commands_run(
    command: str, *, past_unread_commands: bool = False
) -> Iterator[list[str]]:
    reader = _CommandReader(
        max(
            _MINIMUM_COMMAND_READ_BUDGET,
            _COMMAND_READ_BUDGET_PER_CHARACTER * len(command),
        )
    )
    pending = [_read_commands(command, reader)]
    while pending:
        commands, _ = _sensitive_command_arguments(pending.pop(0), reader.read)
        for read in commands:
            tokens = _without_assignments(read.arguments)
            if not tokens:
                continue
            while elevated := _elevated_command(tokens):
                yield tokens
                tokens = elevated
            if tokens is not read.arguments:
                pending.append([reader.spend(shlex.join(tokens))])
                continue
            yield tokens
            name = _command_name(tokens[0])
            if name in _COMMANDS_UNWRAPPED and tokens[0] != name:
                pending.append([reader.spend(shlex.join([name, *tokens[1:]]))])
            pending.extend(
                _read_commands(script, reader) for script in _shell_scripts(tokens)
            )
            if split := _env_split_command(tokens):
                pending.append([reader.spend(shlex.join(split))])
            if (
                past_unread_commands
                and not _follows_its_command(tokens)
                and not reads_only(tokens)
                and (following := _next_command_read(tokens))
            ):
                pending.append([reader.spend(shlex.join(following))])


def sudo_password_handoff(command: str) -> str | None:
    # No person types into an agent's standard input, so the password that
    # `sudo -S` reads there is always one the agent supplies.
    handoff = next(
        (
            shlex.join(tokens)
            for tokens in _commands_run(command, past_unread_commands=True)
            if _command_name(tokens[0]) in _SUDO_NAMES and _hands_sudo_stdin(tokens)
        ),
        None,
    )
    return handoff or _sudo_askpass_setting(command)


def _sudo_askpass_setting(command: str) -> str | None:
    if "SUDO_ASKPASS" not in command:
        return None
    if assignment := _SUDO_ASKPASS_ASSIGNMENT.search(command):
        return assignment.group()
    for segment in _SIMPLE_COMMAND_END.split(command):
        declaration = _DECLARATION.search(segment)
        if declaration and _SUDO_ASKPASS_NAME.search(segment, declaration.end()):
            return segment.strip()
    return None


def environment_password_handoff(environment: object) -> str | None:
    if not isinstance(environment, Mapping) or "SUDO_ASKPASS" not in environment:
        return None
    return f"SUDO_ASKPASS={environment['SUDO_ASKPASS']}"


def _is_sudo_flag(token: str, following: str | None) -> bool:
    if token in {"-", "--"} or not token.startswith("-"):
        return False
    if _wrapper_option_width(token, _SUDO_OPTIONS, following) != 1:
        return False
    takes_value = _SUDO_OPTIONS.short_values | _SUDO_OPTIONS.short_optional_values
    return token.startswith("--") or not set(token[1:-1]) & takes_value


def _only_sudo_flags(tokens: list[str]) -> bool:
    return all(
        _is_sudo_flag(token, _word_after(tokens, index))
        for index, token in enumerate(tokens[1:], start=1)
    )


def _sudo_never_prompts(tokens: list[str], spelled: set[str]) -> bool:
    return spelled <= _SUDO_OPTIONS_WITHOUT_PROMPT and _only_sudo_flags(tokens)


def terminal_password_prompt(command: str) -> list[str] | None:
    for tokens in _commands_run(command):
        name = _command_name(tokens[0])
        prompting = _PROMPTING_COMMANDS.get(name)
        if prompting is None:
            continue
        spelled = _spelled_options(tokens, prompting.options)
        if spelled & prompting.options_without_prompt or (
            name in _SUDO_NAMES and _sudo_never_prompts(tokens, spelled)
        ):
            continue
        return tokens
    return None


def terminal_password_refusal(tokens: list[str]) -> str:
    refusal = (
        f"Command denied: '{shlex.join(tokens)}' would wait at a password prompt"
        " in a background terminal, where only the agent could type the password."
    )
    prompting = _PROMPTING_COMMANDS.get(_command_name(tokens[0]))
    if prompting is None or prompting.silent_form is None:
        return (
            f"{refusal} su has no option to fail instead of prompting: ask the user"
            " to run it themselves."
        )
    return (
        f"{refusal} Run it with {prompting.silent_form}, which never prompts in a"
        " terminal, or ask the user to run it themselves."
    )


def sudo_password_refusal(command: str) -> str:
    return (
        f"Command denied: '{command}' hands sudo a password. Vibe never lets the"
        " agent type or guess a password. Do not retry with another password:"
        " ask the user to run this command themselves, or to set up passwordless"
        " sudo for it."
    )


UNCHECKED_PASSWORD_REFUSAL = (
    "Command denied: Vibe could not check whether this command hands sudo a"
    " password, so it does not run it. Ask the user to run it themselves."
)


def _sensitive_read_targets(
    candidate: ShellArgument, cwd: Path, budget: _WalkBudget
) -> set[Path] | None:
    """Files a reader operand may open from ``cwd``, or ``None`` when unknowable."""
    unresolved = resolve_tool_path(candidate, cwd)
    if not candidate.glob_positions:
        return {unresolved}
    matches = _glob_matches(candidate, cwd, budget)
    if matches is None:
        return None
    return {Path(match).resolve() for match in matches} or {unresolved}


def _glob_matches(
    word: ShellArgument, cwd: Path, budget: _WalkBudget
) -> list[str] | None:
    """The paths the shell expands ``word`` to from ``cwd``, ``None`` when unknowable."""
    pattern = "".join(
        glob.escape(char)
        if char in _SHELL_GLOB_CHARACTERS and index not in word.glob_positions
        else char
        for index, char in enumerate(word)
    )
    if any(form in pattern for form in _UNSUPPORTED_BRACKET_FORMS):
        return None
    return _bounded_glob(str(resolve_tool_path(pattern, cwd)), budget)


def _live_glob_words(part: str, *, from_wrapper: bool) -> list[ShellArgument]:
    """The words of ``part`` the shell expands before its command runs.

    A wrapper's operand is re-quoted when it is extracted, so its quoting no
    longer says which glob is live: every glob character counts there.
    """
    if not from_wrapper:
        return [
            word
            for word in shell_arguments(part)
            if isinstance(word, ShellArgument) and word.glob_positions
        ]
    return [
        ShellArgument(
            token,
            frozenset(
                index
                for index, char in enumerate(token)
                if char in _SHELL_GLOB_CHARACTERS
            ),
            index,
        )
        for index, token in enumerate(_split_command_tokens(part))
        if _SHELL_GLOB_CHARACTERS & set(token)
    ]


def _glob_may_expand_to_option(
    part: str, possible_cwds: set[Path], *, cwd_is_unknown: bool, budget: _WalkBudget
) -> bool:
    """Whether a glob in ``part`` may reach its command as an option.

    The option guardrails read the words as written, so ``sort *`` next to a
    file named ``--compress-program=sh`` runs a program the policy never saw.
    """
    for word in shell_arguments(part)[1:]:
        if not isinstance(word, ShellArgument) or not word.glob_positions:
            continue
        if word.startswith("-"):
            return True
        if 0 not in word.glob_positions:
            # A literal head such as ``./`` keeps every match from reading as one.
            continue
        if cwd_is_unknown:
            return True
        for cwd in possible_cwds:
            matches = _glob_matches(word, cwd, budget)
            if matches is None:
                return True
            base = resolve_tool_path(".", cwd)
            if any(os.path.relpath(match, base).startswith("-") for match in matches):
                return True
    return False


def _glob_outside_matches(
    word: ShellArgument,
    cwds: tuple[Path, ...],
    budget: _WalkBudget,
    is_outside: Callable[[str], bool],
    *,
    entries_may_change: bool = False,
) -> dict[str, str]:
    """Each match of ``word`` that resolves outside, mapped to ``word``.

    A path check on the pattern as written misses ``*/secret.txt`` reaching
    through a link out of the workdir. An unknowable walk counts the pattern
    itself as outside, so the command asks.
    """
    outside: dict[str, str] = {}
    for cwd in cwds:
        matches = None if entries_may_change else _glob_matches(word, cwd, budget)
        if matches is None:
            outside.setdefault(str(resolve_tool_path(word, cwd)), word)
            continue
        for match in matches:
            if is_outside(match):
                outside.setdefault(str(Path(match).resolve()), word)
    return outside


# Commands that add no directory entry for a glob elsewhere on the line.
_ADDS_NO_ENTRIES = (
    ONLY_READING_COMMANDS_POSIX
    | _OPERAND_PASSING_COMMANDS
    | {"[", "cd", "echo", "false", "printf", "pwd", "test", "true"}
)
_GIT_READS = frozenset({"diff", "log", "show", "status"})


def _may_add_entries(part: str) -> bool:
    tokens = _split_command_tokens(part)
    name = Path(tokens[0]).name if tokens else ""
    if name == "git":
        return not _GIT_READS.intersection(tokens[1:2]) or any(
            token == "--output" or token.startswith("--output=") for token in tokens
        )
    return name not in _ADDS_NO_ENTRIES


def _entries_change_elsewhere(parts: list[str]) -> Callable[[str], bool]:
    """Whether a part other than the given one may add directory entries.

    The glob walk reads the directory before the line runs: ``touch -- -x &&
    sort *`` expands a name the walk never saw.
    """
    adders = [part for part in parts if _may_add_entries(part)]
    return lambda part: any(adder != part for adder in adders)


_GLOB_WALK_BUDGET = 20_000


class _GlobUnknowable(Exception):
    pass


@dataclass
class _WalkBudget:
    remaining: int

    def spend(self) -> None:
        self.remaining -= 1
        if self.remaining < 0:
            raise _GlobUnknowable


def _new_walk_budget() -> _WalkBudget:
    return _WalkBudget(_GLOB_WALK_BUDGET)


def _bounded_glob(pattern: str, budget: _WalkBudget) -> list[str] | None:
    """A superset of ``glob.glob(pattern, recursive=True)``, or ``None`` once
    the walk has spent ``budget``.

    The permission check runs before the command, so a glob over a large tree
    must not stall it: past the budget the operand counts as unknowable.
    """
    root, *parts = Path(pattern).parts
    try:
        return list(_glob_parts(root, tuple(parts), budget))
    except (_GlobUnknowable, RecursionError):
        return None


def _glob_parts(
    base: str, parts: tuple[str, ...], budget: _WalkBudget
) -> Iterator[str]:
    if not parts:
        yield base
        return
    head, rest = parts[0], parts[1:]
    if head == "**":
        yield from _glob_parts(base, rest, budget)
        for name, is_directory in _glob_children(base, budget):
            path = os.path.join(base, name)
            if is_directory:
                yield from _glob_parts(path, parts, budget)
            elif not rest:
                yield path
    elif glob.has_magic(head):
        for name, _ in _glob_children(base, budget, hidden=head.startswith(".")):
            if fnmatch.fnmatch(name, head):
                yield from _glob_parts(os.path.join(base, name), rest, budget)
    elif os.path.lexists(path := os.path.join(base, head)):
        yield from _glob_parts(path, rest, budget)


def _glob_children(
    directory: str, budget: _WalkBudget, *, hidden: bool = False
) -> list[tuple[str, bool]]:
    try:
        entries = os.scandir(directory)
    except OSError:
        return []
    children: list[tuple[str, bool]] = []
    with entries:
        try:
            for entry in entries:
                budget.spend()
                if hidden or not entry.name.startswith("."):
                    children.append((entry.name, entry.is_dir()))
        except OSError as exc:
            raise _GlobUnknowable from exc
    return children


def _sensitive_operand_files(
    candidate: ShellArgument,
    possible_cwds: set[Path],
    *,
    sensitive_patterns: list[str],
    scratchpad_dir: Path | None,
    budget: _WalkBudget,
) -> set[str] | None:
    """Sensitive files one operand reads, or ``None`` when only the exact
    command can be approved.
    """
    targets: set[Path] = set()
    for cwd in possible_cwds:
        cwd_targets = _sensitive_read_targets(candidate, cwd, budget)
        if cwd_targets is None:
            return None
        targets |= cwd_targets
    sensitive = {
        str(resolved)
        for resolved in targets
        if not is_scratchpad_path(str(resolved), scratchpad_dir=scratchpad_dir)
        and matches_sensitive_pattern(str(resolved), sensitive_patterns)
    }
    if sensitive and len(possible_cwds) > 1:
        # After a cd the operand may name a file in more than one directory.
        # Granting each would approve files the command never reads.
        return None
    return sensitive


def _compares_two_directories(
    known_first_targets: set[Path] | None, operand_targets: list[set[Path]]
) -> bool:
    if known_first_targets is not None and not any(
        os.path.isdir(path) for path in known_first_targets
    ):
        return False
    directories = {
        path for paths in operand_targets for path in paths if os.path.isdir(path)
    }
    return len(directories) > 1


def _names_two_directories(
    candidates: tuple[str, ...],
    first: str | None,
    possible_cwds: set[Path],
    budget: _WalkBudget,
) -> bool:
    return any(
        _compares_two_directories(
            None if first is None else _known_read_targets(first, cwd, budget),
            [
                _known_read_targets(candidate, cwd, budget) or set()
                for candidate in candidates
            ],
        )
        for cwd in possible_cwds
    )


def _known_read_targets(word: str, cwd: Path, budget: _WalkBudget) -> set[Path] | None:
    if not isinstance(word, ShellArgument) or word.dynamic:
        return None
    return _sensitive_read_targets(word, cwd, budget)


def _collect_sensitive_files(
    command_parts: list[str],
    *,
    command_cwd: Path,
    sensitive_patterns: list[str],
    scratchpad_dir: Path | None = None,
    grep_pattern_may_be_omitted: bool = False,
) -> SensitiveReadPaths:
    """Return sensitive files consumed by statically understood readers.

    Operands are resolved from every directory the command may have reached by
    then, as the Git guardrail does. ``cd sub && cat notes`` stays automatic
    when ``notes`` is ordinary from each of them; ``cd sub && cat .env`` is
    approved as the exact command, since a file grant would have to guess which
    directory's ``.env`` runs.
    """
    sensitive_files: set[str] = set()
    if not sensitive_patterns:
        return SensitiveReadPaths(sensitive_files)
    read_commands, requires_exact_command = _sensitive_command_arguments(command_parts)
    budget = _WalkBudget(_GLOB_WALK_BUDGET)
    possible_cwds = {command_cwd}
    cwd_is_unknown = False
    glob_options_changed = False
    for queued in read_commands:
        tokens = queued.arguments
        if not tokens:
            continue

        command = Path(tokens[0]).name
        cwd_is_unknown = (
            cwd_is_unknown
            or queued.continuation_uncertain
            or _posix_cwd_is_opaque(tokens)
            or _update_guardrail_cwds(tokens, possible_cwds)
        )
        glob_options_changed = glob_options_changed or command in _GLOB_OPTION_COMMANDS
        policy = analyze_shell_command_policy(tokens)
        if (
            command not in ONLY_READING_COMMANDS_POSIX
            and not policy.inspect_positional_paths
        ):
            continue
        if queued.operands_from_input:
            # xargs supplies this reader's file operands at run time.
            requires_exact_command = True
            continue

        if policy.reads_recursively:
            # A recursive reader can open sensitive files it never names.
            requires_exact_command = True
            continue
        option_paths = policy.option_path_values
        option_spans = {
            (path.source_index, path.source_positions)
            for path in option_paths
            if isinstance(path, ShellArgument)
        }
        option_sources = {source for source, _ in option_spans}

        candidates = path_candidates(
            tokens,
            inspect_positional_paths=True,
            grep_pattern_may_be_omitted=grep_pattern_may_be_omitted,
        )
        if policy.compares_directories and _names_two_directories(
            candidates, policy.first_compared_path, possible_cwds, budget
        ):
            requires_exact_command = True
            continue
        for candidate in candidates:
            if (
                isinstance(candidate, ShellArgument)
                and candidate.source_index in option_sources
                and (candidate.source_index, candidate.source_positions)
                not in option_spans
            ):
                # An option already bound this occurrence to specific paths,
                # such as file's colon-separated magic files. Its unsplit word
                # is not an additional positional file operand.
                continue
            if (
                cwd_is_unknown
                or not isinstance(candidate, ShellArgument)
                or candidate.dynamic
                or (glob_options_changed and candidate.glob_positions)
            ):
                requires_exact_command = True
                continue
            operand_files = _sensitive_operand_files(
                candidate,
                possible_cwds,
                sensitive_patterns=sensitive_patterns,
                scratchpad_dir=scratchpad_dir,
                budget=budget,
            )
            if operand_files is None:
                requires_exact_command = True
            else:
                sensitive_files |= operand_files
    return SensitiveReadPaths(sensitive_files, requires_exact_command)


def _matches_pattern(command: str, pattern: str) -> bool:
    return command == pattern or command.startswith(pattern + " ")


def command_session_pattern(tokens: list[str]) -> tuple[str, bool]:
    """The pattern a grant on this command is recorded under, and whether it is literal.

    ``build_session_pattern`` stars everything past the command's name, which is
    where guardrailed options sit: ``git log *``, earned by an innocuous
    ``git log $REF``, would cover ``git log --ext-diff`` and the guardrail would
    never be asked. A guardrailed command therefore keeps its own text -- read as
    text, since that text can itself hold the glob characters it is escaping.
    """
    if has_option_guardrails(tokens):
        return " ".join(tokens), True
    return build_session_pattern(tokens), False


def scoped_command_parts(
    analysis: ShellPermissionAnalysis, command_parts: list[str]
) -> tuple[list[str], bool]:
    """The parts a grant may be recorded against, and whether to include allowlisted.

    Once the extract stops describing what runs, no part is offered: emitting
    ``git *`` for ``git $SUB`` beside the exact command hands the widening over
    anyway.

    Where it does describe it, allowlisted parts contribute too. The approval
    owed for unreadable syntax has to sit on the commands that carried it rather
    than ride on whatever else the call needed -- an outside-workdir glob, a
    shell override -- and the allowlist already grants those commands every
    argument it can read.
    """
    if analysis.invalidates_scope:
        return [], False
    return command_parts, analysis.requires_approval


def needs_exact_command_scope(
    analysis: ShellPermissionAnalysis, required: list[RequiredPermission]
) -> bool:
    """Whether the command as written is the only scope left to record.

    Never added beside a pattern that would have generalised: the exact text
    releases this call and no other, so the user would answer for the session
    and still be asked next time.

    ``required`` must hold only what the commands earned. A context permission
    is ``COMMAND_PATTERN``-scoped too, and counting one would read ``[[ -n $FOO
    ]]`` under a shell override as a command that came out scoped when nothing
    about it was recorded at all.
    """
    if analysis.invalidates_scope:
        return True
    return analysis.requires_approval and not any(
        rp.scope is PermissionScope.COMMAND_PATTERN for rp in required
    )


NATIVE_DEFAULT_TIMEOUT_SECONDS = 300
"""Seconds the native shell tools give a command when neither the call nor the
configuration says. Only these tools use it: the unified harness has its own default,
and an unset `default_timeout` is not passed to it."""


class BashToolConfig(BaseToolConfig):
    shell_tool_name: ClassVar[str] = "bash"
    """The `[tools.<name>]` table these settings come from, named in a refused
    timeout's message."""

    permission: ToolPermission = ToolPermission.ASK
    max_output_bytes: int = Field(
        default=16_000, description="Maximum bytes to capture from stdout and stderr."
    )
    default_timeout: int | None = Field(
        default=None,
        description=(
            "Seconds a command may run when the call gives no timeout. Set alone, it"
            " must be at most Vibe's own maximum (300). Unset, Vibe's own default"
            " applies."
        ),
    )
    max_timeout_seconds: int | None = Field(
        default=None,
        description=(
            "Longest foreground wait one tool call may ask for, in seconds. Set it"
            " with `default_timeout`, or neither. Unset, Vibe's own maximum applies."
        ),
    )
    allowlist: list[str] = Field(
        default_factory=_get_default_allowlist,
        description="Command prefixes that are automatically allowed",
    )
    denylist: list[str] = Field(
        default_factory=_get_default_denylist,
        description="Command prefixes that are automatically denied",
    )
    denylist_standalone: list[str] = Field(
        default_factory=_get_default_denylist_standalone,
        description="Commands that are denied only when run without arguments",
    )
    sensitive_patterns: list[str] = Field(
        default=["sudo"],
        description="Command prefixes that always ASK regardless of arity approval.",
    )
    sensitive_file_patterns: list[str] = Field(
        default_factory=lambda: list(DEFAULT_SENSITIVE_PATTERNS),
        description="File globs that always require approval when read by shell tools.",
    )

    @field_validator("default_timeout", "max_timeout_seconds", mode="before")
    @classmethod
    def _read_shell_timeout(cls, value: object, info: ValidationInfo) -> object:
        """Read a timeout as the config check does, so a config that loads is never
        refused when the tool is used, and one it refuses is refused alike.
        """
        if value is None:
            return None
        return shell_timeout_seconds(cls.shell_tool_name, info.field_name or "", value)

    @property
    def native_default_timeout(self) -> int:
        """Seconds a native shell tool gives a command whose call has no timeout."""
        return self.default_timeout or NATIVE_DEFAULT_TIMEOUT_SECONDS


class BashArgs(BaseModel):
    command: str = Field(description="The shell command to execute")
    timeout: int | None = Field(
        default=None, description="Override the default command timeout."
    )


class CapturedShellResult(BaseModel):
    """Result of a shell that captures stdout and stderr as two separate pipes."""

    command: str
    shell: str = ""
    exit_code: int = 0
    stdout: str = ""
    stderr: str = ""

    # `model_dump` of a tool result is the `post_tool` hook payload, so dropping
    # this key outright would break hooks that read `tool_output.returncode`.
    @computed_field(description="Deprecated alias for `exit_code`.")
    @property
    def returncode(self) -> int:
        return self.exit_code


class Bash(BaseTool[BashArgs, CapturedShellResult, BashToolConfig, BaseToolState]):
    shell_rollout: ClassVar[str | None] = "legacy"
    # Command prefixes and typed path grants are what a shell reads back.
    allowlist_scopes: ClassVar[frozenset[PermissionScope]] = frozenset({
        PermissionScope.COMMAND_PATTERN,
        PermissionScope.OUTSIDE_DIRECTORY,
    })

    @staticmethod
    def _build_command_required_permission(
        invocation_pattern: str,
        session_pattern: str,
        label: str,
        *,
        literal: bool = False,
        secret: bool = False,
    ) -> RequiredPermission:
        return RequiredPermission(
            scope=PermissionScope.COMMAND_PATTERN,
            invocation_pattern=invocation_pattern,
            session_pattern=session_pattern,
            label=label,
            literal=literal,
            secret=secret,
        )

    @staticmethod
    def _build_outside_directory_permission(
        path: str, supplied: str
    ) -> RequiredPermission:
        return RequiredPermission(
            scope=PermissionScope.OUTSIDE_DIRECTORY,
            invocation_pattern=path,
            session_pattern=path_grant_pattern(path, PathGrantScope.EXACT),
            label=f"outside workdir ({path})",
            path_scope_root=shell_path_scope_root(path),
            supplied_pattern=supplied,
        )

    @staticmethod
    def _build_sensitive_file_permission(path: str) -> RequiredPermission:
        return RequiredPermission(
            scope=PermissionScope.FILE_PATTERN,
            invocation_pattern=path,
            session_pattern=glob.escape(path),
            label="accessing sensitive files",
        )

    def _find_denylist_match(self, command: str) -> str | None:
        return next(
            (p for p in self.config.denylist if _matches_pattern(command, p)), None
        )

    def _is_standalone_denylisted(self, command: str) -> bool:
        parts = command.split()
        if not parts:
            return False
        base_command = parts[0]
        if len(parts) == 1:
            command_name = Path(base_command).name
            if command_name in self.config.denylist_standalone:
                return True
            if base_command in self.config.denylist_standalone:
                return True
        return False

    def _is_allowlisted(self, command: str) -> bool:
        return any(
            _matches_pattern(command, pattern) for pattern in self.config.allowlist
        )

    def _is_sensitive(self, command: str) -> bool:
        tokens = command.split()
        if not tokens:
            return False
        return tokens[0] in self.config.sensitive_patterns

    def _resolve_guardrail_permission(
        self, command_parts: list[str], *, command_cwd: Path
    ) -> PermissionContext | None:
        option_required_by_command: dict[str, RequiredPermission] = {}
        possible_cwds = {command_cwd}
        cwd_is_unknown = False
        budget = _new_walk_budget()
        expanded = _expand_guardrail_command_inputs(command_parts)
        entries_change_elsewhere = _entries_change_elsewhere([
            part for part, _ in expanded
        ])

        for part, operands_from_input in expanded:
            if matched := self._find_denylist_match(part):
                return PermissionContext(
                    permission=ToolPermission.NEVER,
                    reason=f"Command denied: '{part}' matches denylist pattern '{matched}'. Do not attempt to run this command.",
                )
            # xargs appends what it reads: its operand never runs standalone.
            if not operands_from_input and self._is_standalone_denylisted(part):
                return PermissionContext(
                    permission=ToolPermission.NEVER,
                    reason=f"Command denied: '{part}' is not allowed as a standalone command. Do not attempt to run this command.",
                )
            tokens = _split_command_tokens(part)
            cwd_became_unknown = _update_guardrail_cwds(tokens, possible_cwds)
            cwd_is_unknown = cwd_became_unknown or cwd_is_unknown
            policy = analyze_shell_command_policy(tokens)
            repository_requires_approval = policy.inspect_git_repository and (
                cwd_is_unknown
                or any(
                    git_repository_requires_approval(tokens, cwd=cwd)
                    for cwd in possible_cwds
                )
            )
            if not (
                cwd_became_unknown
                or policy.requires_approval
                or repository_requires_approval
                or _unreadable_wrapper_needs_approval(
                    part, self.config.sensitive_file_patterns
                )
                or _glob_may_expand_to_option(
                    part,
                    possible_cwds,
                    cwd_is_unknown=cwd_is_unknown or entries_change_elsewhere(part),
                    budget=budget,
                )
            ):
                continue
            permission_pattern = part
            if policy.inspect_git_repository:
                permission_pattern = _git_repository_permission_pattern(
                    part, possible_cwds, cwd_is_unknown=cwd_is_unknown
                )
            option_required_by_command[part] = self._build_command_required_permission(
                invocation_pattern=permission_pattern,
                session_pattern=permission_pattern,
                label=part,
                literal=True,
            )

        if not option_required_by_command:
            return None
        return PermissionContext(
            permission=ToolPermission.ASK,
            required_permissions=list(option_required_by_command.values()),
        )

    def _is_unconditionally_allowed(
        self, command_parts: list[str], sensitive_files: set[str]
    ) -> bool:
        if any(self._is_sensitive(part) for part in command_parts):
            return False
        if sensitive_files:
            return False

        if self.config.permission == ToolPermission.ALWAYS:
            return True

        return all(self._is_allowlisted(part) for part in command_parts)

    def _build_required_permissions(
        self,
        command_parts: list[str],
        outside_paths: Mapping[str, str],
        sensitive_files: set[str],
        *,
        include_allowlisted: bool = False,
    ) -> list[RequiredPermission]:
        required: list[RequiredPermission] = []
        seen_session: set[str] = set()

        for part in command_parts:
            if not part:
                continue
            tokens = part.split()
            if not tokens:
                continue

            is_sensitive = self._is_sensitive(part)
            if (
                not is_sensitive
                and not include_allowlisted
                and self._is_allowlisted(part)
            ):
                continue

            if is_sensitive:
                required.append(
                    self._build_command_required_permission(
                        invocation_pattern=part,
                        session_pattern=part,
                        label=part,
                        literal=True,
                    )
                )
                continue

            session_pat, literal = command_session_pattern(tokens)
            if session_pat in seen_session:
                continue
            seen_session.add(session_pat)
            required.append(
                self._build_command_required_permission(
                    invocation_pattern=part,
                    session_pattern=session_pat,
                    label=session_pat,
                    literal=literal,
                )
            )

        for path, supplied in sorted(outside_paths.items()):
            required.append(self._build_outside_directory_permission(path, supplied))
        for path in sorted(sensitive_files):
            required.append(self._build_sensitive_file_permission(path))

        return required

    def resolve_permission(self, args: BashArgs) -> PermissionContext | None:
        if not uses_posix_shell():
            return None

        analysis = analyze_shell_command(args.command)
        command_parts = list(analysis.command_parts)
        if not command_parts and not analysis.requires_approval:
            return None

        guardrail_permission = self._resolve_guardrail_permission(
            command_parts, command_cwd=self.workspace.cwd
        )
        if (
            guardrail_permission
            and guardrail_permission.permission == ToolPermission.NEVER
        ):
            return guardrail_permission
        outside_paths = _collect_outside_paths(
            command_parts,
            workspace=self.workspace,
            scratchpad_dir=self.scratchpad_dir,
            # Only a line that writes nothing may read the saved outputs unasked.
            saved_outputs_dir=self.saved_outputs_dir
            if shell_line_writes_nothing(args.command)
            else None,
            grep_pattern_may_be_omitted=analysis.requires_approval,
        )
        sensitive_files = _collect_sensitive_files(
            shell_read_commands(args.command),
            command_cwd=self.workspace.cwd,
            sensitive_patterns=self.config.sensitive_file_patterns,
            scratchpad_dir=self.scratchpad_dir,
            grep_pattern_may_be_omitted=analysis.requires_approval,
        )
        outside_paths = ungranted_paths(
            outside_paths, self.config.allowlist, self.workspace
        )
        commands_cleared = (
            self._is_unconditionally_allowed(command_parts, sensitive_files.files)
            and not guardrail_permission
            and not analysis.requires_approval
            and not sensitive_files.requires_exact_command
        )
        if commands_cleared and not outside_paths:
            return PermissionContext(permission=ToolPermission.ALWAYS)

        # Cleared commands leave only the outside paths to answer for.
        scoped_parts, include_allowlisted = (
            ([], False)
            if commands_cleared or sensitive_files.requires_exact_command
            else scoped_command_parts(analysis, command_parts)
        )
        required = self._build_required_permissions(
            scoped_parts,
            outside_paths,
            sensitive_files.files,
            include_allowlisted=include_allowlisted,
        )
        if guardrail_permission:
            required.extend(guardrail_permission.required_permissions)
        if sensitive_files.requires_exact_command or needs_exact_command_scope(
            analysis, required
        ):
            required.append(
                self._build_command_required_permission(
                    invocation_pattern=args.command,
                    session_pattern=args.command,
                    label=(
                        "dynamic sensitive-file read (bash)"
                        if sensitive_files.requires_exact_command
                        else analysis.approval_label
                    ),
                    literal=True,
                    secret=sensitive_files.requires_exact_command,
                )
            )
        if not required:
            return None

        return PermissionContext(
            permission=ToolPermission.ASK, required_permissions=required
        )
