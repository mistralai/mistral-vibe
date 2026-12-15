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
async def test_an_instructions_agent_whose_write_failed_is_written_when_set_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Prepare
    (tmp_path / "target").mkdir()
    pins = TargetSessionPins(tmp_path, dict.fromkeys(SessionPin))
    _failing_once(monkeypatch)
    with pytest.raises(OSError):
        await pins.persist_instructions_agent("default")

    # Do
    await pins.persist_instructions_agent("default")
    _target_session_pins.evict_target_pins_cache(tmp_path)
    reopened = await TargetSessionPins.load(tmp_path, create=False)

    # Assert
    assert pins.instructions_agent == "default"
    assert reopened.instructions_agent == "default"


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


@pytest.mark.asyncio
async def test_read_target_pins_caches_by_file_signature_and_invalidates_on_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Prepare
    (tmp_path / "target").mkdir()
    pins = TargetSessionPins(tmp_path, dict.fromkeys(SessionPin))
    await pins.persist(SessionPin.AGENT_NAME, "auto-approve")
    _target_session_pins.evict_target_pins_cache(tmp_path)
    pins_path = tmp_path / "target" / "pins.json"
    reads = 0
    real_read_text = Path.read_text

    def counted_read_text(self: Path, *args: object, **kwargs: object) -> str:
        nonlocal reads
        if self == pins_path:
            reads += 1
        return real_read_text(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_text", counted_read_text)

    # Do
    first = read_target_pins(tmp_path)
    first[SessionPin.ACTIVE_MODEL] = "mutated-by-caller"
    second = read_target_pins(tmp_path)
    reads_after_two = reads

    await pins.persist(SessionPin.ACTIVE_MODEL, "mistral-large")
    third = read_target_pins(tmp_path)
    reads_after_write = reads

    await _target_session_pins.atomic_replace(
        pins_path, '{"agent_name":"auto-approve","active_model":"external-model"}'
    )
    after_external = read_target_pins(tmp_path)
    reads_after_external = reads

    pins_path.unlink()
    fourth = read_target_pins(tmp_path)

    # Assert
    assert reads_after_two == 1
    assert reads_after_write == 1
    assert reads_after_external == 2
    assert second[SessionPin.AGENT_NAME] == "auto-approve"
    assert second[SessionPin.ACTIVE_MODEL] is None
    assert third[SessionPin.ACTIVE_MODEL] == "mistral-large"
    assert after_external[SessionPin.ACTIVE_MODEL] == "external-model"
    assert fourth[SessionPin.AGENT_NAME] is None


@pytest.mark.asyncio
async def test_read_target_pins_does_not_cache_transient_os_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Prepare
    (tmp_path / "target").mkdir()
    pins = TargetSessionPins(tmp_path, dict.fromkeys(SessionPin))
    await pins.persist(SessionPin.AGENT_NAME, "auto-approve")
    _target_session_pins.evict_target_pins_cache(tmp_path)
    pins_path = tmp_path / "target" / "pins.json"
    real_read_text = Path.read_text
    calls = 0

    def fail_first_read(self: Path, *args: object, **kwargs: object) -> str:
        nonlocal calls
        if self == pins_path:
            calls += 1
            if calls == 1:
                raise PermissionError("transient sharing violation")
        return real_read_text(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_text", fail_first_read)

    # Do
    during_error = read_target_pins(tmp_path)
    after_recovery = read_target_pins(tmp_path)

    # Assert
    assert during_error[SessionPin.AGENT_NAME] is None
    assert after_recovery[SessionPin.AGENT_NAME] == "auto-approve"
    assert calls == 2


@pytest.mark.asyncio
async def test_listing_cache_reuses_and_refreshes_the_shared_pins_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "target").mkdir()
    pins = TargetSessionPins(tmp_path, dict.fromkeys(SessionPin))
    await pins.persist(SessionPin.ACTIVE_MODEL, "saved-model")
    path = tmp_path / "target" / "pins.json"
    cache = {}
    reads = 0
    read_text = Path.read_text

    def counted(file: Path, *args: object, **kwargs: object) -> str:
        nonlocal reads
        if file == path:
            reads += 1
        return read_text(file, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_text", counted)

    first = read_target_pins(tmp_path, cache=cache)
    _target_session_pins.evict_target_pins_cache(tmp_path)
    second = read_target_pins(tmp_path, cache=cache)
    shared = read_target_pins(tmp_path)

    assert first == second == shared
    assert shared[SessionPin.ACTIVE_MODEL] == "saved-model"
    assert reads == 0

    path.write_text('{"active_model":"external-model"}')
    refreshed = read_target_pins(tmp_path, cache=cache)
    assert refreshed[SessionPin.ACTIVE_MODEL] == "external-model"
    assert read_target_pins(tmp_path) == refreshed
    assert reads == 1
