"""Vibe's public history, kept in step with Session API history events.

A read gives a page of Session API entries; events then add, patch or
complete one entry at a time. This module projects each API entry into the
Vibe public entries it feeds, so an event recomputes only those entries
instead of diffing the whole state. The public history is kept as one list
that an event splices, and an entry that did not change stays the same object,
so the app server's later steps can skip what they saw already.

An API entry feeds Vibe entries through the runtime's own record format, which
``_raw_entry`` rebuilds from the entry and its ``vibe.*`` annotations: a tool
call and its result become one effect, and a user message that invokes skills
becomes a message plus one effect per skill. A settled question to the user
(``ui.ask_user_question``) also becomes the settled callback the client was
asked, under the same ID (``question_callback_id``), so a reopened Session
shows it as the direct path does.

A message's source comes from ``_message_source``, which needs the input that
started the message's Turn: the projection keeps it for each Turn.

On a target Session (``inputs_from_history``), the projection also works out
each entry's ``inputEntryId`` from the history, as the local runtime records it:
for the model's output, tools and compactions, the last user message of the
entry's Turn before it, the Turn's start or its latest steer (a tool search's
notice shows as a tool). A user message, a context message, another notice or
a subagent's result names none, nor does an entry of a Turn that no user
message started yet (a subagent's result, Vibe's own injected prompt).
"""

from __future__ import annotations

from bisect import bisect_left, insort
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol, cast

from pydantic import JsonValue, ValidationError

from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    AgentContextMessageHistoryEntry,
    AgentResultContextMessageHistoryEntry,
    CheckpointHistoryEntry,
    EmbeddedResourceContentBlock,
    HistoryEntry,
    HistoryEntryAdapter,
    HistoryEntryAddedEvent,
    HistoryEntryBase,
    HistoryEntryCompletedEvent,
    HistoryEntryPatchedEvent,
    ImageContentBlock,
    InputContextMessageHistoryEntry,
    JsonPatchOperation as ApiJsonPatchOperation,
    MessageHistoryEntry,
    NoticeEvent,
    NoticeHistoryEntry,
    ReasoningHistoryEntry,
    ResourceLinkContentBlock,
    TextContentBlock,
    ToolCallHistoryEntry,
    ToolResultHistoryEntry,
    UnknownHistoryEntry,
)
from mistralai_vibe_local_harness.session_api.session_values import (
    CancelledTermination,
    CompletedTermination,
    FailedTermination,
)
from mistralai_vibe_local_harness.session_protocol import JsonObject
from mistralai_vibe_local_harness.vibe._session_api_entries import (
    AGENT_RESULT_ENTRY_FIELDS,
    TOOL_CALL_SUFFIX,
)
from vibe.app_server._approval_timeout import TIMEOUT_REASON_PREFIX
from vibe.app_server._effect_output_cap import capped_output_append
from vibe.app_server._message_source import (
    TurnOpener,
    is_user_message,
    message_source,
    turn_opener,
)
from vibe.app_server._patch import apply_json_patch
from vibe.app_server._plugin_mention import is_plugin_hint_blocks
from vibe.app_server._provided_tools import USER_QUESTION
from vibe.app_server._skill_invocation import invoked_skill_from_blocks
from vibe.app_server._target_display_content import display_from_blocks
from vibe.app_server._unified_history_projection import project_raw_history_entry
from vibe.app_server._unified_tool_projection import TARGET_FILE_CHANGE_ANNOTATION_KEYS
from vibe.app_server._vibe_annotations import (
    CHECKPOINT_KIND,
    EFFECT,
    INPUT_ENTRY_ID,
    NOTICE_DETAILS_KEY,
    OUTCOME,
    RELATED_ENTRY_ID,
    SOURCE,
    USER_DISPLAY_CONTENT,
    annotation,
    vibe_fields,
)
from vibe.app_server.approvals.gate import USER_DENIAL_REASON
from vibe.app_server.models import (
    JsonPatchOperation,
    PublicHistoryEntry,
    PublicMessageSource,
    ShellEffectOutput,
    UserInputCallbackOutput,
    UserQuestionRequest,
)
from vibe.utils.tool_presentation import EffectCallDisplay


class EarlierInputsReader(Protocol):
    """What the reads of a Session found before the Turns they start in."""

    def get(self, turn_id: str, first_index: int) -> tuple[int, str] | None:
        """The (API index, entry ID) of the last user message of Turn
        ``turn_id`` before a read whose first entry has index ``first_index``.
        """
        ...


INJECTED = "vibe.injected"
"""``meta`` key marking a Turn's input as the host's, not the user's.

The local runtime's ``INJECTED_META_KEY``, spelled out here: the Session API
path reads it off the wire, not from the runtime's private modules.
"""

type HistoryEvent = (
    HistoryEntryAddedEvent | HistoryEntryPatchedEvent | HistoryEntryCompletedEvent
)

USER_QUESTION_TITLE = "User input required"
UNREADABLE_ANSWER = "The answer to this question could not be read"

SPAWN_TOOL = "agents.spawn"
"""The program call that starts a subagent, as the root's history names it."""

_REFUSED_CALLS = frozenset({"invalid_tool_call", "tool_arguments_contract_mismatch"})
"""The error codes of a call the Runtime refused before running it: such a
question never reached the user.
"""

_SETTLED_QUESTIONS_KEPT = 100
"""How many questions' resolutions a projection keeps until their results come."""


_QUESTION_ID_PREFIX = "user-input-"


def question_callback_id(turn_id: str | None, tool_call_id: str) -> str:
    """The ID a client knows the question of the model's call ``tool_call_id``
    in Turn ``turn_id`` by.

    It derives from the call, not from the API callback, so the settled question
    that history gives back keeps the ID the client was asked under. The Turn
    keeps apart the questions of a provider that reuses its tool call IDs from
    one Turn to the next (``call_0``, or none, which becomes ``tool_call_0``);
    two questions of one Turn under one reused ID still share it.
    """
    if turn_id is None:
        return f"{_QUESTION_ID_PREFIX}{tool_call_id}"
    return f"{_QUESTION_ID_PREFIX}{turn_id}-{tool_call_id}"


def may_be_question(callback_id: str) -> bool:
    """Whether ``callback_id`` has the form ``question_callback_id`` gives."""
    return callback_id.startswith(_QUESTION_ID_PREFIX)


def question_output(output: JsonValue) -> JsonObject:
    """The client's callback output for the answer ``output`` the tool returned."""
    return {"type": "user_input", "result": output}


@dataclass(frozen=True, slots=True)
class EntryChange:
    """One public entry an API history event added or changed."""

    raw: JsonObject | None
    """The runtime-format record the entry came from, for per-entry telemetry."""
    entry: PublicHistoryEntry
    """The public entry as it is now."""


