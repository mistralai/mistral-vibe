# ruff: noqa: I002 -- new modules here do without postponed annotations.
"""Read Session API state from the Runtime's public session state.

The Runtime keeps one public session state: a combined history of raw JSON
entries and the latest Turn only. The Session API needs fixed integer history
positions, a separate call and result entry for each tool, and the outcome of
every Turn. This module builds those views from the public state.

Two pieces of memory carry what one state cannot tell:

- ``HistoryIndex`` gives each entry a position the first time it is seen and
  never moves it.
- ``TurnLedger`` keeps each Turn's outcome once it is seen, because the public
  state replaces the latest Turn when the next one starts.

``SessionApiView`` saves and restores both as ``SessionApiFactsV1``.
``_session_api_entries`` converts each public entry.
"""

from bisect import bisect_left
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from itertools import compress, count, islice
from operator import is_not
from typing import Any, cast

from pydantic import JsonValue

from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    ApprovalCallback,
    BackgroundProcess,
    CancelledTermination,
    CompletedTermination,
    FailedTermination,
    HistoryEntry,
    Page,
    PageRequest,
    ProtocolError,
    RetryState,
    Session,
    SessionCallback,
    SessionState,
    SessionTokenUsage,
    Termination,
    TurnState,
)
from mistralai_vibe_local_harness.session_protocol import (
    BlockedSessionStatus,
    CompletedPublicTurn,
    FailedPublicTurn,
    InProgressPublicTurn,
    InterruptedPublicTurn,
    JsonObject,
    PublicSessionState,
    PublicTurn,
    RunningSessionStatus,
)
from mistralai_vibe_local_harness.vibe._completion_budget import budget_limit_cause
from mistralai_vibe_local_harness.vibe._history import (
    HistoryEntries,
    StoredHistoryChunk,
    history_scan_backward,
    history_skeletons,
)
from mistralai_vibe_local_harness.vibe._session_api_entries import (
    ENTRY_BUILDERS,
    TOOL_CALL_SUFFIX,
    TOOL_RESULT_SUFFIX,
    convert_history_entry,
    history_position_ids,
    model_tool_call_id,
    optional_str,
    skeleton_position_ids,
)
from mistralai_vibe_local_harness.vibe._storage import SessionApiFactsV1
from mistralai_vibe_local_harness.vibe._summary_checkpoint import (
    SUMMARY_CHECKPOINT_KIND,
    summary_checkpoint_details,
)

_PAGE_CURSOR_PREFIX = "index:"


def unchanged_prefix(before: Sequence[object], after: Sequence[object]) -> int:
    """How many leading items of ``after`` are the very objects ``before`` has there.

    The Runtime replaces a history entry instead of changing it, so a step that
    read ``before`` can skip that prefix of ``after``. The comparison runs in C
    and never calls ``__eq__``: on a long Session, an update then costs what it
    changed, not the length of the history.
    """
    return next(
        compress(count(), map(is_not, before, after)), min(len(before), len(after))
    )


def unchanged_history_prefix(
    before: Sequence[JsonObject], after: Sequence[JsonObject]
) -> int:
    """``unchanged_prefix`` of two histories, reading no stored chunk they share.

    The leading stored chunks both hold are the same entries; past them the
    comparison reads what differs, usually only the tails.
    """
    if not (isinstance(before, HistoryEntries) and isinstance(after, HistoryEntries)):
        return unchanged_prefix(before, after)
    shared = 0
    chunks = 0
    for old, new in zip(before.prefix, after.prefix, strict=False):
        if old.sha256 != new.sha256:
            break
        shared += len(old)
        chunks += 1
    if chunks == len(before.prefix) == len(after.prefix):
        return shared + unchanged_prefix(before.tail, after.tail)
    return shared + unchanged_prefix(before[shared:], after[shared:])


class SessionApiStateError(ValueError):
    """A request named a page cursor or Turn this Session cannot serve."""


@dataclass
class HistoryIndex:
    """Fixed Session API positions for public history entries.

    A position is assigned once, the first time an entry ID is seen, and never
    changes. A tool record reserves its call and result positions together, so
    a result that arrives after later entries keeps the position next to its
    call. An entry that first appears before positioned ones, such as a summary
    replacing the turns before them, takes a position left free by removed
    entries between its neighbours when there is one. Such a reuse only follows
    a cut that removed those entries, after which a reader reads the history
    again rather than continuing from the positions it had read.
    """

    positions: dict[str, int] = field(default_factory=dict)
    next_index: int = 0

    def position(self, entry_id: str) -> int:
        existing = self.positions.get(entry_id)
        if existing is not None:
            return existing
        assigned = self.next_index
        self.positions[entry_id] = assigned
        self.next_index += 1
        return assigned

    def place_between(
        self, entry_ids: Sequence[str], after: int, before: int, taken: set[int]
    ) -> None:
        """Position ``entry_ids`` in order between positions ``after`` and ``before``.

        Uses the free positions closest to ``before``; positions at the end
        when there are not enough.
        """
        free = [index for index in range(before - 1, after, -1) if index not in taken]
        if len(free) < len(entry_ids):
            for entry_id in entry_ids:
                self.position(entry_id)
            return
        for entry_id, index in zip(
            entry_ids, reversed(free[: len(entry_ids)]), strict=True
        ):
            self.positions[entry_id] = index

    def reserve_tool(self, entry_id: str) -> tuple[int, int]:
        call_id = entry_id + TOOL_CALL_SUFFIX
        result_id = entry_id + TOOL_RESULT_SUFFIX
        if call_id not in self.positions:
            self.position(call_id)
            self.position(result_id)
        return self.positions[call_id], self.positions[result_id]


