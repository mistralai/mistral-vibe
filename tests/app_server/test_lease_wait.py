from __future__ import annotations

import asyncio
from pathlib import Path
import subprocess
import sys
import threading

import pytest

from vibe.app_server._lease_wait import _maintenance_pass
from vibe.core.session.session_lease import SessionLease, held_session_ids


@pytest.mark.asyncio
async def test_a_maintenance_pass_cancelled_while_taking_the_lease_lets_it_go(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A maintenance pass cancelled while its thread still takes the lease
    releases it once taken, rather than leaving it held for as long as the
    lease object lives: opens, renames and archives would wait on it.
    """
    acquire = SessionLease.acquire
    acquiring, finish, acquired = (
        threading.Event(),
        threading.Event(),
        threading.Event(),
    )
    taken: list[SessionLease] = []

    def slow_acquire(lease: SessionLease) -> SessionLease:
        acquiring.set()
        finish.wait(10)
        taken.append(lease)
        try:
            return acquire(lease)
        finally:
            acquired.set()

    monkeypatch.setattr(SessionLease, "acquire", slow_acquire)

    async def archive() -> None:
        async with _maintenance_pass(tmp_path):
            pass

    task = asyncio.create_task(archive())
    await asyncio.to_thread(acquiring.wait, 10)
    task.cancel()
    finish.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.to_thread(acquired.wait, 10)

    assert taken
    assert "process-output-cleanup" not in held_session_ids(tmp_path)


@pytest.mark.parametrize(
    "module",
    [
        "vibe.app_server._lease_wait",
        "vibe.app_server._target_recovery",
        "vibe.app_server._session_lease_poll",
    ],
)
def test_target_leases_and_recovery_load_without_the_local_runtime(module: str) -> None:
    """*Prepare*: A new process.
    *Do*: Import what takes a target Session's lease, counts its recoveries,
    reads its owner, or polls the leases of every Session.
    *Assert*: The local runtime stays unloaded.
    """
    script = (
        f"import sys, {module}\n"
        "print(any(name.startswith('mistralai_vibe_local_harness') "
        "for name in sys.modules))"
    )

    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=True
    )

    assert result.stdout.strip() == "False"
