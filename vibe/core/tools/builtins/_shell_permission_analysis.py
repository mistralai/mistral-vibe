from __future__ import annotations

from dataclasses import dataclass
import itertools
import re
import shlex
from typing import SupportsIndex

from tree_sitter import Node

from vibe.core.tools.arity import known_session_pattern_arity
from vibe.core.tools.builtins._shell_command_policy import has_option_guardrails
from vibe.core.utils.bash_parser import parse_bash, walk

_SUPPORTED_COMMAND_PARTS = {
    "command_name",
    "number",
    "word",
    "string",
    "raw_string",
    "concatenation",
}


class ShellArgument(str):
    """A decoded word retaining where this occurrence has live wildcards.

    Path policy returns words, attached option slices, and separated path lists.
    Preserve provenance through those operations so equal pattern/file values
    and quoted/unquoted occurrences remain distinct until the policy binds them.
    """

    def __new__(
        cls,
        value: str,
        glob_positions: frozenset[int],
        source_index: int,
        source_positions: tuple[int, ...] | None = None,
        dynamic: bool = False,
    ) -> ShellArgument:
        argument = super().__new__(cls, value)
        argument.glob_positions = glob_positions
        argument.source_index = source_index
        argument.source_positions = (
            tuple(range(len(value))) if source_positions is None else source_positions
        )
        argument.dynamic = dynamic
        return argument

    glob_positions: frozenset[int]
    source_index: int
    source_positions: tuple[int, ...]
    dynamic: bool

    def __getitem__(self, key: SupportsIndex | slice) -> str:
        value = super().__getitem__(key)
        if not isinstance(key, slice):
            return value
        positions = frozenset(
            offset
            for offset, original in enumerate(range(*key.indices(len(self))))
            if original in self.glob_positions
        )
        return ShellArgument(
            value,
            positions,
            self.source_index,
            self.source_positions[key],
            self.dynamic,
        )

    def partition(self, sep: str) -> tuple[str, str, str]:
        before, separator, after = super().partition(sep)
        if not separator:
            return self, separator, after
        start = len(before)
        return self[:start], self[start : start + len(sep)], self[start + len(sep) :]

    def split(self, sep: str | None = None, maxsplit: SupportsIndex = -1) -> list[str]:
        parts = super().split(sep, maxsplit)
        values: list[str] = []
        cursor = 0
        for part in parts:
            start = self.find(part, cursor)
            values.append(self[start : start + len(part)])
            cursor = start + len(part) + (len(sep) if sep is not None else 0)
        return values


def _unquoted_word(node: Node, word: Node) -> bool:
    if word.type != "word" or node.type in {"string", "raw_string"}:
        return False
    ancestor = word.parent if word != node else node
    while ancestor is not None and ancestor != node:
        if ancestor.type in {
            "string",
            "raw_string",
            "command",
            "command_substitution",
            "process_substitution",
        }:
            return False
        ancestor = ancestor.parent
    return ancestor == node


def shell_read_commands(command: str) -> list[str]:
    """Commands as written, including operands the approval analyzer omits."""
    root = parse_bash(command.encode("utf-8")).root_node
    return [node_text(node) for node in walk(root) if node.type == "command"]


def _glob_positions(node: Node) -> frozenset[int]:
    positions: set[int] = set()
    for word in walk(node):
        if not _unquoted_word(node, word):
            continue
        for match in re.finditer(r"(?<!\\)(?:\\\\)*([?*\[])", node_text(word)):
            prefix = (
                node_text(node).encode()[: word.start_byte - node.start_byte].decode()
                + node_text(word)[: match.start(1)]
            )
            try:
                prefix_words = shlex.split(prefix + "x")
            except ValueError:
                continue
            if len(prefix_words) == 1:
                positions.add(len(prefix_words[0]) - 1)
    return frozenset(positions)