@dataclass(frozen=True, slots=True)
class _StreamedShellOutput:
    """A running target ``bash`` call's output so far, in the order it came.

    The target runtime streams a running call's partial result as its separate
    ``stdout`` and ``stderr`` so far. Joining them stdout first would rewrite
    the shown text whenever stderr grows before stdout does, so clients would
    get a replace instead of an append to follow live.
    """

    stdout: str
    """The call's ``stdout`` so far, as its last partial result held it."""
    stderr: str
    """The call's ``stderr`` so far, as its last partial result held it."""
    text: str
    last_stream: Literal["stdout", "stderr"] | None
    """The stream ``text`` ends with, None while it is empty."""


@dataclass(frozen=True, slots=True)
class _KeptProjection:
    """Inputs and projected public entries of one API entry across resets."""

    entry: HistoryEntry
    result: ToolResultHistoryEntry | None
    source: PublicMessageSource | None
    input_entry_id: str | None
    history: tuple[PublicHistoryEntry, ...]


class ReadProjections:
    """The projections of a Session's last full reset, for its next one to reuse.

    Every full ``reset`` built with it, a read's or the followed state's, looks
    entries up and then replaces the whole mapping. Resets can run in worker
    threads at the same time, so the key and entries are kept as one tuple.
    The cached public entries are shared and never mutated.
    """

    def __init__(self) -> None:
        self._kept: tuple[str, tuple[Path, ...], dict[str, _KeptProjection]] = (
            "",
            (),
            {},
        )

    def get(
        self,
        entry_id: str,
        session_id: str,
        entry: HistoryEntry,
        result: ToolResultHistoryEntry | None,
        source: PublicMessageSource | None,
        input_entry_id: str | None,
        display_roots: tuple[Path, ...],
    ) -> _KeptProjection | None:
        kept_session_id, roots, slots = self._kept
        if session_id != kept_session_id or display_roots != roots:
            return None
        kept = slots.get(entry_id)
        if (
            kept is None
            or kept.entry != entry
            or kept.result != result
            or kept.source != source
            or kept.input_entry_id != input_entry_id
        ):
            return None
        return kept

    def keep(
        self,
        session_id: str,
        slots: dict[str, _KeptProjection],
        display_roots: tuple[Path, ...],
    ) -> None:
        self._kept = (session_id, display_roots, slots)


