from __future__ import annotations

from enum import StrEnum, auto
import fnmatch
import ntpath
from pathlib import PurePosixPath, PureWindowsPath
import posixpath
import sys
import unicodedata

from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel

__all__ = [
    "FOLDS_UNICODE_FORMS",
    "OutsideWorkdirPolicy",
    "PathGrantScope",
    "PermissionScope",
    "RequiredPermission",
    "parse_path_grant_pattern",
    "path_grant_pattern",
    "path_grant_pattern_matches",
    "path_grant_reads_only",
    "path_pattern_matches",
    "scope_required_permissions",
    "unicode_normalized_path",
]


_PATH_GRANT_PREFIX = "vibe-path"
_READ_GRANT_PREFIX = "vibe-path-read"


class PathGrantScope(StrEnum):
    EXACT = auto()
    DIRECTORY_RECURSIVE = auto()


class PermissionScope(StrEnum):
    COMMAND_PATTERN = auto()
    OUTSIDE_DIRECTORY = auto()
    FILE_PATTERN = auto()
    URL_PATTERN = auto()


class OutsideWorkdirPolicy(StrEnum):
    """What a tool call reaching outside the working directory gets instead of running."""

    ASK = auto()
    DENY = auto()


class RequiredPermission(BaseModel):
    model_config = ConfigDict(
        alias_generator=to_camel, extra="forbid", populate_by_name=True
    )

    scope: PermissionScope
    invocation_pattern: str
    session_pattern: str
    label: str
    literal: bool = Field(default=False, exclude=True)
    """Match this scope as text, never as a glob.

    A scope recorded because nothing wider was honest has to stay out of reach of
    the wider rules: ``cat *`` is a fair grant for ``cat $FILE`` and would
    otherwise cover ``cat notes > /etc/cron.d/pwn``, whose whole point is that
    only the command as written may be granted. The command's own text can carry
    glob characters too, so ``git log *`` must not read as a pattern either.

    Excluded from serialization: only ``covers`` reads it, and every caller
    resolves the permission afresh from the call. Putting it on the wire would
    add a field to the ACP and Runtime payloads that nothing downstream reads.
    """
    supplied_pattern: str | None = Field(default=None, exclude=True)
    """The spelling the call supplied, when it differs from ``invocation_pattern``.

    ``invocation_pattern`` stays the resolved path so stored grants keep
    matching it, but a denial sent to the model reports this spelling instead:
    naming the resolved path would tell it where a symlink points without its
    ever being able to read the target.

    Excluded from serialization: only the outside-workdir refusal reads it, and
    every consumer that round-trips a permission (approval grants, the ACP and
    Runtime payloads) matches the resolved ``invocation_pattern``.
    """
    path_scope_root: str | None = None
    reads_only: bool = False
    """Whether the call only reads this path: only then may a read grant cover it."""
    secret: bool = False
    """Whether this path often holds keys or tokens: an answer about it is never
    remembered."""


def _is_windows_path(path: str) -> bool:
    return bool(PureWindowsPath(path).drive) or "\\" in path


# macOS native volumes (APFS, HFS+) read both Unicode forms of a name as one file;
# Linux and Windows keep them apart, so folding them there would grant another file.
FOLDS_UNICODE_FORMS = sys.platform == "darwin"


def unicode_normalized_path(path: str) -> str:
    """One Unicode form for a path where both forms name the same file (macOS)."""
    if not FOLDS_UNICODE_FORMS:
        return path
    return unicodedata.normalize("NFC", path)


def _normalized_path(path: str) -> str:
    path = unicode_normalized_path(path)
    if _is_windows_path(path):
        return ntpath.normcase(ntpath.normpath(path))
    return posixpath.normpath(path)


def path_grant_pattern(
    path: str, scope: PathGrantScope, *, reads_only: bool = False
) -> str:
    """Encode a literal path grant without giving glob metacharacters meaning."""
    prefix = _READ_GRANT_PREFIX if reads_only else _PATH_GRANT_PREFIX
    return f"{prefix}:{scope.value}:{_normalized_path(path)}"


def path_grant_reads_only(pattern: str) -> bool:
    return pattern.startswith(f"{_READ_GRANT_PREFIX}:")


def parse_path_grant_pattern(pattern: str) -> tuple[PathGrantScope, str] | None:
    prefix, separator, remainder = pattern.partition(":")
    if prefix not in {_PATH_GRANT_PREFIX, _READ_GRANT_PREFIX} or not separator:
        return None
    raw_scope, separator, path = remainder.partition(":")
    if not separator:
        return None
    try:
        return PathGrantScope(raw_scope), _normalized_path(path)
    except ValueError:
        return None


def path_pattern_matches(path: str, pattern: str) -> bool:
    """Match encoded grants and legacy path globs without crossing separators."""
    normalized = _normalized_path(path)
    if parsed := parse_path_grant_pattern(pattern):
        scope, granted = parsed
        if scope is PathGrantScope.EXACT:
            return normalized == granted
        separator = "\\" if _is_windows_path(granted) else "/"
        return normalized == granted or normalized.startswith(
            granted.rstrip(separator) + separator
        )

    pattern = unicode_normalized_path(pattern)
    windows = _is_windows_path(path) or _is_windows_path(pattern)
    path_cls = PureWindowsPath if windows else PurePosixPath
    if path_cls(pattern).is_absolute():
        return path_cls(normalized).match(pattern)
    # Path.match right-anchors relative patterns, so ``tmp/*`` would match
    # ``/var/tmp/secret``. fnmatch requires the whole path to match.
    if windows:
        pattern = ntpath.normcase(pattern)
    return fnmatch.fnmatch(normalized, pattern)


def _is_legacy_path_grant_pattern(pattern: str) -> bool:
    """True for absolute path globs such as ``/tmp/*`` or ``C:\\tmp\\*``.

    Shell allowlists also hold command wildcards (``*``, ``npm *``). Those must
    not clear outside-workdir checks just because ``fnmatch`` would accept them
    as path patterns.
    """
    if not any(character in pattern for character in "*?["):
        return False
    windows = _is_windows_path(pattern)
    path_cls = PureWindowsPath if windows else PurePosixPath
    return path_cls(pattern).is_absolute()


def path_grant_pattern_matches(path: str, pattern: str) -> bool:
    """Match an encoded path grant or a legacy wildcard path grant.

    Shell allowlists also contain literal command and executable entries. Those
    must not become path grants merely because their text equals a path.
    """
    return (
        parse_path_grant_pattern(pattern) is not None
        or _is_legacy_path_grant_pattern(pattern)
    ) and path_pattern_matches(path, pattern)


def scope_required_permissions(
    required_permissions: list[RequiredPermission],
    scope: PathGrantScope,
    *,
    reads_only: bool = False,
) -> list[RequiredPermission]:
    """Apply one server-validated path scope to outside-workdir permissions."""
    scoped: list[RequiredPermission] = []
    for permission in required_permissions:
        if permission.scope is not PermissionScope.OUTSIDE_DIRECTORY:
            scoped.append(permission)
            continue
        target = _normalized_path(permission.invocation_pattern)
        grant_root = (
            target
            if scope is PathGrantScope.EXACT
            else _normalized_path(permission.path_scope_root or target)
        )
        scoped.append(
            permission.model_copy(
                update={
                    "session_pattern": path_grant_pattern(
                        grant_root, scope, reads_only=reads_only
                    )
                }
            )
        )
    return scoped
