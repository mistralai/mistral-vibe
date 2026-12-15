"""A history page of the record never cuts a tool result from its call."""

from __future__ import annotations

from functools import partial
from types import SimpleNamespace
from typing import Any, cast

from pydantic import TypeAdapter
import pytest

from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    HistoryEntry,
    Page,
)
from vibe.app_server._history_pages import HistoryCursor
from vibe.app_server._session_api_path import (
    WINDOW_MAX_BYTES,
    SessionApiPath,
    _RecordHistoryPages,
    _with_results_of_calls,
    _within_bytes,
)

_ENTRY = TypeAdapter[Any](HistoryEntry)
SESSION = "session-1"


def _entry(index: int, **fields: Any) -> Any:
    return _ENTRY.validate_python({
        "id": f"entry-{index}",
        "index": index,
        "generation_status": "complete",
        "created_at": 1,
        "updated_at": 1,
        **fields,
    })


def _call(index: int, call_id: str, turn: str | None = None) -> Any:
    return _entry(
        index,
        type="tool_call",
        tool_call_id=call_id,
        tool_kind="other",
        name="read",
        turn_id=turn,
    )


def _result(index: int, call_id: str, size: int = 10, turn: str | None = None) -> Any:
    return _entry(
        index, type="tool_result", tool_call_id=call_id, result="r" * size, turn_id=turn
    )


def _message(index: int, size: int = 10, turn: str | None = None) -> Any:
    return _entry(
        index,
        turn_id=turn,
        type="message",
        role="assistant",
        content=[{"type": "text", "text": "m" * size}],
    )


class _Record:
    """The record read backward with ``index:N`` cursors, oldest entry first."""

    def __init__(self, entries: list[Any]) -> None:
        self.entries = entries

    async def page(self, _session_id: str, request: Any) -> Page[Any]:
        if request.direction == "forward":
            start = int(request.cursor.split(":")[1])
            end = start + request.limit
            return Page[Any](
                items=self.entries[start:end],
                next_cursor=f"index:{end}" if end < len(self.entries) else None,
            )
        end = (
            len(self.entries)
            if request.cursor is None
            else int(request.cursor.split(":")[1])
        )
        start = max(0, end - request.limit)
        return Page[Any](
            items=list(reversed(self.entries[start:end])),
            next_cursor=f"index:{start}" if start else None,
        )


async def _pages(
    entries: list[Any], limit: int, byte_cap: int = WINDOW_MAX_BYTES
) -> list[list[int]]:
    """The indexes on each page, newest page first, paging back to the start."""
    record = _Record(entries)
    path = cast(Any, SimpleNamespace(commands=SimpleNamespace(on_target=False)))
    path._history_page = record.page
    path._filled_page = partial(SessionApiPath._filled_page, path)
    source = _RecordHistoryPages(path)
    pages: list[list[int]] = []
    cursor: HistoryCursor | None = None
    for _ in range(10 * len(entries)):
        page = await source.read_page(
            SESSION, cursor, epoch=0, limit=limit, byte_cap=byte_cap, newer_at=False
        )
        assert page.entries
        pages.append(sorted(entry.index for entry in page.entries))
        if page.next_cursor is None:
            return pages
        assert cursor is None or page.next_cursor.entry_index < cursor.entry_index
        cursor = page.next_cursor
    raise AssertionError("paging does not end")


def _each_entry_is_on_a_page(entries: list[Any], pages: list[list[int]]) -> None:
    assert {index for page in pages for index in page} == {e.index for e in entries}


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [1, 2, 3])
async def test_a_page_edge_among_parallel_calls_keeps_each_result_with_its_call(
    limit: int,
) -> None:
    """*Prepare*: A Turn whose two parallel calls are answered by two results.
    *Do*: Page it back a few entries at a time.
    *Assert*: Every entry is on a page, and no result is on a page without its
    call: the page reads on past the limit for the call.
    """
    entries = [
        _message(0),
        _call(1, "a"),
        _call(2, "b"),
        _result(3, "a"),
        _result(4, "b"),
        _message(5),
    ]

    pages = await _pages(entries, limit)

    _each_entry_is_on_a_page(entries, pages)
    for page in pages:
        assert (3 in page) <= (1 in page) and (4 in page) <= (2 in page)


@pytest.mark.asyncio
async def test_a_group_of_results_over_the_byte_cap_is_on_a_page_with_its_calls() -> (
    None
):
    """*Prepare*: Six parallel calls whose results are 100 KB each, so the
    results alone pass the 256 KiB cap.
    *Do*: Page it back two entries at a time.
    *Assert*: Every entry is on a page: a result is not left out because its
    calls are not read yet.
    """
    entries = [_message(0)]
    entries += [_call(1 + k, f"c{k}") for k in range(6)]
    entries += [_result(7 + k, f"c{k}", size=100_000) for k in range(6)]
    entries += [_message(13)]

    pages = await _pages(entries, 2)

    _each_entry_is_on_a_page(entries, pages)


