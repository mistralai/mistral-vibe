"""``DotenvFile``: a ``.env`` file read again only when it changes."""

from __future__ import annotations

import os
from pathlib import Path
import threading

import pytest

from vibe.utils import dotenv_file
from vibe.utils.dotenv_file import DotenvFile


@pytest.fixture
def parses(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    calls: list[Path] = []
    parse = dotenv_file._parse

    def counted(path: Path, *, interpolate: bool):
        calls.append(path)
        return parse(path, interpolate=interpolate)

    monkeypatch.setattr(dotenv_file, "_parse", counted)
    return calls


def test_values_are_parsed_again_only_when_the_file_changes(
    tmp_path: Path, parses: list[Path]
) -> None:
    path = tmp_path / ".env"
    path.write_text("A=1\nEMPTY=\n")
    file = DotenvFile()

    first = file.values(path)
    second = file.values(path)
    path.write_text("A=22\n")
    third = file.values(path)

    assert first == second == {"A": "1"}
    assert third == {"A": "22"}
    assert len(parses) == 2


def test_an_unparsable_file_is_not_parsed_again_until_it_changes(
    tmp_path: Path, parses: list[Path]
) -> None:
    path = tmp_path / ".env"
    path.write_bytes(b"A=\xff\xfe\n")
    file = DotenvFile()

    first = file.values(path)
    second = file.values(path)
    path.write_text("A=fixed\n")
    third = file.values(path)

    assert (first, second) == (None, None)
    assert third == {"A": "fixed"}
    assert len(parses) == 2


def test_a_missing_file_holds_nothing(tmp_path: Path) -> None:
    assert DotenvFile().values(tmp_path / ".env") == {}


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs FIFOs")
def test_a_fifo_is_never_read(tmp_path: Path, parses: list[Path]) -> None:
    path = tmp_path / ".env"
    os.mkfifo(path)

    assert DotenvFile().values(path) is None
    assert parses == []


def test_a_read_that_never_returns_holds_up_no_other_caller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A parse wedged on one file (a hung network mount) blocks only its own
    caller: the shared reader answers every other one.
    """
    wedged_path = tmp_path / "wedged.env"
    wedged_path.write_text("A=1\n")
    other_path = tmp_path / "other.env"
    other_path.write_text("B=2\n")
    entered = threading.Event()
    release = threading.Event()
    parse = dotenv_file._parse

    def maybe_wedged(path: Path, *, interpolate: bool):
        if path == wedged_path:
            entered.set()
            release.wait()
        return parse(path, interpolate=interpolate)

    monkeypatch.setattr(dotenv_file, "_parse", maybe_wedged)
    file = DotenvFile()
    wedged = threading.Thread(target=file.values, args=(wedged_path,), daemon=True)
    wedged.start()
    try:
        assert entered.wait(timeout=5)
        answers: list[object] = []
        other = threading.Thread(
            target=lambda: answers.append(file.values(other_path)), daemon=True
        )
        other.start()
        other.join(timeout=5)

        assert answers == [{"B": "2"}]
    finally:
        release.set()
        wedged.join(timeout=5)


def test_a_slow_parse_of_an_older_version_never_replaces_a_newer_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A parse that started before the file changed returns what it read to
    its own caller, but the newer read stays the one every later call gets.
    """
    path = tmp_path / ".env"
    path.write_text("A=old\n")
    entered = threading.Event()
    release = threading.Event()
    parse = dotenv_file._parse
    slow_once = [True]
    parses: list[Path] = []

    def slow_first(read_path: Path, *, interpolate: bool):
        parses.append(read_path)
        result = parse(read_path, interpolate=interpolate)
        if slow_once[0]:
            slow_once[0] = False
            entered.set()
            release.wait()
        return result

    monkeypatch.setattr(dotenv_file, "_parse", slow_first)
    file = DotenvFile()
    stale: list[object] = []
    slow = threading.Thread(target=lambda: stale.append(file.values(path)), daemon=True)
    slow.start()
    try:
        assert entered.wait(timeout=5)
        path.write_text("A=newer\n")
        assert file.values(path) == {"A": "newer"}
    finally:
        release.set()
        slow.join(timeout=5)

    assert stale == [{"A": "old"}]
    assert len(parses) == 2
    # The newer read is still the cached one: had the slow parse replaced it,
    # this call would have to parse the file again.
    assert file.values(path) == {"A": "newer"}
    assert len(parses) == 2


def test_a_failed_read_is_tried_again_on_the_next_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import dotenv

    path = tmp_path / ".env"
    path.write_text("A=1\n")
    read = dotenv.dotenv_values
    failures = [OSError("I/O error")]

    def failing_once(*args, **kwargs):
        if failures:
            raise failures.pop()
        return read(*args, **kwargs)

    monkeypatch.setattr(dotenv, "dotenv_values", failing_once)
    file = DotenvFile()

    assert file.values(path) is None
    assert file.values(path) == {"A": "1"}
