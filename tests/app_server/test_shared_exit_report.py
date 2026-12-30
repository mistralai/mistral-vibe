"""The shared app server's exit report: counts only, sent once, never in the
way of the exit.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
import os
from pathlib import Path
import sys
from typing import Any, cast

import pytest
import tomli_w

from tests.conftest import get_base_config
from tests.stubs.process_services import FakeOrgConfigServer
from vibe.app_server import _shared_exit_report
from vibe.app_server._open_sessions import OpenSessions
from vibe.app_server._org_config_service import OrgConfigService
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._shared_exit_report import (
    SHARED_SERVER_DONE,
    LoopHealthSnapshot,
    SessionLoad,
    SharedExitTelemetry,
    footprint_mib,
    live_session_count,
    resident_mib,
)
from vibe.app_server._shared_server import telemetry_allowed_at_start
from vibe.core.config.vibe_schema import VibeConfigSchema
from vibe.core.telemetry.send import TelemetryClient


@dataclass
class _Root:
    has_turn_work: bool


@dataclass
class _Channel:
    root: _Root | None

    def held_root(self) -> _Root | None:
        return self.root


@dataclass
class _Parked:
    parked_root: _Root

    def root(self) -> _Root:
        return self.parked_root


@dataclass
class _Sessions:
    open_channels: list[_Channel]
    parked: dict[str, _Parked] = field(default_factory=dict)
    listeners: list[Callable[[], None]] = field(default_factory=list)

    def on_opened(self, listener: Callable[[], None]) -> None:
        self.listeners.append(listener)

    def note_opened(self) -> None:
        for listener in self.listeners:
            listener()

    def channels(self) -> tuple[_Channel, ...]:
        return tuple(self.open_channels)

    def parked_sessions(self) -> dict[str, _Parked]:
        return dict(self.parked)


def _as_open_sessions(sessions: _Sessions) -> OpenSessions:
    return cast(OpenSessions, sessions)


def test_the_load_keeps_the_peaks_of_open_and_working_sessions() -> None:
    working, idle = _Root(has_turn_work=True), _Root(has_turn_work=False)
    sessions = _Sessions(
        [_Channel(working), _Channel(idle), _Channel(None)],
        parked={"left": _Parked(_Root(has_turn_work=True))},
    )
    load = SessionLoad()

    load.sample(_as_open_sessions(sessions))
    sessions.open_channels = [_Channel(idle)]
    sessions.parked = {}
    load.sample(_as_open_sessions(sessions))

    assert (load.peak_sessions, load.peak_working_sessions) == (3, 2)


def test_live_session_count_counts_each_open_or_parked_session_once() -> None:
    working, idle = _Root(has_turn_work=True), _Root(has_turn_work=False)
    sessions = _Sessions(
        [_Channel(working), _Channel(idle), _Channel(None)],
        parked={"left": _Parked(_Root(has_turn_work=True))},
    )

    assert live_session_count(_as_open_sessions(sessions)) == 3

    sessions.open_channels = []
    sessions.parked = {}

    assert live_session_count(_as_open_sessions(sessions)) == 0


@pytest.mark.asyncio
async def test_the_load_is_sampled_as_each_session_opens() -> None:
    sessions = _Sessions([])
    load = SessionLoad()
    watching = asyncio.create_task(load.watch(_as_open_sessions(sessions)))
    try:
        await asyncio.sleep(0)
        sessions.open_channels = [_Channel(_Root(has_turn_work=False))]
        sessions.note_opened()
        sessions.open_channels = []

        assert load.peak_sessions == 1
    finally:
        watching.cancel()


def test_a_session_both_held_and_parked_counts_once() -> None:
    root = _Root(has_turn_work=True)
    load = SessionLoad()

    load.sample(
        _as_open_sessions(_Sessions([_Channel(root)], parked={"s": _Parked(root)}))
    )

    assert (load.peak_sessions, load.peak_working_sessions) == (1, 1)


# The real platform: Linux reads /proc, macOS asks ps.
@pytest.mark.usefixtures("host_platform")
def test_the_resident_memory_is_read() -> None:
    mib = resident_mib()

    assert mib is not None
    assert mib > 0


@pytest.mark.skipif(sys.platform == "win32", reason="no footprint read on Windows")
@pytest.mark.usefixtures("host_platform")
def test_the_footprint_is_read() -> None:
    mib = footprint_mib()

    assert mib is not None
    assert mib > 0


@pytest.mark.parametrize(
    ("platform", "reader", "error"),
    [
        ("linux", "_linux_footprint_mib", IndexError("VmSwap with no value")),
        ("darwin", "_darwin_footprint_mib", AttributeError("proc_pid_rusage")),
    ],
)
@pytest.mark.asyncio
async def test_a_footprint_read_that_fails_is_reported_as_unknown(
    monkeypatch: pytest.MonkeyPatch, platform: str, reader: str, error: Exception
) -> None:
    def failing_read() -> int:
        raise error

    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(_shared_exit_report, reader, failing_read)
    client = _RecordingClient()

    async def telemetry_client(_services: ProcessServices) -> _RecordingClient:
        return client

    monkeypatch.setattr(_shared_exit_report, "_telemetry_client", telemetry_client)
    telemetry = SharedExitTelemetry(SessionLoad(), started_at=0.0)

    report = await telemetry.report("idle", peak_clients=1, sessions_created=1)
    await telemetry.send(report, _services(), allowed_at_start=True)
    await telemetry.flush()

    [(_, properties)] = client.events
    assert properties["footprint_mib_at_exit"] is None


def test_resident_mib_on_macos_reads_proc_pidinfo_without_forking_a_subprocess(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    monkeypatch.setattr(sys, "platform", "darwin")

    def _must_not_fork(*_a: object, **_k: object) -> None:
        raise AssertionError("resident_mib() must not fork a subprocess on macOS")

    monkeypatch.setattr(subprocess, "run", _must_not_fork)
    monkeypatch.setattr(
        _shared_exit_report, "_macos_resident_bytes", lambda pid: 14286848
    )

    assert resident_mib() == 13


def test_resident_mib_on_macos_is_none_when_proc_pidinfo_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(_shared_exit_report, "_macos_resident_bytes", lambda pid: None)

    assert resident_mib() is None


class _RecordingClient:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.closed = False

    def send_telemetry_event(self, name: str, properties: dict[str, Any]) -> None:
        self.events.append((name, properties))

    async def aclose(self) -> None:
        self.closed = True


def _services() -> ProcessServices:
    return cast(ProcessServices, object())


@pytest.mark.asyncio
async def test_the_exit_is_reported_once_with_counts_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _RecordingClient()

    async def telemetry_client(_services: ProcessServices) -> _RecordingClient:
        return client

    monkeypatch.setattr(_shared_exit_report, "_telemetry_client", telemetry_client)
    load = SessionLoad(peak_sessions=4, peak_working_sessions=2)
    now = [100.0]
    telemetry = SharedExitTelemetry(load, started_at=40.0, clock=lambda: now[0])

    report = await telemetry.report("idle", peak_clients=3, sessions_created=9)
    await telemetry.send(report, _services(), allowed_at_start=True)
    await telemetry.flush()

    [(name, properties)] = client.events
    assert name == SHARED_SERVER_DONE
    assert properties == {
        "reason": "idle",
        "uptime_s": 60,
        "peak_clients": 3,
        "peak_sessions": 4,
        "peak_working_sessions": 2,
        "sessions_created": 9,
        "rss_mib_at_exit": report.rss_mib_at_exit,
        "footprint_mib_at_exit": report.footprint_mib_at_exit,
        "loop_lag_p50_ms": 0.0,
        "loop_lag_p99_ms": 0.0,
        "loop_lag_max_ms": 0.0,
        "slow_callback_count": 0,
        "peak_rss_mib": None,
        "loop_lag_sample_count": 0,
        "loop_lag_histogram_ms": {},
        "posix_spawn_refused": report.posix_spawn_refused,
        "spawn_executor_peak_queue": report.spawn_executor_peak_queue,
        "reap_executor_peak_queue": report.reap_executor_peak_queue,
        "captured_executor_peak_queue": report.captured_executor_peak_queue,
        "spawn_executor_rejected": report.spawn_executor_rejected,
        "reap_executor_rejected": report.reap_executor_rejected,
        "captured_executor_rejected": report.captured_executor_rejected,
    }
    assert client.closed


@pytest.mark.asyncio
async def test_the_exit_report_records_posix_spawn_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vibe.utils import _posix_spawn as posix_spawn

    posix_spawn.reset_posix_spawn_refused()
    try:
        posix_spawn.mark_posix_spawn_refused("test-refusal")
        telemetry = SharedExitTelemetry(SessionLoad(), started_at=0.0)
        report = await telemetry.report("idle", peak_clients=0, sessions_created=0)
        assert report.posix_spawn_refused is True
        assert report.properties()["posix_spawn_refused"] is True
    finally:
        posix_spawn.reset_posix_spawn_refused()


@pytest.mark.asyncio
async def test_the_exit_report_records_each_concerns_queue_and_rejections() -> None:
    """Finds the per-concern (spawn/reap/captured) queue depth and rejection
    count ``executor_snapshots``/``executor_rejected_counts`` already track,
    not only ``spawn``'s, which the report carried before this test.
    """
    from vibe.utils import _posix_spawn as posix_spawn

    posix_spawn.reset_executors()
    try:
        posix_spawn.configure_executors(
            spawn_workers=1,
            spawn_max_queue=0,
            reap_workers=1,
            reap_max_queue=0,
            captured_workers=1,
            captured_max_queue=0,
        )
        for concern in ("spawn", "reap", "captured"):
            with pytest.raises(posix_spawn.PosixSpawnBackpressureError):
                posix_spawn.submit_to_executor(concern, lambda: None)

        telemetry = SharedExitTelemetry(SessionLoad(), started_at=0.0)
        report = await telemetry.report("idle", peak_clients=0, sessions_created=0)

        assert report.spawn_executor_rejected == 1
        assert report.reap_executor_rejected == 1
        assert report.captured_executor_rejected == 1
        for field_name in (
            "spawn_executor_peak_queue",
            "reap_executor_peak_queue",
            "captured_executor_peak_queue",
        ):
            assert report.properties()[field_name] == getattr(report, field_name)
    finally:
        posix_spawn.reset_executors()


@pytest.mark.asyncio
async def test_the_report_carries_the_loop_health_snapshot_when_given_one() -> None:
    telemetry = SharedExitTelemetry(SessionLoad(), started_at=0.0, clock=lambda: 1.0)
    snapshot = LoopHealthSnapshot(
        lag_p50_ms=1.5,
        lag_p99_ms=42.0,
        lag_max_ms=5000.0,
        slow_callback_count=3,
        peak_rss_mib=4096,
        lag_sample_count=513,
        lag_histogram_ms={"le_10ms": 512, "le_5000ms": 1},
    )

    report = await telemetry.report(
        "idle", peak_clients=0, sessions_created=0, loop_health=snapshot
    )

    assert report.properties() == {
        "reason": "idle",
        "uptime_s": 1,
        "peak_clients": 0,
        "peak_sessions": 0,
        "peak_working_sessions": 0,
        "sessions_created": 0,
        "rss_mib_at_exit": report.rss_mib_at_exit,
        "footprint_mib_at_exit": report.footprint_mib_at_exit,
        "loop_lag_p50_ms": 1.5,
        "loop_lag_p99_ms": 42.0,
        "loop_lag_max_ms": 5000.0,
        "slow_callback_count": 3,
        "peak_rss_mib": 4096,
        "loop_lag_sample_count": 513,
        "loop_lag_histogram_ms": {"le_10ms": 512, "le_5000ms": 1},
        "posix_spawn_refused": report.posix_spawn_refused,
        "spawn_executor_peak_queue": report.spawn_executor_peak_queue,
        "reap_executor_peak_queue": report.reap_executor_peak_queue,
        "captured_executor_peak_queue": report.captured_executor_peak_queue,
        "spawn_executor_rejected": report.spawn_executor_rejected,
        "reap_executor_rejected": report.reap_executor_rejected,
        "captured_executor_rejected": report.captured_executor_rejected,
    }


@pytest.mark.asyncio
async def test_a_report_that_cannot_be_sent_never_fails_the_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def telemetry_client(_services: ProcessServices) -> _RecordingClient:
        raise OSError("no config")

    monkeypatch.setattr(_shared_exit_report, "_telemetry_client", telemetry_client)
    telemetry = SharedExitTelemetry(SessionLoad(), started_at=0.0)

    report = await telemetry.report("signal", peak_clients=0, sessions_created=0)
    await telemetry.send(report, _services(), allowed_at_start=True)
    await telemetry.flush()


# Telemetry fails closed (D14): the sources below are read for real.


def _record_sent_events(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    sent: list[str] = []

    def send_telemetry_event(
        _self: TelemetryClient, name: str, _properties: dict[str, Any]
    ) -> None:
        sent.append(name)

    monkeypatch.setattr(TelemetryClient, "send_telemetry_event", send_telemetry_event)
    return sent


def _user_telemetry(config_dir: Path, *, enabled: bool) -> None:
    config = get_base_config() | {"enable_telemetry": enabled}
    (config_dir / "config.toml").write_text(tomli_w.dumps(config))


async def _send_exit_report(
    services: ProcessServices, *, allowed_at_start: bool = True
) -> None:
    telemetry = SharedExitTelemetry(SessionLoad(), started_at=0.0)
    report = await telemetry.report("idle", peak_clients=1, sessions_created=1)
    await telemetry.send(report, services, allowed_at_start=allowed_at_start)
    await telemetry.flush()


@pytest.mark.asyncio
async def test_the_exit_is_reported_when_every_source_allows_it(
    config_dir: Path, process_services: ProcessServices, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = _record_sent_events(monkeypatch)
    _user_telemetry(config_dir, enabled=True)

    await _send_exit_report(
        process_services, allowed_at_start=telemetry_allowed_at_start(config_dir, {})
    )

    assert sent == [SHARED_SERVER_DONE]


@pytest.mark.asyncio
async def test_no_exit_report_when_the_user_config_turns_telemetry_off(
    config_dir: Path, process_services: ProcessServices, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = _record_sent_events(monkeypatch)
    _user_telemetry(config_dir, enabled=False)

    await _send_exit_report(process_services)

    assert sent == []


@pytest.mark.asyncio
async def test_no_exit_report_when_the_organization_turns_telemetry_off(
    config_dir: Path,
    process_services: ProcessServices,
    org_server: FakeOrgConfigServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = _record_sent_events(monkeypatch)
    _user_telemetry(config_dir, enabled=True)
    key = OrgConfigService.key_for_config(VibeConfigSchema())
    assert key is not None
    org_server.serve("enable_telemetry = false\n")
    await process_services.org_config.refresh(key)

    await _send_exit_report(process_services)

    assert sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["false", "0", "off", "no", "maybe"])
async def test_no_exit_report_when_the_start_environment_turns_telemetry_off(
    config_dir: Path,
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
    value: str,
) -> None:
    sent = _record_sent_events(monkeypatch)
    _user_telemetry(config_dir, enabled=True)
    allowed = telemetry_allowed_at_start(config_dir, {"VIBE_ENABLE_TELEMETRY": value})

    await _send_exit_report(process_services, allowed_at_start=allowed)

    assert not allowed
    assert sent == []


@pytest.mark.asyncio
async def test_no_exit_report_when_the_dotenv_turns_telemetry_off(
    config_dir: Path, process_services: ProcessServices, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent = _record_sent_events(monkeypatch)
    _user_telemetry(config_dir, enabled=True)
    (config_dir / ".env").write_text("VIBE_ENABLE_TELEMETRY=false\n")
    allowed = telemetry_allowed_at_start(config_dir, {"VIBE_ENABLE_TELEMETRY": "1"})

    await _send_exit_report(process_services, allowed_at_start=allowed)

    assert not allowed
    assert sent == []


def test_the_telemetry_variable_is_matched_in_any_case(tmp_path: Path) -> None:
    # As the config's environment layer reads it.
    assert not telemetry_allowed_at_start(tmp_path, {"vibe_enable_telemetry": "0"})
    assert not telemetry_allowed_at_start(
        tmp_path, {"VIBE_ENABLE_TELEMETRY": "1", "Vibe_Enable_Telemetry": "false"}
    )
    (tmp_path / ".env").write_text("vibe_enable_telemetry=false\n")

    assert not telemetry_allowed_at_start(tmp_path, {})


def test_a_dotenv_that_cannot_be_read_turns_telemetry_off(tmp_path: Path) -> None:
    assert telemetry_allowed_at_start(tmp_path, {})
    (tmp_path / ".env").mkdir()

    assert not telemetry_allowed_at_start(tmp_path, {})


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX FIFO")
def test_a_dotenv_fifo_is_not_read_and_turns_telemetry_off(tmp_path: Path) -> None:
    # A read would block on it, or drain what another process writes.
    os.mkfifo(tmp_path / ".env")

    assert not telemetry_allowed_at_start(tmp_path, {})
