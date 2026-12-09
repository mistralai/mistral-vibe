"""Background process stop and output through the Session API, on either runtime.

Clients read output in pages, by byte cursor; the Session API streams it in
chunks.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Iterator
from contextlib import AbstractContextManager, aclosing, contextmanager
from dataclasses import dataclass
from typing import Protocol, cast

from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    SessionModel,
    UnknownValue,
)
from mistralai_vibe_local_harness.session_api.app_server.session.procedures import (
    BackgroundProcessOutputChunk,
    BackgroundProcessOutputParams,
    BackgroundProcessStopParams,
    BackgroundProcessStopResponse,
)
from mistralai_vibe_local_harness.session_api.app_server.session.transport import (
    SessionBackgroundProcessError,
    SessionTerminatedError,
)
from mistralai_vibe_local_harness.session_protocol import (
    BackgroundProcessOutputAvailable,
    BackgroundProcessOutputRead,
    BackgroundProcessOutputResult,
    BackgroundProcessOutputUnavailable,
    BackgroundProcessStopResult,
)
from mistralai_vibe_local_harness.vibe import HarnessSessionError
from mistralai_vibe_local_harness.vibe._session_api_processes import (
    MAX_OUTPUT_PAGE_BYTES,
    STOP_PROCESS_PROCEDURE,
)

_FIRST_OUTPUT_WAIT_MS = 500
"""The least an output read waits for the stream's first chunk, which comes at
once when output is already there."""
_FULL_CHUNK_BYTES = MAX_OUTPUT_PAGE_BYTES - 2 * 3
"""A chunk this long was cut at the stream's page size, the largest page a
client may ask for: more output may wait. A page after a gap can lose part of
a character at each end. A shorter chunk means the stream had caught up with
the output written. Both runtimes stream pages of this size, with the byte
offset as cursor: the backend contract test
``test_a_read_from_the_end_gets_the_newest_output_and_a_read_how_far_behind_it_is``
fails on either if that changes."""
_NEXT_CHUNK_WAIT_S = 0.05
"""How long a read waits for a chunk after a full one: output already written
comes at once."""
_READ_LIMIT_S = 5.0
"""How long a read keeps taking full chunks. A read stopped by it reports one
byte more than it read, so the reader knows newer output waits."""


class ProcessTransport(Protocol):
    async def request[ResultT: SessionModel](
        self, method: str, params: SessionModel, result_type: type[ResultT]
    ) -> ResultT: ...

    def read_background_process_output(
        self, params: BackgroundProcessOutputParams
    ) -> AsyncIterator[BackgroundProcessOutputChunk]: ...


type ProcessRefusals = Callable[[str], AbstractContextManager[None]]
"""Turns a runtime's Session API process refusals into the local runtime's errors."""


@contextmanager
def local_process_refusals(process_id: str) -> Iterator[None]:
    """The local Session API's ``process_refusals`` (``_target_session_errors``)."""
    try:
        yield
    except SessionBackgroundProcessError as exc:
        code = "unknown_process" if exc.code == "process_not_found" else exc.code
        raise HarnessSessionError(
            code, str(exc), details={"process_id": exc.process_id}
        ) from exc
    except SessionTerminatedError as exc:
        raise HarnessSessionError(
            "process_unavailable",
            "Background process is not attached to this runtime",
            details={"process_id": process_id},
        ) from exc


async def stop_process(
    transport: ProcessTransport,
    refusals: ProcessRefusals,
    session_id: str,
    process_id: str,
) -> BackgroundProcessStopResult:
    with refusals(process_id):
        stopped = await transport.request(
            STOP_PROCESS_PROCEDURE,
            BackgroundProcessStopParams(session_id=session_id, process_id=process_id),
            BackgroundProcessStopResponse,
        )
    process = stopped.process
    # The stop returns the process once it has ended: an end status a newer
    # runtime added, which clients do not know, reads as ``stopped``.
    status = "stopped" if isinstance(process.status, UnknownValue) else process.status
    return BackgroundProcessStopResult.model_validate({
        "processId": process.process_id,
        "status": status,
        "exitCode": process.exit_code,
    })


