"""The shared app server's watchdog: a blocked loop ends the process, a busy
or paused one never does, and the exit report reaches the next server.
"""

from __future__ import annotations

import asyncio
import contextlib
import faulthandler
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import textwrap
import threading
import time
from types import SimpleNamespace
from typing import Any, NoReturn, cast

import pytest

from vibe.app_server import _shared_exit_report, _shared_serving
from vibe.app_server._config_changes import ConfigChanges
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._shared_exit_report import (
    SHARED_SERVER_DONE,
    LoopHealthSnapshot,
    ReportSender,
    SessionLoad,
    SharedExitReport,
    SharedExitTelemetry,
    report_sender,
)
from vibe.app_server._shared_server import SharedServerEndpoint, SharedServerTimings
from vibe.app_server._shared_watchdog import (
    EXIT_LOOP_STUCK,
    LoopWatchdog,
    end_stuck_server,
    leave_stuck_report,
    parse_stuck_report,
    release_stuck_reports,
    stuck_reports_dir,
)
from vibe.core.telemetry import send as telemetry_send
from vibe.core.telemetry.send import TelemetryClient
from vibe.observability import held_reports


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _never(_stuck_s: float) -> None:
    raise AssertionError("the watchdog fired")


def _checks(watchdog: LoopWatchdog, clock: _Clock, *, every_s: float, n: int) -> bool:
    fired = False
    for _ in range(n):
        clock.now += every_s
        fired = watchdog.check() or fired
    return fired


def test_a_loop_that_beats_is_never_stuck() -> None:
    clock = _Clock()
    watchdog = LoopWatchdog(5.0, _never, clock=clock)

    for _ in range(100):
        watchdog.beat()
        assert not _checks(watchdog, clock, every_s=1.0, n=1)


def test_a_loop_with_no_beat_is_stuck_once_the_threshold_is_reached() -> None:
    clock = _Clock()
    watchdog = LoopWatchdog(5.0, _never, clock=clock)
    watchdog.check()

    assert not _checks(watchdog, clock, every_s=1.0, n=4)
    assert _checks(watchdog, clock, every_s=1.0, n=1)


def test_a_beat_starts_the_count_again() -> None:
    clock = _Clock()
    watchdog = LoopWatchdog(5.0, _never, clock=clock)
    watchdog.check()
    _checks(watchdog, clock, every_s=1.0, n=4)

    watchdog.beat()

    assert not _checks(watchdog, clock, every_s=1.0, n=5)
    assert _checks(watchdog, clock, every_s=1.0, n=1)


def test_a_pause_of_the_watchdog_itself_counts_two_beats_at_most() -> None:
    """A suspended process, a machine that slept: the loop did not run, but
    neither did the watchdog.
    """
    clock = _Clock()
    watchdog = LoopWatchdog(5.0, _never, clock=clock)
    watchdog.check()

    assert not _checks(watchdog, clock, every_s=3600.0, n=2)
    assert _checks(watchdog, clock, every_s=3600.0, n=1)


def test_the_first_check_never_fires() -> None:
    clock = _Clock()
    watchdog = LoopWatchdog(0.5, _never, clock=clock)
    clock.now = 3600.0

    assert not watchdog.check()


async def _run_watchdog(*, block_loop_s: float) -> list[float]:
    fired: list[float] = []
    done = threading.Event()

    def on_stuck(stuck_s: float) -> None:
        fired.append(stuck_s)
        done.set()

    watchdog = LoopWatchdog(0.5, on_stuck, beat_s=0.02)
    heartbeat = asyncio.create_task(watchdog.heartbeat())
    await asyncio.sleep(0)
    watchdog.start()
    try:
        await asyncio.sleep(0.4)
        # Blocks the loop, as a stuck read would.
        time.sleep(block_loop_s)
        await asyncio.sleep(0.1)
    finally:
        watchdog.stop()
        heartbeat.cancel()
    return fired


@pytest.mark.asyncio
async def test_the_thread_ends_a_loop_blocked_past_the_threshold() -> None:
    fired = await _run_watchdog(block_loop_s=1.5)

    assert len(fired) == 1
    assert fired[0] >= 0.5


@pytest.mark.asyncio
async def test_the_thread_leaves_a_loop_blocked_for_less() -> None:
    assert await _run_watchdog(block_loop_s=0.05) == []