@dataclass
class TurnRecord:
    """What the Session API reports for one Turn."""

    turn_id: str
    started_at: int | None
    completed_at: int | None
    termination: Termination | None

    def to_json(self) -> JsonObject:
        return {
            "startedAt": self.started_at,
            "completedAt": self.completed_at,
            "termination": (
                cast(JsonValue, self.termination.model_dump(mode="json", by_alias=True))
                if self.termination is not None
                else None
            ),
        }


@dataclass
class TurnLedger:
    """Outcomes of every Turn seen, kept after the latest Turn moves on."""

    records: dict[str, TurnRecord] = field(default_factory=dict)
    # The saved form of each ended Turn. An outcome never changes once
    # recorded, so it is converted once rather than on every save.
    _ended_json: dict[str, JsonObject] = field(default_factory=dict)

    def observe(self, turn: PublicTurn | None) -> bool:
        """Record the latest Turn; True when that added a saved outcome.

        An ended Turn never goes back to running.
        """
        if turn is None:
            return False
        known = self.records.get(turn.id)
        if known is not None and known.termination is not None:
            return False
        record = _turn_record(turn)
        self._record(record)
        return record.termination is not None

    def _record(self, record: TurnRecord) -> None:
        self.records[record.turn_id] = record
        if record.termination is not None:
            self._ended_json[record.turn_id] = record.to_json()

    def to_json(self) -> dict[str, JsonObject]:
        return dict(self._ended_json)

    def ended(self) -> Mapping[str, JsonObject]:
        """The saved form of each ended Turn, in the order they ended; read only."""
        return self._ended_json

    @classmethod
    def from_json(cls, value: Mapping[str, JsonObject]) -> "TurnLedger":
        ledger = cls()
        for turn_id, raw in value.items():
            termination = _termination_from_json(raw.get("termination"))
            if termination is None:
                continue
            ledger._record(
                TurnRecord(
                    turn_id=turn_id,
                    started_at=_optional_int(raw.get("startedAt")),
                    completed_at=_optional_int(raw.get("completedAt")),
                    termination=termination,
                )
            )
        return ledger


@dataclass(frozen=True, slots=True)
class StoredApiEntry:
    """A Session API entry of a stored history prefix, known from its skeleton.

    It carries what Turn states and paging read; ``SessionApiView.resolved``
    reads the public entry from ``chunk`` at ``offset`` when the entry itself
    is needed.
    """

    id: str
    index: int
    turn_id: str | None
    created_at: int
    updated_at: int
    chunk: StoredHistoryChunk
    offset: int


type HistoryRow = HistoryEntry | StoredApiEntry
"""One Session API history entry, converted or still on disk."""


@dataclass
class TurnIndex:
    """Session API history entries grouped by Turn, as ``turn_states`` reads them.

    Built from a whole history in position order, or kept up to date one
    public entry at a time with ``replace``.
    """

    _turns: dict[str, dict[str, HistoryRow]] = field(default_factory=dict)
    _turn_of: dict[str, str] = field(default_factory=dict)

    @classmethod
    def of(cls, entries: Iterable[HistoryRow]) -> "TurnIndex":
        """The index of ``entries``, which are in position order."""
        index = cls()
        for entry in entries:
            index._add(entry)
        return index

    def replace(self, entry_id: str, entries: Sequence[HistoryEntry]) -> set[str]:
        """Index ``entries``, the Session API form of public entry ``entry_id``.

        Returns the Turns whose entries changed, before and after.
        """
        changed: set[str] = set()
        kept = {entry.id for entry in entries}
        for api_id in (
            entry_id,
            entry_id + TOOL_CALL_SUFFIX,
            entry_id + TOOL_RESULT_SUFFIX,
        ):
            if api_id not in kept:
                changed.update(self._remove(api_id))
        for entry in entries:
            changed.update(self._remove(entry.id))
            changed.update(self._add(entry))
        return changed

    def has(self, turn_id: str) -> bool:
        return turn_id in self._turns

    def turn_ids(self) -> list[str]:
        """Every Turn, in the order of its first entry, for an index built by ``of``."""
        return list(self._turns)

    def first_index(self, turn_id: str) -> int:
        return min(entry.index for entry in self._turns[turn_id].values())

    def entry_ids(self, turn_id: str) -> list[str]:
        entries = self._turns.get(turn_id, {})
        return [entry.id for entry in sorted(entries.values(), key=_position)]

    def first_created(self, turn_id: str) -> int | None:
        entries = self._turns.get(turn_id)
        if not entries:
            return None
        return min(entry.created_at for entry in entries.values())

    def last_updated(self, turn_id: str) -> int | None:
        entries = self._turns.get(turn_id)
        if not entries:
            return None
        return max(entry.updated_at for entry in entries.values())

    def _add(self, entry: HistoryRow) -> tuple[str, ...]:
        turn_id = entry.turn_id
        if turn_id is None:
            return ()
        self._turns.setdefault(turn_id, {})[entry.id] = entry
        self._turn_of[entry.id] = turn_id
        return (turn_id,)

    def _remove(self, api_id: str) -> tuple[str, ...]:
        turn_id = self._turn_of.pop(api_id, None)
        if turn_id is None:
            return ()
        entries = self._turns[turn_id]
        del entries[api_id]
        if not entries:
            del self._turns[turn_id]
        return (turn_id,)


