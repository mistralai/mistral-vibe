"""Older history is read page by page from a cursor, whatever the history's size."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable
import inspect
import json
import os
from typing import Any

import httpx
from mistralai.vibe.harness.app_server.session import local_record
import pytest
import respx

from tests.app_server.backend_contract.conftest import (
    connect_backend_contract_client,
    stop_session,
    until_idle,
)
from vibe.app_server import _unified_harness_backend_adapter as adapter_module
from vibe.app_server._earlier_inputs import EarlierInputs
from vibe.app_server._history_pages import before_cursor, is_history_cursor
from vibe.app_server._session_api_path import (
    WINDOW_MAX_BYTES,
    SessionApiPath,
    _RecordHistoryPages,
    _text_size,
)
from vibe.app_server._unified_harness_backend_adapter import (
    UnifiedHarnessBackendAdapter,
)
from vibe.app_server.client import AppServerClient
from vibe.app_server.models import (
    PublicEffectEntry,
    PublicMessageEntry,
    TextContentBlock,
)
from vibe.app_server.protocol import (
    AppServerResponseError,
    ClientCapabilities,
    PageRequest,
    ProtocolErrorCode,
    SessionHistoryListParams,
    SessionHistoryListResponse,
    SessionOptions,
    SessionReadParams,
    SessionReadResponse,
    SessionResumeParams,
    SessionResumeResponse,
    SessionRewindParams,
    SessionRewindResponse,
    SessionStartParams,
    SessionStartResponse,
    TurnStartParams,
)

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.timeout(60),
    pytest.mark.one_path,
    pytest.mark.usefixtures("backend_contract_persistent_config"),
]

_ANSWER = "a" * 40_000
_TURNS = 20


def _texts(entries: list[Any]) -> list[str]:
    return [
        block.text
        for entry in entries
        if isinstance(entry, PublicMessageEntry)
        for block in entry.content
        if isinstance(block, TextContentBlock)
    ]


async def _page(
    client: AppServerClient,
    session_id: str,
    cursor: str,
    limit: int = 500,
    turn_id: str | None = None,
) -> SessionHistoryListResponse:
    return SessionHistoryListResponse.model_validate(
        await client.request(
            "session/history/list",
            SessionHistoryListParams(
                session_id=session_id,
                turn_id=turn_id,
                page=PageRequest(limit=limit, cursor=cursor),
            ),
        )
    )


def _changed(raw: str, **fields: object) -> str:
    body = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
    body.update(fields)
    return base64.urlsafe_b64encode(json.dumps(body).encode()).decode().rstrip("=")


async def _refusal(request: Any) -> dict[str, Any]:
    with pytest.raises(AppServerResponseError) as refused:
        await request
    error = refused.value.error
    assert error.code == ProtocolErrorCode.STALE_CURSOR
    assert isinstance(error.data, dict)
    assert error.data["reason"] == "cursor_stale"
    return error.data


async def _client(process_services: Any) -> AppServerClient:
    return await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )


@pytest.fixture(params=[True, False], ids=["target", "local"])
def target(request: pytest.FixtureRequest) -> bool:
    return bool(request.param)


@pytest.fixture
def session_of_big_answers(
    monkeypatch: pytest.MonkeyPatch,
    process_services: Any,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    target: bool,
) -> Callable[[], Any]:
    """A Session of twenty Turns whose answers are 40 KB each, open on a client,
    and the read of its newest window.
    """

    async def start() -> tuple[AppServerClient, str, Any]:
        if target:
            monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", "true")
        client = await _client(process_services)
        target_model.mock(
            side_effect=lambda _request: backend_contract_mistral_response(_ANSWER)
        )
        started = SessionStartResponse.model_validate(
            await client.request("session/start", SessionStartParams())
        )
        session_id = started.state.session.id
        for turn in range(_TURNS):
            await client.request(
                "turn/start",
                TurnStartParams(
                    session_id=session_id,
                    message=[TextContentBlock(text=f"question {turn}")],
                    client_user_message_id=f"user-{turn}",
                ),
            )
            await until_idle(client, session_id)
        window = SessionReadResponse.model_validate(
            await client.request(
                "session/read", SessionReadParams(session_id=session_id)
            )
        ).state
        return client, session_id, window

    return start


async def test_older_history_is_read_page_by_page_from_the_cursor(
    session_of_big_answers: Callable[[], Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A Session of twenty Turns whose answers are 40 KB each, and
    a read of its newest window; every read of the record is counted.
    *Do*: Page backwards from the window's cursor to the start.
    *Assert*: The cursor is ours; no page holds more than the byte cap and one
    entry; each page costs a few reads, the last as many as the first; the pages
    with the window are all 24 messages, once each, in order, and the ones an
    entry-ID cursor (the old way) brings.
    """
    client, session_id, window = await session_of_big_answers()
    reads = 0
    read_page = SessionApiPath._history_page

    async def counting(self: SessionApiPath, *args: Any, **kwargs: Any) -> Any:
        nonlocal reads
        reads += 1
        return await read_page(self, *args, **kwargs)

    monkeypatch.setattr(SessionApiPath, "_history_page", counting)
    try:
        cursor = window.history_before_cursor
        assert cursor is not None
        assert is_history_cursor(cursor)
        older: list[Any] = []
        cost: list[int] = []
        while cursor is not None:
            before = reads
            page = await _page(client, session_id, cursor)
            cost.append(reads - before)
            assert page.items
            assert (
                sum(_text_size(entry) for entry in page.items)
                < WINDOW_MAX_BYTES + len(_ANSWER) * 2
            )
            older = [*page.items, *older]
            cursor = page.next_cursor

        assert len(cost) >= 2
        assert max(cost) <= 6
        assert cost[-1] <= cost[0] + 1
        assert _texts([*older, *(window.history or [])]) == [
            text for turn in range(_TURNS) for text in (f"question {turn}", _ANSWER)
        ]
        old_way = []
        entry_id = (window.history or [])[0].id
        while True:
            page = await _page(client, session_id, entry_id)
            old_way = [*page.items, *old_way]
            if page.next_cursor is None:
                break
            entry_id = page.next_cursor
        assert [entry.id for entry in old_way] == [entry.id for entry in older]
    finally:
        await client.close()