@pytest.mark.asyncio
async def test_a_stopped_watchdog_never_fires() -> None:
    watchdog = LoopWatchdog(0.05, _never, beat_s=0.01)
    watchdog.start()
    watchdog.stop()

    time.sleep(0.2)


def test_the_threshold_is_read_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert SharedServerTimings.from_env().loop_stuck_s == 60.0
    monkeypatch.setenv("VIBE_SHARED_APP_SERVER_WATCHDOG_MS", "0")
    assert SharedServerTimings.from_env().loop_stuck_s == 0.0
    monkeypatch.setenv("VIBE_SHARED_APP_SERVER_WATCHDOG_MS", "2500")
    assert SharedServerTimings.from_env().loop_stuck_s == 2.5


def _report(**changes: Any) -> SharedExitReport:
    fields: dict[str, Any] = {
        "reason": "loop_stuck",
        "uptime_s": 120,
        "peak_clients": 3,
        "peak_sessions": 5,
        "peak_working_sessions": 2,
        "sessions_created": 9,
        "rss_mib_at_exit": 812,
        "footprint_mib_at_exit": 1500,
        "loop_lag_p50_ms": 1.5,
        "loop_lag_p99_ms": 42.0,
        "loop_lag_max_ms": 5000.0,
        "slow_callback_count": 3,
        "peak_rss_mib": 900,
        "loop_lag_sample_count": 513,
        "loop_lag_histogram_ms": {"le_10ms": 512, "over_5000ms": 1},
    }
    return SharedExitReport(**(fields | changes))


class _Exited(Exception):
    def __init__(self, code: int) -> None:
        super().__init__(code)
        self.code = code


def _exit(code: int) -> NoReturn:
    raise _Exited(code)


def _left(directory: Path) -> list[SharedExitReport]:
    return [
        parse_stuck_report(path.read_bytes())
        for path in held_reports.held_files(directory)
    ]


