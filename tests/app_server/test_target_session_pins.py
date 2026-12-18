from __future__ import annotations

from pathlib import Path

import pytest

from mistralai_vibe_local_harness.vibe._storage import SessionPin
from vibe.app_server import _target_session_pins
from vibe.app_server._target_session_pins import (
    TargetSessionPins,
    copy_target_pins,
    read_target_pins,
)
from vibe.utils.io import FileSignature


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
async def test_older_pins_without_mcp_namespaces_key_remain_readable_and_verified(
    tmp_path: Path,
) -> None:
    pins_path = tmp_path / "target" / "pins.json"
    pins_path.parent.mkdir(parents=True)
    pins_path.write_text('{"active_model":"mistral-large"}', encoding="utf-8")

    loaded = await TargetSessionPins.load(tmp_path, create=False)

    assert loaded.get(SessionPin.ACTIVE_MODEL) == "mistral-large"
    assert loaded.mcp_namespaces == {}
    assert loaded.mcp_namespaces_unreadable is False


@pytest.mark.asyncio
async def test_mcp_namespaces_round_trip_in_target_pins_and_copy_to_fork(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    fork = tmp_path / "fork"
    (source / "target").mkdir(parents=True)
    pins = await TargetSessionPins.load(source, create=True)
    await pins.persist(SessionPin.ACTIVE_MODEL, "mistral-large")
    await pins.save_started(
        mcp_namespaces={
            "user-charts": "mcp_user_charts_3e64c45d",
            "user_charts": "mcp_user_charts_a1b2c3d4",
        }
    )

    copy_target_pins(source, fork)
    reopened = await TargetSessionPins.load(fork, create=False)

    assert reopened.get(SessionPin.ACTIVE_MODEL) == "mistral-large"
    assert reopened.mcp_namespaces == {
        "user-charts": "mcp_user_charts_3e64c45d",
        "user_charts": "mcp_user_charts_a1b2c3d4",
    }
    assert reopened.mcp_namespaces_unreadable is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw_bytes",
    [
        b"{corrupt",
        b"\xff\xfe",
        b'{"active_model":"m","mcp_namespaces":null}',
        b'{"mcp_namespaces":["not-a-dict"]}',
    ],
)
async def test_corrupt_or_invalid_pins_file_marks_mcp_namespaces_unreadable_and_preserves_marker(
    tmp_path: Path, raw_bytes: bytes
) -> None:
    pins_path = tmp_path / "target" / "pins.json"
    pins_path.parent.mkdir(parents=True)
    pins_path.write_bytes(raw_bytes)

    loaded = await TargetSessionPins.load(tmp_path, create=False)
    assert loaded.mcp_namespaces == {}
    assert loaded.mcp_namespaces_unreadable is True

    # Attempting to persist guessed namespaces must not clear the unreadable state.
    assert not await loaded.persist_mcp_namespaces({"user-charts": "mcp_user_charts"})

    # Persisting an unrelated SessionPin keeps the unreadable marker on disk.
    assert await loaded.persist(SessionPin.AGENT_NAME, "auto-approve")
    reloaded = await TargetSessionPins.load(tmp_path, create=False)
    assert reloaded.get(SessionPin.AGENT_NAME) == "auto-approve"
    assert reloaded.mcp_namespaces == {}
    assert reloaded.mcp_namespaces_unreadable is True


@pytest.mark.asyncio
async def test_persist_mcp_namespaces_skips_disk_write_when_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "target").mkdir()
    pins = await TargetSessionPins.load(tmp_path, create=True)
    await pins.save_started(mcp_namespaces={"charts": "mcp_charts"})

    async def fail_write(_path: Path, _content: str) -> None:
        raise AssertionError("unchanged namespaces must not write to disk")

    monkeypatch.setattr(_target_session_pins, "atomic_replace", fail_write)

    assert not await pins.persist_mcp_namespaces({"charts": "mcp_charts"})