@pytest.mark.asyncio
async def test_a_result_far_from_its_call_is_still_on_a_page() -> None:
    """*Prepare*: A call, forty messages, then its result.
    *Do*: Page it back three entries at a time.
    *Assert*: Every entry is on a page, though the call is further than the
    reads that look for it reach: the result is not on the call's page, so it
    shows nothing, but the paging loses no entry and ends.
    """
    entries = [_message(0), _call(1, "far")]
    entries += [_message(2 + k) for k in range(40)]
    entries += [_result(42, "far"), _message(43)]

    pages = await _pages(entries, 3)

    _each_entry_is_on_a_page(entries, pages)


@pytest.mark.asyncio
async def test_the_second_of_two_results_far_from_their_calls_is_still_on_a_page() -> (
    None
):
    """*Prepare*: Two calls, the first one's result, thirty messages, the
    second one's result.
    *Do*: Page it back two entries at a time.
    *Assert*: Every entry is on a page.
    """
    entries = [_message(0), _call(1, "a"), _call(2, "b"), _result(3, "a")]
    entries += [_message(4 + k) for k in range(30)]
    entries += [_result(34, "b"), _message(35)]

    pages = await _pages(entries, 2)

    _each_entry_is_on_a_page(entries, pages)


@pytest.mark.asyncio
async def test_the_last_page_of_a_page_that_reached_the_start_has_no_older_cursor() -> (
    None
):
    """*Prepare*: Two parallel calls and their results from the first entry.
    *Do*: Page it back one entry at a time.
    *Assert*: The page that reads on to the first call ends the paging: no
    empty page follows it.
    """
    entries = [_call(0, "a"), _call(1, "b"), _result(2, "a"), _result(3, "b")]
    entries += [_message(4)]

    pages = await _pages(entries, 1)

    assert pages[-1] != []
    _each_entry_is_on_a_page(entries, pages)
    assert all(page for page in pages)


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [1, 2, 3])
async def test_a_result_far_from_its_call_does_not_cost_a_near_pair_its_result(
    limit: int,
) -> None:
    """*Prepare*: A call, thirty messages, a second call, then the first
    call's result and the second call's result.
    *Do*: Page it back a few entries at a time.
    *Assert*: The second call's result is on a page with its call, though the
    first call is out of reach.
    """
    entries = [_message(0), _call(1, "far")]
    entries += [_message(2 + k) for k in range(30)]
    entries += [_call(32, "near"), _result(33, "far"), _result(34, "near")]
    entries += [_message(35)]

    pages = await _pages(entries, limit)

    _each_entry_is_on_a_page(entries, pages)
    assert any(34 in page and 32 in page for page in pages)


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [1, 2, 3])
async def test_a_far_lone_result_does_not_strand_the_results_of_a_near_group(
    limit: int,
) -> None:
    """*Prepare*: A call, thirty messages, two parallel calls, then the far
    call's result and the two results.
    *Do*: Page it back a few entries at a time.
    *Assert*: Each near result is on a page with its call, though the far
    call is out of reach.
    """
    entries = [_message(0), _call(1, "far")]
    entries += [_message(2 + k) for k in range(30)]
    entries += [_call(32, "n1"), _call(33, "n2")]
    entries += [_result(34, "far"), _result(35, "n1"), _result(36, "n2")]
    entries += [_message(37)]

    pages = await _pages(entries, limit)

    _each_entry_is_on_a_page(entries, pages)
    assert any(35 in page and 32 in page for page in pages)
    assert any(36 in page and 33 in page for page in pages)


@pytest.mark.asyncio
@pytest.mark.parametrize("window", [1, 2, 3])
async def test_a_window_ends_on_no_result_without_its_call(window: int) -> None:
    """*Prepare*: Three parallel calls and their results.
    *Do*: Read the latest window of ``window`` entries as the window read does.
    *Assert*: Each result the window shows has its call in it, however many
    calls the cut passed (not only the one before the edge).
    """
    entries = [_call(0, "a"), _call(1, "b"), _call(2, "c")]
    entries += [_result(3, "a"), _result(4, "b"), _result(5, "c")]
    path = cast(Any, SimpleNamespace())
    path._history_page = _Record(entries).page
    path._adapter = SimpleNamespace(session_id=SESSION)

    async def learn_nothing(*_: Any) -> None:
        return None

    path._learn_inputs = learn_nothing
    path._public_page = lambda items, has_older: list(items)

    shown = (await SessionApiPath._runtime_history_window(path, window)).history

    held = {cast(Any, entry).index for entry in shown}
    calls_of = {3: 0, 4: 1, 5: 2}
    assert held & calls_of.keys()
    assert all(calls_of[result] in held for result in held & calls_of.keys())


@pytest.mark.asyncio
async def test_a_page_ending_among_parallel_calls_takes_the_results_after_its_edge() -> (
    None
):
    """*Prepare*: Three parallel calls and their results, and a page that ends
    after the first call: a window starts at the second, and holds the first
    call's result.
    *Do*: Complete the page with the results of its calls.
    *Assert*: It holds the first call's result, which is past its edge, and
    not the results of the other calls.
    """
    entries = [_message(0), _call(1, "a"), _call(2, "b"), _call(3, "c")]
    entries += [_result(4, "a"), _result(5, "b"), _result(6, "c")]
    record = _Record(entries)
    page = Page[Any](items=[entries[1], entries[0]], next_cursor=None)

    completed = await _with_results_of_calls(record.page, SESSION, page, "index:2")

    assert sorted(entry.index for entry in completed.items) == [0, 1, 4]


