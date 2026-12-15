from __future__ import annotations

import asyncio
import json
from pathlib import Path
import shutil
from typing import Any

from vibe.core.config import SessionLoggingConfig
from vibe.core.session.metadata import persist_metadata
from vibe.core.session.session_loader import METADATA_FILENAME, SessionLoader
from vibe.utils.io import read_safe


def _normalize_session_title(title: str) -> str:
    normalized_title = title.strip()
    if not normalized_title:
        raise ValueError("Session title cannot be empty.")

    return normalized_title


def _resolve_saved_session_dir(
    session_id: str, session_config: SessionLoggingConfig
) -> Path:
    session_dir = _find_saved_session_dir(session_id, session_config)
    if session_dir is None:
        raise ValueError(f"Session not found: {session_id}")

    return session_dir


def _find_saved_session_dir(
    session_id: str, session_config: SessionLoggingConfig
) -> Path | None:
    for session_dir in SessionLoader._find_session_dirs_by_short_id(
        session_id, session_config
    ):
        try:
            metadata = _load_raw_metadata(session_dir)
        except (OSError, ValueError, json.JSONDecodeError):
            continue

        if metadata.get("session_id") == session_id:
            return session_dir

    return None


def _load_raw_metadata(session_dir: Path) -> dict[str, Any]:
    metadata_path = session_dir / METADATA_FILENAME
    metadata = json.loads(read_safe(metadata_path).text)
    if not isinstance(metadata, dict):
        raise ValueError(f"Session metadata must be an object: {metadata_path}")

    return metadata


async def update_saved_session_title_at_path(
    session_dir: Path, title: str
) -> dict[str, Any]:
    normalized_title = _normalize_session_title(title)
    metadata = _load_raw_metadata(session_dir)

    updated_metadata = {**metadata, "title": normalized_title, "title_source": "manual"}
    await persist_metadata(updated_metadata, session_dir)
    return updated_metadata


async def update_saved_session_title(
    session_id: str, title: str, session_config: SessionLoggingConfig
) -> dict[str, Any]:
    session_dir = _resolve_saved_session_dir(session_id, session_config)
    return await update_saved_session_title_at_path(session_dir, title)


async def update_saved_session_pin_at_path(
    session_dir: Path, pinned_at: str | None
) -> dict[str, Any]:
    """Pin or unpin a session no agent is holding, by rewriting the record.

    Unified's merged catalogue uses this for sessions in the older store.
    Unpinning clears the timestamp; repeated pinning keeps the original so
    the pinned shelf does not reorder.
    """
    metadata = _load_raw_metadata(session_dir)
    existing = metadata.get("pinned_at")
    if pinned_at is not None and isinstance(existing, str):
        return metadata
    updated_metadata = {**metadata, "pinned_at": pinned_at}
    await persist_metadata(updated_metadata, session_dir)
    return updated_metadata


async def update_saved_session_pin(
    session_id: str, pinned_at: str | None, session_config: SessionLoggingConfig
) -> dict[str, Any]:
    session_dir = _resolve_saved_session_dir(session_id, session_config)
    return await update_saved_session_pin_at_path(session_dir, pinned_at)


async def update_saved_session_archive(
    session_id: str, archived_at: str | None, session_config: SessionLoggingConfig
) -> dict[str, Any]:
    """Archive or restore a saved session, clearing any pin on archive."""
    session_dir = _resolve_saved_session_dir(session_id, session_config)
    metadata = _load_raw_metadata(session_dir)
    existing = metadata.get("archived_at")
    effective = (
        existing
        if archived_at is not None and isinstance(existing, str) and existing
        else archived_at
    )
    if effective == existing and (
        archived_at is None or metadata.get("pinned_at") is None
    ):
        return metadata
    updated: dict[str, Any] = {**metadata, "archived_at": effective}
    if archived_at is not None:
        updated["pinned_at"] = None
    await persist_metadata(updated, session_dir)
    return updated


async def relocate_saved_session_at_path(
    session_dir: Path, cwd: Path
) -> dict[str, Any]:
    """Move a session no agent is holding, by rewriting where it sits.

    The same two edits :meth:`SessionLogger.relocated_to` makes to a live
    session, applied to the record instead: ``environment.working_directory``
    names where the session is working, ``origin_directory`` keeps the place it
    began so the listing can still find it there. A session that predates the
    field has only the environment entry, and that entry is its origin, so the
    first move has to promote it before overwriting.

    Nothing else moves. A detached session holds no trust grant, no harness
    root and no config layer to re-root -- those are built from this record the
    next time it is opened, which is why the move is only this. The recorded
    repository and checkout belonged to the old folder, so they are dropped and
    looked up again the next time the record is written.
    """
    metadata = _load_raw_metadata(session_dir)
    metadata.pop("repository_root", None)
    metadata.pop("checkout_root", None)
    environment = {**(metadata.get("environment") or {})}
    origin = metadata.get("origin_directory") or environment.get("working_directory")
    environment["working_directory"] = str(cwd)

    updated_metadata = {
        **metadata,
        "environment": environment,
        "origin_directory": origin,
    }
    await persist_metadata(updated_metadata, session_dir)
    return updated_metadata


async def relocate_saved_session(
    session_id: str, cwd: Path, session_config: SessionLoggingConfig
) -> dict[str, Any]:
    session_dir = _resolve_saved_session_dir(session_id, session_config)
    return await relocate_saved_session_at_path(session_dir, cwd)


async def delete_saved_session(
    session_id: str, session_config: SessionLoggingConfig
) -> bool:
    """Remove a saved session, reporting whether this store held one."""
    session_dir = _find_saved_session_dir(session_id, session_config)
    if session_dir is None:
        return False

    await asyncio.to_thread(shutil.rmtree, session_dir)
    return True
