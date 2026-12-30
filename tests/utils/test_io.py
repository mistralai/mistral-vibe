from __future__ import annotations

import asyncio
import os
from pathlib import Path
import threading

import pytest

from vibe.utils.io import (
    ATOMIC_WRITE_TEMP,
    _temp_path,
    atomic_replace,
    atomic_write_bytes,
    decode_file_start,
)


def test_generated_temp_name_is_recognised_as_a_leftover(tmp_path: Path) -> None:
    name = _temp_path(tmp_path / ("a" * 255)).name
    assert ATOMIC_WRITE_TEMP.fullmatch(name)


@pytest.mark.parametrize(
    ("raw", "whole", "expected"),
    [
        (b"a\r\nb\r\n", True, "a\nb\n"),
        ("a\r\nbé".encode("utf-16"), True, "a\nbé"),
        ("a\r\ncafé".encode()[:-1], False, "a\ncafé".replace("é", "\ufffd")),
        ("a\r\nbé".encode("utf-16")[:-1], False, "a\nb\ufffd"),
        ("\ufeffa\r\nb".encode(), False, "a\nb"),
        ("Use café here.\r\n".encode("cp1252"), True, "Use café here.\n"),
        (
            "Use café here.\r\n".encode("cp1252"),
            False,
            "Use café here.\n".replace("é", "\ufffd"),
        ),
    ],
    ids=[
        "whole-crlf",
        "whole-utf-16",
        "utf-8-cut",
        "utf-16-cut",
        "utf-8-bom-cut",
        "whole-cp1252",
        "cp1252-cut",
    ],
)
def test_decode_file_start_guesses_only_for_a_whole_file(
    raw: bytes, whole: bool, expected: str
) -> None:
    """*Prepare*: The bytes of a whole file, or the first bytes of one, some
    cut inside a character.
    *Do*: Decode them.
    *Assert*: A whole file is decoded as ``decode_safe`` decodes it; a start
    in the encoding of its byte-order mark, else UTF-8, its cut character
    replaced, never guessed as another encoding; both with ``\\n`` line ends.
    """
    # Do
    text = decode_file_start(raw, whole=whole)

    # Assert
    assert text == expected


def test_atomic_write_bytes_replaces_content_and_keeps_mode(tmp_path: Path) -> None:
    target = tmp_path / "run.sh"
    target.write_bytes(b"old")
    target.chmod(0o751)
    atomic_write_bytes(target, b"new")
    assert target.read_bytes() == b"new"
    assert target.stat().st_mode & 0o777 == 0o751
    assert os.listdir(tmp_path) == ["run.sh"]


def test_atomic_write_bytes_writes_to_the_file_its_hook_made(tmp_path: Path) -> None:
    target = tmp_path / "registration.json"
    made: list[tuple[Path, bytes]] = []

    def create(path: Path) -> None:
        path.write_bytes(b"")
        made.append((path, path.read_bytes()))

    atomic_write_bytes(target, b"token", mode=0o600, create=create)

    [(temp, content)] = made
    assert temp.parent == tmp_path
    assert content == b""
    assert target.read_bytes() == b"token"
    assert os.listdir(tmp_path) == ["registration.json"]


def test_atomic_write_bytes_writes_nothing_when_its_hook_fails(tmp_path: Path) -> None:
    target = tmp_path / "registration.json"
    target.write_bytes(b"old")

    def refuse(path: Path) -> None:
        raise PermissionError(path)

    with pytest.raises(PermissionError):
        atomic_write_bytes(target, b"token", create=refuse)

    assert target.read_bytes() == b"old"
    assert os.listdir(tmp_path) == ["registration.json"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("newline", "expected"),
    [
        (None, f"a{os.linesep}é{os.linesep}".encode("latin-1")),
        ("", "a\né\n".encode("latin-1")),
        ("\r\n", "a\r\né\r\n".encode("latin-1")),
    ],
)
async def test_atomic_replace_encodes_and_translates_newlines(
    tmp_path: Path, newline: str | None, expected: bytes
) -> None:
    target = tmp_path / "a.txt"
    await atomic_replace(target, "a\né\n", encoding="latin-1", newline=newline)
    assert target.read_bytes() == expected


@pytest.mark.asyncio
async def test_cancelled_atomic_replace_never_lands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "a.txt"
    target.write_bytes(b"old")
    syncing, release = threading.Event(), threading.Event()
    real_fsync = os.fsync

    def slow_fsync(fd: int) -> None:
        syncing.set()
        release.wait(5)
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", slow_fsync)
    task = asyncio.create_task(atomic_replace(target, "new"))
    await asyncio.to_thread(syncing.wait, 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    release.set()
    for _ in range(200):
        if os.listdir(tmp_path) == ["a.txt"]:
            break
        await asyncio.sleep(0.01)
    assert target.read_bytes() == b"old"
    assert os.listdir(tmp_path) == ["a.txt"]


@pytest.mark.asyncio
async def test_atomic_replace_cancelled_during_its_rename_lands_before_it_returns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "a.txt"
    target.write_bytes(b"old")
    renaming, release = threading.Event(), threading.Event()
    real_replace = os.replace

    def slow_replace(source: str | Path, destination: str | Path) -> None:
        renaming.set()
        release.wait(5)
        real_replace(source, destination)

    monkeypatch.setattr(os, "replace", slow_replace)
    task = asyncio.create_task(atomic_replace(target, "new"))
    await asyncio.to_thread(renaming.wait, 5)
    # Twice: the caller's write lock must not be let go while the rename runs.
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()
    for _ in range(5):
        await asyncio.sleep(0)
    returned_early = task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not returned_early
    assert target.read_bytes() == b"new"
    assert os.listdir(tmp_path) == ["a.txt"]
