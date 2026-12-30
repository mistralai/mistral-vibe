"""The `/context` breakdown: what fills the model's context window.

The total comes from the API: ``context_usage`` is the Harness's measurement of
the newest model call, so ``used_tokens`` is exact. The repartition is an
estimate: the Runtime reports the exact model input of each agent call (the
assembled system prompt, the messages and the tool catalogue), each category's
share of that payload's characters is applied to the measured input tokens, and
the completion's output tokens go to the conversation they joined. Estimates sum
to ``used_tokens`` exactly (largest-remainder rounding). Character ratios are a
good proxy because the global characters-per-token calibration cancels out; only
the relative density between categories matters.
"""

from __future__ import annotations

import asyncio
import collections
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass, replace
import json
import os
from pathlib import Path
import threading
import weakref

from mistralai_vibe_local_harness.protocol import (
    RustAssistantMessage,
    RustEmbeddedResourceContentBlock,
    RustMessage,
    RustModelToolCallPart,
    RustReasoningPart,
    RustSystemMessage,
    RustTextContentBlock,
    RustTextResourceContents,
    RustToolDefinition,
    RustToolMessage,
)
from mistralai_vibe_local_harness.vibe import CompletionPurpose, ModelRequest
from vibe.app_server._skill_invocation import is_skill_content
from vibe.app_server.models import PublicSessionState
from vibe.app_server.protocol import (
    ContextBreakdown,
    ContextCategory,
    ContextCategoryId,
)
from vibe.observability.logging import logger

# Beside each session's store: the category sizes of its newest model input.
_SAVED_SIZES_FILENAME = "context-breakdown.json"
# A child's turn IDs are ``<child session ID>:turn:<generation>``.
_CHILD_TURN_SEPARATOR = ":turn:"
# The Core's model-facing name for the Runtime's skill loader.
_SKILL_TOOL = "skill"
# Within the SIGTERM deadline the app server's close runs under.
_FLUSH_TIMEOUT_S = 2.0
_CATEGORY_ORDER = (
    ContextCategoryId.SYSTEM,
    ContextCategoryId.TOOLS,
    ContextCategoryId.SKILLS,
    ContextCategoryId.CONVERSATION,
)


@dataclass(frozen=True, slots=True)
class PayloadSizes:
    """Characters of one model input, by category."""

    system: int = 0
    tools: int = 0
    skills: int = 0
    conversation: int = 0

    def weights(self) -> list[int]:
        """The sizes in ``_CATEGORY_ORDER``."""
        return [self.system, self.tools, self.skills, self.conversation]


# How many refused calls of a session wait for their warning at most. Core
# sends one request at a time, so only the refusals of the last moments wait;
# the bound drops those whose warning never comes.
_REFUSALS_KEPT = 8


@dataclass(frozen=True, slots=True)
class RefusedRequest:
    """A call the provider refused as too long: its turn and the reason."""

    turn_id: str
    # What the provider answered.
    refusal: str
    # An agent call, or a compaction call the compaction model refused.
    purpose: CompletionPurpose
    # Whether it held an image or other media, which Core counts at a guess.
    has_media: bool