class ApiHistoryProjection:
    """Vibe public entries kept in step with Session API history events."""

    def __init__(
        self,
        session_id: str,
        display_roots: Sequence[Path],
        *,
        root: bool = True,
        read_projections: ReadProjections | None = None,
        inputs_from_history: bool = False,
        earlier_inputs: EarlierInputsReader | None = None,
    ) -> None:
        """``root`` says whether the Session has a user to ask: a subagent's
        question is refused, so it settles no callback. ``inputs_from_history``
        works out each entry's input from the history: a target Session's
        entries carry none, a local Session's carry the local runtime's.
        ``earlier_inputs`` has the input a page that starts inside a Turn lacks.
        """
        self._session_id = session_id
        self._display_roots = tuple(display_roots)
        self._root = root
        self._read_projections = read_projections
        self._earlier_inputs = earlier_inputs
        # The settled callback of each question its resolution gave, by the
        # question's ID: shown from the resolution on, before the result.
        self._settled: dict[str, JsonObject] = {}
        self._entries: dict[str, HistoryEntry] = {}
        # (API index, API entry ID) of every entry that feeds a slot, in order.
        self._order: list[tuple[int, str]] = []
        self._slots: dict[str, list[PublicHistoryEntry]] = {}
        self._results: dict[str, ToolResultHistoryEntry] = {}
        # The output of each running target bash call, by tool call ID, as the
        # last reset read it and its partial results came since.
        self._streamed: dict[str, _StreamedShellOutput] = {}
        self._calls: dict[str, str] = {}
        # The input that started each Turn the page holds, by Turn ID.
        self._openers: dict[str, TurnOpener] = {}
        self._inputs_from_history = inputs_from_history
        # The (API index, entry ID) of each Turn's shown user messages, in
        # order, by Turn ID: the inputs its later entries answer.
        self._inputs: dict[str, list[tuple[int, str]]] = {}
        # The API index of each Turn's newest output of the model, by Turn ID:
        # a steer before it was taken.
        self._answered: dict[str, int] = {}
        # Every slot's entries, in order: what ``history`` returns.
        self._history: list[PublicHistoryEntry] = []
        # How many leading entries of ``_history`` no event replaced since
        # ``take_history`` last returned it.
        self._unchanged = 0

    @property
    def held_entries(self) -> list[HistoryEntry]:
        """The API entries of the page, in order."""
        return [self._entries[entry_id] for _, entry_id in self._order]

    @property
    def oldest_index(self) -> int | None:
        return min((entry.index for entry in self._entries.values()), default=None)

    @property
    def raw_entries(self) -> list[JsonObject]:
        """The runtime-format records of the page, in order."""
        entries: list[JsonObject] = []
        for _, entry_id in self._order:
            raw = self._raw_for(self._entries[entry_id])
            if raw is not None:
                entries.append(raw)
        return entries

    def tool_call(self, tool_call_id: str) -> ToolCallHistoryEntry | None:
        """The ``ToolCallHistoryEntry`` for ``tool_call_id``, if held in this page."""
        entry_id = self._calls.get(tool_call_id)
        entry = self._entries.get(entry_id) if entry_id is not None else None
        return entry if isinstance(entry, ToolCallHistoryEntry) else None

    @property
    def history(self) -> list[PublicHistoryEntry]:
        return list(self._history)

    def take_history(self) -> tuple[list[PublicHistoryEntry], int]:
        """The public history, and how many of its leading entries are the
        objects the previous ``take_history`` returned there.

        One reader takes it, to redo only what changed since its last turn.
        """
        unchanged, self._unchanged = self._unchanged, len(self._history)
        return list(self._history), unchanged

    def reset(self, entries: Sequence[HistoryEntry]) -> list[PublicHistoryEntry]:
        """Replace everything from a read's page of API entries; return the public history."""
        self._entries = {}
        self._order = []
        self._slots = {}
        self._results = {}
        streamed, self._streamed = self._streamed, {}
        self._calls = {}
        self._openers = {}
        self._inputs = {}
        self._answered = {}
        ordered = sorted(entries, key=lambda entry: entry.index)
        self._seed_earlier_input(ordered)
        for entry in ordered:
            self._entries[entry.id] = entry
            self._record_opener(entry)
            self._record_input(entry)
            if isinstance(entry, ToolResultHistoryEntry):
                self._results[entry.tool_call_id] = entry
                # A running call keeps the order its output came in, and its
                # later partials extend what this read shows.
                if (kept := streamed.get(entry.tool_call_id)) is not None:
                    self._streamed[entry.tool_call_id] = kept
                self._record_streamed(entry)
        kept_slots: dict[str, _KeptProjection] | None = (
            {} if self._read_projections is not None else None
        )
        for entry in ordered:
            if isinstance(entry, ToolResultHistoryEntry):
                continue
            if isinstance(entry, ToolCallHistoryEntry):
                self._calls[entry.tool_call_id] = entry.id
            self._order.append((entry.index, entry.id))
            _, history, kept = self._project(entry, reuse=True)
            self._slots[entry.id] = history
            if kept_slots is not None and kept is not None:
                kept_slots[entry.id] = kept
        if self._read_projections is not None and kept_slots is not None:
            self._read_projections.keep(
                self._session_id, kept_slots, self._display_roots
            )
        self._history = self._flattened()
        self._unchanged = 0
        return self.history

    def apply(self, payload: HistoryEvent) -> list[EntryChange]:
        """Apply one API history event; return the public entries it added or changed."""
        match payload:
            case HistoryEntryAddedEvent() | HistoryEntryCompletedEvent():
                entry = payload.entry
            case HistoryEntryPatchedEvent():
                known = self._entries.get(payload.entry_id)
                # The entry is outside the page this projection was reset from.
                if known is None:
                    return []
                entry = _patched(known, payload.patches)
        self._entries[entry.id] = entry
        replaced = self._record_opener(entry)
        self._record_input(entry)
        if isinstance(entry, ToolResultHistoryEntry):
            self._results[entry.tool_call_id] = entry
            self._record_streamed(entry)
            call_id = self._calls.get(entry.tool_call_id)
            changes = [] if call_id is None else self._reproject(self._entries[call_id])
            if replaced is not None and entry.turn_id is not None:
                changes.extend(self._reproject_turn_messages(entry.turn_id, replaced))
            return changes
        if isinstance(entry, ToolCallHistoryEntry):
            self._calls[entry.tool_call_id] = entry.id
        if entry.id not in self._slots:
            insort(self._order, (entry.index, entry.id))
        changes = self._reproject(entry)
        if replaced is not None and entry.turn_id is not None:
            changes.extend(self._reproject_turn_messages(entry.turn_id, replaced))
        return changes

    def index_of(self, entry_id: str) -> tuple[int, bool] | None:
        """The API index of the entry that shows as public entry ``entry_id``,
        and whether ``entry_id`` is the first public entry it shows.
        """
        for index, api_id in self._order:
            for position, shown in enumerate(self._slots[api_id]):
                if shown.id == entry_id:
                    return index, position == 0
        return None

    def turn_input(self, turn_id: str | None) -> str | None:
        """The user message ``turn_id`` answers now, when worked out from history.

        Its latest shown user message in the page that an answer follows, as
        the runtime took it; else the message that started it. None when the
        page shows neither: a steer not taken yet of a Turn that Vibe's hidden
        prompt or a message outside the page started is not its input yet.
        """
        if turn_id is None or not (inputs := self._inputs.get(turn_id)):
            return None
        taken = self._last_input_before(turn_id, self._answered.get(turn_id, -1))
        if taken is not None:
            return taken
        first = inputs[0][1]
        opener = self._openers.get(turn_id)
        return first if opener is not None and opener.entry_id == first else None

    def may_be_input(self, entry_id: str) -> bool:
        """Whether ``entry_id`` can be a Turn's input: a shown user message, or an entry outside the page."""
        entry = self._entries.get(entry_id)
        return not self._inputs_from_history or entry is None or shown_input(entry)

    def _input_before(self, entry: HistoryEntry) -> str | None:
        """The last user message of ``entry``'s Turn before it; None for a user message."""
        if entry.turn_id is None or is_user_message(entry):
            return None
        return self._last_input_before(entry.turn_id, entry.index)

    def _last_input_before(self, turn_id: str, index: int) -> str | None:
        inputs = self._inputs.get(turn_id, [])
        position = bisect_left(inputs, (index, ""))
        return inputs[position - 1][1] if position else None

    def _record_input(self, entry: HistoryEntry) -> None:
        """Record ``entry`` as its Turn's newest answer, or as an input if it is a shown user message."""
        if not self._inputs_from_history or entry.turn_id is None:
            return
        if _answers(entry):
            known = self._answered.get(entry.turn_id, -1)
            self._answered[entry.turn_id] = max(known, entry.index)
            return
        if not shown_input(entry):
            return
        inputs = self._inputs.setdefault(entry.turn_id, [])
        key = (entry.index, entry.id)
        if key not in inputs:
            insort(inputs, key)

    def settle_question(
        self, turn_id: str | None, tool_call_id: str, callback: JsonObject
    ) -> list[EntryChange]:
        """Show the settled ``callback`` of the question of ``tool_call_id`` in
        Turn ``turn_id`` after its call; return the public entries that changed.
        """
        self._settled[question_callback_id(turn_id, tool_call_id)] = callback
        if len(self._settled) > _SETTLED_QUESTIONS_KEPT:
            del self._settled[next(iter(self._settled))]
        call_id = self._calls.get(tool_call_id)
        return [] if call_id is None else self._reproject(self._entries[call_id])

    def set_display_roots(self, display_roots: Sequence[Path]) -> list[EntryChange]:
        """Re-project every entry for moved roots; return what changed."""
        roots = tuple(display_roots)
        if roots == self._display_roots:
            return []
        self._display_roots = roots
        changes: list[EntryChange] = []
        for _, entry_id in self._order:
            raw, history, _ = self._project(self._entries[entry_id])
            changes.extend(self._replace(entry_id, raw, history))
        self._history = self._flattened()
        self._unchanged = 0
        return changes

    def _flattened(self) -> list[PublicHistoryEntry]:
        return [entry for _, entry_id in self._order for entry in self._slots[entry_id]]

    def _span(self, entry_id: str) -> tuple[int, int]:
        """Where ``entry_id``'s slot is in ``history``; empty for a new slot.

        Counted from the end, since events change the latest entries: the cost
        is the number of slots after this one, not the length of the history.
        """
        end = len(self._history)
        for _, other_id in reversed(self._order):
            if other_id == entry_id:
                break
            end -= len(self._slots[other_id])
        slot = self._slots.get(entry_id)
        return end - (len(slot) if slot is not None else 0), end

    def _reproject(self, entry: HistoryEntry) -> list[EntryChange]:
        start, end = self._span(entry.id)
        raw, history, _ = self._project(entry)
        changes = self._replace(entry.id, raw, history)
        self._history[start:end] = self._slots[entry.id]
        self._unchanged = min(self._unchanged, start)
        return changes

    def _seed_earlier_input(self, ordered: Sequence[HistoryEntry]) -> None:
        """A page that starts inside a Turn lacks the user message its first
        entries answer: ``earlier_inputs`` has the last one before the page.
        """
        first = ordered[0] if ordered else None
        if (
            not self._inputs_from_history
            or first is None
            or first.turn_id is None
            or self._earlier_inputs is None
        ):
            return
        found = self._earlier_inputs.get(first.turn_id, first.index)
        if found is not None:
            self._inputs[first.turn_id] = [found]

    def _record_opener(self, entry: HistoryEntry) -> TurnOpener | None:
        """Record ``entry`` as its Turn's first input when none before it is known.

        A Turn whose first observed entry is not an opener already started
        before that entry, so a non-start placeholder is recorded just below
        its index. Returns the opener it replaced, if any: the Turn's user
        messages were projected with that one. A real opener at the same index
        as a placeholder also replaces it (for example, an entry at
        ``index - 1`` arriving right before a page that started at ``index``).
        """
        if entry.turn_id is None or (opener := turn_opener(entry)) is None:
            return None
        known = self._openers.get(entry.turn_id)
        if known is not None and (
            known.index < opener.index
            or (
                known.index == opener.index
                and (known.entry_id is not None or opener.entry_id is None)
            )
        ):
            return None
        self._openers[entry.turn_id] = opener
        return known

    def _reproject_turn_messages(
        self, turn_id: str, replaced: TurnOpener
    ) -> list[EntryChange]:
        """Project again the user messages of ``turn_id``, whose first input moved earlier.

        A real user message is itself an opener and a mid-page placeholder sits
        before the Turn's first entry in the page, so none of the Turn's user
        messages comes before ``replaced``: the scan stops there.
        """
        changes: list[EntryChange] = []
        for index, entry_id in reversed(self._order):
            if index < replaced.index:
                break
            entry = self._entries[entry_id]
            if entry.turn_id == turn_id and is_user_message(entry):
                changes.extend(self._reproject(entry))
        return changes

    def _record_streamed(self, result: ToolResultHistoryEntry) -> None:
        """Follow the output of ``result``'s call while it runs; forget it once it ends."""
        if result.generation_status != "generating":
            self._streamed.pop(result.tool_call_id, None)
            return
        streamed = _streamed_shell_output(
            self._streamed.get(result.tool_call_id), result.result
        )
        if streamed is None:
            self._streamed.pop(result.tool_call_id, None)
            return
        self._streamed[result.tool_call_id] = streamed

    def _streamed_text(self, entry: HistoryEntry) -> str | None:
        if not isinstance(entry, ToolCallHistoryEntry):
            return None
        streamed = self._streamed.get(entry.tool_call_id)
        return None if streamed is None else streamed.text

    def _raw_for(self, entry: HistoryEntry) -> JsonObject | None:
        result = None
        if isinstance(entry, ToolCallHistoryEntry):
            result = self._results.get(entry.tool_call_id)
            if result is None:
                return None
        opener = self._openers.get(entry.turn_id) if entry.turn_id else None
        return _raw_entry(
            entry,
            self._session_id,
            result,
            message_source(entry, opener),
            self._input_before(entry),
            streamed_output=self._streamed_text(entry),
        )

    def _project(
        self, entry: HistoryEntry, *, reuse: bool = False
    ) -> tuple[JsonObject | None, list[PublicHistoryEntry], _KeptProjection | None]:
        result = None
        if isinstance(entry, ToolCallHistoryEntry):
            result = self._results.get(entry.tool_call_id)
            # The effect's display rides on the result, so a call alone has no
            # valid public entry yet.
            if result is None:
                return None, self._public(self._settled_question(entry, None)), None
        opener = self._openers.get(entry.turn_id) if entry.turn_id else None
        source = message_source(entry, opener)
        input_entry_id = self._input_before(entry)
        # A question's slot also holds its settled callback, which the raw
        # record does not carry, so it is never taken from an earlier read.
        asks_user = (
            isinstance(entry, ToolCallHistoryEntry) and entry.name == USER_QUESTION
        )
        # A running call's streamed output is this projection's own: neither
        # taken from an earlier read nor kept for a later one.
        streamed_output = self._streamed_text(entry)
        cacheable = (
            reuse
            and not asks_user
            and streamed_output is None
            and self._read_projections is not None
        )
        if cacheable and self._read_projections is not None:
            kept = self._read_projections.get(
                entry.id,
                self._session_id,
                entry,
                result,
                source,
                input_entry_id,
                self._display_roots,
            )
            if kept is not None:
                return None, list(kept.history), kept
        raw = _raw_entry(
            entry,
            self._session_id,
            result,
            source,
            input_entry_id,
            streamed_output=streamed_output,
        )
        history = self._public(raw)
        if isinstance(entry, ToolCallHistoryEntry):
            history.extend(self._public(self._settled_question(entry, result)))
        kept_projection = (
            None
            if not cacheable
            else _KeptProjection(
                entry=entry,
                result=result,
                source=source,
                input_entry_id=input_entry_id,
                history=tuple(history),
            )
        )
        return raw, history, kept_projection

    def _settled_question(
        self, call: ToolCallHistoryEntry, result: ToolResultHistoryEntry | None
    ) -> JsonObject | None:
        """The settled callback of ``call``'s question to the user, if it settled:
        as its resolution gave it, else as its result gives it. None for a
        question no client could be shown, live or after a reopen alike.
        """
        if not self._root or call.name != USER_QUESTION:
            return None
        request = _question_request(call.arguments)
        if request is None:
            return None
        settled = self._settled.get(
            question_callback_id(call.turn_id, call.tool_call_id)
        )
        if settled is not None:
            return settled
        if result is None or result.generation_status == "generating":
            return None
        if result.error is not None and result.error.code in _REFUSED_CALLS:
            return None
        return _raw_settled_question(call, request, result, self._session_id)

    def _public(self, raw: JsonObject | None) -> list[PublicHistoryEntry]:
        return (
            []
            if raw is None
            else project_raw_history_entry(
                raw, self._display_roots, session_id=self._session_id
            )
        )

    def _replace(
        self, entry_id: str, raw: JsonObject | None, projected: list[PublicHistoryEntry]
    ) -> list[EntryChange]:
        previous = self._slots.get(entry_id)
        prior = {entry.id: entry for entry in previous} if previous else {}
        changes: list[EntryChange] = []
        history: list[PublicHistoryEntry] = []
        for entry in projected:
            old = prior.get(entry.id)
            if old is not None and old == entry:
                # Keep the old object so callers can skip it by identity.
                history.append(old)
                continue
            changes.append(EntryChange(raw, entry))
            history.append(entry)
        self._slots[entry_id] = history
        return changes


