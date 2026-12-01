"""A session's public history, held without reading the entries nobody looks at.

A session's public history grows without bound while what a resumed session
works on is its newest entries. A load keeps the older sealed chunks on disk
when their skeletons are saved (one small tuple per entry, in the store's
``history-index`` directory, see ``_read_chunk_skeleton``): the skeletons answer
lengths, ids, Turn bounds and Session API positions without reading the
entries. The first access to an older entry reads its chunk. A whole pass over
the history (iteration, equality, slices, ``list()``, a dump) reads the stored
chunks one by one, keeps none, and logs its caller at DEBUG; code that needs
less picks ``tail``, ``skeletons`` or ``latest``, and ``materialized`` is for
listed callers only (``test_vibe_resume_cost``). ``history_chunk_reads`` and
``counting_history_chunk_reads`` count chunk reads.
"""

from __future__ import annotations

from collections.abc import (
    Callable,
    Iterable,
    Iterator,
    Mapping,
    MutableSequence,
    Sequence,
)
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field
from itertools import islice, repeat
import logging
import operator
from operator import indexOf
import os
import sys
from threading import Lock
from typing import Any, SupportsIndex, cast, overload

from pydantic import JsonValue

logger = logging.getLogger(__name__)

type JsonObject = dict[str, JsonValue]

EntrySkeleton = tuple[
    str | None, str | None, str | None, str | None, int, int, str | None
]
"""``(id, type, kind, turnId, createdAt, updatedAt, generationStatus)`` of one entry."""


def entry_skeleton(entry: JsonObject) -> EntrySkeleton:
    def text(key: str) -> str | None:
        value = entry.get(key)
        return value if isinstance(value, str) else None

    def number(key: str, default: int) -> int:
        value = entry.get(key)
        return value if isinstance(value, int) else default

    created = number("createdAt", 0)
    return (
        text("id"),
        text("type"),
        text("kind"),
        text("turnId"),
        created,
        number("updatedAt", created),
        text("generationStatus"),
    )


ChunkReader = Callable[[str], list[JsonObject]]


class HistoryIndexMismatchError(ValueError):
    """A stored chunk's entries differ from the skeleton its index saved."""

    def __init__(self, sha256: str) -> None:
        super().__init__(f"history chunk {sha256} does not match its index")
        self.sha256 = sha256


@dataclass(slots=True, eq=False, weakref_slot=True)
class StoredHistoryChunk:
    """One sealed history chunk of the chunk pool, read on first use."""

    sha256: str
    skeleton: tuple[EntrySkeleton, ...]
    reader: ChunkReader
    on_mismatch: Callable[[str], None] | None = None
    """Called with the digest when the chunk differs from its skeleton, before
    ``HistoryIndexMismatchError`` is raised; it may raise its own error."""
    _items: list[JsonObject] | None = None
    _facts: tuple[int, PrefixFacts] | None = None
    _lock: Lock = field(default_factory=Lock)

    def __len__(self) -> int:
        return len(self.skeleton)

    @property
    def loaded(self) -> bool:
        return self._items is not None

    def __deepcopy__(self, memo: dict[int, object]) -> StoredHistoryChunk:
        # A stored chunk is never changed in place: edits move it to the tail.
        return self

    def items(self) -> list[JsonObject]:
        with self._lock:
            if self._items is None:
                self._items = self._read()
            return self._items

    def peek(self) -> list[JsonObject]:
        """The chunk's entries, read without keeping them when not held yet."""
        with self._lock:
            if self._items is not None:
                return self._items
        return self._read()

    def _read(self) -> list[JsonObject]:
        items = self.reader(self.sha256)
        if tuple(map(entry_skeleton, items)) != self.skeleton:
            # Facts already read from this skeleton may be wrong, so the
            # session has to be reopened; it then reads this chunk whole.
            if self.on_mismatch is not None:
                self.on_mismatch(self.sha256)
            raise HistoryIndexMismatchError(self.sha256)
        _record_fault(len(items))
        return items


