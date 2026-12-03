"""Where the prompt queue is saved while a Session is open.

The on-disk format (``queue.json`` beside the Session store) is pending review,
so the only store here keeps the queue in memory for one open of the Session:
closing the Session drops it, as the local runtime's queue does. A
``QueueDocumentIO`` that writes ``queue.json`` replaces it once the format is
settled; nothing else changes.

Until then, what only a disk store makes happen does not run in production:
``PromptQueue.restore`` finds nothing to load, a save never fails, so the
rollback and ``turn_queue_storage_failed`` / ``turn_queue_unreadable`` paths
and the settling of a prompt left in flight are exercised by tests only.
"""

from __future__ import annotations

from vibe.app_server._prompt_queue._state import QueueSnapshot


class InMemoryQueueDocument:
    """A queue saved for as long as this document lives, one open of a Session."""

    blocking = False

    def __init__(self) -> None:
        self._saved: QueueSnapshot | None = None

    def load(self) -> QueueSnapshot | None:
        return self._saved

    def save(self, snapshot: QueueSnapshot) -> None:
        self._saved = None if snapshot.empty else snapshot


__all__ = ["InMemoryQueueDocument"]
