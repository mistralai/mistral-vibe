from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import pytest

from vibe.app_server import _event_id_ceilings
from vibe.app_server._event_id_ceilings import BLOCK, CEILING_FILENAME, EventIdCeilings
from vibe.utils.io import ReadSafeResult


def _ceilings(root: Path) -> EventIdCeilings:
    return EventIdCeilings(lambda session_id: root / "unified" / session_id)


async def _persisted(root: Path, session_id: str) -> int:
    ceilings = _ceilings(root)
    await ceilings.load(session_id)
    return ceilings.floor(session_id)


def _session_dir(root: Path, session_id: str) -> Path:
    path = root / "unified" / session_id
    path.mkdir(parents=True)
    return path


@pytest.mark.asyncio
async def test_a_new_app_server_numbers_above_every_id_a_client_received(
    tmp_path: Path,
) -> None:
    _session_dir(tmp_path, "s")
    before = _ceilings(tmp_path)
    for event_id in range(1, 2 * BLOCK + 5):
        await before.cover("s", event_id)

    assert (await _persisted(tmp_path, "s")) > 2 * BLOCK + 4


@pytest.mark.asyncio
async def test_handing_out_the_floor_itself_keeps_it(tmp_path: Path) -> None:
    _session_dir(tmp_path, "s")
    ceilings = _ceilings(tmp_path)
    await ceilings.cover("s", 1)
    floor = ceilings.floor("s")

    for _ in range(3):
        await ceilings.cover("s", floor)

    assert ceilings.floor("s") == floor
    assert (await _persisted(tmp_path, "s")) == floor


@pytest.mark.asyncio
async def test_another_app_server_never_lowers_the_ceiling(tmp_path: Path) -> None:
    _session_dir(tmp_path, "s")
    behind = _ceilings(tmp_path)
    await behind.load("s")
    ahead = _ceilings(tmp_path)
    await ahead.cover("s", 5 * BLOCK)

    await behind.cover("s", 1)

    assert (await _persisted(tmp_path, "s")) == 6 * BLOCK


@pytest.mark.asyncio
async def test_a_failed_write_is_retried_once_per_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _session_dir(tmp_path, "s")
    writes: list[Path] = []

    def failing_write(path: Path, _data: bytes) -> None:
        writes.append(path)
        raise OSError("disk full")

    monkeypatch.setattr(_event_id_ceilings, "atomic_write_bytes", failing_write)
    ceilings = _ceilings(tmp_path)

    for event_id in range(1, BLOCK + 3):
        await ceilings.cover("s", event_id)

    assert len(writes) == 2


@pytest.mark.asyncio
async def test_a_session_without_a_folder_or_a_ceiling_starts_from_zero(
    tmp_path: Path,
) -> None:
    await _ceilings(tmp_path).cover("missing", 7)

    assert (await _persisted(tmp_path, "missing")) == 0
    assert not (tmp_path / "unified" / "missing").exists()


@pytest.mark.asyncio
async def test_an_unreadable_ceiling_starts_from_zero(tmp_path: Path) -> None:
    (_session_dir(tmp_path, "s") / CEILING_FILENAME).write_text("{")

    assert (await _persisted(tmp_path, "s")) == 0


@pytest.mark.asyncio
async def test_ids_streamed_before_the_session_folder_exists_are_recorded_once_it_does(
    tmp_path: Path,
) -> None:
    ceilings = _ceilings(tmp_path)
    await ceilings.cover("s", 1)
    _session_dir(tmp_path, "s")

    await ceilings.cover("s", 2)

    assert (await _persisted(tmp_path, "s")) >= 2


@pytest.mark.asyncio
async def test_the_ceiling_file_is_read_and_written_off_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _session_dir(tmp_path, "s")
    on_loop: list[bool] = []

    def on_loop_thread() -> bool:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return False
        return True

    real_read, real_write = (
        _event_id_ceilings.read_safe,
        _event_id_ceilings.atomic_write_bytes,
    )

    def recording_read(path: Path) -> ReadSafeResult:
        on_loop.append(on_loop_thread())
        return real_read(path)

    def recording_write(path: Path, data: bytes) -> None:
        on_loop.append(on_loop_thread())
        real_write(path, data)

    monkeypatch.setattr(_event_id_ceilings, "read_safe", recording_read)
    monkeypatch.setattr(_event_id_ceilings, "atomic_write_bytes", recording_write)

    await _ceilings(tmp_path).cover("s", 1)

    assert on_loop and not any(on_loop)


@pytest.mark.asyncio
async def test_concurrent_covers_write_one_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _session_dir(tmp_path, "s")
    writes: list[bytes] = []
    real_write = _event_id_ceilings.atomic_write_bytes

    def recording_write(path: Path, data: bytes) -> None:
        writes.append(data)
        real_write(path, data)

    monkeypatch.setattr(_event_id_ceilings, "atomic_write_bytes", recording_write)
    ceilings = _ceilings(tmp_path)

    await asyncio.gather(*(ceilings.cover("s", event_id) for event_id in (1, 2, 3)))

    assert len(writes) == 1
    assert (await _persisted(tmp_path, "s")) >= 3


@pytest.mark.asyncio
async def test_a_loaded_ceiling_is_the_floor_without_another_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (_session_dir(tmp_path, "s") / CEILING_FILENAME).write_text('{"ceiling": 42}')
    ceilings = _ceilings(tmp_path)
    await ceilings.load("s")

    def no_read(_path: Path) -> ReadSafeResult:
        raise AssertionError("read again")

    monkeypatch.setattr(_event_id_ceilings, "read_safe", no_read)

    assert ceilings.floor("s") == 42


def test_an_unloaded_floor_still_reads_the_persisted_ceiling(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (_session_dir(tmp_path, "s") / CEILING_FILENAME).write_text('{"ceiling": 42}')
    (_session_dir(tmp_path, "t") / CEILING_FILENAME).write_text('{"ceiling": 7}')
    ceilings = _ceilings(tmp_path)

    with caplog.at_level(logging.WARNING):
        assert ceilings.floor("s") == 42
        assert ceilings.floor("t") == 7

    assert len([r for r in caplog.records if "not loaded" in r.getMessage()]) == 2