def _position(entry: HistoryRow) -> int:
    return entry.index


@dataclass(frozen=True, slots=True)
class _ConvertedEntry:
    """One public entry's Session API form, kept until the entry changes.

    The projector replaces an entry instead of mutating it, so an unchanged
    entry is usually the same object in the next state. A saved position and
    a tool call record never change, so they need no check.
    """

    source: JsonObject
    tool_call: JsonObject | None
    entries: list[HistoryEntry]

    def converts(self, raw: JsonObject, tool_call: JsonObject | None) -> bool:
        return tool_call is self.tool_call and (
            raw is self.source or raw == self.source
        )


@dataclass
class SessionApiView:
    """The memory one Session's Session API view keeps between reads.

    The Runtime saves the view's facts with its projection. ``unsaved_facts``
    returns what was added since the last save, and ``mark_saved`` records that
    a journal write now holds it.
    """

    history_index: HistoryIndex = field(default_factory=HistoryIndex)
    turns: TurnLedger = field(default_factory=TurnLedger)
    message_receipts: dict[str, JsonObject] = field(default_factory=dict)
    agent_config: JsonObject | None = None
    tool_calls: dict[str, JsonObject] = field(default_factory=dict)
    _saved_positions: set[str] = field(default_factory=set)
    _saved_turns: dict[str, JsonObject] = field(default_factory=dict)
    _saved_receipts: set[str] = field(default_factory=set)
    _saved_agent_config: JsonObject | None = None
    _saved_tool_calls: set[str] = field(default_factory=set)
    _converted: dict[str, _ConvertedEntry] = field(default_factory=dict)
    # The history ``observe`` last read: its entries have their positions.
    _observed: Sequence[JsonObject] = ()
    # The stored prefix ``observe`` last positioned, by its chunks' identity.
    _observed_prefix: tuple[StoredHistoryChunk, ...] = ()
    # The rows of the stored prefix ``history_rows`` last read, by its chunks'
    # identity: positions never change, so they hold while the prefix does.
    _stored_rows: tuple[
        tuple[StoredHistoryChunk, ...], list[StoredApiEntry] | None, bool
    ] = ((), None, True)
    # ``all_facts`` until a fact changes: the Runtime asks for it on every
    # published state, and most states, such as streamed text, add none.
    _facts: SessionApiFactsV1 | None = None
    # How many leading items of each fact dict are saved. The dicts only grow
    # and keep their order, and a saved item's value never changes, so
    # ``unsaved_facts`` reads only what follows.
    _saved_lead: dict[str, int] = field(default_factory=dict)

    @classmethod
    def from_facts(cls, facts: SessionApiFactsV1 | None) -> "SessionApiView":
        """A view restored from saved facts, all of them marked saved."""
        if facts is None:
            return cls()
        view = cls(
            history_index=HistoryIndex(
                positions=dict(facts.history_positions),
                next_index=facts.next_history_index,
            ),
            turns=TurnLedger.from_json(facts.turn_outcomes),
            message_receipts=dict(facts.message_receipts),
            agent_config=facts.agent_config,
            tool_calls=dict(facts.tool_calls),
        )
        view.mark_saved(view.all_facts())
        return view

    def record_message_receipt(self, key: str, receipt: JsonObject) -> None:
        """Remember an accepted ``message/send`` so a retry returns it."""
        self.message_receipts[key] = receipt
        self._facts = None

    def record_agent_config(self, config: JsonObject) -> None:
        self.agent_config = config
        self._facts = None

    def record_tool_call(self, entry_id: str, call: JsonObject) -> None:
        """Keep a tool call's original ID and arguments before cleanup drops them."""
        if entry_id not in self.tool_calls:
            self.tool_calls[entry_id] = call
            self._facts = None

    def observe(self, state: PublicSessionState) -> None:
        """Assign positions to new entries and record the latest Turn.

        Cheaper than building the API entries: the Runtime calls it for every
        state it publishes, so the facts are ready before the state is saved.
        """
        next_index = self.history_index.next_index
        history = state.history.entries
        if isinstance(history, HistoryEntries) and history.prefix:
            # Positions follow history order, so a stored prefix is positioned
            # from its chunks' skeletons, without reading its entries.
            if history.prefix != self._observed_prefix:
                for entry_id, entry_type, *_rest in history_skeletons(
                    HistoryEntries(history.prefix)
                ):
                    for api_id in skeleton_position_ids(entry_id, entry_type):
                        self.history_index.position(api_id)
                self._observed_prefix = history.prefix
                self._observed = ()
            entries = tuple(history.tail)
        else:
            if self._observed_prefix:
                self._observed_prefix = ()
                self._observed = ()
            entries = tuple(history)
        # The Runtime replaces an entry instead of changing it, and a position
        # is never taken back: the entries still the objects the last call
        # read are positioned already.
        start = unchanged_prefix(self._observed, entries)
        self._observed = entries
        positions = self.history_index.positions
        placed = len(positions)
        after = next(
            (
                positions[api_id]
                for raw in reversed(entries[:start])
                for api_id in reversed(history_position_ids(raw))
                if api_id in positions
            ),
            -1,
        )
        waiting: list[str] = []
        for raw in entries[start:]:
            for api_id in history_position_ids(raw):
                known = positions.get(api_id)
                if known is None:
                    waiting.append(api_id)
                    continue
                if waiting:
                    self._place_before(entries, waiting, after, known)
                    waiting = []
                after = known
        for api_id in waiting:
            self.history_index.position(api_id)
        ended = self.turns.observe(state.latest_turn)
        if (
            ended
            or len(positions) != placed
            or self.history_index.next_index != next_index
        ):
            self._facts = None

    def _place_before(
        self,
        entries: Sequence[JsonObject],
        entry_ids: list[str],
        after: int,
        before: int,
    ) -> None:
        """Position new entries that appear before the entry at ``before``."""
        positions = self.history_index.positions
        taken = {
            positions[api_id]
            for raw in entries
            for api_id in history_position_ids(raw)
            if api_id in positions
        }
        self.history_index.place_between(entry_ids, after, before, taken)

    def all_facts(self) -> SessionApiFactsV1:
        if self._facts is None:
            # Built from this view's own checked values, so not validated
            # again: that would cost the Session's length on every new entry.
            self._facts = SessionApiFactsV1.model_construct(
                next_history_index=self.history_index.next_index,
                history_positions=dict(self.history_index.positions),
                turn_outcomes=self.turns.to_json(),
                message_receipts=dict(self.message_receipts),
                agent_config=self.agent_config,
                tool_calls=dict(self.tool_calls),
            )
        return self._facts

    def unsaved_facts(self) -> SessionApiFactsV1 | None:
        """The facts added since the last ``mark_saved``, or None if nothing is new."""
        positions = {
            entry_id: index
            for entry_id, index in self._after_saved_lead(
                "positions", self.history_index.positions
            )
            if entry_id not in self._saved_positions
        }
        outcomes = {
            turn_id: outcome
            for turn_id, outcome in self._after_saved_lead("turns", self.turns.ended())
            if self._saved_turns.get(turn_id) != outcome
        }
        receipts = {
            key: receipt
            for key, receipt in self._after_saved_lead(
                "receipts", self.message_receipts
            )
            if key not in self._saved_receipts
        }
        tool_calls = {
            entry_id: call
            for entry_id, call in self._after_saved_lead("tool_calls", self.tool_calls)
            if entry_id not in self._saved_tool_calls
        }
        config = (
            self.agent_config if self.agent_config != self._saved_agent_config else None
        )
        if not (positions or outcomes or receipts or tool_calls or config):
            return None
        return SessionApiFactsV1.model_construct(
            next_history_index=self.history_index.next_index,
            history_positions=positions,
            turn_outcomes=outcomes,
            message_receipts=receipts,
            agent_config=config,
            tool_calls=tool_calls,
        )

    def mark_saved(self, facts: SessionApiFactsV1 | None) -> None:
        if facts is None:
            return
        self._saved_positions.update(facts.history_positions)
        self._saved_turns.update(facts.turn_outcomes)
        self._saved_receipts.update(facts.message_receipts)
        self._saved_tool_calls.update(facts.tool_calls)
        if facts.agent_config is not None:
            self._saved_agent_config = facts.agent_config
        self._extend_saved_lead(
            "positions",
            self.history_index.positions,
            lambda key, _value: key in self._saved_positions,
        )
        self._extend_saved_lead(
            "turns",
            self.turns.ended(),
            lambda key, value: self._saved_turns.get(key) == value,
        )
        self._extend_saved_lead(
            "receipts",
            self.message_receipts,
            lambda key, _value: key in self._saved_receipts,
        )
        self._extend_saved_lead(
            "tool_calls",
            self.tool_calls,
            lambda key, _value: key in self._saved_tool_calls,
        )

    def _after_saved_lead(
        self, name: str, items: Mapping[str, Any]
    ) -> Iterator[tuple[str, Any]]:
        """The items of ``items`` after its leading saved ones."""
        return islice(items.items(), self._saved_lead.get(name, 0), None)

    def _extend_saved_lead(
        self, name: str, items: Mapping[str, Any], is_saved: Callable[[str, Any], bool]
    ) -> None:
        """Count the saved items that now lead ``items``, from where it stopped."""
        lead = self._saved_lead.get(name, 0)
        for key, value in self._after_saved_lead(name, items):
            if not is_saved(key, value):
                break
            lead += 1
        self._saved_lead[name] = lead

    def history_entries(self, state: PublicSessionState) -> list[HistoryEntry]:
        """Every public history entry in Session API form, ordered by position.

        Read-only: positions are saved by ``observe`` only. An entry it has
        not seen, such as one in a state the Runtime has not published yet,
        is numbered after the known ones without keeping that number.
        """
        return self.numbered_history(state)[0]

    def numbered_history(
        self, state: PublicSessionState
    ) -> tuple[list[HistoryEntry], bool]:
        """``history_entries``, and whether every entry had a saved position.

        An entry numbered after the known ones may read differently once
        ``observe`` saves its position, so only a fully saved history converts
        the same way on the next read.
        """
        return self._numbered(state.history.entries)

    def history_rows(self, state: PublicSessionState) -> tuple[list[HistoryRow], bool]:
        """``numbered_history``, leaving the entries of a stored prefix on disk.

        Each of them is a ``StoredApiEntry`` read from its chunk's skeleton.
        A history without a stored prefix, or one whose prefix has an entry
        without a saved position, is converted whole as ``numbered_history``
        does.
        """
        history = state.history.entries
        if not isinstance(history, HistoryEntries) or not history.prefix:
            return cast(tuple[list[HistoryRow], bool], self.numbered_history(state))
        stored, stored_numbered = self._stored_prefix_rows(history.prefix)
        if stored is None:
            return cast(tuple[list[HistoryRow], bool], self.numbered_history(state))
        live, numbered = self._numbered(history.tail)
        rows: list[HistoryRow] = [*stored, *live]
        rows.sort(key=_position)
        return rows, numbered and stored_numbered

    def history_page(
        self, rows: Sequence[HistoryRow], request: PageRequest
    ) -> Page[HistoryEntry]:
        """One page of ``rows``, reading only the stored chunks it reaches.

        Its cursors name entry positions, which a rewind leaves gaps between.
        """
        selected = page(rows, request, position=_position)
        return Page(
            items=self.resolved(selected.items),
            next_cursor=selected.next_cursor,
            previous_cursor=selected.previous_cursor,
        )

    def resolved(self, rows: Iterable[HistoryRow]) -> list[HistoryEntry]:
        """``rows`` in Session API form, reading each stored chunk they reach
        once and keeping none of it, so paging back holds no older history.
        """
        listed = list(rows)
        read: dict[int, list[JsonObject]] = {}
        for row in listed:
            if isinstance(row, StoredApiEntry) and id(row.chunk) not in read:
                read[id(row.chunk)] = row.chunk.peek()
        return [
            row
            if not isinstance(row, StoredApiEntry)
            else self._stored_entry(row, read[id(row.chunk)][row.offset])
            for row in listed
        ]

    def _stored_entry(self, row: StoredApiEntry, raw: JsonObject) -> HistoryEntry:
        entry_id = cast(str, raw["id"])
        if not self._has_position(raw, entry_id):
            raise ValueError(f"stored history entry {entry_id} has no position")
        converted = convert_history_entry(raw, self.history_index, self.tool_calls)
        return next(entry for entry in converted if entry.id == row.id)

    def _stored_prefix_rows(
        self, prefix: tuple[StoredHistoryChunk, ...]
    ) -> tuple[list[StoredApiEntry] | None, bool]:
        """The rows of a stored prefix, and whether ``numbered_history`` would
        find every entry of it positioned; None when a shown entry has no
        position, as only a whole conversion numbers it.
        """
        cached_prefix, cached, numbered = self._stored_rows
        if cached is not None and cached_prefix == prefix:
            return cached, numbered
        positions = self.history_index.positions
        rows: list[StoredApiEntry] = []
        numbered = True
        for chunk in prefix:
            for offset, skeleton in enumerate(chunk.skeleton):
                entry_id, entry_type, _kind, turn_id, created, updated, _ = skeleton
                if entry_id is None:
                    continue
                api_ids = skeleton_position_ids(entry_id, entry_type)
                if not api_ids:
                    numbered = numbered and entry_id in positions
                    continue
                for api_id in api_ids:
                    index = positions.get(api_id)
                    if index is None:
                        return None, False
                    rows.append(
                        StoredApiEntry(
                            id=api_id,
                            index=index,
                            turn_id=turn_id,
                            created_at=created,
                            # A tool call reads as complete when it is made.
                            updated_at=(
                                created
                                if api_id.endswith(TOOL_CALL_SUFFIX)
                                else updated
                            ),
                            chunk=chunk,
                            offset=offset,
                        )
                    )
        self._stored_rows = (prefix, rows, numbered)
        return rows, numbered

    def _numbered(
        self, entries: Iterable[JsonObject]
    ) -> tuple[list[HistoryEntry], bool]:
        scratch: HistoryIndex | None = None
        converted: list[HistoryEntry] = []
        for raw in entries:
            entry_id = raw.get("id")
            if not isinstance(entry_id, str):
                continue
            positioned = self._positioned_entries(raw, entry_id)
            if positioned is not None:
                converted.extend(positioned)
                continue
            if scratch is None:
                scratch = HistoryIndex(
                    positions=dict(self.history_index.positions),
                    next_index=self.history_index.next_index,
                )
            converted.extend(convert_history_entry(raw, scratch, self.tool_calls))
        return sorted(converted, key=lambda entry: entry.index), scratch is None

    def published_entries(self, raw: JsonObject) -> list[HistoryEntry] | None:
        """One public entry in Session API form, or None if it has no position yet.

        An entry without an ID, or of a type the API does not show, has no
        Session API form. ``history_entries`` numbers an entry without a
        position after the known ones, which depends on the whole state, so
        such an entry is left to it.
        """
        entry_id = raw.get("id")
        entry_type = raw.get("type")
        if not isinstance(entry_id, str) or (
            entry_type != "effect" and entry_type not in ENTRY_BUILDERS
        ):
            return []
        return self._positioned_entries(raw, entry_id)

    def _positioned_entries(
        self, raw: JsonObject, entry_id: str
    ) -> list[HistoryEntry] | None:
        """``raw`` in Session API form, or None if it has no position yet."""
        original = self.tool_calls.get(entry_id)
        cached = self._converted.get(entry_id)
        if cached is not None and cached.converts(raw, original):
            if cached.source is not raw:
                # Keep the newer equal object so the next read matches it
                # by identity rather than by comparison.
                cached = replace(cached, source=raw)
                self._converted[entry_id] = cached
            return cached.entries
        if not self._has_position(raw, entry_id):
            return None
        cached = _ConvertedEntry(
            raw,
            original,
            convert_history_entry(raw, self.history_index, self.tool_calls),
        )
        # Kept by ID, so a read of only the latest entries keeps the rest.
        self._converted[entry_id] = cached
        return cached.entries

    def _has_position(self, raw: JsonObject, entry_id: str) -> bool:
        if raw.get("type") == "effect":
            entry_id += TOOL_CALL_SUFFIX
        return entry_id in self.history_index.positions

    def turn_states(
        self, state: PublicSessionState, entries: Sequence[HistoryRow] | None = None
    ) -> list[TurnState]:
        """Every Turn the history knows, oldest first.

        ``entries`` is ``history_rows(state)`` when the caller has it already.
        Turn outcomes are recorded by ``observe`` only; a read of an older
        state must not change what is saved.
        """
        if entries is None:
            entries = self.history_rows(state)[0]
        return self.turn_states_of(state, TurnIndex.of(entries))

    def turn_states_of(
        self, state: PublicSessionState, index: TurnIndex
    ) -> list[TurnState]:
        """``turn_states`` for the history ``index`` was built from with ``of``."""
        turn_ids = index.turn_ids()
        # A Turn with no history entry is listed only while it is the latest
        # Turn: one that has started but published nothing yet. A Turn whose
        # entries a rewind removed is gone, even though its outcome is saved.
        latest = state.latest_turn
        if latest is not None and not index.has(latest.id):
            turn_ids.append(latest.id)
        return [self.turn_state(state, index, turn_id) for turn_id in turn_ids]

    def turn_state(
        self, state: PublicSessionState, index: TurnIndex, turn_id: str
    ) -> TurnState:
        """One Turn of ``turn_states``, from the history grouped in ``index``.

        The state's own latest Turn is read from the state; older Turns from
        the outcomes ``observe`` saved. A Turn with no outcome that is the
        Session's active Turn is running: it can publish entries before it
        becomes the latest Turn.
        """
        latest = state.latest_turn
        first_created = index.first_created(turn_id)
        record = (
            _turn_record(latest)
            if latest is not None and latest.id == turn_id
            else self.turns.records.get(turn_id)
        )
        if record is None and turn_id == active_turn_id(state):
            record = TurnRecord(turn_id, first_created, None, None)
        return _turn_state(
            turn_id,
            index.entry_ids(turn_id),
            record,
            first_created,
            index.last_updated(turn_id),
            blocked=turn_id == blocked_turn_id(state),
        )

    def session_state(
        self,
        state: PublicSessionState,
        *,
        history: PageRequest | None = None,
        turns: PageRequest | None = None,
    ) -> SessionState:
        entries = (
            self.history_rows(state)[0]
            if history is not None or turns is not None
            else []
        )
        return SessionState(
            session=session_from_public(state),
            active_turn_id=active_turn_id(state),
            history=(
                self.history_page(entries, history) if history is not None else None
            ),
            turns=(
                page(self.turn_states(state, entries), turns)
                if turns is not None
                else None
            ),
            active_callbacks=active_callbacks(state, self.tool_calls),
            usage=usage_from_public(state),
            context_tokens=context_from_public(state),
            retrying=retrying_from_public(state),
            background_processes=processes_from_public(state),
        )


