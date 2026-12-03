from __future__ import annotations

import time

from vibe.app_server._dispatch import RequestFailure
from vibe.app_server._model import validate_wire
from vibe.app_server._unified_scheduled_loops import _next_cron_fire
from vibe.app_server.protocol import (
    LoopsPreviewParams,
    LoopsPreviewResponse,
    ProtocolErrorCode,
)
from vibe.core.loop import LoopError, check_interval


def preview_loop(raw_params: dict[str, object]) -> LoopsPreviewResponse:
    schedule = validate_wire(LoopsPreviewParams, raw_params).schedule
    now = time.time()
    try:
        next_fire_at = (
            now + check_interval(schedule.interval_seconds)
            if schedule.interval_seconds is not None
            else _next_cron_fire(schedule.cron or "", now)
        )
    except (LoopError, ValueError, OverflowError) as exc:
        raise RequestFailure(ProtocolErrorCode.INVALID_PARAMS, str(exc)) from exc
    return LoopsPreviewResponse(next_fire_at=next_fire_at)
