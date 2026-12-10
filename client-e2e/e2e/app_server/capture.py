"""Adapt an app-server scenario to the generic PTY harness."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
import json
import os
from pathlib import Path
import select
import shutil
import subprocess
import tempfile

from e2e.app_server.config import (
    ACK_PREFIX,
    CLIENT_BIN,
    COLUMNS,
    FENCE_KEY,
    MINIMAL_HOME_CONFIG,
    REPLAY_BIN,
    REPLAY_NOW_MS,
    ROWS,
    WORKSPACE_DIR,
)
from e2e.app_server.replay import replay_fixture
from e2e.app_server.scenario import Action, AppServerEvent, Request, Scenario
from e2e.pty.capture import CaptureSpec, Launcher, ResumeReport, capture, exec_launch
from e2e.pty.screen import Snapshot

# The client probes the terminal background (OSC 11) and falls back to the OS
# appearance, so a scenario that renders before the config lands would follow
# the host. Answer dark by default; a scenario overrides it by query string.
# The startup probe (terminal_probe) reads until the Device Attributes (DA1)
# reply, which every terminal sends; unanswered, each launch waits out the
# 500 ms tty_query timeout. Answer as a VT220 with color and leave the probe's
# other queries (palette, pixel reports, XTVERSION) unanswered, as a terminal
# without those features would.
_DEFAULT_TERMINAL_RESPONSES = {
    "\x1b]11;?\x07": "\x1b]11;rgb:0000/0000/0000\x1b\\",
    "\x1b[c": "\x1b[?62;22c",
}

# setup/* is per-scenario: every interactive run sends a pre-session
# setup/status (the base fixture's hasApiKey:true keeps the wizard closed),
# but only the onboarding scenarios pin it via request_methods — adding it
# here would churn ~150 unrelated goldens with an identical empty-params frame.
_COMPARED_METHODS = frozenset({
    "callback/result",
    "config/model/write",
    "config/write",
    "connector_catalog/toggle",
    "feedback/record",
    "feedback/shouldShow",
    "goal/clear",
    "goal/set",
    "mcp_catalog/add",
    "mcp_catalog/login",
    "mcp_catalog/logout",
    "mcp_catalog/toggle",
    "session/agent/update",
    "session/approvalPolicy/update",
    "session/compact",
    "session/shellCommand",
    "session/turn/enqueue",
    "session/turn/queue/edit/abandon",
    "session/turn/queue/edit/cancel",
    "session/turn/queue/edit/save",
    "session/turn/queue/edit/start",
    "session/turn/queue/remove",
    "session/turn/queue/replace",
    "session/turn/queue/steer",
    "turn/interrupt",
    "turn/start",
    "turn/steer",
    "workspace/trust/decision",
})

# Telemetry whose properties vary per run (startup timings, generated recording
# and message ids) never reaches the goldens, even when a scenario opts into
# comparing `telemetry/record`.
_VOLATILE_TELEMETRY_EVENTS = frozenset({
    "vibe.startup",
    "vibe.at_mention_inserted",
    "vibe.audio.transcription.start",
    "vibe.audio.transcription.cancel_recording",
    "vibe.audio.transcription.done",
    "vibe.audio.transcription.error",
})


@dataclass(frozen=True)
class Capture:
    snapshots: list[Snapshot]
    actions: list[Action]
    requests: list[Request]
    final: Snapshot
    """The last settled frame, which screen and clipboard expectations check."""
    titles: tuple[str, ...] = ()
    resume_reports: tuple[ResumeReport, ...] = ()
    exit_output: str = ""


@dataclass(frozen=True)
class HeadlessCapture:
    stdout_before_completion: list[Mapping[str, object]]
    stdout: list[Mapping[str, object]]
    stderr: str
    returncode: int
    requests: list[Request]
    stdout_text: str = ""
    """Raw stdout, for a text run that prints only once the turn completes."""


def capture_scenario(scenario: Scenario, launch: Launcher = exec_launch) -> Capture:
    """Capture one Vibe scenario with the client binary."""
    with _isolated_home() as home, replay_fixture(scenario) as fixture:
        step_dir, step_fifo, step_fd = (
            _step_fifo() if _has_releases(scenario) else (None, None, None)
        )
        action_log = Path(home, "actions.jsonl")
        request_log = Path(home, "requests.jsonl")
        env = _environment(home, fixture, scenario.env, action_log, request_log)
        if step_fifo is not None:
            env["VIBE_REPLAY_STEP_FIFO"] = step_fifo
        spec = CaptureSpec(
            command=(os.fspath(CLIENT_BIN), *scenario.client_args),
            cwd=os.fspath(WORKSPACE_DIR),
            env=env,
            rows=ROWS,
            columns=COLUMNS,
            ack_prefix=ACK_PREFIX,
            fence_key=FENCE_KEY,
            steps=tuple(step.text for step in scenario.steps),
            resizes=tuple(step.resize for step in scenario.steps),
            settle_per_key=scenario.settle_per_key,
            exit_after_last_step=scenario.exit_after_last_step,
            terminal_responses=tuple(
                (query.encode(), response.encode())
                for query, response in {
                    **_DEFAULT_TERMINAL_RESPONSES,
                    **scenario.terminal_responses,
                }.items()
            ),
            exit_responses=tuple(
                (trigger.encode(), reply.encode())
                for trigger, reply in scenario.exit_responses.items()
            ),
            typeahead=scenario.typeahead,
        )
        try:
            frames = capture(
                spec,
                releases=tuple(step.release for step in scenario.steps),
                releases_after=tuple(step.release_after for step in scenario.steps),
                startup_label=scenario.startup_snapshot,
                step_labels=tuple(step.snapshot for step in scenario.steps),
                step_fd=step_fd,
                launch=launch,
            )
            return Capture(
                frames.snapshots,
                _read_actions(action_log),
                _read_requests(request_log, scenario.request_methods),
                frames.final,
                frames.titles,
                frames.resume_reports,
                frames.exit_output,
            )
        finally:
            if step_fd is not None:
                os.close(step_fd)
            if step_fifo is not None:
                os.unlink(step_fifo)
            if step_dir is not None:
                shutil.rmtree(step_dir, ignore_errors=True)


def _headless_events(scenario: Scenario) -> list[AppServerEvent]:
    """Return the single event batch, requiring a final turn/completed."""
    batches = scenario.event_batches()
    if len(batches) != 1 or not batches[0]:
        raise ValueError("headless scenarios require exactly one non-empty event batch")
    events = batches[0]
    if events[-1].get("method") != "turn/completed":
        raise ValueError("headless scenario must end with turn/completed")
    if (scenario.headless_stdout is None) == (not scenario.stdout_before_completion):
        raise ValueError(
            "headless scenario needs exactly one of stdout_before_completion (JSONL)"
            " or headless_stdout (text)"
        )
    return events


def _text_capture(process: subprocess.Popen[str], request_log: Path) -> HeadlessCapture:
    """Capture a text run's whole stdout once it exits."""
    stdout_text, stderr = process.communicate(timeout=10)
    return HeadlessCapture(
        stdout_before_completion=[],
        stdout=[],
        stderr=stderr,
        returncode=process.returncode,
        requests=_read_logged_requests(request_log),
        stdout_text=stdout_text,
    )