def _turn_state(
    turn_id: str,
    entry_ids: list[str],
    record: TurnRecord | None,
    first_created: int | None,
    last_updated: int | None,
    *,
    blocked: bool,
) -> TurnState:
    if record is not None:
        if record.termination is not None:
            status = "terminated"
        else:
            status = "blocked" if blocked else "running"
        return TurnState(
            id=turn_id,
            status=status,
            started_at=record.started_at,
            completed_at=record.completed_at,
            history_entry_ids=entry_ids,
            termination=record.termination,
        )
    # The Runtime kept no outcome for this Turn, and it is not the active
    # Turn. It ended before the latest Turn, so it reads as completed, as the
    # Runtime's own Turn list does.
    return TurnState(
        id=turn_id,
        status="terminated",
        started_at=first_created,
        completed_at=last_updated,
        history_entry_ids=entry_ids,
        termination=CompletedTermination(),
    )


def session_from_public(state: PublicSessionState) -> Session:
    public = state.session
    return Session(
        id=public.id,
        root_session_id=public.root_session_id or public.id,
        parent_session_id=public.parent_session_id,
        title=public.title,
        preview=public.preview,
        status="running" if active_turn_id(state) is not None else "waiting",
        created_at=public.created_at,
        updated_at=public.updated_at,
    )


