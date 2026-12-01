"""Whether a POSIX shell line's words mean what they spell, and which
programs a command runs through its runners.

Shared by the protected-write guard's read allowlist and the secret-print
reader: both trust a word only when the shell passes it on as written.
"""

from __future__ import annotations

import posixpath
import re

from tree_sitter import Node

from vibe.core.tools.builtins._shell_permission_analysis import (
    GLOB,
    command_arguments,
    continues_code_line,
    literal_heredoc,
    node_text,
    plain_text,
)
from vibe.core.utils.bash_parser import bash_parser

_RUNNING_TEST = re.compile(r"[$`\[]|-(eq|ne|lt|le|gt|ge|v)\b|\(\(")
_ESCAPED = re.compile(r"\\(.)", re.DOTALL)
# Programs that run the command they are given, and their options; a value
# option takes the next word unless attached.
_RUNNERS: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "env": (
        frozenset({"-i", "--ignore-environment", "-"}),
        frozenset({"-u", "--unset"}),
    ),
    "timeout": (
        frozenset({"--preserve-status", "--foreground", "-v", "--verbose"}),
        frozenset({"-s", "--signal", "-k", "--kill-after"}),
    ),
    "nice": (frozenset(), frozenset({"-n", "--adjustment"})),
    "nohup": (frozenset(), frozenset()),
    "stdbuf": (
        frozenset(),
        frozenset({"-i", "-o", "-e", "--input", "--output", "--error"}),
    ),
    "exec": (frozenset({"-c", "-l"}), frozenset({"-a"})),
    "command": (frozenset({"-p"}), frozenset()),
}
_ASSIGNMENT_WORD = re.compile(r"[A-Za-z_]\w*=.*", re.DOTALL)
# perl's way to run its arguments as a command, with a time limit.
_PERL_RUNNER = re.compile(r"\s*(alarm\s+\d+\s*;\s*)?exec\s*\(?\s*@ARGV\s*\)?\s*;?\s*")
# Node types whose words do not mean what they spell: an expansion, a
# substitution, a loop (its variable, and commands run in any order or any
# number of times), a function that may shadow any name.
_NOT_LITERAL = frozenset({
    "simple_expansion",
    "expansion",
    "command_substitution",
    "process_substitution",
    "arithmetic_expansion",
    "for_statement",
    "select_statement",
    "c_style_for_statement",
    "while_statement",
    "function_definition",
})
# Builtins that may evaluate an argument as arithmetic, where a subscript
# runs ``$(…)`` even from a single-quoted word (``unset 'a[$(cmd)]'``).
_ARITHMETIC_BUILTINS = frozenset({
    "printf",
    "print",
    "unset",
    "let",
    "shift",
    "exit",
    "return",
    "break",
    "continue",
    "wait",
    "kill",
    "ulimit",
    "repeat",
    "read",
    "export",
    "readonly",
    "declare",
    "typeset",
    "local",
    "integer",
    "float",
})
_DECLARATIONS = frozenset({"declaration_command", "unset_command"})
# Words that only change how the command after them runs (``time -p``, zsh's
# ``noglob``, ``nocorrect`` and ``-``), as ``builtin`` does.
_PRECOMMANDS = frozenset({"builtin", "time", "noglob", "nocorrect", "-"})
# Commands that set a variable or alias, or run a string as code, now or
# later (``trap``).
_CODE_SETTERS = frozenset({
    "eval",
    "trap",
    "alias",
    "read",
    "mapfile",
    "readarray",
    "getopts",
})


def parsed_line(command: str) -> Node | None:
    source = command.encode("utf-8")
    root = bash_parser().parse(source).root_node
    if root.has_error or continues_code_line(source, root):
        return None
    return root


def literal_line(root: Node) -> bool:
    """Whether every word of the line means what it spells; a quoted heredoc's
    body is data the shell does not expand.
    """
    pending = [root]
    while pending:
        node = pending.pop()
        if node.type in _NOT_LITERAL:
            return False
        if node.type == "command" and _sets_or_runs_code(node):
            return False
        # ``unset`` and ``declare``/``export``/``local`` parse apart from
        # commands, and evaluate a subscript as arithmetic as they do; words
        # after a redirect hang under the statement around them.
        if node.type in _DECLARATIONS and _RUNNING_TEST.search(
            node_text(_statement(node))
        ):
            return False
        if node.type == "heredoc_redirect" and literal_heredoc(node):
            pending.extend(
                child for child in node.children if child.type != "heredoc_body"
            )
            continue
        pending.extend(node.children)
    return True