def _patched(
    entry: HistoryEntry, patches: Sequence[ApiJsonPatchOperation]
) -> HistoryEntry:
    return HistoryEntryAdapter.validate_python(
        apply_json_patch(
            entry.model_dump(mode="json", by_alias=True),
            [
                JsonPatchOperation.model_validate(
                    patch.model_dump(mode="json", by_alias=True)
                )
                for patch in patches
            ],
        )
    )


def _raw_entry(
    entry: HistoryEntry,
    session_id: str,
    result: ToolResultHistoryEntry | None,
    source: PublicMessageSource | None,
    input_entry_id: str | None = None,
    *,
    streamed_output: str | None = None,
) -> JsonObject | None:
    """``entry``'s runtime-format record, with ``input_entry_id`` unless its annotations name one.

    ``streamed_output`` is a running target bash call's output so far, in the
    order it came (``_StreamedShellOutput``).
    """
    raw = _raw_record(entry, session_id, result, source, streamed_output)
    if (
        raw is not None
        and input_entry_id is not None
        and raw.get("inputEntryId") is None
        and _links_input(raw)
    ):
        raw["inputEntryId"] = input_entry_id
    return raw


def _links_input(raw: JsonObject) -> bool:
    """Whether the local runtime names an input on ``raw``: model messages, reasoning, tools, compactions."""
    kind = raw.get("type")
    if kind == "checkpoint":
        return raw.get("kind") == "compaction"
    if kind == "message":
        return raw.get("role") == "assistant"
    return kind in {"reasoning", "effect"}