_fault_count: ContextVar[list[int] | None] = ContextVar("history_faults", default=None)
_fault_total_lock = Lock()
_fault_total = [0]


def _record_fault(entries: int) -> None:
    with _fault_total_lock:
        _fault_total[0] += 1
    counter = _fault_count.get()
    if counter is not None:
        counter.append(entries)
    logger.debug("Session history chunk read on demand entries=%d", entries)


def history_chunk_reads() -> int:
    """Chunks of older history read on demand by this process so far."""
    return _fault_total[0]


@contextmanager
def counting_history_chunk_reads() -> Iterator[list[int]]:
    """Collect, per chunk read on demand inside the block, its entry count."""
    reads: list[int] = []
    token = _fault_count.set(reads)
    try:
        yield reads
    finally:
        _fault_count.reset(token)


_PASS_PLUMBING = ("_history.py", "session_protocol.py", "_collections_abc.py")


def _log_whole_pass(operation: str) -> None:
    """Names, in a DEBUG line, the code behind a pass that reads stored chunks:
    the first frame outside this module, the protocol models, the collection
    mixins and pydantic.
    """
    if not logger.isEnabledFor(logging.DEBUG):
        return
    frame = sys._getframe(1)
    while frame.f_back is not None and (
        os.path.basename(frame.f_code.co_filename) in _PASS_PLUMBING
        or "pydantic" in frame.f_code.co_filename
    ):
        frame = frame.f_back
    logger.debug(
        "Whole pass over stored history op=%s caller=%s:%s",
        operation,
        os.path.basename(frame.f_code.co_filename),
        frame.f_code.co_qualname,
    )