def shell_arguments(command: str, tokens: list[str] | None = None) -> list[str]:
    """Annotate each decoded occurrence before authoritative path-role binding."""
    root = parse_bash(command.encode("utf-8")).root_node
    arguments: list[str] = []
    hung = {
        word.id
        for command in walk(root)
        if command.type == "command"
        for word in hung_operands(command)
    }
    for node in walk(root):
        if node.parent is None or (
            node.parent.type != "command" and node.id not in hung
        ):
            continue
        ancestor = node.parent.parent
        while ancestor is not None and ancestor.type != "command":
            ancestor = ancestor.parent
        if ancestor is not None:
            continue
        # The grammar reads ``.e{n,}v`` as a plain concatenation, but the shell
        # expands it into several words, so it cannot be one literal path.
        dynamic = (
            _contains_dynamic(node)
            or bool(_zsh_sensitive_node_reason(node))
            or _node_approval_reason(node) == "brace expansion"
        )
        if node.type not in _SUPPORTED_COMMAND_PARTS and not dynamic:
            continue
        try:
            decoded = shlex.split(node_text(node))
        except ValueError:
            decoded = []
        if len(decoded) != 1:
            if tokens is not None:
                continue
            # The AST keeps a substitution containing spaces as one operand.
            # Its unresolved text is for role binding, never a file grant.
            decoded = [node_text(node)]
            dynamic = True
        arguments.append(
            ShellArgument(
                decoded[0], _glob_positions(node), len(arguments), dynamic=dynamic
            )
        )
    if tokens is None:
        return arguments
    if arguments == tokens:
        return arguments
    if tokens and tokens[-1] == "<redirect>" and arguments == tokens[:-1]:
        # _read_command appends this scope marker; it is not a shell argument.
        return [*arguments, ShellArgument("<redirect>", frozenset(), len(arguments))]
    # Uncorrelated syntax is gated by the command analyzer's exact approval.
    # It must never synthesize wildcard eligibility or grants for neighbors.
    return tokens


# ``redirected_statement`` is only a wrapper around a command and its redirects;
# every redirect kind it can hold is named here or handled by
# ``_file_redirect_reason``, so treating the wrapper itself as a reason would flag
# a command for redirecting at all rather than for what the redirect does.
_REDIRECTION_NODES = {"heredoc_redirect", "herestring_redirect"}

# Children of a ``file_redirect`` that name its target rather than its operator.
_REDIRECT_VALUE_NODES = {"word", "number", "string", "raw_string", "concatenation"}
# Operators that renumber a descriptor instead of opening a path.
_DUPLICATION_OPERATORS = {">&", "<&"}
# Writes here are discarded by the kernel, so the redirect reaches no file.
_DISCARD_TARGET = "/dev/null"


def _file_redirect_reason(node: Node) -> str | None:
    """``None`` when a redirect cannot reach a file, else the approval reason.

    ``2>&1`` renumbers a descriptor and ``>/dev/null`` discards, so neither can
    create, truncate, or read anything. Requiring approval for them charged a
    prompt to the ordinary "run it and drop the noise" shape. Every other redirect
    names a path the command may write or read, which is what approval is for.

    Each redirect is a separate node, so a command that mixes them still asks:
    ``cmd >out.txt 2>&1`` is approved on ``>out.txt``.
    """
    target = redirect_target(node)
    if target is None or target.text is None:
        return "redirection"
    operators = {
        child.type
        for child in node.children
        if child.type not in _REDIRECT_VALUE_NODES and child.type != "file_descriptor"
    }
    # A duplication target must be a bare number: ``>&1`` renumbers, but ``>&file``
    # is Bash shorthand for redirecting both streams into that file.
    if operators <= _DUPLICATION_OPERATORS and target.type == "number":
        return None
    if target.text.decode("utf-8") == _DISCARD_TARGET:
        return None
    return "redirection"


@dataclass(frozen=True, slots=True)
class RedirectWrite:
    """A file a redirect writes that is named from a root, or may be."""

    spelling: str
    """The target as the command writes it."""

    path: str | None
    """The target exactly as the shell opens it, or ``None`` when only the shell
    can tell: the spelling needs expanding, or the command is not read the way
    the shell reads it.
    """


