"""The app server's event loop heartbeat, per-loop slow-callback timing, and
the lag/RSS/session instruments it binds to ``ProcessOtel``'s own meter.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
import contextvars
from dataclasses import dataclass
import functools
import os
import threading
import time
from types import SimpleNamespace
from typing import Any, cast
import weakref

from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
import pytest

from tests.stubs.fake_agent_server import private_socket_path
from vibe.app_server import _event_loop_health
from vibe.app_server._event_loop_health import (
    EventLoopHeartbeat,
    LoopHealth,
    LoopScheduling,
)
from vibe.app_server._open_sessions import OpenSessions
from vibe.app_server._otel import ProcessOtel, _ExportTarget
from vibe.core.config import OtelRedactionMode
from vibe.core.config.otel import OtelConfig

_OTEL_ENDPOINT = "https://otel.example:4318"


@pytest.fixture(autouse=True)
def _no_shared_rss_sampler(monkeypatch: pytest.MonkeyPatch) -> None:
    # A test elsewhere in this worker can leave its sampler attached: start from none.
    monkeypatch.setattr(_event_loop_health, "_shared_rss_sampler", None)


def _otel_config() -> OtelConfig:
    return OtelConfig.model_validate({
        "enable_telemetry": True,
        "enable_otel": True,
        "otel_endpoint": _OTEL_ENDPOINT,
        "otel_redaction": OtelRedactionMode.DEFAULT,
        "mistral_provider": None,
    })


def _configured_otel() -> ProcessOtel:
    otel = ProcessOtel()
    otel._configure(
        _otel_config(),
        target=_ExportTarget(_OTEL_ENDPOINT),
        span_exporter=InMemorySpanExporter(),
    )
    return otel


def _metric_names(data: object) -> set[str]:
    return {
        metric.name
        for rm in data.resource_metrics  # type: ignore[attr-defined]
        for sm in rm.scope_metrics
        for metric in sm.metrics
    }


def _gauge_values(data: object, name: str) -> list[float]:
    for rm in data.resource_metrics:  # type: ignore[attr-defined]
        for sm in rm.scope_metrics:
            for metric in sm.metrics:
                if metric.name == name:
                    return [point.value for point in metric.data.data_points]
    return []


@dataclass
class _FakeChannel:
    root: object | None

    def held_root(self) -> object | None:
        return self.root


@dataclass
class _FakeOpenSessions:
    open_channels: list[_FakeChannel]

    def channels(self) -> tuple[_FakeChannel, ...]:
        return tuple(self.open_channels)

    def parked_sessions(self) -> dict[str, Any]:
        return {}


def _as_open_sessions(sessions: _FakeOpenSessions) -> OpenSessions:
    return cast(OpenSessions, sessions)


def _blocks_for(seconds: float) -> None:
    time.sleep(seconds)


@pytest.mark.asyncio
async def test_a_callback_that_blocks_past_the_threshold_is_logged(caplog) -> None:
    health = LoopHealth()
    health.start()
    try:
        loop = asyncio.get_running_loop()
        with caplog.at_level("WARNING"):
            loop.call_soon(_blocks_for, 0.15)
            await asyncio.sleep(0.25)

        assert "Slow event loop callback" in caplog.text
    finally:
        health.close()


@pytest.mark.asyncio
async def test_a_callback_under_the_threshold_logs_nothing(caplog) -> None:
    health = LoopHealth()
    health.start()
    try:
        loop = asyncio.get_running_loop()
        with caplog.at_level("WARNING"):
            loop.call_soon(lambda: None)
            await asyncio.sleep(0.05)

        assert "Slow event loop callback" not in caplog.text
    finally:
        health.close()


@pytest.mark.asyncio
async def test_a_slow_task_wrapped_coroutine_is_logged_with_its_name(caplog) -> None:
    health = LoopHealth()
    health.start()
    try:

        async def _slow() -> None:
            time.sleep(0.15)

        with caplog.at_level("WARNING"):
            task = asyncio.create_task(_slow(), name="slow-task")
            await task

        assert "Slow event loop callback" in caplog.text
        assert "task slow-task" in caplog.text
    finally:
        health.close()


@pytest.mark.asyncio
async def test_a_callback_scheduled_through_call_later_is_timed_once_not_twice(
    caplog,
) -> None:
    health = LoopHealth()
    health.start()
    try:
        loop = asyncio.get_running_loop()
        with caplog.at_level("WARNING"):
            loop.call_later(0.0, _blocks_for, 0.15)
            await asyncio.sleep(0.25)

        assert caplog.text.count("Slow event loop callback") == 1
    finally:
        health.close()


@pytest.mark.asyncio
async def test_install_and_uninstall_restore_the_loops_own_methods() -> None:
    loop = asyncio.get_running_loop()
    original_call_soon = loop.call_soon
    original_call_at = loop.call_at
    original_call_soon_threadsafe = loop.call_soon_threadsafe

    scheduling = LoopScheduling(loop, on_slow=lambda *_a: None)
    assert scheduling.install()
    assert loop.call_soon != original_call_soon
    assert loop.call_at != original_call_at

    scheduling.uninstall()

    assert loop.call_soon == original_call_soon
    assert loop.call_at == original_call_at
    assert loop.call_soon_threadsafe == original_call_soon_threadsafe


@pytest.mark.asyncio
async def test_a_slow_add_reader_callback_is_logged_and_counted(caplog) -> None:
    health = LoopHealth()
    health.start()
    read_fd, write_fd = os.pipe()
    try:
        os.set_blocking(read_fd, False)
        loop = asyncio.get_running_loop()
        done = loop.create_future()

        def _on_readable() -> None:
            os.read(read_fd, 1024)
            loop.remove_reader(read_fd)
            time.sleep(0.15)
            if not done.done():
                done.set_result(None)

        loop.add_reader(read_fd, _on_readable)
        os.write(write_fd, b"x")

        with caplog.at_level("WARNING"):
            await asyncio.wait_for(done, timeout=2.0)

        assert "Slow event loop callback" in caplog.text
        assert health._slow_callback_count == 1
    finally:
        os.close(write_fd)
        os.close(read_fd)
        health.close()


@pytest.mark.asyncio
async def test_a_slow_unix_socket_transport_read_callback_is_logged_and_counted(
    caplog,
) -> None:
    """``_SelectorTransport._add_reader``/``_add_writer`` (every socket
    transport, including the shared app server's own Unix-socket IPC) call
    ``self._loop._add_reader``/``_add_writer`` directly, bypassing the
    public ``add_reader``/``add_writer`` entirely. A raw ``Protocol`` (not
    the ``StreamReader``/``StreamWriter`` wrapper, whose own
    ``data_received`` never blocks) puts the slow work synchronously inside
    the transport's read-ready callback itself, the exact call the public
    methods never see.
    """
    health = LoopHealth()
    health.start()
    try:
        loop = asyncio.get_running_loop()
        done = loop.create_future()

        class _SlowServerProtocol(asyncio.Protocol):
            def data_received(self, data: bytes) -> None:
                time.sleep(0.15)
                if not done.done():
                    done.set_result(None)

        with private_socket_path() as socket_path:
            server = await loop.create_unix_server(
                _SlowServerProtocol, path=str(socket_path)
            )
            try:
                transport, _protocol = await loop.create_unix_connection(
                    asyncio.Protocol, path=str(socket_path)
                )
                try:
                    transport.write(b"x")
                    with caplog.at_level("WARNING"):
                        await asyncio.wait_for(done, timeout=2.0)
                finally:
                    transport.close()

                assert "Slow event loop callback" in caplog.text
                assert caplog.text.count("Slow event loop callback") == 1
                assert health._slow_callback_count == 1
            finally:
                server.close()
                await server.wait_closed()
    finally:
        health.close()


@pytest.mark.asyncio
async def test_a_reader_callback_given_a_context_runs_timed_inside_it(caplog) -> None:
    """``_SelectorTransport._add_reader``/``_add_writer`` always pass their
    own ``context=self._context`` through to ``self._loop._add_reader``/
    ``_add_writer`` on Python 3.15+ (earlier versions never pass one at
    all). The wrapper must accept and honor an explicit ``context`` either
    way: forwarding it when the real method can take it, and running the
    timed callback inside it by hand otherwise, so a reader callback still
    runs, is timed, and sees its own context var regardless of which of
    those two paths this interpreter takes.
    """
    health = LoopHealth()
    health.start()
    read_fd, write_fd = os.pipe()
    var: contextvars.ContextVar[str] = contextvars.ContextVar("var")
    var.set("seen-in-context")
    ctx = contextvars.copy_context()
    seen: list[str] = []
    try:
        os.set_blocking(read_fd, False)
        loop = asyncio.get_running_loop()
        done = loop.create_future()

        def _on_readable() -> None:
            os.read(read_fd, 1024)
            loop.remove_reader(read_fd)
            seen.append(var.get())
            time.sleep(0.15)
            if not done.done():
                done.set_result(None)

        loop._add_reader(read_fd, _on_readable, context=ctx)  # type: ignore[call-arg]
        os.write(write_fd, b"x")

        with caplog.at_level("WARNING"):
            await asyncio.wait_for(done, timeout=2.0)

        assert seen == ["seen-in-context"]
        assert "Slow event loop callback" in caplog.text
        assert health._slow_callback_count == 1
    finally:
        os.close(write_fd)
        os.close(read_fd)
        health.close()


def test_a_real_context_parameter_is_forwarded_not_run_manually() -> None:
    """When the loop's real ``_add_reader``/``_add_writer`` declare a
    ``context`` parameter (Python 3.15+), ``_wrap_fd_callback`` must forward
    the caller's context to it rather than applying the context itself:
    the real method's own ``Handle`` is what actually runs the callback
    inside that context, so forwarding (not a manual ``context.run``) is
    what exercises that path.
    """

    class _FakeLoopWithRealContext:
        def __init__(self) -> None:
            self.call_soon = lambda callback, *args, context=None: callback(*args)
            self.call_soon_threadsafe = lambda callback, *args, context=None: callback(
                *args
            )
            self.call_at = lambda when, callback, *args, context=None: callback(*args)
            self.received_context: object = None

        def _add_reader(
            self,
            fd: int,
            callback: Callable[..., object],
            *args: object,
            context: contextvars.Context | None = None,
        ) -> object:
            self.received_context = context
            if context is None:
                return callback(*args)
            return context.run(callback, *args)

        def _add_writer(
            self,
            fd: int,
            callback: Callable[..., object],
            *args: object,
            context: contextvars.Context | None = None,
        ) -> object:
            return self._add_reader(fd, callback, *args, context=context)

    loop = cast(asyncio.AbstractEventLoop, _FakeLoopWithRealContext())
    slow_calls: list[tuple[float, str]] = []
    scheduling = LoopScheduling(
        loop, on_slow=lambda took, description: slow_calls.append((took, description))
    )
    assert scheduling.install()

    var: contextvars.ContextVar[str] = contextvars.ContextVar("var")
    var.set("native-forward")
    ctx = contextvars.copy_context()
    seen: list[str] = []

    def _callback() -> None:
        seen.append(var.get())
        time.sleep(0.15)

    cast(Any, loop)._add_reader(1, _callback, context=ctx)

    assert cast(Any, loop).received_context is ctx
    assert seen == ["native-forward"]
    assert len(slow_calls) == 1


def test_fd_callback_accepts_context_is_false_for_a_kwargs_only_override() -> None:
    assert (
        _event_loop_health._fd_callback_accepts_context(
            lambda fd, callback, *args, **kwargs: None
        )
        is False
    )


class _NoWeakrefLoop:
    __slots__ = (
        "call_soon",
        "call_soon_threadsafe",
        "call_at",
        "_add_reader",
        "_add_writer",
    )


def test_a_loop_that_cannot_be_weakly_referenced_falls_back_to_no_op(caplog) -> None:
    loop = cast(asyncio.AbstractEventLoop, _NoWeakrefLoop())
    scheduling = LoopScheduling(loop, on_slow=lambda *_a: None)

    with caplog.at_level("WARNING"):
        installed = scheduling.install()

    assert installed is False
    assert "cannot be weakly referenced" in caplog.text


def test_a_discarded_loop_is_collected_without_gc_collect() -> None:
    class _MinimalLoop:
        pass

    loop = cast(asyncio.AbstractEventLoop, _MinimalLoop())
    _event_loop_health._get_or_create_installation(loop)
    loop_is_alive = weakref.ref(loop)

    del loop

    assert loop_is_alive() is None


@pytest.mark.asyncio
async def test_two_loop_health_instances_on_the_same_loop_share_one_installation() -> (
    None
):
    loop = asyncio.get_running_loop()
    original = {name: getattr(loop, name) for name in LoopScheduling._METHOD_NAMES}

    health_a = LoopHealth()
    health_b = LoopHealth()
    health_a.start()
    health_b.start()

    done = loop.create_future()

    def _slow() -> None:
        time.sleep(0.15)
        if not done.done():
            done.set_result(None)

    loop.call_soon(_slow)
    await done

    assert health_a._slow_callback_count == 1
    assert health_b._slow_callback_count == 1

    health_a.close()

    done2 = loop.create_future()

    def _slow_again() -> None:
        time.sleep(0.15)
        if not done2.done():
            done2.set_result(None)

    loop.call_soon(_slow_again)
    await done2

    # A detached: unchanged. B still attached: recorded exactly once more,
    # not double-counted by any leftover wrapper layer from A.
    assert health_a._slow_callback_count == 1
    assert health_b._slow_callback_count == 2

    health_b.close()

    restored = {name: getattr(loop, name) for name in LoopScheduling._METHOD_NAMES}
    assert restored == original


class _FakeLoop:
    def __init__(self) -> None:
        self.scheduled: list[tuple[float, Any]] = []

    def call_later(self, delay: float, callback: Any, *args: Any) -> None:
        self.scheduled.append((delay, callback))


def _as_loop(fake: _FakeLoop) -> asyncio.AbstractEventLoop:
    return cast(asyncio.AbstractEventLoop, fake)


def test_the_heartbeat_reports_lag_past_its_tick_interval() -> None:
    recorded: list[float] = []
    clock = iter([0.2, 0.5]).__next__
    heartbeat = EventLoopHeartbeat(tick_s=0.2, clock=clock, on_lag=recorded.append)
    loop = _as_loop(_FakeLoop())
    heartbeat._last_tick = 0.0

    heartbeat._tick(loop)
    heartbeat._tick(loop)

    assert recorded == [pytest.approx(0.1)]


def test_the_heartbeat_reports_nothing_when_on_time() -> None:
    recorded: list[float] = []
    clock = iter([0.2, 0.4]).__next__
    heartbeat = EventLoopHeartbeat(tick_s=0.2, clock=clock, on_lag=recorded.append)
    loop = _as_loop(_FakeLoop())
    heartbeat._last_tick = 0.0

    heartbeat._tick(loop)
    heartbeat._tick(loop)

    assert recorded == []


def test_the_heartbeat_reschedules_even_when_on_lag_raises(caplog) -> None:
    def boom(_lag: float) -> None:
        raise RuntimeError("boom")

    clock = iter([0.2, 0.5]).__next__
    heartbeat = EventLoopHeartbeat(tick_s=0.2, clock=clock, on_lag=boom)
    fake = _FakeLoop()
    loop = _as_loop(fake)
    heartbeat._last_tick = 0.0

    with caplog.at_level("WARNING"):
        heartbeat._tick(loop)
        heartbeat._tick(loop)

    assert "Event loop heartbeat tick failed" in caplog.text
    assert len(fake.scheduled) == 2


def test_the_heartbeat_reschedules_even_when_on_tick_raises(caplog) -> None:
    def boom() -> None:
        raise RuntimeError("boom")

    clock = iter([0.2, 0.4]).__next__
    heartbeat = EventLoopHeartbeat(tick_s=0.2, clock=clock, on_tick=boom)
    fake = _FakeLoop()
    loop = _as_loop(fake)
    heartbeat._last_tick = 0.0

    with caplog.at_level("WARNING"):
        heartbeat._tick(loop)

    assert "Event loop heartbeat tick failed" in caplog.text
    assert len(fake.scheduled) == 1


def test_loop_health_start_is_idempotent_and_close_restores_the_loop() -> None:
    health = LoopHealth(open_sessions=_as_open_sessions(_FakeOpenSessions([])))

    async def run() -> None:
        loop = asyncio.get_running_loop()
        original_call_at = loop.call_at
        health.start()
        health.start()
        assert loop.call_at != original_call_at
        health.close()
        assert loop.call_at == original_call_at

    asyncio.run(run())


def test_instruments_bind_lazily_once_process_otel_is_configured() -> None:
    health = LoopHealth(otel=None)
    health._maybe_bind_instruments()
    assert health._instruments is None

    otel = _configured_otel()
    assert otel.meter is not None
    health.otel = otel

    health._maybe_bind_instruments()

    assert health._instruments is not None


def test_instruments_bound_to_process_otels_meter_read_back_through_its_reader() -> (
    None
):
    otel = _configured_otel()
    sessions = _FakeOpenSessions([_FakeChannel(object()), _FakeChannel(object())])
    health = LoopHealth(open_sessions=_as_open_sessions(sessions), otel=otel)
    health.cached_rss_mib = 777

    health._maybe_bind_instruments()
    health._on_lag(0.05)
    health._update_cached_live_sessions()

    assert otel.metric_reader is not None
    data = otel.metric_reader.get_metrics_data()
    names = _metric_names(data)

    assert "mistral_ai.vibe.app_server.event_loop.lag" in names
    assert "mistral_ai.vibe.app_server.process.memory.rss" in names
    assert "mistral_ai.vibe.app_server.sessions.live" in names
    assert _gauge_values(data, "mistral_ai.vibe.app_server.process.memory.rss") == [
        777 * 1024 * 1024
    ]
    assert _gauge_values(data, "mistral_ai.vibe.app_server.sessions.live") == [2]


def test_snapshot_reports_percentiles_count_and_peak_rss() -> None:
    health = LoopHealth()
    for lag in (0.01, 0.02, 0.03, 0.04, 2.0):
        health._on_lag(lag)
    health._slow_callback_count = 3
    health._peak_rss_mib = 4096

    snapshot = health.snapshot()

    assert snapshot.lag_max_ms == pytest.approx(2000.0)
    assert snapshot.slow_callback_count == 3
    assert snapshot.peak_rss_mib == 4096
    assert 0.0 < snapshot.lag_p50_ms < snapshot.lag_p99_ms <= snapshot.lag_max_ms
    assert snapshot.lag_sample_count == 5
    assert snapshot.lag_histogram_ms == {
        "le_10ms": 1,
        "le_50ms": 3,
        "le_100ms": 0,
        "le_250ms": 0,
        "le_500ms": 0,
        "le_1000ms": 0,
        "le_5000ms": 1,
        "over_5000ms": 0,
    }


def test_the_lifetime_max_and_histogram_outlive_the_recent_lag_window() -> None:
    stats = _event_loop_health._LoopLagStats(capacity=512)
    stats.record(5.0)
    for _ in range(512):
        stats.record(0.001)

    p50, p99 = stats.percentiles()

    assert p50 == pytest.approx(0.001)
    assert p99 == pytest.approx(0.001)
    assert stats.max_s == pytest.approx(5.0)
    assert stats.count == 513
    assert stats.histogram_ms() == {
        "le_10ms": 512,
        "le_50ms": 0,
        "le_100ms": 0,
        "le_250ms": 0,
        "le_500ms": 0,
        "le_1000ms": 0,
        "le_5000ms": 1,
        "over_5000ms": 0,
    }


def test_the_stall_dumper_only_cancels_once_every_owner_has_disabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    import faulthandler

    monkeypatch.setattr(_event_loop_health, "VIBE_HOME", SimpleNamespace(path=tmp_path))
    calls: list[str] = []
    monkeypatch.setattr(
        faulthandler, "dump_traceback_later", lambda *a, **k: calls.append("arm")
    )
    monkeypatch.setattr(
        faulthandler, "cancel_dump_traceback_later", lambda: calls.append("cancel")
    )

    dumper = _event_loop_health._StallDumper()
    owner_a, owner_b = object(), object()
    dumper.enable(owner_a)
    dumper.enable(owner_b)
    dumper.rearm(owner_a, 2.0)

    dumper.disable(owner_a)
    assert "cancel" not in calls

    dumper.disable(owner_b)
    assert calls[-1] == "cancel"


def test_rss_sampler_samples_on_its_own_thread_until_stopped() -> None:
    samples: list[int] = []
    sampler = _event_loop_health._attach_rss_sampler(
        samples.append, interval_s=0.01, sample=lambda: 42
    )
    try:
        for _ in range(200):
            if samples:
                break
            time.sleep(0.01)
        assert samples[:1] == [42]
    finally:
        _event_loop_health._detach_rss_sampler(sampler, samples.append)

    count_after_stop = len(samples)
    time.sleep(0.05)
    assert len(samples) == count_after_stop


def test_two_loop_healths_share_one_rss_sampler_thread() -> None:
    samples_a: list[int] = []
    samples_b: list[int] = []

    sampler_a = _event_loop_health._attach_rss_sampler(
        samples_a.append, interval_s=0.01, sample=lambda: 7
    )
    sampler_b = _event_loop_health._attach_rss_sampler(
        samples_b.append, interval_s=10.0, sample=lambda: 999
    )
    try:
        assert sampler_a is sampler_b

        for _ in range(200):
            if samples_a and samples_b:
                break
            time.sleep(0.01)
        assert samples_a[:1] == [7]
        assert samples_b[:1] == [7]
    finally:
        _event_loop_health._detach_rss_sampler(sampler_a, samples_a.append)
        _event_loop_health._detach_rss_sampler(sampler_b, samples_b.append)

    assert _event_loop_health._shared_rss_sampler is None


def test_the_rss_sampler_logs_if_its_thread_is_still_alive_after_the_join(
    caplog,
) -> None:
    release = threading.Event()

    def _slow_sample() -> int:
        release.wait(5.0)
        return 1

    calls: list[int] = []
    sampler = _event_loop_health._attach_rss_sampler(
        calls.append, interval_s=10.0, sample=_slow_sample, join_timeout_s=0.05
    )
    thread = sampler._thread
    assert thread is not None

    with caplog.at_level("WARNING"):
        _event_loop_health._detach_rss_sampler(sampler, calls.append)

    assert "did not stop" in caplog.text

    release.set()
    thread.join(timeout=2.0)
    assert not thread.is_alive()


def test_close_drops_a_late_rss_sample_that_arrives_after_it_returns() -> None:
    health = LoopHealth(rss_sample_interval_s=10.0, rss_sample=lambda: 1)

    async def run() -> None:
        health.start()
        health.close()

    asyncio.run(run())
    health.cached_rss_mib = None
    health._rss_sampled_at = None

    health._on_rss_sample(999)

    assert health.cached_rss_mib is None
    assert health._rss_sampled_at is None


@pytest.mark.asyncio
async def test_rss_still_updates_when_the_default_executor_is_saturated() -> None:
    loop = asyncio.get_running_loop()
    loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
    started = threading.Event()
    release = threading.Event()

    def _block_the_only_worker() -> None:
        started.set()
        release.wait(5.0)

    blocking_future = loop.run_in_executor(None, _block_the_only_worker)
    for _ in range(200):
        if started.is_set():
            break
        await asyncio.sleep(0.01)
    assert started.is_set()

    samples = iter([111, 222, 333])
    health = LoopHealth(
        rss_sample_interval_s=0.02, rss_sample=lambda: next(samples, 333)
    )
    health.start()
    try:
        for _ in range(200):
            if health.cached_rss_mib is not None:
                break
            await asyncio.sleep(0.01)
        assert health.cached_rss_mib == 111
        assert health.rss_sample_age_s is not None
    finally:
        health.close()
        release.set()
        await blocking_future


def test_the_stall_log_rotates_past_its_size_cap(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.setattr(_event_loop_health, "VIBE_HOME", SimpleNamespace(path=tmp_path))
    monkeypatch.setattr(_event_loop_health, "_STALL_LOG_MAX_BYTES", 8)
    dumper = _event_loop_health._StallDumper()

    assert dumper._open_log()
    log = dumper._log
    assert log is not None
    log.write("well past the cap")
    log.flush()

    dumper._rotate_if_needed()

    backup = tmp_path / (_event_loop_health._STALL_LOG_NAME + ".1")
    assert backup.exists()
    assert backup.stat().st_size > 0
    assert dumper._log is not None
    assert os.fstat(dumper._log.fileno()).st_size == 0


def test_rearm_arms_the_dump_against_the_post_rotation_log_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    import faulthandler

    monkeypatch.setattr(_event_loop_health, "VIBE_HOME", SimpleNamespace(path=tmp_path))
    monkeypatch.setattr(_event_loop_health, "_STALL_LOG_MAX_BYTES", 8)
    armed_files: list[Any] = []
    monkeypatch.setattr(
        faulthandler,
        "dump_traceback_later",
        lambda *_a, file=None, **_k: armed_files.append(file),
    )
    monkeypatch.setattr(faulthandler, "cancel_dump_traceback_later", lambda: None)

    dumper = _event_loop_health._StallDumper()
    owner = object()
    dumper.enable(owner)

    dumper.rearm(owner, 2.0)
    assert dumper._log is not None
    dumper._log.write("well past the cap")
    dumper._log.flush()

    dumper.rearm(owner, 2.0)

    assert len(armed_files) == 2
    armed_file = armed_files[-1]
    assert armed_file is dumper._log
    assert not armed_file.closed


def test_a_stall_log_open_failure_does_not_retry_or_rewarn_every_tick(
    monkeypatch: pytest.MonkeyPatch, tmp_path, caplog
) -> None:
    """``rearm`` is called on every heartbeat tick (every 200ms by default)
    while stall dumps are enabled. A ``VIBE_HOME`` an app server can never
    write to (a read-only filesystem, a permission error) must not retry the
    failing open and re-log a warning on every single tick forever.
    """
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory")
    monkeypatch.setattr(_event_loop_health, "VIBE_HOME", SimpleNamespace(path=blocker))

    dumper = _event_loop_health._StallDumper()
    owner = object()
    dumper.enable(owner)

    with caplog.at_level("WARNING"):
        for _ in range(5):
            dumper.rearm(owner, 2.0)

    assert caplog.text.count("Could not open the event loop stall log.") == 1


class _ProactorLikeLoop:
    """Stands in for a Windows ``ProactorEventLoop``: it has ``call_soon``,
    ``call_soon_threadsafe`` and ``call_at`` like every loop, but no private
    ``_add_reader``/``_add_writer`` at all, since it has no selector to feed
    readiness callbacks through.
    """

    def call_soon(
        self, callback: Callable[..., object], *args: object, context: object = None
    ) -> object:
        return callback(*args)

    def call_soon_threadsafe(
        self, callback: Callable[..., object], *args: object, context: object = None
    ) -> object:
        return callback(*args)

    def call_at(
        self,
        when: float,
        callback: Callable[..., object],
        *args: object,
        context: object = None,
    ) -> object:
        return callback(*args)


def test_a_loop_missing_private_reader_writer_still_gets_call_soon_timing() -> None:
    """A loop missing ``_add_reader``/``_add_writer`` must still install
    timing for the methods it does have. The previous implementation built
    every wrapped method from one dict comprehension over ``_METHOD_NAMES``:
    the first missing attribute raised ``AttributeError`` and aborted the
    whole installation, so such a loop silently lost ``call_soon`` slow-
    callback logging too, not just the I/O-readiness logging it can't have.
    """
    loop = cast(asyncio.AbstractEventLoop, _ProactorLikeLoop())
    slow: list[tuple[float, str]] = []
    scheduling = LoopScheduling(
        loop, on_slow=lambda took, desc: slow.append((took, desc))
    )

    installed = scheduling.install()
    assert installed is True

    loop.call_soon(lambda: time.sleep(0.12))

    assert len(slow) == 1
    scheduling.uninstall()


def test_the_cached_session_gauge_is_unset_until_the_first_tick_updates_it() -> None:
    """The sessions-live gauge callback can run on an arbitrary OpenTelemetry
    metric-reader thread, so it must never call ``live_session_count`` on
    ``open_sessions`` directly: that touches state the app server's own loop
    mutates. It must instead read a value the loop's own heartbeat tick
    cached, and only that tick may refresh it.
    """
    otel = _configured_otel()
    sessions = _FakeOpenSessions([_FakeChannel(object())])
    health = LoopHealth(open_sessions=_as_open_sessions(sessions), otel=otel)
    health._maybe_bind_instruments()

    assert health.cached_live_sessions is None
    data = otel.metric_reader.get_metrics_data()  # type: ignore[union-attr]
    assert (
        data is None
        or _gauge_values(data, "mistral_ai.vibe.app_server.sessions.live") == []
    )

    health._on_tick()

    assert health.cached_live_sessions == 1
    data = otel.metric_reader.get_metrics_data()  # type: ignore[union-attr]
    assert _gauge_values(data, "mistral_ai.vibe.app_server.sessions.live") == [1]


def test_a_stall_log_open_failure_recovers_after_the_cooldown_elapses(
    monkeypatch: pytest.MonkeyPatch, tmp_path, caplog
) -> None:
    """A transient open failure (a full disk at startup, a momentarily
    read-only mount) must not disable stall logging for the life of the
    process: once the cooldown elapses and the underlying problem clears,
    the next ``rearm`` must reopen the log and log a recovery line, with no
    extra warnings logged while the cooldown is still running.
    """
    monkeypatch.setattr(_event_loop_health, "_STALL_LOG_OPEN_RETRY_COOLDOWN_S", 60.0)
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory")
    monkeypatch.setattr(_event_loop_health, "VIBE_HOME", SimpleNamespace(path=blocker))

    clock_state = {"now": 1000.0}
    dumper = _event_loop_health._StallDumper(clock=lambda: clock_state["now"])
    owner = object()
    dumper.enable(owner)

    with caplog.at_level("WARNING"):
        for _ in range(3):
            dumper.rearm(owner, 2.0)
    assert caplog.text.count("Could not open the event loop stall log.") == 1

    caplog.clear()
    clock_state["now"] += 30.0
    with caplog.at_level("WARNING"):
        dumper.rearm(owner, 2.0)
    assert caplog.text.count("Could not open the event loop stall log.") == 0
    assert dumper._log is None

    real_log_dir = tmp_path / "real"
    monkeypatch.setattr(
        _event_loop_health, "VIBE_HOME", SimpleNamespace(path=real_log_dir)
    )
    clock_state["now"] += 60.0
    caplog.clear()

    with caplog.at_level("INFO"):
        dumper.rearm(owner, 2.0)

    assert dumper._log is not None
    assert caplog.text.count("Could not open the event loop stall log.") == 0
    assert "The event loop stall log is writable again." in caplog.text


class _PartialSetattrFailureLoop:
    """Stands in for a loop that rejects exactly one of the wrapped
    scheduling methods after construction (whatever real-world condition
    would make a single ``setattr`` in the middle of ``_install`` raise
    ``TypeError``), to check that the methods already wrapped before the
    rejection are rolled back rather than left half-installed.
    """

    def __init__(self) -> None:
        self._reject_call_at = False
        self.call_soon = self._real_call_soon
        self.call_soon_threadsafe = self._real_call_soon_threadsafe
        self.call_at = self._real_call_at
        self._reject_call_at = True

    def _real_call_soon(
        self, callback: Callable[..., object], *args: object, context: object = None
    ) -> object:
        return callback(*args)

    def _real_call_soon_threadsafe(
        self, callback: Callable[..., object], *args: object, context: object = None
    ) -> object:
        return callback(*args)

    def _real_call_at(
        self,
        when: float,
        callback: Callable[..., object],
        *args: object,
        context: object = None,
    ) -> object:
        return callback(*args)

    def __setattr__(self, name: str, value: object) -> None:
        if name == "call_at" and self.__dict__.get("_reject_call_at"):
            raise TypeError("call_at cannot be reassigned")
        object.__setattr__(self, name, value)


def test_a_partial_setattr_failure_rolls_back_the_methods_already_wrapped() -> None:
    """``_install`` wraps ``call_soon``, ``call_soon_threadsafe``, and
    ``call_at`` one ``setattr`` at a time. If a loop rejects one of those
    assignments partway through (a real ``__setattr__`` override, not merely
    a missing attribute), the methods it already wrapped before the
    rejection must be restored to their pristine originals, both so
    ``_uninstall`` can still restore the loop later and so a retried
    ``attach`` does not wrap an already-wrapped method a second time.
    """
    loop = cast(asyncio.AbstractEventLoop, _PartialSetattrFailureLoop())
    pristine_call_soon = loop.call_soon
    pristine_call_soon_threadsafe = loop.call_soon_threadsafe

    scheduling = LoopScheduling(loop, on_slow=lambda took, desc: None)
    installed = scheduling.install()

    assert installed is False
    assert loop.call_soon is pristine_call_soon
    assert loop.call_soon_threadsafe is pristine_call_soon_threadsafe

    retry = LoopScheduling(loop, on_slow=lambda took, desc: None)
    retried = retry.install()

    assert retried is False
    assert loop.call_soon is pristine_call_soon
    assert loop.call_soon_threadsafe is pristine_call_soon_threadsafe


class _PartialSetattrAttributeErrorLoop:
    """Like ``_PartialSetattrFailureLoop``, but rejects ``call_at`` with
    ``AttributeError`` instead of ``TypeError``: the shape a C-extension
    loop or a ``__slots__``-based one (uvloop among them) raises when it
    refuses an instance attribute, which ``_install``'s forward loop must
    catch too, not just ``TypeError``.
    """

    def __init__(self) -> None:
        self._reject_call_at = False
        self.call_soon = self._real_call_soon
        self.call_soon_threadsafe = self._real_call_soon_threadsafe
        self.call_at = self._real_call_at
        self._reject_call_at = True

    def _real_call_soon(
        self, callback: Callable[..., object], *args: object, context: object = None
    ) -> object:
        return callback(*args)

    def _real_call_soon_threadsafe(
        self, callback: Callable[..., object], *args: object, context: object = None
    ) -> object:
        return callback(*args)

    def _real_call_at(
        self,
        when: float,
        callback: Callable[..., object],
        *args: object,
        context: object = None,
    ) -> object:
        return callback(*args)

    def __setattr__(self, name: str, value: object) -> None:
        if name == "call_at" and self.__dict__.get("_reject_call_at"):
            raise AttributeError("call_at cannot be reassigned")
        object.__setattr__(self, name, value)


def test_an_attribute_error_from_setattr_also_triggers_rollback() -> None:
    loop = cast(asyncio.AbstractEventLoop, _PartialSetattrAttributeErrorLoop())
    pristine_call_soon = loop.call_soon
    pristine_call_soon_threadsafe = loop.call_soon_threadsafe

    scheduling = LoopScheduling(loop, on_slow=lambda took, desc: None)
    installed = scheduling.install()

    assert installed is False
    assert loop.call_soon is pristine_call_soon
    assert loop.call_soon_threadsafe is pristine_call_soon_threadsafe


class _RollbackAlsoFailsLoop:
    """Like ``_PartialSetattrFailureLoop``, but its rollback is itself
    unreliable: restoring ``call_soon`` to its pristine value also raises,
    so a rollback loop that is not itself exception-safe would propagate
    that failure out of ``_install`` and crash ``attach``/``start`` instead
    of finishing the rollback of every other applied method and returning.
    """

    def __init__(self) -> None:
        self._reject_call_at = False
        self._reject_call_soon_restore = False
        self.call_soon = self._real_call_soon
        self.call_soon_threadsafe = self._real_call_soon_threadsafe
        self.call_at = self._real_call_at
        self._pristine_call_soon = self.call_soon
        self._reject_call_at = True
        self._reject_call_soon_restore = True

    def _real_call_soon(
        self, callback: Callable[..., object], *args: object, context: object = None
    ) -> object:
        return callback(*args)

    def _real_call_soon_threadsafe(
        self, callback: Callable[..., object], *args: object, context: object = None
    ) -> object:
        return callback(*args)

    def _real_call_at(
        self,
        when: float,
        callback: Callable[..., object],
        *args: object,
        context: object = None,
    ) -> object:
        return callback(*args)

    def __setattr__(self, name: str, value: object) -> None:
        if name == "call_at" and self.__dict__.get("_reject_call_at"):
            raise TypeError("call_at cannot be reassigned")
        if (
            name == "call_soon"
            and self.__dict__.get("_reject_call_soon_restore")
            and value is self.__dict__.get("_pristine_call_soon")
        ):
            raise TypeError("call_soon cannot be restored either")
        object.__setattr__(self, name, value)


def test_a_rollback_that_itself_fails_still_restores_the_rest_and_returns() -> None:
    loop = cast(asyncio.AbstractEventLoop, _RollbackAlsoFailsLoop())
    pristine_call_soon_threadsafe = loop.call_soon_threadsafe

    scheduling = LoopScheduling(loop, on_slow=lambda took, desc: None)
    installed = scheduling.install()

    assert installed is False
    assert loop.call_soon_threadsafe is pristine_call_soon_threadsafe


class _AttributeErrorForwardAndRollbackAlsoFailsLoop:
    """The last cell of the forward/rollback failure matrix: the forward
    pass fails with ``AttributeError`` (not ``TypeError``, the shape a
    C-extension or ``__slots__``-based loop raises) and the rollback's own
    restore of an already-applied attribute also fails, with a different
    exception again, so the rollback's catch is not proven only against one
    type.
    """

    def __init__(self) -> None:
        self._reject_call_at = False
        self._reject_call_soon_restore = False
        self.call_soon = self._real_call_soon
        self.call_soon_threadsafe = self._real_call_soon_threadsafe
        self.call_at = self._real_call_at
        self._pristine_call_soon = self.call_soon
        self._reject_call_at = True
        self._reject_call_soon_restore = True

    def _real_call_soon(
        self, callback: Callable[..., object], *args: object, context: object = None
    ) -> object:
        return callback(*args)

    def _real_call_soon_threadsafe(
        self, callback: Callable[..., object], *args: object, context: object = None
    ) -> object:
        return callback(*args)

    def _real_call_at(
        self,
        when: float,
        callback: Callable[..., object],
        *args: object,
        context: object = None,
    ) -> object:
        return callback(*args)

    def __setattr__(self, name: str, value: object) -> None:
        if name == "call_at" and self.__dict__.get("_reject_call_at"):
            raise AttributeError("call_at cannot be reassigned")
        if (
            name == "call_soon"
            and self.__dict__.get("_reject_call_soon_restore")
            and value is self.__dict__.get("_pristine_call_soon")
        ):
            raise ValueError("call_soon cannot be restored either")
        object.__setattr__(self, name, value)


def test_an_attribute_error_forward_and_a_failing_rollback_stay_contained() -> None:
    loop = cast(
        asyncio.AbstractEventLoop, _AttributeErrorForwardAndRollbackAlsoFailsLoop()
    )
    pristine_call_soon_threadsafe = loop.call_soon_threadsafe

    scheduling = LoopScheduling(loop, on_slow=lambda took, desc: None)
    installed = scheduling.install()

    assert installed is False
    assert loop.call_soon_threadsafe is pristine_call_soon_threadsafe


def test_close_unsets_the_cached_session_gauge_value() -> None:
    """``close`` must drop the cached live-session count back to ``None``,
    the same "unset means absent" rule ``cached_rss_mib`` already follows: a
    closed ``LoopHealth``'s gauge callback stays bound to the process
    meter for the rest of the process's life, and must not keep reporting
    the last value it ever saw forever.
    """
    otel = _configured_otel()
    sessions = _FakeOpenSessions([_FakeChannel(object())])
    health = LoopHealth(open_sessions=_as_open_sessions(sessions), otel=otel)
    health._maybe_bind_instruments()
    health._on_tick()
    assert health.cached_live_sessions == 1

    health.close()

    assert health.cached_live_sessions is None


def test_close_unsets_the_cached_rss_gauge_value() -> None:
    """``close`` must drop the cached RSS sample back to ``None``, the same
    "unset means absent" rule ``cached_live_sessions`` follows: a closed
    ``LoopHealth``'s gauge callback stays bound to the process meter for the
    rest of the process's life, and must not keep reporting the last sample
    it ever saw forever.
    """
    health = LoopHealth(rss_sample_interval_s=10.0, rss_sample=lambda: 1)
    health._on_rss_sample(7)
    assert health.cached_rss_mib == 7

    health.close()

    assert health.cached_rss_mib is None


def test_name_wrapper_like_is_safe_for_a_partial_or_a_nameless_callable() -> None:
    """``_name_wrapper_like`` must never raise, and a callback with no
    ``__name__``/``__qualname__`` of its own (a ``functools.partial``, or a
    plain callable class instance) must leave the wrapper's own name
    unchanged rather than erroring or overwriting it with something
    meaningless.
    """

    def wrapper() -> None:
        pass

    original_name = wrapper.__name__
    original_qualname = wrapper.__qualname__

    def target(x: int) -> int:
        return x

    partial_callback = functools.partial(target, 1)
    assert not hasattr(partial_callback, "__name__")

    _event_loop_health._name_wrapper_like(wrapper, partial_callback)

    assert wrapper.__name__ == original_name
    assert wrapper.__qualname__ == original_qualname

    class _CallableNoName:
        def __call__(self) -> None:
            pass

    nameless = _CallableNoName()
    assert not hasattr(nameless, "__name__")

    _event_loop_health._name_wrapper_like(wrapper, nameless)

    assert wrapper.__name__ == original_name
    assert wrapper.__qualname__ == original_qualname
