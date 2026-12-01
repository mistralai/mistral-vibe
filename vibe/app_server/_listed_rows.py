from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
import threading
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from mistralai_vibe_local_harness.vibe import HarnessSessionListItem
    from vibe.app_server.models import PublicSession
    from vibe.utils.io import FileSignature


@dataclass(frozen=True, slots=True)
class ListedRow:
    item: HarnessSessionListItem
    metadata_signature: FileSignature
    loops_signature: FileSignature
    goal_signature: FileSignature
    public: PublicSession


class ListedRows:
    """Session list rows every channel reuses while their sidecars are unchanged."""

    # Listings project rows on worker threads while the loop forgets deleted ones.
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._by_root: dict[str, dict[str, ListedRow]] = {}

    def get(self, storage_root: str, session_id: str) -> ListedRow | None:
        with self._lock:
            return self._by_root.get(storage_root, {}).get(session_id)

    def put(self, storage_root: str, session_id: str, row: ListedRow) -> None:
        with self._lock:
            self._by_root.setdefault(storage_root, {})[session_id] = row

    def keep_only(self, storage_root: str, session_ids: Iterable[str]) -> None:
        kept = set(session_ids)
        with self._lock:
            rows = self._by_root.get(storage_root, {})
            self._by_root[storage_root] = {
                session_id: row
                for session_id, row in rows.items()
                if session_id in kept
            }

    def forget(self, session_ids: Iterable[str]) -> None:
        gone = set(session_ids)
        with self._lock:
            for rows in self._by_root.values():
                for session_id in gone:
                    rows.pop(session_id, None)


__all__ = ["ListedRow", "ListedRows"]