async def read_process_output(
    transport: ProcessTransport,
    refusals: ProcessRefusals,
    session_id: str,
    request: BackgroundProcessOutputRead,
) -> BackgroundProcessOutputResult:
    """One page of a process's output, read from the Session API's output stream.

    The stream's cursor is the byte offset its chunk ends at, so pages keep
    the byte cursors clients use. The stream starts from the oldest output
    still kept: a ``from_end`` read follows it while its chunks are full,
    up to the output already written, and keeps the last ``max_bytes``. A
    read whose page was full also takes the next chunk, so
    ``bytes_available`` shows the reader is behind.
    """
    process_id = request.process_id
    after = None if request.from_end or request.cursor == 0 else request.cursor
    try:
        with refusals(process_id):
            chunks = cast(
                AsyncGenerator[BackgroundProcessOutputChunk],
                transport.read_background_process_output(
                    BackgroundProcessOutputParams(
                        session_id=session_id,
                        process_id=process_id,
                        after_cursor=None if after is None else str(after),
                    )
                ),
            )
            async with aclosing(chunks):
                output = await _read_output(chunks, request)
    except HarnessSessionError as exc:
        if exc.code != "process_output_unavailable":
            raise
        return BackgroundProcessOutputUnavailable(process_id=process_id)
    if output is None:
        cursor = after or 0
        return BackgroundProcessOutputAvailable(
            process_id=process_id,
            output_base64="",
            output_start_cursor=cursor,
            next_cursor=cursor,
            bytes_available=cursor,
            has_more=False,
            truncated_before=False,
            is_final=False,
        )
    return output.page(request)


@dataclass(slots=True)
class _Output:
    """Output read from the stream: contiguous bytes ending at byte ``end``."""

    data: bytes
    end: int
    oldest: int
    """Where the read's output starts: for a ``from_end`` read, the oldest output
    kept, moved up when the stream skips output."""
    truncated_before: bool
    ended: bool
    cut_short: bool = False
    """The read stopped, at its time limit, on a late chunk or at a gap, while
    more output may wait."""

    @classmethod
    def first(cls, chunk: BackgroundProcessOutputChunk) -> _Output:
        data = base64.b64decode(chunk.output_base64)
        end = int(chunk.cursor)
        return cls(data, end, end - len(data), chunk.truncated_before, chunk.ended)

    def add(self, chunk: BackgroundProcessOutputChunk, *, keep: int | None) -> None:
        """Append ``chunk``, keeping only the last ``keep`` bytes when set."""
        data = base64.b64decode(chunk.output_base64)
        # The stream skipped output the reader fell behind on: start over, from
        # the oldest output still kept.
        if chunk.truncated_before:
            self.data = data
            self.oldest = int(chunk.cursor) - len(data)
        else:
            self.data += data
        if keep is not None:
            self.data = self.data[-keep:]
        self.end = int(chunk.cursor)
        self.truncated_before = self.truncated_before or chunk.truncated_before
        self.ended = chunk.ended

    @property
    def start(self) -> int:
        return self.end - len(self.data)

    def page(
        self, request: BackgroundProcessOutputRead
    ) -> BackgroundProcessOutputAvailable:
        """The page ``request`` asks for, as the local runtime pages it."""
        available = self.end + 1 if self.cut_short else self.end
        if request.from_end:
            data = self.data[-request.max_bytes :]
            start = self.end - len(data)
            has_more = start > self.oldest
        else:
            data = self.data[: request.max_bytes]
            start = self.start
            has_more = start + len(data) < available
        return BackgroundProcessOutputAvailable(
            process_id=request.process_id,
            output_base64=base64.b64encode(data).decode("ascii"),
            # As the local runtime: the oldest output kept, not this page's start.
            output_start_cursor=self.oldest,
            next_cursor=start + len(data),
            bytes_available=available,
            has_more=has_more,
            truncated_before=self.truncated_before,
            is_final=self.ended,
        )


async def _read_output(
    chunks: AsyncIterator[BackgroundProcessOutputChunk],
    request: BackgroundProcessOutputRead,
) -> _Output | None:
    """The chunks a read takes: the first within the read's wait, then, while
    the last was full, those already written: to the end for a ``from_end``
    read, one page past the first otherwise.
    """
    first = await _next_chunk(
        chunks, max(request.wait_ms, _FIRST_OUTPUT_WAIT_MS) / 1000
    )
    if first is None:
        return None
    output = _Output.first(first)
    keep = request.max_bytes if request.from_end else None
    last = first
    deadline = asyncio.get_running_loop().time() + _READ_LIMIT_S
    while (
        not output.ended
        and len(base64.b64decode(last.output_base64)) >= _FULL_CHUNK_BYTES
        and (request.from_end or len(output.data) <= request.max_bytes)
    ):
        if asyncio.get_running_loop().time() >= deadline:
            output.cut_short = True
            break
        chunk = await _next_chunk(chunks, _NEXT_CHUNK_WAIT_S)
        if chunk is None:
            output.cut_short = True
            break
        # A follow read ends its page at a gap: the next read reports it.
        if chunk.truncated_before and not request.from_end:
            output.cut_short = True
            break
        output.add(chunk, keep=keep)
        last = chunk
    return output


async def _next_chunk(
    chunks: AsyncIterator[BackgroundProcessOutputChunk], seconds: float
) -> BackgroundProcessOutputChunk | None:
    """The stream's next chunk, or None when none comes within ``seconds``."""
    try:
        async with asyncio.timeout(seconds):
            return await anext(chunks, None)
    except TimeoutError:
        return None
