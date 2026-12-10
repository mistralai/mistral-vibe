"""What a closed read of a target Session reads and reports when its raw page shows little."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from vibe.app_server import _target_runtime_session as target_session

RAW_TOTAL = 40


class _Model:
    def __init__(self, **fields: Any) -> None:
        self.__dict__.update(fields)

    def model_copy(self, *, update: dict[str, Any]) -> _Model:
        return _Model(**{**self.__dict__, **update})


class _State:
    """A state whose public entries are the held raw ones but the ``hidden`` newest, oldest first."""

    def __init__(self, hidden: int) -> None:
        self.hidden = hidden
        self.history: list[Any] = []

    def reset(self, read: Any, _extensions: object) -> None:
        shown = sorted(
            (age for age in read.state.history.items if age >= self.hidden),
            reverse=True,
        )
        self.history = [
            _Model(id=f"entry-{age}", model_dump=lambda **_: {}) for age in shown
        ]

    def runtime_state(self) -> Any:
        return _Model(history=_Model(cursor=_Model(before=None)))


class _Transport:
    """Raw entries aged 0 (newest) to ``RAW_TOTAL - 1``, paged newest first.

    The order of a page's items is irrelevant: ``_State.reset`` sorts them.
    """

    def __init__(self, *, older_pages: str = "normal") -> None:
        self.reads: list[int] = []
        self.older: list[tuple[int, int]] = []
        self._older_pages = older_pages

    def _page(self, start: int, limit: int) -> _Model:
        end = start + limit
        items = [age for age in range(start, end) if age < RAW_TOTAL]
        return _Model(items=items, next_cursor=str(end) if end < RAW_TOTAL else None)

    async def read_with_extensions(self, params: Any) -> tuple[Any, None]:
        self.reads.append(params.history.limit)
        page = self._page(0, params.history.limit)
        return _Model(state=_Model(history=page)), None

    async def request(self, _method: str, params: Any, _response: object) -> Any:
        cursor = params.page.cursor
        self.older.append((int(cursor), params.page.limit))
        if self._older_pages == "empty":
            return _Model(page=_Model(items=[], next_cursor=cursor))
        if self._older_pages == "repeating":
            return _Model(page=_Model(items=[0], next_cursor=cursor))
        return _Model(page=self._page(int(cursor), params.page.limit))


async def _read(
    monkeypatch: pytest.MonkeyPatch, transport: _Transport, limit: int, hidden: int
) -> tuple[str | None, int]:
    monkeypatch.setattr(
        target_session, "ApiSessionState", lambda *_a, **_k: _State(hidden)
    )
    monkeypatch.setattr(
        target_session, "SessionSnapshot", lambda **kwargs: _Model(**kwargs)
    )
    snapshot = await target_session.read_snapshot(
        transport,  # type: ignore[arg-type]
        "session",
        Path("/"),
        limit,
    )
    history = snapshot.state.history
    return history.cursor.before, len(history.entries)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("limit", "hidden", "before", "shown", "older"),
    [
        (11, 0, "entry-10", 11, []),
        (11, 5, "entry-10", 6, []),
        (100, 0, None, 40, []),
        (11, 11, "entry-21", 11, [(11, 22)]),
        (15, 15, "entry-29", 15, [(15, 30)]),
        (11, 35, None, 5, [(11, 22), (33, 44)]),
        (1, 0, "entry-0", 1, []),
        (2, 0, "entry-1", 2, []),
        (0, 40, None, 0, []),
    ],
    ids=[
        "a full page with older raw entries beyond it",
        "raw entries show nothing: the page shows fewer entries than asked",
        "the whole history",
        "no entry shown: the walk shows more entries than asked, older raw ones remain",
        "no entry shown: the walk reaches the start and shows more entries than asked",
        "no entry shown for long: each older page is twice as long",
        "a window of one entry",
        "a window of two entries, as a probe asks for a window of one",
        "no history asked for: nothing read on",
    ],
)
async def test_a_read_says_older_entries_exist_from_the_oldest_entry_it_returns(
    monkeypatch: pytest.MonkeyPatch,
    limit: int,
    hidden: int,
    before: str | None,
    shown: int,
    older: list[tuple[int, int]],
) -> None:
    """*Prepare*: A Session of forty raw entries, of which the ``hidden``
    newest show nothing publicly.
    *Do*: Read its last ``limit`` entries, with no probe entry.
    *Assert*: The read takes ``limit`` raw entries and reads on only when
    nothing is shown. It returns at most ``limit`` of the newest entries shown
    and, whenever older ones may exist (more were shown than returned, or older
    raw ones remain), marks it with the oldest entry returned; a whole history
    has no mark. A caller that probes one entry more gets its own mark from it.
    """
    # Prepare
    transport = _Transport()

    # Do
    cursor, count = await _read(monkeypatch, transport, limit, hidden)

    # Assert
    assert transport.reads == [max(limit, 1)]
    assert transport.older == older
    assert (cursor, count) == (before, shown)


@pytest.mark.asyncio
@pytest.mark.parametrize("older_pages", ["empty", "repeating"])
async def test_a_read_stops_when_older_pages_bring_nothing_new(
    monkeypatch: pytest.MonkeyPatch, older_pages: str
) -> None:
    """*Prepare*: A runtime whose older pages are empty, or repeat the cursor
    they were asked from, so no entry ever shows.
    *Do*: Read the last eleven entries, none of the newest ones shown.
    *Assert*: The read asks once and stops, with no marker to give.
    """
    # Prepare
    transport = _Transport(older_pages=older_pages)

    # Do
    cursor, count = await _read(monkeypatch, transport, 11, 11)

    # Assert
    assert transport.older == [(11, 22)]
    assert (cursor, count) == (None, 0)
