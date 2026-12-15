"""Atomic metadata updates for Unified sessions and historical-session cleanup."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
from pathlib import Path
import tempfile
from typing import Any

from vibe.core.session.session_loader import METADATA_FILENAME

__all__ = ["persist_metadata"]

_MTIME_STEP_NS = (1_000, 1_000_000, 1_000_000_000, 2_000_000_000)


def _advance_mtime(path: Path, previous_mtime_ns: int) -> None:
    with contextlib.suppress(OSError):
        stat_result = path.stat()
        if stat_result.st_mtime_ns > previous_mtime_ns:
            return
        for step_ns in _MTIME_STEP_NS:
            os.utime(path, ns=(stat_result.st_atime_ns, previous_mtime_ns + step_ns))
            stat_result = path.stat()
            if stat_result.st_mtime_ns > previous_mtime_ns:
                return


def _persist_metadata_sync(metadata: dict[str, Any], session_dir: Path) -> None:
    temp_metadata_filepath = None
    metadata_filepath = session_dir / METADATA_FILENAME
    try:
        previous_mtime_ns: int | None = None
        with contextlib.suppress(OSError):
            previous_mtime_ns = metadata_filepath.stat().st_mtime_ns
        with tempfile.NamedTemporaryFile(
            mode="w",
            suffix=".json.tmp",
            dir=str(session_dir),
            delete=False,
            encoding="utf-8",
        ) as f:
            temp_metadata_filepath = Path(f.name)
            f.write(json.dumps(metadata, indent=2, ensure_ascii=False))
            f.flush()
            os.fsync(f.fileno())

        # Ensure mtime advances before publish even on coarse-clock filesystems
        # so SessionIndex never observes new content with the old mtime_ns.
        if previous_mtime_ns is not None:
            _advance_mtime(temp_metadata_filepath, previous_mtime_ns)
        os.replace(temp_metadata_filepath, str(metadata_filepath))
    except Exception as e:
        raise RuntimeError(
            f"Failed to persist session metadata to {metadata_filepath}: {e}"
        ) from e
    finally:
        if (
            temp_metadata_filepath
            and temp_metadata_filepath.exists()
            and temp_metadata_filepath.is_file()
        ):
            temp_metadata_filepath.unlink()


async def persist_metadata(metadata: dict[str, Any], session_dir: Path) -> None:
    await asyncio.to_thread(_persist_metadata_sync, metadata, session_dir)
