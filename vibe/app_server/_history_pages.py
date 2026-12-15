"""Where older history is read from, and the cursor that points into it.

The app server reads a Session's older history one page at a time through a
``HistoryPageSource``, which is the Runtime's record. A page is read from a
position, so a read costs the page and not the history above it.

The cursor a client holds is opaque and versioned: base64url of a JSON object
naming a logical position, ``(epoch, entry_index)``, in a Session's history.
Nothing outside this module reads inside a cursor, and a source maps the
logical position to its own (the record's ``offset:N`` page cursors are in
the source that reads the record). A cursor of an unknown version, of another
Session or scope, or of an epoch a rewind ended is stale, and says so
(``StaleHistoryCursor``); a cursor that is not ours at all is the entry ID an
earlier build handed out, which the caller still serves for one release.
"""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass
import json
from typing import TYPE_CHECKING, Any, Literal, Protocol

if TYPE_CHECKING:
    from mistralai_vibe_local_harness.session_api.app_server.session.models import (
        HistoryEntry,
    )

CURSOR_VERSION = 1
HISTORY_SCOPE = "history"

type Direction = Literal["backward", "forward"]


class StaleHistoryCursor(Exception):
    """A cursor of an unknown version, another Session or scope, or an epoch
    that ended.
    """


@dataclass(frozen=True, slots=True)
class HistoryCursor:
    """A logical position in one Session's history.

    ``entry_index`` is the position of an entry; a backward cursor reads the
    entries before it (and it too, with ``include_anchor``).
    """

    session_id: str
    epoch: int
    entry_index: int
    direction: Direction = "backward"
    include_anchor: bool = False
    scope: str = HISTORY_SCOPE


@dataclass(frozen=True, slots=True)
class HistoryPage:
    """A page of Session API entries, newest first, as a source read it."""

    entries: list[HistoryEntry]
    next_cursor: HistoryCursor | None
    """Where the page before this one starts; None on the last page."""
    newer_at: int | None
    """When the entry just after this page was created; None at the end."""


class HistoryPageSource(Protocol):
    """Reads a Session's history a page at a time from a logical position."""

    async def read_page(
        self,
        session_id: str,
        cursor: HistoryCursor | None,
        *,
        epoch: int,
        limit: int,
        byte_cap: int,
        newer_at: bool = True,
    ) -> HistoryPage:
        """The page just before ``cursor`` (the latest page for None): at most
        ``limit`` entries and about ``byte_cap`` bytes of text, and at least
        one entry. The cursors it returns are of ``epoch``. ``newer_at`` says
        whether the page also tells when the entry after it was created.
        """
        ...


def before_cursor(
    session_id: str, epoch: int, entry_index: int, *, include_anchor: bool = False
) -> str:
    """The cursor that reads the history before the entry at ``entry_index``
    (and that entry too, with ``include_anchor``).
    """
    return encode_cursor(
        HistoryCursor(session_id, epoch, entry_index, include_anchor=include_anchor)
    )


def encode_cursor(cursor: HistoryCursor) -> str:
    body = json.dumps(
        {
            "v": CURSOR_VERSION,
            "session_id": cursor.session_id,
            "scope": cursor.scope,
            "epoch": cursor.epoch,
            "entry_index": cursor.entry_index,
            "direction": cursor.direction,
            "include_anchor": cursor.include_anchor,
            "hint": None,
        },
        separators=(",", ":"),
    )
    return base64.urlsafe_b64encode(body.encode()).decode().rstrip("=")


def is_history_cursor(raw: str) -> bool:
    """Whether ``raw`` is one of ours, readable or not, and not an entry ID."""
    return _body(raw) is not None


def resolve_cursor(raw: str, *, session_id: str, epoch: int) -> HistoryCursor | None:
    """``raw``'s position in the Session's history of ``epoch``, or None when
    it is an entry ID, which an earlier build handed out.

    Raises ``StaleHistoryCursor`` for every cursor that points nowhere now: an
    unknown version, another Session or scope, a field of the wrong type, an
    epoch a rewind ended, or a direction the source does not read.
    """
    body = _body(raw)
    if body is None:
        return None
    try:
        version = _integer(body["v"])
        cursor = HistoryCursor(
            session_id=_text(body["session_id"]),
            epoch=_integer(body["epoch"]),
            entry_index=_integer(body["entry_index"]),
            direction=_direction(body["direction"]),
            include_anchor=_flag(body["include_anchor"]),
            scope=_text(body["scope"]),
        )
    except (KeyError, TypeError) as error:
        raise StaleHistoryCursor(raw) from error
    here = (version, cursor.session_id, cursor.scope, cursor.epoch)
    if here != (CURSOR_VERSION, session_id, HISTORY_SCOPE, epoch):
        raise StaleHistoryCursor(raw)
    if cursor.entry_index < 0 or cursor.direction != "backward":
        raise StaleHistoryCursor(raw)
    return cursor


def _text(value: object) -> str:
    if not isinstance(value, str):
        raise TypeError(value)
    return value


def _integer(value: object) -> int:
    if type(value) is not int:
        raise TypeError(value)
    return value


def _flag(value: object) -> bool:
    if type(value) is not bool:
        raise TypeError(value)
    return value


def _direction(value: object) -> Direction:
    if value == "backward":
        return "backward"
    if value == "forward":
        return "forward"
    raise TypeError(value)


def _body(raw: str) -> dict[str, Any] | None:
    try:
        decoded = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
        body = json.loads(decoded)
    except (binascii.Error, ValueError, RecursionError):
        return None
    return body if isinstance(body, dict) and "v" in body else None