@pytest.mark.asyncio
async def test_stat_permission_error_marks_mcp_namespaces_unreadable_unlike_missing_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Missing file is verified and readable (empty).
    missing = await TargetSessionPins.load(tmp_path, create=False)
    assert missing.mcp_namespaces == {}
    assert missing.mcp_namespaces_unreadable is False

    # Existing file whose stat() fails with PermissionError fails closed without caching.
    pins_path = tmp_path / "target" / "pins.json"
    pins_path.parent.mkdir(parents=True)
    pins_path.write_text('{"mcp_namespaces":{"charts":"mcp_charts"}}', encoding="utf-8")

    real_stat = Path.stat

    def _deny_stat(self: Path, *args: object, **kwargs: object) -> object:
        if self == pins_path:
            raise PermissionError("cannot stat pins.json")
        return real_stat(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "stat", _deny_stat)
    denied = await TargetSessionPins.load(tmp_path, create=False)
    assert denied.mcp_namespaces == {}
    assert denied.mcp_namespaces_unreadable is True

    monkeypatch.setattr(Path, "stat", real_stat)
    recovered = await TargetSessionPins.load(tmp_path, create=False)
    assert recovered.mcp_namespaces == {"charts": "mcp_charts"}
    assert recovered.mcp_namespaces_unreadable is False


@pytest.mark.asyncio
async def test_before_start_mcp_namespace_persist_keeps_unstarted_session_pins_in_memory(
    tmp_path: Path,
) -> None:
    pins = await TargetSessionPins.load(tmp_path, create=True)
    await pins.persist(SessionPin.ACTIVE_MODEL, "mistral-large")

    assert await pins.persist_mcp_namespaces({
        "user-charts": "mcp_user_charts_3e64c45d"
    })
    # Before save_started, only mcp_namespaces was written to disk.
    mid = await TargetSessionPins.load(tmp_path, create=False)
    assert mid.get(SessionPin.ACTIVE_MODEL) is None
    assert mid.mcp_namespaces == {"user-charts": "mcp_user_charts_3e64c45d"}

    await pins.save_started()
    after = await TargetSessionPins.load(tmp_path, create=False)
    assert after.get(SessionPin.ACTIVE_MODEL) == "mistral-large"
    assert after.mcp_namespaces == {"user-charts": "mcp_user_charts_3e64c45d"}