def _answers(entry: HistoryEntry) -> bool:
    """Whether ``entry`` is model output, so the model took its Turn's earlier user messages."""
    if isinstance(entry, MessageHistoryEntry):
        return entry.role == "assistant"
    return isinstance(entry, ReasoningHistoryEntry | ToolCallHistoryEntry)


def shown_input(entry: HistoryEntry) -> bool:
    """Whether ``entry`` is a user message Vibe shows: not its own hidden prompt."""
    return is_user_message(entry) and not (
        isinstance(entry, MessageHistoryEntry) and _injected(entry)
    )


def _raw_record(  # noqa: PLR0911 - one return per entry type
    entry: HistoryEntry,
    session_id: str,
    result: ToolResultHistoryEntry | None,
    source: PublicMessageSource | None,
    streamed_output: str | None,
) -> JsonObject | None:
    match entry:
        case ToolCallHistoryEntry():
            return _raw_effect(entry, session_id, result, streamed_output)
        case AgentResultContextMessageHistoryEntry():
            return _raw_agent_result(entry, session_id)
        case MessageHistoryEntry():
            if entry.role == "user" and _injected(entry):
                return None
            return _raw_message(entry, session_id, source)
        case InputContextMessageHistoryEntry():
            if is_plugin_hint_blocks(entry.content):
                return None
            if (name := invoked_skill_from_blocks(entry.content)) is not None:
                return _raw_invoked_skill_effect(entry, session_id, name)
            return {
                **_base(entry, session_id),
                "type": "message",
                "role": "context",
                "kind": "input",
                "content": [_raw_block(block) for block in entry.content],
                **_display_field(entry.content),
                **vibe_fields(entry.annotations, (SOURCE, USER_DISPLAY_CONTENT)),
            }
        case AgentContextMessageHistoryEntry() if is_user_message(entry):
            # The task a subagent got shows as its first user message, as on
            # the local runtime.
            return _raw_message(entry, session_id, source)
        case ReasoningHistoryEntry():
            return {
                **_base(entry, session_id),
                "type": "reasoning",
                "text": entry.text,
                "summary": list(entry.summary),
                **vibe_fields(entry.annotations, (OUTCOME,)),
                **_outcome_field(entry),
            }
        case CheckpointHistoryEntry():
            return _raw_checkpoint(entry, session_id)
        case NoticeHistoryEntry(notice_kind="tool_discovery"):
            return _raw_tool_discovery_effect(entry, session_id)
        case NoticeHistoryEntry():
            # Vibe's own notices carry a ``kind`` detail; runtime notices ride
            # as ``warning`` notifications (``runtime_notice_data``), not history.
            if not isinstance(entry.details, dict) or "kind" not in entry.details:
                return None
            key = annotation(entry.annotations, NOTICE_DETAILS_KEY) or "detail"
            return {
                **_base(entry, session_id),
                "type": "notice",
                "level": str(entry.level),
                "message": entry.message,
                str(key): entry.details,
            }
        case UnknownHistoryEntry(original_type="callback"):
            # A settled question an earlier build kept in history: its call
            # gives it again (``_raw_settled_question``), so this copy is left
            # out rather than shown twice.
            return None
        case UnknownHistoryEntry(original_type="agent_result"):
            # A local subagent's result: its fields came as they are.
            extra = entry.model_extra or {}
            raw = {key: extra.get(key) for key in AGENT_RESULT_ENTRY_FIELDS}
            return {**_base(entry, session_id), "type": "agent_result", **raw}
    return None


_VIBE_CHECKPOINT_KINDS = {"resume": "resumed"}


def _raw_checkpoint(
    entry: CheckpointHistoryEntry, session_id: str
) -> JsonObject | None:
    if entry.checkpoint_kind == "relocation" and entry.turn_id is not None:
        # A move during a Turn is ``enter_worktree``'s, which shows no row on a
        # local Session: clients follow it from ``cwd``.
        return None
    annotated = annotation(entry.annotations, CHECKPOINT_KIND)
    api_kind = str(entry.checkpoint_kind)
    kind = (
        annotated
        if isinstance(annotated, str)
        else _VIBE_CHECKPOINT_KINDS.get(api_kind, api_kind)
    )
    return {
        **_base(entry, session_id),
        "type": "checkpoint",
        "kind": kind,
        **_checkpoint_body(entry),
    }


def _checkpoint_body(entry: CheckpointHistoryEntry) -> JsonObject:
    """``entry``'s message and details. A compaction the target runtime recorded
    gets the local runtime's: its text instead of the summary or error, its
    ``trigger``, and an ``error`` when it failed or was cancelled. A move's
    details take the local runtime's names. Clients and telemetry read them.

    Core compacts between Turns only for ``/compact``, within one only
    automatically.
    """
    details = entry.details
    if (
        entry.checkpoint_kind != "compaction"
        or not isinstance(details, dict | None)
        or (details is not None and "trigger" in details)
    ):
        return {"message": entry.message, "details": _vibe_checkpoint_details(entry)}
    details = dict(details or {})
    match details.get("outcome"):
        case "compacted":
            message = "Context compacted"
        case "failed":
            message = "Context compaction failed"
            # The target's events/production.py spreads the public error beside
            # the outcome. Keep its diagnostics separate from the display text.
            details["error"] = {
                key: value for key, value in details.items() if key != "outcome"
            }
        case "cancelled":
            message = "Context compaction interrupted"
            details["error"] = {"code": "interrupted"}
        case _:
            message = "Compacting context"
    details["trigger"] = "manual" if entry.turn_id is None else "automatic"
    return {"message": message, "details": details}


def _raw_agent_result(
    entry: AgentResultContextMessageHistoryEntry, session_id: str
) -> JsonObject | None:
    termination = entry.termination
    match termination:
        case CompletedTermination():
            outcome, message = "completed", None
        case FailedTermination():
            outcome, message = "failed", termination.error.message
        case CancelledTermination():
            outcome, message = "cancelled", termination.reason
        case _:
            # An outcome added after this build has nothing to show.
            return None
    output = getattr(termination, "output", None)
    return {
        **_base(entry, session_id),
        "type": "agent_result",
        "agentPath": entry.source.agent_path,
        "childSessionId": str(entry.source.session_id),
        "outcome": outcome,
        "message": message,
        "output": _output_text(output),
    }


def _output_text(output: object) -> str | None:
    """The text of a subagent's output: a string, or its text content blocks."""
    if isinstance(output, str):
        return output or None
    if not isinstance(output, list):
        return None
    texts = [
        text
        for block in output
        if isinstance(block, dict)
        and block.get("type") == "text"
        and isinstance(text := block.get("text"), str)
        and text.strip()
    ]
    return "\n\n".join(texts) or None