def test_the_end_dumps_the_threads_leaves_the_report_and_exits(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(_Exited) as exited:
        end_stuck_server(61.2, report=_report, report_dir=tmp_path, exit_process=_exit)

    assert exited.value.code == EXIT_LOOP_STUCK
    stderr = capfd.readouterr().err
    assert "event loop has been blocked for 61s" in stderr
    assert "test_the_end_dumps_the_threads_leaves_the_report_and_exits" in stderr
    assert _left(tmp_path) == [_report()]


def test_the_end_preserves_the_loop_stack_beyond_the_faulthandler_thread_cap(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    """*Prepare*: More threads than faulthandler dumps, with the loop on this thread.
    *Do*: End the stuck server.
    *Assert*: The loop's own stack is still written before the capped dump.
    """
    worker_count = 100
    barrier = threading.Barrier(worker_count + 1)
    blocker = threading.Event()

    def wait() -> None:
        barrier.wait()
        blocker.wait()

    workers = [threading.Thread(target=wait, daemon=True) for _ in range(worker_count)]
    for worker in workers:
        worker.start()
    try:
        barrier.wait()
        with pytest.raises(_Exited) as exited:
            end_stuck_server(
                61.2, report=_report, report_dir=tmp_path, exit_process=_exit
            )
        stderr = capfd.readouterr().err
        assert exited.value.code == EXIT_LOOP_STUCK
        assert (
            "test_the_end_preserves_the_loop_stack_beyond_the_faulthandler_thread_cap"
            in stderr
        )
    finally:
        barrier.abort()
        blocker.set()
        for worker in workers:
            worker.join(timeout=5.0)


@pytest.mark.asyncio
async def test_the_watchdog_hands_the_loop_thread_to_the_exit_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A watching loop and a stuck callback on another thread.
    *Do*: Fire the callback.
    *Assert*: The exit path receives the original loop thread id.
    """
    made: list[LoopWatchdog] = []
    calls: list[dict[str, Any]] = []
    callback_ids: list[int] = []
    real_watchdog = _shared_serving.LoopWatchdog

    def build(*args: Any, **kwargs: Any) -> LoopWatchdog:
        watchdog = real_watchdog(*args, **kwargs)
        made.append(watchdog)
        return watchdog

    def end(*_args: Any, **kwargs: Any) -> None:
        calls.append(kwargs)

    monkeypatch.setattr(_shared_serving, "LoopWatchdog", build)
    monkeypatch.setattr(_shared_serving, "end_stuck_server", end)
    monkeypatch.setattr(LoopWatchdog, "start", lambda _self: None)
    reports = cast(_shared_serving._StuckReports, SimpleNamespace(directory=None))

    with _shared_serving._watching_the_loop(60.0, _report, reports):
        await asyncio.sleep(0)

    [watchdog] = made

    def fire() -> None:
        callback_ids.append(threading.get_ident())
        watchdog._on_stuck(61.2)

    callback = threading.Thread(target=fire)
    callback.start()
    callback.join()

    assert len(calls) == 1
    assert calls[0]["loop_thread_id"] == threading.get_ident()
    assert callback_ids[0] != threading.get_ident()


def test_the_end_exits_even_when_the_report_fails(tmp_path: Path) -> None:
    def failing() -> SharedExitReport:
        raise OSError("ps is gone")

    with pytest.raises(_Exited) as exited:
        end_stuck_server(1.0, report=failing, report_dir=tmp_path, exit_process=_exit)

    assert exited.value.code == EXIT_LOOP_STUCK
    assert list(tmp_path.iterdir()) == []


def test_the_end_exits_even_when_logging_cannot_start_a_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_thread(_self: threading.Thread) -> None:
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", no_thread)

    with pytest.raises(_Exited) as exited:
        end_stuck_server(1.0, report=_report, report_dir=tmp_path, exit_process=_exit)

    assert exited.value.code == EXIT_LOOP_STUCK


def test_the_end_exits_even_when_the_dump_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing_dump(**_: object) -> None:
        raise MemoryError

    monkeypatch.setattr(faulthandler, "dump_traceback", failing_dump)

    with pytest.raises(_Exited) as exited:
        end_stuck_server(1.0, report=_report, report_dir=tmp_path, exit_process=_exit)

    assert exited.value.code == EXIT_LOOP_STUCK
    assert _left(tmp_path) == [_report()]


def test_no_report_is_left_without_a_report_dir(tmp_path: Path) -> None:
    def never() -> SharedExitReport:
        raise AssertionError("the report was built")

    with pytest.raises(_Exited) as exited:
        end_stuck_server(1.0, report=never, report_dir=None, exit_process=_exit)

    assert exited.value.code == EXIT_LOOP_STUCK
    assert list(tmp_path.iterdir()) == []


def test_a_left_report_is_released_once(tmp_path: Path) -> None:
    leave_stuck_report(tmp_path, _report())
    sent: list[SharedExitReport] = []

    release_stuck_reports(tmp_path, sent.append)
    release_stuck_reports(tmp_path, sent.append)

    assert sent == [_report()]
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "content",
    [
        b"not json",
        json.dumps({"reason": "loop_stuck"}).encode(),
        json.dumps(_report(reason="idle").properties()).encode(),
        json.dumps(_report(uptime_s="/home/user").properties()).encode(),
        json.dumps(_report(rss_mib_at_exit=-1).properties()).encode(),
        json.dumps(_report(peak_rss_mib="/home/user").properties()).encode(),
        json.dumps(_report(footprint_mib_at_exit=-1).properties()).encode(),
        json.dumps(_report(loop_lag_p99_ms=-1.0).properties()).encode(),
        json.dumps(_report(slow_callback_count=1.5).properties()).encode(),
        json.dumps(_report(loop_lag_histogram_ms=[1]).properties()).encode(),
        json.dumps(
            _report(loop_lag_histogram_ms={"/home/user": 1}).properties()
        ).encode(),
        json.dumps(
            _report(loop_lag_histogram_ms={"le_10ms": -1}).properties()
        ).encode(),
        json.dumps(_report().properties() | {"path": "/home/user"}).encode(),
    ],
)
def test_a_file_that_is_not_a_report_is_removed_and_not_sent(
    tmp_path: Path, content: bytes
) -> None:
    held_reports.hold(tmp_path, content)
    sent: list[SharedExitReport] = []

    release_stuck_reports(tmp_path, sent.append)

    assert sent == []
    assert list(tmp_path.iterdir()) == []


def test_a_month_old_report_is_removed_and_not_sent(tmp_path: Path) -> None:
    leave_stuck_report(tmp_path, _report())
    [held] = held_reports.held_files(tmp_path)
    old = time.time() - held_reports.MAX_AGE_SECONDS - 60
    os.utime(held, (old, old))
    sent: list[SharedExitReport] = []

    release_stuck_reports(tmp_path, sent.append)

    assert sent == []
    assert list(tmp_path.iterdir()) == []


def test_reports_are_kept_apart_by_build_and_account(tmp_path: Path) -> None:
    here = stuck_reports_dir(tmp_path, "3.2.9", "acct-a")

    assert here == stuck_reports_dir(tmp_path, "3.2.9", "acct-a")
    assert here != stuck_reports_dir(tmp_path, "3.2.10", "acct-a")
    assert here != stuck_reports_dir(tmp_path, "3.2.9", "acct-b")
    assert "acct-a" not in str(here)


def test_no_report_dir_releases_nothing(tmp_path: Path) -> None:
    sent: list[SharedExitReport] = []

    release_stuck_reports(tmp_path / "missing", sent.append)

    assert sent == []


class _RecordingClient:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.closed = False

    def send_telemetry_event(self, name: str, properties: dict[str, Any]) -> None:
        self.events.append((name, properties))

    async def aclose(self) -> None:
        self.closed = True


def _sender(client: _RecordingClient, account: str = "acct") -> ReportSender:
    return ReportSender(cast(TelemetryClient, client), account)


def _services() -> ProcessServices:
    return cast(ProcessServices, object())


@pytest.mark.asyncio
async def test_a_sender_sends_as_the_exit_report() -> None:
    client = _RecordingClient()
    sender = _sender(client)

    sender.send(_report())
    await sender.close()

    assert client.events == [(SHARED_SERVER_DONE, _report().properties())]
    assert client.closed


@pytest.mark.asyncio
async def test_no_sender_when_telemetry_was_off_at_start() -> None:
    assert await report_sender(_services(), allowed_at_start=False) is None


@pytest.mark.asyncio
async def test_no_sender_when_the_account_is_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def config(_services: ProcessServices) -> object:
        return object()

    async def no_account(_config: object) -> None:
        return None

    monkeypatch.setattr(_shared_exit_report, "_telemetry_config", config)
    monkeypatch.setattr(telemetry_send, "resolve_credential_cache_key", no_account)

    assert await report_sender(_services(), allowed_at_start=True) is None


@pytest.mark.asyncio
async def test_a_sender_carries_the_account(monkeypatch: pytest.MonkeyPatch) -> None:
    async def config(_services: ProcessServices) -> object:
        return object()

    async def account(_config: object) -> str:
        return "acct-a"

    monkeypatch.setattr(_shared_exit_report, "_telemetry_config", config)
    monkeypatch.setattr(telemetry_send, "resolve_credential_cache_key", account)

    sender = await report_sender(_services(), allowed_at_start=True)

    assert sender is not None
    assert sender.account == "acct-a"


def _setup(build: str = "3.2.9") -> SharedServerEndpoint:
    return cast(
        SharedServerEndpoint, SimpleNamespace(build=build, telemetry_allowed=True)
    )


@pytest.mark.asyncio
async def test_a_server_sends_what_its_build_and_account_left_then_knows_where_to_leave(
    monkeypatch: pytest.MonkeyPatch, config_dir: Path
) -> None:
    client = _RecordingClient()

    async def sender(_services: ProcessServices, **_: object) -> ReportSender:
        return _sender(client, "acct-a")

    monkeypatch.setattr(_shared_serving, "report_sender", sender)
    ours = stuck_reports_dir(config_dir, "3.2.9", "acct-a")
    theirs = stuck_reports_dir(config_dir, "3.2.8", "acct-a")
    leave_stuck_report(ours, _report())
    leave_stuck_report(theirs, _report(uptime_s=7))

    reports = _shared_serving._StuckReports(_changing_services()[0], _setup())
    await reports._task

    assert client.events == [(SHARED_SERVER_DONE, _report().properties())]
    assert client.closed
    assert reports.directory == ours
    assert _left(theirs) == [_report(uptime_s=7)]


@pytest.mark.asyncio
async def test_without_a_sender_nothing_is_claimed_or_left(
    monkeypatch: pytest.MonkeyPatch, config_dir: Path
) -> None:
    async def no_sender(_services: ProcessServices, **_: object) -> None:
        return None

    monkeypatch.setattr(_shared_serving, "report_sender", no_sender)
    ours = stuck_reports_dir(config_dir, "3.2.9", "acct-a")
    leave_stuck_report(ours, _report())

    reports = _shared_serving._StuckReports(
        _changing_services()[0], _setup(), retry_delays_s=(), min_retry_s=0
    )
    await asyncio.sleep(0.1)

    assert not reports._task.done()
    assert reports.directory is None
    assert _left(ours) == [_report()]
    reports.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await reports._task


class _Senders:
    """``report_sender`` for ``_StuckReports``: None until ``ready``."""

    def __init__(self, client: _RecordingClient) -> None:
        self.client = client
        self.ready = False
        self.calls = 0
        self.called = asyncio.Event()

    async def __call__(
        self, _services: ProcessServices, **_: object
    ) -> ReportSender | None:
        self.calls += 1
        self.called.set()
        return _sender(self.client, "acct-a") if self.ready else None


def _changing_services() -> tuple[ProcessServices, ConfigChanges]:
    changes = ConfigChanges()
    return cast(ProcessServices, SimpleNamespace(config_changes=changes)), changes


async def _next_call(senders: _Senders) -> None:
    senders.called.clear()
    await asyncio.wait_for(senders.called.wait(), 5)


@pytest.mark.asyncio
async def test_a_server_with_telemetry_off_at_start_says_it_leaves_no_report(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    senders = _Senders(_RecordingClient())
    monkeypatch.setattr(_shared_serving, "report_sender", senders)
    services, _ = _changing_services()
    setup = cast(
        SharedServerEndpoint, SimpleNamespace(build="3.2.9", telemetry_allowed=False)
    )

    with caplog.at_level(logging.INFO, logger="vibe"):
        reports = _shared_serving._StuckReports(services, setup)
        await reports._task

    assert senders.calls == 0
    assert reports.directory is None
    assert "telemetry was off when it started" in caplog.text


@pytest.mark.asyncio
async def test_a_server_without_a_sender_tries_again_when_the_config_changes(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, config_dir: Path
) -> None:
    senders = _Senders(_RecordingClient())
    monkeypatch.setattr(_shared_serving, "report_sender", senders)
    services, changes = _changing_services()
    ours = stuck_reports_dir(config_dir, "3.2.9", "acct-a")
    leave_stuck_report(ours, _report())

    with caplog.at_level(logging.INFO, logger="vibe"):
        reports = _shared_serving._StuckReports(
            services, _setup(), retry_delays_s=(), min_retry_s=0
        )
        await asyncio.wait_for(senders.called.wait(), 5)
        await asyncio.sleep(0.05)
        assert senders.calls == 1
        assert reports.directory is None
        assert _left(ours) == [_report()]
        senders.ready = True
        # From another thread, as a keyring read tells it.
        await asyncio.to_thread(changes.publish)
        await asyncio.wait_for(reports._task, 5)

    assert senders.calls == 2
    assert reports.directory == ours
    assert senders.client.events == [(SHARED_SERVER_DONE, _report().properties())]
    assert "leaves no report should its event loop block until" in caplog.text
    assert "now leaves a report" in caplog.text


@pytest.mark.asyncio
async def test_a_server_without_a_sender_tries_again_after_a_delay(
    monkeypatch: pytest.MonkeyPatch, config_dir: Path
) -> None:
    senders = _Senders(_RecordingClient())
    monkeypatch.setattr(_shared_serving, "report_sender", senders)
    services, _ = _changing_services()

    reports = _shared_serving._StuckReports(
        services, _setup(), retry_delays_s=(0.01, 0.01), min_retry_s=0
    )
    await _next_call(senders)
    await _next_call(senders)
    senders.ready = True
    await asyncio.wait_for(reports._task, 5)

    assert senders.calls == 3
    assert reports.directory == stuck_reports_dir(config_dir, "3.2.9", "acct-a")


@pytest.mark.asyncio
async def test_past_its_delays_a_server_tries_again_only_on_changes_until_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    senders = _Senders(_RecordingClient())
    monkeypatch.setattr(_shared_serving, "report_sender", senders)
    services, changes = _changing_services()
    reports = _shared_serving._StuckReports(
        services, _setup(), retry_delays_s=(0.01,), min_retry_s=0
    )
    await _next_call(senders)
    await asyncio.sleep(0.2)
    assert senders.calls == 2

    changes.publish()
    await _next_call(senders)
    assert senders.calls == 3
    reports.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await reports._task
    changes.publish()
    await asyncio.sleep(0.05)

    assert senders.calls == 3
    assert reports.directory is None


@pytest.mark.asyncio
async def test_a_retry_on_a_change_keeps_the_timed_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An API key written to ``$VIBE_HOME/.env`` publishes no change: the
    timed retries still come, however many changes came first, and a change
    never takes the schedule back to its first delay.
    """
    senders = _Senders(_RecordingClient())
    monkeypatch.setattr(_shared_serving, "report_sender", senders)
    services, changes = _changing_services()
    reports = _shared_serving._StuckReports(
        services, _setup(), retry_delays_s=(0.2, 30.0), min_retry_s=0
    )
    await asyncio.wait_for(senders.called.wait(), 5)

    changes.publish()
    await _next_call(senders)
    await _next_call(senders)
    assert senders.calls == 3

    changes.publish()
    await _next_call(senders)
    await asyncio.sleep(0.4)

    assert senders.calls == 4
    reports.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await reports._task


@pytest.mark.asyncio
async def test_changes_never_retry_faster_than_the_least_delay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    senders = _Senders(_RecordingClient())
    monkeypatch.setattr(_shared_serving, "report_sender", senders)
    services, changes = _changing_services()
    reports = _shared_serving._StuckReports(
        services, _setup(), retry_delays_s=(), min_retry_s=0.3
    )
    await asyncio.wait_for(senders.called.wait(), 5)

    for _ in range(10):
        changes.publish()
        await asyncio.sleep(0.01)

    assert senders.calls == 1
    reports.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await reports._task


@pytest.mark.asyncio
async def test_the_watchdog_never_arms_a_delayed_stack_dump(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """faulthandler's delayed dump reads the other threads' frames without the
    GIL: on a process that resumes from a pause it can spin forever while the
    loop, re-arming it, waits for it with the GIL held.
    """
    armed: list[object] = []
    monkeypatch.setattr(
        faulthandler, "dump_traceback_later", lambda *args, **_: armed.append(args)
    )
    monkeypatch.delenv("VIBE_DEBUG_LOOP_STALLS", raising=False)
    reports = cast(_shared_serving._StuckReports, SimpleNamespace(directory=None))

    with _shared_serving._watching_the_loop(60.0, _report, reports):
        await asyncio.sleep(0.05)

    assert armed == []


def test_the_stuck_report_carries_the_loop_health_snapshot() -> None:
    telemetry = SharedExitTelemetry(SessionLoad(), started_at=0.0, clock=lambda: 1.0)
    snapshot = LoopHealthSnapshot(
        lag_max_ms=5000.0, slow_callback_count=3, lag_histogram_ms={"le_10ms": 2}
    )

    report = telemetry.report_blocking(
        "loop_stuck", peak_clients=1, sessions_created=1, loop_health=snapshot
    )

    assert report.loop_lag_max_ms == 5000.0
    assert report.slow_callback_count == 3
    assert report.loop_lag_histogram_ms == {"le_10ms": 2}
    assert parse_stuck_report(json.dumps(report.properties()).encode()) == report


# A loop blocked in a call that holds the GIL: the watchdog thread cannot run
# either, so the block never counts and the process lives on.
_GIL_HELD_BLOCK = """
import asyncio, sys, time
from vibe.app_server._shared_watchdog import LoopWatchdog

def never(_stuck_s):
    print("WATCHDOG FIRED", flush=True)

async def main():
    watchdog = LoopWatchdog(0.3, never, beat_s=0.05)
    heartbeat = asyncio.create_task(watchdog.heartbeat())
    watchdog.start()
    await asyncio.sleep(0.2)
    # Holds the GIL for 1 s: no other thread gets it before the interval.
    sys.setswitchinterval(100)
    end = time.monotonic() + 1.0
    while time.monotonic() < end:
        pass
    sys.setswitchinterval(0.005)
    await asyncio.sleep(0.3)
    watchdog.stop()
    heartbeat.cancel()
    print("ALIVE", flush=True)

asyncio.run(main())
"""


def test_a_block_that_holds_the_gil_never_ends_the_server() -> None:
    done = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(_GIL_HELD_BLOCK)],
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert done.returncode == 0, done.stderr
    assert "ALIVE" in done.stdout
    assert "WATCHDOG FIRED" not in done.stdout
