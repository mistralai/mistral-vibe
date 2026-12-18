from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path, PurePath, PureWindowsPath

from vibe.core.config.models import (
    SandboxConfig,
    SandboxFilesystemAccess,
    is_sandbox_pattern,
)
from vibe.core.sandbox._policy import (
    SandboxContext,
    SandboxFilesystemPolicy,
    SandboxNetworkPolicy,
    SandboxPathRule,
    SandboxPolicy,
)
from vibe.utils.io import read_safe

_PROTECTED_DIRS = (".git", ".vibe", ".agents")
_POSIX_WRITABLE = ("/tmp", "/dev")
_NARROWNESS = (
    SandboxFilesystemAccess.BLOCKED,
    SandboxFilesystemAccess.READ,
    SandboxFilesystemAccess.READ_WRITE,
)

type _Paths = dict[PurePath, SandboxFilesystemAccess]
type _Protected = dict[PurePath, PurePath]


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
                    path=str(path), access=_access(path, stack, protected, default)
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
) -> _Protected:
    # Each protected path maps to the folder a rule must be on or inside to reopen it.
    # Emitted even when missing, so a backend can block creating them.
    writable_roots = [
        path
        for paths in stack
        for path, access in paths.items()
        if access is SandboxFilesystemAccess.READ_WRITE
    ]
    if default is SandboxFilesystemAccess.READ_WRITE:
        writable_roots.extend(
            type(path)(path.anchor) for path in (context.home, *context.project_roots)
        )
    linked = [pair for root in context.project_roots if (pair := _linked_git_dir(root))]
    git_dirs = {git_dir: common_dir or git_dir for git_dir, common_dir in linked}
    own = [
        *(
            _canonical(root / name)
            for root in writable_roots
            for name in _PROTECTED_DIRS
        ),
        *git_dirs.values(),
        _canonical(context.vibe_home),
    ]
    return {**git_dirs, **{path: path for path in own}}


def _linked_git_dir(root: PurePath) -> tuple[PurePath, PurePath | None] | None:
    dot_git = root / ".git"
    if not isinstance(dot_git, Path) or not dot_git.is_file():
        return None
    try:
        pointer = read_safe(dot_git).text.strip()
    except OSError:
        return None
    if not pointer.startswith("gitdir:"):
        return None
    git_dir = _canonical(root / pointer.removeprefix("gitdir:").strip())
    common_dir_file = Path(git_dir, "commondir")
    if not common_dir_file.is_file():
        return git_dir, None
    try:
        common_dir = read_safe(common_dir_file).text.strip()
    except OSError:
        return git_dir, None
    return git_dir, _canonical(git_dir / common_dir)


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
    protected: _Protected,
    default: SandboxFilesystemAccess,
) -> SandboxFilesystemAccess:
    winner = _winner(path, stack)
    access = default if winner is None else winner[1]
    if (guard := _deepest_covering(path, protected)) is None:
        return access
    # A broader read-write rule only reaches "read" here; a rule on it reopens it.
    visible = _winner(path, [_reopening(paths, guard, protected) for paths in stack])
    if visible is not None and _reopens(visible[0], guard, protected):
        return visible[1]
    return _narrowest(access, SandboxFilesystemAccess.READ)


def _winner(
    path: PurePath, stack: Sequence[_Paths]
) -> tuple[PurePath, SandboxFilesystemAccess] | None:
    return next(
        (
            (parent, paths[parent])
            for paths in reversed(stack)
            if (parent := _deepest_covering(path, paths)) is not None
        ),
        None,
    )


def _reopening(paths: _Paths, guard: PurePath, protected: _Protected) -> _Paths:
    return {
        path: access
        for path, access in paths.items()
        if access is not SandboxFilesystemAccess.READ_WRITE
        or _reopens(path, guard, protected)
    }


def _reopens(rule: PurePath, guard: PurePath, protected: _Protected) -> bool:
    # A rule on a git common dir also reopens its worktree git dirs.
    return rule.is_relative_to(guard) or rule.is_relative_to(protected[guard])


def _narrowest(*levels: SandboxFilesystemAccess) -> SandboxFilesystemAccess:
    return min(levels, key=_NARROWNESS.index)


def _rule_path(rule: str, context: SandboxContext) -> PurePath:
    parts = type(context.home)(rule).parts
    if parts and parts[0] == "~":
        return _canonical(context.home.joinpath(*parts[1:]))
    return _canonical(context.working_directory / rule)


def _deepest_covering(
    path: PurePath, candidates: Iterable[PurePath]
) -> PurePath | None:
    parents = [parent for parent in candidates if path.is_relative_to(parent)]
    return max(parents, key=lambda parent: len(parent.parts)) if parents else None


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