def retrying_from_public(state: PublicSessionState) -> RetryState | None:
    """The model call retry ``state`` waits for, or None while none is pending."""
    retrying = state.retrying
    if retrying is None:
        return None
    return RetryState(
        turn_id=retrying.turn_id,
        call_id=retrying.call_id,
        category=retrying.category,
        detail=retrying.detail,
        retry_at=retrying.retry_at,
        retry_attempt=max(1, retrying.retry_attempt),
    )


def processes_from_public(state: PublicSessionState) -> list[BackgroundProcess]:
    return [
        BackgroundProcess(
            process_id=process.process_id,
            command=process.command,
            description=process.description,
            status=process.status,
            exit_code=process.exit_code,
            started_at=round(
                datetime.fromisoformat(process.created_at).timestamp() * 1000
            ),
        )
        for process in state.background_processes
    ]


def usage_from_public(state: PublicSessionState) -> SessionTokenUsage | None:
    """The Session API usage of ``state``, or None before any usage is reported.

    A context reading alone is not reported usage: a compaction without usage
    leaves the all-zero reading and no token count, as Core counts none.
    """
    token_usage = state.session.token_usage
    if token_usage is None:
        return None
    return SessionTokenUsage(
        input_tokens=token_usage.input_tokens,
        output_tokens=token_usage.output_tokens,
        cached_input_tokens=token_usage.cached_input_tokens,
    )


