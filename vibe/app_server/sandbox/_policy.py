from __future__ import annotations

from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from enum import StrEnum
import os
from pathlib import Path

from vibe.app_server.sandbox._protected_targets import MetadataTargets, is_link
from vibe.core.sandbox import (
    PROTECTED_METADATA_PATH_NAMES,
    exclusion_key,
    validate_project_grants,
)


class FileSystemAccessMode(StrEnum):
    READ = "read"
    WRITE = "write"
    DENY = "deny"

    @property
    def can_read(self) -> bool:
        return self is not FileSystemAccessMode.DENY

    @property
    def can_write(self) -> bool:
        return self is FileSystemAccessMode.WRITE

    @property
    def precedence(self) -> int:
        match self:
            case FileSystemAccessMode.READ:
                return 0
            case FileSystemAccessMode.WRITE:
                return 1
            case FileSystemAccessMode.DENY:
                return 2


@dataclass(frozen=True, slots=True)
class FileSystemSpecialPath:
    subpath: Path

    def __post_init__(self) -> None:
        if self.subpath.anchor or ".." in self.subpath.parts:
            raise ValueError("Expected a relative project subpath without '..'")

    @classmethod
    def project_roots(cls, subpath: str = "") -> FileSystemSpecialPath:
        return cls(Path(subpath))


type FileSystemPath = Path | FileSystemSpecialPath


def absolute_path(path: Path, base: Path) -> Path:
    # Match rule names lexically, without following symlinks or requiring files to exist.
    return Path(os.path.normpath(base / path))


def _validate_root(path: Path, access: FileSystemAccessMode) -> None:
    if (
        path.is_absolute()
        and path == path.parent
        and access is not FileSystemAccessMode.READ
    ):
        raise ValueError('The filesystem root only supports "read"')


@dataclass(frozen=True, slots=True)
class FileSystemSandboxEntry:
    path: FileSystemPath
    access: FileSystemAccessMode

    def __post_init__(self) -> None:
        if isinstance(self.path, Path):
            _validate_root(self.path, self.access)

    def paths(self, cwd: Path, project_roots: Sequence[Path]) -> Iterator[Path]:
        if isinstance(self.path, Path):
            yield absolute_path(self.path, cwd)
            return
        for root in project_roots or (cwd,):
            yield absolute_path(root / self.path.subpath, cwd)


@dataclass(frozen=True, slots=True)
class FileSystemSandboxPolicy:
    entries: tuple[FileSystemSandboxEntry, ...] = ()

    @classmethod
    def restricted(
        cls, entries: tuple[FileSystemSandboxEntry, ...]
    ) -> FileSystemSandboxPolicy:
        return cls(entries=entries)

    def _rules(
        self, cwd: Path, project_roots: Sequence[Path]
    ) -> dict[Path, FileSystemAccessMode]:
        rules: dict[Path, FileSystemAccessMode] = {}
        for entry in self.entries:
            for path in entry.paths(cwd, project_roots):
                root = _system_path(path)
                _validate_root(root, entry.access)
                if (
                    root not in rules
                    or entry.access.precedence > rules[root].precedence
                ):
                    rules[root] = entry.access
        return rules

    def resolve_access(
        self, path: Path, cwd: Path, project_roots: Sequence[Path] = ()
    ) -> FileSystemAccessMode:
        cwd = cwd.absolute()
        candidate = _system_path(absolute_path(path, cwd))
        return _access(candidate, self._rules(cwd, project_roots))

    def can_read_path(
        self, path: Path, cwd: Path, project_roots: Sequence[Path] = ()
    ) -> bool:
        return self.resolve_access(path, cwd, project_roots).can_read

    def can_write_path(
        self, path: Path, cwd: Path, project_roots: Sequence[Path] = ()
    ) -> bool:
        try:
            cwd = cwd.absolute()
            candidate = _system_path(absolute_path(path, cwd))
            rules = self._rules(cwd, project_roots)
            if not _access(candidate, rules).can_write:
                return False
            roots = _writable_roots(rules, cwd, project_roots)
            return _allows(roots, candidate, cwd / path)
        except (OSError, RuntimeError, ValueError):
            return False

    def get_writable_roots(
        self, cwd: Path, project_roots: Sequence[Path] = ()
    ) -> tuple[WritableRoot, ...]:
        """Collect write grants and exclusions together, or raise on inspection errors."""
        cwd = cwd.absolute()
        return _writable_roots(self._rules(cwd, project_roots), cwd, project_roots)


