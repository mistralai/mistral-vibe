"""Recently settled approvals and questions of an owner's root sessions,
persisted under ``$VIBE_HOME/pending-callbacks`` so every app-server process
sharing that Vibe home reads the same paginated history without opening any
session folder.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Awaitable, Callable, Collection, Coroutine, Mapping
import contextlib
import copy
from dataclasses import dataclass, field
import hashlib
import json
import logging
import os
from pathlib import Path
import tempfile
import time
from typing import Any, Final

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from vibe.app_server._dispatch import RequestFailure
from vibe.app_server._effect_models import (
    EffectDetail,
    FileEditEffectDetail,
    FileWriteEffectDetail,
    GenericEffectDetail,
    ProcessEffectDetail,
    ScratchpadEffectDetail,
    ScratchpadWriteInput,
    ShellEffectDetail,
    SubagentEffectDetail,
    TodoEffectDetail,
)
from vibe.app_server._left_turns import Owner
from vibe.app_server._time import now_ms
from vibe.app_server.models import (
    AnsweredCallbackState,
    ApprovalCallbackDetail,
    ApprovalCallbackOutput,
    CallbackState,
    CancelledCallbackState,
    ExpiredCallbackState,
    PublicCallbackEntry,
    PublicSession,
    UserInputCallbackDetail,
    UserInputCallbackOutput,
)
from vibe.app_server.protocol import PendingCallbackEntry, ProtocolErrorCode
from vibe.core.paths import VIBE_HOME
from vibe.core.utils.file_lock import file_lock
from vibe.utils.io import FileSignature, FileStat, file_signature

__all__ = [
    "DEFAULT_SETTLED_LIMIT",
    "MAX_SETTLED_AGE_MS",
    "MAX_SETTLED_CALLBACKS",
    "SETTLED_CALLBACKS_DIR",
    "SettledCallbacksStore",
    "compact_settled_callback",
    "decode_settled_cursor",
    "encode_settled_cursor",
]

SETTLED_CALLBACKS_DIR: Final = Path("pending-callbacks")
MAX_SETTLED_CALLBACKS: Final = 200
MAX_SETTLED_AGE_MS: Final = 30 * 24 * 60 * 60 * 1000
DEFAULT_SETTLED_LIMIT: Final = 50
_STORE_FORMAT_V1: Final = "vibe.settled-callbacks/v1"
_MAX_TEXT_CHARS: Final = 2_000
_LOCK_TIMEOUT_SECONDS: Final = 10.0
_WRITE_ATTEMPTS: Final = 2
_WRITE_RETRY_BACKOFF_SECONDS: Final = 0.25
_CLOSE_FLUSH_TIMEOUT_SECONDS: Final = 5.0
_DISK_LOAD_ATTEMPTS: Final = 3
_DISK_RETRY_BACKOFF_SECONDS: Final = 0.01
_WINDOWS_REPLACE_ATTEMPTS: Final = 6

logger = logging.getLogger(__name__)

type _EntryKey = tuple[str, str]


@dataclass(frozen=True)
class _ParsedStore:
    entries: list[PendingCallbackEntry]
    preserved_raw: list[dict[str, Any]]
    overwrite_safe: bool
    raw_by_key: dict[_EntryKey, dict[str, Any]] = field(default_factory=dict)


@dataclass(frozen=True)
class _CacheValue:
    """The file as of ``sig``. ``entries`` can leave out rows: expired, past
    the cap, or losing to a duplicate key. When a row is left out, its
    session is in ``pruned_sessions`` only if ``entries`` keeps no other
    row of that session.
    """

    sig: FileSignature
    entries: list[PendingCallbackEntry]
    by_key: dict[_EntryKey, PendingCallbackEntry]
    preserved_raw: list[dict[str, Any]]
    overwrite_safe: bool
    raw_by_key: dict[_EntryKey, dict[str, Any]] = field(default_factory=dict)
    pruned_sessions: frozenset[str] = frozenset()


@dataclass
class _OwnerWriteState:
    queued: dict[_EntryKey, PendingCallbackEntry] = field(default_factory=dict)
    queued_forgotten: set[str] = field(default_factory=set)
    queued_waiters: list[tuple[_EntryKey | None, asyncio.Future[bool]]] = field(
        default_factory=list
    )
    forget_waiters: list[tuple[frozenset[str], asyncio.Future[bool]]] = field(
        default_factory=list
    )
    in_flight: dict[_EntryKey, PendingCallbackEntry] = field(default_factory=dict)
    in_flight_forgotten: set[str] = field(default_factory=set)
    in_flight_done: asyncio.Future[None] | None = None
    writer: asyncio.Task[None] | None = None


def _clip(text: str) -> str:
    return text if len(text) <= _MAX_TEXT_CHARS else text[: _MAX_TEXT_CHARS - 1] + "…"


def _compact_effect(effect: EffectDetail) -> EffectDetail:
    display = effect.display.model_copy(update={"content": None})
    if isinstance(effect, ShellEffectDetail):
        compact_input = (
            effect.input.model_copy(update={"command": _clip(effect.input.command)})
            if effect.input is not None
            else None
        )
        return effect.model_copy(update={"display": display, "input": compact_input})
    if isinstance(
        effect,
        FileWriteEffectDetail
        | FileEditEffectDetail
        | GenericEffectDetail
        | ProcessEffectDetail
        | TodoEffectDetail,
    ):
        return effect.model_copy(update={"display": display, "input": None})
    if isinstance(effect, SubagentEffectDetail):
        compact_subagent = (
            effect.input.model_copy(update={"task": _clip(effect.input.task)})
            if effect.input is not None
            else None
        )
        return effect.model_copy(update={"display": display, "input": compact_subagent})
    if isinstance(effect, ScratchpadEffectDetail) and isinstance(
        effect.input, ScratchpadWriteInput
    ):
        return effect.model_copy(
            update={
                "display": display,
                "input": effect.input.model_copy(update={"content": ""}),
            }
        )
    return effect.model_copy(update={"display": display})


def _compact_user_input(detail: UserInputCallbackDetail) -> UserInputCallbackDetail:
    questions = [
        question.model_copy(
            update={
                "question": _clip(question.question),
                "context": _clip(question.context),
                "options": [
                    choice.model_copy(
                        update={
                            "label": _clip(choice.label),
                            "description": _clip(choice.description),
                        }
                    )
                    for choice in question.options
                ],
            }
        )
        for question in detail.request.questions
    ]
    footer_note = (
        _clip(detail.request.footer_note)
        if detail.request.footer_note is not None
        else None
    )
    return detail.model_copy(
        update={
            "request": detail.request.model_copy(
                update={"questions": questions, "footer_note": footer_note}
            )
        }
    )


def _compact_state(state: CallbackState) -> CallbackState:
    if isinstance(state, AnsweredCallbackState):
        if (
            isinstance(state.output, ApprovalCallbackOutput)
            and state.output.feedback is not None
        ):
            return state.model_copy(
                update={
                    "output": state.output.model_copy(
                        update={"feedback": _clip(state.output.feedback)}
                    )
                }
            )
        if isinstance(state.output, UserInputCallbackOutput):
            answers = [
                answer.model_copy(
                    update={
                        "question": _clip(answer.question),
                        "answer": _clip(answer.answer),
                    }
                )
                for answer in state.output.result.answers
            ]
            return state.model_copy(
                update={
                    "output": state.output.model_copy(
                        update={
                            "result": state.output.result.model_copy(
                                update={"answers": answers}
                            )
                        }
                    )
                }
            )
        return state
    if isinstance(state, CancelledCallbackState | ExpiredCallbackState):
        return state.model_copy(update={"reason": _clip(state.reason)})
    return state


def compact_settled_callback(callback: PublicCallbackEntry) -> PublicCallbackEntry:
    """Drop large tool payloads (file contents, edit diffs) and cap long text
    fields while keeping what settled rows and outcome summaries render.
    """
    if isinstance(callback.detail, ApprovalCallbackDetail):
        detail = callback.detail.model_copy(
            update={
                "effect": _compact_effect(callback.detail.effect),
                "reason": _clip(callback.detail.reason)
                if callback.detail.reason is not None
                else None,
            }
        )
    else:
        detail = _compact_user_input(callback.detail)
    return callback.model_copy(
        update={"detail": detail, "state": _compact_state(callback.state)}
    )


def _entry_key(entry: PendingCallbackEntry) -> _EntryKey:
    return (entry.session_id, entry.callback.callback_id)


def _closed_at(entry: PendingCallbackEntry) -> int:
    return entry.closed_at if entry.closed_at is not None else entry.opened_at


def _sort_key(entry: PendingCallbackEntry) -> tuple[int, str, str]:
    return (-_closed_at(entry), entry.session_id, entry.callback.callback_id)


def encode_settled_cursor(entry: PendingCallbackEntry) -> str:
    payload = json.dumps(
        {
            "closedAt": _closed_at(entry),
            "sessionId": entry.session_id,
            "callbackId": entry.callback.callback_id,
        },
        separators=(",", ":"),
    ).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


class _SettledCursor(BaseModel):
    model_config = ConfigDict(extra="forbid")

    closedAt: int
    sessionId: str = Field(min_length=1)
    callbackId: str = Field(min_length=1)


def decode_settled_cursor(cursor: str) -> tuple[int, str, str]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        decoded = _SettledCursor.model_validate_json(
            base64.urlsafe_b64decode(padded.encode("ascii")), strict=True
        )
        return (-decoded.closedAt, decoded.sessionId, decoded.callbackId)
    except Exception as exc:
        raise RequestFailure(
            ProtocolErrorCode.INVALID_PARAMS, "Invalid pending callbacks cursor"
        ) from exc


def _owner_filename(owner: Owner) -> str:
    digest = hashlib.sha256(
        json.dumps(list(owner), separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:32]
    return f"{digest}.json"


def _preferred(
    existing: PendingCallbackEntry, incoming: PendingCallbackEntry
) -> PendingCallbackEntry:
    # Keep the first persisted record when both have the same terminal priority
    # so closed_at stays stable across cursor pages; upgrade cancelled/expired
    # to answered if an answered record arrives.
    if isinstance(existing.callback.state, AnsweredCallbackState):
        return existing
    if isinstance(incoming.callback.state, AnsweredCallbackState):
        return incoming
    return existing


def _prune_and_sort(
    entries: list[PendingCallbackEntry], now: int
) -> list[PendingCallbackEntry]:
    cutoff = now - MAX_SETTLED_AGE_MS
    by_key: dict[_EntryKey, PendingCallbackEntry] = {}
    for entry in entries:
        if _closed_at(entry) < cutoff:
            continue
        key = _entry_key(entry)
        existing = by_key.get(key)
        by_key[key] = entry if existing is None else _preferred(existing, entry)
    return sorted(by_key.values(), key=_sort_key)[:MAX_SETTLED_CALLBACKS]


def _stat_signature(stat: os.stat_result) -> FileSignature:
    return FileStat(
        stat.st_dev, stat.st_ino, stat.st_mode, stat.st_mtime_ns, stat.st_size
    )


def _drop_extra_at_loc(container: Any, loc: tuple[str | int, ...]) -> bool:
    if not loc:
        return False
    cursor = container
    for part in loc[:-1]:
        if isinstance(cursor, dict):
            if part in cursor:
                cursor = cursor[part]
            elif isinstance(part, str):
                continue
            else:
                return False
        elif (
            isinstance(cursor, list)
            and isinstance(part, int)
            and 0 <= part < len(cursor)
        ):
            cursor = cursor[part]
        else:
            return False
    leaf = loc[-1]
    if isinstance(cursor, dict) and leaf in cursor:
        del cursor[leaf]
        return True
    return False


def _validate_persisted_entry(item: Any) -> tuple[PendingCallbackEntry, bool]:
    try:
        return PendingCallbackEntry.model_validate(item), False
    except ValidationError as exc:
        if not isinstance(item, dict):
            raise
        extra_locs = [
            err["loc"] for err in exc.errors() if err.get("type") == "extra_forbidden"
        ]
        if not extra_locs:
            raise
        candidate = copy.deepcopy(item)
        for _ in range(4):
            dropped = False
            for loc in extra_locs:
                dropped = _drop_extra_at_loc(candidate, loc) or dropped
            if not dropped:
                raise
            try:
                return PendingCallbackEntry.model_validate(candidate), True
            except ValidationError as retry_exc:
                extra_locs = [
                    err["loc"]
                    for err in retry_exc.errors()
                    if err.get("type") == "extra_forbidden"
                ]
                if not extra_locs:
                    raise
        raise


def _has_ignored_fields(raw: Any, dumped: Any) -> bool:
    """A raw key missing from the dump is a future field: keep the raw row."""
    if isinstance(raw, dict):
        if not isinstance(dumped, dict):
            return False
        return any(
            key not in dumped or _has_ignored_fields(value, dumped[key])
            for key, value in raw.items()
        )
    if isinstance(raw, list) and isinstance(dumped, list) and len(raw) == len(dumped):
        return any(_has_ignored_fields(a, b) for a, b in zip(raw, dumped, strict=True))
    return False


def _raw_timestamp(raw_item: dict[str, Any]) -> int | None:
    for key in ("closedAt", "openedAt"):
        value = raw_item.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None


def _prune_preserved_raw(
    preserved_raw: list[dict[str, Any]], now: int
) -> list[dict[str, Any]]:
    if not preserved_raw:
        return []
    cutoff = now - MAX_SETTLED_AGE_MS
    kept = [
        item
        for item in preserved_raw
        if (ts := _raw_timestamp(item)) is None or ts >= cutoff
    ]
    if len(kept) <= MAX_SETTLED_CALLBACKS:
        return kept
    indexed = list(enumerate(kept))
    indexed.sort(
        key=lambda pair: (
            -(ts) if (ts := _raw_timestamp(pair[1])) is not None else 0,
            -pair[0],
        )
    )
    return [pair[1] for pair in indexed[:MAX_SETTLED_CALLBACKS]]


def _parse_store_bytes(path: Path, raw: bytes) -> _ParsedStore:
    try:
        doc = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError):
        logger.warning("Unreadable settled callbacks store %s", path, exc_info=True)
        return _ParsedStore(entries=[], preserved_raw=[], overwrite_safe=True)
    if not isinstance(doc, dict):
        logger.warning("Unreadable settled callbacks store %s", path)
        return _ParsedStore(entries=[], preserved_raw=[], overwrite_safe=True)
    fmt = doc.get("format")
    if fmt is not None and fmt != _STORE_FORMAT_V1:
        logger.warning(
            "Unsupported settled callbacks format %r in %s; leaving file untouched",
            fmt,
            path,
        )
        return _ParsedStore(entries=[], preserved_raw=[], overwrite_safe=False)
    raw_entries = doc.get("entries")
    if not isinstance(raw_entries, list):
        logger.warning("Invalid settled callbacks entries in %s", path)
        return _ParsedStore(entries=[], preserved_raw=[], overwrite_safe=False)

    valid: list[PendingCallbackEntry] = []
    preserved_raw: list[dict[str, Any]] = []
    raw_by_key: dict[_EntryKey, dict[str, Any]] = {}
    for item in raw_entries:
        try:
            entry, had_extras = _validate_persisted_entry(item)
            valid.append(entry)
            if isinstance(item, dict) and (
                had_extras
                or _has_ignored_fields(
                    item, entry.model_dump(mode="json", by_alias=True)
                )
            ):
                raw_by_key[_entry_key(entry)] = item
        except ValidationError:
            if isinstance(item, dict):
                preserved_raw.append(item)
    if preserved_raw:
        logger.warning(
            "Skipped %d unparseable settled callback entry(s) in %s",
            len(preserved_raw),
            path,
        )
    return _ParsedStore(
        entries=valid,
        preserved_raw=preserved_raw,
        overwrite_safe=True,
        raw_by_key=raw_by_key,
    )


def _dump_store_json(
    entries: list[PendingCallbackEntry],
    preserved_raw: list[dict[str, Any]],
    raw_by_key: Mapping[_EntryKey, dict[str, Any]] | None = None,
) -> str:
    dumped: list[Any] = []
    for entry in entries:
        key = _entry_key(entry)
        raw = raw_by_key.get(key) if raw_by_key is not None else None
        if raw is not None:
            dumped.append(raw)
        else:
            dumped.append(entry.model_dump(mode="json", by_alias=True))
    if preserved_raw:
        dumped.extend(preserved_raw)
    return (
        json.dumps(
            {"format": _STORE_FORMAT_V1, "entries": dumped}, separators=(",", ":")
        )
        + "\n"
    )


class SettledCallbacksStore:
    def __init__(
        self,
        directory: Path | Callable[[], Path] | None = None,
        *,
        clock: Callable[[], int] = now_ms,
    ) -> None:
        if directory is None:
            self._directory: Callable[[], Path] = lambda: (
                VIBE_HOME.path / SETTLED_CALLBACKS_DIR
            )
        elif isinstance(directory, Path):
            fixed = directory
            self._directory = lambda: fixed
        else:
            self._directory = directory
        self._clock = clock
        self._cache: dict[Path, _CacheValue] = {}
        self._write_states: dict[Owner, _OwnerWriteState] = {}
        self._pending_metadata: dict[Owner, set[asyncio.Task[None]]] = {}
        self._background_tasks: set[asyncio.Task[None]] = set()
        self._forget_watchers: dict[int, tuple[frozenset[str], set[Owner]]] = {}

    def track(
        self, coro: Coroutine[Any, Any, None], *, owners: set[Owner] | None = None
    ) -> None:
        task = asyncio.create_task(self._run_tracked(coro))
        self._background_tasks.add(task)
        tracked_owners = tuple(owners) if owners else ()
        for owner in tracked_owners:
            self._pending_metadata.setdefault(owner, set()).add(task)
            for _watched_ids, watcher in self._forget_watchers.values():
                watcher.add(owner)

        def _done(finished: asyncio.Task[None]) -> None:
            self._background_tasks.discard(finished)
            for owner in tracked_owners:
                bucket = self._pending_metadata.get(owner)
                if bucket is not None:
                    bucket.discard(finished)
                    if not bucket:
                        self._pending_metadata.pop(owner, None)

        task.add_done_callback(_done)

    async def _run_tracked(self, coro: Coroutine[Any, Any, None]) -> None:
        try:
            await coro
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("Could not persist settled callback", exc_info=True)

    async def _flush_metadata(self, owner: Owner) -> None:
        while bucket := self._pending_metadata.get(owner):
            await asyncio.wait(tuple(bucket))

    def _active_tasks(self) -> list[asyncio.Task[Any]]:
        tasks: list[asyncio.Task[Any]] = list(self._background_tasks)
        tasks.extend(
            state.writer
            for state in self._write_states.values()
            if state.writer is not None and not state.writer.done()
        )
        return tasks

    async def flush(self) -> None:
        while tasks := self._active_tasks():
            await asyncio.wait(tasks)

    async def close(self) -> None:
        deadline = time.monotonic() + _CLOSE_FLUSH_TIMEOUT_SECONDS
        while tasks := self._active_tasks():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                return
            done, pending = await asyncio.wait(tasks, timeout=remaining)
            for task in done:
                if not task.cancelled():
                    _ = task.exception()
            if pending:
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                return

    def _normalize(self, entry: PendingCallbackEntry, now: int) -> PendingCallbackEntry:
        closed_at = entry.closed_at if entry.closed_at is not None else now
        return entry.model_copy(
            update={
                "callback": compact_settled_callback(entry.callback),
                "closed_at": closed_at,
            }
        )

    def _is_persisted_duplicate(
        self, path: Path, normalized: PendingCallbackEntry
    ) -> bool:
        cached = self._cache.get(path)
        if cached is not None and file_signature(path) == cached.sig:
            if not cached.overwrite_safe:
                return True
            existing = cached.by_key.get(_entry_key(normalized))
            if existing is not None and _preferred(existing, normalized) is existing:
                return True
        return False

    def _ensure_writer(self, owner: Owner, state: _OwnerWriteState) -> None:
        if state.writer is None or state.writer.done():
            state.writer = asyncio.create_task(self._writer_loop(owner, state))

    def _enqueue(
        self, owner: Owner, normalized: PendingCallbackEntry, *, await_in_flight: bool
    ) -> asyncio.Future[bool] | None:
        for watched_ids, watcher in self._forget_watchers.values():
            if normalized.session_id in watched_ids:
                watcher.add(owner)
        path = self._path(owner)
        state = self._write_states.get(owner)
        forgetting = state is not None and (
            normalized.session_id in state.queued_forgotten
            or normalized.session_id in state.in_flight_forgotten
        )
        if forgetting or self._is_persisted_duplicate(path, normalized):
            return None
        key = _entry_key(normalized)
        if state is not None:
            in_flight_existing = state.in_flight.get(key)
            if (
                in_flight_existing is not None
                and _preferred(in_flight_existing, normalized) is in_flight_existing
            ):
                if not await_in_flight or state.in_flight_done is None:
                    return None
                return self._wait_false_after(state.in_flight_done)
            queued_existing = state.queued.get(key)
            if (
                queued_existing is not None
                and _preferred(queued_existing, normalized) is queued_existing
            ):
                if not await_in_flight:
                    return None
                dup_future: asyncio.Future[bool] = (
                    asyncio.get_running_loop().create_future()
                )
                state.queued_waiters.append((None, dup_future))
                return dup_future
        else:
            state = _OwnerWriteState()
            self._write_states[owner] = state
        existing = state.queued.get(key)
        state.queued[key] = (
            normalized if existing is None else _preferred(existing, normalized)
        )
        future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        state.queued_waiters.append((key, future))
        self._ensure_writer(owner, state)
        return future

    @staticmethod
    def _wait_false_after(in_flight_done: asyncio.Future[None]) -> asyncio.Future[bool]:
        future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()

        def _relay(done: asyncio.Future[None]) -> None:
            if future.done():
                return
            if done.cancelled():
                future.cancel()
            elif (exc := done.exception()) is not None:
                future.set_exception(exc)
            else:
                future.set_result(False)

        in_flight_done.add_done_callback(_relay)
        return future

    def enqueue(
        self,
        owner: Owner,
        entry: PendingCallbackEntry,
        *,
        on_persisted: Callable[[], None] | None = None,
    ) -> None:
        """Buffer *entry* immediately for same-process reads and flush it in
        the owner's coalesced background writer.
        """
        normalized = self._normalize(entry, self._clock())
        future = self._enqueue(owner, normalized, await_in_flight=False)
        if future is None:
            return
        if on_persisted is None:
            future.add_done_callback(self._consume_background_future)
            return

        def _after_write(done: asyncio.Future[bool]) -> None:
            if done.cancelled():
                return
            if done.exception() is not None:
                logger.warning(
                    "Could not persist settled callback", exc_info=done.exception()
                )
                return
            if done.result():
                on_persisted()

        future.add_done_callback(_after_write)

    @staticmethod
    def _consume_background_future(done: asyncio.Future[bool]) -> None:
        if done.cancelled():
            return
        if done.exception() is not None:
            logger.warning(
                "Could not persist settled callback", exc_info=done.exception()
            )

    async def record(self, owner: Owner, entry: PendingCallbackEntry) -> bool:
        normalized = self._normalize(entry, self._clock())
        future = self._enqueue(owner, normalized, await_in_flight=True)
        if future is None:
            return False
        return await future

    async def forget(self, owner: Owner, session_ids: Collection[str]) -> bool:
        ids = frozenset(session_ids)
        if not ids:
            return False
        await self._flush_metadata(owner)
        path = self._path(owner)
        state = self._write_states.get(owner)
        if state is None:
            cached = self._cache.get(path)
            if cached is not None and file_signature(path) == cached.sig:
                has_match = (
                    any(e.session_id in ids for e in cached.entries)
                    or bool(ids & cached.pruned_sessions)
                    or any(raw.get("sessionId") in ids for raw in cached.preserved_raw)
                )
                if not has_match:
                    return False
            state = _OwnerWriteState()
            self._write_states[owner] = state
        dropped_keys = [k for k in state.queued if k[0] in ids]
        for key in dropped_keys:
            state.queued.pop(key, None)
        if dropped_keys:
            remaining_waiters: list[tuple[_EntryKey | None, asyncio.Future[bool]]] = []
            for key, waiter in state.queued_waiters:
                if key is not None and key[0] in ids:
                    if not waiter.done():
                        waiter.set_result(False)
                else:
                    remaining_waiters.append((key, waiter))
            state.queued_waiters = remaining_waiters
        state.queued_forgotten.update(ids)
        future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        state.forget_waiters.append((ids, future))
        self._ensure_writer(owner, state)
        return (await future) or bool(dropped_keys)

    async def forget_everywhere(self, session_ids: Collection[str]) -> bool:
        ids = frozenset(session_ids)
        if not ids:
            return False
        watcher: set[Owner] = set()
        token = id(watcher)
        self._forget_watchers[token] = (ids, watcher)
        try:
            removed = False
            handled_paths: set[Path] = set()
            for owner in list(set(self._write_states) | set(self._pending_metadata)):
                handled_paths.add(self._path(owner))
                if await self.forget(owner, ids):
                    removed = True
            directory = self._directory()
            if directory.is_dir():
                disk_paths = [
                    path
                    for path in sorted(directory.glob("*.json"))
                    if path not in handled_paths
                ]
                if disk_paths:
                    now = self._clock()
                    cached_by_path = {
                        path: self._cache.get(path) for path in disk_paths
                    }
                    scrubbed = await asyncio.to_thread(
                        self._scrub_paths_sync, disk_paths, ids, now, cached_by_path
                    )
                    for path, cache_value, path_removed in scrubbed:
                        if (
                            cache_value is not None
                            and cache_value.sig is not None
                            and file_signature(path) == cache_value.sig
                        ):
                            self._cache[path] = cache_value
                        if path_removed:
                            removed = True
            while watcher:
                owners_to_drain = list(watcher)
                watcher.clear()
                for owner in owners_to_drain:
                    if await self.forget(owner, ids):
                        removed = True
            return removed
        finally:
            self._forget_watchers.pop(token, None)

    @classmethod
    def _scrub_paths_sync(
        cls,
        paths: list[Path],
        forgotten: frozenset[str],
        now: int,
        cached_by_path: Mapping[Path, _CacheValue | None],
    ) -> list[tuple[Path, _CacheValue | None, bool]]:
        results: list[tuple[Path, _CacheValue | None, bool]] = []
        for path in paths:
            cache_value, _changed, removed_sessions = cls._commit_batch_sync(
                path, [], forgotten, now, cached_by_path.get(path)
            )
            results.append((path, cache_value, bool(removed_sessions)))
        return results

    @staticmethod
    def _fail_waiters(
        waiters: list[tuple[_EntryKey | None, asyncio.Future[bool]]],
        forget_waiters: list[tuple[frozenset[str], asyncio.Future[bool]]],
        exc: Exception,
    ) -> None:
        for _key, waiter in waiters:
            if not waiter.done():
                waiter.set_exception(exc)
        for _ids, waiter in forget_waiters:
            if not waiter.done():
                waiter.set_exception(exc)

    @staticmethod
    def _resolve_waiters(
        waiters: list[tuple[_EntryKey | None, asyncio.Future[bool]]],
        forget_waiters: list[tuple[frozenset[str], asyncio.Future[bool]]],
        changed_keys: frozenset[_EntryKey],
        removed_sessions: frozenset[str],
    ) -> None:
        for key, waiter in waiters:
            if not waiter.done():
                waiter.set_result(key is not None and key in changed_keys)
        for ids, waiter in forget_waiters:
            if not waiter.done():
                waiter.set_result(bool(ids & removed_sessions))

    @staticmethod
    def _reset_writer_state(
        state: _OwnerWriteState,
        waiters: list[tuple[_EntryKey | None, asyncio.Future[bool]]],
        forget_waiters: list[tuple[frozenset[str], asyncio.Future[bool]]],
    ) -> None:
        if state.in_flight_done is not None and not state.in_flight_done.done():
            state.in_flight_done.cancel()
        for _key, waiter in (*waiters, *state.queued_waiters):
            if not waiter.done():
                waiter.cancel()
        for _ids, waiter in (*forget_waiters, *state.forget_waiters):
            if not waiter.done():
                waiter.cancel()
        state.in_flight_done = None
        state.in_flight = {}
        state.in_flight_forgotten = set()
        state.queued_waiters = []
        state.forget_waiters = []
        state.queued = {}
        state.queued_forgotten = set()
        state.writer = None

    async def _writer_loop(self, owner: Owner, state: _OwnerWriteState) -> None:
        path = self._path(owner)
        waiters: list[tuple[_EntryKey | None, asyncio.Future[bool]]] = []
        forget_waiters: list[tuple[frozenset[str], asyncio.Future[bool]]] = []
        try:
            while state.queued or state.queued_forgotten:
                batch = state.queued
                state.queued = {}
                forgotten = frozenset(state.queued_forgotten)
                state.queued_forgotten = set()
                waiters = state.queued_waiters
                state.queued_waiters = []
                forget_waiters = state.forget_waiters
                state.forget_waiters = []
                state.in_flight = batch
                state.in_flight_forgotten = set(forgotten)
                in_flight_done: asyncio.Future[None] = (
                    asyncio.get_running_loop().create_future()
                )
                state.in_flight_done = in_flight_done
                try:
                    (
                        cache_value,
                        changed_keys,
                        removed_sessions,
                    ) = await self._commit_with_retry(
                        path, batch, forgotten, self._cache.get(path)
                    )
                except Exception as exc:
                    state.in_flight = {}
                    state.in_flight_forgotten = set()
                    state.in_flight_done = None
                    if not in_flight_done.done():
                        in_flight_done.set_exception(exc)
                        _ = in_flight_done.exception()
                    if forgotten:
                        self._cache.pop(path, None)
                    self._fail_waiters(waiters, forget_waiters, exc)
                    waiters, forget_waiters = [], []
                    logger.warning(
                        "Could not write settled callbacks store %s after"
                        " %d attempt(s), dropped %d settled callback(s)",
                        path,
                        _WRITE_ATTEMPTS,
                        len(batch),
                    )
                    continue
                if cache_value is not None:
                    self._cache[path] = cache_value
                state.in_flight = {}
                state.in_flight_forgotten = set()
                state.in_flight_done = None
                if not in_flight_done.done():
                    in_flight_done.set_result(None)
                self._resolve_waiters(
                    waiters, forget_waiters, changed_keys, removed_sessions
                )
                waiters, forget_waiters = [], []
        finally:
            self._reset_writer_state(state, waiters, forget_waiters)
            if self._write_states.get(owner) is state:
                self._write_states.pop(owner, None)

    async def _commit_with_retry(
        self,
        path: Path,
        batch: Mapping[_EntryKey, PendingCallbackEntry],
        forgotten: frozenset[str],
        cached: _CacheValue | None,
    ) -> tuple[_CacheValue | None, frozenset[_EntryKey], frozenset[str]]:
        attempt = 0
        while True:
            attempt += 1
            try:
                return await asyncio.to_thread(
                    self._commit_batch_sync,
                    path,
                    list(batch.values()),
                    forgotten,
                    self._clock(),
                    cached,
                )
            except (OSError, TimeoutError) as exc:
                if attempt >= _WRITE_ATTEMPTS:
                    raise
                logger.warning(
                    "Could not write settled callbacks store %s (%r), retrying",
                    path,
                    exc,
                )
                await asyncio.sleep(_WRITE_RETRY_BACKOFF_SECONDS)

    def _buffered_snapshot(
        self, owner: Owner
    ) -> tuple[list[PendingCallbackEntry], set[str]]:
        state = self._write_states.get(owner)
        if state is None:
            return [], set()
        in_flight_live = [
            entry
            for entry in state.in_flight.values()
            if entry.session_id not in state.queued_forgotten
        ]
        return (
            [*in_flight_live, *state.queued.values()],
            set(state.in_flight_forgotten) | set(state.queued_forgotten),
        )

    async def _load_disk_entries(
        self, path: Path, now: int
    ) -> list[PendingCallbackEntry]:
        entries: list[PendingCallbackEntry] = []
        unreadable = False
        for _ in range(_DISK_LOAD_ATTEMPTS):
            try:
                sig = _stat_signature(path.stat())
            except FileNotFoundError:
                self._cache.pop(path, None)
                return []
            except OSError as exc:
                unreadable = True
                logger.debug(
                    "Could not stat settled callbacks store %s (%r)", path, exc
                )
                await asyncio.sleep(_DISK_RETRY_BACKOFF_SECONDS)
                continue
            cached = self._cache.get(path)
            if cached is not None and cached.sig == sig:
                return cached.entries
            loaded_sig, parsed = await asyncio.to_thread(self._read_file_with_sig, path)
            unreadable = False
            if loaded_sig is None:
                unreadable = True
                await asyncio.sleep(_DISK_RETRY_BACKOFF_SECONDS)
                continue
            entries = _prune_and_sort(parsed.entries, now)
            if file_signature(path) == loaded_sig:
                by_key = {_entry_key(entry): entry for entry in entries}
                self._cache[path] = _CacheValue(
                    sig=loaded_sig,
                    entries=entries,
                    by_key=by_key,
                    pruned_sessions=frozenset(
                        entry.session_id
                        for entry in parsed.entries
                        if _entry_key(entry) not in by_key
                    ),
                    preserved_raw=parsed.preserved_raw,
                    overwrite_safe=parsed.overwrite_safe,
                    raw_by_key={
                        key: raw
                        for key, raw in parsed.raw_by_key.items()
                        if key in by_key
                    },
                )
                return entries
        cached = self._cache.get(path)
        if unreadable:
            logger.warning(
                "Unreadable settled callbacks store %s, serving its last read history",
                path,
            )
            return cached.entries if cached is not None else []
        # A write landed inside every read: the last one can lack it, and the
        # next read catches up.
        if cached is not None and cached.sig == file_signature(path):
            return cached.entries
        return entries

    async def _current_entries(self, owner: Owner) -> list[PendingCallbackEntry]:
        await self._flush_metadata(owner)
        now = self._clock()
        pre_forgotten = self._buffered_snapshot(owner)[1]
        disk_entries = await self._load_disk_entries(self._path(owner), now)
        overlay, post_forgotten = self._buffered_snapshot(owner)
        forgotten = pre_forgotten | post_forgotten
        if forgotten:
            disk_entries = [e for e in disk_entries if e.session_id not in forgotten]
            overlay = [e for e in overlay if e.session_id not in forgotten]
        if overlay:
            return _prune_and_sort([*disk_entries, *overlay], now)
        if disk_entries and _closed_at(disk_entries[-1]) < now - MAX_SETTLED_AGE_MS:
            return _prune_and_sort(disk_entries, now)
        return disk_entries

    async def read(
        self,
        owner: Owner,
        *,
        cursor: str | None = None,
        limit: int | None = None,
        hydrate_sessions: Callable[[set[str]], Awaitable[Mapping[str, PublicSession]]]
        | None = None,
    ) -> tuple[list[PendingCallbackEntry], str | None]:
        cursor_key = decode_settled_cursor(cursor) if cursor is not None else None
        entries = await self._current_entries(owner)
        live_sessions: Mapping[str, PublicSession] | None = None
        if hydrate_sessions is not None and entries:
            live_sessions = await hydrate_sessions({e.session_id for e in entries})
            entries = [e for e in entries if e.session_id in live_sessions]
        if cursor_key is not None:
            entries = [entry for entry in entries if _sort_key(entry) > cursor_key]
        page_size = DEFAULT_SETTLED_LIMIT if limit is None else limit
        page = entries[:page_size]
        if live_sessions is not None:
            page = [
                entry.model_copy(
                    update={
                        "title": live.title or live.preview or None,
                        "cwd": live.cwd,
                        "project": live.project,
                    }
                )
                if (live := live_sessions.get(entry.session_id)) is not None
                else entry
                for entry in page
            ]
        next_cursor = (
            encode_settled_cursor(page[-1]) if len(entries) > page_size else None
        )
        return page, next_cursor

    def _path(self, owner: Owner) -> Path:
        return self._directory() / _owner_filename(owner)

    @staticmethod
    def _strip_forgotten(
        entries: list[PendingCallbackEntry],
        preserved_raw: list[dict[str, Any]],
        forgotten: frozenset[str],
    ) -> tuple[list[PendingCallbackEntry], list[dict[str, Any]], frozenset[str]]:
        if not forgotten:
            return entries, preserved_raw, frozenset()
        removed: set[str] = set()
        kept_entries: list[PendingCallbackEntry] = []
        for entry in entries:
            if entry.session_id in forgotten:
                removed.add(entry.session_id)
            else:
                kept_entries.append(entry)
        kept_raw: list[dict[str, Any]] = []
        for raw_item in preserved_raw:
            raw_sid = raw_item.get("sessionId")
            if isinstance(raw_sid, str) and raw_sid in forgotten:
                removed.add(raw_sid)
            else:
                kept_raw.append(raw_item)
        return kept_entries, kept_raw, frozenset(removed)

    @classmethod
    def _load_locked_state(cls, path: Path, cached: _CacheValue | None) -> _CacheValue:
        sig = file_signature(path)
        if cached is not None and cached.sig == sig:
            return cached
        parsed = cls._read_file(path)
        return _CacheValue(
            sig=sig,
            entries=parsed.entries,
            by_key={_entry_key(entry): entry for entry in parsed.entries},
            preserved_raw=parsed.preserved_raw,
            overwrite_safe=parsed.overwrite_safe,
            raw_by_key=parsed.raw_by_key,
        )

    @classmethod
    def _commit_batch_sync(
        cls,
        path: Path,
        batch: list[PendingCallbackEntry],
        forgotten: frozenset[str],
        now: int,
        cached: _CacheValue | None,
    ) -> tuple[_CacheValue | None, frozenset[_EntryKey], frozenset[str]]:
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        lock_path = path.with_name(f".{path.name}.lock")
        with file_lock(lock_path, timeout=_LOCK_TIMEOUT_SECONDS):
            current = cls._load_locked_state(path, cached)
            if not current.overwrite_safe:
                return current, frozenset(), frozenset()
            kept_entries, kept_raw, removed = cls._strip_forgotten(
                current.entries, current.preserved_raw, forgotten
            )
            removed_sessions = removed | (forgotten & current.pruned_sessions)
            kept_raw = _prune_preserved_raw(kept_raw, now)
            merged = _prune_and_sort([*kept_entries, *batch], now)
            merged_by_key = {_entry_key(entry): entry for entry in merged}
            changed_keys = frozenset(
                key
                for entry in batch
                if (key := _entry_key(entry)) in merged_by_key
                and current.by_key.get(key) != merged_by_key[key]
            )
            if (
                not changed_keys
                and not removed_sessions
                and len(merged) == len(current.entries)
                and len(kept_raw) == len(current.preserved_raw)
            ):
                return current, frozenset(), frozenset()
            next_raw_by_key = {
                key: raw
                for key, raw in current.raw_by_key.items()
                if key in merged_by_key
                and key not in changed_keys
                and current.by_key.get(key) == merged_by_key[key]
            }
            cls._write_file_sync(
                path, _dump_store_json(merged, kept_raw, next_raw_by_key)
            )
            return (
                _CacheValue(
                    sig=file_signature(path),
                    entries=merged,
                    by_key=merged_by_key,
                    preserved_raw=kept_raw,
                    overwrite_safe=True,
                    raw_by_key=next_raw_by_key,
                ),
                changed_keys,
                removed_sessions,
            )

    @staticmethod
    def _write_file_sync(path: Path, payload: str) -> None:
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=path.parent,
                prefix=f".{path.name}.",
                suffix=".tmp",
                delete=False,
            ) as tmp:
                tmp_path = Path(tmp.name)
                tmp.write(payload.encode("utf-8"))
                tmp.flush()
                os.fsync(tmp.fileno())
            with contextlib.suppress(OSError):
                os.chmod(tmp_path, 0o600)
            for attempt in range(_WINDOWS_REPLACE_ATTEMPTS):
                try:
                    os.replace(tmp_path, path)
                    tmp_path = None
                    return
                except PermissionError:
                    if os.name != "nt" or attempt + 1 >= _WINDOWS_REPLACE_ATTEMPTS:
                        raise
                    time.sleep(0.01 * (attempt + 1))
        finally:
            if tmp_path is not None:
                with contextlib.suppress(OSError):
                    tmp_path.unlink()

    @classmethod
    def _read_file_with_sig(cls, path: Path) -> tuple[FileSignature, _ParsedStore]:
        try:
            with path.open("rb") as handle:
                sig = _stat_signature(os.fstat(handle.fileno()))
                raw = handle.read()
        except FileNotFoundError:
            return None, _ParsedStore(entries=[], preserved_raw=[], overwrite_safe=True)
        except OSError:
            logger.warning("Unreadable settled callbacks store %s", path, exc_info=True)
            return None, _ParsedStore(
                entries=[], preserved_raw=[], overwrite_safe=False
            )
        return sig, _parse_store_bytes(path, raw)

    @staticmethod
    def _read_file(path: Path) -> _ParsedStore:
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            return _ParsedStore(entries=[], preserved_raw=[], overwrite_safe=True)
        return _parse_store_bytes(path, raw)
