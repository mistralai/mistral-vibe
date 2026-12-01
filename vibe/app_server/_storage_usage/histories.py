"""What tells a scan a session's history may have changed since it was measured.

A digest of the times and sizes the session store's writes move, read without
listing every folder. Reading a folder costs far more than reading an entry, so
it lists only those whose entries a write can change without moving any time
it already reads. How each part of a history folder is written:

- ``chunks/``: a chunk is named by its content, published by rename and
  removed, never written in place. Each moves the folder's time.
- ``generations/<generation>/``: written in a staging folder, renamed into
  place, never written again, removed whole. Each moves the time of
  ``generations/`` or of the generation.
- ``processes/<process>/``: its output state is replaced by rename, and its
  segments folder moved aside and removed whole to prune it, each moving the
  process folder's time. The newest segment grows by append, which moves only
  its own: ``segments/`` is listed.
- Everything else, at every depth, by its own time and size: journal segments
  grow by append, ``meta.json`` and the other top-level files are rewritten in
  place or replaced, and the scratchpad and saved tool results are anyone's to
  write.

These are the rules of the local harness session store
(``mistralai_vibe_local_harness``); another session store needs its own check.

Each entry read counts its links too: a hard link made to it from another
folder moves no time, yet the scan would count the file in both places. A link
to a chunk or a generation's file, which are not read, goes unseen until the
daily full scan.

A write in the same tick as the read may leave every time where it was, and a
tick is a second on some volumes: a history with a time younger than
``SETTLE_NS`` gets no digest, so the next scan measures it again.
"""

from __future__ import annotations

from collections.abc import Sequence
from enum import Enum, auto
import hashlib
import os
from pathlib import Path

from vibe.app_server._storage_usage.sizes import Budget

SETTLE_NS = 2_000_000_000
_SEGMENTS = "segments"


class _Read(Enum):
    """How much of a folder's subfolders the signature lists."""

    ALL = auto()
    NONE = auto()
    PROCESSES = auto()


# None: not listed.
_TOP_LEVEL = {"chunks": None, "generations": _Read.NONE, "processes": _Read.PROCESSES}

# Path, time, size, and link count.
type _Record = tuple[str, int, int, int]


class _BudgetSpent(Exception):
    pass


def history_signature(
    folders: Sequence[Path], now_ns: int, budget: Budget
) -> str | None:
    """None when the budget runs out first, a folder cannot be read whole, or
    one was written too recently.
    """
    records: list[_Record] = []
    try:
        for folder in folders:
            records.append((str(folder), 0, 0, 0))
            _read_history(str(folder), records, budget)
    except (OSError, _BudgetSpent):
        return None
    if now_ns - max((record[1] for record in records), default=0) < SETTLE_NS:
        return None
    records.sort()
    return hashlib.blake2b(repr(records).encode(), digest_size=16).hexdigest()


def _read_history(root: str, records: list[_Record], budget: Budget) -> None:
    pending: list[tuple[str, _Read]] = []
    for entry in _read(root, records, budget):
        depth = _TOP_LEVEL.get(entry.name, _Read.ALL)
        if depth is not None and entry.is_dir(follow_symlinks=False):
            pending.append((entry.path, depth))
    while pending:
        folder, depth = pending.pop()
        for entry in _read(folder, records, budget):
            if depth is _Read.NONE or not entry.is_dir(follow_symlinks=False):
                continue
            if depth is _Read.PROCESSES:
                segments = os.path.join(entry.path, _SEGMENTS)
                if os.path.isdir(segments):
                    pending.append((segments, _Read.NONE))
            else:
                pending.append((entry.path, _Read.ALL))


def _read(
    folder: str, records: list[_Record], budget: Budget
) -> list[os.DirEntry[str]]:
    """The folder's entries, each recorded with its time and size; a Windows
    directory junction is left out, as ``measure`` never walks one.
    """
    if budget.exhausted():
        raise _BudgetSpent
    with os.scandir(folder) as listing:
        entries = [entry for entry in listing if not entry.is_junction()]
    for entry in entries:
        # Not ``entry.stat``: on Windows a listing can report a file still
        # open for append at its old size.
        stat = os.lstat(entry.path)
        records.append((entry.path, stat.st_mtime_ns, stat.st_size, stat.st_nlink))
    return entries


__all__ = ["SETTLE_NS", "history_signature"]