def _access(
    path: Path, rules: dict[Path, FileSystemAccessMode]
) -> FileSystemAccessMode:
    for parent in (path, *path.parents):
        if parent in rules:
            return rules[parent]
    return FileSystemAccessMode.READ


@dataclass(frozen=True, slots=True)
class WritableRoot:
    root: Path
    read_only_subpaths: frozenset[Path]
    protected_entries: frozenset[Path]

    def is_path_writable(self, path: Path) -> bool:
        if not path.is_relative_to(self.root):
            return False
        key = exclusion_key(path)
        return not any(
            key.is_relative_to(exclusion_key(p)) for p in self.read_only_subpaths
        ) and not any(key == exclusion_key(p) for p in self.protected_entries)


def _allows(roots: tuple[WritableRoot, ...], candidate: Path, path: Path) -> bool:
    if not any(root.is_path_writable(candidate) for root in roots):
        return False
    if path.name != "..":
        entry = path.parent.resolve() / path.name
        if any(entry.is_relative_to(root.root) for root in roots) and not any(
            root.is_path_writable(entry) for root in roots
        ):
            return False
    target = path.resolve()
    return any(root.is_path_writable(target) for root in roots)


def _system_path(path: Path) -> Path:
    # Match the POSIX anchor returned by Path.resolve() without following nested links.
    if path.anchor == "//":
        path = Path("/", *path.parts[1:])
    # Resolve only a top-level system alias, such as /tmp -> /private/tmp on macOS.
    match path.parts:
        case (_, name, *rest) if (
            top := Path(path.anchor, name)
        ).is_symlink() or top.is_junction():
            return top.resolve().joinpath(*rest)
        case _:
            return path


def _require_physical(root: Path) -> None:
    # Refuse aliased roots instead of mapping exclusions between names.
    if any(is_link(path) for path in (root, *root.parents)):
        raise ValueError(
            f"Writable root is reached through a symlink or junction: {root}"
        )


def _writable_roots(
    rules: dict[Path, FileSystemAccessMode], cwd: Path, project_roots: Sequence[Path]
) -> tuple[WritableRoot, ...]:
    grants = dict.fromkeys(path for path, access in rules.items() if access.can_write)
    if not grants:
        return ()
    projects = {
        _system_path(absolute_path(path, cwd)) for path in project_roots or (cwd,)
    }
    validate_project_grants(projects, grants)
    roots_to_check = projects.union(grants)
    for root in roots_to_check:
        if _access(root, rules).can_write:
            _require_physical(root)

    targets = MetadataTargets()
    for root in roots_to_check:
        for name in PROTECTED_METADATA_PATH_NAMES:
            targets.collect(root / name)

    exclusions = rules.keys() - grants.keys()
    roots = _granted_roots(grants, exclusions, targets)
    subpaths = _group_by_root(roots, exclusions | targets.subtrees)
    entries = _group_by_root(roots, targets.entries)
    return tuple(
        WritableRoot(root, frozenset(subpaths[root]), frozenset(entries[root]))
        for root in roots
    )


def _index_paths(paths: Iterable[Path]) -> dict[Path, set[Path]]:
    index: dict[Path, set[Path]] = {}
    for path in paths:
        index.setdefault(exclusion_key(path), set()).add(path)
    return index


def _granted_roots(
    grants: Iterable[Path], exclusions: set[Path], targets: MetadataTargets
) -> list[Path]:
    restricted = _index_paths(exclusions)
    protected = {exclusion_key(path) for path in targets.subtrees}
    roots: list[Path] = []
    for root in grants:
        key = exclusion_key(root)
        if key in restricted or any(
            parent in protected for parent in (key, *key.parents)
        ):
            continue
        # A nested grant must name the excluded ancestor exactly.
        if any(
            not restricted[parent].issubset(root.parents)
            for parent in key.parents
            if parent in restricted
        ):
            continue
        roots.append(root)
    return roots


def _group_by_root(roots: Iterable[Path], paths: set[Path]) -> dict[Path, set[Path]]:
    grouped: dict[Path, set[Path]] = {root: set() for root in roots}
    index = _index_paths(grouped)
    for path in paths:
        key = exclusion_key(path)
        # Only a writable parent can replace a root's own directory entry.
        if key in index and not any(parent in index for parent in key.parents):
            continue
        for parent in (key, *key.parents):
            for root in index.get(parent, ()):
                grouped[root].add(path)
    return grouped