def context_from_public(state: PublicSessionState) -> int | None:
    """The Session API context size of ``state``: None before any usage is reported,
    and when the latest reading does not measure the current context, as Core has no
    measurement then: a reading marked ``context_unmeasured`` (after a reply without
    usage or reporting no input, or a change of model facts, of the compaction
    model's window or of image delivery; the Vibe gauge keeps showing it), a reading
    with no input, the all-zero reading a compaction leaves, or a reading taken before
    a later rewind or summary. A model change with the same facts keeps the reading.
    A Session saved by a Vibe that predates the mark keeps the reading of the previous
    model until its next reply.
    """
    session = state.session
    context_usage = session.context_usage
    if (
        session.token_usage is None
        or context_usage is None
        or session.context_unmeasured
    ):
        return None
    if context_usage.input_tokens == 0 or _rewound_since_reading(state.history.entries):
        return None
    return context_usage.input_tokens + context_usage.output_tokens


def _rewound_since_reading(entries: Sequence[JsonObject]) -> bool:
    """Whether a rewind or a summary cut the context after the latest committed reply.

    A rewind and a summary from a message end the history with their
    checkpoint. A summary up to a message starts it instead and keeps the
    replies after the message, so a reply only measures the summarized context
    when it came after the cut, which the checkpoint's ``updatedAt`` records.
    """
    replied_at: object = None
    for raw in history_scan_backward(entries):
        if raw.get("type") == "checkpoint" and raw.get("kind") == "rewind":
            return True
        details = summary_checkpoint_details(raw)
        if details is not None and details.scope == "from_here":
            return True
        if _committed_reply_entry(raw):
            replied_at = raw.get("createdAt")
            break
    cut_at = _summarized_up_to_at(entries)
    if cut_at is None:
        return False
    return not isinstance(replied_at, int) or replied_at < cut_at


