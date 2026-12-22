"""Two pre_agent hooks, each in its own run container, render under the prompt live and from history."""

from __future__ import annotations

from e2e.app_server.events import (
    assistant_msg,
    hook_completed,
    hook_run_completed,
    hook_run_started,
    live_snapshot,
    turn_completed,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import AppServerEvent, Timeline

_PROMPT = "check the PR"


def _hook_run(name: str, content: str) -> list[AppServerEvent]:
    return [
        hook_run_started("pre_agent"),
        hook_completed(hook_name=name, content=content, status="ok", scope="pre_agent"),
        hook_run_completed("pre_agent"),
    ]


# A target Session brackets each hook in its own run, not one run per hook point.
_runs = [*_hook_run("pa-one", "PA-ONE"), *_hook_run("pa-two", "PA-TWO")]
_prompt = user_msg(_PROMPT, entry_id="prompt")
_answer = assistant_msg("The PR is green.", entry_id="answer")

timeline: Timeline = [
    f"{_PROMPT}\r",
    *_runs,
    _prompt,
    turn_started(),
    _answer,
    turn_completed(),
    live_snapshot(*_runs, _prompt, _answer),
]

screen_contains = (f"> {_PROMPT}\n  ┝ ✓ [pa-one] PA-ONE\n  └ ✓ [pa-two] PA-TWO\n",)
