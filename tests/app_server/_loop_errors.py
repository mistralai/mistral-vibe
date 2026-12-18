"""The errors a test logs, apart from the leftovers of earlier tests' loops.

An earlier test can leave a task pending on its loop, which has since closed
(a host never shut down). asyncio logs it as destroyed whenever the GC frees
it, which can be inside a later test, and a ``gc.collect()`` beforehand does
not help while something still holds it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
import logging
from typing import Any

import pytest


@contextmanager
def own_loop_errors() -> Iterator[list[dict[str, Any]]]:
    """The running loop's asyncio errors (a task destroyed while pending, an
    exception never retrieved), collected instead of logged.
    """
    loop = asyncio.get_running_loop()
    errors: list[dict[str, Any]] = []
    previous = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: errors.append(context))
    try:
        yield errors
    finally:
        loop.set_exception_handler(previous)


_DESTROYED_PENDING = "Task was destroyed but it is pending!"


def own_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """``caplog.records`` without asyncio's destroyed-while-pending reports, wherever in the test they were logged."""
    return [
        record
        for record in caplog.records
        if not (
            record.name == "asyncio"
            and record.getMessage().startswith(_DESTROYED_PENDING)
        )
    ]


def error_logs(caplog: pytest.LogCaptureFixture) -> list[str]:
    """The messages of ``own_records`` logged at ERROR or above."""
    return [
        record.getMessage()
        for record in own_records(caplog)
        if record.levelno >= logging.ERROR
    ]
