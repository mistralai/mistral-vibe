"""Whether a POSIX shell line only reads, or writes only git's own data
through ``git add``/``commit``: the closed-world rule for the protected-write
guard.

The guard judges every shell line with main's whole-line scan, which holds any
line naming a protected path (``.vibe``, git hooks and config, shell startup
files). This is THE rule for skipping that scan: a line skips it only when the
whole of it matches one of these read-only shapes, and then the classifier
judges it like any other command.

- One pipeline, or chain (``&&``, ``||``, ``;``), of commands the bash
  tool's shared read-only policy says only read: its read-only commands
  (``ONLY_READING_COMMANDS_POSIX``: ``cat``, ``grep``, ``sed``, ``sort``,
  ``uniq``, ``find``, ``stat``, ``du``, ``diff``, …) with every option its
  policy reads as writing or running refused (``sed -i``/``-f`` or a
  ``w``/``W``/``e``/``r``/``R`` script, ``sort -o``, ``find -exec``, ``rg
  --pre``, ``less -o``, …), and the git subcommands that write no worktree
  file (``grep``, ``log``, ``show``, ``diff``, ``status``, ``add`` with
  literal pathspecs, ``commit`` with its message given by ``-m``/``-F`` or
  ``--amend --no-edit``, so no editor opens), behind no global option but
  ``-C`` to a literal path (for ``add`` and ``commit``, a folder that is not
  the home folder, above it or in a protected place, with no ``..``, counting
  every ``cd`` before it on the line); plus ``echo``, the no-ops
  (``true``, ``false``, ``:``) and ``cd`` to one literal path. One source of
  truth: what the bash tool reads as read-only is what this list trusts. A
  command's words must also pass with every ``--`` removed, since a policy
  reads the first ``--`` as the end of options even when it is an option's
  value (``sort --random-source -- -o f``).
- Every word literal and every program named plainly: no expansion,
  substitution, unquoted glob character (``*``, ``?``, ``[``, which may expand
  to any name, an option that writes included), array, assignment, runner,
  loop, function, ``eval``, ``exec`` or ``trap``; no redirect but to
  ``/dev/null`` or another descriptor (``2>&1``).
- ``python3 - <<'EOF'`` with a quoted heredoc whose code passes the
  closed-world Python check (``_python_read_only``).

Nothing else is a read: any other line, however harmless, gets main's scan.

Both the protected-write guard and the secret-print guard rely on the shared
building blocks exported here (``ALLOWLIST_SHAPES``, ``line_structure``,
``harmless_redirect``, ``program_words``, and ``command_reads_only``).
"""

from __future__ import annotations

from tree_sitter import Node

from vibe.core.tools.builtins._python_read_only import python_only_reads
from vibe.core.tools.builtins._shell_command_policy import (
    git_writes_in_plain_directory,
    git_writes_only_its_data,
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
    command_arguments,
    heredoc_body,
    literal_heredoc,
    node_text,
    redirect_target,
    stdin_heredocs,
)
from vibe.core.utils.bash_parser import walk

# Commands with no effect but their exit status (``|| true``).
_NO_OPS = frozenset({"true", "false", ":"})
# Structure a read-only line may have; anything else is not on the list.
ALLOWLIST_SHAPES = frozenset({
    "program",
    "list",
    "pipeline",
    "redirected_statement",
    "command",
    "command_name",
    "word",
    "string",
    "string_content",
    "raw_string",
    "concatenation",
    "number",
    "file_redirect",
    "file_descriptor",
    "heredoc_redirect",
    "heredoc_start",
    "heredoc_body",
    "heredoc_end",
    "comment",
    "&&",
    "||",
    ";",
    "|",
    ">",
    ">>",
    "2>",
    ">&",
    "&>",
    "<<",
    '"',
})
_PYTHON_PROGRAMS = frozenset({"python", "python3"})


def shell_line_reads_only(command: str) -> bool:
    """Whether the whole line is on the read-only allowlist, so it writes
    no file but git's own data; the guard scans every other line whole.
    """
    return _allowlisted_commands(command) is not None


def shell_line_writes_nothing(command: str) -> bool:
    """Whether the whole line is on the read-only allowlist with no ``git
    add``/``commit`` on it, so it writes no file (a git read may still
    refresh git's index cache).
    """
    programs = _allowlisted_commands(command)
    return programs is not None and not any(
        _git_write_directories(words) is not None for words in programs
    )


