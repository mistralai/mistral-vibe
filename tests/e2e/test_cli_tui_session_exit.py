from __future__ import annotations

from collections.abc import Callable
import io
import json
import os
from pathlib import Path
import re
import time

import pexpect
import pytest

from tests.e2e.common import (
    SpawnedVibeProcessFixture,
    drain_child_output,
    poll_until,
    send_ctrl_c_until_quit_confirmation,
    strip_ansi,
    wait_for_rendered_text,
    wait_for_request_count_while_draining_child_output,
    wait_for_session_ready,
)
from tests.e2e.mock_server import StreamingMockServer
from vibe.utils.io import read_safe


def _usage_by_run_factory(
    request_index: int, _payload: object
) -> list[dict[str, object]]:
    return [
        StreamingMockServer.build_chunk(
            created=123,
            delta={"role": "assistant", "content": f"Reply {request_index + 1}"},
            finish_reason=None,
        ),
        StreamingMockServer.build_chunk(
            created=124,
            delta={},
            finish_reason="stop",
            usage=(
                {"prompt_tokens": 11, "completion_tokens": 7}
                if request_index == 0
                else {"prompt_tokens": 2, "completion_tokens": 1}
            ),
        ),
    ]


def _saved_session_has_usage(
    vibe_home: Path, expected_prompt_tokens: int, expected_completion_tokens: int
) -> bool:
    """Read the cumulative session usage from the unified session store.

    The unified runtime persists each generation's projection state, whose
    ``snapshot.session.tokenUsage`` carries the session's cumulative input
    and output tokens. An early generation may carry ``null`` usage — this
    reader is polled while the session runs, so that state must read as
    "not yet" rather than crash.
    """
    session_root = vibe_home / "logs" / "session" / "unified"
    if not session_root.exists():
        return False

    for projection_path in session_root.glob("*/generations/*/projection-state.json"):
        try:
            state = json.loads(read_safe(projection_path).text)
        except (OSError, json.JSONDecodeError):
            continue

        usage = (state.get("snapshot") or {}).get("session", {}).get("tokenUsage")
        if (
            isinstance(usage, dict)
            and usage.get("inputTokens") == expected_prompt_tokens
            and usage.get("outputTokens") == expected_completion_tokens
        ):
            return True

    return False


def _wait_for_saved_session_usage(
    expected_prompt_tokens: int, expected_completion_tokens: int
) -> None:
    vibe_home = Path(os.environ["VIBE_HOME"])
    poll_until(
        lambda: _saved_session_has_usage(
            vibe_home, expected_prompt_tokens, expected_completion_tokens
        ),
        timeout=10,
        message=(
            "Timed out waiting for saved session usage "
            f"input={expected_prompt_tokens} output={expected_completion_tokens}."
        ),
    )


def _finish_turn(
    child: pexpect.spawn,
    captured: io.StringIO,
    expected_reply: str,
    expected_request_count: int,
    request_count_getter: Callable[[], int],
) -> None:
    wait_for_request_count_while_draining_child_output(
        child,
        captured,
        request_count_getter,
        expected_count=expected_request_count,
        timeout=10,
    )
    wait_for_rendered_text(child, captured, expected_reply, timeout=10)

    start = time.monotonic()
    last_change = start
    last_size = len(captured.getvalue())

    while time.monotonic() - start < 5:
        drain_child_output(child, timeout=0.05)

        current_size = len(captured.getvalue())
        if current_size != last_size:
            last_size = current_size
            last_change = time.monotonic()
            continue

        if time.monotonic() - last_change >= 0.3:
            return

    rendered_tail = strip_ansi(captured.getvalue())[-1200:]
    raise AssertionError(
        f"Timed out waiting for the turn to finish.\n\nRendered tail:\n{rendered_tail}"
    )


@pytest.mark.timeout(30)
@pytest.mark.unified_default
@pytest.mark.parametrize(
    "streaming_mock_server",
    [pytest.param(_usage_by_run_factory, id="fresh-usage-after-resume")],
    indirect=True,
)
def test_resumed_session_prints_only_fresh_token_usage_on_exit(
    streaming_mock_server: StreamingMockServer,
    setup_e2e_env: None,
    e2e_workdir: Path,
    spawned_vibe_process: SpawnedVibeProcessFixture,
) -> None:
    with spawned_vibe_process(e2e_workdir) as (child, captured):
        wait_for_session_ready(child, captured, timeout=15)
        child.send("First run")
        child.send("\r")

        _finish_turn(
            child,
            captured,
            expected_reply="Reply 1",
            expected_request_count=1,
            request_count_getter=lambda: len(streaming_mock_server.requests),
        )
        _wait_for_saved_session_usage(
            expected_prompt_tokens=11, expected_completion_tokens=7
        )

        send_ctrl_c_until_quit_confirmation(child, captured, timeout=5)
        child.expect(pexpect.EOF, timeout=10)

    first_output = strip_ansi(captured.getvalue())
    # Each command stands alone on its line, so selecting the line copies it.
    assert re.search(r"^vibe --continue\r?$", first_output, re.MULTILINE)
    resume_match = re.search(
        r"^vibe --resume ([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\r?$",
        first_output,
        re.MULTILINE,
    )
    assert resume_match is not None
    session_id = resume_match.group(1)
    assert (
        "Total tokens used this session: input=11 output=7 (total=18)" in first_output
    )

    with spawned_vibe_process(e2e_workdir, extra_args=["--resume", session_id]) as (
        resumed_child,
        resumed_captured,
    ):
        wait_for_session_ready(resumed_child, resumed_captured, timeout=15)
        wait_for_rendered_text(
            resumed_child, resumed_captured, "Resumed session", timeout=15
        )
        resumed_child.send("Second run")
        resumed_child.send("\r")

        _finish_turn(
            resumed_child,
            resumed_captured,
            expected_reply="Reply 2",
            expected_request_count=2,
            request_count_getter=lambda: len(streaming_mock_server.requests),
        )
        _wait_for_saved_session_usage(
            expected_prompt_tokens=13, expected_completion_tokens=8
        )

        send_ctrl_c_until_quit_confirmation(resumed_child, resumed_captured, timeout=5)
        resumed_child.expect(pexpect.EOF, timeout=10)

        second_output = strip_ansi(resumed_captured.getvalue())

    assert "Total tokens used this session: input=2 output=1 (total=3)" in second_output
