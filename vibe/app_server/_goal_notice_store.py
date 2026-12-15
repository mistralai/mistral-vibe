"""The goal's transcript notices, kept by the app server beside the session.

The runtime keeps the conversation; the notices that show where the goal changed
or worked are Vibe's own, so they live in ``goal-notices.json`` and join the
history the app server returns. Each notice is placed against the entries of
the turn it names: a continuation's notice heads its turn's output, a stop
follows its turn, and a notice without a turn goes where its time puts it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence, Set
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from vibe.app_server._goal_notices import (
    GOAL_CONTINUATION_ID_PREFIX,
    MODEL_GOAL_SET_ID_PREFIX,
)
from vibe.app_server.models import (
    GoalNoticeDetail,
    HookNoticeDetail,
    HookScope,
    PublicEffectEntry,
    PublicEntryGenerationStatus,
    PublicHistoryEntry,
    PublicMessageEntry,
    PublicNoticeEntry,
)
from vibe.utils.io import atomic_replace, file_write_lock, read_safe, read_safe_async
from vibe.utils.platform import PRIVATE_DIRECTORY_MODE

__all__ = [
    "GOAL_NOTICES_FILENAME",
    "MAX_GOAL_NOTICES",
    "GoalNoticeStore",
    "goal_notice_entry",
    "kept_after_rewind",
    "read_stored_goal_notices",
    "with_goal_notices",
    "with_goal_starts",
]

GOAL_NOTICES_FILENAME = "goal-notices.json"
# Enough for any real goal history; the oldest go first past it.
MAX_GOAL_NOTICES = 2000
# Left out of the file: a released app server (3.1.x) forbids unknown fields in
# a notice's detail and would drop every saved notice. A notice read back
# without ``turn_id`` is placed by its time, as one the model set always was
# before; ``starts_goal`` is worked out again from the notices' ids.
_NOT_SAVED = {"notices": {"__all__": {"detail": {"turn_id", "starts_goal"}}}}


class _StoredNoticesV1(BaseModel):
    model_config = ConfigDict(extra="ignore")

    format: Literal["vibe.goal-notices/v1"] = "vibe.goal-notices/v1"
    notices: list[PublicNoticeEntry] = Field(default_factory=list)


def read_stored_goal_notices(session_dir: Path) -> tuple[PublicNoticeEntry, ...]:
    """Best-effort read for a session no adapter has open."""
    path = session_dir / GOAL_NOTICES_FILENAME
    try:
        if not path.exists():
            return ()
        raw = read_safe(path, raise_on_error=True).text
        return tuple(
            with_goal_starts(_StoredNoticesV1.model_validate_json(raw).notices)
        )
    except Exception:
        return ()


class GoalNoticeStore:
    """The notices of one session, in the order they were recorded."""

    def __init__(self, path: Path, *, persistent: Callable[[], bool]) -> None:
        self._path = path
        self._persistent = persistent
        self._notices: list[PublicNoticeEntry] = []
        self._lock = asyncio.Lock()

    @property
    def notices(self) -> tuple[PublicNoticeEntry, ...]:
        return tuple(self._notices)

    async def restore(self) -> None:
        """Load the saved notices; an unreadable file only loses the notices."""
        if not self._path.exists():
            return
        try:
            raw = (await read_safe_async(self._path, raise_on_error=True)).text
            stored = _StoredNoticesV1.model_validate_json(raw)
        except Exception:
            return
        async with self._lock:
            self._notices = with_goal_starts(stored.notices)

    async def append(self, notice: PublicNoticeEntry) -> PublicNoticeEntry:
        """Record ``notice``; it comes back as kept, marked if it starts a goal."""
        async with self._lock:
            self._notices = with_goal_starts([*self._notices, notice])[
                -MAX_GOAL_NOTICES:
            ]
            await self._persist()
            return self._notices[-1]

    async def keep_before(
        self, created_at: int, *, kept_turns: Set[str], removed_turns: Set[str]
    ) -> None:
        """Drop the notices of the turns a rewind removed.

        A notice of a turn the history keeps stays even when it was recorded
        later: a queued turn can start before the stop of the turn ahead of it
        is recorded. Any other notice stays only if it predates the rewind.
        """
        async with self._lock:
            kept = [
                n
                for n in self._notices
                if kept_after_rewind(
                    n.turn_id,
                    n.created_at,
                    created_at,
                    kept_turns=kept_turns,
                    removed_turns=removed_turns,
                    before=True,
                )
            ]
            if kept != self._notices:
                self._notices = kept
                await self._persist()

    async def keep_from(
        self, created_at: int, *, kept_turns: Set[str], removed_turns: Set[str]
    ) -> None:
        """Drop the notices of the turns a summary up to a message replaced.

        The mirror of :meth:`keep_before`: a notice of a kept turn stays, any
        other notice stays only if it was recorded from the message on.
        """
        async with self._lock:
            kept = [
                n
                for n in self._notices
                if kept_after_rewind(
                    n.turn_id,
                    n.created_at,
                    created_at,
                    kept_turns=kept_turns,
                    removed_turns=removed_turns,
                    before=False,
                )
            ]
            if kept != self._notices:
                self._notices = kept
                await self._persist()

    async def persist(self) -> None:
        async with self._lock:
            await self._persist()

    async def _persist(self) -> None:
        if not self._persistent():
            return
        if not self._notices:
            await asyncio.to_thread(self._path.unlink, missing_ok=True)
            return
        self._path.parent.mkdir(
            parents=True, mode=PRIVATE_DIRECTORY_MODE, exist_ok=True
        )
        # The notices quote the objective, which is session content.
        self._path.touch(mode=0o600, exist_ok=True)
        payload = _StoredNoticesV1(notices=self._notices).model_dump_json(
            by_alias=True, exclude_none=True, exclude=_NOT_SAVED
        )
        async with file_write_lock(self._path):
            await atomic_replace(self._path, payload + "\n")


def kept_after_rewind(
    turn_id: str | None,
    created_at: int,
    cut_at: int,
    *,
    kept_turns: Set[str],
    removed_turns: Set[str],
    before: bool,
) -> bool:
    """Whether a row the app server keeps stays after a rewind that cuts at
    ``cut_at``: ``before`` keeps what precedes the cut (an in-place rewind),
    else what follows it (a summary up to a message). A row of a kept turn
    stays and one of a removed turn goes, whenever it was recorded.
    """
    if turn_id in kept_turns:
        return True
    if turn_id in removed_turns:
        return False
    return created_at < cut_at if before else created_at >= cut_at


def with_goal_starts(notices: Sequence[PublicNoticeEntry]) -> list[PublicNoticeEntry]:
    """``notices`` with each goal's first ``continued`` marked ``starts_goal``.

    Only one recorded under its turn's hidden message id, of a goal the user
    set: a rewind cuts there. A goal the model created is undone by a rewind
    to the user's message that asked for it.
    """
    seen: set[str] = set()
    user_set: set[str] = set()
    marked: list[PublicNoticeEntry] = []
    for notice in notices:
        detail = notice.detail
        if not isinstance(detail, GoalNoticeDetail):
            marked.append(notice)
            continue
        if detail.event == "set" and not notice.id.startswith(MODEL_GOAL_SET_ID_PREFIX):
            user_set.add(detail.goal_id)
        if detail.event == "continued" and detail.goal_id not in seen:
            seen.add(detail.goal_id)
            if (
                notice.id.startswith(GOAL_CONTINUATION_ID_PREFIX)
                and detail.goal_id in user_set
            ):
                notice = notice.model_copy(
                    update={"detail": detail.model_copy(update={"starts_goal": True})}
                )
        marked.append(notice)
    return marked


def goal_notice_entry(
    *,
    notice_id: str,
    session_id: str,
    turn_id: str | None,
    created_at: int,
    level: Literal["info", "warning", "error"],
    message: str,
    detail: GoalNoticeDetail,
) -> PublicNoticeEntry:
    return PublicNoticeEntry(
        id=notice_id,
        session_id=session_id,
        turn_id=turn_id,
        created_at=created_at,
        updated_at=created_at,
        generation_status=PublicEntryGenerationStatus.COMPLETED,
        level=level,
        message=message,
        detail=detail,
    )


def with_goal_notices(
    history: Sequence[PublicHistoryEntry],
    notices: Sequence[PublicNoticeEntry | PublicEffectEntry | PublicMessageEntry],
    *,
    complete: bool,
    before_at: int | None = None,
) -> list[PublicHistoryEntry]:
    """``history`` with the goal notices that fall within it, in place.

    A page of older history that ends before newer entries (``before_at`` is
    when the first of them was created) takes no notice without a turn made at
    or after that time, which the pages after it show.

    The rows the app server keeps for a target Session (``HostEffectRows``)
    are placed the same way: an effect of a turn heads its output, as the
    local runtime records the worktree a Session started in, and a row
    without a turn, such as a context message, goes where its time puts it.

    A window that does not start at the session's first entry takes only the
    notices of the turns it shows, and the notices without a turn recorded
    since its first entry. A notice that spans a page edge can show on two
    pages, which clients keep once by ID. Its first entry stays
    a history entry: it is the cursor to the older page, which shows any
    notice that belongs above it.
    """
    entries = list(history)
    if not notices:
        return entries
    if not entries:
        # Goal notices and host effect rows come as two lists: time orders them.
        return sorted(notices, key=lambda notice: notice.created_at) if complete else []
    floor = entries[0].created_at
    known = {entry.id for entry in entries}
    shown_turns = {entry.turn_id for entry in entries if entry.turn_id is not None}
    for notice in notices:
        if notice.id in known or _after_the_page(notice, before_at):
            continue
        if not complete and not _in_window(notice, floor, shown_turns):
            continue
        at = _position(entries, notice)
        if at == 0 and not complete:
            continue
        entries.insert(at, notice)
    return entries


def _after_the_page(
    notice: PublicNoticeEntry | PublicEffectEntry | PublicMessageEntry,
    before_at: int | None,
) -> bool:
    """Whether a notice without a turn, placed by its time, was made at or
    after ``before_at``. A notice of a turn follows that turn, which may be made
    before a newer page begins and the notice after it.
    """
    return (
        before_at is not None
        and notice.turn_id is None
        and notice.created_at >= before_at
    )


def _in_window(
    notice: PublicNoticeEntry | PublicEffectEntry | PublicMessageEntry,
    floor: int,
    shown_turns: Set[str],
) -> bool:
    if notice.turn_id is not None and notice.turn_id in shown_turns:
        return True
    # The continuation that starts a goal makes the goal a rewind target. When
    # it published nothing, no window shows its turn: its time places it.
    starts_goal = (
        isinstance(notice, PublicNoticeEntry)
        and isinstance(notice.detail, GoalNoticeDetail)
        and notice.detail.starts_goal
    )
    if notice.turn_id is not None and not starts_goal:
        return False
    return notice.created_at >= floor


def _position(
    entries: list[PublicHistoryEntry],
    notice: PublicNoticeEntry | PublicEffectEntry | PublicMessageEntry,
) -> int:
    turn = notice.turn_id
    event = (
        notice.detail.event
        if isinstance(notice, PublicNoticeEntry)
        and isinstance(notice.detail, GoalNoticeDetail)
        else ""
    )
    if turn is not None:
        in_turn = [i for i, entry in enumerate(entries) if entry.turn_id == turn]
        if in_turn and (event == "continued" or isinstance(notice, PublicEffectEntry)):
            output = [i for i in in_turn if not _opens_turn(entries[i])]
            return output[0] if output else in_turn[-1] + 1
        if in_turn:
            return in_turn[-1] + 1
    return next(
        (i for i, entry in enumerate(entries) if entry.created_at > notice.created_at),
        len(entries),
    )


def _opens_turn(entry: PublicHistoryEntry) -> bool:
    """The turn's user message, or a line of the pre_agent hooks that ran before it."""
    if isinstance(entry, PublicMessageEntry):
        return entry.role == "user"
    return (
        isinstance(entry, PublicNoticeEntry)
        and isinstance(entry.detail, HookNoticeDetail)
        and entry.detail.scope == HookScope.PRE_AGENT
    )