def _summarized_up_to_at(entries: Sequence[JsonObject]) -> int | None:
    """When a summary up to a message cut the history it starts, if one does.

    Reads the first entry's skeleton first, so a history that does not start
    with a summary checkpoint reads no stored chunk; the checkpoint's own
    details then say whether it summarized up to a message.
    """
    _, entry_type, kind, *_ = next(
        history_skeletons(entries), (None, None, None, None, 0, 0, None)
    )
    if entry_type != "checkpoint" or kind != SUMMARY_CHECKPOINT_KIND:
        return None
    first = entries[0]
    details = summary_checkpoint_details(first)
    cut_at = first.get("updatedAt")
    if details is None or details.scope != "up_to_here" or not isinstance(cut_at, int):
        return None
    return cut_at


def _committed_reply_entry(raw: JsonObject) -> bool:
    """Whether ``raw`` is part of a reply the model context kept.

    A model's tool call is the only effect with a ``toolCallId``; a streamed or
    discarded message or reasoning entry is not committed.
    """
    entry_type = raw.get("type")
    if entry_type == "effect":
        return raw.get("toolCallId") is not None
    if entry_type == "reasoning" or (
        entry_type == "message" and raw.get("role") == "assistant"
    ):
        outcome = raw.get("outcome")
        return raw.get("generationStatus") == "completed" and not (
            isinstance(outcome, Mapping) and outcome.get("type") == "discarded"
        )
    return False


def blocked_turn_id(state: PublicSessionState) -> str | None:
    """The Turn waiting on an approval or a user answer, if any."""
    status = state.session.status
    return status.active_turn_id if isinstance(status, BlockedSessionStatus) else None


def active_turn_id(state: PublicSessionState) -> str | None:
    status = state.session.status
    if isinstance(status, RunningSessionStatus | BlockedSessionStatus):
        return status.active_turn_id
    if isinstance(state.latest_turn, InProgressPublicTurn):
        return state.latest_turn.id
    return None


def active_callbacks(
    state: PublicSessionState, tool_calls: Mapping[str, JsonObject]
) -> list[SessionCallback]:
    return [
        callback
        for raw in state.active_callbacks
        if (callback := session_callback(raw, tool_calls)) is not None
    ]


