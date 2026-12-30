"""A target-runtime session a released Vibe saved resumes on this build.

Users keep their sessions across updates: a session the latest released Vibe saved must
take the next message on this build.

Installs the latest released `mistral-vibe` from the package index into its own venv,
saves a session with it, and resumes it with this checkout's `vibe -p --resume`. The
target runtime this checkout runs is the `mistralai-vibe-harness` its lock pins.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from tests.e2e.agent_loop_characterization.support import assistant_text_chunks
from tests.e2e.common import VIBE_EXECUTABLE, read_export, write_e2e_config
from tests.e2e.mock_server import ChatCompletionsRequestPayload, StreamingMockServer
from tests.offline import keep_offline

pytestmark = [
    pytest.mark.timeout(600),
    pytest.mark.online_setup,
    pytest.mark.usefixtures("setup_e2e_env"),
]

_TARGET_RUNTIME = "experimental_target_runtime = true"


def _text_reply(
    _request_index: int, _payload: ChatCompletionsRequestPayload
) -> list[dict[str, object]]:
    return assistant_text_chunks("All done.")


def _user_texts(payload: ChatCompletionsRequestPayload) -> list[str]:
    return [
        str(message.get("content", ""))
        for message in payload.get("messages", [])
        if message.get("role") == "user"
    ]


def _install_latest_release(tmp_path: Path) -> Path:
    venv = tmp_path / "vibe-latest"
    subprocess.run(
        ["uv", "venv", "--no-config", "--python", sys.executable, str(venv)], check=True
    )
    bin_dir = venv / ("Scripts" if os.name == "nt" else "bin")
    subprocess.run(
        [
            "uv",
            "pip",
            "install",
            "--no-config",
            "--python",
            str(bin_dir / "python"),
            "mistral-vibe",
        ],
        check=True,
    )
    return bin_dir / "vibe"


def _run(
    vibe: Path | str, workdir: Path, args: list[str]
) -> subprocess.CompletedProcess[str]:
    environment = os.environ.copy()
    # This checkout's tests must not leak into the released build's imports.
    environment.pop("PYTHONPATH", None)
    return subprocess.run(
        [str(vibe), "--workdir", str(workdir), *args],
        capture_output=True,
        text=True,
        timeout=120,
        env=environment,
        check=False,
    )


@pytest.mark.parametrize("streaming_mock_server", [_text_reply], indirect=True)
def test_a_session_a_released_vibe_saved_takes_a_message_on_this_build(
    streaming_mock_server: StreamingMockServer,
    e2e_workdir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A released Vibe saves a target-runtime session that ran one turn.
    *Do*: Send that session a message with this build's `vibe -p --resume`.
    *Assert*: The turn completes in the same session, and the model sees the first
    message in its history.
    """
    # Prepare
    released_vibe = _install_latest_release(tmp_path)
    keep_offline(monkeypatch)
    write_e2e_config(
        Path(os.environ["VIBE_HOME"]),
        streaming_mock_server.api_base,
        settings=(_TARGET_RUNTIME,),
    )
    saved = _run(
        released_vibe,
        e2e_workdir,
        ["-p", "first message", "--output-dir", str(tmp_path / "saved")],
    )
    if saved.returncode != 0:
        pytest.fail(f"the released vibe could not save a session: {saved.stderr}")
    requests_before_resume = len(streaming_mock_server.requests)
    export = json.loads(
        (tmp_path / "saved" / "export.json").read_text(encoding="utf-8")
    )
    session_id = export["session_id"]
    session_dir = (
        Path(os.environ["VIBE_HOME"]) / "logs" / "session" / "unified" / session_id
    )
    meta = json.loads((session_dir / "meta.json").read_text(encoding="utf-8"))
    if meta["runtime"] != "target":
        pytest.fail(
            f"the released vibe saved a {meta['runtime']!r} session, not a target one"
        )

    # Do
    resumed = _run(
        VIBE_EXECUTABLE,
        e2e_workdir,
        [
            "-p",
            "second message",
            "--resume",
            session_id,
            "--output-dir",
            str(tmp_path / "resumed"),
        ],
    )

    # Assert
    assert resumed.returncode == 0, resumed.stderr
    assert "All done." in resumed.stdout
    assert read_export(tmp_path / "resumed").session_id == session_id
    assert len(streaming_mock_server.requests) == requests_before_resume + 1
    last = _user_texts(streaming_mock_server.requests[-1])
    assert any("first message" in text for text in last)
    assert any("second message" in text for text in last)