class ModelRequestLog:
    """The sizes of the newest agent model input of each session.

    The root and its subagents share one sink, which the Runtime may call off
    the event loop. A child's calls are keyed by the child session ID, the
    root's by the session the adapter bound. Only sizes are kept, never the
    payload. Each recording is also saved next to the session's store, so a
    reopened session still has the split of the call its saved usage measured.

    Saving never blocks the caller: on the event loop it runs in the loop's
    default executor, elsewhere in the calling thread. Per session, saves land
    in order and the newest wins; recordings made while one is being written
    collapse into the newest. A save still queued when the process exits lands
    only if the default executor is shut down first, which ``asyncio.run``
    does, or if :meth:`flush` ran: a session's close calls it, as the app
    server's SIGTERM path ends with ``os._exit``.

    A call the provider refused as too long is kept apart, in memory only: it
    measured no usage, so the breakdown never reads it.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._latest: dict[str, PayloadSizes] = {}
        # Each session's refused calls whose warning was not read yet, oldest
        # first: Core warns once per refusal, in order, after the call is
        # reported, and the warning is read later.
        self._refused: dict[str, collections.deque[RefusedRequest]] = {}
        self._root_session_id: str | None = None
        self._sessions_dir: Path | None = None
        self._tool_sizes: dict[
            tuple[int, ...], tuple[tuple[weakref.ref[RustToolDefinition], ...], int]
        ] = {}
        self._unsaved: dict[str, PayloadSizes] = {}
        self._saving: set[str] = set()
        # The savers this log runs in its event loop's default executor.
        self._saves: set[asyncio.Future[None]] = set()

    def bind(self, root_session_id: str, sessions_dir: Path | None) -> None:
        """Key the root's calls by ``root_session_id``; persist under
        ``sessions_dir/<session ID>/`` when it is set.
        """
        with self._lock:
            self._root_session_id = root_session_id
            self._sessions_dir = sessions_dir

    def record(self, request: ModelRequest) -> None:
        child, separator, _ = request.turn_id.rpartition(_CHILD_TURN_SEPARATOR)
        with self._lock:
            session_id = child if separator else self._root_session_id
            if session_id is None:
                return
        if request.refusal is not None:
            refused = RefusedRequest(
                request.turn_id,
                request.refusal,
                request.purpose,
                _holds_media(request.messages),
            )
            with self._lock:
                self._refused.setdefault(
                    session_id, collections.deque(maxlen=_REFUSALS_KEPT)
                ).append(refused)
            return
        if request.purpose != "agent":
            return
        sizes = replace(
            message_sizes(request.messages), tools=self._tool_size(request.tools)
        )
        with self._lock:
            self._latest[session_id] = sizes
            sessions_dir = self._sessions_dir
            if sessions_dir is None:
                return
            self._unsaved[session_id] = sizes
            if session_id in self._saving:
                return
            self._saving.add(session_id)
        self._start_saving(session_id, sessions_dir / session_id)

    def _tool_size(self, tools: tuple[RustToolDefinition, ...]) -> int:
        # Weak references: a remembered catalogue keeps no tool alive, and one
        # that died cannot match a new catalogue reusing its ids. A dead
        # catalogue is dropped when a new one is remembered.
        key = tuple(map(id, tools))
        with self._lock:
            measured = self._tool_sizes.get(key)
            if measured is not None and _alive_as(measured[0], tools):
                return measured[1]
        size = tool_characters(tools)
        with self._lock:
            self._tool_sizes = {
                kept: entry
                for kept, entry in self._tool_sizes.items()
                if all(ref() is not None for ref in entry[0])
            }
            self._tool_sizes[key] = (tuple(map(weakref.ref, tools)), size)
        return size

    def _start_saving(self, session_id: str, session_dir: Path) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._save_unsaved(session_id, session_dir)
            return
        # Submitted now rather than from a task, so a cancel cannot drop it.
        save = loop.run_in_executor(None, self._save_unsaved, session_id, session_dir)
        self._saves.add(save)
        save.add_done_callback(self._saves.discard)

    def _save_unsaved(self, session_id: str, session_dir: Path) -> None:
        # One saver per session at a time writes the newest sizes until none
        # are left, so an older split never lands after a newer one.
        while True:
            with self._lock:
                sizes = self._unsaved.pop(session_id, None)
                if sizes is None:
                    self._saving.discard(session_id)
                    return
            try:
                _write_sizes(session_dir, sizes)
            except Exception:
                # ``_write_sizes`` absorbs disk errors: anything else is a bug.
                logger.warning("Could not save the context breakdown", exc_info=True)

    async def flush(self, timeout_s: float = _FLUSH_TIMEOUT_S) -> None:
        """Wait until every split recorded on the event loop is saved.

        Every unsaved split already has a saver running or queued: writing it
        here instead could land it before an older one still being written.
        Awaiting their futures holds no executor worker the savers need.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        while saves := set(self._saves):
            remaining = deadline - loop.time()
            if remaining <= 0:
                logger.warning("Context breakdown saves still running at close")
                return
            await asyncio.wait(saves, timeout=remaining)

    def latest(self, session_id: str) -> PayloadSizes | None:
        """The newest sizes this process recorded for ``session_id``."""
        with self._lock:
            return self._latest.get(session_id)

    def take_refused(self, session_id: str, turn_id: str) -> RefusedRequest | None:
        """The oldest call of ``session_id``'s turn ``turn_id`` the provider
        refused as too long and no warning was paired with yet, once.

        Calls of earlier turns go: their warnings were read or never came, as
        a refusal Core does not compact after fails the turn without one.
        """
        with self._lock:
            queue = self._refused.get(session_id)
            while queue:
                refused = queue.popleft()
                if refused.turn_id == turn_id:
                    return refused
            return None

    def saved(self, session_id: str) -> PayloadSizes | None:
        """The sizes a previous process saved for ``session_id``, if any."""
        with self._lock:
            sessions_dir = self._sessions_dir
        if sessions_dir is None:
            return None
        return _read_sizes(sessions_dir / session_id)


def _alive_as(
    refs: Sequence[weakref.ref[RustToolDefinition]], tools: Sequence[RustToolDefinition]
) -> bool:
    return all(ref() is tool for ref, tool in zip(refs, tools, strict=True))


def _write_sizes(session_dir: Path, sizes: PayloadSizes) -> None:
    """Replace the saved sizes; a session whose store is not on disk (yet)
    keeps them in memory only.
    """
    if not session_dir.is_dir():
        return
    target = session_dir / _SAVED_SIZES_FILENAME
    temporary = target.with_suffix(".json.tmp")
    try:
        temporary.write_text(json.dumps(asdict(sizes)), encoding="utf-8")
        os.replace(temporary, target)
    except OSError:
        logger.debug("Could not save the context breakdown", exc_info=True)


