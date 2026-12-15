"""The user message a window or a page that starts inside a Turn answers.

On a target Session the projection works out each entry's ``inputEntryId`` from
the page it is given: the last user message of the entry's Turn before it. A
page cut inside a Turn lacks the message its first entries answer, so it is read
back from the page, a few reads at most, until a user message or the Turn's
start. A message that is found serves every read that starts between it and the
read it was found for, so scrolling back through one Turn reads it once. A scan
that stops at its limit without finding one serves only the read it was made
for; a read that starts inside what it scanned goes on from where it stopped,
so each entry of a Turn longer than the limit is read once as the pages go back.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
import logging
from typing import TYPE_CHECKING

from vibe.app_server._history_pages import HistoryCursor, HistoryPageSource
from vibe.app_server._session_api_projection import shown_input

if TYPE_CHECKING:
    from mistralai_vibe_local_harness.session_api.app_server.session.models import (
        HistoryEntry,
    )

logger = logging.getLogger(__name__)

_SCAN_ENTRIES = 100
_SCAN_READS = 8
"""How far back one scan reads a Turn for a user message: at most this many
reads of ``_SCAN_ENTRIES`` entries, each about the byte cap. A read inside a
longer Turn goes on from where the last scan stopped; until its pages reach
the message, their entries have no input."""
_TURNS_KEPT = 32


@dataclass(frozen=True, slots=True)
class _Found:
    input: tuple[int, str] | None
    """The (API index, entry ID) of the last user message found, if any."""
    scanned_from: int
    """The lowest API index read: entries after it were all read."""
    read_at: int
    """The index of the first entry of the highest read the scans so far cover:
    a read that starts in ``(scanned_from, read_at]`` is served from this."""
    epoch: int
    bounded: bool
    """The scan stopped at its limit before the Turn's start: a read that starts
    closer to the message may still reach it, so a miss holds for ``read_at`` only."""


class EarlierInputs:
    """What the reads of one Session found before the Turns they start in."""

    def __init__(self, generation: Callable[[], int], *, byte_cap: int) -> None:
        self._generation = generation
        self._byte_cap = byte_cap
        self._found: dict[str, _Found] = {}

    def get(self, turn_id: str, first_index: int) -> tuple[int, str] | None:
        """The last user message of Turn ``turn_id`` before a read whose first
        entry has index ``first_index``, if one was found.
        """
        found = self._known(turn_id, first_index)
        return None if found is None else found.input

    def _known(self, turn_id: str, first_index: int) -> _Found | None:
        found = self._found.get(turn_id)
        if found is None or found.epoch != self._generation():
            return None
        if not found.scanned_from < first_index <= found.read_at:
            return None
        if found.bounded and found.input is None and first_index != found.read_at:
            return None
        return found

    async def learn(
        self, pages: HistoryPageSource, session_id: str, entries: Sequence[HistoryEntry]
    ) -> None:
        """Find the input the first entry of a read answers, when the read starts
        inside a Turn. A failed read leaves it unknown: the entries show none.
        """
        if not entries:
            return
        first = min(entries, key=lambda entry: entry.index)
        turn_id = first.turn_id
        if (
            turn_id is None
            or first.index == 0
            or shown_input(first)
            or self._known(turn_id, first.index) is not None
        ):
            return
        epoch = self._generation()
        resumed = self._found.get(turn_id)
        if not (
            resumed is not None
            and resumed.epoch == epoch
            and resumed.scanned_from < first.index <= resumed.read_at
        ):
            resumed = None
        scan_from = first.index if resumed is None else resumed.scanned_from
        read_at = first.index if resumed is None else resumed.read_at
        try:
            input_found, scanned_from, bounded = await self._scan(
                pages, session_id, epoch, turn_id, scan_from
            )
        except Exception:
            logger.warning(
                "Could not read back for the input of a page",
                extra={"session_id": session_id},
                exc_info=True,
            )
            return
        if self._generation() != epoch:
            return
        kept = self._found.get(turn_id)
        if (
            input_found is None
            and kept is not None
            and kept.input is not None
            and kept.epoch == epoch
        ):
            return
        self._found.pop(turn_id, None)
        self._found[turn_id] = _Found(
            input_found, scanned_from, read_at, epoch, bounded
        )
        while len(self._found) > _TURNS_KEPT:
            del self._found[next(iter(self._found))]

    async def _scan(
        self,
        pages: HistoryPageSource,
        session_id: str,
        epoch: int,
        turn_id: str,
        first_index: int,
    ) -> tuple[tuple[int, str] | None, int, bool]:
        scanned_from = first_index
        cursor: HistoryCursor | None = HistoryCursor(session_id, epoch, first_index)
        for _ in range(_SCAN_READS):
            if cursor is None:
                break
            page = await pages.read_page(
                session_id,
                cursor,
                epoch=epoch,
                limit=_SCAN_ENTRIES,
                byte_cap=self._byte_cap,
                newer_at=False,
            )
            for entry in page.entries:
                # An entry of another Turn, or of none, is before this Turn.
                if entry.turn_id != turn_id:
                    return None, scanned_from, False
                scanned_from = entry.index
                if shown_input(entry):
                    return (entry.index, entry.id), scanned_from, False
            cursor = page.next_cursor
        return None, scanned_from, cursor is not None
