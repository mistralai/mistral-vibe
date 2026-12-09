"""No code that serves a session reads the process's working directory.

A shared app server serves terminals started in different folders, and its
own working directory is none of them. A fallback to ``Path.cwd()`` would
silently run one terminal's work in another's folder: code takes the
session's folder, or ``fallback_cwd()`` where no session exists yet.

The check finds every reference to ``Path.cwd``, ``os.getcwd`` or
``os.getcwdb``, called or not (``field(default_factory=Path.cwd)`` reads the
folder later), in the app server and in the core and utility code it runs.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path

import pytest

import vibe

_VIBE = Path(vibe.__file__).parent
_CHECKED = (_VIBE / "app_server", _VIBE / "core", _VIBE / "utils")

# The reads that stay, by file and function, and why.
_ALLOWED = {
    # The one sanctioned read: a private server's folder, when the client
    # sent none.
    ("vibe/utils/session_environment.py", "fallback_cwd"),
    # Asks whether the process itself stands in a worktree it removes:
    # Windows refuses to delete a process's working directory.
    ("vibe/core/git/worktree/repository.py", "leave_if_current_directory"),
}

_PATH_TYPES = frozenset({"Path", "PosixPath", "WindowsPath", "PurePath"})
_OS_READS = frozenset({"getcwd", "getcwdb"})


@dataclass(frozen=True)
class _Names:
    """The names a module refers to the cwd readers by: their own, plus the
    aliases its imports give them (``import os as o``,
    ``from os import getcwd as g``, ``from pathlib import Path as P``).
    """

    path_types: frozenset[str] = _PATH_TYPES
    os_modules: frozenset[str] = frozenset({"os"})
    os_reads: frozenset[str] = _OS_READS

    @classmethod
    def of(cls, tree: ast.AST) -> _Names:
        path_types, os_modules, os_reads = set(_PATH_TYPES), {"os"}, set(_OS_READS)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                os_modules.update(
                    alias.asname
                    for alias in node.names
                    if alias.name == "os" and alias.asname
                )
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if alias.asname is None:
                        continue
                    if node.module == "os" and alias.name in _OS_READS:
                        os_reads.add(alias.asname)
                    elif node.module == "pathlib" and alias.name in _PATH_TYPES:
                        path_types.add(alias.asname)
        return cls(frozenset(path_types), frozenset(os_modules), frozenset(os_reads))


# A module that imports no reader under another name.
_UNALIASED = _Names()


def _name(node: ast.expr) -> str | None:
    """The name ``node`` refers to: ``Path`` for ``Path``, ``pathlib.Path``
    and ``Path()``.
    """
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Call):
        return _name(node.func)
    return None


def _reads_process_cwd(node: ast.AST, names: _Names = _UNALIASED) -> bool:
    """Whether ``node`` refers to a reader of the process's working directory,
    called or not, by the ``names`` its module gives them.
    """
    if isinstance(node, ast.Name):
        # ``from os import getcwd``.
        return node.id in names.os_reads
    if not isinstance(node, ast.Attribute):
        return False
    owner = _name(node.value)
    if node.attr == "cwd":
        return owner in names.path_types
    return node.attr in _OS_READS and owner in names.os_modules


class _Reads(ast.NodeVisitor):
    """The process cwd reads of a module, with the function each is in."""

    def __init__(self, names: _Names = _UNALIASED) -> None:
        self.names = names
        self.functions: list[str] = []
        self.found: list[tuple[str, int]] = []

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function(node)

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.functions.append(node.name)
        self.generic_visit(node)
        self.functions.pop()

    def generic_visit(self, node: ast.AST) -> None:
        if _reads_process_cwd(node, self.names):
            self.found.append((
                self.functions[-1] if self.functions else "",
                getattr(node, "lineno", 0),
            ))
        super().generic_visit(node)


def _process_cwd_reads() -> tuple[list[str], set[tuple[str, str]]]:
    """The reads outside the allowlist, and the allowed ones found."""
    found: list[str] = []
    allowed: set[tuple[str, str]] = set()
    for root in _CHECKED:
        for path in sorted(root.rglob("*.py")):
            module = path.relative_to(_VIBE.parent).as_posix()
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=module)
            reads = _Reads(_Names.of(tree))
            reads.visit(tree)
            for function, line in reads.found:
                if (module, function) in _ALLOWED:
                    allowed.add((module, function))
                else:
                    found.append(f"{module}:{line} ({function or 'module'})")
    return found, allowed


def test_no_session_code_reads_the_process_working_directory() -> None:
    """*Prepare*: Every module of the app server, the core and the utilities.
    *Do*: Find the references to a reader of the process's working directory.
    *Assert*: There are none outside the allowed ones: use the session's
      folder, or ``fallback_cwd()`` (``vibe.utils.session_environment``) where
      no session exists. Every allowed read still exists.
    """
    found, allowed = _process_cwd_reads()

    assert found == []
    assert allowed == _ALLOWED


@pytest.mark.parametrize(
    ("source", "reads"),
    [
        ("Path.cwd()", True),
        ("pathlib.Path.cwd()", True),
        ("Path().cwd()", True),
        ("field(default_factory=Path.cwd)", True),
        ("os.getcwd()", True),
        ("os.getcwdb()", True),
        ("getcwd()", True),
        ("partial(os.getcwd)", True),
        ("import os as o\no.getcwd()", True),
        ("from os import getcwd as g\ng()", True),
        ("from pathlib import Path as P\nP.cwd()", True),
        ("import pathlib as pl\npl.Path.cwd()", True),
        ("session.cwd", False),
        ("options.cwd()", False),
        ("self.path().cwd", False),
    ],
)
def test_the_check_finds_every_spelling_of_a_process_cwd_read(
    source: str, reads: bool
) -> None:
    """*Prepare*: One way code may refer to the process's working directory.
    *Do*: Check it.
    *Assert*: Each reader is found, called or not, also under an alias its
      module imports it by; a session's ``cwd`` is not.
    """
    tree = ast.parse(source)
    names = _Names.of(tree)
    found = any(_reads_process_cwd(node, names) for node in ast.walk(tree))

    assert found is reads


def test_the_check_names_the_function_of_each_read() -> None:
    """*Prepare*: A module with a read at top level and one in a method.
    *Do*: Collect its reads.
    *Assert*: Each comes with the function it is in, which the allowlist
      names.
    """
    source = """
DEFAULT = Path.cwd
class Repository:
    def leave(self):
        return os.getcwd()
"""
    reads = _Reads()

    reads.visit(ast.parse(source))

    assert reads.found == [("", 2), ("leave", 5)]