def _statement(node: Node) -> Node:
    """``node``, or the redirected statement it is the body of."""
    parent = node.parent
    if (
        parent is not None
        and parent.type == "redirected_statement"
        and parent.child_by_field_name("body") == node
    ):
        return parent
    return node


def _sets_or_runs_code(command: Node) -> bool:
    """Whether a command, through any runner, sets a variable, defines an
    alias, or runs a string as code now or later (``eval``, ``trap``).
    """
    chain = program_chain(command)
    if chain is None:
        return True
    if any(program in _CODE_SETTERS for program in chain):
        return True
    if any(program in _ARITHMETIC_BUILTINS for program in chain) and any(
        _RUNNING_TEST.search(node_text(word)) for word in command_arguments(command)
    ):
        return True
    return chain[-1:] == ["printf"] and any(
        (decoded_word(word) or node_text(word)).startswith("-v")
        for word in command_arguments(command)
    )


def program_chain(command: Node) -> list[str] | None:
    """The programs a command runs, in order: each runner (``env``,
    ``timeout``, ``command``, ``exec``, ``builtin``…) and the program it runs,
    by file name; ``None`` when a word in command position does not decode, or
    a runner's option is unknown. ``command -v`` and ``-V`` run nothing; a
    precommand (``time``, ``noglob``…) is stepped over.
    """
    name = command.child_by_field_name("name")
    if name is None or not name.named_children:
        return None
    words = [
        decoded_word(name.named_children[0]),
        *(decoded_word(word) for word in command_arguments(command)),
    ]
    chain: list[str] = []
    while words:
        if words[0] is None:
            return None
        program = posixpath.basename(words[0])
        chain.append(program)
        rest = words[1:]
        if program == "command" and rest[:1] in (["-v"], ["-V"]):
            return chain
        if program in _PRECOMMANDS:
            words = rest[1:] if program == "time" and rest[:1] == ["-p"] else rest
            continue
        if program not in _RUNNERS:
            return chain
        start = _runner_start(program, rest)
        if start is None:
            return None
        while start < len(rest) and _ASSIGNMENT_WORD.fullmatch(rest[start] or ""):
            start += 1
        words = rest[start:]
    return chain


def decoded_word(word: Node) -> str | None:
    """``word`` as the one argument the program receives; ``None`` when the
    shell may split, glob, brace-expand or substitute it into something else.
    """
    text = node_text(word)
    match word.type:
        case "word" | "number":
            # The shell drops a backslash and keeps the character after it.
            unescaped = _ESCAPED.sub(r"\1", text)
            # A lone ``[`` (the test command) matches no file.
            plain = (unescaped[:1] not in GLOB or text == "[") and "{" not in text
            return unescaped if plain and not text.endswith("\\") else None
        case "raw_string":
            return text[1:-1]
        case "string":
            return _decoded_string(word)
        case "concatenation":
            parts = [decoded_word(child) for child in word.named_children]
            return None if None in parts else "".join(p for p in parts if p)
        case _:
            return None


def _decoded_string(string: Node) -> str | None:
    plain = plain_text(string)
    if plain is not None:
        return plain
    parts: list[str | None] = []
    for child in string.named_children:
        match child.type:
            case "string_content":
                parts.append(node_text(child))
            case _:
                return None
    return None if None in parts else "".join(p for p in parts if p)


def _runner_start(program: str, tokens: list[str | None]) -> int | None:
    """Where the command a runner runs starts in its arguments, or ``None``
    when an option is unknown or not plain.
    """
    if program == "perl":
        code = tokens[1] if len(tokens) > 1 else None
        if tokens[:1] == ["-e"] and code is not None and _PERL_RUNNER.fullmatch(code):
            return 2
        return None
    options = _RUNNERS.get(program)
    if options is None:
        return None
    flags, valued = options
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if (
            token is None
            or not token.startswith("-")
            or token == "-"
            and program != "env"
        ):
            break
        if token == "--":
            index += 1
            break
        if token in flags:
            index += 1
        elif token in valued:
            index += 2
        elif any(
            token.startswith(option + ("=" if option.startswith("--") else ""))
            for option in valued
        ) or (program == "nice" and token[1:].isdigit()):
            index += 1
        else:
            return None
    if program == "timeout":
        index += 1
    return index


__all__ = ["decoded_word", "literal_line", "parsed_line", "program_chain"]