def session_callback(
    raw: JsonObject, tool_calls: Mapping[str, JsonObject]
) -> SessionCallback | None:
    """The Session API form of one Runtime callback entry, or None if unknown."""
    detail = raw.get("detail")
    callback_id = raw.get("callbackId") or raw.get("id")
    if not isinstance(detail, Mapping) or not isinstance(callback_id, str):
        return None
    turn_id = optional_str(raw.get("turnId"))
    kind = detail.get("kind")
    if kind == "approval":
        effect = detail.get("effect")
        effect = effect if isinstance(effect, Mapping) else {}
        related = optional_str(detail.get("relatedEntryId")) or ""
        tool_name = optional_str(effect.get("toolName"))
        return ApprovalCallback(
            id=callback_id,
            turn_id=turn_id,
            tool_call_id=model_tool_call_id(related, tool_calls),
            name=tool_name,
            title=optional_str(raw.get("title")) or "Approval required",
            description=optional_str(detail.get("reason")) or "",
            input=cast(JsonValue, effect.get("input")),
        )
    return None


def page[ItemT: Any](
    items: Sequence[ItemT],
    request: PageRequest,
    *,
    position: Callable[[ItemT], int] | None = None,
) -> Page[ItemT]:
    """One page of ``items``, which are ordered oldest first.

    A cursor names the position just past the page edge, so it stays valid
    while new items are appended. It holds an offset into ``items``, or, when
    ``position`` is given, an item's own position: ascending, possibly with
    gaps, and a cursor in a gap names the item after it. New entries take
    positions past every one handed out, so a cursor past the end still names
    where they start; only a summary reuses a position, after a cut that makes
    readers read again (``HistoryIndex``).
    """

    def offset_of(cursor: str) -> int:
        value = _cursor_value(cursor)
        if position is None:
            return min(value, len(items))
        return bisect_left(items, value, key=position)

    def cursor_at(offset: int) -> str:
        if position is None:
            return _cursor(offset)
        if offset < len(items):
            return _cursor(position(items[offset]))
        return _cursor(position(items[-1]) + 1)

    offset = len(items) if request.direction == "backward" else 0
    if request.cursor is not None:
        offset = offset_of(request.cursor)
    if request.direction == "backward":
        start = max(0, offset - request.limit)
        selected = list(reversed(items[start:offset]))
        return Page(
            items=selected,
            next_cursor=cursor_at(start) if start > 0 else None,
            previous_cursor=cursor_at(offset) if offset < len(items) else None,
        )
    selected = list(items[offset : offset + request.limit])
    end = offset + len(selected)
    return Page(
        items=selected,
        next_cursor=cursor_at(end) if end < len(items) else None,
        previous_cursor=cursor_at(offset) if offset > 0 else None,
    )


def _turn_record(turn: PublicTurn) -> TurnRecord:
    match turn:
        case InProgressPublicTurn():
            return TurnRecord(turn.id, turn.started_at, None, None)
        case CompletedPublicTurn():
            termination: Termination = CompletedTermination(
                stop_reason=(
                    "iteration_limit"
                    if turn.stop_reason == "limit"
                    else "output_limit"
                    if turn.stop_reason == "length"
                    else "repeated_tool_failure"
                    if turn.repeated_tool_failure is not None
                    else "skipped"
                    if turn.skip_reason is not None
                    else "rejected"
                    if turn.reject_reason is not None
                    else None
                ),
                # A skipped, rejected or stopped Turn has no answer: the reason is its
                # output, never an earlier assistant entry.
                output=(
                    turn.skip_reason
                    if turn.skip_reason is not None
                    else turn.reject_reason
                    if turn.reject_reason is not None
                    else turn.repeated_tool_failure
                ),
            )
        case FailedPublicTurn():
            termination = FailedTermination(
                error=ProtocolError(
                    message=turn.error.message,
                    code=turn.error.code,
                    retryable=turn.error.retryable,
                    details=turn.error.details,
                )
            )
        case InterruptedPublicTurn():
            # The interrupt keeps only its reason; a spent limit's reason names the budget.
            termination = CancelledTermination(
                reason=turn.reason, cause=budget_limit_cause(turn.reason)
            )
    return TurnRecord(turn.id, turn.started_at, turn.completed_at, termination)


def _termination_from_json(value: object) -> Termination | None:
    if not isinstance(value, Mapping):
        return None
    outcome = value.get("outcome")
    model = {
        "completed": CompletedTermination,
        "cancelled": CancelledTermination,
        "failed": FailedTermination,
    }.get(cast(str, outcome))
    if model is None:
        return None
    try:
        return model.model_validate(value)
    except ValueError:
        return None


def _cursor(offset: int) -> str:
    return f"{_PAGE_CURSOR_PREFIX}{offset}"


def check_page_request(request: PageRequest | None) -> None:
    """Raise ``SessionApiStateError`` when ``request`` has a malformed cursor."""
    if request is not None and request.cursor is not None:
        _cursor_value(request.cursor)


def _cursor_value(cursor: str) -> int:
    raw = cursor.removeprefix(_PAGE_CURSOR_PREFIX)
    if raw == cursor or not raw.isascii() or not raw.isdecimal():
        raise SessionApiStateError(f"Invalid page cursor: {cursor!r}")
    return int(raw)


def _optional_int(value: object) -> int | None:
    return value if isinstance(value, int) else None