# Operators that only open their target for reading. Every other one writes it:
# ``<>`` reads and writes, and the grammar splits it into ``<`` and an error.
READ_OPERATORS = {"<", "<&"}
# Operators that close a descriptor and open nothing.
_CLOSE_OPERATORS = {">&-", "<&-"}
# Targets that are a stream, not a file the command leaves behind.
_STREAM_TARGETS = {"/dev/null", "/dev/stdout", "/dev/stderr"}
# A target the shell opens exactly as written: an unquoted word with no escape,
# expansion or pattern, or a quoted one whose quotes expand nothing.
_PLAIN_WORD = re.compile(r"[\w.,/:@%+=-]+")
_PLAIN_SINGLE_QUOTED = re.compile(r"'([^'\n]*)'")
_PLAIN_DOUBLE_QUOTED = re.compile(r'"([^"\\$`!\n]*)"')
_DRIVE = re.compile(r"[A-Za-z]:")
# The shell joins a line ending in a backslash to the next before reading words;
# the grammar does not reliably, and also splits LF+backslash (``\n\cmd``)
# and CR/VT/FF control whitespace differently from POSIX shells, so where any
# of these lies in code no target is certain.
_LINE_CONTINUATION = re.compile(rb"\\[\r\n\x0b\x0c]|\n\\|[\r\x0b\x0c]")
_UNFAITHFUL_LINE_CONTINUATION = re.compile(r"\\[\r\n\x0b\x0c]|\n\\")
_UNFAITHFUL_CONTROL_WHITESPACE = re.compile(r"[\r\x0b\x0c]")
# Nodes whose text is data, where a backslash-newline joins no words: a heredoc
# body, quoted text (a ``$(...)`` inside double quotes is code, and its own node)
# and a comment, which ends at the newline whatever precedes it.
_DATA_NODES = {"heredoc_body", "raw_string", "string_content", "comment"}
# How a target left to the classifier starts: a relative name, which a ``cd``
# moves; ``~``, which ``HOME`` moves; or an expansion the command's variables
# or commands decide.
_RELATIVE_START = re.compile(r"[\w.-]")
_EXPANSION_START = re.compile(r"\$[\w{(]|`")


def redirect_writes(
    command: str, *, drive_paths: bool = False
) -> tuple[RedirectWrite, ...]:
    """The files ``command``'s redirects write from a root, as a POSIX shell reads it.

    A target from a root is placed only where the shell cannot read it
    otherwise: the command parses cleanly with no line continuation in its
    code, and the target is spelled plainly. A relative, ``~`` or
    expansion-led target is not listed: it moves with a ``cd``, a ``HOME`` or a
    variable the command may set first, and is left to the classifier. Every
    other write is listed with no path -- any other spelling, and every write
    of a command not read faithfully -- so a spelling this reader does not
    know is never taken for one it does.

    ``drive_paths``: Git Bash also opens ``C:/x`` and a quoted ``C:\\x`` from a
    root; to any other POSIX shell those are relative paths.
    """
    source = command.encode("utf-8")
    root = parse_bash(source).root_node
    faithful = not root.has_error and not continues_code_line(source, root)
    writes: list[RedirectWrite] = []
    for node in walk(root):
        if node.type != "file_redirect":
            continue
        target = redirect_target(node)
        if not _writes_a_file(node, target):
            continue
        if not faithful or target is None:
            spelling = node_text(target if target is not None else node)
            writes.append(RedirectWrite(spelling, None))
            continue
        spelling = node_text(target)
        path = plain_text(target)
        if path is not None and _rooted(path, drive_paths=drive_paths):
            writes.append(RedirectWrite(spelling, path))
        elif not _moves_with_the_command(
            spelling, plain=path is not None, drive_paths=drive_paths
        ):
            writes.append(RedirectWrite(spelling, None))
    return tuple(dict.fromkeys(writes))


def node_text(node: Node) -> str:
    return node.text.decode("utf-8") if node.text is not None else ""


# Shell facts the write and secret-print readers share.
SHELLS = frozenset({"bash", "sh", "zsh", "dash", "ksh"})
# Characters with which a literal word may glob into other words.
GLOB = frozenset("*?[")
HOME_EXPANSION = re.compile(r"\$HOME\b|\$\{HOME\}")
MOVES = frozenset({"cd", "pushd", "popd"})


def statement_redirects(command: Node) -> list[Node]:
    """The redirects of the statements around ``command`` that act on it.

    After ``&&``, ``;`` or ``|`` the grammar hangs a redirect on the whole list
    or pipeline (``ls && cat 2>/dev/null x``), but the shell applies it to the
    last command before it, so that command owns it.
    """
    owned: list[Node] = []
    node = command
    # Only these sit between a command and the statement that redirects it; a
    # compound statement's redirect acts on the whole compound.
    while (parent := node.parent) is not None and parent.type in {
        "redirected_statement",
        "list",
        "pipeline",
        "negated_command",
    }:
        body = parent.child_by_field_name("body")
        if parent.type == "redirected_statement" and body is not None:
            if body.id != node.id:
                break
            owned.extend(
                redirect
                for redirect in parent.children_by_field_name("redirect")
                if _last_command_id_before(body, redirect.start_byte) == command.id
            )
        node = parent
    return owned


