from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tomllib

import pytest

from vibe.app_server._plugins import packaged_cli_plugin_root

HOOKS = packaged_cli_plugin_root() / "herdr" / "ai.mistral.vibe" / "hooks.toml"
SCRIPT = packaged_cli_plugin_root() / "herdr" / "scripts" / "report_herdr.py"
PANE = "w1:p2"
SESSION = "6f1c2a9e-0b7d-4c55-9a3e-1d2f3a4b5c6d"
RESUME = ["--agent-session-id", SESSION, "--", "vibe", "--resume", SESSION]
# Stands for a session folder that exists, so the session can be resumed.
SAVED = "<saved>"
IDENTITY = ["--source", "mistral-vibe", "--agent", "vibe"]
# Ends each argument the fake herdr records; no argument contains it.
ARG_END = "\x1f"

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="the fake herdr binary is a POSIX shell script"
)


@pytest.fixture(scope="module")
def herdr(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A fake herdr that appends its arguments to ``$FAKE_HERDR_CALLS``.

    The reporter gives herdr one second, and the first run of a new executable
    can take that long on a loaded runner: every test shares one fake, run once
    here.
    """
    binary = tmp_path_factory.mktemp("herdr") / "herdr"
    binary.write_text(
        "#!/bin/sh\n"
        f'{{ printf \'%s{ARG_END}\' "$@"; echo; }} >> "$FAKE_HERDR_CALLS"\n'
        'exit "${FAKE_HERDR_EXIT:-0}"\n',
        encoding="utf-8",
    )
    binary.chmod(0o755)
    subprocess.run(
        [binary], env={"FAKE_HERDR_CALLS": os.devnull}, check=True, timeout=10
    )
    return binary


def _report(
    tmp_path: Path,
    herdr: Path,
    payload: object,
    *,
    env: dict[str, str] | None = None,
    exit_code: int = 0,
) -> tuple[int, list[list[str]]]:
    calls = tmp_path / "calls"
    herdr_env = {
        "HERDR_ENV": "1",
        "HERDR_PANE_ID": PANE,
        "HERDR_BIN_PATH": str(herdr),
        "FAKE_HERDR_CALLS": str(calls),
        "FAKE_HERDR_EXIT": str(exit_code),
    }
    if isinstance(payload, dict) and payload.get("transcript_path") == SAVED:
        payload = {**payload, "transcript_path": str(tmp_path)}
    process = subprocess.run(
        [sys.executable, "-I", "-S", str(SCRIPT)],
        input=payload if isinstance(payload, str) else json.dumps(payload),
        env={"PATH": os.environ.get("PATH", ""), **herdr_env, **(env or {})},
        capture_output=True,
        text=True,
        check=False,
    )
    if not calls.exists():
        return process.returncode, []
    recorded = [line.split(ARG_END)[:-1] for line in calls.read_text().splitlines()]
    return process.returncode, [_without_seq(call) for call in recorded]


def _without_seq(call: list[str]) -> list[str]:
    at = call.index("--seq")
    assert call[at + 1].isdigit()
    return call[:at] + call[at + 2 :]


def _main(event: str, **fields: object) -> dict[str, object]:
    return {
        "hook_event_name": event,
        "session_id": SESSION,
        "parent_session_id": None,
        "transcript_path": SAVED,
        **fields,
    }


def _subagent(event: str, **fields: object) -> dict[str, object]:
    return {**_main(event, **fields), "parent_session_id": "root-session"}


def _report_agent(*args: str) -> list[str]:
    return ["pane", "report-agent", PANE, *IDENTITY, *args]


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (
            _main("session_start", source="startup"),
            _report_agent("--state", "idle", *RESUME),
        ),
        (_main("pre_agent"), _report_agent("--state", "working", *RESUME)),
        (_main("pre_llm"), _report_agent("--state", "working", *RESUME)),
        (
            _main("pre_tool", tool_name="file_system.bash"),
            _report_agent("--state", "working", "--message", "bash", *RESUME),
        ),
        (_main("post_tool"), _report_agent("--state", "working", *RESUME)),
        (
            _main(
                "notification",
                notification_type="approval_requested",
                tool_name="file_system.bash",
            ),
            _report_agent("--state", "blocked", "--message", "approval: bash", *RESUME),
        ),
        (
            _main("notification", notification_type="question_asked"),
            _report_agent("--state", "blocked", "--message", "question", *RESUME),
        ),
        (
            _main("notification", notification_type="turn_failed"),
            _report_agent("--state", "idle", *RESUME),
        ),
        (_main("post_agent"), _report_agent("--state", "idle", *RESUME)),
        (
            _main("session_end", reason="exit"),
            ["pane", "release-agent", PANE, *IDENTITY],
        ),
    ],
)
def test_reports_each_hook_as_its_herdr_state(
    tmp_path: Path, herdr: Path, payload: dict[str, object], expected: list[str]
) -> None:
    """*Prepare*: A main session's hook payload, inside a herdr pane.
    *Do*: Run the reporter on it.
    *Assert*: herdr gets the matching state, with the session's resume command
      on every report and a release on exit.
    """
    # Do
    code, calls = _report(tmp_path, herdr, payload)

    # Assert
    assert code == 0
    assert calls == [expected]


def test_a_subagent_reports_working_without_claiming_the_pane(
    tmp_path: Path, herdr: Path
) -> None:
    """*Prepare*: A subagent's ``pre_tool`` payload.
    *Do*: Run the reporter on it.
    *Assert*: herdr gets ``working`` without the subagent's session, so a
      restore resumes the main session.
    """
    # Do
    code, calls = _report(tmp_path, herdr, _subagent("pre_tool", tool_name="read_file"))

    # Assert
    assert code == 0
    assert calls == [_report_agent("--state", "working", "--message", "read_file")]


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (
            _subagent("session_start", source="fork"),
            _report_agent("--state", "idle", *RESUME),
        ),
        (_subagent("post_agent"), _report_agent("--state", "idle", *RESUME)),
    ],
)
def test_a_fork_claims_the_pane_with_its_own_session(
    tmp_path: Path, herdr: Path, payload: dict[str, object], expected: list[str]
) -> None:
    """*Prepare*: Hooks of a ``/rewind`` or ``/branch`` fork, whose payload names
      the session it forked from as its parent.
    *Do*: Run the reporter on them.
    *Assert*: herdr gets the fork's own resume command: only tool hooks can
      come from a subagent.
    """
    # Do
    code, calls = _report(tmp_path, herdr, payload)

    # Assert
    assert code == 0
    assert calls == [expected]


def test_a_session_not_saved_yet_restores_a_new_session(
    tmp_path: Path, herdr: Path
) -> None:
    """*Prepare*: A ``/clear`` session's ``session_start``, before its first
      message saved it.
    *Do*: Run the reporter on it.
    *Assert*: herdr gets plain ``vibe`` as the restore command, since
      ``vibe --resume`` would not find the session.
    """
    # Prepare
    payload = _main(
        "session_start", source="clear", transcript_path=str(tmp_path / "unsaved")
    )

    # Do
    code, calls = _report(tmp_path, herdr, payload)

    # Assert
    assert code == 0
    assert calls == [
        _report_agent("--state", "idle", "--agent-session-id", SESSION, "--", "vibe")
    ]


@pytest.mark.parametrize(
    "tool_name",
    ["mcp_x.$(touch pwned)", "a" * 65, 42],
    ids=["shell-characters", "too-long", "not-a-string"],
)
def test_an_unexpected_tool_name_reaches_herdr_as_no_message(
    tmp_path: Path, herdr: Path, tool_name: object
) -> None:
    """*Prepare*: An approval whose tool name is not a plain identifier.
    *Do*: Run the reporter on it.
    *Assert*: herdr gets ``blocked`` with the generic message, never payload text.
    """
    # Prepare
    payload = _main(
        "notification", notification_type="approval_requested", tool_name=tool_name
    )

    # Do
    code, calls = _report(tmp_path, herdr, payload)

    # Assert
    assert code == 0
    assert calls == [
        _report_agent("--state", "blocked", "--message", "approval", *RESUME)
    ]


@pytest.mark.parametrize(
    ("payload", "env"),
    [
        (_main("post_agent"), {"HERDR_ENV": ""}),
        (_main("post_agent"), {"HERDR_PANE_ID": ""}),
        (_main("post_agent"), {"HERDR_REPORT": "0"}),
        (_main("notification", notification_type="turn_completed"), {}),
        (_main("post_llm"), {}),
        (_main("session_end", reason="clear"), {}),
        (_main("session_end", reason="other"), {}),
        (_main("session_end"), {}),
        (_main("session_end", reason="unknown"), {}),
        ("not json", {}),
        ("[1, 2]", {}),
    ],
    ids=[
        "outside-herdr",
        "no-pane",
        "opted-out",
        "unwired-notification",
        "unwired-hook",
        "session-end-clear",
        "session-end-other",
        "session-end-missing-reason",
        "session-end-unknown-reason",
        "invalid-json",
        "not-an-object",
    ],
)
def test_reports_nothing_when_there_is_nothing_to_report(
    tmp_path: Path, herdr: Path, payload: object, env: dict[str, str]
) -> None:
    """*Prepare*: A payload or an environment the reporter does not act on.
    *Do*: Run the reporter on it.
    *Assert*: It calls herdr nowhere and exits 0, so the hook never fails.
    """
    # Do
    code, calls = _report(tmp_path, herdr, payload, env=env)

    # Assert
    assert code == 0
    assert calls == []


def test_a_failing_herdr_never_fails_the_hook(tmp_path: Path, herdr: Path) -> None:
    """*Prepare*: A herdr binary that exits 1.
    *Do*: Run the reporter on a payload it reports.
    *Assert*: The reporter still exits 0.
    """
    # Do
    code, calls = _report(tmp_path, herdr, _main("post_agent"), exit_code=1)

    # Assert
    assert code == 0
    assert len(calls) == 1


def test_exit_hook_matches_only_exit_reason() -> None:
    """*Prepare*: The packaged herdr plugin's ``hooks.toml``.
    *Do*: Parse its ``hooks`` entries.
    *Assert*: The ``session_end`` hook filters on ``match = "exit"`` so cleared
      or replaced sessions do not spawn the reporter.
    """
    # Do
    hooks = tomllib.loads(HOOKS.read_text(encoding="utf-8"))["hooks"]
    session_end_hooks = [hook for hook in hooks if hook.get("type") == "session_end"]

    # Assert
    assert len(session_end_hooks) == 1
    assert session_end_hooks[0].get("name") == "exit"
    assert session_end_hooks[0].get("match") == "exit"