@pytest.mark.asyncio
@pytest.mark.parametrize("calls", [3, 20, 100])
async def test_a_page_ending_after_the_first_of_many_parallel_calls_reaches_its_result(
    calls: int,
) -> None:
    """*Prepare*: A step of ``calls`` parallel calls and their results, and a
    page that ends after the first call, with the position on the first
    result's neighbour: the result is as far as the step is long.
    *Do*: Complete the page with the results of its calls.
    *Assert*: It holds the first call's result, however long the step.
    """
    entries = [_message(0)]
    entries += [_call(1 + k, f"c{k}") for k in range(calls)]
    entries += [_result(1 + calls + k, f"c{k}") for k in range(calls)]
    record = _Record(entries)
    page = Page[Any](items=[entries[1], entries[0]], next_cursor=None)

    completed = await _with_results_of_calls(record.page, SESSION, page, "index:2")

    assert 1 + calls in {entry.index for entry in completed.items}


@pytest.mark.asyncio
async def test_a_page_ending_on_a_result_reads_forward_from_that_result() -> None:
    """*Prepare*: Two parallel calls and a page that holds both, with the
    position on the first result.
    *Do*: Complete the page with the results of its calls.
    *Assert*: It holds both results: the first is at the position itself.
    """
    entries = [_call(0, "a"), _call(1, "b"), _result(2, "a"), _result(3, "b")]
    record = _Record(entries)
    page = Page[Any](items=[entries[1], entries[0]], next_cursor=None)

    completed = await _with_results_of_calls(record.page, SESSION, page, "index:2")

    assert sorted(entry.index for entry in completed.items) == [0, 1, 2, 3]


@pytest.mark.asyncio
async def test_a_result_of_another_turn_does_not_answer_a_call_that_got_none() -> None:
    """*Prepare*: A call of one Turn that never got a result, and later a
    result with the same call ID in the next Turn.
    *Do*: Complete the page that holds the first call.
    *Assert*: The later Turn's result is not taken for it.
    """
    entries = [
        _call(0, "x", turn="turn-1"),
        _message(1),
        _result(2, "x", turn="turn-2"),
    ]
    record = _Record(entries)
    page = Page[Any](items=[entries[0]], next_cursor=None)

    completed = await _with_results_of_calls(record.page, SESSION, page, "index:1")

    assert [entry.index for entry in completed.items] == [0]


@pytest.mark.asyncio
async def test_a_call_that_got_no_result_costs_one_read_once_its_turn_has_ended() -> (
    None
):
    """*Prepare*: A call that never got a result, followed by the next Turn.
    *Do*: Complete the page that holds the call.
    *Assert*: One forward read: the Turn after it cannot hold its result.
    """
    entries = [_call(0, "x", turn="turn-1")]
    entries += [_message(1 + k, turn="turn-2") for k in range(2000)]
    record = _Record(entries)
    forward_reads = 0

    async def counting(session_id: str, request: Any) -> Page[Any]:
        nonlocal forward_reads
        forward_reads += request.direction == "forward"
        return await record.page(session_id, request)

    page = Page[Any](items=[entries[0]], next_cursor=None)

    await _with_results_of_calls(counting, SESSION, page, "index:1")

    assert forward_reads == 1


@pytest.mark.asyncio
async def test_the_call_a_window_starts_inside_of_is_completed_on_the_page() -> None:
    """*Prepare*: A question call and its result, and a window that starts on
    the later entry the call shows (the cursor anchors on the call): the page
    holds the call whole.
    *Do*: Complete the page.
    *Assert*: It takes the result: without it the call shows nothing on the
    page, and its first entry is on neither side.
    """
    entries = [_message(0), _call(1, "q"), _result(2, "q")]
    record = _Record(entries)
    page = Page[Any](items=[entries[1], entries[0]], next_cursor=None)

    completed = await _with_results_of_calls(record.page, SESSION, page, "index:2")

    assert sorted(entry.index for entry in completed.items) == [0, 1, 2]


def test_a_page_whose_results_wait_for_calls_is_cut_after_the_first_entry_that_shows() -> (
    None
):
    """*Prepare*: A page, newest first, of a message, a result whose call the
    page lacks that is over the byte budget, and an older message.
    *Do*: Cut it to the budget, keeping the result.
    *Assert*: The page ends at the result: nothing before it fills the budget
    with a whole call, so it is the first cut that shows an entry, and the
    older message is left to the next page.
    """
    page = Page[Any](
        items=[_message(2), _result(1, "c", size=300_000), _message(0)],
        next_cursor="index:0",
    )

    cut = _within_bytes(page, 200_000, "index:0", keep_lone_results=True)

    assert sorted(entry.index for entry in cut.items) == [1, 2]
    assert cut.next_cursor == "index:0"
