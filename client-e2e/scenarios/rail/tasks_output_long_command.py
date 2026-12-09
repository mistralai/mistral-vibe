"""Enter on a task whose command the title cuts shows the whole command, wrapped, above its output."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot
from scenarios.rail._fixtures import CTRL_X, DOWN, SETUP, TASKS, tasks_handshake

_LONG = (
    "uv run python watch_pdfs.py --source invoices/ --since 2026-08-01 --ocr"
    " --languages fr,en,de --workers 8 --report reports/full-index.json"
)

handshake = tasks_handshake([TASKS[0], _LONG])

timeline: Timeline = [*SETUP, CTRL_X, "b", DOWN, "\r", take_snapshot("output")]

request_methods = ("session/backgroundProcess/output",)

screen_contains = ("$ uv run python watch_pdfs.py", "full-index.json", "progress 100%")
