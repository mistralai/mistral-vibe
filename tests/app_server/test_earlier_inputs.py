"""A window or a page that starts inside a Turn finds the user message it answers."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import pytest

from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    HistoryEntry,
    MessageHistoryEntry,
    TextContentBlock,
)
from vibe.app_server._earlier_inputs import EarlierInputs
from vibe.app_server._history_pages import HistoryCursor, HistoryPage

SESSION = "session-1"


def _entry(index: int, kind: str, turn: str | None = "turn-1") -> HistoryEntry:
    base: dict[str, Any] = {
        "id": f"{kind}-{index}",
        "index": index,
        "turn_id": turn,
        "generation_status": "complete",
        "created_at": index,
        "updated_at": index,
    }
    if kind == "user":
        return MessageHistoryEntry(
            **base, role="user", content=[TextContentBlock(text="question")]
        )
    if kind == "hidden":
        return MessageHistoryEntry(
            **base,
            role="user",
            content=[TextContentBlock(text="prompt", meta={"vibe.injected": True})],
        )
    return MessageHistoryEntry(
        **base, role="assistant", content=[TextContentBlock(text="think")]
    )


class _Pages:
    """A history read newest first, one page of ``limit`` entries at a time."""

    def __init__(self, entries: Sequence[HistoryEntry]) -> None:
        self.entries = list(entries)
        self.reads = 0
        self.failing = False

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
        self.reads += 1
        if self.failing:
            raise RuntimeError("the Runtime failed")
        assert cursor is not None
        older = [e for e in self.entries if e.index < cursor.entry_index]
        page = sorted(older, key=lambda e: e.index, reverse=True)[:limit]
        more = len(older) > len(page)
        return HistoryPage(
            entries=page,
            next_cursor=HistoryCursor(session_id, epoch, page[-1].index)
            if more
            else None,
            newer_at=None,
        )


@pytest.mark.asyncio
async def test_the_last_user_message_before_the_page_wins_and_serves_the_pages_after_it() -> (
    None
):
    """*Prepare*: A Turn of a question at 0, thinking, a steer at 3, thinking.
    *Do*: Learn for a read that starts at 5, then for one that starts at 4.
    *Assert*: Both have the steer, and the second read nothing.
    """
    history = [
        _entry(0, "user"),
        _entry(1, "think"),
        _entry(2, "think"),
        _entry(3, "user"),
        _entry(4, "think"),
        _entry(5, "think"),
    ]
    pages = _Pages(history)
    inputs = EarlierInputs(lambda: 0, byte_cap=1000)

    await inputs.learn(pages, SESSION, history[5:])
    reads = pages.reads
    await inputs.learn(pages, SESSION, history[4:])

    assert inputs.get("turn-1", 5) == (3, "user-3")
    assert inputs.get("turn-1", 4) == (3, "user-3")
    assert inputs.get("turn-1", 3) is None
    assert pages.reads == reads


@pytest.mark.asyncio
async def test_a_turn_without_a_shown_user_message_is_read_once() -> None:
    """*Prepare*: A Turn that Vibe's hidden prompt started.
    *Do*: Learn for two reads inside it.
    *Assert*: No input is found, and the second read costs nothing.
    """
    history = [_entry(0, "hidden"), _entry(1, "think"), _entry(2, "think")]
    pages = _Pages(history)
    inputs = EarlierInputs(lambda: 0, byte_cap=1000)

    await inputs.learn(pages, SESSION, history[2:])
    reads = pages.reads
    await inputs.learn(pages, SESSION, history[1:])

    assert inputs.get("turn-1", 2) is None
    assert pages.reads == reads


@pytest.mark.asyncio
async def test_a_turn_longer_than_the_bound_is_not_read_to_its_start() -> None:
    """*Prepare*: A Turn of 1,000 entries whose user message is at its start.
    *Do*: Learn for a read at its end.
    *Assert*: The scan stops after eight reads of a hundred entries, and the
        entries name no input.
    """
    history = [_entry(0, "user"), *(_entry(i, "think") for i in range(1, 1000))]
    pages = _Pages(history)
    inputs = EarlierInputs(lambda: 0, byte_cap=1000)

    await inputs.learn(pages, SESSION, history[999:])

    assert pages.reads == 8
    assert inputs.get("turn-1", 999) is None


@pytest.mark.asyncio
async def test_a_read_closer_to_the_message_than_a_bounded_scan_finds_it() -> None:
    """*Prepare*: A Turn of 1,000 entries whose user message is at its start,
    and a bounded scan from its end that did not reach it.
    *Do*: Learn for a read that starts at index 250, inside what was scanned.
    *Assert*: Its scan reaches the message, which the first one could not.
    """
    history = [_entry(0, "user"), *(_entry(i, "think") for i in range(1, 1000))]
    pages = _Pages(history)
    inputs = EarlierInputs(lambda: 0, byte_cap=1000)
    await inputs.learn(pages, SESSION, history[999:])

    await inputs.learn(pages, SESSION, history[250:251])

    assert inputs.get("turn-1", 250) == (0, "user-0")


@pytest.mark.asyncio
async def test_a_miss_does_not_drop_the_input_an_earlier_read_found() -> None:
    """*Prepare*: A Turn that opens with a hidden prompt, then a user message at
    index 5, and a read at index 15 that found it.
    *Do*: Learn for a read that starts at index 3, before the user message.
    *Assert*: That read has no input, and the reads after the message still do.
    """
    history = [
        _entry(0, "hidden"),
        *(_entry(i, "think") for i in range(1, 5)),
        _entry(5, "user"),
        *(_entry(i, "think") for i in range(6, 21)),
    ]
    pages = _Pages(history)
    inputs = EarlierInputs(lambda: 0, byte_cap=1000)
    await inputs.learn(pages, SESSION, history[15:16])

    await inputs.learn(pages, SESSION, history[3:4])

    assert inputs.get("turn-1", 3) is None
    assert inputs.get("turn-1", 12) == (5, "user-5")


@pytest.mark.asyncio
async def test_a_miss_after_a_rewind_replaces_what_an_earlier_epoch_found() -> None:
    """*Prepare*: A Turn whose input an earlier read found, and a rewind that
    moved the epoch.
    *Do*: Learn for a read of the same Turn that misses.
    *Assert*: The miss is kept, so a later read of that Turn does not scan again.
    """
    history = [
        _entry(0, "hidden"),
        *(_entry(i, "think") for i in range(1, 5)),
        _entry(5, "user"),
        *(_entry(i, "think") for i in range(6, 21)),
    ]
    pages = _Pages(history)
    epoch = [0]
    inputs = EarlierInputs(lambda: epoch[0], byte_cap=1000)
    await inputs.learn(pages, SESSION, history[15:16])
    epoch[0] = 1
    await inputs.learn(pages, SESSION, history[3:4])
    reads = pages.reads

    await inputs.learn(pages, SESSION, history[3:4])

    assert pages.reads == reads


@pytest.mark.asyncio
async def test_pages_back_through_a_long_turn_read_each_entry_once() -> None:
    """*Prepare*: A Turn of 3,000 entries whose user message is at its start,
    read back a page of 200 entries at a time from its end.
    *Do*: Learn for each page's first entry.
    *Assert*: The record is read about once per hundred entries of the Turn,
        not eight reads for every page, and the message is found when the
        pages reach it.
    """
    history = [_entry(0, "user"), *(_entry(i, "think") for i in range(1, 3000))]
    pages = _Pages(history)
    inputs = EarlierInputs(lambda: 0, byte_cap=1000)

    for start in range(2999, 0, -200):
        await inputs.learn(pages, SESSION, history[start : start + 1])

    assert pages.reads <= 31
    assert inputs.get("turn-1", 2999) == (0, "user-0")
    assert inputs.get("turn-1", 199) == (0, "user-0")


@pytest.mark.asyncio
async def test_a_bounded_miss_is_not_resumed_by_a_read_above_its_span() -> None:
    """*Prepare*: A Turn of 3,000 entries with user messages at 0 and 2500, and
    a bounded miss for a read at 2000.
    *Do*: Learn for a read at 2999.
    *Assert*: It finds the message at 2500: a read above the span the miss
    covers starts its own scan, not at the miss's lowest entry.
    """
    history = [_entry(0, "user"), *(_entry(i, "think") for i in range(1, 3000))]
    history[2500] = _entry(2500, "user")
    pages = _Pages(history)
    inputs = EarlierInputs(lambda: 0, byte_cap=1000)
    await inputs.learn(pages, SESSION, history[2000:2001])

    await inputs.learn(pages, SESSION, history[2999:3000])

    assert inputs.get("turn-1", 2999) == (2500, "user-2500")


@pytest.mark.asyncio
async def test_a_bounded_miss_is_not_resumed_by_a_read_below_its_span() -> None:
    """*Prepare*: A Turn of 3,000 entries with user messages at 950 and 1100, and
    a bounded miss for a read at 2000, which scanned down to about 1200.
    *Do*: Learn for a read at 1000.
    *Assert*: Its input is the message at 950: the entries the miss scanned are
    after that read, so the message at 1100 does not answer it.
    """
    history = [_entry(0, "user"), *(_entry(i, "think") for i in range(1, 3000))]
    history[1100] = _entry(1100, "user")
    history[950] = _entry(950, "user")
    pages = _Pages(history)
    inputs = EarlierInputs(lambda: 0, byte_cap=1000)
    await inputs.learn(pages, SESSION, history[2000:2001])

    await inputs.learn(pages, SESSION, history[1000:1001])

    assert inputs.get("turn-1", 1000) == (950, "user-950")


@pytest.mark.asyncio
async def test_a_bounded_miss_of_an_earlier_epoch_is_not_resumed() -> None:
    """*Prepare*: A bounded miss for a read at 2000, then a rewind that put a
    user message at 1500 (a new epoch).
    *Do*: Learn for a read at 1800.
    *Assert*: Its input is the new message: the old miss is not resumed.
    """
    history = [_entry(0, "user"), *(_entry(i, "think") for i in range(1, 3000))]
    pages = _Pages(history)
    epoch = [0]
    inputs = EarlierInputs(lambda: epoch[0], byte_cap=1000)
    await inputs.learn(pages, SESSION, history[2000:2001])
    epoch[0] = 1
    pages.entries[1500] = _entry(1500, "user")

    await inputs.learn(pages, SESSION, history[1800:1801])

    assert inputs.get("turn-1", 1800) == (1500, "user-1500")


@pytest.mark.asyncio
@pytest.mark.parametrize(("first", "before"), [("turn-0", "turn-0"), ("turn-1", None)])
async def test_the_scan_stops_where_the_turn_starts(
    first: str, before: str | None
) -> None:
    """*Prepare*: A Turn started by a hidden prompt, after an entry that is of
    another Turn, or of none (a rewind's checkpoint) with an entry of this
    Turn's own ID before it.
    *Do*: Learn for a read inside the Turn.
    *Assert*: No input is found: the scan does not go on past an entry of
    another Turn or of none into the entries before it.
    """
    history = [
        _entry(0, "user", first),
        _entry(1, "think", before),
        _entry(2, "hidden"),
        _entry(3, "think"),
        _entry(4, "think"),
    ]
    pages = _Pages(history)
    inputs = EarlierInputs(lambda: 0, byte_cap=1000)

    await inputs.learn(pages, SESSION, history[4:])

    assert inputs.get("turn-1", 4) is None


@pytest.mark.asyncio
async def test_a_failed_read_leaves_the_input_unknown_and_is_tried_again() -> None:
    """*Prepare*: A Runtime that fails the read back from a page.
    *Do*: Learn, then learn again once it works.
    *Assert*: The failure is not raised; the second learn finds the input.
    """
    history = [_entry(0, "user"), _entry(1, "think"), _entry(2, "think")]
    pages = _Pages(history)
    inputs = EarlierInputs(lambda: 0, byte_cap=1000)

    pages.failing = True
    await inputs.learn(pages, SESSION, history[2:])
    unknown = inputs.get("turn-1", 2)
    pages.failing = False
    await inputs.learn(pages, SESSION, history[2:])

    assert unknown is None
    assert inputs.get("turn-1", 2) == (0, "user-0")


@pytest.mark.asyncio
async def test_what_a_rewind_made_stale_is_not_served_or_kept() -> None:
    """*Prepare*: An input found in epoch 0, and a rewind during a scan.
    *Do*: Ask after the epoch changed; learn while the epoch changes.
    *Assert*: The first is unknown; the second is not kept.
    """
    history = [_entry(0, "user"), _entry(1, "think"), _entry(2, "think")]
    epoch = [0]
    inputs = EarlierInputs(lambda: epoch[0], byte_cap=1000)
    await inputs.learn(_Pages(history), SESSION, history[2:])

    epoch[0] = 1
    stale = inputs.get("turn-1", 2)

    class _Rewinding(_Pages):
        async def read_page(self, *args: Any, **kwargs: Any) -> HistoryPage:
            epoch[0] += 1
            return await super().read_page(*args, **kwargs)

    await inputs.learn(_Rewinding(history), SESSION, history[2:])
    epoch[0] = 2

    assert stale is None
    assert inputs.get("turn-1", 2) is None


@pytest.mark.asyncio
async def test_a_user_message_on_the_third_page_back_is_found() -> None:
    """*Prepare*: A Turn of 250 entries whose user message is at its start.
    *Do*: Learn for a read at its end.
    *Assert*: The scan goes on page by page to the message: three reads.
    """
    history = [_entry(0, "user"), *(_entry(i, "think") for i in range(1, 250))]
    pages = _Pages(history)
    inputs = EarlierInputs(lambda: 0, byte_cap=1000)

    await inputs.learn(pages, SESSION, history[249:])

    assert pages.reads == 3
    assert inputs.get("turn-1", 249) == (0, "user-0")
