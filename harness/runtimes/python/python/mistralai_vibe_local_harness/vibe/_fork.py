"""History selection and immutable data captured for a session fork."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import cast

from pydantic import JsonValue

from mistralai_vibe_local_harness.vibe._errors import HarnessForkEntryNotFoundError
from mistralai_vibe_local_harness.vibe._projection import content_is_injected
from mistralai_vibe_local_harness.vibe._storage import (
    InteropHistoryMessageV1,
    InteropUserMessageV1,
    ManagedProcessV1,
    PluginLockV1,
    SessionMetadataV1,
    UnifiedInteropSourceV1,
    checkpoint_messages,
)

_IMPORTED_ENTRY_ID_PREFIX = "imported-"


@dataclass(frozen=True, slots=True)
class SessionForkSnapshot:
    """Completed history and inherited Runtime state needed to create a fork."""

    source: UnifiedInteropSourceV1
    history: tuple[InteropHistoryMessageV1, ...]
    session_metadata: SessionMetadataV1
    plugin_lock: PluginLockV1


def history_for_fork(
    history: list[InteropHistoryMessageV1],
    entry_id: str | None,
    *,
    include_entry: bool,
    public_entries: Sequence[Mapping[str, object]] = (),
    checkpoint: Mapping[str, JsonValue] | None = None,
) -> list[InteropHistoryMessageV1]:
    if entry_id is None:
        return list(history)

    try:
        anchor = history_user_anchor(history, entry_id)
    except ValueError as exc:
        discarded = discarded_user_anchor(history, entry_id, public_entries)
        if discarded is None:
            raise HarnessForkEntryNotFoundError(entry_id) from exc
        # A discarded message has no answer: keeping it keeps nothing more.
        return list(history[:discarded])
    if not include_entry:
        return list(history[: injected_turn_start(checkpoint, history, anchor)])

    end = next(
        (
            index
            for index, message in enumerate(history[anchor + 1 :], start=anchor + 1)
            if message.role == "user"
        ),
        len(history),
    )
    return list(history[:end])


def active_turn_start(checkpoint: dict[str, JsonValue]) -> int | None:
    """Where the active Turn's start message sits in the checkpoint's context.

    The Core puts a Turn's start message, after the context delivered with it, in
    a new Turn group. ``None`` when an in-Turn compaction merged it into the
    summary group.
    """
    messages = [
        cast(dict[str, JsonValue], item)
        for item in checkpoint_messages(checkpoint)
        if isinstance(item, dict)
    ]
    turn = checkpoint.get("turn")
    phase = turn.get("phase") if isinstance(turn, dict) else None
    pending = phase.get("pending") if isinstance(phase, dict) else None
    if isinstance(pending, dict) and pending.get("hook") == "pre_agent_turn":
        # The start message waits for its pre_agent hooks outside the context.
        return len(messages)
    indexes = [item.get("turn_index") for item in messages]
    latest = next((index for index in reversed(indexes) if index is not None), None)
    compactions = checkpoint.get("compaction_count")
    if latest is None or (latest == 0 and compactions != 0):
        return None
    group_start = next(
        (
            position + 1
            for position in range(len(indexes) - 1, -1, -1)
            if indexes[position] is not None and indexes[position] != latest
        ),
        0,
    )
    return next(
        (
            position
            for position in range(group_start, len(messages))
            if messages[position].get("source") == "history"
            and _is_turn_message(messages[position].get("message"))
        ),
        None,
    )


def _is_turn_message(message: JsonValue) -> bool:
    return (
        isinstance(message, dict)
        and message.get("role") == "user"
        and not message.get("context")
    )


def history_user_anchor(
    history: Sequence[InteropHistoryMessageV1], entry_id: str
) -> int:
    anchor = next(
        (
            index
            for index, message in enumerate(history)
            if message.role == "user"
            and any(
                part.meta is not None
                and part.meta.get("vibe_client_message_id") == entry_id
                for part in message.content
            )
        ),
        None,
    )
    if anchor is None:
        anchor = _imported_history_anchor(history, entry_id)
    if anchor is None:
        raise ValueError(f"Cannot find user entry: {entry_id}")
    return anchor


def discarded_user_anchor(
    history: Sequence[InteropHistoryMessageV1],
    entry_id: str,
    public_entries: Sequence[Mapping[str, object]],
) -> int | None:
    """Where a user message no model call read would sit in ``history``.

    The message is published, marked discarded: a pre_agent hook skipped its
    Turn, or the Turn was interrupted or failed before the hook passed it on.
    The Core history holds no trace of it. It sits right before the next user
    message the Core kept, or at the end when none follows. ``None`` for any
    other entry, and when a user message the Core keeps without its id (a loop
    prompt) lies between: the cut cannot be placed before it, and the Core
    would keep a turn the user no longer sees.
    """
    public_index = next(
        (
            index
            for index, entry in enumerate(public_entries)
            if entry.get("id") == entry_id and _is_user_entry(entry)
        ),
        None,
    )
    if public_index is None or not _is_discarded(public_entries[public_index]):
        return None
    for entry in public_entries[public_index + 1 :]:
        if not _is_user_entry(entry):
            continue
        if _is_discarded(entry):
            continue
        later_id = entry.get("id")
        if not isinstance(later_id, str):
            return None
        try:
            return history_user_anchor(history, later_id)
        except ValueError:
            return None
    return len(history)


def injected_turn_public_anchor(
    history: Sequence[InteropHistoryMessageV1],
    anchor: int,
    public_entries: Sequence[Mapping[str, object]],
    turn_id: str,
    before_entry_id: str | None = None,
) -> int | None:
    """Where the host-injected Turn ``turn_id`` opened by ``history[anchor]`` starts.

    Such a Turn has no user entry in public history: its first entry starts it.
    A Turn that published nothing leaves no trace there: the Host that started
    it names the public entry that followed it, ``before_entry_id``. Without
    one, nothing public followed it, so it can only be cut when no later message
    from the user follows it in ``history``: the public cut is then the end.
    Later host-injected Turns that published nothing do not stop the cut.
    ``None`` when ``history[anchor]`` is not host-injected, or the cut cannot be
    placed.
    """
    message = history[anchor]
    if not isinstance(message, InteropUserMessageV1) or not content_is_injected(
        message.content
    ):
        return None
    cut = injected_turn_public_cut(public_entries, turn_id, before_entry_id)
    if (
        cut == len(public_entries)
        and before_entry_id is None
        and any(
            isinstance(later, InteropUserMessageV1)
            and not content_is_injected(later.content)
            for later in history[anchor + 1 :]
        )
    ):
        # Nothing names where a Turn that published nothing ended.
        return None
    return cut


def injected_turn_public_cut(
    public_entries: Sequence[Mapping[str, object]],
    turn_id: str,
    before_entry_id: str | None,
) -> int | None:
    """Where the host-injected Turn ``turn_id`` starts in public history.

    Its first entry, or, when it published none, the entry ``before_entry_id``
    the Host names after it, or the end without one. ``None`` when public
    history does not hold ``before_entry_id``.
    """
    first = next(
        (
            index
            for index, entry in enumerate(public_entries)
            if entry.get("turnId") == turn_id
        ),
        None,
    )
    if first is not None:
        return first
    if before_entry_id is None:
        return len(public_entries)
    return next(
        (
            index
            for index, entry in enumerate(public_entries)
            if entry.get("id") == before_entry_id
        ),
        None,
    )


def injected_turn_start(
    checkpoint: Mapping[str, JsonValue] | None,
    history: Sequence[InteropHistoryMessageV1],
    anchor: int,
) -> int:
    """Where the host-injected Turn opened by ``history[anchor]`` starts.

    The Core puts the context delivered with a Turn before its start message,
    in the same Turn group: a cut at the message alone would keep that context,
    which belongs to the Turn. ``anchor`` for any other message, or without the
    checkpoint ``history`` was read from.
    """
    message = history[anchor]
    if (
        checkpoint is None
        or not isinstance(message, InteropUserMessageV1)
        or not content_is_injected(message.content)
    ):
        return anchor
    groups = [
        cast(dict[str, JsonValue], item).get("turn_index")
        if isinstance(item, dict)
        else None
        for item in checkpoint_messages(dict(checkpoint))
    ]
    group = groups[anchor] if anchor < len(groups) else None
    if group is None:
        return anchor
    start = anchor
    while start > 0 and groups[start - 1] == group:
        start -= 1
    return start


def turn_public_start(
    public_entries: Sequence[Mapping[str, object]], anchor: int
) -> int:
    """Where the Turn opened by the user message at ``anchor`` starts in public history.

    A Turn starts when its pre_agent hooks are requested, so its user message
    comes first and the hook notices follow it, naming the message's Turn: a cut
    at the message removes them. Sessions recorded by earlier releases put a
    Turn's pre_agent notices right before its message instead: the cut takes
    those too, and stops at any other entry. Notices that name another Turn
    belong to it. Older sessions recorded notices that name no Turn: those are
    taken by position, the pre_agent notices directly before the message when
    the history has the earlier order there, unless the Turn's own named notices
    came first, as they belong to an earlier Turn then. A cut at the end opens
    no Turn there, and stays where it is.
    """
    # TODO: remove the walk back once sessions recorded with pre_agent notices
    # before their user message are no longer rewound.
    if anchor == len(public_entries):
        return anchor
    turn = public_entries[anchor].get("turnId")
    start = anchor
    named = False
    while start > 0:
        notice_turn = _pre_agent_notice_turn(public_entries[start - 1])
        if notice_turn is _NOT_PRE_AGENT:
            break
        if notice_turn is None:
            if named:
                break
        elif notice_turn != turn:
            break
        else:
            named = True
        start -= 1
    if (
        start < anchor
        and not named
        and not _notices_lead_their_message(public_entries, start)
    ):
        return anchor
    return start


def _notices_start(entries: Sequence[Mapping[str, object]], end: int) -> int:
    """The start of the pre_agent notices directly before ``end``."""
    start = end
    while start > 0 and _is_pre_agent_notice(entries[start - 1]):
        start -= 1
    return start


def _notices_lead_their_message(
    entries: Sequence[Mapping[str, object]], start: int
) -> bool:
    """Whether the pre_agent notices at ``start`` belong to the message after them.

    Messages and notice runs that alternate share one order. Walking back, a user
    message with no notices before it has its notices after it; notices with no
    user message before them belong to the message after them.
    """
    while start > 0 and _is_user_entry(entries[start - 1]):
        message = start - 1
        start = _notices_start(entries, message)
        if start == message:
            return False
    return True


def public_fork_cut(
    public_entries: Sequence[Mapping[str, object]],
    entry_id: str | None,
    *,
    include_entry: bool,
    turn_id: str | None = None,
    before_entry_id: str | None = None,
) -> int:
    """Where a fork at ``entry_id`` cuts public history; the fork keeps what precedes it.

    With ``turn_id``, ``entry_id`` names the host-injected message that opened
    that Turn, cut before as ``injected_turn_public_cut`` places it, whatever
    ``include_entry`` says. Without an entry, or for an entry public history no
    longer holds, nothing is cut.
    """
    end = len(public_entries)
    if entry_id is None:
        return end
    if turn_id is not None:
        cut = injected_turn_public_cut(public_entries, turn_id, before_entry_id)
        return end if cut is None else turn_public_start(public_entries, cut)
    anchor = next(
        (
            index
            for index, entry in enumerate(public_entries)
            if entry.get("id") == entry_id and _is_user_entry(entry)
        ),
        None,
    )
    if anchor is None:
        return end
    if include_entry:
        anchor = next(
            (
                index
                for index in range(anchor + 1, end)
                if _is_user_entry(public_entries[index])
            ),
            end,
        )
        if anchor == end:
            return end
    return turn_public_start(public_entries, anchor)


def holds_user_entry(
    public_entries: Sequence[Mapping[str, object]], entry_id: str
) -> bool:
    """Whether public history holds a user message with the id ``entry_id``."""
    return any(
        entry.get("id") == entry_id and _is_user_entry(entry)
        for entry in public_entries
    )


def processes_started_before(
    processes: Sequence[ManagedProcessV1],
    public_entries: Sequence[Mapping[str, object]],
    cut: int,
) -> list[ManagedProcessV1]:
    """The processes whose start lies in the public history before ``cut``.

    Each process start is a ``process.start`` effect entry. A process whose
    start entry sits only at or after the cut was started by a dropped Turn.
    Any other process counts as started before the cut, including one whose
    start entry public history no longer holds.
    """
    kept, dropped = public_entries[:cut], public_entries[cut:]
    return [
        process
        for process in processes
        if _holds_start_of(kept, process) or not _holds_start_of(dropped, process)
    ]


def _holds_start_of(
    entries: Sequence[Mapping[str, object]], process: ManagedProcessV1
) -> bool:
    # A tool Action's effect entry is ``effect-{action_id}``, suffixed with
    # ``-{n}`` when an earlier run already took that ID: a provider may reuse a
    # call ID, so the entry must also name this process's own start call.
    own = f"effect-{process.start_action_id}"
    return any(
        entry.get("type") == "effect"
        and entry.get("title") == "process.start"
        and entry.get("toolCallId") == process.start_call_id
        and isinstance(entry_id := entry.get("id"), str)
        and (entry_id == own or entry_id.startswith(f"{own}-"))
        for entry in entries
    )


_NOT_PRE_AGENT = object()


def _pre_agent_notice_turn(entry: Mapping[str, object]) -> object:
    """The Turn a pre_agent hook notice names, ``None`` for none, or ``_NOT_PRE_AGENT``."""
    detail = entry.get("detail")
    if not (
        entry.get("type") == "notice"
        and isinstance(detail, Mapping)
        and cast(Mapping[str, object], detail).get("scope") == "pre_agent"
    ):
        return _NOT_PRE_AGENT
    return entry.get("turnId")


def _is_pre_agent_notice(entry: Mapping[str, object]) -> bool:
    return _pre_agent_notice_turn(entry) is not _NOT_PRE_AGENT


def _is_discarded(entry: Mapping[str, object]) -> bool:
    """Whether ``entry`` is marked discarded, whatever the cause."""
    outcome = entry.get("outcome")
    return isinstance(outcome, Mapping) and outcome.get("type") == "discarded"


def _is_user_entry(entry: Mapping[str, object]) -> bool:
    return entry.get("type") == "message" and entry.get("role") == "user"


def _imported_history_anchor(
    history: Sequence[InteropHistoryMessageV1], entry_id: str
) -> int | None:
    """Resolve an id minted for imported history back to its history position.

    Imported history is fed to Core without its Runtime metadata, so the client
    message ids the lookup above wants do not survive the import: `_public_state`
    numbers those entries by position instead. Reading that numbering backwards
    is what lets a forked session be rewound onto a turn it inherited rather
    than one it recorded itself.
    """
    suffix = entry_id.removeprefix(_IMPORTED_ENTRY_ID_PREFIX)
    if suffix == entry_id or not suffix.isdigit():
        return None
    index = int(suffix) - 1
    if not 0 <= index < len(history) or imported_entry_id(index) != entry_id:
        return None
    return index if history[index].role == "user" else None


def imported_entry_id(index: int) -> str:
    return f"{_IMPORTED_ENTRY_ID_PREFIX}{index + 1}"


__all__ = [
    "SessionForkSnapshot",
    "active_turn_start",
    "discarded_user_anchor",
    "history_for_fork",
    "history_user_anchor",
    "imported_entry_id",
    "turn_public_start",
]