@pytest.mark.asyncio
async def test_transient_read_error_does_not_overwrite_valid_pins_or_namespaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pins_path = tmp_path / "target" / "pins.json"
    pins_path.parent.mkdir(parents=True)
    pins_path.write_text(
        '{"active_model":"mistral-large","agent_name":"auto-approve",'
        '"instructions_agent":"default",'
        '"mcp_namespaces":{"user-charts":"mcp_user_charts_3e64c45d"}}',
        encoding="utf-8",
    )

    real_read_text = Path.read_text
    deny = True

    def _maybe_deny_read(self: Path, *args: object, **kwargs: object) -> str:
        if deny and self == pins_path:
            raise PermissionError("transient read failure")
        return real_read_text(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_text", _maybe_deny_read)
    loaded = await TargetSessionPins.load(tmp_path, create=False)
    assert loaded.mcp_namespaces_unreadable is True

    # While read still fails with OSError, both pin writes and namespace writes
    # refuse rather than clobbering valid on-disk bytes or returning silently.
    with pytest.raises(PermissionError):
        await loaded.persist(SessionPin.REASONING_EFFORT, "high")
    with pytest.raises(PermissionError):
        await loaded.persist_mcp_namespaces({"user_charts": "mcp_user_charts_a1b2c3d4"})

    # Once reads recover, persisting one pin preserves untouched pins and namespaces.
    deny = False
    assert await loaded.persist(SessionPin.REASONING_EFFORT, "high")

    reopened = await TargetSessionPins.load(tmp_path, create=False)
    assert reopened.get(SessionPin.ACTIVE_MODEL) == "mistral-large"
    assert reopened.get(SessionPin.AGENT_NAME) == "auto-approve"
    assert reopened.get(SessionPin.REASONING_EFFORT) == "high"
    assert reopened.instructions_agent == "default"
    assert reopened.mcp_namespaces == {"user-charts": "mcp_user_charts_3e64c45d"}
    assert reopened.mcp_namespaces_unreadable is False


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


@pytest.mark.asyncio
async def test_listing_cache_warming_shared_pins_cache_does_not_hide_mcp_namespaces(
    tmp_path: Path,
) -> None:
    (tmp_path / "target").mkdir()
    pins = TargetSessionPins(tmp_path, dict.fromkeys(SessionPin))
    await pins.persist(SessionPin.ACTIVE_MODEL, "saved-model")
    await pins.persist_mcp_namespaces({"user-charts": "mcp_user_charts_3e64c45d"})
    cache = {}

    listed = read_target_pins(tmp_path, cache=cache)
    assert listed[SessionPin.ACTIVE_MODEL] == "saved-model"
    _target_session_pins.evict_target_pins_cache(tmp_path)
    # Re-warming the shared pins cache from a scalar-only listing cache entry
    # must never hide saved mcp_namespaces when opening the Session.
    assert read_target_pins(tmp_path, cache=cache)[SessionPin.ACTIVE_MODEL] == (
        "saved-model"
    )

    reopened = await TargetSessionPins.load(tmp_path, create=False)
    assert reopened.get(SessionPin.ACTIVE_MODEL) == "saved-model"
    assert reopened.mcp_namespaces == {"user-charts": "mcp_user_charts_3e64c45d"}
    assert await reopened.persist(SessionPin.AGENT_NAME, "auto-approve")

    _target_session_pins.evict_target_pins_cache(tmp_path)
    verified = await TargetSessionPins.load(tmp_path, create=False)
    assert verified.get(SessionPin.AGENT_NAME) == "auto-approve"
    assert verified.mcp_namespaces == {"user-charts": "mcp_user_charts_3e64c45d"}


@pytest.mark.asyncio
async def test_instructions_agent_and_mcp_namespaces_preserve_each_other_across_writes_fork_and_cache(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    fork = tmp_path / "fork"
    (source / "target").mkdir(parents=True)
    pins = await TargetSessionPins.load(source, create=True)
    await pins.persist(SessionPin.ACTIVE_MODEL, "saved-model")
    await pins.save_started(mcp_namespaces={"user-charts": "mcp_user_charts_3e64c45d"})

    await pins.persist_instructions_agent("default")
    assert await pins.persist_mcp_namespaces({
        "user_charts": "mcp_user_charts_a1b2c3d4"
    })
    _target_session_pins.evict_target_pins_cache(source)
    assert (
        await TargetSessionPins.load(source, create=False)
    ).instructions_agent == "default"
    await pins.persist_instructions_agent("reviewer")

    _target_session_pins.evict_target_pins_cache(source)
    reloaded = await TargetSessionPins.load(source, create=False)
    assert reloaded.instructions_agent == "reviewer"
    assert reloaded.mcp_namespaces == {
        "user-charts": "mcp_user_charts_3e64c45d",
        "user_charts": "mcp_user_charts_a1b2c3d4",
    }

    copy_target_pins(source, fork, extra_mcp_namespaces={"extra": "mcp_extra"})
    cache: dict[
        Path, tuple[FileSignature, dict[SessionPin, str | None], str | None]
    ] = {}
    listed = read_target_pins(fork, cache=cache)
    assert listed[SessionPin.ACTIVE_MODEL] == "saved-model"
    entry = cache[fork / "target" / "pins.json"]
    assert entry[2] == "reviewer"

    _target_session_pins.evict_target_pins_cache(fork)
    assert read_target_pins(fork, cache=cache)[SessionPin.ACTIVE_MODEL] == "saved-model"
    forked = await TargetSessionPins.load(fork, create=False)
    assert forked.instructions_agent == "reviewer"
    assert forked.mcp_namespaces == {
        "extra": "mcp_extra",
        "user-charts": "mcp_user_charts_3e64c45d",
        "user_charts": "mcp_user_charts_a1b2c3d4",
    }


@pytest.mark.asyncio
async def test_persist_instructions_agent_preserves_unreadable_marker_and_recovers_after_transient_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    corrupt_dir = tmp_path / "corrupt"
    corrupt_path = corrupt_dir / "target" / "pins.json"
    corrupt_path.parent.mkdir(parents=True)
    corrupt_path.write_text('{"mcp_namespaces":null}', encoding="utf-8")

    corrupt = await TargetSessionPins.load(corrupt_dir, create=False)
    assert corrupt.mcp_namespaces_unreadable is True
    await corrupt.persist_instructions_agent("reviewer")
    _target_session_pins.evict_target_pins_cache(corrupt_dir)
    reopened_corrupt = await TargetSessionPins.load(corrupt_dir, create=False)
    assert reopened_corrupt.instructions_agent == "reviewer"
    assert reopened_corrupt.mcp_namespaces_unreadable is True

    transient_dir = tmp_path / "transient"
    transient_path = transient_dir / "target" / "pins.json"
    transient_path.parent.mkdir(parents=True)
    transient_path.write_text(
        '{"active_model":"mistral-large","instructions_agent":"default",'
        '"mcp_namespaces":{"user-charts":"mcp_user_charts_3e64c45d"}}',
        encoding="utf-8",
    )

    real_read_text = Path.read_text
    deny = True

    def _maybe_deny(self: Path, *args: object, **kwargs: object) -> str:
        if deny and self == transient_path:
            raise PermissionError("transient read failure")
        return real_read_text(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_text", _maybe_deny)
    loaded = await TargetSessionPins.load(transient_dir, create=False)
    assert loaded.mcp_namespaces_unreadable is True

    with pytest.raises(PermissionError):
        await loaded.persist_instructions_agent("reviewer")
    assert loaded.instructions_agent == "reviewer"

    deny = False
    await loaded.persist_instructions_agent("reviewer")
    _target_session_pins.evict_target_pins_cache(transient_dir)
    recovered = await TargetSessionPins.load(transient_dir, create=False)
    assert recovered.get(SessionPin.ACTIVE_MODEL) == "mistral-large"
    assert recovered.instructions_agent == "reviewer"
    assert recovered.mcp_namespaces == {"user-charts": "mcp_user_charts_3e64c45d"}
    assert recovered.mcp_namespaces_unreadable is False


@pytest.mark.asyncio
async def test_failed_instructions_agent_clear_survives_unreadable_recheck(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pins_path = tmp_path / "target" / "pins.json"
    pins_path.parent.mkdir(parents=True)
    pins_path.write_text(
        '{"active_model":"mistral-large","instructions_agent":"default",'
        '"mcp_namespaces":null}',
        encoding="utf-8",
    )

    loaded = await TargetSessionPins.load(tmp_path, create=False)
    assert loaded.instructions_agent == "default"
    assert loaded.mcp_namespaces_unreadable is True

    real_replace = _target_session_pins.atomic_replace
    fail_write = True

    async def _maybe_fail_replace(path: Path, content: str) -> None:
        if fail_write and path == pins_path:
            raise OSError("disk full")
        await real_replace(path, content)

    monkeypatch.setattr(_target_session_pins, "atomic_replace", _maybe_fail_replace)
    with pytest.raises(OSError, match="disk full"):
        await loaded.persist_instructions_agent(None)
    assert loaded.instructions_agent is None

    # A subsequent recheck (recover or pin persist) must not undo the pending clear.
    await loaded.recover_mcp_namespaces()
    assert loaded.instructions_agent is None

    fail_write = False
    assert await loaded.persist(SessionPin.REASONING_EFFORT, "high")
    assert loaded.instructions_agent is None

    _target_session_pins.evict_target_pins_cache(tmp_path)
    reloaded = await TargetSessionPins.load(tmp_path, create=False)
    assert reloaded.instructions_agent is None
    assert reloaded.get(SessionPin.REASONING_EFFORT) == "high"
    assert reloaded.mcp_namespaces_unreadable is True
