from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import os
from pathlib import Path
import sys
import threading

import pytest
import pytest_asyncio

from vibe.app_server._background_worker import (
    BackgroundJobError,
    BackgroundWorker,
    BackgroundWorkerClosedError,
    BackgroundWorkerDiedError,
    BackgroundWorkerError,
    _default_command,
)
from vibe.app_server._background_worker_process import FLAG
from vibe.app_server._storage_usage.files import _alive
from vibe.core.paths import VIBE_HOME

_TEST_JOBS = "tests.stubs.background_worker_jobs:test_jobs"
_PROJECT_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _worker_imports_the_test_jobs(monkeypatch: pytest.MonkeyPatch) -> None:
    path = os.environ.get("PYTHONPATH")
    monkeypatch.setenv(
        "PYTHONPATH",
        str(_PROJECT_ROOT) if not path else f"{_PROJECT_ROOT}{os.pathsep}{path}",
    )


@pytest_asyncio.fixture
async def worker() -> AsyncIterator[BackgroundWorker]:
    worker = BackgroundWorker()
    worker.add_jobs(_TEST_JOBS)
    yield worker
    await worker.close()


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_a_job_runs_in_a_process_of_its_own(worker: BackgroundWorker) -> None:
    assert worker.pid is None

    pid = await worker.run("test.pid")

    # Not compared with worker.pid: on Windows a venv's python.exe is a
    # launcher that runs the interpreter as its child.
    assert worker.pid is not None
    assert pid != os.getpid()
    assert await worker.run("test.pid") == pid


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_waiting_for_a_job_leaves_the_event_loop_free(
    worker: BackgroundWorker,
) -> None:
    ticks = 0

    async def tick() -> None:
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    ticker = asyncio.create_task(tick())
    try:
        await worker.run("test.sleep", 0.5)
    finally:
        ticker.cancel()

    # The spawn and the job together take well over 0.5 s.
    assert ticks >= 20


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_a_failed_job_reports_its_error_and_the_worker_lives_on(
    worker: BackgroundWorker,
) -> None:
    pid = await worker.run("test.pid")

    with pytest.raises(BackgroundJobError, match="ValueError: the job failed"):
        await worker.run("test.fail")
    with pytest.raises(BackgroundJobError, match="LookupError"):
        await worker.run("test.unknown")

    assert await worker.run("test.pid") == pid


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_a_request_or_answer_that_is_not_json_fails_alone(
    worker: BackgroundWorker,
) -> None:
    pid = await worker.run("test.pid")

    with pytest.raises(BackgroundJobError, match="TypeError"):
        await worker.run("test.pid", object())
    with pytest.raises(BackgroundJobError, match="TypeError"):
        await worker.run("test.unserializable")

    assert await worker.run("test.pid") == pid


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_an_answer_that_is_not_an_object_is_ignored() -> None:
    worker = BackgroundWorker(
        command=[
            sys.executable,
            "-c",
            "import sys; sys.stdout.write('42\\n\"stray\"\\n'); sys.stdout.flush(); "
            "from vibe.app_server._background_worker_process import main; main()",
        ]
    )
    worker.add_jobs(_TEST_JOBS)
    try:
        assert await worker.run("test.pid") != os.getpid()
    finally:
        await worker.close()


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_a_worker_that_died_fails_its_jobs_and_is_started_again(
    worker: BackgroundWorker,
) -> None:
    """*Prepare*: A running worker with a job in flight.
    *Do*: Crash the worker, then submit another job.
    *Assert*: The job in flight fails, the next runs in a new process.
    """
    # Prepare
    first = await worker.run("test.pid")
    in_flight = worker.submit("test.sleep", 30)

    # Do
    with pytest.raises(BackgroundWorkerDiedError):
        await worker.run("test.crash")
    second = await worker.run("test.pid")

    # Assert
    with pytest.raises(BackgroundWorkerDiedError):
        await asyncio.wrap_future(in_flight)
    assert second != first


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_a_worker_that_died_with_work_queues_its_recovery() -> None:
    recovered = threading.Event()
    worker = BackgroundWorker()
    worker.add_jobs(_TEST_JOBS, after_restart=recovered.set)
    try:
        with pytest.raises(BackgroundWorkerDiedError):
            await worker.run("test.crash")

        assert await asyncio.to_thread(recovered.wait, 10)
    finally:
        await worker.close()


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_closing_stops_the_worker_and_fails_what_was_left(
    worker: BackgroundWorker,
) -> None:
    pid = await worker.run("test.pid")
    in_flight = worker.submit("test.sleep", 30)

    await worker.close()

    with pytest.raises(BackgroundWorkerClosedError):
        await asyncio.wrap_future(in_flight)
    with pytest.raises(BackgroundWorkerClosedError):
        await worker.run("test.pid")
    assert worker.pid is None
    assert not _alive(pid)


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_a_worker_whose_interpreter_was_removed_by_an_update_asks_for_a_restart(
    tmp_path: Path,
) -> None:
    worker = BackgroundWorker(command=[str(tmp_path / "python3.12")])
    worker.add_jobs(_TEST_JOBS)
    try:
        with pytest.raises(BackgroundWorkerError, match="Vibe was updated") as error:
            await worker.run("test.pid")

        assert isinstance(error.value.__cause__, FileNotFoundError)
        assert worker.pid is None
    finally:
        await worker.close()


