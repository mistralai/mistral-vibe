"""The app server's own files in a Session folder: ``meta.json``, ``tool-calls.jsonl``
and ``host-effects.jsonl``.

The runtime owns execution state; this module owns the per-Session data that
only the app server knows, and every write of it goes through here (ADR 0006,
ADR 0020).

``meta.json`` is compatible both ways between builds that share a store:

- a write starts from the file on disk and replaces only the top-level fields
  its caller changed; every other key stays as it is on disk, including fields
  this build does not know, values it cannot read, and the subfields a newer
  build added inside a field;
- an invalid field is dropped from what this build reads and kept on disk; a
  caller's explicit change replaces it, a value the caller only derives (such
  as a default it fills in) never does; an invalid item of a list field is
  dropped from what this build reads, and from the file only when a caller
  rewrites that list;
- a file this build cannot use as a Session's metadata (not a JSON object, or a
  required field missing or invalid) is set aside, never overwritten.

``tool-calls.jsonl`` holds one JSON object per line, appended and never
rewritten, keyed by ``(session_id, tool_call_id)``. ``tool_call_id`` is the one
the Session API's ``ToolCallHistoryEntry`` carries: the model's call ID, or the
runtime's action ID for a call the model did not name. A reader merges the
lines of one key in file order, one top-level key at a time, and skips a line it
cannot read or whose version is newer than it knows. The Smart Approve eval
(``agents/harness/evaluations/smart-approve/add_cases.py``) also reads the
``smart_approve`` key without this module, so a change of this format updates
it too.

``host-effects.jsonl`` holds the transcript rows the app server authored for a
target Session (a ``!`` command's block, a worktree or a loop it created, a
context message sent between Turns), which the local runtime keeps in its own
history instead. One JSON object per line, ``{"v": 1, "entry": <the entry>}``,
where the entry is an effect or a message, appended in the order they were
recorded; a later line with the same entry ID replaces the earlier one. Each
entry is the runtime's raw history entry, as the local runtime stores it. A
reader skips a line it cannot read or whose version is newer than it knows. Only
a rewind rewrites the file, keeping every line it does not cut as written, so a
line a newer build wrote survives.

Every read-modify-write and every append holds a short cross-process lock from
a fixed pool in the store's parent directory plus an in-process lock on
``meta.json``, independent of the runtime, so per-Session folders carry no
permanent lock file.
"""

from __future__ import annotations

