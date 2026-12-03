"""Walking every session folder holds the GIL long enough to stall a multiplexed
app server's sessions, so the subscription index's scan runs in the worker
process (ADR 0019).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from vibe.app_server._background_worker_process import Job, JobSet
from vibe.app_server._session_data_store import read_session_metadata
from vibe.app_server._session_projection import metadata_archived_at_ms
from vibe.app_server._session_subscriptions import SUBSCRIPTIONS_FILE


def scan_sessions(storage_root: str) -> dict[str, list[str]]:
    """Every saved session's folder, and those of them that are unarchived and
    have subscriptions.
    """
    root = Path(storage_root) / "unified"
    if not root.is_dir():
        return {"scanned": [], "subscribed": []}
    directories = [directory for directory in root.iterdir() if directory.is_dir()]
    return {
        "scanned": [str(directory) for directory in directories],
        "subscribed": [
            str(directory)
            for directory in directories
            if (directory / SUBSCRIPTIONS_FILE).exists()
            and metadata_archived_at_ms(read_session_metadata(directory)) is None
        ],
    }


def subscription_jobs() -> JobSet:
    def scan(args: dict[str, Any]) -> dict[str, list[str]]:
        return scan_sessions(args["storage_root"])

    return {"subscriptions.scan": Job(scan)}


__all__ = ["scan_sessions", "subscription_jobs"]
