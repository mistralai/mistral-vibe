from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from vibe.core.paths import dedup_paths
from vibe.permissions import unicode_normalized_path


@dataclass(frozen=True)
class Workspace:
    """Where a session sits, and what it is allowed to write to.

    ``cwd`` resolves relative paths. ``authorized_roots`` is the whole of the
    write boundary, and the working directory is a member of it rather than an
    implicit extra, so the boundary can be replaced as a whole instead of being
    recomputed from wherever the session happens to sit.
    """

    cwd: Path
    authorized_roots: tuple[Path, ...]

    @classmethod
    def for_session(cls, cwd: Path, project_roots: Iterable[Path] = ()) -> Workspace:
        """Build the workspace a session starts with.

        The working directory is authorised whether or not it is trusted or
        listed as a project root, which is what keeps an unconfigured or
        untrusted directory usable.
        """
        resolved = cwd.resolve()
        return cls(
            cwd=resolved,
            authorized_roots=tuple(dedup_paths([resolved, *project_roots])),
        )

    def allows(self, resolved_path: Path) -> bool:
        """Whether an already-resolved path lies inside the write boundary."""
        path = _unicode_normalized(resolved_path)
        return any(
            path.is_relative_to(_unicode_normalized(root))
            for root in self.authorized_roots
        )


def _unicode_normalized(path: Path) -> Path:
    return Path(unicode_normalized_path(str(path)))
