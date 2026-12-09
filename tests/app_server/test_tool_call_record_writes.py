from __future__ import annotations

import asyncio

from vibe.app_server._tool_call_record_writes import ToolCallRecordWrites


def test_a_record_queued_during_a_flush_is_written_after_the_others() -> None:
    """*Prepare*: Writes that each take a moment, and two records queued with
      no running loop, as a projection built outside one queues them.
    *Do*: Flush, and queue a third record while the first is being written.
    *Assert*: The flush returns once all three are written, in queue order,
      one at a time.
    """
    # Prepare
    written: list[str] = []
    running = 0
    overlapped = False

    async def write(_session_id: str, tool_call_id: str, _value: int) -> None:
        nonlocal running, overlapped
        running += 1
        overlapped = overlapped or running > 1
        await asyncio.sleep(0.01)
        written.append(tool_call_id)
        running -= 1

    writes = ToolCallRecordWrites(write, what="test")
    writes.queue("session-1", "call-1", 1)
    writes.queue("session-1", "call-2", 2)

    async def flush_and_queue() -> None:
        flushing = asyncio.create_task(writes.flush())
        await asyncio.sleep(0.005)
        writes.queue("session-1", "call-3", 3)
        await flushing

    # Do
    asyncio.run(flush_and_queue())

    # Assert
    assert written == ["call-1", "call-2", "call-3"]
    assert not overlapped


def test_a_record_queued_without_a_running_loop_waits_for_flush() -> None:
    # Prepare
    written: list[str] = []

    async def write(_session_id: str, tool_call_id: str, _value: None) -> None:
        written.append(tool_call_id)

    writes = ToolCallRecordWrites(write, what="test")

    # Do
    writes.queue("session-1", "call-1", None)
    before = list(written)
    asyncio.run(writes.flush())

    # Assert
    assert (before, written) == ([], ["call-1"])