class HistoryEntries(MutableSequence[JsonObject]):  # noqa: PLR0904 - a sequence, plus the windows that read less
    """A public history whose older entries stay on disk until something reads them.

    ``prefix`` is the history's leading sealed chunks, unchanged since they were
    published; ``tail`` holds every entry after them. Reading or changing an
    entry in the prefix reads its chunk, and changing one moves that chunk and
    every one after it into the tail. A pass over the whole history (iteration,
    a slice into the prefix, ``in``, ``==``) reads the stored chunks one by one
    and keeps none, and logs its caller at DEBUG: readers that need less take a
    window (``latest``, ``tail``, ``skeletons``) instead.
    """

    __slots__ = ("_prefix", "_prefix_len", "_tail")

    def __init__(
        self, prefix: Sequence[StoredHistoryChunk], tail: Iterable[JsonObject] = ()
    ) -> None:
        self._prefix: tuple[StoredHistoryChunk, ...] = tuple(prefix)
        self._prefix_len = sum(len(chunk) for chunk in self._prefix)
        self._tail: list[JsonObject] = list(tail)

    @property
    def prefix(self) -> tuple[StoredHistoryChunk, ...]:
        return self._prefix

    @property
    def tail(self) -> list[JsonObject]:
        return self._tail

    @property
    def prefix_length(self) -> int:
        return self._prefix_len

    def copy(self) -> HistoryEntries:
        return HistoryEntries(self._prefix, self._tail)

    def __deepcopy__(self, memo: dict[int, object]) -> HistoryEntries:
        return HistoryEntries(self._prefix, deepcopy(self._tail, memo))

    def skeletons(self) -> Iterator[EntrySkeleton]:
        for chunk in self._prefix:
            yield from chunk.skeleton
        for entry in self._tail:
            yield entry_skeleton(entry)

    def materialized(self) -> list[JsonObject]:
        return self.after_chunks(0)

    def after_chunks(self, chunks: int) -> list[JsonObject]:
        """The entries after the first ``chunks`` stored chunks, keeping none read."""
        entries: list[JsonObject] = []
        for chunk in self._prefix[chunks:]:
            entries.extend(chunk.peek())
        entries.extend(self._tail)
        return entries

    def __len__(self) -> int:
        return self._prefix_len + len(self._tail)

    def _locate(self, index: int) -> tuple[int, int]:
        """The prefix chunk holding ``index`` and its offset there; ``-1`` for the tail."""
        if index >= self._prefix_len:
            return -1, index - self._prefix_len
        start = 0
        for position, chunk in enumerate(self._prefix):
            if index < start + len(chunk):
                return position, index - start
            start += len(chunk)
        raise IndexError(index)

    def _normalized(self, index: SupportsIndex) -> int:
        position = index.__index__()
        length = len(self)
        if position < 0:
            position += length
        if not 0 <= position < length:
            raise IndexError("history index out of range")
        return position

    @overload
    def __getitem__(self, index: SupportsIndex) -> JsonObject: ...
    @overload
    def __getitem__(self, index: slice) -> list[JsonObject]: ...
    def __getitem__(self, index: SupportsIndex | slice) -> Any:
        if isinstance(index, slice):
            start, stop, step = index.indices(len(self))
            if step == 1 and start >= self._prefix_len:
                stop = max(stop, start)
                return self._tail[start - self._prefix_len : stop - self._prefix_len]
            _log_whole_pass("slice")
            if step == 1:
                chunk, offset = self._locate(start)
                length = max(stop - start, 0)
                return list(islice(self._scan_from(chunk), offset, offset + length))
            return (
                list(islice(self.scan(), start, stop, step))
                if step > 0
                else (list(self.scan())[index])
            )
        position = self._normalized(index)
        chunk, offset = self._locate(position)
        if chunk < 0:
            return self._tail[offset]
        return self._prefix[chunk].items()[offset]

    def _spill_from(self, chunk: int) -> None:
        """Move prefix chunks from ``chunk`` on into the tail, reading them."""
        moved: list[JsonObject] = []
        for stored in self._prefix[chunk:]:
            moved.extend(stored.peek())
        self._prefix = self._prefix[:chunk]
        self._prefix_len = sum(len(stored) for stored in self._prefix)
        self._tail = moved + self._tail

    def _tail_slice(self, index: slice) -> slice:
        """``index`` over the tail, after moving into it the chunks it reaches."""
        start, stop, step = index.indices(len(self))
        if step != 1:
            _log_whole_pass("slice edit")
            self._spill_from(0)
            return index
        if start < self._prefix_len:
            self._spill_from(self._locate(start)[0])
        return slice(start - self._prefix_len, max(stop, start) - self._prefix_len)

    def _tail_index(self, position: int) -> int:
        chunk, offset = self._locate(position)
        if chunk >= 0:
            self._spill_from(chunk)
            return position - self._prefix_len
        return offset

    @overload
    def __setitem__(self, index: SupportsIndex, value: JsonObject) -> None: ...
    @overload
    def __setitem__(self, index: slice, value: Iterable[JsonObject]) -> None: ...
    def __setitem__(self, index: SupportsIndex | slice, value: Any) -> None:
        if isinstance(index, slice):
            # Moving chunks into the tail replaces the tail list: index it after.
            target = self._tail_slice(index)
            self._tail[target] = value
            return
        # Moving a chunk into the tail replaces the tail list: index it after.
        position = self._tail_index(self._normalized(index))
        self._tail[position] = value

    @overload
    def __delitem__(self, index: SupportsIndex) -> None: ...
    @overload
    def __delitem__(self, index: slice) -> None: ...
    def __delitem__(self, index: SupportsIndex | slice) -> None:
        if isinstance(index, slice):
            target = self._tail_slice(index)
            del self._tail[target]
            return
        position = self._tail_index(self._normalized(index))
        del self._tail[position]

    def insert(self, index: int, value: JsonObject) -> None:
        length = len(self)
        position = index + length if index < 0 else index
        position = min(max(position, 0), length)
        if position < self._prefix_len:
            self._spill_from(self._locate(position)[0])
        self._tail.insert(position - self._prefix_len, value)

    def append(self, value: JsonObject) -> None:
        self._tail.append(value)

    def extend(self, values: Iterable[JsonObject]) -> None:
        self._tail.extend(values)

    def latest(self, limit: int) -> list[JsonObject]:
        """The newest ``limit`` entries, reading only the chunks holding them."""
        if limit <= 0:
            return []
        if limit <= len(self._tail):
            return self._tail[-limit:]
        needed = limit - len(self._tail)
        older: list[JsonObject] = []
        for chunk in reversed(self._prefix):
            if needed <= 0:
                break
            items = chunk.peek()
            older[:0] = items[-needed:]
            needed -= len(items)
        return older + self._tail

    def _scan_from(self, chunk: int) -> Iterator[JsonObject]:
        """Entries from stored chunk ``chunk`` on, or from the tail when it is
        negative, reading each chunk only when reached and keeping none.
        """
        if chunk >= 0:
            for stored in self._prefix[chunk:]:
                yield from stored.peek()
        yield from self._tail

    def index(self, value: Any, start: int = 0, stop: int | None = None) -> int:
        length = len(self)
        first, end, _step = slice(start, stop).indices(length)
        if first < end:
            chunk, offset = self._locate(first)
            if chunk >= 0:
                _log_whole_pass("index")
            window = islice(self._scan_from(chunk), offset, offset + end - first)
            for position, entry in enumerate(window, first):
                if entry == value:
                    return position
        raise ValueError(f"{value!r} is not in the history")

    def count(self, value: Any) -> int:
        if self._prefix:
            _log_whole_pass("count")
        return sum(1 for entry in self.scan() if entry == value)

    def scan(self) -> Iterator[JsonObject]:
        """Every entry, oldest first, reading each stored chunk only when the
        caller gets to it and keeping none: for searches and passes.
        """
        for chunk in self._prefix:
            yield from chunk.peek()
        yield from self._tail

    def scan_backward(self) -> Iterator[JsonObject]:
        """Every entry, newest first, reading each stored chunk only when the
        caller gets to it and keeping none: for searches and passes.
        """
        yield from reversed(self._tail)
        for chunk in reversed(self._prefix):
            yield from reversed(chunk.peek())

    def entry_id(self, index: SupportsIndex) -> str | None:
        """The id of the entry at ``index``, reading no stored chunk."""
        chunk, offset = self._locate(self._normalized(index))
        if chunk < 0:
            entry_id = self._tail[offset].get("id")
            return entry_id if isinstance(entry_id, str) else None
        return self._prefix[chunk].skeleton[offset][0]

    def same_as(self, other: HistoryEntries) -> bool:
        """Whether ``other`` holds this history, comparing the prefix by chunk."""
        return (
            len(other) == len(self)
            and same_chunks(other._prefix, self._prefix)
            and other._tail == self._tail
        )

    def __iter__(self) -> Iterator[JsonObject]:
        if self._prefix:
            _log_whole_pass("iteration")
        return self.scan()

    def __reversed__(self) -> Iterator[JsonObject]:
        if self._prefix:
            _log_whole_pass("reverse iteration")
        return self.scan_backward()

    def __contains__(self, value: object) -> bool:
        if self._prefix:
            _log_whole_pass("contains")
        return any(entry == value for entry in self.scan())

    def __eq__(self, other: object) -> bool:
        if other is self:
            return True
        if not isinstance(other, HistoryEntries | list):
            return NotImplemented
        if isinstance(other, HistoryEntries) and other.same_as(self):
            return True
        other_entries = cast(Sequence[JsonObject], other)
        if len(other_entries) != len(self):
            return False
        if self._prefix or (isinstance(other, HistoryEntries) and other.prefix):
            _log_whole_pass("equality")
        mine = self.scan()
        theirs = other.scan() if isinstance(other, HistoryEntries) else iter(other)
        return all(map(operator.eq, mine, theirs))

    __hash__ = None  # type: ignore[assignment]

    def __repr__(self) -> str:
        return (
            f"HistoryEntries(prefix={len(self._prefix)} chunks/{self._prefix_len}"
            f" entries, tail={len(self._tail)} entries)"
        )


