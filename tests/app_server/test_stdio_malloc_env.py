from __future__ import annotations

import os

import pytest

from vibe.app_server.stdio import (
    _INTERNAL_MALLOC_ARENA_MARKER,
    _scrub_internal_malloc_env,
)


def test_scrub_removes_default_malloc_arena_max(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MALLOC_ARENA_MAX", "2")
    monkeypatch.setenv(_INTERNAL_MALLOC_ARENA_MARKER, "1")

    _scrub_internal_malloc_env()

    assert "MALLOC_ARENA_MAX" not in os.environ
    assert _INTERNAL_MALLOC_ARENA_MARKER not in os.environ


def test_scrub_preserves_user_malloc_arena_max(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MALLOC_ARENA_MAX", "8")
    monkeypatch.delenv(_INTERNAL_MALLOC_ARENA_MARKER, raising=False)

    _scrub_internal_malloc_env()

    assert os.environ["MALLOC_ARENA_MAX"] == "8"