import asyncio
from collections.abc import (
    Awaitable,
    Callable,
    Collection,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import contextmanager
from datetime import UTC, datetime
import hashlib
import json
import os
from pathlib import Path
import shutil
from typing import TYPE_CHECKING, Any, Final, get_args, get_origin

from pydantic import BaseModel, JsonValue, TypeAdapter, ValidationError

from vibe.core.session.artifacts import sanitize_artifacts_in_raw_metadata
from vibe.core.session.session_loader import METADATA_FILENAME
from vibe.core.types import RunningTurnAgent, SessionMetadata
from vibe.observability.logging import logger
from vibe.utils.file_lock import exclusive_file_lock
from vibe.utils.io import atomic_write_bytes, file_write_lock, read_safe
from vibe.utils.platform import PRIVATE_DIRECTORY_MODE

if TYPE_CHECKING:
    from vibe.app_server.models import PublicEffectEntry

__all__ = [
    "HOST_EFFECTS_FILENAME",
    "TOOL_CALLS_FILENAME",
    "TOOL_CALL_RECORD_VERSION",
    "MetadataTransform",
    "SessionDataStore",
    "ToolCallRecord",
    "effect_tool_call_id",
    "read_session_metadata",
    "tool_call_ids_of",
]

TOOL_CALLS_FILENAME: Final = "tool-calls.jsonl"
TOOL_CALL_RECORD_VERSION: Final = 1
HOST_EFFECTS_FILENAME: Final = "host-effects.jsonl"
_HOST_EFFECT_RECORD_VERSION: Final = 1
# A row holds what a `!` command printed, which is Session content.
_PRIVATE_FILE: Final = 0o600
_UNREADABLE_SUFFIX: Final = ".unreadable-"
_KEY_FIELDS: Final = frozenset({"v", "session_id", "tool_call_id"})
# Fixed pool of hidden lock files in the parent directory of each Session
# folder: keeps the file count constant regardless of how many Sessions exist
# (matters on Windows for Defender scans, listings and storage scans).
_LOCK_POOL_SIZE: Final = 16

type _Raw = dict[str, Any]
type MetadataTransform = Callable[[SessionMetadata | None], SessionMetadata | None]


class ToolCallRecord(BaseModel):
    """The merged data of one tool call, from every line of its key."""

    session_id: str
    tool_call_id: str
    data: dict[str, JsonValue]


def read_session_metadata(session_dir: Path) -> SessionMetadata | None:
    """The Session's ``meta.json``, or None when it is missing or unusable.

    Never writes: a broken file is set aside only by the next write.
    """
    try:
        raw = _load_raw(session_dir / METADATA_FILENAME)
    except OSError:
        return None
    if not isinstance(raw, dict):
        return None
    return _lenient_metadata(raw, session_dir=session_dir)[0]


def tool_call_ids_of(entries: Iterable[Mapping[str, Any]]) -> set[str]:
    """The ``tool_call_id`` of each tool call in the runtime's public history.

    The ID the Session API's ``ToolCallHistoryEntry`` carries: the model's call
    ID when the entry names one, else the runtime's action ID.
    """
    ids: set[str] = set()
    for entry in entries:
        if entry.get("type") != "effect":
            continue
        tool_call_id = entry.get("toolCallId")
        entry_id = entry.get("id")
        if isinstance(tool_call_id, str) and tool_call_id:
            ids.add(tool_call_id)
        elif isinstance(entry_id, str):
            ids.add(entry_id.removeprefix("effect-"))
    return ids


def effect_tool_call_id(entry: PublicEffectEntry) -> str:
    """The ``tool_call_id`` that keys ``entry``'s call in ``tool-calls.jsonl``.

    As ``tool_call_ids_of`` reads it, so a fork copies the record with the call.
    """
    return entry.tool_call_id or entry.id.removeprefix("effect-")


class SessionDataStore:
    """Reads and writes the app server's files in one Session folder."""

    def __init__(self, session_dir: Path) -> None:
        self._session_dir = session_dir

    @property
    def session_dir(self) -> Path:
        return self._session_dir

    @property
    def metadata_path(self) -> Path:
        return self._session_dir / METADATA_FILENAME

    @property
    def tool_calls_path(self) -> Path:
        return self._session_dir / TOOL_CALLS_FILENAME

    @property
    def host_effects_path(self) -> Path:
        return self._session_dir / HOST_EFFECTS_FILENAME

    def read_metadata(self) -> SessionMetadata | None:
        return read_session_metadata(self._session_dir)

    async def write_metadata(
        self,
        metadata: SessionMetadata,
        *,
        base: SessionMetadata | None,
        derived: Collection[str] = (),
    ) -> SessionMetadata:
        """Write the fields in which ``metadata`` differs from ``base``.

        ``base`` is what the caller built ``metadata`` from, such as its last
        copy of the file, or None when it built it from nothing, which writes
        every field. A field another writer changed on disk meanwhile, and the
        caller did not, keeps the disk's value. A field ``metadata`` sets that
        ``base`` lacked is written only if the file still lacks it. ``derived``
        names the fields the caller only fills in (see ``update_metadata``).
        Returns what the file now holds.
        """
        changed = _changed_values(base, metadata)
        newly_set = (
            metadata.model_fields_set - base.model_fields_set - changed
            if base is not None
            else set[str]()
        )

        def apply(current: SessionMetadata | None) -> SessionMetadata:
            if current is None:
                return metadata
            names = changed | (newly_set - current.model_fields_set)
            updates = {name: getattr(metadata, name) for name in names}
            for name in ("token_usage", "context_usage"):
                before = getattr(base, name) if base is not None else None
                incoming = getattr(metadata, name)
                saved = getattr(current, name)
                if name in names and incoming is not None and saved is not None:
                    # Known counters are one measurement; only extras use a delta.
                    # Without a base, an unknown conflict belongs to the disk.
                    previous = (
                        (before.model_extra or {})
                        if before is not None
                        else (saved.model_extra or {})
                        if base is None
                        else {}
                    )
                    updates[name] = saved.model_copy(
                        update={
                            **{
                                key: getattr(incoming, key)
                                for key in type(incoming).model_fields
                            },
                            **{
                                key: value
                                for key, value in (incoming.model_extra or {}).items()
                                if key not in previous
                                or (base is not None and previous[key] != value)
                            },
                        }
                    )
            return (metadata if base is None else current).model_copy(update=updates)

        written = await self.update_metadata(apply, derived=derived)
        if written is None:
            raise RuntimeError(
                f"The session metadata in {self._session_dir} was not written"
            )
        return written

    async def update_metadata(
        self, transform: MetadataTransform, *, derived: Collection[str] = ()
    ) -> SessionMetadata | None:
        """Read, transform and write ``meta.json`` under both locks.

        ``transform`` gets the current metadata, or None when there is none; it
        returns the metadata to write, or None to leave the file as it is. Only
        the top-level fields it changed are written. A field in ``derived`` is
        one the caller fills in rather than chooses: it never replaces a value
        on disk that this build could not read. Returns what the file holds
        after the write, as this build reads it.
        """
        async with file_write_lock(self.metadata_path):
            return await asyncio.to_thread(
                self._update_sync, transform, frozenset(derived)
            )

    async def patch_metadata_fields(self, fields: Mapping[str, JsonValue]) -> bool:
        """Replace top-level ``fields`` in an existing file; False if there is none.

        For writers that own a few fields between full writes, such as the
        artifact service: the rest of the file stays as it is. Raises when the
        file is not a JSON object, which only a full write may set aside.
        """
        async with file_write_lock(self.metadata_path):
            return await asyncio.to_thread(self._patch_sync, dict(fields))

    def read_running_turn_agent(self) -> tuple[tuple[str, str] | None, bool]:
        """Read ``running_turn_agent`` from ``meta.json`` without dropping malformed
        values silently. Returns ``(value, unreadable)``.
        """
        try:
            raw = json.loads(read_safe(self.metadata_path).text)
        except FileNotFoundError:
            return None, False
        except (OSError, ValueError):
            return None, True
        if not isinstance(raw, dict):
            return None, True
        if "running_turn_agent" not in raw:
            return None, False
        try:
            parsed = RunningTurnAgent.model_validate(raw["running_turn_agent"])
        except ValidationError:
            return None, True
        return (parsed.turn_id, parsed.agent), False

    async def persist_running_turn_agent(self, value: tuple[str, str] | None) -> bool:
        """Set or remove ``running_turn_agent`` in ``meta.json`` without touching
        other fields (or writing ``null`` when cleared).
        """
        async with file_write_lock(self.metadata_path):
            return await asyncio.to_thread(self._persist_running_turn_agent_sync, value)

    async def append_tool_call(
        self, session_id: str, tool_call_id: str, data: Mapping[str, JsonValue]
    ) -> None:
        """Append one line for ``(session_id, tool_call_id)``.

        Later lines of the same key replace earlier values one top-level key at
        a time, so a caller writes only what it knows.
        """
        if _KEY_FIELDS & data.keys():
            raise ValueError(f"Tool call data must not set {sorted(_KEY_FIELDS)}")
        line: dict[str, JsonValue] = {
            "v": TOOL_CALL_RECORD_VERSION,
            "session_id": session_id,
            "tool_call_id": tool_call_id,
            **data,
        }
        async with file_write_lock(self.metadata_path):
            await asyncio.to_thread(
                self._append_sync, self.tool_calls_path, _json_line(line)
            )

    def read_tool_calls(
        self, *, session_id: str | None = None
    ) -> dict[tuple[str, str], ToolCallRecord]:
        """Every tool call's merged data, keyed by ``(session_id, tool_call_id)``.

        ``session_id`` keeps only that Session's lines (the root's, not its
        subagents'). Reads the file: call it off the event loop.
        """
        return {
            key: ToolCallRecord(session_id=key[0], tool_call_id=key[1], data=data)
            for key, data in _merged_lines(
                self.tool_calls_path, only_session_id=session_id
            ).items()
        }

    async def copy_tool_calls_to(
        self,
        target: SessionDataStore,
        *,
        source_session_id: str,
        target_session_id: str,
        tool_call_ids: Callable[[], Awaitable[Collection[str]]],
    ) -> int:
        """Copy the source root's lines whose tool call ``tool_call_ids`` names.

        ``tool_call_ids`` is awaited only when the source root has lines, so a
        caller works them out only when something may be copied. Each line is
        copied as written, under ``target_session_id``, so a line a newer build
        wrote keeps its version and fields. A subagent's lines stay with the
        source. Returns how many tool calls got lines.
        """
        source_lines = [
            value
            for value in await asyncio.to_thread(_raw_lines, self.tool_calls_path)
            if value.get("session_id") == source_session_id
        ]
        if not source_lines:
            return 0
        wanted = set(await tool_call_ids())
        copied: set[str] = set()
        lines: list[str] = []
        for value in source_lines:
            tool_call_id = value.get("tool_call_id")
            if not isinstance(tool_call_id, str) or tool_call_id not in wanted:
                continue
            copied.add(tool_call_id)
            lines.append(_json_line({**value, "session_id": target_session_id}))
        if not lines:
            return 0
        async with file_write_lock(target.metadata_path):
            await asyncio.to_thread(
                target._append_sync, target.tool_calls_path, "".join(lines)
            )
        return len(copied)

    async def append_host_effects(
        self, entries: Sequence[Mapping[str, JsonValue]]
    ) -> None:
        """Append transcript rows the app server authored, in order.

        Each is the runtime's raw history entry, as the local runtime stores it.
        """
        data = "".join(
            _json_line({"v": _HOST_EFFECT_RECORD_VERSION, "entry": dict(entry)})
            for entry in entries
        )
        if not data:
            return
        async with file_write_lock(self.metadata_path):
            await asyncio.to_thread(
                self._append_sync, self.host_effects_path, data, mode=_PRIVATE_FILE
            )

    async def copy_host_effects_to(
        self,
        target: SessionDataStore,
        *,
        keep: Callable[[], Awaitable[Callable[[Mapping[str, JsonValue]], bool]]],
    ) -> None:
        """Copy the lines whose entry ``keep``'s filter takes, for a fork.

        ``keep`` is awaited only when there are lines. Each is copied as
        written, so a line this build cannot read keeps its version and fields.
        """
        values = await asyncio.to_thread(_raw_lines, self.host_effects_path)
        if not values:
            return
        kept = await keep()
        data = "".join(
            _json_line(value)
            for value in values
            if not isinstance(entry := value.get("entry"), dict) or kept(entry)
        )
        if not data:
            return
        async with file_write_lock(target.metadata_path):
            await asyncio.to_thread(
                target._append_sync, target.host_effects_path, data, mode=_PRIVATE_FILE
            )

    def read_host_effects(self) -> list[dict[str, JsonValue]]:
        """The kept rows in the order they were first recorded, each as last written.

        Reads the file: call it off the event loop.
        """
        rows: dict[str, dict[str, JsonValue]] = {}
        for value in _raw_lines(self.host_effects_path):
            version = value.get("v")
            entry = value.get("entry")
            if (
                not isinstance(version, int)
                or version > _HOST_EFFECT_RECORD_VERSION
                or not isinstance(entry, dict)
                or not isinstance(entry_id := entry.get("id"), str)
            ):
                continue
            rows[entry_id] = entry
        return list(rows.values())

    async def keep_host_effects(
        self, keep: Callable[[Mapping[str, JsonValue]], bool]
    ) -> None:
        """Drop the lines whose entry ``keep`` refuses; none left removes the file.

        Works on the lines as written, so a line this build cannot read (a newer
        version, an entry it cannot show) is kept as it is unless ``keep``
        refuses its entry.
        """
        async with file_write_lock(self.metadata_path):
            await asyncio.to_thread(self._keep_host_effects_sync, keep)

    async def delete(self) -> bool:
        """Remove the app server's files from the folder; leave the runtime's.

        Returns whether any file was removed.
        """
        async with file_write_lock(self.metadata_path):
            return await asyncio.to_thread(self._delete_sync)

    @property
    def _lock_target(self) -> Path:
        # ``exclusive_file_lock`` opens ``.<name>.lock`` in ``target.parent``.
        # Placing the target in ``_session_dir.parent`` keeps the lock pool
        # outside every Session folder, as hidden files (not a subfolder, so
        # directory scans of ``unified/`` never mistake it for a Session).
        digest = hashlib.blake2b(
            self._session_dir.name.encode("utf-8"), digest_size=4
        ).digest()
        bucket = int.from_bytes(digest, "big") % _LOCK_POOL_SIZE
        return self._session_dir.parent / f"vibe-meta-{bucket:02x}"

    @contextmanager
    def _locked(self) -> Iterator[None]:
        self._session_dir.mkdir(
            mode=PRIVATE_DIRECTORY_MODE, parents=True, exist_ok=True
        )
        with exclusive_file_lock(self._lock_target):
            yield

    def _update_sync(
        self, transform: MetadataTransform, derived: frozenset[str]
    ) -> SessionMetadata | None:
        with self._locked():
            # A read error is not a broken file: it propagates, and nothing is
            # set aside.
            raw = _load_raw(self.metadata_path)
            current, dropped = (
                _lenient_metadata(raw, session_dir=self._session_dir)
                if isinstance(raw, dict)
                else (None, frozenset[str]())
            )
            broken = raw is not None and current is None
            updated = transform(current)
            if updated is None:
                return current
            if broken:
                self._set_aside()
            on_disk: _Raw = raw if isinstance(raw, dict) and not broken else {}
            merged = _merged_raw(on_disk, current, updated, keep=dropped & derived)
            self._write_raw(merged)
            # What the file now holds, as this build reads it: a kept value it
            # cannot read reads as its default, never as what was not written.
            stored, _ = _lenient_metadata(merged, session_dir=self._session_dir)
            return stored if stored is not None else updated

    def _patch_sync(self, fields: _Raw) -> bool:
        if not self.metadata_path.is_file():
            return False
        with self._locked():
            if not self.metadata_path.is_file():
                return False
            raw = json.loads(read_safe(self.metadata_path).text)
            if not isinstance(raw, dict):
                raise ValueError(
                    f"Session metadata must be an object: {self.metadata_path}"
                )
            self._write_raw({**raw, **fields})
            return True

    def _persist_running_turn_agent_sync(self, value: tuple[str, str] | None) -> bool:
        if not self.metadata_path.is_file():
            return False
        with self._locked():
            try:
                text = read_safe(self.metadata_path).text
            except FileNotFoundError:
                return False
            try:
                raw: object = json.loads(text)
            except ValueError:
                raw = _UNPARSABLE
            current, _ = (
                _lenient_metadata(raw, session_dir=self._session_dir)
                if isinstance(raw, dict)
                else (None, frozenset[str]())
            )
            if not isinstance(raw, dict) or current is None:
                raise ValueError(f"Session metadata is unusable: {self.metadata_path}")
            updated = dict(raw)
            if value is None:
                if "running_turn_agent" not in updated:
                    return False
                updated.pop("running_turn_agent", None)
            else:
                encoded = {"turn_id": value[0], "agent": value[1]}
                if updated.get("running_turn_agent") == encoded:
                    return False
                updated["running_turn_agent"] = encoded
            self._write_raw(updated)
            return True

    def _append_sync(self, path: Path, lines: str, *, mode: int | None = None) -> None:
        with self._locked():
            if mode is not None:
                # Only a new file takes it.
                path.touch(mode=mode, exist_ok=True)
            # A line a crash cut short would swallow the next one.
            prefix = "\n" if _ends_without_newline(path) else ""
            with path.open("a", encoding="utf-8") as handle:
                handle.write(prefix + lines)
                handle.flush()
                os.fsync(handle.fileno())

    def _keep_host_effects_sync(
        self, keep: Callable[[Mapping[str, JsonValue]], bool]
    ) -> None:
        with self._locked():
            path = self.host_effects_path
            values = _raw_lines(path)
            kept = [
                value
                for value in values
                if not isinstance(entry := value.get("entry"), dict) or keep(entry)
            ]
            if len(kept) == len(values):
                return
            if not kept:
                path.unlink(missing_ok=True)
                return
            data = "".join(_json_line(value) for value in kept)
            atomic_write_bytes(path, data.encode("utf-8"), mode=_PRIVATE_FILE)

    def _delete_sync(self) -> bool:
        if not self._session_dir.exists():
            return False
        removed = False
        with exclusive_file_lock(self._lock_target):
            for path in (
                self.metadata_path,
                self.tool_calls_path,
                self.host_effects_path,
                *self._session_dir.glob(f"{METADATA_FILENAME}{_UNREADABLE_SUFFIX}*"),
            ):
                if path.exists():
                    path.unlink(missing_ok=True)
                    removed = True
        return removed

    def _set_aside(self) -> None:
        path = self.metadata_path
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        destination = path.with_name(f"{path.name}{_UNREADABLE_SUFFIX}{stamp}")
        shutil.move(path, destination)
        logger.warning(
            "Set aside an unreadable session metadata file as %s", destination
        )

    def _write_raw(self, raw: _Raw) -> None:
        data = json.dumps(raw, indent=2, ensure_ascii=False).encode("utf-8")
        atomic_write_bytes(self.metadata_path, data)


_UNPARSABLE: Final = object()
"""What ``_load_raw`` returns for a file that is not JSON."""


def _load_raw(path: Path) -> object:
    """The parsed file; None when it is missing, ``_UNPARSABLE`` when not JSON.

    Raises ``OSError`` when the file exists but cannot be read.
    """
    try:
        text = read_safe(path).text
    except FileNotFoundError:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return _UNPARSABLE


def _lenient_metadata(
    raw: _Raw, *, session_dir: Path
) -> tuple[SessionMetadata | None, frozenset[str]]:
    """``raw`` as metadata, and the fields it dropped as unreadable.

    Each invalid optional field is dropped, and each invalid item of a list
    field. The metadata is None when a required field is missing or invalid:
    the file names no usable Session.
    """
    candidate = sanitize_artifacts_in_raw_metadata(dict(raw), session_dir=session_dir)
    # Each pass drops at least one field or returns, so the loop ends.
    for _ in range(len(candidate) + 1):
        try:
            metadata = SessionMetadata.model_validate(candidate)
        except ValidationError as exc:
            fields = {str(error["loc"][0]) for error in exc.errors() if error["loc"]}
            repaired = _without_invalid(candidate, fields)
            if repaired is None:
                logger.warning(
                    "Session metadata in %s is unusable: %s",
                    session_dir,
                    sorted(fields),
                )
                return None, frozenset()
            candidate = repaired
        else:
            dropped = frozenset(
                name
                for name in raw
                if name in SessionMetadata.model_fields and name not in candidate
            )
            return metadata, dropped
    return None, frozenset()


def _without_invalid(raw: _Raw, fields: set[str]) -> _Raw | None:
    """``raw`` without the invalid ``fields``; None when that cannot repair it.

    A required field, or an error that names no field, leaves the file unusable.
    """
    if not fields:
        return None
    model_fields = SessionMetadata.model_fields
    repaired = dict(raw)
    for name in fields:
        field = model_fields.get(name)
        if field is None or field.is_required():
            return None
        value = repaired.get(name)
        kept = _valid_items(name, value) if isinstance(value, list) else None
        if kept is None:
            logger.warning("Dropping an unreadable session metadata field: %s", name)
            repaired.pop(name, None)
        else:
            logger.warning("Dropping unreadable items of session metadata: %s", name)
            repaired[name] = kept
    return repaired if repaired != raw else None


def _valid_items(name: str, items: list[Any]) -> list[Any] | None:
    annotation = SessionMetadata.model_fields[name].annotation
    if get_origin(annotation) is not list:
        return None
    (item_type,) = get_args(annotation)
    adapter: TypeAdapter[Any] = TypeAdapter(item_type)
    kept: list[Any] = []
    for item in items:
        try:
            adapter.validate_python(item)
        except ValidationError:
            continue
        kept.append(item)
    return kept


def _merged_raw(
    on_disk: _Raw,
    current: SessionMetadata | None,
    updated: SessionMetadata,
    *,
    keep: Collection[str],
) -> _Raw:
    """The file with only the top-level fields ``updated`` changed replaced.

    A field the caller left as it read it stays exactly as on disk, so a
    subfield a newer build added survives. A field in ``keep`` is never
    replaced. A new file gets every field.
    """
    dumped = updated.model_dump(mode="json")
    if current is None:
        return {**on_disk, **dumped}
    # A field the file has no key for is written once set, even to its
    # default; a key holding a value this build could not read is not "no key".
    newly_set = {
        name
        for name in updated.model_fields_set - current.model_fields_set
        if name not in on_disk
    }
    changed = (_changed_values(current, updated) | newly_set) - set(keep)
    merged = {**on_disk, **{name: dumped[name] for name in changed if name in dumped}}
    for name in ("token_usage", "context_usage", "running_turn_agent"):
        if name in changed and getattr(updated, name) is None:
            merged.pop(name, None)
    return merged


def _changed_values(before: SessionMetadata | None, after: SessionMetadata) -> set[str]:
    """The fields whose value ``after`` changed from ``before``."""
    dumped = after.model_dump(mode="json")
    if before is None:
        return set(dumped)
    previous = before.model_dump(mode="json")
    changed = {
        name
        for name, value in dumped.items()
        if name not in previous or previous[name] != value
    }
    changed.update(
        name
        for name in ("token_usage", "context_usage", "running_turn_agent")
        if name in after.model_fields_set
        and getattr(before, name) is not None
        and getattr(after, name) is None
    )
    return changed


def _json_line(value: Mapping[str, JsonValue]) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n"


def _ends_without_newline(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                return False
            handle.seek(-1, os.SEEK_END)
            return handle.read(1) != b"\n"
    except FileNotFoundError:
        return False


def _raw_lines(
    path: Path, *, containing: str | None = None
) -> list[dict[str, JsonValue]]:
    """Every line that is a JSON object, whatever its version.

    ``containing`` skips, before decoding, a line whose text lacks it: a
    cheap first cut a caller still checks on the decoded value.
    """
    try:
        text = read_safe(path).text
    except FileNotFoundError:
        return []
    except OSError:
        logger.warning("Could not read %s", path, exc_info=True)
        return []
    values: list[dict[str, JsonValue]] = []
    for line in text.splitlines():
        if not line.strip() or (containing is not None and containing not in line):
            continue
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            values.append(value)
    return values


def _merged_lines(
    path: Path, *, only_session_id: str | None = None
) -> dict[tuple[str, str], dict[str, JsonValue]]:
    merged: dict[tuple[str, str], dict[str, JsonValue]] = {}
    # A line of the Session names it as a JSON string, however it is spaced.
    containing = (
        None
        if only_session_id is None
        else json.dumps(only_session_id, ensure_ascii=False)
    )
    for value in _raw_lines(path, containing=containing):
        if only_session_id is not None and value.get("session_id") != only_session_id:
            continue
        version = value.get("v")
        session_id = value.get("session_id")
        tool_call_id = value.get("tool_call_id")
        if (
            not isinstance(version, int)
            or version > TOOL_CALL_RECORD_VERSION
            or not isinstance(session_id, str)
            or not isinstance(tool_call_id, str)
        ):
            continue
        data = {key: item for key, item in value.items() if key not in _KEY_FIELDS}
        merged.setdefault((session_id, tool_call_id), {}).update(data)
    return merged
