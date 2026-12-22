"""Models that refused a request's temperature or top_p, remembered for the process.

Mistral answers HTTP 400 with code 3051 to a model that takes neither, such as a
model released after the known-model table.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from mistralai_vibe_local_harness.vibe.adapters._provider_failure import (
    read_provider_failure,
)

_SAMPLING_REFUSED_STATUS = 400
_SAMPLING_REFUSED_CODE = "3051"
_SAMPLING_FIELDS = ("temperature", "top_p")

_refused_models: set[str] = set()


async def without_refused_sampling[T](
    model: str, call: Callable[[bool], Awaitable[T]]
) -> T:
    """Run ``call``, with ``True`` to leave temperature and top_p off.

    A model that refused them before gets none; a refusal now is remembered and
    the call runs once more without them.
    """
    if model in _refused_models:
        return await call(True)
    try:
        return await call(False)
    except Exception as error:
        if not refuses_sampling(error):
            raise
    _refused_models.add(model)
    return await call(True)


def refuses_sampling(error: BaseException) -> bool:
    """Whether the provider refused the request's temperature or top_p."""
    if getattr(error, "sampling_refused", False) is True:
        return True
    failure = read_provider_failure(error)
    if failure.response is None and error.__cause__ is not None:
        failure = read_provider_failure(error.__cause__)
    if failure.response is None:
        return False
    if failure.response.status != _SAMPLING_REFUSED_STATUS:
        return False
    if failure.error_code != _SAMPLING_REFUSED_CODE:
        return False
    said = (failure.explanation or failure.message).lower()
    return any(field in said for field in _SAMPLING_FIELDS)