def _last_command_id_before(body: Node, end: int) -> int | None:
    commands = [
        node for node in walk(body) if node.type == "command" and node.end_byte <= end
    ]
    return max(commands, key=lambda node: node.end_byte).id if commands else None


def opens_for_reading(redirect: Node) -> bool:
    operators = {child.type for child in redirect.children if not child.is_named}
    return operators <= READ_OPERATORS


def stdin_heredocs(command: Node) -> list[Node]:
    return [
        redirect
        for redirect in statement_redirects(command)
        if redirect.type == "heredoc_redirect"
    ]


def literal_heredoc(redirect: Node) -> bool:
    """Whether the heredoc's delimiter is quoted, so its body is not expanded."""
    start = next(
        (child for child in redirect.children if child.type == "heredoc_start"), None
    )
    return start is not None and node_text(start)[:1] in {"'", '"', "\\"}


def heredoc_body(redirect: Node) -> Node | None:
    return next(
        (child for child in redirect.children if child.type == "heredoc_body"), None
    )


def redirect_operands(redirect: Node) -> list[Node]:
    """The words the grammar hangs on a redirect that are operands of the
    command it acts on: after a file redirect's target (``cmd 2>/dev/null a b``
    opens only ``/dev/null``), or after a heredoc's start, with those of a file
    redirect nested in the heredoc.
    """
    if redirect.type == "heredoc_redirect":
        return [
            *redirect.children_by_field_name("argument"),
            *(
                word
                for child in redirect.children
                if child.type == "file_redirect"
                for word in redirect_operands(child)
            ),
        ]
    target = redirect_target(redirect) if redirect.type == "file_redirect" else None
    if target is None:
        return []
    return [
        child
        for child in redirect.children
        if child.is_named
        and child.type not in {"file_descriptor", "ERROR"}
        and child.start_byte > target.start_byte
    ]


def hung_operands(command: Node) -> list[Node]:
    """The operands of ``command`` the grammar hangs on its redirects."""
    redirects = [
        *(child for child in command.children if child.type == "file_redirect"),
        *statement_redirects(command),
    ]
    return [word for redirect in redirects for word in redirect_operands(redirect)]


def command_arguments(command: Node) -> list[Node]:
    """A command's arguments in source order, with the operands the grammar
    hangs on its redirects.
    """
    return sorted(
        [*command.children_by_field_name("argument"), *hung_operands(command)],
        key=lambda node: node.start_byte,
    )


def shell_move(command: Node) -> tuple[str, list[Node]] | None:
    """The directory change a command makes and its arguments: ``cd``,
    ``pushd`` or ``popd``, also escaped, quoted, or run through ``builtin`` or
    ``command``.
    """
    name_node = command.child_by_field_name("name")
    arguments = command_arguments(command)
    if name_node is None:
        return None
    name = _unquoted(node_text(name_node))
    while name in {"builtin", "command"} and arguments:
        allowed_flags = {"-p"} if name == "command" else set()
        while arguments:
            arg = _unquoted(node_text(arguments[0]))
            if arg == "--":
                arguments = arguments[1:]
                break
            if arg in allowed_flags:
                arguments = arguments[1:]
                continue
            break
        if not arguments:
            return None
        name, arguments = _unquoted(node_text(arguments[0])), arguments[1:]
    return (name, arguments) if name in MOVES else None


def _unquoted(word: str) -> str:
    return word.replace("\\", "").replace("'", "").replace('"', "")


_NON_WORD_COMMAND_CHILDREN = frozenset({
    "variable_assignment",
    "file_redirect",
    "heredoc_redirect",
    "herestring_redirect",
    "comment",
})


def _has_adjacent_split_words(root: Node) -> bool:
    """Whether the grammar split one shell word into adjacent AST siblings.

    Tree-sitter-bash emits separate siblings with zero intervening bytes for
    forms such as ``k]\\key`` (``concatenation b'k]'`` immediately followed by
    ``word b'\\key'``), which would otherwise be joined with a space or
    truncated to the prefix.
    """
    for node in walk(root):
        if node.type == "command":
            siblings = [
                child
                for child in sorted(
                    [*node.children, *hung_operands(node)],
                    key=lambda child: child.start_byte,
                )
                if child.type not in _NON_WORD_COMMAND_CHILDREN
            ]
        elif node.type == "file_redirect":
            siblings = [
                child
                for child in node.children
                if child.is_named and child.type not in {"file_descriptor", "ERROR"}
            ]
        else:
            continue
        if any(
            left.end_byte == right.start_byte
            for left, right in itertools.pairwise(siblings)
        ):
            return True
    return False


