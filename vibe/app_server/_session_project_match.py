"""The project an unstamped session falls back to: the one whose folder it runs in."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from vibe.app_server._local_projects import LocalProject
from vibe.core.paths import WORKTREES_DIR

__all__ = ["ProjectFolders"]


class ProjectFolders:
    """A primary folder claims sessions: itself and its subfolders, the deepest wins."""

    def __init__(self, projects: Sequence[LocalProject]) -> None:
        candidates: dict[Path, list[LocalProject]] = {}
        for project in projects:
            # A folder that cannot be resolved (symlink loop, embedded NUL) claims no session.
            folder = _canonical_or_none(project.root_paths[0])
            if folder is None:
                continue
            candidates.setdefault(folder, []).append(project)
        self._by_folder = {
            folder: _preferred(projects) for folder, projects in candidates.items()
        }
        self._worktrees = _canonical(WORKTREES_DIR.path)

    def match(self, cwd: str | None) -> LocalProject | None:
        if cwd is None:
            return None
        folder = _canonical_or_none(Path(cwd))
        if folder is None:
            return None
        # A managed worktree joins a project only through its stamp or its exact folder.
        if folder.is_relative_to(self._worktrees):
            return self._by_folder.get(folder)
        return next(
            (
                self._by_folder[candidate]
                for candidate in (folder, *folder.parents)
                if candidate in self._by_folder
            ),
            None,
        )


def _preferred(projects: Sequence[LocalProject]) -> LocalProject:
    # Ties go to: a single-folder project, then the oldest, then the lowest id.
    return min(
        projects,
        key=lambda project: (
            len(project.root_paths) != 1,
            project.created_at,
            project.id,
        ),
    )


def _canonical(path: Path) -> Path:
    return path.expanduser().resolve()


def _canonical_or_none(path: Path) -> Path | None:
    try:
        return _canonical(path)
    except (OSError, RuntimeError, ValueError):
        return None
