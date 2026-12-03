"""Files and lines of an append-only session log.

A log session keeps its records in ``logs/<first sequence>-<log id>.jsonl``.
Each record is one line; a line counts once its ``\\n`` is on disk, so a reader
samples the committed length first and never looks past it. This module knows
files and bytes only: ``_storage`` parses the records.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
import os
from pathlib import Path
import re

LOGS_DIRNAME = "logs"
READ_BLOCK_BYTES = 64 * 1024
MAX_LINE_BYTES = 64 * 1024 * 1024
_LOG_FILE_PATTERN = re.compile(r"^([0-9]{16})-([0-9a-f]{32})\.jsonl$")


@dataclass(frozen=True, slots=True)
class LogFile:
    path: Path
    first_sequence: int
    log_id: str


@dataclass(frozen=True, slots=True)
class LogLine:
    offset: int
    data: bytes
    """The line without its ``\\n``."""


def log_file_name(first_sequence: int, log_id: str) -> str:
    name = f"{first_sequence:016d}-{log_id}.jsonl"
    if _LOG_FILE_PATTERN.fullmatch(name) is None:
        raise ValueError(f"invalid session log name: {name}")
    return name


def log_files(session_root: Path) -> list[LogFile]:
    """The session's plain logs, oldest first.

    A sealed log may be compressed (``.jsonl.gz``); no resume reads one, since
    every log starts with a checkpoint, so only plain logs are listed.
    """
    directory = session_root / LOGS_DIRNAME
    try:
        names = os.listdir(directory)
    except FileNotFoundError:
        return []
    files: list[LogFile] = []
    for name in names:
        match = _LOG_FILE_PATTERN.fullmatch(name)
        if match is None:
            continue
        files.append(
            LogFile(
                path=directory / name,
                first_sequence=int(match.group(1)),
                log_id=match.group(2),
            )
        )
    files.sort(key=lambda file: (file.first_sequence, file.log_id))
    return files


def current_log(session_root: Path) -> LogFile | None:
    files = log_files(session_root)
    return files[-1] if files else None


def committed_length(path: Path) -> int:
    """Bytes up to and including the last ``\\n``.

    A torn line left by a crash mid-write has no ``\\n`` and was never
    committed, so it lies past this length.
    """
    with path.open("rb") as file:
        end = os.fstat(file.fileno()).st_size
        position = end
        while position > 0:
            size = min(READ_BLOCK_BYTES, position)
            position -= size
            file.seek(position)
            block = file.read(size)
            newline = block.rfind(b"\n")
            if newline >= 0:
                return position + newline + 1
            if end - position > MAX_LINE_BYTES:
                raise ValueError("session log ends in an oversized torn line")
        return 0


def reverse_lines(path: Path, end: int) -> Iterator[LogLine]:
    """Yield the complete lines before ``end``, newest first.

    ``end`` must be a committed length. Reads ``READ_BLOCK_BYTES`` at a time, so
    stopping early reads only the tail of the file.
    """
    if end <= 0:
        return
    with path.open("rb") as file:
        # The byte at end - 1 is the last line's "\n"; the region before it holds
        # the lines, each ended by the "\n" that starts the next.
        position = end - 1
        carry = b""
        while position > 0:
            size = min(READ_BLOCK_BYTES, position)
            position -= size
            file.seek(position)
            block = file.read(size)
            if len(block) != size:
                raise ValueError("session log shrank while it was read")
            buffer = block + carry
            stop = len(buffer)
            while True:
                newline = buffer.rfind(b"\n", 0, stop)
                if newline < 0:
                    break
                yield LogLine(
                    offset=position + newline + 1, data=buffer[newline + 1 : stop]
                )
                stop = newline
            carry = buffer[:stop]
            if len(carry) > MAX_LINE_BYTES:
                raise ValueError("session log line is too large")
        yield LogLine(offset=0, data=carry)


def forward_lines(path: Path, start: int, end: int) -> Iterator[LogLine]:
    """Yield the complete lines in ``[start, end)``, oldest first.

    ``start`` must begin a line and ``end`` must be a committed length.
    """
    if start >= end:
        return
    with path.open("rb") as file:
        file.seek(start)
        position = start
        carry = b""
        carry_offset = start
        while position < end:
            block = file.read(min(READ_BLOCK_BYTES, end - position))
            if not block:
                raise ValueError("session log shrank while it was read")
            position += len(block)
            buffer = carry + block
            begin = 0
            while True:
                newline = buffer.find(b"\n", begin)
                if newline < 0:
                    break
                yield LogLine(offset=carry_offset + begin, data=buffer[begin:newline])
                begin = newline + 1
            carry = buffer[begin:]
            carry_offset += begin
            if len(carry) > MAX_LINE_BYTES:
                raise ValueError("session log line is too large")
        if carry:
            raise ValueError("session log range does not end at a line boundary")