@dataclass(frozen=True, slots=True)
class PrefixFacts:
    """What a stored prefix holds, read from its skeletons."""

    first_index: dict[str, int]
    turn_starts: dict[str, int]
    unsettled_turns: frozenset[str | None]
    """The Turns with an entry not completed, such as a call a crash left running."""
    streamed: bool
    """Whether an entry may be streamed completion content awaiting its commit:
    an assistant message or reasoning still in progress."""
    kind_counts: dict[tuple[str | None, str | None], int]

    @classmethod
    def of(cls, prefix: Sequence[StoredHistoryChunk]) -> PrefixFacts:
        first_index: dict[str, int] = {}
        turn_starts: dict[str, int] = {}
        kind_counts: dict[tuple[str | None, str | None], int] = {}
        unsettled_turns: set[str | None] = set()
        streamed = False
        position = 0
        for chunk in prefix:
            for (
                entry_id,
                entry_type,
                kind,
                turn_id,
                _created,
                _updated,
                status,
            ) in chunk.skeleton:
                if entry_id is not None:
                    first_index.setdefault(entry_id, position)
                if turn_id is not None:
                    turn_starts.setdefault(turn_id, position)
                if status != "completed":
                    unsettled_turns.add(turn_id)
                    if status == "in_progress" and entry_type in {
                        "message",
                        "reasoning",
                    }:
                        streamed = True
                key = (entry_type, kind)
                kind_counts[key] = kind_counts.get(key, 0) + 1
                position += 1
        return cls(
            first_index, turn_starts, frozenset(unsettled_turns), streamed, kind_counts
        )