def continues_code_line(source: bytes, root: Node) -> bool:
    if _has_adjacent_split_words(root):
        return True
    data = [
        (node.start_byte, node.end_byte)
        for node in walk(root)
        if node.type in _DATA_NODES
    ]
    return any(
        not any(start <= match.start() < end for start, end in data)
        for match in _LINE_CONTINUATION.finditer(source)
    )


def redirect_target(node: Node) -> Node | None:
    """The word after the operator. The grammar hangs any later words of the
    command on the redirect too (``> out a b``), but only the first is opened.
    """
    return next(
        (
            child
            for child in node.children
            if child.is_named and child.type not in {"file_descriptor", "ERROR"}
        ),
        None,
    )


def _writes_a_file(node: Node, target: Node | None) -> bool:
    operators = {child.type for child in node.children if not child.is_named}
    has_error = any(child.type == "ERROR" for child in node.children)
    if (operators <= READ_OPERATORS or operators <= _CLOSE_OPERATORS) and not has_error:
        return False
    if target is None:
        return True
    # ``>&2`` renumbers a descriptor and ``>&-`` closes one; ``>&file`` writes.
    if operators <= _DUPLICATION_OPERATORS and (
        target.type == "number" or node_text(target) == "-"
    ):
        return False
    return plain_text(target) not in _STREAM_TARGETS


def plain_text(node: Node) -> str | None:
    """``node`` as the shell opens it, or ``None`` unless it is spelled plainly."""
    text = node_text(node)
    match node.type:
        case "word" | "number":
            return text if _PLAIN_WORD.fullmatch(text) else None
        case "raw_string":
            match = _PLAIN_SINGLE_QUOTED.fullmatch(text)
        case "string":
            match = _PLAIN_DOUBLE_QUOTED.fullmatch(text)
        case _:
            return None
    return match[1] if match else None


def _rooted(path: str, *, drive_paths: bool) -> bool:
    if path.startswith("/"):
        return True
    return drive_paths and (_DRIVE.match(path) is not None or path.startswith("\\"))


def _moves_with_the_command(spelling: str, *, plain: bool, drive_paths: bool) -> bool:
    """Whether a target not from a root is relative, ``~``- or expansion-led.

    zsh expands an unquoted ``=cmd`` to the command's path, and a process
    substitution (``>(...)``) hands the output to a program that writes
    wherever it wants: those, and any spelling not named here, are not.
    """
    if plain:
        return not spelling.startswith("=")
    head = spelling.lstrip("'\"")
    if _rooted(head, drive_paths=drive_paths):
        return False
    return bool(
        head.startswith("~")
        or _EXPANSION_START.match(head)
        or _RELATIVE_START.match(head)
    )


# Reasons are noun phrases so they read as a list in the approval prompt.
_DYNAMIC_NODES = {
    "ansi_c_string": "ANSI-C quoted arguments",
    "arithmetic_expansion": "arithmetic expansion",
    "brace_expression": "brace expansion",
    "command_substitution": "command substitution",
    "expansion": "parameter expansion",
    "process_substitution": "process substitution",
    "simple_expansion": "variable expansion",
    "variable_assignment": "environment assignments",
}

_COMPOUND_NODES = {
    "case_statement": "case statement",
    "compound_statement": "command group",
    "c_style_for_statement": "for loop",
    "for_statement": "for loop",
    "function_definition": "function definition",
    "if_statement": "if statement",
    "subshell": "subshell",
    "test_command": "test expression",
    "while_statement": "while loop",
}


# Node types that make the parse an unreliable account of what will run, rather
# than syntax the walk can read around.
_UNFAITHFUL_PARSE_NODES = {"function_definition"}

_QUOTE_CHARS = frozenset("\"'")

# Commands whose argument is a program or script to run, so their arity boundary
# is about their own options rather than where their identity stops.
_OPAQUE_ARGUMENT_COMMANDS = frozenset({".", "env", "source"})


def _contains_dynamic(node: Node) -> bool:
    if node.type in _DYNAMIC_NODES:
        return True
    return any(_contains_dynamic(child) for child in node.children)