@pytest.mark.asyncio
async def test_closing_a_worker_that_never_started_starts_nothing() -> None:
    worker = BackgroundWorker()
    worker.add_jobs(_TEST_JOBS)

    await worker.close()

    assert worker.pid is None


def test_a_frozen_build_runs_itself_as_the_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", "/Applications/Vibe/vibe-app-server")

    assert _default_command() == ["/Applications/Vibe/vibe-app-server", FLAG]


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_a_worker_that_died_names_the_cause_it_wrote_to_stderr() -> None:
    worker = BackgroundWorker(
        command=[
            sys.executable,
            "-c",
            "import sys; sys.stdin.readline(); sys.stderr.write('noise\\n' * 50000); "
            "sys.stderr.write(\"ModuleNotFoundError: No module named 'vibe'\\n\"); "
            "sys.exit(1)",
        ]
    )
    worker.add_jobs(_TEST_JOBS)
    try:
        with pytest.raises(BackgroundWorkerDiedError) as error:
            await worker.run("test.pid")
    finally:
        await worker.close()

    message = str(error.value)
    assert error.value.args == (1,)
    assert message.endswith("ModuleNotFoundError: No module named 'vibe'")
    assert len(message) < 5000


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_the_worker_imports_what_the_launcher_put_on_the_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A Nix wrapper adds the packages Vibe needs to sys.path from its launcher script.
    site = tmp_path / "site"
    site.mkdir()
    (site / "launcher_site_jobs.py").write_text(
        "from vibe.app_server._background_worker_process import Job\n\n\n"
        "def jobs():\n"
        "    return {'site.ping': Job(lambda _args: 'pong')}\n"
    )
    monkeypatch.setattr(sys, "path", [*sys.path, str(site)])
    worker = BackgroundWorker()
    worker.add_jobs("launcher_site_jobs:jobs")
    try:
        assert await worker.run("site.ping") == "pong"
    finally:
        await worker.close()


@pytest.mark.asyncio
@pytest.mark.timeout(60)
@pytest.mark.parametrize("absolute", [False, True])
async def test_the_worker_never_imports_from_its_working_directory(
    monkeypatch: pytest.MonkeyPatch, absolute: bool
) -> None:
    home = VIBE_HOME.path
    home.mkdir(parents=True, exist_ok=True)
    (home / "working_directory_jobs.py").write_text("def jobs():\n    return {}\n")
    # `python -m` puts the absolute cwd first, `python -c` an empty entry.
    first = str(home) if absolute else ""
    monkeypatch.setattr(sys, "path", [first, *sys.path])
    worker = BackgroundWorker()
    worker.add_jobs("working_directory_jobs:jobs")
    try:
        with pytest.raises(BackgroundWorkerDiedError, match="working_directory_jobs"):
            await worker.run("test.pid")
    finally:
        await worker.close()


@pytest.mark.asyncio
@pytest.mark.timeout(60)
@pytest.mark.parametrize(
    "entry_point",
    [
        "vibe/app_server/entrypoint.py",
        "-c from vibe.acp.entrypoint import main; main()",
    ],
)
async def test_the_bundled_entry_points_serve_as_the_worker(entry_point: str) -> None:
    """What a frozen build runs: its own entry point, with the worker flag."""
    head = (
        entry_point.split(" ", 1)
        if entry_point.startswith("-c ")
        else [str(_PROJECT_ROOT / entry_point)]
    )
    worker = BackgroundWorker(command=[sys.executable, *head, FLAG])
    worker.add_jobs(_TEST_JOBS)
    try:
        assert await worker.run("test.pid") != os.getpid()
    finally:
        await worker.close()


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_idle_worker_exits_without_recovery_and_respawns_on_next_job() -> None:
    """*Prepare*: A worker with a short idle timeout and a recovery hook.
    *Do*: Run a job, wait for the idle timeout, then run another job.
    *Assert*: The first process exits without triggering recovery, and the
    second job runs in a fresh process.
    """
    recovered = threading.Event()
    worker = BackgroundWorker(idle_timeout=0.1)
    worker.add_jobs(_TEST_JOBS, after_restart=recovered.set)
    try:
        first = await worker.run("test.pid")
        for _ in range(100):
            if worker.pid is None and not _alive(first):
                break
            await asyncio.sleep(0.05)

        assert worker.pid is None
        assert not _alive(first)
        assert not recovered.is_set()

        second = await worker.run("test.pid")
        assert second != first
        assert second != os.getpid()
    finally:
        await worker.close()


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_idle_shutdown_waits_when_job_set_reports_not_idle() -> None:
    """*Prepare*: A worker whose job set initially reports deferred work.
    *Do*: Run a job, wait past the idle timeout while busy, then allow idle.
    *Assert*: The worker stays alive while busy and exits once idle.
    """
    ready_to_stop = threading.Event()
    worker = BackgroundWorker(idle_timeout=0.1)
    worker.add_jobs(_TEST_JOBS, is_idle=lambda _w: ready_to_stop.is_set())
    try:
        first = await worker.run("test.pid")
        await asyncio.sleep(0.3)
        assert worker.pid is not None
        assert _alive(first)

        ready_to_stop.set()
        for _ in range(100):
            if worker.pid is None and not _alive(first):
                break
            await asyncio.sleep(0.05)

        assert worker.pid is None
        assert not _alive(first)
    finally:
        await worker.close()
