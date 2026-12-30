"""Wrap plain-function context-builder stubs for the adapter's Protocol call.

The adapter calls ``build_for_runtime(runtime_type, session_id)`` directly on
its context builder. Test stubs written as plain async functions get those
parameters here, passed through only when the wrapped function accepts them.
"""

from __future__ import annotations

from collections.abc import Callable
import inspect
from typing import Any


def as_runtime_context_builder(build: Callable[..., Any]) -> Any:
    """Wrap a plain async context-builder function so the adapter can call it
    through the RuntimeSessionContextBuilder Protocol.
    """
    parameters = inspect.signature(build).parameters
    accepts_runtime_type = "runtime_type" in parameters
    accepts_session_id = "session_id" in parameters

    class _Wrapper:
        async def __call__(self, options: Any, **kwargs: Any) -> Any:
            return await build(options, **kwargs)

        async def build_for_runtime(
            self,
            options: Any,
            *,
            runtime_type: Any = None,
            session_id: Any = None,
            **kwargs: Any,
        ) -> Any:
            extra: dict[str, Any] = {}
            if accepts_runtime_type:
                extra["runtime_type"] = runtime_type
            if accepts_session_id:
                extra["session_id"] = session_id
            return await build(options, **kwargs, **extra)

    return _Wrapper()