def prefix_facts(entries: HistoryEntries) -> PrefixFacts:
    """``PrefixFacts`` of the entries' prefix, computed once per prefix.

    Kept on the prefix's last chunk, which ends only prefixes of one length,
    so the facts live exactly as long as the history holding them.
    """
    prefix = entries.prefix
    if not prefix:
        return PrefixFacts.of(())
    last = prefix[-1]
    with last._lock:
        cached = last._facts
        if cached is None or cached[0] != len(prefix):
            cached = (len(prefix), PrefixFacts.of(prefix))
            last._facts = cached
        return cached[1]


@dataclass(frozen=True, slots=True)
class Scope:
    """Which entries an edit of the history can change or drop.

    An edit changes only entries that match every condition given:
    ``turn_id``, entries of that Turn; ``unsettled``, entries not yet
    completed; ``streamed``, streamed completion content still in progress;
    ``entry_ids``, entries with these ids. An edit whose scope cannot reach a
    stored prefix leaves it on disk.
    """

    turn_id: str | None = None
    unsettled: bool = False
    streamed: bool = False
    entry_ids: frozenset[str] | None = None

    def misses(self, facts: PrefixFacts) -> bool:
        if self.turn_id is not None and self.turn_id not in facts.turn_starts:
            return True
        if self.unsettled and (
            not facts.unsettled_turns
            or (self.turn_id is not None and self.turn_id not in facts.unsettled_turns)
        ):
            return True
        if self.streamed and not facts.streamed:
            return True
        return self.entry_ids is not None and not any(
            entry_id in facts.first_index for entry_id in self.entry_ids
        )


def map_entries(
    entries: Sequence[JsonObject],
    transform: Callable[[JsonObject], JsonObject],
    scope: Scope,
) -> list[JsonObject] | HistoryEntries:
    """``[transform(entry) for entry in entries]``, where ``transform`` changes
    nothing outside ``scope``.
    """
    if isinstance(entries, HistoryEntries) and entries.prefix:
        if scope.misses(prefix_facts(entries)):
            return HistoryEntries(entries.prefix, map(transform, entries.tail))
        return list(map(transform, entries.materialized()))
    return list(map(transform, entries))


def filter_entries(
    entries: Sequence[JsonObject], keep: Callable[[JsonObject], bool], scope: Scope
) -> list[JsonObject] | HistoryEntries:
    """``[entry for entry in entries if keep(entry)]``, where ``keep`` drops
    nothing outside ``scope``.
    """
    if isinstance(entries, HistoryEntries) and entries.prefix:
        if scope.misses(prefix_facts(entries)):
            return HistoryEntries(entries.prefix, filter(keep, entries.tail))
        return list(filter(keep, entries.materialized()))
    return list(filter(keep, entries))