def _question_request(arguments: JsonValue) -> UserQuestionRequest | None:
    """The question ``arguments`` ask the user, or None when no client could
    show them as one.
    """
    try:
        return UserQuestionRequest.model_validate(arguments)
    except ValidationError:
        return None


def _raw_settled_question(
    call: ToolCallHistoryEntry,
    request: UserQuestionRequest,
    result: ToolResultHistoryEntry,
    session_id: str,
) -> JsonObject:
    """The settled callback that asked the user ``call``'s question."""
    callback_id = question_callback_id(call.turn_id, call.tool_call_id)
    related = call.id.removesuffix(TOOL_CALL_SUFFIX)
    state = _settled_question_state(result)
    return {
        "type": "callback",
        "id": callback_id,
        "callbackId": callback_id,
        "sessionId": session_id,
        "turnId": call.turn_id,
        "createdAt": call.created_at,
        "updatedAt": result.updated_at,
        "generationStatus": "completed",
        "relatedEntryId": related,
        "inputEntryId": None,
        "title": USER_QUESTION_TITLE,
        "detail": {
            "kind": "user_input",
            "request": request.model_dump(mode="json", by_alias=True),
            "relatedEntryId": related,
        },
        "state": state,
    }


def _settled_question_state(result: ToolResultHistoryEntry) -> JsonObject:
    """The state of a settled question, from its tool result.

    A result that holds no answer, such as one a ``post_tool`` hook replaced or
    a badly formed answer an older app server kept, shows as cancelled: as
    answered, it would fail every later read of the Session.
    """
    if result.error is not None:
        return {"status": "cancelled", "reason": result.error.message}
    output = question_output(_structured_output(result.result))
    try:
        UserInputCallbackOutput.model_validate(output)
    except ValidationError:
        return {"status": "cancelled", "reason": UNREADABLE_ANSWER}
    return {"status": "answered", "output": output}


def _structured_output(result: JsonValue) -> JsonValue:
    """A tool result's structured output: the local runtime keeps it inside its
    result envelope, next to the content the model read.
    """
    if isinstance(result, dict) and "structured_content" in result:
        return result["structured_content"]
    return result


def _raw_invoked_skill_effect(
    entry: InputContextMessageHistoryEntry, session_id: str, name: str
) -> JsonObject:
    output_text = "\n\n".join(
        block.text for block in entry.content if isinstance(block, TextContentBlock)
    )
    return {
        **_base(entry, session_id),
        "type": "effect",
        "generationStatus": "completed",
        "title": "skill",
        "detail": {
            "kind": "skill",
            "toolName": "skill",
            "input": {"name": name},
            "display": {
                "summary": f"Loading skill: {name}",
                "verb": "Loading",
                "message": f"skill: {name}",
                "settledVerb": "Loaded",
                "settledMessage": f"skill: {name}",
                "statusText": "Loading skill",
            },
        },
        "state": {
            "status": "completed",
            "outputText": output_text,
            "display": {"success": True, "verb": "Loaded", "message": f"skill: {name}"},
        },
    }


def _raw_tool_discovery_effect(
    entry: NoticeHistoryEntry, session_id: str
) -> JsonObject:
    """The target runtime's tool search notice as the local runtime records the
    search (``_completed_tool_discovery_effect_entry``): a settled
    ``search_tool_functions`` effect, without the model's query.
    """
    details = entry.details if isinstance(entry.details, dict) else {}
    mode = details.get("mode")
    searching = "Searching for relevant tools"
    searched = "for relevant tools"
    return {
        **_base(entry, session_id),
        "type": "effect",
        "title": searching,
        "detail": {
            "kind": "tool",
            "toolName": "search_tool_functions",
            "input": {"mode": mode},
            "display": {
                "summary": searching,
                "verb": "Searching",
                "message": searching,
                "settledVerb": "Searched",
                "settledMessage": searched,
                "statusText": searching,
            },
        },
        "state": {
            "status": "completed",
            "output": {
                "mode": mode,
                "toolCount": details.get("tool_count"),
                "connectorNoticeCount": details.get("connector_notice_count"),
            },
            "outputText": "",
            "display": {"success": True, "verb": "Searched", "message": searched},
        },
    }


_HOOK_ORIGINAL_TEXT_META_KEY = "vibe.hookOriginalText"
_HOOK_CONTEXT_META_KEY = "vibe.hookContext"
_LOOP_INSTRUCTIONS_META_KEY = "vibe.loopInstructions"


def _visible_user_blocks(blocks: Sequence[Any]) -> list[JsonValue]:
    shown: list[JsonValue] = []
    for block in blocks:
        meta = getattr(block, "meta", None)
        if isinstance(meta, dict):
            if (
                meta.get(_HOOK_CONTEXT_META_KEY) is True
                or meta.get(_LOOP_INSTRUCTIONS_META_KEY) is True
            ):
                continue
            original = meta.get(_HOOK_ORIGINAL_TEXT_META_KEY)
            if isinstance(block, TextContentBlock) and isinstance(original, str):
                if not original:
                    continue
                shown.append({"type": "text", "text": original})
                continue
        shown.append(_raw_block(block))
    return shown


def _display_field(blocks: Sequence[Any]) -> JsonObject:
    display = display_from_blocks(blocks)
    return {"userDisplayContent": display} if display is not None else {}


def _outcome_field(entry: MessageHistoryEntry | ReasoningHistoryEntry) -> JsonObject:
    outcome = entry.outcome
    if (
        outcome is not None
        and outcome.type == "discarded"
        and outcome.cause is not None
    ):
        return {"outcome": {"type": "discarded", "cause": str(outcome.cause)}}
    return {}


def _raw_message(
    entry: MessageHistoryEntry | AgentContextMessageHistoryEntry,
    session_id: str,
    source: PublicMessageSource | None,
) -> JsonObject:
    role = entry.role if isinstance(entry, MessageHistoryEntry) else "user"
    content: list[JsonValue] = (
        _visible_user_blocks(entry.content)
        if role == "user"
        else [_raw_block(block) for block in entry.content]
    )
    # A target Session keeps the display content on a block's meta (a hook may prepend).
    return {
        **_base(entry, session_id),
        "type": "message",
        "role": role,
        "content": content,
        **({"source": source} if source is not None else {}),
        **_display_field(entry.content),
        # The local runtime still names the source it set; it wins until that
        # runtime is replaced.
        **vibe_fields(entry.annotations, (SOURCE, USER_DISPLAY_CONTENT, OUTCOME)),
        **(_outcome_field(entry) if isinstance(entry, MessageHistoryEntry) else {}),
    }


_TARGET_WAIT_TOOL = "wait"
_WAIT_TOOL = "self.wait"
_BASH_TOOL = "file_system.bash"


