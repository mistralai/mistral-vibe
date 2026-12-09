"""The transcript rows the app server authored, kept beside a target Session.

The app server writes some rows of a Session's transcript itself: a ``!``
command's block, the worktree a Session started in, a loop it created. It hands
each to the runtime's ``record_host_effect``; a context message sent between
Turns (a queued message from another Session, a dropped reply's notice) goes
to its ``inject_context``. The local runtime keeps both in its own history.
The target runtime has no place for them, so for a target
Session the app server keeps them in the Session folder (``host-effects.jsonl``,
through ``SessionDataStore``) and joins them to the history it serves, as it
does its goal notices (``with_app_server_entries``): live, after a reopen, and
in every history page.

A row is kept as the runtime's raw history entry, the one the local runtime
stores, and shown as the client entry its projection gives.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence, Set
from pathlib import Path

from pydantic import JsonValue

from vibe.app_server._goal_notice_store import kept_after_rewind
from vibe.app_server._session_data_store import SessionDataStore
from vibe.app_server._unified_history_projection import project_raw_history_entry
from vibe.app_server.models import PublicEffectEntry, PublicMessageEntry
from vibe.observability.logging import logger

__all__ = ["HostEffectRows", "HostRow", "kept_by_fork", "read_stored_host_effects"]

type HostRow = PublicEffectEntry | PublicMessageEntry
"""A kept row as clients see it: an effect, or a context message."""

type _Raw = dict[str, JsonValue]
type _Keep = Callable[[str | None, int], bool]
"""Whether a row of this turn, recorded at this time, stays."""


def read_stored_host_effects(
    session_dir: Path, display_roots: Sequence[Path] = ()
) -> tuple[HostRow, ...]:
    """The kept rows of a Session no adapter has open. Reads the file."""
    raw = SessionDataStore(session_dir).read_host_effects()
    return tuple(entry for _, entry in _projected(raw, display_roots, session_dir))


class HostEffectRows:
    """The rows of one Session, in the order they were recorded.

    ``persistent`` says whether the Session's folder may be written: rows
    recorded before the Session is saved are written when it is (``persist``).
    """

    def __init__(
        self,
        store: SessionDataStore,
        *,
        persistent: Callable[[], bool],
        display_roots: Callable[[], Sequence[Path]],
    ) -> None:
        self._store = store
        self._persistent = persistent
        self._display_roots = display_roots
        self._rows: list[tuple[_Raw, HostRow]] = []
        self._unwritten: list[_Raw] = []
        self._lock = asyncio.Lock()

    @property
    def entries(self) -> tuple[HostRow, ...]:
        return tuple(entry for _, entry in self._rows)

    async def restore(self) -> None:
        """Load the kept rows; a line this build cannot read only loses its row."""
        raw = await asyncio.to_thread(self._store.read_host_effects)
        if not raw:
            return
        rows = _projected(raw, self._display_roots(), self._store.session_dir)
        async with self._lock:
            self._rows = rows

    async def record(self, raw: _Raw) -> HostRow | None:
        """Keep one row; it comes back as clients see it.

        A row recorded again under the same ID replaces it in place, as the
        file reads it back. None when it is not an entry this build can show.
        """
        projected = _projected([raw], self._display_roots(), self._store.session_dir)
        if not projected:
            return None
        row = projected[0]
        async with self._lock:
            at = next(
                (i for i, kept in enumerate(self._rows) if kept[1].id == row[1].id),
                None,
            )
            if at is None:
                self._rows.append(row)
            else:
                self._rows[at] = row
            if self._persistent():
                await self._store.append_host_effects([raw])
            else:
                self._unwritten.append(raw)
        return row[1]

    async def keep_before(
        self, cut_at: int, *, kept_turns: Set[str], removed_turns: Set[str]
    ) -> None:
        """Drop the rows a rewind removed, as the runtime cuts its history."""
        await self._keep(
            lambda turn_id, created_at: kept_after_rewind(
                turn_id,
                created_at,
                cut_at,
                kept_turns=kept_turns,
                removed_turns=removed_turns,
                before=True,
            )
        )

    async def keep_from(
        self, cut_at: int, *, kept_turns: Set[str], removed_turns: Set[str]
    ) -> None:
        """Drop the rows a summary up to a message replaced."""
        await self._keep(
            lambda turn_id, created_at: kept_after_rewind(
                turn_id,
                created_at,
                cut_at,
                kept_turns=kept_turns,
                removed_turns=removed_turns,
                before=False,
            )
        )

    async def persist(self) -> None:
        """Write the rows recorded before the Session was saved."""
        async with self._lock:
            if self._unwritten and self._persistent():
                await self._store.append_host_effects(self._unwritten)
                self._unwritten = []

    async def _keep(self, keep: _Keep) -> None:
        async with self._lock:
            self._rows = [
                row for row in self._rows if keep(row[1].turn_id, row[1].created_at)
            ]
            self._unwritten = [raw for raw in self._unwritten if _keeps(keep, raw)]
            if self._persistent():
                # On the file as written, so the rows this build cannot read
                # stay unless the rewind cuts them.
                await self._store.keep_host_effects(lambda raw: _keeps(keep, raw))


def kept_by_fork(
    kept_turns: Set[str], cut_at: int
) -> Callable[[Mapping[str, JsonValue]], bool]:
    """Whether a row stays in a fork that copies ``kept_turns``: a row of a
    Turn only with its Turn, a row of none if recorded before ``cut_at``,
    when the last of them ended. The target's fork drops the context waiting
    for a next Turn, so the fork does not show it either.
    """

    def keep(turn_id: str | None, created_at: int) -> bool:
        if turn_id is not None:
            return turn_id in kept_turns
        return created_at < cut_at

    return lambda raw: _keeps(keep, raw)


def _keeps(keep: _Keep, raw: Mapping[str, JsonValue]) -> bool:
    turn_id = raw.get("turnId")
    created_at = raw.get("createdAt")
    if not isinstance(created_at, int):
        # Nothing places it: it stays.
        return True
    return keep(turn_id if isinstance(turn_id, str) else None, created_at)


def _projected(
    raw: Sequence[_Raw], display_roots: Sequence[Path], session_dir: Path
) -> list[tuple[_Raw, HostRow]]:
    rows: list[tuple[_Raw, HostRow]] = []
    for value in raw:
        try:
            projected = project_raw_history_entry(value, display_roots)
        except Exception:
            logger.warning(
                "Skipping host effect row %s of %s, which this build cannot show",
                value.get("id"),
                session_dir,
                exc_info=True,
            )
            continue
        rows.extend(
            (value, entry)
            for entry in projected
            if isinstance(entry, PublicEffectEntry | PublicMessageEntry)
        )
    return rows