def _zsh_sensitive_word_reason(value: bytes) -> str | None:
    """Name Zsh word expansions that the Bash grammar treats as literals."""
    if value.startswith(b"="):
        return "Zsh equals expansion"
    if b"==" in value:
        return "Zsh magic-equals expansion"
    if value.startswith(b"~") and not (value == b"~" or value.startswith(b"~/")):
        return "shell-specific named-directory expansion"
    if b"***" in value:
        return "Zsh symlink-following glob"
    return None


def _zsh_sensitive_node_reason(node: Node) -> str | None:
    if node.type not in {"command_name", "word"} or node.text is None:
        return None
    return _zsh_sensitive_word_reason(node.text)


def _supported_command_part(node: Node) -> str | None:
    if node.type not in _SUPPORTED_COMMAND_PARTS or node.text is None:
        return None
    if _zsh_sensitive_node_reason(node):
        return None
    return node.text.decode("utf-8")


# Node types whose reason depends only on the type. ``_zsh_sensitive_node_reason``
# fires only on command_name/word, which none of these contain, so one lookup is
# equivalent to consulting each table in turn.
_FIXED_REASON_NODES = {
    **dict.fromkeys(_REDIRECTION_NODES, "redirection"),
    **_DYNAMIC_NODES,
    **_COMPOUND_NODES,
    "&": "background execution",
}


def _node_approval_reason(node: Node) -> str | None:
    if node.type == "file_redirect":
        return _file_redirect_reason(node)
    if reason := _FIXED_REASON_NODES.get(node.type):
        return reason
    if reason := _zsh_sensitive_node_reason(node):
        return reason
    if node.type == "concatenation" and any(
        child.type == "word" and child.text in {b"{", b"}"} for child in node.children
    ):
        return "brace expansion"
    return None


@dataclass(frozen=True)
class ShellPermissionAnalysis:
    command_parts: tuple[str, ...]
    approval_reasons: tuple[str, ...]
    invalidates_scope: bool = False
    """Whether ``command_parts`` have stopped describing what the shell will run.

    True where the syntax reaches the command's identity -- which program runs,
    which file a redirect opens -- so nothing narrower than the command text is
    honest to record. False where it only varies a known command's arguments.
    """

    @property
    def requires_approval(self) -> bool:
        return bool(self.approval_reasons)

    @property
    def approval_label(self) -> str:
        """Prompt text naming what made the command unsafe to auto-approve."""
        return f"shell syntax requiring approval: {', '.join(self.approval_reasons)}"


@dataclass(frozen=True)
class _CommandRead:
    text: str
    reasons: frozenset[str]
    invalidates_scope: bool


def _identity_survives(parts: list[str], first_unreadable: int) -> bool:
    """Whether a pattern over ``parts`` still names what an unreadable token runs.

    Only a boundary the arity table states counts, never the fallback one:
    ``sudo $CMD`` would otherwise read as an argument the trailing ``*`` covers
    when it is the program ``sudo *`` would go on to run.
    """
    # Re-split rather than assume one part per token: the tool layer cuts the
    # pattern off the same re-split, so both read the boundary off the same
    # tokens.
    tokens = " ".join(parts).split()
    if not tokens or tokens[0] in _OPAQUE_ARGUMENT_COMMANDS:
        return False
    # A guardrailed command's grant is recorded as its own text, with no trailing
    # ``*`` to wildcard the token away -- the extract simply loses it. And the
    # token could be the guarded option: ``git log $REF`` runs ``--ext-diff``
    # when ``REF`` says so, and ``git log --output $F`` reads the same however
    # ``F`` is pointed.
    if has_option_guardrails(tokens):
        return False
    arity = known_session_pattern_arity(tokens)
    if arity is None:
        return False
    # A quote in the kept prefix means the re-split landed mid-token, so neither
    # the boundary nor the pattern cut at it describes a real command.
    if any(_QUOTE_CHARS & set(token) for token in tokens[:arity]):
        return False
    return first_unreadable >= arity


