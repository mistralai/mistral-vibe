from __future__ import annotations

from pathlib import Path

import pytest

from mistralai_vibe_local_harness.vibe._storage import SessionPin
from vibe.app_server import _target_session_pins
from vibe.app_server._target_session_pins import TargetSessionPins, read_target_pins


def _failing_once(monkeypatch: pytest.MonkeyPatch) -> None:
    write = _target_session_pins.atomic_replace
    calls = 0

    async def fail_once(path: Path, content: str) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("disk full")
        await write(path, content)

    monkeypatch.setattr(_target_session_pins, "atomic_replace", fail_once)


@pytest.mark.asyncio
async def test_a_pin_whose_write_failed_is_written_when_set_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Prepare
    (tmp_path / "target").mkdir()
    pins = TargetSessionPins(tmp_path, dict.fromkeys(SessionPin))
    _failing_once(monkeypatch)
    with pytest.raises(OSError):
        await pins.persist(SessionPin.AGENT_NAME, "auto-approve")

    # Do
    retried = await pins.persist(SessionPin.AGENT_NAME, "auto-approve")

    # Assert
    assert retried
    assert pins.get(SessionPin.AGENT_NAME) == "auto-approve"
    assert read_target_pins(tmp_path)[SessionPin.AGENT_NAME] == "auto-approve"


@pytest.mark.asyncio
async def test_a_start_pin_whose_first_write_failed_is_written_when_set_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Prepare
    (tmp_path / "target").mkdir()
    pins = TargetSessionPins(tmp_path, None)
    await pins.persist(SessionPin.AGENT_NAME, "auto-approve")
    _failing_once(monkeypatch)
    with pytest.raises(OSError):
        await pins.save_started()

    # Do
    retried = await pins.persist(SessionPin.AGENT_NAME, "auto-approve")

    # Assert
    assert retried
    assert read_target_pins(tmp_path)[SessionPin.AGENT_NAME] == "auto-approve"
