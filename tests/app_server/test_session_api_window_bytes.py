"""How a byte-cut history window measures and trims entries."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

from pydantic import TypeAdapter
import pytest

from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    HistoryEntry,
    Page,
)
from vibe.app_server._session_api_path import (
    WINDOW_MAX_BYTES,
    SessionApiPath,
    _lone_results,
    _text_bytes,
    _text_size,
    _within_bytes,
)

_ENTRY = TypeAdapter[Any](HistoryEntry)


def _entry(index: int, **fields: Any) -> Any:
    return _ENTRY.validate_python({
        "id": f"entry-{index}",
        "index": index,
        "generation_status": "complete",
        "created_at": 1,
        "updated_at": 1,
        **fields,
    })


def _call(index: int, call_id: str) -> Any:
    return _entry(
        index, type="tool_call", tool_call_id=call_id, tool_kind="other", name="read"
    )


def _result(index: int, call_id: str, size: int = 10) -> Any:
    return _entry(index, type="tool_result", tool_call_id=call_id, result="r" * size)


def _message(index: int, size: int = 10) -> Any:
    return _entry(
        index,
        type="message",
        role="assistant",
        content=[{"type": "text", "text": "m" * size}],
    )


def _page(*items: Any, next_cursor: str | None = None) -> Page[Any]:
    newest_first = sorted(items, key=lambda entry: entry.index, reverse=True)
    return Page[Any](items=newest_first, next_cursor=next_cursor)


def test_an_unknown_entry_type_is_measured_by_the_fields_it_came_with() -> None:
    """*Prepare*: An entry of a type newer than the SDK with a 1 MB field.
    *Do*: Measure it.
    *Assert*: Its unknown fields count, not only the known ones.
    """
    entry = _entry(1, type="future_kind", payload="p" * 1_000_000)

    assert _text_size(entry) >= 1_000_000


def test_non_ascii_text_and_mapping_keys_count_their_utf8_bytes() -> None:
    """*Prepare*: A CJK text and a result of many small mappings.
    *Do*: Measure each.
    *Assert*: The text counts its UTF-8 bytes, the mappings their keys too.
    """
    text = "漢" * 100_000
    rows = [{"name": "x", "value": "y"} for _ in range(10_000)]

    assert _text_size(text) == len(text.encode())
    assert _text_size(rows) >= 10_000 * len("namexvaluey")


def test_a_result_matches_only_a_call_before_it() -> None:
    """*Prepare*: Two calls sharing an ID, each followed by its result, and a
    result whose call came after it.
    *Do*: List the results without a call before them.
    *Assert*: Only the result that precedes its call is lone.
    """
    items = [
        _call(1, "same"),
        _result(2, "same"),
        _result(3, "late"),
        _call(4, "late"),
        _call(5, "same"),
        _result(6, "same"),
    ]

    assert [entry.index for entry in _lone_results(items)] == [3]


def test_a_trim_keeps_the_calls_of_the_results_it_keeps() -> None:
    """*Prepare*: A page whose newest entries are two large parallel results,
    then their calls, then an older message.
    *Do*: Trim it to a budget the first result alone reaches.
    *Assert*: Both calls stay with their results; the older message goes and
    the page says older entries exist.
    """
    page = _page(
        _message(1),
        _call(2, "a"),
        _call(3, "b"),
        _result(4, "a", size=1000),
        _result(5, "b", size=1000),
    )

    trimmed = _within_bytes(page, 500, "cursor")

    assert sorted(entry.index for entry in trimmed.items) == [2, 3, 4, 5]
    assert trimmed.next_cursor == "cursor"


def test_a_trim_leaves_out_results_whose_calls_are_missing() -> None:
    """*Prepare*: A page of a large result whose call is not in it, between
    messages.
    *Do*: Trim it to a budget the result alone would reach.
    *Assert*: The result, which shows nothing without its call, is left out
    rather than spending the budget; the messages stay.
    """
    page = _page(
        _message(1),
        _message(2),
        _result(3, "missing", size=5000),
        _message(4, size=1000),
        _message(5),
        next_cursor="cursor",
    )

    trimmed = _within_bytes(page, 1500, "cursor")

    assert sorted(entry.index for entry in trimmed.items) == [1, 2, 4, 5]
    assert trimmed.next_cursor == "cursor"


def test_a_trim_keeps_the_result_of_a_call_whose_id_was_used_before() -> None:
    """*Prepare*: A page that starts with the result of a call that is not in
    it, then a call reusing that ID with its own result.
    *Do*: Trim it to a budget the results reach.
    *Assert*: Only the result without a call is left out; the reused call
    keeps its result.
    """
    page = _page(
        _message(1),
        _result(2, "same", size=1000),
        _call(3, "same"),
        _result(4, "same", size=1000),
    )

    trimmed = _within_bytes(page, 500, "cursor")

    assert sorted(entry.index for entry in trimmed.items) == [3, 4]


def test_a_page_of_lone_results_only_is_kept_as_read() -> None:
    """*Prepare*: A page holding only results whose calls are older.
    *Do*: Trim it.
    *Assert*: It is not emptied: with nothing else to show it stays as read.
    """
    page = _page(_result(4, "a", size=1000), _result(5, "b", size=1000))

    trimmed = _within_bytes(page, 500, "cursor")

    assert sorted(entry.index for entry in trimmed.items) == [4, 5]


def test_a_page_without_an_older_cursor_is_kept_whole() -> None:
    """*Prepare*: A page over the budget that holds the whole history.
    *Do*: Trim it without a cursor saying older entries exist.
    *Assert*: It is kept whole, so its oldest entries are not lost.
    """
    page = _page(_message(1, size=1000), _message(2, size=1000))

    assert _within_bytes(page, 500, None) is page


class _Pager:
    """Pages ``entries`` (oldest first) backward with ``offset`` cursors, the
    way the Session API's ``history/list`` does, and counts the reads.
    """

    def __init__(self, entries: list[Any]) -> None:
        self.entries = entries
        self.reads: list[int] = []

    def page(self, limit: int, cursor: str | None) -> Page[Any]:
        self.reads.append(limit)
        end = len(self.entries) if cursor is None else int(cursor)
        start = max(0, end - limit)
        return Page[Any](
            items=list(reversed(self.entries[start:end])),
            next_cursor=str(start) if start else None,
        )


async def _window(entries: list[Any], limit: int = 500) -> tuple[Page[Any], _Pager]:
    pager = _Pager(entries)
    path = cast(Any, SimpleNamespace())

    async def history_page(_session_id: str, request: Any) -> Page[Any]:
        return pager.page(request.limit, request.cursor)

    path._history_page = history_page
    first = pager.page(min(limit, 8), None)
    page = await SessionApiPath._filled_page(
        path, "session", first, limit, WINDOW_MAX_BYTES
    )
    return page, pager


def _parallel(count: int, size: int, *, answered: bool) -> list[Any]:
    entries = [_message(0)]
    entries += [_call(1 + k, f"c{k}") for k in range(count)]
    entries += [_result(1 + count + k, f"c{k}", size) for k in range(count)]
    if answered:
        entries.append(_message(1 + 2 * count))
    return entries


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("count", "size", "answered"),
    [(8, 80 * 1024, False), (8, 80 * 1024, True), (6, 100 * 1024, False)],
    ids=["8x80KiB-running", "8x80KiB-answered", "6x100KiB-running"],
)
async def test_a_window_of_large_parallel_results_shows_them_with_their_calls(
    count: int, size: int, answered: bool
) -> None:
    """*Prepare*: Parallel tool calls streamed before their large results,
    together over twice the byte budget, with or without a final answer.
    *Do*: Read the newest window.
    *Assert*: Its results come with their calls, so it shows tool entries,
    not only the answer or nothing; it says older entries exist.
    """
    page, _ = await _window(_parallel(count, size, answered=answered))

    calls = {e.tool_call_id for e in page.items if e.type == "tool_call"}
    results = {e.tool_call_id for e in page.items if e.type == "tool_result"}
    assert results
    assert results <= calls
    assert page.next_cursor is not None


@pytest.mark.asyncio
async def test_a_result_without_its_call_costs_a_bounded_number_of_reads() -> None:
    """*Prepare*: A large result whose call is not in the history, after a
    thousand short messages.
    *Do*: Read the newest window.
    *Assert*: The search for its call stops after a few reads, and the
    result, which shows nothing without it, is left out of the window.
    """
    entries = [_message(i, size=150) for i in range(1000)]
    entries += [_result(1000, "nocall", 300 * 1024), _message(1001)]

    page, pager = await _window(entries)

    assert len(pager.reads) <= 6
    assert all(entry.type != "tool_result" for entry in page.items)
    assert page.next_cursor is not None


@pytest.mark.asyncio
async def test_a_result_left_out_without_its_call_does_not_shorten_the_window() -> None:
    """*Prepare*: A large result whose call is not in the history, after a
    thousand messages that together hold more than the byte budget.
    *Do*: Read the newest window.
    *Assert*: The result is left out, and the window still reaches the byte
    budget with the messages before it, in a bounded number of reads.
    """
    entries = [_message(i, size=400) for i in range(1000)]
    entries += [_result(1000, "nocall", 300 * 1024), _message(1001)]

    page, pager = await _window(entries, limit=2000)

    assert all(entry.type != "tool_result" for entry in page.items)
    assert _text_bytes(page.items) >= WINDOW_MAX_BYTES
    assert len(pager.reads) <= 8


@pytest.mark.asyncio
async def test_results_left_out_at_many_boundaries_cost_a_bounded_number_of_reads() -> (
    None
):
    """*Prepare*: Three thousand messages with a large result, whose call is
    not in the history, every twenty entries.
    *Do*: Read the newest window.
    *Assert*: The results are left out, the window reaches the byte budget,
    and the reads stay few: each read is sized from the entries kept, not from
    the results left out.
    """
    entries: list[Any] = []
    for index in range(3000):
        if index % 20 == 19:
            entries.append(_result(index, f"nocall-{index}", 300 * 1024))
        else:
            entries.append(_message(index, size=400))

    page, pager = await _window(entries, limit=5000)

    assert all(entry.type != "tool_result" for entry in page.items)
    assert _text_bytes(page.items) >= WINDOW_MAX_BYTES
    assert len(pager.reads) <= 10


@pytest.mark.asyncio
@pytest.mark.parametrize("budgeted", [True, False])
async def test_a_whole_history_with_a_lone_result_does_not_say_older_entries_exist(
    budgeted: bool,
) -> None:
    """*Prepare*: A short history that starts with a result whose call is
    missing, read back from its newest entries.
    *Do*: Read it whole, with and without a byte budget.
    *Assert*: The result is left out and the page says nothing older exists:
    the read reached the start of the history.
    """
    entries = [_result(0, "nocall")] + [_message(i) for i in range(1, 20)]
    pager = _Pager(entries)
    path = cast(Any, SimpleNamespace())

    async def history_page(_session_id: str, request: Any) -> Page[Any]:
        return pager.page(request.limit, request.cursor)

    path._history_page = history_page

    page = await SessionApiPath._filled_page(
        path,
        "session",
        pager.page(8, None),
        500,
        WINDOW_MAX_BYTES if budgeted else None,
        drop_lone_results=True,
    )

    assert all(entry.type != "tool_result" for entry in page.items)
    assert len(page.items) == 19
    assert page.next_cursor is None


@pytest.mark.asyncio
async def test_a_read_back_of_the_held_window_leaves_out_results_without_calls() -> (
    None
):
    """*Prepare*: Messages around a large result whose call is older than the
    window, which the byte trim left out.
    *Do*: Read the same number of entries back without a byte budget, as the
    child-history upgrade does.
    *Assert*: The result, which the window left out, is not loaded again.
    """
    entries = [_call(0, "old")]
    entries += [_message(1 + i) for i in range(5)]
    entries += [_result(6, "old", 300 * 1024), _message(7)]
    pager = _Pager(entries)
    path = cast(Any, SimpleNamespace())

    async def history_page(_session_id: str, request: Any) -> Page[Any]:
        return pager.page(request.limit, request.cursor)

    path._history_page = history_page

    page = await SessionApiPath._filled_page(
        path, "session", pager.page(2, None), 4, drop_lone_results=True
    )

    assert all(entry.type != "tool_result" for entry in page.items)
    assert page.next_cursor is not None