def _read_sizes(session_dir: Path) -> PayloadSizes | None:
    try:
        raw = json.loads((session_dir / _SAVED_SIZES_FILENAME).read_text("utf-8"))
        return PayloadSizes(**{
            name: int(raw[name]) for name in PayloadSizes.__dataclass_fields__
        })
    except (OSError, ValueError, TypeError, KeyError):
        return None


def payload_sizes(
    messages: Iterable[RustMessage], tools: Iterable[RustToolDefinition]
) -> PayloadSizes:
    """Split one model input into categories by character count.

    System messages are the system prompt; tool definitions are the tool
    catalogue as serialized for the provider; skill bodies are the results of
    the ``skill`` tool and the bodies a client inlined into a user message;
    everything else is the conversation, tool calls and results included.
    """
    return replace(message_sizes(messages), tools=tool_characters(tools))


def message_sizes(messages: Iterable[RustMessage]) -> PayloadSizes:
    system = skills = conversation = 0
    for message in messages:
        if isinstance(message, RustSystemMessage):
            system += _text_characters(message.content)
        elif isinstance(message, RustToolMessage) and message.name == _SKILL_TOOL:
            skills += _text_characters(message.content)
        elif isinstance(message, RustAssistantMessage):
            conversation += _assistant_characters(message)
        else:
            inlined = sum(
                len(block.text)
                for block in message.content
                if isinstance(block, RustTextContentBlock)
                and is_skill_content(block.text)
            )
            skills += inlined
            conversation += _text_characters(message.content) - inlined
    return PayloadSizes(system=system, skills=skills, conversation=conversation)


def _holds_media(messages: Iterable[RustMessage]) -> bool:
    return any(
        not isinstance(block, RustTextContentBlock | RustEmbeddedResourceContentBlock)
        for message in messages
        if not isinstance(message, RustSystemMessage | RustAssistantMessage)
        for block in message.content
    )


def tool_characters(tools: Iterable[RustToolDefinition]) -> int:
    return sum(
        len(tool.name)
        + len(tool.description)
        + len(json.dumps(tool.parameters, separators=(",", ":")))
        for tool in tools
    )


def _assistant_characters(message: RustAssistantMessage) -> int:
    total = 0
    for part in message.content:
        if isinstance(part, RustModelToolCallPart):
            total += len(part.name) + len(part.arguments.raw)
        elif isinstance(part, RustReasoningPart):
            total += sum(len(getattr(item, "text", "")) for item in part.content)
        else:
            total += _text_characters([part])
    return total


def _text_characters(content: Sequence[object]) -> int:
    """Text-bearing characters of content blocks; media are not text."""
    total = 0
    for block in content:
        if isinstance(block, RustTextContentBlock):
            total += len(block.text)
        elif isinstance(block, RustEmbeddedResourceContentBlock) and isinstance(
            block.resource, RustTextResourceContents
        ):
            total += len(block.resource.text)
    return total


def _largest_remainder(total: int, weights: list[int]) -> list[int]:
    """Split `total` proportionally to `weights`, summing to `total` exactly."""
    weight_sum = sum(weights)
    if total <= 0 or weight_sum <= 0:
        return [0] * len(weights)
    floors = [total * weight // weight_sum for weight in weights]
    remainder = total - sum(floors)
    order = sorted(
        range(len(weights)),
        key=lambda i: (total * weights[i]) % weight_sum,
        reverse=True,
    )
    for i in order[:remainder]:
        floors[i] += 1
    return floors


def build_context_breakdown(
    state: PublicSessionState,
    *,
    payload: PayloadSizes | None,
    context_window: int,
    compaction_threshold: int,
) -> ContextBreakdown:
    """Assemble the breakdown from a session snapshot and its newest model input.

    ``measured`` is false while no reading reports input tokens, the Session
    API's input-token rule: before the first call, and after a compaction zeroed
    the reading until the next call measures the summary. The caller then shows
    no estimates. A reading the Runtime marks ``context_unmeasured``, or one
    taken before a rewind, still counts: the footer gauge keeps showing it. A
    measured session whose model input this process has not seen (one reopened
    before its next call) reports the total without a repartition. A reading
    without input tokens drops the newest input too: that input is not the
    context the reading measured.
    """
    usage = state.session.context_usage
    measured = usage is not None and usage.input_tokens > 0
    if usage is not None and not measured:
        payload = None
    weights = (payload or PayloadSizes()).weights()
    tokens = [0] * len(weights)
    if usage is not None and payload is not None:
        tokens = _largest_remainder(usage.input_tokens, weights)
        tokens[_CATEGORY_ORDER.index(ContextCategoryId.CONVERSATION)] += (
            usage.output_tokens
        )
    categories = [
        ContextCategory(id=category, characters=characters, estimated_tokens=estimated)
        for category, characters, estimated in zip(
            _CATEGORY_ORDER, weights, tokens, strict=True
        )
        if characters > 0 or estimated > 0
    ]
    return ContextBreakdown(
        context_window=context_window,
        compaction_threshold=min(compaction_threshold, context_window),
        used_tokens=usage.input_tokens + usage.output_tokens if usage else 0,
        measured=measured,
        total_characters=sum(weights),
        categories=categories,
    )
