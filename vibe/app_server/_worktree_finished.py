"""When a session or unattached claim no longer needs its worktree: the one
rule the worktree reaper (``_worktree_cleanup``) and the storage refresh's
removal wait (``_storage_usage.removal``) both apply.

A leaf: it imports nothing from the app server, so either can use it
without the import cycle through ``_storage_usage``.

``session_finished`` parses the whole session record
(``SessionLoader.load_metadata``), failing closed on unreadable metadata.
``active_session_places`` and ``unattached_worktree_finished`` inspect raw
``meta.json`` JSON across saved sessions and also fail closed on any unreadable
directory, unreadable/corrupt ``meta.json``, or non-dict payload (skipping only
missing ``meta.json``, such as subagent ``child-*`` folders).

Known gap: a session whose ``meta.json`` reads as archived but fails the
model counts as freeing its worktree in the storage estimates, yet the
reaper keeps that worktree. None was seen on real data (0 of 420 sessions).
"""

from __future__ import annotations

from collections.abc import Iterable
import json
import os
from pathlib import Path
import tomllib

from vibe.core.paths import SESSION_LOG_DIR, VIBE_HOME
from vibe.core.session.session_loader import SessionLoader
from vibe.utils.io import decode_bom_or_utf8

UNIFIED_DIR = "unified"
META_FILENAME = "meta.json"


def meta_worktree_paths(raw: object) -> tuple[str, ...]:
    entries = raw.get("worktrees") if isinstance(raw, dict) else None
    if not isinstance(entries, list):
        return ()
    return tuple(
        path
        for entry in entries
        if isinstance(entry, dict) and isinstance(path := entry.get("path"), str)
    )


def points_into(folder: Path, places: Iterable[Path]) -> bool:
    return any(place == folder or folder in place.parents for place in places)


def resolved(paths: Iterable[str]) -> list[Path]:
    found: list[Path] = []
    for item in paths:
        if not item:
            continue
        try:
            found.append(Path(item).resolve())
        except (OSError, ValueError):
            continue
    return found


def meta_cwd(raw: object) -> str | None:
    environment = raw.get("environment") if isinstance(raw, dict) else None
    cwd = (
        environment.get("working_directory") if isinstance(environment, dict) else None
    )
    return cwd if isinstance(cwd, str) else None


def configured_session_root() -> Path | None:
    try:
        raw = tomllib.loads(
            decode_bom_or_utf8((VIBE_HOME.path / "config.toml").read_bytes())
        )
    except (OSError, tomllib.TOMLDecodeError):
        return None
    section = raw.get("session_logging")
    if not isinstance(section, dict) or section.get("enabled") is False:
        return None
    save_dir = section.get("save_dir")
    if not isinstance(save_dir, str) or not save_dir.strip():
        return None
    try:
        return Path(save_dir).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        return None


def session_finished(session_dir: Path) -> bool:
    """Deleted (no folder) or archived. A session whose metadata cannot be
    read is not finished, so it keeps its worktree.
    """
    if not session_dir.exists():
        return True
    try:
        return SessionLoader.load_metadata(session_dir).archived_at is not None
    except ValueError:
        return False


def active_session_places(
    session_roots: Iterable[Path] | None = None,
) -> tuple[Path, ...] | None:
    roots = _default_session_roots() if session_roots is None else tuple(session_roots)
    places: list[Path] = []
    for root in roots:
        root_places = _active_root_places(root / UNIFIED_DIR)
        if root_places is None:
            return None
        places.extend(root_places)
    return tuple(places)


def _active_root_places(unified: Path) -> list[Path] | None:
    places: list[Path] = []
    try:
        with os.scandir(unified) as entries:
            for entry in entries:
                try:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                except FileNotFoundError:
                    continue
                session_places = _active_session_dir_places(Path(entry.path))
                if session_places is None:
                    return None
                places.extend(session_places)
    except FileNotFoundError:
        return []
    except OSError:
        return None
    return places


def worktree_referenced_by_places(
    worktree_root: Path, places: tuple[Path, ...] | None
) -> bool:
    if places is None:
        return True
    try:
        folder = worktree_root.resolve()
    except (OSError, ValueError):
        return True
    return points_into(folder, places)


def unattached_worktree_finished(
    worktree_root: Path, session_roots: Iterable[Path] | None = None
) -> bool:
    return not worktree_referenced_by_places(
        worktree_root, active_session_places(session_roots)
    )


def _default_session_roots() -> tuple[Path, ...]:
    unique: dict[Path, None] = {SESSION_LOG_DIR.path.resolve(): None}
    if configured := configured_session_root():
        unique.setdefault(configured, None)
    return tuple(unique)


def _active_session_dir_places(session_dir: Path) -> list[Path] | None:
    try:
        raw = json.loads((session_dir / META_FILENAME).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    archived_at = raw.get("archived_at")
    if isinstance(archived_at, str) and archived_at:
        return []
    cwd = meta_cwd(raw)
    return resolved([*([] if cwd is None else [cwd]), *meta_worktree_paths(raw)])


__all__ = [
    "META_FILENAME",
    "UNIFIED_DIR",
    "active_session_places",
    "configured_session_root",
    "meta_cwd",
    "meta_worktree_paths",
    "points_into",
    "resolved",
    "session_finished",
    "unattached_worktree_finished",
    "worktree_referenced_by_places",
]
