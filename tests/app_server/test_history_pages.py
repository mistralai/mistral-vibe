"""The cursor a client holds for older history: opaque, versioned, and bound to a Session."""

from __future__ import annotations

import base64
import json

import pytest

from vibe.app_server._history_pages import (
    HistoryCursor,
    StaleHistoryCursor,
    before_cursor,
    encode_cursor,
    is_history_cursor,
    resolve_cursor,
)


def _tamper(raw: str, **fields: object) -> str:
    body = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
    body.update(fields)
    return base64.urlsafe_b64encode(json.dumps(body).encode()).decode().rstrip("=")


def test_a_cursor_comes_back_as_the_position_it_was_made_from() -> None:
    """*Prepare*: A cursor before the entry at index 7 of a Session's epoch 2.
    *Do*: Encode and decode it.
    *Assert*: It is the same position, and an opaque URL-safe string.
    """
    raw = before_cursor("session-1", 2, 7)

    assert resolve_cursor(raw, session_id="session-1", epoch=2) == HistoryCursor(
        "session-1", 2, 7
    )
    assert is_history_cursor(raw)
    assert raw.isascii()
    assert all(char.isalnum() or char in "-_" for char in raw)
    assert encode_cursor(HistoryCursor("session-1", 2, 7)) == raw


@pytest.mark.parametrize(
    "entry_id",
    [
        "assistant-5f2c",
        "user-turn-0a1b2c-3",
        "e807",
        "hc1:record:offset:3",
        "abcd",
        base64.urlsafe_b64encode(b"[" * 100_000).decode(),
    ],
)
def test_an_entry_id_is_not_a_cursor(entry_id: str) -> None:
    """*Prepare*: The ID of an entry, which an earlier build handed out as a cursor.
    *Do*: Decode it.
    *Assert*: It is not ours: the caller serves it as before.
    """
    assert resolve_cursor(entry_id, session_id="session-1", epoch=0) is None
    assert not is_history_cursor(entry_id)


@pytest.mark.parametrize(
    "fields",
    [
        {"v": 2},
        {"v": 0},
        {"session_id": "another"},
        {"scope": "turns"},
        {"entry_index": -1},
        {"entry_index": "seven"},
        {"epoch": 1},
        {"epoch": 0.5},
        {"epoch": True},
        {"v": True},
        {"include_anchor": "false"},
        {"direction": "sideways"},
        {"direction": "forward"},
    ],
)
def test_a_cursor_that_does_not_fit_the_session_is_stale(
    fields: dict[str, object],
) -> None:
    """*Prepare*: A cursor changed in one field: version, Session, scope, or an
    index that is no position.
    *Do*: Decode it for the Session.
    *Assert*: It is refused as stale, never read as another position.
    """
    raw = _tamper(before_cursor("session-1", 0, 7), **fields)

    with pytest.raises(StaleHistoryCursor):
        resolve_cursor(raw, session_id="session-1", epoch=0)
