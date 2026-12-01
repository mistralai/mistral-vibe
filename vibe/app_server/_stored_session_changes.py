"""Sessions changed in the store by this process, told to its channels.

A client follows the sessions it holds through their own events. One that
lists the others (``session/stored/subscribe``) is told here when this
process changes one of them, such as another session's tool renaming or
archiving it, and re-reads it.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence

from vibe.observability.logging import logger


class StoredSessionChanges:
    def __init__(self) -> None:
        self._listeners: list[Callable[[str, Sequence[str]], None]] = []

    def subscribe(
        self, listener: Callable[[str, Sequence[str]], None]
    ) -> Callable[[], None]:
        """Call ``listener`` with each changed session's id and its ids from
        before a ``/clear``; the returned function stops it.
        """
        self._listeners.append(listener)

        def unsubscribe() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return unsubscribe

    def publish(self, session_id: str, earlier_ids: Sequence[str] = ()) -> None:
        for listener in tuple(self._listeners):
            try:
                listener(session_id, earlier_ids)
            except Exception:
                logger.debug("Stored session change listener failed", exc_info=True)


__all__ = ["StoredSessionChanges"]