def _tool_name(call: ToolCallHistoryEntry) -> str:
    """The name Vibe knows a call's tool by: the target runtime's history names
    its builtin ``self.wait`` as the model calls it, ``wait``
    (``_public_builtin_tool_name`` in ``mistralai.vibe.harness``).
    """
    if call.tool_kind == "builtin" and call.name == _TARGET_WAIT_TOOL:
        return _WAIT_TOOL
    return call.name


def _raw_effect(
    call: ToolCallHistoryEntry,
    session_id: str,
    result: ToolResultHistoryEntry | None,
    streamed_output: str | None = None,
) -> JsonObject:
    entry_id = call.id.removesuffix(":call")
    name = _tool_name(call)
    display = annotation(result.annotations, EFFECT) if result else None
    display = display if isinstance(display, dict) else {}
    detail = display.get("detail")
    detail = dict(detail) if isinstance(detail, dict) else {}
    detail.setdefault("kind", "tool")
    detail.setdefault("toolName", name)
    detail.setdefault("input", call.arguments)
    # The target runtime sends no display: use Vibe's generic tool wording.
    if "display" not in detail:
        detail["display"] = EffectCallDisplay(
            summary=name,
            verb="Running",
            message=name,
            settled_verb="Ran",
            settled_message=name,
            status_text=f"Running {name}",
        ).model_dump(mode="json")
    raw_state = display.get("state")
    state = (
        dict(raw_state)
        if isinstance(raw_state, dict)
        else _unannotated_state(
            name,
            result,
            streamed_output,
            provided=call.tool_kind in _PROVIDED_TOOL_KINDS,
        )
    )
    if not display and (card := _spawn_card(call, state)) is not None:
        detail, state = card
    # Only a settled tool has an output field; while it runs, the API result
    # holds the streamed text, which the state keeps as outputText.
    elif (
        result is not None
        and result.result is not None
        and state.get("status") in {"completed", "failed"}
    ):
        state["output"] = _settled_output(result)
    # As in _base: only "generating" runs, so a status a newer host added reads
    # as completed.
    finished = result is not None and result.generation_status != "generating"
    related = display.get("relatedEntryId")
    input_entry = display.get("inputEntryId")
    return {
        "type": "effect",
        "id": entry_id,
        "sessionId": session_id,
        "turnId": call.turn_id,
        "createdAt": call.created_at,
        "updatedAt": result.updated_at if result is not None else call.updated_at,
        "generationStatus": "completed" if finished else "in_progress",
        "relatedEntryId": related if isinstance(related, str) else None,
        "inputEntryId": input_entry if isinstance(input_entry, str) else None,
        "title": display.get("title") or name,
        "detail": cast(Any, detail),
        "state": cast(Any, state),
        # Only a model's call has an ID of its own to name: a Host effect, such
        # as a manual shell command, is its own call, and the client already
        # holds it, as it streamed, without one.
        **({"toolCallId": call.tool_call_id} if call.tool_call_id != entry_id else {}),
    }


def _settled_output(result: ToolResultHistoryEntry) -> JsonValue:
    """A settled call's output, with the target runtime's file change
    annotations in its ``_meta``, where the tool projection reads a file
    tool's diff blocks and replaced text, as the local runtime sends them.
    A failed call's output carries them too; the tool projection reads them
    only from a completed one. ``_meta`` is an object, as MCP defines it:
    anything else in its place is dropped.
    """
    file_change = {
        key: result.annotations[key]
        for key in TARGET_FILE_CHANGE_ANNOTATION_KEYS
        if key in result.annotations
    }
    output = result.result
    if not file_change or not isinstance(output, dict):
        return output
    meta = output.get("_meta")
    return {
        **output,
        "_meta": {**(meta if isinstance(meta, dict) else {}), **file_change},
    }


def _spawn_card(
    call: ToolCallHistoryEntry, state: JsonObject
) -> tuple[JsonObject, JsonObject] | None:
    """The subagent card of a target runtime spawn, as the local runtime builds
    it, or None to keep the plain tool call.

    The target runtime reports a spawn as a plain built-in call, with no Vibe
    detail. A spawn that failed stays plain, as the local runtime keeps one that
    started no subagent: a card would be matched to another subagent's result
    by name, since the spawn's result names no Session. The result, a bare
    success, is no card output: the subagent's answer comes as its own entry.
    """
    arguments = call.arguments if isinstance(call.arguments, dict) else {}
    name = arguments.get("name")
    if (
        call.name != SPAWN_TOOL
        or call.tool_kind != "builtin"
        or state.get("status") not in {"running", "completed"}
        or not isinstance(name, str)
        or not name
    ):
        return None
    task = arguments.get("message")
    agent = arguments.get("config_name")
    detail: JsonObject = {
        "kind": "subagent",
        "toolName": call.name,
        "input": {
            "task": task if isinstance(task, str) else "",
            "agent": agent if isinstance(agent, str) and agent else "generic",
        },
        "agentName": name,
        "display": {
            "summary": f"Starting {name}",
            "verb": "Starting",
            "message": name,
            "settledVerb": "Started",
            "settledMessage": f"Started {name}",
            "statusText": f"Starting {name}",
        },
    }
    if state.get("status") == "completed":
        state = {
            **state,
            "display": {"success": True, "verb": "Started", "message": name},
        }
    return detail, state


_PROVIDED_TOOL_KINDS = frozenset({"mcp", "connector"})
"""The kinds of an MCP server's or a connector's tool."""


def _unannotated_state(
    tool_name: str,
    result: ToolResultHistoryEntry | None,
    streamed_output: str | None = None,
    *,
    provided: bool = False,
) -> JsonObject:
    """A call's state read from a result without Vibe state (target runtime).

    A running bash call shows its output so far: ``streamed_output`` when its
    partial results were followed, else the partial result it has now.
    """
    if result is None:
        return {"status": "running"}
    if result.generation_status == "generating":
        output = (
            streamed_output
            if streamed_output is not None
            else _shell_output_text(result.result)
        )
        return {"status": "running", **({"outputText": output} if output else {})}
    settled: JsonObject = {"durationMs": result.duration_ms or 0}
    if (text := _shell_output_text(result.result)) is not None:
        settled["outputText"] = text
    # The target runtime fails a command that exits non-zero, beside its
    # output; the local runtime completes it, and the shell projection reads
    # the exit code (a grep's 1 is no match, not an error).
    exited_non_zero = (
        tool_name == _BASH_TOOL
        and result.error is not None
        and result.error.code == "command_failed"
        and isinstance(result.result, dict)
    )
    if result.error is None or exited_non_zero:
        display = {"success": not exited_non_zero, "verb": "Ran", "message": tool_name}
        return {"status": "completed", "display": display, **settled}
    message = result.error.message
    details = result.error.details
    # The runtime reports an operating system refusal with the file's path.
    if result.error.code != "permission_denied" or (
        isinstance(details, dict) and isinstance(details.get("path"), str)
    ):
        # A failed MCP or connector call has no output, only its error: the
        # local runtime shows the error's text as the call's output.
        if provided and result.result is None:
            settled["outputText"] = message
        return _failed_state(result.error.code, message, details, settled)
    # An approval answer's refusal: the user's (or an approval that went
    # unanswered), or the settings'.
    by_user = message == USER_DENIAL_REASON or message.startswith(TIMEOUT_REASON_PREFIX)
    return {
        **_failed_state("tool_denied", message, details, settled),
        "decision": "skip",
        "approvalType": "ask" if by_user else "never",
        "approvalSource": "user" if by_user else "never",
    }


