from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
import logging
import math
from pathlib import Path
import secrets
import time
from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    ValidationError,
    field_validator,
    model_validator,
)

from vibe.app_server._loop_schedule import ScheduledLoopSchedule, normalize_cron
from vibe.core.loop import (
    MAX_LOOPS_PER_SESSION,
    MIN_INTERVAL_SECONDS,
    LoopError,
    check_interval,
    parse_interval,
)
from vibe.utils.io import atomic_replace, file_write_lock, read_safe_async
from vibe.utils.platform import PRIVATE_DIRECTORY_MODE

logger = logging.getLogger(__name__)


class ScheduledLoopStoreError(RuntimeError):
    pass


class ScheduledLoopConflictError(LoopError):
    pass


class ScheduledLoopNotFoundError(LoopError):
    """No loop has the id: it was deleted, or never existed."""

    def __init__(self, loop_id: str) -> None:
        super().__init__(f"No scheduled loop with id `{loop_id}`.")


_CRON_FIELD_COUNT = 5

# A paused loop's next run: 2999-01-01 UTC, later than any schedule (a yearly
# interval, a cron within 50 years) yet a local time Windows can still convert,
# which it cannot past year 3000. A sentinel rather than a new field, since
# builds sharing ~/.vibe read the store with no unknown fields allowed.
PAUSED_UNTIL = 32_472_144_000.0


def _next_cron_fire(cron: str, now: float) -> float:
    if len(cron.split()) != _CRON_FIELD_COUNT:
        raise ValueError("Cron must be a standard 5-field expression.")
    from croniter import CroniterError, croniter
    from dateutil.tz import gettz

    try:
        timezone = gettz()
        if timezone is None:
            raise ValueError("Cannot determine the machine local timezone.")
        # Keep transition rules so croniter can traverse repeated and missing hours.
        return (
            croniter(
                cron,
                datetime.fromtimestamp(now, tz=timezone),
                max_years_between_matches=50,
            )
            .get_next(datetime)
            .timestamp()
        )
    except (CroniterError, ValueError, OverflowError, OSError) as exc:
        raise ValueError(f"Invalid cron expression `{cron}`: {exc}") from exc


type LoopCreator = Literal["user", "agent"]


class LoopOrigin(BaseModel):
    """Who created a loop and, for the agent, the id of the message that was
    the request in force then (``vibe.inputId``, or the client's message id),
    which its fires stand for in smart approve.

    Kept beside the loop store rather than in it: builds that predate it read
    the store's records with no unknown fields allowed.
    """

    # Strict: a newer build's field may narrow what the loop stands for, so an
    # entry this build cannot read in full is kept as written but not used.
    model_config = ConfigDict(extra="forbid", frozen=True)

    created_by: LoopCreator
    request_anchor: str | None = None

    def meta(self) -> dict[str, JsonValue]:
        """The ``vibe.loopOrigin`` content meta the loop's prompt fires with."""
        origin: dict[str, JsonValue] = {"createdBy": self.created_by}
        if self.request_anchor is not None:
            origin["requestAnchor"] = self.request_anchor
        return origin


def _readable_origin(entry: JsonValue) -> LoopOrigin | None:
    """An entry this build has rules for; a newer build's may have none."""
    try:
        return LoopOrigin.model_validate(entry)
    except ValidationError:
        return None


def _readable_origins(stored: Mapping[str, JsonValue]) -> dict[str, LoopOrigin]:
    return {
        loop_id: origin
        for loop_id, entry in stored.items()
        if (origin := _readable_origin(entry)) is not None
    }


class _StoredOriginsV1(BaseModel):
    model_config = ConfigDict(extra="ignore")

    format: Literal["vibe.scheduled-loop-origins/v1"] = "vibe.scheduled-loop-origins/v1"
    # Read entry by entry, so one this build cannot read is kept as written.
    origins: dict[str, JsonValue] = Field(default_factory=dict)


