from __future__ import annotations

from itertools import permutations
from pathlib import Path

import pytest

from vibe.app_server.sandbox import (
    FileSystemAccessMode,
    FileSystemSandboxEntry,
    FileSystemSandboxPolicy,
    FileSystemSpecialPath,
)

READ = FileSystemAccessMode.READ
WRITE = FileSystemAccessMode.WRITE
DENY = FileSystemAccessMode.DENY
PROJECT_ROOTS = FileSystemSpecialPath.project_roots()


def _policy(*entries: FileSystemSandboxEntry) -> FileSystemSandboxPolicy:
    return FileSystemSandboxPolicy.restricted(entries)


def test_empty_policy_is_read_only(tmp_path: Path) -> None:
    assert FileSystemSandboxPolicy().resolve_access(tmp_path, tmp_path) is READ


def test_write_grants_include_read_access(tmp_path: Path) -> None:
    policy = _policy(FileSystemSandboxEntry(PROJECT_ROOTS, WRITE))

    assert policy.can_read_path(Path("new"), tmp_path)
    assert policy.can_write_path(Path("new"), tmp_path)


def test_unmatched_paths_are_read_only(tmp_path: Path) -> None:
    policy = _policy(FileSystemSandboxEntry(Path("private"), DENY))

    assert policy.can_read_path(Path("private-copy"), tmp_path)
    assert not policy.can_write_path(Path("private-copy"), tmp_path)
    assert not policy.can_read_path(Path("private"), tmp_path)
    assert not policy.can_read_path(tmp_path / "private" / "key", tmp_path)
    assert not policy.can_write_path(Path("private"), tmp_path)


def test_deepest_rule_wins_even_when_listed_first(tmp_path: Path) -> None:
    docs = tmp_path / "docs"
    private = docs / "private"
    public = private / "public"
    policy = _policy(
        FileSystemSandboxEntry(public, WRITE),
        FileSystemSandboxEntry(private, DENY),
        FileSystemSandboxEntry(docs, READ),
        FileSystemSandboxEntry(PROJECT_ROOTS, WRITE),
    )

    assert policy.resolve_access(tmp_path, tmp_path) is WRITE
    assert policy.resolve_access(Path("docs/notes.md"), tmp_path) is READ
    assert policy.resolve_access(private / "key", tmp_path) is DENY
    assert policy.resolve_access(public / "index.html", tmp_path) is WRITE


@pytest.mark.parametrize(
    ("modes", "expected"),
    [(order, DENY) for order in permutations((READ, WRITE, DENY))]
    + [(order, WRITE) for order in permutations((READ, WRITE))],
)
def test_same_path_conflicts_are_order_independent(
    tmp_path: Path,
    modes: tuple[FileSystemAccessMode, ...],
    expected: FileSystemAccessMode,
) -> None:
    policy = _policy(*(FileSystemSandboxEntry(Path("docs"), mode) for mode in modes))

    assert policy.resolve_access(tmp_path / "docs" / "file", tmp_path) is expected


def test_rules_and_queries_use_the_same_working_directory(tmp_path: Path) -> None:
    policy = _policy(
        FileSystemSandboxEntry(Path("build/../src"), WRITE),
        FileSystemSandboxEntry(tmp_path / "src" / "private", DENY),
    )

    assert policy.can_write_path(tmp_path / "src" / "missing", tmp_path)
    assert not policy.can_read_path(Path("src/other/../private/key"), tmp_path)
    assert not policy.can_write_path(Path("src/../../other"), tmp_path)


def test_project_roots_expand_independently_of_literal_paths(tmp_path: Path) -> None:
    roots = (Path("first"), tmp_path / "second")
    policy = _policy(
        FileSystemSandboxEntry(PROJECT_ROOTS, WRITE),
        FileSystemSandboxEntry(FileSystemSpecialPath.project_roots("docs"), READ),
        FileSystemSandboxEntry(Path("first/docs"), DENY),
    )

    for root in roots:
        assert policy.can_write_path(root / "src", tmp_path, roots)
    assert policy.resolve_access(Path("first/docs/file"), tmp_path, roots) is DENY
    assert policy.resolve_access(Path("second/docs/file"), tmp_path, roots) is READ
    assert not policy.can_write_path(tmp_path, tmp_path, roots)


def test_read_checks_use_explicit_project_roots(tmp_path: Path) -> None:
    policy = _policy(FileSystemSandboxEntry(PROJECT_ROOTS, DENY))
    root = tmp_path / "external"
    cwd = tmp_path / "work"

    assert not policy.can_read_path(root / "key", cwd, (root,))
    assert policy.can_read_path(cwd / "notes", cwd, (root,))


def test_double_slash_project_root_matches_resolved_paths(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    if root.anchor != "/":
        pytest.skip("Double-slash POSIX anchor")
    project = Path(f"/{root}")
    policy = _policy(FileSystemSandboxEntry(PROJECT_ROOTS, WRITE))

    assert policy.can_write_path(Path("src/new.py"), project)
    assert policy.can_write_path(root / "src/new.py", project)
    assert not policy.can_write_path(root / ".git/config", project)
    (grant,) = policy.get_writable_roots(project)
    assert grant.root == root


def test_relative_working_directory_matches_absolute_paths() -> None:
    policy = _policy(FileSystemSandboxEntry(PROJECT_ROOTS, WRITE))

    assert policy.can_write_path(Path.cwd() / "work" / "new", Path("work"))


@pytest.mark.parametrize("mode", [WRITE, DENY])
def test_literal_root_cannot_override_read_only_default(
    tmp_path: Path, mode: FileSystemAccessMode
) -> None:
    with pytest.raises(ValueError, match="root"):
        FileSystemSandboxEntry(Path(tmp_path.anchor), mode)


@pytest.mark.parametrize("mode", [WRITE, DENY])
def test_expansion_cannot_override_read_only_root(
    tmp_path: Path, mode: FileSystemAccessMode
) -> None:
    root = Path(tmp_path.anchor)
    for path in (PROJECT_ROOTS, Path("child/..")):
        policy = _policy(FileSystemSandboxEntry(path, mode))
        with pytest.raises(ValueError, match="root"):
            policy.resolve_access(tmp_path, root)
        assert not policy.can_write_path(tmp_path, root)


def test_explicit_read_at_root_is_allowed(tmp_path: Path) -> None:
    policy = _policy(FileSystemSandboxEntry(Path(tmp_path.anchor), READ))

    assert policy.resolve_access(tmp_path, tmp_path) is READ


def test_project_subpaths_must_stay_relative_to_the_project(tmp_path: Path) -> None:
    for path in ("../outside", str(tmp_path)):
        with pytest.raises(ValueError, match="subpath"):
            FileSystemSpecialPath.project_roots(path)
