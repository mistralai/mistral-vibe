from __future__ import annotations

from collections.abc import Callable, Iterator
import gc
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any, cast

import pytest

from vibe.app_server import _gc_tuning, _shared_serving
from vibe.app_server._gc_tuning import tune_gc_for_serving

_INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {"clientInfo": {"name": "test", "version": "0"}, "capabilities": {}},
}

_SERVE_AND_REPORT_GC = """
import atexit, gc, json, sys
atexit.register(lambda: print(json.dumps({
    "threshold": gc.get_threshold(),
    "frozen": gc.get_freeze_count(),
    "target_runtime_loaded": "mistralai.vibe.harness.runtime" in sys.modules,
}), file=sys.stderr))
from vibe.app_server.stdio import main
main()
"""


def _serve_one_initialize(
    home: Path, *arguments: str, **variables: str
) -> dict[str, Any]:
    env = {
        **os.environ,
        "HOME": str(home),
        "USERPROFILE": str(home),
        "VIBE_HOME": str(home / ".vibe"),
        "VIBE_TEST_DISABLE_KEYRING": "1",
        **variables,
    }

    result = subprocess.run(
        [sys.executable, "-c", _SERVE_AND_REPORT_GC, *arguments],
        input=json.dumps(_INITIALIZE) + "\n",
        capture_output=True,
        text=True,
        env=env,
        cwd=home,
        timeout=60,
    )

    assert result.returncode == 0, result.stderr
    response = json.loads(result.stdout.splitlines()[0])
    assert response["result"]["serverInfo"]["name"] == "vibe-app-server"
    return json.loads(result.stderr.strip().splitlines()[-1])


@pytest.mark.timeout(60)
def test_the_app_server_process_freezes_its_startup_heap_and_collects_less_often(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()

    report = _serve_one_initialize(home)

    # The serving modules are out of every collection (main freezes 375 objects).
    assert report["frozen"] > 10_000
    assert report["threshold"][0] >= 10 * gc.get_threshold()[0]


@pytest.mark.timeout(120)
def test_a_process_that_expects_target_sessions_freezes_the_target_runtime_too(
    tmp_path: Path,
) -> None:
    (tmp_path / "local").mkdir()
    (tmp_path / "target").mkdir()

    local = _serve_one_initialize(
        tmp_path / "local", VIBE_EXPERIMENTAL_TARGET_RUNTIME="false"
    )
    target = _serve_one_initialize(
        tmp_path / "target", VIBE_EXPERIMENTAL_TARGET_RUNTIME="true"
    )

    assert local["target_runtime_loaded"] is False
    assert target["target_runtime_loaded"] is True
    # Frozen, the target runtime's modules add about 139k objects; loaded after
    # the freeze, they add none. The bound is about half that.
    assert target["frozen"] - local["frozen"] > 70_000


@pytest.mark.timeout(60)
def test_a_process_told_not_to_preload_does_not_load_the_target_runtime(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()

    report = _serve_one_initialize(
        home, "--no-target-preload", VIBE_EXPERIMENTAL_TARGET_RUNTIME="true"
    )

    assert report["target_runtime_loaded"] is False
    assert report["frozen"] > 10_000


@pytest.fixture
def restored_gc() -> Iterator[None]:
    threshold = gc.get_threshold()
    try:
        yield
    finally:
        gc.unfreeze()
        gc.set_threshold(*threshold)


def _raise(error: Exception) -> Callable[[], bool]:
    def raising() -> bool:
        raise error

    return raising


@pytest.mark.asyncio
@pytest.mark.usefixtures("restored_gc")
@pytest.mark.parametrize(
    ("expects", "preload"),
    [
        (_raise(StopIteration()), lambda: None),
        (lambda: True, _raise(ImportError("broken target runtime"))),
    ],
)
async def test_a_failed_guess_or_preload_still_freezes_and_serves(
    monkeypatch: pytest.MonkeyPatch,
    expects: Callable[[], bool],
    preload: Callable[[], None],
) -> None:
    monkeypatch.setattr(_gc_tuning, "expects_target_sessions", expects)
    monkeypatch.setattr(_gc_tuning, "preload_target_runtime", preload)

    await tune_gc_for_serving(target_sessions_possible=True)

    assert gc.get_freeze_count() > 0
    assert gc.get_threshold()[0] == 50_000


@pytest.mark.asyncio
@pytest.mark.usefixtures("restored_gc")
async def test_a_process_without_target_sessions_does_not_guess(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def expects() -> bool:
        calls.append("guess")
        return True

    def preload() -> None:
        calls.append("preload")

    monkeypatch.setattr(_gc_tuning, "expects_target_sessions", expects)
    monkeypatch.setattr(_gc_tuning, "preload_target_runtime", preload)

    await tune_gc_for_serving(target_sessions_possible=False)

    assert calls == []
    assert gc.get_freeze_count() > 0


@pytest.mark.asyncio
@pytest.mark.usefixtures("restored_gc")
@pytest.mark.parametrize(
    ("expects_target", "expected_calls"),
    [(True, ["guess", "preload"]), (False, ["guess"])],
)
async def test_the_shared_server_preloads_when_target_sessions_are_expected(
    monkeypatch: pytest.MonkeyPatch, expects_target: bool, expected_calls: list[str]
) -> None:
    calls: list[str] = []

    def expects() -> bool:
        calls.append("guess")
        return expects_target

    def preload() -> None:
        calls.append("preload")

    monkeypatch.setattr(_gc_tuning, "expects_target_sessions", expects)
    monkeypatch.setattr(_gc_tuning, "preload_target_runtime", preload)
    monkeypatch.setattr(_shared_serving, "_require_runtime", lambda _setup: None)

    await _shared_serving._prepare_to_serve(
        cast(Any, None), startup_started_at=None, tune_gc=True
    )

    assert calls == expected_calls
    assert gc.get_freeze_count() > 0