def entry_index(entries: Sequence[JsonObject], entry_id: str) -> int | None:
    """Where the first entry with ``entry_id`` is, reading no stored chunk."""
    if isinstance(entries, HistoryEntries) and entries.prefix:
        found = prefix_facts(entries).first_index.get(entry_id)
        if found is not None:
            return found
        tail_index = _index_of(entries.tail, "id", entry_id)
        return None if tail_index is None else entries.prefix_length + tail_index
    return _index_of(entries, "id", entry_id)


def turn_start(entries: Sequence[JsonObject], turn_id: str) -> int | None:
    """Where the first entry of ``turn_id`` is, reading no stored chunk."""
    if isinstance(entries, HistoryEntries) and entries.prefix:
        found = prefix_facts(entries).turn_starts.get(turn_id)
        if found is not None:
            return found
        tail_index = _index_of(entries.tail, "turnId", turn_id)
        return None if tail_index is None else entries.prefix_length + tail_index
    return _index_of(entries, "turnId", turn_id)


def count_entries(entries: Sequence[JsonObject], entry_type: str, kind: str) -> int:
    """How many entries have this ``type`` and ``kind``, reading no stored chunk."""
    stored = 0
    tail: Iterable[JsonObject] = entries
    if isinstance(entries, HistoryEntries) and entries.prefix:
        stored = prefix_facts(entries).kind_counts.get((entry_type, kind), 0)
        tail = entries.tail
    return stored + sum(
        1
        for entry in tail
        if entry.get("type") == entry_type and entry.get("kind") == kind
    )


def entry_ids(entries: Sequence[JsonObject]) -> set[str]:
    """Every entry id, reading no stored chunk."""
    if isinstance(entries, HistoryEntries) and entries.prefix:
        ids = set(prefix_facts(entries).first_index)
        tail: Iterable[JsonObject] = entries.tail
    else:
        ids = set()
        tail = entries
    ids.update(
        entry_id for entry in tail if isinstance(entry_id := entry.get("id"), str)
    )
    return ids


def _index_of(entries: Sequence[JsonObject], key: str, value: str) -> int | None:
    try:
        return indexOf(map(dict.get, entries, repeat(key)), value)
    except ValueError:
        return None


type EditableHistory = list[JsonObject] | HistoryEntries


def _shift(bound: int, entries: HistoryEntries) -> int:
    position = bound + len(entries) if bound < 0 else bound
    return max(position - entries.prefix_length, 0)


def same_chunks(
    left: Sequence[StoredHistoryChunk], right: Sequence[StoredHistoryChunk]
) -> bool:
    """Whether two stored prefixes name the same chunks; content-addressed, two
    loads of one chunk hold the same entries.
    """
    return len(left) == len(right) and all(
        mine.sha256 == theirs.sha256 for mine, theirs in zip(left, right, strict=True)
    )


@dataclass(frozen=True, slots=True)
class SharedChunks:
    """Two histories split after the leading stored chunks both keep."""

    shared: HistoryEntries
    left: list[JsonObject]
    right: list[JsonObject]


def split_at_shared_chunks(
    left: Sequence[JsonObject], right: Sequence[JsonObject]
) -> SharedChunks | None:
    """``left`` and ``right`` after the stored chunks they both start with, the
    chunks after those read; None when they share none.
    """
    if not isinstance(left, HistoryEntries) or not isinstance(right, HistoryEntries):
        return None
    shared = 0
    for mine, theirs in zip(left.prefix, right.prefix, strict=False):
        if mine.sha256 != theirs.sha256:
            break
        shared += 1
    if not shared:
        return None
    return SharedChunks(
        HistoryEntries(left.prefix[:shared]),
        left.after_chunks(shared),
        right.after_chunks(shared),
    )


def has_stored_prefix(entries: Sequence[JsonObject]) -> bool:
    return isinstance(entries, HistoryEntries) and bool(entries.prefix)


