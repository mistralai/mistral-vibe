from __future__ import annotations

from collections.abc import Callable, Generator

import httpcore2
import pytest


@pytest.fixture(scope="module")
def original_pool_handler() -> Generator[Callable[..., object]]:
    original = httpcore2.AsyncConnectionPool.handle_async_request
    yield original
    assert httpcore2.AsyncConnectionPool.handle_async_request is original


def test_resetting_test_patches_preserves_http_guards_until_teardown(
    monkeypatch: pytest.MonkeyPatch, original_pool_handler: Callable[..., object]
) -> None:
    guarded = httpcore2.AsyncConnectionPool.handle_async_request
    assert guarded is not original_pool_handler
    monkeypatch.undo()
    assert httpcore2.AsyncConnectionPool.handle_async_request is guarded