def _read_command(node: Node) -> _CommandRead:
    """Extract one ``command`` node, and judge whether the extract can be granted.

    A token the extractor cannot read is harmless only where the session pattern
    would have wildcarded it away; any earlier and it was part of the command's
    identity, so ``git $SUB`` would leave ``git *``.
    """
    parts: list[str] = []
    word_count = 0
    reasons: set[str] = set()
    invalidates_scope = False
    first_unreadable: int | None = None

    hung = hung_operands(node)
    for child in sorted([*node.children, *hung], key=lambda child: child.start_byte):
        # A prefix assignment takes no argument position, so it shifts no index.
        # The enclosing walk judges that it is also unpatternable.
        if child.type == "variable_assignment":
            continue
        # Taken before the append so a child that is dropped still accounts for
        # the slot it occupied.
        index = word_count
        part = _supported_command_part(child)
        if part is not None:
            parts.append(part)
            word_count += len(part.split())
            unreadable = _contains_dynamic(child)
        else:
            unreadable = True
            if child.type == "ansi_c_string":
                # Preserve the token for guardrails such as find's execution
                # predicate while requiring approval because shlex does not
                # decode Bash ANSI-C quoting.
                if child.text is not None:
                    text = child.text.decode("utf-8")
                    parts.append(text)
                    word_count += len(text.split())
            elif child.type not in _DYNAMIC_NODES and not _zsh_sensitive_node_reason(
                child
            ):
                # The executor receives the original shell string, so a semantic
                # child this extraction omits makes the two views differ. The
                # node type rides along so the prompt alone identifies it.
                # _DYNAMIC_NODES children are skipped: the walk records their
                # own reason when it recurses into them.
                reasons.add(f"unsupported syntax ({child.type})")
                invalidates_scope = True
        if unreadable and first_unreadable is None:
            first_unreadable = index

    if first_unreadable is not None and not _identity_survives(parts, first_unreadable):
        invalidates_scope = True

    # A redirect is a sibling of the command under redirected_statement, or of
    # the list it ends. Keep the marker so standalone-command denylist behavior
    # stays intact.
    if parts and statement_redirects(node):
        parts.append("<redirect>")
    return _CommandRead(
        text=" ".join(parts),
        reasons=frozenset(reasons),
        invalidates_scope=invalidates_scope,
    )


def analyze_shell_command(command: str) -> ShellPermissionAnalysis:
    """Extract commands and fail closed on syntax the policy cannot model."""
    tree = parse_bash(command.encode("utf-8"))
    commands: list[str] = []
    approval_reasons: set[str] = set()
    invalidates_scope = False

    # POSIX shells remove backslash-newline pairs before tokenization, and treat
    # LF+backslash as a new command rather than a continuation. The Bash grammar
    # does not match POSIX shells on line continuations, LF+backslash merges, or
    # CR/VT/FF control whitespace, so policy can see a different command from
    # the one the shell ultimately executes.
    if _UNFAITHFUL_LINE_CONTINUATION.search(command):
        approval_reasons.add("line continuation")
        invalidates_scope = True
    if _UNFAITHFUL_CONTROL_WHITESPACE.search(command):
        approval_reasons.add("control whitespace")
        invalidates_scope = True
    if _has_adjacent_split_words(tree.root_node):
        approval_reasons.add("ambiguous word boundary")
        invalidates_scope = True

    if tree.root_node.has_error:
        approval_reasons.add("a syntax error")
        invalidates_scope = True

    def find_commands(node: Node) -> None:
        nonlocal invalidates_scope
        if reason := _node_approval_reason(node):
            approval_reasons.add(reason)

        if node.type == "variable_assignment":
            # ``HOME=/x git status`` and ``git status`` extract identically, so
            # ``git status *`` would cover any environment -- including one whose
            # gitconfig redirects what git runs.
            invalidates_scope = True
        elif node.type in _UNFAITHFUL_PARSE_NODES:
            invalidates_scope = True
        elif node.type in _REDIRECTION_NODES:
            # The body is what the command actually runs -- the script behind
            # ``python <<EOF`` -- and none of it reaches ``command_parts``, so
            # ``python <redirect> *`` would grant every script there is.
            invalidates_scope = True
        elif node.type == "file_redirect" and _file_redirect_reason(node) is not None:
            # The target is recorded as the ``<redirect>`` marker, which a
            # trailing ``*`` covers: the pattern would grant every target.
            invalidates_scope = True

        if node.type == "command":
            read = _read_command(node)
            approval_reasons.update(read.reasons)
            invalidates_scope = invalidates_scope or read.invalidates_scope
            if read.text:
                commands.append(read.text)

        for child in node.children:
            find_commands(child)

    find_commands(tree.root_node)
    return ShellPermissionAnalysis(
        command_parts=tuple(commands),
        approval_reasons=tuple(sorted(approval_reasons)),
        invalidates_scope=invalidates_scope,
    )