def stored_history_of(entries: Sequence[JsonObject]) -> JsonObject | None:
    """The stored chunks a published page of ``entries`` leaves out, by digest."""
    if isinstance(entries, HistoryEntries) and entries.prefix:
        return {"chunks": [chunk.sha256 for chunk in entries.prefix]}
    return None


def chunks_by_digest(entries: Sequence[JsonObject]) -> dict[str, StoredHistoryChunk]:
    if isinstance(entries, HistoryEntries):
        return {chunk.sha256: chunk for chunk in entries.prefix}
    return {}


def rebuilt_history(
    entries: list[JsonObject], stored: object, chunks: Mapping[str, StoredHistoryChunk]
) -> list[JsonObject] | HistoryEntries | None:
    """A published page's whole history, from the stored chunks already held;
    None when one of them is not.
    """
    if not isinstance(stored, Mapping):
        return entries
    digests = cast(Mapping[str, Any], stored).get("chunks")
    if not isinstance(digests, list) or not all(
        isinstance(digest, str) and digest in chunks for digest in digests
    ):
        return None
    return HistoryEntries([chunks[digest] for digest in digests], entries)


def history_copy(entries: Sequence[JsonObject]) -> EditableHistory:
    """A copy of ``entries`` to change, without reading a stored prefix."""
    if isinstance(entries, HistoryEntries):
        return entries.copy()
    return list(entries)


def history_skeletons(entries: Sequence[JsonObject]) -> Iterator[EntrySkeleton]:
    if isinstance(entries, HistoryEntries):
        return entries.skeletons()
    return (entry_skeleton(entry) for entry in entries)


def same_history(left: Sequence[JsonObject], right: Sequence[JsonObject]) -> bool:
    """Whether two histories hold the same entries, sharing a stored prefix
    unread; histories with different prefixes count as different.
    """
    if isinstance(left, HistoryEntries) and isinstance(right, HistoryEntries):
        return left.same_as(right)
    if isinstance(left, HistoryEntries) or isinstance(right, HistoryEntries):
        lazy, other = (
            (left, right) if isinstance(left, HistoryEntries) else (right, left)
        )
        lazy = cast(HistoryEntries, lazy)
        return not lazy.prefix and lazy.tail == list(other)
    return list(left) == list(right)


def history_window(entries: Sequence[JsonObject], limit: int) -> list[JsonObject]:
    """The newest ``limit`` entries, reading only the stored chunks holding them."""
    if isinstance(entries, HistoryEntries):
        return entries.latest(limit)
    return list(entries[-limit:]) if limit > 0 else []


def history_entry_id(entries: Sequence[JsonObject], index: int) -> str | None:
    """The id of the entry at ``index``, reading no stored chunk."""
    if isinstance(entries, HistoryEntries):
        return entries.entry_id(index)
    entry_id = entries[index].get("id")
    return entry_id if isinstance(entry_id, str) else None


def appended_history(
    entries: Sequence[JsonObject], added: Iterable[JsonObject]
) -> EditableHistory:
    """``entries`` followed by ``added``, reading no stored chunk."""
    appended = history_copy(entries)
    appended.extend(added)
    return appended


def history_scan(entries: Sequence[JsonObject]) -> Iterator[JsonObject]:
    """``entries`` oldest first, reading stored chunks only as the caller goes."""
    if isinstance(entries, HistoryEntries):
        return entries.scan()
    return iter(entries)


def history_scan_backward(entries: Sequence[JsonObject]) -> Iterator[JsonObject]:
    """``entries`` newest first, reading stored chunks only as the caller goes."""
    if isinstance(entries, HistoryEntries):
        return entries.scan_backward()
    return reversed(entries)


def materialized_history(entries: Sequence[JsonObject]) -> list[JsonObject]:
    """Every entry, reading every stored chunk; only listed callers use it
    (``test_vibe_resume_cost``).
    """
    if isinstance(entries, HistoryEntries):
        return entries.materialized()
    return list(entries)