class ScheduledPrompt(BaseModel):
    model_config = ConfigDict(extra="forbid", revalidate_instances="always")

    id: str
    interval_seconds: int | None = Field(
        default=None, strict=True, ge=MIN_INTERVAL_SECONDS
    )
    prompt: str
    next_fire_at: float = Field(allow_inf_nan=False)
    created_at: float = Field(allow_inf_nan=False)
    cron: str | None = Field(default=None, exclude_if=lambda value: value is None)

    @field_validator("prompt")
    @classmethod
    def validate_prompt(cls, prompt: str) -> str:
        prompt = prompt.strip()
        if not prompt:
            raise ValueError("Missing prompt.")
        if prompt.startswith("/"):
            raise ValueError("Prompt cannot start with '/'.")
        return prompt

    @model_validator(mode="after")
    def validate_schedule(self) -> ScheduledPrompt:
        if (self.interval_seconds is None) == (self.cron is None):
            raise ValueError("Exactly one of interval_seconds or cron is required.")
        if self.cron is not None:
            self.cron = normalize_cron(self.cron)
            _next_cron_fire(self.cron, self.created_at)
        return self

    @property
    def paused(self) -> bool:
        return self.next_fire_at >= PAUSED_UNTIL

    def next_fire_after(self, now: float) -> float:
        if self.interval_seconds is not None:
            return now + self.interval_seconds
        assert self.cron is not None
        return _next_cron_fire(self.cron, now)


def _comparable_prompt(prompt: str) -> str:
    """A prompt as an edit's base matches it: stored prompts are trimmed, and
    a client may send it back with a trailing newline or CRLF line endings.
    """
    return prompt.replace("\r\n", "\n").replace("\r", "\n").strip()


def _readable(error: ValidationError) -> str:
    """The validators' own messages, without Pydantic's wrapping."""
    return " ".join(
        str(detail.get("ctx", {}).get("error", detail["msg"]))
        for detail in error.errors()
    )


def loop_schedule(
    interval_seconds: int | None, cron: str | None
) -> ScheduledLoopSchedule:
    """A typed schedule, refused as a `LoopError` like the store's own checks."""
    try:
        return ScheduledLoopSchedule(interval_seconds=interval_seconds, cron=cron)
    except ValidationError as exc:
        raise LoopError(_readable(exc)) from exc


def schedule_from_strings(
    interval: str | None, cron: str | None, *, capped: bool = True
) -> ScheduledLoopSchedule:
    """The typed schedule for the `interval` or `cron` strings older clients send.

    An edit parses its interval uncapped: only a changed one is capped.
    """
    if interval is not None and cron is not None:
        raise LoopError("At most one of interval or cron is allowed.")
    return loop_schedule(
        parse_interval(interval, capped=capped) if interval is not None else None, cron
    )


class _StoredLoopsV1(BaseModel):
    model_config = ConfigDict(extra="forbid")

    format: Literal["vibe.scheduled-loops/v1"] = "vibe.scheduled-loops/v1"
    loops: list[ScheduledPrompt] = Field(max_length=MAX_LOOPS_PER_SESSION)


SCHEDULED_LOOPS_FILE = "scheduled-loops.json"


def unified_session_dir(storage_root: str | Path, session_id: str) -> Path:
    return Path(storage_root) / "unified" / session_id


def stored_loops_path(storage_root: str | Path, session_id: str) -> Path:
    return unified_session_dir(storage_root, session_id) / SCHEDULED_LOOPS_FILE


def load_stored_loops(path: Path) -> list[ScheduledPrompt] | None:
    """A persisted loop store, None when it does not exist. Raises when it
    cannot be read or parsed.
    """
    if not path.exists():
        return None
    stored = _StoredLoopsV1.model_validate_json(path.read_text())
    return [loop.model_copy(deep=True) for loop in stored.loops]


