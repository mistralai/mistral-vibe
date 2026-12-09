# ruff: noqa: I002 -- new modules here do without postponed annotations.
"""Background process stop and output, served on the local Session API."""

from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import contextmanager

from mistralai_vibe_local_harness.session_api.app_server.session.procedures import (
    BackgroundProcessOutputChunk,
    BackgroundProcessOutputParams,
    BackgroundProcessStopParams,
    BackgroundProcessStopResponse,
)
from mistralai_vibe_local_harness.session_api.app_server.session.transport import (
    SessionBackgroundProcessError,
)
from mistralai_vibe_local_harness.session_protocol import (
    BackgroundProcessOutputAvailable,
    BackgroundProcessOutputRead,
    BackgroundProcessOutputResult,
    BackgroundProcessStopResult,
    PublicSessionState,
)
from mistralai_vibe_local_harness.vibe._errors import HarnessSessionError
from mistralai_vibe_local_harness.vibe._session_api_state import processes_from_public

STOP_PROCESS_PROCEDURE = "app_server/session/backgroundProcess/stop"
OUTPUT_PROCEDURE = "app_server/session/backgroundProcess/output"
MAX_OUTPUT_PAGE_BYTES = 64_000
_OUTPUT_WAIT_MS = 5_000


async def stop_process(
    stop: Callable[[str], Awaitable[BackgroundProcessStopResult]],
    settled_state: Callable[[], Awaitable[tuple[PublicSessionState, str]]],
    params: BackgroundProcessStopParams,
) -> BackgroundProcessStopResponse:
    with _process_errors(params.process_id):
        stopped = await stop(params.process_id)
    state, last_event_id = await settled_state()
    process = next(
        (
            process
            for process in processes_from_public(state)
            if process.process_id == stopped.process_id
        ),
        None,
    )
    if process is None:
        raise SessionBackgroundProcessError(
            "process_not_found",
            "The stopped process is no longer in the Session's list",
            process_id=params.process_id,
        )
    return BackgroundProcessStopResponse(process=process, last_event_id=last_event_id)


async def output_chunks(
    read: Callable[
        [BackgroundProcessOutputRead], Awaitable[BackgroundProcessOutputResult]
    ],
    params: BackgroundProcessOutputParams,
) -> AsyncIterator[BackgroundProcessOutputChunk]:
    """A chunk's cursor is the byte offset it ends at."""
    process_id = params.process_id
    cursor = _output_cursor(params)
    while True:
        with _process_errors(process_id):
            page = await read(
                BackgroundProcessOutputRead(
                    process_id=process_id,
                    from_end=False,
                    cursor=cursor,
                    wait_ms=_OUTPUT_WAIT_MS,
                    max_bytes=MAX_OUTPUT_PAGE_BYTES,
                )
            )
        if not isinstance(page, BackgroundProcessOutputAvailable):
            raise SessionBackgroundProcessError(
                "process_output_unavailable",
                "The Runtime no longer keeps this process's output",
                process_id=process_id,
            )
        ended = page.is_final and not page.has_more
        if page.output_base64 or page.truncated_before or ended:
            yield BackgroundProcessOutputChunk(
                output_base64=page.output_base64,
                cursor=str(page.next_cursor),
                truncated_before=page.truncated_before,
                ended=ended,
            )
        if ended:
            return
        cursor = page.next_cursor


def _output_cursor(params: BackgroundProcessOutputParams) -> int:
    cursor = params.after_cursor
    if cursor is None:
        return 0
    if not cursor.isascii() or not cursor.isdecimal():
        raise SessionBackgroundProcessError(
            "invalid_cursor",
            f"Not a cursor of this output stream: {cursor!r}",
            process_id=params.process_id,
        )
    return int(cursor)


@contextmanager
def _process_errors(process_id: str) -> Iterator[None]:
    try:
        yield
    except HarnessSessionError as exc:
        if exc.code not in _PROCESS_ERROR_CODES:
            raise
        raise SessionBackgroundProcessError(
            _PROCESS_ERROR_CODES[exc.code], str(exc), process_id=process_id
        ) from exc


_PROCESS_ERROR_CODES = {
    "unknown_process": "process_not_found",
    "invalid_cursor": "invalid_cursor",
    "process_unavailable": "process_unavailable",
    "process_output_unavailable": "process_output_unavailable",
}
