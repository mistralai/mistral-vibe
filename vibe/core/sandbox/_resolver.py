from __future__ import annotations

from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from pathlib import Path, PurePath, PureWindowsPath
import unicodedata

from vibe.core.config.models import (
    SandboxConfig,
    SandboxFilesystemAccess,
    is_sandbox_pattern,
)
from vibe.core.git.worktree import read_git_path
from vibe.core.sandbox._policy import (
    SandboxContext,
    SandboxFilesystemPolicy,
    SandboxNetworkPolicy,
    SandboxPathRule,
    SandboxPolicy,
)
from vibe.utils.platform import get_platform_id

PROTECTED_METADATA_PATH_NAMES = (".git", ".vibe", ".agents")
_POSIX_WRITABLE = ("/tmp", "/dev")

type _Paths = dict[PurePath, SandboxFilesystemAccess]


def exclusion_key[P: PurePath](path: P) -> P:
    # Fold only exclusions: a differently cased path must never gain a grant.
    if get_platform_id() != "darwin" or isinstance(path, PureWindowsPath):
        return path
    return type(path)(unicodedata.normalize("NFD", str(path)).casefold())


def validate_project_grants(
    projects: Iterable[PurePath], grants: Collection[PurePath]
) -> None:
    if get_platform_id() != "darwin":
        return
    for project in projects:
        for grant in grants:
            parent, child = sorted((project, grant), key=lambda path: len(path.parts))
            if not child.is_relative_to(parent) and exclusion_key(child).is_relative_to(
                exclusion_key(parent)
            ):
                raise ValueError(
                    f"Inconsistent project and write grant spelling: {project}, {grant}"
                )


def resolve_sandbox_policy(
    config: SandboxConfig,
    *,
    context: SandboxContext,
    layers: Sequence[Mapping[str, SandboxFilesystemAccess]],
) -> SandboxPolicy:
    # RFC "Trust hierarchy": a path takes its access from the highest layer with a rule on
    # it or a parent, and that layer's deepest such rule; the Workspace base is the lowest.
    # Reads the disk for concrete paths: symlinks and a worktree's .git pointer.
    stack = [
        _writable_paths(context),
        *(_layer_paths(rules, context) for rules in layers),
    ]
    default = config.filesystem.default
    protected = _protected_paths(context, stack, default)
    protected_keys = {exclusion_key(path) for path in protected}
    candidates = sorted(
        {path for paths in (*stack, protected) for path in paths},
        key=lambda path: (len(path.parts), str(path)),
    )
    patterns = [rule for rules in layers for rule in rules if is_sandbox_pattern(rule)]
    network = config.network
    return SandboxPolicy(
        filesystem=SandboxFilesystemPolicy(
            default=default,
            paths=tuple(
                SandboxPathRule(
                    path=str(path), access=_access(path, stack, protected_keys, default)
                )
                for path in candidates
            ),
            blocked_patterns=_unique(patterns),
        ),
        network=SandboxNetworkPolicy(
            default=network.default,
            allow=_unique(network.allow),
            deny=_unique(network.deny),
            allow_localhost=network.allow_localhost,
        ),
    )


def _writable_paths(context: SandboxContext) -> _Paths:
    writable = [*context.project_roots]
    if not isinstance(context.home, PureWindowsPath):
        writable.extend(type(context.home)(entry) for entry in _POSIX_WRITABLE)
    if context.tmpdir is not None:
        writable.append(context.tmpdir)
    return {_canonical(path): SandboxFilesystemAccess.READ_WRITE for path in writable}


def _protected_paths(
    context: SandboxContext, stack: Sequence[_Paths], default: SandboxFilesystemAccess
) -> set[PurePath]:
    writable_roots = {
        path
        for paths in stack
        for path, access in paths.items()
        if access is SandboxFilesystemAccess.READ_WRITE
    }
    validate_project_grants(
        tuple(_canonical(root) for root in context.project_roots), writable_roots
    )
    if default is SandboxFilesystemAccess.READ_WRITE:
        writable_roots.update(
            type(path)(path.anchor) for path in (context.home, *context.project_roots)
        )
    protected = {_canonical(context.vibe_home)}
    for root in writable_roots:
        protected.update(
            _canonical(root / name) for name in PROTECTED_METADATA_PATH_NAMES
        )
        if isinstance(root, Path):
            protected.update(_git_dirs(root))
    return protected


def _git_dirs(root: Path) -> Iterator[Path]:
    git_dir = root / ".git"
    try:
        if git_dir.is_file():
            pointer = read_git_path(git_dir.resolve(), gitfile=True)
            if pointer is None:
                return
            git_dir = (root / pointer).resolve()
            yield git_dir
        common = git_dir / "commondir"
        if common.is_file():
            pointer = read_git_path(common.resolve(), gitfile=False)
            if pointer is not None:
                yield (git_dir / pointer).resolve()
    except (OSError, RuntimeError):
        return


def _layer_paths(
    rules: Mapping[str, SandboxFilesystemAccess], context: SandboxContext
) -> _Paths:
    return {
        _rule_path(rule, context): access
        for rule, access in rules.items()
        if not is_sandbox_pattern(rule)
    }


def _access(
    path: PurePath,
    stack: Sequence[_Paths],
    protected: set[PurePath],
    default: SandboxFilesystemAccess,
) -> SandboxFilesystemAccess:
    parents = (path, *path.parents)
    guard = next(
        (parent for parent in reversed(parents) if exclusion_key(parent) in protected),
        None,
    )
    access = default
    for paths in reversed(stack):
        if (parent := next((p for p in parents if p in paths), None)) is not None:
            access = paths[parent]
            break
    if guard is None or access is not SandboxFilesystemAccess.READ_WRITE:
        return access
    # A write rule must not erase an explicit block inside metadata.
    for paths in reversed(stack):
        for parent in parents:
            if (
                parent in paths
                and paths[parent] is not SandboxFilesystemAccess.READ_WRITE
            ):
                return paths[parent]
            if parent == guard:
                break
    return SandboxFilesystemAccess.READ


def _rule_path(rule: str, context: SandboxContext) -> PurePath:
    parts = type(context.home)(rule).parts
    if parts and parts[0] == "~":
        return _canonical(context.home.joinpath(*parts[1:]))
    return _canonical(context.working_directory / rule)


def _canonical(path: PurePath) -> PurePath:
    if isinstance(path, Path):
        try:
            return path.resolve()
        except (OSError, RuntimeError):
            pass
    return _collapse(path)


def _collapse(path: PurePath) -> PurePath:
    parts: list[str] = []
    for part in path.parts[1:] if path.anchor else path.parts:
        if part != "..":
            parts.append(part)
        elif parts:
            parts.pop()
    return type(path)(path.anchor, *parts)


def _unique(items: Iterable[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(items))
