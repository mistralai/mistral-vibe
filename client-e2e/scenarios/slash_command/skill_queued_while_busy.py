"""A queued skill and its queued follow-up run as separate turns; a shell command during a turn runs beside it."""

from __future__ import annotations

from e2e.app_server.events import (
    assistant_msg,
    loaded_skill,
    manual_shell,
    queued_turn,
    turn_completed,
    turn_queue_updated,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline

_NAME = "code-review"
_SKILL_PROMPT = f"/{_NAME} please"
_FOLLOW_UP = "follow-up prompt"
_BODY = f'<skill_content name="{_NAME}">\nReview twice.\n</skill_content>'
_SKILLS = [
    {
        "name": _NAME,
        "description": "Review the current change.",
        "prompt": "",
        "userInvocable": True,
        "source": "local",
    }
]

handshake = {
    "runtime/read": {"runtime": {"skills": _SKILLS}},
    "session/shellCommand": {"accepted": True, "lastEventId": 0},
}
on_request = {
    "session/shellCommand": [manual_shell("echo queued", entry_id="$operationId")]
}
screen_contains = (
    _SKILL_PROMPT,
    _FOLLOW_UP,
    f"Loaded skill: {_NAME}",
    "Review complete.",
    "Follow-up done.",
    "Ran echo queued",
)
screen_excludes = ("Queued", "cannot be queued")

# Turn one holds its completion until the skill and its follow-up are queued; the shell runs at once.
timeline: Timeline = [
    "first\r",
    turn_started(),
    user_msg("first"),
    assistant_msg("Working on it."),
    turn_completed(),
    {"release": 4},
    f"{_SKILL_PROMPT}\r",
    turn_started(),
    turn_queue_updated([queued_turn(3, _FOLLOW_UP)]),
    user_msg(_SKILL_PROMPT),
    loaded_skill(_NAME, _BODY),
    assistant_msg("Review complete."),
    turn_completed(),
    f"{_FOLLOW_UP}\r",
    turn_started(),
    user_msg(_FOLLOW_UP),
    assistant_msg("Follow-up done."),
    turn_completed(),
    "!echo queued",
    "\r",
    {"release": 1},
    {"release": 6},
    {"release": 5},
]