def _allowlisted_commands(command: str) -> list[list[str]] | None:
    """Each command's program and words when the whole line is on the
    allowlist; ``None`` otherwise.
    """
    root = parsed_line(command)
    if root is None or not literal_line(root):
        return None
    structure = line_structure(root)
    if not all(node.type in ALLOWLIST_SHAPES for node in structure):
        return None
    # An unquoted glob may expand to any name in the directory, an option
    # that writes included (a file named ``-o``).
    if any(node.type == "word" and GLOB & set(node_text(node)) for node in structure):
        return None
    commands = [node for node in walk(root) if node.type == "command"]
    if not commands or not all(command_reads_only(command) for command in commands):
        return None
    programs = [program_words(command) for command in commands]
    if not _git_writes_after_cd_stay_plain(programs):
        return None
    redirects = [
        node
        for node in walk(root)
        if node.type in {"file_redirect", "heredoc_redirect"}
    ]
    return (
        programs if all(harmless_redirect(redirect) for redirect in redirects) else None
    )


def line_structure(root: Node) -> list[Node]:
    """Every node of the line but a quoted heredoc's body."""
    found: list[Node] = []
    pending = [root]
    while pending:
        node = pending.pop()
        found.append(node)
        if node.type != "heredoc_body":
            pending.extend(node.children)
    return found


def command_reads_only(command: Node) -> bool:
    """Whether a command, named plainly with literal words, only reads, or
    writes only git's own data: by the bash tool's shared read-only policy
    (its read-only commands and their option policies), git's read and
    ``add``/``commit`` policy, or ``cd``, ``echo``, a no-op, or a read-only
    ``python3 -`` heredoc.
    """
    found = program_words(command)
    if not found:
        return False
    program, *tokens = found
    if program == "cd":
        return len(tokens) <= 1 and not any(t.startswith("-") for t in tokens)
    if program in _PYTHON_PROGRAMS:
        return _reads_python(command, tokens)
    if program in _NO_OPS or program == "echo":
        return True
    check = git_writes_only_its_data if program == "git" else reads_only
    # A policy ends its options at ``--`` even when the ``--`` is an option's
    # value (``sort --random-source -- -o f``): the words must also pass with
    # every ``--`` gone, which is only ever stricter.
    return all(
        check([program, *words])
        for words in (tokens, [token for token in tokens if token != "--"])
    )


def program_words(command: Node) -> list[str]:
    """The program, named plainly, and its literal words; empty when either
    is not.
    """
    chain = program_chain(command)
    name = command.child_by_field_name("name")
    if chain is None or len(chain) != 1 or name is None or node_text(name) != chain[0]:
        return []
    words = [decoded_word(word) for word in command_arguments(command)]
    if None in words:
        return []
    return [chain[0], *(word for word in words if word is not None)]


def _git_writes_after_cd_stay_plain(programs: list[list[str]]) -> bool:
    """Whether every ``git add``/``commit`` writes in a plain folder once the
    ``cd`` before it on the line count: all of them joined, and each alone,
    since one that fails leaves git in the folder before it.
    """
    moves: list[str] = []
    for words in programs:
        if words[:1] == ["cd"]:
            moves.append(words[1] if len(words) > 1 else "~")
            continue
        directories = _git_write_directories(words)
        if not moves or directories is None:
            continue
        if not all(
            git_writes_in_plain_directory([*chosen, *directories])
            for chosen in (moves, *([move] for move in moves))
        ):
            return False
    return True


def _git_write_directories(words: list[str]) -> list[str] | None:
    """The ``-C`` directories of a ``git add``/``commit``; ``None`` for any
    other command.
    """
    if words[:1] != ["git"]:
        return None
    index = 1
    while words[index : index + 1] == ["-C"]:
        index += 2
    if words[index : index + 1] not in (["add"], ["commit"]):
        return None
    return words[2:index:2]


def _reads_python(command: Node, tokens: list[str]) -> bool:
    """``python3 -`` reading a quoted heredoc the closed-world check passes."""
    # The grammar may fold the ``-`` before a heredoc into the redirect.
    if tokens not in ([], ["-"]):
        return False
    heredocs = stdin_heredocs(command)
    if len(heredocs) != 1 or not literal_heredoc(heredocs[0]):
        return False
    body = heredoc_body(heredocs[0])
    return body is not None and python_only_reads(node_text(body))


def harmless_redirect(redirect: Node) -> bool:
    """A redirect to ``/dev/null`` or another descriptor, or the quoted
    heredoc a read-only ``python3 -`` reads.
    """
    if redirect.type == "heredoc_redirect":
        return literal_heredoc(redirect)
    target = redirect_target(redirect)
    if target is None:
        return False
    text = decoded_word(target)
    return (
        text == "/dev/null"
        or bool(text and text.isdigit())
        and node_text(redirect).lstrip("0123456789").startswith((">&", "<&"))
    )


__all__ = [
    "ALLOWLIST_SHAPES",
    "command_reads_only",
    "harmless_redirect",
    "line_structure",
    "program_words",
    "shell_line_reads_only",
    "shell_line_writes_nothing",
]
