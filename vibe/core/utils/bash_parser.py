from __future__ import annotations

from collections.abc import Collection
from functools import lru_cache

from tree_sitter import Language, Node, Parser, Tree
import tree_sitter_bash as tsbash


@lru_cache(maxsize=1)
def bash_parser() -> Parser:
    """The process-wide tree-sitter-bash parser.

    It reads bash, not zsh or POSIX sh, and ends a heredoc on an indented or
    padded delimiter line where bash does not.
    """
    return Parser(Language(tsbash.language()))


# Larger commands are parsed afresh: their trees are too big to keep for the
# whole process.
_CACHED_SOURCE_BYTES = 16 * 1024


def parse_bash(source: bytes) -> Tree:
    """``source`` parsed once when small: a permission check reads one command
    several ways.
    """
    if len(source) > _CACHED_SOURCE_BYTES:
        return _parse(source)
    return _parse_cached(source)


@lru_cache(maxsize=128)
def _parse_cached(source: bytes) -> Tree:
    return _parse(source)


def _parse(source: bytes) -> Tree:
    return bash_parser().parse(source)


def walk(root: Node, *, skip: Collection[str] = ()) -> list[Node]:
    """``root`` and its descendants in source order, without ``skip`` subtrees."""
    nodes: list[Node] = []
    pending = [root]
    while pending:
        node = pending.pop()
        if node.type in skip:
            continue
        nodes.append(node)
        pending.extend(reversed(node.children))
    return nodes
