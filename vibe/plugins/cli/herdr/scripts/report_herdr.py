"""Report the session's state to the herdr pane the Vibe CLI runs in.

The plugin's hooks run this file with the user's ``python3``, which can be as
old as macOS's 3.9: it keeps to that version's syntax and standard library.
"""

from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import cast

SOURCE = "mistral-vibe"
AGENT = "vibe"
TIMEOUT_S = 1.0
TOOL_EVENTS = frozenset({"pre_tool", "post_tool"})
SAFE_SESSION_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
SAFE_TOOL_NAME = re.compile(r"[A-Za-z0-9_.-]{1,64}")
EVENT_STATES = {
    "session_start": "idle",
    "pre_agent": "working",
    # A denied tool runs no post_tool: the next model call ends its approval.
    "pre_llm": "working",
    "pre_tool": "working",
    "post_tool": "working",
    "post_agent": "idle",
}
NOTIFICATION_STATES = {
    "approval_requested": "blocked",
    "question_asked": "blocked",
    "turn_failed": "idle",
}


def _tool_label(name: object) -> str:
    if not isinstance(name, str) or not SAFE_TOOL_NAME.fullmatch(name):
        return ""
    return name.rsplit(".", 1)[-1]


def _state(payload: dict[str, object]) -> str | None:
    event = str(payload.get("hook_event_name"))
    if event == "notification":
        return NOTIFICATION_STATES.get(str(payload.get("notification_type")))
    return EVENT_STATES.get(event)


def _message(payload: dict[str, object]) -> str:
    tool = _tool_label(payload.get("tool_name"))
    kind = payload.get("notification_type")
    if kind == "approval_requested":
        return f"approval: {tool}" if tool else "approval"
    if kind == "question_asked":
        return "question"
    return tool if payload.get("hook_event_name") == "pre_tool" else ""


def _command(payload: dict[str, object], herdr: str, pane: str) -> list[str] | None:
    seq = str(time.time_ns() // 1000)
    identity = ["--source", SOURCE, "--agent", AGENT, "--seq", seq]
    if payload.get("hook_event_name") == "session_end":
        if payload.get("reason") != "exit":
            return None
        return [herdr, "pane", "release-agent", pane, *identity]
    state = _state(payload)
    if state is None:
        return None
    message = _message(payload)
    command = [herdr, "pane", "report-agent", pane, *identity, "--state", state]
    if message:
        command += ["--message", message]
    return command + _resume(payload)


def _resume(payload: dict[str, object]) -> list[str]:
    session_id = payload.get("session_id")
    if not isinstance(session_id, str) or not SAFE_SESSION_ID.fullmatch(session_id):
        return []
    # A fork has a parent too, so only a tool hook can be a subagent's.
    if (
        payload.get("hook_event_name") in TOOL_EVENTS
        and payload.get("parent_session_id") is not None
    ):
        return []
    # A session is saved on its first message: until then, restore a new one.
    transcript = payload.get("transcript_path")
    if (
        not isinstance(transcript, str)
        or not transcript
        or not Path(transcript).is_dir()
    ):
        return ["--agent-session-id", session_id, "--", "vibe"]
    return ["--agent-session-id", session_id, "--", "vibe", "--resume", session_id]


def main() -> None:
    pane = os.environ.get("HERDR_PANE_ID", "")
    herdr = os.environ.get("HERDR_BIN_PATH", "")
    if os.environ.get("HERDR_ENV") != "1" or not pane or not herdr:
        return
    if os.environ.get("HERDR_REPORT") == "0":
        return
    try:
        payload: object = json.load(sys.stdin)
    except ValueError:
        return
    if not isinstance(payload, dict):
        return
    command = _command(cast("dict[str, object]", payload), herdr, pane)
    if command is None:
        return
    subprocess.run(
        command,
        timeout=TIMEOUT_S,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )


if __name__ == "__main__":
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        main()