def read_stored_loops(path: Path) -> list[ScheduledPrompt]:
    """Best-effort read of a persisted loop store.

    Listings and saved-session reads answer for loops without owning a live
    store, so a missing or corrupt file yields no loops instead of failing the
    whole read.
    """
    try:
        return load_stored_loops(path) or []
    except Exception:
        return []


class UnifiedScheduledLoops:
    """Vibe-owned loop schedule kept beside one Unified Harness session."""

    def __init__(
        self,
        path: Path,
        *,
        persistent: Callable[[], bool],
        on_changed: Callable[[], None] | None = None,
    ) -> None:
        self._path = path
        self._origins_path = path.with_name(f"{path.stem}-origin{path.suffix}")
        self._persistent = persistent
        self._on_changed = on_changed
        self._loops: list[ScheduledPrompt] = []
        # By loop id. A loop with no entry, created before origins were kept
        # (by the user or the agent) or whose entry was lost, names no request:
        # its fires leave the previous request in force.
        self._origins: dict[str, LoopOrigin] = {}
        # The entries as stored, by loop id, those this build cannot read
        # included: saving keeps them.
        self._stored_origins: dict[str, JsonValue] = {}
        # Origins changed in memory that the file does not hold yet.
        self._origins_dirty = False
        self._unpersisted_defer_until: float | None = None
        self._lock = asyncio.Lock()
        self._loaded = False

    @property
    def unpersisted_defer_until(self) -> float | None:
        return self._unpersisted_defer_until

    async def restore(self) -> None:
        if not self._path.exists():
            async with self._lock:
                self._loaded = True
                self._unpersisted_defer_until = None
            return
        try:
            raw = (await read_safe_async(self._path, raise_on_error=True)).text
            stored = _StoredLoopsV1.model_validate_json(raw)
        except Exception as exc:
            raise ScheduledLoopStoreError(
                f"Failed to read scheduled loops at {self._path}: {exc}"
            ) from exc
        origins = await self._read_origins()
        async with self._lock:
            self._loops = [loop.model_copy(deep=True) for loop in stored.loops]
            ids = {loop.id for loop in self._loops}
            self._stored_origins = {
                loop_id: entry for loop_id, entry in origins.items() if loop_id in ids
            }
            self._origins = _readable_origins(self._stored_origins)
            self._loaded = True
            self._unpersisted_defer_until = None

    async def _read_origins(self) -> dict[str, JsonValue]:
        """Best effort: a missing or unreadable file leaves every loop without one."""
        if not await asyncio.to_thread(self._origins_path.exists):
            return {}
        try:
            raw = (await read_safe_async(self._origins_path, raise_on_error=True)).text
            return dict(_StoredOriginsV1.model_validate_json(raw).origins)
        except Exception as exc:
            logger.warning(
                "Ignoring unreadable scheduled loop origins at %s",
                self._origins_path,
                exc_info=exc,
            )
            return {}

    async def quarantine_corrupt_store(self) -> Path:
        async with self._lock:
            quarantine_path = self._path.with_name(
                f"{self._path.stem}.corrupt-{secrets.token_hex(4)}{self._path.suffix}"
            )
            try:
                async with file_write_lock(self._path):
                    await asyncio.to_thread(self._path.replace, quarantine_path)
            except Exception as exc:
                raise ScheduledLoopStoreError(
                    f"Failed to preserve corrupt scheduled loops at {self._path}: {exc}"
                ) from exc
            self._loops = []
            self._origins = {}
            self._stored_origins = {}
            self._loaded = True
            self._unpersisted_defer_until = None
            self._notify_changed()
            return quarantine_path

    async def replace(
        self,
        loops: Sequence[ScheduledPrompt],
        *,
        origins: Mapping[str, JsonValue] | None = None,
    ) -> None:
        """Replace every loop; ``origins`` are their entries as another store
        keeps them (``stored_origins``), those this build cannot read included.
        """
        async with self._lock:
            candidate = _StoredLoopsV1(loops=list(loops))
            ids = {loop.id for loop in candidate.loops}
            stored = {
                loop_id: entry
                for loop_id, entry in (origins or {}).items()
                if loop_id in ids
            }
            await self._write(candidate, _readable_origins(stored), stored)

    def origins(self) -> dict[str, LoopOrigin]:
        """The origins this build can use, by loop id."""
        return dict(self._origins)

    def stored_origins(self) -> dict[str, JsonValue]:
        """Every origin entry as stored, for a copy of the loops to keep."""
        return dict(self._stored_origins)

    def origin_meta(self, loop_id: str) -> dict[str, JsonValue] | None:
        """The ``vibe.loopOrigin`` content meta for the loop, if it has one."""
        origin = self._origins.get(loop_id)
        return None if origin is None else origin.meta()

    async def list(self) -> list[ScheduledPrompt]:
        async with self._lock:
            return [loop.model_copy(deep=True) for loop in self._loops]

    def snapshot(self) -> list[ScheduledPrompt]:
        """Lock-free copy of the in-memory schedules.

        Every mutation replaces ``self._loops`` wholesale on the single-threaded
        event loop, so a synchronous read from a sync projection path cannot
        observe a half-applied update; the deep copy keeps callers off the
        stored instances.
        """
        return [loop.model_copy(deep=True) for loop in self._loops]

    async def create(
        self, interval: str, prompt: str, *, origin: LoopOrigin | None = None
    ) -> ScheduledPrompt:
        """Create a loop from an interval string such as `10m`."""
        return await self.create_schedule(
            schedule_from_strings(interval, None), prompt, origin=origin
        )

    async def create_schedule(
        self,
        schedule: ScheduledLoopSchedule,
        prompt: str,
        *,
        origin: LoopOrigin | None = None,
    ) -> ScheduledPrompt:
        return await self._create(
            prompt,
            interval_seconds=schedule.interval_seconds,
            cron=schedule.cron,
            origin=origin,
        )

    async def _create(
        self,
        prompt: str,
        *,
        interval_seconds: int | None = None,
        cron: str | None = None,
        origin: LoopOrigin | None = None,
    ) -> ScheduledPrompt:
        async with self._lock:
            if len(self._loops) >= MAX_LOOPS_PER_SESSION:
                raise LoopError(
                    f"Loop limit reached ({MAX_LOOPS_PER_SESSION} per session)."
                )
            now = time.time()
            try:
                loop = ScheduledPrompt(
                    id=secrets.token_hex(4),
                    interval_seconds=interval_seconds,
                    cron=cron,
                    prompt=prompt,
                    next_fire_at=now,
                    created_at=now,
                )
                if loop.interval_seconds is not None:
                    check_interval(loop.interval_seconds)
                loop.next_fire_at = loop.next_fire_after(now)
            except ValidationError as exc:
                raise LoopError(_readable(exc)) from exc
            except (ValueError, OverflowError) as exc:
                raise LoopError(str(exc)) from exc
            origins = dict(self._origins)
            if origin is not None:
                origins[loop.id] = origin
            await self._commit([*self._loops, loop], origins)
            return loop.model_copy(deep=True)

    async def update(
        self,
        loop_id: str,
        prompt: str | None = None,
        *,
        interval: str | None = None,
        cron: str | None = None,
        schedule: ScheduledLoopSchedule | None = None,
        expected_prompt: str | None = None,
        expected_schedule: ScheduledLoopSchedule | None = None,
        origin: LoopOrigin | None = None,
    ) -> ScheduledPrompt:
        """Atomically edit prompt and recurrence, accepting full-state retries first.

        The loop becomes its editor's: ``origin``, or the user's without one.
        """
        if interval is not None or cron is not None:
            if schedule is not None:
                raise LoopError(
                    "Use interval or cron, not both wire and typed schedules."
                )
            schedule = schedule_from_strings(interval, cron, capped=False)
        async with self._lock:
            loop = next((item for item in self._loops if item.id == loop_id), None)
            if loop is None:
                raise ScheduledLoopNotFoundError(loop_id)
            current_schedule = ScheduledLoopSchedule(
                interval_seconds=loop.interval_seconds, cron=loop.cron
            )
            try:
                fields = loop.model_dump()
                if prompt is not None:
                    fields["prompt"] = prompt
                if schedule is not None:
                    fields.update(schedule.model_dump(by_alias=False))
                updated = ScheduledPrompt.model_validate(fields)
                schedule_changed = schedule is not None and schedule != current_schedule
                if updated.prompt == loop.prompt and not schedule_changed:
                    return loop.model_copy(deep=True)
                if (
                    expected_prompt is not None
                    and _comparable_prompt(loop.prompt)
                    != _comparable_prompt(expected_prompt)
                ) or (
                    expected_schedule is not None
                    and expected_schedule != current_schedule
                ):
                    raise ScheduledLoopConflictError(
                        f"Scheduled loop `{loop_id}` has changed. Reload before editing."
                    )
                # A loop stored before the cap keeps its interval until replaced.
                if schedule_changed and updated.interval_seconds is not None:
                    check_interval(updated.interval_seconds)
                if schedule_changed and not loop.paused:
                    updated.next_fire_at = updated.next_fire_after(time.time())
            except ValidationError as exc:
                raise LoopError(_readable(exc)) from exc
            except (ValueError, OverflowError) as exc:
                raise LoopError(str(exc)) from exc
            await self._commit(
                [updated if item.id == loop_id else item for item in self._loops],
                {**self._origins, loop_id: origin or LoopOrigin(created_by="user")},
            )
            return updated.model_copy(deep=True)

    async def run_now(self, loop_id: str, now: float | None = None) -> ScheduledPrompt:
        """Make a loop due now; it fires on the next idle tick, then reschedules."""
        async with self._lock:
            loop = next((item for item in self._loops if item.id == loop_id), None)
            if loop is None:
                raise ScheduledLoopNotFoundError(loop_id)
            if loop.paused:
                raise LoopError("Resume the loop to run it.")
            due = loop.model_copy(
                update={"next_fire_at": now if now is not None else time.time()},
                deep=True,
            )
            await self._commit([
                due if item.id == loop_id else item for item in self._loops
            ])
            return due.model_copy(deep=True)

    async def set_paused(self, loop_id: str, paused: bool) -> ScheduledPrompt:
        """Pause a loop until resumed; resuming schedules its next run from now."""
        async with self._lock:
            loop = next((item for item in self._loops if item.id == loop_id), None)
            if loop is None:
                raise ScheduledLoopNotFoundError(loop_id)
            if loop.paused == paused:
                return loop.model_copy(deep=True)
            changed = loop.model_copy(
                update={
                    "next_fire_at": PAUSED_UNTIL
                    if paused
                    else loop.next_fire_after(time.time())
                },
                deep=True,
            )
            await self._commit([
                changed if item.id == loop_id else item for item in self._loops
            ])
            return changed.model_copy(deep=True)

    async def delete(self, loop_id: str) -> ScheduledPrompt:
        async with self._lock:
            loop = next((item for item in self._loops if item.id == loop_id), None)
            if loop is None:
                raise ScheduledLoopNotFoundError(loop_id)
            await self._commit([item for item in self._loops if item.id != loop_id])
            return loop.model_copy(deep=True)

    async def clear(self) -> int:
        async with self._lock:
            count = len(self._loops)
            await self._commit([], create_missing=False)
            return count

    async def next_due_in(self, now: float | None = None) -> float:
        async with self._lock:
            if not self._loops:
                return math.inf
            timestamp = now if now is not None else time.time()
            return max(0.0, min(loop.next_fire_at for loop in self._loops) - timestamp)

    async def due(self, now: float | None = None) -> ScheduledPrompt | None:
        async with self._lock:
            timestamp = now if now is not None else time.time()
            loop = min(
                (item for item in self._loops if item.next_fire_at <= timestamp),
                key=lambda item: item.next_fire_at,
                default=None,
            )
            return None if loop is None else loop.model_copy(deep=True)

    def is_current_due(self, scheduled: ScheduledPrompt) -> bool:
        """Revalidate a prepared occurrence at dispatch without yielding.

        Mutations replace the list on the event loop, as for ``snapshot``. A
        synchronous check immediately before dispatch cannot race a committed edit.
        """
        return scheduled.next_fire_at <= time.time() and any(
            loop == scheduled for loop in self._loops
        )

    async def mark_fired(
        self,
        loop_id: str,
        now: float | None = None,
        *,
        expected: ScheduledPrompt | None = None,
    ) -> ScheduledPrompt | None:
        async with self._lock:
            rescheduled = self._rescheduled(loop_id, now, expected)
            if rescheduled is None:
                return None
            await self._commit([
                rescheduled if item.id == loop_id else item for item in self._loops
            ])
            return rescheduled.model_copy(deep=True)

    async def defer(
        self,
        loop_id: str,
        now: float | None = None,
        *,
        expected: ScheduledPrompt | None = None,
    ) -> None:
        """Advance a loop to its next occurrence in memory only.

        Used when `mark_fired` cannot persist: the loop stays due on disk, but it
        must not keep firing this session while other schedules wait their turn.
        """
        async with self._lock:
            rescheduled = self._rescheduled(loop_id, now, expected)
            if rescheduled is not None:
                self._loops = [
                    rescheduled if item.id == loop_id else item for item in self._loops
                ]
                self._unpersisted_defer_until = min(
                    loop.next_fire_at for loop in self._loops
                )

    def _rescheduled(
        self, loop_id: str, now: float | None, expected: ScheduledPrompt | None
    ) -> ScheduledPrompt | None:
        loop = next((item for item in self._loops if item.id == loop_id), None)
        if loop is None:
            return None
        same_schedule = expected is None or (
            loop.next_fire_at == expected.next_fire_at
            and loop.interval_seconds == expected.interval_seconds
            and loop.cron == expected.cron
        )
        if not same_schedule:
            return None
        return loop.model_copy(
            update={
                "next_fire_at": loop.next_fire_after(
                    now if now is not None else time.time()
                )
            },
            deep=True,
        )

    async def persist(self) -> None:
        async with self._lock:
            if self._loaded:
                try:
                    await self._persist_origins(self._stored_origins)
                except ScheduledLoopStoreError as exc:
                    # The loops are saved all the same: one without its
                    # origin sets no request, and the next write retries it.
                    logger.warning(
                        "Kept scheduled loop origins in memory only: %s", exc
                    )
                    self._origins_dirty = True
                else:
                    self._origins_dirty = False
                await self._persist(_StoredLoopsV1(loops=self._loops))
                self._unpersisted_defer_until = None
                if self._loops:
                    self._notify_changed()

    async def _commit(
        self,
        loops: Sequence[ScheduledPrompt],
        origins: Mapping[str, LoopOrigin] | None = None,
        *,
        create_missing: bool = True,
    ) -> None:
        candidate = _StoredLoopsV1(loops=list(loops))
        ids = {loop.id for loop in candidate.loops}
        kept = {
            loop_id: origin
            for loop_id, origin in (
                self._origins if origins is None else origins
            ).items()
            if loop_id in ids
        }
        await self._write(
            candidate,
            kept,
            self._stored_entries(kept, ids),
            create_missing=create_missing,
        )

    async def _write(
        self,
        candidate: _StoredLoopsV1,
        kept: dict[str, LoopOrigin],
        stored: dict[str, JsonValue],
        *,
        create_missing: bool = True,
    ) -> None:
        changed = {
            loop_id
            for loop_id in stored.keys() | self._stored_origins.keys()
            if stored.get(loop_id) != self._stored_origins.get(loop_id)
        }
        write_origins = bool(changed) or self._origins_dirty
        # A new loop's origin goes first: one left behind for a loop that never
        # landed is dropped on the next read. A change to an existing loop's
        # origin goes after its record, so a failed write never marks the
        # agent's prompt as the user's.
        origins_first = not changed & {loop.id for loop in self._loops}
        if write_origins and origins_first:
            await self._persist_origins(stored)
        await self._persist(candidate, create_missing=create_missing)
        self._loops = candidate.loops
        self._loaded = True
        self._unpersisted_defer_until = None
        try:
            if write_origins and not origins_first:
                try:
                    await self._persist_origins(stored)
                except ScheduledLoopStoreError as exc:
                    # The loops landed; their previous origins stay, which never
                    # authorizes more than before.
                    logger.warning("Kept the previous scheduled loop origins: %s", exc)
                    ids = {loop.id for loop in candidate.loops}
                    self._origins = {
                        loop_id: origin
                        for loop_id, origin in self._origins.items()
                        if loop_id in ids
                    }
                    self._stored_origins = {
                        loop_id: entry
                        for loop_id, entry in self._stored_origins.items()
                        if loop_id in ids
                    }
                    self._origins_dirty = True
                    return
            self._origins_dirty = False
            self._origins = kept
            self._stored_origins = stored
        finally:
            self._notify_changed()

    def _notify_changed(self) -> None:
        if self._on_changed is not None and self._persistent():
            self._on_changed()

    def _stored_entries(
        self, origins: Mapping[str, LoopOrigin], ids: set[str]
    ) -> dict[str, JsonValue]:
        stored: dict[str, JsonValue] = {}
        for loop_id in ids:
            entry = self._stored_origins.get(loop_id)
            readable = None if entry is None else _readable_origin(entry)
            if loop_id in origins:
                origin = origins[loop_id]
                stored[loop_id] = (
                    entry
                    if entry is not None and readable == origin
                    else origin.model_dump(mode="json", exclude_none=True)
                )
            elif entry is not None and readable is None:
                stored[loop_id] = entry
        return stored

    @staticmethod
    def _prepare_store_file(path: Path) -> None:
        path.parent.mkdir(parents=True, mode=PRIVATE_DIRECTORY_MODE, exist_ok=True)
        # Scheduled loops reference session content, so the store file is
        # created owner-only; an existing file keeps its current mode.
        path.touch(mode=0o600, exist_ok=True)

    async def _persist_origins(self, origins: Mapping[str, JsonValue]) -> None:
        if not self._persistent():
            return
        path = self._origins_path
        try:
            if not origins and not await asyncio.to_thread(path.exists):
                return
            if origins:
                await asyncio.to_thread(self._prepare_store_file, path)
            stored = _StoredOriginsV1(origins=dict(origins))
            payload = stored.model_dump_json(indent=2) + "\n"
            async with file_write_lock(path):
                await atomic_replace(path, payload)
        except Exception as exc:
            raise ScheduledLoopStoreError(
                f"Failed to persist scheduled loop origins at {path}: {exc}"
            ) from exc

    async def _persist(
        self, stored: _StoredLoopsV1, *, create_missing: bool = True
    ) -> None:
        if not self._persistent():
            return
        try:
            # A removal must not recreate a session directory deleted concurrently.
            if create_missing:
                await asyncio.to_thread(self._prepare_store_file, self._path)
            payload = stored.model_dump_json(indent=2, exclude_none=True) + "\n"
            async with file_write_lock(self._path):
                if not create_missing and not self._path.exists():
                    return
                try:
                    await atomic_replace(self._path, payload)
                except FileNotFoundError:
                    if create_missing or self._path.parent.exists():
                        raise
        except Exception as exc:
            raise ScheduledLoopStoreError(
                f"Failed to persist scheduled loops at {self._path}: {exc}"
            ) from exc