async def test_an_entry_id_the_window_holds_reads_from_its_position(
    session_of_big_answers: Callable[[], Any],
) -> None:
    """*Prepare*: A Session whose window leaves older history out, and the ID of
    the window's first entry, as an earlier build's client sends it.
    *Do*: Page with that ID and with the window's cursor.
    *Assert*: Both are the same page: the app server holds that entry, so it
    reads from its position instead of scanning the history.
    """
    client, session_id, window = await session_of_big_answers()
    try:
        assert window.history_before_cursor is not None
        first = (window.history or [])[0]

        by_id = await _page(client, session_id, first.id)
        by_cursor = await _page(client, session_id, window.history_before_cursor)

        assert [entry.id for entry in by_id.items] == [
            entry.id for entry in by_cursor.items
        ]
        assert by_id.next_cursor is not None and is_history_cursor(by_id.next_cursor)
    finally:
        await client.close()


async def test_an_entry_id_is_served_as_before_unless_the_window_holds_it(
    session_of_big_answers: Callable[[], Any],
) -> None:
    """*Prepare*: A Session whose window leaves older history out.
    *Do*: Page with the ID of the oldest entry of the page before the window
    (the window does not hold it), and with the ID of the window's first entry
    for one Turn and for a forward read.
    *Assert*: The first is the page the cursor of that page's start gives; the
    others are not refused: an ID is served by the earlier path whatever the
    request asks, only a position cursor is refused for them.
    """
    client, session_id, window = await session_of_big_answers()
    try:
        assert window.history_before_cursor is not None
        page = await _page(client, session_id, window.history_before_cursor)
        assert page.next_cursor is not None
        first = (window.history or [])[0]

        by_id = await _page(client, session_id, page.items[0].id)
        by_cursor = await _page(client, session_id, page.next_cursor)
        for_a_turn = await _page(client, session_id, first.id, turn_id=first.turn_id)
        forwards = SessionHistoryListResponse.model_validate(
            await client.request(
                "session/history/list",
                SessionHistoryListParams(
                    session_id=session_id,
                    page=PageRequest(limit=500, cursor=first.id, direction="forward"),
                ),
            )
        )

        assert [entry.id for entry in by_id.items] == [
            entry.id for entry in by_cursor.items
        ]
        assert all(entry.turn_id == first.turn_id for entry in for_a_turn.items)
        assert forwards.items
    finally:
        await client.close()


