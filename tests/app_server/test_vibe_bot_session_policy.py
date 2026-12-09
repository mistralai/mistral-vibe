from __future__ import annotations

from vibe.app_server._vibe_bot_session_policy import bot_session_options
from vibe.app_server.protocol import SessionOptions


def test_a_bot_session_is_never_asked_for_the_todo_plan() -> None:
    options = bot_session_options(
        SessionOptions(approval_policy="smart-approve", disabled_tools=["bash"])
    )

    assert not options.todo_plan
    assert not options.headless
    assert options.approval_policy == "smart-approve"
    assert options.disabled_tools == ["bash", "ask_user_question"]