def _failed_state(
    code: str | None, message: str, details: JsonValue, settled: JsonObject
) -> JsonObject:
    error: JsonObject = {"code": code, "message": message}
    if details is not None:
        error["details"] = details
    return {
        "status": "failed",
        "error": error,
        "display": {"success": False, "message": message},
        **settled,
    }


_VIBE_RELOCATION_DETAILS = {"workdir": "cwd", "previousWorkdir": "previousCwd"}
"""The target runtime's move details, by the names the local runtime gives them."""


def _vibe_checkpoint_details(entry: CheckpointHistoryEntry) -> Any:
    """The checkpoint's details, shaped as Vibe clients read them."""
    details = entry.details
    if entry.checkpoint_kind == "resume" and details is None:
        return {}
    if entry.checkpoint_kind != "relocation" or not isinstance(details, dict):
        return details
    return {
        _VIBE_RELOCATION_DETAILS.get(key, key): value for key, value in details.items()
    }


def _shell_output_text(output: JsonValue) -> str | None:
    """A bash result's text, stdout then stderr: the target sends it no content."""
    if not isinstance(output, dict):
        return None
    stdout, stderr = output.get("stdout"), output.get("stderr")
    if not isinstance(stdout, str) or not isinstance(stderr, str):
        return None
    return ShellEffectOutput(stdout=stdout, stderr=stderr).transcript


def _streamed_shell_output(
    previous: _StreamedShellOutput | None, partial: JsonValue
) -> _StreamedShellOutput | None:
    """The output of a running bash call after its partial result ``partial``.

    Each partial result holds the call's whole ``stdout`` and ``stderr`` so
    far, so what each gained since ``previous`` is appended, stdout first. A
    gain that follows the other stream's unterminated line starts on a line
    of its own, as a settled transcript separates the streams. A partial
    result that is not a bash one gives None; one whose stdout or stderr no
    longer starts with what ``previous`` held starts over from its own text.
    """
    if not isinstance(partial, dict):
        return None
    stdout, stderr = partial.get("stdout"), partial.get("stderr")
    if not isinstance(stdout, str) or not isinstance(stderr, str):
        return None
    if (
        previous is None
        or not stdout.startswith(previous.stdout)
        or not stderr.startswith(previous.stderr)
    ):
        text = capped_output_append("", _shell_output_text(partial) or "")
        last = "stderr" if stderr else "stdout" if stdout else None
        return _StreamedShellOutput(stdout, stderr, text, last)
    shown, last = previous.text, previous.last_stream
    gained = ""
    gains: tuple[tuple[Literal["stdout", "stderr"], str], ...] = (
        ("stdout", stdout[len(previous.stdout) :]),
        ("stderr", stderr[len(previous.stderr) :]),
    )
    for stream, gain in gains:
        if not gain:
            continue
        switched = last is not None and last != stream
        if switched and not (gained or shown).endswith("\n"):
            gained += "\n"
        gained += gain
        last = stream
    return _StreamedShellOutput(
        stdout, stderr, shown + capped_output_append(shown, gained), last
    )


def _base(entry: HistoryEntryBase, session_id: str) -> JsonObject:
    related = annotation(entry.annotations, RELATED_ENTRY_ID)
    input_entry = annotation(entry.annotations, INPUT_ENTRY_ID)
    return {
        "id": entry.id,
        "sessionId": session_id,
        "turnId": entry.turn_id,
        "createdAt": entry.created_at,
        "updatedAt": entry.updated_at,
        "generationStatus": (
            "in_progress" if entry.generation_status == "generating" else "completed"
        ),
        "relatedEntryId": related if isinstance(related, str) else None,
        "inputEntryId": input_entry if isinstance(input_entry, str) else None,
    }


def _injected(entry: MessageHistoryEntry) -> bool:
    """Whether the host sent this input (marked in ``meta``); it is not shown."""
    return any(
        isinstance(block, TextContentBlock) and (block.meta or {}).get(INJECTED) is True
        for block in entry.content
    )


def _raw_block(block: object) -> JsonObject:
    match block:
        case TextContentBlock():
            return {"type": "text", "text": block.text}
        case ImageContentBlock():
            if block.uri.startswith("data:"):
                header, _, data = block.uri.partition(",")
                media_type = block.media_type or header[5:].removesuffix(";base64")
                return {
                    "type": "image",
                    "attachment": {
                        "source": {"kind": "inline", "data": data},
                        "alias": "image",
                        "mimeType": media_type,
                    },
                }
            return {
                "type": "image",
                "attachment": {
                    "source": {"kind": "file", "path": block.uri},
                    "alias": "image",
                    "mimeType": block.media_type,
                },
            }
        case ResourceLinkContentBlock():
            return {
                "type": "resource",
                "resource": {
                    "kind": "link",
                    "uri": block.uri,
                    **({"name": block.name} if block.name else {}),
                    **({"title": block.title} if block.title else {}),
                    **({"description": block.description} if block.description else {}),
                    **({"mediaType": block.media_type} if block.media_type else {}),
                    **({"size": block.size} if block.size is not None else {}),
                },
            }
        case EmbeddedResourceContentBlock():
            return {
                "type": "resource",
                "resource": {
                    "kind": "text" if block.text is not None else "blob",
                    "uri": block.uri,
                    **({"mediaType": block.media_type} if block.media_type else {}),
                    **({"text": block.text} if block.text is not None else {}),
                    **({"blob": block.blob} if block.blob is not None else {}),
                },
            }
    return {"type": "text", "text": ""}


def runtime_notice_data(
    entry: NoticeHistoryEntry | NoticeEvent,
) -> dict[str, object] | None:
    """The ``warning`` notification payload for a target runtime notice, or None.

    Vibe's own notices (hooks, goals) carry ``details.kind`` and stay in
    history; tool discovery and background process notices carry no
    ``details.code``.
    """
    is_history = isinstance(entry, NoticeHistoryEntry)
    if (is_history and entry.notice_kind is not None) or not isinstance(
        entry.details, dict
    ):
        return None
    if "kind" in entry.details:
        return None
    code = entry.details.get("code")
    if not isinstance(code, str) or not code:
        return None
    return {
        "type": "notice",
        "message": entry.message,
        "level": str(entry.level) if is_history else "warning",
        "code": code,
        "details": entry.details,
    }


__all__ = [
    "SPAWN_TOOL",
    "USER_QUESTION_TITLE",
    "ApiHistoryProjection",
    "EntryChange",
    "ReadProjections",
    "may_be_question",
    "question_callback_id",
    "question_output",
    "runtime_notice_data",
]