async def test_a_cursor_that_does_not_fit_is_stale_and_names_a_way_back(
    session_of_big_answers: Callable[[], Any],
) -> None:
    """*Prepare*: A Session and a cursor of its window changed in one field:
    version, Session, scope, epoch or direction.
    *Do*: Page with each.
    *Assert*: The refusal is ``stale_cursor`` with the reason and an anchor
    cursor, and the anchor reads the latest history again, from its newest
    entry.
    """
    client, session_id, window = await session_of_big_answers()
    try:
        raw = window.history_before_cursor
        assert raw is not None
        for fields in (
            {"v": 2},
            {"session_id": "another-session"},
            {"scope": "turns"},
            {"epoch": 0},
            {"direction": "forward"},
        ):
            data = await _refusal(_page(client, session_id, _changed(raw, **fields)))
            anchor = data["anchorCursor"]
            assert isinstance(anchor, str)
            anchored = (await _page(client, session_id, anchor)).items
            assert _texts(anchored)
            assert anchored[-1].id == window.history[-1].id
    finally:
        await client.close()


async def test_a_cursor_does_not_read_by_turn_or_forwards(
    session_of_big_answers: Callable[[], Any],
) -> None:
    """*Prepare*: A Session's window cursor.
    *Do*: Page with it filtered by a Turn.
    *Assert*: It is refused as invalid parameters, not served as another page.
    """
    client, session_id, window = await session_of_big_answers()
    try:
        assert window.history_before_cursor is not None
        with pytest.raises(AppServerResponseError) as refused:
            await _page(
                client, session_id, window.history_before_cursor, turn_id="turn-x"
            )

        assert refused.value.error.code == ProtocolErrorCode.INVALID_PARAMS
    finally:
        await client.close()


async def test_a_cursor_of_a_session_that_is_not_open_is_stale_without_an_anchor(
    session_of_big_answers: Callable[[], Any], process_services: Any
) -> None:
    """*Prepare*: A window cursor, and the Session stopped.
    *Do*: Page with the cursor.
    *Assert*: It is stale, with no anchor, since a Session that is not open has
    no cursor reads.
    """
    client, session_id, window = await session_of_big_answers()
    try:
        assert window.history_before_cursor is not None
        await stop_session(client, session_id)
        other = await _client(process_services)

        data = await _refusal(_page(other, session_id, window.history_before_cursor))

        assert data["anchorCursor"] is None
        await other.close()
    finally:
        await client.close()


async def test_a_cursor_of_an_earlier_attach_is_stale(
    session_of_big_answers: Callable[[], Any], process_services: Any
) -> None:
    """*Prepare*: A window cursor, the Session stopped and resumed.
    *Do*: Page with the cursor of before.
    *Assert*: It is stale, with an anchor of this attach that pages.
    """
    client, session_id, window = await session_of_big_answers()
    try:
        assert window.history_before_cursor is not None
        await stop_session(client, session_id)
        other = await _client(process_services)
        await other.request(
            "session/resume", SessionResumeParams(session_id=session_id)
        )

        data = await _refusal(_page(other, session_id, window.history_before_cursor))

        assert _texts((await _page(other, session_id, data["anchorCursor"])).items)
        await other.close()
    finally:
        await client.close()


