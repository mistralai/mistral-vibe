"""Background process stop and output through the Session API, as both runtimes answer."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

from mistralai.vibe.harness.app_server.session import transport as target_transport
import pytest

from mistralai_vibe_local_harness.session_api.app_server.session import (
    transport as local_transport,
)
from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    BackgroundProcess,
)
from mistralai_vibe_local_harness.session_api.app_server.session.procedures import (
    BackgroundProcessOutputChunk,
    BackgroundProcessStopResponse,
)
from mistralai_vibe_local_harness.session_protocol import (
    BackgroundProcessOutputRead,
    BackgroundProcessOutputUnavailable,
)
from mistralai_vibe_local_harness.vibe import (
    HarnessSessionError,
    HarnessSessionNotFoundError,
)
from vibe.app_server._session_api_commands import SessionApiCommands
from vibe.app_server._session_api_processes import (
    _FULL_CHUNK_BYTES,
    ProcessRefusals,
    _Output,
    _read_output,
    local_process_refusals,
    read_process_output,
    stop_process,
)
from vibe.app_server._session_api_session import _harness_processes
from vibe.app_server._session_commands import DirectCommands
from vibe.app_server._target_session_errors import process_refusals
from vibe.app_server.approvals.gate import UnlistedSubagent

SESSION_ID = "session-1"
READ = BackgroundProcessOutputRead(
    process_id="process-1", from_end=True, cursor=0, wait_ms=0, max_bytes=10
)
RUNTIMES = [
    pytest.param(local_transport, local_process_refusals, id="local"),
    pytest.param(target_transport, process_refusals, id="target"),
]


def _process(process_id: str, status: str) -> BackgroundProcess:
    return BackgroundProcess.model_validate({
        "processId": process_id,
        "command": "npm run dev",
        "status": status,
        "startedAt": 1,
    })


def _chunk(data: bytes, cursor: int, *, truncated_before: bool = False) -> Any:
    return BackgroundProcessOutputChunk(
        output_base64=base64.b64encode(data).decode("ascii"),
        cursor=str(cursor),
        truncated_before=truncated_before,
    )


class _Transport:
    """A Session API that stops a process with ``status``, or fails with ``error``."""

    def __init__(self, *, status: str = "stopped", error: Exception | None = None):
        self._status = status
        self._error = error

    async def open(self) -> None:
        pass

    async def request(self, method: str, params: Any, result_type: Any) -> Any:
        if self._error is not None:
            raise self._error
        return BackgroundProcessStopResponse(
            process=_process(params.process_id, self._status), last_event_id="event-1"
        )

    async def read_background_process_output(self, params: Any) -> AsyncIterator[Any]:
        if self._error is not None:
            raise self._error
        yield _chunk(b"done", 4)


def test_a_process_with_a_status_a_newer_runtime_added_is_left_out_of_the_list() -> (
    None
):
    """The Session API reads a status it does not know as ``UnknownValue``;
    the processes Vibe lists keep the statuses its clients know.
    """
    listed = _harness_processes([
        _process("known", "running"),
        _process("newer", "paused"),
    ])

    assert [(p["processId"], p["status"]) for p in listed] == [("known", "running")]


def test_a_process_lists_with_its_description_and_without_one_when_it_has_none() -> (
    None
):
    described = BackgroundProcess.model_validate({
        "processId": "described",
        "command": "npm run dev",
        "description": "Run dev server",
        "status": "running",
        "startedAt": 1,
    })

    listed = _harness_processes([described, _process("plain", "running")])

    assert [(p["processId"], p["description"]) for p in listed] == [
        ("described", "Run dev server"),
        ("plain", None),
    ]


@pytest.mark.asyncio
async def test_a_stopped_process_with_an_end_status_a_newer_runtime_added_reads_as_stopped() -> (
    None
):
    stopped = await stop_process(
        _Transport(status="killed_by_host"),
        local_process_refusals,
        SESSION_ID,
        "process-1",
    )

    assert (stopped.process_id, stopped.status) == ("process-1", "stopped")


def test_a_read_from_the_end_past_a_gap_reports_no_older_output_than_kept() -> None:
    """The stream skipped output the reader fell behind on: what it skipped is
    gone, so a page that starts at the oldest output kept has nothing older.
    """
    output = _Output.first(_chunk(b"old", 3))

    output.add(_chunk(b"new", 10, truncated_before=True), keep=None)
    page = output.page(READ.model_copy(update={"max_bytes": 3}))

    assert (page.output_start_cursor, page.next_cursor) == (7, 10)
    assert not page.has_more
    assert page.truncated_before


@pytest.mark.asyncio
@pytest.mark.parametrize(("runtime", "refusals"), RUNTIMES)
@pytest.mark.parametrize("call", ["stop", "output"])
@pytest.mark.parametrize(
    ("refusal", "code"),
    [("not_found", "unknown_process"), ("closed", "process_unavailable")],
    ids=["unknown process", "Session closed meanwhile"],
)
async def test_a_refusal_reads_as_the_local_runtime_s_error(
    runtime: Any, refusals: ProcessRefusals, call: str, refusal: str, code: str
) -> None:
    """An unknown process is named as the local runtime names it, and a Session
    closed during the call is one whose processes are no longer attached.
    """
    error = (
        runtime.SessionBackgroundProcessError(
            "process_not_found", "no such process", process_id="process-1"
        )
        if refusal == "not_found"
        else runtime.SessionTerminatedError("closed")
    )
    transport = _Transport(error=error)

    with pytest.raises(HarnessSessionError) as raised:
        if call == "stop":
            await stop_process(transport, refusals, SESSION_ID, "process-1")
        else:
            await read_process_output(transport, refusals, SESSION_ID, READ)

    assert raised.value.code == code
    assert raised.value.details == {"process_id": "process-1"}


@pytest.mark.asyncio
async def test_output_the_runtime_no_longer_keeps_reads_as_unavailable() -> None:
    error = local_transport.SessionBackgroundProcessError(
        "process_output_unavailable", "gone", process_id="process-1"
    )
    page = await read_process_output(
        _Transport(error=error), local_process_refusals, SESSION_ID, READ
    )

    assert page.availability == "unavailable"


@pytest.mark.asyncio
async def test_a_local_read_from_the_end_is_one_runtime_read() -> None:
    """The Session API streams from the oldest output kept, not from the end."""
    page = BackgroundProcessOutputUnavailable(process_id="process-1")
    session = SimpleNamespace(
        session_id=SESSION_ID,
        read_background_process_output=AsyncMock(return_value=page),
    )
    commands = SessionApiCommands(
        cast(Any, session),
        transport=cast(Any, _Transport(error=AssertionError())),
        direct=DirectCommands(cast(Any, session)),
    )

    assert await commands.read_background_process_output(SESSION_ID, READ) is page


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("session_id", "loaded", "code"),
    [
        ("child-1", False, "subagent_not_loaded"),
        ("child-1", True, None),
        (SESSION_ID, False, None),
    ],
    ids=["subagent not loaded", "subagent loaded", "root"],
)
async def test_a_stop_for_a_subagent_that_is_not_loaded_is_unavailable(
    session_id: str, loaded: bool, code: str | None
) -> None:
    """The local Session API refuses it as unsupported, which is no client error;
    another unsupported refusal, or one for the root, stays one.
    """
    error = local_transport.UnsupportedSessionProcedureError(
        method="app_server/session/backgroundProcess/stop",
        backend="local",
        reason="subagent Session 'child-1' is not loaded",
    )
    children = SimpleNamespace(
        references_child=lambda root, child: True,
        live_child=lambda root, child: object() if loaded else None,
    )
    commands = SessionApiCommands(
        cast(Any, SimpleNamespace(session_id=SESSION_ID)),
        cast(Any, children),
        transport=cast(Any, _Transport(error=error)),
    )

    with pytest.raises(Exception) as raised:
        await commands.stop_background_process(session_id, "process-1")

    assert getattr(raised.value, "code", None) == code
    assert isinstance(raised.value, HarnessSessionError) is (code is not None)


@pytest.mark.asyncio
@pytest.mark.parametrize("next_chunk", ["late", "past a gap"])
async def test_a_read_whose_next_chunk_is_late_reports_more_output_may_wait(
    next_chunk: str,
) -> None:
    """A full chunk may be cut at the page size, and a gap ends a follow page:
    a reader at its end reads again at once.
    """

    async def chunks() -> AsyncIterator[Any]:
        yield _chunk(b"a" * _FULL_CHUNK_BYTES, _FULL_CHUNK_BYTES)
        if next_chunk == "late":
            await asyncio.Event().wait()
        yield _chunk(b"b", 200_000, truncated_before=True)

    read = READ.model_copy(update={"from_end": False, "max_bytes": 64_000})
    output = await _read_output(chunks(), read)

    assert output is not None
    page = output.page(read)
    assert (page.next_cursor, page.bytes_available, page.has_more) == (
        _FULL_CHUNK_BYTES,
        _FULL_CHUNK_BYTES + 1,
        True,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("call", ["stop", "output"])
async def test_a_process_call_opens_the_session_api_first(call: str) -> None:
    class _Unopened(_Transport):
        opened = False

        async def open(self) -> None:
            self.opened = True

        async def request(self, method: str, params: Any, result_type: Any) -> Any:
            assert self.opened
            return await super().request(method, params, result_type)

        async def read_background_process_output(
            self, params: Any
        ) -> AsyncIterator[Any]:
            assert self.opened
            yield _chunk(b"done", 4)

    transport = _Unopened()
    commands = SessionApiCommands(
        cast(Any, SimpleNamespace(session_id=SESSION_ID)),
        transport=cast(Any, transport),
    )

    if call == "stop":
        await commands.stop_background_process(SESSION_ID, "process-1")
    else:
        await commands.read_background_process_output(
            SESSION_ID, READ.model_copy(update={"from_end": False})
        )

    assert transport.opened


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "lookup",
    [UnlistedSubagent(), RuntimeError("subagents/list failed")],
    ids=["not listed", "lookup failed"],
)
async def test_a_target_process_call_for_an_unknown_subagent_is_not_found(
    lookup: UnlistedSubagent | Exception,
) -> None:
    """A Session that ``subagents/list`` does not list, or cannot say, is
    refused as not found, as the approval gate fails closed.
    """
    approvals = SimpleNamespace(
        subagent_profile=AsyncMock(
            side_effect=lookup if isinstance(lookup, Exception) else None,
            return_value=lookup,
        )
    )
    commands = SessionApiCommands(
        cast(Any, SimpleNamespace(session_id=SESSION_ID)),
        transport=cast(Any, _Transport()),
        on_target=True,
        approvals=cast(Any, approvals),
    )

    with pytest.raises(HarnessSessionNotFoundError):
        await commands.stop_background_process("child-1", "process-1")
