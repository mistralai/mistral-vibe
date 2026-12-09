from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor

import pytest

from vibe.app_server import stdio


@pytest.mark.asyncio
async def test_single_channel_serve_stdio_caps_default_executor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[int] = []

    async def fake_serve(*_args: object, **_kwargs: object) -> None:
        executor = getattr(asyncio.get_running_loop(), "_default_executor", None)
        assert isinstance(executor, ThreadPoolExecutor)
        seen.append(executor._max_workers)

    monkeypatch.setattr(stdio, "_serve", fake_serve)

    await stdio.serve_stdio(
        reader=object(),  # type: ignore[arg-type]
        writer=object(),  # type: ignore[arg-type]
        multiplex=False,
    )

    assert seen == [stdio._SINGLE_CHANNEL_EXECUTOR_WORKERS]


@pytest.mark.asyncio
async def test_multiplex_serve_stdio_keeps_default_executor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = asyncio.get_running_loop()
    before = getattr(loop, "_default_executor", None)
    observed: list[object] = []

    async def fake_serve(*_args: object, **_kwargs: object) -> None:
        observed.append(getattr(asyncio.get_running_loop(), "_default_executor", None))

    monkeypatch.setattr(stdio, "_serve", fake_serve)

    await stdio.serve_stdio(
        reader=object(),  # type: ignore[arg-type]
        writer=object(),  # type: ignore[arg-type]
        multiplex=True,
    )

    assert observed == [before]
