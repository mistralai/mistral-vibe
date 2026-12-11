"""GitPython's import ahead of use: ``import_git_python`` and
``prewarm_git_python``.
"""

from __future__ import annotations

import asyncio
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

import pytest

from vibe.core.git import repo
from vibe.utils.platform import resolve_git_executable

_IMPORT_IN_A_FRESH_PROCESS = textwrap.dedent(
    """
    import json, os, sys

    from vibe.core.git.repo import import_git_python

    import_git_python()
    imported = "git" in sys.modules
    print(json.dumps({
        "imported": imported,
        "pinned": sys.modules["git"].Git.GIT_PYTHON_GIT_EXECUTABLE if imported else None,
        "variable": os.environ.get("GIT_PYTHON_GIT_EXECUTABLE"),
    }))
    """
)


def _import_in_a_fresh_process(env: dict[str, str]) -> dict[str, object]:
    # A fresh interpreter: this one imported GitPython long ago.
    done = subprocess.run(
        [sys.executable, "-c", _IMPORT_IN_A_FRESH_PROCESS],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return json.loads(done.stdout)


def _environ_without_git_override(vibe_home: Path) -> dict[str, str]:
    """The test's environment, with its throwaway Vibe home: the import loads
    the trust store, which must never be the user's.
    """
    return {
        **{
            name: value
            for name, value in os.environ.items()
            if name != "GIT_PYTHON_GIT_EXECUTABLE"
        },
        "VIBE_HOME": str(vibe_home),
        "VIBE_TEST_DISABLE_KEYRING": "1",
    }


def test_import_git_python_pins_the_trusted_git_and_leaves_no_variable(
    config_dir: Path,
) -> None:
    git = resolve_git_executable()
    if git is None:
        pytest.skip("no trusted git on this machine")

    seen = _import_in_a_fresh_process(_environ_without_git_override(config_dir))

    assert seen == {"imported": True, "pinned": git, "variable": None}


@pytest.mark.skipif(sys.platform == "win32", reason="Windows also finds a standard Git")
def test_import_git_python_without_git_imports_nothing_and_raises_nothing(
    config_dir: Path, tmp_path: Path
) -> None:
    env = {**_environ_without_git_override(config_dir), "PATH": str(tmp_path)}

    seen = _import_in_a_fresh_process(env)

    assert seen == {"imported": False, "pinned": None, "variable": None}


@pytest.mark.asyncio
async def test_prewarm_waits_for_the_import(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    imported_on: list[str] = []
    monkeypatch.setattr(
        repo,
        "import_git_python",
        lambda: imported_on.append(threading.current_thread().name),
    )

    with caplog.at_level(logging.WARNING, logger="vibe"):
        await asyncio.wait_for(repo.prewarm_git_python(5), 2)

    assert imported_on == ["vibe-git-import"]
    assert "GitPython" not in caplog.text


@pytest.mark.asyncio
async def test_prewarm_logs_a_failed_import_without_waiting_out_the_timeout(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def failing() -> None:
        raise RuntimeError("no git for you")

    monkeypatch.setattr(repo, "import_git_python", failing)

    started = time.monotonic()
    with caplog.at_level(logging.WARNING, logger="vibe"):
        await repo.prewarm_git_python(30)

    assert time.monotonic() - started < 5
    assert "Could not import GitPython ahead of use" in caplog.text
    assert "no git for you" in caplog.text


@pytest.mark.asyncio
async def test_prewarm_logs_a_timeout_and_leaves_the_import_running(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    released = threading.Event()
    finished = threading.Event()

    def hanging() -> None:
        released.wait(timeout=10)
        finished.set()

    monkeypatch.setattr(repo, "import_git_python", hanging)
    try:
        with caplog.at_level(logging.WARNING, logger="vibe"):
            await asyncio.wait_for(repo.prewarm_git_python(0.05), 2)

        assert "GitPython is still importing after 0.05s" in caplog.text
        assert not finished.is_set()
    finally:
        released.set()
    assert finished.wait(timeout=5)


@pytest.mark.asyncio
async def test_an_import_that_raises_past_the_logger_still_ends_the_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def interrupted() -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(repo, "import_git_python", interrupted)
    monkeypatch.setattr(threading, "excepthook", lambda _args: None)

    await asyncio.wait_for(repo.prewarm_git_python(30), 2)


@pytest.mark.asyncio
async def test_prewarm_logs_a_thread_it_cannot_start(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    class NoThreadLeft:
        def __init__(self, **_: object) -> None:
            pass

        def start(self) -> None:
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(repo, "threading", SimpleNamespace(Thread=NoThreadLeft))

    with caplog.at_level(logging.WARNING, logger="vibe"):
        await asyncio.wait_for(repo.prewarm_git_python(30), 2)

    assert "Could not start importing GitPython ahead of use" in caplog.text
    assert "can't start new thread" in caplog.text