def capture_headless_scenario(scenario: Scenario) -> HeadlessCapture:
    """Capture JSONL before releasing the final `turn/completed`, or all stdout without any."""
    events = _headless_events(scenario)

    with _isolated_home() as home, replay_fixture(scenario) as fixture:
        step_dir, step_fifo, step_fd = _step_fifo()
        action_log = Path(home, "actions.jsonl")
        request_log = Path(home, "requests.jsonl")
        env = _environment(home, fixture, scenario.env, action_log, request_log)
        env["VIBE_REPLAY_STEP_FIFO"] = step_fifo
        process = subprocess.Popen(
            (CLIENT_BIN, *scenario.client_args),
            cwd=WORKSPACE_DIR,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            if scenario.headless_stdout is not None:
                os.write(step_fd, b"\0" * len(events))
                return _text_capture(process, request_log)
            os.write(step_fd, b"\0" * (len(events) - 1))
            if process.stdout is None:
                raise RuntimeError("headless client stdout is unavailable")
            ready, _, _ = select.select([process.stdout], [], [], 5.0)
            if not ready:
                raise TimeoutError(
                    "headless client emitted no output before turn/completed"
                )
            first_line = process.stdout.readline()
            if process.poll() is not None:
                raise RuntimeError("headless client exited before turn/completed")
            os.write(step_fd, b"\0")
            stdout_tail, stderr = process.communicate(timeout=10)
            before_completion = [json.loads(first_line)]
            stdout = before_completion + [
                json.loads(line) for line in stdout_tail.splitlines() if line
            ]
            return HeadlessCapture(
                stdout_before_completion=before_completion,
                stdout=stdout,
                stderr=stderr,
                returncode=process.returncode,
                requests=_read_logged_requests(request_log),
            )
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
            os.close(step_fd)
            os.unlink(step_fifo)
            shutil.rmtree(step_dir, ignore_errors=True)


def _has_releases(scenario: Scenario) -> bool:
    return any(step.release or step.release_after for step in scenario.steps)


def _step_fifo() -> tuple[str, str, int]:
    directory = tempfile.mkdtemp(prefix="e2e_replay_step_")
    path = os.path.join(directory, "events")
    os.mkfifo(path)
    return directory, path, os.open(path, os.O_RDWR | os.O_NONBLOCK)


@contextmanager
def _isolated_home() -> Iterator[str]:
    home = tempfile.mkdtemp(prefix="e2e_home_")
    Path(home, "config.toml").write_text(MINIMAL_HOME_CONFIG)
    try:
        yield home
    finally:
        shutil.rmtree(home, ignore_errors=True)


def _environment(
    home: str,
    fixture: str,
    overrides: Mapping[str, str],
    action_log: Path,
    request_log: Path,
) -> dict[str, str]:
    environment = os.environ.copy()
    # The pin is server-owned (clients learn it via setup/status); a host-set value would leak into goldens.
    environment.pop("VIBE_CUSTOM_CONSOLE_URL", None)
    # A host terminal's OSC 7577 token must never leak into unrelated scenarios.
    environment.pop("OSC7577_TOKEN", None)
    environment.pop("VIBE_INVOCATION_BIN", None)
    # A host tmux would receive copies through `tmux load-buffer` instead of the PTY.
    environment.pop("TMUX", None)
    environment.pop("TMUX_PANE", None)
    environment.update({
        "TERM": "xterm-256color",
        # Pin truecolor so the host's COLORTERM never decides the rendered colors.
        "COLORTERM": "truecolor",
        # Pin a non-VS Code terminal the detector maps by name, so the host's
        # TERM_PROGRAM never decides the promo banner and terminal detection
        # never falls through to the host terminal's env markers.
        "TERM_PROGRAM": "ghostty",
        "COLUMNS": str(COLUMNS),
        "LINES": str(ROWS),
        "VIBE_HOME": home,
        "MISTRAL_API_KEY": "fake-key",
        "VIBE_TEST_DISABLE_KEYRING": "1",
        "FORCE_COLOR": "1",
        "VIBE_THEME": "ansi-dark",
        "VIBE_REPLAY_FIXTURE": fixture,
        "VIBE_REPLAY_BIN": os.fspath(REPLAY_BIN),
        "VIBE_REPLAY_NOW_MS": str(REPLAY_NOW_MS),
        "VIBE_E2E_ACTION_LOG": os.fspath(action_log),
        "VIBE_REPLAY_REQUEST_LOG": os.fspath(request_log),
        # Replay types at machine speed, so the trust gate answers at once.
        "VIBE_TEST_TRUST_GRACE_MS": "0",
        "VIBE_TEST_RESUME_PICKER_GRACE_MS": "0",
        # Pin the terminal key so the PTY's device name never reaches a golden.
        "VIBE_TERMINAL_KEY": "e2e-terminal",
        **overrides,
        # Keep clipboard assertions inside the PTY instead of mutating the host.
        "SSH_TTY": "/dev/pts/0",
    })
    environment.pop("NO_COLOR", None)
    return environment


def _read_actions(path: Path) -> list[Action]:
    if not path.exists():
        return []
    return [Action(**json.loads(line)) for line in path.read_text().splitlines()]


def _read_requests(path: Path, extra_methods: frozenset[str]) -> list[Request]:
    """Return the RPCs whose wire contract the goldens pin."""
    methods = _COMPARED_METHODS | extra_methods
    return [
        request
        for request in _read_logged_requests(path)
        if _compared_request(request, methods)
    ]


def _read_logged_requests(path: Path) -> list[Request]:
    """Return every logged client-to-server request, unfiltered."""
    if not path.exists():
        return []
    return [
        Request(message["method"], message.get("params", {}))
        for line in path.read_text().splitlines()
        if (message := json.loads(line)).get("method")
    ]


def _compared_request(request: Request, methods: frozenset[str]) -> bool:
    if request.method != "telemetry/record":
        return request.method in methods
    if request.params.get("name") in _VOLATILE_TELEMETRY_EVENTS:
        return False
    if "telemetry/record" in methods:
        return True
    if request.params.get("name") == "vibe.user_rating_feedback":
        return True
    return (
        request.params.get("name") == "vibe.slash_command_used"
        and request.params.get("properties", {}).get("command_type") == "skill"
    )