async def test_a_page_read_while_a_rewind_lands_is_not_served(
    session_of_big_answers: Callable[[], Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A window cursor, and a rewind that lands while a page is read.
    *Do*: Page with the cursor.
    *Assert*: The page, which may hold removed history, is refused as stale
    instead of served with a cursor of the new history.
    """
    client, session_id, window = await session_of_big_answers()
    read_page = _RecordHistoryPages.read_page
    rewinds = 0

    async def rewinding(self: _RecordHistoryPages, *args: Any, **kwargs: Any) -> Any:
        nonlocal rewinds
        page = await read_page(self, *args, **kwargs)
        if kwargs.get("limit") != 1 and not rewinds:
            rewinds += 1
            self._path._adapter._history_reset()
        return page

    monkeypatch.setattr(_RecordHistoryPages, "read_page", rewinding)
    try:
        assert window.history_before_cursor is not None
        data = await _refusal(_page(client, session_id, window.history_before_cursor))

        assert isinstance(data["anchorCursor"], str)
    finally:
        await client.close()


async def test_a_cursor_made_while_a_rewind_runs_is_stale_once_it_lands(
    session_of_big_answers: Callable[[], Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: An in-place rewind, and a cursor made in the middle of it:
    after it starts and before it cuts the history, so with indexes of the
    history the cut removes.
    *Do*: Page with that cursor once the rewind has landed.
    *Assert*: It is stale, not read as a position in the shorter history.
    """
    client, session_id, window = await session_of_big_answers()
    flush_events = UnifiedHarnessBackendAdapter.flush_events
    made: list[str] = []

    async def flushing(self: UnifiedHarnessBackendAdapter) -> None:
        if not made:
            made.append(before_cursor(self.session_id, self.history_generation, 3))
        await flush_events(self)

    try:
        question = next(
            entry
            for entry in reversed(window.history or [])
            if isinstance(entry, PublicMessageEntry)
            and entry.role == "user"
            and _texts([entry])[0].startswith("question")
        )
        monkeypatch.setattr(UnifiedHarnessBackendAdapter, "flush_events", flushing)
        await client.request(
            "session/rewind",
            SessionRewindParams(
                session_id=session_id, entry_id=question.id, inplace=True
            ),
        )
        monkeypatch.undo()

        await _refusal(_page(client, session_id, made[0]))
    finally:
        await client.close()


def _removed_by_a_rewind(window: Any) -> tuple[Any, str]:
    """The last question of a window, and an entry after it: an entry the
    rewind to that question removes.
    """
    entries = list(window.history or [])
    question = next(
        entry
        for entry in reversed(entries)
        if isinstance(entry, PublicMessageEntry)
        and entry.role == "user"
        and _texts([entry])[0].startswith("question")
    )
    return question, entries[-1].id


async def test_a_cursor_made_from_a_read_taken_before_a_rewind_is_stale(
    session_of_big_answers: Callable[[], Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A `session/read` that has read the history and is held back
    until an in-place rewind has landed, so that its cursor is made after the
    cut from positions of the history the cut removed.
    *Do*: Release the read, and page with the cursor it answers.
    *Assert*: The cursor is stale, not read as a position in the shorter
    history.
    """
    client, session_id, window = await session_of_big_answers()
    question, _ = _removed_by_a_rewind(window)
    read_page = SessionApiPath._read_page
    reading = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def held_back(self: SessionApiPath, *args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        result = await read_page(self, *args, **kwargs)
        if calls == 1:
            reading.set()
            await release.wait()
        return result

    try:
        monkeypatch.setattr(SessionApiPath, "_read_page", held_back)
        read_task = asyncio.create_task(
            client.request("session/read", SessionReadParams(session_id=session_id))
        )
        await asyncio.wait_for(reading.wait(), 10)
        await client.request(
            "session/rewind",
            SessionRewindParams(
                session_id=session_id, entry_id=question.id, inplace=True
            ),
        )
        release.set()
        read = SessionReadResponse.model_validate(await read_task)

        assert read.state.history_before_cursor is not None
        await _refusal(_page(client, session_id, read.state.history_before_cursor))
    finally:
        release.set()
        await client.close()


async def test_a_cursor_from_before_a_rewind_is_refused_while_the_rewind_runs(
    session_of_big_answers: Callable[[], Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A cursor of the window, and an in-place rewind that has begun
    and not yet cut the history.
    *Do*: Page with the cursor while the rewind runs.
    *Assert*: It is refused as stale: from the moment a rewind begins, a cursor
    from before it names positions of a history about to be cut.
    """
    client, session_id, window = await session_of_big_answers()
    question, _ = _removed_by_a_rewind(window)
    before = window.history_before_cursor
    assert before is not None
    flush_events = UnifiedHarnessBackendAdapter.flush_events
    during: list[Any] = []

    async def flushing(self: UnifiedHarnessBackendAdapter) -> None:
        if not during:
            try:
                during.append(await _page(client, session_id, before))
            except AppServerResponseError as error:
                during.append(error.error.code)
        await flush_events(self)

    try:
        monkeypatch.setattr(UnifiedHarnessBackendAdapter, "flush_events", flushing)
        await client.request(
            "session/rewind",
            SessionRewindParams(
                session_id=session_id, entry_id=question.id, inplace=True
            ),
        )
        monkeypatch.setattr(UnifiedHarnessBackendAdapter, "flush_events", flush_events)

        assert during == [ProtocolErrorCode.STALE_CURSOR]
    finally:
        await client.close()


@pytest.mark.parametrize("cut_applied", [False, True], ids=["before-cut", "after-cut"])
async def test_a_rewind_that_fails_leaves_the_entry_ids_of_the_window_served_again(
    session_of_big_answers: Callable[[], Any],
    monkeypatch: pytest.MonkeyPatch,
    cut_applied: bool,
) -> None:
    """*Prepare*: An in-place rewind that fails, before it cuts the history or
    after the Runtime applied the cut (the reply lost), so that its start has
    moved the history generation.
    *Do*: Page with the ID of an entry the window holds that no rewind removed,
    as an earlier build's client does.
    *Assert*: The state the app server holds is read again, in the new
    generation: the page is served once it is, and the cursor of a read pages.
    """
    client, session_id, window = await session_of_big_answers()
    question, _ = _removed_by_a_rewind(window)
    turns_around = adapter_module._turns_around
    harness_call = adapter_module.harness_call

    def failing(*_: Any) -> Any:
        raise RuntimeError("the rewind cannot plan its cut")

    async def reply_lost(operation: Any, **kwargs: Any) -> Any:
        result = await harness_call(operation, **kwargs)
        if getattr(operation, "__name__", "") == "cut":
            raise RuntimeError("the reply is lost after the cut")
        return result

    try:
        if cut_applied:
            monkeypatch.setattr(adapter_module, "harness_call", reply_lost)
        else:
            monkeypatch.setattr(adapter_module, "_turns_around", failing)
        with pytest.raises(AppServerResponseError):
            await client.request(
                "session/rewind",
                SessionRewindParams(
                    session_id=session_id, entry_id=question.id, inplace=True
                ),
            )
        monkeypatch.setattr(adapter_module, "_turns_around", turns_around)
        monkeypatch.setattr(adapter_module, "harness_call", harness_call)

        assert window.history
        kept = window.history[0].id
        page = None
        for _ in range(100):
            try:
                page = await _page(client, session_id, kept)
                break
            except AppServerResponseError:
                await asyncio.sleep(0.1)
        assert page is not None and page.items
        read = SessionReadResponse.model_validate(
            await client.request(
                "session/read", SessionReadParams(session_id=session_id)
            )
        )
        assert read.state.history_before_cursor is not None
        assert (await _page(client, session_id, read.state.history_before_cursor)).items
    finally:
        await client.close()


async def test_only_a_target_session_reads_back_for_the_input_of_a_page(
    session_of_big_answers: Callable[[], Any],
    monkeypatch: pytest.MonkeyPatch,
    target: bool,
) -> None:
    """*Prepare*: A Session whose pages start inside a Turn.
    *Do*: Read its window and page back once.
    *Assert*: A target Session reads back for the input the page answers; a
    local one, whose entries carry it, reads nothing for it.
    """
    scan = EarlierInputs._scan
    scans = 0

    async def counting(self: EarlierInputs, *args: Any) -> Any:
        nonlocal scans
        scans += 1
        return await scan(self, *args)

    monkeypatch.setattr(EarlierInputs, "_scan", counting)
    client, session_id, window = await session_of_big_answers()
    try:
        assert window.history_before_cursor is not None
        await _page(client, session_id, window.history_before_cursor)

        assert (scans > 0) is target
    finally:
        await client.close()


@pytest.mark.parametrize(
    ("calls", "limit", "first"), [(2, 2, 2), (3, 2, 3), (4, 1, 2), (5, 3, 4), (4, 2, 5)]
)
async def test_a_page_edge_among_parallel_tool_calls_loses_no_call_or_result(
    monkeypatch: pytest.MonkeyPatch,
    process_services: Any,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    tmp_path: Any,
    target: bool,
    calls: int,
    limit: int,
    first: int,
) -> None:
    """*Prepare*: An open Session whose one Turn read some small files in
    parallel, then answered.
    *Do*: Read its window of a few entries and page back what it left out, a few
    entries at a time, so that a page edge falls among the calls.
    *Assert*: Every call is shown once, with its result, on some page: the
    entries are the ones one read gives. The local runtime counts a call with
    its result as one entry, so its legs hold without the extension; the target
    runtime's legs fail without it.
    """
    if target:
        monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", "true")
    tool_calls = []
    for index in range(calls):
        path = tmp_path / f"small{index}.txt"
        path.write_text(f"line {index}\n")
        tool_calls.append({
            "id": f"read{index}",
            "index": index,
            "function": {
                "name": "read_file",
                "arguments": json.dumps({"path": str(path)}),
            },
        })
    responses = iter([
        backend_contract_mistral_response("", tool_calls=tool_calls),
        backend_contract_mistral_response("read them all"),
    ])
    target_model.mock(side_effect=lambda _request: next(responses))
    client = await _client(process_services)
    try:
        started = SessionStartResponse.model_validate(
            await client.request("session/start", SessionStartParams())
        )
        session_id = started.state.session.id
        await client.request(
            "turn/start",
            TurnStartParams(
                session_id=session_id, message=[TextContentBlock(text="read them")]
            ),
        )
        await until_idle(client, session_id)

        def read(window: int) -> Any:
            return client.request(
                "session/read",
                SessionReadParams(
                    session_id=session_id, history=PageRequest(limit=window)
                ),
            )

        window = SessionReadResponse.model_validate(await read(first)).state
        whole = SessionReadResponse.model_validate(await read(500)).state
        older: list[Any] = []
        cursor = window.history_before_cursor
        while cursor is not None:
            page = await _page(client, session_id, cursor, limit)
            older = [*page.items, *older]
            cursor = page.next_cursor
    finally:
        await client.close()

    paged = [*older, *(window.history or [])]
    ids = [entry.id for entry in paged]
    assert len(ids) == len(set(ids))
    assert paged == (whole.history or [])
    assert len([e for e in paged if isinstance(e, PublicEffectEntry)]) == calls


@pytest.mark.parametrize("via", ["read", "resume"])
async def test_the_window_and_the_first_page_leave_no_hole_among_parallel_steps(
    monkeypatch: pytest.MonkeyPatch,
    process_services: Any,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    tmp_path: Any,
    target: bool,
    via: str,
) -> None:
    """*Prepare*: A Session of Turns that each read one to four small files in
    parallel, then answered.
    *Do*: For each limit from 1 to 60, read the window of that many entries and
    the first page of that many entries before it.
    *Assert*: The page and the window are the newest entries one whole read
    gives, whatever the limit: no entry of a parallel step is lost at the edge
    between them.
    """
    if target:
        monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", "true")
    turns = 14
    script: list[httpx.Response] = []
    for turn in range(turns):
        tool_calls = []
        for index in range(20 if turn == 5 else 1 + turn % 4):
            path = tmp_path / f"small{turn}-{index}.txt"
            path.write_text(f"line {turn} {index}\n")
            tool_calls.append({
                "id": f"read{turn}x{index}",
                "index": index,
                "function": {
                    "name": "read_file",
                    "arguments": json.dumps({"path": str(path)}),
                },
            })
        script.append(backend_contract_mistral_response("", tool_calls=tool_calls))
        script.append(backend_contract_mistral_response(f"turn {turn} done"))
    responses = iter(script)
    target_model.mock(side_effect=lambda _request: next(responses))
    client = await _client(process_services)
    holes: list[int] = []
    try:
        started = SessionStartResponse.model_validate(
            await client.request("session/start", SessionStartParams())
        )
        session_id = started.state.session.id
        for turn in range(turns):
            await client.request(
                "turn/start",
                TurnStartParams(
                    session_id=session_id,
                    message=[TextContentBlock(text=f"turn {turn}")],
                ),
            )
            await until_idle(client, session_id)

        async def read(limit: int) -> Any:
            return SessionReadResponse.model_validate(
                await client.request(
                    "session/read",
                    SessionReadParams(
                        session_id=session_id, history=PageRequest(limit=limit)
                    ),
                )
            ).state

        async def resume(limit: int) -> Any:
            return SessionResumeResponse.model_validate(
                await client.request(
                    "session/resume",
                    SessionResumeParams(session_id=session_id, history_limit=limit),
                )
            ).state

        whole = [entry.id for entry in (await read(500)).history or []]
        for limit in range(1, 61):
            window = await (read(limit) if via == "read" else resume(limit))
            assert window.history_before_cursor is not None
            page = await _page(client, session_id, window.history_before_cursor, limit)
            got = [entry.id for entry in [*page.items, *(window.history or [])]]
            if got != whole[len(whole) - len(got) :]:
                holes.append(limit)
    finally:
        await client.close()

    assert holes == []


@pytest.mark.both_paths
async def test_a_cursor_of_ours_is_stale_on_the_direct_path_too(
    process_services: Any, target: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A local Session, opened with the Session API switch off or on,
    and a position cursor of ours.
    *Do*: List its history from that cursor.
    *Assert*: It is refused as stale on either path, not read as an entry ID
        that no history holds, which would widen the read to the whole history.
    """
    if target:
        pytest.skip("the direct path is the local runtime's")
    client = await _client(process_services)
    try:
        started = SessionStartResponse.model_validate(
            await client.request("session/start", SessionStartParams())
        )
        session_id = started.state.session.id

        await _refusal(_page(client, session_id, before_cursor(session_id, 0, 3)))
    finally:
        await client.close()


async def test_a_cursor_from_before_a_rewind_is_stale_and_the_anchor_pages_on(
    session_of_big_answers: Callable[[], Any],
) -> None:
    """*Prepare*: A Session of twenty Turns, a cursor read from its window, and
    an in-place rewind to the window's last question.
    *Do*: Page with the cursor from before the rewind.
    *Assert*: It is stale, with an anchor that pages the rewound history; the
    rewind's own state carries a cursor that works.
    """
    client, session_id, window = await session_of_big_answers()
    try:
        before = window.history_before_cursor
        assert before is not None
        question = next(
            entry
            for entry in reversed(window.history or [])
            if isinstance(entry, PublicMessageEntry)
            and entry.role == "user"
            and _texts([entry])[0].startswith("question")
        )
        rewound = SessionRewindResponse.model_validate(
            await client.request(
                "session/rewind",
                SessionRewindParams(
                    session_id=session_id, entry_id=question.id, inplace=True
                ),
            )
        ).state

        data = await _refusal(_page(client, session_id, before))

        assert (await _page(client, session_id, data["anchorCursor"])).items
        fresh = rewound.history_before_cursor
        if fresh is not None:
            assert (await _page(client, session_id, fresh)).items
    finally:
        await client.close()


# Whether the installed target harness reads a history cursor as an entry position. The probe goes
# away once the locked harness release has the fix.
_TARGET_PAGES_BY_POSITION = (
    "position" in inspect.signature(local_record._build_page).parameters
)


@pytest.fixture(
    params=[
        pytest.param(
            True,
            id="target",
            marks=[
                pytest.mark.target_tail_reads,
                pytest.mark.skipif(
                    not _TARGET_PAGES_BY_POSITION
                    and not os.environ.get("VIBE_REQUIRE_TARGET_TAIL_READS"),
                    reason="the installed harness reads a history cursor as a row offset",
                ),
            ],
        ),
        pytest.param(
            False,
            id="local",
            marks=pytest.mark.xfail(
                strict=True,
                reason="the local runtime reads a position cursor as a row offset until #104014 lands",
            ),
        ),
    ]
)
def target_across_a_gap(request: pytest.FixtureRequest) -> bool:
    return bool(request.param)


@pytest.mark.parametrize("limit", [1, 2, 3])
async def test_older_history_pages_across_the_gap_a_rewind_left(
    monkeypatch: pytest.MonkeyPatch,
    process_services: Any,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    target_across_a_gap: bool,
    limit: int,
) -> None:
    """*Prepare*: Two turns, a rewind of the second, and a third turn, so that the
    positions of the entries have a gap.
    *Do*: Read the newest `limit` entries, then older ones from the cursors the
    app server gives, until the history ends.
    *Assert*: The pages walk the whole history once, in order, and no cursor
    comes twice.
    """
    if target_across_a_gap:
        monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", "true")
    client = await _client(process_services)
    target_model.mock(
        side_effect=lambda _request: backend_contract_mistral_response("answer")
    )
    try:
        started = SessionStartResponse.model_validate(
            await client.request("session/start", SessionStartParams())
        )
        session_id = started.state.session.id
        for turn in range(2):
            await client.request(
                "turn/start",
                TurnStartParams(
                    session_id=session_id,
                    message=[TextContentBlock(text=f"question {turn}")],
                    client_user_message_id=f"user-{turn}",
                ),
            )
            await until_idle(client, session_id)
        window = SessionReadResponse.model_validate(
            await client.request(
                "session/read", SessionReadParams(session_id=session_id)
            )
        ).state
        second = next(
            entry
            for entry in (window.history or [])
            if isinstance(entry, PublicMessageEntry)
            and entry.role == "user"
            and _texts([entry])[0] == "question 1"
        )
        await client.request(
            "session/rewind",
            SessionRewindParams(
                session_id=session_id, entry_id=second.id, inplace=True
            ),
        )
        await client.request(
            "turn/start",
            TurnStartParams(
                session_id=session_id,
                message=[TextContentBlock(text="question 2")],
                client_user_message_id="user-2",
            ),
        )
        await until_idle(client, session_id)

        whole = SessionReadResponse.model_validate(
            await client.request(
                "session/read",
                SessionReadParams(
                    session_id=session_id, history=PageRequest(limit=500)
                ),
            )
        ).state
        newest = SessionReadResponse.model_validate(
            await client.request(
                "session/read",
                SessionReadParams(
                    session_id=session_id, history=PageRequest(limit=limit)
                ),
            )
        ).state
        walked = [entry.id for entry in (newest.history or [])]
        cursor = newest.history_before_cursor
        seen: list[str] = []
        while cursor is not None:
            assert cursor not in seen, f"cursor repeated: {cursor}"
            seen.append(cursor)
            older = await _page(client, session_id, cursor, limit)
            walked = [entry.id for entry in older.items] + walked
            cursor = older.next_cursor

        assert walked == [entry.id for entry in (whole.history or [])]
    finally:
        await client.close()
